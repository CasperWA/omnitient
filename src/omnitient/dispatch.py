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

For the first live pilot (decision D2) read-only work is only instructed, so the
coordinator records a :class:`Snapshot` of the checkout immediately before the
launch and compares a second one with it when the run ends. This module holds the
data, the comparison and the wording; :mod:`omnitient.gitref` takes the snapshots.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal, cast

from omnitient import review
from omnitient.errors import OmnitientError, refusal
from omnitient.overview_render import escape_text
from omnitient.rules import ENGINE_ID, PACKAGE_ID, SHA256, TIMESTAMP
from omnitient.safeio import loads_strict

RECORD_SCHEMA = "omnitient/review-dispatch-record"
RECORD_SCHEMA_VERSION = 4
# Version 2 added the baseline and the observation; version 3 adds the tree of
# the comparison basis and the bundle directory, so that a run can be recovered
# and its report checked without preparing again, and the check of the request at
# the return; version 4 adds ``bundle_at_launch``, which says that the bundle
# directory was captured with the transition to launching (the directory the
# reviewer was pointed to) and not only when the run was prepared. A version 3
# record holds the directory of the preparation whether or not it was launched,
# and nothing in it shows which, so its launch bundle is reported as unverified.
# Older records are read and shown, and a later observation never fills in what
# the checkout looked like before launch. Writers that predate a version refuse
# its records (the reader is strict about fields), which is a fence for the runs
# the newer writer created or launched, and no more (docs/review-dispatch-contract.md
# section 12.3).
BUNDLE_SCHEMA_VERSION = 3
LAUNCH_SCHEMA_VERSION = 4
BASELINE_SCHEMA_VERSION = 2
LEGACY_SCHEMA_VERSION = 1
# Version 5 is a run of the coordinated regular-review protocol (dispatch
# protocol 3, docs/review-coordinate-contract.md): a launch descriptor, the
# process-owned completion evidence and the structured verdict. Only that
# protocol writes it, and the commands of dispatch protocol 2 refuse to write it
# (``dispatch.protocol_fenced``), as every writer before version 5 does through
# its strict reader. Protocol 2 still writes version 4.
COORDINATED_SCHEMA_VERSION = 5
# Version 6 is what the coordinated protocol writes now: a completion records
# whether the adapter captured the output whole (``capture_complete``), and the
# reservation records the coordinator's inspection of the frozen packet that the
# launch was confirmed on (``vetting``). A run whose capture was incomplete, or
# that records no completion, is never settled by its launch lock alone, so a
# writer of version 5, which would settle it so, must not read these runs: its
# strict reader refuses version 6. A record of version 5 is read and shown as
# written, and the coordinated commands do not rewrite it.
VETTED_RECORD_VERSION = 6
# Version 7 is what the coordinated protocol writes now. Its fields are those of
# version 6, and two things are stronger: ``capture_complete`` also means that
# the client's process group was empty when the outcome was decided (a member
# that closed every pipe and the lock is no longer missed), and a verdict
# carries its ``binding``, the digest of the verdict with the launch id and the
# output it was decided from, so a mixed or edited record cannot show the
# verdict of another result, also when the raw output is kept only by digest
# (R13). A writer of version 6 refuses version 7 as unreadable; a record of
# version 6 is read and shown as written (its verdict shown as unbound where
# its output is kept by digest only), and the coordinated commands do not
# rewrite it.
COORDINATED_RECORD_VERSION = 7
# The protocol the skill and the command line speak. The skill passes it to the
# preview and to ``begin``, which refuse another one, so a skill and a command
# line of different versions stop before any run is recorded (adversarial T-8 of
# run 20261202T135009Z-262ab7c2); an earlier command line does not know the
# option and refuses it as a usage error. The confirmation tags carry it, so a
# confirmation printed by one version is never accepted by another: a rollback
# or an upgrade needs a fresh preview and the owner's fresh confirmation.
PROTOCOL = "2"
CONFIRMATION_TAG = f"omnitient-dispatch-{PROTOCOL}"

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
MAX_SNAPSHOT_BYTES = 262_144
# The largest record that can be written. A report is stored as JSON text, where
# one character outside ASCII takes up to six bytes, and a snapshot is stored
# indented, so each limit is the worst case of its own kind of content: a
# report and two snapshots that were each accepted always fit, and a completed
# run cannot be left pending for want of room.
# A coordinated run also keeps its structured verdict, which is bounded as its
# payload is (MAX_PAYLOAD_BYTES), and its descriptor and completion facts.
MAX_PAYLOAD_BYTES = 65_536
MAX_RECORD_BYTES = (
    MAX_REPORT_BYTES * 6 + MAX_SNAPSHOT_BYTES * 2 * 6 + MAX_PAYLOAD_BYTES * 6 + 65_536
)
MAX_SHOWN_DIFFERENCES = 100
# A record's history is bounded so that every record can be read back. The
# last two events are kept for the end of the run: a transition that leaves the
# run open (dispatched and ambiguous can alternate) stops two short of the limit,
# so a run near it can still record how it ended.
MAX_EVENTS = 33
OPEN_EVENTS = MAX_EVENTS - 2
LAUNCH_TAG = f"omnitient-launch-{PROTOCOL}"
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
    standing_context: tuple[str, ...] = ()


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
    handle=(
        "an agent ID, returned when the agent is started in the background, and "
        "the agent's final message: either as the call's own return (a call that "
        "waits for the agent to finish) or with the runtime's completion "
        "notification (a background call); which of the two this session's tool "
        "does is inspected before the confirmation and not verified from here"
    ),
    enforced=(
        (
            "a new agent that is not a fork does not inherit this conversation (the "
            "runtime's documented behaviour, not verified from here)"
        ),
        (
            "the runtime refuses a model alias or an effort level that its own tool "
            "does not accept (documented; not verified from here)"
        ),
    ),
    reported=(
        "the agent ID",
        "the agent's final message",
        "not known to be reported: the model and the effort that ran",
    ),
    standing_context=(
        (
            "the runtime can supply standing context of its own, which this action "
            "neither supplies nor controls and does not promise to be the same in "
            "every session"
        ),
        (
            "observed in the pilot: the project's instruction files, the user's "
            "memory index and Git status information (the branch and recent commit "
            "subjects)"
        ),
        (
            "the project's instruction files come from the checkout, which in the "
            "pilot is the branch under review, so the candidate can control some of "
            "what the reviewer is told besides the request; this action does not "
            "prevent that, and it is an open decision of the owner (the contract, "
            "section 9)"
        ),
        (
            "the archive is the coordinator's: the reviewer is told to work "
            "read-only, which takes precedence over a standing instruction to save "
            "a summary, and a write outside the checkout is not observed"
        ),
    ),
)
# The headless Claude Code client of decision D3, as qualified at version
# 2.1.335 (docs/review-coordinate-contract.md): one synchronous print process
# started by omnitient's own adapter, with the qualified tool-free configuration.
# Only the qualified request is listed: the alias opus at high effort.
HEADLESS = Route(
    name="headless",
    models=("opus",),
    model_form="an alias, which the client maps to its current model",
    efforts=("high",),
    handle=(
        "the session id omnitient preassigns for the launch (--session-id), and "
        "the process's own terminal JSON envelope on its standard output, which "
        "the adapter captures together with the process's exit status"
    ),
    enforced=(
        (
            "the client starts with no built-in tools, no MCP server, no settings "
            "files, no CLAUDE.md, skills, plugins or hooks of the user or project, "
            "and no slash commands (--tools '', --strict-mcp-config, "
            "--setting-sources '', --safe-mode, --restricted, "
            "--disable-slash-commands), as qualified for version 2.1.335 and not "
            "observed per run"
        ),
        (
            "nothing that would prompt for a permission is approved "
            "(--permission-prompts none)"
        ),
    ),
    reported=(
        (
            "the session id and the terminal envelope (type, subtype, is_error, "
            "terminal_reason and structured_output)"
        ),
        "the model, only as the envelope's modelUsage names it",
        "not reported: the effort that ran",
    ),
    standing_context=(
        (
            "managed (policy) settings and the hooks of managed plugins, which "
            "--safe-mode and --restricted do not switch off: checked before every "
            "launch, and an unbounded one withholds it"
        ),
        (
            "the client's own system prompt and the account-email reminder it "
            "adds: accepted under decision D3 and not controlled here"
        ),
    ),
)
ROUTES: Mapping[str, Route] = {SUBAGENT.name: SUBAGENT, HEADLESS.name: HEADLESS}
# The routes dispatch protocol 2 can request. The headless route belongs to the
# coordinated protocol alone: protocol 2 never offers or writes it, as before it
# existed, and a record of version 1 to 4 that names a route called headless is
# read as it was written (a request no route of protocol 2 honours).
PROTOCOL2_ROUTES: Mapping[str, Route] = {SUBAGENT.name: SUBAGENT}

# What the coordinator's skill instructs the coordinator to do. The runtime does
# not check any of it, and what it does with its arguments is not observed.
INSTRUCTIONS_TO_COORDINATOR = (
    "supply the reviewer exactly the one generated instruction, and nothing else",
    "start a fresh agent that is not a fork, and leave isolation out",
    (
        "send the model and effort that the run was recorded with and that the "
        "owner confirmed (the launch token binds them, as declared to the "
        "coordinator's own commands; what the runtime received is not observed)"
    ),
)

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
        "the checkout, compared with a baseline recorded immediately before the "
        "launch (decision D2): its identity, the branch and full HEAD, the staged "
        "and unstaged status, the non-ignored untracked paths, and the Git ref "
        "names with their object ids"
    ),
)

# Stated wherever the ledger is named: what its records are worth.
COORDINATOR_CODE = (
    "the code that runs these commands is whatever omnitient the coordinator "
    "started: when that is an editable install of the checkout under review (the "
    "pilot reviews the branch it runs from), the candidate controls the commands "
    "that observe it, check the report and keep the record, and nothing here "
    "pins them to the base (residual R9)"
)
LEDGER_TRUST = (
    "ledger trust: the ledger is private to the current user and every record is "
    "checked for consistency when it is read, but it is not authenticated: any "
    "process running as the same user can write or replace a record, so a record "
    "shows what the coordinator wrote and not that nobody else did"
)

# What two snapshots can and cannot establish, stated wherever one is shown.
# What a ledger without a record cannot tell apart (owner decision R11, review
# F-5, adversarial T-2): it is shown by recovery and by the preview whenever the
# ledger directory is absent or holds no record at all.
LEDGER_CONTINUITY = (
    "ledger continuity is NOT established: a ledger that holds no record looks "
    "the same at its first use and after it was lost, renamed, emptied or "
    "replaced. It is a first use only when the owner confirms that this ledger "
    "was never used for a review. If it was used before, or that is not known, "
    "a reviewer of the review may still be active without being listed here: "
    "before a new launch is offered, establish from independent evidence (the "
    "runtime's own record of its agents) that no reviewer of the review may "
    "still be active (docs/review-dispatch-contract.md section 4.5)"
)
# Why a preview gives no token for a ledger without a record unless the owner's
# reconciliation is stated with it (adversarial T-3): a ledger that recovery
# read with records and that is now empty, absent or another directory has
# visibly lost its continuity, and the same lines are all a first use shows.
LEDGER_RECONCILE = (
    "ledger continuity is not established for this preview: the ledger holds no "
    "record, so it looks the same at its first use and after it was lost, "
    "emptied or replaced. A launch is offered only with --ledger-reconciled, "
    "which states that the owner confirmed in this action that this ledger was "
    "never used for a review, or that independent evidence (the runtime's own "
    "record of its agents) shows no reviewer of this review may still be active"
)
# What a verified request check establishes, and what it does not (adversarial
# T-6 of run 20261202T135009Z-262ab7c2, residual R1).
REQUEST_READS = (
    "a request check that is verified covers the coordinator's own reads of the "
    "bundle (at the launch and at the return) and is no evidence of what the "
    "reviewer read, which is not observed: a bundle changed together with its "
    "manifest between those reads and changed back passes them. Binding the "
    "reviewer to the bytes the owner confirmed needs an owner decision outside "
    "this pilot (residual R1): an instruction that names the request's sha-256, "
    "which changes the public request of 'review prepare', or trusted storage "
    "that cannot change after the launch; until then that stronger claim stays "
    "open"
)
# What the reviewer can receive, and what supports its eligibility under the
# approved exclusion: no earlier verdict and no implementer summary in any
# reviewer input (review F-3, adversarial T-7 of run 20261202T135009Z-262ab7c2).
ELIGIBILITY_HEAD = (
    "reviewer input eligibility (the approved exclusion: no earlier verdict and "
    "no implementer summary enters any reviewer input); a launch is offered only "
    "when every part below is established and none is ineligible:"
)
ELIGIBILITY_SUPPLIED = (
    "supplied by the coordinator: the one generated instruction above and nothing "
    "else (an instruction to the coordinator, which nothing enforces)"
)
ELIGIBILITY_SCREEN_WHAT = (
    "verdict statements (the word verdict directly followed by an outcome), "
    "review outcome tokens, review run identifiers, and finding and threat "
    "identifiers"
)
ELIGIBILITY_RUNTIME = (
    "the runtime's standing context (the project's instruction files, the "
    "user's memory index, and Git status with the branch and recent commit "
    "subjects): omnitient does not read it, because it scans nothing beyond the "
    "bundle, and the subagent route cannot leave it out"
)
ELIGIBILITY_STATED = (
    "--standing-context-eligible: the coordinator states that it inspected its "
    "own standing context (the same sources) and the owner confirmed in this "
    "action that none of it carries an earlier verdict or an implementer summary "
    "of this review; nothing here verifies that statement"
)
ELIGIBILITY_UNKNOWN = (
    "still unknown, and not claimed: what the runtime gives the reviewer's own "
    "session (it is not observed, and is not promised to be what the "
    "coordinator's session received), an earlier verdict or an implementer "
    "summary in words the screen does not recognise, and what the reviewer reads "
    "on its own during the review"
)
ELIGIBILITY_NOT_STATED = (
    "the eligibility of the runtime's standing context is not established through "
    "the supported route: omnitient cannot read it, so a launch is offered only "
    "with --standing-context-eligible, which states that the coordinator "
    "inspected its own standing context and the owner confirmed that none of it "
    "carries an earlier verdict or an implementer summary of this review. "
    "Otherwise the owner decides: remove that material (for example review from "
    "a branch whose recent commit subjects name no review run), take the headless "
    "route that names its instruction sources, or narrow the exclusion"
)
OBSERVATION_LIMITS = (
    "two snapshots show only what differs between two moments",
    (
        "they do not show who or what made a difference, and nothing here assigns "
        "one to the reviewer or to anyone else"
    ),
    "a change that was made and undone between the two moments is not seen",
    (
        "the status is by path and status letter, not by content, so a further "
        "edit of a file that was already listed as changed is not seen"
    ),
    (
        "ignored files, files outside the checkout and other repositories are "
        "not observed"
    ),
    (
        "changes inside the Git directory itself (its config, hooks and exclude "
        "file) are not observed, and one there can hide new files from the after "
        "check (an exclude rule added between the snapshots) or run at the "
        "owner's next commit (a hook)"
    ),
    (
        "the baseline is taken when the launch is recorded, just before the "
        "runtime call, and the after check when the run is recorded as ended, so "
        "changes outside those two moments are not covered"
    ),
    "nothing is reverted, reset or cleaned: a difference is shown and left alone",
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


NO_REQUEST_CHECK = "not recorded (a record written before this was checked)"


@dataclass(frozen=True)
class Result:
    outcome: Literal["matched", "mismatched"]
    reasons: tuple[str, ...]
    report_sha256: str
    report: str
    # What the coordinator found when it read the approved request bundle again
    # as the run was recorded as returned.
    request: str = NO_REQUEST_CHECK


# The request check's text when the approved request was read again and verified
# at the return. Every other text (NOT VERIFIED, CHANGED, not recorded) is not.
REQUEST_VERIFIED = "verified:"
# The reason a report is not taken as a verdict when the approved request could
# not be verified at the return (owner decision R12).
INCONCLUSIVE_REQUEST = "INCONCLUSIVE request check"


def request_verified(result: Result) -> bool:
    """Whether the approved request was read again and verified at the return."""
    return result.request.startswith(REQUEST_VERIFIED)


def inconclusive_request_reason(check: str) -> str:
    """The reason kept with a result whose request check was NOT VERIFIED.

    It repeats the check, because a record of version 1 or 2 keeps the reasons
    and not the check itself, so the reason must say why on every later reading.
    """
    return (
        f"{INCONCLUSIVE_REQUEST}: the approved request could not be verified when "
        "the run was recorded as returned, so it is not established that the "
        "reviewer read the approved request, and the report is not taken as a "
        f"verdict on the prepared candidate (the check found: {check})"
    )


def request_inconclusive(result: Result) -> bool:
    return any(r.startswith(INCONCLUSIVE_REQUEST) for r in result.reasons)


def report_check_line(result: Result) -> str:
    """The outcome of the report check, stated alike by ``result`` and ``show``.

    A stored ``matched`` result whose request check is not verified was written
    under the rule before owner decision R12. It is shown as recorded, never
    rewritten, and never as a verdict that rests on the approved request.
    """
    if result.outcome == "mismatched":
        if request_inconclusive(result):
            return (
                "report check: MISMATCHED, request check INCONCLUSIVE: the approved "
                "request could not be verified at the return, so this is not "
                "presented as a verdict on the prepared candidate, neither as a "
                "pass nor as a failure"
            )
        return (
            "report check: MISMATCHED, so this is not presented as a verdict on the "
            "prepared candidate"
        )
    if request_verified(result):
        return (
            "report check: the report names the prepared candidate and tree and "
            "states a verdict, and the approved request was verified at the return "
            "(a textual check; it cannot show that the report is complete)"
        )
    return (
        "report check: recorded as matched under the rule before owner decision "
        "R12, while the approved request was NOT VERIFIED at the return (or, for "
        "an older record, not recorded): the report names the prepared candidate "
        "and tree and states a verdict, but it is NOT established that the "
        "reviewer read the approved request. This version records such a return "
        "as MISMATCHED with an INCONCLUSIVE request check; this record is shown as "
        "written and is not rewritten, so do not present it as a verdict resting "
        "on the approved request"
    )


@dataclass(frozen=True)
class Snapshot:
    """What the coordinator observed of one checkout at one moment.

    Entries are sorted, so equal observations are equal values. A status entry is
    the one-letter status and the path; a ref is its full name and the object id
    it points at. ``branch`` is the full ref HEAD names, or ``None`` if detached,
    and ``head`` is ``None`` before the first commit.
    """

    path: str
    device: int
    inode: int
    branch: str | None
    head: str | None
    staged: tuple[str, ...]
    unstaged: tuple[str, ...]
    untracked: tuple[str, ...]
    refs: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Observation:
    """The check made when a run was recorded as ended: a snapshot, or why none."""

    at: str
    after: Snapshot | None
    incomplete: str | None


# --- the coordinated protocol's part of a record (schema version 5) -----------

# The dispatch protocol the coordinated route's skill and commands speak, and the
# version of its packet, descriptor and payload (docs/review-coordinate-contract.md).
COORDINATED_PROTOCOL = "3"
COORDINATED_VERSION = 1
DESCRIPTOR_SCHEMA = "omnitient/coordinated-review-launch"
UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
STATUSES = ("pass", "changes_required", "inconclusive")
CompletionKind = Literal["unattributed", "runtime_failure", "completed"]
COMPLETION_KINDS: tuple[CompletionKind, ...] = (
    "unattributed",
    "runtime_failure",
    "completed",
)
_RUNTIME_TEXT = 160  # a value the client printed, kept escaped and bounded
_REASON_TEXT = 600
_MAX_REASONS = 40
_IDENTITY = re.compile(r"^device \d+ inode \d+$")


@dataclass(frozen=True)
class Reviewer:
    """The reviewer configuration a launch descriptor binds."""

    route: str
    client: str
    client_version: str
    model: str
    effort: str
    arguments: tuple[str, ...]
    environment: tuple[str, ...]
    payload_schema_sha256: str


@dataclass(frozen=True)
class Descriptor:
    """The launch descriptor, frozen before the owner's confirmation.

    It names no local path: the checkout is identified by its directory's device
    and inode, and the coordinator keeps the paths in its own records.
    """

    launch_id: str
    package_id: str
    package_revision: str
    checkout_identity: str
    track: str
    declared_base: str
    base_commit: str
    basis_mode: str
    basis_commit: str
    basis_tree: str
    candidate_commit: str
    candidate_tree: str
    packet_sha256: str
    packet_bytes: int
    reviewer: Reviewer

    def as_dict(self) -> dict[str, Any]:
        r = self.reviewer
        return {
            "schema": DESCRIPTOR_SCHEMA,
            "protocol_version": COORDINATED_VERSION,
            "launch_id": self.launch_id,
            "package_id": self.package_id,
            "package_revision": self.package_revision,
            "checkout_identity": self.checkout_identity,
            "track": self.track,
            "declared_base": self.declared_base,
            "base_commit": self.base_commit,
            "basis_mode": self.basis_mode,
            "basis_commit": self.basis_commit,
            "basis_tree": self.basis_tree,
            "candidate_commit": self.candidate_commit,
            "candidate_tree": self.candidate_tree,
            "packet_sha256": self.packet_sha256,
            "packet_bytes": self.packet_bytes,
            "reviewer": {
                "route": r.route,
                "client": r.client,
                "client_version": r.client_version,
                "model": r.model,
                "effort": r.effort,
                "arguments": list(r.arguments),
                "environment": list(r.environment),
                "payload_schema_sha256": r.payload_schema_sha256,
            },
        }

    def text(self) -> str:
        """The canonical text of the descriptor: what is frozen and digested."""
        return _canonical(self.as_dict()).decode("ascii")

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text().encode("ascii")).hexdigest()


