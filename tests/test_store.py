# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""Persistence: no clobbering, no silent replacement of another update."""

from __future__ import annotations

import errno
import json
import os
import secrets
import stat
import subprocess
import sys
import textwrap
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from conftest import sha
from omnitient import ops, store
from omnitient.errors import OmnitientError
from omnitient.limits import MAX_BUNDLE_OUTPUTS, MAX_PACKAGE_BYTES
from omnitient.model import WorkPackage
from omnitient.serialize import dumps
from omnitient.store import (
    MANIFEST_SCHEMA,
    IncompleteBundleError,
    UnsupportedBundleError,
    check_bundle,
    create_package,
    load_package,
    ordinary_names,
    package_path,
    publish_bundle,
    read_bundle,
    read_bundle_in,
    read_ordinary_bundle,
    update_package,
)


def code_of(info: pytest.ExceptionInfo[OmnitientError]) -> str:
    return info.value.diagnostics[0].code


def test_create_refuses_to_overwrite(tmp_path: Path, package: WorkPackage) -> None:
    path = tmp_path / "new" / "deep" / "work-package.json"
    create_package(path, package)
    assert path.read_bytes() == dumps(package)
    with pytest.raises(OmnitientError) as info:
        create_package(path, replace(package, title="Other"))
    assert code_of(info) == "store.exists"
    assert path.read_bytes() == dumps(package)


def test_directory_argument_means_the_package_file(
    tmp_path: Path, package: WorkPackage
) -> None:
    create_package(tmp_path / "work-package.json", package)
    assert package_path(tmp_path) == tmp_path / "work-package.json"
    assert load_package(tmp_path).package == package


def test_load_diagnoses_missing_oversized_and_invalid(tmp_path: Path) -> None:
    with pytest.raises(OmnitientError) as info:
        load_package(tmp_path / "absent.json")
    assert code_of(info) == "store.unreadable"
    big = tmp_path / "big.json"
    big.write_bytes(b" " * (MAX_PACKAGE_BYTES + 5))
    with pytest.raises(OmnitientError) as info:
        load_package(big)
    assert code_of(info) == "schema.too_large"
    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    with pytest.raises(OmnitientError) as info:
        load_package(bad)
    assert len(info.value.diagnostics) > 1  # all problems at once


def test_load_refuses_a_name_that_is_too_long(tmp_path: Path) -> None:
    too_long = "x" * (os.pathconf(tmp_path, "PC_NAME_MAX") + 1)
    with pytest.raises(OmnitientError) as info:
        load_package(tmp_path / too_long)
    assert code_of(info) == "store.unreadable"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can search a directory of mode 000")
def test_load_refuses_a_package_whose_parent_cannot_be_searched(
    tmp_path: Path, package: WorkPackage
) -> None:
    locked = tmp_path / "locked"
    (locked / "pkg").mkdir(parents=True)
    create_package(locked / "pkg" / "work-package.json", package)
    locked.chmod(0)
    try:
        with pytest.raises(OmnitientError) as info:
            load_package(locked / "pkg")
    finally:
        locked.chmod(0o755)
    assert code_of(info) == "store.unreadable"


@pytest.mark.parametrize("failure", [errno.ENAMETOOLONG, errno.EACCES])
def test_load_refuses_when_the_directory_test_itself_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: int
) -> None:
    """Python before 3.14 lets ``Path.is_dir`` raise these; later versions do not.

    The test makes every version behave like the older one, so it does not
    depend on the interpreter that runs it.
    """

    def raises(*_args: object) -> bool:
        raise OSError(failure, os.strerror(failure))

    monkeypatch.setattr(Path, "is_dir", raises)
    with pytest.raises(OmnitientError) as info:
        load_package(tmp_path / "pkg")
    assert code_of(info) == "store.unreadable"
    assert os.strerror(failure) in info.value.diagnostics[0].message


def test_update_replaces_atomically_and_cleans_up(
    tmp_path: Path, package: WorkPackage
) -> None:
    path = tmp_path / "p.json"
    create_package(path, package)
    loaded = load_package(path)
    update_package(loaded, lambda p: replace(p, title="Updated"))
    assert load_package(path).package.title == "Updated"
    assert sorted(f.name for f in tmp_path.iterdir()) == ["p.json"]


def test_concurrent_edit_is_detected_not_overwritten(
    tmp_path: Path, package: WorkPackage
) -> None:
    path = tmp_path / "p.json"
    create_package(path, package)
    loaded = load_package(path)
    other = replace(package, title="Someone else's edit")
    path.write_bytes(dumps(other))
    with pytest.raises(OmnitientError) as info:
        update_package(loaded, lambda p: replace(p, objective="mine"))
    assert code_of(info) == "store.conflict"
    assert load_package(path).package.title == "Someone else's edit"
    assert not (tmp_path / "p.json.lock").exists()


