# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""``omnitient start`` and the project skill that wraps it (docs/start-contract.md)."""

from __future__ import annotations

import contextlib
import errno
import fnmatch
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Collection, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, NamedTuple

import pytest

import omnitient
from conftest import NOTES_TEXT, SPEC_TEXT, sha
from omnitient import cli, ops, render, start
from omnitient.cli import build_parser, main
from omnitient.context import build_host_mapping, resolve_context
from omnitient.errors import refusal
from omnitient.model import Decision, WorkPackage
from omnitient.overview_render import escape_text
from omnitient.serialize import content_digest, dumps, sha256_hex
from omnitient.start import HANDOFF_FILE, PROBE_FILE, Facts
from omnitient.store import load_package, read_bundle

Run = Callable[..., tuple[int, str, str]]
Write = Callable[..., Path]
StrPath = str | os.PathLike[str]

ROOT = Path(__file__).parent.parent
SKILL = ROOT / ".claude" / "skills" / "omnitient-start"
TOKEN = re.compile(r"^preview token: (\S+)$", re.MULTILINE)


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str]) -> Run:
    def invoke(*args: object) -> tuple[int, str, str]:
        code = main([str(a) for a in args])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return invoke


@pytest.fixture(autouse=True)
def target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The target checkout, which is also the working directory, as in a session.

    Every test starts there, as a session does.
    """
    directory = tmp_path / "target"
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


@pytest.fixture
def out(tmp_path: Path) -> Path:
    """A handoff directory that does not exist yet and is outside the target."""
    return tmp_path / "handoff-out"


def approve(pkg: WorkPackage) -> WorkPackage:
    return ops.add_approval(
        pkg,
        stage="implementation",
        approved_by="user:alice",
        note=None,
        at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
    )


class Session:
    """Preview, then start, the way the skill does."""

    def __init__(self, run: Run, pkg_file: Path, repo: Path, out: Path) -> None:
        self.run, self.pkg_file, self.repo, self.out = run, pkg_file, repo, out

    def preview(self, *extra: object, out: Path | None = None) -> tuple[int, str, str]:
        return self.run(
            "start", "preview", "--root", f"repo={self.repo}", "--out",
            out or self.out, *extra, "--", self.pkg_file,
        )  # fmt: skip

    def token(self, *extra: object) -> str:
        code, stdout, err = self.preview(*extra)
        assert code == 0, err
        match = TOKEN.search(stdout)
        assert match, stdout
        return match.group(1)

    def handoff(
        self, token: str, out: Path | None = None, *extra: object
    ) -> tuple[int, str, str]:
        return self.run(
            "start", "handoff", "--root", f"repo={self.repo}", "--expect-preview",
            token, "--out", out or self.out, *extra, "--", self.pkg_file,
        )  # fmt: skip


@pytest.fixture
def session(
    run: Run, write_package: Write, approved: WorkPackage, repo: Path, out: Path
) -> Session:
    return Session(run, write_package(approved), repo, out)


def ready_document(approved: WorkPackage, repo: Path) -> bytes:
    mapping = build_host_mapping([f"repo={repo}"])
    handoff = render.build_handoff(
        approved, resolve_context(approved, mapping), "implementation"
    )
    return render.render_format(handoff, "md")


def with_context_text(
    package: WorkPackage, repo: Path, text: str, write_package: Write
) -> Path:
    """An approved package whose required spec file holds ``text``."""
    (repo / "docs" / "spec.md").write_text(text, encoding="utf-8")
    spec = replace(package.context[0], sha256=sha(text))
    return write_package(approve(replace(package, context=(spec, package.context[1]))))


class TestPreview:
    def test_shows_what_the_owner_decides_on_and_no_handoff(
        self, session: Session, approved: WorkPackage, target: Path, tmp_path: Path
    ) -> None:
        before = sorted(tmp_path.rglob("*"))
        code, stdout, _ = session.preview()
        assert code == 0
        loaded = load_package(session.pkg_file)
        document = ready_document(approved, session.repo)
        for expected in (
            "status: READY",
            "package: demo/init/wp1",
            "title: Demo package",
            f"revision: {content_digest(approved)}",
            "implementation approval: current (A1, implementation) by user:alice",
            f"package file sha256: {loaded.file_sha256}",
            f"    repo = {session.repo.resolve()}",
            f"target checkout: {target.resolve()}",
            "target checkout identity: device",
            "target checkout is the working directory of this command: yes",
            "the branch, HEAD and local modifications are not observed",
            "checkout git entry: absent",
            "may differ from the target): none",
            f"handoff directory: {session.out} (new, outside the target)",
            "    - Implement A",
            "    - No C",
            "enforcement: none by omnitient",
            f"handoff renders: {len(document)} bytes, sha256 {sha256_hex(document)}",
            "reading plan: ",
        ):
            assert expected in stdout
        assert TOKEN.search(stdout)
        assert "no usable handoff token" not in stdout
        assert "and so of the session" not in stdout
        assert "Build the thing." not in stdout
        assert "The spec says" not in stdout
        assert sorted(tmp_path.rglob("*")) == before
        assert not session.out.exists()

    def test_lists_which_inputs_are_embedded_or_referenced(
        self, run: Run, write_package: Write, package: WorkPackage, repo: Path,
        out: Path,
    ) -> None:  # fmt: skip
        spec, notes = package.context
        gone = replace(notes, id="gone", path="docs/missing.md", mode="reference")
        pkg = approve(
            replace(package, context=(spec, replace(notes, mode="reference"), gone))
        )
        (repo / "docs" / "notes.md").write_text("drifted\n", encoding="utf-8")
        code, stdout, _ = Session(run, write_package(pkg), repo, out).preview()
        assert code == 0, stdout
        assert "    - spec repo:docs/spec.md embed required: embedded" in stdout
        assert "notes repo:docs/notes.md reference optional: not embedded" in stdout
        assert "gone repo:docs/missing.md reference optional: not embedded" in stdout
        assert "The spec says" not in stdout

    def test_a_reference_mode_input_is_listed_as_referenced(
        self, run: Run, write_package: Write, package: WorkPackage, repo: Path,
        out: Path,
    ) -> None:  # fmt: skip
        spec = replace(package.context[0], mode="reference")
        pkg = approve(replace(package, context=(spec,)))
        code, stdout, _ = Session(run, write_package(pkg), repo, out).preview()
        assert code == 0
        assert "referenced (path and digest only)" in stdout

    def test_a_root_that_differs_from_the_target_is_information_not_a_refusal(
        self, session: Session
    ) -> None:
        code, stdout, _ = session.preview()
        assert code == 0
        assert "context roots may differ from the target): none" in stdout
        assert TOKEN.search(stdout)

    def test_a_render_that_cannot_succeed_is_not_previewed_as_ready(
        self, session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(render, "MAX_OUTPUT_BYTES", 100)
        code, stdout, err = session.preview()
        assert code == 1
        assert "output.too_large" in err
        assert "status: READY" not in stdout


class TestNoUsableToken:
    """An informational preview may show readiness but never a usable token."""

    def reasons(self, stdout: str) -> list[str]:
        return re.findall(r"^no usable handoff token: (.*)$", stdout, re.MULTILINE)

    def test_a_target_that_is_not_the_working_directory(
        self, session: Session, tmp_path: Path
    ) -> None:
        other = tmp_path / "other"
        other.mkdir()
        code, stdout, _ = session.preview("--checkout", other)
        assert code == 0
        assert "status: READY" in stdout
        assert "target checkout is the working directory of this command: NO" in stdout
        assert "not the working directory of this command" in self.reasons(stdout)[0]
        assert not TOKEN.search(stdout)
        assert "preview token" not in stdout

    def test_a_missing_handoff_directory_proposal(
        self, run: Run, write_package: Write, approved: WorkPackage, repo: Path
    ) -> None:
        code, stdout, _ = run(
            "start", "preview", "--root", f"repo={repo}", "--", write_package(approved)
        )
        assert code == 0
        assert "handoff directory: none proposed" in stdout
        assert "no handoff directory was proposed" in self.reasons(stdout)[0]
        assert not TOKEN.search(stdout)

    @pytest.mark.parametrize(
        ("make", "text"),
        [
            ("inside", "is inside the target checkout"),
            ("target", "is inside the target checkout"),
            ("exists", "already exists"),
            ("file", "already exists"),
            ("orphan", "has no existing parent directory"),
        ],
    )
    def test_an_unusable_handoff_directory(
        self, session: Session, target: Path, tmp_path: Path, make: str, text: str
    ) -> None:
        proposed = {
            "inside": target / "handoff",
            "target": target,
            "exists": tmp_path / "taken",
            "file": tmp_path / "afile",
            "orphan": tmp_path / "no" / "parent" / "dir",
        }[make]
        if make == "exists":
            proposed.mkdir()
        if make == "file":
            proposed.write_text("x", encoding="utf-8")
        code, stdout, _ = session.preview(out=proposed)
        assert code == 0
        assert f"NOT USABLE, it {text}" in stdout
        assert text in self.reasons(stdout)[0]
        assert not TOKEN.search(stdout)

    def test_a_handoff_that_cannot_be_read_under_the_procedure(
        self,
        run: Run,
        write_package: Write,
        package: WorkPackage,
        repo: Path,
        out: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        text = "\n".join(["x" * 2000, "ok"]) + "\n"
        pkg_file = with_context_text(package, repo, text, write_package)
        monkeypatch.setattr(start, "MAX_LONG_LINES", 0)
        code, stdout, _ = Session(run, pkg_file, repo, out).preview()
        assert code == 0
        assert "reading plan: cannot be established" in stdout
        assert "bounded reading procedure" in self.reasons(stdout)[0]
        assert not TOKEN.search(stdout)


HANDOFF_WRITE = (
    "  written by 'omnitient start handoff' after the go-ahead: the new handoff "
    "directory "
)
HANDOFF_WRITE_TAIL = (
    ", outside the target (it creates the directory and never writes into one "
    "that exists)"
)


def write_block(stdout: str) -> list[str]:
    """The lines of the preview's write scope, from its heading to enforcement."""
    lines = stdout.splitlines()
    first = lines.index("proposed write scope:")
    last = next(i for i, line in enumerate(lines) if line.startswith("  enforcement:"))
    return lines[first : last + 1]