def _descriptor_bad(why: str) -> OmnitientError:
    return refusal("coordinate.descriptor_invalid", f"the launch descriptor {why}")


def _plain(value: object, what: str, limit: int = 300) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= limit:
        raise _descriptor_bad(f"has a missing or malformed {what}")
    if not value.isprintable() or not value.isascii():
        raise _descriptor_bad(f"has a {what} that is not printable ASCII")
    return value


def descriptor_from(data: object) -> Descriptor:
    """A descriptor from its parsed JSON, strictly: unknown or missing fields,
    another schema or version, and malformed values are refused."""
    if not isinstance(data, dict):
        raise _descriptor_bad("is not a JSON object")
    fields = {
        "schema", "protocol_version", "launch_id", "package_id", "package_revision",
        "checkout_identity", "track", "declared_base", "base_commit", "basis_mode",
        "basis_commit", "basis_tree", "candidate_commit", "candidate_tree",
        "packet_sha256", "packet_bytes", "reviewer",
    }  # fmt: skip
    if set(data) != fields:
        raise _descriptor_bad("has the wrong fields")
    if data["schema"] != DESCRIPTOR_SCHEMA or (
        type(data["protocol_version"]) is not int
        or data["protocol_version"] != COORDINATED_VERSION
    ):
        raise _descriptor_bad("is not of a supported schema and version")
    reviewer = data["reviewer"]
    reviewer_fields = {
        "route", "client", "client_version", "model", "effort", "arguments",
        "environment", "payload_schema_sha256",
    }  # fmt: skip
    if not isinstance(reviewer, dict) or set(reviewer) != reviewer_fields:
        raise _descriptor_bad("has a reviewer configuration with the wrong fields")
    arguments, environment = reviewer["arguments"], reviewer["environment"]
    if not isinstance(arguments, list) or not all(
        isinstance(a, str) and len(a) <= 300 and a.isprintable() for a in arguments
    ):
        raise _descriptor_bad("has malformed client arguments")
    if not isinstance(environment, list) or not all(
        isinstance(e, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", e)
        for e in environment
    ):
        raise _descriptor_bad("has a malformed environment list")
    size = data["packet_bytes"]
    if type(size) is not int or not 1 <= size <= 64 * 1024 * 1024:
        raise _descriptor_bad("has a malformed packet size")
    ids = [
        data[name]
        for name in ("base_commit", "basis_commit", "basis_tree", "candidate_commit")
    ] + [data["candidate_tree"]]
    if (
        not all(isinstance(v, str) and _HEX_ID.fullmatch(v) for v in ids)
        or len({len(v) for v in ids}) != 1
    ):
        raise _descriptor_bad("has malformed or mixed object ids")
    for name in ("package_revision", "packet_sha256"):
        if not isinstance(data[name], str) or not SHA256.fullmatch(data[name]):
            raise _descriptor_bad(f"has a malformed {name}")
    if not isinstance(data["launch_id"], str) or not UUID.fullmatch(data["launch_id"]):
        raise _descriptor_bad("has a launch id that is not a version 4 UUID")
    if not isinstance(data["package_id"], str) or not PACKAGE_ID.fullmatch(
        data["package_id"]
    ):
        raise _descriptor_bad("has a malformed package id")
    if not isinstance(data["checkout_identity"], str) or not _IDENTITY.fullmatch(
        data["checkout_identity"]
    ):
        raise _descriptor_bad("has a malformed checkout identity")
    if data["track"] != "regular" or data["basis_mode"] not in review.BASES:
        raise _descriptor_bad("has another track or an unknown basis mode")
    schema_sha = reviewer["payload_schema_sha256"]
    if not isinstance(schema_sha, str) or not SHA256.fullmatch(schema_sha):
        raise _descriptor_bad("has a malformed payload schema digest")
    return Descriptor(
        data["launch_id"],
        data["package_id"],
        data["package_revision"],
        data["checkout_identity"],
        "regular",
        _plain(data["declared_base"], "declared base"),
        data["base_commit"],
        data["basis_mode"],
        data["basis_commit"],
        data["basis_tree"],
        data["candidate_commit"],
        data["candidate_tree"],
        data["packet_sha256"],
        size,
        Reviewer(
            _plain(reviewer["route"], "route", 64),
            _plain(reviewer["client"], "client", 64),
            _plain(reviewer["client_version"], "client version", 64),
            _plain(reviewer["model"], "model", 64),
            _plain(reviewer["effort"], "effort", 64),
            tuple(arguments),
            tuple(environment),
            schema_sha,
        ),
    )


def parse_descriptor(raw: bytes) -> Descriptor:
    """A frozen descriptor file: its canonical text and nothing else."""
    try:
        text = raw.decode("ascii")
        data = loads_strict(text)
    except ValueError as exc:  # UnicodeError included
        raise _descriptor_bad(f"is not strict ASCII JSON ({exc})") from exc
    descriptor = descriptor_from(data)
    if descriptor.text() != text:
        raise _descriptor_bad("is not in its canonical form")
    return descriptor


@dataclass(frozen=True)
class Completion:
    """What the adapter that owned the client process captured when it ended.

    Every field is process-owned evidence: the exit status, the digests and sizes
    of the exact bytes the process wrote and was given, and the facts of its
    terminal envelope when there was one. ``kind`` is the decision taken from it
    (:mod:`omnitient.coordinate`): ``unattributed`` keeps the launch pending,
    ``runtime_failure`` ends it as failed, and ``completed`` is an attributed
    successful completion whose payload was then checked.
    """

    kind: CompletionKind
    exit_status: int | None
    signal: int | None
    stdout_bytes: int
    stdout_sha256: str
    stderr_bytes: int
    stderr_sha256: str
    delivered_bytes: int
    delivered_sha256: str
    session_id: str | None
    subtype: str | None
    is_error: bool | None
    terminal_reason: str | None
    reasons: tuple[str, ...]
    # Whether the adapter read the process's output until every pipe closed
    # (record version 6). ``False``: a pipe was still held, by a process that had
    # left the group, when the adapter stopped reading, or reading a pipe failed,
    # so the end of the launch is uncertain. ``None``: a record of version 5,
    # which does not say.
    capture_complete: bool | None = None

    @property
    def end_observed(self) -> bool:
        """Whether the adapter observed this process's end: reaped, and captured whole.

        Only then is the end of the launch the adapter's own evidence; otherwise
        a descendant may still run, and nothing seen afterwards (a free launch
        lock, an empty process group, a session id or a note) establishes that
        it ended (docs/review-coordinate-contract.md section 6.3).
        """
        return self.capture_complete is True and (
            self.exit_status is not None or self.signal is not None
        )


@dataclass(frozen=True)
class Vetting:
    """The coordinator's inspection of the frozen packet a launch was confirmed on.

    Recorded with the reservation (record version 6): the SHA-256 of the
    coordinator's vetting file, the packet SHA-256 it names, and what it states.
    A reservation is made only on a complete inspection with an eligible
    determination of the descriptor's packet, so a record holds no other.
    """

    sha256: str
    packet_sha256: str
    inspection: str
    determination: str


@dataclass(frozen=True)
class Verdict:
    """The structured verdict: the reviewer's status and its items, verbatim.

    An invalid payload is ``inconclusive`` with no items of its own; the raw
    output it came in is kept as the record's report. ``binding`` (record
    version 7) is :func:`verdict_binding` of this verdict, the launch id and the
    output it was decided from; ``None`` in a record written before it.
    """

    status: str
    findings: tuple[str, ...]
    verification_limits: tuple[str, ...]
    # Derived from the verdict and its record, so not part of what a verdict is:
    # two verdicts with the same status and items are the same verdict. The
    # reader checks it against the record explicitly.
    binding: str | None = field(default=None, compare=False)

    @property
    def items(self) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        """What the reviewer returned: the status and its items, without the binding."""
        return self.status, self.findings, self.verification_limits


def verdict_binding(launch_id: str, stdout_sha256: str, verdict: Verdict) -> str:
    """The digest that binds a verdict to one launch's output (record version 7).

    Of the launch id, the SHA-256 of the whole standard output the verdict was
    decided from, and the verdict's status and items, in canonical JSON: a verdict
    moved to a record of another launch or another output, or edited, no longer
    has it. It binds the parts of one record together; it is not a signature
    (the ledger is trusted only as far as the current user, residual R6).
    """
    return hashlib.sha256(
        _canonical_text(
            {
                "launch_id": launch_id,
                "stdout_sha256": stdout_sha256,
                "status": verdict.status,
                "findings": list(verdict.findings),
                "verification_limits": list(verdict.verification_limits),
            }
        )
    ).hexdigest()


@dataclass(frozen=True)
class Coordinated:
    """The coordinated protocol's part of a record (schema version 5)."""

    descriptor: Descriptor
    # The bundle 'review prepare' wrote, from which the packet was frozen: a
    # local path, kept in the coordinator's record and not in the descriptor.
    source_bundle: str
    # The identity (``device D inode I``) of the launch lock the adapter held
    # from before the reservation, and that the client process inherited. A free
    # lock of this identity is the independent, launch-specific evidence that no
    # process of the launch holds it any more (docs/review-coordinate-contract.md
    # section 6.3).
    launch_lock: str
    process: int | None = None
    completion: Completion | None = None
    verdict: Verdict | None = None
    # The coordinator's inspection the launch was confirmed on (version 6);
    # ``None`` in a record of version 5, written before it was required.
    vetting: Vetting | None = None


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
    version: int = RECORD_SCHEMA_VERSION
    baseline: Snapshot | None = None
    observation: Observation | None = None
    basis_tree: str | None = None
    bundle: str | None = None
    # Whether ``bundle`` was captured with the transition to launching. Only a
    # record of version 4 or later can say so; a version 3 record never does.
    bundle_at_launch: bool = False
    # A run of the coordinated protocol (version 5); ``None`` for protocol 2.
    coordinated: Coordinated | None = None

    @property
    def key_id(self) -> str:
        return self.key.key_id


def _canonical(data: object) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii")


def selectable_for(
    requested: Requested, routes: Mapping[str, Route] = PROTOCOL2_ROUTES
) -> Selectable:
    """What the routes of a protocol could select for ``requested``.

    Protocol 2 asks of its own routes (the default); the coordinated protocol
    asks of :data:`ROUTES`, which lists its headless route.
    """
    route = routes.get(requested.route)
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


# --- the coordinator's observation of the checkout ------------------------------

ACTIVE: tuple[State, ...] = ("launching", "dispatched", "ambiguous")
ENDED: tuple[State, ...] = ("returned", "failed")


def snapshot_dict(snap: Snapshot) -> dict[str, Any]:
    return {
        "path": snap.path,
        "device": snap.device,
        "inode": snap.inode,
        "branch": snap.branch,
        "head": snap.head,
        "staged": list(snap.staged),
        "unstaged": list(snap.unstaged),
        "untracked": list(snap.untracked),
        "refs": [list(ref) for ref in snap.refs],
    }


def make_snapshot(
    *,
    path: str,
    device: int,
    inode: int,
    branch: str | None,
    head: str | None,
    staged: Sequence[str],
    unstaged: Sequence[str],
    untracked: Sequence[str],
    refs: Sequence[tuple[str, str]],
) -> Snapshot:
    """A snapshot with sorted entries, refused if it is too large to record."""
    snap = Snapshot(
        path,
        device,
        inode,
        branch,
        head,
        tuple(sorted(set(staged))),
        tuple(sorted(set(unstaged))),
        tuple(sorted(set(untracked))),
        tuple(sorted(set(refs))),
    )
    if len(_canonical(snapshot_dict(snap))) > MAX_SNAPSHOT_BYTES:
        raise refusal(
            "dispatch.observation_too_large",
            f"the checkout's status and refs take more than {MAX_SNAPSHOT_BYTES} "
            "bytes to record, so a baseline cannot be kept for it",
        )
    return snap


def observed(at: str, after: Snapshot) -> Observation:
    return Observation(at, after, None)


def unobserved(at: str, reason: str) -> Observation:
    """An observation that could not be made, with a printable one-line reason."""
    line = "".join(c if c.isprintable() else "?" for c in reason).strip()
    return Observation(at, None, (line or "no reason was given")[:400])


_PARTIAL_ESCAPE = re.compile(r"\\(?:x[0-9a-f]?|u[0-9a-f]{0,3}|U[0-9a-f]{0,7})?$")


def bounded_diagnostic(text: str, limit: int) -> str:
    """Text that came from outside this module, made safe to keep in a record.

    Every character a terminal or a reader could act on becomes an escape first
    (a newline in a file name from a manifest, a control character, an unassigned
    code point), and only then is the text cut to ``limit`` characters, without
    ending in the middle of an escape. The result is printable, one line and at
    most ``limit`` characters plus the mark that says it was cut, so a record that
    holds it is always one the reader accepts. The mark is part of the bound.
    """
    escaped = escape_text(text)
    if len(escaped) <= limit:
        return escaped
    mark = " ... (cut)"
    cut = escaped[: max(limit - len(mark), 0)]
    return _PARTIAL_ESCAPE.sub("", cut) + mark


def snapshot_name(ref: str | None) -> str:
    return "detached HEAD" if ref is None else ref


def _entries(label: str, before: Sequence[str], after: Sequence[str]) -> list[str]:
    gone, new = set(before) - set(after), set(after) - set(before)
    return [f"{label}: no longer listed: {e}" for e in sorted(gone)] + [
        f"{label}: now listed: {e}" for e in sorted(new)
    ]


def differences(before: Snapshot, after: Snapshot) -> list[str]:
    """What differs between two snapshots, as plain statements and no more."""
    found: list[str] = []
    if before.path != after.path:
        found.append(f"checkout path: {before.path} became {after.path}")
    if (before.device, before.inode) != (after.device, after.inode):
        found.append(
            f"checkout directory identity: device {before.device} inode "
            f"{before.inode} became device {after.device} inode {after.inode}"
        )
    if before.branch != after.branch:
        found.append(
            f"branch: {snapshot_name(before.branch)} became {snapshot_name(after.branch)}"
        )
    if before.head != after.head:
        found.append(
            f"HEAD: {before.head or 'no commit'} became {after.head or 'no commit'}"
        )
    found += _entries("staged", before.staged, after.staged)
    found += _entries("unstaged", before.unstaged, after.unstaged)
    found += _entries("untracked", before.untracked, after.untracked)
    was, now = dict(before.refs), dict(after.refs)
    for name in sorted(set(was) | set(now)):
        if name not in now:
            found.append(f"ref {name}: no longer exists (was {was[name]})")
        elif name not in was:
            found.append(f"ref {name}: now exists at {now[name]}")
        elif was[name] != now[name]:
            found.append(f"ref {name}: pointed at {was[name]}, now {now[name]}")
    return found


Kind = Literal[
    "not_started", "not_applicable", "pending", "match", "differences", "incomplete"
]


@dataclass(frozen=True)
class Check:
    """Where the coordinator's check of the checkout stands for one run."""

    kind: Kind
    text: str
    lines: tuple[str, ...] = ()


def check_of(record: Record) -> Check:
    """The coordinator's observation, as one of six apart outcomes.

    ``match``, ``differences`` and ``incomplete`` are the three outcomes of a
    finished check; ``pending`` is a run that may still be active, whose baseline
    is kept and which is never reported as a match; ``not_started`` and
    ``not_applicable`` are runs with nothing to compare.
    """
    base = record.baseline
    if base is None:
        if record.state == "prepared":
            return Check(
                "not_started",
                "nothing was launched, and the baseline is recorded immediately "
                "before the launch",
            )
        if not any(e.state == "launching" for e in record.history):
            return Check(
                "not_applicable",
                "no launch occurred (the run never went past prepared), so there "
                "is no baseline and nothing to compare",
            )
        return Check(
            "incomplete",
            "COULD NOT BE COMPLETED: this record predates the baseline, and "
            "a later observation cannot show what the checkout looked like "
            "before the launch; the checkout is not compared",
        )
    if record.state in ACTIVE:
        return Check(
            "pending",
            "PENDING: the run may still be active, so the checkout is not "
            "compared yet; the baseline is kept unchanged and this is not a match",
        )
    seen = record.observation
    if seen is None:
        return Check(
            "incomplete",
            "COULD NOT BE COMPLETED: no observation after the run was recorded",
        )
    if seen.after is None:
        return Check(
            "incomplete",
            f"COULD NOT BE COMPLETED: {seen.incomplete or 'no reason was recorded'}",
        )
    found = differences(base, seen.after)
    if not found:
        return Check(
            "match",
            "MATCH: the observed items are the same as in the baseline",
        )
    shown = found[:MAX_SHOWN_DIFFERENCES]
    if len(found) > len(shown):
        shown.append(
            f"... and {len(found) - len(shown)} more; both snapshots are in the record"
        )
    return Check(
        "differences",
        f"OBSERVED DIFFERENCES ({len(found)}): the checkout differs from the "
        "baseline as listed; nothing was reverted and no cause is assigned",
        tuple(shown),
    )


def observation_lines(record: Record) -> list[str]:
    """The coordinator's observation of the checkout, apart from the reviewer's."""
    check = check_of(record)
    lines = [
        "  coordinator's observation of the checkout (not the reviewer's statement):"
    ]
    base = record.baseline
    if base is not None:
        launched = next(
            (e.at for e in record.history if e.state == "launching"), "unknown time"
        )
        lines.append(
            f"    baseline recorded at {launched}, before the launch: "
            f"{base.path} (device {base.device}, inode {base.inode}); "
            f"{snapshot_name(base.branch)}, HEAD {base.head or 'no commit'}; "
            f"{len(base.staged)} staged, {len(base.unstaged)} unstaged, "
            f"{len(base.untracked)} untracked, {len(base.refs)} refs"
        )
    lines.append(f"    after check: {check.text}")
    lines += [f"      {line}" for line in check.lines]
    if check.kind not in ("not_started", "not_applicable"):
        lines.append("    what two snapshots can establish:")
        lines += [f"      {limit}" for limit in OBSERVATION_LIMITS]
    return lines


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


def repository_line(repository: str) -> str:
    """The line of a regular request that names its repository.

    The very function ``review prepare`` writes it with (section A of the
    request); the request itself is not changed.
    """
    return review.repository_line(repository)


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
    package_id = review.header_package(text)
    if (
        package_id is None
        or not PACKAGE_ID.fullmatch(package_id)
        or not lines
        or lines[-1] != review.end_marker_for(candidate)
    ):
        raise refusal(
            "dispatch.bundle_request",
            "the request file does not begin with the generated comparison header "
            "that 'review prepare' writes, or does not end with the candidate's end "
            "marker, as the manifest says it should",
        )
    # The owner confirms what the manifest gives (the preview shows it), the
    # coordinator observes the manifest's repository, and the reviewer is
    # directed by the request's own header, whose digest is in the key. Each fact
    # is therefore compared with the one line of the generated header that
    # states it, and never with a line that merely looks like it further down,
    # in the quoted package handoff (review F-2, adversarial T-1).
    wrong = review.header_disagreements(
        text,
        review.HeaderFacts(
            revision,
            repository,
            cast(str, ids["base_commit"]),
            candidate,
            tree,
            cast(str, basis),
            cast(str, ids["basis_commit"]),
            cast(str, ids["basis_tree"]),
        ),
    )
    if "repository" in wrong:
        raise refusal(
            "dispatch.bundle_repository",
            "the manifest's repository is not the repository that the request's "
            "generated comparison header names, so the checkout the coordinator "
            "would observe is not shown to be the one the reviewer is directed to; "
            "prepare again with a new directory",
        )
    if wrong:
        raise refusal(
            "dispatch.bundle_comparison",
            "the manifest and the request's generated comparison header disagree "
            f"about the {', '.join(wrong)}, so what the owner would confirm is not "
            "shown to be what the reviewer is given; prepare again with a new "
            "directory",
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
        package_id,
        cast(str, basis),
        cast(str, ids["basis_commit"]),
        cast(str, ids["basis_tree"]),
        repository,
        frozenset(known),
    )


def prepared_from_record(record: Record) -> Prepared | None:
    """The comparison a record holds, for checking a report without a bundle.

    ``None`` for a record written before it held the tree of the basis: the
    report check would then flag that tree as a different id.
    """
    if record.basis_tree is None:
        return None
    key = record.key
    known = {
        key.base_commit,
        key.candidate_commit,
        key.candidate_tree,
        record.basis_commit,
        record.basis_tree,
        key.package_revision,
        key.request_sha256,
    }
    return Prepared(
        key,
        record.package_id,
        record.basis,
        record.basis_commit,
        record.basis_tree,
        record.baseline.path if record.baseline is not None else "",
        frozenset(known),
    )


# --- records ------------------------------------------------------------------


ESTABLISHED_PREFIX = "established in the ledger directory "
# The note of the dispatched event that 'result' records for a run still
# recorded as launching when the runtime's call itself returned the final
# message (adversarial T-4 of run 20261202T135009Z-262ab7c2).
SYNCHRONOUS_NOTE = (
    "synchronous return: the runtime's call returned the final message, recorded "
    "with the result in one write"
)


def established_note(identity: str) -> str:
    """The note of a run's first event: the ledger directory ``begin`` held.

    ``identity`` is the locked directory's device and inode. The note is part of
    the record, so a copy of the record carries it into whatever directory the
    copy is put in, where it then names another directory (review F-1).
    """
    return f"{ESTABLISHED_PREFIX}{identity}"


def established_in(record: Record) -> str | None:
    """The ledger directory a run was established in, if its record says.

    Only the note of the first event counts, written by ``begin`` of this
    version; a record that an earlier writer created says nothing, and ``None``
    is returned.
    """
    first = record.history[0] if record.history else None
    if first is None or first.state != "prepared":
        return None
    if not first.note.startswith(ESTABLISHED_PREFIX):
        return None
    return first.note[len(ESTABLISHED_PREFIX) :]


def new_record(
    prepared: Prepared,
    requested: Requested,
    run: int,
    at: str,
    bundle: str,
    *,
    established: str = "",
) -> Record:
    """A run recorded as ``prepared``. ``established`` is the identity of the
    ledger directory the run is created in (:func:`established_note`)."""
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
        (
            Event(
                "prepared",
                at,
                _check_note(established_note(established)) if established else "",
            ),
        ),
        basis_tree=prepared.basis_tree,
        bundle=bundle,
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


PROTOCOL_FENCED = "dispatch.protocol_fenced"


def fence(record: Record, coordinated: Coordinated | None) -> None:
    """Refuse a write by a protocol the record does not belong to.

    A run of the coordinated protocol (schema version 5) is written only by that
    protocol's commands, which pass its section; every command of dispatch
    protocol 2 passes none, and a coordinated command never writes a run of
    protocol 2. Nothing is changed by a refusal (docs/review-coordinate-contract.md
    section 8).
    """
    if record.coordinated is not None and coordinated is None:
        raise refusal(
            PROTOCOL_FENCED,
            f"run {record.run:02d} is a run of the coordinated review protocol "
            f"(dispatch protocol {COORDINATED_PROTOCOL}, a record of schema version "
            f"{COORDINATED_SCHEMA_VERSION} or later), and a command of dispatch protocol "
            f"{PROTOCOL} does not write it; nothing was changed. Only 'omnitient "
            "review coordinate' records its launch, its completion or its "
            "reconciliation",
        )
    if record.coordinated is None and coordinated is not None:
        raise refusal(
            PROTOCOL_FENCED,
            f"run {record.run:02d} is a run of dispatch protocol {PROTOCOL}, and "
            "the coordinated review protocol does not write it; nothing was "
            "changed",
        )


def advance(
    record: Record,
    state: State,
    *,
    at: str,
    handle: str | None = None,
    reported_model: str | None = None,
    reported_effort: str | None = None,
    note: str = "",
    baseline: Snapshot | None = None,
    observation: Observation | None = None,
    bundle: str | None = None,
    basis_tree: str | None = None,
    coordinated: Coordinated | None = None,
) -> Record:
    """The record after one allowed transition other than ``returned``.

    ``returned`` is reached only through :func:`returned`, which checks and keeps
    the report; a run is never recorded as returned without one. A coordinated
    run is advanced only with its section (``coordinated``), which replaces the
    one recorded (:func:`fence`).
    """
    fence(record, coordinated)
    if state == "returned":
        raise refusal(
            "dispatch.result_required",
            "a run is recorded as returned only by 'review dispatch result', which "
            "checks the report against the prepared candidate and keeps it; "
            "nothing was changed",
        )
    after = _advance(
        record,
        state,
        at=at,
        handle=handle,
        reported_model=reported_model,
        reported_effort=reported_effort,
        note=note,
        baseline=baseline,
        observation=observation,
        bundle=bundle,
        basis_tree=basis_tree,
    )
    return after if coordinated is None else replace(after, coordinated=coordinated)


def _advance(
    record: Record,
    state: State,
    *,
    at: str,
    handle: str | None = None,
    reported_model: str | None = None,
    reported_effort: str | None = None,
    note: str = "",
    baseline: Snapshot | None = None,
    observation: Observation | None = None,
    bundle: str | None = None,
    basis_tree: str | None = None,
) -> Record:
    """The record after one allowed transition; the earlier values are kept.

    The baseline of the checkout is part of the transition to ``launching``: it
    is recorded with it, once, and never replaced, so no launch is recorded
    without one. A run recorded as ended after a launch carries the observation
    made then. A record written before the baseline existed keeps its version and
    never gains one, because a later observation cannot show the checkout as it
    was before the launch.

    ``bundle`` is the bundle directory the reviewer is directed to. It is recorded
    with the transition to ``launching`` and replaces the one ``begin`` recorded,
    because a resumed run may be launched from a bundle prepared again (same key,
    another directory): the request read again at the return must be the one the
    reviewer was pointed to, not another copy.

    A record of version 1 or 2 holds neither a bundle nor the tree of the basis.
    When such a run is still ``prepared`` and is launched now, ``basis_tree`` is
    the tree of the bundle that the launch verified against the record's key, and
    the record becomes a launch record of version 4 with that tree and the launch
    bundle, so it is fenced from writers that predate version 4 like every run
    this version launches (docs/review-dispatch-contract.md section 12.3).
    """
    if (bundle is not None or basis_tree is not None) and state != "launching":
        raise refusal(
            "dispatch.bundle_misplaced",
            "the bundle a reviewer is directed to is recorded only together with "
            "the transition to launching",
        )
    if state not in TRANSITIONS[record.state]:
        allowed = ", ".join(TRANSITIONS[record.state]) or "none"
        raise refusal(
            "dispatch.transition",
            f"a run in the state {record.state} cannot go to {state}; allowed: "
            f"{allowed}",
        )
    if len(record.history) + 1 > (MAX_EVENTS if state in ENDED else OPEN_EVENTS):
        raise refusal(
            "dispatch.history_full",
            f"this run holds {len(record.history)} events, and the last "
            f"{MAX_EVENTS - OPEN_EVENTS} are kept for how it ends; record its end "
            "(failed, or returned by 'result') or let the owner start a new run; "
            "nothing was changed",
        )
    if state == "launching" and not record.selectable.honours:
        raise refusal(
            "dispatch.selection_unsupported",
            "the runtime interface cannot select the requested model and effort, "
            "so no run is consumed; the owner decides what to request instead",
        )
    version, kept_baseline = _baseline_step(record, state, baseline, observation)
    kept = _fixed("dispatch handle", record.handle, handle)
    model = _fixed("reported model", record.reported.model, reported_model)
    effort = _fixed("reported effort", record.reported.effort, reported_effort)
    launch_bundle = record.bundle
    captured = record.bundle_at_launch
    kept_tree = record.basis_tree
    if state == "launching" and bundle is not None:
        if record.bundle is None:
            # A record of version 1 or 2: it is promoted only with the tree of the
            # verified bundle; without it, it keeps its version and no bundle.
            if basis_tree is not None:
                if not _HEX_ID.fullmatch(basis_tree):
                    raise refusal(
                        "dispatch.value_invalid", "the basis tree is malformed"
                    )
                kept_tree = basis_tree
                launch_bundle = bundle
                captured = True
                version = max(version, LAUNCH_SCHEMA_VERSION)
        else:
            # One that holds the directory of its preparation takes the one the
            # reviewer is directed to, and from then on says that it was captured
            # at the launch.
            launch_bundle = bundle
            captured = True
            version = max(version, LAUNCH_SCHEMA_VERSION)
    return replace(
        record,
        state=state,
        bundle=launch_bundle,
        bundle_at_launch=captured,
        basis_tree=kept_tree,
        handle=kept,
        reported=Reported(model, effort),
        history=(*record.history, Event(state, at, _check_note(note))),
        version=version,
        baseline=kept_baseline,
        observation=observation if state in ENDED else record.observation,
    )


def _baseline_step(
    record: Record,
    state: State,
    baseline: Snapshot | None,
    observation: Observation | None,
) -> tuple[int, Snapshot | None]:
    """The version and baseline a transition leaves, or a refusal."""
    if state == "launching":
        if baseline is None:
            raise refusal(
                "dispatch.baseline_required",
                "no launch is recorded without a baseline of the checkout taken "
                "immediately before it; nothing was changed",
            )
        if record.baseline is not None:
            raise refusal(
                "dispatch.value_conflict",
                "a baseline is already recorded for this run and is never "
                "replaced, so a wait, a retry or a reconnect keeps the original",
            )
        if observation is not None:
            raise refusal("dispatch.transition", "no observation belongs to a launch")
        return max(record.version, BASELINE_SCHEMA_VERSION), baseline
    if baseline is not None:
        raise refusal(
            "dispatch.baseline_misplaced",
            "a baseline is recorded only together with the transition to launching",
        )
    if state in ENDED and record.baseline is not None and observation is None:
        raise refusal(
            "dispatch.observation_required",
            "a run that was launched is not recorded as ended without the "
            "coordinator's check of the checkout, or the reason it could not be "
            "made, so that the comparison precedes the report",
        )
    if observation is not None and (state not in ENDED or record.baseline is None):
        raise refusal(
            "dispatch.observation_misplaced",
            "an observation after the run belongs only to a launched run that "
            "is recorded as ended",
        )
    return record.version, record.baseline


HANDLE_RECOVERY_NOTE = (
    "recorded as dispatched without a handle; a recovered handle follows"
)


def attach_handle(
    record: Record,
    handle: str,
    *,
    at: str,
    note: str = "",
    reported_model: str | None = None,
    reported_effort: str | None = None,
) -> Record:
    """A run recorded as ``dispatched`` without a handle, with the handle found.

    The documented recovery (``mark --to dispatched --handle ID``) is recorded
    as two allowed transitions in one write: to ``ambiguous``, with a note that
    says why, and back to ``dispatched`` with the handle. No new transition is
    added, so every reader of version 4 reads the record (review F-4). The run
    stays active, its baseline is never replaced, and it still blocks a second
    reviewer. A run that already has a handle never gets another one.
    """
    fence(record, None)
    if record.state != "dispatched" or record.handle is not None:
        raise refusal(
            "dispatch.transition",
            "a handle is attached this way only to a run recorded as dispatched "
            "without one; nothing was changed",
        )
    if len(record.history) + 2 > OPEN_EVENTS:
        raise refusal(
            "dispatch.history_full",
            f"this run holds {len(record.history)} events, and attaching a "
            "handle takes two; record its end instead (failed, or returned by "
            "'result'); nothing was changed",
        )
    unknown = _advance(record, "ambiguous", at=at, note=HANDLE_RECOVERY_NOTE)
    return _advance(
        unknown,
        "dispatched",
        at=at,
        handle=handle,
        note=note,
        reported_model=reported_model,
        reported_effort=reported_effort,
    )


def under_r12(result: Result) -> Result:
    """``result`` as owner decision R12 has every new return recorded.

    For a caller that decides a result before the record is written (the
    coordinated protocol), so that what it shows is what :func:`returned` keeps.
    """
    return _under_r12(result)


def _under_r12(result: Result) -> Result:
    """``result`` as a new return may record it under owner decision R12."""
    reasons = result.reasons
    if request_verified(result):
        pass
    elif result.request.startswith("CHANGED"):
        if not reasons:
            reasons = (
                (
                    "the approved request changed after the launch (the check "
                    f"found: {result.request}), so what the reviewer read is not "
                    "established as the approved request"
                ),
            )
    elif not request_inconclusive(result):
        reasons = (*reasons, inconclusive_request_reason(result.request))
    outcome: Literal["matched", "mismatched"] = (
        "mismatched" if reasons else result.outcome
    )
    if outcome == result.outcome and reasons == result.reasons:
        return result
    return replace(result, outcome=outcome, reasons=reasons)


def _backed(record: Record, result: Result) -> Result:
    """``result`` with only the request check the record can back and keep.

    A caller's ``verified`` request check is kept only for a run whose bundle was
    captured with its launch (version 4, ``bundle_at_launch``): only that bundle
    is shown to be the one the reviewer was pointed to. A record of version 1 or
    2 cannot store a request check at all, so whatever check is given is not
    kept: the record keeps ``not recorded`` in memory too, and the check found is
    said in the reason that :func:`_under_r12` adds, which is stored. So a new
    return is never presented as a verified match that a reread would show
    otherwise (adversarial T-7).
    """
    check = result.request
    if request_verified(result) and not (
        record.version >= LAUNCH_SCHEMA_VERSION and record.bundle_at_launch
    ):
        check = (
            "NOT VERIFIED: a verification was given for a run whose bundle was not "
            "captured with its launch, so nothing shows that the verified bundle "
            "is the one the reviewer read, and it is not relied on"
        )
    if record.version >= BUNDLE_SCHEMA_VERSION:
        return replace(result, request=check)
    if not check.startswith("NOT VERIFIED"):
        check = (
            f"NOT VERIFIED: a record of schema version {record.version} keeps no "
            "request check, so the approved request is not established as the one "
            "the reviewer read"
        )
    reasons = result.reasons
    if not request_inconclusive(result):
        reasons = (*reasons, inconclusive_request_reason(check))
    return replace(result, reasons=reasons, request=NO_REQUEST_CHECK)


def returned(
    record: Record,
    result: Result,
    *,
    at: str,
    reported_model: str | None = None,
    reported_effort: str | None = None,
    observation: Observation | None = None,
    coordinated: Coordinated | None = None,
) -> Record:
    """The record after a report came back, with the result of the check.

    What the runtime reported of the model and the effort is recorded only if it
    reported it; nothing is taken from the request.

    Owner decision R12 is applied here, in the one writer of every new result,
    and not only by the command that calls it (adversarial T-5): a result whose
    request check is not ``verified`` (``NOT VERIFIED``, or not recorded at all)
    and that does not already say why is given the ``INCONCLUSIVE request check``
    reason, so a new result is never a plain ``matched`` without a verified
    request. ``CHANGED`` keeps its own reason, which its caller gives, and is
    given one if it has none. A result with any reason is ``mismatched``. Records already written are read as they
    were written (:func:`parse_record`), never through here.

    A coordinated run is recorded as returned only with its section
    (:func:`fence`), which holds the completion evidence and the structured
    verdict; the same rule R12 applies to its request check.
    """
    fence(record, coordinated)
    if record.state not in ("dispatched", "ambiguous"):
        raise refusal(
            "dispatch.transition",
            f"a report belongs to a run that was dispatched, not to one in the "
            f"state {record.state}; if it was launched, record that first",
        )
    result = _under_r12(_backed(record, result))
    done = _advance(
        record,
        "returned",
        at=at,
        note=result.outcome,
        reported_model=reported_model,
        reported_effort=reported_effort,
        observation=observation,
    )
    return replace(
        done,
        result=result,
        coordinated=coordinated if coordinated is not None else done.coordinated,
    )


def next_step(record: Record | None) -> Step:
    """What a repeated or resumed action does: it never launches a second run.

    A coordinated run that may still be active is never waited for: only the
    adapter that owned its process could record its completion, so once that
    adapter is gone the run is reconciled on independent evidence, and the model
    call is never resumed to find out whether it ended.
    """
    if record is None or record.state == "prepared":
        return "launch"
    if record.state in ("returned", "failed"):
        return "report"
    if (
        record.state == "dispatched"
        and record.handle is not None
        and record.coordinated is None
    ):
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
_OUTCOME = (
    r"(?:approved?|accept(?:ed)?|changes[ _-](?:required|requested)|reject(?:ed)?|"
    r"pass(?:ed)?|fail(?:ed)?|blocked|ready|not[ _-]ready|no[ _-]findings|clean)"
)
# The outcomes whose opposite in the same statement is a contradiction. The weak
# ones (ready, clean, no findings) also occur as ordinary description.
_POSITIVE = re.compile(r"\b(?:approved?|accept(?:ed)?|pass(?:ed)?)\b", re.IGNORECASE)
_NEGATIVE = re.compile(
    r"\b(?:changes[ _-](?:required|requested)|reject(?:ed)?|fail(?:ed)?|blocked|"
    r"not[ _-]ready)\b",
    re.IGNORECASE,
)
_WORD_VERDICT = re.compile(r"\bverdict\b", re.IGNORECASE)
_ANY_OUTCOME = re.compile(rf"\b{_OUTCOME}\b", re.IGNORECASE)
_SEPARATORS = r"[\s:*_`>=-]*"
# The verdict word must be followed directly by its outcome ("Verdict: pass",
# "my verdict is **changes required**", "verdict for the candidate: fail"), so an
# outcome word that merely occurs later in the same line is not a statement.
_ABOUT_WHAT = (
    r"(?:(?:of|for|on)\s+(?:the\s+|this\s+)?"
    rf"(?:review|candidate|change|commit|tree|work|diff|package)\b{_SEPARATORS})?"
)
_STATEMENT = re.compile(
    rf"{_SEPARATORS}{_ABOUT_WHAT}"
    rf"(?:(?P<copula>is|was)\b{_SEPARATORS})?"
    rf"(?P<outcome>{_OUTCOME})\b",
    re.IGNORECASE,
)
# "The verdict is (not) ready" can say that the verdict itself is (not) finished
# rather than that the candidate is (not) ready, so with the copula these two
# outcomes are not read as a verdict; "Verdict: not ready" is (review F-3).
_READINESS = re.compile(r"(?:not[ _-])?ready", re.IGNORECASE)
# What makes a positive outcome provisional or conditional (review T-5): a
# qualifier before the word verdict in its clause ("Preliminary verdict: pass")
# or after the outcome in its clause ("Verdict: pass, pending verification",
# "pass, conditional on the remaining check succeeding"). A negative outcome so
# qualified still says that the candidate is not ready now ("Verdict: not ready
# until F-1 is fixed", "changes required, pending fixes"), so it stays a verdict.
_PROVISIONAL = re.compile(
    r"\b(?:preliminary|provisional(?:ly)?|tentative(?:ly)?|interim|initial|draft|"
    r"partial|conditional(?:ly)?)\b",
    re.IGNORECASE,
)
_CONDITIONAL = re.compile(
    r"\b(?:pending|conditional(?:ly)?|conditioned|contingent|provided|providing|"
    r"subject\s+to|assuming|if|once|until|unless|await(?:ed|ing|s)?|"
    r"provisional(?:ly)?|tentative(?:ly)?|preliminary|(?:so|as)\s+long\s+as)\b",
    re.IGNORECASE,
)
_NEGATION = re.compile(
    r"\b(?:no|not|neither|nor|never|cannot|unable|without|withh[eo]ld(?:ing|s)?|"
    r"undetermined|undecided|unknown|pending)\b|n[\u2019']t\b",
    re.IGNORECASE,
)
# What directly follows an outcome and takes it back ("pass is not asserted").
_TAKEN_BACK = re.compile(
    r"\W*(?:(?:is|are|was|were|has|have|does|do|did|can|could)\s+)?"
    r"(?:not|never|n[\u2019']t)\b",
    re.IGNORECASE,
)
_CLAUSE_END = re.compile(r"[.;!?|\n]|\s[-\u2013\u2014]\s|\s[-\u2013\u2014]{2}\s")
_HEADING_ONLY = re.compile(r"^[\s#*_`>:-]*verdict[\s*_`:-]*$", re.IGNORECASE)
# What a reviewer says when it could not do the review at all. A screen for the
# usual wordings, not a parser: a report that says this is never a verdict.
_NOT_PERFORMED = re.compile(
    r"(?:\breview\W+(?:\w+\W+){0,2}?"
    r"(?:could not|cannot|can't|was not|were not|is not|did not|has not)\W+"
    r"(?:be\W+|been\W+)?(?:performed|completed|conducted|done)\b)"
    r"|(?:\b(?:could not|cannot|can't|unable to|failed to|not able to)\W+"
    r"(?:\w+\W+){0,3}?(?:perform|complete|conduct|carry out)\W+(?:\w+\W+){0,2}?"
    r"review\b)"
    r"|(?:\b(?:bundle|manifest)\W+(?:\w+\W+){0,3}?"
    r"(?:failed|mismatch(?:ed)?|does not match|did not match)\b)"
    r"|(?:\bsha-?256\W+(?:\w+\W+){0,2}?(?:mismatch(?:ed)?|does not match)\b)"
    r"|(?:\bnot performed\b)",
    re.IGNORECASE,
)

# How many reasons of one kind a result lists. A permitted report can repeat a
# statement thousands of times, and every reason is kept in the record: the
# reasons stay bounded, so a completed run always fits its record, and the count
# of the reasons left out is stated.
MAX_LISTED_REASONS = 20


class _Capped:
    """Distinct reasons in the order found, at most :data:`MAX_LISTED_REASONS`."""

    def __init__(self, more: str) -> None:
        self._more = more
        self._seen: set[str] = set()
        self._listed: list[str] = []

    def add(self, reason: str) -> None:
        if reason not in self._seen:
            self._seen.add(reason)
            if len(self._listed) < MAX_LISTED_REASONS:
                self._listed.append(reason)

    def __bool__(self) -> bool:
        return bool(self._seen)

    def items(self) -> list[str]:
        left = len(self._seen) - len(self._listed)
        if left:
            return [*self._listed, f"... and {left} {self._more}, not listed"]
        return list(self._listed)


# What may stand between the word candidate or tree and the id it names: labels,
# punctuation and the few words of a statement of what was reviewed ("the
# reviewed tree was ID", "tree under review: ID", "candidate actually checked:
# ID"). Words and separators share no character, so a long run is matched in one
# pass.
_DIRECTLY_NAMED = re.compile(
    r"(?:[\s:*_`'\"()=|-]|\b(?:commit|object|id|sha|sha-?1|hash|revision|is|was|"
    r"reviewed|inspected|examined|checked|actually|used|under|review)\b)*"
    r"(?<![0-9A-Za-z])(?P<id>[0-9a-f]{12,64})(?![0-9A-Za-z])",
    re.IGNORECASE,
)


# The comparison's own wording, as the regular request prints it and a reviewer
# may repeat it: "Comparison basis: merge-base, merge base of the base and the
# candidate: commit ID, tree ID", or "exact, the base commit itself" in its
# place. It names the basis commit and tree, and says candidate only as the other
# end of the comparison, so inside it the ids are read in the roles of the basis.
# Only that clause, word for word up to the tree's id, is the basis wording: a
# statement of what was reviewed is never part of it, even after a basis label on
# the same line ("Comparison basis: merge-base, reviewed tree: ID", "using the
# comparison basis, the reviewed tree was ID").
#
# No two neighbouring parts of the pattern can match the same characters: each
# separator is one character class, and a word or a comma stands between two of
# them. A long run of separators that is not followed by the rest of the clause
# is therefore given up in time proportional to its length, and not to its
# square (review F-1, adversarial T-6).
_GAP = r"[\s:*_`,]*"
_ID = r"(?<![0-9A-Za-z])[0-9a-f]{12,64}(?![0-9A-Za-z])"
_BASIS_CLAUSE = re.compile(
    rf"\b(?:comparison[\s_-]+)?basis{_GAP}"
    rf"(?:(?:merge[\s_-]?base|exact)\b{_GAP})?"
    r"(?:(?:merge\s+base\s+of\s+the\s+base\s+and\s+the\s+candidate|"
    rf"the\s+base\s+commit\s+itself|merge[\s_-]?base)\b{_GAP})?"
    rf"commit[\s:`]*{_ID}`?\s*,\s*tree[\s:`]*{_ID}",
    re.IGNORECASE,
)
# A label that says the id after the word tree is the tree of the comparison's
# basis, not the tree that was reviewed: "Basis tree: ID", "Merge base tree: ID",
# "Comparison basis tree ID". It is read in the few characters directly before
# the word, so it never reaches back to an earlier statement on the line.
_BASIS_LABEL = re.compile(r"\b(?:basis|merge[\s_-]?base)[\s*_`|-]*\Z", re.IGNORECASE)
# "Base tree: ID" is the basis tree only when the basis is the base itself.
_BASE_LABEL = re.compile(r"\bbase[\s*_`|-]*\Z", re.IGNORECASE)
_LABEL_WINDOW = 40
# A label directly before the word candidate or tree that says the id after it
# is not what the reviewer says it reviewed: what was expected, requested or
# targeted, or what it was not ("Expected candidate: ID", "not the candidate
# tree ID", "the requested tree ID", "| Expected | Candidate | ID |"). Such a
# mention is no evidence of the reviewed candidate or tree, also when its id is
# the right one (review F-3, adversarial T-2).
_NOT_AFFIRMING = (
    r"expected|requested|request(?:'s|\u2019s)?|target(?:ed)?|intended|supposed|"
    r"assigned|specified|claimed|asked|planned|should|would|not|no|never|without|"
    r"instead\s+of|rather\s+than|other\s+than|except|unlike|versus|vs|wrong|"
    r"different|unrelated|another|previous|earlier|old|former|"
    # What is hypothetical, or only an example or a form to fill in (adversarial
    # T-2 of run 20261202T135009Z-262ab7c2): "Example candidate: ID", "the
    # template tree ID", "if the reviewed tree were ID".
    r"if|whether|could|might|suppose|supposing|assume|assuming|assumed|presumed|"
    r"hypothetical(?:ly)?|imagine|example|sample|template|placeholder|unconfirmed|"
    r"unverified"
)
_NOT_AFFIRMED = re.compile(
    rf"\b(?:{_NOT_AFFIRMING})(?:\s+(?:the|a|an|this|that|its))?"
    r"(?:\s+(?:candidate|candidate's|reviewed|review|commit))?[\s*_`|:()-]*\Z",
    re.IGNORECASE,
)
_NOT_AFFIRMING_WORD = re.compile(rf"\b(?:{_NOT_AFFIRMING})\b", re.IGNORECASE)
# A clause that is hypothetical or an example before the word it is about ("If I
# had reviewed candidate ID", "For example, the reviewed tree is ID", "Suppose
# the verdict: pass"): nothing in it is what the reviewer says it did. Found once
# per line and looked up by bisection, so a long clause is read once.
_HYPOTHETICAL = re.compile(
    r"\b(?:if|whether|would|could|might|suppose|supposing|assume|assuming|"
    r"hypothetical(?:ly)?|imagine|example|e\.g|sample|template|placeholder)\b",
    re.IGNORECASE,
)
# Quotation marks on one line: a statement inside a pair of them is quoted.
_QUOTE_MARK = re.compile(r"[\"“”]")
# The opening or closing line of a fenced block, at any indentation.
_FENCE = re.compile(r"[ \t]*(?P<fence>`{3,}|~{3,})")
# A statement of what was reviewed directly before the word ("Reviewed tree:
# ID", "the inspected candidate ID"). It puts the id in the reviewed role even
# after a basis label earlier on the line; negated, it is no evidence.
_REVIEWED_LABEL = re.compile(
    r"(?P<negated>\b(?:not|never)\s+|n[\u2019']t\s+)?"
    r"\b(?:reviewed|inspected|examined|audited|assessed|evaluated|checked)"
    r"(?:\s+(?:the|this))?[\s*_`|:-]*\Z",
    re.IGNORECASE,
)
# The label a line opens with: the first cell of a table row ("| Basis | Tree |
# ID |"), or the words before the first colon ("Merge base: commit ID, tree
# ID"). It gives the role of every id on the line that has no label of its own
# directly before its word, so a row or a line about the basis or the base does
# not name the reviewed tree, even when the basis and the candidate share it.
# It is read by :func:`_line_label` with one scan, not with a pattern.
_BASIS_WORD = re.compile(r"\b(?:basis|merge[\s_-]?base)\b", re.IGNORECASE)
# Where a colon label stops reaching: the next label or the end of its clause.
_FIELD_END = re.compile(r"[:.;!?]")
# The word candidate directly before the word tree: the candidate's own label,
# which an opening label of the line never overrides ("Comparison basis:
# merge-base, candidate tree ID" names the candidate tree, review T-3).
_CANDIDATE_LABEL = re.compile(r"\bcandidate(?:'s|\u2019s)?[\s*_`|-]*\Z", re.IGNORECASE)
# What the report says it reviewed when it names an id without the word
# candidate or tree: "Reviewed commit: ID", "I inspected revision ID", "the
# commit actually examined was ID". Such an id must be the prepared candidate
# commit or tree; any other contradicts the expected ids, wherever they are
# (adversarial T-2). The words between are a closed list, and words and
# separators share no character, so a long run is given up in linear time.
_REVIEWED_ID = re.compile(
    r"(?P<negated>\b(?:not|never)\s+|n[\u2019']t\s+)?"
    r"\b(?P<word>reviewed|inspected|examined|audited|assessed|evaluated|"
    r"under\s+review)\b"
    r"(?:[\s:*_`'\"(=|,-]|\b(?:the|this|that|commit|revision|head|snapshot|"
    r"checkout|object|id|sha|sha-?1|hash|at|is|was|actually|base|basis|merge|"
    r"parent)\b)*"
    r"(?<![0-9A-Za-z])(?P<id>[0-9a-f]{12,64})(?![0-9A-Za-z])",
    re.IGNORECASE,
)
# The kind of object a statement of what was reviewed names, read in its own
# words: before the reviewed word in its clause ("Commit reviewed: ID", "Tree
# under review: ID") and between the word and the id ("Reviewed commit: ID").
# The role comes from these words and never from the id's value (review F-2 of
# run 20261202T135009Z-262ab7c2): "Reviewed commit: TREE-ID" names a tree as the
# reviewed commit, and is a contradiction, not evidence of the tree.
_TYPED_COMMIT = re.compile(
    r"\b(?:commit|revision|head|snapshot|checkout|candidate)\b", re.IGNORECASE
)
_TYPED_TREE = re.compile(r"\btree\b", re.IGNORECASE)
_TYPED_BASE = re.compile(r"\b(?:base|basis|merge[\s_-]?base|parent)\b", re.IGNORECASE)
# Where the words before a reviewed word stop reaching back: the start of its
# clause or field.
_CLAUSE_MARK = re.compile(r"[.;!?|,]")


def _typed(words: str) -> str | None:
    """The one role the words name (``commit``, ``tree`` or ``base``), if one.

    Words that name two roles, or none, give no role: the statement is then
    untyped and is evidence of nothing, whatever its id (review F-2).
    """
    found = set()
    base = _TYPED_BASE.search(words) is not None
    if base:
        found.add("base")
    if _TYPED_TREE.search(words):
        found.add("tree")
    commit = _TYPED_COMMIT.search(words)
    if commit is not None and not (base and commit.group().lower() == "commit"):
        # "base commit" names the base, which is a commit: one role.
        found.add("commit")
    return found.pop() if len(found) == 1 else None


@dataclass(frozen=True)
class _LineLabel:
    """The opening label of a line and how far it reaches.

    ``role`` is ``basis`` (the ids are read in the basis's roles) or ``none``
    (they are no evidence either way). In a table row the first cell labels the
    whole row; after a colon the label reaches up to the next colon, so in "Base:
    ID, Candidate: ID" the second field has its own label. ``stop`` is where that
    next colon or the end of the clause is, found once for the line, so a line
    with many fields is read once (review F-4).
    """

    role: str
    end: int
    table: bool
    stop: int

    def covers(self, position: int) -> bool:
        return self.table or position <= self.stop


_LEADING = frozenset("#>*_`|-")
_LABEL_END = re.compile(r"[:|]")


def _line_label(line: str, basis: str) -> _LineLabel | None:
    """The role a line's opening label gives its ids, if any.

    The label is what follows the leading marks and spaces of the line up to the
    first colon or vertical bar, and at most 60 characters without the space
    before that mark. It is found by one scan from the start of the line and not
    by a pattern that can try every split of a long run of leading spaces, so a
    heavily indented line is read in time proportional to its length
    (adversarial T-3 of run 20261202T135009Z-262ab7c2).
    """
    start = 0
    while start < len(line) and (line[start].isspace() or line[start] in _LEADING):
        start += 1
    mark = _LABEL_END.search(line, start)
    if mark is None:
        return None
    label = line[start : mark.start()].rstrip()
    if not 1 <= len(label) <= 60 or "\n" in label:
        return None
    if _BASIS_WORD.search(label) or (
        basis == "exact" and _BASE_LABEL.search(label + " ")
    ):
        role = "basis"
    elif _NOT_AFFIRMING_WORD.search(label):
        role = "none"
    else:
        return None
    end = mark.end()
    stop = _FIELD_END.search(line, end)
    return _LineLabel(
        role,
        end,
        line.lstrip().startswith("|"),
        stop.start() if stop is not None else len(line),
    )


def _quoted_lines(lines: Sequence[str]) -> list[bool]:
    """Which lines are quoted: a fenced block with its fences, or a block quote.

    Nothing on a quoted line is what the reviewer says it did or concluded: it
    can be a template, the request or an earlier report quoted back (adversarial
    T-2 of run 20261202T135009Z-262ab7c2). A fence that is never closed quotes
    the rest of the report.
    """
    quoted: list[bool] = []
    fence = ""
    for line in lines:
        found = _FENCE.match(line)
        if fence:
            quoted.append(True)
            if (
                found is not None
                and found.group("fence")[0] == fence[0]
                and len(found.group("fence")) >= len(fence)
                and not line[found.end() :].strip()
            ):
                fence = ""
            continue
        if found is not None:
            fence = found.group("fence")
            quoted.append(True)
            continue
        quoted.append(line.lstrip().startswith(">"))
    return quoted


class _Line:
    """What one line holds, each part found once and looked up by bisection.

    The quotation-mark spans, the clause starts and the hypothetical words of a
    line are found by one scan each, so a line with many mentions is read in
    time proportional to its length.
    """

    def __init__(self, line: str) -> None:
        self.line = line
        marks = [m.start() for m in _QUOTE_MARK.finditer(line)]
        pairs = list(zip(marks[0::2], marks[1::2], strict=False))
        self._quote_starts = [start for start, _ in pairs]
        self._quote_ends = [end for _, end in pairs]
        self._clauses = [m.end() for m in _CLAUSE_END.finditer(line)]
        self._hypothetical = [m.start() for m in _HYPOTHETICAL.finditer(line)]

    def quoted(self, position: int) -> bool:
        """Whether ``position`` lies between a pair of quotation marks."""
        index = bisect.bisect_right(self._quote_starts, position) - 1
        return index >= 0 and position < self._quote_ends[index]

    def clause_start(self, position: int) -> int:
        index = bisect.bisect_right(self._clauses, position)
        return self._clauses[index - 1] if index else 0

    def hypothetical(self, position: int) -> bool:
        """Whether a hypothetical word stands in the clause before ``position``."""
        left = self.clause_start(position)
        index = bisect.bisect_left(self._hypothetical, left)
        return index < len(self._hypothetical) and self._hypothetical[index] < position

    def not_affirmed(self, position: int) -> bool:
        """Whether the statement at ``position`` is quoted, hypothetical, or
        directly after a label that does not affirm it (expected, requested,
        not, an example)."""
        if self.quoted(position) or self.hypothetical(position):
            return True
        before = self.line[max(0, position - _LABEL_WINDOW) : position]
        return _NOT_AFFIRMED.search(before) is not None

    def words_before(self, position: int) -> str:
        """The words of the clause or field before ``position``, in a window."""
        before = self.line[max(0, position - _LABEL_WINDOW) : position]
        cuts = [m.end() for m in _CLAUSE_MARK.finditer(before)]
        return before[cuts[-1] :] if cuts else before


class _Spans:
    """The comparison-basis clauses of one line, found once, in order."""

    def __init__(self, line: str) -> None:
        spans = [m.span() for m in _BASIS_CLAUSE.finditer(line)]
        self._starts = [start for start, _ in spans]
        self._ends = [end for _, end in spans]

    def holds(self, occurrence: re.Match[str]) -> bool:
        """Whether ``occurrence`` lies inside one of the clauses.

        The clauses do not overlap and are in order, so the one clause that can
        hold it is found by bisection: a line with many clauses and many
        mentions is read in time proportional to its length.
        """
        index = bisect.bisect_right(self._starts, occurrence.start()) - 1
        return index >= 0 and occurrence.end() <= self._ends[index]


def _basis_labelled(line: str, start: int, basis: str) -> bool:
    """Whether the word tree at ``start`` is labelled as the basis's tree."""
    before = line[max(0, start - _LABEL_WINDOW) : start]
    if _BASIS_LABEL.search(before):
        return True
    return basis == "exact" and _BASE_LABEL.search(before) is not None


def _id_name(token: str, prepared: Prepared) -> str | None:
    """What a known id of the comparison is, or ``None`` for an unknown one."""
    key = prepared.key
    for full, name in (
        (key.candidate_commit, "the candidate commit"),
        (key.candidate_tree, "the candidate tree"),
        (key.base_commit, "the base commit"),
        (prepared.basis_commit, "the basis commit"),
        (prepared.basis_tree, "the tree of the comparison's basis"),
        (key.package_revision, "the package revision"),
        (key.request_sha256, "the request's digest"),
    ):
        if full.startswith(token):
            return name
    return None


@dataclass(frozen=True)
class _Roles:
    """What the report says it reviewed, read role by role (:func:`_roles`)."""

    wrong: list[str]
    candidate_named: bool
    tree_named: bool


def _roles(report: str, prepared: Prepared) -> _Roles:
    """The ids the report names in a role, each read in its role first.

    The id that directly follows the word candidate or tree ("candidate commit:
    ID", "Reviewed tree: ID", "| Candidate tree | ID |") is in the role of that
    word, and the role is decided before the id is compared with anything (review
    F-1). Two statements put it in a role of the basis instead: the
    comparison-basis clause the request itself prints (:data:`_BASIS_CLAUSE`),
    and the word tree directly after a basis label ("Basis tree: ID", "Merge base
    tree: ID", review F-2); there it must be the basis commit or basis tree.
    Otherwise it is in the role of the reviewed candidate or tree, and must be
    the prepared candidate commit or candidate tree, whatever the right ids
    elsewhere say (review T-3).

    Whether a statement affirms what was reviewed is decided first, and before
    its id is compared (review F-2 and adversarial T-2 of run
    20261202T135009Z-262ab7c2). A quoted line (a fenced block or a block quote,
    :func:`_quoted_lines`) and a statement between quotation marks are no
    evidence and no contradiction. Then the labels are read in this order: a
    label that says what was expected, requested, not reviewed, hypothetical or
    an example, directly before the word or before a statement of what was
    reviewed ("Expected candidate: ID", "Expected reviewed tree: ID", "If the
    reviewed tree were ID", "not the candidate tree ID"), or a hypothetical word
    earlier in its clause, makes the mention no evidence at all; a statement of
    what was reviewed directly before the word ("Reviewed tree: ID") gives the
    reviewed role, and negated ("not reviewed") none; and the label a line or a
    table row opens with (:func:`_line_label`) gives its role to ids without a
    label of their own, so "| Basis | Tree | ID |" and "Merge base: commit ID,
    tree ID" are about the basis (review F-3, adversarial T-2).

    An id named after "reviewed", "inspected", "examined" or "under review"
    without the word candidate or tree takes its role from its own words and
    never from its value (:func:`_typed`): typed as a commit ("Reviewed commit:
    ID", "Commit reviewed: ID") it must be the prepared candidate commit, which
    it then affirms; typed as the base, the basis or a parent it is a statement
    that something other than the candidate was reviewed; untyped ("I reviewed
    ID") it affirms neither role, and an id that is neither the candidate commit
    nor its tree contradicts the expected ids. A qualified one ("Expected
    reviewed commit: ID") is no evidence. Any contradiction makes the report
    inconclusive.

    The affirmative evidence the check needs is an id in the role of the
    reviewed candidate that is the prepared candidate commit, and one in the
    role of the reviewed tree that is the prepared candidate tree. The right id
    on a line about the basis ("Basis tree: CANDIDATE-TREE"), or merely on a line
    that says tree, is not that evidence (review F-1, adversarial T-4). A line
    that names the base beside the candidate ("the candidate differs from ID")
    names nothing in a role, and an id that is not of the comparison is listed by
    the scan of :func:`check_report`. Each line is read once, with its clauses,
    quotation marks, hypothetical words and opening label (with the end of its
    field) found once and only for a line that names an id in a role, and the
    label before a word is read in a window of fixed size (review F-4,
    adversarial T-3).
    """
    key = prepared.key
    found = _Capped("further statements that name an id in another role")
    candidate_named = tree_named = False
    lines = report.splitlines()
    for line, quoted in zip(lines, _quoted_lines(lines), strict=True):
        if quoted:
            # A template, the request or an earlier report quoted back: no
            # evidence of what was reviewed, and no contradiction either.
            continue
        spans: _Spans | None = None
        label: _LineLabel | Literal[False] | None = False
        facts: _Line | None = None
        for reviewed in _REVIEWED_ID.finditer(line):
            if reviewed.group("negated"):
                continue
            if facts is None:
                facts = _Line(line)
            at = reviewed.start("word")
            if label is False:
                label = _line_label(line, prepared.basis)
            if facts.not_affirmed(at) or (
                label is not None and label.role == "none" and label.covers(at)
            ):
                # "Expected reviewed commit: ID", a quoted or hypothetical one:
                # what was expected is no statement of what was reviewed.
                continue
            token = reviewed.group("id")
            typed = _typed(
                facts.words_before(at)
                + " "
                + line[reviewed.end("word") : reviewed.start("id")]
            )
            if typed == "tree":
                continue  # the word tree is read below, in its own role
            if typed == "base":
                # A statement that the base, the basis or a parent was what was
                # reviewed ("The commit reviewed was the base commit ID"): the
                # report is about another object than the candidate, whatever
                # the id (adversarial T-2 of run 20261202T135009Z-262ab7c2).
                found.add(
                    f"the report says that what it reviewed was the base, the basis "
                    f"or a parent ({token[:12]}, which is "
                    + (
                        _id_name(token, prepared)
                        or "not an id of the prepared comparison"
                    )
                    + "), not the prepared candidate: it may be about another "
                    "object, and the expected ids elsewhere in it do not change that"
                )
                continue
            if typed == "commit" and key.candidate_commit.startswith(token):
                candidate_named = True
                continue
            if typed is None and (
                key.candidate_commit.startswith(token)
                or key.candidate_tree.startswith(token)
            ):
                # Consistent, but it does not say which object it is: no
                # evidence of either role, which is read from its own words.
                continue
            what = _id_name(token, prepared) or "not an id of the prepared comparison"
            role_text = (
                "the reviewed commit" if typed == "commit" else "what it reviewed"
            )
            found.add(
                f"the report says that it reviewed {token[:12]}, which is {what}, "
                f"as {role_text}, and not the prepared candidate commit: it may be "
                "about another object, and the expected ids elsewhere in it do not "
                "change that"
            )
        for occurrence in _ABOUT.finditer(line):
            named = _DIRECTLY_NAMED.match(line, occurrence.end())
            if named is None:
                continue
            token = named.group("id")
            tree = occurrence.group().lower() == "tree"
            if spans is None:
                spans = _Spans(line)
            if facts is None:
                facts = _Line(line)
            if facts.quoted(occurrence.start()):
                continue  # quoted on the line: no evidence, no contradiction
            before = line[
                max(0, occurrence.start() - _LABEL_WINDOW) : occurrence.start()
            ]
            stated = _REVIEWED_LABEL.search(before)
            if label is False:
                label = _line_label(line, prepared.basis)
            role: str
            if spans.holds(occurrence) or (
                tree and _basis_labelled(line, occurrence.start(), prepared.basis)
            ):
                role = "basis"
            elif facts.not_affirmed(occurrence.start()):
                # Expected, requested, negated, hypothetical or quoted, read
                # before a statement of what was reviewed, so "Expected reviewed
                # tree: ID" is what was expected (review F-2).
                role = "none"
            elif stated is not None:
                role = "none" if stated.group("negated") else "reviewed"
            elif (
                label is not None
                and (
                    label.role == "none"
                    or (tree and not _CANDIDATE_LABEL.search(before))
                )
                and label.covers(occurrence.start())
            ):
                role = label.role
            else:
                role = "reviewed"
            if role == "none":
                # Expected, requested or negated: no evidence of what was
                # reviewed, whatever its id (review F-3, adversarial T-2).
                continue
            if role == "basis":
                role, expected = (
                    ("basis tree", prepared.basis_tree)
                    if tree
                    else ("basis commit", prepared.basis_commit)
                )
            elif tree:
                role, expected = "tree", key.candidate_tree
            else:
                role, expected = "candidate", key.candidate_commit
            if expected.startswith(token):
                if role == "tree":
                    tree_named = True
                elif role == "candidate":
                    candidate_named = True
                continue
            name = _id_name(token, prepared)
            if name is None:
                continue
            found.add(
                f"the report presents {token[:12]}, which is {name}, as the {role}, "
                f"and not the prepared {role}: it may be about another commit, and "
                "ids elsewhere in it do not change that"
            )
    return _Roles(found.items(), candidate_named, tree_named)


# A label directly before the word verdict that says it is not the reviewer's
# own: "Expected verdict: pass", "the requested verdict", "Earlier verdict:
# fail", "Example verdict: pass" (adversarial T-2 of run 20261202T135009Z-262ab7c2).
_NOT_AFFIRMED_VERDICT = re.compile(
    rf"\b(?:{_NOT_AFFIRMING})(?:\s+(?:the|a|an|this|that|its|my|our|your|their))?"
    r"(?:\s+(?:final|overall|review|reviewer's|reviewer\u2019s))?[\s*_`|:()-]*\Z",
    re.IGNORECASE,
)


def _verdict_lines(report: str) -> list[str]:
    """The lines to read for verdict statements, a bare heading joined to its text.

    The next line that is not blank is found by one pass from the end, so a
    report of many bare headings is read in time proportional to its length.
    """
    lines = report.splitlines()
    following = [""] * len(lines)
    after = ""
    for index in range(len(lines) - 1, -1, -1):
        following[index] = after
        if lines[index].strip():
            after = lines[index].strip()
    return [
        f"verdict: {following[index]}" if _HEADING_ONLY.match(line) else line
        for index, line in enumerate(lines)
    ]


# What takes a statement back or puts another in its place. The narrow set is read
# in any clause that also refers back to a verdict or an outcome; the wide set is
# read in a clause that has the word verdict itself ("verdict revised to fail").
_WITHDRAWN_NARROW = (
    r"withdr(?:aw|aws|awing|awn|ew)|retract(?:s|ed|ing)?|rescind(?:s|ed|ing)?|"
    r"revok(?:e|es|ed|ing)|supersed(?:e|es|ed|ing)|disregard(?:s|ed|ing)?|"
    r"ignore\s+(?:the\s+)?(?:above|previous|earlier|preceding|prior)"
)
_WITHDRAWAL = re.compile(rf"\b(?:{_WITHDRAWN_NARROW})\b", re.IGNORECASE)
_WITHDRAWAL_WIDE = re.compile(
    rf"\b(?:{_WITHDRAWN_NARROW}|void(?:ed|s)?|no\s+longer|revis(?:e|es|ed|ing)|"
    r"amend(?:s|ed|ing)?|"
    r"overrid(?:e|es|den|ing)|overrul(?:e|es|ed|ing)|correction|"
    r"reconsider(?:s|ed|ing)?|chang(?:ed|ing)|revers(?:e|es|ed|ing)|instead)\b",
    re.IGNORECASE,
)
_REFERS_BACK = re.compile(
    rf"\b(?:verdict|above|previous|earlier|preceding|prior|former|conclusion|"
    rf"assessment|decision|statement|{_OUTCOME[3:-1]})\b",
    re.IGNORECASE,
)
# What directly follows the word verdict and says there is none to give, or none
# yet: "verdict withheld", "the final verdict is still pending", "final verdict:
# awaiting the second check", "verdict to be determined", "the verdict has yet to
# be given", and the same after the auxiliary verbs and sentence adverbs that
# commonly stand between ("The final verdict is therefore withheld", "The final
# verdict will remain pending", "the verdict must, for now, be deferred"). It is
# read as what is said of the verdict itself, directly after the word and those
# few words, so words that describe something else later in the clause ("this
# verdict leaves two issues open") do not withhold a verdict (review F-3).
# The words between are a closed list of at most six, and words and separators
# share no character, so a long run is given up in time proportional to it.
_BETWEEN = (
    r"(?:is|was|are|were|be|been|being|will|would|shall|should|must|may|might|"
    r"can|could|has|have|had|remains?|remained|stays?|stayed|left|kept|therefore|"
    r"thus|hence|accordingly|consequently|so|still|yet|currently|now|hereby|also|"
    r"again|effectively|necessarily|formally|explicitly|deliberately|temporarily|"
    r"for\s+now|as\s+yet|at\s+(?:this|that)\s+(?:point|stage|time)|"
    r"for\s+the\s+(?:time\s+being|moment))"
)
_NO_VERDICT_AFTER = re.compile(
    rf"{_SEPARATORS}{_ABOUT_WHAT}"
    r"(?:(?:(?:has|have|is)\s+yet\s+to\s+be)\b"
    rf"|(?:{_BETWEEN}\b[\s:*_`>=,-]*){{0,6}}"
    r"(?:withh[eo]ld|withheld|withdrawn|retracted|rescinded|revoked|superseded|"
    r"not|unknown|undetermined|unclear|pending|open|deferred|postponed|none|n/a|"
    r"tbd|unavailable|unresolved|inconclusive|suspended|outstanding|reserved|"
    r"incomplete|provisional|preliminary|tentative|on\s+hold|held\s+back|"
    r"undecided|unsettled|uncertain|unconfirmed|indeterminate|in\s+doubt|"
    r"in\s+question|under\s+(?:review|consideration|discussion)|to\s+follow|"
    r"await(?:ed|ing|s)?|"
    r"to\s+be\s+(?:determined|decided|confirmed|given|reached|made|issued))\b)",
    re.IGNORECASE,
)


class _Clauses:
    """The clause boundaries of one line, found once, and what each clause holds.

    Every question about a clause is answered from positions found by one scan of
    the line, so a line with many occurrences of the word verdict is read in time
    proportional to its length, not to its length times the occurrences.
    """

    def __init__(self, line: str) -> None:
        self.line = line
        cuts = list(_CLAUSE_END.finditer(line))
        self._ends = [m.end() for m in cuts]
        self._starts = [m.start() for m in cuts]
        self._positive = [m.span() for m in _POSITIVE.finditer(line)]
        self._negative = [m.span() for m in _NEGATIVE.finditer(line)]
        outcomes = [m.start() for m in _ANY_OUTCOME.finditer(line)]
        self._last_outcome = outcomes[-1] if outcomes else -1
        self._provisional = [m.start() for m in _PROVISIONAL.finditer(line)]
        self._conditional = [m.start() for m in _CONDITIONAL.finditer(line)]
        self._facts: dict[tuple[int, int], tuple[bool, int]] = {}

    def around(self, start: int, end: int) -> tuple[int, int]:
        """The clause that holds the span ``start`` to ``end``."""
        index = bisect.bisect_right(self._ends, start)
        left = self._ends[index - 1] if index else 0
        return left, self.stop_after(end)

    def stop_after(self, position: int) -> int:
        """Where the clause that goes on from ``position`` ends."""
        index = bisect.bisect_left(self._starts, position)
        return self._starts[index] if index < len(self._starts) else len(self.line)

    def facts(self, clause: tuple[int, int]) -> tuple[bool, int]:
        """Whether the clause revises a verdict, and where its first negation ends."""
        found = self._facts.get(clause)
        if found is None:
            left, stop = clause
            negation = _NEGATION.search(self.line, left, stop)
            found = (
                _WITHDRAWAL_WIDE.search(self.line, left, stop) is not None,
                negation.end() if negation else len(self.line) + 1,
            )
            self._facts[clause] = found
        return found

    def outcome_after(self, position: int) -> bool:
        return self._last_outcome >= position

    @staticmethod
    def _any(positions: list[int], start: int, stop: int) -> bool:
        index = bisect.bisect_left(positions, start)
        return index < len(positions) and positions[index] < stop

    def qualified(self, left: int, word: int, outcome_end: int, stop: int) -> bool:
        """Whether a provisional word stands before the verdict word in its clause
        (``left`` to ``word``), or a condition after the outcome (to ``stop``)."""
        return self._any(self._provisional, left, word) or self._any(
            self._conditional, outcome_end, stop
        )

    def opposite_between(self, negative: bool, start: int, stop: int) -> bool:
        """Whether an outcome opposite to the stated one lies in ``start``..``stop``."""
        spans = self._positive if negative else self._negative
        index = bisect.bisect_left(spans, (start, -1))
        return index < len(spans) and spans[index][1] <= stop


def _verdict_reasons(report: str) -> list[str]:
    """Why the report does not state one clear verdict; empty if it does.

    A textual check, made on every occurrence of the word verdict in the report,
    several in one line included. A verdict is stated when the word is followed by
    an outcome (pass, fail, approved, rejected, changes required, not ready and
    the like) in the same clause, with no negation before the word and nothing
    that takes the outcome back after it. A complete outcome is read before the
    words that withhold a verdict, so ``Verdict: not ready`` is a negative verdict
    and ``Verdict: not given`` is none. An outcome word elsewhere in the line is
    not a statement, and these are not one either: a negated or withheld verdict
    (``verdict withheld``, ``no verdict``, ``the final verdict is still pending``,
    read directly after the word, so ``this verdict leaves two issues open`` does
    not withhold one), ``the verdict is (not) ready`` (which can say that the
    verdict itself is or is not finished), a positive outcome that is provisional
    or conditional (``Preliminary verdict: pass``, ``Verdict: pass, pending
    verification``; a negative one so qualified stays a verdict), a verdict
    withdrawn, retracted or superseded by a later statement (in its own clause or
    in another), statements that contradict each other, and a verdict that is
    expected, requested, earlier, hypothetical or an example ("Expected verdict:
    pass", "Previous verdict: fail", "For example, verdict: pass"; adversarial
    T-2 of run 20261202T135009Z-262ab7c2). A quoted line or a verdict between
    quotation marks is not read at all. In each of
    these cases, and whenever the text is ambiguous, no verdict is established:
    the check says so, and the report is kept and shown exactly as it was
    returned for the owner to read. Each line is scanned once (:class:`_Clauses`)
    and the reasons are bounded (:class:`_Capped`).
    """
    stated: set[str] = set()
    problems = _Capped("further statements about the verdict")
    lines = _verdict_lines(report)
    for line, quoted in zip(lines, _quoted_lines(report.splitlines()), strict=True):
        if quoted:
            continue  # a verdict quoted back is not the reviewer's statement
        words = list(_WORD_VERDICT.finditer(line))
        if not words:
            continue
        shown = " ".join(line[:400].split())[:80]
        clauses = _Clauses(line)
        facts = _Line(line)
        for word in words:
            if facts.quoted(word.start()):
                continue
            clause = clauses.around(word.start(), word.end())
            revised, negation_end = clauses.facts(clause)
            if negation_end <= word.start():
                problems.add(
                    f"a line about the verdict negates or withholds it ('{shown}'), "
                    "so no verdict is established"
                )
                continue
            if facts.hypothetical(word.start()) or _NOT_AFFIRMED_VERDICT.search(
                line[max(0, word.start() - _LABEL_WINDOW) : word.start()]
            ):
                problems.add(
                    f"a line gives a verdict that is expected, requested, earlier or "
                    f"hypothetical, or an example ('{shown}'), so it is not the "
                    "reviewer's statement and no verdict is established"
                )
                continue
            if revised:
                problems.add(
                    f"a line about the verdict withdraws, revises or replaces it "
                    f"('{shown}'), so no verdict is established"
                )
                continue
            statement = _STATEMENT.match(line, word.end())
            if statement is None:
                if _NO_VERDICT_AFTER.match(line, word.end()):
                    problems.add(
                        f"a line about the verdict says it is withheld, open, "
                        f"pending or not given ('{shown}'), so no verdict is "
                        "established"
                    )
                elif clauses.outcome_after(word.end()):
                    problems.add(
                        f"a line about the verdict names an outcome only after "
                        f"other words ('{shown}'), so it is not read as a "
                        "statement of one"
                    )
                continue
            stop = clauses.stop_after(statement.end())
            outcome = statement.group("outcome")
            negative = _NEGATIVE.fullmatch(outcome) is not None
            if statement.group("copula") and _READINESS.fullmatch(outcome):
                problems.add(
                    f"a line says that the verdict is ready or not ready ('{shown}'), "
                    "which can say that the verdict itself is or is not finished, "
                    "so no verdict is established"
                )
            elif not negative and clauses.qualified(
                clause[0], word.start(), statement.end(), stop
            ):
                problems.add(
                    f"a line states a positive verdict as provisional or on a "
                    f"condition ('{shown}'), so it is not a final verdict and no "
                    "verdict is established"
                )
            elif _TAKEN_BACK.match(line, statement.end(), stop):
                problems.add(
                    f"a line takes the outcome of its verdict back ('{shown}'), so "
                    "no verdict is established"
                )
            elif clauses.opposite_between(negative, statement.end(), stop):
                problems.add(
                    f"a line about the verdict names opposite outcomes ('{shown}'), "
                    "so no verdict is established"
                )
            else:
                stated.add("negative" if negative else "positive")
    if {"positive", "negative"} <= stated:
        problems.add(
            "the report states opposite verdicts (on different lines or in "
            "different clauses of one line), so no verdict is established"
        )
    if stated:
        for withdrawal in _later_withdrawals(report):
            problems.add(withdrawal)
    if problems:
        return [
            *problems.items(),
            (
                "the verdict cannot be established from the text; the report is "
                "kept exactly as returned, and what it concludes is for the owner "
                "to read"
            ),
        ]
    if not stated:
        return [
            (
                "the report states no verdict (no line with the word verdict "
                "followed by an outcome)"
            )
        ]
    return []


def _later_withdrawals(report: str) -> list[str]:
    """Clauses that take back an earlier statement without naming the verdict.

    Read only in a report that does state a verdict, in any order: a clause with
    a word of withdrawal that refers back (to an outcome, the conclusion, "the
    above" and the like), or that is no more than a few words ("Withdrawn.").
    """
    found: list[str] = []
    lines = report.splitlines()
    for line, quoted in zip(lines, _quoted_lines(lines), strict=True):
        if quoted:
            continue
        for clause in _CLAUSE_END.split(line):
            if _WITHDRAWAL.search(clause) is None:
                continue
            if _REFERS_BACK.search(clause) or len(clause.split()) <= 3:
                shown = " ".join(clause[:400].split())[:80]
                found.append(
                    f"a clause withdraws, retracts or supersedes an earlier "
                    f"statement ('{shown}'), so no verdict is established"
                )
    return found


def check_report(report: str, prepared: Prepared) -> Result:
    """Whether a report is a verdict on the prepared candidate and tree.

    A textual check, and no more than that. It matches only when all of these
    hold: the report names the prepared candidate commit in the role of the
    reviewed candidate and the prepared candidate tree in the role of the
    reviewed tree, each role decided before the id is compared (:func:`_roles`;
    an id is named in full or by a prefix of 12 or more hexadecimal digits), no
    line about the candidate or the tree names a different id (ids of the
    comparison itself, such as the base, the basis, the package revision and the
    request's digest, are not different), no id of the comparison is named in
    another id's role, the report states a verdict, and it does not say that the
    review could not be performed. A report that names the right ids only to say
    that the check failed is therefore not a verdict. The check cannot show that the
    report is complete, that it is the report of this run, or that the review
    concerns the change; the CLI adds the checks it can make (the runtime's
    status and handle of the run, and a report already recorded for another run),
    and what remains is the owner's judgement.
    """
    roles = _roles(report, prepared)
    reasons: list[str] = list(roles.wrong)
    if not roles.candidate_named:
        reasons.append(
            "the report does not name the prepared candidate commit in the role of "
            "the reviewed candidate (directly after the word candidate, outside a "
            "statement about the comparison's basis)"
        )
    if not roles.tree_named:
        reasons.append(
            "the report does not name the prepared candidate tree in the role of "
            "the reviewed tree (directly after the word tree, outside a statement "
            "about the comparison's basis, so a basis tree label is not it)"
        )
    other = _Capped("further ids on lines about the candidate or tree")
    for line in report.splitlines():
        if not _ABOUT.search(line):
            continue
        for token in _TOKEN.findall(line):
            if not any(known.startswith(token) for known in prepared.known_ids):
                other.add(
                    f"a line about the candidate or tree names {token[:12]}, which "
                    "is not an id of the prepared comparison"
                )
    reasons += other.items()
    if _NOT_PERFORMED.search(report):
        reasons.append(
            "the report says that the review or a check it depends on could not "
            "be performed, so it is not a verdict"
        )
    reasons += _verdict_reasons(report)
    return Result(
        "matched" if not reasons else "mismatched",
        tuple(reasons),
        hashlib.sha256(report.encode("utf-8")).hexdigest(),
        report,
    )


# --- reviewer input eligibility ---------------------------------------------------

# The approved package content of a regular request: everything after the heading
# of its section D, which quotes the package's review-stage handoff. Sections A to
# C are the request's own generated text.
SECTION_D = "## D. Package handoff (review stage)"
_MATERIAL: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "a verdict statement",
        re.compile(
            rf"\bverdict{_SEPARATORS}{_ABOUT_WHAT}"
            rf"(?:(?:is|was)\b{_SEPARATORS})?{_OUTCOME}\b",
            re.IGNORECASE,
        ),
    ),
    (
        "a review outcome token",
        re.compile(r"\b(?:changes_required|changes_requested)\b|\"verdict\"\s*:"),
    ),
    ("a review run identifier", re.compile(r"\b\d{8}T\d{6}Z-[0-9a-f]{8}\b")),
    ("a finding or threat identifier", re.compile(r"\b[FT]-\d{1,3}\b")),
)


