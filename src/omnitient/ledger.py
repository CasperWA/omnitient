# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""The durable ledger of dispatch records (docs/review-dispatch-contract.md).

One directory, chosen by the owner and kept outside the checkout, holds one
file per run, ``KEY_ID.run-NN.json``, with the mode 0600; the directory has the
mode 0700. Records are never deleted or rewritten except by the allowed
transitions of :mod:`omnitient.dispatch`, and a new run is a new file, so an
earlier record is kept.

Every change is made under an exclusive lock on a ``.lock`` file in the
directory, so two sessions that act at once cannot both start a run: the second
finds the first's record. A record is written whole to a temporary file, flushed,
and only then given its final name, exclusively for a new run and by replacement
(and only when it still holds the bytes that were read) for a change, so an
interruption leaves either the earlier record or the complete new one and never a
partial file under a record's name. A temporary file that an interruption left
behind is removed the next time the ledger is locked, which is safe because a
temporary file exists only while its writer holds the lock.

The ledger is trusted only as far as the current user: the directory is private
to that user and each record is checked for consistency when it is read, but
nothing authenticates a record, and a process running as the same user can write
or replace one. The records show what the coordinator wrote, not that nobody else
did.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import re
import secrets
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from omnitient import dispatch
from omnitient.dispatch import Record
from omnitient.errors import OmnitientError, refusal

LOCK_NAME = ".lock"
TEMP_PREFIX = ".tmp-"
_FLAGS = os.O_CLOEXEC | os.O_NOFOLLOW
_RECORD_NAME = re.compile(r"^([0-9a-f]{64})\.run-(\d\d)\.json$")
# The name _write_new gives: the prefix, the writer's process id, 16 hexadecimal
# digits and the record's final name. Nothing else is the ledger's to remove.
_TEMP_NAME = re.compile(
    rf"^{re.escape(TEMP_PREFIX)}\d+-[0-9a-f]{{16}}-[0-9a-f]{{64}}\.run-\d\d\.json$"
)


def _unsafe(path: Path, why: str) -> OmnitientError:
    return refusal(
        "dispatch.ledger_unusable",
        f"the ledger directory {path} cannot be used: {why}. It must be a "
        "directory the current user owns that no one else can read or write, "
        "outside the checkout",
    )


def _open_directory(path: Path, *, create: bool) -> int | None:
    """The directory as a descriptor, checked; ``None`` if absent and not created."""
    if create:
        try:
            path.mkdir(mode=0o700)
            path.chmod(0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise _unsafe(path, exc.strerror or "cannot create it") from exc
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | _FLAGS)
    except FileNotFoundError:
        if create:
            raise
        return None
    except OSError as exc:
        raise _unsafe(path, exc.strerror or "cannot open it") from exc
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        os.close(fd)
        raise _unsafe(path, "it is not private to the current user")
    return fd


def _read(dir_fd: int, name: str) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | _FLAGS, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise refusal("dispatch.record_invalid", f"{name} is not a regular file")
        handle = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        return handle.read(dispatch.MAX_RECORD_BYTES + 1)


# What a ledger that does not exist is called where a confirmation names the
# ledger directory it was given for.
ABSENT = "absent"


def _identity_of(info: os.stat_result) -> str:
    return f"device {info.st_dev} inode {info.st_ino}"


