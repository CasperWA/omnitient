# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""The execution adapter of the coordinated review protocol.

It starts exactly one headless client process, as decision D3 qualified it
(docs/review-coordinate-contract.md), and owns it: the process is the leader of
its own process group and session, it is given a new empty working directory in
a neutral place and only the environment derived here, the frozen packet is
written to its standard input and hashed as it is written, and its standard
output and standard error are captured, bounded and hashed in full, together
with how it ended. The result is a :class:`omnitient.coordinate.ProcessEvidence`,
which only this module makes.

Everything the process is started with comes from trusted local inputs and is
checked again immediately before the start: the client program named on the
command line or found on the caller's ``PATH`` (never one a frozen launch
names), identified by its file; the argument vector of the qualified route; the
environment derived from the caller's; and a working directory with no
repository or instruction file in it or above it. A check that fails starts
nothing and is reported as :class:`NotStarted`, a proven end.

The launch lock is taken before the reservation and held until the outcome is
recorded, and the client process inherits it: as long as any process of the
launch runs, the lock is held, and a free lock is the independent evidence that
none does (:func:`probe_lock`).

It decides nothing. It does not read the ledger or the repository; the CLI
records the reservation before it calls :func:`run_client` and records what
:func:`omnitient.coordinate.decide` makes of the evidence afterwards.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import os
import selectors
import signal
import stat
import subprocess  # nosec B404 - one fixed argument vector, never a shell
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from omnitient import coordinate, gitref
from omnitient.coordinate import ClientInputs, LockEvidence, ProcessEvidence
from omnitient.dispatch import Descriptor
from omnitient.errors import refusal

# Where a Linux installation keeps managed (policy) settings, which the client
# applies whatever its options say. Checked before every launch.
MANAGED_POLICY_ROOT = Path("/etc/claude-code")
MANAGED_POLICY_NAMES = (
    "managed-settings.json",
    "managed-settings.d",
    "managed-mcp.json",
    "CLAUDE.md",
)
# What makes a directory, or one above it, not neutral for the client: a
# repository, or a file or directory from which it could take instructions,
# settings or MCP servers. The D3 qualification checked these names.
NEUTRAL_MARKERS = (
    ".git",
    ".claude",
    "CLAUDE.md",
    "CLAUDE.local.md",
    "AGENTS.md",
    ".mcp.json",
)
VERSION_TIMEOUT_SECONDS = 30
# How long the adapter waits for the output pipes to close after the process
# ended, before it ends what is left of its process group, and again after that,
# before it stops reading a pipe that a process outside the group still holds.
DRAIN_SECONDS = 5.0
# How long the adapter waits for the group to end after asking it to, at its
# time bound, before it ends it.
KILL_GRACE_SECONDS = 5.0
LOCK_FILE = "launch.lock"
_CHUNK = 65_536
_STDERR_KEEP = 65_536
_MAX_VALUE_CHARS = 4096


class NotStarted(Exception):
    """No client process was created: a check immediately before the start failed.

    A proven end, unlike an interruption: the CLI records the reservation as
    failed with its after check.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _inside(path: Path, top: Path) -> bool:
    return path == top or top in path.parents


def file_identity(path: Path) -> str:
    """The identity of a program's file: replaced or rewritten, it is another one."""
    info = path.stat()
    return (
        f"device {info.st_dev} inode {info.st_ino} size {info.st_size} mtime "
        f"{info.st_mtime_ns} ctime {info.st_ctime_ns} mode {stat.S_IMODE(info.st_mode)} "
        f"uid {info.st_uid}"
    )