def review_material(request: str) -> list[str]:
    """Where the approved package content of a request holds review material.

    A screen of section D of a verified regular request, line by line, for the
    marks of an earlier review (:data:`ELIGIBILITY_SCREEN_WHAT`). It is evidence
    and not proof: a summary or a verdict in other words is not recognised, and a
    request without section D is screened whole. Each line is read once by each
    pattern, and the places are bounded (:class:`_Capped`).
    """
    lines = request.splitlines()
    start = 0
    for index, line in enumerate(lines):
        if line.strip() == SECTION_D:
            start = index + 1
            break
    found = _Capped("further places that hold review material")
    for number in range(start, len(lines)):
        line = lines[number]
        for what, pattern in _MATERIAL:
            hit = pattern.search(line)
            if hit is not None:
                found.add(
                    f"line {number + 1} of the request holds {what} "
                    f"({escape_text(hit.group())[:80]})"
                )
    return found.items()


def screen_parts(parts: Sequence[tuple[str, str]]) -> list[str]:
    """Where labelled parts of a reviewer input hold review material.

    The screen of :func:`review_material` (the same marks of an earlier review),
    applied to every line of every part, for the coordinated packet's package
    handoff and change evidence. Each part is ``(where, text)``. Evidence and not
    proof, bounded like the other screen.
    """
    found = _Capped("further places that hold review material")
    for where, text in parts:
        for number, line in enumerate(text.splitlines(), start=1):
            for what, pattern in _MATERIAL:
                hit = pattern.search(line)
                if hit is not None:
                    found.add(
                        f"line {number} of {where} holds {what} "
                        f"({escape_text(hit.group())[:80]})"
                    )
    return found.items()


