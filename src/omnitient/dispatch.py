# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""The dispatch record of one regular review (docs/review-dispatch-contract.md).

Nothing here launches a reviewer, touches the filesystem, the clock, the
environment, Git or a network. The CLI reads the prepared bundle and the ledger,
:mod:`omnitient.ledger` stores records, and the session that coordinates the
review launches the reviewer through its runtime. This module holds what must
be deterministic and testable offline: the facts that identify a run, the
states a record may go through, the rule that decides whether an action
launches, waits, reports or stops, the check of a returned report against the
prepared candidate, and the wording of what the owner is shown.

Three kinds of statement are kept apart everywhere they appear: access that the
runtime enforces, instructions given to the reviewer, and facts that the
coordinator can observe afterwards. An instruction is never worded as an
enforced permission.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal, cast

from omnitient import review
from omnitient.errors import OmnitientError, refusal
from omnitient.rules import ENGINE_ID, PACKAGE_ID, SHA256, TIMESTAMP
from omnitient.safeio import loads_strict

RECORD_SCHEMA = "omnitient/review-dispatch-record"
RECORD_SCHEMA_VERSION = 1
CONFIRMATION_TAG = "omnitient-dispatch-1"

State = Literal[
    "prepared", "launching", "dispatched", "returned", "failed", "ambiguous"
]
STATES: tuple[State, ...] = (
    "prepared",
    "launching",
    "dispatched",
    "returned",
    "failed",
    "ambiguous",
)

# Where a record may go next. ``ambiguous`` is left only by an owner or
# coordinator who found out what happened to the run; nothing leaves ``returned``
# or ``failed``, and a new run is a new record.
TRANSITIONS: Mapping[State, tuple[State, ...]] = {
    "prepared": ("launching", "failed"),
    "launching": ("dispatched", "failed", "ambiguous"),
    "dispatched": ("returned", "failed", "ambiguous"),
    "ambiguous": ("dispatched", "returned", "failed"),
    "returned": (),
    "failed": (),
}

Step = Literal["launch", "wait", "report", "reconcile"]

MAX_RUNS = 99
MAX_REPORT_BYTES = 262_144
MAX_NOTE_CHARS = 200
MAX_RECORD_BYTES = MAX_REPORT_BYTES * 2 + 16_384
VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
KEY_ID = re.compile(r"^[0-9a-f]{64}$")
_HEX_ID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
NOT_REPORTED = "not reported"


@dataclass(frozen=True)
class Route:
    """One way to start a reviewer, as inspected without launching one.

    ``models`` and ``efforts`` are what the interface accepts. The other fields
    are statements about it, in the three kinds of the module docstring.
    """

    name: str
    models: tuple[str, ...]
    model_form: str
    efforts: tuple[str, ...]
    handle: str
    enforced: tuple[str, ...]
    reported: tuple[str, ...]


# The in-session subagent tool of Claude Code. It takes a model alias, not a
# full model name, and an effort level; a new agent (not a fork) starts from the
# prompt it is given. The tool list of a general-purpose agent has a shell, and a
# shell cannot be narrowed to read-only by the tool list alone, so nothing about
# read-only work is enforced (decision D2 of the package).
SUBAGENT = Route(
    name="subagent",
    models=("sonnet", "opus", "haiku", "fable"),
    model_form="alias only (the runtime maps an alias to its current model)",
    efforts=("low", "medium", "high", "xhigh", "max"),
    handle="an agent ID, returned when the agent is started in the background",
    enforced=(
        (
            "a new agent that is not a fork starts an independent context from the "
            "prompt it is given and does not inherit this conversation"
        ),
        "the model alias and the effort level that the runtime accepts",
    ),
    reported=(
        "the agent ID",
        "the agent's final message",
        "not known to be reported: the model and the effort that ran",
    ),
)
ROUTES: Mapping[str, Route] = {SUBAGENT.name: SUBAGENT}