def resolve_client(given: Path | None, repository: Path) -> Path:
    """The client program, by its real path, if only its owner and root can change it.

    ``given`` is what the command line names; without it, it is the first
    ``claude`` in an absolute directory of the caller's ``PATH``. A program inside
    the repository under review, or one that others can change, is refused, as the
    Git program is (:func:`omnitient.gitref.trusted_git`). A path a frozen launch
    names is never resolved here: it is only compared with what this returns.
    """
    if given is None:
        found = None
        for entry in os.environ.get("PATH", "").split(os.pathsep):
            if (
                entry
                and Path(entry).is_absolute()
                and (Path(entry) / coordinate.QUALIFIED_CLIENT).exists()
            ):
                found = Path(entry) / coordinate.QUALIFIED_CLIENT
                break
        if found is None:
            raise refusal(
                "coordinate.client_missing",
                "no 'claude' program was found in an absolute PATH directory; name "
                "it with --client",
            )
        given = found
    try:
        real = given.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise refusal(
            "coordinate.client_missing", f"the client program cannot be found: {exc}"
        ) from exc
    if not real.is_file() or not os.access(real, os.X_OK):
        raise refusal(
            "coordinate.client_missing", "the client is not an executable file"
        )
    root = repository.resolve()
    if _inside(real, root):
        raise refusal(
            "coordinate.client_untrusted",
            "the client program lies inside the repository under review",
        )
    if not gitref.trusted_chain(real) or not gitref.trusted_chain(
        given.absolute().parent
    ):
        raise refusal(
            "coordinate.client_untrusted",
            "the client program, or a directory above it, can be changed by someone "
            "other than you and root",
        )
    return real


def _plain_value(value: str) -> bool:
    return 0 < len(value) <= _MAX_VALUE_CHARS and value.isprintable()


def derive_environment(
    repository: Path,
) -> tuple[tuple[tuple[str, str], ...], tuple[str, ...], tuple[str, ...]]:
    """The environment the client is given, the PATH entries left out, the problems.

    Only :data:`omnitient.coordinate.ENVIRONMENT`, from the caller's own: ``HOME``
    as it is, when it is an absolute directory outside the repository; ``LANG``
    when it is set; and ``PATH`` with only the absolute directories that exist,
    lie outside the repository and that only their owner and root can change, in
    their order, once each. Every value is shown and bound to the confirmation.
    """
    root = repository.resolve()
    pairs: list[tuple[str, str]] = []
    dropped: list[str] = []
    problems: list[str] = []
    home = os.environ.get("HOME", "")
    if not home or not _plain_value(home) or not Path(home).is_absolute():
        problems.append("HOME is not set to an absolute path")
    elif _inside(Path(home).resolve(), root):
        problems.append("HOME lies inside the repository under review")
    else:
        pairs.append(("HOME", home))
    lang = os.environ.get("LANG")
    if lang is not None:
        if _plain_value(lang):
            pairs.append(("LANG", lang))
        else:
            problems.append("LANG holds a value that cannot be shown as it is")
    kept: list[str] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        why = None
        path = Path(entry)
        if not _plain_value(entry) or not path.is_absolute():
            why = "not an absolute path"
        elif not path.is_dir():
            why = "not a directory"
        elif _inside(path.resolve(), root):
            why = "inside the repository under review"
        elif not gitref.trusted_chain(path):
            why = "can be changed by someone other than you and root"
        elif entry in kept:
            continue
        if why is None:
            kept.append(entry)
        else:
            dropped.append(f"the PATH entry {entry[:200]}: {why}")
    if not kept:
        problems.append(
            "no PATH entry is an absolute, trusted directory outside the repository"
        )
    else:
        pairs.append(("PATH", os.pathsep.join(kept)))
    return tuple(sorted(pairs)), tuple(dropped), tuple(problems)


def neutral_parent(repository: Path) -> tuple[Path, str | None]:
    """Where the client's working directory is made, and why it is not neutral.

    The system's temporary directory (which ``TMPDIR`` can move), resolved. It
    must lie outside the repository under review, be changeable only by its owner
    and root (a sticky directory such as ``/tmp`` included), and neither it nor a
    directory above it may hold a repository or an instruction source
    (:data:`NEUTRAL_MARKERS`).
    """
    parent = Path(tempfile.gettempdir()).resolve()
    if _inside(parent, repository.resolve()):
        return parent, f"{parent} lies inside the repository under review"
    if not gitref.trusted_chain(parent):
        return parent, f"{parent}, or a directory above it, can be changed by others"
    for directory in (parent, *parent.parents):
        for name in NEUTRAL_MARKERS:
            if os.path.lexists(directory / name):
                return parent, f"{directory / name} exists in it or above it"
    return parent, None


