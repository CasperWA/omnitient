# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""The pure verdict of ``render --check`` (docs/o1-contract.md, section 8.4).

These tests build assessments by hand and never touch a file or a stream; the
command around them is covered in ``test_cli.py``.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

import omnitient
from omnitient import cli, render_check
from omnitient.errors import Diagnostic
from omnitient.model import HandoffStage
from omnitient.readiness import Readiness
from omnitient.render_check import (
    FIELD_WIDTH,
    MAX_JSON_BYTES,
    MAX_LISTED_DIAGNOSTICS,
    OMISSIONS,
    CheckAssessment,
    compared,
    exit_code,
    json_document,
    refused_bundle,
    render_json,
    text_report,
    unassessable,
)

MANIFEST = "handoff-planning.meta.json"
MD, JS = "handoff-planning.md", "handoff-planning.json"
REVISION = "a" * 64
OTHER = "b" * 64
FILE_SHA = "c" * 64


def strict(data: bytes) -> dict[str, Any]:
    """Decode as a consumer must: UTF-8, no duplicate key, no non-finite number."""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _ in items]
        assert len(keys) == len(set(keys)), "duplicate key"
        return dict(items)

    def constant(name: str) -> Any:
        raise AssertionError(f"non-finite constant {name}")

    decoded = json.loads(
        data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant
    )
    assert isinstance(decoded, dict)
    return decoded


def ready(stage: HandoffStage = "planning") -> Readiness:
    return Readiness(stage, (), ())


def blocked(stage: HandoffStage = "planning") -> Readiness:
    return Readiness(
        stage,
        (Diagnostic("decision.unresolved", "blocker", "the question?", "D1"),),
        (Diagnostic("context.missing", "warning", "root:docs/x.md: gone", "notes"),),
    )


def match(**changes: Any) -> CheckAssessment:
    base: dict[str, Any] = {
        "listed": [MD, JS],
        "changed": [],
        "recorded_revision": REVISION,
        "recorded_file_sha256": FILE_SHA,
        "current_revision": REVISION,
        "current_file_sha256": FILE_SHA,
        "readiness": ready(),
    }
    base.update(changes)
    return compared("planning", MANIFEST, **base)


# --- the assessment drives the exit status ---------------------------------


def test_the_exit_status_follows_the_outcome_and_the_documented_values() -> None:
    assert (cli.EXIT_OK, cli.EXIT_REFUSED, cli.EXIT_NOT_READY) == (
        render_check.EXIT_MATCH,
        render_check.EXIT_REFUSED,
        render_check.EXIT_DIFFERS,
    )
    assert exit_code(match()) == 0
    assert (
        exit_code(match(readiness=blocked())) == 0
    )  # blocked readiness: still a match
    assert exit_code(match(changed=[JS])) == 3
    assert (
        exit_code(refused_bundle("planning", MANIFEST, ["p"], unsupported=False)) == 1
    )
    assert exit_code(refused_bundle("planning", MANIFEST, ["p"], unsupported=True)) == 1
    unread = unassessable(
        "planning",
        MANIFEST,
        [MD],
        [],
        recorded_revision=None,
        recorded_file_sha256=None,
    )
    assert exit_code(unread) == 1


def test_the_outcome_names_the_question_that_stopped_the_check() -> None:
    assert match().outcome == "match"
    assert match(changed=[MD]).outcome == "differs"
    assert (
        refused_bundle("planning", MANIFEST, [], unsupported=False).outcome
        == "bundle_incomplete"
    )
    assert (
        refused_bundle("planning", MANIFEST, [], unsupported=True).outcome
        == "bundle_unsupported"
    )


# --- text ------------------------------------------------------------------


def test_the_text_of_a_match_is_exactly_the_long_standing_wording() -> None:
    report = text_report(match())
    assert report.stderr == ()
    assert report.stdout == (
        "omnitient render --check: stage planning",
        f"bundle integrity: verified ({MANIFEST}; {MD}, {JS}; unlisted files are not read)",
        f"document currency: matches the current inputs ({MD}, {JS})",
        f"package revision: recorded {REVISION}; current {REVISION} (same)",
        f"package file sha256: recorded {FILE_SHA}; current {FILE_SHA} (same)",
        (
            "  recorded values are provenance read from the manifest: not verified "
            "and never used to decide currency"
        ),
        "current readiness for planning: READY",
        (
            "this compares bytes at the moment they were read; it is no approval, "
            "acceptance or authority to proceed, and the manifest does not show "
            "who wrote the bundle"
        ),
    )