INSTRUCTIONS_TO_REVIEWER = (
    "work read-only: edit no file, make no commit, push nothing and record no approval",
    "verify the bundle before trusting it, and stop and report if the check fails",
    "form your own verdict, and report each finding with file and line evidence",
)

OBSERVABLE_AFTERWARDS = (
    "the dispatch handle, and the state this record holds",
    (
        "whether the report names the prepared candidate commit and tree (a "
        "textual check, section 5 of the contract)"
    ),
    "what the runtime reports of the model and the effort, or that it reported none",
    (
        "not observed by this action: whether the reviewer edited, committed or "
        "pushed anything"
    ),
)


@dataclass(frozen=True)
class RunKey:
    """What identifies the review a run belongs to."""

    package_revision: str
    base_commit: str
    candidate_commit: str
    candidate_tree: str
    track: str
    request_sha256: str

    def as_dict(self) -> dict[str, str]:
        return {
            "base_commit": self.base_commit,
            "candidate_commit": self.candidate_commit,
            "candidate_tree": self.candidate_tree,
            "package_revision": self.package_revision,
            "request_sha256": self.request_sha256,
            "track": self.track,
        }

    @property
    def key_id(self) -> str:
        return hashlib.sha256(_canonical(self.as_dict())).hexdigest()


@dataclass(frozen=True)
class Requested:
    model: str
    effort: str
    route: str = SUBAGENT.name


@dataclass(frozen=True)
class Selectable:
    """What the interface could select for the request, as recorded."""

    route: str
    models: tuple[str, ...]
    efforts: tuple[str, ...]
    honours: bool


@dataclass(frozen=True)
class Reported:
    """What the runtime reported for the run; ``None`` is never inferred."""

    model: str | None = None
    effort: str | None = None


@dataclass(frozen=True)
class Event:
    state: State
    at: str
    note: str = ""


@dataclass(frozen=True)
class Result:
    outcome: Literal["matched", "mismatched"]
    reasons: tuple[str, ...]
    report_sha256: str
    report: str


@dataclass(frozen=True)
class Record:
    key: RunKey
    run: int
    package_id: str
    basis: str
    basis_commit: str
    requested: Requested
    selectable: Selectable
    state: State
    handle: str | None
    reported: Reported
    history: tuple[Event, ...]
    result: Result | None = None

    @property
    def key_id(self) -> str:
        return self.key.key_id


def _canonical(data: object) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii")


def selectable_for(requested: Requested) -> Selectable:
    route = ROUTES.get(requested.route)
    if route is None:
        return Selectable(requested.route, (), (), False)
    return Selectable(
        route.name,
        route.models,
        route.efforts,
        requested.model in route.models and requested.effort in route.efforts,
    )


def check_requested(model: str, effort: str) -> Requested:
    for what, value in (("model", model), ("effort", effort)):
        if not VALUE.fullmatch(value):
            raise refusal(
                "dispatch.requested_invalid",
                f"the requested {what} must be 1 to 64 letters, digits, dots, "
                "underscores or hyphens and start with a letter or digit",
            )
    return Requested(model, effort)


# --- the prepared bundle ----------------------------------------------------


@dataclass(frozen=True)
class Prepared:
    """The facts of a verified regular bundle that a dispatch needs."""

    key: RunKey
    package_id: str
    basis: str
    basis_commit: str
    basis_tree: str
    repository: str
    known_ids: frozenset[str]


