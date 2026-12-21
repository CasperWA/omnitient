<!--
SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
SPDX-FileCopyrightText: 2026 SINTEF Ocean AS

SPDX-License-Identifier: MIT
-->

# Development guide

## Environment

Use a Python 3.12 virtual environment.
Python 3.12 is the development baseline; the code must stay valid for `requires-python = ">=3.12"`.

```bash
pip install -e ".[dev]"
pre-commit install
```

Run the checks and tests from the activated environment.
The local pytest hooks use the `python` on `PATH`, so an inactive environment tests the wrong interpreter.

## Checks

`pre-commit` is the shared entry point, and CI runs it (see [ci.md](ci.md)).

```bash
pre-commit run --all-files                       # what runs on every commit
pre-commit run --all-files --hook-stage manual   # also the installed-wheel test
```

| Check | Tool |
| --- | --- |
| Formatting | Black (also applied to Python in Markdown through blacken-docs, pinned to the same version) |
| Lint and safe fixes | Ruff (`--no-unsafe-fixes`), configured in `pyproject.toml` |
| Types | mypy, strict, on `src/` |
| Security lint | Bandit on `src/` |
| Docs | markdownlint, and an offline check that relative Markdown links resolve |
| Notices | REUSE lint (`fsfe/reuse-tool`): every file has a license and copyright notice, in the file or in `REUSE.toml` |
| Workflows | actionlint (GitHub Actions workflow files) |
| Files | pre-commit-hooks (JSON, TOML, YAML, whitespace, large files, private keys, test naming) |
| Tests | pytest: unit tests on commit, the installed-wheel test in the manual stage, and the example's test alone when a commit changes only the contract or the example's package (not its generated handoffs, see below) |

The generated handoffs under `examples/*/handoffs/` are excluded from every hook, because they embed files verbatim.
So a commit (as opposed to `pre-commit run --all-files`) that changes only those files runs neither local pytest hook, and a hand-edited committed handoff is not caught locally.
CI catches it: its test jobs run the whole suite, and `tests/test_example.py` regenerates the handoff and compares it byte for byte.

Black, Ruff, mypy and Bandit are intentionally not in the `dev` extra.
Their versions are pinned once, in `.pre-commit-config.yaml`.
The `dev` extra holds the test tools (`pytest`, `pytest-cov`, and `markdown-it-py`, which parses handoffs in tests), `pre-commit` and the build backend; none of it is a runtime dependency.

To update them, run `pre-commit autoupdate` in a branch, restore anything that is a prerelease or drops a supported Python version, and run the checks.
Dependabot does not touch hook revisions; it covers GitHub Actions and the `dev` extra and build requirement in `pyproject.toml`.
`pre-commit autoupdate` does not update the Black pin inside the blacken-docs hook.
When you bump Black, change it in both the Black hook and the blacken-docs `additional_dependencies`.

## Tests

```bash
python -m pytest              # offline unit tests and the installed-wheel test, with coverage
python -m pytest -m "not packaging"
python -m pytest -m packaging
```

Every test is offline and works in temporary directories.
An autouse fixture makes any attempt to open a network connection fail the test.
The packaging test builds a wheel with `--no-build-isolation --no-index`, installs it into a throwaway virtual environment and runs the console script from another directory.
It needs `flit_core`, which the `dev` extra installs.
The render tests parse every handoff with `markdown-it-py` (a CommonMark parser, installed by the `dev` extra) to check that author text cannot change the document's structure; it is a test dependency only.
Tests that could block, such as opening a FIFO, run the command in a child process with a timeout, so a regression fails the test instead of hanging the run.
The coordinated-review tests run the adapter's real checks, which refuse an interpreter, or a directory above it, that others can change.
The tool-cache Python of a GitHub-hosted runner is world-writable, so the fixture client names a private launcher instead: a `#!/bin/sh` file in pytest's own temporary directory that runs the lane's own Python by its real path.
It also supplies the library directory of a shared Python build, which the adapter's environment (`HOME`, `LANG` and `PATH`) does not carry.
No check is relaxed; `tests/test_coordinate.py` asserts that an interpreter, or a directory above it, that others can change is still withheld.

