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
finds the first's record. A file is created exclusively, and replaced only
when it still holds the bytes that were read.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from omnitient import dispatch
from omnitient.dispatch import Record
from omnitient.errors import OmnitientError, refusal

LOCK_NAME = ".lock"
_FLAGS = os.O_CLOEXEC | os.O_NOFOLLOW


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
    numbers = [r.run for r, _ in found]
    if numbers != list(range(1, len(numbers) + 1)):
        raise refusal(
            "dispatch.record_invalid",
            f"the runs recorded for {key_id} are not numbered 1 to {len(numbers)} "
            "without a gap, so the ledger was changed by hand",
        )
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


class Ledger:
    """An open ledger directory, locked for the changes of one command."""

    def __init__(self, dir_fd: int) -> None:
        self._fd = dir_fd

    def runs(self, key_id: str) -> list[Record]:
        return [record for record, _ in _runs(self._fd, key_id)]

    def create(self, record: Record) -> str:
        """Write a new run exclusively; the name is returned."""
        name = run_name(record.key_id, record.run)
        data = dispatch.dumps_record(record)
        try:
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS,
                0o600,
                dir_fd=self._fd,
            )
        except FileExistsError as exc:
            raise refusal(
                "dispatch.run_exists",
                f"run {record.run:02d} of this review is already recorded, so "
                "another session started it first; nothing was written",
            ) from exc
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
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
        temp = f".tmp-{os.getpid()}-{name}"
        fd = os.open(
            temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, dir_fd=self._fd
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, name, src_dir_fd=self._fd, dst_dir_fd=self._fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp, dir_fd=self._fd)
            raise
        os.fsync(self._fd)


@contextmanager
def locked(path: Path, *, create: bool = False) -> Iterator[Ledger]:
    """The ledger at ``path`` exclusively locked.

    With ``create`` a missing directory is made with the mode 0700. Without it
    a missing ledger is refused, so a mistyped path for a later step does not
    make an empty ledger that would hide the real one.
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
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield Ledger(dir_fd)
        finally:
            os.close(lock)
    finally:
        os.close(dir_fd)