def test_the_text_of_a_difference_names_each_document_and_keeps_the_axes_apart() -> (
    None
):
    report = text_report(
        match(
            changed=[MD],
            recorded_revision=None,
            current_file_sha256=OTHER,
            readiness=blocked(),
        )
    )
    lines = report.stdout
    assert f"document currency: differs from the current inputs ({MD})" in lines
    assert f"  equal to the current rendering: {JS}" in lines
    assert f"package revision: recorded not available; current {REVISION}" in lines
    assert (
        f"package file sha256: recorded {FILE_SHA}; current {OTHER} (different)"
        in lines
    )
    assert "current readiness for planning: BLOCKED (1 blocker(s))" in lines
    assert "  blocker[decision.unresolved] D1: the question?" in lines
    assert "  warning[context.missing] notes: root:docs/x.md: gone" in lines


def test_the_text_of_a_refusal_goes_to_standard_error_only() -> None:
    incomplete = text_report(
        refused_bundle(
            "planning", MANIFEST, ["a problem", "another"], unsupported=False
        )
    )
    assert incomplete.stdout == ()
    assert incomplete.stderr == (
        "error[check.bundle_incomplete] a problem",
        "error[check.bundle_incomplete] another",
        "bundle integrity: does not verify under its own manifest; nothing was compared",
    )
    unsupported = text_report(
        refused_bundle("planning", MANIFEST, ["names"], unsupported=True)
    )
    assert unsupported.stdout == ()
    assert unsupported.stderr[0] == "error[check.bundle_unsupported] names"
    assert unsupported.stderr[-1] == (
        "bundle integrity: not an ordinary render bundle of this stage; "
        "nothing was compared"
    )
    unread = text_report(
        unassessable(
            "planning",
            MANIFEST,
            [MD, JS],
            [Diagnostic("schema.invalid", "error", "bad", "scope[0]")],
            recorded_revision=REVISION,
            recorded_file_sha256=None,
        )
    )
    assert unread.stdout == ()
    assert unread.stderr == (
        "error[schema.invalid] scope[0]: bad",
        (
            "error[check.unassessable] the current inputs cannot be assessed, "
            "so nothing was compared"
        ),
        f"bundle integrity: verified ({MANIFEST}); document currency: cannot be assessed",
    )


def test_text_lines_are_bounded_and_have_no_terminal_control() -> None:
    hostile = "x\x1b[31m\u202e" + "long " * 200
    many = tuple(
        Diagnostic("decision.unresolved", "blocker", hostile, f"D{i}")
        for i in range(30)
    )
    report = text_report(match(readiness=Readiness("planning", many, ())))
    assert "  ... and 10 more" in report.stdout
    refusal_lines = text_report(
        refused_bundle("planning", MANIFEST, [hostile], unsupported=False)
    ).stderr
    for line in (*report.stdout, *refusal_lines):
        assert len(line) < 400 or line.startswith(("omnitient", "this compares"))
        assert all(char.isprintable() for char in line)


# --- JSON ------------------------------------------------------------------


def test_the_json_of_a_match_separates_integrity_currency_and_readiness() -> None:
    doc = strict(render_json(match()))
    assert doc["schema"] == "omnitient/render-check"
    assert doc["schema_version"] == 1
    assert doc["tool"] == {"name": "omnitient", "version": omnitient.__version__}
    assert (doc["stage"], doc["outcome"], doc["exit_status"]) == (
        "planning",
        "match",
        0,
    )
    assert doc["integrity"] == {
        "state": "verified",
        "manifest": MANIFEST,
        "reasons": [],
    }
    assert doc["currency"] == {
        "state": "matches",
        "reasons": ["check.documents_match"],
        "differing": [],
    }
    assert doc["documents"] == [
        {"name": MD, "format": "md", "state": "matches"},
        {"name": JS, "format": "json", "state": "matches"},
    ]
    assert doc["readiness"]["state"] == "ready"
    assert doc["package"] == {
        "state": "assessed",
        "revision": REVISION,
        "file_sha256": FILE_SHA,
    }
    assert doc["unavailable"] == []
    assert doc["omissions"] == list(OMISSIONS) == sorted(OMISSIONS)


