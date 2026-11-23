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
The owner has resolved the two decisions of the package for the first pilot (section 7): the reviewer is requested by the model alias `opus` at high effort (D1), and read-only work is instructed and checked by the coordinator before and after the run (D2, section 4.2).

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
4. **Record, then launch.** `begin` writes the run as `prepared`; `mark --to launching --bundle DIR` observes the checkout and records the baseline (section 4.2) together with the state, immediately before the runtime call; the runtime is called once; `mark --to dispatched --handle ID` records its handle. If the checkout cannot be observed, no launch is recorded and none is made.
5. **Wait.** The runtime notifies the session when the reviewer ends; the handle and the baseline are kept in the ledger across the wait, a retry or a reconnect.
6. **Compare, check and report.** When the run is known to have ended, `result` (or `mark --to failed`) observes the checkout again and compares it with the baseline before anything is reported (section 4.2). `result` also checks the report against the prepared candidate and tree (section 5) and records both. The session shows the coordinator's observation first and apart, then the verdict, the findings and the stated verification limits exactly as the reviewer returned them.

The owner copies no generated instruction between sessions.

## 3. What the owner is shown before a launch

The preview prints, one fact per line and escaped like the other commands:

- the package id and the package revision, labelled as a content digest and not a Git identity;
- the base commit, the candidate commit and the candidate tree as full object ids, and the comparison basis (merge base or exact) with its commit and tree;
- the review request file and its SHA-256, and the dispatch key (section 4);
- the requested reviewer (model, effort, route) and what the runtime interface can select and what it hands back;
- whether the interface honours the request. If it does not, the preview is informational (exit 3, `no usable dispatch token`), no run is consumed, and the owner decides what to request instead;
- the checkout the coordinator observes, as it is now (not the baseline), what the baseline and the after check cover, and what two snapshots can establish (section 4.2). If the checkout cannot be observed the preview is informational (exit 3, `no usable dispatch token`) and no run is consumed;
- three separate lists (section 6);
- every recorded run for the key with its state and what the repeated action does next;
- the one generated line the coordinator supplies to the reviewer, the context the runtime may add on its own (section 6), a `dispatch token` that `begin` checks and, when a launch is next, a `launch token` that `mark --to launching` checks.

`begin --expect-token` refuses (`dispatch.changed`, nothing written) when the bundle, the instruction, the request or the runs recorded for the key are no longer what was shown.

What is recorded, what is shown and what is sent agree before a launch (section 4.3).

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
- `baseline`: the coordinator's snapshot of the checkout, recorded once with the transition to `launching` (section 4.2);
- `observation`: the check made when a launched run was recorded as ended, a snapshot or the reason none could be made;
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

### 4.2 The coordinator's check of the checkout (decision D2)

For the first pilot, read-only work is instructed and not enforced, so the coordinator observes the checkout under review (the repository the bundle was prepared from) at two moments and compares them.
A snapshot holds:

- the checkout's identity: its resolved path and its directory's device and inode;
- the branch HEAD names (or that it is detached) and the full HEAD commit;
- the staged and the unstaged status, each as the status letter and the path;
- the non-ignored untracked paths, listed individually;
- every Git ref name with its object id.

It is taken with the read-only Git questions of `omnitient.gitref` (`status`, `rev-parse`, `symbolic-ref`, `for-each-ref`, with hooks, the file system monitor, optional locks and every transport switched off) and changes nothing in the checkout; the repository's own configuration still applies, as for the commit mode of `omnitient start`.
A snapshot that would take more than 262144 bytes to record is refused as a baseline, so no launch is recorded for such a checkout.