def test_existing_lock_blocks_update_and_is_left_alone(
    tmp_path: Path, package: WorkPackage
) -> None:
    path = tmp_path / "p.json"
    create_package(path, package)
    lock = tmp_path / "p.json.lock"
    lock.write_text("held", encoding="utf-8")
    with pytest.raises(OmnitientError) as info:
        update_package(load_package(path), lambda p: replace(p, title="X"))
    assert code_of(info) == "store.locked"
    assert lock.read_text(encoding="utf-8") == "held"
    assert load_package(path).package == package


def test_invalid_result_is_never_written(tmp_path: Path, package: WorkPackage) -> None:
    path = tmp_path / "p.json"
    create_package(path, package)
    original = path.read_bytes()
    with pytest.raises(OmnitientError):
        update_package(load_package(path), lambda p: replace(p, project="Not A Slug"))
    assert path.read_bytes() == original
    assert sorted(f.name for f in tmp_path.iterdir()) == ["p.json"]


def test_failed_mutation_leaves_no_lock(tmp_path: Path, package: WorkPackage) -> None:
    path = tmp_path / "p.json"
    create_package(path, package)

    def boom(_pkg: WorkPackage) -> WorkPackage:
        raise ops.refusal("test.boom", "no")

    with pytest.raises(OmnitientError):
        update_package(load_package(path), boom)
    assert not (tmp_path / "p.json.lock").exists()


def manifest_for(files: dict[str, bytes], **extra: Any) -> tuple[str, bytes]:
    body = {
        "schema": MANIFEST_SCHEMA,
        "schema_version": 1,
        "outputs": {name: sha(data) for name, data in files.items()},
        **extra,
    }
    return "h.meta.json", (json.dumps(body, indent=2) + "\n").encode("utf-8")


FILES = {"h.md": b"# one\n", "h.json": b'{"one": 1}\n'}


def publish(directory: Path, files: dict[str, bytes] | None = None, **kw: Any) -> None:
    data = FILES if files is None else files
    publish_bundle(directory, data, manifest_for(data), **{"overwrite": False, **kw})


def listing(directory: Path) -> list[str]:
    return sorted(f.name for f in directory.iterdir())


def test_bundle_never_clobbers_unless_asked(tmp_path: Path) -> None:
    publish(tmp_path)
    assert check_bundle(tmp_path, "h.meta.json") == []
    with pytest.raises(OmnitientError) as info:
        publish(tmp_path, {"h.md": b"two", "h.json": b"{}"})
    assert code_of(info) == "output.exists"
    assert (tmp_path / "h.md").read_bytes() == FILES["h.md"]
    newer = {"h.md": b"three", "h.json": b'{"three": 3}'}
    publish(tmp_path, newer, overwrite=True)
    assert (tmp_path / "h.md").read_bytes() == b"three"
    assert check_bundle(tmp_path, "h.meta.json") == []
    assert listing(tmp_path) == ["h.json", "h.md", "h.meta.json"]