def test_a_difference_names_each_document_and_a_blocked_match_is_still_a_match() -> (
    None
):
    doc = strict(render_json(match(changed=[JS])))
    assert (doc["outcome"], doc["exit_status"]) == ("differs", 3)
    assert doc["currency"]["differing"] == [JS]
    assert [d["state"] for d in doc["documents"]] == ["matches", "differs"]
    doc = strict(render_json(match(readiness=blocked())))
    assert (doc["outcome"], doc["exit_status"]) == ("match", 0)
    assert doc["readiness"]["state"] == "blocked"
    assert doc["readiness"]["blockers"] == {
        "count": 1,
        "listed": [
            {"code": "decision.unresolved", "severity": "blocker", "location": "D1"}
        ],
        "truncated": False,
    }
    assert doc["readiness"]["warnings"]["listed"] == [
        {"code": "context.missing", "severity": "warning", "location": "notes"}
    ]


def test_recorded_values_are_informational_and_kept_apart_from_the_current_ones() -> (
    None
):
    doc = strict(
        render_json(match(recorded_revision=OTHER, recorded_file_sha256=FILE_SHA))
    )
    assert doc["recorded"] == {
        "informational": True,
        "state": "read",
        "revision": OTHER,
        "revision_relation": "different",
        "package_file_sha256": FILE_SHA,
        "package_file_relation": "same",
    }
    assert doc["package"]["revision"] == REVISION  # the current one, unchanged
    assert doc["currency"]["state"] == "matches"  # a relation never decides currency


@pytest.mark.parametrize(
    "recorded", [None, "", "A" * 64, "a" * 63, "a" * 65, "z" * 64, "../" + "a" * 61, 7]
)
def test_a_recorded_value_that_is_not_a_sha256_is_never_reported(recorded: Any) -> None:
    doc = strict(
        render_json(match(recorded_revision=recorded, recorded_file_sha256=recorded))
    )
    assert doc["recorded"]["revision"] is None
    assert doc["recorded"]["package_file_sha256"] is None
    assert doc["recorded"]["revision_relation"] == "unavailable"
    assert doc["recorded"]["package_file_relation"] == "unavailable"


def test_a_refused_bundle_makes_everything_after_integrity_unavailable() -> None:
    for unsupported, outcome, state, reason in (
        (False, "bundle_incomplete", "not_verified", "check.bundle_incomplete"),
        (True, "bundle_unsupported", "unsupported", "check.bundle_unsupported"),
    ):
        refused = refused_bundle(
            "implementation",
            "handoff-implementation.meta.json",
            ["one", "two"],
            unsupported=unsupported,
            unreadable_count=1,
        )
        doc = strict(render_json(refused))
        assert (doc["outcome"], doc["exit_status"]) == (outcome, 1)
        assert doc["integrity"] == {
            "state": state,
            "manifest": "handoff-implementation.meta.json",
            "reasons": [reason],
            "problem_count": 2,
            "unreadable_count": 1,
        }
        assert doc["currency"] == {
            "state": "unavailable",
            "reasons": ["check.not_compared"],
            "differing": [],
        }
        assert doc["documents"] == []
        assert doc["readiness"] == {
            "state": "unavailable",
            "stage": "implementation",
            "reasons": ["check.not_compared"],
        }
        assert doc["package"] == {
            "state": "unavailable",
            "revision": None,
            "file_sha256": None,
        }
        assert doc["recorded"]["state"] == "unavailable"
        assert doc["unavailable"] == [
            "currency",
            "documents",
            "package",
            "readiness",
            "recorded",
        ]