- **Baseline.** `mark --to launching --bundle DIR` takes it and writes it in the same locked write as the state, immediately before the runtime call. It is never replaced: a wait, a retry (a launching run cannot be launched again) and a reconnect find and keep it, and a further run (`--new-run`) has its own. The earlier record stays byte for byte.
- **After check.** `result`, and `mark --to failed` for a run that was launched, take a second snapshot before the run is recorded as ended and record it with the state, so the comparison precedes the report. The comparison is made against the baseline of the record, not against any snapshot taken at a reconnect. A run that ended in failure is compared too.
- **A run that may still be active** (`launching`, `dispatched`, `ambiguous`) keeps its baseline and is shown as `PENDING`, never as a match.
- **A check that cannot be made** (the checkout moved, Git did not answer) is recorded with its reason and shown as `COULD NOT BE COMPLETED`; the run is still recorded as ended and the report is still checked and shown.

The report separates the outcomes, and never merges them:

| Shown as | Meaning |
| --- | --- |
| `MATCH` | The observed items are the same in both snapshots. |
| `OBSERVED DIFFERENCES (n)` | The checkout differs from the baseline, listed one item per line: path or identity, branch, HEAD, staged, unstaged and untracked entries now or no longer listed, and refs that were created, deleted or moved (with the full object ids). Up to 100 are shown; both snapshots are in the record. |
| `COULD NOT BE COMPLETED` | No comparison was made, with the reason. Not a match. |
| `PENDING` | The run may still be active. Not a match. |
| nothing to compare | The run was never launched (`prepared`) or failed before any launch. |

Differences are shown without a cause: they are not assigned to the reviewer or to anyone else, and nothing is reverted, reset or cleaned.
The reviewer's report is stored and shown exactly as returned, after the observation and apart from it.
`result` exits 0 or 3 by the report check only; the observation does not change the exit status, and is printed first.

What two snapshots can establish is stated wherever one is shown:

- they show only what differs between two moments, not who or what made a difference;
- a change that was made and undone between them is not seen;
- the status is by path and letter, not by content, so a further edit of a file that was already listed as changed is not seen;
- ignored files, files outside the checkout and other repositories are not observed;
- changes inside the Git directory itself (its config, hooks and exclude file) are not observed, and one there can hide new files from the after check (an exclude rule added between the snapshots) or run at the owner's next commit (a hook);
- changes before the baseline or after the after check are not covered.

**A failure to ask Git is not an answer.** Only Git's exit status 1 means "detached" for `symbolic-ref` or "no commit yet" for a branch that does not exist; a fatal exit status, a detached HEAD that names no commit, and a branch that exists but names no commit are refused as `dispatch.observation_failed`. At the baseline that stops the launch. At the after check it is recorded as `COULD NOT BE COMPLETED` with the reason, so it is never shown as an observed difference and never as two snapshots that agree.

**Records from before the baseline.** A record written before the baseline existed (schema version 1) is read and shown, and written back with its own version and bytes.
It never gains a baseline: a later observation cannot show how the checkout looked before the launch, so a run that was launched under such a record is shown as `COULD NOT BE COMPLETED`, with that reason, whether it is still active or ended, and no check is invented.
Only a run that is still `prepared` (never launched) is recorded with a baseline, and then as version 2.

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

### 4.3 Writes that read back, and a launch that agrees with what was shown

- **Every write reads back.** A record is serialised only if the normal reader reads it back unchanged (`dispatch.record_unreadable` otherwise, with nothing written, so the earlier record stays). A run is recorded as `returned` only by `result`, after the report is checked and kept: `mark --to returned` and the library's `advance` refuse it (`dispatch.result_required`).
- **The history has a boundary.** A record holds at most 33 events. A transition that leaves the run open (`dispatched` and `ambiguous` can alternate) is refused from the 32nd event on (`dispatch.history_full`), so the last places are kept for how the run ends: `failed`, or `returned` by `result`. A refusal changes nothing and the key stays usable.
- **A launch agrees with what was shown.** `mark --to launching` needs `--model` and `--effort`, the values about to be sent to the runtime, and `--expect-token`, the preview's `launch token`. It refuses, before the checkout is read, when the run was recorded with another request (`dispatch.request_mismatch`), when the token is not the one for these facts, the instruction and the recorded runs (`dispatch.changed`), or when a later run exists. The run being launched (a trailing `prepared` run) is left out of the token, so the token printed before `begin` is the one checked after it, and a resumed run, which skips `begin`, checks the same. For a resumed run the preview itself gives no token when it asks for other settings than the run was recorded with, and says so. A refusal consumes no reviewer run and leaves the record as it was.
- **A new run the owner chooses.** After a run that ended, or one that may still be active, the preview prints a `new-run launch token` instead of a `launch token`. It is the token `mark --to launching` checks for the run that `begin --new-run` records, because that new run is left out of it like any trailing `prepared` run. So one preview, shown to and confirmed by the owner, carries the whole sequence: `begin --new-run` with the `dispatch token`, then `mark --to launching` with the `new-run launch token`. The skill does not preview again, and the tests run the sequence with exactly those tokens.
- **What this shows.** The three agree as declared to the coordinator's own commands; what the runtime then does with its arguments is not observed here, and what it reports of the model and effort stays a separate fact.

