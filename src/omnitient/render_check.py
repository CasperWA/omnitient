# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""The verdict of ``render --check`` as one typed assessment.

``docs/o1-contract.md`` section 8.4 ("Checking a delivered ordinary bundle")
defines the three questions and the exit statuses; this module holds the
answer.

It is pure: it reads no file, writes no stream and starts no process. The
command gathers the facts, builds one :class:`CheckAssessment`, and the three
views of it come from here, so they cannot disagree: the text lines, the JSON
document (``--json``) and the exit status.

The JSON document never carries a host path, the content of a document, a
credential or the text of a diagnostic. It names facts by stable codes,
digests, document names derived from the stage and counts, and it says what it
leaves out. Where the runtime that produced it came from, and whether its
source is the intended one, is left to the caller. ``docs/development.md``
("The JSON verdict") lists the fields.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from omnitient import __version__
from omnitient.errors import Diagnostic
from omnitient.overview_render import shorten
from omnitient.readiness import Readiness
from omnitient.rules import SHA256

SCHEMA: Final = "omnitient/render-check"
SCHEMA_VERSION: Final = 1
TOOL_NAME: Final = "omnitient"

EXIT_MATCH: Final = 0
EXIT_REFUSED: Final = 1
EXIT_DIFFERS: Final = 3

#: Lines of diagnostics shown in the text, and entries of each list in the JSON.
MAX_LISTED_DIAGNOSTICS: Final = 20
#: Source characters of one diagnostic line in the text.
MESSAGE_WIDTH: Final = 300
#: Source characters of one code or location in the JSON.
FIELD_WIDTH: Final = 80
#: The most bytes the JSON document can have. The bound is by construction (a
#: fixed number of entries of bounded fields); the tests build the worst case.
MAX_JSON_BYTES: Final = 262_144

Outcome = Literal[
    "match", "differs", "bundle_incomplete", "bundle_unsupported", "unassessable"
]

#: What every document leaves out, by name. Sorted.
OMISSIONS: Final = (
    "authority",
    "diagnostic_messages",
    "document_content",
    "host_paths",
    "recorded_metadata_beyond_digests",
    "runtime_origin",
    "source_verification",
    "unlisted_files",
)


@dataclass(frozen=True)
class CheckAssessment:
    """Everything the verdict of one check consists of.

    ``outcome`` says which question stopped the check, if any. ``listed`` holds
    the documents of a verified bundle, in the order Markdown, JSON; ``changed``
    the ones that differ. ``problems`` are the reader's own words for a bundle
    that is refused, and are shown in the text only. ``underlying`` are the
    diagnostics of inputs that could not be assessed. The recorded values are
    the manifest's, provenance only, and are ``None`` unless exactly a SHA-256.
    """

    stage: str
    manifest_name: str
    outcome: Outcome
    problems: tuple[str, ...] = ()
    unreadable_count: int = 0
    listed: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    underlying: tuple[Diagnostic, ...] = ()
    recorded_revision: str | None = None
    recorded_file_sha256: str | None = None
    current_revision: str | None = None
    current_file_sha256: str | None = None
    readiness: Readiness | None = None


def refused_bundle(
    stage: str,
    manifest_name: str,
    problems: Sequence[str],
    *,
    unsupported: bool,
    unreadable_count: int = 0,
) -> CheckAssessment:
    """The bundle does not verify, or is not an ordinary bundle of this stage."""
    return CheckAssessment(
        stage,
        manifest_name,
        "bundle_unsupported" if unsupported else "bundle_incomplete",
        problems=tuple(problems),
        unreadable_count=unreadable_count,
    )


def unassessable(
    stage: str,
    manifest_name: str,
    listed: Sequence[str],
    underlying: Sequence[Diagnostic],
    *,
    recorded_revision: str | None,
    recorded_file_sha256: str | None,
) -> CheckAssessment:
    """The bundle verifies and the current inputs cannot be assessed."""
    return CheckAssessment(
        stage,
        manifest_name,
        "unassessable",
        listed=tuple(listed),
        underlying=tuple(underlying),
        recorded_revision=recorded_revision,
        recorded_file_sha256=recorded_file_sha256,
    )


def compared(
    stage: str,
    manifest_name: str,
    listed: Sequence[str],
    changed: Sequence[str],
    *,
    recorded_revision: str | None,
    recorded_file_sha256: str | None,
    current_revision: str,
    current_file_sha256: str,
    readiness: Readiness,
) -> CheckAssessment:
    """The bundle verifies and each listed document was compared."""
    return CheckAssessment(
        stage,
        manifest_name,
        "differs" if changed else "match",
        listed=tuple(listed),
        changed=tuple(changed),
        recorded_revision=recorded_revision,
        recorded_file_sha256=recorded_file_sha256,
        current_revision=current_revision,
        current_file_sha256=current_file_sha256,
        readiness=readiness,
    )


