<!--
SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
SPDX-FileCopyrightText: 2026 SINTEF Ocean AS

SPDX-License-Identifier: MIT
-->

# Omnitient

Omnitient prepares portable work packages and self-contained agent handoffs.
It is a small, local, deterministic Python command-line tool and library.
It makes no model calls, runs no agents and contacts no network service.

A *work package* is one JSON file that records approved scope, decisions and the context an implementer needs.
`omnitient render` turns it into a Markdown and a JSON handoff that can be pasted into a fresh session without replaying a long conversation.

Omnitient owns its own work-package metadata only.
It does not read or write the state of any autonomous-development engine.

## Status

Pre-release, slices O1 and O2.
The behaviour is specified in [docs/o1-contract.md](docs/o1-contract.md) and, for `omnitient overview`, [docs/o2-overview-contract.md](docs/o2-overview-contract.md).
Starting implementation from a Claude Code session in the project is specified in [docs/start-contract.md](docs/start-contract.md).
Preparing one independent review of a Git commit is specified in [docs/review-handoff-contract.md](docs/review-handoff-contract.md).

Supported Python: 3.12 or newer (`requires-python = ">=3.12"`).
Tested: CPython 3.12, 3.13, 3.14 and 3.15 in CI, standard GIL builds from `actions/setup-python` (for example 3.12.15, 3.13.16, 3.14.8 and 3.15.0), on Linux only; 3.12.15 is the development baseline.
Free-threaded and JIT builds, other platforms (including Windows) and other implementations are not verified.
You need only one supported interpreter to use Omnitient; the other versions matter only if you want to reproduce the compatibility checks (see [docs/development.md](docs/development.md)).

## License

Omnitient is released under the [MIT License](LICENSE), which permits commercial use, modification and resale.
Copyright (c) 2026 Casper Welzel Andersen and SINTEF Ocean AS.

Source files carry SPDX notices.
Files that cannot carry one, such as strict JSON, are covered by `REUSE.toml`, and the packaged JSON Schema by a companion `.license` file so the notice travels with the wheel.
Handoffs that `omnitient render` generates carry no notice: they embed whatever context a package lists, and Omnitient makes no claim about who owns or licenses that content.

## Set up for development

Create a Python 3.12 virtual environment, activate it, and install the project in editable mode:

```bash
python3.12 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
pre-commit install
```

The runtime has no third-party dependencies.
`.[dev]` adds pytest, pytest-cov, pre-commit and the build backend.
Black, Ruff, mypy and Bandit are not installed into the environment; pre-commit runs them in its own isolated environments.
See [docs/development.md](docs/development.md) for the checks and conventions.

## Quick tour

Scaffold a package.
It starts as a `draft` with no approvals and a placeholder objective:

```bash
omnitient new work/my-package/work-package.json \
    --project demo --initiative first --work-package wp1 --title "My package"
```

Edit the JSON to fill in the objective, scope, exclusions, acceptance criteria and any decisions.
`omnitient schema` prints a JSON Schema for editor support.

Add context files by logical root.
The package stores `repo:docs/spec.md` and a digest, never your checkout path.
The `--root` option supplies the host directory for the root name on this machine only:

```bash
omnitient context add work/my-package repo:docs/spec.md \
    --root repo=$HOME/src/my-repo --purpose "The specification"
```

Inspect and validate.
Both only read:

```bash
omnitient show work/my-package --root repo=$HOME/src/my-repo
omnitient validate work/my-package --root repo=$HOME/src/my-repo --stage implementation
```

Record approval, then generate the handoff:

```bash
omnitient approve work/my-package --stage implementation --by "Your Name" \
    --root repo=$HOME/src/my-repo
omnitient render work/my-package --stage implementation --out work/handoffs \
    --root repo=$HOME/src/my-repo
```

Later, attach evidence.
Evidence never changes the approved scope or the approval:

