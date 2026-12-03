<!--
SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
SPDX-FileCopyrightText: 2026 SINTEF Ocean AS

SPDX-License-Identifier: MIT
-->

# The coordinated regular-review protocol

Status: implemented as an explicitly versioned, opt-in route beside the dispatch protocol of [review-dispatch-contract.md](review-dispatch-contract.md), with the owner-invoked project skill [`omnitient-review-coordinate`](../.claude/skills/omnitient-review-coordinate/SKILL.md).
It is dispatch protocol 3, with version 1 of its packet, descriptor and payload, decided by the owner as D3 and D4 of the package `omnitient/workflow/project-window-regular-review`.
No reviewer was launched while it was built: every test uses a local fixture executable in place of the client and temporary ledgers, and the live exercise needs the owner's separate authorization (section 10).

What stays as it was:

- the standalone `omnitient review prepare` and its bundle ([review-handoff-contract.md](review-handoff-contract.md)), which this route reads and does not change;
- dispatch protocol 2 and its skill `/omnitient-review-dispatch`, with its records of schema versions 1 to 4;
- the owner-invoked Codex track (`/autonomous-development:review-existing-pr`) and its documented replacement-ref gap between preparation and review ([review-handoff-contract.md](review-handoff-contract.md) section 2.3).

## 1. What is whose

| Part | Where |
| --- | --- |
| Readiness, the comparison and the verified bundle | `omnitient review prepare` (unchanged) |
| The packet, the descriptor, the payload rule, the attribution of a completion and the adjudication of its payload, the record transitions and the wording | `src/omnitient/coordinate.py`, with no I/O |
| The record of a coordinated run (schema version 5) and its strict reader | `src/omnitient/dispatch.py` |
| The change evidence (read-only `diff-tree` and `cat-file`) | `src/omnitient/gitref.py` |
| Starting the one client process, delivering the packet, capturing its output and its end | `src/omnitient/headless.py`, the execution adapter |
| The ledger, its lock and its crash-safe writes | `src/omnitient/ledger.py` (unchanged) |
| Terminal and file I/O, the order of the steps | `src/omnitient/cli.py` |
| Asking the owner, and the decisions the owner takes | the skill, in the coordinating session |

The coordinator prepares and previews the packet; the adapter owns the process.
Validation, adjudication and wording stay offline and free of CLI I/O (`tests/test_coordinate.py::TestRecordsAndDeterminism`).

## 2. The action

0. **Recover first.** `omnitient review dispatch recover --ledger DIR`, unchanged: it lists every run of the ledger that may still be active, coordinated runs included, and prints the ledger's identity, which the preview compares.
1. **Prepare.** `omnitient review prepare --track regular --out NEW_DIR`, unchanged.
2. **Freeze.** `omnitient review coordinate freeze --bundle DIR --out NEW_DIR [--client PROGRAM] --protocol 3` verifies the bundle, reads the change evidence from the repository, builds the packet, checks the client's inputs and writes, to a new private directory outside the repository, the packet (`packet.md`), the launch descriptor (`descriptor.json`) and the coordinator's own file (`coordinator.json`, which holds the local paths).
   A packet that cannot be delivered whole, or a client input that is not bounded, freezes nothing (exit 3, section 3).
3. **Preview.** `omnitient review coordinate preview --launch DIR --ledger DIR --ledger-identity ID [--ledger-reconciled] --protocol 3` writes nothing.
   It checks the frozen launch again (section 4), shows the comparison, the coverage, the descriptor, the requested reviewer, the exact process, the client's input sources, what is enforced, instructed and observed, the checkout as it is now and the recorded runs, and ends with `launch confirmation: OFFERED` and a token, or `NOT OFFERED` and every reason.