class TestWriteScope:
    """What the preview says it writes, what the later handoff writes, and no more.

    The preview writes nothing; the handoff creates the new directory; every other
    effect of the session is neither known to the command nor covered by the preview.
    Nothing here binds, verifies or confines such an effect: the wording is not a
    fact of the token, and no permission or option changes.
    """

    def handoff_lines(self, block: list[str]) -> list[str]:
        return [line for line in block if line.startswith(HANDOFF_WRITE)]

    def test_a_ready_preview_shows_the_handoff_directory_as_the_handoff_write(
        self, session: Session, tmp_path: Path
    ) -> None:
        before = sorted(tmp_path.rglob("*"))
        code, stdout, _ = session.preview()
        assert code == 0
        block = write_block(stdout)
        expected = f"{HANDOFF_WRITE}{session.out}{HANDOFF_WRITE_TAIL}"
        assert [line for line in block if "written by" in line] == [
            start.PREVIEW_WRITES_LINE,
            expected,
        ]
        assert f"handoff directory: {session.out} (new, outside the target)" in stdout
        assert (
            block.index(start.PREVIEW_WRITES_LINE)
            < block.index(expected)
            < block.index(start.OTHER_EFFECTS_LINE)
            < block.index("  package scope:")
        )
        assert TOKEN.search(stdout)
        assert sorted(tmp_path.rglob("*")) == before
        assert not session.out.exists()

    def test_the_fixed_statements_say_what_this_command_does_not_cover(
        self, session: Session
    ) -> None:
        _, stdout, _ = session.preview()
        block = write_block(stdout)
        other = next(line for line in block if "other effects of the session" in line)
        assert other == start.OTHER_EFFECTS_LINE
        for part in (
            "scratch directories and check byproducts",
            "retained evidence, reports and archives",
            "not known to this command and not covered by this preview",
            "cannot authorize, verify or confine them",
            "declares any of them in a separate message before the go-ahead",
        ):
            assert part in other, part
        # Nothing says or implies that nothing else is written, and the exclusion that
        # contradicted the handoff directory is gone.
        for phrase in (
            "anything outside the target checkout",
            "nothing else",
            "no other write",
            "only the target",
            "nothing outside",
        ):
            assert phrase not in stdout, phrase
        assert "mapped roots that lie outside the target (read only)" in stdout
        assert "commits, pushes and publication" in stdout
        assert "enforcement: none by omnitient" in stdout

    @pytest.mark.parametrize("case", ["no_out", "exists", "inside", "not_cwd"])
    def test_no_directory_is_named_as_a_write_where_no_handoff_can_start(
        self, session: Session, target: Path, tmp_path: Path, case: str
    ) -> None:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        proposed = {
            "no_out": None,
            "exists": tmp_path / "taken",
            "inside": target / "handoff",
            "not_cwd": session.out,
        }[case]
        if case == "exists" and proposed is not None:
            proposed.mkdir()
        if case == "no_out":
            code, stdout, _ = session.run(
                "start", "preview", "--root", f"repo={session.repo}", "--",
                session.pkg_file,
            )  # fmt: skip
        elif case == "not_cwd":
            code, stdout, _ = session.preview("--checkout", elsewhere)
        else:
            code, stdout, _ = session.preview(out=proposed)
        assert code == 0
        assert "no usable handoff token" in stdout
        assert not TOKEN.search(stdout)
        block = write_block(stdout)
        assert start.PREVIEW_WRITES_LINE in block
        assert start.NO_HANDOFF_WRITE_LINE in block
        assert start.OTHER_EFFECTS_LINE in block
        assert not self.handoff_lines(block)
        if proposed is not None:
            assert str(proposed) not in "\n".join(block)

    def test_an_unreadable_handoff_names_no_directory_as_a_write(
        self,
        run: Run,
        write_package: Write,
        package: WorkPackage,
        repo: Path,
        out: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        text = "\n".join(["x" * 2000, "ok"]) + "\n"
        pkg_file = with_context_text(package, repo, text, write_package)
        monkeypatch.setattr(start, "MAX_LONG_LINES", 0)
        code, stdout, _ = Session(run, pkg_file, repo, out).preview()
        assert code == 0
        assert "reading plan: cannot be established" in stdout
        block = write_block(stdout)
        assert start.NO_HANDOFF_WRITE_LINE in block
        assert not self.handoff_lines(block)
        assert str(out) not in "\n".join(block)

    def test_a_blocked_preview_withholds_the_whole_write_scope(
        self, run: Run, write_package: Write, package: WorkPackage, repo: Path,
        out: Path,
    ) -> None:  # fmt: skip
        code, stdout, err = Session(run, write_package(package), repo, out).preview()
        assert code == 3
        assert "proposed write scope: withheld while the package is blocked" in stdout
        for text in ("written by", "other effects of the session", "package scope:"):
            assert text not in stdout
            assert text not in err

    def test_a_hostile_directory_is_escaped_once_and_cannot_forge_a_line(
        self, session: Session, tmp_path: Path
    ) -> None:
        hostile = tmp_path / f"out {TestDisplayIsEscaped.HOSTILE}"
        code, stdout, err = session.preview(out=hostile)
        assert code == 0, err
        expected = f"{HANDOFF_WRITE}{escape_text(str(hostile))}{HANDOFF_WRITE_TAIL}"
        lines = stdout.splitlines()
        assert expected in lines
        # The path holds no backslash of its own, so a doubled one would be a second
        # escaping.
        assert "\\\\" not in expected
        assert "\\x0a" in expected
        assert "\\x1b" in expected
        assert not [line for line in lines if line.startswith("forged")]
        assert "\x1b" not in stdout
        assert TOKEN.search(stdout)

    def test_the_wording_is_not_part_of_the_token(
        self, session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token = session.token()
        monkeypatch.setattr(
            start, "_scope_lines", lambda *_a, **_k: ["proposed write scope: other"]
        )
        code, stdout, err = session.preview()
        assert code == 0, err
        match = TOKEN.search(stdout)
        assert match
        assert match.group(1) == token
        assert "proposed write scope: other" in stdout
        code, _, err = session.handoff(token)
        assert code == 0, err


class TestBlocked:
    """A blocked package yields a refusal and nothing an agent could act on."""

    def assert_no_work(self, stdout: str, err: str) -> None:
        assert "preview token" not in stdout
        assert "proposed write scope: withheld" in stdout
        for text in (
            "Build the thing.",
            "Implement A",
            "Implement B",
            "No C",
            "The spec says",
            "declared inputs",
            "handoff renders",
        ):
            assert text not in stdout
            assert text not in err

    def test_missing_approval(
        self, run: Run, write_package: Write, package: WorkPackage, repo: Path,
        out: Path,
    ) -> None:  # fmt: skip
        code, stdout, err = Session(run, write_package(package), repo, out).preview()
        assert code == 3
        assert "status: BLOCKED" in stdout
        assert "blocker[approval.missing]" in stdout
        self.assert_no_work(stdout, err)

    def test_stale_approval(
        self, run: Run, write_package: Write, approved: WorkPackage, repo: Path,
        out: Path,
    ) -> None:  # fmt: skip
        pkg_file = write_package(replace(approved, objective="A different goal."))
        code, stdout, err = Session(run, pkg_file, repo, out).preview()
        assert code == 3
        assert "blocker[approval.stale]" in stdout
        assert "implementation approval: stale" in stdout
        self.assert_no_work(stdout, err)

    def test_unresolved_root(
        self, run: Run, write_package: Write, approved: WorkPackage, out: Path
    ) -> None:
        code, stdout, err = run(
            "start", "preview", "--out", out, "--", write_package(approved)
        )
        assert code == 3
        assert "blocker[context.root_unmapped]" in stdout
        self.assert_no_work(stdout, err)

    def test_context_drift_before_start_blocks_the_handoff_and_writes_nothing(
        self, session: Session
    ) -> None:
        token = session.token()
        (session.repo / "docs" / "spec.md").write_text("changed\n", encoding="utf-8")
        code, stdout, err = session.handoff(token)
        assert code == 3
        assert "blocker[context.digest_mismatch]" in stdout
        self.assert_no_work(stdout, err)
        assert not session.out.exists()

    def test_unresolved_decision(
        self, run: Run, write_package: Write, approved: WorkPackage,
        unresolved: Decision, repo: Path, out: Path,
    ) -> None:  # fmt: skip
        pkg = replace(approved, decisions=(*approved.decisions, unresolved))
        code, stdout, err = Session(run, write_package(pkg), repo, out).preview()
        assert code == 3
        assert "blocker[decision.unresolved]" in stdout
        self.assert_no_work(stdout, err)


class TestHandoff:
    def test_writes_the_renderers_ready_output_and_verifies_it(
        self, session: Session, approved: WorkPackage
    ) -> None:
        code, stdout, err = session.handoff(session.token())
        assert code == 0, err
        document = ready_document(approved, session.repo)
        out = session.out
        assert (out / HANDOFF_FILE).read_bytes() == document
        assert (out / PROBE_FILE).read_bytes() == start.probe_document()
        bundle = read_bundle(out, "handoff-implementation.meta.json")
        assert bundle.files == {
            HANDOFF_FILE: document,
            PROBE_FILE: start.probe_document(),
        }
        assert f"handoff bytes: {len(document)}" in stdout
        assert f"handoff sha256: {sha256_hex(document)}" in stdout
        assert "stored bytes verified against the manifest" in stdout
        assert "is not verified by this command" in stdout
        assert "reading plan: " in stdout
        assert "handoff file:" in stdout
        assert "reader probe file:" in stdout
        # It is the document `render` produces.
        code, direct, _ = session.run(
            "render", session.pkg_file, "--stage", "implementation", "--out", "-",
            "--format", "md", "--root", f"repo={session.repo}",
        )  # fmt: skip
        assert code == 0
        assert direct.encode() == document

    def test_an_existing_directory_is_never_reused(self, session: Session) -> None:
        token = session.token()
        session.out.mkdir()
        (session.out / "mine.txt").write_text("keep", encoding="utf-8")
        code, stdout, err = session.handoff(token)
        assert code == 1
        assert "error[start.out_exists]" in err
        assert "already exists" in err
        assert stdout == ""
        assert [p.name for p in session.out.iterdir()] == ["mine.txt"]
        assert (session.out / "mine.txt").read_text(encoding="utf-8") == "keep"

    def test_an_empty_existing_directory_is_not_reused_either(
        self, session: Session
    ) -> None:
        token = session.token()
        session.out.mkdir()
        code, _, err = session.handoff(token)
        assert code == 1
        assert "start.out_exists" in err
        assert list(session.out.iterdir()) == []

    def test_a_delivered_directory_cannot_be_started_into_again(
        self, session: Session
    ) -> None:
        token = session.token()
        assert session.handoff(token)[0] == 0
        before = (session.out / HANDOFF_FILE).read_bytes()
        code, _, err = session.handoff(token)
        assert code == 1
        assert "start.out_exists" in err
        assert "--force" not in err
        assert (session.out / HANDOFF_FILE).read_bytes() == before

    def test_the_write_step_itself_refuses_a_directory_that_exists(
        self, tmp_path: Path
    ) -> None:
        taken = tmp_path / "taken"
        taken.mkdir()
        with pytest.raises(cli.OmnitientError) as raised:
            cli._publish_for_start(taken, "implementation", {}, None, None)  # type: ignore[arg-type]
        assert raised.value.diagnostics[0].code == "start.out_exists"
        assert list(taken.iterdir()) == []

    def test_the_destination_inside_the_target_is_refused_by_the_write_step(
        self, session: Session, target: Path
    ) -> None:
        inside = target / "handoff"
        forged = forge_destination(session.token(), inside)
        code, stdout, err = session.handoff(forged, inside)
        assert code == 1
        assert "error[start.out_inside_checkout]" in err
        assert stdout == ""
        assert list(target.iterdir()) == []

    def test_a_target_that_is_not_the_working_directory_is_refused(
        self, session: Session, tmp_path: Path
    ) -> None:
        other = tmp_path / "other"
        other.mkdir()
        code, stdout, err = session.handoff(session.token(), None, "--checkout", other)
        assert code == 1
        assert "error[start.checkout_not_cwd]" in err
        assert stdout == ""
        assert not session.out.exists()

    def test_a_bundle_that_does_not_verify_is_not_reported_as_delivered(
        self, session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token = session.token()
        real = cli.read_bundle

        def tampered(directory: Path, name: str) -> object:
            (directory / HANDOFF_FILE).write_bytes(b"truncated")
            return real(directory, name)

        monkeypatch.setattr(cli, "read_bundle", tampered)
        code, stdout, err = session.handoff(token)
        assert code == 1
        assert "output.conflict" in err
        assert "handoff delivered" not in stdout
        self.assert_start_advice(err)

    def assert_start_advice(self, err: str) -> None:
        assert "--force" not in err
        assert "Re-run the command" not in err
        assert "re-run the command" not in err
        assert "preview again naming a new directory with --out" in err

    @pytest.mark.parametrize(
        "message",
        [
            "an earlier write was probably interrupted; remove the listed files or use --force)",
            "already exist (use --force to replace them); nothing existing was touched",
            "nothing was written. Re-run the command.",
            "the bundle changed, so check the bundle and re-run the command.",
        ],
    )
    def test_publication_advice_is_one_this_command_supports(
        self, session: Session, monkeypatch: pytest.MonkeyPatch, message: str
    ) -> None:
        token = session.token()

        def failing(*_a: object, **_k: object) -> None:
            raise refusal("output.exists", message)

        monkeypatch.setattr(cli, "publish_bundle", failing)
        code, stdout, err = session.handoff(token)
        assert code == 1
        assert stdout == ""
        assert "error[output.exists]" in err
        self.assert_start_advice(err)
        assert not session.out.exists()  # it was created empty, so it is removed

    def test_a_render_over_the_bound_is_refused_before_anything_is_written(
        self, session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token = session.token()
        monkeypatch.setattr(render, "MAX_OUTPUT_BYTES", 100)
        code, stdout, err = session.handoff(token)
        assert code == 1
        assert "output.too_large" in err
        assert "handoff delivered" not in stdout
        assert not session.out.exists()

    def test_a_handoff_that_cannot_be_read_is_refused_before_anything_is_written(
        self,
        run: Run,
        write_package: Write,
        package: WorkPackage,
        repo: Path,
        out: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pkg_file = with_context_text(package, repo, "x" * 2000 + "\n", write_package)
        session = Session(run, pkg_file, repo, out)
        token = session.token()
        monkeypatch.setattr(start, "MAX_LONG_LINES", 0)
        code, stdout, err = session.handoff(token)
        assert code == 1
        assert "error[start.unreadable]" in err
        assert stdout == ""
        assert not out.exists()


MANIFEST_FILE = f"handoff-{start.START_STAGE}.meta.json"
BUNDLE = (HANDOFF_FILE, PROBE_FILE, MANIFEST_FILE)


def current_umask() -> int:
    mask = os.umask(0o077)
    os.umask(mask)
    return mask


@contextlib.contextmanager
def umask(mask: int) -> Iterator[None]:
    """Run the block under ``mask``, then restore the test process's own umask."""
    previous = os.umask(mask)
    try:
        yield
    finally:
        os.umask(previous)


def modes(directory: Path) -> dict[str, int]:
    """The permission bits of ``directory`` (as ``.``) and of every entry in it."""
    found = {".": stat.S_IMODE(directory.lstat().st_mode)}
    for entry in directory.iterdir():
        found[entry.name] = stat.S_IMODE(entry.lstat().st_mode)
    return found


class Creations:
    """The permission bits each named directory or file had the moment it existed.

    A final mode says nothing about a file that was broadly readable while it was
    being written and narrowed afterwards, so the creating call is observed.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, names: Collection[str]) -> None:
        self.seen: dict[str, int] = {}
        real_mkdir, real_open = os.mkdir, os.open

        def mkdir(
            path: StrPath, mode: int = 0o777, *, dir_fd: int | None = None
        ) -> None:
            real_mkdir(path, mode, dir_fd=dir_fd)
            name = Path(os.fsdecode(path)).name
            if name in names:
                info = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
                self.seen[name] = stat.S_IMODE(info.st_mode)

        def open_(
            path: StrPath, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
        ) -> int:
            fd: int = real_open(path, flags, mode, dir_fd=dir_fd)
            name = Path(os.fsdecode(path)).name
            if flags & os.O_CREAT and name in names:
                self.seen[name] = stat.S_IMODE(os.fstat(fd).st_mode)
            return fd

        monkeypatch.setattr(os, "mkdir", mkdir)
        monkeypatch.setattr(os, "open", open_)


class TestHandoffIsPrivate:
    """The handoff is the owner's alone under any umask (start-contract.md 1.3)."""

    PRIVATE: ClassVar[dict[str, int]] = {
        ".": 0o700,
        HANDOFF_FILE: 0o600,
        PROBE_FILE: 0o600,
        MANIFEST_FILE: 0o600,
    }

    @pytest.fixture
    def creations(self, monkeypatch: pytest.MonkeyPatch, out: Path) -> Creations:
        return Creations(monkeypatch, {out.name, *BUNDLE})

    def assert_never_shared(self, creations: Creations, out: Path) -> None:
        assert set(creations.seen) == {out.name, *BUNDLE}, creations.seen
        shared = {n: oct(b) for n, b in creations.seen.items() if b & 0o077}
        assert shared == {}, "group or others had access while it was created"

    def deliver(self, session: Session, mask: int) -> tuple[int, str, str, int]:
        token = session.token()
        with umask(mask):
            code, stdout, err = session.handoff(token)
            kept = current_umask()
        return code, stdout, err, kept

    @pytest.mark.parametrize("mask", [0o000, 0o002, 0o022, 0o027, 0o077], ids=oct)
    def test_the_directory_and_its_files_are_private_under_any_umask(
        self, session: Session, creations: Creations, mask: int
    ) -> None:
        code, stdout, err, kept = self.deliver(session, mask)
        assert code == 0, err
        assert "omnitient start: handoff delivered" in stdout
        assert kept == mask, "the caller's umask is kept"
        assert modes(session.out) == self.PRIVATE
        self.assert_never_shared(creations, session.out)
        bundle = read_bundle(session.out, MANIFEST_FILE)
        assert bundle.files[HANDOFF_FILE] == (session.out / HANDOFF_FILE).read_bytes()

    @pytest.mark.parametrize("mask", [0o277, 0o477, 0o700, 0o777], ids=oct)
    def test_a_umask_that_masks_the_owners_own_bits_still_gives_a_private_bundle(
        self, session: Session, creations: Creations, mask: int
    ) -> None:
        code, stdout, err, kept = self.deliver(session, mask)
        assert code == 0, err
        assert "omnitient start: handoff delivered" in stdout
        assert kept == mask
        assert modes(session.out) == self.PRIVATE
        self.assert_never_shared(creations, session.out)

    def test_an_existing_directory_keeps_its_own_bits(self, session: Session) -> None:
        token = session.token()
        session.out.mkdir()
        session.out.chmod(0o755)
        with umask(0o000):
            code, stdout, err = session.handoff(token)
            kept = current_umask()
        assert code == 1
        assert "error[start.out_exists]" in err
        assert stdout == ""
        assert kept == 0o000
        assert modes(session.out) == {".": 0o755}, "an existing path is never changed"

    def test_a_directory_that_cannot_be_created_keeps_the_umask(
        self, session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token = session.token()
        real = os.mkdir

        def refused(
            path: StrPath, mode: int = 0o777, *, dir_fd: int | None = None
        ) -> None:
            if Path(os.fsdecode(path)).name == session.out.name:
                raise PermissionError(errno.EACCES, "Permission denied")
            real(path, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "mkdir", refused)
        with umask(0o000):
            code, stdout, err = session.handoff(token)
            kept = current_umask()
        assert code == 1
        assert "error[start.out_unwritable]" in err
        assert "Permission denied" in err
        assert stdout == ""
        assert kept == 0o000
        assert not session.out.exists()

    def test_a_failed_publication_leaves_nothing_shared_and_keeps_the_umask(
        self, session: Session, creations: Creations, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token = session.token()
        real = cli.read_bundle

        def tampered(directory: Path, name: str) -> object:
            (directory / HANDOFF_FILE).write_bytes(b"truncated")
            return real(directory, name)

        monkeypatch.setattr(cli, "read_bundle", tampered)
        with umask(0o000):
            code, stdout, err = session.handoff(token)
            kept = current_umask()
        assert code == 1
        assert "output.conflict" in err
        assert "handoff delivered" not in stdout
        assert kept == 0o000
        # What was written is left, as before, and stays the owner's alone.
        assert modes(session.out) == self.PRIVATE
        self.assert_never_shared(creations, session.out)

    def test_a_publication_that_fails_before_any_file_removes_the_directory(
        self, session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token = session.token()

        def failing(*_a: object, **_k: object) -> None:
            raise refusal("output.unwritable", "cannot write")

        monkeypatch.setattr(cli, "publish_bundle", failing)
        with umask(0o000):
            code, _, err = session.handoff(token)
            kept = current_umask()
        assert code == 1
        assert "error[output.unwritable]" in err
        assert kept == 0o000
        assert not session.out.exists()

    def test_the_preview_and_render_are_unchanged(
        self, session: Session, tmp_path: Path
    ) -> None:
        with umask(0o022):
            first = session.preview()
            code, _, err = session.run(
                "render", session.pkg_file, "--stage", "implementation",
                "--out", tmp_path / "rendered", "--format", "md",
                "--root", f"repo={session.repo}",
            )  # fmt: skip
        assert first == session.preview()
        assert not session.out.exists()
        assert code == 0, err
        assert modes(tmp_path / "rendered") == {
            ".": 0o755,
            "handoff-implementation.md": 0o644,
            MANIFEST_FILE: 0o644,
        }, "render keeps the umask's modes (o1-contract.md section 10)"


def forge_destination(token: str, destination: Path) -> str:
    """A well-formed token for another destination, as a hostile caller could build."""
    facts = start.parse_token(token)
    values = list(facts.values)
    values[6] = sha256_hex(os.fsencode(destination.resolve()))
    return Facts(tuple(values)).token


class TestChangeSincePreview:
    """What was confirmed must still be what is found, or nothing starts."""

    def assert_refused(
        self, result: tuple[int, str, str], what: set[str], out: Path
    ) -> None:
        code, stdout, err = result
        assert code == 1
        assert "error[start.changed]" in err
        assert {name for name in start.FACT_NAMES if name in err} == what
        assert stdout == ""
        assert not out.exists()

    def test_nothing_changed_starts(self, session: Session) -> None:
        assert session.handoff(session.token())[0] == 0

    def test_a_changed_package_file_that_the_revision_does_not_cover(
        self, session: Session
    ) -> None:
        token = session.token()
        code, _, _ = session.run(
            "evidence", "add", session.pkg_file, "--kind", "commit", "--ref",
            "abcdef1", "--by", "user:alice",
        )  # fmt: skip
        assert code == 0
        self.assert_refused(
            session.handoff(token), {"package file contents"}, session.out
        )

    def test_a_changed_revision(
        self, session: Session, approved: WorkPackage, write_package: Write
    ) -> None:
        token = session.token()
        write_package(replace(approved, objective="Something else."))
        self.assert_refused(
            session.handoff(token), {"revision", "package file contents"}, session.out
        )

    def test_an_identical_copy_of_the_package_elsewhere(
        self, session: Session, tmp_path: Path
    ) -> None:
        token = session.token()
        copy = tmp_path / "copy"
        copy.mkdir()
        shutil.copy(session.pkg_file, copy / "work-package.json")
        session.pkg_file = copy / "work-package.json"
        self.assert_refused(
            session.handoff(token), {"package file location"}, session.out
        )

    def test_an_alternate_root_mapping_is_caught_before_any_context_is_read(
        self, session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token = session.token()
        twin = tmp_path / "twin"
        shutil.copytree(session.repo, twin)  # identical contents, other mapping

        def forbidden(*_a: object, **_k: object) -> None:
            raise AssertionError("context was read before the expectations matched")

        monkeypatch.setattr(cli, "resolve_context", forbidden)
        session.repo = twin
        self.assert_refused(session.handoff(token), {"root mappings"}, session.out)

    def test_an_extra_root_mapping(self, session: Session, tmp_path: Path) -> None:
        token = session.token()
        extra = tmp_path / "extra"
        extra.mkdir()
        result = session.handoff(token, None, "--root", f"more={extra}")
        self.assert_refused(result, {"root mappings"}, session.out)

    def test_a_different_handoff_directory_is_caught_before_context_is_read(
        self, session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token = session.token()
        elsewhere = tmp_path / "elsewhere-out"

        def forbidden(*_a: object, **_k: object) -> None:
            raise AssertionError("context was read before the expectations matched")

        monkeypatch.setattr(cli, "resolve_context", forbidden)
        self.assert_refused(
            session.handoff(token, elsewhere), {"handoff directory"}, elsewhere
        )
        assert not session.out.exists()

    def test_a_different_checkout(
        self, session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token = session.token()
        other = tmp_path / "other"
        other.mkdir()
        monkeypatch.chdir(other)
        self.assert_refused(
            session.handoff(token),
            {"target checkout location", "target checkout identity"},
            session.out,
        )

    def test_a_directory_replaced_at_the_same_path(
        self,
        session: Session,
        target: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        token = session.token()
        monkeypatch.chdir(tmp_path)
        # The old directory stays, so the new one cannot reuse its inode number.
        target.rename(tmp_path / "moved")
        target.mkdir()
        monkeypatch.chdir(target)
        self.assert_refused(
            session.handoff(token), {"target checkout identity"}, session.out
        )

    def test_a_previewed_name_that_became_a_link_to_another_checkout(
        self,
        session: Session,
        target: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        token = session.token("--checkout", target)
        monkeypatch.chdir(tmp_path)
        target.rename(tmp_path / "moved")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        target.symlink_to(elsewhere, target_is_directory=True)
        monkeypatch.chdir(target)
        # Re-resolving the expected path would now name the same directory as
        # the actual one and accept this; the confirmed location is compared.
        result = session.handoff(token, None, "--checkout", target)
        self.assert_refused(
            result,
            {"target checkout location", "target checkout identity"},
            session.out,
        )

    def test_an_optional_input_that_vanishes_keeps_it_ready_but_changes_the_handoff(
        self, session: Session
    ) -> None:
        token = session.token()
        (session.repo / "docs" / "notes.md").unlink()
        code, stdout, err = session.preview()
        assert code == 0, err  # still READY: the input is only optional
        assert "status: READY" in stdout
        assert (
            "notes repo:docs/notes.md embed optional: not embedded (missing)" in stdout
        )
        self.assert_refused(session.handoff(token), {"rendered handoff"}, session.out)

    def test_an_optional_input_that_appears_changes_the_handoff(
        self, session: Session
    ) -> None:
        notes = session.repo / "docs" / "notes.md"
        saved = notes.read_bytes()
        notes.unlink()
        token = session.token()
        notes.write_bytes(saved)
        self.assert_refused(session.handoff(token), {"rendered handoff"}, session.out)

    def test_an_optional_input_whose_contents_changed(self, session: Session) -> None:
        token = session.token()
        (session.repo / "docs" / "notes.md").write_text("other\n", encoding="utf-8")
        self.assert_refused(session.handoff(token), {"rendered handoff"}, session.out)

    def test_nothing_is_created_when_the_rendered_handoff_differs(
        self, session: Session, tmp_path: Path
    ) -> None:
        token = session.token()
        (session.repo / "docs" / "notes.md").unlink()
        before = sorted(tmp_path.rglob("*"))
        session.handoff(token)
        assert sorted(tmp_path.rglob("*")) == before

    def test_a_token_carries_fingerprints_and_no_paths(self, session: Session) -> None:
        token = session.token()
        facts = start.parse_token(token)
        assert len(facts.values) == len(start.FACT_NAMES) == 8
        assert all(re.fullmatch(r"[0-9a-f]{64}", v) for v in facts.values)
        assert str(session.pkg_file.parent) not in token
        assert str(session.out) not in token
        assert facts.changed_from(facts) == []

    def test_facts_name_exactly_what_differs(self) -> None:
        base = Facts(tuple(str(i) * 64 for i in range(8)))
        other = Facts(("a" * 64, *base.values[1:7], "b" * 64))
        assert other.changed_from(base) == [start.FACT_NAMES[0], start.FACT_NAMES[7]]
        assert other.changed_from(base, early_only=True) == [start.FACT_NAMES[0]]
        assert start.parse_token(base.token) == base


class TestCheckout:
    def test_file_as_checkout_is_refused(self, session: Session) -> None:
        code, _, err = session.preview("--checkout", session.pkg_file)
        assert code == 1
        assert "not a directory" in err

    def test_git_internals_are_not_a_checkout(
        self, session: Session, target: Path
    ) -> None:
        inner = target / ".git" / "hooks"
        inner.mkdir(parents=True)
        code, stdout, err = session.preview("--checkout", inner)
        assert code == 1
        assert "'.git'" in err
        assert stdout == ""

    def test_git_entry_is_reported_but_is_not_isolation(
        self, run: Run, write_package: Write, approved: WorkPackage, repo: Path,
        out: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        (repo / ".git").mkdir()
        monkeypatch.chdir(repo)
        code, stdout, _ = Session(run, write_package(approved), repo, out).preview()
        assert code == 0
        assert "checkout git entry: present" in stdout
        assert "is the mapped root 'repo'" in stdout
        assert "a Git directory alone is no isolation" in stdout

    def test_package_file_inside_the_target_is_said_so(self, session: Session) -> None:
        code, stdout, _ = session.preview("--checkout", session.pkg_file.parent)
        assert code == 0
        assert "package file inside target checkout: yes" in stdout

    def test_relations_to_mapped_roots(self, tmp_path: Path) -> None:
        outer, inner = tmp_path / "outer", tmp_path / "outer" / "inner"
        stray = tmp_path / "stray"
        roots = {"outer": outer, "inner": inner}
        assert start.root_relations(outer, roots) == [
            "contains the mapped root 'inner'",
            "is the mapped root 'outer'",
        ]
        assert start.root_relations(inner, roots) == [
            "is the mapped root 'inner'",
            "lies inside the mapped root 'outer'",
        ]
        assert start.root_relations(stray, roots) == ["none"]
        assert start.root_relations(stray, {}) == ["none"]


class TestDisplayIsEscaped:
    """Host paths are data: they cannot forge a line of any output of `start`."""

    FORGED = "forged: yes"
    HOSTILE = f"x\n{FORGED}\x1b[2J"

    def error_lines(self, err: str) -> list[str]:
        return [ln for ln in err.splitlines() if ln.startswith(("error[", "warning["))]

    def assert_safe(self, text: str) -> None:
        assert not [ln for ln in text.splitlines() if ln.startswith("forged")]
        assert "\x1b" not in text

    def test_paths_with_newlines_and_escapes_cannot_forge_preview_lines(
        self,
        run: Run,
        approved: WorkPackage,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        checkout = tmp_path / f"checkout {self.HOSTILE}"
        checkout.mkdir()
        monkeypatch.chdir(checkout)
        repo = tmp_path / f"repo {self.HOSTILE}"
        (repo / "docs").mkdir(parents=True)
        (repo / "docs" / "spec.md").write_text(SPEC_TEXT, encoding="utf-8")
        (repo / "docs" / "notes.md").write_text(NOTES_TEXT, encoding="utf-8")
        pkg_dir = tmp_path / f"pkg {self.HOSTILE}"
        pkg_dir.mkdir()
        (pkg_dir / "work-package.json").write_bytes(dumps(approved))
        out = tmp_path / f"out {self.HOSTILE}"
        code, stdout, err = run(
            "start", "preview", "--root", f"repo={repo}", "--out", out, "--", pkg_dir
        )
        assert code == 0, err
        self.assert_safe(stdout)
        assert self.FORGED in stdout  # present, but only inside an escaped line
        assert "\\x0a" in stdout
        assert "\\x1b" in stdout
        assert "handoff directory:" in stdout

    def test_a_missing_package_cannot_forge_lines(
        self, run: Run, tmp_path: Path
    ) -> None:
        code, stdout, err = run("start", "preview", "--", tmp_path / self.HOSTILE)
        assert code == 1
        assert stdout == ""
        self.assert_safe(err)
        assert len(self.error_lines(err)) == 1
        assert "\\x0a" in err

    def test_a_bad_roots_file_cannot_forge_lines(
        self, run: Run, write_package: Write, approved: WorkPackage, tmp_path: Path
    ) -> None:
        code, stdout, err = run(
            "start", "preview", "--roots-file", tmp_path / self.HOSTILE, "--",
            write_package(approved),
        )  # fmt: skip
        assert code == 1
        assert stdout == ""
        self.assert_safe(err)
        assert len(self.error_lines(err)) == 1
        assert "roots.invalid" in err

    def test_a_bad_checkout_cannot_forge_lines(
        self, session: Session, tmp_path: Path
    ) -> None:
        code, stdout, err = session.preview("--checkout", tmp_path / self.HOSTILE)
        assert code == 1
        assert stdout == ""
        self.assert_safe(err)
        assert len(self.error_lines(err)) == 1

    def test_a_publication_failure_cannot_forge_lines(
        self, session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        hostile_out = tmp_path / f"out {self.HOSTILE}"
        code, stdout, err = session.preview(out=hostile_out)
        assert code == 0
        match = TOKEN.search(stdout)
        assert match

        def failing(*_a: object, **_k: object) -> None:
            raise refusal("output.conflict", f"cannot publish in {hostile_out}")

        monkeypatch.setattr(cli, "publish_bundle", failing)
        code, stdout, err = session.handoff(match.group(1), hostile_out)
        assert code == 1
        self.assert_safe(err)
        assert len(self.error_lines(err)) == 1
        assert "output.conflict" in err

    def test_usage_errors_cannot_forge_lines(self) -> None:
        for argv in (
            ["start", "preview", f"--bad{self.HOSTILE}".replace(" ", "")],
            ["start", f"bad {self.HOSTILE}"],
        ):
            with pytest.raises(SystemExit) as raised:
                main(argv)
            assert raised.value.code == 2

    def test_usage_error_text_is_escaped(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            main(["start", "preview", "--bad\x1b[2Jx", "--", "p"])
        captured = capsys.readouterr().err
        assert "\x1b" not in captured
        assert "\\x1b" in captured

    def test_other_commands_keep_their_output(self, run: Run, tmp_path: Path) -> None:
        code, _, err = run("validate", tmp_path / "no\x07such")
        assert code == 1
        assert "\x07" in err  # unchanged: only `start` escapes


class TestUsage:
    def test_handoff_needs_a_token_and_a_directory(
        self, write_package: Write, approved: WorkPackage, out: Path
    ) -> None:
        pkg_file = str(write_package(approved))
        with pytest.raises(SystemExit) as raised:
            main(["start", "handoff", "--out", str(out), "--", pkg_file])
        assert raised.value.code == 2
        with pytest.raises(SystemExit) as raised:
            main(["start", "handoff", "--expect-preview", "x", "--", pkg_file])
        assert raised.value.code == 2

    @pytest.mark.parametrize(
        "bad",
        [
            "abc",
            "",
            "omnitient-start-2",
            "omnitient-start-1." + "a." * 7 + "a",
            "omnitient-start-2." + "a." * 7 + "a",
        ],
    )
    def test_malformed_tokens_are_a_usage_error(
        self, session: Session, bad: str
    ) -> None:
        code, stdout, err = session.handoff(bad)
        assert code == 2
        assert stdout == ""
        assert "preview token" in err
        assert not session.out.exists()

    def test_the_preview_takes_no_token(self, session: Session) -> None:
        with pytest.raises(SystemExit) as raised:
            session.preview("--expect-preview", "x")
        assert raised.value.code == 2


class TestReadingPlan:
    def test_pages_anchors_and_probe(self) -> None:
        text = "".join(f"line {i} of the document\n" for i in range(1, 451))
        plan = start.reading_plan(text.encode())
        assert plan.lines == 450
        assert [(p.first, p.last) for p in plan.pages] == [
            (1, 200),
            (201, 400),
            (401, 450),
        ]
        assert plan.pages[1].head == "line 201 of the "
        assert plan.pages[1].tail == " 400 of the document"[-16:]
        assert plan.long_lines == ()
        assert (
            plan.probe_lines == 1
        )  # the longest ordinary line fits the first probe line
        assert plan.establishable

    def test_an_unterminated_last_line_counts(self) -> None:
        plan = start.reading_plan(b"a\nb")
        assert plan.lines == 2
        assert plan.pages[0].tail == "b"

    def test_long_lines_get_a_tail_and_ordinary_ones_the_probe(self) -> None:
        text = "short\n" + "y" * 900 + "\n" + "z" * 3000 + "ENDS-HERE-12345\n"
        plan = start.reading_plan(text.encode())
        assert [(n.number, n.length, n.tail) for n in plan.long_lines] == [
            (3, 3015, "z" * 1 + "ENDS-HERE-12345")
        ]
        assert plan.probe_lines == 5  # 900 characters need the 1024-character line

    def test_the_bound_on_long_lines(self) -> None:
        many = ("x" * 2000 + "\n") * (start.MAX_LONG_LINES + 1)
        plan = start.reading_plan(many.encode())
        assert not plan.establishable
        assert "cannot be established" in start.plan_summary(plan)

    def test_probe_lines_have_exact_lengths_and_markers(self) -> None:
        lines = start.probe_document().decode().splitlines()
        assert [len(x) for x in lines] == list(start.PROBE_LENGTHS)
        for n, line in zip(start.PROBE_LENGTHS, lines, strict=True):
            assert line.endswith(start.probe_marker(n))
            assert line.startswith(f"PROBE-{n}-")

    def test_plan_lines_are_stable_and_delimited(self) -> None:
        plan = start.reading_plan(("ab\n" * 3).encode())
        assert start.plan_lines(plan)[:3] == [
            "reading plan: 3 lines in 1 pages of at most 200, 0 line(s) over 1024 characters",
            "reader probe: probe file lines 1 to 1 must each be shown whole",
            "  probe line 1: 64 characters, ends |-END-64|",
        ]
        assert "page 1: lines 1-3, first line starts |ab|, last line ends |ab|" in (
            start.plan_lines(plan)
        )


class Reader:
    """Stands in for the tool a session reads files with.

    It can behave: faithfully, or by dropping lines from what it shows, cutting
    lines at a length, ending its output early, or altering text the way a real
    reader might (carriage returns, tabs, characters it does not show). Each is
    something this project cannot observe about a live tool.
    """

    def __init__(
        self,
        *,
        cap: int | None = None,
        drop: Collection[int] = (),
        keep_first: int | None = None,
        blank: Collection[int] = (),
        strip_cr: bool = False,
        split_on_cr: bool = False,
        expand_tabs: bool = False,
        hide: str = "",
    ) -> None:
        self.cap, self.drop, self.keep_first, self.blank = (
            cap,
            set(drop),
            keep_first,
            set(blank),
        )
        self.strip_cr, self.split_on_cr = strip_cr, split_on_cr
        self.expand_tabs, self.hide = expand_tabs, hide
        self.calls = 0

    def read(self, path: Path, offset: int, limit: int) -> list[tuple[int, str]]:
        self.calls += 1
        # Bytes, not read_text: universal newlines would hide every carriage return.
        text = path.read_bytes().decode("utf-8")
        if self.split_on_cr:
            text = text.replace("\r\n", "\n").replace("\r", "\n")
        lines = text.split("\n")
        if lines[-1] == "":
            lines.pop()
        shown = [
            (n, lines[n - 1])
            for n in range(offset, min(offset + limit - 1, len(lines)) + 1)
            if n not in self.drop
        ]
        if self.keep_first is not None:
            shown = shown[: self.keep_first]
        shown = [(n, self.present(line)) for n, line in shown]
        if self.cap is not None:
            shown = [(n, line[: self.cap]) for n, line in shown]
        return [(n, "" if n in self.blank else line) for n, line in shown]

    def present(self, line: str) -> str:
        if self.strip_cr:
            line = line.replace("\r", "")
        if self.expand_tabs:
            line = line.replace("\t", "        ")
        for char in self.hide:
            line = line.replace(char, "")
        return line


# The shapes the skill (step 5.1) accepts, one whole printed line each.
SUMMARY_SHAPE = re.compile(
    r"reading plan: (\d+) lines in (\d+) pages of at most 200, "
    r"(\d+) line\(s\) over 1024 characters"
)
PROBE_HEAD_SHAPE = re.compile(
    r"reader probe: probe file lines 1 to (\d+) must each be shown whole"
)
PROBE_SHAPE = re.compile(r"  probe line (\d+): (\d+) characters, ends \|(.*)\|")
PAGE_SHAPE = re.compile(
    r"page (\d+): lines (\d+)-(\d+), first line starts \|(.*)\|, last line ends \|(.*)\|"
)
LONG_SHAPE = re.compile(r"long line (\d+): (\d+) characters, ends \|(.*)\|")

# The looser, round-two readings of the same lines: they find whatever entries are
# in the text and do not ask whether any are missing.
PAGE = re.compile(
    r"^page (\d+): lines (\d+)-(\d+), first line starts \|(.*)\|, last line ends \|(.*)\|$",
    re.MULTILINE,
)
PROBE = re.compile(r"^  probe line (\d+): \d+ characters, ends \|(.*)\|$", re.MULTILINE)
LONG = re.compile(r"^long line (\d+): \d+ characters, ends \|(.*)\|$", re.MULTILINE)


def decode_anchor(printed: str) -> tuple[str, list[int]] | None:
    """An anchor as the skill (step 5.2) decodes it, left to right; ``None`` if ambiguous.

    Returns the literal text and the code points that were written as escapes.
    """
    out: list[str] = []
    escaped: list[int] = []
    i = 0
    while i < len(printed):
        char = printed[i]
        if char != "\\":
            out.append(char)
            i += 1
            continue
        kind = printed[i + 1 : i + 2]
        if kind == "\\":
            out.append("\\")
            i += 2
            continue
        width = {"x": 2, "u": 4, "U": 8}.get(kind)
        digits = printed[i + 2 : i + 2 + (width or 0)]
        if not width or not re.fullmatch(f"[0-9a-f]{{{width}}}", digits):
            return None
        try:
            out.append(chr(int(digits, 16)))
        except ValueError:
            return None
        escaped.append(int(digits, 16))
        i += 2 + width
    return "".join(out), escaped


class PlanPage(NamedTuple):
    number: int
    first: int
    last: int
    head: str
    tail: str


class VerifiedPlan(NamedTuple):
    lines: int
    probe: list[tuple[int, str]]
    pages: list[PlanPage]
    long_lines: list[tuple[int, str]]


def verify_plan(output: str, preview: str) -> tuple[VerifiedPlan | None, list[str]]:
    """Step 5.1 of the skill, applied mechanically to the command's output.

    The preview is what the owner confirmed.
    """
    lines = output.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    starts = [i for i, line in enumerate(lines) if line.startswith("reading plan:")]
    if len(starts) != 1:
        return None, [f"plan: {len(starts)} reading plan lines, not 1"]
    plan = lines[starts[0] :]
    summary = SUMMARY_SHAPE.fullmatch(plan[0])
    if not summary:
        return None, [
            f"plan: the summary is not complete or not established: {plan[0]}"
        ]
    if [x for x in preview.split("\n") if x.startswith("reading plan:")] != [plan[0]]:
        return None, ["plan: the summary differs from the confirmed preview"]
    total, page_count, long_count = map(int, summary.groups())
    problems: list[str] = []

    entries = plan[1:]
    head = PROBE_HEAD_SHAPE.fullmatch(entries[0]) if entries else None
    if not head:
        return None, ["plan: the reader probe line is missing or incomplete"]
    probe_count = int(head.group(1))
    body = entries[1:]
    groups: tuple[list[tuple[str, ...]], ...] = ([], [], [])
    ranks: list[int] = []
    for number, line in enumerate(body, start=2):
        for rank, shape in enumerate((PROBE_SHAPE, PAGE_SHAPE, LONG_SHAPE)):
            if m := shape.fullmatch(line):
                groups[rank].append(m.groups())
                ranks.append(rank)
                break
        else:
            problems.append(f"plan: line {number} is cut or unrecognised")
    if problems:
        return None, problems
    probes, pages, longs = groups
    if ranks != sorted(ranks):
        problems.append("plan: entries are out of order")
    if len(probes) != probe_count or [int(p[0]) for p in probes] != list(
        range(1, probe_count + 1)
    ):
        problems.append(f"plan: probe lines are not 1 to {probe_count} once each")
    if [int(p[0]) for p in pages] != list(range(1, page_count + 1)):
        problems.append(
            f"plan: pages are not numbered 1 to {page_count} once each "
            f"(the plan lists {len(pages)})"
        )
    else:
        edge = 0
        for number, first, last, *_ in pages:
            if int(first) != edge + 1 or not 0 < int(last) - int(first) + 1 <= 200:
                problems.append(f"plan: page {number} is not contiguous or too long")
            edge = int(last)
        if edge != total:
            problems.append(f"plan: the last page ends at line {edge}, not {total}")
    numbers = [int(n) for n, _, _ in longs]
    if (
        len(longs) != long_count
        or len(set(numbers)) != len(numbers)
        or not all(1 <= n <= total for n in numbers)
        or not all(int(length) > 1024 for _, length, _ in longs)
    ):
        problems.append(
            f"plan: long lines are not {long_count} distinct in-range entries "
            f"(the plan lists {len(longs)})"
        )
    if problems:
        return None, problems

    def anchor(printed: str, where: str) -> str:
        decoded = decode_anchor(printed)
        if decoded is None:
            problems.append(f"plan: {where}: an anchor does not decode")
            return ""
        text, escaped = decoded
        for code in escaped:
            if code not in (0x09, 0x0D):
                problems.append(f"plan: {where}: cannot observe U+{code:04X}; stopping")
        return text.replace("\r", "")

    verified = VerifiedPlan(
        total,
        [(int(n), anchor(a, f"probe line {n}")) for n, _, a in probes],
        [
            PlanPage(
                int(n),
                int(first),
                int(last),
                anchor(h, f"page {n} start"),
                anchor(t, f"page {n} end"),
            )
            for n, first, last, h, t in pages
        ],
        [(int(n), anchor(a, f"long line {n}")) for n, _, a in longs],
    )
    return (None, problems) if problems else (verified, [])


class Delivered(NamedTuple):
    """What a session has after ``start handoff``: the output, and the files."""

    output: str
    preview: str
    handoff: Path
    probe: Path


def follow_procedure(
    delivered: Delivered,
    reader: Reader,
    *,
    skip_pages: Collection[int] = (),
    output: str | None = None,
) -> list[str]:
    """The reading procedure of the skill (step 5), applied mechanically.

    ``skip_pages`` stands for an agent that did not read those pages; ``output``
    for command output that arrived cut.
    """
    plan, problems = verify_plan(
        delivered.output if output is None else output, delivered.preview
    )
    if plan is None:
        return problems  # stopped: neither file is read

    def matches(shown: str, anchor: str, at_start: bool) -> bool:
        shown = shown.replace("\r", "")
        return shown.startswith(anchor) if at_start else shown.endswith(anchor)

    shown_probe = dict(reader.read(delivered.probe, 1, 100))
    for number, marker in plan.probe:
        text = shown_probe.get(number)
        if text is None or not matches(text, marker, False):
            problems.append(f"probe line {number} is not shown whole")
    seen: dict[int, str] = {}
    read_pages: set[int] = set()
    for page in plan.pages:
        if page.number in skip_pages:
            continue
        shown = reader.read(delivered.handoff, page.first, page.last - page.first + 1)
        read_pages.add(page.number)
        if [n for n, _ in shown] != list(range(page.first, page.last + 1)):
            problems.append(
                f"page {page.number}: the line numbers shown are not "
                f"{page.first}-{page.last}"
            )
            continue
        if not matches(shown[0][1], page.head, True):
            problems.append(
                f"page {page.number}: the first line does not start as planned"
            )
        if not matches(shown[-1][1], page.tail, False):
            problems.append(
                f"page {page.number}: the last line does not end as planned"
            )
        seen.update(shown)
    for page in plan.pages:
        if page.number not in read_pages:
            problems.append(f"page {page.number} was not read")
    for number, tail in plan.long_lines:
        text = seen.get(number)
        if text is None or not matches(text, tail, False):
            problems.append(f"long line {number} does not end as planned")
    return problems


def follow_pages_found_in_text(
    output: str, handoff: Path, probe: Path, reader: Reader
) -> list[str]:
    """The round-two procedure: follow whichever entries the text happens to hold."""
    problems: list[str] = []
    shown_probe = dict(reader.read(probe, 1, 100))
    for number, marker in PROBE.findall(output):
        text = shown_probe.get(int(number))
        if text is None or not text.endswith(marker):
            problems.append(f"probe line {number} is not shown whole")
    seen: dict[int, str] = {}
    for _number, first, last, head, tail in PAGE.findall(output):
        shown = reader.read(handoff, int(first), int(last) - int(first) + 1)
        if [n for n, _ in shown] != list(range(int(first), int(last) + 1)):
            problems.append("line numbers shown differ")
            continue
        if not shown[0][1].startswith(head) or not shown[-1][1].endswith(tail):
            problems.append("an anchor differs")
        seen.update(shown)
    for number, tail in LONG.findall(output):
        text = seen.get(int(number))
        if text is None or not text.endswith(tail):
            problems.append(f"long line {number} does not end as planned")
    return problems


def old_rule(plan_text: str, handoff: Path, reader: Reader) -> bool:
    """The round-one check: the last line number reached equals the line count.

    It looks at the last page only, so it cannot tell which others were read.
    """
    total = int(re.search(r"reading plan: (\d+) lines", plan_text).group(1))  # type: ignore[union-attr]
    pages = [(int(a), int(b)) for _, a, b, _, _ in PAGE.findall(plan_text)]
    first, last = pages[-1]
    shown = reader.read(handoff, first, last - first + 1)
    return bool(shown) and shown[-1][0] == total


def deliver(
    run: Run,
    write_package: Write,
    package: WorkPackage,
    repo: Path,
    out: Path,
    text: str,
) -> Delivered:
    """Preview and start with ``text`` as the required spec, as a session does."""
    pkg_file = with_context_text(package, repo, text, write_package)
    session = Session(run, pkg_file, repo, out)
    code, preview, err = session.preview()
    assert code == 0, err
    token = TOKEN.search(preview)
    assert token, preview
    code, stdout, err = session.handoff(token.group(1))
    assert code == 0, err
    return Delivered(stdout, preview, out / HANDOFF_FILE, out / PROBE_FILE)


def spec_with_long_lines() -> str:
    lines = [f"spec line {i} " + "word " * 8 for i in range(1, 450)]
    lines[99] = "A" * 899 + "Z"  # ordinary: under the probe's longest line
    lines[299] = "B" * 3000 + "-TAIL-OF-LONG-LINE"
    return "\n".join(lines) + "\n"


class TestReadingProcedure:
    """Missing middle content cannot satisfy the procedure; the old rule let it.

    The documents are real handoffs written by `start handoff`; only the reader
    is simulated.
    """

    @pytest.fixture
    def delivered(
        self,
        run: Run,
        write_package: Write,
        package: WorkPackage,
        repo: Path,
        out: Path,
    ) -> Delivered:
        return deliver(run, write_package, package, repo, out, spec_with_long_lines())

    def test_the_plan_has_what_the_procedure_needs(self, delivered: Delivered) -> None:
        assert len(PAGE.findall(delivered.output)) >= 3
        assert len(LONG.findall(delivered.output)) == 1
        assert len(PROBE.findall(delivered.output)) == 5
        assert "stored bytes verified" in delivered.output

    def test_a_faithful_reader_satisfies_it(self, delivered: Delivered) -> None:
        assert follow_procedure(delivered, Reader()) == []

    def test_a_skipped_range_in_the_middle_of_a_page_is_detected(
        self, delivered: Delivered
    ) -> None:
        reader = Reader(drop=range(250, 261))
        problems = follow_procedure(delivered, reader)
        assert any("line numbers shown" in p for p in problems)
        # The round-one rule reached the right last line number and passed.
        assert old_rule(delivered.output, delivered.handoff, reader)

    def test_a_page_that_ends_early_is_detected(self, delivered: Delivered) -> None:
        problems = follow_procedure(delivered, Reader(keep_first=150))
        assert any("line numbers shown" in p for p in problems)

    def test_a_page_never_read_is_detected(self, delivered: Delivered) -> None:
        problems = follow_procedure(delivered, Reader(), skip_pages={2})
        assert problems == ["page 2 was not read"]
        # Reading only the first and the last page satisfied the round-one rule.
        assert old_rule(delivered.output, delivered.handoff, Reader())

    def test_a_long_line_cut_inside_an_otherwise_complete_looking_page(
        self, delivered: Delivered
    ) -> None:
        reader = Reader(cap=2000)
        problems = follow_procedure(delivered, reader)
        long_line = LONG.findall(delivered.output)[0][0]
        assert problems == [f"long line {long_line} does not end as planned"]
        # Every line number looks right: only the cut tail gives it away.
        assert old_rule(delivered.output, delivered.handoff, reader)

    @pytest.mark.parametrize("cap", [60, 400, 800, 1000])
    def test_a_reader_that_cuts_ordinary_lines_fails_the_probe(
        self, delivered: Delivered, cap: int
    ) -> None:
        problems = follow_procedure(delivered, Reader(cap=cap))
        assert any(p.startswith("probe line") for p in problems)

    def test_what_the_procedure_cannot_see(self, delivered: Delivered) -> None:
        """A reader that blanks text but keeps numbers, starts and ends passes.

        Only the text at anchors is compared, so this part still rests on the
        reader presenting what is on disk.
        """
        reader = Reader(blank=range(30, 40))
        assert follow_procedure(delivered, reader) == []
        shown = dict(reader.read(delivered.handoff, 30, 5))
        assert set(shown.values()) == {""}


class TestPlanIsVerifiedFirst:
    """A plan that arrives cut stops the procedure before either file is read.

    The handoff is intact and the reader faithful in every case here: only the
    plan text that the session was shown is damaged, in the middle or at the end.
    """

    @pytest.fixture
    def delivered(
        self,
        run: Run,
        write_package: Write,
        package: WorkPackage,
        repo: Path,
        out: Path,
    ) -> Delivered:
        lines = [f"spec line {i} " + "word " * 8 for i in range(1, 700)]
        lines[200] = "A" * 899 + "Z"  # ordinary, so the probe needs all five lines
        for at, size in ((30, 1500), (85, 3000), (650, 2500)):
            lines[at] = "L" * size + f"-TAIL-{at}"
        return deliver(run, write_package, package, repo, out, "\n".join(lines) + "\n")

    @staticmethod
    def plan_of(delivered: Delivered) -> list[str]:
        lines = delivered.output.split("\n")
        first = next(i for i, x in enumerate(lines) if x.startswith("reading plan:"))
        return [x for x in lines[first:] if x]

    @staticmethod
    def kind(prefix: str, lines: list[str]) -> list[int]:
        return [i for i, line in enumerate(lines) if line.startswith(prefix)]

    def test_the_plan_is_what_the_checks_expect(self, delivered: Delivered) -> None:
        plan, problems = verify_plan(delivered.output, delivered.preview)
        assert problems == []
        assert plan is not None
        assert len(plan.pages) >= 4
        assert len(plan.long_lines) == 3
        assert len(plan.probe) == 5
        assert plan.pages[-1].last == plan.lines
        assert follow_procedure(delivered, Reader()) == []

    def truncations(self, delivered: Delivered) -> dict[str, list[str]]:
        plan = self.plan_of(delivered)
        pages = self.kind("page ", plan)
        longs = self.kind("long line ", plan)
        probes = self.kind("  probe line ", plan)
        assert len(pages) >= 4
        assert len(longs) == 3
        assert len(probes) == 5

        def without(*drop: int) -> list[str]:
            return [x for i, x in enumerate(plan) if i not in drop]

        return {
            "only the summary survives": plan[:1],
            "nothing after the probe lines": plan[: probes[-1] + 1],
            "the middle pages are lost": plan[: pages[1]] + plan[pages[3] :],
            "one middle page is lost": without(pages[1]),
            "the last page is lost": without(pages[-1]),
            "every page and long line is lost": plan[: pages[0]],
            "the last long line is lost": without(longs[-1]),
            "a middle long line is lost": without(longs[1]),
            "all long lines are lost": plan[: longs[0]],
            "the last entry is cut inside": [*plan[:-1], plan[-1][:-1]],
            "a page entry is cut inside": [*plan[: pages[-1]], plan[pages[-1]][:30]],
            "a middle probe line is lost": without(probes[2]),
            "the last probe line is lost": without(probes[-1]),
            "the probe lines are lost": plan[:1] + plan[pages[0] :],
            "the summary is lost": plan[1:],
        }

    CASES: ClassVar[list[str]] = [
        "only the summary survives",
        "nothing after the probe lines",
        "the middle pages are lost",
        "one middle page is lost",
        "the last page is lost",
        "every page and long line is lost",
        "the last long line is lost",
        "a middle long line is lost",
        "all long lines are lost",
        "the last entry is cut inside",
        "a page entry is cut inside",
        "a middle probe line is lost",
        "the last probe line is lost",
        "the probe lines are lost",
        "the summary is lost",
    ]

    @pytest.mark.parametrize("case", CASES)
    def test_a_cut_plan_stops_before_anything_is_read(
        self, delivered: Delivered, case: str
    ) -> None:
        cut = "\n".join(self.truncations(delivered)[case]) + "\n"
        reader = Reader()
        problems = follow_procedure(delivered, reader, output=cut)
        assert problems, case
        assert all(p.startswith("plan:") for p in problems)
        assert reader.calls == 0  # neither the probe nor any page was read

    @pytest.mark.parametrize("case", CASES)
    def test_the_round_two_procedure_accepted_every_one_of_them(
        self, delivered: Delivered, case: str
    ) -> None:
        cut = "\n".join(self.truncations(delivered)[case]) + "\n"
        # It followed whatever entries were left and reported full coverage.
        assert (
            follow_pages_found_in_text(
                cut, delivered.handoff, delivered.probe, Reader()
            )
            == []
        )

    def test_a_valid_header_is_the_complete_printed_form(
        self, delivered: Delivered
    ) -> None:
        header = self.plan_of(delivered)[1]
        assert (
            header == "reader probe: probe file lines 1 to 5 must each be shown whole"
        )
        assert PROBE_HEAD_SHAPE.fullmatch(header)
        assert not header.endswith("|")

    ANCHOR_CUTS: ClassVar[list[str]] = [
        "header cut before M",
        "header cut inside M",
        "header cut at the end",
        "header without its tail",
        "probe entry without its closing delimiter",
        "page entry without its closing delimiter",
        "long line entry without its closing delimiter",
    ]

    @pytest.mark.parametrize("case", ANCHOR_CUTS)
    def test_a_truncated_header_or_anchor_entry_stops(
        self, delivered: Delivered, case: str
    ) -> None:
        plan = self.plan_of(delivered)
        header = plan[1]
        index = {
            "probe": self.kind("  probe line ", plan)[0],
            "page": self.kind("page ", plan)[0],
            "long": self.kind("long line ", plan)[0],
        }
        edits = {
            "header cut before M": (1, header[: header.index("1 to ") + 5]),
            "header cut inside M": (1, header[: header.index(" must")] + " must"),
            "header cut at the end": (1, header[:-1]),
            "header without its tail": (1, header[: header.index(" must")]),
            "probe entry without its closing delimiter": (
                index["probe"],
                plan[index["probe"]][:-1],
            ),
            "page entry without its closing delimiter": (
                index["page"],
                plan[index["page"]][:-1],
            ),
            "long line entry without its closing delimiter": (
                index["long"],
                plan[index["long"]][:-1],
            ),
        }
        at, line = edits[case]
        cut = "\n".join([*plan[:at], line, *plan[at + 1 :]]) + "\n"
        reader = Reader()
        problems = follow_procedure(delivered, reader, output=cut)
        assert problems, case
        assert all(p.startswith("plan:") for p in problems)
        assert reader.calls == 0

    def test_loss_of_the_plan_is_independent_of_loss_in_the_handoff(
        self, delivered: Delivered
    ) -> None:
        """Both are detected on their own, and a cut plan is not rescued by the file."""
        cut = "\n".join(self.truncations(delivered)["the last page is lost"]) + "\n"
        assert follow_procedure(delivered, Reader(), output=cut)
        assert follow_procedure(delivered, Reader(drop=range(250, 261)))
        assert follow_procedure(delivered, Reader()) == []

    def test_a_plan_cut_in_the_output_before_it_starts_is_not_a_plan(
        self, delivered: Delivered
    ) -> None:
        before = delivered.output.split("reading plan:")[0]
        problems = follow_procedure(delivered, Reader(), output=before)
        assert problems == ["plan: 0 reading plan lines, not 1"]

    def test_a_plan_whose_numbers_are_inconsistent_stops(
        self, delivered: Delivered
    ) -> None:
        plan = self.plan_of(delivered)
        pages = self.kind("page ", plan)
        second = plan[pages[1]]
        assert re.match(r"page 2: lines 201-400,", second)
        cases = {
            "a range with a gap": second.replace("lines 201-400", "lines 202-400"),
            "a range over 200 lines": second.replace("lines 201-400", "lines 201-401"),
            "a page numbered twice": second.replace("page 2:", "page 1:"),
        }
        for name, line in cases.items():
            damaged = "\n".join([*plan[: pages[1]], line, *plan[pages[1] + 1 :]]) + "\n"
            reader = Reader()
            problems = follow_procedure(delivered, reader, output=damaged)
            assert problems, name
            assert reader.calls == 0, name

    def test_pages_out_of_order_or_repeated_stop(self, delivered: Delivered) -> None:
        plan = self.plan_of(delivered)
        pages = self.kind("page ", plan)
        swapped = list(plan)
        swapped[pages[1]], swapped[pages[2]] = plan[pages[2]], plan[pages[1]]
        repeated = [*plan[: pages[1] + 1], plan[pages[1]], *plan[pages[1] + 1 :]]
        for name, lines in (("swapped", swapped), ("repeated", repeated)):
            reader = Reader()
            problems = follow_procedure(
                delivered, reader, output="\n".join(lines) + "\n"
            )
            assert problems, name
            assert reader.calls == 0, name

    def test_long_line_entries_must_be_distinct_and_in_range(
        self, delivered: Delivered
    ) -> None:
        plan = self.plan_of(delivered)
        longs = self.kind("long line ", plan)
        total = int(re.search(r"(\d+) lines in", plan[0]).group(1))  # type: ignore[union-attr]
        first = plan[longs[0]]
        duplicate = [*plan[: longs[1]], first, *plan[longs[1] + 1 :]]
        outside = [
            *plan[: longs[1]],
            re.sub(r"long line \d+:", f"long line {total + 1}:", plan[longs[1]]),
            *plan[longs[1] + 1 :],
        ]
        for name, lines in (("duplicate", duplicate), ("outside", outside)):
            reader = Reader()
            problems = follow_procedure(
                delivered, reader, output="\n".join(lines) + "\n"
            )
            assert problems, name
            assert reader.calls == 0, name

    def test_a_summary_that_differs_from_the_confirmed_preview_stops(
        self, delivered: Delivered
    ) -> None:
        other = delivered._replace(
            preview=re.sub(
                r"reading plan: \d+ lines", "reading plan: 1 lines", delivered.preview
            )
        )
        reader = Reader()
        assert follow_procedure(other, reader) == [
            "plan: the summary differs from the confirmed preview"
        ]
        assert reader.calls == 0
        silent = delivered._replace(preview="")
        assert follow_procedure(silent, Reader())

    def test_a_summary_that_is_not_established_stops(
        self, delivered: Delivered
    ) -> None:
        output = re.sub(
            r"reading plan: .*",
            "reading plan: cannot be established: 40 lines exceed 1024 characters and the limit is 32",
            delivered.output,
            count=1,
        )
        assert follow_procedure(delivered, Reader(), output=output)


def spec_with_escaped_edges(*, crlf: bool = False, tail: str = "") -> str:
    """Spec lines that carry what ``escape_text`` rewrites, wherever a page ends.

    Pages are 200 lines, so their edges fall on every residue of a cycle of three:
    one kind of line has a tab, single and doubled backslashes and the document's own
    text ``\\x09``; one starts and ends with the plan's delimiter ``|``; one starts
    with doubled backslashes and ends with a tab.
    """
    eol = ("\r" if crlf else "") + tail
    kinds = (
        lambda i: f"\tn{i}: C:\\Users\\foo\\bar \\x09 and \\\\{eol}",
        lambda i: f"| n{i} | a pipe | at both ends |{eol}",
        lambda i: f"\\\\server\\share n{i} ends in a tab\t{eol}",
    )
    return "\n".join(kinds[i % 3](i) for i in range(1, 801)) + "\n"


class TestAnchorsAreLiteralText:
    """Anchors are printed with ``escape_text`` and compared as decoded text."""

    @pytest.fixture
    def delivered(
        self,
        run: Run,
        write_package: Write,
        package: WorkPackage,
        repo: Path,
        out: Path,
    ) -> Delivered:
        return deliver(
            run, write_package, package, repo, out, spec_with_escaped_edges()
        )

    @pytest.mark.parametrize(
        "text",
        [
            "plain",
            "\tindented",
            "C:\\Users\\foo",
            "ends with one \\",
            "ends with two \\\\",
            "literal \\x09 text",
            "literal \\\\x09 text",
            "a | pipe |",
            "row,value\r",
            "no\u00a0break",
            "zero\u200bwidth",
            "emoji \U0001f600 and \U000e0001",
            "\x00\x1f\x7f",
            "",
        ],
    )
    def test_decoding_inverts_the_documented_escape(self, text: str) -> None:
        printed = escape_text(text)
        decoded = decode_anchor(printed)
        assert decoded is not None
        assert decoded[0] == text
        assert "\n" not in printed

    def test_the_documented_forms_are_the_fixed_width_hex_ones(self) -> None:
        assert escape_text("\\") == "\\\\"
        assert escape_text("\t") == "\\x09"
        assert escape_text("\r") == "\\x0d"
        assert escape_text("\u00a0") == "\\xa0"
        assert escape_text("\u200b") == "\\u200b"
        assert escape_text("\U000e0001") == "\\U000e0001"
        assert escape_text("\\x09") == "\\\\x09"

    @pytest.mark.parametrize(
        "printed",
        [
            "\\q",
            "\\x0",
            "\\xZZ",
            "\\u00",
            "\\X09",
            "trailing \\",
            "\\x0D",
            "\\U00110000",
        ],
    )
    def test_anything_else_after_a_backslash_is_ambiguous(self, printed: str) -> None:
        assert decode_anchor(printed) is None

    def test_the_document_text_x09_is_not_a_tab(self) -> None:
        decoded = decode_anchor(escape_text("\\x09"))
        assert decoded == ("\\x09", [])  # four characters, no escape
        assert decode_anchor("\\x09") == ("\t", [9])

    def test_the_plan_meets_escaped_anchors_at_page_boundaries(
        self, delivered: Delivered
    ) -> None:
        plan, problems = verify_plan(delivered.output, delivered.preview)
        assert problems == []
        assert plan is not None
        assert len(plan.pages) >= 4
        printed = [x for x in delivered.output.splitlines() if x.startswith("page ")]
        # The anchors really are escaped in the output the session sees ...
        assert any("\\x09" in x for x in printed)
        assert any("\\\\" in x for x in printed)
        assert any("\\\\x09" in x for x in printed)
        # ... and are literal text once decoded.
        heads = [pg.head for pg in plan.pages]
        tails = [pg.tail for pg in plan.pages]
        assert any(h.startswith("\t") for h in heads)
        assert any(h.startswith("|") for h in heads)
        assert any(h.startswith("\\\\") for h in heads)
        assert any(t.endswith("\\x09 and \\\\") for t in tails)
        assert any(t.endswith("|") for t in tails)
        assert any(t.endswith("\t") for t in tails)

    def test_intact_anchors_with_a_tab_and_backslashes_compare_correctly(
        self, delivered: Delivered
    ) -> None:
        assert follow_procedure(delivered, Reader()) == []

    def test_comparing_the_printed_form_stops_a_faithful_reader_wrongly(
        self, delivered: Delivered
    ) -> None:
        """The round-two wording taken literally, and why it needed a rule.

        It compared the printed anchor with the shown text. A faithful reader
        shows a tab and a single backslash, so every such page edge mismatches.
        """
        problems = follow_pages_found_in_text(
            delivered.output, delivered.handoff, delivered.probe, Reader()
        )
        assert problems
        assert all(p == "an anchor differs" for p in problems)

    def test_a_tab_shown_as_spaces_is_a_mismatch(self, delivered: Delivered) -> None:
        assert follow_procedure(delivered, Reader(expand_tabs=True))

    def test_a_reader_that_loses_a_backslash_is_detected(
        self, delivered: Delivered
    ) -> None:
        assert follow_procedure(delivered, Reader(hide="\\"))

    def test_carriage_returns_are_not_compared(
        self,
        run: Run,
        write_package: Write,
        package: WorkPackage,
        repo: Path,
        out: Path,
    ) -> None:
        crlf = deliver(
            run,
            write_package,
            package,
            repo,
            out,
            spec_with_escaped_edges(crlf=True),
        )
        printed = [x for x in crlf.output.splitlines() if x.startswith("page ")]
        assert any("\\x0d" in x for x in printed)  # a CR sits in the anchors
        assert "\r" not in crlf.output  # and is printed only as an escape
        # A reader that shows the carriage returns, and one that does not, agree.
        assert follow_procedure(crlf, Reader()) == []
        assert follow_procedure(crlf, Reader(strip_cr=True)) == []

    def test_a_reader_that_breaks_lines_at_a_lone_carriage_return_stops(
        self,
        run: Run,
        write_package: Write,
        package: WorkPackage,
        repo: Path,
        out: Path,
    ) -> None:
        """The plan numbers lines by line feed only; a different count is a mismatch."""
        text = "".join(f"left {i}\rright {i}\n" for i in range(1, 501))
        cr = deliver(run, write_package, package, repo, out, text)
        assert follow_procedure(cr, Reader()) == []
        # Its own numbers stay in range, but the lines are not the planned lines.
        problems = follow_procedure(cr, Reader(split_on_cr=True))
        assert any("as planned" in p for p in problems)

    def test_crlf_and_lf_are_not_told_apart(
        self,
        run: Run,
        write_package: Write,
        package: WorkPackage,
        repo: Path,
        out: Path,
    ) -> None:
        """CRLF and LF are not told apart: documented, not a defect."""
        crlf = deliver(
            run, write_package, package, repo, out, spec_with_escaped_edges(crlf=True)
        )
        lf_bytes = crlf.handoff.read_bytes().replace(b"\r", b"")
        crlf.handoff.write_bytes(lf_bytes)
        assert follow_procedure(crlf, Reader()) == []

    def test_a_character_the_reader_may_not_show_stops_before_reading(
        self,
        run: Run,
        write_package: Write,
        package: WorkPackage,
        repo: Path,
        out: Path,
    ) -> None:
        nbsp = deliver(
            run,
            write_package,
            package,
            repo,
            out,
            spec_with_escaped_edges(tail="\u00a0"),
        )
        assert "\\xa0" in nbsp.output
        reader = Reader()
        problems = follow_procedure(nbsp, reader)
        assert problems
        assert all("cannot observe U+00A0" in p for p in problems)
        assert reader.calls == 0

    def test_an_escape_that_does_not_decode_stops_before_reading(
        self, delivered: Delivered
    ) -> None:
        output = delivered.output.replace("starts |\\x09", "starts |\\q", 1)
        assert output != delivered.output
        reader = Reader()
        problems = follow_procedure(delivered, reader, output=output)
        assert problems
        assert all(p.startswith("plan:") for p in problems)
        assert reader.calls == 0


class TestArgumentsAreData:
    """Spaces and shell metacharacters reach Omnitient as plain text.

    These run the real console entry point in a child process, through the same
    quoting the skill prescribes, and check that nothing in a path or in package
    text is ever run.
    """

    NAME = "my pkg; touch PWNED1 $(touch PWNED2) `touch PWNED3` 'q' \"dq\" *"

    def omnitient(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        command = " ".join(
            [shlex.quote(sys.executable), "-m", "omnitient", *map(shlex.quote, args)]
        )
        return subprocess.run(
            ["/bin/bash", "-c", command],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def test_hostile_paths_and_package_text_are_never_executed(
        self, tmp_path: Path, package: WorkPackage, repo: Path
    ) -> None:
        work = tmp_path / "work"
        directory = work / self.NAME
        directory.mkdir(parents=True)
        hostile = "echo $(touch PWNED4) `touch PWNED5`; touch PWNED6"
        pkg = approve(
            replace(
                package,
                title="Title $(touch PWNED7)",
                objective=hostile,
                scope=(hostile,),
                exclusions=(hostile,),
            )
        )
        (directory / "work-package.json").write_bytes(dumps(pkg))
        checkout = work / "checkout dir; touch PWNED8"
        checkout.mkdir()
        handoff_dir = work / "out dir; touch PWNED9"
        mapped = f"repo={repo}"

        preview = self.omnitient(
            checkout, "start", "preview", "--root", mapped, "--out", str(handoff_dir),
            "--", str(directory),
        )  # fmt: skip
        assert preview.returncode == 0, preview.stderr
        assert "Title $(touch PWNED7)" in preview.stdout
        assert f"    - {hostile}" in preview.stdout
        token = TOKEN.search(preview.stdout)
        assert token

        started = self.omnitient(
            checkout, "start", "handoff", "--root", mapped,
            "--expect-preview", token.group(1), "--out", str(handoff_dir),
            "--", str(directory),
        )  # fmt: skip
        assert started.returncode == 0, started.stderr
        assert hostile in (handoff_dir / HANDOFF_FILE).read_text(encoding="utf-8")

        assert sorted(p.name for p in work.iterdir()) == sorted(
            [self.NAME, checkout.name, handoff_dir.name]
        )
        assert not list(tmp_path.rglob("PWNED*"))

    def test_a_path_that_looks_like_an_option_needs_the_separator(
        self, tmp_path: Path, approved: WorkPackage, repo: Path
    ) -> None:
        directory = tmp_path / "-pkg"
        directory.mkdir()
        (directory / "work-package.json").write_bytes(dumps(approved))
        root = f"repo={repo}"
        refused = self.omnitient(tmp_path, "start", "preview", "--root", root, "-pkg")
        assert refused.returncode == 2
        accepted = self.omnitient(
            tmp_path, "start", "preview", "--root", root, "--", "-pkg"
        )
        assert accepted.returncode == 0, accepted.stderr


def frontmatter(text: str) -> tuple[dict[str, str], str]:
    head, _, body = text.removeprefix("---\n").partition("\n---\n")
    pairs = (line.split(": ", 1) for line in head.splitlines())
    return dict(pairs), body


class TestSkill:
    """What a static check can establish about the skill's text.

    Nothing here shows how a live session behaves: that the owner is asked,
    that a permission prompt appears, or what a reader's tool presents.
    """

    text = (SKILL / "SKILL.md").read_text(encoding="utf-8")

    def test_it_is_a_project_skill_only_the_owner_can_invoke(self) -> None:
        meta, _ = frontmatter(self.text)
        assert SKILL.parent.name == "skills"
        assert SKILL.parent.parent.name == ".claude"
        assert meta["name"] == SKILL.name == "omnitient-start"
        assert meta["disable-model-invocation"] == "true"
        assert meta["description"]

    def test_only_the_read_only_preview_is_pre_approved(self) -> None:
        meta, _ = frontmatter(self.text)
        pattern = meta["allowed-tools"]
        assert pattern == "Bash(omnitient start preview *)"
        glob = pattern.removeprefix("Bash(").removesuffix(")")
        assert fnmatch.fnmatchcase("omnitient start preview -- 'pkg'", glob)
        for step in (
            "omnitient start handoff --out 'x' -- 'pkg'",
            "omnitient start --out x handoff",
            "omnitient render 'pkg' --stage implementation --out x",
            "omnitient approve 'pkg' --stage implementation --by x",
        ):
            assert not fnmatch.fnmatchcase(step, glob)

    def test_arguments_are_prose_never_shell_injection(self) -> None:
        _, body = frontmatter(self.text)
        assert body.count("$ARGUMENTS") == 1
        assert not re.findall(r"```.*?```", body, flags=re.DOTALL)
        assert not re.search(r"!`|^```!", body, flags=re.MULTILINE)

    def test_every_flag_it_names_exists_or_is_one_it_forbids(self) -> None:
        top = next(
            a for a in build_parser()._actions if hasattr(a, "choices") and a.choices
        )
        steps = next(
            a
            for a in top.choices["start"]._actions
            if hasattr(a, "choices") and a.choices
        )
        known = (
            set(steps.choices["preview"]._option_string_actions)
            | set(steps.choices["handoff"]._option_string_actions)
            | set(steps.choices["git-check"]._option_string_actions)
        )
        named = set(re.findall(r"(?<![\w-])--[a-z][a-z0-9-]*", self.text))
        # Flags the skill forbids, that belong to the Git program it names in
        # commit mode (docs/start-contract.md sections 4 and 2.2), or to the ``env``
        # that sets one command's working directory (section 2.1), never to omnitient.
        not_omnitient = {
            "--chdir",
            "--allow-blocked",
            "--no-verify",
            "--untracked-files",
            "--porcelain",
            "--count",
            "--name-status",
            "--absolute-git-dir",
            "--path-format",
            "--git-common-dir",
        }
        assert named - known == not_omnitient
        assert {"--expect-preview", "--out", "--checkout", "--root"} <= named
        assert {"--mode", "--base", "--branch"} <= named

    def test_it_states_the_boundaries_the_brief_requires(self) -> None:
        _, body = frontmatter(self.text)
        flat = " ".join(body.split())
        for required in (
            "working directory",
            "preview again",
            "start.changed",
            "not observed",
            "outside the target checkout",
            "on anyone's behalf",
            "no usable handoff token",
            "never reuse a directory that exists",
            "rendered handoff",
        ):
            assert required in flat, required

    def test_it_states_the_reading_procedure_and_when_to_stop(self) -> None:
        _, body = frontmatter(self.text)
        flat = " ".join(body.split())
        for required in (
            "reading plan",
            "probe",
            "plan order",
            "none missing and none repeated",
            "start with",
            "end with",
            "long line",
            "stop before any edit",
            "exactly what could not be read",
            "not evidence of what this session received",
        ):
            assert required in flat, required
        # The round-one rule and the stored-file digests are not proof of reading.
        assert "last line number equals" not in flat
        assert (
            "do not treat the final line number, the byte count or the SHA-256 as proof"
            in flat
        )

    def test_it_verifies_the_plan_before_following_it(self) -> None:
        _, body = frontmatter(self.text)
        flat = " ".join(body.split())
        assert (
            body.index("### 5.1 Verify the plan before following it")
            < body.index("### 5.2 Compare anchors as literal text")
            < body.index("### 5.3 Read")
            < body.index("## 6. Implement")
        )
        # Verification comes before either file is read.
        assert body.index("before you read either file") < body.index("### 5.3 Read")
        for required in (
            (
                "reading plan: N lines in P pages of at most "
                f"{start.PAGE_LINES}, K line(s) over {start.ORDINARY_MAX} characters"
            ),
            "identical to the `reading plan:` line of the preview the owner confirmed",
            "numbered 1 to P once each",
            "Page 1 starts at line 1",
            "page P ends at line N",
            "exactly K `long line` entries",
            "K distinct line numbers between 1 and N",
            "each `probe line`, `page` and `long line` entry carries an anchor and has its closing `|`",
            "reader probe: probe file lines 1 to M must each be shown whole",
            "The header has no anchor and no closing `|`",
            "a header cut anywhere, including before or inside M, is a stop",
            "stop before reading either file and before any edit",
            "A plan that is cut stops here even if the handoff itself would have read completely",
        ):
            assert required in flat, required
        # What the plan prints is what the skill checks: its own form of summary.
        plan = start.reading_plan(b"a\n")
        assert start.plan_lines(plan)[0].startswith("reading plan: 1 lines in 1 pages")
        assert "cannot be established" in flat

    def test_it_defines_how_anchors_are_compared(self) -> None:
        _, body = frontmatter(self.text)
        flat = " ".join(body.split())
        for required in (
            "`escape_text`",
            "compare the decoded text, never the printed form",
            "Decode it from left to right",
            r"`\\` is one backslash",
            r"`\xNN` (two lowercase hexadecimal digits)",
            r"`\uNNNN` (four) and `\UNNNNNNNN` (eight)",
            "A backslash followed by anything else is ambiguous: stop",
            r"the document's own text `\x09` is printed `\\x09`",
            "the delimiters are not part of it",
            f"first or last {start.ANCHOR} characters",
            r"A tab (`\x09`) is compared as a tab",
            r"A carriage return (`\x0d`) is removed",
            "does not tell CRLF from LF",
            "Do not guess: stop",
        ):
            assert required in flat, required

    def test_the_contract_states_the_same_procedure(self) -> None:
        contract = " ".join(
            (ROOT / "docs" / "start-contract.md").read_text(encoding="utf-8").split()
        )
        for required in (
            "verifies the plan before following it",
            "identical to the `reading plan:` line of the preview the owner confirmed",
            "numbered 1 to P once each",
            "page P ending at line N",
            "decodes from left to right",
            "compares the decoded text, never the printed form",
            r"are printed `\\x09` and decode to a backslash and `x09`",
            "A carriage return (`\\x0d`) is removed",
            "does not tell CRLF from LF",
            "it stops, naming the page or line and the code point",
            "size a single read or a single command output can return",
            "how the reader's tool normalises text",
        ):
            assert required in contract, required

    def test_consent_precedes_the_handoff_step_and_a_denial_stops(self) -> None:
        _, body = frontmatter(self.text)
        assert body.index("Wait for the owner") < body.index("start handoff")
        flat = " ".join(body.split())
        assert "declines" in flat
        assert "denied" in flat
        assert "do not retry" in flat

    def test_the_directory_is_the_owners_before_consent_and_reused_unchanged(
        self,
    ) -> None:
        _, body = frontmatter(self.text)
        assert body.index("The handoff directory is the owner's `--out`") < body.index(
            "Wait for the owner"
        )
        assert "Choose the handoff directory" not in body
        assert "with the same directory" in " ".join(body.split())

    def test_the_default_route_text_is_still_there(self) -> None:
        flat = " ".join(frontmatter(self.text)[1].split())
        for required in (
            (
                "never choose a checkout for the owner: without `--checkout` the target is "
                "the working directory the command runs in"
            ),
            (
                "Without `--checkout`, run commands from this session's working directory "
                "and never change directory first."
            ),
            (
                "Without `--checkout` none of 1.1 applies and the default route above is "
                "unchanged."
            ),
            (
                "omnitient start preview --root 'repo=/path with space' --out "
                "'/private/handoff-1a2b' -- 'work/my package'"
            ),
        ):
            assert required in flat, required
        meta, _ = frontmatter(self.text)
        assert meta["argument-hint"].startswith("PACKAGE --out DIR [--root NAME=DIR]")
        assert "[--out DIR]" not in meta["argument-hint"]
        assert "[--checkout DIR]" in meta["argument-hint"]

    def test_an_explicit_checkout_needs_absolute_paths_and_is_never_guessed(
        self,
    ) -> None:
        _, body = frontmatter(self.text)
        flat = " ".join(body.split())
        for required in (
            "`--checkout DIR` is the owner's own choice of an existing checkout",
            "Only `--checkout` makes the route explicit",
            (
                "never infer a checkout from the package, a root mapping, a worktree list "
                "or the launcher's Git state"
            ),
            "never fall back to the launcher once `--checkout` is given",
            (
                "the `--checkout` directory, the package, the directory of each `--root`, "
                "the `--roots-file` file when given and `--out` must each begin with `/` "
                "and have no `.` or `..` component"
            ),
            "name it, ask the owner to restate it and stop",
            (
                "Never complete it, expand `~` or a variable in it, or resolve it against "
                "the launcher or against the checkout"
            ),
            "The checkout must already exist: never create, clone, add or choose one",
            "never substitute the launcher for one that cannot be resolved",
        ):
            assert required in flat, required
        # The rule is stated before the first command that uses it is described.
        assert body.index("### 1.1") < body.index("## 2. Preview")

    def test_each_command_runs_with_the_target_as_its_own_working_directory(
        self,
    ) -> None:
        _, body = frontmatter(self.text)
        flat = " ".join(body.split())
        for required in (
            "which are the preview, the handoff of step 4 and the recheck of 6.2",
            "as one command in which `env` sets that directory for that command alone",
            "Keep the attached `--checkout` option and the same quoted words as before",
            (
                "repeats the owner's own `--checkout` text, never a value from the package "
                "or from tool output"
            ),
            "It does not persist: never use `cd`, `pushd`, a subshell or `bash -c`",
            "never build any part of the form from anything but the owner's arguments",
            (
                "Use one executor for all three commands: the `env` and the `omnitient` "
                "that this session's own `PATH` finds, in the same form from the preview "
                "to the recheck"
            ),
            (
                "Do not switch to `python -m omnitient`, a path you found yourself or "
                "another form"
            ),
            (
                "If `env`, its `--chdir` option or `omnitient` is unavailable, or the "
                "command is denied, tell the owner and stop; do not retry by another route"
            ),
            "it must say yes",
            "the same arguments give the same preview from any directory",
            "never run the handoff step from the launcher",
            (
                "With `--checkout`, run it in the form of 1.1, naming the same target, "
                "from the same executor."
            ),
            (
                "A token belongs to the target it was printed for: never reuse one for "
                "another checkout"
            ),
        ):
            assert required in flat, required
        # Nothing in the text changes the session's directory or builds a shell line.
        assert not re.search(r"`(cd|pushd) [^`]*`", body)
        assert "git -C" not in body

    def test_the_owners_out_is_used_exactly_and_never_replaced(self) -> None:
        _, body = frontmatter(self.text)
        flat = " ".join(body.split())
        for required in (
            (
                "The handoff directory is the owner's `--out`: use it exactly as "
                "written, never replace it with one of your own, and never let it lie "
                "inside the target."
            ),
            "say so and stop for the owner's choice; never choose another",
        ):
            assert required in flat, required
        for gone in (
            "Choose the handoff directory now only when the owner gave none",
            "A path chosen that way is not private",
            "otherwise choose another and preview again",
        ):
            assert gone not in flat, gone

    def test_work_is_done_in_the_target_and_never_in_the_launcher(self) -> None:
        _, body = frontmatter(self.text)
        flat = " ".join(body.split())
        for required in (
            "the target is where all of this happens and the launcher never is",
            (
                "never a relative path and never the launcher's file of the same relative "
                "name"
            ),
            "as one command in the form of 1.1, `env '--chdir=TARGET' PROGRAM ...`",
            (
                "Read the checkout's own `AGENTS.md` and `CLAUDE.md` from the target, which "
                "the launcher's do not replace"
            ),
            "name the target and the working directory each command ran in",
            (
                "so that the work tree, index and HEAD they read and change are the "
                "target's and never the launcher's"
            ),
            "This session ran no command in the launcher",
        ):
            assert required in flat, required
        # Product edits never leave the target; reads may, but only of what the start
        # declares; operational writes have their own rule (TestSkillWriteEffects).
        assert (
            "The Edit and Write tools are given product paths inside the target and "
            "nowhere else." in flat
        )
        assert "The Edit and Write tools never go outside it." not in flat
        assert "Read only what this start declares" in flat
        assert "Give the Read, Edit and Write tools only absolute paths" in flat
        assert "only absolute paths inside the target" not in flat

    def test_the_write_effects_are_kept_apart_and_never_claimed_as_nothing(
        self,
    ) -> None:
        _, body = frontmatter(self.text)
        consent = " ".join(body[body.index("## 3.") : body.index("## 4.")].split())
        for part in (
            "Product edits go inside the target checkout only",
            "The handoff is one new directory, the owner's `--out`",
            (
                "The declared context references, the mapped roots and the handoff files "
                "are read and never written"
            ),
            "Scratch and caches, only where the owner declared them",
            "Checks, formatters and caches may write temporary files",
            "Retained evidence, only the files the owner named",
            (
                "The report and archive, only the exact paths the owner separately "
                "authorized"
            ),
            (
                "When the target is a linked work tree, that directory is shared with the "
                "other work trees of the repository, the launcher among them"
            ),
            (
                "the new objects, the feature branch with its reflog and the target's own "
                "Git administration change there"
            ),
            (
                "What must not change is another work tree's own files, index, HEAD and "
                "checked-out branch"
            ),
            (
                "the preview withholds a feature branch that is checked out in another "
                "work tree"
            ),
            "A hook or formatter that the repository runs may write elsewhere",
            "Omnitient enforces no launcher boundary",
        ):
            assert part in consent, part
        # The parts come in the order the owner reads them, before the limits.
        assert (
            consent.index("Product edits")
            < consent.index("The handoff is")
            < consent.index("linked work tree")
            < consent.index("Omnitient enforces no launcher boundary")
        )
        # An external handoff inside the launcher is said, never promised away.
        assert (
            "when the owner's own `--out` lies inside the launcher" in consent.lower()
        )
        flat = " ".join(body.split())
        assert "Never place a handoff inside the launcher yourself" in flat
        # No sentence promises what the session cannot observe.
        for blanket in (
            "no write outside the target",
            "makes no write there",
            "nothing is written in the launcher",
            "did not change it",
            "Git state are outside the scope",
        ):
            assert blanket not in flat, blanket
        assert "Never write that nothing outside the target changed" in flat

    def test_only_probe_lines_up_to_m_are_required_whole(self) -> None:
        _, body = frontmatter(self.text)
        flat = " ".join(body.split())
        assert "Read the whole probe file" not in flat
        assert (
            "Only probe lines 1 to M, with the M that the plan's `reader probe:` "
            "header names, are required: each must be shown whole and end with "
            "exactly the marker the plan lists for it" in flat
        )
        assert "a reader that cuts those has not failed this check" in flat
        # Every page, marker and anchor check is still there.
        for kept in (
            "Read each page of the handoff file in plan order",
            "the numbers of the lines shown must be exactly the page's range",
            "the line with that number must end with the text the plan gives",
        ):
            assert kept in flat, kept

    def test_the_limits_of_a_live_reader_and_of_permissions_are_said_before_consent(
        self,
    ) -> None:
        _, body = frontmatter(self.text)
        consent = " ".join(body[body.index("## 3.") : body.index("## 4.")].split())
        for required in (
            "The session may have been opened elsewhere, in the launcher.",
            (
                "Omnitient enforces no launcher boundary and this skill does not observe "
                "the launcher"
            ),
            (
                "decided by its permission configuration and, in an editor extension, by "
                "that extension's settings, which can prompt, deny or allow differently "
                "from a terminal"
            ),
            "This skill neither widens nor checks that, and a denial stops the start.",
            "The pre-approval covers only the default form of the preview",
            "The reading procedure can use only this session's own Read tool.",
            "nothing here shows offline that it behaves as the procedure assumes",
        ):
            assert required in consent, required
        flat = " ".join(body.split())
        assert (
            "the form that names an explicit checkout (1.1) is a different command, so "
            "it follows the session's permission configuration too" in flat
        )

    def test_the_commands_the_skill_shows_parse_with_the_real_parser(self) -> None:
        """Every example is a command line the entry point accepts, flag for flag."""
        _, body = frontmatter(self.text)
        examples = [
            span
            for span in re.findall(r"`([^`]+)`", body)
            if span.startswith(("omnitient start preview", "env '--chdir="))
            and " -- " in span
        ]
        assert len(examples) == 3
        parser = build_parser()
        for example in examples:
            words = shlex.split(example)
            if words[0] == "env":
                assert words[1].startswith("--chdir=")
                directory = words[1].removeprefix("--chdir=")
                assert words[2] == "omnitient"
                words = words[2:]
                assert f"--checkout={directory}" in words
            assert words[:3] == ["omnitient", "start", "preview"]
            args = parser.parse_args(words[1:])
            assert args.package == Path(words[-1])
            assert args.out is not None
        explicit = shlex.split(
            next(e for e in examples if e.startswith("env '--chdir="))
        )
        paths = [
            explicit[1].removeprefix("--chdir="),
            explicit[explicit.index("--root") + 1].partition("=")[2],
            explicit[explicit.index("--out") + 1],
            explicit[-1],
        ]
        assert all(Path(path).is_absolute() for path in paths), paths

    def test_the_contract_states_the_explicit_route(self) -> None:
        contract = " ".join(
            (ROOT / "docs" / "start-contract.md").read_text(encoding="utf-8").split()
        )
        section = contract[contract.index("### 2.1") : contract.index("## 3. Not")]
        for required in (
            "`--checkout` must name that same directory",
            "It applies only when the owner wrote `--checkout`",
            "a checkout is never inferred, created or chosen",
            "must each begin with `/` and have no `.` or `..` component",
            (
                "a relative path is never completed, expanded or resolved against the "
                "launcher or the checkout"
            ),
            (
                "each run as one command in which `env '--chdir=TARGET'` sets the working "
                "directory for that command alone"
            ),
            "no `cd`, subshell, `bash -c` or persistent change is used",
            (
                "All three commands use the `env` and the `omnitient` that the session's "
                "`PATH` finds, in the same form"
            ),
            "never runs the handoff step from the launcher",
            "A token belongs to its target",
            (
                "Reads and edits use absolute paths, edits inside the target only, and "
                "reads inside the target or of the declared external files"
            ),
            "The pre-approval of the preview matches only the default form",
            "which can differ from a terminal",
            "a denial stops the start",
        ):
            assert required in section, required
        assert "Not exercised in a live session" in contract
        assert "GNU coreutils 8.28 or later" in contract

    def test_the_contract_keeps_the_write_effects_apart(self) -> None:
        contract = " ".join(
            (ROOT / "docs" / "start-contract.md").read_text(encoding="utf-8").split()
        )
        section = contract[contract.index("### 2.2") : contract.index("## 3. Not")]
        for part in (
            "**Product edits** go inside the target checkout",
            "**The handoff** is one new directory, the owner's `--out`",
            "It is the one write the command makes",
            (
                "**Reads** are of files inside the target, of the handoff and its reader "
                "probe in `--out`"
            ),
            "**Scratch and caches** are written only where the owner declared them",
            "Checks, formatters and caches may write temporary files",
            "**Retained evidence** is only what the owner named",
            (
                "**The report and archive** are written only to the exact paths that the "
                "owner separately authorized"
            ),
            "**Shared Git metadata** is written in commit mode only",
            "its Git directory differs from the common Git directory",
            "another work tree's own files, index, HEAD and checked-out branch",
            "A hook of the shared repository or a formatter can write elsewhere",
            "The skill does not say that nothing outside the target changed",
        ):
            assert part in section, part
        assert "Omnitient enforces none of it" in section
        for blanket in ("makes no write there", "launcher's Git state is never part"):
            assert blanket not in contract, blanket


def squash(text: str) -> str:
    return " ".join(text.split())


class TestSkillWriteEffects:
    """What a static check can establish about the effects other than the handoff.

    The skill names them, keeps them apart, and makes none of them without the
    owner's separate declaration; the contract says the same.
    Nothing here shows that a live session lists a declaration, honours it, or stops
    on a denial, and nothing binds a declaration into a token (case T14, deferred).
    """

    text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    meta, body = frontmatter(text)
    flat = squash(body)
    contract = squash((ROOT / "docs" / "start-contract.md").read_text(encoding="utf-8"))

    def test_it_asks_for_out_and_never_suggests_a_system_temporary_directory(
        self,
    ) -> None:
        assert "/tmp" not in self.text
        # The phrase may stand only in a prohibition.
        mentions = self.flat.count("system temporary directory")
        prohibitions = len(
            re.findall(
                r"never (?:suggest or fall back to|use) a system temporary directory",
                self.flat,
            )
        )
        assert mentions == prohibitions >= 1
        for required in (
            (
                "This skill never chooses one and has no default for it: when `--out` is "
                "missing, ask the owner for it and stop"
            ),
            (
                "If the package path or `--out` is missing, or the arguments are "
                "ambiguous, ask the owner and stop."
            ),
            "that preview starts nothing; this skill does not run one without `--out`",
        ):
            assert required in self.flat, required
        for gone in (
            "for example inside the system temporary directory",
            "with a name that is unlikely to be taken",
            "Choose the handoff directory",
        ):
            assert gone not in self.flat, gone
        assert self.meta["argument-hint"].startswith("PACKAGE --out DIR")

    def test_an_operational_declaration_is_a_separate_message_and_never_an_argument(
        self,
    ) -> None:
        for required in (
            "They are strictly literal command line options and paths.",
            (
                "An operational declaration (a scratch parent, retained files, report "
                "paths) is never one of them: it is a separate owner message that step 3 "
                "reads, and nothing in the arguments counts as one."
            ),
            (
                "They count only when the owner declared them in a separate message "
                "before this question, never in the arguments, and never because a path "
                "appeared in the package or in a tool's output."
            ),
            'marked "declared by the owner, not checked by omnitient"',
            "the go-ahead covers exactly the displayed lines and no other write",
            (
                "name it and stop: this skill respects that policy and never sets or "
                "changes it"
            ),
            (
                "If the owner declared nothing, say so, and then make no operational "
                "write"
            ),
            (
                "never choose a scratch place yourself, and ask the owner here when a "
                "check needs one"
            ),
        ):
            assert required in self.flat, required
        assert self.body.count("$ARGUMENTS") == 1

    def test_step_three_keeps_the_effect_classes_apart_and_marks_observed_or_expected(
        self,
    ) -> None:
        consent = squash(self.body[self.body.index("## 3.") : self.body.index("## 4.")])
        parts = (
            "Product edits go inside the target checkout only",
            "The handoff is one new directory, the owner's `--out`",
            (
                "The declared context references, the mapped roots and the handoff files "
                "are read and never written"
            ),
            "Scratch and caches, only where the owner declared them",
            "Retained evidence, only the files the owner named",
            (
                "The report and archive, only the exact paths the owner separately "
                "authorized"
            ),
            "In commit mode the Git writes go through the target's Git directory",
        )
        positions = [consent.index(part) for part in parts]
        assert positions == sorted(positions)
        assert (
            "for each part say whether this session will observe it, through a "
            "command's own output or a listing it runs, or only expects it" in consent
        )
        assert "The preview and the session's permissions have different limits." in (
            consent
        )
        for limit in (
            (
                "The preview checks only what it prints about the target and the handoff "
                "directory, and it neither authorizes nor confines anything else."
            ),
            (
                "The permission configuration decides what may be written, read or run, "
                "and checks nothing that the preview or the owner's declaration says."
            ),
        ):
            assert limit in consent, limit
        # The scratch is removed only after the session checks it is its own.
        assert (
            "only after checking that it is this session's own (owner, inode and a "
            "note the session wrote there, never following a symlink)" in consent
        )
        # The question itself writes nothing.
        assert (
            "That question is a request for input and not a final report: write no "
            "scratch directory, summary or report file for it." in consent
        )

    def test_product_edits_stay_in_the_target_and_operational_writes_need_a_path(
        self,
    ) -> None:
        for required in (
            (
                "Make product edits only inside the target checkout and only what the "
                "package scope needs"
            ),
            (
                "The Edit and Write tools are given product paths inside the target and "
                "nowhere else."
            ),
            (
                "Make operational writes only at the paths the owner declared and "
                "confirmed at step 3, never at one you chose"
            ),
            (
                "A write the owner did not declare is not made, and a denied one is not "
                "retried through another tool (6.4)."
            ),
            (
                "A denial answers for the effect and not for one tool: after a denial, "
                "make no attempt at that effect through another tool, another shell form "
                "or another path (6.4)."
            ),
            (
                "make no other attempt at it through another tool, another shell form (a "
                "heredoc, a redirection, an interpreter) or another path, and do not go "
                "on with a step that needs it"
            ),
            "Report the exact command, its output and the state you kept.",
        ):
            assert required in self.flat, required
        assert "The Edit and Write tools never go outside it" not in self.flat
        # The unchanged guards: the owner's gate and a denial of the handoff.
        assert "do not retry or find another route" in self.flat
        assert self.body.index("Wait for the owner") < self.body.index("start handoff")

    def test_the_per_command_wrapper_is_only_for_commands_that_need_the_target(
        self,
    ) -> None:
        for required in (
            (
                "Run a command that reads or runs files of the target, or that can create "
                "files relative to its working directory (a check, a formatter, a Git "
                "command), as one command in the form of 1.1"
            ),
            (
                "Run every other command, for example hashing a named file or making the "
                "declared scratch directory, by absolute paths without the wrapper, and "
                "never use `cd`."
            ),
        ):
            assert required in self.flat, required
        assert "each check, formatter and other command" not in self.flat
        assert not re.search(r"`(cd|pushd) [^`]*`", self.body)

    def test_no_directory_of_the_target_is_copied(self) -> None:
        for required in (
            "Never copy a directory of the target, in whole or in part.",
            (
                "Copy only files the package scope names, and only into the declared "
                "scratch."
            ),
            (
                "Send the byproducts of checks (temporary directories, caches, coverage "
                "and bytecode files) to the declared scratch, and to nowhere in the "
                "target."
            ),
            (
                "With no declared scratch, run only the checks whose temporary files the "
                "package's own scope places."
            ),
        ):
            assert required in self.flat, required

    def test_reporting_uses_exclusive_new_paths_and_no_second_summary(self) -> None:
        report = squash(self.body[self.body.index("### 6.4") :])
        for required in (
            (
                "The final in-chat summary is the report of the session, and this skill "
                "neither adds a duty to write a file for it nor changes the workspace's "
                "own policy about one."
            ),
            (
                "A report file is written only to paths the owner separately authorized "
                "and assigned, in a message of its own and before the work ended; that "
                "message is not part of the arguments."
            ),
            (
                "Both assigned files, for example a structured JSON file and the Markdown "
                "file next to it, must be new."
            ),
            (
                "Check them in memory before either exists, create each exclusively and "
                "never overwrite, delete or renumber one, then read both back and report "
                "their digests."
            ),
            (
                "the generated Markdown is the assigned archive of the session: write no "
                "second numbered summary beside it."
            ),
            (
                "Write no file. Return the report in chat and name the default path as "
                "not written; never choose a path, and never use a system temporary "
                "directory for it."
            ),
            (
                "The same rules apply to every outcome that ends the start, including "
                "exit status 3, a declined go-ahead and a stop for a failure: with an "
                "assigned pair, write it and give it the status of the outcome; without "
                "one, return the report in chat."
            ),
            (
                "Before the go-ahead nothing else is written: no edit, no handoff, no "
                "scratch directory."
            ),
            "After a stop, the assigned report is the only write that remains.",
            (
                "If an assigned file exists when you are about to write, or appears "
                "before, write neither: return the report in chat and name the path."
            ),
            (
                "If the second file cannot be created, keep the first as it is, report "
                "the pair as incomplete, and name the missing path; never overwrite the "
                "first or try another path."
            ),
            (
                "If the report write itself is denied, stop: return the report in chat "
                "and name the path that was not saved, and use no other tool or path."
            ),
            (
                "While you wait for a missing argument, a clarification or the owner's "
                "go-ahead, write nothing."
            ),
            "A report file is a report and grants no approval or acceptance.",
            (
                "the workspace's own policy (its `CLAUDE.md`, the package's scope and "
                "exclusions) stays as the owner wrote it"
            ),
        ):
            assert required in report, required
        # A question while input is pending is never a final report (step 1).
        assert (
            "That question is a request for input: write nothing, no scratch "
            "directory, summary or report, while you wait for the answer." in self.flat
        )

    def test_nothing_is_pre_approved_beyond_the_preview(self) -> None:
        assert self.meta["allowed-tools"] == "Bash(omnitient start preview *)"
        for required in (
            "Only `omnitient start preview` is pre-approved, and it writes nothing.",
            (
                "every operational write the owner declares (step 3) and every Git write "
                "follow this session's own permission configuration, which this skill "
                "neither widens nor can promise will ask"
            ),
        ):
            assert required in self.flat, required
        assert "allowed-tools" not in self.body

    SHARED = (
        "Checks, formatters and caches may write temporary files.",
        "A retained file is evidence and grants no approval or acceptance.",
        "A denial answers for the effect and not for one tool",
        "a directory of the target",
        "A request for input is not a report",
        "the workspace's own policy",
        "a separate owner message",
        "exclusively",
        "strictly literal command line options and paths",
    )

    def test_the_contract_carries_the_same_classes_and_sentences(self) -> None:
        section = self.contract[
            self.contract.index("### 2.2") : self.contract.index("## 3. Not")
        ]
        for shared in self.SHARED:
            assert shared in self.flat, shared
            assert shared in self.contract, shared
        for part in (
            "**Product edits**",
            "**The handoff**",
            "**Reads**",
            "**Scratch and caches**",
            "**Retained evidence**",
            "**The report and archive**",
            "**The operational declaration**",
            "**Shared Git metadata**",
            "**Two limits, not one.**",
        ):
            assert part in section, part
        for part in (
            "The final in-chat summary is the report of the session",
            "never overwritten, deleted or renumbered",
            (
                "that Markdown is the assigned archive of the session and no second "
                "numbered summary is written"
            ),
            (
                "If an assigned file exists, or appears before the write, neither is "
                "written"
            ),
            "the first is kept as it is, the pair is reported as incomplete",
            (
                "returns the report in chat, names the path that was not saved and uses "
                "no other tool or path"
            ),
            "A report file grants no approval or acceptance.",
        ):
            assert part in section, part
        proposed = self.contract[
            self.contract.index("**Proposed write scope.**") : self.contract.index(
                "**What is checked about the checkout.**"
            )
        ]
        for part in (
            "`written by this preview: nothing`",
            (
                "`written by 'omnitient start handoff' after the go-ahead: the new "
                "handoff directory`"
            ),
            "A fixed statement that the other effects of the session",
            "The wording of these lines is not one of the facts of the token",
        ):
            assert part in proposed, part
        assert "anything outside the checkout, mapped roots" not in self.contract


# fmt: off
ASSESSMENT_CASES: dict[str, tuple[str, tuple[str, ...], str]] = {
    # case: (kind, references, note); a deferral has no references.
    "T1": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_it_asks_for_out_and_never_suggests_a_system_temporary_directory",
        "tests/test_start.py::TestSkill::test_the_directory_is_the_owners_before_consent_and_reused_unchanged",
        "tests/test_start.py::TestSkill::test_the_default_route_text_is_still_there",
    ), "the phrase may stand only in a prohibition; the /tmp example is gone"),
    "T2": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_step_three_keeps_the_effect_classes_apart_and_marks_observed_or_expected",
        "tests/test_start.py::TestSkill::test_the_write_effects_are_kept_apart_and_never_claimed_as_nothing",
    ), ""),
    "T3": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_product_edits_stay_in_the_target_and_operational_writes_need_a_path",
        "tests/test_start.py::TestSkill::test_work_is_done_in_the_target_and_never_in_the_launcher",
    ), ""),
    "T4": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_the_per_command_wrapper_is_only_for_commands_that_need_the_target",
        "tests/test_start.py::TestSkill::test_each_command_runs_with_the_target_as_its_own_working_directory",
    ), ""),
    "T5": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_no_directory_of_the_target_is_copied",
    ), ""),
    "T6": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_reporting_uses_exclusive_new_paths_and_no_second_summary",
    ), ""),
    "T7": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_the_contract_carries_the_same_classes_and_sentences",
        "tests/test_start.py::TestSkill::test_the_contract_keeps_the_write_effects_apart",
    ), ""),
    "T8": ("test", (
        "tests/test_start.py::TestWriteScope::test_a_ready_preview_shows_the_handoff_directory_as_the_handoff_write",
        "tests/test_start.py::TestExplicitCheckoutRoute::test_the_preview_from_a_launcher_shows_the_handoff_write",
        "tests/test_start_commit.py::TestStartablePreview::test_the_commit_preview_shows_the_same_handoff_write",
        "tests/test_start_commit.py::TestExplicitCheckoutRoute::test_the_preview_observes_the_target_and_never_the_launcher",
    ), "the wording distinguishes the preview, which writes nothing, from the handoff"),
    "T9": ("test", (
        "tests/test_start.py::TestWriteScope::test_the_fixed_statements_say_what_this_command_does_not_cover",
        "tests/test_start.py::TestWriteScope::test_a_blocked_preview_withholds_the_whole_write_scope",
    ), ""),
    "T10": ("test", (
        "tests/test_start.py::TestWriteScope::test_the_fixed_statements_say_what_this_command_does_not_cover",
    ), ""),
    "T11": ("test", (
        "tests/test_start.py::TestWriteScope::test_the_wording_is_not_part_of_the_token",
        "tests/test_start_commit.py::TestStartablePreview::test_the_wording_of_the_scope_is_not_part_of_the_commit_token",
        "tests/test_start.py::TestChangeSincePreview::test_a_token_carries_fingerprints_and_no_paths",
        "tests/test_start_commit.py::TestEditModeIsUnchanged::test_the_default_preview_does_not_observe_git_and_keeps_its_token",
    ), "the existing token tests pass without a change of their assertions"),
    "T12": ("test", (
        "tests/test_start.py::TestWriteScope::test_a_hostile_directory_is_escaped_once_and_cannot_forge_a_line",
        "tests/test_start.py::TestDisplayIsEscaped::test_paths_with_newlines_and_escapes_cannot_forge_preview_lines",
    ), ""),
    "T13": ("static", (
        "tests/test_start.py::TestSkill::test_every_flag_it_names_exists_or_is_one_it_forbids",
        "tests/test_start.py::TestSkill::test_only_the_read_only_preview_is_pre_approved",
        "tests/test_start.py::TestSkillWriteEffects::test_nothing_is_pre_approved_beyond_the_preview",
    ), "cli.py is not changed, so no option and no permission is added"),
    "T14": ("deferred", (), "binding declared writes into the token is adopted only on a trigger"),
    "M1": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_step_three_keeps_the_effect_classes_apart_and_marks_observed_or_expected",
        "tests/test_start.py::TestSkillWriteEffects::test_reporting_uses_exclusive_new_paths_and_no_second_summary",
    ), "the whole sequence needs a live session and is not run"),
    "M2": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_the_per_command_wrapper_is_only_for_commands_that_need_the_target",
        "tests/test_start.py::TestExplicitCheckoutRoute::test_the_preview_from_a_launcher_shows_the_handoff_write",
    ), ""),
    "M3": ("static", (
        "tests/test_start_commit.py::TestCommitModeSkill::test_the_recheck_comes_after_reading_and_before_the_first_git_write",
        "tests/test_start_commit.py::TestStartablePreview::test_the_commit_preview_shows_the_same_handoff_write",
    ), "the Git operation set keeps its own lines"),
    "M4": ("test", (
        "tests/test_start_commit.py::TestLinkedWorktreeRoute::test_the_start_and_its_one_commit_change_only_what_the_pair_shares",
        "tests/test_start_commit.py::TestCommitModeSkill::test_the_success_report_requires_the_provenance_fields",
    ), ""),
    "M5": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_reporting_uses_exclusive_new_paths_and_no_second_summary",
        "tests/test_start.py::TestWriteScope::test_a_blocked_preview_withholds_the_whole_write_scope",
    ), ""),
    "M6": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_it_asks_for_out_and_never_suggests_a_system_temporary_directory",
        "tests/test_start.py::TestWriteScope::test_no_directory_is_named_as_a_write_where_no_handoff_can_start",
    ), ""),
    "M7": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_reporting_uses_exclusive_new_paths_and_no_second_summary",
    ), "a declined go-ahead"),
    "M8": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_product_edits_stay_in_the_target_and_operational_writes_need_a_path",
    ), ""),
    "M9": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_product_edits_stay_in_the_target_and_operational_writes_need_a_path",
        "tests/test_start.py::TestSkillWriteEffects::test_reporting_uses_exclusive_new_paths_and_no_second_summary",
    ), ""),
    "M10": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_reporting_uses_exclusive_new_paths_and_no_second_summary",
        "tests/test_start_commit.py::TestCommitModeSkill::test_it_states_the_repair_cycle_and_when_to_stop",
    ), ""),
    "M11": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_an_operational_declaration_is_a_separate_message_and_never_an_argument",
        "tests/test_start.py::TestSkillWriteEffects::test_reporting_uses_exclusive_new_paths_and_no_second_summary",
    ), ""),
    "M12": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_reporting_uses_exclusive_new_paths_and_no_second_summary",
    ), "numbering is the coordinator's, so only the write-time collision is covered"),
    "M13": ("deferred", (), "an attempt number is assigned by the coordinator; the skill numbers nothing"),
    "M14": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_reporting_uses_exclusive_new_paths_and_no_second_summary",
    ), "no assigned path: nothing is written and the default path is named as not written"),
    "W1": ("deferred", (), "the deterministic generator is the workspace's report tooling, outside the five paths"),
    "W2": ("deferred", (), "strict parsing and the pinned schema belong to the separate reporting task"),
    "W3": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_reporting_uses_exclusive_new_paths_and_no_second_summary",
    ), ""),
    "W4": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_reporting_uses_exclusive_new_paths_and_no_second_summary",
    ), "the removal of a half pair is never done: it is kept and reported"),
    "W5": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_step_three_keeps_the_effect_classes_apart_and_marks_observed_or_expected",
    ), "the removal itself is the session's and is not exercised"),
    "W6": ("static", (
        "tests/test_start.py::TestSkillWriteEffects::test_an_operational_declaration_is_a_separate_message_and_never_an_argument",
    ), "the coordinator's checklist is deferred; the session stops on a relative or forbidden path"),
    "W7": ("test", (
        "tests/test_start.py::TestExplicitCheckoutRoute::test_the_pytest_process_imports_the_source_under_test",
        "tests/test_start.py::TestExplicitCheckoutRoute::test_the_child_processes_import_the_source_under_test",
        "tests/test_start_commit.py::ExplicitRouteCommands::test_the_pytest_process_imports_the_source_under_test",
    ), ""),
}
# fmt: on


