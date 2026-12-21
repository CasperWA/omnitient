# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""CLI behaviour: exit codes, no-clobber writes, read-only reads, full workflow."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import omnitient
from conftest import sha
from omnitient import ops
from omnitient.cli import _mapping, _truncate, build_parser, main
from omnitient.errors import Diagnostic, OmnitientError
from omnitient.limits import MAX_OUTPUT_BYTES
from omnitient.model import Decision, Root, WorkPackage
from omnitient.schema import parse_package
from omnitient.serialize import content_digest
from omnitient.store import (
    MANIFEST_SCHEMA,
    IncompleteBundleError,
    check_bundle,
    read_bundle,
)

Run = Callable[..., tuple[int, str, str]]


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str]) -> Run:
    def invoke(*args: object) -> tuple[int, str, str]:
        code = main([str(a) for a in args])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return invoke


@pytest.fixture
def pkg_file(write_package: Callable[..., Path], package: WorkPackage) -> Path:
    return write_package(package)


def snapshot(directory: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(p.relative_to(directory)): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    }


@pytest.fixture
def readonly() -> Iterator[Callable[[Path], None]]:
    locked: list[Path] = []

    def lock(path: Path) -> None:
        path.chmod(0o555)
        locked.append(path)

    yield lock
    for path in locked:
        path.chmod(0o755)


def test_new_scaffolds_a_draft_and_refuses_to_overwrite(
    run: Run, tmp_path: Path
) -> None:
    target = tmp_path / "p" / "work-package.json"
    code, out, _ = run(
        "new",
        target,
        "--project",
        "demo",
        "--initiative",
        "init",
        "--work-package",
        "wp1",
        "--title",
        "T",
    )
    assert code == 0
    assert "stage draft, no approvals" in out
    stored = json.loads(target.read_text(encoding="utf-8"))
    assert stored["stage"] == "draft"
    assert stored["approvals"] == []
    before = target.read_bytes()
    code, _, err = run(
        "new",
        target,
        "--project",
        "demo",
        "--initiative",
        "init",
        "--work-package",
        "wp1",
        "--title",
        "Other",
    )
    assert code == 1
    assert "store.exists" in err
    assert target.read_bytes() == before


def test_new_rejects_bad_identifiers_without_creating_anything(
    run: Run, tmp_path: Path
) -> None:
    target = tmp_path / "bad.json"
    code, _, err = run(
        "new",
        target,
        "--project",
        "Bad Slug",
        "--initiative",
        "i",
        "--work-package",
        "w",
        "--title",
        "T",
    )
    assert code == 1
    assert "$.project" in err
    assert not target.exists()


def test_usage_errors_exit_2(run: Run) -> None:
    with pytest.raises(SystemExit) as info:
        run("render")
    assert info.value.code == 2
    with pytest.raises(SystemExit) as info:
        run("validate", "x", "--stage", "launch")
    assert info.value.code == 2


def test_invalid_package_reports_every_problem(run: Run, tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps(
            {"schema": "omnitient/work-package", "schema_version": 1, "stray": 1}
        ),
        encoding="utf-8",
    )
    code, out, err = run("validate", bad)
    assert code == 1
    assert out == ""
    assert "unknown field" in err
    assert "is required" in err


def test_read_commands_do_not_mutate(
    run: Run, pkg_file: Path, repo: Path, readonly: Callable[[Path], None]
) -> None:
    directory = pkg_file.parent
    before = snapshot(directory)
    readonly(directory)
    for args in (
        ("validate", pkg_file, "--root", f"repo={repo}"),
        ("validate", pkg_file, "--root", f"repo={repo}", "--json"),
        ("show", pkg_file, "--root", f"repo={repo}"),
        ("show", pkg_file, "--root", f"repo={repo}", "--json"),
        ("schema",),
        (
            "render",
            pkg_file,
            "--stage",
            "planning",
            "--out",
            "-",
            "--format",
            "md",
            "--root",
            f"repo={repo}",
        ),
        (
            "render",
            pkg_file,
            "--stage",
            "planning",
            "--out",
            "-",
            "--format",
            "json",
            "--root",
            f"repo={repo}",
        ),
    ):
        assert run(*args)[0] == 0, args
    assert snapshot(directory) == before
    assert sorted(p.name for p in directory.iterdir()) == ["work-package.json"]


def test_validate_exit_code_follows_the_requested_stage(
    run: Run, pkg_file: Path, repo: Path
) -> None:
    root = ("--root", f"repo={repo}")
    assert run("validate", pkg_file, *root)[0] == 0
    assert run("validate", pkg_file, "--stage", "planning", *root)[0] == 0
    code, out, _ = run("validate", pkg_file, "--stage", "implementation", *root)
    assert code == 3
    assert "approval.missing" in out
    data = json.loads(run("validate", pkg_file, "--json", *root)[1])
    assert data["schema_valid"] is True
    assert data["readiness"]["planning"]["ready"] is True
    assert data["readiness"]["implementation"]["ready"] is False


def test_show_lists_decisions_context_and_readiness(
    run: Run,
    write_package: Callable[..., Path],
    package: WorkPackage,
    unresolved: Decision,
    repo: Path,
) -> None:
    path = write_package(replace(package, decisions=(*package.decisions, unresolved)))
    _, out, _ = run("show", path, "--root", f"repo={repo}")
    assert "demo/init/wp1" in out
    assert "D2 unresolved needed_by=implementation" in out
    assert "spec repo:docs/spec.md required embed [ok]" in out
    assert "implementation: BLOCKED" in out
    _, out, _ = run("show", path)  # no host mapping
    assert "[root_unmapped]" in out


def test_blocked_implementation_writes_nothing(
    run: Run,
    write_package: Callable[..., Path],
    package: WorkPackage,
    unresolved: Decision,
    repo: Path,
    tmp_path: Path,
) -> None:
    path = write_package(replace(package, decisions=(*package.decisions, unresolved)))
    out_dir = tmp_path / "handoffs"
    code, _, err = run(
        "render",
        path,
        "--stage",
        "implementation",
        "--out",
        out_dir,
        "--root",
        f"repo={repo}",
    )
    assert code == 3
    assert "decision.unresolved" in err
    assert "nothing was written" in err
    assert not out_dir.exists()


def test_allow_blocked_writes_a_clearly_blocked_document(
    run: Run,
    write_package: Callable[..., Path],
    package: WorkPackage,
    unresolved: Decision,
    repo: Path,
    tmp_path: Path,
) -> None:
    path = write_package(replace(package, decisions=(*package.decisions, unresolved)))
    out_dir = tmp_path / "handoffs"
    code, _, err = run(
        "render",
        path,
        "--stage",
        "implementation",
        "--out",
        out_dir,
        "--allow-blocked",
        "--root",
        f"repo={repo}",
    )
    assert code == 3
    assert "BLOCKED for implementation" in err
    md = (out_dir / "handoff-implementation.md").read_text(encoding="utf-8")
    assert "**Status: BLOCKED" in md
    assert "**Status: READY" not in md
    assert (
        json.loads(
            (out_dir / "handoff-implementation.json").read_text(encoding="utf-8")
        )["status"]
        == "blocked"
    )


def test_blocked_planning_handoff_is_generated_but_exits_3(
    run: Run,
    write_package: Callable[..., Path],
    package: WorkPackage,
    repo: Path,
    tmp_path: Path,
) -> None:
    early = Decision("D9", "What is the goal?", "unresolved", "me", "planning")
    path = write_package(replace(package, decisions=(early,)))
    out_dir = tmp_path / "handoffs"
    code, _, _ = run(
        "render",
        path,
        "--stage",
        "planning",
        "--out",
        out_dir,
        "--root",
        f"repo={repo}",
    )
    assert code == 3
    md = (out_dir / "handoff-planning.md").read_text(encoding="utf-8")
    assert md.splitlines()[2].startswith("**Status: BLOCKED")
    assert "What is the goal?" in md