## 5. The returned report

`result` checks that the report names the prepared candidate and tree.
It is a textual check and no more: a token is a run of 12 to 64 lowercase hexadecimal digits that is not part of a longer word, and it names an id when it is that id or a prefix of it.
The outcome is `matched` when the report names the candidate commit and the candidate tree, and no token on a line that contains the word candidate or tree is an id of something else.
The base, the basis, the package revision and the request's digest are ids of the comparison and are not something else.
Anything else is `mismatched`, with each reason: neither named, only one named, or another id named on such a line.
A mismatched report is recorded and shown as a mismatch, with its reasons, and is not presented as a verdict on the prepared candidate; the run is still a returned run, and a repeated action does not start another.

The request that `prepare` writes does not ask the reviewer to repeat the ids, and this action does not add to it (the coordinator supplies the generated request and nothing else), so a report that is correct but names neither id is shown as a mismatch.
That is a deliberate cost of binding the result to the candidate without changing the bundle.
The owner can decide to ask `prepare` to request the ids; that is outside this package.
The check does not show that the review concerns the change, that the findings are right or that the reviewer stayed read-only.

Review completion accepts nothing: it does not record an approval, mark the candidate accepted or close the package, and the package file is not touched.

## 6. Enforced, instructed and observed

The preview, the report and this contract keep three kinds of statement apart:

- **Enforced by the runtime.** For the subagent route: a new agent that is not a fork does not inherit the coordinator's conversation, and the runtime accepts a model alias and an effort level. Nothing restricts the reviewer to read-only work: a shell cannot be narrowed to read-only by a tool list alone.
- **Instructed to the coordinator, and nothing enforces.** The skill tells the coordinator to supply the reviewer exactly the one generated instruction, to start a fresh agent that is not a fork, and to send the model and effort that the run was recorded with. The runtime does not check any of it. The launch token binds the model, effort and instruction as declared to the coordinator's own commands, and what the runtime received is not observed.
- **Supplied by the runtime on its own.** The runtime can add standing context that this action neither supplies nor controls. In the pilot the reviewer observed the project's instruction files, the user's memory index (including guidance about pushing) and a Git status block with the branch name and recent commit subjects. That is not coordinator history, so the scope holds; it is also not promised to be the same in every session, and the reviewer's context is not described as identical or isolated.
- **The archive is the coordinator's.** A standing instruction can tell a session to save a summary under an archive path outside the checkout. The reviewer is instructed to work read-only, and that read-only instruction takes precedence; the coordinator, not the reviewer, writes any archive file from the report it received. A write outside the checkout is not observed by section 4.2.
- **Instructed, and nothing enforces.** The request tells the reviewer to work read-only (no edits, commits or pushes, no approval), to verify the bundle and to form its own verdict. An instruction is never worded as a permission.
- **Observed by the coordinator afterwards.** The handle and the record, whether the report names the candidate and tree, what the runtime reports of the model and the effort, and the checkout and its refs compared with the baseline taken before the launch (section 4.2). A difference is an observation of the checkout, not a finding about who made it, and a match does not show that the reviewer stayed read-only: the limits of two snapshots apply.

## 7. The runtime interface, as inspected

Inspected without launching a reviewer, from the Agent tool's own definition in Claude Code and from the headless `claude` command's help:

| Capability | In-session subagent tool (the route this action uses) | Separate headless `claude` session (not used) |
| --- | --- | --- |
| Independent context | A new agent that is not a fork does not inherit the coordinator's conversation (the runtime's documented behaviour, not verified from inside). The skill instructs the coordinator to supply exactly the one generated instruction; the runtime does not check that. The runtime can add standing context of its own (section 6); the pilot observed project instructions, a memory index and Git status information, and none of it is promised to be the same in every session | A new session, with the same caveat for what the runtime adds |
| Model selection | An alias only (`sonnet`, `opus`, `haiku`, `fable`); the runtime maps it to its current model | A model name or alias |
| Effort selection | An effort level | An effort option |
| Access constraint | The agent type's tool list; no way to narrow a shell to read-only | Options for a tool allowlist and a permission mode, not verified to confine a shell |
| Handle | An agent ID, named by the launch result | A caller-chosen or printed session ID |
| Result | The agent's final message, delivered by notification | Whatever the session prints or stores |
| Reports the model and effort that ran | Not known to; recorded as `not reported` | Not established |

Every capability the route does not have stays visible as an owner decision.
The requested model defaults to the alias `opus` and the effort to `high`, which is the owner's stated preference for a review over `sonnet`; both are options of the commands, and the recorded request is the alias, not a pinned model.
The owner's decisions for the first pilot, recorded in the package (revision `bfbb1a65467d`):

- **D1, resolved.** The supported alias `opus` at high effort is the regular reviewer, and the owner accepts selecting by alias for this pilot, so no model version is pinned. Requested, selectable and runtime-reported model and effort stay three recorded facts, and a value the runtime does not report is recorded as `not reported`. The headless full-name route is not required.
- **D2, resolved.** An explicit read-only instruction plus the coordinator's checks before and after the run is accepted for the first live pilot, and enforcement by an allowlist is not required first. Section 4.2 is the check. The decision applies to the first pilot and authorizes no launch.

## 8. Offline test coverage

Every test uses a fixture dispatcher that records what it is given and starts no reviewer, and temporary Git repositories (`tests/test_dispatch.py`).
A fixture dispatcher establishes the protocol: the order of the writes, the refusals, the duplicate prevention and the check of a returned report.
It does not establish that a reviewer was dispatched or returned, and no result here may be reported as that.

| Area | What the tests cover |
| --- | --- |
| Preparation | The preview shows the facts and writes nothing. A not-ready package launches nothing. A bundle that does not verify, or is not a ready regular bundle, is refused. The coordinator supplies the one generated line and nothing else; what the runtime adds on its own is not tested. An unsupported selection stops before a run is consumed. |
| Dispatch refusal | A stale or missing confirmation writes nothing. A launch that the runtime refuses is recorded as failed and not retried. Only allowed transitions are accepted. |
| Duplicate prevention | A repeated action, an ambiguous launch, a session that ended after `launching`, a reconnect and a re-prepared bundle start nothing; two writers cannot create one run; only `--new-run` starts a further run and the earlier record stays byte for byte. |
| Mismatched result | A report that names another candidate, neither id or only one is shown as a mismatch and never as a verdict; abbreviated ids match; ids of the comparison on a candidate line do not mismatch; an oversized report is refused, not truncated. |
| Records | Round trip and refusal of a forged or hand-edited record; requested, selectable and reported are recorded apart; the ledger is private and outside the checkout. |
| Checkout observation (D2) | The baseline is recorded with `launching`, before the runtime is called, and is never replaced; a wait, a retry and a reconnect compare with the original; each observed item (identity, branch, HEAD, staged, unstaged, untracked, refs created, deleted and moved) is reported as a difference and identical snapshots as a match; a failed run is compared before it is reported; a run that may be active is pending; a check that cannot be made is incomplete and never a match; the reviewer's report is stored unchanged and shown after the observation; nothing is reverted or attributed; the limits are stated; a record from before the baseline is read, written back unchanged and never given one. |

## 9. The live acceptance exercise