def prepared_from_bundle(
    manifest: Mapping[str, Any], files: Mapping[str, bytes]
) -> Prepared:
    """The identity of a prepared bundle, which the reader rule has verified.

    The manifest and the request file are the ones ``review prepare`` wrote, so
    this refuses anything that is not a regular-track, ready, review-stage
    bundle with full object ids, and anything where the request file and the
    manifest disagree about the candidate: they were verified together, so a
    disagreement means the bundle is not one this module can bind a run to.
    """
    meta = manifest.get("review")
    request = files.get(review.REQUEST_FILE)
    if (
        not isinstance(meta, dict)
        or request is None
        or manifest.get("target_stage") != "review"
        or manifest.get("status") != "ready"
        or meta.get("track") != "regular"
    ):
        raise refusal(
            "dispatch.bundle_not_regular",
            "the directory is not a ready regular-track review bundle that "
            "'review prepare --track regular' wrote",
        )
    revision = manifest.get("content_digest")
    ids = {
        name: meta.get(name)
        for name in (
            "base_commit",
            "candidate_commit",
            "candidate_tree",
            "basis_commit",
            "basis_tree",
        )
    }
    basis = meta.get("basis")
    repository = meta.get("repository")
    sha256 = manifest.get("outputs", {}).get(review.REQUEST_FILE)
    lengths = {len(v) for v in ids.values() if isinstance(v, str)}
    if (
        not isinstance(revision, str)
        or not SHA256.fullmatch(revision)
        or not isinstance(sha256, str)
        or not SHA256.fullmatch(sha256)
        or any(not isinstance(v, str) or not _HEX_ID.fullmatch(v) for v in ids.values())
        or len(lengths) != 1
        or basis not in review.BASES
        or not isinstance(repository, str)
    ):
        raise refusal(
            "dispatch.bundle_facts",
            "the manifest does not hold the package revision, the request digest "
            "and full object ids of one format for the comparison",
        )
    candidate = cast(str, ids["candidate_commit"])
    tree = cast(str, ids["candidate_tree"])
    text = request.decode("utf-8", "replace")
    lines = text.splitlines()
    match = re.search(r"^- Package: `([^`\n]+)`$", text, re.MULTILINE)
    if (
        match is None
        or not PACKAGE_ID.fullmatch(match.group(1))
        or candidate not in text
        or tree not in text
        or not lines
        or lines[-1] != review.end_marker_for(candidate)
    ):
        raise refusal(
            "dispatch.bundle_request",
            "the request file does not name the package, the candidate commit and "
            "its tree, or does not end with the candidate's end marker, as the "
            "manifest says it should",
        )
    key = RunKey(
        revision,
        cast(str, ids["base_commit"]),
        candidate,
        tree,
        "regular",
        sha256,
    )
    known = {cast(str, v) for v in ids.values()} | {revision, sha256}
    return Prepared(
        key,
        match.group(1),
        cast(str, basis),
        cast(str, ids["basis_commit"]),
        cast(str, ids["basis_tree"]),
        repository,
        frozenset(known),
    )


# --- records ------------------------------------------------------------------


def new_record(prepared: Prepared, requested: Requested, run: int, at: str) -> Record:
    if not 1 <= run <= MAX_RUNS:
        raise refusal(
            "dispatch.too_many_runs",
            f"a review keeps at most {MAX_RUNS} runs; that is far more than an "
            "owner should start, so decide why before starting another",
        )
    return Record(
        prepared.key,
        run,
        prepared.package_id,
        prepared.basis,
        prepared.basis_commit,
        requested,
        selectable_for(requested),
        "prepared",
        None,
        Reported(),
        (Event("prepared", at),),
    )


def _check_note(note: str) -> str:
    if len(note) > MAX_NOTE_CHARS or not note.isprintable():
        raise refusal(
            "dispatch.note_invalid",
            f"a note is at most {MAX_NOTE_CHARS} printable characters on one line",
        )
    return note


def _fixed(what: str, current: str | None, new: str | None) -> str | None:
    if new is None:
        return current
    if not ENGINE_ID.fullmatch(new):
        raise refusal(
            "dispatch.value_invalid",
            f"the {what} must be 1 to 128 letters, digits, dots, colons, "
            "underscores or hyphens and start with a letter or digit",
        )
    if current is not None and current != new:
        raise refusal(
            "dispatch.value_conflict",
            f"the {what} is already recorded as {current}; a recorded value is "
            "never replaced, so start a new run if this is another one",
        )
    return new