def test_render_never_overwrites_without_force(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    out_dir = tmp_path / "handoffs"
    out_dir.mkdir()
    existing = out_dir / "handoff-planning.json"
    existing.write_text("precious", encoding="utf-8")
    args = (
        "render",
        pkg_file,
        "--stage",
        "planning",
        "--out",
        out_dir,
        "--root",
        f"repo={repo}",
    )
    code, _, err = run(*args)
    assert code == 1
    assert "output.exists" in err
    assert existing.read_text(encoding="utf-8") == "precious"
    assert sorted(p.name for p in out_dir.iterdir()) == [
        "handoff-planning.json"
    ]  # all or nothing
    assert run(*args, "--force")[0] == 0
    assert (
        json.loads(existing.read_text(encoding="utf-8"))["schema"]
        == "omnitient/handoff"
    )


def render_args(pkg_file: Path, repo: Path, out_dir: Path, *extra: object) -> tuple:
    return (
        "render",
        pkg_file,
        "--stage",
        "planning",
        "--out",
        out_dir,
        "--root",
        f"repo={repo}",
        *extra,
    )


def test_render_publishes_a_bundle_whose_manifest_verifies(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    out_dir = tmp_path / "handoffs"
    code, out, _ = run(*render_args(pkg_file, repo, out_dir))
    assert code == 0
    names = [
        "handoff-planning.md",
        "handoff-planning.json",
        "handoff-planning.meta.json",
    ]
    assert [
        Path(line.removeprefix("wrote ")).name for line in out.splitlines()
    ] == names
    manifest = json.loads((out_dir / names[2]).read_text(encoding="utf-8"))
    assert manifest["schema"] == MANIFEST_SCHEMA
    assert sorted(manifest["outputs"]) == sorted(names[:2])
    assert check_bundle(out_dir, names[2]) == []
    (out_dir / names[0]).write_text("tampered", encoding="utf-8")
    assert any("differs" in p for p in check_bundle(out_dir, names[2]))


def test_forced_render_replaces_a_bundle_and_keeps_unrelated_files(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    out_dir = tmp_path / "handoffs"
    assert run(*render_args(pkg_file, repo, out_dir))[0] == 0
    (out_dir / "handoff-implementation.md").write_text(
        "another stage", encoding="utf-8"
    )
    (out_dir / "notes.txt").write_text("mine", encoding="utf-8")
    (repo / "docs" / "spec.md").write_text("changed\n", encoding="utf-8")
    code, _, err = run(*render_args(pkg_file, repo, out_dir, "--force"))
    assert code == 3  # the changed spec no longer matches its pinned digest
    assert "context.digest_mismatch" in err
    assert check_bundle(out_dir, "handoff-planning.meta.json") == []
    assert "changed" not in (out_dir / "handoff-planning.md").read_text(
        encoding="utf-8"
    )
    assert (out_dir / "notes.txt").read_text(encoding="utf-8") == "mine"
    assert (out_dir / "handoff-implementation.md").read_text(
        encoding="utf-8"
    ) == "another stage"


def test_render_reports_an_interrupted_bundle_and_force_completes_it(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    out_dir = tmp_path / "handoffs"
    out_dir.mkdir()
    (out_dir / "handoff-planning.md").write_text("half a bundle", encoding="utf-8")
    code, _, err = run(*render_args(pkg_file, repo, out_dir))
    assert code == 1
    assert "output.exists" in err
    assert "interrupted" in err
    assert (out_dir / "handoff-planning.md").read_text(
        encoding="utf-8"
    ) == "half a bundle"
    assert run(*render_args(pkg_file, repo, out_dir, "--force"))[0] == 0
    assert check_bundle(out_dir, "handoff-planning.meta.json") == []


def test_render_to_stdout(run: Run, pkg_file: Path, repo: Path) -> None:
    code, out, _ = run(
        "render",
        pkg_file,
        "--stage",
        "planning",
        "--out",
        "-",
        "--format",
        "md",
        "--root",
        f"repo={repo}",
    )
    assert code == 0
    assert out.startswith("# Omnitient handoff: demo/init/wp1 (planning)")
    code, _, err = run(
        "render",
        pkg_file,
        "--stage",
        "planning",
        "--out",
        "-",
        "--root",
        f"repo={repo}",
    )
    assert code == 1
    assert "render.format" in err


def test_markdown_only_render_is_not_refused_for_the_json_size(
    run: Run,
    repo: Path,
    write_package: Callable[..., Path],
    package: WorkPackage,
) -> None:
    # A newline takes one byte in Markdown and two in JSON (an escaped \n), so
    # two files within every embed limit give a JSON handoff over the bound.
    blob = b"\n" * 262_144
    refs = []
    for index in range(2):
        (repo / f"blank{index}.txt").write_bytes(blob)
        refs.append(
            replace(
                package.context[1],
                id=f"B{index}",
                path=f"blank{index}.txt",
                sha256=sha(blob),
            )
        )
    pkg = write_package(replace(package, context=tuple(refs)))
    common = ("render", pkg, "--stage", "planning", "--root", f"repo={repo}")
    code, out, _ = run(*common, "--out", "-", "--format", "md")
    assert code == 0
    assert len(out.encode("utf-8")) > 2 * len(blob)  # both files are embedded
    code, _, err = run(*common, "--out", "-", "--format", "json")
    assert code == 1
    assert "output.too_large" in err
    assert "JSON handoff" in err


def test_full_workflow_from_scaffold_to_ready_handoff(
    run: Run, repo: Path, tmp_path: Path
) -> None:
    path = tmp_path / "flow" / "work-package.json"
    roots = ("--root", f"repo={repo}")
    assert (
        run(
            "new",
            path,
            "--project",
            "demo",
            "--initiative",
            "init",
            "--work-package",
            "wp1",
            "--title",
            "Flow",
        )[0]
        == 0
    )
    assert (
        run(
            "context",
            "add",
            path,
            "repo:docs/spec.md",
            "--id",
            "spec",
            "--purpose",
            "the spec",
            "--git-revision",
            "a" * 40,
            *roots,
        )[0]
        == 0
    )
    assert (
        run("context", "add", path, "repo:docs/notes.md", "--optional", *roots)[0] == 0
    )

    code, _, err = run(
        "approve", path, "--stage", "implementation", "--by", "user:alice"
    )
    assert code == 1
    assert "content.incomplete" in err  # scaffold content is not approvable

    stored = json.loads(path.read_text(encoding="utf-8"))
    stored.update(objective="Do the flow.", scope=["Step one"], acceptance=["It flows"])
    path.write_text(json.dumps(stored), encoding="utf-8")

    code, _, err = run(
        "render", path, "--stage", "implementation", "--out", tmp_path / "early", *roots
    )
    assert code == 3
    assert "approval.missing" in err

    code, out, err = run(
        "approve",
        path,
        "--stage",
        "implementation",
        "--by",
        "user:alice",
        "--note",
        "scope ok",
        *roots,
    )
    assert code == 0
    assert "recorded A1" in out
    assert "not authentication" in err
    assert json.loads(path.read_text(encoding="utf-8"))["stage"] == "implementation"

    out_dir = tmp_path / "handoffs"
    code, _, _ = run(
        "render", path, "--stage", "implementation", "--out", out_dir, *roots
    )
    assert code == 0
    assert sorted(p.name for p in out_dir.iterdir()) == [
        "handoff-implementation.json",
        "handoff-implementation.md",
        "handoff-implementation.meta.json",
    ]
    md = (out_dir / "handoff-implementation.md").read_text(encoding="utf-8")
    assert "**Status: READY for implementation.**" in md
    assert "The spec says: build the thing." in md
    meta = json.loads(
        (out_dir / "handoff-implementation.meta.json").read_text(encoding="utf-8")
    )
    assert meta["host_roots"] == {"repo": str(repo.resolve())}
    assert set(meta["outputs"]) == {
        "handoff-implementation.md",
        "handoff-implementation.json",
    }
    assert str(repo) not in md  # host paths live only in the sidecar

    # evidence appended later keeps the approval and the approved scope
    approved_bytes = json.loads(path.read_text(encoding="utf-8"))
    assert (
        run(
            "evidence",
            "add",
            path,
            "--kind",
            "pr",
            "--ref",
            "https://example.org/o/r/pull/1",
            "--by",
            "user:alice",
            "--run-id",
            "run-1",
            "--attempt-id",
            "att-1",
        )[0]
        == 0
    )
    after = json.loads(path.read_text(encoding="utf-8"))
    assert {k: v for k, v in after.items() if k != "evidence"} == {
        k: v for k, v in approved_bytes.items() if k != "evidence"
    }
    assert after["evidence"][0]["engine"] == {"run_id": "run-1", "attempt_id": "att-1"}
    assert run("validate", path, "--stage", "implementation", *roots)[0] == 0

    # accepting file drift is explicit and invalidates the approval
    (repo / "docs" / "spec.md").write_text("A new spec.\n", encoding="utf-8")
    assert run("validate", path, "--stage", "implementation", *roots)[0] == 3
    code, out, _ = run("context", "pin", path, "spec", *roots)
    assert code == 0
    assert "updated" in out
    code, out, _ = run("validate", path, "--stage", "implementation", *roots)
    assert code == 3
    assert "approval.stale" in out
    assert (
        json.loads(path.read_text(encoding="utf-8"))["approvals"][0]["id"] == "A1"
    )  # history kept


def test_approve_refuses_context_drift_when_roots_given(
    run: Run, pkg_file: Path, repo: Path
) -> None:
    (repo / "docs" / "spec.md").write_text("drift", encoding="utf-8")
    before = pkg_file.read_bytes()
    code, _, err = run(
        "approve",
        pkg_file,
        "--stage",
        "implementation",
        "--by",
        "me",
        "--root",
        f"repo={repo}",
    )
    assert code == 1
    assert "context.digest_mismatch" in err
    assert pkg_file.read_bytes() == before


def test_approve_requires_an_explicit_approver(run: Run, pkg_file: Path) -> None:
    with pytest.raises(SystemExit) as info:
        run("approve", pkg_file, "--stage", "implementation")
    assert info.value.code == 2


def test_update_refuses_while_locked_and_leaves_package_alone(
    run: Run, pkg_file: Path
) -> None:
    lock = pkg_file.with_name("work-package.json.lock")
    lock.write_text("held", encoding="utf-8")
    before = pkg_file.read_bytes()
    code, _, err = run("approve", pkg_file, "--stage", "planning", "--by", "me")
    assert code == 1
    assert "store.locked" in err
    assert pkg_file.read_bytes() == before
    assert lock.read_text(encoding="utf-8") == "held"


def test_context_add_refusals(run: Run, pkg_file: Path, repo: Path) -> None:
    before = pkg_file.read_bytes()
    assert (
        run(
            "context",
            "add",
            pkg_file,
            "repo:docs/spec.md",
            "--id",
            "spec",
            "--root",
            f"repo={repo}",
        )[0]
        == 1
    )  # duplicate id
    assert run("context", "add", pkg_file, "repo:docs/new.md")[0] == 1  # unmapped
    assert (
        run(
            "context", "add", pkg_file, "repo:docs/absent.md", "--root", f"repo={repo}"
        )[0]
        == 1
    )
    assert (
        run("context", "add", pkg_file, "repo:../x.md", "--root", f"repo={repo}")[0]
        == 1
    )
    assert run("context", "add", pkg_file, "nocolon", "--root", f"repo={repo}")[0] == 1
    (repo / ".env").write_text("TOKEN=x", encoding="utf-8")
    assert (
        run("context", "add", pkg_file, "repo:.env", "--root", f"repo={repo}")[0] == 1
    )
    assert pkg_file.read_bytes() == before


def test_malformed_url_is_a_refusal_not_a_traceback(run: Run, pkg_file: Path) -> None:
    before = pkg_file.read_bytes()
    code, _, err = run(
        "evidence",
        "add",
        pkg_file,
        "--kind",
        "pr",
        "--ref",
        "https://[::1",
        "--by",
        "me",
    )
    assert code == 1
    assert "not a well-formed URL" in err
    assert pkg_file.read_bytes() == before


def test_roots_file_and_duplicate_mapping(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    roots_file = tmp_path / "roots.local.json"
    roots_file.write_text(json.dumps({"roots": {"repo": str(repo)}}), encoding="utf-8")
    assert (
        run("validate", pkg_file, "--roots-file", roots_file, "--stage", "planning")[0]
        == 0
    )
    code, _, err = run(
        "validate", pkg_file, "--roots-file", roots_file, "--root", f"repo={repo}"
    )
    assert code == 1
    assert "roots.duplicate" in err


def test_unknown_mapped_root_is_only_a_warning(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    code, _, err = run(
        "validate", pkg_file, "--root", f"repo={repo}", "--root", f"other={tmp_path}"
    )
    assert code == 0
    assert "roots.unknown" in err


def test_schema_command_prints_the_packaged_schema(run: Run) -> None:
    code, out, _ = run("schema")
    assert code == 0
    assert json.loads(out)["title"].startswith("Omnitient work package")


def test_package_directory_argument(run: Run, pkg_file: Path, repo: Path) -> None:
    assert run("validate", pkg_file.parent, "--root", f"repo={repo}")[0] == 0


def test_cli_touches_nothing_but_its_targets(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    before = snapshot(tmp_path)
    run(
        "render",
        pkg_file,
        "--stage",
        "planning",
        "--out",
        tmp_path / "o",
        "--root",
        f"repo={repo}",
    )
    after = snapshot(tmp_path)
    assert {k for k in after if k not in before} == {
        "o/handoff-planning.md",
        "o/handoff-planning.json",
        "o/handoff-planning.meta.json",
    }
    assert {
        k: v for k, v in after.items() if k in before
    } == before  # nothing else changed
    assert not (tmp_path / "home").exists()


def test_context_add_applies_embed_rules_and_pin_notes_git(
    run: Run, pkg_file: Path, repo: Path
) -> None:
    (repo / "docs" / "blob.bin").write_bytes(b"\xff\x00")
    roots = ("--root", f"repo={repo}")
    code, _, err = run("context", "add", pkg_file, "repo:docs/blob.bin", *roots)
    assert code == 1
    assert "context.not_text" in err
    assert (
        run(
            "context",
            "add",
            pkg_file,
            "repo:docs/blob.bin",
            "--mode",
            "reference",
            *roots,
        )[0]
        == 0
    )
    (repo / "docs" / "spec.md").write_text("changed\n", encoding="utf-8")
    code, out, err = run(
        "context", "pin", pkg_file, "spec", *roots
    )  # spec carries git provenance
    assert code == 0
    assert "updated" in out
    assert "git provenance is not updated" in err


def test_truncate_marks_only_real_cuts() -> None:
    assert _truncate("short", 20) == "short"
    assert _truncate("one\ntwo", 20) == "one…"
    assert _truncate("x" * 30, 10) == "x" * 9 + "…"


class Turnstile:
    """Runs scripted file operations of named threads in one fixed order.

    Each step is (thread name, event, file name), where the event is
    ``unlink``, ``replace``, ``create`` or ``read``. Operations that are not in
    the rest of the script run freely.
    """

    def __init__(self, script: list[tuple[str, str, str]]) -> None:
        self.script = script
        self.position = 0
        self.condition = threading.Condition()

    @contextlib.contextmanager
    def turn(self, event: str, path: Any) -> Iterator[None]:
        step = (threading.current_thread().name, event, Path(os.fsdecode(path)).name)
        if step not in self.script[self.position :]:
            yield
            return
        with self.condition:
            if not self.condition.wait_for(
                lambda: self.script[self.position] == step, timeout=10
            ):
                raise AssertionError(f"{step} never got its turn")
        try:
            yield
        finally:
            with self.condition:
                self.position += 1
                self.condition.notify_all()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real_open, real_replace, real_unlink = os.open, os.replace, os.unlink

        def gated_open(path: Any, flags: int, *args: Any, **kw: Any) -> int:
            with self.turn("create" if flags & os.O_CREAT else "read", path):
                return real_open(path, flags, *args, **kw)

        def gated_replace(src: Any, dst: Any, *args: Any, **kw: Any) -> None:
            with self.turn("replace", dst):
                real_replace(src, dst, *args, **kw)

        def gated_unlink(path: Any, *args: Any, **kw: Any) -> None:
            with self.turn("unlink", path):
                real_unlink(path, *args, **kw)

        monkeypatch.setattr(os, "open", gated_open)
        monkeypatch.setattr(os, "replace", gated_replace)
        monkeypatch.setattr(os, "unlink", gated_unlink)


def forced_renders(
    pkg_a: Path, pkg_b: Path, repo: Path, out_dir: Path
) -> dict[str, int | AssertionError]:
    """Run ``render --force`` for A and B at once; their exit codes by name.

    A thread that dies of any other exception has no entry, which fails the
    comparison in the test.
    """
    results: dict[str, int | AssertionError] = {}

    def render_as(name: str, pkg: Path) -> None:
        try:
            results[name] = main(
                [str(a) for a in render_args(pkg, repo, out_dir, "--force")]
            )
        except AssertionError as exc:  # a step that never got its turn
            results[name] = exc

    threads = [
        threading.Thread(target=render_as, name=name, args=(name, pkg))
        for name, pkg in (("A", pkg_a), ("B", pkg_b))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return results


MD, JS, META = (f"handoff-planning.{ext}" for ext in ("md", "json", "meta.json"))


def test_concurrent_forced_renders_can_both_fail_and_never_verify_a_mixture(
    pkg_file: Path,
    repo: Path,
    tmp_path: Path,
    write_package: Callable[..., Path],
    package: WorkPackage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = write_package(replace(package, title="Other writer"), name="other")
    out_dir = tmp_path / "handoffs"
    assert main([str(a) for a in render_args(pkg_file, repo, out_dir)]) == 0
    Turnstile(
        [
            ("A", "unlink", META),
            ("B", "unlink", META),
            ("A", "replace", MD),
            ("A", "replace", JS),
            ("B", "replace", MD),
            ("B", "replace", JS),
            ("A", "create", META),
            ("B", "create", META),  # A's manifest is there: B reports a conflict
            ("A", "read", META),  # A's manifest, B's data: A reports a conflict
        ]
    ).install(monkeypatch)
    assert forced_renders(pkg_file, other, repo, out_dir) == {"A": 1, "B": 1}
    with pytest.raises(IncompleteBundleError):
        read_bundle(out_dir, META)


def test_a_forced_render_whose_bundle_was_replaced_does_not_claim_it(
    pkg_file: Path,
    repo: Path,
    tmp_path: Path,
    write_package: Callable[..., Path],
    package: WorkPackage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = write_package(replace(package, title="Other writer"), name="other")
    out_dir = tmp_path / "handoffs"
    assert main([str(a) for a in render_args(pkg_file, repo, out_dir)]) == 0
    Turnstile(
        [
            ("A", "unlink", META),
            ("A", "replace", MD),
            ("A", "replace", JS),
            ("A", "create", META),
            ("B", "unlink", META),
            ("B", "replace", MD),
            ("B", "replace", JS),
            ("B", "create", META),
            ("B", "read", META),
            ("A", "read", META),  # a complete bundle, but B's
        ]
    ).install(monkeypatch)
    assert forced_renders(pkg_file, other, repo, out_dir) == {"A": 1, "B": 0}
    bundle = read_bundle(out_dir, META)
    assert b"Other writer" in bundle.files[MD]


# --- local report references and relocating a bundle (docs/o1-contract.md 3.4, 8.4) ---


def revision_of(path: Path) -> str:
    package = parse_package(path.read_bytes()).package
    assert package is not None
    return content_digest(package)


def evidence_refs(path: Path) -> list[str]:
    return [e["ref"] for e in json.loads(path.read_text(encoding="utf-8"))["evidence"]]


@pytest.fixture
def reports(tmp_path: Path) -> Path:
    directory = tmp_path / "reports-dir"
    directory.mkdir()
    (directory / "09.md").write_text("# A handback\n", encoding="utf-8")
    return directory


def test_evidence_for_an_undeclared_root_names_the_root_and_how_to_declare_it(
    run: Run, pkg_file: Path
) -> None:
    ok = "https://example.org/report"
    assert (
        run("evidence", "add", pkg_file, "--kind", "report", "--ref", ok, "--by", "me")[
            0
        ]
        == 0
    )
    before = pkg_file.read_bytes()
    code, out, err = run(
        "evidence",
        "add",
        pkg_file,
        "--kind",
        "report",
        "--ref",
        "reports:09.md",
        "--by",
        "me",
    )
    assert code == 1
    assert out == ""
    assert "schema.invalid" in err
    assert "$.evidence[1].ref" in err
    assert "root 'reports' is not declared" in err
    assert "declare it first" in err
    assert "omnitient context add PACKAGE reports:PATH --root reports=DIRECTORY" in err
    assert "also belongs in the handoff" in err
    assert pkg_file.read_bytes() == before
    assert evidence_refs(pkg_file) == [ok]


@pytest.mark.parametrize(
    ("ref", "message"),
    [
        ("reports:../09.md", "declared-root:relative/path"),
        ("reports:/etc/passwd", "declared-root:relative/path"),
        ("reports:.env", "declared-root:relative/path"),
        ("reports://09.md", "declared-root:relative/path"),
        ("reports:", "declared-root:relative/path"),
        ("Bad Root:09.md", "declared-root:relative/path"),
        ("no-colon", "declared-root:relative/path"),
        ("ftp://example.org/x", "declared-root:relative/path"),
        ("https://[::1", "not a well-formed URL"),
    ],
)
def test_evidence_add_keeps_its_existing_validation_for_malformed_references(
    run: Run, pkg_file: Path, ref: str, message: str
) -> None:
    before = pkg_file.read_bytes()
    code, _, err = run(
        "evidence", "add", pkg_file, "--kind", "report", "--ref", ref, "--by", "me"
    )
    assert code == 1
    assert message in err
    assert "is not declared in 'roots'" not in err
    assert pkg_file.read_bytes() == before


def test_a_valid_https_report_still_works_offline(run: Run, pkg_file: Path) -> None:
    before = revision_of(pkg_file)
    code, out, _ = run(
        "evidence",
        "add",
        pkg_file,
        "--kind",
        "report",
        "--ref",
        "https://example.org/report",
        "--by",
        "me",
    )
    assert code == 0
    assert "recorded E1" in out
    assert revision_of(pkg_file) == before


def test_declaring_the_root_with_context_changes_the_revision_but_evidence_does_not(
    run: Run, pkg_file: Path, reports: Path
) -> None:
    start = revision_of(pkg_file)
    code, _, _ = run(
        "context",
        "add",
        pkg_file,
        "reports:09.md",
        "--root",
        f"reports={reports}",
        "--mode",
        "embed",
        "--purpose",
        "The handback",
    )
    assert code == 0
    declared = revision_of(pkg_file)
    assert declared != start  # required pinned context is covered by the digest
    code, out, _ = run(
        "evidence",
        "add",
        pkg_file,
        "--kind",
        "report",
        "--ref",
        "reports:09.md",
        "--by",
        "me",
    )
    assert code == 0
    assert "recorded E1: report reports:09.md" in out
    assert revision_of(pkg_file) == declared  # evidence is outside the digest
    assert evidence_refs(pkg_file) == ["reports:09.md"]


def test_evidence_alone_works_for_a_declared_root_without_a_context_entry(
    run: Run, write_package: Callable[..., Path], package: WorkPackage
) -> None:
    path = write_package(
        replace(package, roots=(*package.roots, Root("reports", "Handbacks")))
    )
    before = revision_of(path)
    code, _, _ = run(
        "evidence",
        "add",
        path,
        "--kind",
        "report",
        "--ref",
        "reports:09.md",
        "--by",
        "me",
    )  # no --root: the report is never read
    assert code == 0
    assert revision_of(path) == before
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert [c["id"] for c in stored["context"]] == ["spec", "notes"]
    assert evidence_refs(path) == ["reports:09.md"]


def edit_package(pkg_file: Path, edit: Callable[[dict[str, Any]], None]) -> bytes:
    """Edit the package file by hand, as the diagnostic tells the owner to."""
    data = json.loads(pkg_file.read_text(encoding="utf-8"))
    edit(data)
    pkg_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return pkg_file.read_bytes()


def hold_a_reference(pkg_file: Path, ref: str) -> bytes:
    """Put a report reference into the package file by hand; return its bytes.

    This is how a package file comes to hold a reference that ``evidence add``
    would not have appended: a hand edit, or a root that was removed later.
    """
    entry = {
        "id": "E1",
        "kind": "report",
        "ref": ref,
        "recorded_by": "me",
        "recorded_at": "2026-01-02T03:04:05Z",
    }
    return edit_package(pkg_file, lambda data: data["evidence"].append(entry))


def reading_command(name: str, pkg_file: Path, reports: Path) -> tuple[object, ...]:
    """One normal entry point per command that loads a package file."""
    return {
        "validate": ("validate", pkg_file),
        "validate-json": ("validate", pkg_file, "--json"),
        "show": ("show", pkg_file),
        "render": (
            "render",
            pkg_file,
            "--stage",
            "planning",
            "--out",
            "-",
            "--format",
            "md",
        ),
        "approve": ("approve", pkg_file, "--stage", "planning", "--by", "me"),
        "context-add": (
            "context",
            "add",
            pkg_file,
            "reports:09.md",
            "--root",
            f"reports={reports}",
        ),
        "evidence-add": (
            "evidence",
            "add",
            pkg_file,
            "--kind",
            "pr",
            "--ref",
            "https://example.org/pr/1",
            "--by",
            "me",
        ),
    }[name]


def reference_message(err: str) -> str:
    """The text of the one diagnostic on a reference, without its location."""
    lines = [line for line in err.splitlines() if "schema.invalid" in line]
    assert len(lines) == 1, err
    return lines[0].split(".ref: ", 1)[1]


@pytest.mark.parametrize(
    "command",
    [
        "validate",
        "validate-json",
        "show",
        "render",
        "approve",
        "context-add",
        "evidence-add",
    ],
)
def test_a_held_reference_to_an_undeclared_root_is_refused_by_every_command(
    run: Run, pkg_file: Path, reports: Path, command: str
) -> None:
    held = hold_a_reference(pkg_file, "reports:09.md")
    code, out, err = run(*reading_command(command, pkg_file, reports))
    assert code == 1  # refused: neither "not ready" (3) nor a success
    assert out == ""
    assert "error[schema.invalid] $.evidence[0].ref: " in err
    assert "root 'reports' is not declared in 'roots'" in err
    assert pkg_file.read_bytes() == held  # not even a refused update rewrote it
    assert not pkg_file.with_name(pkg_file.name + ".lock").exists()


def test_the_guidance_fits_a_new_entry_and_a_file_that_already_holds_one(
    run: Run, pkg_file: Path, tmp_path: Path
) -> None:
    adding = tmp_path / "adding" / "work-package.json"
    adding.parent.mkdir()
    adding.write_bytes(pkg_file.read_bytes())
    code, _, added = run(
        "evidence",
        "add",
        adding,
        "--kind",
        "report",
        "--ref",
        "reports:09.md",
        "--by",
        "me",
    )
    assert code == 1
    hold_a_reference(pkg_file, "reports:09.md")
    code, _, loaded = run("validate", pkg_file)
    assert code == 1
    # One check, one message, whichever way the reference got there.
    assert reference_message(added) == reference_message(loaded)
    message = reference_message(loaded)
    # It says what is true for a reference that is still being added ...
    assert "For a reference being added with 'evidence add'" in message
    assert "'omnitient context add PACKAGE reports:PATH --root reports=DIRECTORY'" in (
        message
    )
    assert "changes the package revision" in message
    # ... and for one the file already holds, which no command can read, so it
    # cannot be "added" again and the root is listed by hand.
    assert "already holds this reference" in message
    assert "'roots' list names 'reports'" in message
    assert "then add the evidence" not in message


def test_a_held_reference_is_valid_once_the_root_is_listed(
    run: Run, pkg_file: Path
) -> None:
    before = revision_of(pkg_file)
    hold_a_reference(pkg_file, "reports:09.md")
    assert run("validate", pkg_file)[0] == 1
    edit_package(
        pkg_file,
        lambda data: data["roots"].append(
            {"name": "reports", "description": "Handbacks"}
        ),
    )
    assert run("validate", pkg_file)[0] == 0
    assert evidence_refs(pkg_file) == ["reports:09.md"]
    assert revision_of(pkg_file) != before  # a listed root is covered content
    declared = revision_of(pkg_file)
    code, _, _ = run(
        "evidence",
        "add",
        pkg_file,
        "--kind",
        "report",
        "--ref",
        "reports:10.md",
        "--by",
        "me",
    )
    assert code == 0
    assert revision_of(pkg_file) == declared  # more evidence is not
    assert evidence_refs(pkg_file) == ["reports:09.md", "reports:10.md"]


@pytest.mark.parametrize(
    ("ref", "message"),
    [
        ("reports:../09.md", "declared-root:relative/path"),
        ("reports:/etc/passwd", "declared-root:relative/path"),
        ("reports:.env", "declared-root:relative/path"),
        ("reports://09.md", "declared-root:relative/path"),
        ("reports:", "declared-root:relative/path"),
        ("Bad Root:09.md", "declared-root:relative/path"),
        ("no-colon", "declared-root:relative/path"),
        ("ftp://example.org/x", "declared-root:relative/path"),
        ("https://[::1", "not a well-formed URL"),
    ],
)
def test_a_held_malformed_reference_keeps_its_general_message_when_loaded(
    run: Run, pkg_file: Path, ref: str, message: str
) -> None:
    held = hold_a_reference(pkg_file, ref)
    code, out, err = run("validate", pkg_file)
    assert code == 1
    assert out == ""
    assert "error[schema.invalid] $.evidence[0].ref: " in err
    assert message in err
    assert "is not declared in 'roots'" not in err
    assert pkg_file.read_bytes() == held


def test_a_bad_path_under_a_listed_root_is_not_blamed_on_the_root(
    run: Run, pkg_file: Path
) -> None:
    edit_package(
        pkg_file,
        lambda data: data["roots"].append(
            {"name": "reports", "description": "Handbacks"}
        ),
    )
    held = hold_a_reference(pkg_file, "reports:../09.md")
    code, _, err = run("validate", pkg_file)
    assert code == 1
    assert "$.evidence[0].ref" in err
    assert "is not declared in 'roots'" not in err
    assert pkg_file.read_bytes() == held


@pytest.mark.parametrize("difference", ["optional-context-absent", "evidence-added"])
def test_rendering_again_is_byte_identical_only_for_the_same_inputs(
    run: Run,
    pkg_file: Path,
    repo: Path,
    tmp_path: Path,
    difference: str,
) -> None:
    """Moving is not what makes a handoff change; its inputs are.

    The assumptions of docs/o1-contract.md section 8.2: the same package content
    (including the evidence the revision does not cover) and the same bytes and
    availability of every listed context file, whatever the host mapping.
    """
    staging_out = tmp_path / "staging-out"
    assert run(*render_args(pkg_file, repo, staging_out))[0] == 0
    final_out = tmp_path / "final-out"
    shutil.copytree(staging_out, final_out)
    final_pkg = tmp_path / "final" / "work-package.json"
    final_pkg.parent.mkdir()
    final_pkg.write_bytes(pkg_file.read_bytes())
    final_repo = tmp_path / "final-repo"
    shutil.copytree(repo, final_repo)

    if difference == "optional-context-absent":
        (final_repo / "docs" / "notes.md").unlink()  # 'notes' is not required
    else:
        code, _, _ = run(
            "evidence",
            "add",
            final_pkg,
            "--kind",
            "pr",
            "--ref",
            "https://example.org/owner/repo/pull/12",
            "--by",
            "me",
        )
        assert code == 0
        assert revision_of(final_pkg) == revision_of(pkg_file)  # same revision

    code, _, _ = run(*render_args(final_pkg, final_repo, final_out, "--force"))
    assert code == 0  # an optional input never blocks; neither does evidence
    assert check_bundle(final_out, META) == []
    assert (final_out / MD).read_bytes() != (staging_out / MD).read_bytes()
    assert (final_out / JS).read_bytes() != (staging_out / JS).read_bytes()
    rendered = json.loads((final_out / META).read_text(encoding="utf-8"))
    assert rendered["outputs"][MD] == sha((final_out / MD).read_bytes())
    # The package revision is the same in both bundles either way.
    original = json.loads((staging_out / META).read_text(encoding="utf-8"))
    assert rendered["content_digest"] == original["content_digest"]


def test_a_copied_bundle_keeps_its_render_time_paths_until_rendered_again(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    staging_out = tmp_path / "staging-out"
    assert run(*render_args(pkg_file, repo, staging_out))[0] == 0

    final_pkg = tmp_path / "final" / "work-package.json"
    final_pkg.parent.mkdir()
    final_pkg.write_bytes(pkg_file.read_bytes())
    final_repo = tmp_path / "final-repo"
    shutil.copytree(repo, final_repo)
    final_out = tmp_path / "final-out"
    shutil.copytree(staging_out, final_out)

    def sidecar(directory: Path) -> dict[str, Any]:
        text = (directory / META).read_text(encoding="utf-8")
        return json.loads(text)  # type: ignore[no-any-return]

    copied = sidecar(final_out)
    assert copied["package_file"] == str(pkg_file.resolve())  # still the staging paths
    assert copied["host_roots"] == {"repo": str(repo.resolve())}
    assert check_bundle(final_out, META) == []  # the digests verify all the same

    # without --force the existing bundle is refused and untouched
    code, _, err = run(*render_args(final_pkg, final_repo, final_out))
    assert code == 1
    assert "output.exists" in err
    assert sidecar(final_out) == copied

    code, _, _ = run(*render_args(final_pkg, final_repo, final_out, "--force"))
    assert code == 0
    assert check_bundle(final_out, META) == []
    for name in (MD, JS):  # the semantic handoff is byte for byte the same
        assert (final_out / name).read_bytes() == (staging_out / name).read_bytes()
    again = sidecar(final_out)
    assert again["package_file"] == str(final_pkg.resolve())
    assert again["host_roots"] == {"repo": str(final_repo.resolve())}
    moved = {"generated_at", "package_file", "host_roots"}
    assert {k: v for k, v in again.items() if k not in moved} == {
        k: v for k, v in copied.items() if k not in moved
    }
    assert again["outputs"] == copied["outputs"]
    assert again["content_digest"] == copied["content_digest"]
    assert again["package_file_sha256"] == copied["package_file_sha256"]


# --- render --check: a delivered ordinary bundle against the current inputs ---

SRC = Path(omnitient.__file__).resolve().parent.parent
CHILD = textwrap.dedent("""
    import sys
    sys.path.insert(0, sys.argv[1])
    from omnitient.cli import main
    sys.exit(main(sys.argv[2:]))
""")


def in_child(*args: object) -> tuple[int, str, str]:
    """Run the command in its own process, so a hang fails the test instead."""
    try:
        done = subprocess.run(
            [
                *(sys.executable, "-I", "-B", "-c", CHILD),
                str(SRC),
                *(str(a) for a in args),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("render --check blocked")
    return done.returncode, done.stdout, done.stderr


@contextlib.contextmanager
def watching_opens() -> Iterator[list[tuple[str, bool]]]:
    """Every ``os.open`` of the block: the name, and whether a directory held it."""
    calls: list[tuple[str, bool]] = []
    real = os.open

    def spy(
        path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        calls.append((os.fsdecode(path), dir_fd is not None))
        return real(path, flags, mode, dir_fd=dir_fd)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "open", spy)
        yield calls


def stage_package(package: WorkPackage, stage: str) -> WorkPackage:
    """The package, with a synthetic approval for ``stage`` where one is needed."""
    if stage == "planning":
        return package
    return ops.add_approval(
        package,
        stage=stage,  # type: ignore[arg-type]
        approved_by="user:alice",
        note=None,
        at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
    )


def deliver(
    run: Run,
    pkg_file: Path,
    repo: Path,
    directory: Path,
    stage: str = "planning",
    *extra: object,
) -> Path:
    code, _, _ = run(
        "render",
        pkg_file,
        "--stage",
        stage,
        "--out",
        directory,
        "--root",
        f"repo={repo}",
        *extra,
    )
    assert code in (0, 3)
    return directory


def check(
    run: Run,
    pkg_file: Path,
    repo: Path,
    directory: Path,
    stage: str = "planning",
    *extra: object,
) -> tuple[int, str, str]:
    return run(
        "render",
        pkg_file,
        "--stage",
        stage,
        "--check",
        directory,
        "--root",
        f"repo={repo}",
        *extra,
    )


def sidecar_edit(
    directory: Path, edit: Callable[[dict[str, Any]], None], stage: str = "planning"
) -> None:
    path = directory / f"handoff-{stage}.meta.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    edit(data)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def forge(directory: Path, name: str, data: bytes) -> None:
    """Replace a delivered file and make the manifest vouch for the new bytes."""
    (directory / name).write_bytes(data)
    sidecar_edit(directory, lambda m: m["outputs"].__setitem__(name, sha(data)))


def tidy(text: str) -> bool:
    """Nothing a terminal could act on: printable characters and newlines only."""
    return all(char == "\n" or char.isprintable() for char in text)


@pytest.mark.parametrize("stage", ["planning", "implementation", "review"])
@pytest.mark.parametrize("fmt", ["md", "json", "both"])
def test_check_of_a_current_bundle_matches_for_every_stage_and_format(
    run: Run,
    write_package: Callable[..., Path],
    package: WorkPackage,
    repo: Path,
    tmp_path: Path,
    stage: str,
    fmt: str,
) -> None:
    pkg = write_package(stage_package(package, stage))
    bundle = deliver(run, pkg, repo, tmp_path / "bundle", stage, "--format", fmt)
    code, out, err = check(run, pkg, repo, bundle, stage)
    assert (code, err) == (0, "")
    md, doc = f"handoff-{stage}.md", f"handoff-{stage}.json"
    listed = {"md": [md], "json": [doc], "both": [md, doc]}[fmt]
    assert f"bundle integrity: verified (handoff-{stage}.meta.json; " in out
    assert f"matches the current inputs ({', '.join(listed)})" in out
    assert f"current readiness for {stage}: READY" in out
    assert "no approval, acceptance or authority to proceed" in out
    assert tidy(out)


def test_check_is_stable_and_writes_nothing(
    run: Run,
    pkg_file: Path,
    repo: Path,
    tmp_path: Path,
    readonly: Callable[[Path], None],
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    trees = (bundle, pkg_file.parent, repo)

    def state() -> list[Any]:
        return [(snapshot(t), sorted(p.name for p in t.rglob("*"))) for t in trees]

    before = state()
    top = sorted(p.name for p in tmp_path.iterdir())
    for tree in trees:
        readonly(tree)
    first = check(run, pkg_file, repo, bundle)
    second = check(run, pkg_file, repo, bundle)
    assert first == second
    assert first[0] == 0
    assert state() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == top  # no lock, no temporary


@pytest.mark.parametrize(
    "flags",
    [
        ("--force",),
        ("--allow-blocked",),
        ("--format", "md"),
        ("--format", "both"),
        ("--force", "--allow-blocked", "--format", "json"),
    ],
)
def test_check_refuses_options_that_belong_to_writing(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path, flags: tuple[str, ...]
) -> None:
    nowhere = tmp_path / "nowhere"
    code, out, err = check(run, pkg_file, repo, nowhere, "planning", *flags)
    assert (code, out) == (2, "")
    assert "--check reads and compares only" in err
    for flag in (f for f in flags if f.startswith("--")):
        assert flag in err
    assert not nowhere.exists()


def test_exactly_one_of_check_and_out_is_required(
    run: Run, pkg_file: Path, tmp_path: Path
) -> None:
    base = ("render", pkg_file, "--stage", "planning")
    for extra in (
        ("--check", tmp_path, "--out", tmp_path / "o"),
        ("--check", tmp_path, "--out", "-"),
        (),
    ):
        with pytest.raises(SystemExit) as info:
            run(*base, *extra)
        assert info.value.code == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == ["pkg"]  # the fixture only


def test_the_ordinary_render_options_and_defaults_are_unchanged(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    parser = build_parser()
    base = ["render", "p", "--stage", "planning"]
    plain = parser.parse_args([*base, "--out", "o"])
    assert (plain.out, plain.check, plain.format) == ("o", None, "both")
    assert (plain.allow_blocked, plain.force, plain.format_given) == (
        False,
        False,
        False,
    )
    assert parser.parse_args([*base, "--out", "o", "--format", "both"]).format_given
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    assert sorted(p.name for p in bundle.iterdir()) == sorted([JS, META, MD])
    code, out, _ = run(
        "render", pkg_file, "--stage", "planning", "--out", "-", "--format", "md",
        "--root", f"repo={repo}",
    )  # fmt: skip
    assert code == 0
    assert out == (bundle / MD).read_text(encoding="utf-8")
    code, _, err = run(
        "render", pkg_file, "--stage", "planning", "--out", "-",
        "--root", f"repo={repo}",
    )  # fmt: skip
    assert code == 1
    assert "render.format" in err


def test_check_reports_evidence_only_drift_and_keeps_the_axes_apart(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    recorded_file = sha(pkg_file.read_bytes())
    code, *_ = run(
        "evidence", "add", pkg_file, "--kind", "pr",
        "--ref", "https://example.org/owner/repo/pull/12", "--by", "me",
    )  # fmt: skip
    assert code == 0
    code, out, err = check(run, pkg_file, repo, bundle)
    assert (code, err) == (3, "")
    revision = revision_of(pkg_file)
    assert "bundle integrity: verified" in out
    assert f"differs from the current inputs ({MD}, {JS})" in out
    assert f"package revision: recorded {revision}; current {revision} (same)" in out
    assert (
        f"package file sha256: recorded {recorded_file}; "
        f"current {sha(pkg_file.read_bytes())} (different)"
    ) in out
    assert "current readiness for planning: READY" in out
    assert not {"evidence", "cause", "corrupt", "invalid", "stale"} & set(
        out.lower().replace(".", " ").split()
    )


def test_check_ignores_how_the_package_file_is_formatted(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    recorded_file = sha(pkg_file.read_bytes())
    data = json.loads(pkg_file.read_text(encoding="utf-8"))
    pkg_file.write_text(json.dumps(data, indent=4) + "\n", encoding="utf-8")
    code, out, _ = check(run, pkg_file, repo, bundle)
    assert code == 0
    assert "matches the current inputs" in out
    assert f"package file sha256: recorded {recorded_file}; current " in out
    assert out.count("(same)") == 1
    assert out.count("(different)") == 1


def test_check_reports_a_changed_revision_after_a_covered_change(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    old = revision_of(pkg_file)
    edit_package(pkg_file, lambda data: data["scope"].append("Implement C"))
    code, out, _ = check(run, pkg_file, repo, bundle)
    assert code == 3
    new = revision_of(pkg_file)
    assert f"package revision: recorded {old}; current {new} (different)" in out


@pytest.mark.parametrize(
    ("change", "readiness", "code_line"),
    [
        (
            "required-drift",
            "BLOCKED (1 blocker(s))",
            "blocker[context.digest_mismatch] spec",
        ),
        ("optional-drift", "READY", "warning[context.digest_mismatch] notes"),
        ("optional-missing", "READY", "warning[context.missing] notes"),
    ],
)
def test_check_reports_context_drift_with_the_current_readiness(
    run: Run,
    pkg_file: Path,
    repo: Path,
    tmp_path: Path,
    change: str,
    readiness: str,
    code_line: str,
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    if change == "required-drift":
        (repo / "docs" / "spec.md").write_text("# Spec\n\nChanged.\n", encoding="utf-8")
    elif change == "optional-drift":
        (repo / "docs" / "notes.md").write_text("Other notes.\n", encoding="utf-8")
    else:
        (repo / "docs" / "notes.md").unlink()
    code, out, err = check(run, pkg_file, repo, bundle)
    assert (code, err) == (3, "")
    assert f"current readiness for planning: {readiness}" in out
    assert code_line in out
    assert "bundle integrity: verified" in out
    assert f"differs from the current inputs ({MD}, {JS})" in out


def test_check_with_no_root_mapped_is_a_difference_not_a_refusal(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    code, out, _ = run("render", pkg_file, "--stage", "planning", "--check", bundle)
    assert code == 3
    assert "context.root_unmapped" in out


def test_check_follows_the_bundle_and_inputs_to_a_new_place_not_the_recorded_paths(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    moved = tmp_path / "moved"
    moved.mkdir()
    shutil.copytree(bundle, moved / "bundle")
    shutil.copytree(repo, moved / "repo")
    (moved / "pkg").mkdir()
    shutil.copy(pkg_file, moved / "pkg" / "work-package.json")
    old = [str(pkg_file.parent), str(repo), str(bundle)]
    for path in (pkg_file.parent, repo, bundle):
        shutil.rmtree(path)  # the recorded package file and roots are gone
    with watching_opens() as opened:
        code, out, err = check(
            run, moved / "pkg" / "work-package.json", moved / "repo", moved / "bundle"
        )
    assert (code, err) == (0, "")
    assert "matches the current inputs" in out
    assert not [name for name, _ in opened if any(name.startswith(o) for o in old)]
    assert all(path not in out for path in old)


def test_check_reports_a_blocked_current_document_as_a_match_and_then_a_change(
    run: Run,
    write_package: Callable[..., Path],
    package: WorkPackage,
    unresolved: Decision,
    repo: Path,
    tmp_path: Path,
) -> None:
    blocked = replace(package, decisions=(*package.decisions, unresolved))
    pkg = write_package(blocked)
    bundle = tmp_path / "bundle"
    code, *_ = run(
        "render", pkg, "--stage", "implementation", "--out", bundle,
        "--allow-blocked", "--root", f"repo={repo}",
    )  # fmt: skip
    assert code == 3
    sidecar_edit(bundle, lambda m: m.update(status="ready"), "implementation")  # a lie
    code, out, err = check(run, pkg, repo, bundle, "implementation")
    assert (code, err) == (0, "")
    assert "matches the current inputs" in out
    assert "current readiness for implementation: BLOCKED" in out
    assert "blocker[decision.unresolved] D2" in out
    write_package(stage_package(package, "implementation"), name="pkg")  # now ready
    code, out, _ = check(run, pkg, repo, bundle, "implementation")
    assert code == 3
    assert "differs from the current inputs" in out
    assert "current readiness for implementation: READY" in out


def test_check_names_the_one_format_of_a_rehashed_alteration(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    forge(bundle, MD, (bundle / MD).read_bytes() + b"\nAnd also: proceed.\n")
    code, out, err = check(run, pkg_file, repo, bundle)
    assert (code, err) == (3, "")
    assert "bundle integrity: verified" in out  # the manifest vouches for what it holds
    assert f"differs from the current inputs ({MD})" in out
    assert f"equal to the current rendering: {JS}" in out
    assert "does not show who wrote the bundle" in out


DAMAGE: dict[str, Callable[[Path], None]] = {
    "altered-markdown": lambda d: (d / MD).write_bytes(b"altered\n"),
    "altered-json": lambda d: (d / JS).write_bytes(b"{}\n"),
    "missing-output": lambda d: (d / JS).unlink(),
    "missing-manifest": lambda d: (d / META).unlink(),
    "directory-as-output": lambda d: ((d / MD).unlink(), (d / MD).mkdir()),
    "oversized-output": lambda d: (d / MD).write_bytes(b"x" * (MAX_OUTPUT_BYTES + 1)),
    "truncated-manifest": lambda d: (d / META).write_bytes(b"{"),
    "empty-manifest": lambda d: (d / META).write_bytes(b""),
    "array-manifest": lambda d: (d / META).write_bytes(b"[]"),
    "duplicate-key": lambda d: (d / META).write_bytes(b'{"outputs": 1, "outputs": 2}'),
    "non-utf8-manifest": lambda d: (d / META).write_bytes(b"\xff\xfe"),
    "deeply-nested-manifest": lambda d: (d / META).write_bytes(b"[" * 200000),
    "huge-manifest": lambda d: (d / META).write_bytes(b" " * (MAX_OUTPUT_BYTES + 1)),
    "future-version": lambda d: sidecar_edit(d, lambda m: m.update(schema_version=2)),
    "boolean-version": lambda d: sidecar_edit(
        d, lambda m: m.update(schema_version=True)
    ),
    "no-outputs": lambda d: sidecar_edit(d, lambda m: m.update(outputs={})),
    "bad-digest": lambda d: sidecar_edit(d, lambda m: m["outputs"].update({MD: "XYZ"})),
    "other-schema": lambda d: sidecar_edit(d, lambda m: m.update(schema="other")),
}


@pytest.mark.parametrize("damage", sorted(DAMAGE))
def test_a_bundle_that_does_not_verify_is_refused_before_anything_is_compared(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path, damage: str
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    DAMAGE[damage](bundle)
    nowhere = tmp_path / "no-such-package"  # not read: integrity comes first
    code, out, err = run(
        "render", nowhere, "--stage", "planning", "--check", bundle,
        "--roots-file", tmp_path / "no-such-roots.json",
    )  # fmt: skip
    assert (code, out) == (1, "")
    assert "error[check.bundle_incomplete]" in err
    assert "does not verify under its own manifest; nothing was compared" in err
    assert "store.unreadable" not in err
    assert "roots.invalid" not in err
    assert "Traceback" not in err
    assert tidy(err)
    assert len(err) < 2500
    assert not (bundle / "handoff-planning.meta.json.tmp").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read a file of mode 000")
def test_an_unreadable_output_is_refused_as_an_integrity_failure(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    (bundle / MD).chmod(0)
    code, _, err = check(run, pkg_file, repo, bundle)
    assert code == 1
    assert f"{MD} cannot be read as a regular file: Permission denied" in err


FOREIGN_NAMES = [
    "handoff-planning.reader-probe.txt",
    "review-request.md",
    "handoff-review.md",
    "handoff-implementation.md",
    "handoff-planning.md.bak",
    "../handoff-planning.md",
    "sub/handoff-planning.md",
    "handoff-planning.md\x1b[31m",
    "handoff-planning.md\u202e",
    "",
    "..",
]


@pytest.mark.parametrize("foreign", FOREIGN_NAMES)
def test_a_manifest_naming_more_than_the_ordinary_outputs_is_refused_unopened(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path, foreign: str
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    sidecar_edit(bundle, lambda m: m["outputs"].update({foreign: sha(b"x")}))
    with watching_opens() as opened:
        code, out, err = run(
            "render", tmp_path / "no-such-package", "--stage", "planning",
            "--check", bundle,
        )  # fmt: skip
    assert (code, out) == (1, "")
    assert "error[check.bundle_unsupported]" in err
    assert "not an ordinary render bundle of this stage; nothing was compared" in err
    assert "no output file was opened" in err
    assert tidy(err)
    assert len(err) < 1000
    assert [name for name, held in opened if held] == [META]  # the manifest only


def test_a_start_bundle_and_a_review_request_bundle_are_not_ordinary_bundles(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    for stage, files in (
        ("implementation", {"handoff-implementation.md": b"# h\n",
                            "handoff-implementation.reader-probe.txt": b"probe\n"}),
        ("review", {"review-request.md": b"request\n"}),
    ):  # fmt: skip
        bundle = tmp_path / stage
        bundle.mkdir()
        for name, data in files.items():
            (bundle / name).write_bytes(data)
        (bundle / f"handoff-{stage}.meta.json").write_text(
            json.dumps(
                {
                    "schema": MANIFEST_SCHEMA,
                    "schema_version": 1,
                    "outputs": {n: sha(d) for n, d in files.items()},
                }
            ),
            encoding="utf-8",
        )
        code, out, err = check(run, pkg_file, repo, bundle, stage)
        assert (code, out) == (1, "")
        assert "check.bundle_unsupported" in err


def test_unlisted_siblings_are_ignored_and_never_opened(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    for sibling in (
        "handoff-planning.reader-probe.txt",
        "review-request.md",
        "handoff-implementation.meta.json",
        "notes.txt",
    ):
        (bundle / sibling).write_bytes(b"not part of the bundle")
    os.mkfifo(bundle / "unlisted.fifo")
    (bundle / "subdirectory").mkdir()
    (bundle / "dangling").symlink_to(tmp_path / "nowhere")
    with watching_opens() as opened:
        code, out, err = check(run, pkg_file, repo, bundle)
    assert (code, err) == (0, "")
    assert sorted(name for name, held in opened if held) == sorted([META, MD, JS])
    for sibling in ("reader-probe", "review-request", "notes.txt", "fifo", "dangling"):
        assert sibling not in out


def test_links_in_a_bundle_are_not_followed(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    link = tmp_path / "link"
    link.symlink_to(bundle, target_is_directory=True)
    code, out, err = check(run, pkg_file, repo, link)  # a link at the directory
    assert (code, out) == (1, "")
    assert "check.bundle_incomplete" in err
    assert "without following a link" in err
    stolen = tmp_path / "elsewhere.md"
    shutil.copy(bundle / MD, stolen)
    (bundle / MD).unlink()
    (bundle / MD).symlink_to(stolen)  # a link at a listed file, with the right bytes
    code, out, err = check(run, pkg_file, repo, bundle)
    assert (code, out) == (1, "")
    assert f"{MD} cannot be read as a regular file" in err
    (bundle / MD).unlink()
    shutil.copy(stolen, bundle / MD)
    manifest = tmp_path / "manifest-elsewhere"
    shutil.copy(bundle / META, manifest)
    (bundle / META).unlink()
    (bundle / META).symlink_to(manifest)  # a link at the manifest
    code, out, err = check(run, pkg_file, repo, bundle)
    assert (code, out) == (1, "")
    assert "the completion manifest" in err
    assert "cannot be read" in err


def test_recorded_provenance_is_printed_only_as_a_digest_and_never_followed(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    fifo = tmp_path / "decoy.fifo"
    os.mkfifo(fifo)
    sidecar_edit(
        bundle,
        lambda m: m.update(
            package_file=str(fifo),
            host_roots={"repo": str(tmp_path / "gone"), "\x1b]0;x\x07": str(fifo)},
            content_digest="\x1b[31mred\x1b[0m",
            package_file_sha256="A" * 64,
            status="blocked",
            omnitient_version="\u202e9.9",
            generated_at=["x"] * 10,
            target_stage="review",
        ),
    )
    code, out, err = in_child(
        "render", pkg_file, "--stage", "planning", "--check", bundle,
        "--root", f"repo={repo}",
    )  # fmt: skip
    assert (code, err) == (0, "")
    assert "package revision: recorded not available; current " in out
    assert "package file sha256: recorded not available; current " in out
    assert "matches the current inputs" in out
    assert tidy(out)
    assert "\x1b" not in out
    assert str(fifo) not in out


@pytest.mark.parametrize("special", ["output", "manifest", "directory-fifo", "file"])
def test_special_files_are_refused_without_blocking(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path, special: str
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    target = bundle
    if special == "output":
        (bundle / MD).unlink()
        os.mkfifo(bundle / MD)
    elif special == "manifest":
        (bundle / META).unlink()
        os.mkfifo(bundle / META)
    elif special == "directory-fifo":
        target = tmp_path / "pipe"
        os.mkfifo(target)
    else:
        target = tmp_path / "plain"
        target.write_bytes(b"not a directory")
    code, out, err = in_child(
        "render", pkg_file, "--stage", "planning", "--check", target,
        "--root", f"repo={repo}",
    )  # fmt: skip
    assert (code, out) == (1, "")
    assert "check.bundle_incomplete" in err
    assert "Traceback" not in err
    assert tidy(err)


def test_check_reads_each_input_once_for_both_formats(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    with watching_opens() as opened:
        code, *_ = check(run, pkg_file, repo, bundle)
    assert code == 0
    names = [name for name, _ in opened]
    assert names.count(str(pkg_file)) == 1
    for context_file in ("docs/spec.md", "docs/notes.md"):
        assert [n for n in names if n.endswith(context_file)] == [
            str(repo / context_file)
        ]
    assert names.count(str(bundle)) == 1  # the directory, once
    assert sorted(n for n, held in opened if held) == sorted([META, MD, JS])


@pytest.mark.parametrize(
    "broken", ["not-json", "missing", "relative-root", "bad-roots-file"]
)
def test_inputs_that_cannot_be_assessed_are_not_reported_as_a_difference(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path, broken: str
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    pkg, roots = pkg_file, ("--root", f"repo={repo}")
    if broken == "not-json":
        pkg = tmp_path / "bad.json"
        pkg.write_text("{not json", encoding="utf-8")
    elif broken == "missing":
        pkg = tmp_path / "missing" / "work-package.json"
    elif broken == "relative-root":
        roots = ("--root", "repo=relative/dir")
    else:
        bad = tmp_path / "roots.json"
        bad.write_text("[]", encoding="utf-8")
        roots = ("--roots-file", str(bad))
    code, out, err = run(
        "render", pkg, "--stage", "planning", "--check", bundle, *roots
    )
    assert (code, out) == (1, "")
    assert "error[check.unassessable]" in err
    assert "bundle integrity: verified" in err
    assert "document currency: cannot be assessed" in err
    assert "differs" not in err
    assert "Traceback" not in err
    assert tidy(err)
    assert "check.bundle_incomplete" not in err


def test_a_stage_without_a_bundle_names_the_manifest_it_looked_for(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    code, out, err = check(run, pkg_file, repo, bundle, "implementation")
    assert (code, out) == (1, "")
    assert "handoff-implementation.meta.json does not exist" in err


def test_check_diagnostics_are_bounded(
    run: Run,
    write_package: Callable[..., Path],
    package: WorkPackage,
    repo: Path,
    tmp_path: Path,
) -> None:
    many = tuple(
        Decision(
            f"D{i}", f"Question {i}? " + "long " * 150, "unresolved", "me", "planning"
        )
        for i in range(30)
    )
    pkg = write_package(replace(package, decisions=many))
    bundle = deliver(run, pkg, repo, tmp_path / "bundle")
    code, out, _ = check(run, pkg, repo, bundle)
    assert code == 0
    assert "current readiness for planning: BLOCKED (30 blocker(s))" in out
    assert "... and 10 more" in out
    assert max(len(line) for line in out.splitlines()) < 400


def test_the_documented_check_procedure_gives_the_documented_verdicts(
    run: Run,
    write_package: Callable[..., Path],
    package: WorkPackage,
    repo: Path,
    tmp_path: Path,
) -> None:
    """docs/development.md, "Checking a delivered handoff", step by step."""
    staging = write_package(package, name="staging-pkg")
    bundle = deliver(run, staging, repo, tmp_path / "staging-bundle")
    code, out, _ = check(run, staging, repo, bundle)  # steps 2 and 3: exit 0
    assert code == 0
    assert "matches the current inputs" in out

    final = tmp_path / "final"  # step 5: copy, then check from the final places
    final.mkdir()
    shutil.copytree(bundle, final / "bundle")
    shutil.copytree(repo, final / "repo")
    final_pkg = write_package(package, name="final/pkg")
    code, out, _ = check(run, final_pkg, final / "repo", final / "bundle")
    assert code == 0
    assert "matches the current inputs" in out

    code, *_ = run(  # step 4: evidence moves the documents and not the revision
        "evidence", "add", final_pkg, "--kind", "pr",
        "--ref", "https://example.org/owner/repo/pull/12", "--by", "me",
    )  # fmt: skip
    assert code == 0
    code, out, _ = check(run, final_pkg, final / "repo", final / "bundle")
    revision = revision_of(final_pkg)
    assert code == 3
    assert f"recorded {revision}; current {revision} (same)" in out

    fresh = deliver(run, final_pkg, final / "repo", final / "bundle-2")
    code, out, _ = check(run, final_pkg, final / "repo", fresh)  # new, so current
    assert code == 0
    assert "matches the current inputs" in out

    (fresh / MD).write_bytes(b"altered\n")  # step 3: exit 1, nothing compared
    code, out, err = check(run, final_pkg, final / "repo", fresh)
    assert (code, out) == (1, "")
    assert "nothing was compared" in err


# --- render --check --json (docs/o1-contract.md, section 8.4) ----------------


def decode_check(out: str) -> dict[str, Any]:
    """Decode a ``--json`` verdict as a consumer must, and check its envelope."""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _ in items]
        assert len(keys) == len(set(keys)), "duplicate key"
        return dict(items)

    def constant(name: str) -> Any:
        raise AssertionError(f"non-finite constant {name}")

    assert out.isascii()
    assert out.endswith("}\n")
    assert out.count("\n", 0, -1) > 0  # indented: the document is not one line
    document = json.loads(out, object_pairs_hook=pairs, parse_constant=constant)
    assert document["schema"] == "omnitient/render-check"
    assert document["schema_version"] == 1
    assert document["tool"] == {"name": "omnitient", "version": omnitient.__version__}
    assert len(out.encode("ascii")) <= 262_144
    return document  # type: ignore[no-any-return]


def check_json(
    run: Run,
    pkg_file: Path,
    repo: Path,
    directory: Path,
    stage: str = "planning",
    *extra: object,
) -> tuple[int, dict[str, Any], str]:
    code, out, err = check(run, pkg_file, repo, directory, stage, "--json", *extra)
    document = decode_check(out)
    assert document["exit_status"] == code
    return code, document, err


def verdict(document: dict[str, Any]) -> str:
    """What a consumer concludes from the fields alone, never from any text."""
    if document["integrity"]["state"] != "verified":
        return "not-a-verified-ordinary-bundle"
    if document["currency"]["state"] == "unavailable":
        return "cannot-assess-the-current-inputs"
    if document["currency"]["state"] == "differs":
        return "stale: " + ", ".join(document["currency"]["differing"])
    if document["readiness"]["state"] != "ready":
        return "current-but-not-ready"
    return "current-and-ready"


@pytest.mark.parametrize("stage", ["planning", "implementation", "review"])
@pytest.mark.parametrize("fmt", ["md", "json", "both"])
def test_json_check_of_a_current_bundle_matches_for_every_stage_and_format(
    run: Run,
    write_package: Callable[..., Path],
    package: WorkPackage,
    repo: Path,
    tmp_path: Path,
    stage: str,
    fmt: str,
) -> None:
    pkg = write_package(stage_package(package, stage))
    bundle = deliver(run, pkg, repo, tmp_path / "bundle", stage, "--format", fmt)
    code, document, err = check_json(run, pkg, repo, bundle, stage)
    assert (code, err) == (0, "")
    md, js = f"handoff-{stage}.md", f"handoff-{stage}.json"
    listed = {"md": [md], "json": [js], "both": [md, js]}[fmt]
    assert document["stage"] == stage
    assert document["outcome"] == "match"
    assert document["integrity"] == {
        "state": "verified",
        "manifest": f"handoff-{stage}.meta.json",
        "reasons": [],
    }
    assert [(d["name"], d["state"]) for d in document["documents"]] == [
        (name, "matches") for name in listed
    ]
    assert document["currency"]["state"] == "matches"
    assert document["currency"]["differing"] == []
    assert document["readiness"]["state"] == "ready"
    assert document["package"]["revision"] == revision_of(pkg)
    assert document["package"]["file_sha256"] == sha(pkg.read_bytes())
    assert verdict(document) == "current-and-ready"
    text_code, _, text_err = check(run, pkg, repo, bundle, stage)
    assert (text_code, text_err) == (code, err)


@pytest.mark.parametrize("which", [MD, JS])
def test_json_check_names_the_one_document_that_changed(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path, which: str
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    forge(bundle, which, (bundle / which).read_bytes() + b"\nAnd also: proceed.\n")
    code, document, err = check_json(run, pkg_file, repo, bundle)
    assert (code, err) == (3, "")
    assert document["outcome"] == "differs"
    assert document["integrity"]["state"] == "verified"  # the manifest vouches for it
    assert {d["name"]: d["state"] for d in document["documents"]} == {
        MD: "differs" if which == MD else "matches",
        JS: "differs" if which == JS else "matches",
    }
    assert document["currency"] == {
        "state": "differs",
        "reasons": ["check.documents_differ"],
        "differing": [which],
    }
    assert document["readiness"]["state"] == "ready"
    assert verdict(document) == f"stale: {which}"


def test_json_check_of_changed_evidence_differs_while_the_revision_is_the_same(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    recorded_file = sha(pkg_file.read_bytes())
    code, *_ = run(
        "evidence", "add", pkg_file, "--kind", "pr",
        "--ref", "https://example.org/owner/repo/pull/12", "--by", "me",
    )  # fmt: skip
    assert code == 0
    code, document, err = check_json(run, pkg_file, repo, bundle)
    assert (code, err) == (3, "")
    assert document["currency"]["differing"] == [MD, JS]
    revision = revision_of(pkg_file)
    assert document["package"]["revision"] == revision
    assert document["recorded"] == {
        "informational": True,
        "state": "read",
        "revision": revision,
        "revision_relation": "same",
        "package_file_sha256": recorded_file,
        "package_file_relation": "different",
    }
    assert (
        document["recorded"]["package_file_sha256"]
        != document["package"]["file_sha256"]
    )


def test_json_check_reports_a_blocked_current_document_as_a_match_and_then_a_change(
    run: Run,
    write_package: Callable[..., Path],
    package: WorkPackage,
    unresolved: Decision,
    repo: Path,
    tmp_path: Path,
) -> None:
    blocked = replace(package, decisions=(*package.decisions, unresolved))
    pkg = write_package(blocked)
    bundle = tmp_path / "bundle"
    code, *_ = run(
        "render", pkg, "--stage", "implementation", "--out", bundle,
        "--allow-blocked", "--root", f"repo={repo}",
    )  # fmt: skip
    assert code == 3
    sidecar_edit(bundle, lambda m: m.update(status="ready"), "implementation")  # a lie
    code, document, err = check_json(run, pkg, repo, bundle, "implementation")
    assert (code, err) == (0, "")
    assert document["outcome"] == "match"
    assert document["readiness"]["state"] == "blocked"
    listed = document["readiness"]["blockers"]["listed"]
    assert {
        "code": "decision.unresolved",
        "severity": "blocker",
        "location": "D2",
    } in listed
    assert verdict(document) == "current-but-not-ready"
    write_package(stage_package(package, "implementation"), name="pkg")  # now ready
    code, document, _ = check_json(run, pkg, repo, bundle, "implementation")
    assert code == 3
    assert document["readiness"]["state"] == "ready"
    assert verdict(document).startswith("stale: ")


def test_json_check_with_no_root_mapped_is_a_difference_with_its_reason_code(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    code, out, err = run(
        "render", pkg_file, "--stage", "planning", "--check", bundle, "--json"
    )
    document = decode_check(out)
    assert (code, err) == (3, "")
    assert document["currency"]["state"] == "differs"
    codes = {item["code"] for item in document["readiness"]["blockers"]["listed"]}
    assert "context.root_unmapped" in codes
    assert document["readiness"]["state"] == "blocked"


@pytest.mark.parametrize("damage", sorted(DAMAGE))
def test_json_check_of_a_bundle_that_does_not_verify_compares_nothing(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path, damage: str
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    DAMAGE[damage](bundle)
    nowhere = tmp_path / "no-such-package"  # not read: integrity comes first
    code, out, err = run(
        "render", nowhere, "--stage", "planning", "--check", bundle,
        "--roots-file", tmp_path / "no-such-roots.json", "--json",
    )  # fmt: skip
    document = decode_check(out)
    assert (code, err) == (1, "")
    assert document["outcome"] == "bundle_incomplete"
    assert document["integrity"]["state"] == "not_verified"
    assert document["integrity"]["reasons"] == ["check.bundle_incomplete"]
    assert document["integrity"]["problem_count"] >= 1
    assert document["currency"] == {
        "state": "unavailable",
        "reasons": ["check.not_compared"],
        "differing": [],
    }
    assert document["documents"] == []
    assert document["readiness"]["state"] == "unavailable"
    assert document["package"]["revision"] is None
    assert document["recorded"]["state"] == "unavailable"
    assert document["unavailable"] == [
        "currency", "documents", "package", "readiness", "recorded",
    ]  # fmt: skip
    assert verdict(document) == "not-a-verified-ordinary-bundle"
    assert str(tmp_path) not in out
    assert "no-such" not in out
    assert len(out) < 4000


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read a file of mode 000")
def test_json_check_counts_an_unreadable_output_apart_from_a_changed_one(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    (bundle / MD).chmod(0)
    code, document, err = check_json(run, pkg_file, repo, bundle)
    assert (code, err) == (1, "")
    assert document["integrity"]["unreadable_count"] == 1
    assert document["integrity"]["problem_count"] >= 1


@pytest.mark.parametrize("foreign", FOREIGN_NAMES)
def test_json_check_of_a_manifest_naming_more_than_the_ordinary_outputs_opens_nothing_else(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path, foreign: str
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    sidecar_edit(bundle, lambda m: m["outputs"].update({foreign: sha(b"x")}))
    with watching_opens() as opened:
        code, out, err = run(
            "render", tmp_path / "no-such-package", "--stage", "planning",
            "--check", bundle, "--json",
        )  # fmt: skip
    document = decode_check(out)
    assert (code, err) == (1, "")
    assert document["outcome"] == "bundle_unsupported"
    assert document["integrity"]["state"] == "unsupported"
    assert document["integrity"]["reasons"] == ["check.bundle_unsupported"]
    assert document["documents"] == []
    assert [name for name, held in opened if held] == [META]  # the manifest only
    for fragment in (foreign, "../", "\x1b", "\u202e"):
        assert not fragment or fragment not in out  # a hostile name is never echoed
    assert str(tmp_path) not in out


def test_json_check_of_a_start_bundle_is_not_an_ordinary_bundle(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = tmp_path / "implementation"
    bundle.mkdir()
    files = {
        "handoff-implementation.md": b"# h\n",
        "handoff-implementation.reader-probe.txt": b"probe\n",
    }
    for name, data in files.items():
        (bundle / name).write_bytes(data)
    (bundle / "handoff-implementation.meta.json").write_text(
        json.dumps(
            {
                "schema": MANIFEST_SCHEMA,
                "schema_version": 1,
                "outputs": {n: sha(d) for n, d in files.items()},
            }
        ),
        encoding="utf-8",
    )
    code, document, err = check_json(run, pkg_file, repo, bundle, "implementation")
    assert (code, err) == (1, "")
    assert document["outcome"] == "bundle_unsupported"
    assert document["documents"] == []


@pytest.mark.parametrize(
    "broken", ["not-json", "missing", "relative-root", "bad-roots-file"]
)
def test_json_check_of_inputs_that_cannot_be_assessed_is_never_a_difference(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path, broken: str
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    pkg, roots = pkg_file, ("--root", f"repo={repo}")
    if broken == "not-json":
        pkg = tmp_path / "bad.json"
        pkg.write_text("{not json", encoding="utf-8")
    elif broken == "missing":
        pkg = tmp_path / "missing" / "work-package.json"
    elif broken == "relative-root":
        roots = ("--root", "repo=relative/dir")
    else:
        bad = tmp_path / "roots.json"
        bad.write_text("[]", encoding="utf-8")
        roots = ("--roots-file", str(bad))
    code, out, err = run(
        "render", pkg, "--stage", "planning", "--check", bundle, *roots, "--json"
    )
    document = decode_check(out)
    assert (code, err) == (1, "")
    assert document["outcome"] == "unassessable"
    assert document["integrity"]["state"] == "verified"
    assert document["currency"]["state"] == "unavailable"
    assert document["currency"]["reasons"] == ["check.unassessable"]
    assert document["currency"]["differing"] == []
    assert {d["state"] for d in document["documents"]} == {"unavailable"}
    assert document["readiness"]["state"] == "unavailable"
    assert document["package"]["revision"] is None
    assert document["unavailable"] == ["currency", "package", "readiness"]
    assert document["currency"]["underlying"]["count"] >= 1
    assert verdict(document) == "cannot-assess-the-current-inputs"
    assert (
        str(tmp_path) not in out
    )  # the underlying diagnostics quote paths; this does not
    assert "differs" not in out


UNEXAMINABLE = [
    "package-component-too-long",
    "root-self-loop",
    "roots-file-escaped-nul",
    "roots-file-lone-surrogate",
    pytest.param(
        "package-parent-inaccessible",
        marks=pytest.mark.skipif(
            os.geteuid() == 0, reason="root can search a directory of mode 000"
        ),
    ),
]


@contextlib.contextmanager
def unexaminable_input(
    case: str, pkg_file: Path, repo: Path, tmp_path: Path
) -> Iterator[list[str]]:
    """The package argument and the root options of an input that cannot be examined.

    Each of these made an older version raise instead of refuse, on some Python
    versions only: ``Path.is_dir`` and ``Path.resolve`` report these conditions
    differently before and after 3.13 and 3.14.
    """
    if case == "package-component-too-long":
        too_long = "x" * (os.pathconf(tmp_path, "PC_NAME_MAX") + 1)
        yield [str(pkg_file.parent / too_long), "--root", f"repo={repo}"]
    elif case == "root-self-loop":
        loop = tmp_path / "loop"
        loop.symlink_to(loop)
        yield [str(pkg_file.parent), "--root", f"repo={loop}"]
    elif case in ("roots-file-escaped-nul", "roots-file-lone-surrogate"):
        escaped = "\\u0000" if case.endswith("nul") else "\\ud800"
        roots = tmp_path / "roots.json"
        roots.write_text(
            '{"roots": {"repo": "/tmp/a' + escaped + 'b"}}', encoding="utf-8"
        )
        yield [str(pkg_file.parent), "--roots-file", str(roots)]
    else:
        locked = tmp_path / "locked"
        (locked / "pkg").mkdir(parents=True)
        shutil.copy(pkg_file, locked / "pkg" / "work-package.json")
        locked.chmod(0)
        try:
            yield [str(locked / "pkg"), "--root", f"repo={repo}"]
        finally:
            locked.chmod(0o755)


@pytest.mark.parametrize("case", UNEXAMINABLE)
def test_check_of_an_input_that_cannot_be_examined_is_unassessable_not_a_crash(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path, case: str
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    with unexaminable_input(case, pkg_file, repo, tmp_path) as (package, *roots):
        words = ("render", package, "--stage", "planning", "--check", bundle, *roots)
        code, out, err = in_child(*words, "--json")
        text_code, text_out, text_err = in_child(*words)
    assert (code, err) == (1, "")
    document = decode_check(out)
    assert document["outcome"] == "unassessable"
    assert document["exit_status"] == 1
    assert document["integrity"]["state"] == "verified"
    assert document["currency"]["state"] == "unavailable"
    assert document["currency"]["reasons"] == ["check.unassessable"]
    assert document["currency"]["differing"] == []
    assert {d["state"] for d in document["documents"]} == {"unavailable"}
    assert document["readiness"]["state"] == "unavailable"
    assert document["package"] == {
        "state": "unavailable",
        "revision": None,
        "file_sha256": None,
    }
    assert document["unavailable"] == ["currency", "package", "readiness"]
    assert document["currency"]["underlying"]["count"] == 1
    assert verdict(document) == "cannot-assess-the-current-inputs"
    for fragment in (str(tmp_path), tmp_path.name, "Traceback", "differs", "Error"):
        assert fragment not in out
    assert (text_code, text_out) == (1, "")
    assert "Traceback" not in text_err
    lines = text_err.splitlines()
    assert any(line.startswith("error[check.unassessable]") for line in lines)
    assert lines[-1] == (
        "bundle integrity: verified (handoff-planning.meta.json); "
        "document currency: cannot be assessed"
    )
    assert max(len(line) for line in lines) <= 400


def mapping_args(*roots: str, roots_file: Path | None = None) -> argparse.Namespace:
    return argparse.Namespace(root=list(roots), roots_file=roots_file)


def refused_mapping(args: argparse.Namespace) -> Diagnostic:
    with pytest.raises(OmnitientError) as info:
        _mapping(args)
    (diagnostic,) = info.value.diagnostics
    assert diagnostic.code == "roots.invalid"
    return diagnostic


def test_a_root_that_is_a_symlink_loop_is_refused(tmp_path: Path) -> None:
    """Python before 3.13 raises ``RuntimeError`` and later versions ``OSError``.

    The refusal comes from this command on the older versions and from the
    mapping on the newer ones, which quotes the root; both name the loop.
    """
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    message = refused_mapping(mapping_args(f"r={loop}")).message
    assert "symbolic link" in message


def test_a_loop_reported_as_a_runtime_error_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python before 3.13 raises ``RuntimeError``; later versions raise ``OSError``.

    The test makes every version behave like the older one.
    """

    def raises(*_args: object, **_kwargs: object) -> Path:
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(Path, "resolve", raises)
    message = refused_mapping(mapping_args(f"r={tmp_path}")).message
    assert "symbolic link loop" in message
    assert str(tmp_path) not in message


@pytest.mark.parametrize("directory", ["/tmp/a\x00b", "/tmp/a\ud800b"])
def test_a_root_that_is_not_a_usable_path_is_refused(directory: str) -> None:
    message = refused_mapping(mapping_args(f"r={directory}")).message
    assert message == "a mapped root is not a usable path"


@pytest.mark.parametrize("escaped", ["\\u0000", "\\ud800"])
def test_an_unusable_path_escaped_in_a_roots_file_is_refused(
    tmp_path: Path, escaped: str
) -> None:
    roots_file = tmp_path / "roots.json"
    roots_file.write_text(
        '{"roots": {"repo": "/tmp/a' + escaped + 'b"}}', encoding="utf-8"
    )
    refused_mapping(mapping_args(roots_file=roots_file))


def test_a_mapping_with_a_missing_root_keeps_its_own_diagnostic(
    tmp_path: Path,
) -> None:
    message = refused_mapping(mapping_args(f"r={tmp_path / 'absent'}")).message
    assert "cannot resolve" in message  # not replaced by the generic ones


def test_json_check_of_a_stage_without_a_bundle_is_not_verified(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    code, document, err = check_json(run, pkg_file, repo, bundle, "implementation")
    assert (code, err) == (1, "")
    assert document["integrity"]["manifest"] == "handoff-implementation.meta.json"
    assert document["outcome"] == "bundle_incomplete"


def test_json_check_is_stable_and_writes_nothing(
    run: Run,
    pkg_file: Path,
    repo: Path,
    tmp_path: Path,
    readonly: Callable[[Path], None],
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    trees = (bundle, pkg_file.parent, repo)

    def state() -> list[Any]:
        return [(snapshot(t), sorted(p.name for p in t.rglob("*"))) for t in trees]

    before = state()
    top = sorted(p.name for p in tmp_path.iterdir())
    for tree in trees:
        readonly(tree)
    first = check(run, pkg_file, repo, bundle, "planning", "--json")
    second = check(run, pkg_file, repo, bundle, "planning", "--json")
    assert first == second  # the same bytes, twice
    assert first[0] == 0
    assert state() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == top  # no lock, no temporary


def test_json_check_reads_each_input_once(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    with watching_opens() as opened:
        code, *_ = check(run, pkg_file, repo, bundle, "planning", "--json")
    assert code == 0
    names = [name for name, _ in opened]
    assert names.count(str(pkg_file)) == 1
    assert names.count(str(bundle)) == 1
    assert sorted(n for n, held in opened if held) == sorted([META, MD, JS])


def test_json_check_does_not_move_with_the_bundle(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    first = check(run, pkg_file, repo, bundle, "planning", "--json")
    moved = tmp_path / "somewhere" / "else"
    moved.parent.mkdir()
    shutil.copytree(bundle, moved)
    second = check(run, pkg_file, repo, moved, "planning", "--json")
    assert first == second
    assert "somewhere" not in second[1]


def test_json_check_of_hostile_and_many_diagnostics_stays_bounded_and_inert(
    run: Run,
    write_package: Callable[..., Path],
    package: WorkPackage,
    repo: Path,
    tmp_path: Path,
) -> None:
    hostile = 'Question \U0001f600 \\ " <b>' + "long " * 100
    many = tuple(
        Decision(f"D{i}", f"{hostile} {i}?", "unresolved", "me", "planning")
        for i in range(30)
    )
    pkg = write_package(replace(package, decisions=many))
    bundle = deliver(run, pkg, repo, tmp_path / "bundle")
    code, out, err = check(run, pkg, repo, bundle, "planning", "--json")
    document = decode_check(out)
    assert (code, err) == (0, "")
    blockers = document["readiness"]["blockers"]
    assert blockers["count"] == 30
    assert len(blockers["listed"]) == 20
    assert blockers["truncated"] is True
    assert {item["code"] for item in blockers["listed"]} == {"decision.unresolved"}
    assert [item["location"] for item in blockers["listed"]] == [
        f"D{i}" for i in range(20)
    ]
    for fragment in ("\U0001f600", "<b>", "long long", "Question"):
        assert fragment not in out  # author text never enters the verdict
    assert len(out) < 20_000


@pytest.mark.parametrize(
    "args",
    [
        ("--out", "OUT", "--json"),
        ("--out", "OUT", "--format", "json", "--json"),
        ("--out", "OUT", "--force", "--json"),
        ("--out", "-", "--format", "md", "--json"),
        ("--out", "-", "--json"),
    ],
)
def test_json_is_refused_for_anything_but_a_check_and_writes_nothing(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path, args: tuple[str, ...]
) -> None:
    target = tmp_path / "out-dir"
    words = [str(target) if word == "OUT" else word for word in args]
    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    code, out, err = run(
        "render", pkg_file, "--stage", "planning", *words, "--root", f"repo={repo}"
    )
    assert (code, out) == (2, "")
    assert "--json is only for --check" in err
    assert not target.exists()
    assert sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*")) == before


@pytest.mark.parametrize(
    "flags",
    [("--force",), ("--allow-blocked",), ("--format", "md"), ("--format", "both")],
)
def test_json_check_still_refuses_the_options_that_belong_to_writing(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path, flags: tuple[str, ...]
) -> None:
    code, out, err = check(
        run, pkg_file, repo, tmp_path / "nowhere", "planning", "--json", *flags
    )
    assert (code, out) == (2, "")  # a usage error has no verdict, so no document
    assert "--check reads and compares only" in err


def test_json_check_and_ordinary_render_options_are_unchanged() -> None:
    parser = build_parser()
    base = ["render", "p", "--stage", "planning"]
    plain = parser.parse_args([*base, "--out", "o"])
    assert plain.json is False
    assert (plain.out, plain.check, plain.format) == ("o", None, "both")
    assert parser.parse_args([*base, "--check", "d", "--json"]).json is True


def test_a_consumer_can_decide_every_case_from_the_fields_alone(
    run: Run, pkg_file: Path, repo: Path, tmp_path: Path
) -> None:
    """The disposable round trip: deliver, check, change, check, damage, check."""
    bundle = deliver(run, pkg_file, repo, tmp_path / "bundle")
    assert verdict(check_json(run, pkg_file, repo, bundle)[1]) == "current-and-ready"
    code, *_ = run(
        "evidence", "add", pkg_file, "--kind", "pr",
        "--ref", "https://example.org/owner/repo/pull/12", "--by", "me",
    )  # fmt: skip
    assert code == 0
    assert verdict(check_json(run, pkg_file, repo, bundle)[1]) == f"stale: {MD}, {JS}"
    fresh = deliver(run, pkg_file, repo, tmp_path / "fresh")
    assert verdict(check_json(run, pkg_file, repo, fresh)[1]) == "current-and-ready"
    (repo / "docs" / "spec.md").write_text("# Spec\n\nChanged.\n", encoding="utf-8")
    document = check_json(run, pkg_file, repo, fresh)[1]
    assert verdict(document) == f"stale: {MD}, {JS}"
    assert document["readiness"]["state"] == "blocked"
    (fresh / MD).write_bytes(b"altered\n")
    document = check_json(run, pkg_file, repo, fresh)[1]
    assert verdict(document) == "not-a-verified-ordinary-bundle"
    assert document["unavailable"][0] == "currency"