def test_bundle_does_not_follow_a_symlink_when_not_forced(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    (out / "h.md").symlink_to(victim)
    with pytest.raises(OmnitientError):
        publish(out)
    assert victim.read_text(encoding="utf-8") == "keep"
    assert listing(out) == ["h.md"]


def test_bundle_symlink_is_replaced_not_followed_when_forced(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    (out / "h.md").symlink_to(victim)
    publish(out, overwrite=True)
    assert victim.read_text(encoding="utf-8") == "keep"
    assert not (out / "h.md").is_symlink()
    assert check_bundle(out, "h.meta.json") == []


@pytest.fixture
def syscalls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record file creations, replacements and removals by (event, file name).

    Temporary files (``.name.tmp-*``) are left out; they are an implementation
    detail, and the protocol is about the published names.
    """
    events: list[tuple[str, str]] = []
    real_open, real_replace, real_unlink = os.open, os.replace, os.unlink

    def note(event: str, path: Any) -> None:
        name = Path(os.fsdecode(path)).name
        if not name.startswith("."):
            events.append((event, name))

    def spy_open(path: Any, flags: int, *args: Any, **kw: Any) -> int:
        if flags & os.O_CREAT:
            note("create", path)
        return real_open(path, flags, *args, **kw)

    def spy_replace(src: Any, dst: Any, *args: Any, **kw: Any) -> None:
        note("replace", dst)
        real_replace(src, dst, *args, **kw)

    def spy_unlink(path: Any, *args: Any, **kw: Any) -> None:
        note("unlink", path)
        real_unlink(path, *args, **kw)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "replace", spy_replace)
    monkeypatch.setattr(os, "unlink", spy_unlink)
    return events


def test_publication_order_puts_the_manifest_last(
    tmp_path: Path, syscalls: list[tuple[str, str]]
) -> None:
    publish(tmp_path)
    assert syscalls == [
        ("create", "h.md"),
        ("create", "h.json"),
        ("create", "h.meta.json"),
    ]
    syscalls.clear()
    publish(tmp_path, overwrite=True)
    # the old completion marker goes first, so it never blesses half-new data
    assert syscalls == [
        ("unlink", "h.meta.json"),
        ("replace", "h.md"),
        ("replace", "h.json"),
        ("create", "h.meta.json"),
    ]


def compete_on_creating(
    monkeypatch: pytest.MonkeyPatch, name: str, content: bytes
) -> Callable[[], bool]:
    """Another writer publishes ``name`` just before this process creates it."""
    real_open = os.open
    fired: list[bool] = []

    def spy(path: Any, flags: int, *args: Any, **kw: Any) -> int:
        target = Path(os.fsdecode(path))
        if flags & os.O_CREAT and target.name == name and not fired:
            fired.append(True)
            target.write_bytes(content)
        return real_open(path, flags, *args, **kw)

    monkeypatch.setattr(os, "open", spy)
    return lambda: bool(fired)


def test_losing_a_race_for_a_data_file_removes_only_files_it_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "unrelated.txt").write_text("mine", encoding="utf-8")
    fired = compete_on_creating(monkeypatch, "h.json", b"theirs")
    with pytest.raises(OmnitientError) as info:
        publish(tmp_path)
    assert fired()
    assert code_of(info) == "output.exists"
    assert (tmp_path / "h.json").read_bytes() == b"theirs"
    assert listing(tmp_path) == ["h.json", "unrelated.txt"]  # our h.md is gone
    assert (tmp_path / "unrelated.txt").read_text(encoding="utf-8") == "mine"


def test_losing_a_race_for_the_manifest_removes_the_data_it_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = compete_on_creating(monkeypatch, "h.meta.json", b"theirs")
    with pytest.raises(OmnitientError) as info:
        publish(tmp_path)
    assert fired()
    assert code_of(info) == "output.exists"
    assert listing(tmp_path) == ["h.meta.json"]
    assert (tmp_path / "h.meta.json").read_bytes() == b"theirs"


def test_forced_replacement_that_is_interrupted_has_no_completion_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish(tmp_path)
    (tmp_path / "unrelated.txt").write_text("mine", encoding="utf-8")
    real_replace = os.replace

    def interrupted(src: Any, dst: Any, *args: Any, **kw: Any) -> None:
        if Path(os.fsdecode(dst)).name == "h.json":
            raise OSError(28, "No space left on device")
        real_replace(src, dst, *args, **kw)

    monkeypatch.setattr(os, "replace", interrupted)
    with pytest.raises(OmnitientError) as info:
        publish(tmp_path, {"h.md": b"new", "h.json": b"{}"}, overwrite=True)
    assert code_of(info) == "output.unwritable"
    # new data file, old data file, no marker, no stray temporary files
    assert listing(tmp_path) == ["h.json", "h.md", "unrelated.txt"]
    assert (tmp_path / "h.md").read_bytes() == b"new"
    assert (tmp_path / "h.json").read_bytes() == FILES["h.json"]
    assert check_bundle(tmp_path, "h.meta.json") == [
        (
            "the completion manifest h.meta.json does not exist: an earlier "
            "write was interrupted or is still running"
        )
    ]
    assert (tmp_path / "unrelated.txt").read_text(encoding="utf-8") == "mine"


def test_forced_replacement_that_loses_the_manifest_race_deletes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish(tmp_path)
    fired = compete_on_creating(monkeypatch, "h.meta.json", b"theirs")
    with pytest.raises(OmnitientError) as info:
        publish(tmp_path, {"h.md": b"new", "h.json": b"{}"}, overwrite=True)
    assert fired()
    assert code_of(info) == "output.conflict"
    assert listing(tmp_path) == ["h.json", "h.md", "h.meta.json"]
    assert (tmp_path / "h.meta.json").read_bytes() == b"theirs"
    assert check_bundle(tmp_path, "h.meta.json") != []  # a mixed bundle is detectable


def test_a_stray_data_file_without_a_manifest_is_reported_as_interrupted(
    tmp_path: Path,
) -> None:
    (tmp_path / "h.md").write_bytes(b"partial")
    with pytest.raises(OmnitientError) as info:
        publish(tmp_path)
    message = info.value.diagnostics[0].message
    assert code_of(info) == "output.exists"
    assert "interrupted" in message
    assert "--force" in message
    publish(tmp_path, overwrite=True)
    assert check_bundle(tmp_path, "h.meta.json") == []


def test_check_bundle_applies_the_reader_rules(tmp_path: Path) -> None:
    def problems() -> list[str]:
        return check_bundle(tmp_path, "h.meta.json")

    assert "does not exist" in problems()[0]
    publish(tmp_path)
    assert problems() == []
    (tmp_path / "extra.md").write_bytes(b"unlisted files are not part of the bundle")
    assert problems() == []
    (tmp_path / "h.json").write_bytes(b'{"two": 2}\n')
    assert any("h.json" in line and "differs" in line for line in problems())
    (tmp_path / "h.json").unlink()
    assert any("h.json" in line and "missing" in line for line in problems())
    (tmp_path / "h.json").write_bytes(FILES["h.json"])
    (tmp_path / "h.meta.json").write_text("{", encoding="utf-8")
    assert any("not valid JSON" in line for line in problems())
    (tmp_path / "h.meta.json").write_text('{"outputs": {}}', encoding="utf-8")
    assert any("schema" in line for line in problems())


def test_check_bundle_treats_unreadable_parts_as_problems_without_blocking(
    tmp_path: Path,
) -> None:
    publish(tmp_path)
    (tmp_path / "h.json").unlink()
    os.mkfifo(tmp_path / "h.json")  # a FIFO must be refused, not opened for reading
    assert any(
        "h.json" in p and "regular file" in p
        for p in check_bundle(tmp_path, "h.meta.json")
    )
    manifest = tmp_path / "h.meta.json"
    body = {
        "schema": MANIFEST_SCHEMA,
        "schema_version": 1,
        "outputs": {"h.md": "not-a-digest"},
    }
    manifest.write_text(json.dumps(body), encoding="utf-8")
    assert any("no valid SHA-256" in p for p in check_bundle(tmp_path, "h.meta.json"))
    manifest.unlink()
    manifest.mkdir()
    assert any("cannot be read" in p for p in check_bundle(tmp_path, "h.meta.json"))


def test_a_failed_write_removes_the_file_it_just_created(
    tmp_path: Path, package: WorkPackage, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full_disk(_fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", full_disk)
    with pytest.raises(OmnitientError) as info:
        create_package(tmp_path / "p.json", package)
    assert code_of(info) == "store.unwritable"
    assert listing(tmp_path) == []


def test_check_bundle_refuses_names_outside_the_directory(tmp_path: Path) -> None:
    (tmp_path / "secret.txt").write_bytes(b"x")
    body = {"schema": MANIFEST_SCHEMA, "schema_version": 1, "outputs": {}}
    out = tmp_path / "out"
    out.mkdir()
    body["outputs"] = {"../secret.txt": sha(b"x")}
    (out / "h.meta.json").write_text(json.dumps(body), encoding="utf-8")
    assert any("not a plain file name" in p for p in check_bundle(out, "h.meta.json"))


def test_preexisting_file_at_the_old_temporary_name_survives_an_update(
    tmp_path: Path, package: WorkPackage
) -> None:
    path = tmp_path / "p.json"
    create_package(path, package)
    bystander = tmp_path / f".p.json.tmp-{os.getpid()}"
    bystander.write_text("not ours", encoding="utf-8")
    update_package(load_package(path), lambda p: replace(p, title="Updated"))
    assert bystander.read_text(encoding="utf-8") == "not ours"
    assert load_package(path).package.title == "Updated"


def test_exhausted_temporary_names_fail_without_deleting_the_colliding_file(
    tmp_path: Path, package: WorkPackage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(secrets, "token_hex", lambda _n=None: "feedface")
    path = tmp_path / "p.json"
    create_package(path, package)
    original = path.read_bytes()
    squatter = next(
        (tmp_path / name for name in [f".p.json.tmp-{os.getpid()}-feedface"]),
    )
    squatter.write_text("not ours", encoding="utf-8")
    with pytest.raises(OmnitientError) as info:
        update_package(load_package(path), lambda p: replace(p, title="Updated"))
    assert code_of(info) == "store.unwritable"
    assert squatter.read_text(encoding="utf-8") == "not ours"
    assert path.read_bytes() == original
    assert not (tmp_path / "p.json.lock").exists()
    out = tmp_path / "out"
    out.mkdir()
    (out / ".h.md.tmp-feedface").write_text("not ours", encoding="utf-8")
    (out / f".h.md.tmp-{os.getpid()}-feedface").write_text("not ours", "utf-8")
    with pytest.raises(OmnitientError) as info:
        publish(out, overwrite=True)
    assert code_of(info) == "output.unwritable"
    assert (out / f".h.md.tmp-{os.getpid()}-feedface").read_text("utf-8") == "not ours"


def test_reread_during_update_is_bounded_like_the_first_read(
    tmp_path: Path, package: WorkPackage, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "p.json"
    create_package(path, package)
    loaded = load_package(path)
    monkeypatch.setattr(store, "MAX_PACKAGE_BYTES", len(path.read_bytes()) + 10)

    def grow(pkg: WorkPackage) -> WorkPackage:
        path.write_bytes(b" " * 5000)
        return replace(pkg, title="Mine")

    with pytest.raises(OmnitientError) as info:
        update_package(loaded, grow)
    assert code_of(info) == "store.conflict"
    assert "larger than" in info.value.diagnostics[0].message
    assert not (tmp_path / "p.json.lock").exists()


def test_reread_during_update_does_not_block_on_a_fifo(
    tmp_path: Path, package: WorkPackage
) -> None:
    path = tmp_path / "p.json"
    create_package(path, package)
    script = textwrap.dedent("""
        import os, sys
        from dataclasses import replace
        from pathlib import Path
        from omnitient.errors import OmnitientError
        from omnitient.store import load_package, update_package

        path = Path(sys.argv[1])
        loaded = load_package(path)

        def swap_for_a_fifo(pkg):
            path.unlink()
            os.mkfifo(path)
            return replace(pkg, title="Mine")

        try:
            update_package(loaded, swap_for_a_fifo)
        except OmnitientError as exc:
            print(exc.diagnostics[0].code, exc.diagnostics[0].message)
        """)
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-c", script, str(path)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("the conflict check blocked on a FIFO")
    assert done.stdout.startswith("store.conflict")
    assert "not a regular file" in done.stdout


def test_load_refuses_a_fifo_instead_of_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.json"
    os.mkfifo(fifo)
    with pytest.raises(OmnitientError) as info:
        load_package(fifo)
    assert code_of(info) == "store.unreadable"


def test_updating_through_a_symlink_edits_the_target(
    tmp_path: Path, package: WorkPackage
) -> None:
    real = tmp_path / "real.json"
    create_package(real, package)
    link = tmp_path / "link.json"
    link.symlink_to(real)
    update_package(load_package(link), lambda p: replace(p, title="Via link"))
    assert link.is_symlink()
    assert load_package(real).package.title == "Via link"


def test_read_bundle_returns_the_bytes_it_verified(tmp_path: Path) -> None:
    publish(tmp_path)
    bundle = read_bundle(tmp_path, "h.meta.json")
    assert bundle.files == FILES
    assert bundle.manifest["outputs"] == {n: sha(d) for n, d in FILES.items()}
    publish(tmp_path, {"h.md": b"later", "h.json": b"{}"}, overwrite=True)
    assert bundle.files == FILES  # what was verified, not what is on disk now


@pytest.mark.parametrize("after", ["h.meta.json", "h.md"])
def test_a_replacement_while_reading_fails_instead_of_mixing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: str
) -> None:
    publish(tmp_path)
    later = {"h.md": b"later", "h.json": b'{"later": 1}'}
    real_read = store.read_regular
    fired: list[str] = []

    def read_then_replace(path: Path, limit: int) -> bytes:
        data = real_read(path, limit)
        if path.name == after and not fired:
            fired.append(after)
            publish(tmp_path, later, overwrite=True)  # another writer, mid-read
        return data

    monkeypatch.setattr(store, "read_regular", read_then_replace)
    with pytest.raises(IncompleteBundleError) as info:
        read_bundle(tmp_path, "h.meta.json")
    assert fired
    assert any("differs from the manifest" in p for p in info.value.problems)
    assert check_bundle(tmp_path, "h.meta.json") == []  # the newer bundle is whole


def test_reader_rule_rejects_malformed_manifest_keys_and_versions(
    tmp_path: Path,
) -> None:
    (tmp_path / "x").write_bytes(b"x")

    def problems(**body: Any) -> list[str]:
        manifest = {"schema": MANIFEST_SCHEMA, "schema_version": 1, **body}
        (tmp_path / "m.json").write_text(json.dumps(manifest), encoding="utf-8")
        return check_bundle(tmp_path, "m.json")

    assert problems(outputs={"x": sha(b"x")}) == []
    assert problems(outputs={"a\0b": sha(b"x")}) == [
        "'a\\x00b' is not a plain file name"
    ]
    assert problems(outputs={"x": sha(b"x")}, schema_version=True) != []
    too_many = {f"f{i}": sha(b"x") for i in range(MAX_BUNDLE_OUTPUTS + 1)}
    assert "1 to 8 files" in problems(outputs=too_many)[0]


@pytest.mark.parametrize("same_inode", [False, True])
def test_lock_release_removes_only_the_lock_this_update_took(
    tmp_path: Path,
    package: WorkPackage,
    monkeypatch: pytest.MonkeyPatch,
    same_inode: bool,
) -> None:
    path = tmp_path / "p.json"
    create_package(path, package)
    lock = tmp_path / "p.json.lock"
    real_read = store.read_regular
    fired: list[bool] = []

    def lock_replaced_meanwhile(target: Path, limit: int) -> bytes:
        if target == path.resolve() and not fired:
            # Someone removes the lock by hand and a second update takes a new
            # one. A filesystem may give the new file the old inode; writing
            # into the old file stands in for that case deterministically.
            if not same_inode:
                lock.unlink()
            lock.write_text("second update", encoding="utf-8")
            fired.append(True)
        return real_read(target, limit)

    loaded = load_package(path)
    monkeypatch.setattr(store, "read_regular", lock_replaced_meanwhile)
    update_package(loaded, lambda p: replace(p, title="First"))
    monkeypatch.setattr(store, "read_regular", real_read)
    assert fired
    assert load_package(path).package.title == "First"
    assert lock.read_text(encoding="utf-8") == "second update"
    with pytest.raises(OmnitientError) as info:
        update_package(load_package(path), lambda p: replace(p, title="Third"))
    assert code_of(info) == "store.locked"
    assert "check whether the package already has the change" in (
        info.value.diagnostics[0].message
    )


@pytest.fixture
def umask_022() -> Iterator[None]:
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.usefixtures("umask_022")
@pytest.mark.parametrize("mode", [0o600, 0o640, 0o444, 0o755])
def test_update_keeps_the_package_file_mode(
    tmp_path: Path, package: WorkPackage, mode: int
) -> None:
    path = tmp_path / "p.json"
    create_package(path, package)
    path.chmod(mode)
    update_package(load_package(path), lambda p: replace(p, title="Updated"))
    assert load_package(path).package.title == "Updated"
    assert mode_of(path) == mode


@pytest.mark.usefixtures("umask_022")
def test_replacement_never_copies_special_mode_bits(
    tmp_path: Path, package: WorkPackage
) -> None:
    path = tmp_path / "p.json"
    create_package(path, package)
    path.chmod(0o6750)
    if mode_of(path) != 0o6750:
        pytest.skip("this filesystem does not keep set-user-ID and set-group-ID bits")
    update_package(load_package(path), lambda p: replace(p, title="Updated"))
    assert mode_of(path) == 0o750


def test_new_files_follow_the_umask(tmp_path: Path, package: WorkPackage) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "forced").mkdir()
    old = os.umask(0o027)
    try:
        create_package(tmp_path / "p.json", package)
        publish(tmp_path / "out")
        publish(tmp_path / "forced", overwrite=True)  # nothing there to replace
    finally:
        os.umask(old)
    assert mode_of(tmp_path / "p.json") == 0o640
    for directory in (tmp_path / "out", tmp_path / "forced"):
        assert {mode_of(f) for f in directory.iterdir()} == {0o640}


@pytest.mark.usefixtures("umask_022")
def test_forced_bundle_keeps_the_modes_of_the_files_it_replaces(
    tmp_path: Path,
) -> None:
    publish(tmp_path)
    for name in ("h.md", "h.meta.json"):
        (tmp_path / name).chmod(0o600)
    publish(tmp_path, {"h.md": b"new", "h.json": b"{}"}, overwrite=True)
    assert check_bundle(tmp_path, "h.meta.json") == []
    assert mode_of(tmp_path / "h.md") == 0o600
    assert mode_of(tmp_path / "h.meta.json") == 0o600
    assert mode_of(tmp_path / "h.json") == 0o644


def test_a_failed_mode_change_leaves_the_package_and_no_stray_files(
    tmp_path: Path, package: WorkPackage, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "p.json"
    create_package(path, package)
    path.chmod(0o600)
    original = path.read_bytes()

    def refuse(_fd: int, _mode: int) -> None:
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(os, "fchmod", refuse)
    with pytest.raises(OmnitientError) as info:
        update_package(load_package(path), lambda p: replace(p, title="Updated"))
    assert code_of(info) == "store.unwritable"
    assert path.read_bytes() == original
    assert mode_of(path) == 0o600
    assert listing(tmp_path) == ["p.json"]  # no temporary file, no lock


def test_a_forced_bundle_that_cannot_set_modes_leaves_no_temporary_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish(tmp_path)
    (tmp_path / "h.md").chmod(0o600)

    def refuse(_fd: int, _mode: int) -> None:
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(os, "fchmod", refuse)
    with pytest.raises(OmnitientError) as info:
        publish(tmp_path, {"h.md": b"new", "h.json": b"{}"}, overwrite=True)
    assert code_of(info) == "output.unwritable"
    # the old marker is gone first, so the untouched data is not vouched for
    assert listing(tmp_path) == ["h.json", "h.md"]
    assert (tmp_path / "h.md").read_bytes() == FILES["h.md"]
    assert mode_of(tmp_path / "h.md") == 0o600


# --- the descriptor reader with an ordinary-name constraint (render --check) ---


STAGE = "planning"
META_NAME, MD_NAME, JSON_NAME = ordinary_names(STAGE)
ORDINARY = {MD_NAME: b"# one\n", JSON_NAME: b'{"one": 1}\n'}


def write_ordinary(
    directory: Path, files: dict[str, bytes] | None = None, **extra: bytes
) -> dict[str, bytes]:
    """A bundle written by hand: every file, and a manifest that lists them all."""
    data = {**(ORDINARY if files is None else files), **extra}
    directory.mkdir(exist_ok=True)
    for name, content in data.items():
        (directory / name).write_bytes(content)
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "schema_version": 1,
        "outputs": {name: sha(content) for name, content in data.items()},
    }
    (directory / META_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    return data


class OpenLog:
    """Every ``os.open`` of a block: the name, and whether a directory held it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    def names(self, by_descriptor: bool) -> list[str]:
        return [name for name, held in self.calls if held == by_descriptor]


@pytest.fixture
def open_log(monkeypatch: pytest.MonkeyPatch) -> OpenLog:
    log = OpenLog()
    real = os.open

    def spy(
        path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        log.calls.append((os.fsdecode(path), dir_fd is not None))
        return real(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", spy)
    return log


def test_the_descriptor_reader_keeps_its_default_rule(tmp_path: Path) -> None:
    write_ordinary(tmp_path, **{"anything.txt": b"any name is fine by default"})
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        bundle = read_bundle_in(fd, META_NAME)
    finally:
        os.close(fd)
    assert set(bundle.files) == {MD_NAME, JSON_NAME, "anything.txt"}


@pytest.mark.parametrize("stage", ["planning", "implementation", "review"])
@pytest.mark.parametrize("listed", [("md",), ("json",), ("md", "json")])
def test_an_ordinary_bundle_is_read_for_every_stage_and_format(
    tmp_path: Path, stage: str, listed: tuple[str, ...]
) -> None:
    manifest_name, md, doc = ordinary_names(stage)
    names = {"md": md, "json": doc}
    tmp_path.mkdir(exist_ok=True)
    outputs = {names[kind]: f"{kind} body\n".encode() for kind in listed}
    for name, content in outputs.items():
        (tmp_path / name).write_bytes(content)
    (tmp_path / manifest_name).write_text(
        json.dumps(
            {
                "schema": MANIFEST_SCHEMA,
                "schema_version": 1,
                "outputs": {n: sha(c) for n, c in outputs.items()},
            }
        ),
        encoding="utf-8",
    )
    bundle = read_ordinary_bundle(tmp_path, stage)
    assert dict(bundle.files) == outputs
    other = "review" if stage != "review" else "planning"
    with pytest.raises(IncompleteBundleError) as info:
        read_ordinary_bundle(tmp_path, other)  # the manifest name follows the stage
    assert "does not exist" in info.value.problems[0]


def test_an_ordinary_bundle_is_read_from_one_directory_descriptor(
    tmp_path: Path, open_log: OpenLog
) -> None:
    write_ordinary(tmp_path)
    (tmp_path / "unlisted.txt").write_bytes(b"never read")
    closed: list[int] = []
    real_close = os.close
    opened_dir: list[int] = []
    real_open = os.open

    def keep(
        path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if dir_fd is None and Path(os.fsdecode(path)) == tmp_path:
            opened_dir.append(fd)
        return fd

    def note_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "open", keep)
        patch.setattr(os, "close", note_close)
        read_ordinary_bundle(tmp_path, STAGE)
    assert len(opened_dir) == 1
    assert opened_dir[0] in closed
    assert open_log.names(by_descriptor=False).count(str(tmp_path)) == 1
    assert sorted(open_log.names(by_descriptor=True)) == sorted(
        [META_NAME, MD_NAME, JSON_NAME]
    )  # each name once, relative to that directory; nothing else


@pytest.mark.parametrize(
    "extra",
    [
        "handoff-planning.reader-probe.txt",
        "review-request.md",
        "handoff-review.md",
        "handoff-planning.md.bak",
        "../handoff-planning.md",
        "sub/handoff-planning.md",
        "handoff-planning.md\x1b[31m",
        "",
        ".",
        "..",
        "a\0b",
    ],
)
def test_names_beyond_the_ordinary_set_are_refused_before_any_output_is_opened(
    tmp_path: Path, open_log: OpenLog, extra: str
) -> None:
    (tmp_path / MD_NAME).write_bytes(ORDINARY[MD_NAME])
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "schema_version": 1,
        "outputs": {MD_NAME: sha(ORDINARY[MD_NAME]), extra: sha(b"x")},
    }
    (tmp_path / META_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(UnsupportedBundleError) as info:
        read_ordinary_bundle(tmp_path, STAGE)
    assert isinstance(info.value, IncompleteBundleError)
    (problem,) = info.value.problems
    assert "no output file was opened" in problem
    assert problem.isascii()
    assert problem.isprintable()
    assert len(problem) < 400
    assert open_log.names(by_descriptor=True) == [META_NAME]  # the manifest only


def test_a_long_list_of_foreign_names_is_summarised_and_bounded(
    tmp_path: Path, open_log: OpenLog
) -> None:
    del open_log  # os.open is spied on here, but only the message is checked
    many = {f"x{i}\x1b": sha(b"x") for i in range(7)}
    manifest = {"schema": MANIFEST_SCHEMA, "schema_version": 1, "outputs": many}
    (tmp_path / META_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(UnsupportedBundleError) as info:
        read_ordinary_bundle(tmp_path, STAGE)
    assert "and 3 more" in info.value.problems[0]
    assert len(info.value.problems[0]) < 500


def test_a_start_or_review_request_bundle_is_not_an_ordinary_bundle(
    tmp_path: Path,
) -> None:
    start = tmp_path / "start"
    write_ordinary(
        start, {"handoff-implementation.md": b"# i\n"}, **{"p.reader-probe.txt": b"p"}
    )
    (start / "handoff-implementation.meta.json").write_bytes(
        (start / META_NAME).read_bytes()
    )
    with pytest.raises(UnsupportedBundleError):
        read_ordinary_bundle(start, "implementation")
    review = tmp_path / "review"
    review.mkdir()
    (review / "review-request.md").write_bytes(b"request")
    (review / "handoff-review.meta.json").write_text(
        json.dumps(
            {
                "schema": MANIFEST_SCHEMA,
                "schema_version": 1,
                "outputs": {"review-request.md": sha(b"request")},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(UnsupportedBundleError):
        read_ordinary_bundle(review, "review")


def test_the_constraint_does_not_hide_a_malformed_manifest(tmp_path: Path) -> None:
    write_ordinary(tmp_path)
    (tmp_path / META_NAME).write_text(
        json.dumps({"schema": MANIFEST_SCHEMA, "schema_version": 1, "outputs": {}}),
        encoding="utf-8",
    )
    with pytest.raises(IncompleteBundleError) as info:
        read_ordinary_bundle(tmp_path, STAGE)
    assert not isinstance(info.value, UnsupportedBundleError)
    assert "1 to 8 files" in info.value.problems[0]


def test_links_are_never_followed_by_the_ordinary_reader(tmp_path: Path) -> None:
    real = tmp_path / "real"
    write_ordinary(real)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(IncompleteBundleError) as info:
        read_ordinary_bundle(link, STAGE)  # a link at the directory itself
    assert "without following a link" in info.value.problems[0]
    outside = tmp_path / "outside.md"
    outside.write_bytes(ORDINARY[MD_NAME])
    (real / MD_NAME).unlink()
    (real / MD_NAME).symlink_to(outside)  # a link at a listed file
    with pytest.raises(IncompleteBundleError) as info:
        read_ordinary_bundle(real, STAGE)
    assert info.value.problems == [f"{MD_NAME} cannot be read as a regular file"]
    (real / MD_NAME).unlink()
    (real / MD_NAME).write_bytes(ORDINARY[MD_NAME])
    manifest_bytes = (real / META_NAME).read_bytes()
    (real / META_NAME).unlink()
    (tmp_path / "manifest-elsewhere").write_bytes(manifest_bytes)
    (real / META_NAME).symlink_to(tmp_path / "manifest-elsewhere")  # at the manifest
    with pytest.raises(IncompleteBundleError) as info:
        read_ordinary_bundle(real, STAGE)
    assert "cannot be read" in info.value.problems[0]
    with pytest.raises(IncompleteBundleError):
        read_ordinary_bundle(tmp_path / "missing", STAGE)
    file_not_directory = tmp_path / "plain"
    file_not_directory.write_bytes(b"x")
    with pytest.raises(IncompleteBundleError):
        read_ordinary_bundle(file_not_directory, STAGE)


def test_an_oversized_or_malformed_ordinary_bundle_is_a_bounded_refusal(
    tmp_path: Path,
) -> None:
    write_ordinary(tmp_path)
    (tmp_path / MD_NAME).write_bytes(b"x" * (store.MAX_OUTPUT_BYTES + 1000))
    with pytest.raises(IncompleteBundleError) as info:
        read_ordinary_bundle(tmp_path, STAGE)
    assert info.value.problems == [f"{MD_NAME} differs from the manifest"]
    (tmp_path / META_NAME).write_bytes(b"{" * 5000)
    with pytest.raises(IncompleteBundleError) as info:
        read_ordinary_bundle(tmp_path, STAGE)
    assert len(info.value.problems[0]) < 300
    (tmp_path / META_NAME).write_bytes(b"x" * (store.MAX_OUTPUT_BYTES + 1))
    with pytest.raises(IncompleteBundleError) as info:
        read_ordinary_bundle(tmp_path, STAGE)
    assert "larger than" in info.value.problems[0]
    (tmp_path / META_NAME).write_bytes(b"\xff\xfe")
    with pytest.raises(IncompleteBundleError) as info:
        read_ordinary_bundle(tmp_path, STAGE)
    assert "not valid JSON" in info.value.problems[0]


def test_special_files_are_refused_without_blocking(tmp_path: Path) -> None:
    script = textwrap.dedent("""
        import os, sys
        from pathlib import Path
        sys.path.insert(0, sys.argv[1])
        from omnitient.store import IncompleteBundleError, read_ordinary_bundle

        root = Path(sys.argv[2])
        for case in ("output", "manifest", "leaf"):
            directory = root / case
            directory.mkdir()
            if case == "leaf":
                os.mkfifo(directory / "pipe")
                target = directory / "pipe"
            else:
                target = directory
                (directory / "handoff-planning.md").write_bytes(b"x")
                (directory / "handoff-planning.meta.json").write_text(
                    '{"schema": "omnitient/handoff-manifest", "schema_version": 1,'
                    ' "outputs": {"handoff-planning.md": "' + "0" * 64 + '"}}'
                )
                os.unlink(directory / ("handoff-planning.md" if case == "output"
                                       else "handoff-planning.meta.json"))
                os.mkfifo(directory / ("handoff-planning.md" if case == "output"
                                       else "handoff-planning.meta.json"))
            try:
                read_ordinary_bundle(target, "planning")
            except IncompleteBundleError as exc:
                print(case, "refused", len(exc.problems))
        """)
    src = Path(store.__file__).resolve().parent.parent
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-B", "-c", script, str(src), str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("reading a bundle blocked on a special file")
    assert done.stdout.split("\n")[:3] == [
        "output refused 1",
        "manifest refused 1",
        "leaf refused 1",
    ], done.stderr