def advance(
    record: Record,
    state: State,
    *,
    at: str,
    handle: str | None = None,
    reported_model: str | None = None,
    reported_effort: str | None = None,
    note: str = "",
) -> Record:
    """The record after one allowed transition; the earlier values are kept."""
    if state not in TRANSITIONS[record.state]:
        allowed = ", ".join(TRANSITIONS[record.state]) or "none"
        raise refusal(
            "dispatch.transition",
            f"a run in the state {record.state} cannot go to {state}; allowed: "
            f"{allowed}",
        )
    if state == "launching" and not record.selectable.honours:
        raise refusal(
            "dispatch.selection_unsupported",
            "the runtime interface cannot select the requested model and effort, "
            "so no run is consumed; the owner decides what to request instead",
        )
    kept = _fixed("dispatch handle", record.handle, handle)
    model = _fixed("reported model", record.reported.model, reported_model)
    effort = _fixed("reported effort", record.reported.effort, reported_effort)
    return replace(
        record,
        state=state,
        handle=kept,
        reported=Reported(model, effort),
        history=(*record.history, Event(state, at, _check_note(note))),
    )


def returned(
    record: Record,
    result: Result,
    *,
    at: str,
    reported_model: str | None = None,
    reported_effort: str | None = None,
) -> Record:
    """The record after a report came back, with the result of the check.

    What the runtime reported of the model and the effort is recorded only if it
    reported it; nothing is taken from the request.
    """
    if record.state not in ("dispatched", "ambiguous"):
        raise refusal(
            "dispatch.transition",
            f"a report belongs to a run that was dispatched, not to one in the "
            f"state {record.state}; if it was launched, record that first",
        )
    done = advance(
        record,
        "returned",
        at=at,
        note=result.outcome,
        reported_model=reported_model,
        reported_effort=reported_effort,
    )
    return replace(done, result=result)


def next_step(record: Record | None) -> Step:
    """What a repeated or resumed action does: it never launches a second run."""
    if record is None or record.state == "prepared":
        return "launch"
    if record.state in ("returned", "failed"):
        return "report"
    if record.state == "dispatched" and record.handle is not None:
        return "wait"
    return "reconcile"


STEP_TEXT: Mapping[Step, str] = {
    "launch": "no reviewer was started for this run: it may be launched once the "
    "owner confirms",
    "wait": "a reviewer was started and has a handle: wait for it with that "
    "handle, and start none",
    "report": "this run has ended: report it, and start none unless the owner "
    "explicitly chooses a new run",
    "reconcile": "a launch may have happened without a handle: find the run if "
    "possible and record what it was, and start none; only the owner's explicit "
    "choice starts a new run",
}


# --- the returned report ------------------------------------------------------

_TOKEN = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{12,64}(?![0-9A-Za-z])")
_ABOUT = re.compile(r"\b(?:candidate|tree)\b", re.IGNORECASE)


def check_report(report: str, prepared: Prepared) -> Result:
    """Whether a report names the prepared candidate commit and its tree.

    A textual check and no more. A token is a run of 12 to 64 lowercase
    hexadecimal digits that is not part of a longer word; it names an id when it
    is that id or a prefix of it. The report matches when it names the candidate
    and the tree, and no token on a line that mentions the word candidate or tree
    is a different id: ids that belong to the comparison (the base, the basis,
    the package revision and the request's digest) are not different. It cannot
    show that the review concerns the change; it shows that the reviewer
    named what was prepared.
    """
    key = prepared.key
    tokens = _TOKEN.findall(report)
    reasons: list[str] = []
    if not any(key.candidate_commit.startswith(t) for t in tokens):
        reasons.append("the report does not name the prepared candidate commit")
    if not any(key.candidate_tree.startswith(t) for t in tokens):
        reasons.append("the report does not name the prepared candidate tree")
    other: list[str] = []
    for line in report.splitlines():
        if not _ABOUT.search(line):
            continue
        for token in _TOKEN.findall(line):
            if not any(known.startswith(token) for known in prepared.known_ids):
                other.append(token[:12])
    for short in dict.fromkeys(other):
        reasons.append(
            f"a line about the candidate or tree names {short}, which is not an "
            "id of the prepared comparison"
        )
    return Result(
        "matched" if not reasons else "mismatched",
        tuple(reasons),
        hashlib.sha256(report.encode("utf-8")).hexdigest(),
        report,
    )