def eligibility_lines(material: Sequence[str], stated: bool) -> list[str]:
    """What the preview says the reviewer can receive, and what supports it."""
    screen = (
        "INELIGIBLE: review material found by the screen: " + "; ".join(material)
        if material
        else "no review material found by the screen"
    )
    return [
        ELIGIBILITY_HEAD,
        f"    {ELIGIBILITY_SUPPLIED}",
        (
            "    the approved package content in the bundle (section D of the "
            "verified request, read by omnitient; three free-text fields are "
            "withheld by 'review prepare'): screened for "
            f"{ELIGIBILITY_SCREEN_WHAT}: {screen}. The screen is evidence and not "
            "proof"
        ),
        (
            f"    {ELIGIBILITY_RUNTIME}: "
            + (
                "STATED eligible by the coordinator (--standing-context-eligible)"
                if stated
                else "NOT ESTABLISHED"
            )
        ),
        f"    {ELIGIBILITY_UNKNOWN}",
    ]


def ineligible_reason(material: Sequence[str]) -> str:
    """Why no launch is offered for a request that holds review material."""
    return (
        "the approved package content holds review material ("
        + "; ".join(material)
        + "), and the approved exclusion keeps an earlier verdict and an "
        "implementer summary out of every reviewer input: launch nothing. The "
        "owner decides: a package revision whose approved content holds none, or "
        "an explicit decision that narrows the exclusion"
    )