def exit_code(assessment: CheckAssessment) -> int:
    """``0`` the documents match, ``3`` they differ, ``1`` nothing could be compared."""
    if assessment.outcome == "match":
        return EXIT_MATCH
    if assessment.outcome == "differs":
        return EXIT_DIFFERS
    return EXIT_REFUSED


# --- text ------------------------------------------------------------------


@dataclass(frozen=True)
class TextReport:
    """The lines for each stream. Nothing here is written by this module."""

    stdout: tuple[str, ...] = ()
    stderr: tuple[str, ...] = ()


def _error_line(code: str, message: str) -> str:
    """One ``error[...]`` line whose text is bounded and has no terminal control."""
    return Diagnostic(code, "error", shorten(message, MESSAGE_WIDTH)).format()


def _recorded_line(label: str, recorded: str | None, current: str) -> str:
    if recorded is None:
        return f"{label}: recorded not available; current {current}"
    relation = "same" if recorded == current else "different"
    return f"{label}: recorded {recorded}; current {current} ({relation})"


def text_report(assessment: CheckAssessment) -> TextReport:
    """The text of the verdict: the lines for standard output and standard error."""
    a = assessment
    if a.outcome in ("bundle_incomplete", "bundle_unsupported"):
        unsupported = a.outcome == "bundle_unsupported"
        code = "check.bundle_unsupported" if unsupported else "check.bundle_incomplete"
        summary = (
            "not an ordinary render bundle of this stage"
            if unsupported
            else "does not verify under its own manifest"
        )
        return TextReport(
            stderr=(
                *(_error_line(code, problem) for problem in a.problems),
                f"bundle integrity: {summary}; nothing was compared",
            )
        )
    if a.outcome == "unassessable":
        return TextReport(
            stderr=(
                *(shorten(diag.format(), MESSAGE_WIDTH) for diag in a.underlying),
                _error_line(
                    "check.unassessable",
                    "the current inputs cannot be assessed, so nothing was compared",
                ),
                (
                    f"bundle integrity: verified ({a.manifest_name}); "
                    "document currency: cannot be assessed"
                ),
            )
        )
    report = a.readiness
    if report is None or a.current_revision is None or a.current_file_sha256 is None:
        raise ValueError(
            "a compared assessment needs the current readiness and digests"
        )
    lines = [
        f"omnitient render --check: stage {a.stage}",
        (
            f"bundle integrity: verified ({a.manifest_name}; "
            f"{', '.join(a.listed)}; unlisted files are not read)"
        ),
    ]
    if a.changed:
        lines.append(
            f"document currency: differs from the current inputs ({', '.join(a.changed)})"
        )
        unchanged = [name for name in a.listed if name not in a.changed]
        if unchanged:
            lines.append(f"  equal to the current rendering: {', '.join(unchanged)}")
    else:
        lines.append(
            f"document currency: matches the current inputs ({', '.join(a.listed)})"
        )
    lines.append(
        _recorded_line("package revision", a.recorded_revision, a.current_revision)
    )
    lines.append(
        _recorded_line(
            "package file sha256", a.recorded_file_sha256, a.current_file_sha256
        )
    )
    lines.append(
        "  recorded values are provenance read from the manifest: not verified "
        "and never used to decide currency"
    )
    state = "READY" if report.ready else f"BLOCKED ({len(report.blockers)} blocker(s))"
    lines.append(f"current readiness for {a.stage}: {state}")
    diagnostics = [*report.blockers, *report.warnings]
    lines.extend(
        f"  {shorten(diag.format(), MESSAGE_WIDTH)}"
        for diag in diagnostics[:MAX_LISTED_DIAGNOSTICS]
    )
    if len(diagnostics) > MAX_LISTED_DIAGNOSTICS:
        lines.append(f"  ... and {len(diagnostics) - MAX_LISTED_DIAGNOSTICS} more")
    lines.append(
        "this compares bytes at the moment they were read; it is no approval, "
        "acceptance or authority to proceed, and the manifest does not show "
        "who wrote the bundle"
    )
    return TextReport(stdout=tuple(lines))


# --- JSON ------------------------------------------------------------------


def _hex_or_none(value: str | None) -> str | None:
    """A digest only when it is exactly a SHA-256 in lowercase hexadecimal."""
    return value if isinstance(value, str) and SHA256.fullmatch(value) else None


def _relation(recorded: str | None, current: str | None) -> str:
    if recorded is None or current is None:
        return "unavailable"
    return "same" if recorded == current else "different"


def _diagnostics(items: Sequence[Diagnostic], *, location: bool) -> dict[str, Any]:
    """Code, severity and location of up to the listed bound; never the message."""
    listed: list[dict[str, str]] = []
    for item in items[:MAX_LISTED_DIAGNOSTICS]:
        entry = {
            "code": shorten(item.code, FIELD_WIDTH),
            "severity": shorten(item.severity, FIELD_WIDTH),
        }
        if location and item.location:
            entry["location"] = shorten(item.location, FIELD_WIDTH)
        listed.append(entry)
    return {
        "count": len(items),
        "listed": listed,
        "truncated": len(items) > MAX_LISTED_DIAGNOSTICS,
    }