# --- serialisation --------------------------------------------------------------


def record_dict(record: Record) -> dict[str, Any]:
    return {
        "schema": RECORD_SCHEMA,
        "schema_version": RECORD_SCHEMA_VERSION,
        "key_id": record.key_id,
        "key": record.key.as_dict(),
        "run": record.run,
        "package": record.package_id,
        "comparison": {"basis": record.basis, "basis_commit": record.basis_commit},
        "requested": {
            "route": record.requested.route,
            "model": record.requested.model,
            "effort": record.requested.effort,
        },
        "selectable": {
            "route": record.selectable.route,
            "models": list(record.selectable.models),
            "efforts": list(record.selectable.efforts),
            "honours": record.selectable.honours,
        },
        "reported": {
            "model": record.reported.model,
            "effort": record.reported.effort,
        },
        "state": record.state,
        "handle": record.handle,
        "history": [
            {"state": e.state, "at": e.at, "note": e.note} for e in record.history
        ],
        "result": (
            None
            if record.result is None
            else {
                "outcome": record.result.outcome,
                "reasons": list(record.result.reasons),
                "report_sha256": record.result.report_sha256,
                "report": record.result.report,
            }
        ),
    }


def dumps_record(record: Record) -> bytes:
    data = (json.dumps(record_dict(record), indent=2, sort_keys=True) + "\n").encode()
    if len(data) > MAX_RECORD_BYTES:
        raise refusal("dispatch.record_too_large", "the record would be too large")
    return data


def _bad(why: str) -> OmnitientError:
    return refusal("dispatch.record_invalid", f"a dispatch record is invalid: {why}")


def _text(data: Mapping[str, Any], name: str, pattern: re.Pattern[str]) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise _bad(f"{name} is missing or malformed")
    return value


