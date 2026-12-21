# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""The bounded index form of an :class:`~omnitient.overview.Overview`; no I/O.

``omnitient overview --index`` writes this document instead of the full JSON
overview (docs/o2-overview-contract.md, section 12).
It is a projection of the one overview the assessment already built: it reads
nothing, assesses nothing again and does not build the full JSON entries first.
It keeps the completeness flags, the result status, the counts, each entry's
identity, its O3 delivery summary, its diagnostic codes and, per handoff stage,
``ready`` and the advisory action categories.
It drops every message, the blocker and warning lists and the digest scheme.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from typing import Any

from omnitient.errors import Diagnostic
from omnitient.overview import HANDOFF_READY, Entry, Overview, StageReport

# The counts object and the output bound are shared with the full JSON overview,
# so the index cannot drift from it on either.
from omnitient.overview_render import Rendered, _bounded, _counts

INDEX_SCHEMA = "omnitient/overview-index"
INDEX_SCHEMA_VERSION = 1


def _diagnostics(diagnostics: Iterable[Diagnostic]) -> list[dict[str, Any]]:
    """Distinct ``(code, severity, location)`` with how often each occurs, sorted.

    Messages are not carried: a duplicate-id message lists paths and a
    ``roots.unknown`` message names a mapped root, and neither is bounded by the
    collection.
    """
    tally = Counter((d.code, d.severity, d.location or None) for d in diagnostics)
    ordered = sorted(tally.items(), key=lambda item: (*item[0][:2], item[0][2] or ""))
    return [
        {"code": code, "severity": severity, "location": location, "count": count}
        for (code, severity, location), count in ordered
    ]


def _stage(report: StageReport) -> dict[str, Any]:
    # handoff_ready is dropped because it says no more than ``ready``.
    return {
        "ready": report.ready,
        "actions": [a.code for a in report.actions if a.code != HANDOFF_READY],
    }


def _entry(entry: Entry) -> dict[str, Any]:
    package = entry.package
    return {
        "path": entry.path,
        "status": entry.status,
        "package": (
            None
            if package is None
            else {
                "id": package.id,
                "title": package.title,
                "declared_stage": package.declared_stage,
                "content_digest": package.content_digest,
                "manifest_schema_version": package.manifest_schema_version,
                "delivery": package.delivery.to_dict(),
            }
        ),
        "diagnostic_codes": list(dict.fromkeys(d.code for d in entry.diagnostics)),
        "readiness": (
            None
            if entry.readiness is None
            else {report.stage: _stage(report) for report in entry.readiness}
        ),
    }


def to_index_document(ov: Overview) -> dict[str, Any]:
    """The index document, with the contract's fixed key order."""
    return {
        "schema": INDEX_SCHEMA,
        "schema_version": INDEX_SCHEMA_VERSION,
        "discovery_complete": ov.discovery_complete,
        "assessment_complete": ov.assessment_complete,
        "results_status": ov.results_status,
        "counts": _counts(ov.counts),
        "diagnostics": _diagnostics(ov.diagnostics),
        "entries": [_entry(e) for e in ov.entries],
    }


def dumps_index(ov: Overview) -> bytes:
    """Canonical index bytes for ``ov``: ASCII only, two-space indent, one final LF."""
    text = json.dumps(
        to_index_document(ov), ensure_ascii=True, allow_nan=False, indent=2
    )
    return (text + "\n").encode("ascii")


def render_index(ov: Overview) -> Rendered:
    """The index, or the whole-document ``output_limit`` refusal if it does not fit.

    The refusal replaces the document; it is never a subset of the entries.
    """
    return _bounded(ov, dumps_index)


__all__ = [
    "INDEX_SCHEMA",
    "INDEX_SCHEMA_VERSION",
    "dumps_index",
    "render_index",
    "to_index_document",
]
