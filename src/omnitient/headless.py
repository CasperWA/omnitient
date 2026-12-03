# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""The execution adapter of the coordinated review protocol.

It starts exactly one headless client process, as decision D3 qualified it
(docs/review-coordinate-contract.md), and owns it: the process is the leader of
its own process group and session, it is given a new empty working directory and
only the environment variables :data:`omnitient.coordinate.ENVIRONMENT` names,
the frozen packet is written to its standard input and hashed as it is written,
and its standard output and standard error are captured, bounded and hashed in
full, together with how it ended. The result is a
:class:`omnitient.coordinate.ProcessEvidence`, which only this module makes.

It decides nothing. It does not read the ledger or the repository; the CLI
records the reservation before it calls :func:`run_client` and records what
:func:`omnitient.coordinate.decide` makes of the evidence afterwards. If this
process is interrupted, the evidence is lost with it, and the launch stays
pending: nothing here, and no command, resumes the model call to find out.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import signal
import stat
import subprocess  # nosec B404 - one fixed argument vector, never a shell
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import IO

from omnitient import coordinate, gitref
from omnitient.coordinate import ProcessEvidence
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
VERSION_TIMEOUT_SECONDS = 30
# How long the adapter waits for the output pipes to close after the process
# ended, before it ends what is left of its process group.
DRAIN_SECONDS = 5.0
_CHUNK = 65_536


def resolve_client(given: Path | None, repository: Path) -> Path:
    """The client program, by its real path, if only its owner and root can change it.

    Without ``given`` it is the first ``claude`` on the caller's ``PATH``. A
    program inside the repository under review, or one that others can change,
    is refused, as the Git program is (:func:`omnitient.gitref.trusted_git`).
    """
    if given is None:
        found = None
        for entry in os.environ.get("PATH", "").split(os.pathsep):
            if (
                entry
                and Path(entry).is_absolute()
                and (Path(entry) / "claude").exists()
            ):
                found = Path(entry) / "claude"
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
    if real == root or root in real.parents:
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


def environment() -> dict[str, str]:
    """The only environment the client process is given."""
    return {
        name: os.environ[name] for name in coordinate.ENVIRONMENT if name in os.environ
    }