CI runs the full suite and the installed-wheel test on Python 3.12, 3.13, 3.14 and 3.15 as `actions/setup-python` provides them; each run's log records the exact versions (run 39587221044: 3.12.15, 3.13.16, 3.14.8 and 3.15.0).
Before CI, the same checks passed locally on 3.12.15 (the development environment), 3.13.16, 3.14.4 from the Linux distribution and 3.15.0.
The lint, format and type hooks stay on 3.12.
Only one interpreter is needed to use or develop Omnitient.

To try another interpreter, create a disposable environment outside the repository and install the same test dependencies.
Create it with `uv venv --seed` as below.
Where an interpreter lacks `ensurepip` (for example a distribution Python without its `-venv` package, which was the case for 3.13 and 3.15 here), `uv venv` still works for an installed interpreter; `virtualenv -p /usr/bin/python3.15 PATH` also works, as does `mkvirtualenv`, but upgrade `pip` afterwards because the bundled seed can be older.
To run the pytest hooks under that interpreter, put its `bin` first on a `PATH` without unusual entries, install `pre-commit` there as well, and run `pre-commit run pytest --all-files` and `pre-commit run pytest-packaging --all-files --hook-stage manual`; check the printed interpreter in the coverage banner.

Install the `flit_core` range that `pyproject.toml` declares: with `--no-build-isolation`, pip builds with whatever `flit_core` is installed and does not check it against the build requirement.

```bash
uv venv --python /usr/bin/python3.14 --no-python-downloads --seed /tmp/omnitient-py314
/tmp/omnitient-py314/bin/python -m pip install "pytest~=9.1" "pytest-cov~=7.1" "flit_core>=4.1,<5" "markdown-it-py~=4.2"
/tmp/omnitient-py314/bin/python -m pip install --no-build-isolation -e .
/tmp/omnitient-py314/bin/python -m pytest
```

## Checking a delivered handoff

`omnitient render PACKAGE --stage S --check DIR` tells you whether an ordinary render bundle that was delivered earlier is intact, whether its documents are still what the inputs render now, and whether the package is ready now.
The three answers are separate on purpose, and the O1 contract ([o1-contract.md](o1-contract.md), section 8.4, "Checking a delivered ordinary bundle") defines each one, its exit code, what a difference can and cannot tell, and the limits of authenticity and concurrency.
This is the procedure; `test_the_documented_check_procedure_gives_the_documented_verdicts` in `tests/test_cli.py` runs its steps on a synthetic package.

1. Decide the four inputs yourself: the bundle directory, the package (file or directory), the host roots and the stage.
   Pass the roots as `--root NAME=ABSOLUTE_DIR` or `--roots-file FILE`, a file you own and trust.
   Nothing is discovered, and nothing is taken from the bundle's sidecar, whose recorded paths are only data.
2. Run the check, from any directory.
   It writes nothing and needs no writable directory:

   ```bash
   omnitient render pkg --stage planning --check bundle --root repo=$PWD/repo
   ```

3. Read the exit code, then the lines above it.
   `0`: the documents match (equality is no approval or authority to proceed, and a current BLOCKED document matches too, with its readiness shown).
   `3`: the bundle verifies and at least one named document differs from a rendering of the inputs now.
   `1`: the bundle does not verify, is not an ordinary bundle of that stage, or the current inputs cannot be assessed; the diagnostics say which, and nothing was compared.
   Inputs that cannot be assessed include a package that is missing or unreadable (also a name that is too long, or a parent directory that cannot be searched), and a root or roots file that is invalid or cannot be resolved (a link loop, a name that is too long, a path with a NUL character).
   Each one is an ordinary refusal on every supported Python version, never a traceback, and an input that cannot be assessed is never reported as a difference.
   `2`: a usage error.
   It has no verdict.
   The one that is specific to `--json` is `--json` without `--check` (for example together with `--out`): it is refused before anything is read or written, and prints no document.
4. Do not read a cause into a difference.
   Evidence added after delivery changes the documents but not the revision; reformatting the package changes the recorded file digest but not the documents; a changed context file changes the documents and the readiness but neither the revision nor the package file.
   The output gives these facts side by side and leaves the interpretation to you.
5. After moving a bundle, check it from its final place with the package and roots at their final places.
   The paths recorded in its sidecar are not opened, so the old places need not exist.
6. When you are about to act on a verdict, run the check at that moment.
   It describes the instants at which the files were read, it cannot tell an altered bundle whose manifest was rewritten from a changed input, and it is not a signature.
