<!--
SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
SPDX-FileCopyrightText: 2026 SINTEF Ocean AS

SPDX-License-Identifier: MIT
-->

# Starting implementation from the project window

Status: implemented.
`omnitient start` and the project skill `/omnitient-start` connect one work package to one implementation session.
They add no readiness rule: readiness, context handling and the handoff are those of [o1-contract.md](o1-contract.md), and `start` calls the same code as `render`.
Nothing here records an approval, writes a package or runs an agent.

There are two modes.
The edit mode (`--mode edit`, the default) is sections 1 to 3: the session edits the target checkout and makes no Git write, and nothing in it changed.
The commit mode (`--mode commit`) is section 4: it also observes the checkout's Git state, and the session lands the work as one local commit on a feature branch.
Omnitient never performs a Git write in either mode.

## 1. The commands

```bash
omnitient start preview [--root NAME=DIR]... [--roots-file FILE] [--checkout DIR] [--out DIR] -- PACKAGE
omnitient start handoff [--root NAME=DIR]... [--roots-file FILE] [--checkout DIR] --expect-preview TOKEN --out DIR -- PACKAGE
```

`PACKAGE` is a package file or a directory holding `work-package.json`.
The root mappings are the explicit ones of o1-contract.md section 6.2; a mapping that is not supplied is never supplied by `start`.
The target checkout is `--checkout`, or the current working directory, resolved through symlinks.
It is refused (`start.checkout`, exit 1) when it does not exist, is not a directory or has a component named `.git`, `.ssh`, `.aws`, `.gnupg` or `secrets`.
`--out` is the proposed handoff directory (section 1.3).

Both steps evaluate readiness for the `implementation` stage once, with the O1 engine.
Only `start handoff` writes, and only inside `--out`.

### 1.1 Preview

Never writes.
It prints one fact per line and exits:

| Exit | Meaning |
| --- | --- |
| 0 | Ready, and the handoff renders within its bounds. No handoff is written. A token is printed only when the handoff can be started from here (below). |
| 3 | Blocked. The blockers are printed; the inputs and write scope are withheld and there is no token. |
| 1 | Refused: invalid package or roots, an unusable checkout, or a handoff that cannot be rendered (for example over the output bound). |

The lines are the status, package id, title, declared stage, the full revision (content digest), the implementation approval (current, stale or none), the package file and its SHA-256, the mapped roots, the target checkout and its identity (device and inode), whether the checkout is the working directory of the command, what is checked about the checkout, whether it has a `.git` entry, its relation to each mapped root, whether the package file lies inside the checkout, the proposed handoff directory, and, when ready, the declared inputs, the proposed write scope, the size and SHA-256 of the rendered handoff, a summary of its reading plan, and the preview token.

**Declared inputs.**
Each context reference is listed by id, logical `root:path`, mode and whether it is required, with its fate in the handoff: `embedded`, `referenced (path and digest only)` or `not embedded (STATUS)`.
Their contents are never in the preview, and a blocked preview lists none.

**Proposed write scope.**
The files under the target checkout that the package `scope` needs, with the package `exclusions` listed as not to be changed.
It keeps three kinds of write apart, in lines of their own:

- `written by this preview: nothing`.
- The one write that the later `start handoff` makes: when the handoff can start from this preview (it prints a token), `written by 'omnitient start handoff' after the go-ahead: the new handoff directory`, with the same escaped path as the `handoff directory` line, outside the target.
  When it cannot start (no `--out`, an unusable directory, a target that is not the working directory, an unreadable handoff, or, in commit mode, a withheld Git state), that line says that nothing can start from this preview and points at the `no usable handoff token` lines, and names no directory.
- A fixed statement that the other effects of the session (scratch directories and check byproducts, retained evidence, reports and archives) are not known to the command and not covered by the preview, that it cannot authorize, verify or confine them, and that the owner declares any of them in a separate message before the go-ahead.

It names what is outside the scope: the package file with its approvals and evidence, mapped roots outside the target (read only), commits, pushes and publication.
It states that Omnitient enforces nothing and that a Git directory alone is no isolation.
The session's permissions and any sandbox decide what can actually be written.
A blocked preview withholds the whole write scope.
The wording of these lines is not one of the facts of the token (section 1.2).

**What is checked about the checkout.**
Its resolved path, its directory identity, and whether a `.git` entry exists.
In the edit mode the branch, HEAD and local modifications are not observed, and there is no dirty-tree gate.
The commit mode observes them (section 4).

**The checkout and the roots.**
The target and the context roots may legitimately differ; a mapped root that is not the target is information, never a refusal.
The relation (the root itself, inside it, containing it, or none) is printed for the owner's judgement only.

**The working directory.**
The preview says whether the target is the working directory of the command.
That is all it observes: it cannot see which directory a session was opened in, and a session runs the command from its own working directory only because the skill says so.

**Informational previews.**
A ready preview prints `no usable handoff token` with a reason, and no token, when any of these hold, so it can be read but not started from:

- the target is not the working directory of the command, which is how a target elsewhere is previewed: the owner runs the preview, and then the start, from the target directory, or the skill gives each command the target as its working directory (section 2.1);
- no `--out` was proposed, or the proposed directory is not usable (section 1.3);
- the handoff cannot be read under the bounded reading procedure (section 1.4).

**Display and comparison are separate.**
Every host path, package text and diagnostic of the `start` commands is written as escapes, so a name cannot forge a line: the preview, the delivery report, and every refusal, including those that come from loading the package, reading a roots file, resolving the checkout, publishing the bundle and the command line itself.
The other commands keep their output.
Escaped text is for reading only and is never compared.

### 1.2 Preview token

A startable preview ends with `preview token: omnitient-start-2.F1. ... .F8`, eight SHA-256 values taken from the exact facts the owner was shown:

| Fact | Fingerprint of |
| --- | --- |
| revision | the content digest |
| package file contents | the package file's SHA-256 |
| package file location | the resolved package path, as the filesystem encodes it |
| root mappings | the sorted name and resolved directory of every mapped root |
| target checkout location | the resolved target path |
| target checkout identity | the target's device and inode |
| handoff directory | the resolved proposed directory |
| rendered handoff | the bytes of the Markdown handoff the preview rendered |

The token is local to this comparison.
It is not in any manifest, handoff or approval digest, and it contains no path.
The text of the preview's write scope is not a fact: a change of its wording changes no token, and no declaration of the owner's about other effects of the session (section 2.2) enters it.
It is not a credential: it only proves the same facts were observed.

The rendered handoff is deterministic (o1-contract.md section 8.2), so its fingerprint binds the owner's consent to what will be delivered, not only to the package.
An optional input that becomes available or unavailable, or changes, keeps the package READY and changes the handoff; it is a material change.

### 1.3 Handoff

`start handoff` takes the token the owner confirmed.
A token that is not a preview token (a version other than `omnitient-start-2`, or not eight hexadecimal values) is a usage error (exit 2).

It first requires that the target is the working directory (`start.checkout_not_cwd`, exit 1).
It then recomputes the first seven facts from the package file, the mappings, the target and `--out`, without reading any context file, and compares them with the token.
A difference means a material change: nothing is written and the command exits 1 with `start.changed`, naming the facts that differ and nothing else.
Because the confirmed fingerprints are compared, not a path resolved again now, a directory replaced at the same path, or a name that now links to another checkout, is a change.
A different `--out` is a change.

It then checks the destination, reads the context, assesses readiness once and renders.
A blocked result exits 3 with the blocked preview and writes nothing; there is no `--allow-blocked` form.
The rendered handoff is compared with the eighth fact before anything is created, and a difference is `start.changed` naming `rendered handoff`.

**The handoff directory** must be new, outside the target checkout and in an existing parent directory.
A preview that proposes one that is not is informational.
The write step refuses an existing file or directory, even an empty one, with `start.out_exists`, and one inside the target with `start.out_inside_checkout`; it never writes into, replaces or removes anything that exists.
It creates the directory itself, writes the bundle, verifies it, and on a failure removes the directory only if it is still empty.
Its advice is limited to what this command supports: it has no `--force`, so every refusal says to preview again naming a new directory with `--out`.

The bundle is published and verified as `render --out` does (o1-contract.md section 8.4): the Markdown handoff `handoff-implementation.md`, a reader probe `handoff-implementation.reader-probe.txt` (section 1.4) and the manifest, which lists both with their SHA-256.
The Markdown is the bytes `render --stage implementation --format md` produces.
The manifest records host paths, as `render`'s does, and is not to be committed.
It is a bundle of its own kind: its manifest lists the Markdown handoff and the reader probe and no JSON handoff, which tells it from the bundle of `render --stage implementation`, whose sidecar has the same name ([o1-contract.md](o1-contract.md) section 8.4 tells the three producers apart).

**Moving a bundle.**
The manifest names the package file and the root directories as they were when the bundle was written, and a copy does not change them, though its digests verify.
Nothing here moves a bundle: the command has no `--force`, never writes into an existing directory, and a token binds the package file's location, the root mappings and the proposed directory (section 1.2), so an earlier token is no go-ahead for another place (`start.changed`, nothing created).
To place the handoff in its final location, preview again from the final package file, roots and target, naming a new `--out`, let the owner confirm that preview and start with its token.
Under the assumptions of o1-contract.md section 8.2 the Markdown handoff is then byte for byte the old one, and the old bundle is left as it was.
`render --force` in the directory of a start bundle is not a way to move it: it replaces the manifest with one that lists the Markdown and JSON handoffs and not the probe, and reports success.
The reading plan (section 1.4) is printed once and is not in the bundle, so a copy does not carry it.

**Permissions.**
The handoff holds package content and the manifest holds host paths, and the parent directory may be shared, so the bundle is the owner's alone whatever the umask.
This is a rule of `start handoff` only: `render`, `review` and the other commands keep their own modes, and o1-contract.md section 10 is unchanged for them.

- The directory is created with exactly the bits 0o700, in the parent opened once, with the umask set to 0o077 for the one `mkdir` and restored at once; its bits are then set on the open directory.
- The Markdown handoff, the reader probe and the manifest are each created exclusively with the bits 0o600 masked by the caller's umask, and set to exactly 0o600 on the open file before any data is written.
- So no group or other bit is set at any moment, during creation or after a failure: nothing is created broadly accessible and narrowed afterwards.
- The caller's umask is the same after the command as before, on success and on every refusal.
- A umask that masks the owner's own bits (for example 0o277 or 0o777) still gives a 0o700 directory and 0o600 files, which the command reads back and verifies.
- Nothing that exists is given other bits: an existing `--out` is refused (`start.out_exists`) and keeps its own, and no other path is changed.
- Exclusive creation, the manifest last, the read-back, the diagnostics, the removal of the directory only while it is the one created and still empty, and the preview's facts and token are as before.

Limits: the bits are the POSIX permission bits on a local filesystem, under the trust assumptions of o1-contract.md section 10.
Access that the parent's or the filesystem's own controls grant (an ACL that is not derived from the mode, a mount that ignores or fixes modes, or a privileged user) is not something these bits can withdraw, and a process of the same user is not defended against.
The parent must be readable to be opened; one that is only writable and searchable is refused (`start.out_unwritable`).
A bundle that an earlier version delivered keeps the modes it was created with; nothing here changes it.

On success it prints the files, the byte count and SHA-256 of the handoff, a statement that it verified the stored bytes and does not verify what a reader's tool presents, and the reading plan.
It prints `handoff delivered` only after the bundle verified, and a render or write failure exits 1 before anything is reported as ready to read.

### 1.4 Reading the handoff

Two different things are established, and only the first is established by Omnitient.

**Stored bytes.**
The files on disk match the manifest's SHA-256 values when the command read them back.
This says nothing about what a reader's tool presents afterwards, and a digest of the source file, a byte count or a last line number cannot prove that a reader received the whole document.

