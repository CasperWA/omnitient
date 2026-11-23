<!--
SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
SPDX-FileCopyrightText: 2026 SINTEF Ocean AS

SPDX-License-Identifier: MIT
-->

# Dispatching one regular review from the project window

Status: implemented as an owner-invoked project skill, a dispatch record and a ledger.
The skill [`omnitient-review-dispatch`](../.claude/skills/omnitient-review-dispatch/SKILL.md) takes one selected work package and one local Git comparison through review readiness, `omnitient review prepare --track regular`, one fresh reviewer and the return of its result, in one explicit action.
It reuses `omnitient review prepare` and its verified bundle unchanged ([review-handoff-contract.md](review-handoff-contract.md)).
It adds no readiness rule, records no approval, accepts nothing and closes no package.
No reviewer was launched while this was built: the tests use a fixture dispatcher (section 8), and the live exercise needs the owner's separate authorization (section 9).

## 1. What is Omnitient's and what is the session's

Omnitient never starts a reviewer.
Starting one is a call of the coordinating session's own runtime, so it cannot be tested offline and it is not in any deterministic module.
Omnitient does the parts that must be exact and testable:

| Part | Where |
| --- | --- |
| Readiness, the comparison and the bundle | `omnitient review prepare` (unchanged) |
| The facts that identify a run, the states, the decision rule, the check of a returned report, the wording | `src/omnitient/dispatch.py`, with no I/O |
| The durable ledger | `src/omnitient/ledger.py` |
| Terminal and file I/O | `src/omnitient/cli.py` |
| The launch itself, the wait and the presentation | the skill, in the coordinating session |

Validation, context resolution and rendering stay free of reviewer launching, network access and CLI I/O (`tests/test_dispatch.py::TestDeterministicCode`).

## 2. The action

The skill runs these steps, and stops at the first that fails:

1. **Prepare.** `omnitient review prepare --track regular --out NEW_DIR`. A package that is not ready (exit 3) or a refused input (exit 1) shows its actionable reason and launches nothing.
2. **Preview.** `omnitient review dispatch preview` reads the verified bundle and the ledger and writes nothing. It shows the facts of section 3 and what a repeated action would do.
3. **Confirm.** The owner confirms the facts shown. Nothing is launched without this further confirmation.
4. **Record, then launch.** `begin` writes the run as `prepared`; `mark --to launching` is written immediately before the runtime call; the runtime is called once; `mark --to dispatched --handle ID` records its handle.
5. **Wait.** The runtime notifies the session when the reviewer ends; the handle is kept in the ledger across the wait.
6. **Check and report.** `result` checks the report against the prepared candidate and tree (section 5) and records it. The session shows the verdict, the findings and the stated verification limits, and keeps what the reviewer ran apart from what the coordinator checked.

The owner copies no generated instruction between sessions.

## 3. What the owner is shown before a launch

The preview prints, one fact per line and escaped like the other commands:

- the package id and the package revision, labelled as a content digest and not a Git identity;
- the base commit, the candidate commit and the candidate tree as full object ids, and the comparison basis (merge base or exact) with its commit and tree;
- the review request file and its SHA-256, and the dispatch key (section 4);
- the requested reviewer (model, effort, route) and what the runtime interface can select and what it hands back;
- whether the interface honours the request. If it does not, the preview is informational (exit 3, `no usable dispatch token`), no run is consumed, and the owner decides what to request instead;
- three separate lists (section 6);
- every recorded run for the key with its state and what the repeated action does next;
- the one line the reviewer is given, and a `dispatch token` that `begin` checks.

`begin --expect-token` refuses (`dispatch.changed`, nothing written) when the bundle, the instruction, the request or the runs recorded for the key are no longer what was shown.

## 4. The record

The key is the SHA-256 of the canonical JSON of the package revision, the base commit, the candidate commit, the candidate tree, the track and the request digest.
The request digest is the SHA-256 of `review-request.md` that the manifest lists, so it binds the basis and every other fact in the file.
Preparing the same review again writes an identical request, so it has the same key and finds the same run.