```bash
omnitient evidence add work/my-package --kind pr \
    --ref https://example.org/owner/repo/pull/12 --by "Your Name"
```

Choose between evidence, context or both for a local report such as a handback.
A report reference `ROOT:PATH` names a file under a logical root, like a context file does, but the two records do different jobs:

- To record a pointer for provenance only, use `evidence add --kind report --ref ROOT:PATH`.
  It never reads the file, pins no digest and leaves the revision and approvals unchanged.
- To make the text reach the reader of the handoff, use `context add ROOT:PATH --root ROOT=DIR`.
  It reads the file, pins its digest and embeds or references it, and it changes the revision, so earlier approvals become stale.
- To record the file and also show it in the handoff, use both: `context add` first, then `evidence add`.
  They are two entries because both purposes apply.

`evidence add` cannot declare a root, because it reads nothing.
For a root that is new to the package there are two ways to declare one:

- `context add` declares it, as in the example below, when the file also belongs in the handoff.
  The order is `context add`, then `evidence add`.
  It pins the file, so it changes the revision.
- For a pointer only, list the root in `roots` in the package file by hand, then run `evidence add`.
  That edit changes the revision too (`roots` is approved content), so earlier approvals become stale.

With `evidence add` first and the root not yet declared, the command is refused, the file is not written and the message names the missing root.
A package file that already holds such a reference, for example after a hand edit, is refused with the same message by every command that reads it, `validate` included, until its `roots` list names the root.
For a root the package already declares, `evidence add` alone works without any context entry and without a `--root` option, because it reads nothing.
A reference that is malformed in another way (a path that leaves its root, a credential file name, a bad URL) keeps its own message, on both paths.

```bash
omnitient context add work/my-package reports:handback.md \
    --root reports=$HOME/reports --mode embed --purpose "The handback"
omnitient evidence add work/my-package --kind report --ref reports:handback.md \
    --by "Your Name" --summary "Handback of the implementation"
```

Record that a revision was accepted as delivered, and withdraw such a record if it was wrong.
This needs a **manifest v2** package: `omnitient new` creates one, and an existing v1 package stays v1 until you upgrade it explicitly (preview first, then apply with the file hash the preview printed).
Acceptance is provenance, not verification: it records who accepted which revision, why, and a snapshot of the evidence entries they chose, and it reads no artifact.
It does not depend on approvals, readiness or context, and changes none of them:

```bash
omnitient upgrade work/my-package --to-version 2
omnitient upgrade work/my-package --to-version 2 --apply --expected-file-sha256 HASH
omnitient closeout work/my-package --by "Your Name" --revision FULL_DIGEST \
    --evidence E1 E2 --reason "Why this revision is accepted" --operation-id C1
omnitient withdraw work/my-package --closeout-id C1 --by "Your Name" \
    --reason "Why it is withdrawn" --operation-id W1
```

Repeating a command with the same operation id and the same inputs replays the saved record and writes nothing.
See [docs/o3-closeout-contract.md](docs/o3-closeout-contract.md).

A worked example with unresolved decisions lives in [examples/](examples/).

See every package in one directory at once.
`overview` reads the immediate subdirectories of the directory you name, each with its own `work-package.json`, and shows each package's declared stage, its readiness for each handoff stage and what needs attention.
It only reads.
Discovery rejects symbolic links at the final component of the collection path, at immediate child entries and at manifests, and never follows them; links in ancestor components of the path you give resolve normally.
Context files that a package lists are read under O1's separate symlink rules.

```bash
omnitient overview work --root repo=$HOME/src/my-repo
omnitient overview work --root repo=$HOME/src/my-repo --json
omnitient overview work --root repo=$HOME/src/my-repo --index
```