**What a reader received.**
This is established by a reading procedure that checks the presented content against facts Omnitient prints.
The plan covers the document in pages of at most 200 lines and prints, for each page, its line range, the first 16 characters of its first line and the last 16 characters of its last line.
It prints every line longer than 1024 characters with its number, length and last 16 characters, and a reader probe: a file of lines of 64, 128, 256, 512 and 1024 characters, each ending in a marker with its length.
Lines are counted at a line feed only, and characters are code points, not bytes.

The plan is printed once, on stdout, after `handoff delivered`.
It is not in the bundle, so the text a session was shown is the only copy it has, and that text can arrive cut: a tool may drop the middle or the end of a long output.
The procedure therefore verifies the plan before following it.

**Verifying the plan.**
The plan is every output line from the `reading plan:` line to the end.
Nothing is read, and so nothing is edited, unless all of these hold, using only the lines as printed:

- exactly one `reading plan:` line, complete, as `reading plan: N lines in P pages of at most 200, K line(s) over 1024 characters`, identical to the `reading plan:` line of the preview the owner confirmed (a summary reading `cannot be established` is a stop);
- exactly one `reader probe:` line, complete, as `reader probe: probe file lines 1 to M must each be shown whole` (it has no anchor and no closing `|`, and matches that whole printed form), then probe lines 1 to M, each once, in order;
- exactly P page entries, numbered 1 to P once each, in order, with page 1 starting at line 1, every other page starting on the line after the previous one ends, no page over 200 lines, and page P ending at line N;
- exactly K long-line entries, for K distinct line numbers within 1 to N, each longer than 1024 characters;
- every line after the summary is the `reader probe:` header or one of those entries, and the entries that carry anchors (probe line, page and long line) are complete with their closing `|`, so a cut, repeated or unrecognised line is a stop;
- every anchor decodes as below and names no character the reader cannot observe.

The checks use only the counts the plan already prints, so the summary is the declaration the entries are held to, and the confirmed preview is where the summary was first shown.
A summary that agrees with the preview and entries that agree with the summary are what show that a plan was not cut in the middle or at the end.
This is independent of whether the handoff itself is later read completely.

**Anchors.**
An anchor is printed between two `|` delimiters that are not part of it, so an anchor may itself contain `|`: in a page entry the head ends at the one `|, last line ends |`, and every other anchor ends at the last `|` of its line.
The anchor text is the first or last 16 characters of the line (all of it when shorter) in the notation of `escape_text` (`overview_render.py`), which the other commands use for the same purpose:

| Written | Is |
| --- | --- |
| `\\` | one backslash |
| `\xNN` | the character with that code point, two lowercase hexadecimal digits |
| `\uNNNN` | the same with four digits, for code points up to U+FFFF |
| `\UNNNNNNNN` | the same with eight digits, above U+FFFF |
| any other character | itself, including the vertical bar and the space |

A reader decodes from left to right and compares the decoded text, never the printed form.
Left to right keeps the notation unambiguous: the document's own characters `\x09` are printed `\\x09` and decode to a backslash and `x09`, and only `\x09` alone is a tab.
Any other backslash sequence (including uppercase hexadecimal, a short escape or a code point above U+10FFFF) is ambiguous and is a stop.

The decoded head is compared as the start, and the decoded tail as the end, of the line as the reader's tool shows it, after its line number and untrimmed.
What a reader can observe is fixed as follows:

- A tab (`\x09`) is compared as a tab; a tool that shows it as spaces fails the comparison, which is a stop.
- A carriage return (`\x0d`) is removed from the decoded anchor and from the shown line before comparing, because a tool may or may not show it. So the procedure does not tell CRLF from LF. A tool that starts a new line at a lone carriage return presents lines that are not the planned lines, so a page edge differs and the comparison fails.
- Any other escaped character (`\xNN` other than `\x09` and `\x0d`, `\uNNNN`, `\UNNNNNNNN`) is a control, space-like, formatting or unassigned character that a tool may show as nothing or as another character. The reader does not guess: it stops, naming the page or line and the code point.

**Reading.**

1. Read the probe file. Only the probe lines up to the one the plan names (the smallest that is at least as long as the longest ordinary line), lines 1 to M of the plan's `reader probe:` header, are required: each must be shown whole, ending in its marker. A reader that cuts one of them cannot show ordinary lines of that length whole. The plan lists no line after M, so a reader that cuts one has not failed the check, and it shows nothing either way.
2. Read each page in plan order, asking for exactly its line range. The line numbers shown must be that range with none missing and none repeated; the first line must start, and the last line end, as planned.
3. Every listed long line must end as planned.
4. Report that the plan was complete and the pages read and checks done to the owner before any edit. If anything fails or cannot be completed, stop before any edit and say exactly what could not be read.

A skipped range, a page that ends early, a page that was never read, a long line that the reader cuts, and a reader that cuts ordinary lines are each detected; `tests/test_start.py::TestReadingProcedure` shows each against real handoffs with a simulated reader, and shows that the round-one rule (the last line number reached equals the line count) accepted a skipped middle and an unread page.
`TestPlanIsVerifiedFirst` cuts the plan text itself, in the middle and at the end, with the handoff intact and the reader faithful: every cut stops the procedure before a file is read, and the round-two procedure, which followed whatever entries it found, accepted each of them.
`TestAnchorsAreLiteralText` prints real handoffs whose page edges and long lines carry a tab, single and doubled backslashes, the document's own `\x09`, `|`, carriage returns and a no-break space, and compares them as defined above; it also shows that comparing the printed form would have stopped a faithful reader.
The number of lines over 1024 characters is bounded (32); beyond that the plan is not established, the preview prints no token and the write step refuses (`start.unreadable`), so the owner can mark such an input as a reference instead of embedding it.

What still depends on live reader behavior, and cannot be established offline:

- the size a single read or a single command output can return, which is not measured here: a long output can arrive cut, which the plan check detects for the plan, and a page of 200 lines has no byte limit, so a reader that returns fewer lines or characters than asked fails the page or the long line, after the bundle is written and after consent;
- how the reader's tool normalises text: whether it shows tabs, carriage returns, trailing white space, non-ASCII and invisible characters as they are, and whether it counts characters or bytes or UTF-16 units, so that it could cut a non-ASCII ordinary line that the ASCII probe does not reveal;
- that the tool's output for the probe is the output it gives for the handoff, which the probe samples at the lengths of the longest ordinary line, not at every line;
- that it keeps its line numbers honest, and does not present blank or altered text for lines whose numbers, start and end still match (a limit of the check, shown in `test_what_the_procedure_cannot_see`);
- that the file is not changed between the write and the read.

A normalisation that makes an anchor differ, or a character the procedure will not guess at, stops the start safely, with the owner told which page or line it was; none of them can make the procedure pass on incomplete text.

## 2. The skill

`.claude/skills/omnitient-start/SKILL.md` is a project-scoped skill.
The owner types `/omnitient-start PACKAGE --out DIR [--root NAME=DIR]... [--roots-file FILE] [--checkout DIR]`, and in commit mode also `--mode commit --base REF --branch NAME`.
These are strictly literal command line options and paths; an operational declaration (section 2.2) is never one of them.
It is owner-invoked only (`disable-model-invocation: true`).
It pre-approves one tool pattern, `Bash(omnitient start preview *)`, which cannot write.
It does not pre-approve `start handoff`, which writes, or any edit; the session's own permission configuration applies to them, and the skill does not promise that a prompt appears.

The handoff directory is the owner's `--out`, used exactly as written.
The skill requires it: it never chooses a directory and has no default, and it never suggests a system temporary directory; without `--out` it asks the owner and stops, writing nothing.
The command still prints an informational preview when no `--out` is proposed (section 1.1), which the skill does not run.
It runs the preview naming that directory, and shows the preview, including what is and is not checked about the target and the directory.
It stops on a blocked or refused preview and on an informational one, telling the owner what to do for each reason.
Otherwise it asks the owner whether to start for exactly the displayed package, revision, target, directory, rendered handoff and write scope, and stops if the owner declines, says anything else, or the runtime denies a step, without retrying elsewhere.
Only after the owner's go-ahead it runs `start handoff` with the same directory and the token, follows the reading procedure of section 1.4, and implements.
On `start.changed` it shows the change and previews again.
It never uses `--allow-blocked`, records an approval, edits the package or commits.
It does not use or change the controller-backed `/autonomous-development:implement-plan` workflow, which remains a separate owner-invoked option.

The arguments reach Omnitient as program arguments, never as shell text.
The skill tells the model to single-quote each one, put options first, write `--` before the package path and run from the session's working directory, and it uses no `$(...)`, backticks or dynamic command injection.
Package text and embedded context are never part of a command.

Claude Code 2.1.327 discovers `.claude/skills/<name>/SKILL.md` and invokes it as `/<name>`; the frontmatter keys used are `name`, `description`, `argument-hint`, `disable-model-invocation` and `allowed-tools`.

Tracking: the repository's `.gitignore` un-ignores `.claude/` and then ignores everything in it except the shipped skills `.claude/skills/omnitient-start/`, `.claude/skills/omnitient-review-dispatch/` ([review-dispatch-contract.md](review-dispatch-contract.md)) and `.claude/skills/omnitient-review-coordinate/` ([review-coordinate-contract.md](review-coordinate-contract.md)), so settings, worktrees, agent memory and other skills stay out of the repository even where a global rule hides `.claude/`.

### 2.1 The explicit checkout route

The command line is unchanged: the target is the working directory of the command, and `--checkout` must name that same directory, so a command run from another directory is informational at the preview and refused at the handoff and the recheck (`start.checkout_not_cwd`).
The skill's explicit route reaches a target that is not the session's own directory (the launcher) without changing that rule.
It applies only when the owner wrote `--checkout`; without it the default route above is unchanged, and a checkout is never inferred, created or chosen.

- **Absolute paths.** The checkout, the package, each `--root` directory, the roots file when given and `--out` must each begin with `/` and have no `.` or `..` component.
  Anything else is named to the owner and the start stops; a relative path is never completed, expanded or resolved against the launcher or the checkout, because the same text would name another place.
- **One command, one working directory.** The preview, the handoff and the commit-mode recheck each run as one command in which `env '--chdir=TARGET'` sets the working directory for that command alone, with the same attached `'--checkout=TARGET'` and the same single-quoted words.
  The directory repeats the owner's own text; no `cd`, subshell, `bash -c` or persistent change is used, and nothing is built from package content or tool output.
- **One executor.** All three commands use the `env` and the `omnitient` that the session's `PATH` finds, in the same form; an unavailable program or option, or a denied command, stops the start without another route.
- **The preview is the check.** It must report that the target is the working directory of the command; if it does not, the form did not take effect, and the skill stops and never runs the handoff step from the launcher.
  The same arguments give the same preview from any session directory.
- **A token belongs to its target.** The token binds the target's location and identity (section 1.2), so a token printed for one checkout starts nothing in another (`start.changed`), and neither does a replaced directory.
- **The target, never the launcher.** Reads and edits use absolute paths, edits inside the target only, and reads inside the target or of the declared external files (section 2.2); every command that reads or runs files of the target, or can create files relative to its working directory (a check, a formatter, a Git command), runs in the same per-command form, and every other command takes absolute paths and no `cd`; the checkout's own `AGENTS.md` and `CLAUDE.md` are read from the target; roots outside it stay read-only; and the report names the target and the working directory of each command, and says what was not checked.
  In commit mode the work tree, index, HEAD and branch observed, compared and changed are the target's; what a linked target shares with the launcher is named in section 2.2, and the report gives no state for the launcher.
- **Permissions.** The pre-approval of the preview matches only the default form, so the explicit form follows the session's permission configuration, as every handoff write, edit and Git write already does.
  Whether a read, edit or command outside the session's own working directories is allowed or prompts is decided by that configuration and, in an editor extension, by its settings, which can differ from a terminal; the skill neither widens nor checks that, and a denial stops the start.

