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

0. **Recover first.** `omnitient review dispatch recover --ledger DIR` lists, from the ledger alone, every run of the whole ledger that may still be active (`launching`, `dispatched`, `ambiguous`), with its package, base, candidate, tree, key, request digest, handle and bundle.
   It needs no bundle and no clean checkout, so a checkout that moved, or a preparation that is now blocked, cannot hide a run.
   A ledger can hold several reviews, and the listing does not know which of them belongs to this action: the skill shows each run and asks the owner which one, if any, is the review of this action, and never picks one itself.
   A listing filtered by `--key` reads only that key's records and shows only that key's problems (a record of the key that cannot be read, or a gap in its numbering); it says that runs of other keys are not included, so a short or empty listing is not a statement about the rest of the ledger. The launch checks still read the whole ledger.
   For the run the owner names, the skill waits, reports it or asks the owner, and prepares nothing new for it (section 4.1). The run's identity is its key, its run number and its handle, as printed; those three are carried unchanged to the wait and to `result`, and no other run, newer or not, is substituted.
   The other runs are not this action's: nothing is waited for, reported or recorded for them, and they do not block a different review.
   A run of the same review that may still be active is found mechanically by the preview, `begin` and `mark --to launching` whatever the owner said (section 4.1).
1. **Prepare.** `omnitient review prepare --track regular --out NEW_DIR`. A package that is not ready (exit 3) or a refused input (exit 1) shows its actionable reason and launches nothing.
2. **Preview.** `omnitient review dispatch preview` reads the verified bundle and the ledger and writes nothing. It shows the facts of section 3 and what a repeated action would do, and ends with one line that says whether a launch confirmation is offered (`launch confirmation: OFFERED` or `NOT OFFERED`).
3. **Confirm.** Only from a preview that printed `OFFERED` and its tokens, the owner confirms the facts shown. A preview that withholds its tokens cannot proceed to this step, whatever the `next:` line of a recorded run says. Nothing is launched without this further confirmation.
4. **Record, then launch.** `begin` writes the run as `prepared`; `mark --to launching --bundle DIR` observes the checkout and records the baseline (section 4.2) together with the state, immediately before the runtime call; the runtime is called once; `mark --to dispatched --handle ID` records its handle. If the checkout cannot be observed, no launch is recorded and none is made.
5. **Wait.** The runtime notifies the session when the reviewer ends; the handle and the baseline are kept in the ledger across the wait, a retry or a reconnect.
6. **Compare, check and report.** When the run is known to have ended, `result` (or `mark --to failed`) observes the checkout again and compares it with the baseline before anything is reported (section 4.2). `result` also checks the report against the prepared candidate and tree and against the run it belongs to (section 5) and records both. It records nothing unless the runtime reported the run completed (`--runtime-status completed`); with `unknown` it writes nothing and says what is not known. The session shows the coordinator's observation first and apart, then the verdict, the findings and the stated verification limits exactly as the reviewer returned them.

The owner copies no generated instruction between sessions.

## 3. What the owner is shown before a launch

The preview prints, one fact per line and escaped like the other commands:

- the package id and the package revision, labelled as a content digest and not a Git identity;
- the base commit, the candidate commit and the candidate tree as full object ids, and the comparison basis (merge base or exact) with its commit and tree;
- the review request file and its SHA-256, and the dispatch key (section 4);
- the requested reviewer (model, effort, route) and what the runtime interface can select and what it hands back;
- whether the documented interface lists the request, and what the current interface establishes, which is only that list. Whether the running session's own tool accepts the alias and effort is not established by Omnitient (the coordinator compares its tool's parameters before launching, which nothing verifies), and the model and effort that ran are established only if the runtime reports them. The preview never says that the runtime honours the request. If the list does not include it, the preview is informational (exit 3, `no usable dispatch token`), no run is consumed, and the owner decides what to request instead;
- the ledger (its resolved path) and its trust boundary (section 4.3), and what the one-line instruction does not bind (section 5.1);
- the checkout the coordinator observes, as it is now (not the baseline), what the baseline and the after check cover, and what two snapshots can establish (section 4.2). If the checkout cannot be observed the preview is informational (exit 3, `no usable dispatch token`) and no run is consumed;
- three separate lists (section 6);
- every recorded run for the key with its state and what the repeated action does next;
- the one generated line the coordinator supplies to the reviewer, the context the runtime may add on its own (section 6), a `dispatch token` that `begin` checks and, when a launch is next, a `launch token` that `mark --to launching` checks.

The preview offers no token while the ledger holds a run of the same review that may still be active, under this request or another, or a record that cannot be read (section 4.1). It then prints the recorded run and says which of the two it is; what the owner decides next is to recover or reconcile that run. The last line says `launch confirmation: NOT OFFERED` whenever no token was printed (exit 0 or 3) and `OFFERED` when the tokens follow; the skill goes to the confirmation only on the latter. The `next:` line of a recorded run describes that record alone, and the preview says so: a `prepared` run recorded after an earlier run that may be active reads `launch` on its own line and is still not offered.
A run that may be active and that the preview finds is not something the owner chose: it can have appeared after the recovery scan. The preview prints `owner selection required` with the run's key, run number, handle, state, request, candidate and tree, and the skill asks the owner whether it is the review of this action. Only a run the owner names is waited for or reported, with exactly that key, run number and handle.
`begin --expect-token` refuses (`dispatch.changed`, nothing written) when the bundle, the instruction, the request, the ledger or the runs recorded for the key are no longer what was shown.

What is recorded, what is shown and what is sent agree before a launch (section 4.3).

## 4. The record

The key is the SHA-256 of the canonical JSON of the package revision, the base commit, the candidate commit, the candidate tree, the track and the request digest.
The request digest is the SHA-256 of `review-request.md` that the manifest lists, so it binds the basis and every other fact in the file.
Preparing the same review again writes an identical request, so it has the same key and finds the same run.
The request also names the checkout's branch and HEAD, so after the checkout moves a new preparation has another digest and so another key. The review is still the same (package revision, base, candidate, tree and track), and so is a reviewer that may still be working on it, which is why section 4.1 looks across keys.

The ledger is a directory chosen by the owner (`--ledger`), outside the checkout (refused, by path, inside the repository under review), owned by the current user with the mode 0700; a directory that others can read or write is refused.
Each run is one file, `KEY.run-NN.json`, mode 0600. It is written whole to a temporary file and flushed, and only then given its final name: exclusively for a new run (a link that fails if the name is taken) and by an atomic rename for an allowed transition, while the file still holds the bytes that were read, under an exclusive lock. An interruption therefore leaves the earlier record or the complete new one, never a partial file under a record's name, and a temporary file left by a crash is removed the next time the ledger is locked (it exists only while its writer holds the lock). Only a name of the pattern the ledger gives its own temporary files (`.tmp-`, the writer's process id, 16 hexadecimal digits and a record's file name) is removed: the directory belongs to the owner, and another file that merely starts with `.tmp-`, or a directory, is left alone.
An earlier run is never changed except by those transitions or removed: a further run is a further file.
A run that is missing from the numbering is a changed ledger and is refused: under the key being launched, and, by the whole-ledger scan, under every other key the ledger holds (section 4.4), because the missing record could be a run that is still active under a request key that a new preparation no longer gives. The problem names the missing run numbers and the records that are there, and it is told apart from a record that is there and cannot be read; what the ledger can and cannot detect, and what the owner does about either, is section 4.5.

A record is schema version 4. Versions 3, 2 (the baseline and the observation) and 1 are still read and shown (section 4.2).
A record of version 3 or later holds the tree of the comparison basis and the directory of a bundle, so a run can be recovered, and its report checked, without preparing again. `begin` records the directory it was given. A run that is resumed may be launched from a bundle prepared again (the same key and so the same request bytes, in another directory), so `mark --to launching --bundle DIR` records the directory it names, which the launch token binds through the instruction the reviewer is given.
Version 4 adds `bundle_at_launch`, which is true when the directory was captured with that transition. Only then is the request read again at the return the one the reviewer was pointed to. A version 3 record holds the directory of the preparation whether or not the run was launched, and nothing in it shows which, because a writer before this change launched without replacing it: its launch bundle is reported as `NOT VERIFIED` (section 5.1) and is not read as if it were the reviewer's, so a report returned for such a run is recorded with an `INCONCLUSIVE request check` and is not a verdict (owner decision R12).
A run of version 1, 2 or 3 that is still `prepared` and is launched by this version becomes a version 4 record with the launch bundle: `mark --to launching` verifies the bundle it names against the record's key, basis and basis commit, and a record of version 1 or 2, which holds no bundle and no tree of the basis, takes both from that verified bundle. So every run this version launches is a version 4 record, whatever version it was prepared under.
A writer that predates version 4 refuses a version 4 record (its reader is strict about fields), which is a fence for the runs this version created or launched and for no others (section 12.3).
It holds, apart from each other:

- `requested`: the route, the model and the effort that were asked for;
- `selectable`: what the documented interface listed when the run was made, and whether that list includes the request (the field is named `honours` for the sake of the stored format; it is not a statement about the running session);
- `reported`: the model and the effort the runtime reported for the run, each `null` (shown as `not reported`) unless it reported one. A value is never inferred from the request, and a recorded value is never replaced;
- `state`, `handle` (when the runtime gave one) and a `history` of timestamped events;
- `baseline`: the coordinator's snapshot of the checkout, recorded once with the transition to `launching` (section 4.2);
- `observation`: the check made when a launched run was recorded as ended, a snapshot or the reason none could be made;
- `bundle` and `bundle_at_launch`: the bundle directory and whether it was captured with the launch (version 4);
- `result`: the outcome of the report check, its reasons, the report and what the coordinator found when it read the approved request bundle again at the return (section 5.1), once one returned.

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
A run recorded as `dispatched` without a handle takes the handle found later with the same command as the other recoveries, `mark --to dispatched --handle ID`. It is recorded as two of these transitions in one locked write (to `ambiguous`, with the note that a recovered handle follows, and back to `dispatched` with the handle), so no transition is added and every reader of version 4 reads the record. The run stays active, its baseline is kept, and a run that already has a handle is never given another one.
A handle names one agent, which belongs to one launch: `mark` refuses a handle that a readable record of the ledger already holds for another run, under this key or any other (`dispatch.handle_in_use`, nothing changed).

### 4.2 The coordinator's check of the checkout (decision D2)

For the first pilot, read-only work is instructed and not enforced, so the coordinator observes the checkout under review (the repository the bundle was prepared from) at two moments and compares them.
That repository is the one the verified request names (its `Repository` line, covered by the request digest in the key): a bundle whose manifest names another one is refused before a launch (`dispatch.bundle_repository`, section 5.3), so the checkout observed is the one the reviewer is directed to (adversarial T-1).
A snapshot holds:

- the checkout's identity: its resolved path and its directory's device and inode;
- the branch HEAD names (or that it is detached) and the full HEAD commit;
- the staged and the unstaged status, each as the status letter and the path;
- the non-ignored untracked paths, listed individually;
- every Git ref name with its object id.

It is taken with the read-only Git questions of `omnitient.gitref` (`status`, `rev-parse`, `symbolic-ref`, `for-each-ref`, and `config --local --list` and `ls-files --stage` to decide whether the others are safe, with hooks, the file system monitor, optional locks and every transport switched off) and changes nothing in the checkout.
A snapshot that would take more than 262144 bytes to record is refused as a baseline, so no launch is recorded for such a checkout.

**Safe observation.** `git status` can start a helper that the repository's own configuration names, and the pinned settings cannot switch those off. Before the first question about the work tree, the snapshot reads the repository's own configuration (which starts nothing) and the index, and refuses (`dispatch.observation_failed`) when the configuration names a filter's `clean`, `smudge` or `process` program, a file-system monitor, an `include` or `includeIf` (which could name any of them) or a per-worktree configuration file, or when the index holds a submodule (Git would then run another Git in it, with that repository's own configuration). At the baseline that stops the launch and the preview gives no token; at the after check it is `COULD NOT BE COMPLETED`. The refusal is not a finding about the repository, and it is the same as any other failure to observe: never a match.
The commit mode of `omnitient start` asks `git status` too and is not changed here (section 12.2).
**An observation is complete or it is refused.** Any diagnostic that Git prints while it reports the status or lists the refs (a warning about a broken ref, an unreadable directory) makes the observation incomplete, because the listing may have left something out. A ref listing that ends in the middle of a line, names a ref twice, or does not hold the ref and commit that HEAD names is refused too.
**Names are kept as Git printed them.** Ref, branch and path names are decoded as the file system names them (`os.fsdecode`), which keeps two names that differ in bytes that are not UTF-8 distinct, so a rename between them is a difference and never a match. They are stored in the record as JSON escapes and shown escaped.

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
| `dispatched` without a handle, `ambiguous` | reconcile: attach the handle with evidence of this launch (`mark --to dispatched --handle ID`), or record that it ended or never started (`mark --to failed`); start none |
| `returned`, `failed` | report; start none |

Only the owner's explicit choice, `begin --new-run`, starts a further run, and only when no run of the review may still be active (below); it keeps the earlier record.
`begin` without it refuses (exit 3) when a run is recorded, and two sessions that act at once cannot both create the same run number.

**One reviewer at a time, with and without `--new-run`.** The owner's decision for this pilot: while a reviewer for the same intended review may still be active, it is recovered or reconciled before any new launch, including an explicit `--new-run`, and this holds for an equal request key and for a drifted one alike. A run may still be active in `launching`, `dispatched` and `ambiguous`.

| Last run of the review | A new run |
| --- | --- |
| `prepared`, never launched | Superseded only by the owner's explicit choice (`begin --new-run`), which keeps the unlaunched record and consumes no reviewer run |
| `returned` or `failed` | Follows an explicit request, with the preview's tokens |
| may be active (`launching`, `dispatched`, `ambiguous`), under this key or another | None: the preview offers neither token, `begin` refuses even with `--new-run` and a token (exit 3, nothing written), and `mark --to launching` refuses a run recorded beside it (`dispatch.run_active`). The owner recovers it (wait with its handle, or record what the run returned), or reconciles it: when the owner establishes that it ended or never ran, `mark --to failed --note` records that, and only then can a new run follow |

An active run of an unrelated review (another package revision, base, candidate, tree or track) is not selected for this action and does not block it.

**Across keys.** The key changes when the checkout moves after a launch (section 4), so a repeated action that prepares again would not find the run by its key. Therefore the preview, `begin` and `mark --to launching` also look at every record of the ledger: a run of the same package revision, base, candidate, tree and track, under another request digest, that is `launching`, `dispatched` or `ambiguous` gives no token and refuses (`dispatch.sibling_active`), whatever the checkout looks like now.
The owner recovers that run (wait, report, or record what happened); there is no token for a second reviewer while one may be active, and an explicit `--new-run` does not change that. A record that cannot be read, and a gap in the numbering of any key the ledger holds, are treated the same way, because either could be such a run; each is shown by name (a gap with the run numbers that are missing), and the owner restores or repairs it as section 4.5 says, never by removing a record. A gap under an earlier request key therefore blocks a launch under the key a drifted preparation gives. `recover` lists these runs, and needs neither a bundle nor a preparation that is ready.
**A new run with other settings.** A prepared run that was never launched keeps the model and effort it was recorded with, and `mark --to launching` refuses others (`dispatch.request_mismatch`). When the owner asks for other settings, the preview says so and prints a `new-run launch token` as well as the `dispatch token`: choosing the new run (`begin --new-run`) is the owner's explicit confirmation that supersedes the unlaunched run, it keeps the unlaunched record, and it consumes no reviewer run until it is launched. The skill runs `begin --new-run` for it and skips `begin` only when the preview printed a `launch token` for a run that is resumed with its recorded settings: `mark --to launching` without `begin` would go to the old run and be refused (`dispatch.request_mismatch`), which is safe and not completable.

### 4.4 Finalizing, showing and listing beside damage

A run that is known to have ended is finalized by its exact key and run number. `result`, `mark` and `show --run` read that run's file alone and write only that file: a damaged record of another run of the same key, or a gap in the numbering, does not stop a healthy selected run from recording its report and its after check. The damage is not hidden: the command lists each record that could not be read, by name and reason, beside the run, and says that it did not stop the command.
`result` cannot then complete its check for the same report already recorded for another run, because a damaged or missing record could hold it. That limitation is recorded with the result, as the reason `INCONCLUSIVE duplicate-report check` with the records that could not be read, and the result is `mismatched`: it is shown when the run returns, by every later `show` after a reconnect, and still after the damaged record is repaired, because a repair does not change what was checked when the report was recorded. The run is still recorded as returned with its report and its after check.
`show` without `--run` lists the readable runs of the key, then the problems, and exits 3 because the listing is not complete.
The fail-closed rule is unchanged where it protects: the preview, `begin` and `mark --to launching` read the whole key and the whole ledger and refuse on a record that cannot be read or on a gap in the numbering under any key, because it could be a run that is still active. The selected run itself must be readable: a damaged file of the run being finalized is refused.

### 4.5 What the ledger can detect, and lost or damaged records

The ledger has no count, sequence or reservation of its own: what it knows is the record files that are there. Runs of one key are numbered from 01 without a gap, so:

| Loss or damage | Detected? |
| --- | --- |
| A record that is there and cannot be read (damaged, of an unknown version, holding another key or run than its name) | Yes, under any key: listed by name with its reason, and every new run and launch refuses |
| A record that is missing while a later run of the same key is recorded (01 and 03 without 02, or 02 without 01) | Yes, under any key: a `numbering gap` that names the missing run numbers and the records that are there, and every new run and launch refuses |
| The newest record of a key, or several newest records, missing | **No.** The numbering that is left has no gap |
| Every record of a key missing, or the ledger directory emptied, replaced or not the one named | **No** |
| A record replaced by an earlier copy of itself (a run that was `dispatched` restored as `prepared`) | **No** |

`recover` states the undetected cases each time it lists runs, because a run that may still be active is then not listed. Only independent evidence shows such a run: the runtime's own record of its agents, which the owner or the session sees, and which Omnitient does not read (residual R11, section 12.2).
**Owner decision for the pilot (R11).** The pilot keeps this documented procedural limit. A durable launch sequence or reservation (a per-key counter or an append-only launch journal) is deferred and not built: the ledger detects what this section lists and no more, and a lost newest record, a lost key or a lost ledger stays undetected. The protection is the procedure: `recover` before preparing, never removing a record, and independent evidence before a run is settled (section 12.3).