`--index` writes a smaller JSON document (`omnitient/overview-index` version 1) from the same single assessment: per package its path, status, identity, delivery summary and, per stage, whether it is ready and which kinds of attention it needs, without messages or blocker lists.
It is meant for collections whose full `--json` document would exceed the output bound; ask `show --json` or `validate --json` for one package's detail, and compare the fields they share before relying on it (see section 12 of [docs/o2-overview-contract.md](docs/o2-overview-contract.md)).

Start implementing one package from a Claude Code session opened in the project.
The project skill `/omnitient-start PACKAGE --out DIR [--root NAME=DIR]... [--roots-file FILE] [--checkout DIR]` runs `omnitient start preview`, which only reads and shows the package, revision, target checkout, proposed handoff directory, declared inputs and proposed write scope, and waits for you before anything is written or edited.
After you agree, `omnitient start handoff` checks that what you were shown is unchanged (the package file, mappings, the target directory itself, the directory and the rendered handoff), then writes the READY handoff that `render --stage implementation --format md` would write (the Markdown only, no JSON), with a small reader probe, to a new directory outside the target and verifies the stored files.
The session then reads the handoff page by page against a printed plan and stops if it cannot establish that it read it all.
It refuses if anything changed, and a blocked package gets a refusal and no handoff.
A target that is not the working directory can be previewed but gets no token.
With `--mode commit --base REF --branch NAME` the preview also observes the checkout's Git state and shows where one local commit would land, from which base commit and what you authorize; a dirty checkout, an unresolved base or a conflicting branch gets no token, and a change after your go-ahead needs a fresh preview.
Omnitient only observes: the session creates the branch and the commit.
See [docs/start-contract.md](docs/start-contract.md).

```bash
omnitient start preview --root repo=$HOME/src/my-repo --out /tmp/handoff-1 -- work/my-package
omnitient start handoff --root repo=$HOME/src/my-repo --expect-preview TOKEN --out /tmp/handoff-1 -- work/my-package
```

Hand one commit to an independent reviewer.
`omnitient review prepare` takes a package that is ready for review, one local repository, a base and a candidate, and one track.
It resolves the two refs once to full commit ids and the candidate tree, shows the comparison and what it observed about the checkout, and distinguishes those Git identities from the package revision.
The regular track writes a self-contained, owner-only request file to a new directory outside the repository and its Git directories, and prints a short instruction that names it and asks the reader to verify the bundle first by the manifest and SHA-256 rule of the O1 contract; its Git commands run in a cleared environment, with the Git program and settings that resolved the ids, in that repository, and never fetch.
The directory is created, written and cleaned up relative to the parent that was checked, with exactly the modes 0700 and 0600 whatever the umask, so only its owner can read it.
The Codex track writes nothing and prints one `/autonomous-development:review-existing-pr` instruction with the pinned ids, the repository and the encoded package criteria (objective, scope, exclusions, acceptance and resolved decisions) that the session passes as the controller's import description, and withholds it when the checkout's HEAD is not the candidate or the repository has replacement refs.
Its output separates what was observed at preparation from what the review controller checks when the review runs; replacement refs added after preparation are neither detected nor switched off by the controller, and the contract records the decision that this leaves to the owner.
Evidence summaries and approval and recommendation notes are left out of both; the rest of the approved package content is not filtered.
A package that is not ready for review, a ref that does not resolve or is ambiguous, an untrusted Git (its program, directory and every directory above must be the owner's or root's and not group- or other-writable) or too old Git (2.32 is the minimum), or an ambiguous comparison gets a diagnostic and no instruction.
Nothing is launched, fetched or changed in Git.
See [docs/review-handoff-contract.md](docs/review-handoff-contract.md).
Dispatching one regular review from a Claude Code session, with a durable record that prevents a second reviewer, is the project skill `/omnitient-review-dispatch`, specified in [docs/review-dispatch-contract.md](docs/review-dispatch-contract.md).
The opt-in coordinated review protocol (dispatch protocol 3) freezes a complete inline review packet and a launch descriptor before the owner confirms, has the coordinator inspect the frozen packet in full and records that determination against its SHA-256, runs one headless reviewer through omnitient's own adapter, and records an attributed completion and a strict structured verdict; it is the project skill `/omnitient-review-coordinate`, specified in [docs/review-coordinate-contract.md](docs/review-coordinate-contract.md).