# --- serialisation --------------------------------------------------------------


def observation_dict(seen: Observation) -> dict[str, Any]:
    return {
        "at": seen.at,
        "after": None if seen.after is None else snapshot_dict(seen.after),
        "incomplete": seen.incomplete,
    }


def record_dict(record: Record) -> dict[str, Any]:
    data = _record_core(record)
    if record.version >= BASELINE_SCHEMA_VERSION:
        data["baseline"] = (
            None if record.baseline is None else snapshot_dict(record.baseline)
        )
        data["observation"] = (
            None if record.observation is None else observation_dict(record.observation)
        )
    if record.version >= BUNDLE_SCHEMA_VERSION:
        data["bundle"] = record.bundle
        data["comparison"]["basis_tree"] = record.basis_tree
        if data["result"] is not None:
            data["result"]["request"] = (
                NO_REQUEST_CHECK if record.result is None else record.result.request
            )
    if record.version >= LAUNCH_SCHEMA_VERSION:
        data["bundle_at_launch"] = record.bundle_at_launch
    if record.version >= COORDINATED_SCHEMA_VERSION:
        data["coordinated"] = (
            None
            if record.coordinated is None
            else coordinated_dict(record.coordinated, record.version)
        )
    return data


def completion_dict(done: Completion) -> dict[str, Any]:
    data: dict[str, Any] = {
        "kind": done.kind,
        "exit_status": done.exit_status,
        "signal": done.signal,
        "stdout_bytes": done.stdout_bytes,
        "stdout_sha256": done.stdout_sha256,
        "stderr_bytes": done.stderr_bytes,
        "stderr_sha256": done.stderr_sha256,
        "delivered_bytes": done.delivered_bytes,
        "delivered_sha256": done.delivered_sha256,
        "session_id": done.session_id,
        "subtype": done.subtype,
        "is_error": done.is_error,
        "terminal_reason": done.terminal_reason,
        "reasons": list(done.reasons),
    }
    if done.capture_complete is not None:  # record version 6 and later
        data["capture_complete"] = done.capture_complete
    return data


