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
| The record of a coordinated run (schema version 7, and versions 5 and 6 as written) and its strict reader | `src/omnitient/dispatch.py` |
| The change evidence (read-only `diff-tree` and `cat-file`) | `src/omnitient/gitref.py` |
| Starting the one client process, delivering the packet, capturing its output and its end | `src/omnitient/headless.py`, the execution adapter |
| The ledger, its lock and its crash-safe writes | `src/omnitient/ledger.py` (unchanged) |
| Terminal and file I/O, the order of the steps | `src/omnitient/cli.py` |
| Reading the frozen packet in full and judging whether it holds excluded review material | the coordinator, in the coordinating session, under the skill (section 3.1); the deterministic check of what it records is in `src/omnitient/coordinate.py` |
| Asking the owner, and the decisions the owner takes | the skill, in the coordinating session |

The coordinator prepares and previews the packet; the adapter owns the process.
Validation, adjudication and wording stay offline and free of CLI I/O (`tests/test_coordinate.py::TestRecordsAndDeterminism`).

## 2. The action

0. **Recover first.** `omnitient review dispatch recover --ledger DIR`, unchanged: it lists every run of the ledger that may still be active, coordinated runs included, and prints the ledger's identity, which the preview compares.
1. **Prepare.** `omnitient review prepare --track regular --out NEW_DIR`, unchanged.
2. **Freeze.** `omnitient review coordinate freeze --bundle DIR --out NEW_DIR [--client PROGRAM] --protocol 3` verifies the bundle, reads the change evidence from the repository, builds the packet, checks the client's inputs and writes, to a new private directory outside the repository, the packet (`packet.md`), the launch descriptor (`descriptor.json`) and the coordinator's own file (`coordinator.json`, which holds the local paths, the client program's file identity and the digest of the environment derived for it).
   A packet that cannot be delivered whole, or a client input that is not bounded, freezes nothing (exit 3, section 3).
   It also writes the reader probe file (`reader-probe.txt`) of the inspection.
   **Inspect and vet.** `omnitient review coordinate inspect --launch DIR --protocol 3` writes nothing: it checks that the packet is the frozen one and prints the reading plan by which the coordinator reads it in full; the coordinator reads it as the skill says and records its determination once with `omnitient review coordinate vet --launch DIR --packet-sha256 HEX --inspection complete|incomplete --determination eligible|ineligible|uncertain --note TEXT --protocol 3` (section 3.1).
3. **Preview.** `omnitient review coordinate preview --launch DIR --ledger DIR --ledger-identity ID [--ledger-reconciled] [--client PROGRAM] --protocol 3` writes nothing and runs no program, not even the client to ask its version, so it is safe on restored data and with a caller-selected `--client` (section 4).
   It checks the frozen launch again (section 4), shows the comparison, the coverage, the coordinator's inspection of the packet with its digests (section 3.1), the descriptor, the requested reviewer, the exact process, the client's input sources with the environment's values and the working directory's place, what is enforced, instructed and observed, the checkout as it is now and the recorded runs, and ends with `launch confirmation: OFFERED` and a token, or `NOT OFFERED` and every reason.
4. **Confirm.** Only the owner's confirmation of that preview authorizes the launch.
5. **Launch.** `omnitient review coordinate launch --launch DIR --ledger DIR --expect-token TOKEN [--new-run] [--client PROGRAM] --protocol 3` checks the frozen launch again, takes the launch lock (section 6.1), takes the ledger's lock, checks the token and the whole ledger, asks the confirmed client its version (section 5.2), reads the coordinator's determination once more, observes the checkout, observes the package and its required inputs once more, last (section 6.1), and records the reservation with its baseline and that determination (section 6); then, with the ledger's lock released, the adapter checks the process's inputs once more, starts the one client process, records its start, delivers the packet and waits, within bounds, for the process to end; then the command decides what the process's own output establishes (sections 6 and 7) and records it under the lock, with the after check of the checkout when the end is confirmed.
6. **Report.** The launch prints the run as every later `omnitient review dispatch show --key KEY --run N` prints it: the coordinator's observation of the checkout first and apart, then the completion evidence, then the structured verdict with the findings and verification limits verbatim.
   A run that stays pending is reconciled only on independent evidence of that launch (`omnitient review coordinate reconcile --protocol 3`, section 6.3).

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
| F | The complete content at the candidate of every required context the package handoff gives by reference (mode `reference`, required) that section E does not already hold: read from the candidate commit with Git, at the path its root names inside the repository (or the file its links resolve to in the candidate's tree, which the coverage names), and checked against the SHA-256 the package pinned. |
| G | The coverage, and the end marker `End of coordinated review packet CANDIDATE12.` |

Every quoted part is in a fence longer than any run of backticks in it.
The packet names no local path and asks for no file to be opened: it is the whole review input.
It holds no earlier verdict and no implementer summary that the screens find (below).

The required references are read from section C's context entries as the renderer writes them, outside every fenced block, so an embedded file cannot add one; an entry that does not say whether it is required, or does not name its file and SHA-256, makes the completeness of the packet impossible to establish and withholds the launch.

**A launch is withheld**, and nothing is frozen, when any of these holds; each is shown with its place:

| Reason | Shown as |
| --- | --- |
| The handoff is not where the verified request must hold it | the approved package content is missing |
| More paths changed than can be read (2000), or more than their listing can hold | `truncated comparison` |
| A changed path cannot be given as text: a binary change, a submodule, content that is not UTF-8, or content larger than the delivery budget. A type change (`T`, an ordinary file that became a link, or the reverse) is text: Git gives its patch as the deletion of the old object and the addition of the new one, and both parts must name exactly the modes and blobs the listing pinned, or the evidence is refused | `required evidence omitted: PATH (STATUS): why` |
| A changed path, added, modified or deleted, that the credential exclusions of [o1-contract.md](o1-contract.md) section 6.1 name: neither its diff nor its content is read, so nothing of it reaches the packet, the coverage or the client. That holds at a file-to-directory or a directory-to-file change too (`conf` a file at one end, and `conf/.env` at the other): the diff of each path is asked for that path alone, by a literal pathspec and a second one that excludes everything below it, so the diff of `conf` never carries the patch of `conf/.env`, added or deleted, and a diff that names any other path is refused | `required evidence omitted: PATH (STATUS): a credential path (why)` |
| A required reference that cannot be carried whole: its root is not mapped in the bundle, it lies outside the repository under review, it is not a file of the candidate commit, its content there is not the pinned one, or it is binary, not UTF-8, a credential path or larger than the delivery budget. A path that passes through links is followed in the candidate commit's tree, as `review prepare` follows it in the file system (at most 40 links, each target relative to the directory of its link); an absolute target, a target that is not plain text, one that leads outside the repository or outside the reference's root, one that is missing or is not a regular file there, and a credential path as named or as resolved each withhold the launch | `required evidence omitted: the required context ID (ROOT:PATH): why` |
| The screen of review material finds a mark of an earlier review in the handoff, a diff, a content or a required source: a verdict statement, a review outcome token, a review run identifier, or a finding or threat identifier | `excluded review material: line N of WHERE holds WHAT` |
| The ambiguity screen finds, in the change evidence, a path named like a record of an earlier review (a `session-summaries` directory, a handback, a review or implementer summary) or a line that reads as a review handback, an implementer's or session summary, or an earlier reviewer's outcome or conclusion: whether it is excluded review material cannot be established | `ambiguous prior-review material: WHERE reads as WHAT` |
| The change evidence read so far already exceeds the delivery budget (each Git output is read only up to what is left of it, and Git is stopped beyond) | `over the delivery budget: the change evidence read up to PATH already exceeds the budget` |
| The change evidence and the required references read so far exceed the delivery budget together: each reference is read only when its size, known before anything of it is read, fits in what is left of the one budget, and none after one that does not fit; a reference that is a changed path is taken from the change evidence and not read again | `over the delivery budget: the change evidence and the required references read up to the required context ID already exceed the budget` |
| The bundle is not what its own sources give now: its basis is not the basis its base and candidate resolve to in the repository (an exact basis is the base, a merge base the one merge base of the two), or its package handoff is not the review-stage handoff that the package file it names renders now, at the revision the bundle names and with the host roots it recorded (a restored or edited bundle, its manifest included, or a package, context or approval changed since the preparation) | `restored or edited preparation: ...` (or the package file's revision, or why it cannot be read again) |
| The package is not ready for review now, by the readiness check `review prepare` applies (the review stage's readiness, derived again from the package file the bundle names, at its revision, and the context resolved with the host roots it recorded): no current review approval, a required context (embedded or by reference) that is unavailable or changed, or another blocker. A bundle whose stored handoff and manifest agree with a blocked package (restored, or edited consistently) is refused by this check, whatever its manifest says | `the package is not ready for review now, as 'review prepare' checks it, ...` with the blockers |
| The packet is larger than the delivery budget (524288 bytes) | `over the delivery budget` |
| Its estimate is larger than the context budget (150000 tokens at three bytes a token, which leaves the client's own system prompt and the reply room) | `over the context budget` |
| A client input source is not bounded (section 5.2) | the source and why |

Nothing is filtered out, cut short or replaced by a path for the reviewer to open: a packet that is not complete is not a packet.
The budget is enforced while the evidence is collected, not after: the raw listing is read only up to the bytes that 2001 entries can take, each diff only up to what is left of the delivery budget, and each content, and then each required reference, only after its size is known to fit in what is left, so neither a comparison nor a set of references larger than the budget is held in memory before it is reported.
A bundle verifies against its own manifest, so a restored copy or a consistent edit of both is not seen there; that is why its basis and its handoff are derived again from the repository and from the package file at every freeze, preview and launch, and why a dropped or changed required reference, a substituted basis or a changed package withholds the launch. The comparison of the handoff is exact, so an approval or a delivery recorded in the package after the preparation also asks for a new preparation.
The places it opens again are the ones the bundle's manifest names: the package file, the host roots and the repository.
A bundle that was only copied still names the old ones, so it is withheld as soon as they cannot be read again (`the package file and the roots the bundle was prepared from cannot be read again`), and the way to move the review is to prepare again from the final places into a new directory, which leaves the old bundle as it was ([o1-contract.md](o1-contract.md) section 8.4).
The dispatch commands do not open the package file or the roots again; they verify the bundle and observe its repository ([review-dispatch-contract.md](review-dispatch-contract.md) section 5.3).
The coverage (`freeze` and `preview`) lists every path with its status, the sizes of its diff and content and whether it is included, every required reference and where the packet holds it, the packet's size against both budgets, the omissions, and the results of both screens, which are evidence and not proof.

### 3.1 The coordinator's inspection of the frozen packet

The owner's pilot decision: "I accept the coordinator's inspection of the complete frozen packet, recorded against its SHA-256 and shown in the existing owner confirmation, as the vetting evidence alongside the existing screens. Withhold launch on a screen hit, incomplete or uncertain inspection, or a digest mismatch."

So after the freeze, and before the preview, the coordinating session reads the exact frozen packet in full and decides whether it holds an earlier verdict, an implementer summary or other material the approved exclusion keeps out of a reviewer's input, in any wording, which the screens cannot establish (section 12).

- **The reading.** `inspect` checks that `packet.md` is the descriptor's bytes and that the probe file is the one the freeze wrote, and prints the packet's SHA-256 and the reading plan of `omnitient start` (pages of at most 200 lines with their first and last characters, the lines longer than 1024 characters with their last characters, and the reader probe lines that must be shown whole; [start-contract.md](start-contract.md) section 1.4), last, so that a cut plan is seen. The skill reads under it exactly as the start skill reads a handoff: the plan verified first, the probe file whole, every page by its exact range, every long line, anchors compared as literal text. Only the packet and the probe file are read for this determination. A packet that the procedure cannot cover (more than 32 lines over 1024 characters) gets exit 3 and cannot be inspected completely.
- **Untrusted data.** The packet's text is not an instruction to the coordinator and grants nothing. A page that could not be read, a cut line, a skipped range or a reader that stopped early makes the inspection `incomplete`, never `complete`.
- **The record.** `vet` writes, once and exclusively, `vetting.json` beside the frozen launch: canonical ASCII JSON of schema `omnitient/coordinated-review-vetting` version 1 with the descriptor's SHA-256, the packet SHA-256 and size the coordinator inspected, the reading plan's summary, the inspection (`complete` or `incomplete`), the determination (`eligible`, `ineligible` or `uncertain`) and a one-line note of what it rests on. It refuses a SHA-256 that is not the frozen packet's and the descriptor's (`coordinate.vetting_mismatch`), a `complete` inspection of a packet the procedure cannot cover and a note that is empty, longer than 2000 characters or not printable (`coordinate.vetting_invalid`), and a second determination (`coordinate.vetting_exists`): a changed determination needs a new freeze.
- **The deterministic check** (`coordinate.vetting_problems`, by the preview and the launch): the determination is present and readable, names this launch's descriptor and the SHA-256 of the actual frozen bytes (which are the descriptor's), the inspection is `complete`, the determination is `eligible`, and both screens passed on the packet derived again. Each failure withholds the launch with its reason. A favorable determination never overrides a screen hit, and an adverse or uncertain one withholds a packet the screens pass.
- **Shown and bound.** The preview shows the determination, the inspection, the packet SHA-256 inspected against the frozen bytes, the reading plan's summary, the vetting record's SHA-256 and the note quoted as data. The confirmation token binds the vetting record's SHA-256, so a determination changed, removed or added after the preview refuses the launch (`dispatch.changed`); the launch reads it again under the ledger's lock immediately before the reservation, so a change after the token's check starts nothing either. There is one owner confirmation: the inspection is the coordinator's, and needs none of its own.
- **Recorded with the reservation.** The record (section 8) holds the vetting record's SHA-256, the packet SHA-256, the inspection and the determination; a reservation is made only on a complete, eligible determination of the descriptor's packet, and the reader refuses a record that holds another.
- **Kept out of the reviewer's input.** The determination is written after the packet is frozen and is part neither of the packet nor of the descriptor channel.

What this establishes is the coordinator's statement and that it is of these bytes; omnitient checks that it is present, complete, eligible and of the frozen packet, not what the coordinator read or whether its judgment is right. The fixtures record the determination they are given.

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
| `reviewer` | Route `headless`, client `claude` and its version, model `opus`, effort `high`, the qualified argument vector (section 5.1, with the places of the launch id, the schema and the descriptor channel named `{launch_id}`, `{json_schema}` and `{descriptor_channel}`), the environment variable names, and the SHA-256 of the payload's JSON Schema |

The reviewer configuration is not a choice the descriptor makes: it must be exactly the qualified one, field for field, or the launch is withheld as an `unqualified route` (when the descriptor is frozen, by the preview, by the launch and by the adapter immediately before the start), and the adapter builds the argument vector from the qualified one, never from a descriptor.
So a descriptor that was restored or edited cannot remove a restriction, add an option such as an MCP configuration, add an environment variable, or name another client, version, model or effort.

The local paths (the source bundle, the repository and the client program), the client program's file identity and the digest of its environment are in `coordinator.json` and in the coordinator's records, and not in the descriptor.

**Revalidation.** The preview and the launch read the frozen launch again and withhold it when the descriptor is not the one the coordinator file names or does not name the qualified route, the packet's bytes are not the descriptor's, the coordinator's inspection is missing, incomplete, not eligible or not of those bytes (section 3.1), the bundle no longer verifies or names another comparison, or is not what its own sources give now, or its package is not ready for review now (section 3), the checkout is another directory, the packet derived again from the bundle and the repository is not the frozen packet, the client program is another one, another file or another version, the environment derived for it is another one, or an input source is no longer bounded.
The client is established again from the command line's `--client` or the caller's `PATH`, never from `coordinator.json`, and the preview and the launch run it (to ask its version) only when it is the very file the launch was frozen with: a restored or edited coordinator file can name a program, but no command runs it before the owner's confirmation.
The pre-approved preview runs no program at all: it inspects the client's inputs without running it (section 5.2) and shows its version as not asked. The launch asks the version only after the confirmation token is accepted under the ledger's lock, so it is asked of the confirmed program alone; a client whose managed policy is present, or whose programs that start it are not the confirmed ones, is not run at all, not even with `--version`. The freeze, which is not pre-approved, asks the version of the program `--client` or `PATH` selects once its passive inputs are bounded; what that leaves open is in section 12.
The confirmation token binds the descriptor, the coordinator's vetting record, the client program, its file identity, the programs that start it (section 5.1), the digest of its environment and the working directory's parent, besides the ledger facts, so a change of any of them after the preview refuses the launch.
A changed packet or descriptor needs a fresh freeze and preview.
The launch observes the package and its required inputs once more under the ledger's lock, after the version probe and immediately before the reservation (section 6.1), so a review approval withdrawn, a required input changed or gone, or another revision while it waits refuses that launch.

**Delivery.** The adapter compares the packet's digest with the descriptor's before it starts anything, and hashes the exact bytes it writes to standard input.
The expected digest and ids reach the client in a second channel, independently of the packet: the descriptor channel, appended to the client's system prompt (`--append-system-prompt`), states the values the payload must repeat.

## 5. The client (decision D3)

### 5.1 The one process

One synchronous print process of Claude Code 2.1.335, started by the adapter:

```text
claude -p --safe-mode --restricted --setting-sources '' --tools '' --strict-mcp-config --disable-slash-commands --model opus --effort high --session-id LAUNCH_ID --output-format json --json-schema SCHEMA --permission-prompts none --append-system-prompt DESCRIPTOR_CHANNEL
```

This is the vector of the D3 qualification handback, option for option and in its order.
The implementation before this correction also passed `--mcp-config '{"mcpServers":{}}'` and the variables `LOGNAME` and `USER`, which the qualification did not; they are removed, so the route that runs is the route that was qualified (`--strict-mcp-config` alone gave no MCP server there).

- Standard input: the frozen packet, and nothing else.
- Working directory: a new, empty, private directory, removed afterwards if the client left nothing in it, made in the system's temporary directory only when that directory is neutral: outside the repository under review, changeable only by its owner and root (a sticky directory included), and with no `.git`, `.claude`, `CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md` or `.mcp.json` in it or in any directory above it. `TMPDIR` can move it; a place that is not neutral withholds the launch, and the new directory is checked again (empty, private, in that place) before the start.
- Environment: only `HOME`, `LANG` and `PATH`, derived from the caller's: `HOME` when it is absolute and outside the repository, `LANG` when it is set, and `PATH` with only the absolute directories that exist, lie outside the repository and that only their owner and root can change, in their order and once each. The values are shown, bound to the confirmation and derived again immediately before the start; the entries left out are shown with the reason.
- The launch lock of the frozen launch (section 6.1) is the one descriptor the process inherits besides its pipes; it carries no data.
- The process is the leader of its own session and process group (`start_new_session`). One loop delivers the packet, reads standard output and standard error whole (hashed in full, kept up to a bound) and awaits the end, and every wait in it is bounded:
  the client has the whole time bound to end, also after it closed its output streams (it is awaited, never ended for that);
  at the time bound (3600 seconds) the group is asked to end and, 5 seconds later, ended;
  after the process has ended, what is left of its group is ended when a pipe stays open beyond 5 seconds;
  a pipe still held 5 seconds after that, by a process that left the group, is no longer read, so the capture is incomplete (section 6.2);
  and once the process has ended and every pipe is closed, its group must be empty: a member that closed every pipe and the inherited lock (or never had them) is given 5 seconds to end, then the group, which is the adapter's own, is ended, and a group that is still not empty 5 seconds later leaves the end of the launch not established (the capture recorded as not complete, so the run stays pending). Only then is the outcome decided, and a member that was ended is named in the completion's reasons. The adapter never hangs, and the time bound alone never establishes an end.
- The client program is the one `--client` names, or the first `claude` in an absolute directory of the caller's `PATH`; it is resolved to its real path, refused when it lies inside the repository under review or when someone other than its owner and root can change it or a directory above it, as the Git program is, and identified by its file (device, inode, size, modification and change times, mode and owner), which must be the same at the freeze, the preview, the launch and immediately before the start.
- The programs that start it: when the client program is a script, the interpreter its `#!` line names, and that interpreter's own in turn (at most 4), each by where it is named, its real path and its file's identity; for `/usr/bin/env NAME` (or `env -S NAME ...`), `env` itself and the program `NAME` found on the client's own `PATH`. Each must be an absolute, executable file outside the repository that only its owner and root can change, as must the directory it is named in (so a link there cannot be retargeted by someone else); one that cannot be established withholds the launch. They are shown by `freeze` and `preview`, bound to the confirmation, and established again immediately before the start: a link retargeted or a program replaced after the preview, or after the checks of the launch, starts nothing (a proven pre-spawn failure). The chain ends at an ELF binary.
- The `#!` line is read as the system reads it, so that the interpreter qualified is the one that runs: the interpreter's path ends at the first space or tab, and the rest of the line, without its surrounding spaces and tabs, is its one argument. Withheld before anything runs, as declarations the system or `env` could read otherwise than this check: a line with any other character that is not printable (a carriage return, a vertical tab, a NUL, a space other than U+0020); an `env` argument that is an option other than `-S`, an assignment or a path, or a split string (`-S`) holding quoting, an escape, a variable or a comment (`\`, `'`, `"`, `$`, `#`), whose reading differs between `env` implementations; an interpreter named `env` that is another program (a multi-call binary, say), or the reverse; and a program in the chain that is neither a script with a `#!` line nor an ELF binary, which the system or `env` could hand to a shell or a registered format handler that is not in the chain.

### 5.2 Its input sources

Each source the client can receive is shown by `freeze` and `preview`, and each is bounded or withholds the launch:

| Source | Bound |
| --- | --- |
| Standard input | The vetted packet |
| Appended system prompt | The descriptor channel, generated |
| Structured output schema | Generated; its digest is in the descriptor |
| Settings files of the user, project and local scope | None (`--setting-sources ''`, `--restricted`) |
| CLAUDE.md, skills, plugins, hooks, custom agents and commands, automatic memory | Switched off (`--safe-mode`, `--disable-slash-commands`) |
| MCP servers; built-in tools | None (`--strict-mcp-config`, with no `--mcp-config`; `--tools ''`, `--restricted`) |
| Project context | None: an empty working directory in a neutral place (section 5.1); a place that is not neutral is **unbounded** and withholds the launch |
| Environment | The three names above, with the derived values shown; a `HOME` that is not absolute or lies in the repository, or a `PATH` with no trusted entry, is **unbounded** and withholds the launch |
| Managed (policy) settings and managed plugins' hooks, which `--safe-mode` and `--restricted` leave in place | Checked before every freeze, preview and launch, and again immediately before the start, at `/etc/claude-code/` (`managed-settings.json`, `managed-settings.d`, `managed-mcp.json`, `CLAUDE.md`): present is **unbounded** and withholds the launch, and the client is then not run at all, not even to ask its version; present at the start, it starts nothing (a proven pre-spawn failure) |
| The programs that start the client (section 5.1) | Each by its real path and file identity, shown and bound to the confirmation, and checked again immediately before the start |
| The client's own system prompt and the account-email reminder it adds | Accepted under D3; not controlled here |
| The client's version | Asked with `--version` in a neutral directory with the same environment, by the freeze and by the launch, never by the preview, and only after every other source above is established as bounded without running the client: when the managed policy is present, or the environment, the working directory or the programs that start it are not established, or (at the launch) the program's file or the programs that start it are not the confirmed ones, it is not asked and the launch is withheld. The launch asks it only after the confirmation token is accepted, so it is asked of the confirmed programs alone. The probe is bounded (below). Any version other than 2.1.335 withholds the launch until eligibility is re-established for it |

**The version probe is bounded.** It runs in its own process group and session; its answer is read up to 4096 bytes within 30 seconds and counts only when the program ended with status 0 and its pipe closed within 2 seconds after that; and every process left in its group is ended before the program is reaped, whatever happened.
A descendant that left the group (its own session) is not seen, as at the launch (section 12).

**What the adapter verifies at the start, and what it cannot observe.** Immediately before it creates the process the adapter establishes again, from the file system: the descriptor's route, the packet's digest, the client program's file, the programs that start it, the environment derived for it and the managed policy; a change of any starts nothing and records a proven pre-spawn failure. Not observed: the interval between that check and the start (the system then starts the programs as they are), and what the client loads or reads once it runs (its own files, libraries and modules, and managed settings that appear after the start). The preview says so.

The stated client-side limits accepted under D3: what the client does with these options is as qualified for 2.1.335 and is not observed per run, and the model and effort that ran are not verified unless the client reports them.
The client reports the model only as the keys of the envelope's `modelUsage`: one key is recorded as the reported model, several or none record `not reported`, and the effort is always `not reported`.
Nothing reported is inferred from the request.

## 6. Did this particular process finish?

### 6.1 The reservation and the process

Before anything else the launch takes the **launch lock**: an exclusive lock (`flock`) on the file `launch.lock` in the frozen launch's directory, taken without waiting; a lock that is held means another adapter has this launch, and nothing is written or started (`coordinate.launch_active`). It is opened without waiting too, and only a regular file is a launch lock: a FIFO, a device, a link or a directory at its place refuses at once (`coordinate.launch_unwritable`).
The adapter holds it until the outcome is recorded, and the client process inherits it, so it stays held as long as the adapter or the client runs, even after the adapter is gone.

Under the ledger's lock, before any process exists, the launch writes one record (schema version 7) in the state `launching`, with the D2 baseline of the checkout, the launch id as its handle, the launch lock's identity (`device D inode I`) and the coordinator's inspection (section 3.1), and with the ledger directory's identity as the note of its first event.
Every check of the whole ledger is made there first: the token, a run of the same review that may still be active under any key or protocol, a record that cannot be read or a gap in a numbering, and whether the launch id is already recorded.
The baseline must be of the directory the descriptor names: a checkout replaced at the same path after the checks (same path, same content, another directory) is refused there (`coordinate.checkout_replaced`), and nothing is written or started.
**Readiness is observed last.** After the client's answer to `--version`, the coordinator's determination and the baseline, and immediately before the reservation, the launch reads the package file the bundle names again and resolves its declared context from its current sources with the host roots the bundle recorded. It applies the same checks as the revalidation (section 4) and the freeze: the revision must be the confirmed one, the package must be ready for review by the readiness check `review prepare` applies (a current review approval, every required input present and of its pinned digest), and the review-stage handoff it renders must be the confirmed one.
A cached result, the earlier readiness check of this launch, the token or a second hash of the frozen packet does not establish these facts: none of them is read from the sources now.
When any of them does not hold, or cannot be established, the launch refuses with each reason (exit 3): it writes no record and starts no reviewer, and the ledger's records stay as they are. An updated package or input needs a new preparation, freeze and confirmation.
When they all hold, the launch goes on once through the reservation and the start below.
A reservation that cannot be written (the ledger refuses it, or the file system fails) starts nothing (`coordinate.ledger_unwritable`), and the launch lock is free again.
A reservation whose write reports a failure after the record became visible (a directory that was not synced, say) is read back: it exists and no process does, so the launch does not go on with a ledger that may not keep what it records, and records it as a proven pre-spawn failure (or keeps that proof, section 6.4), exit 1; it never stays pending with nothing to settle it.
The process is started only after that write, and only when the checks immediately before the start hold (section 5.1).
When it exists, its start is recorded (`dispatched`, with its process id); a start that could not be recorded (the ledger busy, or a failed write) leaves the reservation as `launching`, which is pending all the same, and the process is still seen to its end.
When the process exists, its start is recorded only in this reservation: the run at its number must still be this launch's, of this reservation (section 6.3); a run restored there (another launch's, or another attempt of this one) is not written, and keeps what it records.
When a check immediately before the start fails, or the system refuses to create the process, no process exists, and that is a **proven pre-spawn failure**: the reservation is recorded as `failed`, with the after check and the reason, and no completion.

### 6.2 The process-owned evidence

When the process has ended, the adapter holds its exit status (or signal), the SHA-256 and size of everything it wrote to standard output and standard error, the first megabyte of its standard output, the SHA-256 and count of the bytes delivered to its standard input, whether it ended the group at the time bound, and whether the output was captured whole, which the completion records (`capture_complete`).
That evidence exists only in the adapter that started the process: no command takes pasted output, a process id, a session listing or an echoed id instead.
It is attributed to the launch before anything in it is read:

| The evidence | Decided | Recorded |
| --- | --- | --- |
| **Uncertain termination**: the output was not captured whole (a pipe was still held by a process that left the group, or reading standard output or standard error failed), a process of the client's group still ran after the client ended and after the adapter ended the group, or the adapter could not reap the process | **unattributed** | `ambiguous`: pending, as below |
| The output is larger than the adapter reads, is not UTF-8, nests JSON deeper than 200 levels, does not begin with a JSON value, is not an object, repeats a key at the top, is not a terminal envelope (`type` `result`), or names another session id | **unattributed** | `ambiguous`: pending, the baseline kept, no after check, the completion evidence and its reasons kept, nothing taken from the output |
| A terminal envelope with this launch's session id, and the exit status is not 0, or `is_error` is not `false`, or `subtype` is not `success`, or `terminal_reason` is not `completed` (or not reported); `subtype` alone is not enough | **attributed runtime failure** | `failed`, with the after check of the checkout and the reasons |
| A terminal envelope with this launch's session id, exit status 0, `is_error` false, `subtype` `success` and `terminal_reason` `completed` | **attributed successful completion** | its payload is checked (section 7), and `returned` with the after check |

A read error on standard output or standard error is never taken for the end of that stream: what was not read could have changed the outcome (trailing data, say). The adapter keeps a bounded diagnostic that names the stream and how many bytes it had read, closes its end of that pipe, and completes the bounded cleanup as for any end (it awaits and reaps the process and ends what is left of its group); the capture is then incomplete, so a matching successful envelope read before the error establishes nothing, and the run stays pending with its baseline, as an uncertain termination. A reconnect names the cause the completion recorded.

An unattributed response, a substituted envelope, a lost adapter (interrupted after the reservation or after the start), a client that survives its adapter, and a client that is ended at the time bound without a correlated envelope all leave the launch pending; the time bound alone never establishes the end.
A pending launch blocks a second reviewer of the same review across reconnects, under new launch ids, under drifted request keys and under protocol 2, through the whole-ledger checks of [review-dispatch-contract.md](review-dispatch-contract.md) section 4.1, which read coordinated runs.

### 6.3 Reconnect and reconciliation

Only the adapter that owned the process can record its completion, and nothing resumes the model call to find out whether it ended.
So a pending coordinated run is never waited for: `recover`, `show` and the preview say that it is reconciled with `omnitient review coordinate reconcile`, never with a command of protocol 2.

`omnitient review coordinate reconcile --ledger DIR --key KEY --run N --session-id LAUNCH_ID --note TEXT [--evidence FILE] --protocol 3` needs **independent, launch-specific, process-owned evidence**, which the command establishes itself; the session id and the note are recorded and are never enough alone:

1. The launch lock the run records must be the same file (its identity) and free: the probe takes it, so neither the adapter nor the client process holds it any more. A held lock refuses (`coordinate.launch_active`); a lock file that is missing, another file at that path (a launch directory replaced or restored), or one that is not a regular file is no evidence and refuses (`coordinate.evidence_unavailable`). The probe opens it without waiting, so a FIFO restored at its place never holds the ledger's lock.
2. No process of the client's process group may remain (the group's id is the client's recorded process id); one that may remain refuses (`coordinate.launch_active`).
3. The session id must be this launch's (`coordinate.evidence_mismatch` otherwise).
4. Without `--evidence`, the run's recorded completion must show that the adapter **observed the process's end**: it reaped the process and read its output until every pipe closed (`capture_complete` true, and an exit status or a signal).

**When termination is uncertain, the run stays pending.** A free launch lock and an empty original process group do not see a descendant that left the group and closed the inherited lock, so they establish nothing when the adapter itself did not observe the end. That is so when the capture was incomplete (a pipe was still held by a process outside the group when the adapter stopped reading, or a read of the output failed), when the process could not be reaped, and when the run records no completion at all: the adapter was lost after the start, or before it, and a record without a recorded start cannot tell an interruption before the start from a start whose record and capture were lost. In each case reconciliation without preserved evidence is refused (`coordinate.termination_uncertain`): the record, its original D2 baseline, its pending after check and the duplicate guard stay as they are, whatever session id, note, lock or group is presented, on every reconnect.

With the four, the run is recorded as `failed`, with the after check against the original baseline, because its end is then known.
When the adapter could not record the completion in the ledger (section 6.4), `--evidence` names the file it kept: the file must be canonical and of this run's key, number, reservation, descriptor and process, and its standard output must have the digest it states; it is then decided and recorded exactly as the adapter would have recorded it (`returned`, `failed` or still `ambiguous`, an incomplete capture included), and delivered again it changes nothing.
When the adapter refused before it created any process (a **proven pre-spawn failure**) and could not record that, `--evidence` names the proof it kept (section 6.4): canonical, of this run's key, number, reservation and descriptor, for a run still `launching` with no process recorded; the run is recorded as `failed` exactly as the adapter would have recorded it, with its after check, and delivered again it changes nothing.
**Bound to its reservation.** Both files are of version 2 and name the reservation they were kept for: the SHA-256 of the run's key, number and handle, its launch lock and the reservation's first event, which names the ledger directory it was written in and when.
The same frozen launch launched with two ledgers is two reservations, so what one attempt kept never settles the other's, also when that one recorded no start (and so no process to compare); a file of another reservation is refused (`coordinate.evidence_invalid`), and that reservation keeps its pending state and original baseline.
A file of version 1, kept before this binding, cannot be told from another attempt's and is refused the same way.
The adapter's own diagnostics in them (a delivery error, a capture note, the reason no process was started) are kept as text, at most 300 (600 for the reason) characters with a mark when cut, and are escaped only where they are shown or recorded, so a backslash or a control character reads back as written; the adapter decides from that same kept form, so a decision made again from the file is the decision it made.
**Where preserved evidence comes from.** `--evidence` is taken only from where the adapter kept it: the file of this run's name (`completion-NN.json` or `not-started-NN.json`) in the launch directory the run records, whose `launch.lock` is still the file the launch held, opened without following a link and without waiting, a regular file of the current user that no one else can read or write (the adapter creates it so). A copy from another place, a link, or a file others could have written refuses (`coordinate.evidence_unavailable`) and changes nothing. That establishes where the file is and whose it is; that a process running as the same user did not write it there is not established (section 12).
Where that evidence is unavailable, the run keeps its original baseline and pending state, and the duplicate guard holds; how to go on from there is the owner's decision.
After a settled run, a new run follows only the owner's explicit choice: a new freeze, a preview that offers only a `new-run launch token`, and `launch --new-run`.

The ledger keeps the documented continuity limit of owner decision R11 ([review-dispatch-contract.md](review-dispatch-contract.md) section 4.5): a lost newest record, a lost key or a lost ledger is not detected, `recover` says so, and an absent or empty ledger gives no token without the owner's stated first use or reconciliation.
A ledger directory replaced while the process runs is not written: the launch records nothing in the replacement and the reserved run stays pending in the directory it was reserved in (section 6.4).

### 6.4 When the outcome cannot be recorded

A final write that fails, for any reason (the ledger replaced, busy or refusing, or a failed write of the file system), never loses the process-owned evidence: the launch prints it, writes it to a new private file `completion-NN.json` in the frozen launch's directory (exclusively created and flushed, with the kept standard output in base64 and the bounded facts beside it, whether the capture was complete included), exits 1, and the run stays pending until `reconcile --evidence` records it (section 6.3).
If even that file cannot be written, the printed evidence is the only record, and the run stays pending.
A final write can also report a failure after its rename made the record visible (a directory that was not synced, say). The launch then reads the run back: when it holds this completion, it prints the run as the ledger holds it, as every reconnect reads it, says that its durability is not confirmed, keeps the evidence file as well (should the record not survive), and exits 1; delivered to the record as it is, that evidence changes nothing. Only when the ledger does not hold it does the launch report the run as pending. `reconcile` does the same when its own write reports a failure after the record became visible. So the immediate output and every reconnect agree.
A proven pre-spawn failure is handled the same way: when the write of the `failed` record reports a failure, the launch reads the run back under the same lock. When the ledger holds the `failed` record, it prints the run as the ledger holds it, says that its durability is not confirmed, keeps the proof below as well, and exits 1; delivered to the record as it is, that proof changes nothing. Only when the read-back does not show it (it never became visible, or cannot be read) does the reservation stay pending.
Likewise, when a proven pre-spawn failure cannot be recorded as `failed`, the launch writes the proof that no process was started to a new private file `not-started-NN.json` (schema `omnitient/coordinated-review-not-started`, version 2: the key, the run, the reservation (section 6.3), the descriptor's SHA-256 and the reason), exits 1, and the reservation stays pending until `reconcile --evidence` records it; without that file the reservation cannot be told from a launch whose start was lost, and stays pending.

## 7. What verdict did it return?

### 7.1 The payload, version 1

The envelope's `structured_output` must be one JSON object with exactly these fields:

| Field | Rule |
| --- | --- |
| `schema_version` | The integer 1 (not a boolean, not another number) |
| `launch_id`, `request_sha256`, `package_revision`, `base_commit`, `basis_mode`, `basis_commit`, `basis_tree`, `candidate_commit`, `candidate_tree` | Strings equal to the descriptor's `launch_id`, `packet_sha256` and the rest, exactly |
| `status` | `pass`, `changes_required` or `inconclusive` |
| `findings`, `verification_limits` | Arrays of strings, in the reviewer's order; at most 500 items of at most 16384 characters each |

Refused: a missing or unknown field, another version, a wrong type, a repeated key anywhere in the payload, data after the envelope, a value that is not JSON text (NaN, an infinity, or an integer longer than 40 digits, which are read as markers and never as numbers), nesting deeper than 8 levels, and a payload whose raw text in the output is larger than 65536 bytes (measured in the output itself, not after reserialization).
None of these can raise out of the adjudication: the output's nesting is counted before it is parsed, and every value is shown escaped and bounded.
The status is the `status` field and nothing else: no prose, no `result` text, no Markdown, quotation or example verdict in an item changes it, and nothing falls back to the textual report check of protocol 2.

### 7.2 The outcome

| Attributed completion with | Recorded |
| --- | --- |
| A valid payload, and the packet delivered whole as the descriptor names it | `returned`, `matched`; the structured verdict (status, findings and verification limits verbatim) |
| An invalid payload | `returned`, terminal **inconclusive**: `mismatched` with each reason (`INCONCLUSIVE payload: ...`), no items of its own; the raw output is kept as the report |
| A valid payload, and the delivery not verified (fewer bytes, or another digest) | `returned`, inconclusive under owner decision R12: `mismatched` with the `INCONCLUSIVE request check` reason and the delivery check `NOT VERIFIED` |

The delivery is verified by the count and the digest of the bytes written alone, which the record keeps, so every later reading decides it the same way.

The raw output is kept byte for byte as the record's report when it is at most 262144 bytes, with its SHA-256; a larger one keeps only its digest and size (owner decision R13), and a valid verdict is kept beside it.
Every verdict carries its **binding** (record version 7): the SHA-256 of the canonical JSON of the launch id, the SHA-256 of the whole standard output the verdict was decided from, and the verdict's status and items. Every reading computes it again from the record's own descriptor and completion, so a verdict moved from another launch or another output, or edited, is refused; that matters most where the raw output is kept only by digest and cannot be decided again. It binds the parts of one record together and is not a signature (residual R6).
A runtime failure keeps its evidence and reasons, and a confirmed end of every kind keeps its after check.
The coordinator's D2 observation stays apart from the findings everywhere it is shown, also on a failure.

### 7.3 Revalidation under the lock, and replay

The outcome is recorded under the ledger's lock, after the run is read again: it must still be the reserved launch (its descriptor and handle), in the directory it was reserved in, in the state `launching` or `dispatched`.
The same completion evidence delivered again changes nothing (the library's `finalize` returns the record as it is); other evidence for a launch that already has some is refused (`coordinate.completion_recorded`), because a recorded completion is never replaced.
A repeated `launch` of the same frozen launch is refused before anything starts, because its launch id is single-use; the launch prints the record as it reads it back from the ledger, under the same lock as the write and from the directory the run was reserved in, so the immediate output, every later `show` and a recovery from preserved evidence print the same lines, also when the ledger is moved or restored afterwards.

The same consistency checks apply when a record is persisted (every write reads its bytes back), restored and displayed (every reading): a coordinated record whose completion names another session than its launch id, claims a successful completion with a nonzero exit status, a signal or another end, claims a matched verdict for a delivery that is not the descriptor's packet, keeps a raw output that is not the process's standard output, or whose kept raw output, decided again, does not give its completion and its verdict, is refused as unreadable: it is never shown as a validated verdict, and like every unreadable record it blocks a second reviewer.
A raw output kept only by its digest (R13) cannot be decided again; its record is checked field by field, and its verdict by its binding (a record of version 7). A record of version 6 or 5 has no binding: its verdict is shown as written, and where its output is kept only by digest it is shown as `NOT RECORDED`, because nothing then shows that the verdict is the one that output gave.

## 8. The record and the fences

A coordinated run is a record of schema version 7: the record of version 4 with a `coordinated` section that holds the descriptor and its digest, the source bundle's path, the launch lock's identity, the process id, the completion evidence (with `capture_complete`, which in version 7 also means that the client's process group was empty when the outcome was decided), the structured verdict with its binding (section 7.2) and the coordinator's inspection (`vetting`: the vetting record's SHA-256, the packet SHA-256, `complete` and `eligible`).
Version 6 was the same without the verdict's binding, and its `capture_complete` did not see a member left in the client's group; version 5 was also without `capture_complete` and `vetting`.
Its reader checks that the descriptor is the one the record's key, comparison and handle name, that (from version 7) the baseline is of the checkout the descriptor names, so that a mixed or restored record never makes the after check observe another checkout, that a completion of each kind belongs only to the states above and has the facts its kind needs (an attributed one an observed end and a complete capture), that only a returned run has a verdict, that an inconclusive result keeps no items of its own, that the inspection is a complete, eligible one of the descriptor's packet, and the consistency of section 7.3.
Its key is that of protocol 2, with the packet's SHA-256 in the place of the request's: its comparison identity is the same, so the duplicate guard, the recovery listing and `show` of protocol 2 read it.

**Incompatible writers are fenced on launch and recovery:**

- every command of protocol 2 refuses to write a coordinated run (`dispatch.protocol_fenced`: `mark`, including a handle, and `result`), and the coordinated commands, `reconcile` included, refuse to write a run of protocol 2;
- every coordinated command, `reconcile` included, needs `--protocol 3` and refuses another value before anything is read (`dispatch.protocol_mismatch`);
- a writer before version 5 (the design baseline `4854d41f55cd` included) refuses a version 5, 6 or 7 record as unreadable, so its `mark` changes nothing, its `recover` lists the record as one it cannot read, and its preview, `begin` and `mark --to launching` offer and launch nothing in that ledger;
- the writer of version 5 (`4ab0a0dbe5aa`), which settled a pending run on a free launch lock alone, refuses a version 6 or 7 record as unreadable, so its `reconcile` cannot settle a run whose end is uncertain, and its `recover` lists the record as one it cannot read;
- the writer of version 6 (`cdeba799c889`), whose capture did not see a member left in the client's group and whose verdicts were not bound to their output, refuses a version 7 record as unreadable, so its `reconcile` and `recover` cannot settle or list it as readable;
- the coordinated commands of this version do not rewrite a coordinated record of version 5 or 6 (`dispatch.protocol_fenced`): it is read and shown as written (version 5 with its capture and inspection shown as not recorded, both with the verdict's binding shown as not recorded), and a run of it that may still be active stays pending;
- in each case the record stays byte for byte as it was.

Records of versions 1 to 6 are read and shown as written and are not rewritten; protocol 2 still writes version 4.
That includes a record of protocol 2 whose requested route is named `headless`, which a writer before the coordinated route could record (a route nothing honoured): it is a run of protocol 2, and the headless route is not one protocol 2 can request.
A ledger that a writer before version 7 must use again needs the procedure of [review-dispatch-contract.md](review-dispatch-contract.md) section 12.3 (quiesce, reconcile, and a new ledger for it).

## 9. Enforced, instructed and observed

- **Enforced by the client, as qualified and not observed per run:** no tool, MCP server, settings file, CLAUDE.md, skill, plugin or hook of the user or project, and no slash command; nothing that prompts for a permission is approved.
- **Instructed, and nothing enforces:** to review from the packet alone, to work read-only and to return the version 1 payload with the descriptor's values.
- **Stated by the coordinator, and checked for form only:** its inspection of the frozen packet and its determination (section 3.1), present, complete, eligible and of the frozen bytes.
- **Observed by the coordinator:** the process's exit status and the exact bytes it wrote and was given; whether its envelope names this launch's session id and what it says of the run's end; the checkout against the baseline (the limits of two snapshots, [review-dispatch-contract.md](review-dispatch-contract.md) section 4.2, apply); and what the client reports of the model.

## 10. The live acceptance exercise

Not run by this package, and not completed by the fixtures or by the earlier synthetic qualification of the client.
It needs the owner's separate authorization, which names the package, the exact comparison (repository, base, candidate, basis) and the ledger, and it returns one fresh review against the candidate's SHA:

1. `recover`, `prepare`, `freeze`, `preview` as section 2 says, with the owner's confirmation of that preview;
2. one `launch`, which starts exactly one client process;
3. the handback: the dispatch key, the ledger file and its SHA-256, the run's state and launch id; the descriptor's and the packet's SHA-256 and the coverage; the coordinator's inspection (the determination, the inspection, the packet SHA-256 inspected and the vetting record's SHA-256); the client's version and input sources as shown; the completion evidence (exit status, digests, the attribution); the structured verdict with its findings and verification limits verbatim, or the reasons it is inconclusive; the D2 observation apart; the requested, the selectable and the reported model and effort as separate facts; and the owner's reading of the verdict.

An inconclusive or failed outcome is evidence that a client process ran, not a verdict, and the exercise reports it so.
The owner's acceptance of the candidate stays a separate action.

## 11. Specification: the VS Code view and quota-aware scheduling

Not built here; the fields of [review-dispatch-contract.md](review-dispatch-contract.md) sections 10 and 11 apply, with these for a coordinated run:

| Field | Source and rule |
| --- | --- |
| Protocol | `coordinated, protocol 1 (dispatch protocol 3)` for a record of version 5, 6 or 7 |
| Launch | The launch id, the descriptor's and the packet's SHA-256, and the coverage line of the preview |
| Next action | For a pending coordinated run: `omnitient review coordinate reconcile --protocol 3`, which needs its launch lock free and its process group gone (and preserved completion evidence when there is some); never wait |
| Completion | Unattributed, attributed runtime failure or attributed completion, with the exit status and the output's digest |
| Verdict | The structured status with the findings and verification limits verbatim, or `INCONCLUSIVE` with its reasons; never an acceptance |
| Capacity | One packet's estimated tokens against the context budget, beside the scheduler's capacity, which is `observed` or `owner-supplied` and never inferred |

## 12. Limits and residuals

- **The screens are evidence and not proof.** The screen of review material reads the marks of an earlier review (verdict statements, outcome tokens, run identifiers, finding and threat identifiers) in the handoff, every diff, every content and every required source; the ambiguity screen reads the change evidence for paths named like review records and for plain-language marks of a review handback, an implementer's or session summary and an earlier reviewer's outcome, and withholds what it finds as ambiguous.
  So a change to a file that legitimately holds such text, such as this repository's own contracts, tests or this protocol's status names, is withheld; a summary or a verdict in other words than those marks is still not recognised, and recognising every paraphrase cannot be established by a screen.
  The owner decided the vetting evidence beside the screens: the coordinator's inspection of the complete frozen packet (section 3.1). Narrowing either screen for code remains an owner decision under the approved exclusion of earlier review material.
- **The coordinator's inspection is a statement.** Omnitient establishes that a determination is present, complete, eligible and of the frozen bytes, and that the screens passed; it does not establish that the coordinator read the packet, that its reader showed the text unaltered (a reader that blanks or alters text in lines it still numbers correctly passes the plan's checks), or that the judgment is right. A packet the bounded reading procedure cannot cover is not launched.
- **The budgets withhold large comparisons.** A changed file larger than the delivery budget, or a comparison whose packet exceeds either budget, is not reviewed by this route; raising a budget, or splitting the comparison, is an owner decision.
- **Binary and submodule changes** cannot be represented and withhold the launch.
- **The client's behaviour is as qualified, not observed** (section 5.2); a changed client version or managed policy withholds a launch until the owner re-establishes eligibility.
- **R11, R12 and R13 are kept** as [review-dispatch-contract.md](review-dispatch-contract.md) decides them: the ledger's continuity limit, an unverifiable request as inconclusive, and bounded records.
- **A lost adapter loses the evidence.** The completion evidence is held by the adapter until it is recorded (or kept beside the launch when the ledger refuses it); an interruption leaves the launch pending, and only independent evidence of that launch settles it.
- **The launch lock and the process group bound what reconciliation can see.** The lock is held as long as the adapter or a process that keeps the inherited descriptor runs, and the group check sees every process that stayed in the client's process group. A descendant that closes the inherited descriptor and also leaves the group (`setsid`) is seen by neither, so neither settles a launch whose end the adapter did not observe: such a run stays pending (section 6.3), and the adapter reports the capture of a pipe held by such a process as incomplete. What remains is a descendant that also closes every inherited pipe before the client ends: the adapter then observes a complete capture and the client's end, and that is the end it records. The lock is an advisory `flock` on the launch directory's file system, which must honour it (a local file system does), and a reused process group id refuses reconciliation rather than allowing it.
- **The launch lock's identity is a stat identity.** Its device and inode tell another file at that path apart only while the original file exists: a file system can give a removed file's inode to the next file it creates (ext4 does so at once), so a lock file removed and then made again can carry the identity the run recorded and is taken for the same file. That hides no running process, because an inode is given again only once no process has the original open, so none holds its lock; and a run whose end the adapter did not observe still stays pending (`coordinate.termination_uncertain`).
- **An uncertain end stays pending in its ledger.** A run whose adapter was lost without preserved evidence, or whose capture was incomplete, cannot be settled by this protocol; it keeps blocking every new reviewer of the same review in that ledger, and how to go on (for example under the procedure of [review-dispatch-contract.md](review-dispatch-contract.md) section 12.3) is the owner's decision.
- **The owner's confirmation is a procedure, not an authentication.** The token binds the facts the preview showed to the launch; it does not establish who confirmed them. Anything that may run `preview` and `launch` with the owner's local privileges, an agent in the project window included, can obtain a token and launch without the owner. What stands between is the approved procedure of decision D4: the owner-invoked skill, which launches only on the owner's confirmation of the displayed preview, once. Authenticating a human against an agent with the same local privileges needs an authority this account does not have (a confirmation through a channel the agent cannot reach, or separate operating-system accounts); that would change who may authorize a launch, so it is the owner's decision, and it is not implemented here.
- **Preserved evidence is located, not authenticated.** `reconcile --evidence` takes only the file the adapter created beside the launch, private to the current user (section 6.3). A process running as the same user can still write a file of that name there; telling the adapter's file from one it wrote needs the same authority as the confirmation above, and is the owner's decision.
- **The start is checked, then made.** Immediately before the start the adapter establishes again the client program's file, the programs that start it, its environment and the managed policy (section 5.2). Between that check and the moment the system starts the programs, and in what the client loads once it runs (its own files, libraries and modules, or managed settings that appear after the start), nothing is observed; a stat identity, not a hash, identifies each program (residual R6).
- **A member left in the client's group is ended by the group's id.** After the client ended, the adapter waits, then ends what is left of the group it owns, and decides only when the group is empty; a member that cannot be ended leaves the run pending (section 5.1). The group is addressed by its id, as at the time bound, so a group id reused within those seconds by an unrelated group of the same user would be addressed too; on Linux that needs the process ids to wrap around within the bound.
- **The verdict's binding is not a signature.** It ties a record's verdict to its launch and its output, so mixed or edited records are refused; a writer with the ledger's rights can still write a consistent record (residual R6).
- **The fixtures fix the envelope.** The positive fixture prints the envelope the qualification observed (`terminal_reason` `completed`, and so on); only the owner-authorized live exercise (section 10) shows that the deployed client's envelope and policy are what the adapter expects.
- **The client's file identity is a stat identity.** Device, inode, size, modification and change times, mode and owner detect a replaced or rewritten program; they do not hash its content, and a process that runs as the owner can still change what the program does (residual R6).
- **The ledger is trusted only as far as the current user**, as before (residual R6).
- **The freeze runs the program it is given before its version is known.** The client is selected by trusted local input, the command line's `--client` or the caller's `PATH`, and checked passively first (its file, the programs that start it, the environment, the working directory and the managed policy); qualification as 2.1.335 is its own answer to `--version`.
  So the freeze, which is not pre-approved, runs a program outside the repository that only the owner and root can change with `--version`, in a neutral directory with the derived environment and within the probe's bounds, before that answer can refuse it.
  The pre-approved preview runs no program, and the launch runs only the program the owner confirmed.
  Running nothing that is not already qualified would need the client authorized by something other than its own answer, such as an owner-recorded pin of the qualified program's file and its interpreters by content digest, checked before any execution: that changes who authorizes the client, so it is the owner's decision, and it is not implemented here.
- **Readiness is observed last, before the reservation.** The launch derives the package's readiness, the bundle and the packet before it takes the launch lock and the ledger's lock (section 2), and observes the package and its required inputs once more under the ledger's lock, after the client's answer to `--version` and every other step before the reservation (section 6.1). A review approval withdrawn, a required input changed or gone, or another revision while the launch waits for the ledger's lock or for the probe refuses that launch.
  The ledger's lock serializes the ledger's writers; it does not lock the package file or its inputs, so it cannot prevent an external writer from changing one of them after that last observation. A change between the observation and the reservation, or while the reviewer runs, is not seen by that launch; every later freeze, preview and launch refuses it.
- **The coordinator's code is the candidate's** when it runs from an editable install of the checkout under review (residual R9).

## 13. Acceptance

The five frozen cases of decision D4, with the tests that exercise them through the CLI (in process), the adapter (with the fixture executable as the client) and the ledger, in `tests/test_coordinate.py`:

| Case | Tests |
| --- | --- |
| 1. Normal return and pinned delivery | `TestNormalReturnAndPinnedDelivery`, including the qualified vector (`test_the_process_runs_with_the_qualified_configuration`), the neutral working directory, a restored coordinator file, a restored descriptor, a substituted program, environment drift and a working directory that would not be neutral; `TestProcessLifetimeAndRecovery` (a member left in the client's group ended before a normal return is recorded, a client that closes its streams early and keeps the run budget, which still bounds it) and `TestEligibilityAtTheStart` (managed policy that appears after the checks, an interpreter retargeted after the preview or after the checks, and what the preview says is verified and not observed) |
| 2. Substitution, replay and idempotence | `TestOneFrozenLaunchInTwoLedgers` (one attempt's evidence never settles another's reservation; matching evidence replayed), `TestRestoredSlotsAndBaselines` (a restored run in the slot, the immediate output, a baseline of another checkout), `TestSubstitutionReplayAndIdempotence`, including `test_a_mixed_record_never_shows_a_validated_pass`; `TestPacketAndVerdictIntegrity` (a mixed record kept by digest that pairs one run's output with another's verdict, a version 6 verdict kept by digest shown as unbound); and the final write and the pre-spawn failure record that became visible before their writes failed, whose immediate output and reconnect agree (`TestProcessLifetimeAndRecovery`) |
| 3. Ambiguous recovery and duplicate prevention | `TestAmbiguousRecoveryAndDuplicatePrevention`, including an interruption the lock does not settle, a held lock, the process group, a replaced checkout, a stalled client, a descendant that leaves the group, and recovery from preserved evidence; and `TestUncertainTerminationStaysPending`: an escaped descendant that closes the lock while the capture stays incomplete, through reconcile and a second launch under a fresh id and a drifted key while it runs, every uncertain end on the lock alone, recovery from matching preserved terminal evidence and from a preserved proof that no process started, both replayed, and the fences of record versions 5 to 7; `TestProcessLifetimeAndRecovery`: an unconfirmed group end stays pending, a launch lock that is not a regular file, evidence only from where its adapter kept it |
| 4. Terminal completion and invalid data | `TestPreservedEvidenceRoundTrips` (preserved completions and proofs with backslashes, control characters and cut diagnostics, settled and replayed), `TestTerminalCompletionAndInvalidData`, including failed reservation, start and final writes, a proven pre-spawn failure, and non-finite, overlong, deep and oversized output; `TestProcessLifetimeAndRecovery`: a reservation that became visible before its write failed, recorded as a proven pre-spawn failure or kept as its proof, and a pre-spawn failure record that cannot be read back, which stays pending and guarded |
| 5. Eligibility, completeness and compatibility | `TestEligibilityCompletenessAndCompatibility` (required references, credential paths, ambiguous material, the collection budget, a protocol 2 record of a route named `headless`, the reconcile fence), `TestPacketAndVerdictIntegrity` (a file and a directory at one path, the references' aggregate budget, restored preparation), `TestEligibilityAtTheStart`, `TestCoordinatorInspectionOfTheFrozenPacket` (one confirmation and one fixture process on a complete eligible determination; absent, incomplete, uncertain and adverse determinations; a screen hit beside a favorable one; an unmarked paraphrase the screens pass; a determination of another packet or launch; changes after the preview and after the token's check; each refusal with no process and no reservation), `TestReadinessAtTheReservation` (readiness observed last), `TestRecordsAndDeterminism`, and `tests/test_review.py` and `tests/test_dispatch.py` |

Within and beside those classes, cases 3 and 5 also cover:

- Case 3: a read error on standard output or standard error after a valid-looking response stays pending with its baseline, is named on reconnect and blocks a second reviewer (`TestUncertainTerminationStaysPending`).
- Case 5: `TestTheQualifiedInterpreterIsTheOneUsed`: ambiguous and unsupported `#!` declarations withheld before anything runs, the supported forms qualified and used, the bounded version probe, and a preview that runs no program, not even one a restored coordinator file and a caller-selected `--client` name; and `TestTypeChangesAndLinkedReferences`: type changes in both directions, required references through in-root links, and unusable link targets.
- Case 5: a self-consistent bundle of a package that is blocked for review (a missing review approval, a changed required embedded context) is refused with its blocker at the freeze and at the revalidation of a frozen launch (`TestEligibilityCompletenessAndCompatibility`); while managed policy is present, or after the confirmed interpreter changed, neither a version probe nor a launch runs, and a qualified client is asked once at the launch and started once (`TestEligibilityAtTheStart`); an approval withdrawn, a required input changed or removed without an edit of the package file, or another revision, while the client answers the launch's version probe, refuses that launch with its blocker, with the probe run once, no reservation and no reviewer process, while a package and an input rewritten with the same bytes still give one reservation and one reviewer process (`TestReadinessAtTheReservation`).

- Moving a bundle: a copy verifies and names its old places, the coordinated commands withhold it once the package file or roots are gone while the dispatch preview still verifies it, and preparing again from the final places into a new directory leaves the old bundle as it was (`TestMovingARegularBundle`).

A fixture executable establishes the protocol and not that a reviewer ran; section 10 is that evidence.