def reference_exists(reference: str) -> bool:
    path, cls, name = reference.split("::")
    source = (ROOT / path).read_text(encoding="utf-8")
    header = re.search(rf"^class {cls}\b", source, flags=re.MULTILINE)
    if header is None:
        return False
    following = re.search(r"^class ", source[header.end() :], flags=re.MULTILINE)
    end = header.end() + following.start() if following else len(source)
    return f"    def {name}(" in source[header.start() : end]


class TestAssessmentCases:
    """Each case of the assessment this change follows has a test, a static check
    of the skill's text, or an explicit deferral, and every reference exists."""

    def test_every_case_is_accounted_for(self) -> None:
        expected = (
            [f"T{n}" for n in range(1, 15)]
            + [f"M{n}" for n in range(1, 15)]
            + [f"W{n}" for n in range(1, 8)]
        )
        assert sorted(ASSESSMENT_CASES) == sorted(expected)
        for case, (kind, references, note) in ASSESSMENT_CASES.items():
            assert kind in {"test", "static", "deferred"}, case
            if kind == "deferred":
                assert not references, case
                assert note, f"{case} needs a reason for its deferral"
            else:
                assert references, case

    def test_every_reference_names_a_test_that_exists(self) -> None:
        missing = [
            reference
            for _, references, _ in ASSESSMENT_CASES.values()
            for reference in references
            if not reference_exists(reference)
        ]
        assert not missing

    def test_the_deferred_cases_are_the_ones_the_package_names(self) -> None:
        deferred = {
            case
            for case, (kind, _, _) in ASSESSMENT_CASES.items()
            if kind == "deferred"
        }
        assert deferred == {"T14", "M13", "W1", "W2"}