def _strings(value: object, what: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _bad(f"{what} must be a list of strings")
    return tuple(value)


def parse_record(raw: bytes) -> Record:
    """A record, strictly: an unknown field, a bad value or a forged key is refused."""
    try:
        if len(raw) > MAX_RECORD_BYTES:
            raise ValueError("too large")
        data = loads_strict(raw.decode("utf-8"))
    except ValueError as exc:
        raise _bad(str(exc)) from exc
    expected = {
        "schema", "schema_version", "key_id", "key", "run", "package", "comparison",
        "requested", "selectable", "reported", "state", "handle", "history", "result",
    }  # fmt: skip
    if (
        not isinstance(data, dict)
        or set(data) != expected
        or data["schema"] != RECORD_SCHEMA
        or type(data["schema_version"]) is not int
        or data["schema_version"] != RECORD_SCHEMA_VERSION
    ):
        raise _bad("not a record of the supported schema and version")
    raw_key = data["key"]
    if not isinstance(raw_key, dict) or set(raw_key) != set(
        RunKey("", "", "", "", "", "").as_dict()
    ):
        raise _bad("the key has the wrong fields")
    key = RunKey(
        _text(raw_key, "package_revision", SHA256),
        _text(raw_key, "base_commit", _HEX_ID),
        _text(raw_key, "candidate_commit", _HEX_ID),
        _text(raw_key, "candidate_tree", _HEX_ID),
        _text(raw_key, "track", re.compile(r"^regular$")),
        _text(raw_key, "request_sha256", SHA256),
    )
    if data["key_id"] != key.key_id:
        raise _bad("key_id is not the digest of the key")
    run = data["run"]
    if type(run) is not int or not 1 <= run <= MAX_RUNS:
        raise _bad("run is out of range")
    comparison, req, sel, rep = (
        data["comparison"],
        data["requested"],
        data["selectable"],
        data["reported"],
    )
    if not all(isinstance(x, dict) for x in (comparison, req, sel, rep)):
        raise _bad("a section is not an object")
    if (
        set(comparison) != {"basis", "basis_commit"}
        or set(req) != {"route", "model", "effort"}
        or set(sel) != {"route", "models", "efforts", "honours"}
        or set(rep) != {"model", "effort"}
        or comparison["basis"] not in review.BASES
        or type(sel["honours"]) is not bool
    ):
        raise _bad("a section has the wrong fields")
    reported = Reported(
        *(
            None if rep[n] is None else _text(rep, n, ENGINE_ID)
            for n in ("model", "effort")
        )
    )
    state = data["state"]
    if state not in STATES:
        raise _bad("state is unknown")
    handle = data["handle"]
    if handle is not None and (
        not isinstance(handle, str) or not ENGINE_ID.fullmatch(handle)
    ):
        raise _bad("handle is malformed")
    history = data["history"]
    if not isinstance(history, list) or not history or len(history) > 32:
        raise _bad("history must hold 1 to 32 events")
    events: list[Event] = []
    for item in history:
        if not isinstance(item, dict) or set(item) != {"state", "at", "note"}:
            raise _bad("an event has the wrong fields")
        if item["state"] not in STATES or not isinstance(item["note"], str):
            raise _bad("an event is malformed")
        events.append(
            Event(
                item["state"],
                _text(item, "at", TIMESTAMP),
                _check_note(item["note"]),
            )
        )
    if events[0].state != "prepared" or events[-1].state != state:
        raise _bad("history does not start at prepared and end at state")
    for before, after in pairwise(events):
        if after.state not in TRANSITIONS[before.state]:
            raise _bad("history holds a transition that is not allowed")
    result = None
    raw_result = data["result"]
    if raw_result is not None:
        if (
            not isinstance(raw_result, dict)
            or set(raw_result) != {"outcome", "reasons", "report_sha256", "report"}
            or raw_result["outcome"] not in ("matched", "mismatched")
            or not isinstance(raw_result["report"], str)
            or state != "returned"
        ):
            raise _bad("result is malformed or not on a returned run")
        report = raw_result["report"]
        if (
            _text(raw_result, "report_sha256", SHA256)
            != hashlib.sha256(report.encode("utf-8")).hexdigest()
        ):
            raise _bad("the report does not match its digest")
        result = Result(
            raw_result["outcome"],
            _strings(raw_result["reasons"], "reasons"),
            raw_result["report_sha256"],
            report,
        )
    elif state == "returned":
        raise _bad("a returned run has no result")
    return Record(
        key,
        run,
        _text(data, "package", PACKAGE_ID),
        cast(str, comparison["basis"]),
        _text(comparison, "basis_commit", _HEX_ID),
        Requested(
            _text(req, "model", VALUE),
            _text(req, "effort", VALUE),
            _text(req, "route", VALUE),
        ),
        Selectable(
            _text(sel, "route", VALUE),
            _strings(sel["models"], "models"),
            _strings(sel["efforts"], "efforts"),
            sel["honours"],
        ),
        cast(State, state),
        handle,
        reported,
        tuple(events),
        result,
    )


# --- what the owner is shown ----------------------------------------------------


def token(
    prepared: Prepared,
    requested: Requested,
    instruction: str,
    runs: Sequence[Record],
) -> str:
    """Binds a confirmation to the facts shown, including the recorded runs."""
    facts = {
        "key": prepared.key.as_dict(),
        "requested": [requested.route, requested.model, requested.effort],
        "instruction": hashlib.sha256(instruction.encode("utf-8")).hexdigest(),
        "runs": [[r.run, r.state, r.handle] for r in runs],
    }
    return f"{CONFIRMATION_TAG}.{hashlib.sha256(_canonical(facts)).hexdigest()}"


def run_lines(record: Record) -> list[str]:
    """One recorded run, for reading, with the three kinds of fact apart."""
    reported = record.reported
    models = ", ".join(record.selectable.models) or "none"
    efforts = ", ".join(record.selectable.efforts) or "none"
    lines = [
        f"run {record.run:02d}: state {record.state}, handle {record.handle or 'none'}",
        (
            f"  requested: route {record.requested.route}, "
            f"model {record.requested.model}, effort {record.requested.effort}"
        ),
        (
            f"  runtime can select: models {models}; efforts {efforts}; honours "
            f"the request: {'yes' if record.selectable.honours else 'NO'}"
        ),
        (
            f"  runtime reported: model {reported.model or NOT_REPORTED}, "
            f"effort {reported.effort or NOT_REPORTED}"
        ),
    ]
    lines += [
        f"  {e.at} {e.state}{': ' + e.note if e.note else ''}" for e in record.history
    ]
    if record.result is not None:
        r = record.result
        lines.append(
            "  report check: "
            + (
                "the report names the prepared candidate and tree"
                if r.outcome == "matched"
                else "MISMATCHED, so this is not presented as a verdict on the "
                "prepared candidate"
            )
        )
        lines += [f"    {reason}" for reason in r.reasons]
        lines.append(f"  report sha-256: {r.report_sha256}")
    lines.append(f"  next: {STEP_TEXT[next_step(record)]}")
    return lines


def preview_lines(
    prepared: Prepared,
    requested: Requested,
    request_file: Path,
    runs: Sequence[Record],
) -> list[str]:
    """What the owner confirms before anything is launched, one fact per line."""
    k = prepared.key
    route = ROUTES.get(requested.route)
    sel = selectable_for(requested)
    lines = [
        "omnitient review dispatch: preview",
        f"package: {prepared.package_id}",
        f"package revision (content digest, not a Git identity): {k.package_revision}",
        f"track: {k.track}",
        f"base commit: {k.base_commit}",
        f"candidate commit: {k.candidate_commit}",
        f"candidate tree: {k.candidate_tree}",
        (
            f"comparison basis: {prepared.basis}: commit {prepared.basis_commit}, "
            f"tree {prepared.basis_tree}"
        ),
        f"review request file: {request_file}",
        f"review request sha-256: {k.request_sha256}",
        f"dispatch key: {k.key_id}",
        (
            f"requested reviewer: model {requested.model}, "
            f"effort {requested.effort}, route {requested.route}"
        ),
    ]
    if route is None:
        lines.append(f"runtime can select: route {requested.route} is not supported")
    else:
        lines += [
            (
                f"runtime can select: models {', '.join(route.models)} "
                f"({route.model_form}); efforts {', '.join(route.efforts)}"
            ),
            f"runtime hands back: {route.handle}",
        ]
    lines.append(f"the runtime honours the request: {'yes' if sel.honours else 'NO'}")
    lines.append("what is enforced by the runtime:")
    lines += [f"    {text}" for text in (route.enforced if route else ())]
    lines.append(
        "    no restriction to read-only work: a shell cannot be narrowed to "
        "read-only by a tool list alone"
    )
    lines.append("what the reviewer is instructed, and nothing enforces:")
    lines += [f"    {text}" for text in INSTRUCTIONS_TO_REVIEWER]
    lines.append("what the coordinator can observe afterwards:")
    lines += [f"    {text}" for text in OBSERVABLE_AFTERWARDS]
    lines.append("what the runtime reports of the run:")
    lines += [f"    {text}" for text in (route.reported if route else ())]
    lines.append(
        f"recorded runs for this key: {len(runs)}"
        + (" (a repeated action never starts another)" if runs else "")
    )
    for record in runs:
        lines += [f"  {line}" for line in run_lines(record)]
    return lines