The ledger is a directory chosen by the owner (`--ledger`), outside the checkout (refused, by path, inside the repository under review), owned by the current user with the mode 0700; a directory that others can read or write is refused.
Each run is one file, `KEY.run-NN.json`, mode 0600, created exclusively, and replaced only by an allowed transition while the file still holds the bytes that were read, under an exclusive lock.
An earlier run is never changed except by those transitions or removed: a further run is a further file.
A run that is missing from the numbering is a changed ledger and is refused.

A record holds, apart from each other:

- `requested`: the route, the model and the effort that were asked for;
- `selectable`: what the interface could select when the run was made, and whether it honours the request;
- `reported`: the model and the effort the runtime reported for the run, each `null` (shown as `not reported`) unless it reported one. A value is never inferred from the request, and a recorded value is never replaced;
- `state`, `handle` (when the runtime gave one) and a `history` of timestamped events;
- `result`: the outcome of the report check and the report, once one returned.

| State | Meaning |
| --- | --- |
| `prepared` | Recorded before any launch; the launch was not attempted. |
| `launching` | Written immediately before the runtime call. If the session ends here, whether a reviewer started is not known. |
| `dispatched` | The runtime accepted the launch (with its handle, when it gave one). |
| `returned` | A report came back and was checked (`matched` or `mismatched`). |
| `failed` | The runtime refused the launch, or the run ended without a report. |
| `ambiguous` | The launch outcome is not known. |

Allowed transitions: `prepared` to `launching` or `failed`; `launching` to `dispatched`, `failed` or `ambiguous`; `dispatched` to `returned`, `failed` or `ambiguous`; `ambiguous` to `dispatched`, `returned` or `failed`.
Nothing leaves `returned` or `failed`.

### 4.1 One run only

A repeated action, a reconnect and an ambiguous launch look at the last recorded run and never start a second reviewer:

| Last run | The action |
| --- | --- |
| none | launch once, after the owner's confirmation |
| `prepared` | launch (the earlier session ended before it tried) on the same run |
| `launching` | reconcile: report that a launch may have happened; find the run if possible and record what it was; start none |
| `dispatched` with a handle | wait with that handle; start none |
| `dispatched` without a handle, `ambiguous` | reconcile |
| `returned`, `failed` | report; start none |

Only the owner's explicit choice, `begin --new-run`, starts a further run; it keeps the earlier record.
`begin` without it refuses (exit 3) when a run is recorded, and two sessions that act at once cannot both create the same run number.

## 5. The returned report

`result` checks that the report names the prepared candidate and tree.
It is a textual check and no more: a token is a run of 12 to 64 lowercase hexadecimal digits that is not part of a longer word, and it names an id when it is that id or a prefix of it.
The outcome is `matched` when the report names the candidate commit and the candidate tree, and no token on a line that contains the word candidate or tree is an id of something else.
The base, the basis, the package revision and the request's digest are ids of the comparison and are not something else.
Anything else is `mismatched`, with each reason: neither named, only one named, or another id named on such a line.
A mismatched report is recorded and shown as a mismatch, with its reasons, and is not presented as a verdict on the prepared candidate; the run is still a returned run, and a repeated action does not start another.

The request that `prepare` writes does not ask the reviewer to repeat the ids, and this action does not add to it (the reviewer is given the generated request and nothing else), so a report that is correct but names neither id is shown as a mismatch.
That is a deliberate cost of binding the result to the candidate without changing the bundle.
The owner can decide to ask `prepare` to request the ids; that is outside this package.
The check does not show that the review concerns the change, that the findings are right or that the reviewer stayed read-only.

Review completion accepts nothing: it does not record an approval, mark the candidate accepted or close the package, and the package file is not touched.

## 6. Enforced, instructed and observed

The preview, the report and this contract keep three kinds of statement apart:

- **Enforced by the runtime.** For the subagent route: a new agent that is not a fork starts an independent context from the prompt it is given, and the runtime accepts a model alias and an effort level. Nothing restricts the reviewer to read-only work: a shell cannot be narrowed to read-only by a tool list alone.
- **Instructed, and nothing enforces.** The request tells the reviewer to work read-only (no edits, commits or pushes, no approval), to verify the bundle and to form its own verdict. An instruction is never worded as a permission.
- **Observed by the coordinator afterwards.** The handle and the record, whether the report names the candidate and tree, and what the runtime reports of the model and the effort. This action does not observe whether the reviewer changed the checkout or the refs (decision D2).

## 7. The runtime interface, as inspected

Inspected without launching a reviewer, from the Agent tool's own definition in Claude Code and from the headless `claude` command's help:

| Capability | In-session subagent tool (the route this action uses) | Separate headless `claude` session (not used) |
| --- | --- | --- |
| Independent context | Yes, for a new agent that is not a fork; the prompt is all it receives | Yes, a new session |
| Model selection | An alias only (`sonnet`, `opus`, `haiku`, `fable`); the runtime maps it to its current model | A model name or alias |
| Effort selection | An effort level | An effort option |
| Access constraint | The agent type's tool list; no way to narrow a shell to read-only | Options for a tool allowlist and a permission mode, not verified to confine a shell |
| Handle | An agent ID, named by the launch result | A caller-chosen or printed session ID |
| Result | The agent's final message, delivered by notification | Whatever the session prints or stores |
| Reports the model and effort that ran | Not known to; recorded as `not reported` | Not established |

Every capability the route does not have stays visible as an owner decision.
The requested model defaults to the alias `opus` and the effort to `high`, which is the owner's stated preference for a review over `sonnet`; both are options of the commands, and the recorded request is the alias, not a pinned model.
The package's open decisions are unchanged by this work:

- **D1.** Whether to accept the alias route with the identity recorded as not reported, to require the full-name headless route, or to hold the live exercise. This action implements the alias route and records the request, the selectable values and the reported values apart, so the decision can be taken on that evidence.
- **D2.** Whether a reviewer that is read-only by instruction and checked afterwards is acceptable for the first live exercise, or whether read-only access must be enforced by an allowlist. This action enforces nothing and observes nothing about it.

## 8. Offline test coverage

Every test uses a fixture dispatcher that records what it is given and starts no reviewer, and temporary Git repositories (`tests/test_dispatch.py`).
A fixture dispatcher establishes the protocol: the order of the writes, the refusals, the duplicate prevention and the check of a returned report.
It does not establish that a reviewer was dispatched or returned, and no result here may be reported as that.

| Area | What the tests cover |
| --- | --- |
| Preparation | The preview shows the facts and writes nothing. A not-ready package launches nothing. A bundle that does not verify, or is not a ready regular bundle, is refused. The reviewer receives the one generated line and nothing else. An unsupported selection stops before a run is consumed. |
| Dispatch refusal | A stale or missing confirmation writes nothing. A launch that the runtime refuses is recorded as failed and not retried. Only allowed transitions are accepted. |
| Duplicate prevention | A repeated action, an ambiguous launch, a session that ended after `launching`, a reconnect and a re-prepared bundle start nothing; two writers cannot create one run; only `--new-run` starts a further run and the earlier record stays byte for byte. |
| Mismatched result | A report that names another candidate, neither id or only one is shown as a mismatch and never as a verdict; abbreviated ids match; ids of the comparison on a candidate line do not mismatch; an oversized report is refused, not truncated. |
| Records | Round trip and refusal of a forged or hand-edited record; requested, selectable and reported are recorded apart; the ledger is private and outside the checkout. |

## 9. The live acceptance exercise

One later, owner-authorized exercise on a real candidate, run through the project-window action, is the evidence that a reviewer was dispatched and returned.
It is not run by this package and needs the owner's separate authorization that names the package, the comparison and the ledger.
It records:

- the dispatch key and the ledger file with its SHA-256, in the state `returned`, with the handle the runtime gave;
- the requested reviewer, what the interface could select, and what the runtime reported or that it reported none;
- the report's SHA-256 and the outcome of the check, and the owner's reading of the verdict;
- the coordinator's own observations, if D2 asks for them, kept apart from what the reviewer claims to have run.

