# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""The bounded overview index (docs/o2-overview-contract.md, section 12).

Every index a test produces goes through ``check_index``, a strict reader written
from the contract alone, and every collection that the full document can carry is
compared with ``project``, an independent projection of that full document.
"""

from __future__ import annotations

import errno
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from conftest import SPEC_TEXT, sha
from omnitient import cli as cli_module
from omnitient import overview as overview_module
from omnitient import overview_index, overview_render
from omnitient.cli import main
from omnitient.delivery import DeliverySummary
from omnitient.errors import Diagnostic
from omnitient.limits import MAX_OUTPUT_BYTES
from omnitient.model import STAGES, ContextRef, WorkPackage
from omnitient.overview import (
    ACTION_ORDER,
    Action,
    Counts,
    Entry,
    Overview,
    PackageSummary,
    StageReport,
)
from omnitient.serialize import content_digest, dumps

Doc = dict[str, Any]

NOT_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")

TOP_KEYS = [
    "schema",
    "schema_version",
    "discovery_complete",
    "assessment_complete",
    "results_status",
    "counts",
    "diagnostics",
    "entries",
]
COUNT_KEYS = [
    "collection_entries",
    "ignored",
    "candidates",
    "valid",
    "invalid",
    "excluded",
    "unassessed",
]
DIAGNOSTIC_KEYS = ["code", "severity", "location", "count"]
ENTRY_KEYS = ["path", "status", "package", "diagnostic_codes", "readiness"]
PACKAGE_KEYS = [
    "id",
    "title",
    "declared_stage",
    "content_digest",
    "manifest_schema_version",
    "delivery",
]
DELIVERY_KEYS = [
    "state",
    "current_revision_acceptance",
    "prior_revision_unwithdrawn_count",
    "withdrawn_acceptance_count",
    "acceptance_count",
    "withdrawal_count",
]
STATUSES = ["valid", "invalid", "excluded", "unassessed"]
MANIFEST = "/work-package.json"
PACKAGE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}(/[a-z0-9][a-z0-9-]{0,62}){2}")
DIGEST = re.compile(r"[0-9a-f]{64}")
IDENT = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")


# --- a strict reader written from the contract ------------------------------------


def _closed(pairs: list[tuple[str, Any]]) -> Doc:
    keys = [k for k, _ in pairs]
    assert len(keys) == len(set(keys)), f"duplicate keys {keys}"
    return dict(pairs)


def _refuse(text: str) -> Any:
    raise AssertionError(f"not an integer document value: {text}")


def _no_surrogate(value: Any) -> None:
    if isinstance(value, str):
        assert not any(0xD800 <= ord(c) <= 0xDFFF for c in value), value
    elif isinstance(value, dict):
        for item in value.values():
            _no_surrogate(item)
    elif isinstance(value, list):
        for item in value:
            _no_surrogate(item)


def _count(value: Any, high: int = 2_147_483_647) -> int:
    assert type(value) is int, value
    assert 0 <= value <= high, value
    return value


def _check_entry(entry: Doc) -> None:
    assert list(entry) == ENTRY_KEYS
    path, status = entry["path"], entry["status"]
    assert isinstance(path, str)
    assert path.endswith(MANIFEST)
    name = path[: -len(MANIFEST)]
    assert name not in ("", ".", "..")
    assert "/" not in name
    assert "\0" not in name
    surrogates = [c for c in name if 0xD800 <= ord(c) <= 0xDFFF]
    assert all(0xDC80 <= ord(c) <= 0xDCFF for c in surrogates)
    assert os.fsdecode(os.fsencode(name)) == name
    assert status in STATUSES
    codes = entry["diagnostic_codes"]
    assert isinstance(codes, list)
    assert all(isinstance(c, str) and c for c in codes)
    assert len(codes) == len(set(codes))
    _no_surrogate(codes)
    package, readiness = entry["package"], entry["readiness"]
    if status != "valid":
        assert package is None
        assert readiness is None
        assert codes, "an entry that is not valid says why"
        return
    assert list(package) == PACKAGE_KEYS
    _no_surrogate(package)
    assert PACKAGE_ID.fullmatch(package["id"])
    title = package["title"]
    assert isinstance(title, str)
    assert 1 <= len(title) <= 200
    assert not any(ord(c) < 0x20 or ord(c) == 0x7F for c in title)
    assert package["declared_stage"] in STAGES
    assert DIGEST.fullmatch(package["content_digest"])
    version = package["manifest_schema_version"]
    assert type(version) is int
    assert version in (1, 2)
    delivery = package["delivery"]
    assert list(delivery) == DELIVERY_KEYS
    state = delivery["state"]
    assert state in ("current", "prior_only", "withdrawn_only", "none", "unavailable")
    if version == 1:
        assert state == "unavailable"
    acceptance = delivery["current_revision_acceptance"]
    assert (state == "current") == (acceptance is not None)
    if acceptance is not None:
        assert IDENT.fullmatch(acceptance)
    for key in DELIVERY_KEYS[2:]:
        _count(delivery[key], 100)
    assert list(readiness) == ["planning", "implementation", "review"]
    for stage in readiness.values():
        assert list(stage) == ["ready", "actions"]
        assert type(stage["ready"]) is bool
        actions = stage["actions"]
        assert actions == [a for a in ACTION_ORDER if a in actions]
        assert len(actions) == len(set(actions))
        if not stage["ready"]:
            assert actions, "a stage that is not ready says what needs attention"


def check_index(data: bytes) -> Doc:
    """Accept ``data`` only if it is an index the contract allows; return it."""
    assert data, "an empty output is never an index"
    text = data.decode("ascii")
    doc: Doc = json.loads(
        text, object_pairs_hook=_closed, parse_float=_refuse, parse_constant=_refuse
    )
    canonical = json.dumps(doc, ensure_ascii=True, allow_nan=False, indent=2) + "\n"
    assert data == canonical.encode("ascii"), "not the canonical serialisation"
    assert list(doc) == TOP_KEYS
    assert doc["schema"] == "omnitient/overview-index"
    assert type(doc["schema_version"]) is int
    assert doc["schema_version"] == 1
    discovery, assessment = doc["discovery_complete"], doc["assessment_complete"]
    assert type(discovery) is bool
    assert type(assessment) is bool
    if assessment:
        assert discovery
    status = doc["results_status"]
    assert status in ("complete", "partial", "omitted")
    diagnostics = doc["diagnostics"]
    for diag in diagnostics:
        assert list(diag) == DIAGNOSTIC_KEYS
        assert isinstance(diag["code"], str)
        assert diag["code"]
        assert diag["severity"] in ("error", "warning")
        assert diag["location"] in ("collection", "roots", "output")
        assert _count(diag["count"]) >= 1
    triples = [(d["code"], d["severity"], d["location"]) for d in diagnostics]
    assert triples == sorted(set(triples)), "distinct and sorted"
    _no_surrogate(diagnostics)
    entries = doc["entries"]
    if status == "omitted":
        assert doc["counts"] is None
        assert entries == []
        assert len(diagnostics) == 1
        assert (diagnostics[0]["severity"], diagnostics[0]["count"]) == ("error", 1)
        if discovery:
            assert diagnostics[0]["code"] == "overview.output_limit"
        return doc
    counts = doc["counts"]
    assert list(counts) == COUNT_KEYS
    for value in counts.values():
        _count(value)
    assert counts["collection_entries"] == counts["ignored"] + counts["candidates"]
    assert counts["candidates"] == sum(counts[s] for s in STATUSES) == len(entries)
    for s in STATUSES:
        assert counts[s] == sum(e["status"] == s for e in entries)
    assert counts["candidates"] <= 100
    assert counts["collection_entries"] <= 1000
    for entry in entries:
        _check_entry(entry)
    names = [os.fsencode(e["path"][: -len(MANIFEST)]) for e in entries]
    assert all(a < b for a, b in pairwise(names))
    hiding = any(
        e["status"] == "unassessed"
        or (e["status"] == "excluded" and "overview.symlink" in e["diagnostic_codes"])
        for e in entries
    )
    if status == "complete":
        assert discovery
        assert not hiding
    else:
        assert not discovery
        assert hiding
    assert assessment == (discovery and counts["valid"] == counts["candidates"])
    by_id = Counter(e["package"]["id"] for e in entries if e["package"] is not None)
    shared = {i for i, n in by_id.items() if n > 1}
    for e in entries:
        carries = "overview.duplicate_id" in e["diagnostic_codes"]
        in_group = e["package"] is not None and e["package"]["id"] in shared
        assert carries == in_group
    duplicate = [d for d in diagnostics if d["code"] == "overview.duplicate_id"]
    assert [d["count"] for d in duplicate] == ([len(shared)] if shared else [])
    if any(d["code"] == "roots.unknown" for d in diagnostics):
        assert discovery
        assert assessment
    return doc


def implied_exit(doc: Doc) -> int:
    carriers = [
        e for e in doc["entries"] if "overview.duplicate_id" in e["diagnostic_codes"]
    ]
    ok = (
        doc["results_status"] == "complete"
        and doc["assessment_complete"]
        and not any(d["severity"] == "error" for d in doc["diagnostics"])
        and not carriers
    )
    return 0 if ok else 1


def project(full: Doc) -> Doc:
    """The index the contract derives from a full ``omnitient/overview`` document."""
    tally = Counter(
        (d["code"], d["severity"], d["location"]) for d in full["diagnostics"]
    )
    return {
        "schema": "omnitient/overview-index",
        "schema_version": 1,
        "discovery_complete": full["discovery_complete"],
        "assessment_complete": full["assessment_complete"],
        "results_status": full["results_status"],
        "counts": full["counts"],
        "diagnostics": [
            {"code": c, "severity": s, "location": loc, "count": n}
            for (c, s, loc), n in sorted(tally.items())
        ],
        "entries": [
            {
                "path": e["path"],
                "status": e["status"],
                "package": (
                    None
                    if e["package"] is None
                    else {k: e["package"][k] for k in PACKAGE_KEYS}
                ),
                "diagnostic_codes": list(
                    dict.fromkeys(d["code"] for d in e["diagnostics"])
                ),
                "readiness": (
                    None
                    if e["readiness"] is None
                    else {
                        stage: {
                            "ready": report["ready"],
                            "actions": [
                                a["code"]
                                for a in report["actions"]
                                if a["code"] != "handoff_ready"
                            ],
                        }
                        for stage, report in e["readiness"].items()
                    }
                ),
            }
            for e in full["entries"]
        ],
    }


# --- fixtures and helpers -----------------------------------------------------


def canonical(doc: Doc) -> bytes:
    text = json.dumps(doc, ensure_ascii=True, allow_nan=False, indent=2) + "\n"
    return text.encode("ascii")


def put(collection: Path, name: str, pkg: WorkPackage) -> Path:
    directory = collection / name
    directory.mkdir(parents=True, exist_ok=True)
    manifest = directory / "work-package.json"
    manifest.write_bytes(dumps(pkg))
    return manifest


def variant(pkg: WorkPackage, slug: str, **changes: Any) -> WorkPackage:
    return replace(pkg, work_package=slug, **changes)


@pytest.fixture
def coll(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def cli(capsys: pytest.CaptureFixture[str]) -> Callable[..., tuple[int, bytes, str]]:
    def invoke(*args: object) -> tuple[int, bytes, str]:
        code = main([str(a) for a in args])
        captured = capsys.readouterr()
        return code, captured.out.encode("utf-8"), captured.err

    return invoke


Cli = Callable[..., tuple[int, bytes, str]]


def index_of(cli: Cli, *args: object) -> tuple[int, Doc]:
    """Run ``overview --index``; check the document and that the exit follows it."""
    code, out, err = cli("overview", *args, "--index")
    assert err == ""
    doc = check_index(out)
    assert code == implied_exit(doc)
    return code, doc


def full_of(cli: Cli, *args: object) -> tuple[int, Doc]:
    code, out, err = cli("overview", *args, "--json")
    assert err == ""
    return code, json.loads(out)


def same_result(cli: Cli, *args: object) -> tuple[int, Doc]:
    """The index and the full document of one collection, which must agree."""
    code, doc = index_of(cli, *args)
    full_code, full = full_of(cli, *args)
    assert full["results_status"] != "omitted" or full["diagnostics"][0]["code"] != (
        "overview.output_limit"
    ), "this collection must fit the full document"
    assert doc == project(full)
    assert code == full_code
    return code, doc


# --- envelope, versions, projection ------------------------------------------


def test_index_envelope_key_order_types_and_canonical_bytes(
    cli: Cli, coll: Path, approved: WorkPackage, repo: Path
) -> None:
    put(coll, "p", approved)
    code, out, err = cli("overview", coll, "--root", f"repo={repo}", "--index")
    assert (code, err) == (0, "")
    assert out.endswith(b"}\n")
    assert not out.endswith(b"\n\n")
    assert check_index(out) == {
        "schema": "omnitient/overview-index",
        "schema_version": 1,
        "discovery_complete": True,
        "assessment_complete": True,
        "results_status": "complete",
        "counts": {
            "collection_entries": 1,
            "ignored": 0,
            "candidates": 1,
            "valid": 1,
            "invalid": 0,
            "excluded": 0,
            "unassessed": 0,
        },
        "diagnostics": [],
        "entries": [
            {
                "path": "p/work-package.json",
                "status": "valid",
                "package": {
                    "id": "demo/init/wp1",
                    "title": "Demo package",
                    "declared_stage": "implementation",
                    "content_digest": content_digest(approved),
                    "manifest_schema_version": 1,
                    "delivery": {
                        "state": "unavailable",
                        "current_revision_acceptance": None,
                        "prior_revision_unwithdrawn_count": 0,
                        "withdrawn_acceptance_count": 0,
                        "acceptance_count": 0,
                        "withdrawal_count": 0,
                    },
                },
                "diagnostic_codes": [],
                "readiness": {
                    "planning": {"ready": True, "actions": []},
                    "implementation": {"ready": True, "actions": []},
                    "review": {"ready": False, "actions": ["seek_approval"]},
                },
            }
        ],
    }


def test_manifest_v1_and_v2_entries_carry_their_version_and_delivery_summary(
    cli: Cli, coll: Path, package: WorkPackage, v2_package: WorkPackage, repo: Path
) -> None:
    put(coll, "a-v1", package)
    put(coll, "b-v2", variant(v2_package, "wp2"))
    _, doc = same_result(cli, coll, "--root", f"repo={repo}")
    v1, v2 = doc["entries"]
    assert v1["package"]["manifest_schema_version"] == 1
    assert v1["package"]["delivery"]["state"] == "unavailable"
    assert v2["package"]["manifest_schema_version"] == 2
    assert v2["package"]["delivery"]["state"] == "none"
    assert v2["package"]["declared_stage"] == "implementation"
    assert "digest_scheme" not in v2["package"]


def _valid(coll: Path, package: WorkPackage, repo: Path, _tmp: Path) -> list[str]:
    put(coll, "a", package)
    put(coll, "b", variant(package, "wp2", stage="done"))
    return ["--root", f"repo={repo}"]


def _warnings(coll: Path, package: WorkPackage, repo: Path, _tmp: Path) -> list[str]:
    optional = ContextRef("gone", "repo", "docs/gone.md", sha("x"), False)
    put(coll, "a", replace(package, context=(*package.context, optional)))
    return ["--root", f"repo={repo}"]


def _malformed(coll: Path, package: WorkPackage, repo: Path, _tmp: Path) -> list[str]:
    put(coll, "a", package)
    (coll / "b").mkdir()
    (coll / "b" / "work-package.json").write_text("{")
    return ["--root", f"repo={repo}"]


def _fifo(coll: Path, package: WorkPackage, repo: Path, _tmp: Path) -> list[str]:
    put(coll, "a", package)
    (coll / "b").mkdir()
    os.mkfifo(coll / "b" / "work-package.json")
    return ["--root", f"repo={repo}"]


def _duplicates(coll: Path, package: WorkPackage, repo: Path, _tmp: Path) -> list[str]:
    put(coll, "a", package)
    put(coll, "b", package)
    put(coll, "c", variant(package, "other"))
    return ["--root", f"repo={repo}"]


def _link(coll: Path, package: WorkPackage, repo: Path, _tmp: Path) -> list[str]:
    put(coll, "a", package)
    (coll / "b").symlink_to(coll / "a", target_is_directory=True)
    return ["--root", f"repo={repo}"]


def _ignored(coll: Path, package: WorkPackage, repo: Path, _tmp: Path) -> list[str]:
    put(coll, "a", package)
    (coll / ".hidden").write_text("x")
    (coll / "no-manifest").mkdir()
    put(coll, "a/nested", variant(package, "nested"))
    return ["--root", f"repo={repo}"]


ROWS = {
    # name: (builder, discovery, assessment, results_status, exit)
    "valid": (_valid, True, True, "complete", 0),
    "warnings": (_warnings, True, True, "complete", 0),
    "ignored": (_ignored, True, True, "complete", 0),
    "malformed": (_malformed, True, False, "complete", 1),
    "non-regular": (_fifo, True, False, "complete", 1),
    "duplicates": (_duplicates, True, True, "complete", 1),
    "link": (_link, False, False, "partial", 1),
}


@pytest.mark.parametrize("row", list(ROWS))
def test_index_is_the_projection_of_the_full_document_for_every_row(
    cli: Cli,
    coll: Path,
    package: WorkPackage,
    repo: Path,
    tmp_path: Path,
    row: str,
) -> None:
    build, discovery, assessment, status, exit_status = ROWS[row]
    args = build(coll, package, repo, tmp_path)
    code, doc = same_result(cli, coll, *args)
    assert code == exit_status
    assert (
        doc["discovery_complete"],
        doc["assessment_complete"],
        doc["results_status"],
    ) == (discovery, assessment, status)


@NOT_ROOT
def test_a_location_that_cannot_be_examined_is_unassessed_and_partial(
    cli: Cli, coll: Path, package: WorkPackage, repo: Path
) -> None:
    put(coll, "a", package)
    put(coll, "b", variant(package, "wp2"))
    (coll / "b").chmod(0)
    try:
        code, doc = same_result(cli, coll, "--root", f"repo={repo}")
    finally:
        (coll / "b").chmod(0o700)
    assert code == 1
    assert doc["results_status"] == "partial"
    assert [e["status"] for e in doc["entries"]] == ["valid", "unassessed"]
    assert doc["entries"][1]["diagnostic_codes"] == ["overview.discovery_unreadable"]


def test_entry_order_follows_the_full_document_and_file_system_bytes(
    cli: Cli, coll: Path, package: WorkPackage
) -> None:
    for i, name in enumerate(["b", "B", "a-1", "a", "\u00e9", "Z", "_x"]):
        put(coll, name, variant(package, f"wp-{i}"))
    _, doc = same_result(cli, coll)
    paths = [e["path"][: -len(MANIFEST)] for e in doc["entries"]]
    assert paths == sorted(paths, key=os.fsencode)
    assert paths == ["B", "Z", "_x", "a", "a-1", "b", "\u00e9"]


def _set(path: str, value: Any) -> Callable[[Doc], None]:
    def mutate(doc: Doc) -> None:
        *parents, last = path.split(".")
        target: Any = doc
        for part in parents:
            target = target[int(part)] if part.isdigit() else target[part]
        target[int(last) if last.isdigit() else last] = value

    return mutate


def _reverse_entries(doc: Doc) -> None:
    doc["entries"].reverse()


def _omit_with_entries(doc: Doc) -> None:
    doc["results_status"] = "omitted"


def _drop_carrier_code(doc: Doc) -> None:
    doc["entries"][1]["diagnostic_codes"] = []


def _unknown_root_while_incomplete(doc: Doc) -> None:
    doc["diagnostics"].append(
        {
            "code": "roots.unknown",
            "severity": "warning",
            "location": "roots",
            "count": 1,
        }
    )


DOCUMENT_FAULTS: dict[str, Callable[[Doc], None]] = {
    "version-boolean": _set("schema_version", True),
    "version-two": _set("schema_version", 2),
    "extra-key": _set("view", {}),
    "count-tally": _set("counts.valid", 4),
    "count-sum": _set("counts.ignored", 1),
    "count-overflow": _set("counts.ignored", 2_147_483_648),
    "unsorted": _reverse_entries,
    "omitted-with-entries": _omit_with_entries,
    "partial-hiding-nothing": _set("results_status", "partial"),
    "complete-without-discovery": _set("discovery_complete", False),
    "carrier-unflagged": _drop_carrier_code,
    "duplicate-count": _set("diagnostics.0.count", 2),
    "title-surrogate": _set("entries.0.package.title", "a\udcff"),
    "not-ready-without-action": _set("entries.0.readiness.review.actions", []),
    "invalid-with-package": _set("entries.3.package", {}),
    "action-order": _set(
        "entries.0.readiness.review.actions", ["seek_approval", "inspect_package"]
    ),
    "short-digest": _set("entries.0.package.content_digest", "ab"),
    "unknown-root-while-incomplete": _unknown_root_while_incomplete,
}
BYTE_FAULTS: dict[str, Callable[[bytes], bytes]] = {
    "float-version": lambda b: b.replace(
        b'"schema_version": 1,', b'"schema_version": 1.0,'
    ),
    "nan": lambda b: b.replace(b'"schema_version": 1,', b'"schema_version": NaN,'),
    "duplicate-key": lambda b: b.replace(b"{\n", b'{\n  "schema": "x",\n', 1),
    "two-line-feeds": lambda b: b + b"\n",
    "no-line-feed": lambda b: b[:-1],
    "compact": lambda b: canonical(json.loads(b)).replace(b"\n  ", b"\n"),
    "non-ascii": lambda b: b.replace(b"Demo package", "D\u00e9mo".encode()),
    "truncated": lambda b: b[: len(b) // 2],
    "empty": lambda _b: b"",
}


@pytest.fixture
def valid_index(cli: Cli, coll: Path, package: WorkPackage, repo: Path) -> bytes:
    put(coll, "a", package)
    put(coll, "b", variant(package, "twin"))
    put(coll, "c", variant(package, "twin"))
    (coll / "d").mkdir()
    (coll / "d" / "work-package.json").write_text("{")
    _, out, _ = cli("overview", coll, "--root", f"repo={repo}", "--index")
    doc = check_index(out)
    assert [e["status"] for e in doc["entries"]] == ["valid"] * 3 + ["invalid"]
    assert doc["entries"][0]["readiness"]["review"]["actions"] == ["seek_approval"]
    return out


@pytest.mark.parametrize("fault", list(DOCUMENT_FAULTS))
def test_the_strict_reader_rejects_documents_with_one_fault(
    valid_index: bytes, fault: str
) -> None:
    doc = json.loads(valid_index)
    DOCUMENT_FAULTS[fault](doc)
    with pytest.raises(AssertionError):
        check_index(canonical(doc))


@pytest.mark.parametrize("fault", list(BYTE_FAULTS))
def test_the_strict_reader_rejects_bytes_with_one_fault(
    valid_index: bytes, fault: str
) -> None:
    data = BYTE_FAULTS[fault](valid_index)
    assert data != valid_index
    with pytest.raises((AssertionError, ValueError)):
        check_index(data)


# --- empty, refused, partial ---------------------------------------------------


def test_empty_collection_is_complete_with_zero_candidates(
    cli: Cli, coll: Path
) -> None:
    code, doc = same_result(cli, coll)
    assert code == 0
    assert doc["results_status"] == "complete"
    assert doc["counts"] == dict.fromkeys(COUNT_KEYS, 0)
    assert (doc["diagnostics"], doc["entries"]) == ([], [])


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda tmp: [tmp / "missing"], "overview.collection_invalid"),
        (lambda tmp: [tmp / "work", "--root", "repo=relative"], "roots.invalid"),
        (
            lambda tmp: [tmp / "work", "--root", f"a={tmp}", "--root", f"a={tmp}"],
            "roots.duplicate",
        ),
    ],
)
def test_refusals_are_omitted_with_one_counted_diagnostic(
    cli: Cli,
    tmp_path: Path,
    coll: Path,
    make: Callable[[Path], list[object]],
    code: str,
) -> None:
    assert coll.is_dir()
    exit_status, doc = same_result(cli, *make(tmp_path))
    assert exit_status == 1
    assert doc["results_status"] == "omitted"
    assert doc["counts"] is None
    assert doc["entries"] == []
    assert [d["code"] for d in doc["diagnostics"]] == [code]
    assert doc["diagnostics"][0]["count"] == 1


def test_a_link_makes_the_index_partial(
    cli: Cli, coll: Path, package: WorkPackage, tmp_path: Path
) -> None:
    put(tmp_path / "elsewhere", "p", package)
    put(coll, "a", package)
    (coll / "b").symlink_to(tmp_path / "elsewhere" / "p", target_is_directory=True)
    (coll / "c").mkdir()
    (coll / "c" / "work-package.json").symlink_to(coll / "a" / "work-package.json")
    code, doc = same_result(cli, coll)
    assert code == 1
    assert doc["results_status"] == "partial"
    assert [e["status"] for e in doc["entries"]] == ["valid", "excluded", "excluded"]
    assert all(
        e["diagnostic_codes"] == ["overview.symlink"] for e in doc["entries"][1:]
    )
    # The link to a package with the same id is not followed, so it is no duplicate.
    assert doc["entries"][0]["diagnostic_codes"] == []


# --- duplicates, roots, context, names -----------------------------------------


def test_duplicate_ids_are_counted_and_every_carrier_is_flagged(
    cli: Cli, coll: Path, package: WorkPackage
) -> None:
    for name in ("a", "b", "c"):
        put(coll, name, package)
    for name in ("d", "e"):
        put(coll, name, variant(package, "other"))
    put(coll, "f", variant(package, "single"))
    code, doc = same_result(cli, coll)
    assert code == 1
    assert doc["diagnostics"] == [
        {
            "code": "overview.duplicate_id",
            "severity": "error",
            "location": "collection",
            "count": 2,
        }
    ]
    carriers = [
        e["path"]
        for e in doc["entries"]
        if "overview.duplicate_id" in e["diagnostic_codes"]
    ]
    assert carriers == [f"{n}/work-package.json" for n in "abcde"]


def test_unknown_roots_collapse_to_one_counted_diagnostic(
    cli: Cli, coll: Path, package: WorkPackage, repo: Path
) -> None:
    put(coll, "a", package)
    args = ["--root", f"repo={repo}"]
    for name in ("x", "y", "z"):
        args += ["--root", f"{name}={repo}"]
    code, doc = same_result(cli, coll, *args)
    assert code == 0
    assert doc["diagnostics"] == [
        {
            "code": "roots.unknown",
            "severity": "warning",
            "location": "roots",
            "count": 3,
        }
    ]
    _, full = full_of(cli, coll, *args)
    assert len(full["diagnostics"]) == 3


def test_unmapped_context_is_supply_context_and_not_ready(
    cli: Cli, coll: Path, approved: WorkPackage
) -> None:
    put(coll, "p", approved)
    code, doc = same_result(cli, coll)
    assert code == 0  # blocked readiness never fails the command
    readiness = doc["entries"][0]["readiness"]
    assert readiness == {
        "planning": {"ready": False, "actions": ["supply_context"]},
        "implementation": {"ready": False, "actions": ["supply_context"]},
        "review": {"ready": False, "actions": ["supply_context", "seek_approval"]},
    }


def test_undecodable_names_keep_their_canonical_surrogate_escapes(
    cli: Cli, coll: Path, package: WorkPackage
) -> None:
    raw = b"\xff\xfe-x"
    put(coll, os.fsdecode(raw), package)
    put(coll, "plain", variant(package, "wp2"))
    code, out, _ = cli("overview", coll, "--index")
    assert code == 0
    assert b'"path": "\\udcff\\udcfe-x/work-package.json"' in out
    doc = check_index(out)
    assert os.fsencode(doc["entries"][1]["path"][: -len(MANIFEST)]) == raw
    same_result(cli, coll)


# --- collapsing, codes, leakage -----------------------------------------------


def synthetic(
    diagnostics: tuple[Diagnostic, ...] = (), entries: tuple[Entry, ...] = ()
) -> Overview:
    counts = Counts(
        len(entries),
        0,
        len(entries),
        sum(e.status == "valid" for e in entries),
        sum(e.status == "invalid" for e in entries),
        0,
        0,
    )
    complete = all(e.status == "valid" for e in entries)
    return Overview(True, complete, "complete", counts, diagnostics, entries)


def test_collection_diagnostics_are_distinct_counted_and_sorted() -> None:
    diagnostics = (
        Diagnostic("roots.unknown", "warning", "root 'b' ...", "roots"),
        Diagnostic("overview.duplicate_id", "error", "id x ...", "collection"),
        Diagnostic("roots.unknown", "warning", "root 'a' ...", "roots"),
        Diagnostic("overview.duplicate_id", "error", "id y ...", "collection"),
        Diagnostic("overview.duplicate_id", "error", "id z ...", "collection"),
        Diagnostic("roots.unknown", "error", "an invented error", "roots"),
    )
    document = overview_index.to_index_document(synthetic(diagnostics))
    assert document["diagnostics"] == [
        {
            "code": "overview.duplicate_id",
            "severity": "error",
            "location": "collection",
            "count": 3,
        },
        {
            "code": "roots.unknown",
            "severity": "error",
            "location": "roots",
            "count": 1,
        },
        {
            "code": "roots.unknown",
            "severity": "warning",
            "location": "roots",
            "count": 2,
        },
    ]


def test_entry_diagnostic_codes_are_distinct_in_first_seen_order() -> None:
    entry = Entry(
        "p/work-package.json",
        "invalid",
        None,
        (
            Diagnostic("schema.type", "error", "one", "title"),
            Diagnostic("schema.unknown_field", "error", "two", "x"),
            Diagnostic("schema.type", "error", "three", "objective"),
            Diagnostic("schema.missing", "error", "four", "scope"),
        ),
        None,
    )
    document = overview_index.to_index_document(synthetic(entries=(entry,)))
    assert document["entries"][0]["diagnostic_codes"] == [
        "schema.type",
        "schema.unknown_field",
        "schema.missing",
    ]


def test_index_carries_no_message_host_path_or_context_content(
    cli: Cli, coll: Path, package: WorkPackage, repo: Path, tmp_path: Path
) -> None:
    put(coll, "a", package)
    put(coll, "b", package)
    (coll / "c").mkdir()
    (coll / "c" / "work-package.json").write_text('{"schema": 1}')
    args = ["--root", f"repo={repo}", "--root", f"unused={tmp_path}"]
    _, out, _ = cli("overview", coll, *args, "--index")
    text = out.decode("ascii")
    for forbidden in (
        str(tmp_path),
        str(repo),
        "unused",
        SPEC_TEXT.strip(),
        "build the thing",
        '"message"',
        "manifests:",
        "a/work-package.json, b/work-package.json",
    ):
        assert forbidden not in text, forbidden


# --- bounds and the guard -------------------------------------------------------


@pytest.mark.parametrize(
    ("candidates", "plain", "refusal"),
    [
        (100, 0, None),
        (101, 0, "overview.package_limit"),
        (1, 999, None),
        (1, 1000, "overview.entry_limit"),
    ],
)
def test_bounds_are_those_of_the_full_document(
    cli: Cli, coll: Path, candidates: int, plain: int, refusal: str | None
) -> None:
    for i in range(candidates):
        (coll / f"c{i:03d}").mkdir()
        (coll / f"c{i:03d}" / "work-package.json").write_text("{")
    for i in range(plain):
        (coll / f"f{i:04d}").write_text("")
    code, doc = same_result(cli, coll)
    assert code == 1
    if refusal is None:
        assert doc["counts"]["candidates"] == candidates
        assert doc["counts"]["collection_entries"] == candidates + plain
    else:
        assert doc["results_status"] == "omitted"
        assert [d["code"] for d in doc["diagnostics"]] == [refusal]


def test_a_document_over_the_bound_is_replaced_by_the_whole_refusal(
    cli: Cli, coll: Path, package: WorkPackage, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(3):
        put(coll, f"p{i}", variant(package, f"wp-{i}"))
    _, exact, _ = cli("overview", coll, "--index")
    # The bound is inclusive: a document of exactly the bound is delivered.
    monkeypatch.setattr(overview_render, "MAX_OUTPUT_BYTES", len(exact))
    code, out, _ = cli("overview", coll, "--index")
    assert (code, out) == (0, exact)
    monkeypatch.setattr(overview_render, "MAX_OUTPUT_BYTES", len(exact) - 1)
    code, out, err = cli("overview", coll, "--index")
    assert (code, err) == (1, "")
    doc = check_index(out)
    assert doc == {
        "schema": "omnitient/overview-index",
        "schema_version": 1,
        "discovery_complete": True,
        "assessment_complete": True,
        "results_status": "omitted",
        "counts": None,
        "diagnostics": [
            {
                "code": "overview.output_limit",
                "severity": "error",
                "location": "output",
                "count": 1,
            }
        ],
        "entries": [],
    }


def maximal_entry(i: int) -> Entry:
    """An entry of the largest shape the contract's size calculation assumes."""
    name = os.fsdecode(b"\xff" * 252 + f"{i:03d}".encode())
    actions = tuple(Action(code, ()) for code in ACTION_ORDER)
    stages = tuple(
        StageReport(stage, False, (), (), actions)
        for stage in ("planning", "implementation", "review")
    )
    summary = PackageSummary(
        "/".join(["a" * 63] * 3),
        "\U0001f600" * 200,
        "implementation",
        "f" * 64,
        2,
        "covered-sha256-v2",
        DeliverySummary("current", "A" * 32, 100, 100, 100, 100),
    )
    codes = (
        Diagnostic("delivery.reserve_deficit", "warning", "m", "delivery"),
        Diagnostic("overview.duplicate_id", "error", "m", "package.id"),
    )
    return Entry(f"{name}/work-package.json", "valid", summary, codes, stages)