```bash
omnitient review prepare --root repo=$HOME/src/my-repo --repo $HOME/src/my-repo --base origin/main --candidate my-branch --track regular --out /tmp/review-1 -- work/my-package
omnitient review prepare --root repo=$HOME/src/my-repo --repo $HOME/src/my-repo --base origin/main --candidate my-branch --track codex -- work/my-package
```

### Commands

| Command | Purpose |
| --- | --- |
| `new` | Scaffold a draft, unapproved package. |
| `validate` | Schema validity, then readiness for each handoff stage. |
| `show` | Compact read-only inspection. |
| `render` | Generate `handoff-<stage>.md`, `.json` and a metadata sidecar that doubles as the bundle's completion manifest; with `--out -`, one document on standard output and no sidecar; with `--check DIR`, a read-only comparison of a delivered bundle with the current inputs, as text or, with `--json`, as one JSON document ([docs/development.md](docs/development.md#the-json-verdict)). |
| `approve` | Record approval of the present revision for a stage. |
| `evidence add` | Append a report, PR or commit reference. A local report reference needs a root the package already declares (it cannot declare one); see "evidence, context or both" in the tour. |
| `context add` / `context pin` | Add a context file (declaring its root if needed), or accept its changed digest. |
| `start` | `preview`: read-only summary of starting implementation (package, revision, target checkout, inputs, write scope). `handoff`: after the preview is confirmed unchanged, write the verified READY handoff (Markdown and a reader probe) to a new directory outside the target. |
| `review` | `prepare`: resolve one local Git comparison once and prepare the handoff for one independent review track (a request file, or one Codex skill instruction), without launching either. |
| `overview` | Read-only summary of the packages in one explicit directory: declared stage, readiness per handoff stage, advisory next steps. |
| `closeout` | Record the acceptance of the present revision of a manifest v2 package, with a snapshot of the chosen evidence. |
| `withdraw` | Withdraw an earlier acceptance by its id. |
| `upgrade` | Preview, or with an explicit file hash apply, the upgrade of one package from manifest v1 to v2. |
| `schema` | Print a packaged JSON Schema: the original v1 one by default, or `--schema-version 2`. |

Exit codes: `0` success; `1` refused or invalid input; `2` usage error; `3` valid but not ready for the requested stage.
`closeout`, `withdraw` and `upgrade` never evaluate readiness and never exit `3`.
`overview` reports its own outcomes with `0` and `1` only; a usage error is still `2`, and it never exits `3`.
Blocked valid packages alone do not fail it, but a malformed, unreadable, non-regular or linked manifest or candidate, a duplicate package id, a refusal or a failure to deliver the report to standard output does.
The report is built completely before it is written, but a delivery failure can still leave the reader with partial output: the exit status `1` and the `error[overview.stdout]` line on stderr are the signal.

## Things worth knowing

- **Valid is not ready.** A package can be schema-valid and still blocked: for an implementation handoff it needs every blocking decision resolved, every required context file present with the expected digest, and a current approval.
- **A blocked handoff says so.** A planning handoff for an unready package is still generated and prominently marked BLOCKED with the open decisions.
  An implementation or review handoff is refused unless `--allow-blocked` asks for a document that is itself marked BLOCKED.
- **Approvals follow content.** Changing the objective, scope, decisions or context makes earlier approvals stale.
  Evidence, recommendations and the lifecycle stage are outside that revision.
- **Approvals are provenance, not authentication.** They record who said what, when; nothing stops another process running as you from editing the file.
- **Only listed files are read.** Paths must be relative and stay inside their root, including through symlinks.
  Files such as `.env`, key and credential files and anything under `.git` or `.ssh` are always refused, and so is a root mapped into such a directory.