def identity(path: Path) -> str:
    """The identity of the ledger directory: its device and inode, or ``absent``.

    It tells a directory from another that replaced it at the same path (moved,
    renamed, restored from a copy or made anew), which the records alone cannot
    when the new directory holds the same or no records (adversarial T-3). It is
    no fingerprint of the contents, and a file system can give a new directory
    the inode of one that was removed, so it shows a replacement only when the
    two differ; a reused inode is not detected.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ABSENT
    except OSError as exc:
        raise _unsafe(path, exc.strerror or "cannot read it") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise _unsafe(path, "it is not a directory")
    return _identity_of(info)


def run_name(key_id: str, run: int) -> str:
    return f"{key_id}.run-{run:02d}.json"


def _runs(dir_fd: int, key_id: str) -> list[tuple[Record, bytes]]:
    pattern = re.compile(rf"^{re.escape(key_id)}\.run-(\d\d)\.json$")
    found: list[tuple[Record, bytes]] = []
    for name in sorted(os.listdir(dir_fd)):
        match = pattern.fullmatch(name)
        if match is None:
            continue
        raw = _read(dir_fd, name)
        record = dispatch.parse_record(raw)
        if record.key_id != key_id or record.run != int(match.group(1)):
            raise refusal(
                "dispatch.record_invalid",
                f"{name} holds another key or run than its name says",
            )
        found.append((record, raw))
    gap = _gap(key_id, [r.run for r, _ in found])
    if gap is not None:
        raise refusal("dispatch.record_invalid", f"{gap}. {RESTORE_ADVICE}")
    return found


def read_runs(path: Path, key_id: str) -> list[Record]:
    """The runs recorded for a key, oldest first; none if the ledger is absent.

    Takes no lock and changes nothing, so the owner's preview can read it.
    """
    dir_fd = _open_directory(path, create=False)
    if dir_fd is None:
        return []
    try:
        return [record for record, _ in _runs(dir_fd, key_id)]
    finally:
        os.close(dir_fd)


def _why(exc: BaseException) -> str:
    """A reason for a record that could not be read, in one line of plain text."""
    # ValueError covers a record the parser did not expect to fail on.
    if isinstance(exc, OmnitientError):
        return "; ".join(d.message for d in exc.diagnostics)
    return (exc.strerror if isinstance(exc, OSError) else None) or str(exc)


def _try_record(
    dir_fd: int, name: str, key_id: str, run: int
) -> tuple[Record | None, str | None]:
    """One record by its name: the record, or the problem with it, never a raise."""
    try:
        record = dispatch.parse_record(_read(dir_fd, name))
    except (OmnitientError, OSError, ValueError) as exc:
        return None, f"{name}: {_why(exc)}"
    if record.key_id != key_id or record.run != run:
        return None, f"{name}: holds another key or run than its name says"
    return record, None


def _exact(dir_fd: int, key_id: str, run: int) -> Record:
    """Exactly one run, read and checked alone.

    Nothing else of the ledger is read, so a damaged record of another run, or a
    gap beside it, cannot keep a healthy run from being shown or finished. Only
    this run's own damage is refused.
    """
    name = run_name(key_id, run)
    try:
        raw = _read(dir_fd, name)
    except FileNotFoundError as exc:
        raise refusal(
            "dispatch.run_missing",
            f"no run {run} is recorded for that key in the ledger",
        ) from exc
    record = dispatch.parse_record(raw)
    if record.key_id != key_id or record.run != run:
        raise refusal(
            "dispatch.record_invalid",
            f"{name} holds another key or run than its name says",
        )
    return record


def _siblings(
    dir_fd: int, key_id: str, run: int | None
) -> tuple[list[Record], list[str]]:
    """The runs of a key other than ``run`` that can be read, and the problems.

    A record that cannot be read, and a gap in the numbering, are returned as
    problems and never dropped, so the damage stays visible without ending the
    command that asked. Used where a healthy run is shown or finished; a command
    that launches reads the whole key and refuses on any of them instead.
    """
    pattern = re.compile(rf"^{re.escape(key_id)}\.run-(\d\d)\.json$")
    found: list[Record] = []
    problems: list[str] = []
    numbers: list[int] = []
    for name in sorted(os.listdir(dir_fd)):
        match = pattern.fullmatch(name)
        if match is None:
            continue
        number = int(match.group(1))
        numbers.append(number)
        if number == run:
            continue
        record, problem = _try_record(dir_fd, name, key_id, number)
        if record is not None:
            found.append(record)
        if problem is not None:
            problems.append(problem)
    gap = _gap(key_id, numbers)
    if gap is not None:
        problems.append(gap)
    return found, problems


# Every problem of a numbering gap starts with this, so a gap (a record that was
# written and is missing) is told apart from a record that is there and cannot be
# read, and each is given its own advice (review F-5).
GAP_PREFIX = "numbering gap: "

# What the ledger cannot see (adversarial T-2). A run is numbered from 1 with no
# gap, so a missing record is seen only while a later run of the same key is
# still recorded; the ledger keeps no count or reservation of its own.
UNDETECTED_LOSSES = (
    "what this listing cannot detect: the loss of a key's newest record (or of "
    "several newest records), the loss of every record of a key, an emptied or "
    "replaced ledger directory, and a record replaced by an earlier copy of "
    "itself. Each leaves a numbering without a gap, so a run that may still be "
    "active is then not listed; only independent evidence (the runtime's own "
    "record of its agents) shows it"
)


RESTORE_ADVICE = (
    "Restore each missing record from a copy, as its owner; never remove or "
    "renumber other records to close the gap, and if a record cannot be restored, "
    "follow docs/review-dispatch-contract.md section 4.5"
)


def is_gap(problem: str) -> bool:
    """Whether a problem of a ledger scan is a numbering gap."""
    return problem.startswith(GAP_PREFIX)


def _runs_text(numbers: list[int]) -> str:
    return ", ".join(f"{n:02d}" for n in numbers)


def _gap(key_id: str, numbers: list[int]) -> str | None:
    """The problem of a key whose runs are not numbered 1 to N, if they are not.

    It names the run numbers that are missing (and any number outside 1 to
    :data:`dispatch.MAX_RUNS`), and the records that are there.
    """
    if numbers == list(range(1, len(numbers) + 1)):
        return None
    present = sorted(set(numbers))
    missing = [n for n in range(1, max(present) + 1) if n not in present]
    outside = [n for n in present if not 1 <= n <= dispatch.MAX_RUNS]
    parts = []
    if missing:
        parts.append(
            f"run {_runs_text(missing)} is missing"
            if len(missing) == 1
            else f"runs {_runs_text(missing)} are missing"
        )
    if outside:
        parts.append(f"run {_runs_text(outside)} is outside the numbering 01 to 99")
    there = (
        f"the record of run {_runs_text(present)} is there"
        if len(present) == 1
        else f"the records of runs {_runs_text(present)} are there"
    )
    return (
        f"{GAP_PREFIX}under {key_id}, {' and '.join(parts)}, while {there}; a "
        "missing record was written and then lost, and it could be a run that is "
        "still active"
    )


def _all_runs(dir_fd: int) -> tuple[list[Record], list[str]]:
    """Every record of the ledger that can be read, and what could not be.

    One unreadable record must not hide the others, because a run that may still
    be active is found through this: the problems are returned, never dropped. A
    gap in the numbering of any key the ledger holds is a problem too, because the
    missing record could be a run that is still active, under a request key that
    is no longer the one a new preparation gives (the checkout moved).
    """
    found: list[Record] = []
    problems: list[str] = []
    numbers: dict[str, list[int]] = {}
    for name in sorted(os.listdir(dir_fd)):
        match = _RECORD_NAME.fullmatch(name)
        if match is None:
            continue
        numbers.setdefault(match.group(1), []).append(int(match.group(2)))
        # One damaged record is listed as a problem and never ends the listing.
        record, problem = _try_record(dir_fd, name, match.group(1), int(match.group(2)))
        if record is not None:
            found.append(record)
        if problem is not None:
            problems.append(problem)
    for key_id, runs in numbers.items():
        gap = _gap(key_id, runs)
        if gap is not None:
            problems.append(gap)
    return found, problems


def read_run(path: Path, key_id: str, run: int) -> tuple[Record, list[str]]:
    """One run by its exact key and number, and the problems of its siblings.

    Takes no lock and changes nothing. A damaged sibling is returned as a problem
    beside the run, and does not keep a healthy run from being read.
    """
    dir_fd = _open_directory(path, create=False)
    if dir_fd is None:
        raise refusal(
            "dispatch.run_missing",
            f"no run {run} is recorded for that key in the ledger",
        )
    try:
        return _exact(dir_fd, key_id, run), _siblings(dir_fd, key_id, run)[1]
    finally:
        os.close(dir_fd)


def read_key(path: Path, key_id: str) -> tuple[list[Record], list[str]]:
    """The runs of a key that can be read, oldest first, and what could not be.

    Takes no lock and changes nothing; for showing, where damage stays visible
    and does not hide a healthy run. Not for deciding that a new run may start.
    """
    dir_fd = _open_directory(path, create=False)
    if dir_fd is None:
        return [], []
    try:
        records, problems = _siblings(dir_fd, key_id, None)
        return sorted(records, key=lambda r: r.run), problems
    finally:
        os.close(dir_fd)


def read_all(path: Path) -> tuple[list[Record], list[str]]:
    """Every readable record of the ledger and the problems; nothing if absent.

    Takes no lock and changes nothing, so the owner's recovery can read it.
    """
    dir_fd = _open_directory(path, create=False)
    if dir_fd is None:
        return [], []
    try:
        return _all_runs(dir_fd)
    finally:
        os.close(dir_fd)


# What a file system without hard links answers to ``link``.
_NO_HARD_LINKS = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV})


def _exists(dir_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _write_new(dir_fd: int, name: str, data: bytes) -> str:
    """A complete, flushed temporary file with the given bytes; its name."""
    temp = f"{TEMP_PREFIX}{os.getpid()}-{secrets.token_hex(8)}-{name}"
    fd = os.open(
        temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, dir_fd=dir_fd
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp, dir_fd=dir_fd)
        raise
    return temp


class Ledger:
    """An open ledger directory, locked for the changes of one command."""

    def __init__(self, dir_fd: int) -> None:
        self._fd = dir_fd

    def runs(self, key_id: str) -> list[Record]:
        return [record for record, _ in _runs(self._fd, key_id)]

    def run(self, key_id: str, run: int) -> Record:
        """Exactly this run, read alone (see :func:`_exact`)."""
        return _exact(self._fd, key_id, run)

    def siblings(self, key_id: str, run: int) -> tuple[list[Record], list[str]]:
        """The other runs of the key that can be read, and the problems."""
        return _siblings(self._fd, key_id, run)

    def everything(self) -> tuple[list[Record], list[str]]:
        """Every readable record of every key, and what could not be read."""
        return _all_runs(self._fd)

    def identity(self) -> str:
        """The identity of the directory that is locked (:func:`identity`)."""
        return _identity_of(os.fstat(self._fd))

    def create(self, record: Record) -> str:
        """Write a new run exclusively; the name is returned.

        The bytes are written and flushed under a temporary name and linked to the
        final name, which fails if the name is taken, so the final name never
        holds a partial record, and an interruption leaves nothing that blocks
        the run's name.
        """
        name = run_name(record.key_id, record.run)
        data = dispatch.dumps_record(record)  # refused before anything is written
        temp = _write_new(self._fd, name, data)
        try:
            try:
                os.link(temp, name, src_dir_fd=self._fd, dst_dir_fd=self._fd)
            except OSError as exc:
                if exc.errno not in _NO_HARD_LINKS:
                    raise
                # A file system without hard links: the lock already keeps every
                # cooperating writer out, so look, and then rename.
                if _exists(self._fd, name):
                    raise FileExistsError(name) from exc
                os.replace(temp, name, src_dir_fd=self._fd, dst_dir_fd=self._fd)
        except FileExistsError as exc:
            raise refusal(
                "dispatch.run_exists",
                f"run {record.run:02d} of this review is already recorded, so "
                "another session started it first; nothing was written",
            ) from exc
        finally:
            with contextlib.suppress(OSError):
                os.unlink(temp, dir_fd=self._fd)
        os.fsync(self._fd)
        return name

    def replace(self, before: Record, after: Record) -> None:
        """Replace a run's file, only if it still holds the bytes of ``before``."""
        if (before.key_id, before.run) != (after.key_id, after.run):
            raise refusal("dispatch.transition", "a record keeps its key and run")
        name = run_name(before.key_id, before.run)
        if _read(self._fd, name) != dispatch.dumps_record(before):
            raise refusal(
                "dispatch.changed",
                f"{name} changed while this command ran; read it again",
            )
        data = dispatch.dumps_record(after)  # refused before anything is written
        temp = _write_new(self._fd, name, data)
        try:
            os.replace(temp, name, src_dir_fd=self._fd, dst_dir_fd=self._fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp, dir_fd=self._fd)
            raise
        os.fsync(self._fd)