def test_a_maximal_index_fits_under_the_bound() -> None:
    entries = tuple(maximal_entry(i) for i in range(100))
    ov = Overview(
        True,
        True,
        "complete",
        Counts(1000, 900, 100, 100, 0, 0, 0),
        (Diagnostic("overview.duplicate_id", "error", "m", "collection"),),
        entries,
    )
    rendered = overview_index.render_index(ov)
    assert rendered.overview is ov
    assert len(rendered.data) < 600_000 < MAX_OUTPUT_BYTES
    check_index(rendered.data)


def test_diagnostic_growth_does_not_grow_the_index() -> None:
    def roots(n: int) -> Overview:
        return synthetic(
            tuple(
                Diagnostic("roots.unknown", "warning", f"root 'r{i}' ...", "roots")
                for i in range(n)
            )
        )

    one = overview_index.dumps_index(roots(1))
    many = overview_index.dumps_index(roots(100_000))
    assert len(many) - len(one) == len("100000") - len("1")
    assert len(overview_render.dumps_json(roots(100_000))) > MAX_OUTPUT_BYTES


def test_many_undeclared_roots_refuse_the_full_document_but_not_the_index(
    cli: Cli, coll: Path, package: WorkPackage, repo: Path
) -> None:
    put(coll, "p", package)
    args: list[object] = ["--root", f"repo={repo}"]
    for i in range(6000):
        args += ["--root", f"r{i:04d}={repo}"]
    full_code, full = full_of(cli, coll, *args)
    assert full_code == 1
    assert full["results_status"] == "omitted"
    assert full["diagnostics"][0]["code"] == "overview.output_limit"
    code, doc = index_of(cli, coll, *args)
    assert code == 0
    assert doc["results_status"] == "complete"
    assert doc["diagnostics"] == [
        {
            "code": "roots.unknown",
            "severity": "warning",
            "location": "roots",
            "count": 6000,
        }
    ]