- **Context is evidence, not instructions.** Embedded files and all package text are quoted literally, in fenced blocks and code spans, so under CommonMark they cannot add or hide sections; the handoff states that they grant no permission to run commands.
  This is structural separation, not protection against a persuasive text.
- **Recommendations are declarations.** A recommended model, effort or account is not verified availability and not authorization.
- **Reproducible output.** The handoff contains no timestamps or host paths; host details go only into the `.meta.json` sidecar, which is not meant to be committed.
- **The sidecar records the write, not the bundle's home.**
  `handoff-<stage>.meta.json` holds the package file path and the root directories as they were when the bundle was written, plus the generation time.
  Copying or moving a bundle does not update them, and the digests still verify, so a copied bundle names its old location.
  Do not edit the sidecar.
  The handoff files themselves have no host paths.
  Rendering again gives the same bytes only when the package content (evidence included), the stage and format, the bytes and availability of every listed context file, and the Omnitient renderer are the same; an optional file that is absent under the new roots changes the handoff without failing the render ([section 8.2](docs/o1-contract.md#82-determinism)).
  How to move a bundle depends on which command wrote it.
  The sidecar's name does not say, because `render` and `start handoff` both write `handoff-implementation.meta.json` and `render` and `review prepare --track regular` both write `handoff-review.meta.json`; [section 8.4 of the contract](docs/o1-contract.md#84-outputs) tells the three producers apart by their manifest.
  - An ordinary `render --out` bundle: render from the final package file and roots into the final directory, or, if the bundle was already copied, run the same `render` again from there with `--force`.
  - A start bundle from `start handoff`: preview again from the final package file, roots and target, naming a new `--out`, confirm it, and start again; `start` has no `--force`, and the old token does not carry over to another directory.
  - A regular review bundle from `review prepare --track regular --out`: run `review prepare` again from the final package file, roots and repository into a new directory; the old bundle is left as it was.
  - `render --force` is not a way to move the last two: in the directory of a start or regular review bundle it replaces the sidecar with a render manifest that no longer lists the reader probe or `review-request.md`, and the command still reports success.
  - What a moved bundle needs: `review dispatch` verifies the bundle and observes the repository it names; `review coordinate` also opens the package file and the roots it names again, so a copy is bound to where it was prepared.
- **Bounded.** Package files, embedded context and rendered output have fixed size limits; exceeding one is an error, never a silent cut.

## Documentation

- [docs/o1-contract.md](docs/o1-contract.md): the O1 contract, schema, readiness rules and acceptance plan.
- [docs/o2-overview-contract.md](docs/o2-overview-contract.md): the O2 contract for `omnitient overview`: discovery rules, output schema, completeness and limits.
- [docs/start-contract.md](docs/start-contract.md): `omnitient start` and the `/omnitient-start` project skill.
- [docs/review-handoff-contract.md](docs/review-handoff-contract.md): `omnitient review prepare`, the comparison it pins and the two review tracks.
- [docs/review-dispatch-contract.md](docs/review-dispatch-contract.md): the `/omnitient-review-dispatch` project skill, the dispatch record and ledger, and the specifications for the VS Code view and quota-aware scheduling.
- [docs/review-coordinate-contract.md](docs/review-coordinate-contract.md): the coordinated review protocol (`omnitient review coordinate`) and the `/omnitient-review-coordinate` project skill: the frozen packet and descriptor, the headless adapter, attribution and the version 1 payload.
- [docs/development.md](docs/development.md): environment, checks, tests and conventions.
- [docs/ci.md](docs/ci.md): the CI workflow, runner selection and the steps for making the repository public.
- [docs/github-handoff.md](docs/github-handoff.md): the state of the GitHub repository, its templates and labels, and the independent review handoff.