def coordinated_dict(
    section: Coordinated, version: int = COORDINATED_RECORD_VERSION
) -> dict[str, Any]:
    verdict = section.verdict
    data: dict[str, Any] = {
        "protocol_version": COORDINATED_VERSION,
        "descriptor": section.descriptor.as_dict(),
        "descriptor_sha256": section.descriptor.sha256,
        "source_bundle": section.source_bundle,
        "launch_lock": section.launch_lock,
        "process": section.process,
        "completion": (
            None if section.completion is None else completion_dict(section.completion)
        ),
        "verdict": (
            None
            if verdict is None
            else {
                "status": verdict.status,
                "findings": list(verdict.findings),
                "verification_limits": list(verdict.verification_limits),
                **(
                    {"binding": verdict.binding}
                    if version >= COORDINATED_RECORD_VERSION
                    else {}
                ),
            }
        ),
    }
    if version >= VETTED_RECORD_VERSION:
        vetting = section.vetting
        data["vetting"] = (
            None
            if vetting is None
            else {
                "vetting_sha256": vetting.sha256,
                "packet_sha256": vetting.packet_sha256,
                "inspection": vetting.inspection,
                "determination": vetting.determination,
            }
        )
    return data


def _record_core(record: Record) -> dict[str, Any]:
    return {
        "schema": RECORD_SCHEMA,
        "schema_version": record.version,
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


def _serialised(record: Record) -> bytes:
    return (json.dumps(record_dict(record), indent=2, sort_keys=True) + "\n").encode()


def dumps_record(record: Record) -> bytes:
    """The bytes of a record, only if the normal reader reads them back unchanged.

    Every write goes through here, so a record that :func:`parse_record` would
    refuse is refused before anything is written, and the earlier record stays.
    """
    data = _serialised(record)
    if len(data) > MAX_RECORD_BYTES:
        raise refusal("dispatch.record_too_large", "the record would be too large")
    try:
        again = parse_record(data)
    except OmnitientError as exc:
        why = "; ".join(d.message for d in exc.diagnostics)
        raise refusal(
            "dispatch.record_unreadable",
            f"the record would not be readable by the normal reader ({why}); "
            "nothing was written",
        ) from exc
    if _serialised(again) != data or again.result != record.result:
        # The second test catches a field the format of the record's version does
        # not keep (the request check of a version 1 or 2 record): what was
        # decided in memory must be what every later reading shows (T-7).
        raise refusal(
            "dispatch.record_unreadable",
            "the record would not read back as written; nothing was written",
        )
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
        or data.get("schema") != RECORD_SCHEMA
        or type(data.get("schema_version")) is not int
        or data["schema_version"]
        not in (
            LEGACY_SCHEMA_VERSION,
            BASELINE_SCHEMA_VERSION,
            BUNDLE_SCHEMA_VERSION,
            LAUNCH_SCHEMA_VERSION,
            COORDINATED_SCHEMA_VERSION,
            VETTED_RECORD_VERSION,
            COORDINATED_RECORD_VERSION,
        )
    ):
        raise _bad("not a record of the supported schema and version")
    version = data["schema_version"]
    if version >= BASELINE_SCHEMA_VERSION:
        expected |= {"baseline", "observation"}
    if version >= BUNDLE_SCHEMA_VERSION:
        expected |= {"bundle"}
    if version >= LAUNCH_SCHEMA_VERSION:
        expected |= {"bundle_at_launch"}
    if version >= COORDINATED_SCHEMA_VERSION:
        expected |= {"coordinated"}
    if set(data) != expected:
        raise _bad("the record has the wrong fields for its version")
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
    comparison_fields = {"basis", "basis_commit"}
    if version >= BUNDLE_SCHEMA_VERSION:
        comparison_fields |= {"basis_tree"}
    if (
        set(comparison) != comparison_fields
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
    if not isinstance(history, list) or not history or len(history) > MAX_EVENTS:
        raise _bad(f"history must hold 1 to {MAX_EVENTS} events")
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
        result_fields = {"outcome", "reasons", "report_sha256", "report"}
        if version >= BUNDLE_SCHEMA_VERSION:
            result_fields |= {"request"}
        if (
            not isinstance(raw_result, dict)
            or set(raw_result) != result_fields
            or raw_result["outcome"] not in ("matched", "mismatched")
            or not isinstance(raw_result["report"], str)
            or state != "returned"
        ):
            raise _bad("result is malformed or not on a returned run")
        report = raw_result["report"]
        try:
            digest = hashlib.sha256(report.encode("utf-8")).hexdigest()
        except UnicodeEncodeError as exc:
            # A hand-edited or damaged record can hold an escaped lone surrogate.
            raise _bad("the report holds a character that is not text") from exc
        if _text(raw_result, "report_sha256", SHA256) != digest:
            raise _bad("the report does not match its digest")
        request_check = NO_REQUEST_CHECK
        if version >= BUNDLE_SCHEMA_VERSION:
            request_check = raw_result["request"]
            if (
                not isinstance(request_check, str)
                or not 1 <= len(request_check) <= 600
                or not request_check.isprintable()
            ):
                raise _bad("the request check of a result is malformed")
        result = Result(
            raw_result["outcome"],
            _strings(raw_result["reasons"], "reasons"),
            raw_result["report_sha256"],
            report,
            request_check,
        )
    elif state == "returned":
        raise _bad("a returned run has no result")
    baseline, observation = _parse_observed(data, version)
    launched = any(e.state == "launching" for e in events)
    basis_tree: str | None = None
    bundle: str | None = None
    at_launch = False
    if version >= BUNDLE_SCHEMA_VERSION:
        basis_tree = _text(comparison, "basis_tree", _HEX_ID)
        bundle = data["bundle"]
        if (
            not isinstance(bundle, str)
            or not bundle.startswith("/")
            or len(bundle) > 4096
            or not bundle.isprintable()
        ):
            raise _bad("bundle is not an absolute path")
    if version >= LAUNCH_SCHEMA_VERSION:
        at_launch = data["bundle_at_launch"]
        if type(at_launch) is not bool or (at_launch and not launched):
            raise _bad("a bundle captured at the launch belongs to a launched run")
    if version >= BASELINE_SCHEMA_VERSION:
        if launched != (baseline is not None):
            raise _bad("a launched run has a baseline, and no other run has one")
        if (state in ENDED and baseline is not None) != (observation is not None):
            raise _bad("a launched run that ended has an observation, no other has")
    record = Record(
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
        version,
        baseline,
        observation,
        basis_tree,
        bundle,
        at_launch,
    )
    if version >= COORDINATED_SCHEMA_VERSION:
        return replace(
            record, coordinated=_parse_coordinated(data["coordinated"], record)
        )
    return record


def _runtime_text(value: object, what: str) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= _RUNTIME_TEXT
        or not value.isprintable()
    ):
        raise _bad(f"the completion's {what} is malformed")
    return value