def test_large_packages_refuse_the_full_document_but_not_the_index(
    cli: Cli, coll: Path, package: WorkPackage, repo: Path
) -> None:
    context = tuple(
        ContextRef(f"c{i}", "repo", f"docs/none-{i}-{'x' * 200}.md", sha(str(i)), False)
        for i in range(64)
    )
    for i in range(40):
        put(coll, f"p{i:02d}", variant(package, f"wp-{i}", context=context))
    full_code, full = full_of(cli, coll, "--root", f"repo={repo}")
    assert (full_code, full["results_status"]) == (1, "omitted")
    code, doc = index_of(cli, coll, "--root", f"repo={repo}")
    assert code == 0
    assert doc["counts"]["valid"] == 40
    assert all(
        e["readiness"]["planning"] == {"ready": True, "actions": ["supply_context"]}
        for e in doc["entries"]
    )


# --- one assessment, no extra reads ----------------------------------------------


def test_the_index_assesses_once_and_reads_what_json_reads(
    cli: Cli,
    coll: Path,
    package: WorkPackage,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    put(coll, "a", package)
    put(coll, "b", variant(package, "wp2"))
    put(coll, "c", package)
    (coll / "d").mkdir()
    (coll / "d" / "work-package.json").write_text("{")
    calls: Counter[str] = Counter()

    def counting(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            calls[name] += 1
            return real(*args, **kwargs)

        return wrapper

    for name in ("parse_package", "resolve_context", "probe_child", "take_inventory"):
        monkeypatch.setattr(
            overview_module, name, counting(name, getattr(overview_module, name))
        )
    monkeypatch.setattr(os, "open", counting("os.open", os.open))
    monkeypatch.setattr(os, "scandir", counting("os.scandir", os.scandir))

    def measured(flag: str) -> Counter[str]:
        calls.clear()
        code, _, _ = cli("overview", coll, "--root", f"repo={repo}", flag)
        assert code == 1
        return Counter(calls)

    json_calls = measured("--json")

    def refuse(*_args: object) -> Any:
        raise AssertionError("the index must not build the full document")

    for name in ("to_document", "_entry", "_stage", "_action", "_diagnostic"):
        monkeypatch.setattr(overview_render, name, refuse)
    index_calls = measured("--index")
    assert index_calls == json_calls
    assert index_calls["take_inventory"] == 1
    assert index_calls["parse_package"] == 4  # every regular manifest, once
    assert index_calls["resolve_context"] == 3  # every valid package, once
    assert index_calls["os.open"] > 0


# --- command line --------------------------------------------------------------------


def test_index_and_json_cannot_be_combined(
    coll: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["overview", str(coll), "--json", "--index"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not allowed with argument" in captured.err


def test_text_and_json_outputs_do_not_change_with_the_index(
    cli: Cli, coll: Path, package: WorkPackage, repo: Path
) -> None:
    put(coll, "a", package)
    put(coll, "b", package)
    (coll / "c").mkdir()
    (coll / "c" / "work-package.json").write_text("{")
    ov = overview_module.collection_overview(coll, (f"repo={repo}",), None)
    for flags, render in (
        (["--json"], overview_render.render_json),
        ([], overview_render.render_text),
        (["--index"], overview_index.render_index),
    ):
        code, out, err = cli("overview", coll, "--root", f"repo={repo}", *flags)
        assert (code, err) == (1, "")
        assert out == render(ov).data
    assert overview_render.dumps_json(ov) != overview_index.dumps_index(ov)


# --- delivery ------------------------------------------------------------------------


class ScriptedBuffer:
    def __init__(
        self,
        write_result: Callable[[bytes], Any] = len,
        *,
        write_error: OSError | None = None,
        flush_error: OSError | None = None,
    ) -> None:
        self.write_result = write_result
        self.write_error = write_error
        self.flush_error = flush_error
        self.writes: list[bytes] = []
        self.flushes = 0

    def write(self, data: bytes) -> Any:
        self.writes.append(bytes(data))
        if self.write_error is not None:
            raise self.write_error
        return self.write_result(data)

    def flush(self) -> None:
        self.flushes += 1
        if self.flush_error is not None:
            raise self.flush_error


@contextmanager
def scripted_stdout(buffer: ScriptedBuffer) -> Iterator[None]:
    class Stdout:
        def fileno(self) -> int:
            raise OSError("no descriptor")

    stdout = Stdout()
    stdout.buffer = buffer  # type: ignore[attr-defined]
    real, sys.stdout = sys.stdout, stdout  # type: ignore[assignment]
    try:
        yield
    finally:
        sys.stdout = real


BROKEN = BrokenPipeError(errno.EPIPE, "Broken pipe")


@pytest.mark.parametrize(
    "script",
    [
        pytest.param({}, id="complete"),
        pytest.param({"write_result": lambda d: len(d) - 1}, id="one-byte-short"),
        pytest.param({"write_result": lambda _d: 0}, id="zero"),
        pytest.param({"write_result": lambda _d: None}, id="none"),
        pytest.param({"write_result": lambda d: len(d) + 1}, id="more"),
        pytest.param({"write_error": BROKEN}, id="write-raises"),
        pytest.param({"flush_error": BROKEN}, id="flush-raises"),
    ],
)
def test_index_delivery_failures_are_those_of_json(
    coll: Path,
    package: WorkPackage,
    capsys: pytest.CaptureFixture[str],
    script: dict[str, Any],
) -> None:
    put(coll, "p", package)
    results = {}
    for flag in ("--json", "--index"):
        buffer = ScriptedBuffer(**script)
        with scripted_stdout(buffer):
            code = main(["overview", str(coll), flag])
        results[flag] = (code, len(buffer.writes), buffer.flushes)
        err = capsys.readouterr().err
        assert len(buffer.writes) == 1  # one attempt, never retried or split
        if code == 1:
            assert err == (
                "error[overview.stdout]: standard output failed; "
                "the result may be incomplete\n"
            )
        else:
            assert err == ""
            if flag == "--index":
                check_index(buffer.writes[0])
    assert results["--json"] == results["--index"]
    assert results["--index"][0] == (0 if not script else 1)


def test_index_to_a_closed_pipe_exits_1(
    tmp_path: Path, coll: Path, package: WorkPackage
) -> None:
    for i in range(30):
        put(coll, f"p{i:02d}", variant(package, f"wp-{i}"))
    source = Path(cli_module.__file__).resolve().parent.parent
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path / "home"),
        "PYTHONPATH": str(source),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    script = (
        "import sys; from omnitient import cli; "
        "print(cli.__file__, file=sys.stderr); "
        "raise SystemExit(cli.main(sys.argv[1:]))"
    )
    read_end, write_end = os.pipe()
    os.close(read_end)  # every write now fails with EPIPE
    try:
        done = subprocess.run(
            [sys.executable, "-B", "-c", script, "overview", str(coll), "--index"],
            stdout=write_end,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            timeout=60,
            check=False,
            cwd=tmp_path,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("the index did not finish writing to a closed pipe")
    finally:
        os.close(write_end)
    imported, _, errors = done.stderr.partition("\n")
    assert Path(imported).resolve().is_relative_to(source)
    assert done.returncode == 1
    assert errors == (
        "error[overview.stdout]: standard output failed; the result may be incomplete\n"
    )