def test_inputs_that_cannot_be_assessed_are_unavailable_and_never_a_difference() -> (
    None
):
    unread = unassessable(
        "planning",
        MANIFEST,
        [MD, JS],
        [Diagnostic("schema.invalid", "error", "/home/x/secret path", "p")],
        recorded_revision=REVISION,
        recorded_file_sha256=FILE_SHA,
    )
    doc = strict(render_json(unread))
    assert (doc["outcome"], doc["exit_status"]) == ("unassessable", 1)
    assert doc["integrity"]["state"] == "verified"
    assert doc["currency"]["state"] == "unavailable"
    assert doc["currency"]["differing"] == []
    assert doc["currency"]["underlying"] == {
        "count": 1,
        "listed": [{"code": "schema.invalid", "severity": "error"}],
        "truncated": False,
    }
    assert [d["state"] for d in doc["documents"]] == ["unavailable", "unavailable"]
    assert doc["readiness"]["state"] == "unavailable"
    assert doc["recorded"]["state"] == "read"
    assert doc["recorded"]["revision_relation"] == "unavailable"
    assert doc["unavailable"] == ["currency", "package", "readiness"]
    assert "/home/x" not in json.dumps(doc)


def test_the_json_has_no_message_path_or_content_field() -> None:
    doc = json_document(match(readiness=blocked()))

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            assert not {"message", "path", "content", "detail", "host"} & set(value)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(doc)
    assert "the question?" not in json.dumps(doc)
    assert "gone" not in json.dumps(doc)


def test_the_same_assessment_gives_the_same_bytes() -> None:
    first = render_json(match(readiness=blocked(), changed=[MD]))
    assert first == render_json(match(readiness=blocked(), changed=[MD]))
    assert first.endswith(b"}\n")
    assert first.count(b"\n") > 10  # indented, one key per line
    first.decode("ascii")


def test_every_list_is_cut_and_says_so() -> None:
    many = tuple(
        Diagnostic("decision.unresolved", "blocker", "m", f"D{i}") for i in range(35)
    )
    doc = strict(render_json(match(readiness=Readiness("planning", many, ()))))
    blockers = doc["readiness"]["blockers"]
    assert blockers["count"] == 35
    assert len(blockers["listed"]) == MAX_LISTED_DIAGNOSTICS
    assert blockers["truncated"] is True
    assert blockers["listed"][-1]["location"] == f"D{MAX_LISTED_DIAGNOSTICS - 1}"
    assert doc["limits"] == {"diagnostics_listed_per_list": MAX_LISTED_DIAGNOSTICS}


@pytest.mark.parametrize(
    "char", ["\x1b", "\u202e", "\U0001f600", "\x00", "\\", '"', "é"]
)
def test_the_worst_case_document_stays_within_its_bound(char: str) -> None:
    code = ("x" + char) * 200
    flood = tuple(Diagnostic(code, code, "m", code) for _ in range(100))
    problems = [char * 5000] * 50
    flooded = Readiness("planning", flood, flood)
    unread = unassessable(
        "planning",
        MANIFEST,
        [MD, JS],
        flood,
        recorded_revision=REVISION,
        recorded_file_sha256=FILE_SHA,
    )
    refused = refused_bundle("planning", MANIFEST, problems, unsupported=True)
    for assessment in (match(readiness=flooded), unread, refused):
        data = render_json(assessment)
        assert len(data) <= MAX_JSON_BYTES
        decoded = strict(data)
        data.decode("ascii")
        text = json.dumps(decoded)
        assert "\x1b" not in text
        assert "\u202e" not in text
    listed = strict(render_json(match(readiness=Readiness("planning", flood, flood))))
    entry = listed["readiness"]["blockers"]["listed"][0]
    assert len(entry["code"]) <= FIELD_WIDTH * 12  # escaped, but cut at the width
    assert entry["code"].count("x") <= FIELD_WIDTH


def test_the_largest_document_is_far_below_the_output_bound() -> None:
    from omnitient.limits import MAX_OUTPUT_BYTES

    assert MAX_JSON_BYTES < MAX_OUTPUT_BYTES


# --- purity ----------------------------------------------------------------


def test_the_module_does_no_input_or_output() -> None:
    source = Path(render_check.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0
    }
    assert (
        not {"os", "sys", "subprocess", "pathlib", "io", "socket", "shutil"} & imported
    )
    called = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert not {"print", "open", "input", "exec", "eval"} & called