def _format_of(name: str) -> str:
    return "md" if name.endswith(".md") else "json"


def json_document(assessment: CheckAssessment) -> dict[str, Any]:
    """The verdict as a JSON-compatible mapping; see :func:`render_json`."""
    a = assessment
    refused = a.outcome in ("bundle_incomplete", "bundle_unsupported")
    verified = not refused
    if a.outcome == "bundle_unsupported":
        integrity_reasons = ["check.bundle_unsupported"]
    elif a.outcome == "bundle_incomplete":
        integrity_reasons = ["check.bundle_incomplete"]
    else:
        integrity_reasons = []
    integrity: dict[str, Any] = {
        "state": (
            "unsupported"
            if a.outcome == "bundle_unsupported"
            else "not_verified" if a.outcome == "bundle_incomplete" else "verified"
        ),
        "manifest": a.manifest_name,
        "reasons": integrity_reasons,
    }
    if refused:
        integrity["problem_count"] = len(a.problems)
        integrity["unreadable_count"] = a.unreadable_count

    if a.outcome == "match":
        currency_state, currency_reasons = "matches", ["check.documents_match"]
    elif a.outcome == "differs":
        currency_state, currency_reasons = "differs", ["check.documents_differ"]
    elif a.outcome == "unassessable":
        currency_state, currency_reasons = "unavailable", ["check.unassessable"]
    else:
        currency_state, currency_reasons = "unavailable", ["check.not_compared"]
    currency: dict[str, Any] = {
        "state": currency_state,
        "reasons": currency_reasons,
        "differing": list(a.changed),
    }
    if a.outcome == "unassessable":
        currency["underlying"] = _diagnostics(a.underlying, location=False)

    documents = [
        {
            "name": name,
            "format": _format_of(name),
            "state": (
                "unavailable"
                if a.outcome == "unassessable"
                else "differs" if name in a.changed else "matches"
            ),
        }
        for name in a.listed
    ]

    report = a.readiness
    readiness: dict[str, Any]
    if report is None:
        readiness = {
            "state": "unavailable",
            "stage": a.stage,
            "reasons": [
                (
                    "check.unassessable"
                    if a.outcome == "unassessable"
                    else "check.not_compared"
                )
            ],
        }
    else:
        readiness = {
            "state": "ready" if report.ready else "blocked",
            "stage": a.stage,
            "reasons": [],
            "blockers": _diagnostics(report.blockers, location=True),
            "warnings": _diagnostics(report.warnings, location=True),
        }

    current_revision = _hex_or_none(a.current_revision)
    current_file = _hex_or_none(a.current_file_sha256)
    recorded_revision = _hex_or_none(a.recorded_revision)
    recorded_file = _hex_or_none(a.recorded_file_sha256)
    unavailable: list[str] = []
    if refused:
        unavailable = ["currency", "documents", "package", "readiness", "recorded"]
    elif a.outcome == "unassessable":
        unavailable = ["currency", "package", "readiness"]

    document: dict[str, Any] = {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "tool": {"name": TOOL_NAME, "version": __version__},
        "stage": a.stage,
        "outcome": a.outcome,
        "exit_status": exit_code(a),
        "integrity": integrity,
        "currency": currency,
        "documents": documents,
        "readiness": readiness,
        "package": {
            "state": "assessed" if current_revision and current_file else "unavailable",
            "revision": current_revision,
            "file_sha256": current_file,
        },
        "recorded": {
            "informational": True,
            "state": "read" if verified else "unavailable",
            "revision": recorded_revision if verified else None,
            "revision_relation": (
                _relation(recorded_revision, current_revision)
                if verified
                else "unavailable"
            ),
            "package_file_sha256": recorded_file if verified else None,
            "package_file_relation": (
                _relation(recorded_file, current_file) if verified else "unavailable"
            ),
        },
        "unavailable": unavailable,
        "omissions": list(OMISSIONS),
        "limits": {"diagnostics_listed_per_list": MAX_LISTED_DIAGNOSTICS},
    }
    return document


def render_json(assessment: CheckAssessment) -> bytes:
    """The one JSON document of a verdict: ASCII, fixed key order, one final newline.

    The same assessment always gives the same bytes. The document is at most
    ``MAX_JSON_BYTES`` long, whatever the inputs held, because every list is
    cut at ``MAX_LISTED_DIAGNOSTICS`` and every text at ``FIELD_WIDTH``.
    """
    text = json.dumps(
        json_document(assessment), indent=2, ensure_ascii=True, allow_nan=False
    )
    return (text + "\n").encode("ascii")