def neutral_directory(parent: Path, repository: Path) -> Path:
    """A new, empty, private working directory in a neutral ``parent``, checked."""
    again, problem = neutral_parent(repository)
    if problem is not None or again != parent:
        raise NotStarted(
            "the working directory's parent is no longer the neutral one shown: "
            + (problem or f"it is now {again}, not {parent}")
        )
    try:
        path = Path(tempfile.mkdtemp(prefix="omnitient-review-", dir=parent))
    except OSError as exc:
        raise NotStarted(f"the working directory could not be made: {exc}") from exc
    info = path.lstat()
    if (
        path.resolve().parent != parent
        or not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or any(path.iterdir())
    ):
        with contextlib.suppress(OSError):
            path.rmdir()
        raise NotStarted("the new working directory is not private, empty and in place")
    return path


def _policy() -> tuple[tuple[str, ...], tuple[str, ...]]:
    checked = tuple(str(MANAGED_POLICY_ROOT / name) for name in MANAGED_POLICY_NAMES)
    return checked, tuple(path for path in checked if os.path.lexists(path))


def client_inputs(executable: Path, repository: Path) -> ClientInputs:
    """The client's file, version, environment, working directory and policy, now.

    The version is asked of the program with the derived environment, in a new
    neutral directory; when the working directory would not be neutral, or the
    environment cannot be derived, the program is not run at all.
    """
    checked, present = _policy()
    environment, dropped, env_problems = derive_environment(repository)
    parent, workdir_problem = neutral_parent(repository)
    identity = file_identity(executable)
    version: str | None = None
    problem: str | None = None
    if workdir_problem is not None or env_problems:
        problem = "it was not asked, because its inputs are not bounded (below)"
    else:
        try:
            neutral = neutral_directory(parent, repository)
        except NotStarted as exc:
            problem = f"it was not asked: {exc.reason}"
        else:
            try:
                version, problem = _version(executable, neutral, dict(environment))
            finally:
                with contextlib.suppress(OSError):
                    neutral.rmdir()
    return ClientInputs(
        str(executable),
        identity,
        version,
        problem,
        checked,
        present,
        environment,
        dropped,
        env_problems,
        str(parent),
        workdir_problem,
    )