One later, owner-authorized exercise on a real candidate, run through the project-window action, is the evidence that a reviewer was dispatched and returned.
It is not run by this package and needs the owner's separate authorization that names the package, the comparison and the ledger.
It records:

- the dispatch key and the ledger file with its SHA-256, in the state `returned`, with the handle the runtime gave;
- the requested reviewer, what the interface could select, and what the runtime reported or that it reported none;
- the report's SHA-256 and the outcome of the check, and the owner's reading of the verdict;
- the coordinator's observation of the checkout (decision D2, section 4.2): the baseline, the after check and its outcome, kept apart from what the reviewer claims to have run. The pilot is the evidence that the check works against a real run, which the fixture dispatcher cannot be.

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
- That the reviewer follows any instruction, stays read-only or reports the model and effort that ran. The observation of section 4.2 shows what differs between two snapshots, with the limits listed there; it does not enforce anything.
- The ledger location is checked by path and not by identity, as the bundle's directory is; a link that is changed meanwhile is not covered.
- A ledger on a file system without the locking and `fsync` guarantees that the ledger relies on.

### 12.1 Known limitations

Kept as limits, not corrected here:

- **The report check can mismatch a correct report.** On a line that contains the word candidate or tree, every run of 12 to 64 lowercase hexadecimal digits must be an id of the comparison. Legitimate text breaks that: an intermediate commit of a multi-commit range, the manifest's `package_file_sha256`, or the last group of a UUID in a path on a "work tree" line. The request does not tell the reviewer about the rule. It fails safe: the report is shown as a mismatch, which costs a run and never produces a wrong verdict.
- **The record size budget can be too small in a rare case.** `MAX_RECORD_BYTES` allows twice the report limit and twice the snapshot limit. The record is ASCII-escaped, indented JSON, so a maximum-size report of four-byte characters takes about three times its size, and snapshots of many very short paths grow by more than two times. If both happen, `result` is refused with `dispatch.record_too_large` and the run can only be marked failed.
- **Not tested, and not claimed:** that a new session can wait on an agent ID from an earlier session. If it cannot, a run stays `dispatched` with "wait" as the next step until the owner chooses a new run.

## 13. Acceptance

| Criterion | Tests (`tests/test_dispatch.py`) |
| --- | --- |
| One owner action takes a package and a comparison through readiness, `prepare`, one dispatch and the return, with `prepare` unchanged | `TestPreparation`, `TestProtocol`, and the unchanged `tests/test_review.py` |
| The facts and the requested reviewer are shown before launch; a blocked preparation launches nothing; the reviewer gets the generated request only | `TestPreparation` |
| Requested, selectable and reported are recorded apart; an unsupported selection is shown before a run is consumed | `TestProtocol`, `TestPreparation`, `TestRecords` |
| The record is written before the launch; the handle survives a wait; an ambiguous launch and a reconnect never start a duplicate | `TestProtocol`, `TestDuplicatePrevention`, `TestRecords` |
| The launch and the verdict are bound to the same candidate and tree; a mismatched report is not a verdict; acceptance stays with the owner | `TestMismatchedResult` |
| Enforced access, instructions and observations are kept apart | `TestWording`, `TestCheckoutObservation` |
| D1: the `opus` alias at high effort is requested, with requested, selectable and reported kept apart and an unreported value shown as `not reported` | `TestProtocol`, `TestPreparation` |
| D2: a baseline before the launch kept across waits and reconnects; a comparison before the report, also after a failure; pending for a run that may be active; match, differences and an incomplete check kept apart; findings intact; no blame, no revert; the limits stated; records from before the baseline | `TestCheckoutObservation`, `TestBaselineRules`, `TestRecordsFromBeforeTheBaseline` |
| Offline coverage uses a fixture dispatcher and does not present it as a live dispatch | this document, section 8, and the module docstring of `tests/test_dispatch.py` |
| Deterministic code launches nothing and does no CLI I/O | `TestDeterministicCode` |
| The view fields, the capacity fields and the Codex limitation are specified and preserved | sections 10, 11 and 12 |