4. **Confirm.** Only the owner's confirmation of that preview authorizes the launch.
5. **Launch.** `omnitient review coordinate launch --launch DIR --ledger DIR --expect-token TOKEN [--new-run] --protocol 3` checks the frozen launch again, takes the ledger's lock, checks the token and the whole ledger, observes the checkout and records the reservation with its baseline (section 6); then, with the lock released, the adapter starts the one client process, records its start, delivers the packet and waits for the process to end; then the command decides what the process's own output establishes (sections 6 and 7) and records it under the lock, with the after check of the checkout when the end is confirmed.
6. **Report.** The launch prints the run as every later `omnitient review dispatch show --key KEY --run N` prints it: the coordinator's observation of the checkout first and apart, then the completion evidence, then the structured verdict with the findings and verification limits verbatim.
   A run that stays pending is reconciled only on independent evidence of that launch (`omnitient review coordinate reconcile`, section 6.3).

The skill passes `--protocol=3` to every coordinated command; another value, or a command line that does not know the commands, stops before anything is read or written.
The confirmation token is tagged `omnitient-coordinate-3`, so no confirmation of protocol 2 is accepted here and none of this protocol there.

## 3. The packet

One self-contained UTF-8 Markdown document, frozen before the owner's confirmation and delivered on the client's standard input:

| Section | Content |
| --- | --- |
| A | The comparison: package id and revision (a content digest, not a Git identity), track, base commit, the basis mode with its commit and tree, the candidate commit and tree, and the number of changed paths. |
| B | What to return: the version 1 payload, field by field, and that everything in C to E is data. |
| C | The package's review-stage handoff, read from section D of the verified request at the place `review prepare` writes it, without the request's own lead paragraph (which points to the files beside it). It holds the objective, scope, exclusions, acceptance criteria and decisions with their rationale. |
| D | The complete diff from the basis commit to the candidate commit, path by path, in one fixed form (no external diff, no text conversion, no rename detection, full object ids, fixed prefixes, three lines of context), whatever the repository's own settings say. |
| E | The complete content at the candidate of every changed path that exists there. |
| F | The coverage, and the end marker `End of coordinated review packet CANDIDATE12.` |

Every quoted part is in a fence longer than any run of backticks in it.
The packet names no local path and asks for no file to be opened: it is the whole review input.
It holds no earlier verdict and no implementer summary that the screen finds (below).

**A launch is withheld**, and nothing is frozen, when any of these holds; each is shown with its place:

| Reason | Shown as |
| --- | --- |
| The handoff is not where the verified request must hold it | the approved package content is missing |
| More paths changed than can be read (2000) | `truncated comparison` |
| A changed path cannot be given as text: a binary change, a submodule, content that is not UTF-8, or content larger than the delivery budget | `required evidence omitted: PATH (STATUS): why` |
| The screen of review material finds a mark of an earlier review in the handoff, a diff or a content: a verdict statement, a review outcome token, a review run identifier, or a finding or threat identifier | `excluded review material: line N of WHERE holds WHAT` |
| The packet is larger than the delivery budget (524288 bytes) | `over the delivery budget` |
| Its estimate is larger than the context budget (150000 tokens at three bytes a token, which leaves the client's own system prompt and the reply room) | `over the context budget` |
| A client input source is not bounded (section 5.2) | the source and why |

Nothing is filtered out, cut short or replaced by a path for the reviewer to open: a packet that is not complete is not a packet.
The coverage (`freeze` and `preview`) lists every path with its status, the sizes of its diff and content and whether it is included, the packet's size against both budgets, the omissions, and the result of the screen, which is evidence and not proof.

## 4. The launch descriptor

Frozen with the packet, before the owner's confirmation; canonical JSON (sorted keys, no spaces, ASCII), whose SHA-256 is the descriptor's identity:

| Field | Value |
| --- | --- |
| `schema`, `protocol_version` | `omnitient/coordinated-review-launch`, 1 |
| `launch_id` | A version 4 UUID, generated at the freeze: the session id the client is given. It is single-use: a ledger that records it as any run's handle refuses another launch with it. |
| `package_id`, `package_revision`, `track` | The package and its revision; `regular` |
| `checkout_identity` | The checkout's directory as `device D inode I`; no path |
| `declared_base`, `base_commit` | The base as the owner gave it (as the request's header prints it) and the commit it resolved to |
| `basis_mode`, `basis_commit`, `basis_tree` | `merge-base` or `exact`, and the resolved basis |
| `candidate_commit`, `candidate_tree` | The candidate |
| `packet_sha256`, `packet_bytes` | The frozen packet |
| `reviewer` | Route `headless`, client `claude` and its version, model `opus`, effort `high`, the fixed client arguments, the environment variable names, and the SHA-256 of the payload's JSON Schema |

The local paths (the source bundle, the repository and the client program) are in `coordinator.json` and in the coordinator's records, and not in the descriptor.

**Revalidation.** The preview and the launch read the frozen launch again and withhold it when the descriptor is not the one the coordinator file names, the packet's bytes are not the descriptor's, the bundle no longer verifies or names another comparison, the checkout is another directory, the packet derived again from the bundle and the repository is not the frozen packet, the client program is another one or another version, or an input source is no longer bounded.
A changed packet or descriptor needs a fresh freeze and preview.

**Delivery.** The adapter compares the packet's digest with the descriptor's before it starts anything, and hashes the exact bytes it writes to standard input.
The expected digest and ids reach the client in a second channel, independently of the packet: the descriptor channel, appended to the client's system prompt (`--append-system-prompt`), states the values the payload must repeat.

## 5. The client (decision D3)

### 5.1 The one process

One synchronous print process of Claude Code 2.1.335, started by the adapter:

```text
claude --print --safe-mode --restricted --setting-sources '' --tools '' --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --permission-prompts none --model opus --effort high --output-format json --session-id LAUNCH_ID --json-schema SCHEMA --append-system-prompt DESCRIPTOR_CHANNEL
```

- Standard input: the frozen packet, and nothing else.
- Working directory: a new, empty, private directory outside every repository, removed afterwards if the client left nothing in it.
- Environment: only `HOME`, `LANG`, `LOGNAME`, `PATH` and `USER`.
- The process is the leader of its own session and process group (`start_new_session`); its standard output and standard error are read whole, hashed in full and kept up to a bound, and its end is awaited.
  When it has ended and a descendant still holds a pipe, the adapter ends what is left of the group, so the adapter does not hang.
- The client program is resolved to its real path, and refused when it lies inside the repository under review or when someone other than its owner and root can change it or a directory above it, as the Git program is.

### 5.2 Its input sources

Each source the client can receive is shown by `freeze` and `preview`, and each is bounded or withholds the launch:

| Source | Bound |
| --- | --- |
| Standard input | The vetted packet |
| Appended system prompt | The descriptor channel, generated |
| Structured output schema | Generated; its digest is in the descriptor |
| Settings files of the user, project and local scope | None (`--setting-sources ''`, `--restricted`) |
| CLAUDE.md, skills, plugins, hooks, custom agents and commands, automatic memory | Switched off (`--safe-mode`, `--disable-slash-commands`) |
| MCP servers; built-in tools | None (`--strict-mcp-config` with an empty `--mcp-config`; `--tools ''`, `--restricted`) |
| Project context | None: an empty working directory |
| Environment | The five names above |
| Managed (policy) settings and managed plugins' hooks, which `--safe-mode` and `--restricted` leave in place | Checked before every freeze, preview and launch at `/etc/claude-code/` (`managed-settings.json`, `managed-settings.d`, `managed-mcp.json`, `CLAUDE.md`): present is **unbounded** and withholds the launch |
| The client's own system prompt and the account-email reminder it adds | Accepted under D3; not controlled here |
| The client's version | Asked with `--version` in a neutral directory with the same environment; any version other than 2.1.335 withholds the launch until eligibility is re-established for it |

The stated client-side limits accepted under D3: what the client does with these options is as qualified for 2.1.335 and is not observed per run, and the model and effort that ran are not verified unless the client reports them.
The client reports the model only as the keys of the envelope's `modelUsage`: one key is recorded as the reported model, several or none record `not reported`, and the effort is always `not reported`.
Nothing reported is inferred from the request.

## 6. Did this particular process finish?

### 6.1 The reservation and the process

Under the ledger's lock, before any process exists, the launch writes one record (schema version 5) in the state `launching`, with the D2 baseline of the checkout and the launch id as its handle, and with the ledger directory's identity as the note of its first event.
Every check of the whole ledger is made there first: the token, a run of the same review that may still be active under any key or protocol, a record that cannot be read or a gap in a numbering, and whether the launch id is already recorded.
The process is started only after that write.
When it exists, its start is recorded (`dispatched`, with its process id); a start that could not be recorded (the ledger busy) leaves the reservation as `launching`, which is pending all the same.

### 6.2 The process-owned evidence

When the process has ended, the adapter holds its exit status (or signal), the SHA-256 and size of everything it wrote to standard output and standard error, the first megabyte of its standard output, and the SHA-256 and count of the bytes delivered to its standard input.
That evidence exists only in the adapter that started the process: no command takes pasted output, a process id, a session listing or an echoed id instead.
It is attributed to the launch before anything in it is read:

| The evidence | Decided | Recorded |
| --- | --- | --- |
| The output is larger than the adapter reads, is not UTF-8, does not begin with a JSON value, is not an object, repeats a key at the top, is not a terminal envelope (`type` `result`), or names another session id | **unattributed** | `ambiguous`: pending, the baseline kept, no after check, the completion evidence and its reasons kept, nothing taken from the output |
| A terminal envelope with this launch's session id, and the exit status is not 0, or `is_error` is not `false`, or `subtype` is not `success`, or `terminal_reason` is not `completed` (or not reported); `subtype` alone is not enough | **attributed runtime failure** | `failed`, with the after check of the checkout and the reasons |
| A terminal envelope with this launch's session id, exit status 0, `is_error` false, `subtype` `success` and `terminal_reason` `completed` | **attributed successful completion** | its payload is checked (section 7), and `returned` with the after check |

An unattributed response, a substituted envelope, a lost adapter (interrupted after the reservation or after the start) and a client that survives its adapter all leave the launch pending.
A pending launch blocks a second reviewer of the same review across reconnects, under new launch ids, under drifted request keys and under protocol 2, through the whole-ledger checks of [review-dispatch-contract.md](review-dispatch-contract.md) section 4.1, which read coordinated runs.

### 6.3 Reconnect and reconciliation

Only the adapter that owned the process can record its completion, and nothing resumes the model call to find out whether it ended.
So a pending coordinated run is never waited for: `recover`, `show` and the preview say that it is reconciled on independent evidence.
`omnitient review coordinate reconcile --ledger DIR --key KEY --run N --session-id LAUNCH_ID --note TEXT` records it as `failed`, with the after check against the original baseline, only when the evidence names this launch's session id; evidence of another launch is refused (`coordinate.evidence_mismatch`), and nothing verifies the evidence itself.
After that, a new run follows only the owner's explicit choice: a new freeze, a preview that offers only a `new-run launch token`, and `launch --new-run`.

The ledger keeps the documented continuity limit of owner decision R11 ([review-dispatch-contract.md](review-dispatch-contract.md) section 4.5): a lost newest record, a lost key or a lost ledger is not detected, `recover` says so, and an absent or empty ledger gives no token without the owner's stated first use or reconciliation.
A ledger directory replaced while the process runs is not written: the launch records nothing in the replacement, prints the completion evidence with the advice to keep it, exits 1, and the reserved run stays pending in the directory it was reserved in.

## 7. What verdict did it return?

### 7.1 The payload, version 1

The envelope's `structured_output` must be one JSON object with exactly these fields:

| Field | Rule |
| --- | --- |
| `schema_version` | The integer 1 (not a boolean, not another number) |
| `launch_id`, `request_sha256`, `package_revision`, `base_commit`, `basis_mode`, `basis_commit`, `basis_tree`, `candidate_commit`, `candidate_tree` | Strings equal to the descriptor's `launch_id`, `packet_sha256` and the rest, exactly |
| `status` | `pass`, `changes_required` or `inconclusive` |
| `findings`, `verification_limits` | Arrays of strings, in the reviewer's order; at most 500 items of at most 16384 characters each |

Refused: a missing or unknown field, another version, a wrong type, a repeated key anywhere in the payload, data after the envelope, a value that is not JSON text, and a payload larger than 65536 bytes.
The status is the `status` field and nothing else: no prose, no `result` text, no Markdown, quotation or example verdict in an item changes it, and nothing falls back to the textual report check of protocol 2.

### 7.2 The outcome

| Attributed completion with | Recorded |
| --- | --- |
| A valid payload, and the packet delivered whole as the descriptor names it | `returned`, `matched`; the structured verdict (status, findings and verification limits verbatim) |
| An invalid payload | `returned`, terminal **inconclusive**: `mismatched` with each reason (`INCONCLUSIVE payload: ...`), no items of its own; the raw output is kept as the report |
| A valid payload, and the delivery not verified (fewer bytes, or another digest) | `returned`, inconclusive under owner decision R12: `mismatched` with the `INCONCLUSIVE request check` reason and the delivery check `NOT VERIFIED` |

The raw output is kept byte for byte as the record's report when it is at most 262144 bytes, with its SHA-256; a larger one keeps only its digest and size (owner decision R13), and a valid verdict is kept beside it.
A runtime failure keeps its evidence and reasons, and a confirmed end of every kind keeps its after check.
The coordinator's D2 observation stays apart from the findings everywhere it is shown, also on a failure.

### 7.3 Revalidation under the lock, and replay

The outcome is recorded under the ledger's lock, after the run is read again: it must still be the reserved launch (its descriptor and handle), in the directory it was reserved in, in the state `launching` or `dispatched`.
The same completion evidence delivered again changes nothing (the library's `finalize` returns the record as it is); other evidence for a launch that already has some is refused (`coordinate.completion_recorded`), because a recorded completion is never replaced.
A repeated `launch` of the same frozen launch is refused before anything starts, because its launch id is single-use; the immediate output and every later `show` print the same lines.

## 8. The record and the fences

A coordinated run is a record of schema version 5: the record of version 4 with a `coordinated` section that holds the descriptor and its digest, the source bundle's path, the process id, the completion evidence and the structured verdict.
Its reader checks that the descriptor is the one the record's key, comparison and handle name, that a completion of each kind belongs only to the states above, that only a returned run has a verdict, and that an inconclusive result keeps no items of its own.
Its key is that of protocol 2, with the packet's SHA-256 in the place of the request's: its comparison identity is the same, so the duplicate guard, the recovery listing and `show` of protocol 2 read it.

**Incompatible writers are fenced on launch and recovery:**

- every command of protocol 2 refuses to write a coordinated run (`dispatch.protocol_fenced`: `mark`, including a handle, and `result`), and the coordinated commands refuse to write a run of protocol 2;
- a writer before version 5 (the design baseline `4854d41f55cd` included) refuses a version 5 record as unreadable, so its `mark` changes nothing, its `recover` lists the record as one it cannot read, and its preview, `begin` and `mark --to launching` offer and launch nothing in that ledger;
- in each case the record stays byte for byte as it was.

Records of versions 1 to 4 are read and shown as written and are not rewritten; protocol 2 still writes version 4.
A ledger that a writer before version 5 must use again needs the procedure of [review-dispatch-contract.md](review-dispatch-contract.md) section 12.3 (quiesce, reconcile, and a new ledger for it).

## 9. Enforced, instructed and observed

- **Enforced by the client, as qualified and not observed per run:** no tool, MCP server, settings file, CLAUDE.md, skill, plugin or hook of the user or project, and no slash command; nothing that prompts for a permission is approved.
- **Instructed, and nothing enforces:** to review from the packet alone, to work read-only and to return the version 1 payload with the descriptor's values.
- **Observed by the coordinator:** the process's exit status and the exact bytes it wrote and was given; whether its envelope names this launch's session id and what it says of the run's end; the checkout against the baseline (the limits of two snapshots, [review-dispatch-contract.md](review-dispatch-contract.md) section 4.2, apply); and what the client reports of the model.

## 10. The live acceptance exercise

Not run by this package, and not completed by the fixtures or by the earlier synthetic qualification of the client.
It needs the owner's separate authorization, which names the package, the exact comparison (repository, base, candidate, basis) and the ledger, and it returns one fresh review against the candidate's SHA:

1. `recover`, `prepare`, `freeze`, `preview` as section 2 says, with the owner's confirmation of that preview;
2. one `launch`, which starts exactly one client process;
3. the handback: the dispatch key, the ledger file and its SHA-256, the run's state and launch id; the descriptor's and the packet's SHA-256 and the coverage; the client's version and input sources as shown; the completion evidence (exit status, digests, the attribution); the structured verdict with its findings and verification limits verbatim, or the reasons it is inconclusive; the D2 observation apart; the requested, the selectable and the reported model and effort as separate facts; and the owner's reading of the verdict.

An inconclusive or failed outcome is evidence that a client process ran, not a verdict, and the exercise reports it so.
The owner's acceptance of the candidate stays a separate action.

## 11. Specification: the VS Code view and quota-aware scheduling

Not built here; the fields of [review-dispatch-contract.md](review-dispatch-contract.md) sections 10 and 11 apply, with these for a coordinated run:

| Field | Source and rule |
| --- | --- |
| Protocol | `coordinated, protocol 1 (dispatch protocol 3)` for a record of version 5 |
| Launch | The launch id, the descriptor's and the packet's SHA-256, and the coverage line of the preview |
| Next action | For a pending coordinated run: reconcile on independent evidence of its launch id, never wait |
| Completion | Unattributed, attributed runtime failure or attributed completion, with the exit status and the output's digest |
| Verdict | The structured status with the findings and verification limits verbatim, or `INCONCLUSIVE` with its reasons; never an acceptance |
| Capacity | One packet's estimated tokens against the context budget, beside the scheduler's capacity, which is `observed` or `owner-supplied` and never inferred |

## 12. Limits and residuals

- **The screen is evidence and not proof.** It reads the marks of an earlier review (verdict statements, outcome tokens, run identifiers, finding and threat identifiers) in the handoff, every diff and every content, so a change to a file that legitimately holds such text, such as this repository's own contracts, tests or this protocol's status names, is withheld; a summary or a verdict in other words is not recognised. Narrowing it for code is an owner decision.
- **The budgets withhold large comparisons.** A changed file larger than the delivery budget, or a comparison whose packet exceeds either budget, is not reviewed by this route; raising a budget, or splitting the comparison, is an owner decision.
- **Binary and submodule changes** cannot be represented and withhold the launch.
- **The client's behaviour is as qualified, not observed** (section 5.2); a changed client version or managed policy withholds a launch until the owner re-establishes eligibility.
- **R11, R12 and R13 are kept** as [review-dispatch-contract.md](review-dispatch-contract.md) decides them: the ledger's continuity limit, an unverifiable request as inconclusive, and bounded records.
- **A lost adapter loses the evidence.** The completion evidence is held by the adapter until it is recorded; an interruption leaves the launch pending, and only independent evidence of that launch settles it.
- **The ledger is trusted only as far as the current user**, as before (residual R6).
- **The coordinator's code is the candidate's** when it runs from an editable install of the checkout under review (residual R9).

## 13. Acceptance

The five frozen cases of decision D4, with the tests that exercise them through the CLI (in process), the adapter (with the fixture executable as the client) and the ledger, in `tests/test_coordinate.py`:

| Case | Tests |
| --- | --- |
| 1. Normal return and pinned delivery | `TestNormalReturnAndPinnedDelivery` |
| 2. Substitution, replay and idempotence | `TestSubstitutionReplayAndIdempotence` |
| 3. Ambiguous recovery and duplicate prevention | `TestAmbiguousRecoveryAndDuplicatePrevention` |
| 4. Terminal completion and invalid data | `TestTerminalCompletionAndInvalidData` |
| 5. Eligibility, completeness and compatibility | `TestEligibilityCompletenessAndCompatibility`, `TestRecordsAndDeterminism`, and the unchanged `tests/test_review.py` and `tests/test_dispatch.py` |

A fixture executable establishes the protocol and not that a reviewer ran; section 10 is that evidence.