def _version(
    executable: Path, cwd: Path, env: dict[str, str]
) -> tuple[str | None, str | None]:
    try:
        done = subprocess.run(  # nosec B603 - the resolved client, fixed arguments
            [str(executable), "--version"],
            capture_output=True,
            timeout=VERSION_TIMEOUT_SECONDS,
            check=False,
            stdin=subprocess.DEVNULL,
            cwd=cwd,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"it could not be asked: {exc}"
    words = done.stdout.decode("utf-8", "replace").split()
    if done.returncode != 0 or not words:
        return None, f"it answered --version with exit status {done.returncode}"
    return words[0][:40], None


# --- the launch lock ---------------------------------------------------------------


def _lock_identity(fd: int) -> str:
    info = os.fstat(fd)
    return f"device {info.st_dev} inode {info.st_ino}"


def acquire_lock(launch_dir: Path) -> tuple[int, str]:
    """The launch's lock, taken; its descriptor and its file's identity.

    Taken before the reservation and held until the outcome is recorded; the
    client process inherits the descriptor, so the lock stays held while it, or a
    descendant that keeps it, runs, even after this adapter is gone. A lock that
    is held already means another adapter has this launch: nothing is started.
    """
    try:
        fd = os.open(
            launch_dir / LOCK_FILE,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
    except OSError as exc:
        raise refusal(
            "coordinate.launch_unwritable",
            f"the launch lock in {launch_dir} cannot be opened: {exc}",
        ) from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise refusal(
                "coordinate.launch_unwritable", "the launch lock is not a file"
            )
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise refusal(
            "coordinate.launch_active",
            "the lock of this frozen launch is held: another adapter, or a client "
            "process it started, is running it; nothing was written or started",
        ) from exc
    except BaseException:
        os.close(fd)
        raise
    return fd, _lock_identity(fd)


def group_running(process: int | None) -> bool:
    """Whether a process of the group the client led may still exist.

    The client is the leader of its own process group, so the group's id is its
    process id. Only a definite answer that no process has that group id rules it
    out; a group id that was reused since is reported as running (conservative).
    """
    if process is None:
        return False
    try:
        os.killpg(process, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


@contextlib.contextmanager
def probe_lock(
    launch_dir: Path | None, process: int | None = None
) -> Iterator[LockEvidence]:
    """What the launch lock establishes now, held for the duration when free.

    Never creates the file. Free means this probe took the lock, so no process
    held it: not the adapter, not the client, not a descendant that kept the
    inherited descriptor. With ``process`` (the client's recorded process id) it
    also says whether a process of the client's process group still exists.
    """
    if launch_dir is None:
        yield LockEvidence(None, False, "the run records no launch directory")
        return
    try:
        fd = os.open(launch_dir / LOCK_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        yield LockEvidence(
            None, False, f"the launch lock cannot be opened: {exc.strerror}"
        )
        return
    try:
        identity = _lock_identity(fd)
        running = group_running(process)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield LockEvidence(identity, False, None, running)
        except OSError as exc:
            yield LockEvidence(
                identity, False, f"the lock cannot be taken: {exc}", running
            )
        else:
            yield LockEvidence(identity, True, None, running)
    finally:
        os.close(fd)


# --- the one process ---------------------------------------------------------------


class _Sink:
    """One output stream: the first bytes kept, all of them hashed."""

    def __init__(self, keep: int) -> None:
        self.keep = keep
        self.kept = bytearray()
        self.total = 0
        self.digest = hashlib.sha256()

    def add(self, chunk: bytes) -> None:
        self.digest.update(chunk)
        self.total += len(chunk)
        room = self.keep - len(self.kept)
        if room > 0:
            self.kept += chunk[:room]


def _prespawn(
    executable: Path,
    descriptor: Descriptor,
    packet: bytes,
    inputs: ClientInputs,
    repository: Path,
) -> list[str]:
    """The checks made immediately before the start, against what was confirmed."""
    problems = coordinate.route_problems(descriptor)
    if (
        hashlib.sha256(packet).hexdigest() != descriptor.packet_sha256
        or len(packet) != descriptor.packet_bytes
    ):
        problems.append(
            "the packet about to be delivered is not the one the descriptor names"
        )
    try:
        identity = file_identity(executable)
    except OSError as exc:
        identity = f"unreadable ({exc.strerror})"
    if str(executable) != inputs.executable or identity != inputs.identity:
        problems.append(
            f"the client program is another file than the one confirmed ({identity}, "
            f"confirmed {inputs.identity})"
        )
    environment, _, env_problems = derive_environment(repository)
    if environment != inputs.environment or env_problems:
        problems.append(
            "the environment derived for the client changed since the preview"
        )
    return problems


def run_client(
    *,
    executable: Path,
    descriptor: Descriptor,
    packet: bytes,
    inputs: ClientInputs,
    repository: Path,
    lock_fd: int,
    on_started: Callable[[int], None],
    run_seconds: float | None = None,
    drain_seconds: float | None = None,
) -> ProcessEvidence:
    """Start the one client process, deliver the packet, and capture its end.

    Immediately before the start the descriptor must name the qualified route,
    the packet must be the descriptor's, the program the confirmed file, the
    environment the confirmed one and the working directory new and neutral;
    otherwise nothing is started and :class:`NotStarted` says why. ``on_started``
    is called with the process id once it exists (the CLI records the start) and
    must not raise: the evidence of the process's end is what the launch needs.
    """
    problems = _prespawn(executable, descriptor, packet, inputs, repository)
    if problems:
        raise NotStarted("; ".join(problems))
    workdir = neutral_directory(Path(inputs.workdir_parent), repository)
    try:
        argv = coordinate.arguments(str(executable), descriptor)
        try:
            process = subprocess.Popen(  # nosec B603 - the resolved client, fixed arguments
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=workdir,
                env=dict(inputs.environment),
                start_new_session=True,  # its own session and process group, owned here
                close_fds=True,
                pass_fds=(lock_fd,),
            )
        except OSError as exc:
            raise NotStarted(f"the system did not start the client: {exc}") from exc
        # The caller records the start; it reports its own refusals and does not
        # raise them, so the process is always seen to its end here. An
        # interruption leaves the process running, holding the launch lock, and
        # the launch pending.
        on_started(process.pid)
        return _capture(
            process,
            packet,
            coordinate.RUN_SECONDS if run_seconds is None else run_seconds,
            DRAIN_SECONDS if drain_seconds is None else drain_seconds,
        )
    finally:
        with contextlib.suppress(OSError):
            workdir.rmdir()  # only if the client left nothing in it


def _killpg(pgid: int, sig: int) -> None:
    with contextlib.suppress(OSError):
        os.killpg(pgid, sig)


def _capture(
    process: subprocess.Popen[bytes],
    packet: bytes,
    run_seconds: float,
    drain_seconds: float,
) -> ProcessEvidence:
    """Deliver, read and await the process in one loop, each wait bounded.

    At the time bound the group is asked to end, and then ended; after the leader
    has ended, what is left of the group is ended once the pipes stay open beyond
    the drain bound; and a pipe still held after that (by a process that left the
    group) is no longer read, so the capture is incomplete and the end is not
    established. Nothing here waits without a bound.
    """
    assert process.stdin is not None  # nosec B101
    assert process.stdout is not None  # nosec B101
    assert process.stderr is not None  # nosec B101
    pgid = process.pid
    out = _Sink(coordinate.STDOUT_CAPTURE_BYTES)
    err = _Sink(_STDERR_KEEP)
    sinks = {process.stdout.fileno(): out, process.stderr.fileno(): err}
    input_fd = process.stdin.fileno()
    stdin_fd: int | None = input_fd
    for fd in (*sinks, input_fd):
        os.set_blocking(fd, False)
    selector = selectors.DefaultSelector()
    for fd in sinks:
        selector.register(fd, selectors.EVENT_READ)
    digest = hashlib.sha256()
    delivered = 0
    delivery_error: str | None = None
    if packet:
        selector.register(input_fd, selectors.EVENT_WRITE)
    else:
        process.stdin.close()
        stdin_fd = None
    view = memoryview(packet)
    started = time.monotonic()
    timed_out = False
    killed_at: float | None = None
    leader_ended_at: float | None = None
    group_ended_at: float | None = None
    capture_complete = True
    note: str | None = None
    open_reads = set(sinks)

    def close_stdin() -> None:
        nonlocal stdin_fd
        if stdin_fd is not None:
            with contextlib.suppress(KeyError, ValueError):
                selector.unregister(stdin_fd)
            with contextlib.suppress(OSError):
                process.stdin.close()  # type: ignore[union-attr]
            stdin_fd = None

    try:
        while open_reads or stdin_fd is not None:
            now = time.monotonic()
            if not timed_out and now - started >= run_seconds:
                timed_out = True
                killed_at = now
                _killpg(pgid, signal.SIGTERM)
            if killed_at is not None and now - killed_at >= KILL_GRACE_SECONDS:
                _killpg(pgid, signal.SIGKILL)
                killed_at = None
                group_ended_at = group_ended_at or now
            if leader_ended_at is None and process.poll() is not None:
                leader_ended_at = now
                close_stdin()
            if (
                leader_ended_at is not None
                and group_ended_at is None
                and now - leader_ended_at >= drain_seconds
            ):
                # A descendant still holds a pipe: the group is the adapter's own,
                # so what is left of it is ended, and the pipes close.
                _killpg(pgid, signal.SIGKILL)
                group_ended_at = now
            if group_ended_at is not None and now - group_ended_at >= drain_seconds:
                capture_complete = False
                note = (
                    "after the process and its group had ended, a pipe was still "
                    "held open, by a process that had left the group, beyond the "
                    f"adapter's bound of {drain_seconds:g} seconds"
                )
                break
            for key, _ in selector.select(timeout=0.1):
                fd = int(key.fd)
                if fd == stdin_fd:
                    try:
                        written = os.write(fd, view[delivered : delivered + _CHUNK])
                    except BlockingIOError:
                        continue
                    except OSError as exc:
                        delivery_error = f"the process stopped reading its input: {exc}"
                        close_stdin()
                        continue
                    digest.update(view[delivered : delivered + written])
                    delivered += written
                    if delivered >= len(view):
                        close_stdin()
                    continue
                try:
                    chunk = os.read(fd, _CHUNK)
                except BlockingIOError:
                    continue
                except OSError:
                    chunk = b""
                if chunk:
                    sinks[fd].add(chunk)
                else:
                    selector.unregister(fd)
                    open_reads.discard(fd)
    finally:
        close_stdin()
        selector.close()
        for stream in (process.stdout, process.stderr):
            with contextlib.suppress(OSError):
                stream.close()
    code = _reap(process, pgid, drain_seconds)
    return ProcessEvidence(
        pid=process.pid,
        exit_status=code if code is not None and code >= 0 else None,
        signal=-code if code is not None and code < 0 else None,
        stdout=bytes(out.kept),
        stdout_total=out.total,
        stdout_sha256=out.digest.hexdigest(),
        stderr_total=err.total,
        stderr_sha256=err.digest.hexdigest(),
        delivered=delivered,
        delivered_sha256=digest.hexdigest(),
        delivery_error=delivery_error,
        capture_complete=capture_complete,
        timed_out=timed_out,
        note=note,
    )


def _reap(
    process: subprocess.Popen[bytes], pgid: int, drain_seconds: float
) -> int | None:
    """The leader's exit code once reaped, or ``None`` when it could not be."""
    for attempt in range(2):
        try:
            return process.wait(timeout=drain_seconds)
        except subprocess.TimeoutExpired:
            if attempt == 0:
                _killpg(pgid, signal.SIGKILL)
    return None


# --- the evidence preserved when the ledger could not record it ---------------------


def preserve_evidence(
    launch_dir: Path, *, key_id: str, run: int, descriptor: Descriptor,
    evidence: ProcessEvidence,
) -> Path:  # fmt: skip
    """Write the completion evidence beside the frozen launch, for recovery.

    Used when the ledger could not record it: a new private file in the launch
    directory, exclusively created and flushed, which ``omnitient review
    coordinate reconcile --evidence`` decides and records once the launch lock
    shows that no process of the launch runs. Its standard output is the part the
    adapter kept (at most :data:`omnitient.coordinate.STDOUT_CAPTURE_BYTES`).
    """
    path = launch_dir / coordinate.evidence_file_name(run)
    data = coordinate.evidence_text(
        key_id=key_id,
        run=run,
        descriptor=descriptor,
        evidence=evidence,
        stdout_b64=base64.b64encode(evidence.stdout).decode("ascii"),
    ).encode("ascii")
    fd = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return path


def preserve_not_started(
    launch_dir: Path, *, key_id: str, run: int, descriptor: Descriptor, reason: str
) -> Path:
    """Write the proof that no process was started beside the frozen launch.

    Used when the ledger could not record the reservation as failed after a check
    immediately before the start refused, or the system refused to create the
    process: a new private file, exclusively created and flushed, which
    ``omnitient review coordinate reconcile --evidence`` records once the launch
    lock shows that the adapter is gone. Without it, the reservation could not be
    told from a launch whose start and capture were lost, and would stay pending.
    """
    path = launch_dir / coordinate.not_started_file_name(run)
    data = coordinate.not_started_text(
        key_id=key_id, run=run, descriptor=descriptor, reason=reason
    ).encode("ascii")
    fd = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return path