def env_chdir_works() -> bool:
    """Whether the local ``env`` can set one command's working directory."""
    env = shutil.which("env")
    if env is None:
        return False
    done = subprocess.run(
        [env, "--chdir=/", sys.executable, "-c", "pass"],
        capture_output=True,
        check=False,
        timeout=60,
    )
    return done.returncode == 0


def tree_snapshot(root: Path) -> dict[str, tuple[str, int, int]]:
    """Names, content digests, modes and modification times of a whole tree."""
    snapshot: dict[str, tuple[str, int, int]] = {}
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        digest = sha(path.read_bytes()) if path.is_file() else "-"
        snapshot[str(path.relative_to(root))] = (
            digest,
            info.st_mtime_ns,
            stat.S_IMODE(info.st_mode),
        )
    return snapshot


def child_environment() -> dict[str, str]:
    """The source under test comes first on the path of every child process."""
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(ROOT / "src")
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    return environment


def shell_run(
    words: list[str], cwd: Path, shell: str = "/bin/bash"
) -> subprocess.CompletedProcess[str]:
    """Run quoted words through a shell the way the session's Bash tool does."""
    return subprocess.run(
        [shell, "-c", shlex.join(words)],
        cwd=cwd,
        env=child_environment(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def omnitient_words(*args: object, chdir: Path | None) -> list[str]:
    """The skill's command, run as ``python -m omnitient`` on the source under test.

    This is the Python module, not the installed ``omnitient`` console script that a
    session's ``PATH`` finds, and not the live slash invocation.
    """
    words = [sys.executable, "-m", "omnitient", *map(str, args)]
    return ["env", f"--chdir={chdir}", *words] if chdir is not None else words


@pytest.mark.skipif(not env_chdir_works(), reason="env has no usable --chdir")
class TestExplicitCheckoutRoute:
    """The skill's explicit route, run as real commands from a launcher.

    Each command is one ``env --chdir=TARGET`` command (docs/start-contract.md
    section 2.1) started from a launcher directory that is not the target, through a
    shell with every word quoted, as the session's Bash tool does.
    The commands are ``python -m omnitient`` child processes with this checkout's
    ``src`` first on ``PYTHONPATH``, not the installed console script and not a live
    slash invocation.
    This shows how the commands, the per-command directory and the token behave.
    It does not show that a live session writes that form, or that the ``omnitient``
    its ``PATH`` finds is this checkout's code.
    """

    @pytest.fixture
    def launcher(self, tmp_path: Path) -> Path:
        directory = tmp_path / "launcher"
        (directory / "docs").mkdir(parents=True)
        (directory / "README.md").write_text("the launcher's own\n", encoding="utf-8")
        (directory / "docs" / "spec.md").write_text("launcher spec\n", encoding="utf-8")
        return directory

    @pytest.fixture
    def sibling(self, tmp_path: Path) -> Path:
        directory = tmp_path / "sibling"
        directory.mkdir()
        (directory / "README.md").write_text("the sibling's own\n", encoding="utf-8")
        return directory

    @pytest.fixture
    def pkg_file(self, write_package: Write, approved: WorkPackage) -> Path:
        return write_package(approved)

    def preview_words(
        self, checkout: Path, repo: Path, out: Path, pkg_file: Path, *extra: object
    ) -> tuple[object, ...]:
        return (
            "start", "preview", f"--checkout={checkout}", "--root", f"repo={repo}",
            "--out", out, *extra, "--", pkg_file,
        )  # fmt: skip

    def handoff_words(
        self, checkout: Path, repo: Path, out: Path, pkg_file: Path, token: str
    ) -> tuple[object, ...]:
        return (
            "start", "handoff", f"--checkout={checkout}", "--root", f"repo={repo}",
            "--expect-preview", token, "--out", out, "--", pkg_file,
        )  # fmt: skip

    def token_for(
        self, launcher: Path, checkout: Path, repo: Path, out: Path, pkg_file: Path
    ) -> str:
        done = shell_run(
            omnitient_words(*self.preview_words(checkout, repo, out, pkg_file),
                            chdir=checkout),
            launcher,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr
        match = TOKEN.search(done.stdout)
        assert match, done.stdout
        return match.group(1)

    def test_the_pytest_process_imports_the_source_under_test(self) -> None:
        assert Path(start.__file__).resolve() == ROOT / "src" / "omnitient" / "start.py"
        assert Path(omnitient.__file__).resolve() == (
            ROOT / "src" / "omnitient" / "__init__.py"
        )

    def test_the_child_processes_import_the_source_under_test(
        self, launcher: Path, sibling: Path
    ) -> None:
        for chdir in (None, sibling):
            words = [
                sys.executable,
                "-c",
                "import omnitient; print(omnitient.__file__)",
            ]
            if chdir is not None:
                words = ["env", f"--chdir={chdir}", *words]
            done = shell_run(words, launcher)
            assert done.returncode == 0, done.stderr
            assert done.stdout.strip() == str(
                ROOT / "src" / "omnitient" / "__init__.py"
            )

    def test_the_preview_from_a_launcher_sees_the_target_as_its_working_directory(
        self, launcher: Path, sibling: Path, repo: Path, out: Path, pkg_file: Path
    ) -> None:
        before = tree_snapshot(launcher), tree_snapshot(sibling)
        done = shell_run(
            omnitient_words(*self.preview_words(sibling, repo, out, pkg_file),
                            chdir=sibling),
            launcher,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr
        assert "status: READY" in done.stdout
        assert f"target checkout: {sibling.resolve()}" in done.stdout
        assert (
            "target checkout is the working directory of this command: yes"
            in done.stdout
        )
        assert TOKEN.search(done.stdout)
        assert "no usable handoff token" not in done.stdout
        assert not out.exists(), "a preview writes nothing"
        assert (tree_snapshot(launcher), tree_snapshot(sibling)) == before

    def test_a_direct_preview_from_the_launcher_keeps_its_no_token_result(
        self, launcher: Path, sibling: Path, repo: Path, out: Path, pkg_file: Path
    ) -> None:
        done = shell_run(
            omnitient_words(*self.preview_words(sibling, repo, out, pkg_file),
                            chdir=None),
            launcher,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr
        assert (
            "target checkout is the working directory of this command: NO"
            in done.stdout
        )
        assert "no usable handoff token" in done.stdout
        assert "not the working directory of this command" in done.stdout
        assert not TOKEN.search(done.stdout)
        assert not out.exists()
        # Nothing can start from here, so no directory is shown as a write.
        block = write_block(done.stdout)
        assert start.NO_HANDOFF_WRITE_LINE in block
        assert not [line for line in block if line.startswith(HANDOFF_WRITE)]
        assert start.OTHER_EFFECTS_LINE in block

    def test_the_preview_from_a_launcher_shows_the_handoff_write(
        self, launcher: Path, sibling: Path, repo: Path, out: Path, pkg_file: Path
    ) -> None:
        """Both working-directory forms print the same write scope.

        The preview writes nothing, and the one write of the later handoff is the
        owner's new directory.
        """
        before = tree_snapshot(launcher), tree_snapshot(sibling)
        explicit = shell_run(
            omnitient_words(*self.preview_words(sibling, repo, out, pkg_file),
                            chdir=sibling),
            launcher,
        )  # fmt: skip
        default = shell_run(
            omnitient_words(
                "start", "preview", "--root", f"repo={repo}", "--out", out, "--",
                pkg_file, chdir=None,
            ),
            sibling,
        )  # fmt: skip
        assert explicit.returncode == default.returncode == 0, explicit.stderr
        block = write_block(explicit.stdout)
        assert block == write_block(default.stdout)
        assert f"{HANDOFF_WRITE}{out}{HANDOFF_WRITE_TAIL}" in block
        assert start.PREVIEW_WRITES_LINE in block
        assert start.OTHER_EFFECTS_LINE in block
        assert TOKEN.search(explicit.stdout)
        assert not out.exists()
        assert (tree_snapshot(launcher), tree_snapshot(sibling)) == before

    def test_the_handoff_in_the_same_form_writes_only_the_handoff_directory(
        self, launcher: Path, sibling: Path, repo: Path, out: Path, pkg_file: Path
    ) -> None:
        token = self.token_for(launcher, sibling, repo, out, pkg_file)
        before = tree_snapshot(launcher), tree_snapshot(sibling)
        done = shell_run(
            omnitient_words(*self.handoff_words(sibling, repo, out, pkg_file, token),
                            chdir=sibling),
            launcher,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr
        assert "handoff delivered" in done.stdout
        assert sorted(p.name for p in out.iterdir()) == sorted(
            [HANDOFF_FILE, PROBE_FILE, "handoff-implementation.meta.json"]
        )
        assert (tree_snapshot(launcher), tree_snapshot(sibling)) == before
        plan = start.plan_lines(start.reading_plan((out / HANDOFF_FILE).read_bytes()))
        lines = done.stdout.splitlines()
        assert lines[len(lines) - len(plan) :] == plan, "the plan is the output's tail"

    def test_the_handoff_from_the_launcher_without_the_form_is_refused(
        self, launcher: Path, sibling: Path, repo: Path, out: Path, pkg_file: Path
    ) -> None:
        token = self.token_for(launcher, sibling, repo, out, pkg_file)
        done = shell_run(
            omnitient_words(*self.handoff_words(sibling, repo, out, pkg_file, token),
                            chdir=None),
            launcher,
        )  # fmt: skip
        assert done.returncode == 1
        assert "error[start.checkout_not_cwd]" in done.stderr
        assert done.stdout == ""
        assert not out.exists()

    def test_a_token_printed_for_one_target_starts_nothing_in_another(
        self,
        launcher: Path,
        sibling: Path,
        tmp_path: Path,
        repo: Path,
        out: Path,
        pkg_file: Path,
    ) -> None:
        token = self.token_for(launcher, sibling, repo, out, pkg_file)
        other = tmp_path / "other checkout"
        other.mkdir()
        done = shell_run(
            omnitient_words(*self.handoff_words(other, repo, out, pkg_file, token),
                            chdir=other),
            launcher,
        )  # fmt: skip
        assert done.returncode == 1
        assert "error[start.changed]" in done.stderr
        assert {n for n in start.FACT_NAMES if n in done.stderr} == {
            "target checkout location",
            "target checkout identity",
        }
        assert done.stdout == ""
        assert not out.exists()

    def test_a_directory_replaced_after_the_preview_is_a_change(
        self, launcher: Path, sibling: Path, tmp_path: Path, repo: Path, out: Path,
        pkg_file: Path,
    ) -> None:  # fmt: skip
        token = self.token_for(launcher, sibling, repo, out, pkg_file)
        # The old directory stays, so the new one cannot reuse its inode number.
        sibling.rename(tmp_path / "moved sibling")
        sibling.mkdir()
        done = shell_run(
            omnitient_words(*self.handoff_words(sibling, repo, out, pkg_file, token),
                            chdir=sibling),
            launcher,
        )  # fmt: skip
        assert done.returncode == 1
        assert "error[start.changed]" in done.stderr
        assert {n for n in start.FACT_NAMES if n in done.stderr} == {
            "target checkout identity"
        }
        assert not out.exists()

    def test_an_unavailable_checkout_stops_before_omnitient_runs(
        self, launcher: Path, tmp_path: Path, repo: Path, out: Path, pkg_file: Path
    ) -> None:
        missing = tmp_path / "no such checkout"
        done = shell_run(
            omnitient_words(*self.preview_words(missing, repo, out, pkg_file),
                            chdir=missing),
            launcher,
        )  # fmt: skip
        assert done.returncode != 0
        assert done.stdout == ""
        assert "start." not in done.stderr, "omnitient never ran"
        assert not missing.exists(), "a missing checkout is never created"
        assert not out.exists()

    def test_an_existing_checkout_that_is_a_file_or_has_no_parent_for_out_is_refused(
        self, launcher: Path, sibling: Path, tmp_path: Path, repo: Path, pkg_file: Path
    ) -> None:
        not_a_directory = tmp_path / "plain file"
        not_a_directory.write_text("x", encoding="utf-8")
        done = shell_run(
            omnitient_words(
                *self.preview_words(not_a_directory, repo, tmp_path / "o", pkg_file),
                chdir=sibling,
            ),
            launcher,
        )
        assert done.returncode == 1
        assert "error[start.checkout]" in done.stderr
        orphan = tmp_path / "no parent" / "handoff"
        done = shell_run(
            omnitient_words(*self.preview_words(sibling, repo, orphan, pkg_file),
                            chdir=sibling),
            launcher,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr
        assert "no usable handoff token" in done.stdout
        assert not TOKEN.search(done.stdout)
        assert not orphan.parent.exists()

    def test_the_command_resolves_a_relative_package_against_its_own_directory(
        self, launcher: Path, sibling: Path, repo: Path, out: Path, pkg_file: Path
    ) -> None:
        """Why the skill refuses a relative path instead of completing one.

        Nothing in the command line rejects it: the same text names the launcher's
        package from the launcher and the target's from the target.
        """
        shutil.copytree(pkg_file.parent, sibling / "pkg")
        (launcher / "pkg").mkdir()
        before = tree_snapshot(launcher)
        words = (
            "start", "preview", f"--checkout={sibling}", "--root", f"repo={repo}",
            "--out", out, "--", "pkg",
        )  # fmt: skip
        in_target = shell_run(omnitient_words(*words, chdir=sibling), launcher)
        assert in_target.returncode == 0, in_target.stderr
        assert f"package file: {(sibling / 'pkg' / 'work-package.json').resolve()}" in (
            in_target.stdout
        )
        assert TOKEN.search(in_target.stdout)
        # From the launcher the same text names the launcher's empty directory.
        direct = shell_run(omnitient_words(*words, chdir=None), launcher)
        assert direct.returncode == 1
        assert not out.exists()
        assert tree_snapshot(launcher) == before

    def test_spaces_quotes_and_metacharacters_are_data(
        self, tmp_path: Path, launcher: Path, repo: Path, approved: WorkPackage
    ) -> None:
        name = "my dir; touch PWNED1 $(touch PWNED2) `touch PWNED3` 'q' \"dq\" *"
        work = tmp_path / "hostile"
        checkout = work / f"checkout {name}"
        roots = work / f"roots {name}"
        out = work / f"out {name}"
        pkg_dir = work / f"pkg {name}"
        for directory in (checkout, pkg_dir):
            directory.mkdir(parents=True)
        shutil.copytree(repo, roots)
        (pkg_dir / "work-package.json").write_bytes(dumps(approved))
        words = (
            "start", "preview", f"--checkout={checkout}", "--root", f"repo={roots}",
            "--out", out, "--", pkg_dir,
        )  # fmt: skip
        preview = shell_run(omnitient_words(*words, chdir=checkout), launcher)
        assert preview.returncode == 0, preview.stderr
        match = TOKEN.search(preview.stdout)
        assert match, preview.stdout
        started = shell_run(
            omnitient_words(
                "start", "handoff", f"--checkout={checkout}", "--root",
                f"repo={roots}", "--expect-preview", match.group(1), "--out", out,
                "--", pkg_dir, chdir=checkout,
            ),
            launcher,
        )  # fmt: skip
        assert started.returncode == 0, started.stderr
        assert (out / HANDOFF_FILE).is_file()
        assert not list(tmp_path.rglob("PWNED*"))
        assert sorted(p.name for p in work.iterdir()) == sorted(
            [checkout.name, roots.name, out.name, pkg_dir.name]
        )

    def test_the_default_route_still_starts_from_the_target(
        self, sibling: Path, repo: Path, out: Path, pkg_file: Path
    ) -> None:
        words = (
            "start", "preview", "--root", f"repo={repo}", "--out", out, "--", pkg_file,
        )  # fmt: skip
        preview = shell_run(omnitient_words(*words, chdir=None), sibling)
        assert preview.returncode == 0, preview.stderr
        assert (
            "target checkout is the working directory of this command: yes"
            in preview.stdout
        )
        match = TOKEN.search(preview.stdout)
        assert match
        started = shell_run(
            omnitient_words(
                "start", "handoff", "--root", f"repo={repo}", "--expect-preview",
                match.group(1), "--out", out, "--", pkg_file, chdir=None,
            ),
            sibling,
        )  # fmt: skip
        assert started.returncode == 0, started.stderr

    def test_the_explicit_form_also_works_when_the_launcher_is_the_target(
        self, sibling: Path, repo: Path, out: Path, pkg_file: Path
    ) -> None:
        done = shell_run(
            omnitient_words(*self.preview_words(sibling, repo, out, pkg_file),
                            chdir=sibling),
            sibling,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr
        assert TOKEN.search(done.stdout)

    def test_with_the_launcher_as_the_target_the_form_changes_no_fact_and_starts(
        self, sibling: Path, repo: Path, out: Path, pkg_file: Path
    ) -> None:
        """``--checkout`` naming the session's own directory is the same start."""
        default = shell_run(
            omnitient_words(
                "start", "preview", "--root", f"repo={repo}", "--out", out, "--",
                pkg_file, chdir=None,
            ),
            sibling,
        )  # fmt: skip
        explicit = shell_run(
            omnitient_words(*self.preview_words(sibling, repo, out, pkg_file),
                            chdir=sibling),
            sibling,
        )  # fmt: skip
        assert default.returncode == explicit.returncode == 0
        default_token = TOKEN.search(default.stdout)
        token = TOKEN.search(explicit.stdout)
        assert default_token
        assert token
        assert token.group(1) == default_token.group(1)
        before = tree_snapshot(sibling)
        started = shell_run(
            omnitient_words(*self.handoff_words(sibling, repo, out, pkg_file,
                                                token.group(1)),
                            chdir=sibling),
            sibling,
        )  # fmt: skip
        assert started.returncode == 0, started.stderr
        assert "handoff delivered" in started.stdout
        assert tree_snapshot(sibling) == before


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
class TestIgnoreBoundary:
    """Only the shipped skill is un-ignored, even if a global rule hides .claude/.

    These ask Git about paths only; no file is opened or read.
    """

    def ignored(self, tmp_path: Path, path: str) -> bool:
        excludes = tmp_path / "global-excludes"
        excludes.write_text(".claude/\n", encoding="utf-8")
        config = tmp_path / "global-gitconfig"
        config.write_text(f"[core]\n\texcludesFile = {excludes}\n", encoding="utf-8")
        env = {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}
        result = subprocess.run(
            [
                str(shutil.which("git")),
                "-C",
                str(ROOT),
                "check-ignore",
                "-q",
                "--no-index",
                path,
            ],
            env=env,
            capture_output=True,
            check=False,
            timeout=60,
        )
        assert result.returncode in {0, 1}, result.stderr
        return result.returncode == 0

    def test_the_shipped_skill_is_tracked(self, tmp_path: Path) -> None:
        assert not self.ignored(tmp_path, ".claude/skills/omnitient-start/SKILL.md")

    @pytest.mark.parametrize(
        "path",
        [
            ".claude/settings.json",
            ".claude/settings.local.json",
            ".claude/test.local.json",
            ".claude/worktrees/agent-1/file",
            ".claude/agent-memory/notes.md",
            ".claude/scheduled_tasks.lock",
            ".claude/skills/other-skill/SKILL.md",
            ".claude/skills/omnitient-start-old/SKILL.md",
        ],
    )
    def test_everything_else_under_claude_stays_ignored(
        self, tmp_path: Path, path: str
    ) -> None:
        assert self.ignored(tmp_path, path)


class TestMovingABundle:
    """A start bundle is a third kind of bundle (docs/o1-contract.md section 8.4).

    It is written once, into a directory that is new, and moves by starting again.
    """

    META = "handoff-implementation.meta.json"

    @staticmethod
    def files(directory: Path) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in sorted(directory.iterdir())}

    def test_it_lists_the_handoff_and_the_probe_and_no_json(
        self, session: Session, out: Path
    ) -> None:
        assert session.handoff(session.token())[0] == 0
        bundle = read_bundle(out, self.META)
        assert sorted(bundle.files) == [HANDOFF_FILE, PROBE_FILE]
        assert sorted(bundle.manifest["outputs"]) == [HANDOFF_FILE, PROBE_FILE]

    def test_the_handoff_is_the_markdown_that_render_writes(
        self, session: Session, out: Path, run: Run
    ) -> None:
        assert session.handoff(session.token())[0] == 0
        code, stdout, _ = run(
            "render", session.pkg_file, "--stage", "implementation",
            "--format", "md", "--out", "-", "--root", f"repo={session.repo}",
        )  # fmt: skip
        assert code == 0
        assert (out / HANDOFF_FILE).read_bytes() == stdout.encode("utf-8")

    def test_a_copy_verifies_and_still_names_where_it_was_written(
        self, session: Session, out: Path, tmp_path: Path
    ) -> None:
        assert session.handoff(session.token())[0] == 0
        copy = tmp_path / "copy"
        shutil.copytree(out, copy)
        copied = read_bundle(copy, self.META)  # the digests verify all the same
        assert copied.manifest["package_file"] == str(session.pkg_file.resolve())
        assert copied.manifest["host_roots"] == {"repo": str(session.repo.resolve())}

    def test_it_moves_by_starting_again_into_a_new_directory(
        self, session: Session, run: Run, out: Path, tmp_path: Path
    ) -> None:
        old_token = session.token()
        assert session.handoff(old_token)[0] == 0
        written = self.files(out)

        final_pkg = tmp_path / "final" / "work-package.json"
        final_pkg.parent.mkdir()
        shutil.copy(session.pkg_file, final_pkg)
        final_repo = tmp_path / "final-repo"
        shutil.copytree(session.repo, final_repo)
        final = Session(run, final_pkg, final_repo, tmp_path / "final-out")

        # What the owner confirmed for the old location is not a go-ahead for the
        # new one, and a refusal creates nothing.
        code, stdout, err = final.handoff(old_token)
        assert (code, stdout) == (1, "")
        assert "start.changed" in err
        assert not final.out.exists()

        assert final.handoff(final.token())[0] == 0  # a fresh preview, a new go-ahead
        moved = read_bundle(final.out, self.META)
        assert moved.manifest["package_file"] == str(final_pkg.resolve())
        assert moved.manifest["host_roots"] == {"repo": str(final_repo.resolve())}
        # The same handoff and probe bytes, and the old bundle as it was.
        assert moved.files == {name: written[name] for name in moved.files}
        assert self.files(out) == written