### 2.2 What the start writes

The skill says this before the owner's go-ahead and reports it afterwards, in the same separate parts.
Omnitient enforces none of it: the session's permissions and any sandbox decide what can be written, and nothing here observes an effect that a command's own output does not show.

- **Product edits** go inside the target checkout, through the Edit and Write tools, and nowhere else.
- **The handoff** is one new directory, the owner's `--out`, which `start handoff` creates outside the target (section 1.3) and never writes into once it exists.
  It is the one write the command makes.
  The preview shows it as a write of the later `start handoff`, with its own escaped path, only where the handoff can start from that preview, and it no longer lists everything outside the checkout as outside the scope, because that would contradict this line.
  When the owner's `--out` lies inside the launcher or another checkout, that is a write there and the skill says so before consent; the owner always gives `--out`, and the skill never chooses a place.
- **Reads** are of files inside the target, of the handoff and its reader probe in `--out`, and of the context files that the package lists and the handoff declares under the mapped roots.
  None is written.
  Whether the session may read outside its own working directories is a question for its permission configuration.
- **Scratch and caches** are written only where the owner declared them: one new private directory below a declared absolute parent, created once and never reused, that holds the byproducts of the checks (temporary directories, caches, coverage and bytecode files).
  Checks, formatters and caches may write temporary files.
  Neither Omnitient nor the skill confines or observes them; a package's own scope may name a place for them.
  The skill never copies a directory of the target: it copies only files that the package scope names, and only into the declared scratch.
- **Retained evidence** is only what the owner named: everything else in the scratch is removed at the end, and only after checking that it is the session's own.
  A retained file is evidence and grants no approval or acceptance.
- **The report and archive** are written only to the exact paths that the owner separately authorized, as new files created exclusively (section 2.3).
- **The operational declaration** of the scratch, the retained files and the report paths is a separate owner message before the go-ahead, never an argument of the invocation, and neither Omnitient nor the preview checks it.
  The skill lists each declared effect as its own line before consent, and the go-ahead covers exactly those lines.
  Without a declaration the session makes no operational write, runs only checks whose temporary files the package's own scope places, and asks the owner when a check needs a place.
  A declared path that is relative, or that the workspace's own policy forbids, stops the start; the skill respects that policy and never sets or changes it.