def _remove_leftovers(dir_fd: int) -> None:
    """Remove temporary files that an interrupted writer left behind.

    Only called while the lock is held, and a temporary file exists only while its
    writer holds the lock, so none of these is in use. Only a name of the pattern
    the ledger itself gives its temporary files is removed: the directory is the
    owner's, and a file that merely starts with the prefix is not the ledger's.
    """
    for name in os.listdir(dir_fd):
        if _TEMP_NAME.fullmatch(name):
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=dir_fd)


# How long a command waits for the ledger's lock before it gives up, and how
# often it asks again meanwhile (adversarial T-9).
LOCK_WAIT_SECONDS = 30.0
LOCK_POLL_SECONDS = 0.05


def _acquire(lock: int, path: Path) -> None:
    """The exclusive lock, or a refusal after :data:`LOCK_WAIT_SECONDS`.

    A command that holds the lock while it reads a slow file system or a slow
    checkout, or that stopped without ending, would otherwise keep every other
    command of the ledger waiting without end. Giving up changes nothing: no
    record was read for a decision and none was written, so the run, its handle
    and its baseline stay as recorded and the same command can be asked again.
    """
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise refusal(
                    "dispatch.ledger_busy",
                    f"the lock of the ledger {path} was not obtained within "
                    f"{LOCK_WAIT_SECONDS:g} seconds: another command holds it, and "
                    "it may be slow or stalled. Nothing was decided and nothing was "
                    "written: every run, its handle and its baseline are as "
                    "recorded, and a launch or a result that was refused here was "
                    "not recorded. Ask again with the same arguments later. Never "
                    "remove the lock file or a record to get past this; if it stays "
                    "held, find the command that holds it",
                ) from None
            time.sleep(LOCK_POLL_SECONDS)
        else:
            return


@contextmanager
def locked(path: Path, *, create: bool = False) -> Iterator[Ledger]:
    """The ledger at ``path`` exclusively locked.

    With ``create`` a missing directory is made with the mode 0700. Without it
    a missing ledger is refused, so a mistyped path for a later step does not
    make an empty ledger that would hide the real one. The wait for the lock is
    bounded (:func:`_acquire`).
    """
    dir_fd = _open_directory(path, create=create)
    if dir_fd is None:
        raise refusal(
            "dispatch.ledger_missing",
            f"there is no ledger directory {path}; name the one that holds the run",
        )
    try:
        lock = os.open(LOCK_NAME, os.O_RDWR | os.O_CREAT | _FLAGS, 0o600, dir_fd=dir_fd)
        try:
            _acquire(lock, path)
            _remove_leftovers(dir_fd)
            yield Ledger(dir_fd)
        finally:
            os.close(lock)
    finally:
        os.close(dir_fd)