A `mismatched` outcome is evidence that a reviewer ran, not a verdict, and the exercise reports it so.

## 10. Specification: the VS Code view

Not built here. A dedicated view needs these fields, each with where it comes from:

| Field | Source and rule |
| --- | --- |
| Selected package | The package id and revision of the verified bundle, or of the package the owner selected before preparation |
| Next blocker or action | The blockers of `review prepare` (exit 3) while not ready; afterwards the `next:` line of the last run (launch, wait, report, reconcile) |
| Candidate | The candidate commit and tree as full object ids, with the basis |
| Requested reviewer | The record's `requested`, beside `selectable` and `reported`, so a value the runtime did not report reads `not reported` |
| Dispatch state | The state of the last run, its handle, and the number of recorded runs |
| Verdict | The reviewer's verdict, findings and verification limits when `matched`; the word mismatched and its reasons otherwise; never an acceptance |

The view reads the ledger and the output of the commands above and decides nothing itself.

## 11. Specification: quota-aware scheduling

Not built here. A scheduler that recommends launching or deferring a review would show:

| Field | Rule |
| --- | --- |
| Capacity | A number and a unit, labelled `observed` (read from the runtime or provider, with its source) or `owner-supplied` (typed by the owner); never inferred from a request |
| Freshness | When it was observed or supplied and its age; capacity older than a limit the owner sets is shown as stale and does not support a recommendation |
| Shared quota | Whether the quota is shared across hosts or sessions, and which; a quota shared with a host that cannot be observed is shown as `not observed`, and the local figure is a bound and not a total |
| Recommendation | `launch` or `defer` with the figures and the rule that gave it; `defer` when capacity is unknown, stale or smaller than the owner's estimate for the review |

## 12. Not covered

- Delegated Codex dispatch. The established Codex track (`/autonomous-development:review-existing-pr`) stays owner-invoked, and its replacement-ref gap between preparation and review, including the reviewer environment, is unchanged and documented in [review-handoff-contract.md](review-handoff-contract.md) section 2.3.
- The full VS Code interface and the quota scheduler.
- Recording acceptance or approvals, closeout, marking engine work complete from evidence, publication, pushes, pull requests and merge.
- New context files, scanning, URL fetching, credential files and template execution. No earlier verdict and no implementer summary enters a reviewer's input: the reviewer receives the generated line and the bundle's request, whose withheld fields are those of review-handoff-contract.md section 5.
- That the reviewer follows any instruction, stays read-only or reports the model and effort that ran.
- The ledger location is checked by path and not by identity, as the bundle's directory is; a link that is changed meanwhile is not covered.
- A ledger on a file system without the locking and `fsync` guarantees that the ledger relies on.

## 13. Acceptance

| Criterion | Tests (`tests/test_dispatch.py`) |
| --- | --- |
| One owner action takes a package and a comparison through readiness, `prepare`, one dispatch and the return, with `prepare` unchanged | `TestPreparation`, `TestProtocol`, and the unchanged `tests/test_review.py` |
| The facts and the requested reviewer are shown before launch; a blocked preparation launches nothing; the reviewer gets the generated request only | `TestPreparation` |
| Requested, selectable and reported are recorded apart; an unsupported selection is shown before a run is consumed | `TestProtocol`, `TestPreparation`, `TestRecords` |
| The record is written before the launch; the handle survives a wait; an ambiguous launch and a reconnect never start a duplicate | `TestProtocol`, `TestDuplicatePrevention`, `TestRecords` |
| The launch and the verdict are bound to the same candidate and tree; a mismatched report is not a verdict; acceptance stays with the owner | `TestMismatchedResult` |
| Enforced access, instructions and observations are kept apart | `TestWording` |
| Offline coverage uses a fixture dispatcher and does not present it as a live dispatch | this document, section 8, and the module docstring of `tests/test_dispatch.py` |
| Deterministic code launches nothing and does no CLI I/O | `TestDeterministicCode` |
| The view fields, the capacity fields and the Codex limitation are specified and preserved | sections 10, 11 and 12 |