- **Two limits, not one.**
  What the preview checks (the target's path, identity and `.git` entry, and in commit mode its Git state) is different from what the session's permission configuration decides (what may be written, read or run).
  The preview authorizes and confines nothing, and the permissions check nothing that the preview or a declaration says.
- **Shared Git metadata** is written in commit mode only.
  When the target is a linked work tree of the launcher's repository, its Git directory differs from the common Git directory, and the branch action and the commit create objects, the feature branch with its reflog and the target's own administration in the shared one.
  The launcher and every other work tree can see them.
  What must stay as it was is another work tree's own files, index, HEAD and checked-out branch: no edit or command of the work has the launcher as its working directory, and the preview withholds a feature branch that is checked out in another work tree (section 4.3).
  A hook of the shared repository or a formatter can write elsewhere, which is not observed.
- **No blanket claim.**
  The skill does not say that nothing outside the target changed, and gives no state for the launcher.
  It reports each effect above as observed or merely expected, and what it did not check.

### 2.3 Denials, stops and reporting

A denial answers for the effect and not for one tool.
After a denied write, edit or command the skill stops that effect and makes no other attempt at it through another tool, another shell form or another path.

The final in-chat summary is the report of the session.
The skill adds no duty to write a file for it and changes no workspace policy about one.
A report file is written only to paths that the owner separately authorized and assigned, in a message of its own and not in the arguments:

- An assigned pair (for example a structured JSON file and the Markdown file next to it) must be new, is checked in memory before either file exists, and is created exclusively: never overwritten, deleted or renumbered.
  Both are read back and their digests reported.
  When the owner assigned a deterministic way to generate the Markdown from the validated JSON bytes, that Markdown is the assigned archive of the session and no second numbered summary is written.
- With no assigned path nothing is written: the report is returned in chat and the default path is named as not written.
- Every outcome that ends the start follows the same rules: blocked (exit status 3), refused, informational, declined, denied and partial.
  With an assigned pair it is written with the status of the outcome; without one the report is returned in chat.
  Before the go-ahead nothing else is written, and after a stop the assigned report is the only write that remains.
- If an assigned file exists, or appears before the write, neither is written and the report is returned in chat with the path named.
  If the second file of the pair cannot be created, the first is kept as it is, the pair is reported as incomplete and the missing path is named.
  If the report write itself is denied, the skill stops, returns the report in chat, names the path that was not saved and uses no other tool or path.
- A request for input is not a report: while the skill waits for a missing argument, a clarification or the go-ahead, it writes nothing.

A report file grants no approval or acceptance.

## 3. Not covered, and not verified

- Delivery status (O3) is not in the preview; delivery records stay independent of readiness.
- In the edit mode the branch, HEAD and local modifications of the checkout are not observed.
- A second checkout is not isolated by anything here.
- Other effects of the session (section 2.2) are not known to Omnitient: scratch directories, check byproducts, retained evidence, reports and archives are named only by a separate owner declaration, which neither Omnitient nor the preview checks, binds into the token or confines.
  The preview says so in a fixed statement.
  Binding declared writes into the token is not part of this contract; a changed declaration is therefore no `start.changed`, and the skill re-reads the owner's declaration at consent instead.
- Report files (section 2.3) are not exercised by any test beyond the skill's text: that a session writes an assigned pair exclusively, keeps a half pair, or returns the report in chat on a collision or a denial depends on a live session and on the workspace's own tooling.
- Not exercised in a live session, because that needs a model: that `/omnitient-start` loads and substitutes its arguments, that the owner is asked and a denial stops the model, how `Bash(omnitient start preview *)` matches commands with pipes or redirections, whether a permission prompt appears for `start handoff` or an edit, that a session's Bash tool starts in its working directory, the reader tool's actual line and page behavior, and whether device and inode numbers are stable on every filesystem (an unstable one would show as a false `start.changed`).
- The static tests establish only what the skill's text says and that the commands behave as above; the reading tests use a simulated reader.
- Three ways to run a command are kept apart.
  Most tests call `omnitient.cli.main` in the pytest process.
  The explicit route's tests start child processes with `python -m omnitient`, with this checkout's `src` first on `PYTHONPATH`; the tests assert where `omnitient` was imported from, in the pytest process and in a child.
  The installed `omnitient` console script is run only by `tests/test_packaging.py`, which does not run `start`, and the live slash invocation is run by no test.
  So it is not shown that the `omnitient` that a session's `PATH` finds is this checkout's code: it can be an editable install of another checkout.
- A relative path is not rejected by the command line.
  The direct command resolves a relative package path against its own working directory, which on the explicit route is the target, and the skill refuses it earlier because the same text would name another place from the launcher; the tests show the resolution, not a general rejection.
- The explicit route (section 2.1) is exercised against the real commands, in child processes started from a launcher that is not the target, on synthetic checkouts; that shows how the commands, the per-command working directory and the token behave, not that a session builds the form.
  Not exercised in a live session: that a session writes the `env '--chdir=TARGET'` form exactly as the skill says, that `env` and its `--chdir` option exist where the session runs (GNU coreutils 8.28 or later, or a compatible `env`; the tests probe the local one and skip without it), that the session's Bash tool or an editor extension allows, prompts for or denies that form, an edit or a Git write outside the session's own directories, and that its Read tool shows a file outside them as it shows any other.

## 4. Commit mode

```bash
omnitient start preview --mode commit '--base=REF' '--branch=NAME' [the options of section 1] -- PACKAGE
omnitient start handoff --mode commit '--base=REF' '--branch=NAME' [the options of section 1] --expect-preview TOKEN --out DIR -- PACKAGE
omnitient start git-check [--checkout DIR] '--base=REF' '--branch=NAME' --expect-preview TOKEN
```

The commit mode answers one question before the owner consents: where will my commit land, from what base, and what am I authorizing?
`--base` and `--branch` are required with `--mode commit` and refused without it (usage error, exit 2); the attached `--base=REF` form keeps a value that begins with a dash from being read as an option.
A token and the mode it was printed for must agree: a commit-mode token to `handoff` without `--mode commit`, or the reverse, is a usage error, and `git-check` takes only a commit-mode token.

### 4.1 What the preview observes

Read-only Git questions about the target, asked once through `gitref.py`, the only module that starts another program.
They run with optional locks, hooks and the file system monitor switched off, so asking never rewrites the index and never runs a hook.
The target must be the top directory of a Git work tree.

| Line | Content |
| --- | --- |
| `git work tree` | the resolved checkout |
| `observed branch`, `observed HEAD` | the checked-out local branch (or detached) and the full commit ID |
| `staged changes`, `unstaged changes`, `untracked files`, `unmerged paths` | `none`, or the count and the first five paths, escaped |
| `git operation in progress` | a merge, cherry-pick, revert, rebase, bisect or sequencer, or `none` |
| `package revision` | the content digest of the package, marked as not a Git object |
| `git base ref`, `git base commit` | the ref as the owner wrote it, and the full commit ID it resolved to once, marked as a Git commit and not the revision; the commit must exist locally, because nothing is fetched |
| `feature branch`, `feature branch state` | `refs/heads/NAME`, and whether it does not exist, points at the base, or points elsewhere |
| `proposed branch action` | `create`, `switch`, `stay` or `none` |
| `tracked files change when the branch is entered` | whether HEAD's tree differs from the base's |
| the numbered operations and `not authorized` | section 4.2 |

The package revision and the Git base are two lines with two meanings.
Neither identifies the other, and neither enters the other's fingerprint.

### 4.2 The operation set

A go-ahead in the commit mode authorizes exactly these, in this order, and the preview prints them:

1. The branch action: `create` makes the local branch `NAME` at the full base commit and switches to it; `switch` switches to the existing `NAME`, which already points at the base; `stay` changes nothing because `NAME` is checked out and points at the base.
2. Staging by explicit path of only the files the package scope needs, and inspection of the staged diff.
3. Running the checks, formatters and hooks; when they fail or rewrite files, inspecting what changed, repairing in-scope failures, rerunning the affected checks on the resulting content and restaging only the intended paths, repeating with hooks enabled.
4. Exactly one local commit with hooks enabled: no `--no-verify`, no amend, no second commit.

Not authorized: a push, fetch, pull request or publication; a merge, rebase, reset, stash, tag, amend or force; deleting, moving or switching to another branch; changing Git configuration; bypassing a hook; a commit in another repository; recording an approval; and anything that would disturb work that is not this package's.
For an unrelated failure, a denied operation or a change that would disturb someone else's work, the session reports the exact blocker and the state it kept, and stops.
A routine hook rewrite is not such a case: it is step 3.

### 4.3 When the start is withheld

A ready preview prints `git commit mode: WITHHELD`, one `no usable handoff token` line per reason and no token when any of these hold; the exit status is 0, as for any informational preview.

- The checkout is dirty: staged, unstaged or untracked paths (ignored files are not counted), or unmerged paths.
- A Git operation is in progress, or HEAD names no commit.
- Git cannot be asked: the target is not a work tree, is not its top directory, or no trusted Git program is available.
- The base is unresolved: it is empty, begins with a dash, holds a control character, is ambiguous, or names no commit that exists locally.
- The branch is unusable: Git rejects the name, it collides with an existing branch (`a` and `a/b`), a tag has the same name, it is checked out in another work tree, or it exists and points anywhere but at the base.
- Entering the branch would replace tracked files (HEAD's tree is not the base's) while a mapped root is, contains or lies inside the checkout, because the handoff embeds files that are about to change.

A stale local `main` is not one of them: the base can be a commit that is not HEAD, and the branch is created at the base.
Nothing is repaired: the preview does not clean, stash, switch or fetch.
A blocked package prints the Git lines too, and no token.

### 4.4 Binding and drift

A commit-mode token is `omnitient-start-3.` followed by the eight values of section 1.2 and three more, so its tag and its length tell it from an edit-mode token:

| Fact | Fingerprint of |
| --- | --- |
| checkout git state | the work tree, the observed branch, HEAD and HEAD's tree, every staged, unstaged, untracked and unmerged path, the operation in progress, the commit the feature branch points at, and any problem with it |
| git base commit | the base ref as written, the commit ID and tree it resolved to, and any problem |
| branch and operations | the operation-set version, the branch name, the branch action, the base commit and the exact text of the operations and of `not authorized` |

`start handoff` recomputes all eleven.
The eight facts of section 1.3 are handled as before, and a change in a Git fact is `start.changed`, naming it, before any context file is read and with nothing written.
It then refuses with `start.git_unusable` if the recomputed state is not startable, which a matching token cannot normally be.
After `handoff delivered` it prints, before `reading plan:` so that the plan stays every line from there to the end, a `git commit mode confirmed` line and a statement that no Git write has been made.

`start git-check` is the recheck immediately before the first Git write.
It needs no package: it observes the target again, compares the target's location and identity and the three Git facts with the token, and prints `git preconditions unchanged since the preview`, or fails with `start.changed` (exit 1, no Git write has been made), `start.git_unusable`, or `start.checkout_not_cwd` for a target that is not the working directory.
It only reads, and it is valid only until the first Git write: the branch action itself changes the facts it compares.
Preview, `handoff` and `git-check` never write to the repository; the session does.

### 4.5 The skill in commit mode

The owner adds `--mode commit --base REF --branch NAME` to the arguments of `/omnitient-start`.
The skill passes them on in the attached, single-quoted form, shows the `git commit mode` lines as printed, stops on a withheld preview without cleaning the checkout or choosing another base or branch, and asks the owner the question above for exactly what was displayed.
After the reading procedure of section 1.4 it runs `start git-check`, takes the displayed branch action naming the full base commit, verifies HEAD and the branch, implements, stages by explicit path, repairs and reruns around hook rewrites with hooks enabled, makes exactly one local commit, and verifies the result from Git.
Its success report must carry these provenance fields, each in full: the resolved checkout path, the feature branch, the full base SHA labeled as the base, the full candidate commit SHA, the verified sole parent SHA, the full candidate tree SHA obtained from the committed candidate, the commit count, the changed paths, the final index and work tree status with untracked files included, and the target's Git directory and common Git directory with whether they differ.
Every check is reported with its exact command, outcome and runner, and a result the session quotes is marked as quoted and kept apart from one it ran.
It pre-approves nothing new: only `omnitient start preview` is pre-approved, so `git-check` and every Git write follow the session's permissions.
With `--checkout` (section 2.1) the preview, `git-check` and every Git command run in the per-command form that makes the target their working directory, so the work tree, index, HEAD and branch observed, compared and changed are the target's and the report names the target; what a linked target shares with the launcher is named in section 2.2, and the report gives no state for the launcher.

### 4.6 What this demonstrates, and what it does not

- The commands (`tests/test_start_commit.py`) call `omnitient.cli.main` in the test process against real Git repositories in temporary directories, and show the preview, the withheld cases, the drift and the recheck exactly as stated above.
- `TestCarryThroughHookRewrite` is a fixture: the test performs, in the listed order, the Git operations the preview authorizes, and a real Git program runs a real pre-commit hook script that rewrites a staged file and rejects the commit.
  It shows that the operation set can be carried through a rewrite, restaging and one successful commit with a parent that is the base and a clean tree, and that the preview and recheck commands answer correctly along the way.
- `TestLinkedWorktreeRoute` plays the same operations on a launcher and a linked work tree of one synthetic repository, the launcher dirty on its own branch and the target clean: the preview, the handoff and the recheck, then the branch action and one commit, each as `env --chdir=TARGET` from the launcher.
  It shows the two share one common Git directory and differ in their own Git directories, work trees, indexes, HEADs and status, that the feature branch and the commit are visible from the launcher afterwards, and that the launcher's files, index, HEAD, branch tip and status are as they were; the only change in the launcher's refs is the feature branch.
  It shows a feature branch that is checked out in the launcher withheld at the preview and refused at the recheck.
  The Git writes are the test's, in the place of a session, on synthetic repositories only.
- The skill's text is checked statically (`TestCommitModeSkill`).
- Not exercised in a live session, because that needs a model: that a session follows the commit-mode procedure, that it inspects a rewrite rather than restaging blindly, that it stops on an unrelated failure, that `git-check` and the Git writes prompt or are denied under a given permission configuration, and that a project's own hooks behave like the fixture.
- Not observed: ignored files, other work trees' state, submodule contents beyond what `status` reports, and a Git configuration that rewrites a commit's content in a way a hook would not.
  A branch switch that Git itself refuses (for example an ignored file in the way) is reported by the session, not predicted.

## 5. Acceptance

| Criterion | Tests (`tests/test_start.py`) |
| --- | --- |
| The preview shows identity, revision, target checkout, inputs, directory and write scope, and writes nothing | `TestPreview` |
| An informational preview prints no token: target not the working directory, no or unusable directory, unreadable handoff | `TestNoUsableToken` |
| The handoff is the renderer's READY output, in a new directory outside the target, verified, with a probe | `TestHandoff` |
| An existing file or directory is never reused or removed, and advice is one this command supports | `TestHandoff` |
| The handoff directory is 0o700 and its three files 0o600 from creation, under permissive, usual, private and owner-masking umasks, on failure too, in both modes; the caller's umask is kept, an existing path keeps its bits, and the preview and `render` are unchanged | `TestHandoffIsPrivate`, `TestHandoffAndRecheck` (`tests/test_start_commit.py`) |
| Missing or stale approval, unmapped root, drifted context and an open decision block, and hand over no work | `TestBlocked` |
| A change to the package, revision, location, mappings, checkout location or identity, or directory is refused before context is read; a changed rendered handoff is refused before anything is created | `TestChangeSincePreview` |
| An unusable checkout is refused; a root that differs from the target is information | `TestCheckout`, `TestPreview` |
| Host paths and control characters cannot forge lines of any `start` output, including refusals; other commands are unchanged | `TestDisplayIsEscaped` |
| Spaces and shell metacharacters in arguments and package text are never executed | `TestArgumentsAreData` |
| Misuse of the token or options is a usage error | `TestUsage` |
| A start bundle lists the handoff and the probe and no JSON, holds the Markdown `render` writes, and moves by previewing again into a new directory, which leaves the old bundle as it was; an earlier token is no go-ahead for another place | `TestMovingABundle` |
| The reading plan, probe and procedure detect skipped ranges, early ends, unread pages and cut lines | `TestReadingPlan`, `TestReadingProcedure` |
| A plan that arrives cut, in the middle or at the end, or inconsistent with the confirmed preview, stops the procedure before any file is read | `TestPlanIsVerifiedFirst` |
| Anchors are decoded from the `escape_text` notation and compared as literal text, including a backslash, a tab, a carriage return and a character the reader cannot observe | `TestAnchorsAreLiteralText` |
| The skill is project scoped, owner invoked, pre-approves only the preview, names only real flags and states its boundaries and procedure | `TestSkill` |
| The explicit route requires absolute owner-supplied paths, never guesses or creates a checkout, runs the preview, handoff and recheck each with the target as that command's working directory through one executor and no persistent change, keeps the owner's `--out`, works in the target and never the launcher, and states the limits of a live reader and of permissions | `TestSkill` (explicit route tests), `TestExplicitCheckoutRoute` |
| Run from a launcher that is not the target, the real commands preview and start the target, leave the launcher's files untouched, keep a direct preview from the wrong directory without a token, refuse the handoff from the wrong directory, and refuse a token reused for another target or a replaced directory | `TestExplicitCheckoutRoute` |
| Spaces, quotes and shell metacharacters in the target, the package, the roots and the handoff directory are data on the explicit route; an unavailable checkout is refused and never created; a relative package path is resolved by the command against its own working directory, which is why the skill refuses it first | `TestExplicitCheckoutRoute` |
| In commit mode on the explicit route, with a launcher that is a separate repository, the observed branch, HEAD and work tree are the target's whatever the launcher's Git state, the recheck passes and fails on the target's changes only, and the launcher's files, index, branch and refs stay untouched | `TestExplicitCheckoutRoute` (`tests/test_start_commit.py`) |
| On the explicit route with the launcher as the target, the form and the default route give the same token and the whole start works | `TestExplicitCheckoutRoute` (both modules) |
| With a launcher and a target that are linked work trees of one repository: one common Git directory and distinct own state; a dirty launcher never changes the target's preview; the start and one commit make the feature branch and commit visible from the launcher and leave its files, index, HEAD, branch tip and status as they were; a feature branch checked out in the launcher is withheld and refused | `TestLinkedWorktreeRoute` (`tests/test_start_commit.py`) |
| The tests name where `omnitient` was imported from, in the pytest process and in the children they start | `TestExplicitCheckoutRoute` (both modules) |
| The skill and the contract keep product edits, the handoff directory, reads, scratch and caches, retained evidence, the report and archive, and shared Git metadata apart, and make no blanket claim | `TestSkill`, `TestCommitModeSkill` |
| The skill requires the owner's `--out`, never chooses a directory and never suggests a system temporary directory; its examples use a neutral absolute path | `TestSkill` |
| The skill keeps product edits in the target, operational writes at declared and confirmed paths only, copies to named files, checks to the declared scratch, and wraps in the per-command form only the commands that need the target as their working directory | `TestSkill` |
| A denial ends the effect for every tool; reports follow exclusive new paths, the deterministic Markdown as the assigned archive and no second numbered summary, and cover missing declarations, blocked and partial outcomes, collisions, incomplete pairs and refusals; a request for input writes nothing; workspace policy is respected and not changed | `TestSkill`, `TestSkillWriteEffects` |
| The ready preview shows the new handoff directory as the write of the later `start handoff` and says that the preview writes nothing and that other session effects are not covered, in edit and commit mode, from the target and from a launcher, with a hostile path escaped once | `TestWriteScope`, `TestExplicitCheckoutRoute` (both modules) |
| Where no handoff can start (no `--out`, an unusable directory, a target that is not the working directory, an unreadable handoff, a withheld Git state) the preview names no directory as a write; a blocked preview withholds the whole scope; neither lists anything outside the checkout as outside the scope | `TestWriteScope` |
| The wording of the write scope changes no token, no approval, no option and no permission | `TestWriteScope` (`tests/test_start_commit.py` keeps the token tests unchanged) |
| Only the shipped skill is tracked under `.claude/` | `TestIgnoreBoundary` |
| Commit mode previews where the commit lands, from what base and what is authorized, with the revision and the Git base apart, and writes nothing | `TestStartablePreview` (`tests/test_start_commit.py`) |
| A dirty checkout, an operation in progress, an unresolved base, a conflicting branch or an unusable checkout is withheld, without a token and without forged lines | `TestWithheld` |
| A change of Git state, base, branch or operations after consent is `start.changed` and writes nothing; a fresh preview can start | `TestDriftAfterConsent` |
| The handoff makes no Git write and keeps the reading plan last; the recheck passes only while the confirmed facts hold; every Git question is a read-only allowlisted verb | `TestHandoffAndRecheck` |
| The edit mode, its token and its output are unchanged, and the two modes' tokens and options cannot be mixed | `TestEditModeIsUnchanged`, `TestPreview` |
| The operation set can be carried through a hook rewrite, restaging and one local commit (fixture, not a live session) | `TestCarryThroughHookRewrite` |
| The skill states the commit-mode procedure, and the contract states the same | `TestCommitModeSkill` |