def client_inputs(executable: Path) -> coordinate.ClientInputs:
    """The client's version and the managed policy sources present, now."""
    checked = tuple(str(MANAGED_POLICY_ROOT / name) for name in MANAGED_POLICY_NAMES)
    present = tuple(path for path in checked if os.path.lexists(path))
    version: str | None = None
    problem: str | None = None
    with tempfile.TemporaryDirectory(prefix="omnitient-client-") as neutral:
        try:
            done = subprocess.run(  # nosec B603 - the resolved client, fixed arguments
                [str(executable), "--version"],
                capture_output=True,
                timeout=VERSION_TIMEOUT_SECONDS,
                check=False,
                stdin=subprocess.DEVNULL,
                cwd=neutral,
                env=environment(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            problem = f"it could not be asked: {exc}"
        else:
            words = done.stdout.decode("utf-8", "replace").split()
            if done.returncode != 0 or not words:
                problem = f"it answered --version with exit status {done.returncode}"
            else:
                version = words[0][:40]
    return coordinate.ClientInputs(str(executable), version, problem, checked, present)


class _Sink:
    """One output stream, read whole: the first bytes kept, all of them hashed."""

    def __init__(self, keep: int) -> None:
        self.keep = keep
        self.kept = bytearray()
        self.total = 0
        self.digest = hashlib.sha256()

    def drain(self, stream: IO[bytes]) -> None:
        with contextlib.suppress(OSError, ValueError):
            while chunk := stream.read(_CHUNK):
                self.digest.update(chunk)
                self.total += len(chunk)
                room = self.keep - len(self.kept)
                if room > 0:
                    self.kept += chunk[:room]


class _Delivery:
    """The packet written to standard input, and exactly what was written."""

    def __init__(self, packet: bytes) -> None:
        self.packet = packet
        self.delivered = 0
        self.digest = hashlib.sha256()
        self.error: str | None = None

    def write(self, stream: IO[bytes]) -> None:
        view = memoryview(self.packet)
        try:
            while self.delivered < len(view):
                chunk = view[self.delivered : self.delivered + _CHUNK]
                written = stream.write(chunk)
                count = len(chunk) if written is None else written
                self.digest.update(chunk[:count])
                self.delivered += count
            stream.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            self.error = f"the process stopped reading its input: {exc}"
        finally:
            with contextlib.suppress(OSError, ValueError):
                stream.close()


def neutral_directory() -> Path:
    """A new, empty, private working directory outside every repository."""
    path = Path(tempfile.mkdtemp(prefix="omnitient-review-"))
    if any(path.iterdir()) or stat.S_IMODE(path.stat().st_mode) != 0o700:
        raise refusal("coordinate.workdir", "the new working directory is not private")
    return path


def run_client(
    argv: list[str],
    *,
    packet: bytes,
    expected_sha256: str,
    on_started: Callable[[int], None],
) -> ProcessEvidence:
    """Start the one client process, deliver the packet, and capture its end.

    The packet's digest is compared with the descriptor's before anything is
    started: a changed buffer starts nothing. ``on_started`` is called with the
    process id once it exists (the CLI records the start) and must not raise:
    the evidence of the process's end is what the launch needs.
    """
    if hashlib.sha256(packet).hexdigest() != expected_sha256:
        raise refusal(
            "coordinate.packet_changed",
            "the packet about to be delivered is not the one the descriptor names; "
            "nothing was started",
        )
    workdir = neutral_directory()
    try:
        return _run(argv, packet, workdir, on_started)
    finally:
        with contextlib.suppress(OSError):
            workdir.rmdir()  # only if the client left nothing in it


def _run(
    argv: list[str], packet: bytes, workdir: Path, on_started: Callable[[int], None]
) -> ProcessEvidence:
    process = subprocess.Popen(  # nosec B603 - the resolved client, fixed arguments
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=workdir,
        env=environment(),
        start_new_session=True,  # its own session and process group, owned here
        close_fds=True,
    )
    if process.stdin is None or process.stdout is None or process.stderr is None:
        raise refusal("coordinate.spawn_failed", "the client's pipes were not opened")
    out = _Sink(coordinate.STDOUT_CAPTURE_BYTES)
    err = _Sink(65_536)
    delivery = _Delivery(packet)
    threads = [
        threading.Thread(target=delivery.write, args=(process.stdin,), daemon=True),
        threading.Thread(target=out.drain, args=(process.stdout,), daemon=True),
        threading.Thread(target=err.drain, args=(process.stderr,), daemon=True),
    ]
    for thread in threads:
        thread.start()
    # The caller records the start; it reports its own refusals and does not
    # raise them, so the process is always seen to its end here. An interruption
    # (KeyboardInterrupt) leaves the process running and the launch pending.
    on_started(process.pid)
    code = process.wait()
    for thread in threads:
        thread.join(DRAIN_SECONDS)
    if any(thread.is_alive() for thread in threads):
        # A descendant still holds a pipe: the group is the adapter's own, so what
        # is left of it is ended, and the pipes close.
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        for thread in threads:
            thread.join()
    for stream in (process.stdout, process.stderr):
        with contextlib.suppress(OSError):
            stream.close()
    return ProcessEvidence(
        pid=process.pid,
        exit_status=code if code >= 0 else None,
        signal=-code if code < 0 else None,
        stdout=bytes(out.kept),
        stdout_total=out.total,
        stdout_sha256=out.digest.hexdigest(),
        stderr_total=err.total,
        stderr_sha256=err.digest.hexdigest(),
        delivered=delivery.delivered,
        delivered_sha256=delivery.digest.hexdigest(),
        delivery_error=delivery.error,
    )