def _count(value: object, what: str) -> int:
    if type(value) is not int or value < 0:
        raise _bad(f"the completion's {what} is malformed")
    return value


def _items(value: object, what: str) -> tuple[str, ...]:
    items = _strings(value, what)
    for item in items:
        try:
            item.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise _bad(f"{what} hold a character that is not text") from exc
    return items


def _parse_completion(raw: object, version: int) -> Completion:
    names = {
        "kind", "exit_status", "signal", "stdout_bytes", "stdout_sha256",
        "stderr_bytes", "stderr_sha256", "delivered_bytes", "delivered_sha256",
        "session_id", "subtype", "is_error", "terminal_reason", "reasons",
    }  # fmt: skip
    if version >= VETTED_RECORD_VERSION:
        names |= {"capture_complete"}
    if not isinstance(raw, dict) or set(raw) != names:
        raise _bad("the completion has the wrong fields")
    capture = raw.get("capture_complete")
    if version >= VETTED_RECORD_VERSION and type(capture) is not bool:
        raise _bad("the completion's capture_complete is malformed")
    if raw["kind"] not in COMPLETION_KINDS:
        raise _bad("the completion's kind is unknown")
    for name in ("exit_status", "signal"):
        if raw[name] is not None and type(raw[name]) is not int:
            raise _bad(f"the completion's {name} is malformed")
    if raw["is_error"] is not None and type(raw["is_error"]) is not bool:
        raise _bad("the completion's is_error is malformed")
    reasons = _strings(raw["reasons"], "the completion's reasons")
    if len(reasons) > _MAX_REASONS or any(
        not 1 <= len(r) <= _REASON_TEXT or not r.isprintable() for r in reasons
    ):
        raise _bad("the completion's reasons are malformed")
    return Completion(
        raw["kind"],
        raw["exit_status"],
        raw["signal"],
        _count(raw["stdout_bytes"], "stdout size"),
        _text(raw, "stdout_sha256", SHA256),
        _count(raw["stderr_bytes"], "stderr size"),
        _text(raw, "stderr_sha256", SHA256),
        _count(raw["delivered_bytes"], "delivered size"),
        _text(raw, "delivered_sha256", SHA256),
        _runtime_text(raw["session_id"], "session id"),
        _runtime_text(raw["subtype"], "subtype"),
        raw["is_error"],
        _runtime_text(raw["terminal_reason"], "terminal reason"),
        reasons,
        capture,
    )


def _parse_vetting(raw: object, descriptor: Descriptor) -> Vetting:
    """The inspection a version 6 reservation was confirmed on, checked.

    A reservation is made only on a complete inspection with an eligible
    determination of the descriptor's packet, so a record that names another
    packet, an incomplete inspection or another determination is refused.
    """
    names = {"vetting_sha256", "packet_sha256", "inspection", "determination"}
    if not isinstance(raw, dict) or set(raw) != names:
        raise _bad("the coordinator's inspection has the wrong fields")
    vetting = Vetting(
        _text(raw, "vetting_sha256", SHA256),
        _text(raw, "packet_sha256", SHA256),
        _text(raw, "inspection", re.compile(r"^complete$")),
        _text(raw, "determination", re.compile(r"^eligible$")),
    )
    if vetting.packet_sha256 != descriptor.packet_sha256:
        raise _bad(
            "the coordinator's inspection names another packet than the descriptor's"
        )
    return vetting


def _parse_coordinated(raw: object, record: Record) -> Coordinated:
    """The coordinated section of a version 5 record, checked against the record.

    The descriptor must be the one the record's key, comparison and handle name;
    the completion and the verdict must agree with the state, so a hand-edited
    record that claims a verdict without an attributed completion is refused.
    """
    names = {
        "protocol_version", "descriptor", "descriptor_sha256", "source_bundle",
        "launch_lock", "process", "completion", "verdict",
    }  # fmt: skip
    if record.version >= VETTED_RECORD_VERSION:
        names |= {"vetting"}
    if not isinstance(raw, dict) or set(raw) != names:
        raise _bad("the coordinated section has the wrong fields")
    if type(raw["protocol_version"]) is not int or (
        raw["protocol_version"] != COORDINATED_VERSION
    ):
        raise _bad("the coordinated section is of an unsupported version")
    try:
        descriptor = descriptor_from(raw["descriptor"])
    except OmnitientError as exc:
        raise _bad("; ".join(d.message for d in exc.diagnostics)) from exc
    if _text(raw, "descriptor_sha256", SHA256) != descriptor.sha256:
        raise _bad("the descriptor does not match its digest")
    key = record.key
    if (
        descriptor.package_revision,
        descriptor.base_commit,
        descriptor.candidate_commit,
        descriptor.candidate_tree,
        descriptor.packet_sha256,
        descriptor.basis_mode,
        descriptor.basis_commit,
        descriptor.basis_tree,
        descriptor.package_id,
        descriptor.launch_id,
    ) != (
        key.package_revision,
        key.base_commit,
        key.candidate_commit,
        key.candidate_tree,
        key.request_sha256,
        record.basis,
        record.basis_commit,
        record.basis_tree,
        record.package_id,
        record.handle,
    ):
        raise _bad(
            "the descriptor is not the one this run's key, comparison and handle name"
        )
    if (
        record.requested.route != HEADLESS.name
        or record.baseline is None
        or not record.bundle_at_launch
        or record.state == "prepared"
    ):
        raise _bad("a coordinated run is a launched run of the headless route")
    if record.version >= COORDINATED_RECORD_VERSION and (
        f"device {record.baseline.device} inode {record.baseline.inode}"
        != descriptor.checkout_identity
    ):
        # The reservation takes its baseline of the descriptor's checkout only,
        # so a baseline of another directory is a mixed or restored record; it
        # would make the after check observe a checkout the review was not of.
        raise _bad(
            "the baseline is not of the checkout the descriptor names (a mixed or "
            "restored record)"
        )
    source = raw["source_bundle"]
    if (
        not isinstance(source, str)
        or not source.startswith("/")
        or len(source) > 4096
        or not source.isprintable()
    ):
        raise _bad("the source bundle is not an absolute path")
    lock = raw["launch_lock"]
    if not isinstance(lock, str) or not _IDENTITY.fullmatch(lock):
        raise _bad("the launch lock's identity is malformed")
    process = raw["process"]
    if process is not None and (type(process) is not int or process <= 0):
        raise _bad("the process id is malformed")
    completion = (
        None
        if raw["completion"] is None
        else _parse_completion(raw["completion"], record.version)
    )
    vetting = None
    if record.version >= VETTED_RECORD_VERSION:
        vetting = _parse_vetting(raw["vetting"], descriptor)
    kind = None if completion is None else completion.kind
    allowed: Mapping[State, tuple[str | None, ...]] = {
        "launching": (None,),
        "dispatched": (None,),
        "ambiguous": (None, "unattributed"),
        "failed": (None, "unattributed", "runtime_failure"),
        "returned": ("completed",),
    }
    if kind not in allowed.get(record.state, ()):
        raise _bad(
            f"a completion of kind {kind} does not belong to a {record.state} run"
        )
    if completion is not None:
        _check_completion(completion, descriptor)
    verdict = None
    raw_verdict = raw["verdict"]
    if raw_verdict is not None:
        verdict_names = {"status", "findings", "verification_limits"}
        bound = record.version >= COORDINATED_RECORD_VERSION
        if bound:
            verdict_names |= {"binding"}
        if (
            not isinstance(raw_verdict, dict)
            or set(raw_verdict) != verdict_names
            or raw_verdict["status"] not in STATUSES
        ):
            raise _bad("the verdict is malformed")
        verdict = Verdict(
            raw_verdict["status"],
            _items(raw_verdict["findings"], "the findings"),
            _items(raw_verdict["verification_limits"], "the verification limits"),
            _text(raw_verdict, "binding", SHA256) if bound else None,
        )
        if len(_canonical_text(coordinated_payload_items(verdict))) > MAX_PAYLOAD_BYTES:
            raise _bad("the verdict is larger than a payload may be")
    result = record.result
    if (record.state == "returned") != (verdict is not None):
        raise _bad("a coordinated run has a verdict exactly when it returned")
    if (
        verdict is not None
        and result is not None
        and result.outcome == "mismatched"
        and (
            verdict.status != "inconclusive"
            or verdict.findings
            or verdict.verification_limits
        )
    ):
        raise _bad("an inconclusive result keeps no items of its own")
    if completion is not None and result is not None and verdict is not None:
        _check_returned(completion, result, verdict, descriptor)
    if (
        verdict is not None
        and record.version >= COORDINATED_RECORD_VERSION
        and (
            completion is None
            or verdict.binding
            != verdict_binding(descriptor.launch_id, completion.stdout_sha256, verdict)
        )
    ):
        # Last, because it is what the checks above cannot see: a verdict kept
        # beside an output kept only by digest (R13), moved from another result.
        raise _bad(
            "the verdict is not bound to this run's output: its binding is not "
            "the digest of this verdict with this launch's id and the output its "
            "completion records (a mixed or edited record)"
        )
    return Coordinated(descriptor, source, lock, process, completion, verdict, vetting)


def _attributed_success(done: Completion, launch_id: str) -> bool:
    return (
        done.session_id == launch_id
        and done.exit_status == 0
        and done.signal is None
        and done.is_error is False
        and done.subtype == "success"
        and done.terminal_reason == "completed"
    )


def _check_completion(done: Completion, descriptor: Descriptor) -> None:
    """The completion's kind must be what its own facts establish.

    So a restored or mixed record cannot claim an attributed completion for
    another session, or a successful one for a process that failed or was ended
    by a signal (docs/review-coordinate-contract.md section 8).
    """
    if done.exit_status is not None and done.signal is not None:
        raise _bad("the completion has both an exit status and a signal")
    if done.kind == "unattributed":
        if any(
            v is not None
            for v in (
                done.session_id,
                done.subtype,
                done.is_error,
                done.terminal_reason,
            )
        ):
            raise _bad("an unattributed completion keeps no facts of an envelope")
        return
    if done.session_id != descriptor.launch_id:
        raise _bad(
            "an attributed completion names another session than the launch's id"
        )
    if done.capture_complete is False or (
        done.exit_status is None and done.signal is None
    ):
        raise _bad(
            "an attributed completion needs the process's end observed and its "
            "output captured whole"
        )
    success = _attributed_success(done, descriptor.launch_id)
    if done.kind == "completed" and not success:
        raise _bad(
            "a successful completion needs exit status 0, is_error false, subtype "
            "success and terminal_reason completed"
        )
    if done.kind == "runtime_failure" and success:
        raise _bad("a runtime failure's facts are those of a successful completion")


def delivery_verified(done: Completion, descriptor: Descriptor) -> bool:
    """Whether the bytes delivered on standard input are the descriptor's packet."""
    return (
        done.delivered_bytes == descriptor.packet_bytes
        and done.delivered_sha256 == descriptor.packet_sha256
    )


def _check_returned(
    done: Completion, result: Result, verdict: Verdict, descriptor: Descriptor
) -> None:
    """A returned run's result and verdict must follow from its completion.

    A matched verdict needs the delivery the descriptor names; the kept raw
    output must be the process's standard output, whole when it fits a record
    (R13); and that output, read again, must establish the same completion and
    the same verdict (:func:`omnitient.coordinate.replay_problems`).
    """
    verified = delivery_verified(done, descriptor)
    if result.outcome == "matched" and not (
        verified and result.request.startswith(REQUEST_VERIFIED)
    ):
        raise _bad(
            "a matched verdict needs the delivery of the descriptor's packet, and "
            "this completion does not record it"
        )
    if verified != result.request.startswith(REQUEST_VERIFIED):
        raise _bad("the packet delivery check disagrees with the completion")
    if done.stdout_bytes <= MAX_REPORT_BYTES:
        if (
            result.report_sha256 != done.stdout_sha256
            or len(result.report.encode("utf-8")) != done.stdout_bytes
        ):
            raise _bad("the kept raw output is not the process's standard output")
    elif result.report:
        raise _bad("a raw output larger than a record keeps is kept only by digest")
    # The replay lives with the decision it repeats; imported here, at use, because
    # that module builds on this one.
    from omnitient import coordinate

    problems = coordinate.replay_problems(descriptor, done, result, verdict)
    if problems:
        raise _bad("; ".join(problems))


def coordinated_payload_items(verdict: Verdict) -> dict[str, Any]:
    """The part of a payload a verdict keeps, for its size bound."""
    return {
        "status": verdict.status,
        "findings": list(verdict.findings),
        "verification_limits": list(verdict.verification_limits),
    }


def _canonical_text(data: object) -> bytes:
    """Canonical JSON in UTF-8, as a payload's size is measured."""
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _snapshot(raw: object, what: str) -> Snapshot:
    names = (
        "path", "device", "inode", "branch", "head", "staged", "unstaged",
        "untracked", "refs",
    )  # fmt: skip
    if not isinstance(raw, dict) or set(raw) != set(names):
        raise _bad(f"{what} has the wrong fields")
    path, branch, head = raw["path"], raw["branch"], raw["head"]
    if (
        not isinstance(path, str)
        or type(raw["device"]) is not int
        or type(raw["inode"]) is not int
        or not (branch is None or isinstance(branch, str))
        or not (head is None or (isinstance(head, str) and _HEX_ID.fullmatch(head)))
    ):
        raise _bad(f"{what} is malformed")
    refs = raw["refs"]
    if not isinstance(refs, list) or not all(
        isinstance(r, list)
        and len(r) == 2
        and isinstance(r[0], str)
        and isinstance(r[1], str)
        and _HEX_ID.fullmatch(r[1])
        for r in refs
    ):
        raise _bad(f"{what} holds malformed refs")
    snap = make_snapshot(
        path=path,
        device=raw["device"],
        inode=raw["inode"],
        branch=branch,
        head=head,
        staged=_strings(raw["staged"], "staged"),
        unstaged=_strings(raw["unstaged"], "unstaged"),
        untracked=_strings(raw["untracked"], "untracked"),
        refs=[(r[0], r[1]) for r in refs],
    )
    if snapshot_dict(snap) != raw:
        raise _bad(f"{what} is not in its canonical form")
    return snap


def _parse_observed(
    data: Mapping[str, Any], version: int
) -> tuple[Snapshot | None, Observation | None]:
    if version < BASELINE_SCHEMA_VERSION:
        return None, None
    base = None if data["baseline"] is None else _snapshot(data["baseline"], "baseline")
    raw = data["observation"]
    if raw is None:
        return base, None
    if not isinstance(raw, dict) or set(raw) != {"at", "after", "incomplete"}:
        raise _bad("the observation has the wrong fields")
    after = None if raw["after"] is None else _snapshot(raw["after"], "observation")
    why = raw["incomplete"]
    if (after is None) == (why is None) or not (why is None or isinstance(why, str)):
        raise _bad("an observation holds a snapshot or the reason for none")
    if why is not None and (len(why) > 400 or not why.isprintable()):
        raise _bad("the reason an observation is incomplete is malformed")
    return base, Observation(_text(raw, "at", TIMESTAMP), after, why)


# --- what the owner is shown ----------------------------------------------------


def token(
    prepared: Prepared,
    requested: Requested,
    instruction: str,
    runs: Sequence[Record],
    ledger_path: str,
    *,
    elsewhere: Sequence[Record] = (),
    ledger_identity: str = "",
) -> str:
    """Binds a confirmation to the facts shown, including the recorded runs.

    The ledger is part of it (its resolved path and the identity of its
    directory), so a confirmation given for one ledger is not accepted for
    another or for a directory that replaced it, and so is the request (through
    the key and the instruction). ``elsewhere`` is :func:`history_elsewhere`: the
    runs of the same review under other requests that went past ``prepared``, so
    a run of it that ended or started after the preview makes the confirmation
    stale (review F-1, adversarial T-1).
    """
    digest = _digest(
        prepared,
        requested,
        instruction,
        runs,
        ledger_path,
        elsewhere=elsewhere,
        ledger_identity=ledger_identity,
        target=None,
    )
    return f"{CONFIRMATION_TAG}.{digest}"


def launch_target(runs: Sequence[Record]) -> int:
    """The run a first or resumed launch launches: the last run if it was never
    launched, and otherwise the run ``begin`` records next."""
    if runs and runs[-1].state == "prepared":
        return runs[-1].run
    return len(runs) + 1


def launch_token(
    prepared: Prepared,
    requested: Requested,
    instruction: str,
    runs: Sequence[Record],
    ledger_path: str,
    *,
    elsewhere: Sequence[Record] = (),
    ledger_identity: str = "",
    target: int | None = None,
) -> str:
    """Binds the launch to the facts the owner confirmed.

    Runs of this key that were never launched (``prepared``) are left out, so the
    token the preview prints before ``begin`` is the one ``mark --to launching``
    checks after it, whether it launches a run that was just recorded, a prepared
    run that is resumed, or a new run recorded beside an unlaunched one. Only a
    run that went past ``prepared`` can make a launch a duplicate. The requested
    model and effort are part of it, so what is sent to the runtime must be what
    was shown.

    ``target`` is the number of the run that may be launched with it: for a
    first or resumed launch :func:`launch_target`, and for a new run the owner
    chose the one after the last run. So a token confirmed for a new run does not
    launch an earlier unlaunched run, and a first-run token does not launch a
    further run (review F-1). ``elsewhere`` is the history of the same review
    under other requests (:func:`history_elsewhere`), checked again under the
    ledger's lock at the launch, so a confirmation given before another run of
    the review ended no longer launches anything.
    """
    earlier = [r for r in runs if r.state != "prepared"]
    digest = _digest(
        prepared,
        requested,
        instruction,
        earlier,
        ledger_path,
        elsewhere=elsewhere,
        ledger_identity=ledger_identity,
        target=launch_target(runs) if target is None else target,
    )
    return f"{LAUNCH_TAG}.{digest}"


def _digest(
    prepared: Prepared,
    requested: Requested,
    instruction: str,
    runs: Sequence[Record],
    ledger_path: str,
    *,
    elsewhere: Sequence[Record],
    ledger_identity: str,
    target: int | None,
) -> str:
    facts: dict[str, Any] = {
        "key": prepared.key.as_dict(),
        "basis": [prepared.basis, prepared.basis_commit, prepared.basis_tree],
        "requested": [requested.route, requested.model, requested.effort],
        "instruction": hashlib.sha256(instruction.encode("utf-8")).hexdigest(),
        "observed_checkout": prepared.repository,
        "ledger": ledger_path,
        "ledger_identity": ledger_identity,
        "runs": [[r.run, r.state, r.handle] for r in runs],
        "elsewhere": sorted(
            [
                r.key_id,
                r.run,
                r.state,
                r.handle or "",
                r.result.report_sha256 if r.result is not None else "",
            ]
            for r in elsewhere
        ),
    }
    if target is not None:
        facts["target"] = target
    return hashlib.sha256(_canonical(facts)).hexdigest()