**What the owner does.** A record that cannot be read, and a missing record, are each the history of a run that may still be active, so the owner never deletes, moves or renumbers a record to clear a blocker: a numbering without a gap would then hide the missing run instead of settling it, and the commands would offer a second reviewer while the first may be working. Instead:

1. restore the record from a copy (a backup or the earlier file), or repair it, as its owner, from independent evidence of that run; or
2. if it cannot be restored: establish from independent evidence (the runtime's own record of the agents of that review) whether a reviewer of the affected review may still be active, and settle every run that may be active (wait for it, or record how it ended, as **A lost session** in section 12.3 says). Then continue in a new ledger directory, and keep the old one unchanged as history, as section 12.3 says for an earlier coordinator. The new ledger holds no record of the earlier runs, so the duplicate guard there covers only the runs it records; that is the owner's decision, taken on that evidence.

The output of the preview, `begin`, `mark --to launching`, `recover`, `show` and `result` gives this advice in two forms: one for a record that cannot be read and one for a missing record, and neither suggests removal.

### 4.3 Writes that read back, and a launch that agrees with what was shown

- **Every write reads back.** A record is serialised only if the normal reader reads it back unchanged (`dispatch.record_unreadable` otherwise, with nothing written, so the earlier record stays). A run is recorded as `returned` only by `result`, after the report is checked and kept: `mark --to returned` and the library's `advance` refuse it (`dispatch.result_required`).
- **The history has a boundary.** A record holds at most 33 events. A transition that leaves the run open (`dispatched` and `ambiguous` can alternate) is refused from the 32nd event on (`dispatch.history_full`), so the last places are kept for how the run ends: `failed`, or `returned` by `result`. A refusal changes nothing and the key stays usable.
- **A launch agrees with what was shown.** `mark --to launching` needs `--model` and `--effort`, the values about to be sent to the runtime, and `--expect-token`, the preview's `launch token`. It refuses, before the checkout is read, when the run was recorded with another request (`dispatch.request_mismatch`), when the token is not the one for these facts, the instruction and the recorded runs (`dispatch.changed`), or when a later run exists. Runs that were never launched (`prepared`) are left out of the token, so the token printed before `begin` is the one checked after it, whether it launches the run just recorded, a prepared run that is resumed, or a new run recorded beside an unlaunched one. Both tokens contain the ledger's resolved path and the key, which contains the request's digest, so a confirmation given for one ledger or one request is not accepted for another.
  A refusal consumes no reviewer run and leaves the record as it was.
- **A new run the owner chooses.** After a run that ended, or with other settings after a prepared run that was never launched, the preview prints a `new-run launch token` instead of a `launch token`. While a run may be active it prints neither. It is the token `mark --to launching` checks for the run that `begin --new-run` records, because that new run is left out of it like any trailing `prepared` run. So one preview, shown to and confirmed by the owner, carries the whole sequence: `begin --new-run` with the `dispatch token`, then `mark --to launching` with the `new-run launch token`. The skill does not preview again, and the tests run the sequence with exactly those tokens.
- **Interruption and size.** The write protocol of section 4 leaves a usable state when a write is interrupted, and a failed write (a record the reader would not accept, or one that is too large) changes nothing. `MAX_RECORD_BYTES` is the worst case of its parts: a report of at most 262144 bytes can take six times that as JSON text (one control character is six bytes), and each of the two snapshots is indented. A report and two snapshots that were each accepted therefore always fit, and a completed run is not left pending for want of room.
- **The ledger's trust boundary.** The ledger is private to the current user, and every record is checked for consistency when it is read (the key is the digest of its fields, the history follows the transitions, the report matches its digest). Nothing authenticates a record: any process running as the same user can write or replace one, so a record shows what the coordinator wrote and not that nobody else did. A hostile process of the same user is outside what this action defends against; the preview, `recover` and `show` say so.
- **What this shows.** The three agree as declared to the coordinator's own commands; what the runtime then does with its arguments is not observed here, and what it reports of the model and effort stays a separate fact.

## 5. The returned report

`result` checks that the report is a verdict on the prepared candidate and tree, and that it belongs to the run it is recorded for.
The check of the text is a textual check and no more. The outcome is `matched` only when all of these hold:

- a line that says candidate names the candidate commit, and a line that says tree names the candidate tree (an id in full, or a prefix of 12 or more lowercase hexadecimal digits that is not part of a longer word), so the ids appearing anywhere in the report is not enough;
- no token on a line that says candidate or tree is an id of something else (the base, the basis, the package revision and the request's digest are ids of the comparison and are not something else);
- the report states a verdict: a line with the word verdict followed directly by a recognised outcome such as pass, fail, approved, rejected, changes required or not ready (`Verdict: pass`, `my verdict is **changes required**`, `Verdict: not ready`, a `Verdict` heading above its outcome). A complete outcome is read before the words that withhold one, so `Verdict: not ready` is a negative verdict while `Verdict: not given` or `Verdict: not approved` is none. An outcome word elsewhere in a line is not a statement.
  Every occurrence of the word verdict is read, several in one line included (`Preliminary verdict: pass. Final verdict: changes required.`), and the report is read as a whole.
  A verdict that is negated, withheld or still open (`no verdict`, `unable to reach a verdict`, `verdict withheld`, also on a line of its own after the outcome, `Final verdict withheld.`, and a preliminary outcome followed by `Final verdict is still pending`), taken back (`pass is not asserted`), withdrawn, retracted, revised or superseded (in its own clause, or by a later clause that refers back to it, `I withdraw this verdict`, `Verdict: pass.
  Withdrawn.`, `please disregard the above`), named only after other words, or given with opposite outcomes in one line or on different lines, is not stated. Ambiguity gives no established verdict: the report says that the verdict cannot be established from the text, and the owner reads the report. This is deliberately conservative, so a correct report can be shown as a mismatch (`Verdict: pass (nothing withdrawn)`).
  What is said of the verdict itself is read directly after the word: a verdict that is still pending (`The final verdict is still pending`, `Final verdict: awaiting the second check`, `final verdict to be determined`, `the verdict has yet to be given`) is not stated, while open issues under a verdict already stated are not a pending verdict (`Verdict: changes required` and then `This verdict leaves two issues open` is a negative verdict).
  `Verdict: not ready` is a negative verdict, and so is a qualified one; but with the copula, `the verdict is not ready` and `the verdict is ready` can say that the verdict itself is or is not finished, so neither is a verdict.
  A positive outcome that is provisional or conditional is not final and is not stated: a qualifier before the word verdict in its clause (`Preliminary verdict: pass`, also provisional, tentative, interim, initial, draft, partial or conditional) or a condition after the outcome in its clause (`Verdict: pass, pending verification`, `pass, conditional on the remaining check succeeding`, `pass if CI passes`, also once, until, unless, provided, assuming, subject to and awaiting). A negative outcome so qualified still says that the candidate is not ready now, so it stays a negative verdict (`Verdict: not ready until F-1 is fixed`, `changes required, pending fixes`). This too is conservative: `Verdict: pass, nothing pending` is a mismatch;
- the id that directly follows the word candidate or tree is the one the report says it reviewed, so it must be the prepared candidate commit or candidate tree: a line that names another id of the comparison in that role (`Candidate commit: BASE`, `Reviewed tree: CANDIDATE-COMMIT`, `Candidate: CANDIDATE-TREE`, `Tree reviewed: PACKAGE-REVISION`) is a report of something else, even if the right ids stand in a correct header elsewhere (a line that names the base beside the candidate, `the candidate differs from ID`, names nothing in a role).
  Two statements name the basis instead, and there the id must be the basis commit or tree. The comparison-basis clause that the regular request itself prints (`Comparison basis: merge-base, merge base of the base and the candidate: commit ID, tree ID`, or `exact, the base commit itself` in its place) names the basis commit and tree, and says candidate only as the other end of the comparison. And the word tree directly after a basis label (`Basis tree: ID`, `Merge base tree: ID`, `merge-base tree ID`, `Comparison basis tree: ID`, and `Base tree: ID` when the basis is exact) labels the basis tree.
  Nothing else is exempt: a statement of what was reviewed is read as the report's own, also after a basis label elsewhere on the line or after the clause (`Candidate tree: ID`, `Comparison basis: merge-base, reviewed tree: ID`, `using the comparison basis, the reviewed tree was ID`), so a report with the right ids in its header that names the basis tree as the tree it reviewed is mismatched;
- the report does not say that the review, or a check it depends on, could not be performed (a screen for the usual wordings: that the review could not be performed or completed, or that the bundle, the manifest or a SHA-256 failed or did not match), so a report that names the right ids only to say the check failed is not a verdict.

The command adds what it can establish about the run:

- **The end of the run.** `--runtime-status completed` is required, and it is the coordinator's statement that the runtime reported the run ended. With `unknown` nothing is recorded, the run stays as it is, its baseline is kept and its after check stays `PENDING`, and the output says what is not known (whether the reviewer finished, and whether the text is its final report or a part of it).
- **The handle.** When the run has a handle, `--handle` must name it, so a report delivered for another agent is refused (`dispatch.handle_mismatch`) and nothing is changed. A run without a handle is tied to the report only by the run number the coordinator named, and the output says so.
- **A repeated report.** A report whose SHA-256 is already recorded for another run of the same key is mismatched (it may be stale). When another record of the key cannot be read, or is missing from the numbering, the check is not complete: the result is mismatched with the reason `INCONCLUSIVE duplicate-report check`, which is kept with the result (section 4.4).
- **Bounded and linear.** Each line is read once, with its clause boundaries and comparison-basis clauses found once and looked up by bisection, and no two neighbouring parts of a pattern can match the same characters, so a long permitted report on one line is checked in time proportional to its length while the ledger is locked; reasons of one kind are listed up to 20 and the rest are counted, so a result always fits its record. The check stays inside the locked write that records the result, so the duplicate-report check and the record are one atomic step; at the largest permitted report it takes well under a second (section 8).
- **The request.** Section 5.1.

Anything else is `mismatched`, with each reason, recorded and shown as a mismatch and not presented as a verdict on the prepared candidate; the run is still a returned run, and a repeated action does not start another. The report is kept exactly as returned, byte for byte, and shown apart from the check. The command says that the check is textual and cannot establish what the report concludes, so the uncertainty is stated and never hidden behind a bare mismatch; the owner reads the report.
The report is checked against the run's own record (from schema version 3), so it can be recorded when the checkout moved, the preparation is blocked or the bundle is gone; a record written before it held the whole comparison needs `--bundle`.

The report is kept exactly as returned, byte for byte, whatever the check finds: the record's `report` field holds the exact text and `report_sha256` the SHA-256 of its UTF-8 bytes, which the reader checks whenever the record is read. `show` prints an escaped display of it for reading, line by line behind `|`: a control character or another character a terminal could act on is shown as an escape, and line endings and a final newline are not reproduced, so the display is not the stored bytes. The exact text is the `report` field of the record file, and `show` prints its digest.

The request that `prepare` writes does not ask the reviewer to repeat the ids or to state a verdict in a fixed form, and this action does not add to it (the coordinator supplies the generated request and nothing else), so a report that is correct but names neither id, or states no verdict, is shown as a mismatch.
That is a deliberate cost of binding the result without changing the bundle.
The owner can decide to ask `prepare` to request a structured report; that is outside this package (section 12.2).
The check cannot show that the report is complete (a report cut short that still has a verdict and the ids passes), that it is the report of this run beyond the handle, that the review concerns the change, that the findings are right or that the reviewer stayed read-only.

### 5.1 The approved request

The one-line instruction names the request file by its path and its last line, and tells the reviewer to check the file against the SHA-256 in the manifest beside it. It does not name the request's SHA-256, and it cannot without changing the public contract of `review prepare`, so the reviewer reads whatever is at that path.
The coordinator narrows the window and does not close it: `mark --to launching` reads the bundle again (it must verify and have the key's request digest), and `result` reads it again at the return.
A bundle that no longer verifies or no longer holds the approved bytes makes the result `mismatched` (`CHANGED`), because what the reviewer read is then not established as the approved request; that includes content that is missing or invalid, such as a manifest that names a file the file system cannot be given (a lone surrogate, a NUL), which the reader refuses as a problem and never lets escape as an error.
A bundle that is gone, or cannot be read again (every problem is a failure to read a file that is there: a permission denied or an input/output error), is shown as `NOT VERIFIED`: the approved request cannot be verified at the return, so the report is inconclusive (owner decision R12, below). When a file is unreadable and another has changed, the change is established and the result is `CHANGED`, a diagnosis of its own that stays distinct from an inconclusive check. Both outcomes are reached through the actual bundle reader, and in both the completed run is recorded with its report and its after check. The bundle read is the one captured with the launch (`bundle_at_launch`, section 4).
**Owner decision for the pilot (R12).** Whenever the approved request cannot be verified at the return, the result is inconclusive. It uses the existing outcome `mismatched`, with the explicit reason `INCONCLUSIVE request check`, which repeats the request check and so says why the request could not be verified; the result format is unchanged.
What is kept (adversarial T-7): the run is recorded as returned, with the report exactly as returned, its SHA-256, the original baseline, the after check (taken before the result, as for every return), the request check `NOT VERIFIED` with its reason (in the record's `request` field from version 3), and the `INCONCLUSIVE request check` reason. A report that names the candidate and tree and states a verdict is therefore not presented as a verdict on the prepared candidate, neither as a pass nor as a failure.
The immediate output of `result`, every later `show` (also after a reconnect) and the coordinator's handback (the skill's step 7) state the same outcome: `report check: MISMATCHED, request check INCONCLUSIVE`, with the reasons. A verified request with a report that names the candidate and tree and states a verdict is still `matched`, and a bundle that changed is still `CHANGED`.
A record that holds only the directory of the preparation (version 3, or a version 4 record launched without one) is `NOT VERIFIED` too, and the directory is not read: nothing shows that it is the one the reviewer read, so the legacy case is reported as unverified and never as `verified`. A record of version 1 or 2 names no bundle at all and is `NOT VERIFIED` for the same reason. So a new return of a legacy launch whose bundle cannot be verified is inconclusive under the same rule, and the record is written back in its own version: a version 1 or 2 record keeps no request check of its own, which is why the `INCONCLUSIVE request check` reason repeats it. The cost of the rule, accepted for the pilot: a launched run of version 3 or earlier, or a run whose bundle was removed or cannot be read before the return, is never shown as a verdict, and the owner reads its report.
**Historical records are read as written, not rewritten.** A record written before this rule can hold `matched` with a request check that is `NOT VERIFIED` (or, for a record of version 1 or 2, no request check at all). It stays readable, and nothing changes its bytes: reading, `show`, `recover` and a reconnect leave it as it is. `show` prints its outcome as recorded and says what was established: `report check: recorded as matched under the rule before owner decision R12, while the approved request was NOT VERIFIED at the return`; the report names the prepared candidate and tree and states a verdict, but it is not established that the reviewer read the approved request; this version would record such a return as `MISMATCHED` with an `INCONCLUSIVE request check`; and the record is shown as written and is not rewritten, so the verdict is not presented as resting on the approved request. The request check is printed on its own line beside it.
Every diagnostic of the bundle's check (for example a file name from the manifest) is escaped first (a newline or any control character becomes an escape) and then cut, so the one-line check is always printable and a completed run is recorded with its report and its after check whatever the bundle holds. The check is kept as a short text (at most 600 characters), so a long bundle path is not repeated in it: the record holds the path (up to 4096 characters) and `show` prints it on the `approved request bundle` line, and a long reason is cut and says so. A completed run is therefore always recorded. What the reviewer actually read is not observed, and a change made and undone between the readings is not seen.

### 5.2 A completion whose report cannot be recorded

When the runtime reports that the run completed and its report cannot be used (larger than 262144 bytes, not UTF-8, holding a NUL, or not a regular file that can be read), `result` refuses it (`dispatch.report_unreadable`), records nothing and truncates nothing, so the run stays as it was (adversarial T-8). The refusal names the first bytes' SHA-256 when it read any, and the next step: the run has ended without a report this ledger can keep, so the coordinator records that with `mark --to failed --note`, naming the runtime's report of the end and why the report was not recorded. That transition takes the after check and compares it with the original baseline before the run is recorded as ended, like every end of a launched run (section 4.2). After it, the run is `failed`, its baseline, after check and note are kept, `show` prints them, a reconnect finds an ended run and does not wait, and a new run follows only the owner's explicit choice.
The report itself is then not in the ledger: it stays only where the runtime or the coordinator stored it (the file the coordinator wrote). Keeping it, or a reference to it, in the ledger would need storage beyond a record's bound (section 12.2, R13).
**Owner decision for the pilot (R13).** The pilot uses this bounded-record recovery: `mark --to failed --note` ends the run with its after check against the original baseline, the note names the runtime's report of the end and why the report was not recorded (it can carry the SHA-256 the refusal printed), and the coordinator keeps the report file it wrote. Storing an unusable report, or a reference and digest of it, beside the record is deferred and not built, so the ledger keeps no copy of such a report.

### 5.3 Diagnostics of the bundle and the handle

These codes are part of the command-line interface; each is printed on standard error as `error[CODE]` with its message, the command exits 1, and nothing is changed.

| Code | When | Where |
| --- | --- | --- |
| `dispatch.bundle_unreadable` | Every problem of the bundle is a failure to read a file that is there (a permission denied, an input/output error), so what it holds is not known. At the return, the same condition is the request check `NOT VERIFIED`, which makes the result inconclusive (`mismatched` with the `INCONCLUSIVE request check` reason, section 5.1), and not a refusal | `preview`, `begin`, `mark --to launching`, and `result --bundle` |
| `dispatch.bundle_incomplete` | The bundle does not verify under the reader rule: a file missing, changed or invalid, or a name no file can have. At the return it is `CHANGED` | the same |
| `dispatch.bundle_repository` | The manifest's repository is not the repository the request file names (`- Repository: ...`). The checkout the coordinator observes before and after the run must be the one the reviewer is directed to, so such a bundle is refused before a launch, and at the return it is `CHANGED` (adversarial T-1) | the same |
| `dispatch.handle_in_use` | The handle is already recorded for another run of the ledger (section 4) | `mark` |
| `dispatch.report_unreadable` | The report file cannot be used (section 5.2) | `result` |

Review completion accepts nothing: it does not record an approval, mark the candidate accepted or close the package, and the package file is not touched.

## 6. Enforced, instructed and observed

The preview, the report and this contract keep three kinds of statement apart:

- **Enforced by the runtime.** For the subagent route: a new agent that is not a fork does not inherit the coordinator's conversation, and the runtime refuses an alias or effort level that its own tool does not accept (documented, not verified from here; what ran is not reported). Nothing restricts the reviewer to read-only work: a shell cannot be narrowed to read-only by a tool list alone.
- **Instructed to the coordinator, and nothing enforces.** The skill tells the coordinator to supply the reviewer exactly the one generated instruction, to start a fresh agent that is not a fork, and to send the model and effort that the run was recorded with. The runtime does not check any of it. The launch token binds the model, effort and instruction as declared to the coordinator's own commands, and what the runtime received is not observed.
- **Supplied by the runtime on its own.** The runtime can add standing context that this action neither supplies nor controls. In the pilot the reviewer observed the project's instruction files, the user's memory index (including guidance about pushing) and a Git status block with the branch name and recent commit subjects. That is not coordinator history, so the scope holds. The project's instruction files come from the checkout, which in the pilot is the branch under review, so the candidate can control some of what the reviewer is told besides the request; this action does not prevent that (section 12.2). It is also not promised to be the same in every session, and the reviewer's context is not described as identical or isolated.
- **The archive is the coordinator's.** A standing instruction can tell a session to save a summary under an archive path outside the checkout. The reviewer is instructed to work read-only, and that read-only instruction takes precedence; the coordinator, not the reviewer, writes any archive file from the report it received. A write outside the checkout is not observed by section 4.2.
- **Instructed, and nothing enforces.** The request tells the reviewer to work read-only (no edits, commits or pushes, no approval), to verify the bundle and to form its own verdict. An instruction is never worded as a permission.
- **Operator procedures, which the owner and the session follow and nothing enforces** (section 12.3): quiescing earlier coordinator sessions and reconciling active runs before another coordinator version writes to a ledger; independent evidence before a lost session's run is reconciled (of the launch, to attach its handle; of its end, to record it as failed); and a trusted coordinator and skill, chosen before invocation, for a candidate that is not trusted. They are not permissions, checks or guarantees of the runtime or of Omnitient, and no output says that they were followed.
- **Observed by the coordinator afterwards.** The handle and the record, whether the report names the candidate and tree, what the runtime reports of the model and the effort, and the checkout and its refs compared with the baseline taken before the launch (section 4.2). A difference is an observation of the checkout, not a finding about who made it, and a match does not show that the reviewer stayed read-only: the limits of two snapshots apply.

## 7. The runtime interface, as inspected

Inspected without launching a reviewer, from the Agent tool's own definition in Claude Code and from the headless `claude` command's help:

| Capability | In-session subagent tool (the route this action uses) | Separate headless `claude` session (not used) |
| --- | --- | --- |
| Independent context | A new agent that is not a fork does not inherit the coordinator's conversation (the runtime's documented behaviour, not verified from inside). The skill instructs the coordinator to supply exactly the one generated instruction; the runtime does not check that. The runtime can add standing context of its own (section 6); the pilot observed project instructions, a memory index and Git status information, and none of it is promised to be the same in every session | A new session, with the same caveat for what the runtime adds |
| Model selection | An alias only (`sonnet`, `opus`, `haiku`, `fable`); the runtime maps it to its current model. This list is the documented interface; the running session's own tool is compared by the coordinator and not verified | A model name or alias |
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

Every test uses a fixture dispatcher that records what it is given and starts no reviewer, and temporary Git repositories and ledgers (`tests/test_dispatch.py`); none touches a real ledger.
A fixture dispatcher establishes the protocol: the order of the writes, the refusals, the duplicate prevention and the check of a returned report.
It does not establish that a reviewer was dispatched or returned, and no result here may be reported as that.

| Area | What the tests cover |
| --- | --- |
| Preparation | The preview shows the facts and writes nothing. A not-ready package launches nothing. A bundle that does not verify, or is not a ready regular bundle, is refused. The coordinator supplies the one generated line and nothing else; what the runtime adds on its own is not tested. An unsupported selection stops before a run is consumed. |
| Dispatch refusal | A stale or missing confirmation writes nothing. A launch that the runtime refuses is recorded as failed and not retried. Only allowed transitions are accepted. |
| Duplicate prevention | A repeated action, an ambiguous launch, a session that ended after `launching`, a reconnect and a re-prepared bundle start nothing; two writers cannot create one run; only `--new-run` starts a further run and the earlier record stays byte for byte. |
| Mismatched result | A report that names another candidate, neither id or only one is shown as a mismatch and never as a verdict; abbreviated ids match; ids of the comparison on a candidate line do not mismatch; an oversized report is refused, not truncated. |
| Recovery (F-1, T-2) | `recover` lists an ambiguous or waiting run with no bundle, after the checkout moved, with a blocked preparation, and says when a record cannot be read; a drifted preparation (another request digest) offers no token and `begin` and `mark --to launching` refuse while a run may be active; an ended run does not block; a token for one ledger is refused for another. |
| Result binding (F-3, T-3, T-5) | A run whose end is not established is left alone; a handle that is not the run's is refused; a report with no verdict, with ids only on unlabelled lines, with only one id, naming another id, or saying the review could not be performed is never a match, while a verdict that mentions what it could not run still is; the same report is not taken for a second run; a request that changed after the launch is a mismatch, one that is gone is shown as not verified, and an unchanged one as verified; the report is recorded from the record after the bundle is gone. |
| Safe observation (F-2, F-5, F-6, T-1, T-9) | A configured filter is refused and never run (a marker file is not created); each helper, include and worktree configuration key and a submodule are refused; an ordinary configuration is observed; the preview gives no token and nothing is written; a warning about a broken ref or an unreadable directory, a listing cut mid-line and a listing without HEAD's ref are refused; ref and branch names that are not UTF-8 stay distinct, survive the record and are shown escaped. |
| Ledger (T-7, T-8) | An interrupted first write leaves no file that blocks the key; a stray temporary file is removed under the lock; an interrupted replacement keeps the earlier record; the largest accepted report (with each of the worst characters) is recorded and read back; a result that cannot be recorded leaves the run `dispatched`. |
| Capability wording (F-4, T-4) | The preview never says the runtime honours the request; requested, documented-selectable and reported are three lines; the standing context the candidate can control is stated; D1 and D2 wording is unchanged. |
| One reviewer at a time (review 02, owner decision) | While a run of the same review is `launching`, `dispatched` or `ambiguous`, under this key or a drifted one, the preview offers neither token and `begin --new-run` refuses with a token the facts would give; a second run recorded beside an active one is never launched (`dispatch.run_active`); a run the owner reconciled (`mark --to failed`) or one that ended can be followed by a new run, and an unlaunched run is superseded only by the explicit new run |
| Bundle binding (review 02, finding 1) | A resumed run launched from a second same-key directory records that directory; a change to the first copy is not the result's business, a change to the second is a mismatch, and the first copy may be deleted; a bundle that is not the key's is refused; a record of an older schema keeps no bundle |
| Verdict and target (review 02, finding 2) | A report that withholds, negates, takes back or contradicts a verdict, names the outcome only after other words, or presents the base or the basis tree as the candidate or tree is a mismatch with the raw text kept and the uncertainty stated, however the right ids and outcome words stand elsewhere; stated verdicts in the usual forms still match |
| Two reviews in one ledger (review 02, finding 3) | `recover` lists both and selects neither; the run the owner names is recovered with `--key` and reported with its own handle, a handle of the other review is refused, the other review is untouched, and an active run of an unrelated review neither blocks this one nor is waited for |
| Changed settings, as the skill instructs (finding 4) | One preview, `begin --new-run`, `mark --to launching` with the new-run launch token, a launch, a return: the unlaunched run is kept; the skill text states when `begin` is skipped |
| Long bundle path, malformed record, cleanup (findings 5 and 6, threat 7) | A bundle path of 450, 1500 and 3500 characters returns, with the bundle verified, gone or changed; a record with a lone surrogate or other damage is listed as a problem beside a healthy active run; only the ledger's own temporary names are removed |
| Report check, conservative (adversarial 01, review 01 F-1 and F-2) | Every verdict declaration is read, several in one line (`Preliminary verdict: pass. Final verdict: changes required.`), a later `Final verdict withheld.` and a later withdrawal are mismatches, with the raw report kept byte for byte; the comparison-basis line that the regular request itself prints, taken from a real bundle (merge base and exact), does not mismatch a report with the right ids, while a report that labels the basis tree as the candidate tree still does; the valid forms still match |
| Exact-run finalization (adversarial 01, review 01 F-3) | A run beside a damaged sibling (and beside a gap) records its report and its after check by its exact key and run, and is failed or marked the same way; the damage is listed beside it and `show` exits 3 without `--run`; a launch and a new run still refuse; a diagnostic with a newline or a control character, and one of any length, is escaped and bounded, so a changed bundle returns as mismatched with the report and the observation recorded |
| Launch bundle and legacy records (adversarial 01) | A version 4 record says that its bundle was captured at the launch and is checked; a version 3 record that was launched is `NOT VERIFIED` (not read, not `verified`) and still records its report; a version 3 prepared run launched by this version becomes version 4; the flag on a run that was never launched is refused; versions 1 to 3 are read and written back unchanged |
| Skill and recovery output (review 01 F-4 and F-5, adversarial 01) | The preview says `launch confirmation: NOT OFFERED` when it prints no token, also for an earlier active run beside a later prepared one, and `OFFERED` when it prints them; a run that first appears at the preview asks for the owner's selection with its key, run and handle; a key-filtered `recover` says that it lists only that key; the skill text states these rules, the identity carried to wait and result, and the operator boundaries |
| Coordinator code (threat 3) | The preview states residual R9, and says so when the code lies inside the checkout under review |
| Records | Round trip and refusal of a forged or hand-edited record; requested, selectable and reported are recorded apart; the ledger is private and outside the checkout. |
| Report identity and verdicts (round 4, F-1, F-5, F-6) | Only the generated basis clause is exempt: a report with the right ids in its header that names the basis tree as the reviewed tree, also after a basis label or after the clause on one line, is mismatched, while the generated merge-base and exact wording matches; `Verdict: not ready` in its direct, heading and qualified forms is a negative verdict, `not given` and `not approved` stay withheld, a preliminary pass with a pending final verdict is inconclusive, and contradictions and withdrawals keep their rule; single-line reports of 16 000, 64 000 and 256 000 bytes of six shapes are checked in time proportional to their length, with bounded reasons, and a report of 5 000 distinct problems returns with a record that fits |
| Bundle read failures (round 4, F-2) | Through the actual bundle reader: a manifest that names a lone surrogate or a NUL is `CHANGED`, also before a launch; a request, a manifest or a bundle directory denied by its permissions is `NOT VERIFIED` and not a change; a changed request beside a denied file is `CHANGED`; in every case the run is recorded as returned with its report and its after check |
| Duplicate check beside damage (round 4, F-4) | A report that a damaged sibling hides as a replay is recorded as mismatched with the `INCONCLUSIVE` reason, which `show` of the run and of the key still prints after a reconnect and after the sibling is repaired; the earlier record is readable and unchanged |
| Gaps under every key (round 4, F-3) | An old key with run 02 and no run 01, then checkout drift and a new key: the locked transition to launching, the preview and `begin --new-run` refuse and write nothing; `recover` lists the gap, a keyed `recover` of the new key does not read or show the old key, and `show --run` of the old key's healthy run still works; the whole-ledger scan reports a gap under every key |
| Reconnect (round 4, adversarial) | The runtime accepted the launch and the session ended before the handle was recorded: `recover` and the preview find the run without a handle, `mark --to dispatched --handle` attaches the handle the runtime gave while the reviewer runs, the run stays active and the original baseline is used at the return |
| Version transitions (round 4, adversarial) | Against the code of commits `49b9730c56f2` and `1893569ae274`, read from the repository's history: see section 12.3 |
| Report check scaling (run `20261130T112338Z-ff127709`, F-1, T-6) | An incomplete basis clause with long whitespace after `commit` and after the closing `tree`, many complete clauses and many basis labels on one line, and the earlier shapes, at 16 000, 64 000 and 256 000 bytes, in time proportional to their length; the clause pattern has no neighbouring separators that overlap; such a report is recorded through the CLI with its after check |
| Report roles (F-2, T-3) | In pairs: `Basis tree`, `Merge base tree`, `Comparison basis tree` and, for an exact basis, `Base tree` labels with the basis tree, and the generated clauses, match; the same id as the reviewed tree, and every other id of the comparison in the reviewed candidate's or tree's role, mismatch under a correct header |
| Verdict meaning (F-3, T-5) | In pairs: open issues under a stated verdict against a pending final verdict; `Verdict: not ready` against `the (final) verdict is (not) ready`; a qualified negative verdict against a provisional or conditional pass; the report is kept in each case, and a conditional pass is recorded through the CLI as a mismatch with its report and after check |
| Handle recovery (F-4, T-4) | A run recorded as `dispatched` without a handle takes the handle through `mark`, across a reconnect, with the original baseline and the duplicate guard; a retry and another handle are refused with the record unchanged; the record is read by the readers of `49b9730c56f2` and `d8d6a7febab9`; a handle of another run, of this key or another review, is refused (`dispatch.handle_in_use`) |
| Ledger losses (F-5, T-2, operator finding 6) | A gap names the missing runs and is told from damage, each with its advice and neither with removal; a lost newest record is not detected, and `recover` and section 4.5 say so; `dispatch.bundle_unreadable` is asserted at the preview, `begin` and `mark --to launching` |
| Checkout binding (T-1) | The line the check reads is the line `prepare` writes; a manifest that names another checkout is refused before a launch, and one changed after the launch is `CHANGED`, while both snapshots are of the selected checkout |
| Returns that cannot be verified or recorded (T-7, T-8) | A `NOT VERIFIED` request keeps the report, the after check and the request check, and the result is `mismatched` with the `INCONCLUSIVE request check` reason, which `result` and `show` state; a report that is too large or holds a NUL is refused with the next step, the run is unchanged, and `mark --to failed --note` records the end with its after check; a reconnect then reports and launches nothing |
| An unverifiable request is inconclusive (owner decision R12) | Through the CLI: a removed launch bundle and an unreadable one (a permission denied, through the actual reader) each record the run as returned and `mismatched` with the `INCONCLUSIVE request check` reason, the report verbatim with its SHA-256, the original baseline, the after check and the request check; `result` and `show` print the same report-check statement; a reconnect (`recover`, or the preview once the bundle is readable) reports the run, launches nothing and leaves the record byte for byte; a new return of a version 1 launch is inconclusive, kept as version 1, with its reason; a verified match still matches and a changed request is still `CHANGED`; a stored match with a `NOT VERIFIED` check, written by the library of commit `973a4e789168`, is read and shown as written and not rewritten |
| View (T-9) | The specification takes the selected run's state, handle, action and verdict from that run, and shows blockers on the new-launch path |
| Checkout observation (D2) | The baseline is recorded with `launching`, before the runtime is called, and is never replaced; a wait, a retry and a reconnect compare with the original; each observed item (identity, branch, HEAD, staged, unstaged, untracked, refs created, deleted and moved) is reported as a difference and identical snapshots as a match; a failed run is compared before it is reported; a run that may be active is pending; a check that cannot be made is incomplete and never a match; the reviewer's report is stored unchanged and shown after the observation; nothing is reverted or attributed; the limits are stated; a record from before the baseline is read, written back unchanged and never given one. |

## 9. The live acceptance exercise

One later, owner-authorized exercise on a real candidate, run through the project-window action, is the evidence that a reviewer was dispatched and returned.
It is not run by this package and needs the owner's separate authorization that names the package, the comparison and the ledger.
It records:

- the dispatch key and the ledger file with its SHA-256, in the state `returned`, with the handle the runtime gave;
- the requested reviewer, what the interface could select, and what the runtime reported or that it reported none;
- the report's SHA-256 and the outcome of the check, and the owner's reading of the verdict;
- the coordinator's observation of the checkout (decision D2, section 4.2): the baseline, the after check and its outcome, kept apart from what the reviewer claims to have run. The pilot is the evidence that the check works against a real run, which the fixture dispatcher cannot be.

A `mismatched` outcome, including one with an `INCONCLUSIVE request check`, is evidence that a reviewer ran, not a verdict, and the exercise reports it so.

## 10. Specification: the VS Code view

Not built here. A dedicated view needs these fields, each with where it comes from:

| Field | Source and rule |
| --- | --- |
| Selected package | The package id and revision of the verified bundle, or of the package the owner selected before preparation |
| Next blocker or action | On two paths, below: for a run the owner selected, that run's own `next:` line; for a new launch, the first blocker that applies, in order |
| Candidate | The candidate commit and tree as full object ids, with the basis |
| Requested reviewer | The record's `requested`, beside `selectable` and `reported`, so a value the runtime did not report reads `not reported` |
| Dispatch state | Of the selected run when the owner selected one (its state and handle, never those of a later or another run); otherwise of the last run of the key; with the number of recorded runs |
| Verdict | Of the same run as the dispatch state: the reviewer's verdict, findings and verification limits when `matched` with a `verified` request check; for a historical `matched` record whose request check is not `verified`, the report-check statement `show` prints for it (section 5.1), never a plain verdict; the word mismatched and its reasons otherwise, with an `INCONCLUSIVE request check` named as inconclusive; never an acceptance |

The next blocker or action has two paths (adversarial T-9):

- **Recovery of a selected run.** Once the owner has named a run (from `recover`, or at a preview's `owner selection required`), that run's exact key, run number and handle are the view's source for the action, the dispatch state and the verdict, and its own `next:` line (wait, report, reconcile) is the action. Preparation and launch blockers do not hide it, because a selected run is waited for, reconciled or reported from its own record without preparing again, also when the package is no longer ready or the checkout moved; they are shown beside it, as blockers of a new launch.
- **A new launch.** The first that applies, in this order, and a later one never overrides an earlier: (1) the blockers of `review prepare` (exit 3) while the package is not ready; (2) the preview's `no usable dispatch token` reasons (exit 3), such as a selection the interface does not list, a checkout that cannot be observed, or a record or gap that blocks the launch; (3) `owner selection required`, with each run it lists, while the owner has not said which run is this action's; (4) `launch confirmation: NOT OFFERED`, with the reason the preview printed; (5) only after a preview that printed `launch confirmation: OFFERED`, the `next:` line of the last run (launch, wait, report, reconcile). A run's `next:` line describes that record alone, so it is never shown as the action of a new launch while (1) to (4) apply: a `prepared` run beside an earlier active one reads `launch` on its own line and is shown under (4).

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

- **The report check can mismatch a correct report, and can still match a report that is wrong.** On a line that contains the word candidate or tree, every run of 12 to 64 lowercase hexadecimal digits must be an id of the comparison, and the report must say candidate and tree on the lines that name the ids, state a verdict in one of the forms of section 5 and not use the wordings the screen takes for "could not be performed".
  The verdict screen reads clauses, not meaning: a negation it does not list, a sentence that takes a verdict back in other words, or a verdict in a form it does not read (`the review concludes: pass`) is a mismatch or, for an unlisted negation, can pass.
  Either way the owner reads the report, which is kept as returned.
  Legitimate text breaks that: an intermediate commit of a multi-commit range, the manifest's `package_file_sha256`, or the last group of a UUID in a path on a "work tree" line.
  The request does not tell the reviewer about the rule.
  It fails safe: the report is shown as a mismatch, which costs a run and never produces a wrong verdict.
- **Not tested, and not claimed:** that a new session can wait on an agent ID from an earlier session. If it cannot, a run stays `dispatched` with "wait" as the next step until the owner chooses a new run, and the skill never sends a message to an agent to resume it (section 12.2).

### 12.2 Residuals and the owner's decisions

The first live regular review (Codex, candidate `bd199493`) asked for guarantees that the approved package or the supported runtime cannot give. They are not claimed. Each is a residual with the decision that would remove it, for the owner:

| Residual | Why it remains | Decision that would remove it |
| --- | --- | --- |
| **R1.** The reviewer can read other request bytes than the approved ones (T-5). | The one-line instruction names a path and an end marker, not the SHA-256, and the public contract of `review prepare` stays as it is. The coordinator reads the bundle at the launch and at the return (section 5.1). | Ask `review prepare` to name the SHA-256 in the instruction, or to publish the bundle in a location that cannot change after preparation. |
| **R2.** A non-fork reviewer can load standing context that the candidate controls (T-6): the project's instruction files and the memory index. | The runtime supplies it; the subagent tool has no option to leave it out, and a clean base checkout is not part of the package. | Review from a checkout of the base or a clean export, or a headless session that can name which instruction sources to load (decision D1's alternative route). |
| **R3.** A reconnect from a new session may not retrieve the original completion, and messaging a finished agent can re-execute it (T-3). | The runtime returns a handle and a notification, and nothing is stored from the originating session. The skill therefore never messages an agent to resume it, and a handle this session cannot see is reported as unknown. | The headless route with a caller-chosen, stored session ID (D1's alternative), or a runtime that stores the final message. |
| **R4.** The effective model and effort are not observed (T-4). | The alias is mapped by the runtime and the run's identity is not reported; the interface list is documentation. | The same route as R3, if it reports the model that ran. |
| **R5.** A report can be complete in form and incomplete in fact, and the request asks for no fixed report form. | The text check cannot know. | Ask `review prepare` to request a structured report. |
| **R6.** A process running as the same user can forge a record or the bundle. | The ledger is private to the user and checked for consistency, not authenticated. | A separate account, or signed records; neither is in scope. |
| **R7.** The commit mode of `omnitient start` still asks `git status` with the repository's own configuration. | Changing it changes `docs/start-contract.md`, which the package excludes, and would refuse every checkout with a Git LFS filter. | Apply the same refusal to `start`, accepting that such checkouts are refused. |
| **R8.** The snapshot also refuses a checkout with a filter or a submodule, which a reviewer could be launched against without harm. | Fail closed is the only way to promise that no helper starts. | Allow it for a checkout the owner names as trusted. |
| **R9.** A coordinator that runs from an editable install of the checkout under review uses code the candidate controls (review 02, threat 3). | The pilot reviews the branch it runs from, and `omnitient` there is the candidate's own `src`, so the candidate controls the commands that observe the checkout, check the report and keep the record, including the "read-only" ones, and runs them before any warning is read. The preview says so, and states it as observed when the code lies inside the checkout; nothing pins the commands to the base. The pilot assumes trusted local candidate code (section 12.3). | Run the coordinator and the skill from a pinned install or a checkout of the base, selected before the first command, not from the candidate's checkout. |
| **R11.** A lost newest record of a key, a lost key or a lost ledger is not detected, so recovery can list no active run while one is working (adversarial T-2). | The ledger knows only the files that are there (section 4.5): an interior gap is named, a trailing loss leaves none. The protection is procedural: recovery before preparing, no deletion of records (no output advises it), and independent evidence before a run is settled. **Decided for the pilot:** the documented procedural limit (section 4.5); durable launch reservations are deferred. | A durable sequence or reservation apart from the run files (a per-key counter or an append-only launch journal) that every launch checks: new storage, deferred by the owner; writers that predate it would not honour it (R10). |
| **R12.** A report whose request check is `NOT VERIFIED` could be presented as a verdict on the candidate and tree (adversarial T-7). | **Decided for the pilot and built:** whenever the approved request cannot be verified at the return, the result is inconclusive, `mismatched` with the `INCONCLUSIVE request check` reason (section 5.1). What remains is its cost, accepted: a launched run of version 3 or earlier, or one whose bundle was removed or cannot be read, is never shown as a verdict; and a historical record that matched under the earlier rule stays as written, shown with what was established. | A request the coordinator can verify at the return for every launch: a bundle that cannot change after preparation, or an instruction that names the request's SHA-256 (R1). |
| **R13.** A completed run whose report cannot be recorded keeps no copy of it in the ledger (adversarial T-8). | Records are bounded so that each can be read back (section 4.3); `mark --to failed --note` records the end with the after check (section 5.2). **Decided for the pilot:** this bounded-record recovery (section 5.2); storage for unusable reports is deferred. | Store such a report, or a reference and digest, beside the record: new storage, deferred by the owner. |
| **R10.** A coordinator of an earlier version can write a ledger that this version also writes (rollout or rollback) (adversarial 01, round 4). | Both read and write the same files under one lock, and the earlier version still applies fewer rules to an active run (the base of round 4 does not see a gap under another key or keep an incomplete duplicate check). The format fences only the records this version creates or launches (section 4, version 4); a run an earlier writer created and left `prepared` is fenced once this version launches it, and one it created and launched stays readable and writable by both. | The owner's procedure of section 12.3 (quiesce earlier sessions, reconcile active runs, and a separate ledger for a coordinator that cannot read version 4); a runtime-enforced fence would need a version marker in the ledger directory that earlier writers honour, which they do not. |

### 12.3 Pilot operating boundaries

These are procedures for the owner and the coordinating session. They are not enforced by the runtime or by Omnitient, no output states that they were followed, and they are not the guarantees of sections 4 to 6. They are what the first pilot assumes.

**Upgrade or rollback of the coordinator.** Every coordinator version that opens a ledger reads and writes the same files. The lock serializes writers; it does not make an earlier version apply a rule that a later one added (for example, an earlier version still issues a new-run token beside a run that may be active, checks fewer things at `mark --to launching`, does not see a gap under another key, records a result beside damage without the `INCONCLUSIVE` reason, and records a report whose request check is `NOT VERIFIED` as `matched`, without the `INCONCLUSIVE request check` reason). Before another version writes to a ledger:

1. quiesce the earlier coordinator sessions: none of them issues `begin`, `mark` or `result` against that ledger until the owner says so (end the sessions, or leave them idle and do not resume them);
2. reconcile each run that may still be active (`recover`, then wait for its handle, or record how it ended by the means of **A lost session** below), so that no run is `launching`, `dispatched` or `ambiguous` across the change;
3. then choose the ledger by what the other version can read:
   - **a version that reads version 4 records** (this version, and its base, commit `49b9730c56f2`): it may write the same ledger;
   - **a version that predates version 4** (for example commit `1893569ae274`): give it a new, separate ledger directory, and keep the earlier ledger as it is, as history. Its reader refuses every version 4 record (its reader is strict about fields), and its whole-ledger check turns each one into a record it cannot read, which refuses every launch in that ledger, for every review, even after every run was reconciled. Never delete, rewrite or hand-edit a version 4 record to make the ledger usable for it: the records are the history of the runs, and this version reads that ledger again after a later upgrade, with `show`, `recover` and finalization by exact key and run.

What the format adds is a partial fence: a writer that predates version 4 refuses a version 4 record, so it cannot extend or launch beside a run that this version created or launched. Every run this version launches is a version 4 record, including a run of version 1, 2 or 3 that was still `prepared` (section 4). The fence does not cover a run that an earlier writer created and launched: that is a record of version 3 or earlier, which both versions read and either can write, so the quiesce is what protects it. A record this version reads as version 3 is shown with its bundle unverified (section 5.1), and the report of such a run is still recorded, as inconclusive (owner decision R12).
These statements are checked by `tests/test_dispatch.py::TestRound4VersionTransitionsAgainstTheEarlierReaders` against the code of those two commits, read from the repository's own history on temporary ledgers: the base reader reads and writes back unchanged every record this version writes (a returned, a failed, an inconclusive and a promoted legacy run); the reader before version 4 refuses each of them and its whole-ledger read lists each as unreadable, while a new ledger is usable for it and the newer ledger is left byte for byte as it was; and this version reads what both earlier writers wrote. A checkout without that history (a shallow clone, as in CI) skips those tests, and they are not run against an installed earlier release.

**A lost session.** If the session that launched a reviewer ends before it recorded the handle, or before the completion was archived, a reconnect can recover the record and the baseline and cannot retrieve the result. The duplicate guard then blocks a second reviewer until the run is reconciled (R3). Two different reconciliations need two different kinds of evidence, which the owner or the session sees in the runtime's own record of that agent (its launch result, its listing, its notification or its stored output), and never in the ledger's own record, the time that has passed, or the agent being invisible to the new session:

- **To attach the handle of a reviewer that may still be running** (`mark --to dispatched --handle ID`, from `launching`, `ambiguous`, or `dispatched` without a handle): evidence that the runtime accepted this launch and that the agent ID is the one it gave for it, tied to this particular launch.
  That is the launch result of this run's own runtime call, naming the ID, as the session that made the call received it; or a runtime record of that agent that ties it to this launch and to no other, for example one that the runtime shows was started by the session that recorded this run's `launching`, after that record and before the next.
  The one-line instruction is not such evidence on its own: it is generated from the request file's path and the candidate, so every run launched from one bundle has the same line, and an older agent of the same review shows it too (adversarial T-4).
  `mark` refuses a handle already recorded for another run (`dispatch.handle_in_use`), which catches an agent the ledger already knows and no other. No evidence that the run ended is needed: the run stays active, its after check stays `PENDING` against the original baseline, a second reviewer stays blocked, and the session then waits for that handle.
- **To record the run as ended or never started** (`mark --to failed --note`): evidence that it ended or never started, such as the runtime's notification or record that the agent finished or failed, or its refusal of the launch.

The note names the evidence; it is free text, Omnitient cannot check it, and nothing enforces that it names evidence.
Without such evidence the run stays as it is and blocks a second reviewer, and the owner decides outside this action whether to accept that risk. No command, and no message to a handle, retrieves a lost completion.

**Self-review through an editable candidate installation.** The pilot assumes trusted local candidate code. When the coordinator is an editable install of the checkout under review, the candidate's `src` is the code that runs `recover`, `preview` and `show` (which the skill pre-approves) before the owner has read any warning, and it also prints that warning and the observation of the checkout, so the warning is information and not a guarantee. Reviewing a candidate that is not trusted needs a trusted coordinator and a trusted skill selected before the first command: omnitient from a pinned or base installation and the skill from a base checkout, with the session opened there, and the candidate treated as review data. Nothing the skill or the preview prints can establish that provenance, because it comes from the code and the skill whose provenance is in question (R9).

## 13. Acceptance

| Criterion | Tests (`tests/test_dispatch.py`) |
| --- | --- |
| One owner action takes a package and a comparison through readiness, `prepare`, one dispatch and the return, with `prepare` unchanged | `TestPreparation`, `TestProtocol`, and the unchanged `tests/test_review.py` |
| The facts and the requested reviewer are shown before launch; a blocked preparation launches nothing; the reviewer gets the generated request only | `TestPreparation` |
| Requested, selectable and reported are recorded apart; an unsupported selection is shown before a run is consumed | `TestProtocol`, `TestPreparation`, `TestRecords` |
| The record is written before the launch; the handle survives a wait; an ambiguous launch and a reconnect never start a duplicate, also after the checkout moved or a preparation is blocked; a confirmation is bound to the ledger and the request | `TestProtocol`, `TestDuplicatePrevention`, `TestRecords`, `TestRecoveryBeforeAnyNewPreparation`, `TestPreparingAgainAfterTheCheckoutMoved`, `TestConfirmationIsBoundToTheLedger` |
| The launch and the verdict are bound to the same candidate, tree, request and run; a partial, stale, wrong-target or inconclusive report is not a verdict; acceptance stays with the owner | `TestMismatchedResult`, `TestTheReturnedResultBelongsToItsRun` |
| Enforced access, instructions and observations are kept apart; the requested, documented and reported reviewer are three facts | `TestWording`, `TestCheckoutObservation`, `TestWhatTheInterfaceEstablishesIsKeptApart` |
| The observation starts no configured helper, is never a match when it is incomplete, and keeps distinct names distinct | `TestObservationNeverStartsAConfiguredHelper`, `TestAnIncompleteListingIsNeverAMatch`, `TestDistinctGitNamesStayDistinct` |
| A failed or interrupted write keeps usable state, and a completed run always fits its record | `TestTheLedgerSurvivesInterruptionAndSize` |
| D1: the `opus` alias at high effort is requested, with requested, selectable and reported kept apart and an unreported value shown as `not reported` | `TestProtocol`, `TestPreparation` |
| D2: a baseline before the launch kept across waits and reconnects; a comparison before the report, also after a failure; pending for a run that may be active; match, differences and an incomplete check kept apart; findings intact; no blame, no revert; the limits stated; records from before the baseline | `TestCheckoutObservation`, `TestBaselineRules`, `TestRecordsFromBeforeTheBaseline` |
| One reviewer at a time, also for an explicit new run, for an equal and a drifted key; reconcile before a new run; an unrelated review is never selected | `TestOneReviewerAtATimeAlsoForAnExplicitNewRun`, `TestTwoReviewsInOneLedger` |
| The bundle the reviewer is pointed to is the one checked at the return | `TestTheBundleTheReviewerIsPointedToIsTheOneChecked` |
| A withheld, negated or wrong-target report is never a matched verdict, with the raw text kept | `TestAReportThatDoesNotStateAVerdictIsNotOne` |
| The changed-settings new run completes as the skill instructs | `TestChangedSettingsOnANeverLaunchedRunFollowTheSkill` |
| A long bundle path, a malformed record beside a healthy run and cleanup of the ledger's own files only | `TestALongValidBundlePathIsCompletedAndRecorded`, `TestOneMalformedRecordDoesNotEndTheRecovery`, `TestCleanupRemovesOnlyTheLedgersOwnTemporaryFiles` |
| The coordinator running from the candidate's checkout is a stated residual | `TestTheCoordinatorCodeIsStatedAsAResidual` |
| Report check: every verdict declaration, withdrawals, the request's own basis wording | `TestTheReportCheckIsConservativeAndPredictable` |
| A known-ended run is finalized by its exact key and run beside a damaged sibling; diagnostics are escaped and bounded | `TestAHealthyRunIsFinalizedBesideADamagedSibling`, `TestDiagnosticsAreSafeToKeep` |
| The launch bundle is told from a legacy path, which is unverified | `TestTheLaunchBundleIsToldFromALegacyPath` |
| The preview, the key-filtered listing and the skill say what the CLI established; the pilot boundaries are stated as procedures | `TestTheOutputAndTheSkillSayWhatTheCliEstablished`, `TestThePilotBoundariesAreProceduresAndNotEnforcement` |
| Round 4: a wrong reviewed tree, `not ready`, a pending final verdict and long reports | `TestRound4AReportThatNamesAnotherReviewedTreeIsMismatched`, `TestRound4NotReadyAndPendingVerdicts`, `TestRound4TheReportCheckIsLinear` |
| Round 4: an unreadable bundle is told from a changed one, and a completed run is recorded in both cases | `TestRound4ABundleThatCannotBeReadIsToldFromOneThatChanged` |
| Round 4: an incomplete duplicate check is kept; gaps under every key block a launch; keyed recovery reads its key only | `TestRound4AnInconclusiveDuplicateCheckIsKept`, `TestRound4AGapUnderAnEarlierRequestKeyBlocksEveryLaunch`, `TestRound4KeyedRecoveryReadsOnlyItsKey` |
| Round 4: a reconnect attaches a handle with evidence of the launch; version transitions against the earlier readers | `TestRound4AReconnectAttachesAVerifiedHandle`, `TestRound4VersionTransitionsAgainstTheEarlierReaders` |
| Round 4: the view's next action, the escaped display of `show` and the retained decisions | `TestRound4TheOwnerFacingContract` |
| Run `20261130T112338Z-ff127709`: linear report check, report roles, verdict meaning, handle recovery, ledger losses, checkout binding, unverifiable and unrecordable returns, the view | `TestRound5TheReportCheckScalesLinearly`, `TestRound5AReportIsReadInTheRoleItNames`, `TestRound5WhatTheVerdictSaysOfItself`, `TestRound5ARunDispatchedWithoutAHandleIsRecovered`, `TestRound5LedgerLossesAreNamedAndNeverClearedByRemoval`, `TestRound5TheObservedCheckoutIsTheRequestsCheckout`, `TestRound5ReturnsThatCannotBeVerifiedOrRecorded`, `TestRound5TheViewUsesTheSelectedRun` |
| Owner decision R12: an unverifiable request is inconclusive in the result, `show`, a reconnect and a legacy return; a verified match and `CHANGED` are kept; a historical match is read as written | `TestR12AnUnverifiableRequestIsInconclusive`, `TestRound5ReturnsThatCannotBeVerifiedOrRecorded` |
| Offline coverage uses a fixture dispatcher and does not present it as a live dispatch | this document, section 8, and the module docstring of `tests/test_dispatch.py` |
| Deterministic code launches nothing and does no CLI I/O | `TestDeterministicCode` |
| The view fields, the capacity fields and the Codex limitation are specified and preserved | sections 10, 11 and 12 |