7. To use the verdict from a program, add `--json`:

   ```bash
   omnitient render pkg --stage planning --check bundle --root repo=$PWD/repo --json
   ```

   The command prints one JSON document (`omnitient/render-check`, version 1) and exits with the same status as the text form.
   Read `outcome`, `integrity.state`, each `documents[].state`, `currency.state` and `readiness.state` as separate fields, and read `unavailable` for what could not be assessed; do not search the text.
   The document holds no host path, no document content and no diagnostic text, only codes, digests, names and counts, and `omissions` says what it leaves out.
   It names the program (`tool.name` and `tool.version`) but not the file the code was loaded from, so a caller that must know which source answered checks that itself, for example by importing the module with the same interpreter and `PYTHONPATH`.
   `--json` is accepted only with `--check`; with `--out` it is a usage error and nothing is written.
   The fields are listed under "The JSON verdict" below.

A bundle written by `start handoff`, a regular review preparation or `--out -` is not an ordinary render bundle; the check refuses it with `check.bundle_unsupported` before opening any of its files.
The check applies stricter rules than the readers that verify a bundle after writing it (links are not followed, and only the stage's two document names may be listed), which the contract tabulates.

The output for a blocked package whose bundle still matches shows the current readiness beside the match, and the exit code is 0 because the documents match:

```text
omnitient render --check: stage planning
bundle integrity: verified (handoff-planning.meta.json; handoff-planning.md, handoff-planning.json; unlisted files are not read)
document currency: matches the current inputs (handoff-planning.md, handoff-planning.json)
package revision: recorded <64 hex>; current <64 hex> (same)
package file sha256: recorded <64 hex>; current <64 hex> (same)
  recorded values are provenance read from the manifest: not verified and never used to decide currency
current readiness for planning: BLOCKED (1 blocker(s))
  blocker[decision.unresolved] D1: ...
this compares bytes at the moment they were read; it is no approval, acceptance or authority to proceed, and the manifest does not show who wrote the bundle
```

### The JSON verdict

`--check DIR --json` prints the verdict as one JSON document on standard output in place of the text, with the same exit status.
One typed assessment (`omnitient.render_check`, which does no I/O) drives the text, the document and the exit status, so they cannot disagree, and the text, its streams and its exit statuses are the ones in the O1 contract ([o1-contract.md](o1-contract.md), section 8.4), byte for byte.
The O1 contract covers the three questions, the text form and the exit statuses `0`, `1` and `3` of the check; it does not define `--json`, so the document and its fields are specified only here.
`--json` without `--check` is a usage error, exit `2`, and nothing is written: it has no part in writing a handoff.
A usage error has no verdict and so no document.
Every other outcome, the refusals included, has exactly one document and nothing on standard error except the `warning[roots.unknown]` lines that the text form prints too.
That includes current inputs that cannot be examined, such as a package name that is too long or a root that is a link loop: the document says `unassessable` (integrity `verified`, currency and readiness `unavailable`, exit `1`), with no host path and no exception text.

| Key | Content |
| --- | --- |
| `schema`, `schema_version` | `omnitient/render-check`, `1`. |
| `tool` | `name` (`omnitient`) and `version` of the program that answered. Where it was loaded from, and whether that source is the one intended, is left to the caller. |
| `stage`, `outcome`, `exit_status` | The stage; `match`, `differs`, `bundle_incomplete`, `bundle_unsupported` or `unassessable`; and the process exit status (`0`, `3`, `1`, `1`, `1`). |
| `integrity` | `state` (`verified`, `not_verified` or `unsupported`), the `manifest` name derived from the stage, `reasons` (`check.bundle_incomplete` or `check.bundle_unsupported`), and for a refusal `problem_count` and `unreadable_count`, the number of problems that are a failure to read a file that is there. |
| `currency` | `state` (`matches`, `differs` or `unavailable`), `reasons` (`check.documents_match`, `check.documents_differ`, `check.not_compared` when integrity stopped the check, `check.unassessable`), and `differing`, the names of the documents that differ. For inputs that cannot be assessed, `underlying` lists the `code` and `severity` of their diagnostics. |
| `documents` | One entry per listed document: `name`, `format` (`md` or `json`) and `state` (`matches`, `differs` or `unavailable`). Empty when the bundle was refused, because nothing it lists was trusted. |
| `readiness` | `state` (`ready`, `blocked` or `unavailable`), the `stage`, `reasons`, and for a current readiness `blockers` and `warnings`, each with `count`, `listed` (the `code`, `severity` and `location` of the first 20) and `truncated`. |
| `package` | `state` (`assessed` or `unavailable`) and the current `revision` and `file_sha256`, or `null`. |
| `recorded` | `informational` is always `true`. The manifest's revision and package file digest, each only when exactly 64 lowercase hexadecimal characters and otherwise `null`, each beside its `relation` to the current value (`same`, `different` or `unavailable`). They never decide currency. |
| `unavailable` | The sections that could not be assessed, sorted: `currency`, `documents`, `package`, `readiness`, `recorded`. |
| `omissions`, `limits` | What no document contains, by name (`authority`, `diagnostic_messages`, `document_content`, `host_paths`, `recorded_metadata_beyond_digests`, `runtime_origin`, `source_verification`, `unlisted_files`), and the cut of each diagnostics list. |

The document is ASCII with a fixed key order, indented, and ends with one newline; the same assessment gives the same bytes.
It never holds a host path, the content of a document, a credential or the text of a diagnostic.
The names are derived from the stage, the digests are checked, and every diagnostic is a code, a severity and a location (a decision or context id), cut at 80 characters.
Every list is cut at 20 entries and says so, so no input makes it longer than 262,144 bytes.
A section that could not be assessed says `unavailable` with a reason code; a difference or a match is never made up for it.
A caller decides from the fields and never from the text, and `exit_status` is the status of the process.
Equality of the documents is still no authority to proceed.

The O1 contract's section 8.4 defines the three questions and the exit statuses; this section is the reference for the document.
`test_render_check_json.py` tests the assessment without any file, and the `test_json_check_*` tests in `tests/test_cli.py` run the command on synthetic bundles, including a consumer that decides every case from the fields alone.

## Notices

Two files hold the license text, and both are needed.
`LICENSE` is the file that people, GitHub and the wheel's metadata look for, and it names the copyright holders.
`LICENSES/MIT.txt` is the unmodified SPDX text that the REUSE specification requires for every license identifier used in `SPDX-License-Identifier` lines; without it `reuse lint`, and so the `reuse` hook, reports `Missing licenses: MIT`.
The wheel ships both (`license-files` in `pyproject.toml`), and the packaging test checks that.
Do not edit either by hand.

`REUSE.toml` carries the notice for files whose format cannot hold a comment, or whose bytes are generated and compared exactly: `LICENSE`, the pull request template and the example work package.
The packaged JSON Schema has a companion `.license` file instead, because it ships in the wheel, where `REUSE.toml` does not.

The committed example handoff is generated from the example work package and embeds only three first-party files (the O1 contract, `context.py` and `readiness.py`), so it carries the same notice through `REUSE.toml`.
That is specific to this example: a handoff generated from other packages embeds whatever context those packages list, carries no notice and makes no claim about who owns that context.

## Layout

| Path | Contents |
| --- | --- |
| `src/omnitient/schema.py` | Strict parsing and validation. |
| `src/omnitient/serialize.py` | Canonical form, stored format, content digest. |
| `src/omnitient/context.py` | Host mapping and safe context resolution. |
| `src/omnitient/readiness.py` | Per-stage readiness rules. |
| `src/omnitient/ops.py` | Pure transformations: approve, add evidence, edit context. |
| `src/omnitient/store.py` | Exclusive creation, checked updates, handoff bundle publication and verification, including the read-only reader of a delivered ordinary bundle behind `render --check`. |
| `src/omnitient/safeio.py` | Bounded regular-file reads and strict JSON parsing. |
| `src/omnitient/render.py` | Markdown and JSON handoffs, with no I/O. |
| `src/omnitient/render_check.py` | The typed verdict of `render --check`: the text, the `--json` document and the exit status, with no I/O. |
| `src/omnitient/collection.py` | Shallow, read-only discovery of the packages in one directory (O2). |
| `src/omnitient/overview.py` | Assessment of a collection with the O1 engine (O2). |
| `src/omnitient/overview_render.py` | JSON and text serialisation of an overview, with no I/O (O2). |
| `src/omnitient/delivery.py` | Delivery records (O3): requests, replay and conflict, status and summaries, the withdrawal reserve, with no I/O. |
| `src/omnitient/start.py` | Wording of the start preview and the change check, with no I/O. |
| `src/omnitient/review.py` | Wording of the review preparation: the comparison, the two tracks' instructions and the request file, with no I/O ([review-handoff-contract.md](review-handoff-contract.md)). |
| `src/omnitient/dispatch.py` | The dispatch record of one regular review: the key, the states, the one-run decision (also across keys), the check of a returned report, the coordinator's snapshot comparison, the recovery listing and the preview wording, with no I/O and no reviewer launching ([review-dispatch-contract.md](review-dispatch-contract.md)). |
| `src/omnitient/coordinate.py` | The coordinated review protocol: the self-contained packet and its coverage, the coordinator's inspection plan and the check of its recorded determination, the launch descriptor, the version 1 payload, the attribution of a process's completion and the adjudication of its payload, and when a pending run may be reconciled, with no I/O ([review-coordinate-contract.md](review-coordinate-contract.md)). |
| `src/omnitient/headless.py` | The execution adapter of the coordinated protocol: it establishes the client program, its environment and a neutral working directory from trusted local inputs, holds the launch lock, starts the one headless client process in its own process group with the qualified configuration, delivers the frozen packet and captures its output and its end within bounds. |
| `src/omnitient/ledger.py` | The private, locked ledger directory that holds the dispatch records, written crash-safely (a temporary file, then its final name). |
| `src/omnitient/gitref.py` | With the adapter, the only module that starts another program: read-only Git questions that resolve the review comparison once, that observe a checkout for the commit mode of `start`, and that take the coordinator's snapshots of a checkout around a review dispatch, and that read the change evidence of a coordinated review packet (refused where `git status` could start a configured helper, and never complete on a warning). |
| `src/omnitient/cli.py` | All terminal and file I/O. |
| `src/omnitient/data/` | Packaged JSON Schemas: v1 (`work-package.schema.json`) and v2 (`work-package.v2.schema.json`). |
| `.claude/skills/omnitient-start/` | The project skill that wraps `omnitient start` ([start-contract.md](start-contract.md)). |
| `.claude/skills/omnitient-review-dispatch/` | The project skill that dispatches one regular review ([review-dispatch-contract.md](review-dispatch-contract.md)). |
| `.claude/skills/omnitient-review-coordinate/` | The project skill that obtains one regular review through the coordinated protocol ([review-coordinate-contract.md](review-coordinate-contract.md)). |
| `tests/` | One test module per area. |
| `examples/` | A worked work package and its handoff. |

Keep validation, context resolution and rendering free of CLI I/O so they stay testable on their own.

## Conventions

- Runtime dependencies stay at zero unless a library simplifies the contract materially.
- Change `docs/o1-contract.md` together with behaviour; the acceptance table there names the tests.
  O3's manifest v2, delivery records and output versions are specified in [o3-closeout-contract.md](o3-closeout-contract.md), which says where it supersedes O1 and O2; [o3-verification-map.md](o3-verification-map.md) maps its criteria to tests.
  Manifest v1 behaviour (its digest and stored form) is frozen by `tests/test_v1_compat.py`.
- A diagnostic code is part of the interface. Add tests when adding or renaming one.
- The example work package pins digests of repository files.
  After changing a pinned file, run `omnitient context pin` for it and render the handoff again, as described in [examples/README.md](../examples/README.md); a test fails until you do.
  A pin also changes the example's content digest and file SHA-256, so update its tuple in `REAL_PACKAGES` in `tests/test_v1_compat.py` and run that test alongside `tests/test_example.py`.
- Every new first-party file needs an SPDX notice for the license and the copyright holders, in a comment where the format allows one and in `REUSE.toml` where it does not.
  Copy the header from a neighbouring file.
  See "Notices" below.
- Comments explain a non-obvious reason; they do not repeat what the code or a configuration key already says.
  Rationale for tooling and policy belongs in these documents, not in the configuration file.
- Markdown prose follows one sentence per line, so `.markdownlint.yaml` allows long lines (headings stay short), repeats a heading text under different parents and does not require aligned table pipes.
- Do not commit `*.local.json`, `*.meta.json` or anything holding host paths or credentials.