def comparison_identity(key: RunKey, basis_commit: str) -> tuple[str, ...]:
    """What makes two runs runs of the same review: the key without the request's
    digest, and the commit the comparison was resolved from.

    The request names the checkout's branch and HEAD, so ordinary checkout drift
    gives another request digest, and another key, for the same diff; that is the
    same review. The named base and candidate do not fix the diff on their own:
    on divergent history ``exact`` compares from the base and ``merge-base`` from
    the merge base, so the resolved basis commit is part of the identity (review
    F-2, adversarial T-5). Every record of every version holds that commit; the
    tree of the basis is the commit's own tree, so a record that does not hold it
    (version 1 or 2) is still identified exactly, and shows that its basis tree
    was not recorded (:func:`basis_text`).
    """
    return (
        key.package_revision,
        key.base_commit,
        key.candidate_commit,
        key.candidate_tree,
        key.track,
        basis_commit,
    )


def same_review(record: Record, prepared: Prepared) -> bool:
    """Whether a recorded run is a run of the review ``prepared`` describes."""
    return comparison_identity(record.key, record.basis_commit) == comparison_identity(
        prepared.key, prepared.basis_commit
    )


def siblings(everything: Sequence[Record], prepared: Prepared) -> list[Record]:
    """Runs of the same review under another request that may still be active.

    The request file names the checkout's branch and HEAD, so its digest, and with
    it the key, changes when the checkout moves after a launch. The review (the
    package revision, the comparison with its resolved basis and the track) is
    the same, and so is the reviewer that may still be working on it; preparing
    again must not offer a second one.
    """
    return [
        r
        for r in everything
        if r.key_id != prepared.key.key_id
        and r.state in ACTIVE
        and same_review(r, prepared)
    ]


def ended_elsewhere(everything: Sequence[Record], prepared: Prepared) -> list[Record]:
    """Runs of the same review under another request that have ended.

    After a run returned or failed, ordinary checkout drift gives a new request,
    and so a new key. The review is the same one, so a launch for the new key is
    a further run of it and not a first one, also when the new key already holds
    a prepared, never launched run: it is offered only as the owner's explicit
    choice, with the earlier result shown (adversarial T-1, T-8).
    """
    return [
        r
        for r in everything
        if r.key_id != prepared.key.key_id
        and r.state in ("returned", "failed")
        and same_review(r, prepared)
    ]


def history_elsewhere(everything: Sequence[Record], prepared: Prepared) -> list[Record]:
    """Runs of the same review under other requests that went past ``prepared``.

    What a confirmation binds of the review's history outside its own key: a run
    that started, ended or changed there after the preview makes the confirmation
    stale. A run there that was never launched is left out, because it cannot
    make a launch a duplicate.
    """
    return [
        r
        for r in everything
        if r.key_id != prepared.key.key_id
        and r.state != "prepared"
        and same_review(r, prepared)
    ]


def basis_text(record: Record) -> str:
    """The comparison basis a record holds, with what it does not hold."""
    tree = (
        f"tree {record.basis_tree}"
        if record.basis_tree is not None
        else (
            f"tree not recorded (a record of schema version {record.version}; the "
            "basis commit determines it)"
        )
    )
    return f"basis {record.basis}: commit {record.basis_commit}, {tree}"


def ended_lines(found: Sequence[Record]) -> list[str]:
    lines = []
    for record in found:
        outcome = (
            f", report check {record.result.outcome}"
            if record.result is not None
            else ""
        )
        lines.append(
            f"run {record.run:02d} under dispatch key {record.key_id} (request "
            f"{record.key.request_sha256}, {basis_text(record)}) "
            f"{record.state}{outcome}, handle {record.handle or 'none'}"
        )
    return lines


def sibling_lines(found: Sequence[Record]) -> list[str]:
    lines = []
    for record in found:
        lines.append(
            f"run {record.run:02d} under dispatch key {record.key_id} (request "
            f"{record.key.request_sha256}) is {record.state}, handle "
            f"{record.handle or 'none'}"
        )
    return lines


def request_disagreement(record: Record, requested: Requested) -> str | None:
    """Why the request recorded for a run is not the one now asked for, if so."""
    if record.requested == requested:
        return None
    was, now = record.requested, requested
    return (
        f"run {record.run:02d} was recorded with route {was.route}, model "
        f"{was.model}, effort {was.effort}, but route {now.route}, model "
        f"{now.model}, effort {now.effort} is now asked for"
    )


def bundle_source_text(record: Record) -> str:
    """Where the recorded bundle directory comes from, and what that establishes."""
    if record.bundle is None:
        return "no bundle directory is recorded"
    if record.bundle_at_launch:
        return (
            "captured with the launch: the directory the reviewer was directed to "
            "(what the reviewer read there is not observed)"
        )
    if not any(e.state == "launching" for e in record.history):
        return (
            "recorded when the run was prepared; a launch records the directory the "
            "reviewer is directed to"
        )
    return (
        "UNVERIFIED: recorded when the run was prepared and not captured with the "
        "launch (a record written before launches recorded their bundle), so it is "
        "not shown to be the directory the reviewer was directed to"
    )


COORDINATED_RECONCILE = (
    "this coordinated launch may still be active, and only the adapter that owned "
    "its process could record its completion: it is never waited for, and the "
    "model call is never resumed to find out whether it ended. It stays pending "
    "and blocks a second reviewer until 'omnitient review coordinate reconcile "
    "--protocol 3' records it from independent, process-owned evidence of this "
    "launch: with --evidence, the completion evidence the adapter preserved beside "
    "the launch (or its evidence that no process was started); without it, only "
    "for a run whose recorded completion shows that the adapter observed the "
    "process's end and captured its output whole, and then with its launch lock "
    "free and its process group gone. A run with no recorded completion, or whose "
    "capture was incomplete, has no such evidence: a free launch lock, an empty "
    "process group, its session id and a note do not establish that it ended, so "
    "it stays pending with its baseline. 'omnitient review dispatch mark' does not "
    "write it, and only the owner's explicit choice starts a new run"
)


def status_text(status: str) -> str:
    """A payload status as the owner reads it (``changes_required`` as words)."""
    return status.replace("_", " ").upper()


def completion_lines(done: Completion) -> list[str]:
    """The process-owned evidence of how a coordinated launch ended."""
    ended = (
        f"exit status {done.exit_status}"
        if done.exit_status is not None
        else (
            f"ended by signal {done.signal}"
            if done.signal is not None
            else "no exit status"
        )
    )
    envelope = {
        "unattributed": "NOT ATTRIBUTED to this launch, so the launch stays pending",
        "runtime_failure": (
            "attributed to this launch (its session id), and a runtime failure"
        ),
        "completed": (
            "attributed to this launch (its session id), and a successful completion"
        ),
    }[done.kind]
    facts = ", ".join(
        f"{name} {value}"
        for name, value in (
            ("session_id", done.session_id),
            ("subtype", done.subtype),
            ("is_error", None if done.is_error is None else str(done.is_error).lower()),
            ("terminal_reason", done.terminal_reason),
        )
        if value is not None
    )
    lines = [
        "  completion evidence (captured by the adapter that owned the process):",
        f"    process: {ended}",
        (
            f"    standard output: {done.stdout_bytes} bytes, sha-256 "
            f"{done.stdout_sha256}"
        ),
        (
            f"    standard error: {done.stderr_bytes} bytes, sha-256 "
            f"{done.stderr_sha256}"
        ),
        (
            f"    standard input delivered: {done.delivered_bytes} bytes, sha-256 "
            f"{done.delivered_sha256}"
        ),
        f"    terminal envelope: {envelope}" + (f" ({facts})" if facts else ""),
        f"    capture: {_capture_text(done)}",
    ]
    lines += [f"      {reason}" for reason in done.reasons]
    return lines


def _capture_text(done: Completion) -> str:
    if done.capture_complete is None:
        return (
            "not recorded (a record of version 5), so the end of this launch is not "
            "established by its record"
        )
    if done.end_observed:
        return (
            "complete: the adapter read the output until every pipe closed and "
            "reaped the process, so it observed the process's end"
        )
    if not done.capture_complete:
        return (
            "INCOMPLETE: a pipe was still held, by a process that had left the "
            "group, when the adapter stopped reading, so the end of this launch is "
            "UNCERTAIN"
        )
    return "complete, but the process was not reaped, so its end is UNCERTAIN"


def vetting_lines(section: Coordinated) -> list[str]:
    """The coordinator's inspection a coordinated launch was confirmed on."""
    vetting = section.vetting
    if vetting is None:
        return [
            (
                "    coordinator's inspection of the packet: not recorded (a record "
                "of version 5, before the inspection was required)"
            )
        ]
    return [
        (
            f"    coordinator's inspection of the packet: {vetting.inspection}, "
            f"determination {vetting.determination}, of packet sha-256 "
            f"{vetting.packet_sha256} (vetting record sha-256 {vetting.sha256}); "
            "the coordinator's statement, beside the screens, and not a verdict"
        )
    ]


def coordinated_lines(record: Record) -> list[str]:
    """The coordinated part of a run: descriptor, completion and structured verdict.

    The coordinator's observation of the checkout is shown before this and apart
    from it, and the reviewer's items are quoted verbatim as data: their text,
    Markdown, quotations or example verdicts included, never changes the status.
    """
    section = record.coordinated
    if section is None:
        return []
    d = section.descriptor
    lines = [
        (
            f"  coordinated review protocol {COORDINATED_VERSION} (dispatch protocol "
            f"{COORDINATED_PROTOCOL}): launch descriptor sha-256 {d.sha256}"
        ),
        (
            f"    launch id (the preassigned session id): {d.launch_id}; packet "
            f"sha-256 {d.packet_sha256}, {d.packet_bytes} bytes"
        ),
        (
            f"    reviewer: {d.reviewer.client} {d.reviewer.client_version}, model "
            f"{d.reviewer.model}, effort {d.reviewer.effort}, route {d.reviewer.route}"
        ),
        f"    packet frozen from the bundle: {section.source_bundle}",
        *vetting_lines(section),
        (
            "    process: "
            + (
                f"{section.process}, started by the adapter in its own process group"
                if section.process is not None
                else "no start recorded"
            )
        ),
    ]
    if section.completion is not None:
        lines += completion_lines(section.completion)
    verdict = section.verdict
    if verdict is not None:
        if verdict.status == "inconclusive" and (
            record.result is not None and record.result.outcome == "mismatched"
        ):
            lines.append(
                "  structured verdict: INCONCLUSIVE (terminal): the attributed "
                "completion did not establish a verdict for the reasons below; the "
                "raw output is kept as returned"
            )
        else:
            lines.append(
                f"  structured verdict: {status_text(verdict.status)} (the payload's "
                "status field, validated against the launch descriptor; nothing is "
                "taken from prose)"
            )
        lines.append("  findings, verbatim in the reviewer's order (data):")
        lines += [
            f"    {n}. | {item}" for n, item in enumerate(verdict.findings, start=1)
        ] or ["    none"]
        lines.append("  verification limits, verbatim in the reviewer's order (data):")
        lines += [
            f"    {n}. | {item}"
            for n, item in enumerate(verdict.verification_limits, start=1)
        ] or ["    none"]
        lines.append(_binding_line(record, verdict))
    return lines


def _binding_line(record: Record, verdict: Verdict) -> str:
    if verdict.binding is not None:
        return (
            f"  verdict binding: {verdict.binding} (verified when read: the digest "
            "of this verdict with this launch's id and the output its completion "
            "records)"
        )
    section = record.coordinated
    done = None if section is None else section.completion
    if done is not None and done.stdout_bytes > MAX_REPORT_BYTES:
        return (
            f"  verdict binding: NOT RECORDED (a record of version {record.version}, "
            "written before a verdict was bound to its output): its raw output is "
            "kept only by digest (R13), so nothing shows that this verdict is the "
            "one that output gave; it is shown as written"
        )
    return (
        f"  verdict binding: not recorded (a record of version {record.version}); "
        "its kept raw output, decided again when it is read, gives this verdict"
    )


def run_lines(record: Record) -> list[str]:
    """One recorded run, for reading, with the three kinds of fact apart."""
    if record.coordinated is not None:
        return _coordinated_run_lines(record)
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
            f"  documented interface lists: models {models}; efforts {efforts}; lists "
            f"the request: {'yes' if record.selectable.honours else 'NO'} (not "
            "verified against the running session, and not what ran)"
        ),
        (
            f"  runtime reported: model {reported.model or NOT_REPORTED}, "
            f"effort {reported.effort or NOT_REPORTED}"
        ),
    ]
    lines += [
        f"  {e.at} {e.state}{': ' + e.note if e.note else ''}" for e in record.history
    ]
    lines += observation_lines(record)
    if record.bundle is not None:
        lines.append(f"  approved request bundle: {record.bundle}")
        lines.append(f"    {bundle_source_text(record)}")
    if record.result is not None:
        r = record.result
        lines.append(f"  {report_check_line(r)}")
        lines += [f"    {reason}" for reason in r.reasons]
        lines.append(f"  report sha-256: {r.report_sha256}")
        lines.append(f"  approved request, read again at the return: {r.request}")
    lines.append(f"  next: {STEP_TEXT[next_step(record)]}")
    return lines


def _coordinated_run_lines(record: Record) -> list[str]:
    """A coordinated run: the observation first, then the completion and verdict."""
    reported = record.reported
    lines = [
        f"run {record.run:02d}: state {record.state}, handle {record.handle or 'none'}",
        (
            f"  requested: route {record.requested.route}, "
            f"model {record.requested.model}, effort {record.requested.effort}"
        ),
        (
            "  runtime reported: model "
            f"{reported.model or NOT_REPORTED} (as the envelope's modelUsage names "
            f"it), effort {reported.effort or NOT_REPORTED}"
        ),
    ]
    lines += [
        f"  {e.at} {e.state}{': ' + e.note if e.note else ''}" for e in record.history
    ]
    lines += observation_lines(record)
    lines += coordinated_lines(record)
    if record.result is not None:
        r = record.result
        if r.outcome == "mismatched":
            lines.append("  reasons the verdict is not established:")
            lines += [f"    {reason}" for reason in r.reasons]
        lines.append(f"  raw output sha-256 (as kept): {r.report_sha256}")
        lines.append(f"  packet delivery check: {r.request}")
    step = next_step(record)
    lines.append(
        f"  next: {COORDINATED_RECONCILE if step == 'reconcile' else STEP_TEXT[step]}"
    )
    return lines


def preview_lines(
    prepared: Prepared,
    requested: Requested,
    request_file: Path,
    runs: Sequence[Record],
    ledger_path: str,
) -> list[str]:
    """What the owner confirms before anything is launched, one fact per line."""
    k = prepared.key
    route = PROTOCOL2_ROUTES.get(requested.route)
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
        lines.append(
            f"documented interface lists: route {requested.route} is not supported"
        )
    else:
        lines += [
            (
                f"documented interface lists: models {', '.join(route.models)} "
                f"({route.model_form}); efforts {', '.join(route.efforts)}"
            ),
            f"runtime hands back: {route.handle}",
        ]
    lines.append(
        f"the documented interface lists the request: {'yes' if sel.honours else 'NO'}"
    )
    lines.append(
        "what the current interface establishes: only that list. Whether the running "
        "session's own tool accepts this alias and effort is not established from "
        "here (the coordinator compares its tool's parameters before launching, "
        "which nothing verifies), and the model and effort that actually ran are "
        "established only if the runtime reports them (it is not known to)"
    )
    lines.append("what is enforced by the runtime:")
    lines += [f"    {text}" for text in (route.enforced if route else ())]
    lines.append(
        "    no restriction to read-only work: a shell cannot be narrowed to "
        "read-only by a tool list alone"
    )
    lines.append("what the reviewer is instructed, and nothing enforces:")
    lines += [f"    {text}" for text in INSTRUCTIONS_TO_REVIEWER]
    lines.append("what the coordinator is instructed to do, and nothing enforces:")
    lines += [f"    {text}" for text in INSTRUCTIONS_TO_COORDINATOR]
    lines.append("what the coordinator can observe afterwards:")
    lines += [f"    {text}" for text in OBSERVABLE_AFTERWARDS]
    lines.append("what the runtime reports of the run:")
    lines += [f"    {text}" for text in (route.reported if route else ())]
    lines.append("context the runtime may supply on its own:")
    lines += [f"    {text}" for text in (route.standing_context if route else ())]
    lines.append(
        f"the checkout the coordinator observes (baseline just before the launch, "
        f"compared when the run ends): {prepared.repository}"
    )
    lines.append(f"ledger: {ledger_path}")
    lines.append(LEDGER_TRUST)
    lines.append(
        "the reviewer reads the request file by its path and checks it against the "
        "manifest beside it, and the one-line instruction does not name the "
        f"request's sha-256 ({prepared.key.request_sha256}); the coordinator reads "
        "the bundle again at the launch and at the return, which narrows the window "
        "and does not close it"
    )
    lines.append(REQUEST_READS)
    lines.append("what two snapshots can establish:")
    lines += [f"    {limit}" for limit in OBSERVATION_LIMITS]
    lines.append(
        f"recorded runs for this key: {len(runs)}"
        + (" (a repeated action never starts another)" if runs else "")
    )
    for record in runs:
        lines += [f"  {line}" for line in run_lines(record)]
    return lines


def recovery_lines(
    found: Sequence[Record], ledger_path: str, key: str | None = None
) -> list[str]:
    """The runs of a ledger that may still be active, for recovery without preparing.

    Nothing here needs a bundle or a clean checkout: it is read from the ledger
    alone, so a checkout that moved, or a preparation that is now blocked, cannot
    hide a run. With ``key`` the listing is of that key alone, and says so: runs
    of other keys of the ledger are not in it, whatever state they are in.
    """
    lines = [
        "omnitient review dispatch: recover",
        f"ledger: {ledger_path}",
        LEDGER_TRUST,
    ]
    if key is None:
        scope = "no run"
        listed = (
            "this lists every such run of the whole ledger, which can hold several "
            "reviews: nothing here knows which of them, if any, belongs to the "
            "review you are about to act on, so none is selected for you. Read the "
            "package, the base, the candidate and the tree of each, and say which "
            "one is yours"
        )
    else:
        scope = f"no run under the dispatch key {key}"
        listed = (
            f"this lists only the runs under the dispatch key {key}: runs of other "
            "keys of the ledger (another request of the same review, or another "
            "review) are NOT included, so an empty or short listing does not show "
            "that none is active. Run recover without --key for the whole ledger. "
            "Nothing here selects a run for you"
        )
    if not found:
        lines.append(f"{scope} is recorded as launching, dispatched or ambiguous")
        if key is not None:
            lines.append(listed)
        return lines
    lines.append(
        f"{len(found)} run(s) may still be active; none of them is replaced or "
        "repeated by a new preparation, and no second reviewer is started for the "
        "same review while one is, whatever request or key a new preparation has"
    )
    lines.append(listed)
    for record in found:
        lines.append(f"dispatch key: {record.key_id}")
        lines.append(f"package: {record.package_id}")
        lines.append(f"package revision: {record.key.package_revision}")
        lines.append(f"base commit: {record.key.base_commit}")
        lines.append(f"candidate commit: {record.key.candidate_commit}")
        lines.append(f"candidate tree: {record.key.candidate_tree}")
        lines.append(f"request sha-256: {record.key.request_sha256}")
        lines.append(f"bundle: {record.bundle or 'not recorded'}")
        lines.append(
            f"identity to carry on: key {record.key_id}, run {record.run:02d}, handle {record.handle or 'none'}"
        )
        lines += run_lines(record)
    return lines
