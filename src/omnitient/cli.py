# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""Command-line interface. All file and terminal I/O lives here."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any, Literal, NoReturn, TextIO, cast, override

from omnitient import (
    __version__,
    coordinate,
    delivery,
    dispatch,
    gitref,
    headless,
    ledger,
    ops,
    overview_index,
    overview_render,
    readiness,
    render,
    review,
    rules,
    start,
)
from omnitient.context import (
    HostMapping,
    ResolvedContext,
    build_host_mapping,
    digest_file,
    resolve_context,
)
from omnitient.errors import Diagnostic, OmnitientError, refusal
from omnitient.limits import MAX_OUTPUT_BYTES, MAX_PACKAGE_BYTES
from omnitient.model import (
    CONTEXT_MODES,
    EVIDENCE_KINDS,
    HANDOFF_STAGES,
    Acceptance,
    ContextRef,
    GitProvenance,
    HandoffStage,
    WorkPackage,
)
from omnitient.overview import collection_overview
from omnitient.overview_render import escape_text, shorten
from omnitient.readiness import Readiness
from omnitient.rules import SHA256
from omnitient.safeio import NotRegularFileError, read_regular
from omnitient.schema import parse_package
from omnitient.serialize import content_digest, dumps, sha256_hex
from omnitient.store import (
    MANIFEST_SCHEMA,
    MANIFEST_SCHEMA_VERSION,
    DestinationChangedError,
    IncompleteBundleError,
    LoadedPackage,
    UnsupportedBundleError,
    create_package,
    create_private_directory,
    discard_in,
    load_package,
    ordinary_names,
    package_path,
    publish_bundle,
    publish_bundle_in,
    read_bundle,
    read_bundle_in,
    read_ordinary_bundle,
    remove_directory,
    update_package,
)

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2
EXIT_NOT_READY = 3


def _now() -> datetime:
    return datetime.now(UTC)


def _out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def _err(text: str) -> None:
    sys.stderr.write(text + "\n")


def _json(data: object) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False)


def _mapping(args: argparse.Namespace, pkg: WorkPackage | None = None) -> HostMapping:
    mapping = build_host_mapping(args.root or (), args.roots_file)
    if pkg is not None:
        for name in mapping.unknown_for(pkg):
            _err(
                f"warning[roots.unknown]: root '{name}' is mapped but not declared by the package"
            )
    return mapping


@dataclass(frozen=True)
class Assessment:
    loaded: LoadedPackage
    mapping: HostMapping
    resolved: list[ResolvedContext]
    reports: dict[HandoffStage, Readiness]


def _assess(args: argparse.Namespace) -> Assessment:
    loaded = load_package(args.package)
    mapping = _mapping(args, loaded.package)
    resolved = resolve_context(loaded.package, mapping)
    return Assessment(
        loaded, mapping, resolved, readiness.evaluate_all(loaded.package, resolved)
    )


def _add_package_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "package",
        type=Path,
        metavar="PACKAGE",
        help="package file, or a directory holding work-package.json",
    )


def _readiness_lines(report: Readiness, indent: str = "  ") -> list[str]:
    state = "READY" if report.ready else f"BLOCKED ({len(report.blockers)} blocker(s))"
    lines = [f"{report.stage}: {state}"]
    lines += [f"{indent}{d.format()}" for d in (*report.blockers, *report.warnings)]
    return lines


def _truncate(text: str, width: int) -> str:
    """First line of ``text``, marked with an ellipsis when anything was cut."""
    lines = text.splitlines() or [""]
    first = lines[0]
    if len(first) > width:
        return first[: width - 1] + "…"
    return first + "…" if len(lines) > 1 else first


def cmd_new(args: argparse.Namespace) -> int:
    pkg = ops.new_package(args.project, args.initiative, args.work_package, args.title)
    result = parse_package(dumps(pkg))
    if result.package is None:
        raise OmnitientError(result.diagnostics)
    path = package_path(args.path)
    create_package(path, pkg)
    _out(f"created {path}: {pkg.package_id} (stage draft, no approvals)")
    return EXIT_OK


def cmd_validate(args: argparse.Namespace) -> int:
    assessed = _assess(args)
    loaded, reports = assessed.loaded, assessed.reports
    digest = content_digest(loaded.package)
    if args.json:
        _out(
            _json(
                {
                    "schema_valid": True,
                    "package": loaded.package.package_id,
                    "content_digest": digest,
                    "readiness": {
                        stage: {
                            "ready": r.ready,
                            "blockers": [d.to_dict() for d in r.blockers],
                            "warnings": [d.to_dict() for d in r.warnings],
                        }
                        for stage, r in reports.items()
                    },
                }
            )
        )
    else:
        _out(f"schema: valid ({loaded.package.package_id}, revision {digest[:12]})")
        _out("readiness:")
        for report in reports.values():
            for line in _readiness_lines(report, "    "):
                _out(f"  {line}")
    if args.stage and not reports[args.stage].ready:
        return EXIT_NOT_READY
    return EXIT_OK


SHOW_SCHEMA = "omnitient/show"
SHOW_SCHEMA_VERSION = 1


def _show_delivery(pkg: WorkPackage) -> dict[str, object]:
    reserve = delivery.reserve_of(pkg)
    diag = delivery.reserve_deficit_diagnostic(pkg)
    return {
        "summary": delivery.summarize(pkg).to_dict(),
        "reserve": reserve.to_dict() if reserve else None,
        "diagnostics": [diag.to_dict()] if diag else [],
        "history": delivery.history_dict(pkg),
    }


def _delivery_show_lines(pkg: WorkPackage) -> list[str]:
    summary = delivery.summarize(pkg)
    lines = [f"delivery: {summary.describe()}"]
    statuses = {s.record.operation_id: s for s in delivery.acceptance_statuses(pkg)}
    for record in pkg.delivery:
        if isinstance(record, Acceptance):
            status = statuses[record.operation_id]
            linked = (
                f", withdrawn by {status.withdrawn_by}" if status.withdrawn_by else ""
            )
            lines.append(
                f"  {record.operation_id} acceptance of revision "
                f"{record.revision.digest[:12]} by {escape_text(record.actor)} at "
                f"{record.recorded_at} [{status.state}{linked}]"
            )
        else:
            lines.append(
                f"  {record.operation_id} withdrawal of {record.target_acceptance_id} "
                f"by {escape_text(record.actor)} at {record.recorded_at}"
            )
    diag = delivery.reserve_deficit_diagnostic(pkg)
    if diag:
        lines.append(f"  {diag.format()}")
    return lines


def cmd_show(args: argparse.Namespace) -> int:
    assessed = _assess(args)
    pkg, reports = assessed.loaded.package, assessed.reports
    digest = content_digest(pkg)
    states = {item.ref.id: item.status for item in assessed.resolved}
    if args.json:
        _out(
            _json(
                {
                    "schema": SHOW_SCHEMA,
                    "schema_version": SHOW_SCHEMA_VERSION,
                    "package": pkg.package_id,
                    "title": pkg.title,
                    "stage": pkg.stage,
                    "manifest_schema_version": pkg.schema_version,
                    "digest_scheme": pkg.digest_scheme,
                    "content_digest": digest,
                    "counts": {
                        "scope": len(pkg.scope),
                        "exclusions": len(pkg.exclusions),
                        "acceptance": len(pkg.acceptance),
                        "dependencies": len(pkg.dependencies),
                        "decisions": len(pkg.decisions),
                        "context": len(pkg.context),
                        "evidence": len(pkg.evidence),
                        "approvals": len(pkg.approvals),
                        "delivery": len(pkg.delivery),
                    },
                    "decisions": [
                        {
                            "id": d.id,
                            "status": d.status,
                            "needed_by": d.needed_by,
                            "question": d.question,
                        }
                        for d in pkg.decisions
                    ],
                    "context": [
                        {
                            "id": c.id,
                            "root": c.root,
                            "path": c.path,
                            "required": c.required,
                            "mode": c.mode,
                            "status": states[c.id],
                        }
                        for c in pkg.context
                    ],
                    "approvals": [
                        {
                            "id": a.id,
                            "stage": a.stage,
                            "approved_by": a.approved_by,
                            "approved_at": a.approved_at,
                            "current": a.content_digest == digest,
                        }
                        for a in pkg.approvals
                    ],
                    "evidence": [
                        {"id": e.id, "kind": e.kind, "ref": e.ref} for e in pkg.evidence
                    ],
                    "delivery": _show_delivery(pkg),
                    "readiness": {s: r.ready for s, r in reports.items()},
                }
            )
        )
        return EXIT_OK

    _out(f"{pkg.package_id}  stage={pkg.stage}  revision={digest[:12]}")
    _out(f"manifest: schema v{pkg.schema_version}, digest scheme {pkg.digest_scheme}")
    _out(f"title: {pkg.title}")
    _out(f"objective: {_truncate(pkg.objective, 100)}")
    _out(
        f"scope {len(pkg.scope)} | exclusions {len(pkg.exclusions)} | "
        f"acceptance {len(pkg.acceptance)} | dependencies {len(pkg.dependencies)}"
    )
    unresolved = sum(d.status == "unresolved" for d in pkg.decisions)
    _out(
        f"decisions: {len(pkg.decisions) - unresolved} resolved, {unresolved} unresolved"
    )
    for d in pkg.decisions:
        _out(
            f"  {d.id} {d.status} needed_by={d.needed_by}  {_truncate(d.question, 80)}"
        )
    _out(f"context: {len(pkg.context)} reference(s)")
    for c in pkg.context:
        _out(
            f"  {c.id} {c.root}:{c.path} "
            f"{'required' if c.required else 'optional'} {c.mode} [{states[c.id]}]"
        )
    _out(f"approvals: {len(pkg.approvals)}")
    for a in pkg.approvals:
        state = "current" if a.content_digest == digest else "stale"
        _out(f"  {a.id} {a.stage} by {a.approved_by} at {a.approved_at} [{state}]")
    _out(f"evidence: {len(pkg.evidence)}")
    for e in pkg.evidence:
        _out(f"  {e.id} {e.kind} {e.ref}")
    for line in _delivery_show_lines(pkg):
        _out(line)
    _out("readiness:")
    for report in reports.values():
        _out(f"  {_readiness_lines(report)[0]}")
    return EXIT_OK


def _handoff_manifest(
    stage: HandoffStage,
    outputs: Mapping[str, bytes],
    handoff: render.Handoff,
    assessed: Assessment | StartInputs,
    extra: Mapping[str, object] | None,
) -> bytes:
    """The completion manifest of o1-contract.md section 8.4, as bytes."""
    loaded = assessed.loaded
    meta = {
        "schema": MANIFEST_SCHEMA,
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "generated_at": ops.timestamp(_now()),
        "omnitient_version": __version__,
        "package_file": str(loaded.path.resolve()),
        "package_file_sha256": loaded.file_sha256,
        "target_stage": stage,
        "status": handoff.status,
        "content_digest": handoff.digest,
        "host_roots": {
            name: str(path) for name, path in sorted(assessed.mapping.roots.items())
        },
        "outputs": {name: sha256_hex(data) for name, data in outputs.items()},
        **(extra or {}),
    }
    return (_json(meta) + "\n").encode("utf-8")


def _publish_handoff(
    directory: Path,
    stage: HandoffStage,
    outputs: dict[str, bytes],
    handoff: render.Handoff,
    assessed: Assessment | StartInputs,
    *,
    force: bool,
    extra: Mapping[str, object] | None = None,
    mode: int | None = None,
) -> list[Path]:
    """Publish a handoff bundle, read it back and return the paths written.

    The manifest comes last and the bundle is verified under the reader rule of
    docs/o1-contract.md section 8.4, so a caller that reports success has a
    bundle whose files match their recorded SHA-256.
    """
    manifest_name = f"handoff-{stage}.meta.json"
    manifest_data = _handoff_manifest(stage, outputs, handoff, assessed, extra)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise refusal(
            "output.unwritable",
            f"cannot create {directory}: {exc.strerror}",
        ) from exc
    publish_bundle(
        directory,
        outputs,
        (manifest_name, manifest_data),
        overwrite=force,
        mode=mode,
    )
    shown = directory
    try:
        bundle = read_bundle(directory, manifest_name)
    except IncompleteBundleError as exc:
        raise refusal(
            "output.conflict",
            f"the bundle in {shown} does not verify after writing, so "
            f"another writer probably interfered: {exc}. Re-run the command.",
        ) from exc
    if bundle.files != outputs or bundle.manifest != json.loads(manifest_data):
        raise refusal(
            "output.conflict",
            f"the bundle in {shown} verifies, but it is another writer's, "
            "which replaced this command's output after it was written. "
            "Re-run the command if you need this output.",
        )
    return [directory / name for name in (*outputs, manifest_name)]


def cmd_render(args: argparse.Namespace) -> int:
    stage: HandoffStage = args.stage
    if args.check is not None:
        conflicts = [
            flag
            for flag, given in (
                ("--format", args.format_given),
                ("--allow-blocked", args.allow_blocked),
                ("--force", args.force),
            )
            if given
        ]
        if conflicts:
            _err(
                "omnitient render: error: --check reads and compares only, so it "
                f"takes no {' or '.join(conflicts)}"
            )
            return EXIT_USAGE
        return _render_check(args)
    if args.out == "-" and args.format == "both":
        raise refusal("render.format", "--out - needs --format md or --format json")
    assessed = _assess(args)
    loaded = assessed.loaded
    handoff = render.build_handoff(loaded.package, assessed.resolved, stage)
    report = handoff.readiness
    if not report.ready and stage != "planning" and not args.allow_blocked:
        _err(
            f"not ready for {stage}; nothing was written (use --allow-blocked for a BLOCKED document)"
        )
        for diag in report.blockers:
            _err(diag.format())
        return EXIT_NOT_READY

    outputs: dict[str, bytes] = {}
    if args.format in {"md", "both"}:
        outputs[f"handoff-{stage}.md"] = render.render_format(handoff, "md")
    if args.format in {"json", "both"}:
        outputs[f"handoff-{stage}.json"] = render.render_format(handoff, "json")

    if args.out == "-":
        sys.stdout.buffer.write(next(iter(outputs.values())))
        sys.stdout.flush()
    else:
        directory = Path(args.out)
        for path in _publish_handoff(
            directory, stage, outputs, handoff, assessed, force=args.force
        ):
            _out(f"wrote {path}")

    if not report.ready:
        _err(f"BLOCKED for {stage}: {len(report.blockers)} blocker(s)")
        for diag in report.blockers:
            _err(diag.format())
        return EXIT_NOT_READY
    return EXIT_OK


_CHECK_DIAGNOSTIC_LINES = 20
_CHECK_MESSAGE_WIDTH = 300


def _check_diagnostic(code: str, message: str) -> str:
    """One ``error[...]`` line whose text is bounded and has no terminal control."""
    return Diagnostic(code, "error", shorten(message, _CHECK_MESSAGE_WIDTH)).format()


def _recorded_hex(manifest: Mapping[str, Any], key: str) -> str | None:
    """A recorded digest, only when it is exactly a SHA-256 in hex; never other text."""
    value = manifest.get(key)
    return value if isinstance(value, str) and SHA256.fullmatch(value) else None


def _recorded_line(label: str, recorded: str | None, current: str) -> str:
    if recorded is None:
        return f"{label}: recorded not available; current {current}"
    relation = "same" if recorded == current else "different"
    return f"{label}: recorded {recorded}; current {current} ({relation})"


def _render_check(args: argparse.Namespace) -> int:
    """``render --check DIR``: is a delivered bundle the render of these inputs?

    Three separate questions, answered in this order and never mixed: whether
    the bundle verifies under its own manifest (integrity), whether the listed
    documents equal a rendering of the inputs named on this command line
    (currency), and what the current stage readiness is. It writes nothing and
    follows nothing the manifest supplies. A match is no authority to proceed.
    """
    stage: HandoffStage = args.stage
    manifest_name, markdown_name, document_name = ordinary_names(stage)
    try:
        bundle = read_ordinary_bundle(args.check, stage)
    except IncompleteBundleError as exc:
        unsupported = isinstance(exc, UnsupportedBundleError)
        code = "check.bundle_unsupported" if unsupported else "check.bundle_incomplete"
        for problem in exc.problems:
            _err(_check_diagnostic(code, problem))
        _err(
            "bundle integrity: "
            + (
                "not an ordinary render bundle of this stage"
                if unsupported
                else "does not verify under its own manifest"
            )
            + "; nothing was compared"
        )
        return EXIT_REFUSED

    listed = [name for name in (markdown_name, document_name) if name in bundle.files]
    kind = {markdown_name: "md", document_name: "json"}
    try:
        loaded = load_package(args.package)
        mapping = _mapping(args, loaded.package)
        resolved = resolve_context(loaded.package, mapping)
        handoff = render.build_handoff(loaded.package, resolved, stage)
        fresh = {
            name: render.render_format(handoff, cast(Literal["md", "json"], kind[name]))
            for name in listed
        }
    except OmnitientError as exc:
        for diag in exc.diagnostics:
            _err(shorten(diag.format(), _CHECK_MESSAGE_WIDTH))
        _err(
            _check_diagnostic(
                "check.unassessable",
                "the current inputs cannot be assessed, so nothing was compared",
            )
        )
        _err(
            f"bundle integrity: verified ({manifest_name}); "
            "document currency: cannot be assessed"
        )
        return EXIT_REFUSED

    changed = [name for name in listed if fresh[name] != bundle.files[name]]
    report = handoff.readiness
    _out(f"omnitient render --check: stage {stage}")
    _out(
        f"bundle integrity: verified ({manifest_name}; "
        f"{', '.join(listed)}; unlisted files are not read)"
    )
    if changed:
        _out(
            "document currency: differs from the current inputs "
            f"({', '.join(changed)})"
        )
        unchanged = [name for name in listed if name not in changed]
        if unchanged:
            _out(f"  equal to the current rendering: {', '.join(unchanged)}")
    else:
        _out(f"document currency: matches the current inputs ({', '.join(listed)})")
    _out(
        _recorded_line(
            "package revision",
            _recorded_hex(bundle.manifest, "content_digest"),
            handoff.digest,
        )
    )
    _out(
        _recorded_line(
            "package file sha256",
            _recorded_hex(bundle.manifest, "package_file_sha256"),
            loaded.file_sha256,
        )
    )
    _out(
        "  recorded values are provenance read from the manifest: not verified "
        "and never used to decide currency"
    )
    state = "READY" if report.ready else f"BLOCKED ({len(report.blockers)} blocker(s))"
    _out(f"current readiness for {stage}: {state}")
    diagnostics = [*report.blockers, *report.warnings]
    for diag in diagnostics[:_CHECK_DIAGNOSTIC_LINES]:
        _out(f"  {shorten(diag.format(), _CHECK_MESSAGE_WIDTH)}")
    if len(diagnostics) > _CHECK_DIAGNOSTIC_LINES:
        _out(f"  ... and {len(diagnostics) - _CHECK_DIAGNOSTIC_LINES} more")
    _out(
        "this compares bytes at the moment they were read; it is no approval, "
        "acceptance or authority to proceed, and the manifest does not show "
        "who wrote the bundle"
    )
    return EXIT_NOT_READY if changed else EXIT_OK


def _resolve_checkout(arg: Path | None) -> start.Checkout:
    """The actual target directory: ``--checkout``, else the working directory."""
    try:
        working = Path.cwd().resolve(strict=True)
        path = (arg if arg is not None else working).resolve(strict=True)
        info = path.stat()
    except (OSError, RuntimeError) as exc:
        raise refusal(
            "start.checkout",
            f"cannot resolve the target checkout: {exc}",
        ) from exc
    if not path.is_dir():
        raise refusal("start.checkout", "the target checkout is not a directory")
    forbidden = rules.forbidden_directory(path.parts)
    if forbidden:
        raise refusal(
            "start.checkout",
            f"the target checkout lies inside a directory named {forbidden!r}, "
            "which is never a work location",
        )
    return start.Checkout(
        path,
        info.st_dev,
        info.st_ino,
        os.path.lexists(path / ".git"),
        path == working,
    )


@dataclass(frozen=True)
class StartInputs:
    """Everything a start reads before context: package, mapping, target, directory."""

    loaded: LoadedPackage
    mapping: HostMapping
    checkout: start.Checkout
    destination: start.Destination | None
    digest: str
    git: tuple[start.GitObservation, start.CommitPlan] | None = None


def _destination(
    arg: Path | None, checkout: start.Checkout
) -> start.Destination | None:
    """The proposed handoff directory, resolved, and why it cannot be used."""
    if arg is None:
        return None
    try:
        path = arg.resolve()
        exists = os.path.lexists(path)
        parent_ok = path.parent.is_dir()
    except (OSError, RuntimeError) as exc:
        raise refusal(
            "start.out", f"cannot resolve the handoff directory: {exc}"
        ) from exc
    problem = None
    if path == checkout.path or path.is_relative_to(checkout.path):
        problem = (
            "is inside the target checkout, so it would be part of the write scope"
        )
    elif exists:
        problem = "already exists, and an existing file or directory is never reused"
    elif not parent_ok:
        problem = "has no existing parent directory, and none is created"
    return start.Destination(path, problem)


def _mode_usage(args: argparse.Namespace) -> str | None:
    """What is wrong with the mode options, if anything (a usage error)."""
    if args.mode == "commit":
        missing = [
            flag
            for flag, value in (("--base", args.base), ("--branch", args.branch))
            if value is None
        ]
        if missing:
            return f"--mode commit needs {' and '.join(missing)}"
    elif args.base is not None or args.branch is not None:
        return "--base and --branch belong to --mode commit"
    return None


def _observe_git(
    args: argparse.Namespace, checkout: start.Checkout, roots: Mapping[str, Path]
) -> tuple[start.GitObservation, start.CommitPlan]:
    """Ask Git, read-only, where a commit would land; the answer is not acted on here."""
    observed = gitref.observe_checkout(checkout.path, args.base, args.branch)
    return observed, start.plan_commit(observed, roots)


def _start_inputs(args: argparse.Namespace) -> StartInputs:
    loaded = load_package(args.package)
    mapping = _mapping(args, loaded.package)
    checkout = _resolve_checkout(args.checkout)
    return StartInputs(
        loaded,
        mapping,
        checkout,
        _destination(args.out, checkout),
        content_digest(loaded.package),
        _observe_git(args, checkout, mapping.roots) if args.mode == "commit" else None,
    )


def _facts(
    inputs: StartInputs, destination: start.Destination, document: bytes | None
) -> start.Facts:
    return start.gather_facts(
        revision=inputs.digest,
        file_sha256=inputs.loaded.file_sha256,
        package_file=inputs.loaded.path.resolve(),
        roots=inputs.mapping.roots,
        checkout=inputs.checkout,
        destination=destination.path,
        document=document,
        git=start.git_facts(*inputs.git) if inputs.git else None,
    )


def _start_preview_lines(
    inputs: StartInputs,
    resolved: list[ResolvedContext],
    handoff: render.Handoff,
    document: bytes | None,
) -> list[str]:
    plan = start.reading_plan(document) if document is not None else None
    withheld = (
        start.withheld_reasons(inputs.checkout, inputs.destination, plan)
        if plan is not None
        else []
    )
    git_lines = None
    if inputs.git is not None:
        observed, commit_plan = inputs.git
        withheld = [*withheld, *commit_plan.problems]
        git_lines = start.commit_lines(
            observed,
            commit_plan,
            inputs.digest,
            branch_ref=f"refs/heads/{observed.branch_name}",
        )
    facts = (
        _facts(inputs, inputs.destination, document)
        if inputs.destination is not None and document is not None
        else None
    )
    return start.preview_lines(
        inputs.loaded.package,
        inputs.digest,
        handoff.readiness,
        package_file=inputs.loaded.path.resolve(),
        file_sha256=inputs.loaded.file_sha256,
        checkout=inputs.checkout,
        roots=inputs.mapping.roots,
        resolved=resolved,
        destination=inputs.destination,
        document=document,
        plan=plan,
        token=facts.token if facts is not None else None,
        withheld=withheld,
        git_lines=git_lines,
    )


def cmd_start_preview(args: argparse.Namespace) -> int:
    usage = _mode_usage(args)
    if usage:
        _err(f"omnitient start preview: error: {usage}")
        return EXIT_USAGE
    inputs = _start_inputs(args)
    resolved = resolve_context(inputs.loaded.package, inputs.mapping)
    handoff = render.build_handoff(inputs.loaded.package, resolved, start.START_STAGE)
    # Rendering is part of readiness for the owner's purposes: a handoff that
    # cannot be rendered (for example over the output bound) must not preview READY.
    document = render.render_format(handoff, "md") if handoff.readiness.ready else None
    for line in _start_preview_lines(inputs, resolved, handoff, document):
        _out(line)
    if not handoff.readiness.ready:
        return EXIT_NOT_READY
    _out("no handoff was produced; it needs the owner's go-ahead for this scope")
    return EXIT_OK


# Advice of the shared bundle writer that this command cannot follow: it has no
# --force, and the directory it names is never reused.
_START_ADVICE = re.compile(
    r"[;,]?\s*(?:\(?remove the listed files or )?(?:use --force[^.)]*|[Rr]e-run the command)\)?\.?"
)


def _publish_for_start(
    out: Path,
    stage: HandoffStage,
    outputs: dict[str, bytes],
    handoff: render.Handoff,
    inputs: StartInputs,
) -> list[Path]:
    """Create ``out`` (it must be new), publish into it and leave nothing half-claimed.

    The directory has the bits 0o700 and the files 0o600 from the moment each
    exists, whatever the umask, and the caller's umask is kept: the handoff holds
    package content, the manifest holds host paths, and the parent may be shared.
    Nothing that exists is given other bits.
    """
    try:
        parent_fd = os.open(out.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise refusal(
            "start.out_unwritable",
            f"cannot create the handoff directory: {exc.strerror}. Preview again "
            "naming another new directory with --out.",
        ) from exc
    try:
        return _publish_private(parent_fd, out, stage, outputs, handoff, inputs)
    finally:
        os.close(parent_fd)


def _publish_private(
    parent_fd: int,
    out: Path,
    stage: HandoffStage,
    outputs: dict[str, bytes],
    handoff: render.Handoff,
    inputs: StartInputs,
) -> list[Path]:
    try:
        dir_fd, made = create_private_directory(parent_fd, out.name)
    except FileExistsError as exc:
        raise refusal(
            "start.out_exists",
            "the handoff directory already exists; an existing file or directory "
            "is never reused. Preview again naming a new directory with --out.",
        ) from exc
    except DestinationChangedError as exc:
        raise refusal(
            "start.out_unwritable",
            "the handoff directory changed while it was being created, so nothing "
            "is written into it. Preview again naming another new directory with "
            "--out.",
        ) from exc
    except OSError as exc:
        raise refusal(
            "start.out_unwritable",
            f"cannot create the handoff directory: {exc.strerror}. Preview again "
            "naming another new directory with --out.",
        ) from exc
    os.close(dir_fd)
    try:
        return _publish_handoff(
            out, stage, outputs, handoff, inputs, force=False, mode=0o600
        )
    except OmnitientError as exc:
        # Only the directory made here, and only if empty: nothing written is removed.
        remove_directory(parent_fd, out.name, made)
        raise OmnitientError(
            [
                Diagnostic(
                    d.code,
                    d.severity,
                    _START_ADVICE.sub("", d.message).rstrip(" .;,")
                    + ". Nothing is reused or replaced: preview again naming a new "
                    "directory with --out.",
                    d.location,
                )
                for d in exc.diagnostics
            ]
        ) from exc


def cmd_start_handoff(args: argparse.Namespace) -> int:
    try:
        shown = start.parse_token(args.expect_preview)
    except ValueError as exc:
        _err(f"omnitient start handoff: error: --expect-preview: {exc}")
        return EXIT_USAGE
    usage = _mode_usage(args)
    if usage is None and shown.commit_mode != (args.mode == "commit"):
        usage = (
            "--expect-preview is a commit-mode token; pass --mode commit"
            if shown.commit_mode
            else "--expect-preview is not a commit-mode token, so --mode commit "
            "cannot start from it"
        )
    if usage:
        _err(f"omnitient start handoff: error: {usage}")
        return EXIT_USAGE

    inputs = _start_inputs(args)
    if not inputs.checkout.is_working_directory:
        raise refusal(
            "start.checkout_not_cwd",
            "the target checkout is not this command's working directory, so "
            "implementation cannot start from here; run the preview and the start "
            "from the target directory",
        )
    # Cheap comparisons come before any context file is read.
    destination = inputs.destination
    if destination is None:  # the parser requires --out; this is a safeguard
        raise refusal("start.out", "no handoff directory was given with --out")
    # In commit mode these include the Git facts: a branch, HEAD, status or base that
    # moved since the preview is a material change, found before any context is read.
    changed = _facts(inputs, destination, None).changed_from(shown, early_only=True)
    if changed:
        raise _changed(changed)
    if inputs.git is not None and inputs.git[1].problems:
        raise refusal(
            "start.git_unusable",
            "the checkout cannot take a commit-mode start: "
            + "; ".join(inputs.git[1].problems)
            + ". Nothing was written; show the owner a new preview.",
        )
    if destination.problem:
        code = (
            "start.out_inside_checkout"
            if "inside" in destination.problem
            else "start.out_exists"
        )
        raise refusal(
            code,
            f"the handoff directory {destination.problem}. "
            "Preview again naming a new directory with --out.",
        )

    resolved = resolve_context(inputs.loaded.package, inputs.mapping)
    handoff = render.build_handoff(inputs.loaded.package, resolved, start.START_STAGE)
    if not handoff.readiness.ready:
        for line in _start_preview_lines(inputs, resolved, handoff, None):
            _out(line)
        return EXIT_NOT_READY
    document = render.render_format(handoff, "md")
    # What the owner confirmed includes the document itself: an optional input
    # that appeared or vanished keeps the package READY but changes the handoff.
    changed = _facts(inputs, destination, document).changed_from(shown)
    if changed:
        raise _changed(changed)
    plan = start.reading_plan(document)
    if not plan.establishable:
        raise refusal(
            "start.unreadable",
            "the handoff cannot be read under the bounded reading procedure: "
            + start.plan_summary(plan),
        )
    written = _publish_for_start(
        destination.path,
        start.START_STAGE,
        {start.HANDOFF_FILE: document, start.PROBE_FILE: start.probe_document()},
        handoff,
        inputs,
    )
    _out("omnitient start: handoff delivered")
    _out(f"handoff file: {escape_text(str(written[0]))}")
    _out(f"reader probe file: {escape_text(str(written[1]))}")
    _out(f"manifest: {escape_text(str(written[2]))}")
    _out(f"handoff bytes: {len(document)}")
    _out(f"handoff sha256: {sha256_hex(document)}")
    _out(
        "stored bytes verified against the manifest; what a reader's tool "
        "presents is not verified by this command"
    )
    if inputs.git is not None:
        # Before the reading plan: the plan is every line from 'reading plan:' on.
        observed, commit_plan = inputs.git
        _out(
            f"git commit mode confirmed: base commit {observed.base}, branch "
            f"{escape_text(observed.branch_name)}, branch action {commit_plan.action}; "
            "no Git write has been made"
        )
        _out(
            "git writes are the session's: read the handoff completely, then run "
            "'omnitient start git-check' immediately before the first Git write"
        )
    for line in start.plan_lines(plan):
        _out(line)
    return EXIT_OK


def cmd_start_git_check(args: argparse.Namespace) -> int:
    """Read-only recheck, immediately before the first Git write of commit mode."""
    try:
        shown = start.parse_token(args.expect_preview)
    except ValueError as exc:
        _err(f"omnitient start git-check: error: --expect-preview: {exc}")
        return EXIT_USAGE
    if not shown.commit_mode:
        _err(
            "omnitient start git-check: error: --expect-preview is not a "
            "commit-mode token"
        )
        return EXIT_USAGE
    checkout = _resolve_checkout(args.checkout)
    if not checkout.is_working_directory:
        raise refusal(
            "start.checkout_not_cwd",
            "the target checkout is not this command's working directory, so no "
            "Git write may follow from here",
        )
    observed = gitref.observe_checkout(checkout.path, args.base, args.branch)
    # The mapped roots are not known here; they were part of the confirmed facts,
    # and a root overlap is a function of Git facts compared below.
    commit_plan = start.plan_commit(observed)
    values = list(shown.values)
    values[4:6] = start.checkout_ids(checkout)
    values[len(start.FACT_NAMES) :] = start.git_facts(observed, commit_plan)
    changed = start.Facts(tuple(values)).changed_from(shown, early_only=True)
    if changed:
        raise _changed(changed)
    if commit_plan.problems:
        raise refusal(
            "start.git_unusable",
            "the checkout cannot take a commit-mode start: "
            + "; ".join(commit_plan.problems)
            + ". No Git write was made; show the owner a new preview.",
        )
    _out("omnitient start: git preconditions unchanged since the preview")
    _out(f"git work tree: {escape_text(str(checkout.path))}")
    _out(f"observed HEAD: {observed.head}")
    _out(f"git base commit: {observed.base}")
    _out(
        f"feature branch: refs/heads/{escape_text(observed.branch_name)}, "
        f"branch action {commit_plan.action}"
    )
    _out(
        "the checkout is clean; the first authorized Git write may follow now. "
        "this command made none, and it is valid only until that write"
    )
    return EXIT_OK


def _changed(names: list[str]) -> OmnitientError:
    return refusal(
        "start.changed",
        "changed since the preview, so nothing was started: "
        + ", ".join(names)
        + ". Show the owner a new preview.",
    )


_FileId = tuple[int, int]
_ANCESTOR_LIMIT = 4096


def _file_id(path: Path) -> _FileId:
    info = path.stat()
    return info.st_dev, info.st_ino


def _chain_ids(fd: int) -> list[_FileId]:
    """The identity of the directory ``fd`` holds and of each directory above it.

    The walk goes through ``..`` from the open directory, so it describes what
    the descriptor is and not what any path to it names now.
    """
    ids: list[_FileId] = []
    current = os.dup(fd)
    try:
        for _ in range(_ANCESTOR_LIMIT):
            info = os.fstat(current)
            ids.append((info.st_dev, info.st_ino))
            above = os.open(
                "..", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=current
            )
            os.close(current)
            current = above
            top = os.fstat(above)
            if (top.st_dev, top.st_ino) == ids[-1]:
                break
        else:
            raise OSError("the directory has too many parents")
    finally:
        os.close(current)
    return ids


@dataclass
class _Destination:
    """The selected new directory: its path, its name, and its parent held open.

    Everything that is created or removed afterwards is done relative to the
    open parent, so it concerns the directory that was selected and examined,
    not whatever the path comes to name later.
    """

    path: Path
    name: str
    parent_fd: int
    parent_id: _FileId

    def close(self) -> None:
        os.close(self.parent_fd)


def _outside_repository(message: str) -> OmnitientError:
    return refusal(
        "review.out_inside_repo",
        message + "; name a directory outside them with --out",
    )


def _review_destination(arg: Path, comparison: review.Comparison) -> _Destination:
    """The new directory for the regular track's file, resolved and checked.

    The parent is opened, and its identity and that of every directory above it
    are compared with the repository's, so that the check is of the directory
    that will be written into.
    """
    try:
        path = arg.resolve()
        exists = os.path.lexists(path)
        parent_ok = path.parent.is_dir()
    except (OSError, RuntimeError) as exc:
        raise refusal(
            "review.out", f"cannot resolve the output directory: {exc}"
        ) from exc
    if _in_repository(path, comparison):
        raise _outside_repository(
            "the output directory is inside the repository or its Git directory "
            "(which can lie outside the work tree, for a linked work tree or a "
            "separate Git directory), where it would change the repository"
        )
    if exists:
        raise refusal(
            "review.out_exists",
            "the output directory already exists, and an existing file or "
            "directory is never reused; name a new directory with --out",
        )
    if not parent_ok or not path.name:
        raise refusal(
            "review.out_parent",
            "the output directory has no existing parent directory, and none is "
            "created; name a new directory in an existing one with --out",
        )
    if not review.path_is_literal(path / review.REQUEST_FILE):
        raise refusal(
            "review.out_not_literal",
            "the path of the request file holds characters that cannot be given "
            "to a reader as they are, so no usable instruction could name it; "
            "use a directory whose absolute path has only letters, digits and "
            "._+=@:,/- after the leading slash",
        )
    try:
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise refusal(
            "review.out", f"cannot open the output directory's parent: {exc.strerror}"
        ) from exc
    try:
        ids = _chain_ids(parent_fd)
        info = os.fstat(parent_fd)
    except OSError as exc:
        os.close(parent_fd)
        raise refusal(
            "review.out", f"cannot examine the output directory's parent: {exc}"
        ) from exc
    if set(ids) & set(comparison.protected_ids):
        os.close(parent_fd)
        raise _outside_repository(
            "the output directory's parent is, or lies inside, the repository or "
            "its Git directory"
        )
    return _Destination(path, path.name, parent_fd, (info.st_dev, info.st_ino))


def _in_repository(path: Path, comparison: review.Comparison) -> bool:
    return any(
        path == top or path.is_relative_to(top)
        for top in (comparison.repo, *comparison.git_dirs)
    )


def _destination_changed(detail: str) -> OmnitientError:
    return refusal(
        "review.out_changed",
        f"the output directory changed while it was being prepared ({detail}), so "
        "no instruction names it. Nothing was reused; check the directory you "
        "named, then prepare again with a new directory",
    )


def _publish_for_review(
    destination: _Destination,
    comparison: review.Comparison,
    outputs: dict[str, bytes],
    handoff: render.Handoff,
    assessed: Assessment,
    extra: Mapping[str, object],
) -> list[Path]:
    """Create the new directory and publish into it; leave nothing half-claimed.

    The directory, every file in it and every removal are made relative to the
    parent that was opened and checked, so they concern that directory even if
    the path is changed meanwhile. The directory has the bits 0o700 and the
    files 0o600 whatever the umask: they hold package content and a host path,
    and the parent may be shared. A name that is replaced by someone with the
    command's own rights between a check and a removal is not covered.
    """
    manifest_name = f"handoff-{review.REVIEW_STAGE}.meta.json"
    manifest_data = _handoff_manifest(
        review.REVIEW_STAGE, outputs, handoff, assessed, extra
    )
    try:
        dir_fd, made = create_private_directory(destination.parent_fd, destination.name)
    except FileExistsError as exc:
        raise refusal(
            "review.out_exists",
            "the output directory already exists, and an existing file or "
            "directory is never reused; name a new directory with --out",
        ) from exc
    except DestinationChangedError as exc:
        raise _destination_changed("it is not the directory that was created") from exc
    except OSError as exc:
        raise refusal(
            "review.out_unwritable",
            f"cannot create the output directory: {exc.strerror}",
        ) from exc
    created: list[tuple[str, _FileId]] = []
    try:
        try:
            if set(_chain_ids(dir_fd)) & set(comparison.protected_ids):
                raise _destination_changed("it is inside the repository")
            created = publish_bundle_in(
                dir_fd, outputs, (manifest_name, manifest_data), mode=0o600
            )
            _check_read_back(dir_fd, manifest_name, outputs, manifest_data, destination)
            if _file_id(destination.path) != made or (
                _file_id(destination.path.parent) != destination.parent_id
            ):
                raise _destination_changed(
                    "the path no longer names the directory written"
                )
        except OSError as exc:
            raise _destination_changed(str(exc)) from exc
    except BaseException:
        discard_in(dir_fd, created, {**outputs, manifest_name: manifest_data})
        remove_directory(destination.parent_fd, destination.name, made)
        raise
    finally:
        os.close(dir_fd)
    return [destination.path / name for name in (*outputs, manifest_name)]


def _check_read_back(
    dir_fd: int,
    manifest_name: str,
    outputs: Mapping[str, bytes],
    manifest_data: bytes,
    destination: _Destination,
) -> None:
    """The bundle just written, read back under the reader rule, is this command's."""
    try:
        bundle = read_bundle_in(dir_fd, manifest_name)
    except IncompleteBundleError as exc:
        raise refusal(
            "output.conflict",
            f"the bundle in {destination.path} does not verify after writing, so "
            f"another writer probably interfered: {exc}. Re-run the command.",
        ) from exc
    if bundle.files != outputs or bundle.manifest != json.loads(manifest_data):
        raise refusal(
            "output.conflict",
            f"the bundle in {destination.path} verifies, but it is another writer's, "
            "which replaced this command's output after it was written. "
            "Re-run the command if you need this output.",
        )


def cmd_review_prepare(args: argparse.Namespace) -> int:
    track: review.Track = args.track
    if track == "regular" and args.out is None:
        _err("omnitient review prepare: error: --track regular needs --out DIR")
        return EXIT_USAGE
    if track == "codex" and args.out is not None:
        _err(
            "omnitient review prepare: error: --track codex writes nothing, so "
            "it takes no --out"
        )
        return EXIT_USAGE

    assessed = _assess(args)
    pkg = assessed.loaded.package
    digest = content_digest(pkg)
    comparison = gitref.resolve(
        args.repo,
        gitref.validate_ref("base", args.base),
        gitref.validate_ref("candidate", args.candidate),
        args.basis,
    )
    report = assessed.reports[review.REVIEW_STAGE]

    def show(
        withheld: Sequence[str],
        request_file: Path | None = None,
        request_sha256: str | None = None,
    ) -> None:
        for line in review.preparation_lines(
            pkg,
            digest,
            report,
            comparison,
            track,
            request_file=request_file,
            request_sha256=request_sha256,
            withheld=withheld,
        ):
            _out(escape_text(line))

    if not report.ready:
        show(["the package is not ready for review; see the blockers"])
        return EXIT_NOT_READY

    view = review.independent_view(pkg)
    handoff = render.build_handoff(view, assessed.resolved, review.REVIEW_STAGE)

    if track == "codex":
        reasons = []
        mismatch = review.checkout_mismatch(comparison)
        if mismatch:
            reasons.append(
                f"{mismatch}. The review skill reviews the checked-out "
                "commit and refuses any other; check out the candidate "
                "commit in a clean work tree and prepare again"
            )
        if comparison.has_replacements:
            reasons.append(
                "the repository has replacement refs (refs/replace/), which the "
                "review skill's controller would apply when it reads the change, "
                "so it could review something other than the pinned commits, and "
                "the skill cannot be told to ignore them; remove them, or use the "
                "regular track, which reads the change with them disabled"
            )
        if reasons:
            show(reasons)
            return EXIT_NOT_READY
        instruction = review.codex_instruction(pkg, digest, comparison)
        show([])
        _out("launch instruction (one line, for the owner to invoke):")
        _out(instruction)
        return EXIT_OK

    destination = _review_destination(args.out, comparison)
    try:
        return _prepare_regular(
            destination, comparison, view, handoff, assessed, digest, show
        )
    finally:
        destination.close()


def _prepare_regular(
    destination: _Destination,
    comparison: review.Comparison,
    view: WorkPackage,
    handoff: render.Handoff,
    assessed: Assessment,
    digest: str,
    show: Callable[..., None],
) -> int:
    markdown = render.render_format(handoff, "md").decode("utf-8")
    document = review.regular_document(markdown, view, digest, comparison).encode(
        "utf-8"
    )
    if len(document) > MAX_OUTPUT_BYTES:
        raise refusal(
            "output.too_large",
            f"the review request would be {len(document)} bytes; the limit is "
            f"{MAX_OUTPUT_BYTES}. Nothing was truncated; mark large optional "
            "context as mode 'reference'.",
        )
    extra = {
        "review": {
            "track": "regular",
            "repository": str(comparison.repo),
            "base_commit": comparison.base,
            "candidate_commit": comparison.candidate,
            "candidate_tree": comparison.candidate_tree,
            "basis": comparison.basis,
            "basis_commit": comparison.basis_commit,
            "basis_tree": comparison.basis_tree,
            "git_executable": str(comparison.git_executable),
            "git_version": comparison.git_version,
        }
    }
    written = _publish_for_review(
        destination,
        comparison,
        {review.REQUEST_FILE: document},
        handoff,
        assessed,
        extra,
    )
    show([], written[0], sha256_hex(document))
    _out("launch instruction (for a fresh read-only review session):")
    _out(review.regular_instruction(written[0], comparison))
    return EXIT_OK


BUNDLE_UNREADABLE = "dispatch.bundle_unreadable"


def _dispatch_prepared(bundle: Path) -> tuple[dispatch.Prepared, Path]:
    """The identity of a verified regular bundle and the request file's path."""
    prepared, request_file, _ = _verified_bundle(bundle)
    return prepared, request_file


def _verified_bundle(bundle: Path) -> tuple[dispatch.Prepared, Path, str]:
    """The identity of a verified regular bundle, the request file's path and the
    request text that was verified with it (:func:`_verified_bundle_read`)."""
    prepared, request_file, text, _ = _verified_bundle_read(bundle)
    return prepared, request_file, text


def _verified_bundle_read(
    bundle: Path,
) -> tuple[dispatch.Prepared, Path, str, Mapping[str, Any]]:
    """The identity of a verified regular bundle, the request file's path, the
    request text that was verified with it, and the manifest verified with both.

    Two refusals are told apart: ``dispatch.bundle_unreadable`` when every
    problem was a failure to read a file that is there (a permission denied),
    so what the bundle holds is not known, and ``dispatch.bundle_incomplete``
    when content is missing, invalid or different from the manifest. A value the
    reader cannot use at all (a name that is not text the file system accepts)
    is invalid content and never an exception that escapes.
    """
    try:
        verified = read_bundle(bundle, review.MANIFEST_FILE)
    except IncompleteBundleError as exc:
        if exc.unreadable and len(exc.unreadable) == len(exc.problems):
            raise refusal(
                BUNDLE_UNREADABLE,
                f"the bundle in {bundle} could not be read: {exc}",
            ) from exc
        raise refusal(
            "dispatch.bundle_incomplete",
            f"the bundle in {bundle} does not verify under the reader rule: {exc}. "
            "Prepare again with a new directory.",
        ) from exc
    except ValueError as exc:  # UnicodeError included: a name no file can have
        raise refusal(
            "dispatch.bundle_incomplete",
            f"the bundle in {bundle} does not verify under the reader rule: it "
            f"names a file that cannot exist ({type(exc).__name__}). Prepare again "
            "with a new directory.",
        ) from exc
    prepared = dispatch.prepared_from_bundle(verified.manifest, verified.files)
    request_file = bundle.resolve() / review.REQUEST_FILE
    if not review.path_is_literal(request_file):
        raise refusal(
            "dispatch.bundle_path",
            "the request file's path has characters that cannot be given to a "
            "reviewer as they are; prepare again in a directory with a plain path",
        )
    # prepared_from_bundle refused a bundle without the request, and the reader
    # verified these bytes against the manifest.
    text = verified.files[review.REQUEST_FILE].decode("utf-8", errors="replace")
    return prepared, request_file, text, verified.manifest


def _dispatch_ledger(path: Path, prepared: dispatch.Prepared) -> Path:
    """The ledger path, refused where it lies inside the prepared repository.

    This compares paths after resolving links; it is no identity check like the
    one that guards the bundle's own directory.
    """
    resolved = path.resolve()
    repository = Path(prepared.repository).resolve()
    if resolved == repository or repository in resolved.parents:
        raise refusal(
            "dispatch.ledger_in_repository",
            "the ledger lies inside the repository under review; it records the "
            "dispatch and must be outside the checkout",
        )
    return resolved


@dataclass(frozen=True)
class _DispatchFacts:
    prepared: dispatch.Prepared
    request_file: Path
    ledger: Path
    requested: dispatch.Requested
    instruction: str
    runs: list[dispatch.Record]
    others: list[dispatch.Record]
    unreadable: list[str]
    ended: list[dispatch.Record]
    ledger_empty: bool
    # The same review's runs under other requests that went past prepared, and
    # the identity of the ledger directory: both are bound by the confirmation.
    elsewhere: list[dispatch.Record]
    identity: str
    # Where the approved package content holds review material (review F-3).
    material: list[str]

    @property
    def token(self) -> str:
        return dispatch.token(
            self.prepared,
            self.requested,
            self.instruction,
            self.runs,
            str(self.ledger),
            elsewhere=self.elsewhere,
            ledger_identity=self.identity,
        )

    def launch_token(self, target: int) -> str:
        return dispatch.launch_token(
            self.prepared,
            self.requested,
            self.instruction,
            self.runs,
            str(self.ledger),
            elsewhere=self.elsewhere,
            ledger_identity=self.identity,
            target=target,
        )


def _check_protocol(args: argparse.Namespace) -> None:
    """Refuse a skill that speaks another dispatch protocol, before anything.

    The skill passes the protocol it was written for. An earlier command line
    does not know the option and refuses it as a usage error; this one refuses
    another value (adversarial T-8 of run 20261202T135009Z-262ab7c2).
    """
    if args.protocol != dispatch.PROTOCOL:
        raise refusal(
            "dispatch.protocol_mismatch",
            f"this command line speaks dispatch protocol {dispatch.PROTOCOL}, and "
            f"the caller asked for protocol {args.protocol}: the skill and the "
            "command line are of different versions. Nothing was read for a "
            "decision and nothing was written; use the skill of the same version "
            "as this command line (docs/review-dispatch-contract.md section 12.3)",
        )


def _dispatch_facts(args: argparse.Namespace) -> _DispatchFacts:
    _check_protocol(args)
    prepared, request_file, request_text = _verified_bundle(args.bundle)
    requested = dispatch.check_requested(args.model, args.effort)
    path = _dispatch_ledger(args.ledger, prepared)
    # The identity is read before the records, so a directory that replaced the
    # ledger after it was read is a different identity at the next check.
    identity = ledger.identity(path)
    everything, unreadable = ledger.read_all(path)
    return _DispatchFacts(
        prepared,
        request_file,
        path,
        requested,
        review.regular_instruction_for(request_file, prepared.key.candidate_commit),
        ledger.read_runs(path, prepared.key.key_id),
        dispatch.siblings(everything, prepared),
        unreadable,
        dispatch.ended_elsewhere(everything, prepared),
        not everything and not unreadable,
        dispatch.history_elsewhere(everything, prepared),
        identity,
        dispatch.review_material(request_text),
    )


def _observe_checkout(prepared: dispatch.Prepared) -> dispatch.Snapshot:
    """The snapshot of the repository under review, or a refusal."""
    return gitref.observe_snapshot(Path(prepared.repository))


def _observation_after(record: dispatch.Record) -> dispatch.Observation | None:
    """The check made when a launched run ends; ``None`` if nothing was launched
    with a baseline. A check that cannot be made is recorded with its reason, so
    the run is still recorded and the report says the check is incomplete."""
    if record.baseline is None:
        return None
    at = ops.timestamp(_now())
    try:
        return dispatch.observed(
            at, gitref.observe_snapshot(Path(record.baseline.path))
        )
    except OmnitientError as exc:
        return dispatch.unobserved(at, "; ".join(d.message for d in exc.diagnostics))


def _shown(lines: Iterable[str]) -> None:
    for line in lines:
        _out(escape_text(line))


# What the owner does about a record that cannot be read or is missing. Never
# removal: the records are the history that keeps a second reviewer from
# starting, and deleting one clears a blocker by hiding a run, not by settling it.
RESTORE_DAMAGED = (
    "Restore it from a copy, or repair it, as its owner, using independent "
    "evidence of that run (the runtime's own record of its launch and its end), "
    "and then ask again. Do not delete or move it to clear this: the records are "
    "the history that keeps a second reviewer from starting. If it cannot be "
    "restored, follow docs/review-dispatch-contract.md section 4.5"
)
RESTORE_MISSING = (
    "Restore each missing record from a copy, as its owner, and then ask again. "
    "Never remove or renumber other records to close the gap: a numbering without "
    "a gap would then hide the missing run instead of settling it. If a record "
    "cannot be restored, follow docs/review-dispatch-contract.md section 4.5, "
    "which settles the missing run on independent evidence"
)


def _ledger_problem_lines(problems: Sequence[str]) -> list[str]:
    """The problems of a ledger scan, missing records apart from damaged ones."""
    gaps = [p for p in problems if ledger.is_gap(p)]
    damaged = [p for p in problems if not ledger.is_gap(p)]
    found = []
    if damaged:
        found.append(
            "the ledger holds a record that cannot be read, which could be a run "
            "that is still active: " + "; ".join(damaged) + ". " + RESTORE_DAMAGED
        )
    if gaps:
        found.append(
            "the ledger is missing a record that its numbering shows was written, "
            "which could be a run that is still active: "
            + "; ".join(gaps)
            + ". "
            + RESTORE_MISSING
        )
    return found


def _ledger_blockers(
    others: Sequence[dispatch.Record], unreadable: Sequence[str]
) -> list[str]:
    """Why no new run may be offered, from the whole ledger and not one key."""
    found = []
    if others:
        found.append(
            "a run of this review may still be active under another request "
            "(the request names the checkout's branch and HEAD, so it changes when "
            "the checkout moves): "
            + "; ".join(dispatch.sibling_lines(others))
            + ". Recover it with 'omnitient review dispatch recover', which names "
            "for each run the route that settles it (a coordinated run: 'omnitient "
            "review coordinate reconcile'); no second reviewer is offered while it "
            "may be active"
        )
    found += _ledger_problem_lines(unreadable)
    return found


def _active_here(runs: Sequence[dispatch.Record]) -> list[dispatch.Record]:
    """Runs of this very key that may still be active."""
    return [r for r in runs if r.state in dispatch.ACTIVE]


def _active_here_text(runs: Sequence[dispatch.Record]) -> str:
    listed = "; ".join(
        f"run {r.run:02d} is {r.state}, handle {r.handle or 'none'}" for r in runs
    )
    if any(r.coordinated is not None for r in runs):
        return (
            f"a run of this review may still be active ({listed}). A coordinated "
            "launch is never waited for: 'omnitient review coordinate reconcile "
            "--protocol 3' records it only from process-owned evidence (with "
            "--evidence when the adapter preserved some; without it only when its "
            "recorded completion shows that the adapter observed the end, and its "
            "launch lock and process group show that nothing of it runs); a run "
            "whose end is uncertain stays pending. An explicit --new-run does not "
            "start a second reviewer while one may be active"
        )
    return (
        f"a run of this review may still be active ({listed}). Recover or "
        "reconcile it first: wait for it with its handle, or, when the owner "
        "establishes that it ended or never ran, record that with 'omnitient review "
        "dispatch mark --to failed'. An explicit --new-run does not start a second "
        "reviewer while one may be active"
    )


def _coordinator_code_lines(prepared: dispatch.Prepared) -> list[str]:
    """What the preview says about the code that runs these commands."""
    lines = [dispatch.COORDINATOR_CODE]
    here = Path(__file__).resolve()
    repository = Path(prepared.repository).resolve()
    if repository == here or repository in here.parents:
        lines.append(
            f"observed: the omnitient code running this command ({here}) lies inside "
            "the checkout under review, so the candidate controls what these "
            "commands do"
        )
    return lines


WITHHELD = (
    "launch confirmation: NOT OFFERED. This preview printed no dispatch token and no "
    "launch token, so there is nothing for the owner to confirm: stop here, launch "
    "nothing and start no run"
)
OFFERED = (
    "launch confirmation: OFFERED. Only for the owner's explicit confirmation of "
    "what this preview showed; the tokens below are valid for it alone"
)


def _active_selection_lines(active: Sequence[dispatch.Record]) -> list[str]:
    """What the owner is asked when a preview finds a run that may be active.

    The run may have appeared after the recovery scan, so nothing here counts as
    the owner's choice: the owner is shown the run and says whether it is the
    review of this action. Only a run the owner names is waited for or reported,
    and its exact key, run number and handle are carried on.
    """
    lines = [
        (
            "owner selection required: this preview found the run(s) below that may "
            "still be active, including one that may have appeared after the "
            "recovery scan. Nothing here selects one for you: show each to the "
            "owner and ask whether it is the review of this action"
        )
    ]
    for record in active:
        lines.append(
            f"    run {record.run:02d} under dispatch key {record.key_id}, handle "
            f"{record.handle or 'none'}, state {record.state}, request "
            f"{record.key.request_sha256}, candidate {record.key.candidate_commit}, "
            f"tree {record.key.candidate_tree}"
        )
    if any(r.coordinated is not None for r in active):
        lines.append(
            "a coordinated run is never waited for: only a run the owner names is "
            "reconciled ('omnitient review coordinate reconcile --protocol 3', on its "
            "launch lock) or reported, with exactly this key, run number and handle; "
            "if the owner says it is not this review, start nothing for it either, "
            "because it still blocks a second reviewer"
        )
        return lines
    lines.append(
        "only a run the owner names is waited for or reported, with exactly this key, "
        "run number and handle; if the owner says it is not this review, start "
        "nothing for it either, because it still blocks a second reviewer"
    )
    return lines


def _rerun_lines(ended: Sequence[dispatch.Record]) -> list[str]:
    """What the owner is shown when the review already ended under another key."""
    return [
        (
            "this review has already run under another request (the request names "
            "the checkout's branch and HEAD, so a new preparation after the "
            "checkout moved has another key; the comparison, with its resolved "
            "basis, is the same): "
            + "; ".join(dispatch.ended_lines(ended))
            + ". Show that result with 'omnitient review dispatch show --key KEY'. "
            "A launch now is a further run of the same review, not a first one, "
            "so it is offered only as the owner's explicit choice of a new run "
            "('begin --new-run' with the tokens below). That holds also when this "
            "request already has a prepared, never launched run: it is not "
            "launched, the new run is recorded beside it, and its record is kept"
        )
    ]


def _continuity_problems(args: argparse.Namespace, facts: _DispatchFacts) -> list[str]:
    """Why the ledger's continuity does not hold for this preview, if so.

    The ledger directory must be the one recovery read (its identity, which
    recovery prints), and a ledger without any record is offered a launch only
    with the owner's stated reconciliation (adversarial T-3).
    """
    found = []
    if args.ledger_identity != facts.identity:
        found.append(
            "the ledger directory is not the one recovery read (recovery: "
            f"{args.ledger_identity}; now: {facts.identity}): it was moved, removed, "
            "replaced or created since, so its continuity is visibly lost and a "
            "reviewer of this review may be active without being listed. Run "
            "'omnitient review dispatch recover' again, and reconcile any run it "
            "lists, or one the runtime's own record shows, before a launch is "
            "offered (docs/review-dispatch-contract.md section 4.5)"
        )
    if facts.ledger_empty and not args.ledger_reconciled:
        found.append(dispatch.LEDGER_RECONCILE)
    return found


def cmd_dispatch_preview(args: argparse.Namespace) -> int:
    facts = _dispatch_facts(args)
    _shown(
        dispatch.preview_lines(
            facts.prepared,
            facts.requested,
            facts.request_file,
            facts.runs,
            str(facts.ledger),
        )
    )
    _out("the coordinator supplies exactly this one generated instruction:")
    _out(facts.instruction)
    _shown(dispatch.eligibility_lines(facts.material, args.standing_context_eligible))
    if args.standing_context_eligible:
        _shown([dispatch.ELIGIBILITY_STATED])
    _shown(_coordinator_code_lines(facts.prepared))
    _shown(
        [
            (
                f"dispatch protocol: {dispatch.PROTOCOL} (the skill's, checked again "
                "by 'begin'; a confirmation of another version is not accepted)"
            ),
            f"ledger identity: {facts.identity}",
        ]
    )
    if facts.ledger_empty:
        _shown([dispatch.LEDGER_CONTINUITY])
        if args.ledger_reconciled:
            _shown(
                [
                    (
                        "--ledger-reconciled: the coordinator states that the owner "
                        "confirmed a first use of this ledger, or that independent "
                        "evidence shows no reviewer of this review may still be "
                        "active; nothing here verifies that statement"
                    )
                ]
            )
    problems = _continuity_problems(args, facts)
    if facts.material:
        problems.append(dispatch.ineligible_reason(facts.material))
    if not args.standing_context_eligible:
        problems.append(dispatch.ELIGIBILITY_NOT_STATED)
    problems += _ledger_blockers(facts.others, facts.unreadable)
    try:
        now = _observe_checkout(facts.prepared)
    except OmnitientError as exc:
        problems.append(
            "the checkout cannot be observed, so no baseline could be recorded "
            "before a launch: " + "; ".join(d.message for d in exc.diagnostics)
        )
    else:
        _shown(
            [
                (
                    "the checkout as observed now (this is not the baseline; the "
                    "baseline is taken when the launch is recorded):"
                ),
                (
                    f"    {now.path}, {dispatch.snapshot_name(now.branch)}, HEAD "
                    f"{now.head or 'no commit'}"
                ),
                (
                    f"    {len(now.staged)} staged, {len(now.unstaged)} unstaged, "
                    f"{len(now.untracked)} untracked, {len(now.refs)} refs"
                ),
            ]
        )
    if not dispatch.selectable_for(facts.requested).honours:
        problems.append(
            "the documented interface does not list the requested model and effort; "
            "no run is consumed until the owner decides what to request"
        )
    last = facts.runs[-1] if facts.runs else None
    changed = None
    relocated = (
        last is not None
        and last.state == "prepared"
        and dispatch.established_in(last) not in (None, facts.identity)
    )
    if relocated and last is not None:
        # A copy of a prepared run in a directory that replaced the one 'begin'
        # established it in: it is never launched here (review F-1).
        _shown(
            [
                (
                    f"run {last.run:02d} was established by 'begin' in the ledger "
                    f"directory {dispatch.established_in(last)}, and this directory "
                    f"is {facts.identity}: the ledger was moved, replaced or "
                    "restored from a copy after it was prepared, so that run is not "
                    "launched here, and a reviewer of this review may be active in "
                    "the ledger it was copied from. Reconcile that from independent "
                    "evidence (the runtime's own record of its agents) first; then "
                    "only the owner's explicit new run ('begin --new-run') is "
                    "offered, which keeps the copied record"
                )
            ]
        )
    if last is not None and last.state == "prepared":
        # A resumed run keeps what it was recorded with; what is shown, confirmed
        # and then sent must be that. A different request is a new run, which is
        # the owner's explicit choice and keeps the unlaunched record.
        changed = dispatch.request_disagreement(last, facts.requested)
        if changed is not None:
            _shown(
                [
                    (
                        f"{changed}; the unlaunched run keeps its recorded request. "
                        "To ask for the settings shown above instead, the owner "
                        "chooses a new run ('begin --new-run'), which keeps the "
                        "earlier record and consumes no reviewer run until it is "
                        "launched; to launch the recorded settings, ask for them"
                    )
                ]
            )
    if problems:
        _shown(f"no usable dispatch token: {reason}" for reason in problems)
        _out(WITHHELD)
        return EXIT_NOT_READY
    active = _active_here(facts.runs)
    if active:
        # Only the owner's reconciliation of a run that may be active opens the
        # way to another; neither token is offered meanwhile, so no new run is
        # authorized by this preview, explicit choice or not.
        _shown(
            [
                (
                    "no dispatch token and no new-run launch token are offered: "
                    f"{_active_here_text(active)}"
                ),
                *_active_selection_lines(active),
                (
                    "the 'next:' lines of the recorded runs above each describe "
                    "one record alone; none of them offers a launch while a run "
                    "may be active"
                ),
            ]
        )
        _out(WITHHELD)
        _out("nothing was launched and nothing was written")
        return EXIT_OK
    # A run of the same review that ended under another request makes any
    # launch now a further run, whatever this request holds (review F-1).
    rerun = bool(facts.ended)
    if rerun:
        _shown(_rerun_lines(facts.ended))
    _out(OFFERED)
    _out(f"dispatch token: {facts.token}")
    if (
        dispatch.next_step(last) == "launch"
        and changed is None
        and not rerun
        and not relocated
    ):
        _out(f"launch token: {facts.launch_token(dispatch.launch_target(facts.runs))}")
    else:
        # The owner may choose a new run. The run that 'begin --new-run' records
        # is left out of the token, and the token names the number it will have,
        # so it launches that run and no earlier, unlaunched one.
        token = facts.launch_token(len(facts.runs) + 1)
        _out(
            f"new-run launch token (only for 'begin --new-run', the owner's "
            f"explicit choice): {token}"
        )
    _out("nothing was launched and nothing was written")
    return EXIT_OK


def cmd_dispatch_begin(args: argparse.Namespace) -> int:
    facts = _dispatch_facts(args)
    if not dispatch.selectable_for(facts.requested).honours:
        _err(
            "omnitient review dispatch: the documented interface does not list the "
            "requested model and effort; nothing was written"
        )
        return EXIT_NOT_READY
    blockers = _ledger_blockers(facts.others, facts.unreadable)
    if facts.material:
        blockers.insert(0, dispatch.ineligible_reason(facts.material))
    if _active_here(facts.runs):
        blockers.append(_active_here_text(_active_here(facts.runs)))
    if blockers:
        _err("omnitient review dispatch: no new run; nothing was written")
        _shown(f"    {reason}" for reason in blockers)
        return EXIT_NOT_READY
    try:
        _observe_checkout(facts.prepared)
    except OmnitientError as exc:
        _err(
            "omnitient review dispatch: the checkout cannot be observed, so no "
            "baseline could be recorded before a launch; nothing was written"
        )
        _shown(f"    {d.message}" for d in exc.diagnostics)
        return EXIT_NOT_READY
    if facts.token != args.expect_token:
        raise refusal(
            "dispatch.changed",
            "the facts the owner confirmed changed after the preview (the bundle, "
            "the request, the instruction, the ledger, or the runs recorded for "
            "it); nothing was written. Show the owner a new preview.",
        )
    key = facts.prepared.key
    with ledger.locked(facts.ledger, create=True) as held:
        runs = held.runs(key.key_id)
        if [(r.run, r.state, r.handle) for r in runs] != [
            (r.run, r.state, r.handle) for r in facts.runs
        ]:
            raise refusal(
                "dispatch.changed",
                "another session recorded a run after the preview; nothing was "
                "written",
            )
        if facts.identity not in (ledger.ABSENT, held.identity()):
            raise refusal(
                "dispatch.changed",
                "the ledger directory was replaced after the preview (it is not "
                "the directory the owner confirmed); nothing was written. Recover "
                "and show the owner a new preview",
            )
        everything, unreadable = held.everything()
        if _history(dispatch.history_elsewhere(everything, facts.prepared)) != _history(
            facts.elsewhere
        ):
            raise refusal(
                "dispatch.changed",
                "a run of this review under another request started, ended or "
                "changed after the preview; nothing was written. Show the owner a "
                "new preview",
            )
        late = _ledger_blockers(
            dispatch.siblings(everything, facts.prepared), unreadable
        )
        if _active_here(runs):
            late.append(_active_here_text(_active_here(runs)))
        if late:
            _err("omnitient review dispatch: no new run; nothing was written")
            _shown(f"    {reason}" for reason in late)
            return EXIT_NOT_READY
        ended = dispatch.ended_elsewhere(everything, facts.prepared)
        if ended and not args.new_run:
            _shown(_rerun_lines(ended))
            _err(
                "omnitient review dispatch: this review already ran under another "
                "request, so a launch is a further run; pass --new-run only on the "
                "owner's explicit choice; nothing was written"
            )
            return EXIT_NOT_READY
        if runs and not args.new_run:
            _shown(dispatch.run_lines(runs[-1]))
            _err(
                "omnitient review dispatch: a run is already recorded for this "
                "review, so no second reviewer is started; resume or report it, "
                "or pass --new-run only on the owner's explicit choice"
            )
            return EXIT_NOT_READY
        if args.new_run and not runs and not ended:
            _err(
                "omnitient review dispatch: error: --new-run asks for a run after "
                "an earlier one, and none is recorded"
            )
            return EXIT_USAGE
        # The run records the directory it is created in, so the launch is bound
        # to the directory 'begin' established and not to whatever is at the
        # path later: a confirmation that named the ledger absent is accepted
        # only there (review F-1, adversarial T-1).
        established = held.identity()
        record = dispatch.new_record(
            facts.prepared,
            facts.requested,
            len(runs) + 1,
            ops.timestamp(_now()),
            str(facts.request_file.parent),
            established=established,
        )
        held.create(record)
    _out("omnitient review dispatch: run recorded before any launch")
    _out(f"dispatch key: {key.key_id}")
    _out(f"run: {record.run}")
    _out(f"state: {record.state}")
    _shown(
        [
            (
                f"ledger identity: {established} (the directory this run was "
                "established in; 'mark --to launching' launches it only there)"
            )
        ]
    )
    _out(
        "next: record 'launching' immediately before the runtime call, then "
        "'dispatched' with the handle once it is returned"
    )
    return EXIT_OK


def _history(found: Sequence[dispatch.Record]) -> list[tuple[str, int, str]]:
    return sorted((r.key_id, r.run, r.state) for r in found)


def _baseline_for(
    args: argparse.Namespace, held: ledger.Ledger, before: dispatch.Record
) -> tuple[dispatch.Snapshot, str, str]:
    """The baseline to record with the transition to launching, observed now, the
    bundle directory the reviewer is directed to and the tree of its basis.

    The bundle is the one named here: the launch token binds the instruction, and
    with it the request file's path, so it is the bundle the owner was shown. It
    replaces the one ``begin`` recorded, because the reviewer reads this request
    file and the return must check the same one.

    Before the checkout is read, the request recorded for the run, the one shown
    to the owner (the launch token) and the model and effort about to be sent to
    the runtime must agree; if they do not, nothing is launched or changed.
    """
    if args.bundle is None:
        raise refusal(
            "dispatch.baseline_required",
            "--bundle names the prepared bundle whose checkout is observed; no "
            "launch is recorded without a baseline, and nothing was changed",
        )
    if args.model is None or args.effort is None or args.expect_token is None:
        raise refusal(
            "dispatch.launch_facts_required",
            "--model and --effort (what is sent to the runtime) and "
            "--expect-token (the preview's launch token) are required with "
            "--to launching, so that what is launched is what was shown; nothing "
            "was changed",
        )
    prepared, request_file, request_text = _verified_bundle(args.bundle)
    material = dispatch.review_material(request_text)
    if material:
        raise refusal(
            "dispatch.reviewer_input_ineligible",
            dispatch.ineligible_reason(material)
            + "; nothing was launched and the record is unchanged",
        )
    if (
        prepared.key.key_id != args.key
        or (prepared.basis, prepared.basis_commit)
        != (before.basis, before.basis_commit)
        or before.basis_tree not in (None, prepared.basis_tree)
    ):
        raise refusal(
            "dispatch.key_mismatch",
            "the bundle is not the one this run was recorded for",
        )
    sent = dispatch.check_requested(args.model, args.effort)
    disagreement = dispatch.request_disagreement(before, sent)
    if disagreement is not None:
        raise refusal(
            "dispatch.request_mismatch",
            f"{disagreement}; nothing was launched and the record is unchanged",
        )
    runs = held.runs(args.key)
    if runs[-1].run != before.run:
        raise refusal(
            "dispatch.changed",
            "a later run is recorded for this review, so this one is not launched; "
            "nothing was changed",
        )
    earlier_active = _active_here(runs[:-1])
    if earlier_active:
        raise refusal(
            "dispatch.run_active",
            "nothing was launched and the record is unchanged: "
            + _active_here_text(earlier_active),
        )
    everything, unreadable = held.everything()
    blockers = _ledger_blockers(dispatch.siblings(everything, prepared), unreadable)
    if blockers:
        raise refusal(
            "dispatch.sibling_active",
            "nothing was launched and the record is unchanged: " + "; ".join(blockers),
        )
    instruction = review.regular_instruction_for(
        request_file, prepared.key.candidate_commit
    )
    ledger_path = str(_ledger_path(args))
    # Checked here, under the lock, at the last transition before the runtime
    # call: the runs of the same review under other requests and the ledger
    # directory are those the owner confirmed (review F-1, adversarial T-1, T-3).
    here = held.identity()
    established = dispatch.established_in(before)
    if established is not None and established != here:
        # A copy of the run in another directory (one that replaced the ledger
        # after 'begin', or a restored backup) is not the run 'begin' recorded
        # (review F-1 and adversarial T-1 of run 20261202T135009Z-262ab7c2).
        raise refusal(
            "dispatch.changed",
            f"run {before.run:02d} was established by 'begin' in the ledger "
            f"directory {established}, and the directory at this path is now "
            f"{here}: the ledger was moved, replaced or restored from a copy after "
            "'begin', so a reviewer of this review may be active without being "
            "listed here. Nothing was launched and the record is unchanged. Recover "
            "the ledger, reconcile any run the runtime's own record shows, and show "
            "the owner a new preview (docs/review-dispatch-contract.md section 4.5)",
        )
    elsewhere = dispatch.history_elsewhere(everything, prepared)
    accepted = {
        dispatch.launch_token(
            prepared,
            sent,
            instruction,
            runs,
            ledger_path,
            elsewhere=elsewhere,
            ledger_identity=here,
            target=before.run,
        )
    }
    if established == here:
        # A preview of a ledger that did not exist yet named it absent: the
        # confirmation is accepted for the run 'begin' established in the
        # directory that is locked now, and for no copy of it elsewhere.
        accepted.add(
            dispatch.launch_token(
                prepared,
                sent,
                instruction,
                runs,
                ledger_path,
                elsewhere=elsewhere,
                ledger_identity=ledger.ABSENT,
                target=before.run,
            )
        )
    if args.expect_token not in accepted:
        ended = dispatch.ended_elsewhere(everything, prepared)
        rerun = (
            " This review has run under another request: "
            + "; ".join(dispatch.ended_lines(ended))
            + ", so a launch now is a further run, which a new preview offers only "
            "as the owner's explicit choice of a new run ('begin --new-run')."
            if ended
            else ""
        )
        raise refusal(
            "dispatch.changed",
            "what the owner confirmed (the request, the model and effort, the "
            "instruction, the ledger directory, the run to launch, or the runs "
            "recorded for this review under this or another request) is not what "
            "would be launched; nothing was launched and the record is unchanged. "
            "Show a new preview." + rerun,
        )
    return _observe_checkout(prepared), str(request_file.parent), prepared.basis_tree


def _observation_lines(record: dispatch.Record) -> None:
    _shown(dispatch.observation_lines(record))


def _handle_elsewhere(
    held: ledger.Ledger, handle: str, key: str, run: int
) -> list[str]:
    """The other runs of the whole ledger that hold ``handle``.

    A handle names one agent, which runs one launch: it is never attached to a
    second run, under this key or another (adversarial T-4). A record that cannot
    be read, or a gap in a numbering, could hold it too, so then the handle is
    refused rather than attached (adversarial T-7).
    """
    everything, problems = held.everything()
    if problems:
        # A record that cannot be read, or a missing one, could hold this handle,
        # so it is not established that the handle is this run's alone: it is not
        # attached, and the run stays as it is, pending (adversarial T-7).
        raise refusal(
            "dispatch.handle_unverifiable",
            f"the handle {handle} is not attached: the ledger holds records that "
            "cannot be read or are missing from their numbering ("
            + dispatch.bounded_diagnostic("; ".join(problems), _WHY_CHARS)
            + "), and one of them could hold this handle for another run. The run "
            "is kept as it is and stays pending; nothing was changed. "
            + RESTORE_DAMAGED,
        )
    return [
        f"run {r.run:02d} under dispatch key {r.key_id} ({r.state})"
        for r in everything
        if r.handle == handle and (r.key_id, r.run) != (key, run)
    ]


def cmd_dispatch_mark(args: argparse.Namespace) -> int:
    with ledger.locked(_ledger_path(args)) as held:
        before = _run_of(held, args.key, args.run)
        # A run of the coordinated protocol is not this protocol's to write.
        dispatch.fence(before, None)
        if args.handle is not None and args.handle != before.handle:
            elsewhere = _handle_elsewhere(held, args.handle, args.key, args.run)
            if elsewhere:
                raise refusal(
                    "dispatch.handle_in_use",
                    f"the handle {args.handle} is already recorded for "
                    + "; ".join(elsewhere)
                    + ", so it is the agent of another launch and is not attached "
                    "to this run; nothing was changed",
                )
        baseline, launch_bundle, basis_tree = (
            _baseline_for(args, held, before)
            if args.to == "launching" and before.state == "prepared"
            else (None, None, None)
        )
        # The comparison is made before the run is recorded as ended, so it
        # comes before anything is reported.
        observation = _observation_after(before) if args.to == "failed" else None
        at = ops.timestamp(_now())
        if (
            args.to == "dispatched"
            and before.state == "dispatched"
            and before.handle is None
            and args.handle is not None
        ):
            # The documented recovery of a run dispatched without a handle.
            after = dispatch.attach_handle(
                before,
                args.handle,
                at=at,
                note=args.note or "",
                reported_model=args.reported_model,
                reported_effort=args.reported_effort,
            )
        else:
            after = dispatch.advance(
                before,
                args.to,
                at=at,
                handle=args.handle,
                reported_model=args.reported_model,
                reported_effort=args.reported_effort,
                note=args.note or "",
                baseline=baseline,
                observation=observation,
                bundle=launch_bundle,
                basis_tree=basis_tree,
            )
        held.replace(before, after)
        damaged = held.siblings(args.key, args.run)[1]
    _out(f"omnitient review dispatch: run {after.run:02d} is now {after.state}")
    _out(f"dispatch key: {after.key_id}")
    _damaged_siblings(damaged)
    _shown([f"handle: {after.handle or 'none'}"])
    _observation_lines(after)
    _out(f"next: {dispatch.STEP_TEXT[dispatch.next_step(after)]}")
    return EXIT_OK


def _ledger_path(args: argparse.Namespace) -> Path:
    return Path(args.ledger).resolve()


def _run_of(held: ledger.Ledger, key: str, run: int) -> dispatch.Record:
    """The run of this exact key and number, read alone.

    A damaged record of another run of the key, or a gap in the numbering, does
    not stop a healthy run from being recorded as ended: those are shown beside it
    (:func:`_damaged_siblings`). New runs and launches read the whole key and
    refuse on any such damage instead.
    """
    if not dispatch.KEY_ID.fullmatch(key):
        raise refusal(
            "dispatch.key_invalid", "--key is the 64 hexadecimal digits of a key"
        )
    return held.run(key, run)


def _damaged_siblings(problems: Sequence[str]) -> None:
    """Show what could not be read of the other runs of the key, never silently."""
    if problems:
        _shown(
            [
                (
                    "other records of this key could not be read, or are missing "
                    "from its numbering; they are shown here and did not stop this "
                    "command, which read the selected run alone (a new run or a "
                    "launch still refuses while one exists, because it could be a "
                    "run that is still active):"
                ),
                *(f"    {line}" for line in _ledger_problem_lines(problems)),
            ]
        )


INCONCLUSIVE_COMPARISON = "INCONCLUSIVE comparison check"


def _prepared_for_result(
    args: argparse.Namespace, before: dispatch.Record
) -> tuple[dispatch.Prepared | None, str | None]:
    """What the report is checked against: the record's own comparison.

    A bundle named on the command line must verify and be the one the run was
    recorded for. Without one, the record carries the comparison itself (from
    schema version 3), so a run is reported without preparing again.

    A record of version 1 or 2 does not hold the tree of the comparison basis,
    so it needs the bundle for that. When the bundle is not named, is gone,
    cannot be read or does not verify, the comparison is not available, and the
    second value says which evidence was missing: the run, whose completion and
    handle were already established, is then recorded as inconclusive with its
    report, its digest and its after check, and is never left active for want of
    it (owner decision R12, review F-4, adversarial T-6). A bundle that verifies
    and belongs to another run is refused, and nothing is changed.
    """
    legacy = dispatch.prepared_from_record(before) is None
    if args.bundle is not None:
        named = _bundle_label(str(args.bundle))
        try:
            if legacy and not Path(args.bundle).exists():
                return None, _comparison_unavailable(before, f"{named} is gone")
            prepared, _ = _dispatch_prepared(args.bundle)
        except OmnitientError as exc:
            if not legacy:
                raise
            why = dispatch.bounded_diagnostic(
                "; ".join(d.message for d in exc.diagnostics), _WHY_CHARS
            )
            unreadable = any(d.code == BUNDLE_UNREADABLE for d in exc.diagnostics)
            state = "could not be read" if unreadable else "does not verify"
            return None, _comparison_unavailable(before, f"{named} {state} ({why})")
        except OSError as exc:
            if not legacy:
                raise
            why = dispatch.bounded_diagnostic(
                exc.strerror or type(exc).__name__, _WHY_CHARS
            )
            return None, _comparison_unavailable(
                before, f"{named} could not be read ({why})"
            )
        if prepared.key != before.key:
            raise refusal(
                "dispatch.key_mismatch",
                "the bundle is not the one this run was recorded for",
            )
        return prepared, None
    found = dispatch.prepared_from_record(before)
    if found is None:
        return None, _comparison_unavailable(before, "no bundle was named (--bundle)")
    return found, None


def _comparison_unavailable(before: dispatch.Record, why: str) -> str:
    """The reason a legacy report is not checked against the comparison."""
    return (
        f"{INCONCLUSIVE_COMPARISON}: this record (schema version {before.version}) "
        "was written before records held the tree of the comparison basis, and "
        f"{why}, so the report was not checked against the prepared candidate and "
        "tree; it is kept exactly as returned for the owner to read"
    )


_LONG_PATH = 120
_WHY_CHARS = 200


def _bundle_label(path: str) -> str:
    """The bundle in the one-line request check, within the record's bounds.

    A record accepts a bundle path of 4096 characters, and the check is a text of
    at most 600. A long path is therefore not repeated in the text: the record
    holds it, and ``show`` prints it on its own line.
    """
    if len(path) <= _LONG_PATH:
        return f"the bundle {path}"
    return (
        "the recorded bundle (its path is long and is on the 'approved request "
        "bundle' line of the record)"
    )


def _not_verified(check: str) -> tuple[str, str]:
    """A request check that could not be verified, with the reason it gives.

    Owner decision R12: a report whose approved request cannot be verified at the
    return is inconclusive, so the result is ``mismatched`` with that reason.
    """
    return check, dispatch.inconclusive_request_reason(check)


def _request_check(before: dispatch.Record) -> tuple[str, str | None]:
    """The approved request read again: what was found and why it fails, if so.

    The bundle read is the one captured with the launch: the directory the
    reviewer was pointed to. A record that holds only the directory of the
    preparation (written before a launch recorded its own, or launched without
    one) is NOT VERIFIED: nothing shows that directory is the one the reviewer
    read, so it is not read as if it were. ``None`` as the second value means the
    request is the approved one; a string is the reason the report is not taken
    as a verdict: the request is no longer the approved one (CHANGED), or it
    could not be verified (NOT VERIFIED, which makes the request check
    INCONCLUSIVE under owner decision R12). Every diagnostic of the bundle's
    check is escaped and bounded before it is kept.
    """
    if before.bundle is None:
        return _not_verified(
            "NOT VERIFIED: this record was written before records named their "
            "bundle, so the bundle the reviewer read is not known, and the request "
            "the reviewer read is not established as the approved one"
        )
    if before.version < dispatch.LAUNCH_SCHEMA_VERSION or not before.bundle_at_launch:
        return _not_verified(
            "NOT VERIFIED: the bundle directory of this record was recorded when "
            "the run was prepared and not captured with the launch (a record "
            "written before launches recorded their bundle), so it is not shown "
            "to be the directory the reviewer read, and the request the reviewer "
            "read is not established as the approved one"
        )
    folder = Path(before.bundle)
    named = _bundle_label(before.bundle)
    try:
        if not folder.exists():
            return _not_verified(
                f"NOT VERIFIED: {named} is gone, so the request the reviewer "
                "read cannot be compared with the approved one"
            )
        prepared, _ = _dispatch_prepared(folder)
    except OmnitientError as exc:
        # The check names the bundle already, so its path is not repeated in the
        # diagnostic: a long path would otherwise use the bound and cut off the
        # cause (a permission denied) that tells unreadable from changed.
        why = dispatch.bounded_diagnostic(
            "; ".join(d.message for d in exc.diagnostics).replace(
                before.bundle, "the bundle directory"
            ),
            _WHY_CHARS,
        )
        if any(d.code == BUNDLE_UNREADABLE for d in exc.diagnostics):
            # Nothing shows what the bundle holds now: not a change, not verified.
            return _not_verified(
                f"NOT VERIFIED: {named} could not be read again ({why}), so the "
                "request the reviewer read cannot be compared with the approved "
                "one"
            )
        return (
            f"CHANGED: {named} no longer verifies ({why})",
            (
                "the approved request bundle no longer verifies, so what the "
                "reviewer read is not established as the approved request"
            ),
        )
    except OSError as exc:
        why = dispatch.bounded_diagnostic(
            exc.strerror or type(exc).__name__, _WHY_CHARS
        )
        return _not_verified(
            f"NOT VERIFIED: {named} could not be read again ({why}), so the "
            "request the reviewer read cannot be compared with the approved one"
        )
    if prepared.key != before.key:
        return (
            (
                f"CHANGED: {named} no longer holds the approved request (sha-256 "
                f"{prepared.key.request_sha256}, not {before.key.request_sha256})"
            ),
            (
                "the bundle no longer holds the approved request bytes, so what "
                "the reviewer read is not established as the approved request"
            ),
        )
    return (
        (
            f"{dispatch.REQUEST_VERIFIED} {named} still verifies and holds request "
            "sha-256 "
            f"{before.key.request_sha256} (read when the run was recorded as "
            "returned; the reviewer's own reading is not observed)"
        ),
        None,
    )


def _duplicate_check_incomplete(damaged: Sequence[str]) -> str:
    """The reason a report is not taken as a verdict when the duplicate-report
    check could not read every other run of the ledger. Bounded, so it always
    fits the one record that keeps it."""
    listed = dispatch.bounded_diagnostic("; ".join(damaged), _WHY_CHARS)
    return (
        "INCONCLUSIVE duplicate-report check: other records of the ledger (of this "
        f"key or of another request) could not be read when this report was "
        f"recorded ({listed}), and one of them could hold the same report, so it "
        "is not established that this report was not already recorded for another "
        "run; a later repair of those records does not change what was checked here"
    )


def _duplicates(
    everything: Sequence[dispatch.Record],
    before: dispatch.Record,
    digest: str,
    *,
    tied: bool,
) -> tuple[list[str], list[str]]:
    """Where the same report bytes are already recorded, as reasons and as notes.

    Every run is compared, under this request's key or another: after ordinary
    checkout drift a rerun of the same review has another key, and the report
    stored for the earlier run must not be taken as the rerun's (review F-4).
    The relation is named with the comparison identity of
    :func:`dispatch.comparison_identity`.

    The digest shows only that two reports are byte for byte the same. For a
    run of the same review that is the replay this check exists for: the bytes
    may be that run's report again, so they are a reason (the result is
    mismatched). For another review it is supporting evidence only (adversarial
    T-5 of run 20261202T135009Z-262ab7c2): when the run is tied to its launch by
    its handle (``tied``), the identical bytes are a note and not a reason,
    because the report was checked against this comparison's own ids; without a
    handle the report is tied to the run by its number alone, and identical
    bytes recorded for another review leave that tie insufficient, so they are a
    reason.
    """
    reasons: list[str] = []
    notes: list[str] = []
    mine = dispatch.comparison_identity(before.key, before.basis_commit)
    for other in everything:
        if (other.key_id, other.run) == (before.key_id, before.run):
            continue
        if other.result is None or other.result.report_sha256 != digest:
            continue
        if other.key_id == before.key_id:
            where = f"run {other.run:02d}"
        elif dispatch.comparison_identity(other.key, other.basis_commit) == mine:
            where = (
                f"run {other.run:02d} under dispatch key {other.key_id} (the same "
                "review under another request)"
            )
        else:
            where = (
                f"run {other.run:02d} under dispatch key {other.key_id} (another "
                "review)"
            )
            if tied:
                notes.append(
                    f"the same report bytes are recorded for {where}: the digest "
                    "shows only that the two reports are byte for byte the same. It "
                    "is not taken as a replay, because that run reviewed another "
                    "comparison, this report was checked against this comparison's "
                    "own candidate and tree, and the run is tied to its launch by "
                    "its handle; the report is kept verbatim. This note is not kept "
                    "in the record"
                )
                continue
            reasons.append(
                f"the same report was already recorded for {where}, and this run "
                "has no handle, so the report is tied to it only by the run number: "
                "the digest shows only that the bytes are the same, and that tie "
                "does not show that they are not that run's report, so it is not "
                "taken as this run's"
            )
            continue
        reasons.append(
            f"the same report was already recorded for {where}, so it may be stale "
            "and is not taken as this run's: the digest shows that the bytes are "
            "the same as that run's report of the same review, and cannot tell a "
            "replay from a fresh report that happens to be identical"
        )
    return reasons, notes


def _comparison_of(record: dispatch.Record) -> tuple[object, ...]:
    """What the textual check of a run's report depends on, from its record."""
    return (
        record.key,
        record.version,
        record.basis,
        record.basis_commit,
        record.basis_tree,
    )


def _checked_report(
    args: argparse.Namespace, record: dispatch.Record, text: str
) -> dispatch.Result:
    """The textual check of the report against the run's comparison (pure apart
    from reading a named legacy bundle), or the inconclusive result when that
    comparison is not available."""
    prepared, unavailable = _prepared_for_result(args, record)
    if prepared is not None:
        return dispatch.check_report(text, prepared)
    return dispatch.Result(
        "mismatched",
        (unavailable or "",),
        sha256_hex(text.encode("utf-8")),
        text,
    )


def cmd_dispatch_result(args: argparse.Namespace) -> int:
    if args.runtime_status != "completed":
        _out(
            "omnitient review dispatch: the end of the run is not established, so "
            "nothing was recorded"
        )
        _out(
            "what is not known: whether the reviewer finished, and whether the text "
            "is its final report or a part of it"
        )
        _out(
            "the run is kept as it is, its baseline is kept, and its after check "
            "stays PENDING; record the result only when the runtime reports the "
            "run completed"
        )
        return EXIT_NOT_READY
    raw = b""
    try:
        raw = read_regular(args.report_file, dispatch.MAX_REPORT_BYTES)
        if len(raw) > dispatch.MAX_REPORT_BYTES:
            raise ValueError(f"larger than {dispatch.MAX_REPORT_BYTES} bytes")
        text = raw.decode("utf-8")
        if "\0" in text:
            raise ValueError("it holds a NUL character")
    except (OSError, ValueError, NotRegularFileError) as exc:
        held_bytes = (
            f" The file's first {len(raw)} bytes have SHA-256 {sha256_hex(raw)}."
            if raw
            else ""
        )
        raise refusal(
            "dispatch.report_unreadable",
            f"the report file cannot be used: {exc}. Nothing was truncated and "
            f"nothing was recorded; the run is kept as it is.{held_bytes} If the "
            "runtime reported that the run completed, it has ended without a "
            "report this ledger can keep: record that with 'omnitient review "
            "dispatch mark --to failed --note', naming the runtime's report of "
            "the end and why the report was not recorded. That compares the "
            "checkout with the baseline before the run is recorded as ended. The "
            "report itself is then kept only where the runtime or the "
            "coordinator stored it, not in the ledger",
        ) from exc
    path = _ledger_path(args)
    # The textual check is pure and is the slowest part of a return, so it is made
    # before the writer lock is taken (adversarial T-3 of run
    # 20261202T135009Z-262ab7c2): a long report no longer keeps every other
    # writer of the ledger waiting while it is parsed. It needs only the run's
    # comparison, which no transition changes, and under the lock the run is
    # read again: the check is used only for the same run with the same
    # comparison, and the run's state, its handle and the duplicate-report check
    # are decided there, in the same locked write that records the result.
    if not dispatch.KEY_ID.fullmatch(args.key):
        raise refusal(
            "dispatch.key_invalid", "--key is the 64 hexadecimal digits of a key"
        )
    early: dispatch.Record | None = None
    checked: dispatch.Result | None = None
    if path.is_dir():  # a missing ledger is refused by the lock, as before
        early, _ = ledger.read_run(path, args.key, args.run)
        checked = _checked_report(args, early, text)
    with ledger.locked(path) as held:
        before = _run_of(held, args.key, args.run)
        # A run of the coordinated protocol is not this protocol's to write.
        dispatch.fence(before, None)
        # A synchronous return: the runtime's call returned the final message,
        # and the run is still recorded as launching. It is recorded as
        # dispatched, with the handle the call returned, and as returned in one
        # locked write, so nothing is left between the return and the record
        # (adversarial T-4 of run 20261202T135009Z-262ab7c2).
        synchronous = before.state == "launching"
        if before.handle is not None and args.handle != before.handle:
            raise refusal(
                "dispatch.handle_mismatch",
                f"run {before.run:02d} was recorded with handle {before.handle}; "
                "--handle must name the run whose notification delivered the "
                "report, so a report of another run is not recorded for this one; "
                "nothing was changed",
            )
        if before.handle is None and args.handle is not None and not synchronous:
            raise refusal(
                "dispatch.handle_mismatch",
                f"run {before.run:02d} has no recorded handle, so the report cannot "
                "be tied to it by one; omit --handle; nothing was changed",
            )
        if synchronous and args.handle is not None:
            elsewhere = _handle_elsewhere(held, args.handle, args.key, args.run)
            if elsewhere:
                raise refusal(
                    "dispatch.handle_in_use",
                    f"the handle {args.handle} is already recorded for "
                    + "; ".join(elsewhere)
                    + ", so it is the agent of another launch and its report is "
                    "not recorded for this run; nothing was changed",
                )
        if (
            early is not None
            and checked is not None
            and _comparison_of(before) == _comparison_of(early)
        ):
            result = checked
        else:
            # The record changed its comparison between the two readings (a
            # legacy run promoted at its launch): check again, under the lock.
            result = _checked_report(args, before, text)
        reasons = list(result.reasons)
        damaged = held.siblings(args.key, args.run)[1]
        everything, problems = held.everything()
        duplicate, notes = _duplicates(
            everything,
            before,
            result.report_sha256,
            tied=before.handle is not None or args.handle is not None,
        )
        reasons += duplicate
        if problems:
            # Kept with the result, so a reconnect, a later 'show' and a repair of
            # the damaged record afterwards all still say it. The whole ledger is
            # read: a damaged record under another key cannot be told apart from
            # a run of the same review under another request.
            reasons.append(_duplicate_check_incomplete(problems))
        request, changed = _request_check(before)
        if changed is not None:
            reasons.append(changed)
        result = replace(
            result,
            outcome="mismatched" if reasons else "matched",
            reasons=tuple(reasons),
            request=request,
        )
        # The checkout is compared with its baseline before the report is
        # recorded or shown, so the observation never follows the verdict.
        observation = _observation_after(before)
        at = ops.timestamp(_now())
        ended = (
            dispatch.advance(
                before,
                "dispatched",
                at=at,
                handle=args.handle,
                note=dispatch.SYNCHRONOUS_NOTE,
            )
            if synchronous
            else before
        )
        after = dispatch.returned(
            ended,
            result,
            at=at,
            reported_model=args.reported_model,
            reported_effort=args.reported_effort,
            observation=observation,
        )
        held.replace(before, after)
    _out(f"omnitient review dispatch: run {after.run:02d} returned")
    _out(f"dispatch key: {after.key_id}")
    if synchronous:
        _shown(
            [
                (
                    "recorded as dispatched and returned in one write: the run was "
                    "launching and the runtime's call returned its final message "
                    f"(a synchronous return), with handle {args.handle or 'none'}"
                )
            ]
        )
    _damaged_siblings(damaged)
    _shown(f"note: {line}" for line in notes)
    if problems:
        _out(
            "a damaged record could hold the same report, so the check that this "
            "report was not already recorded for another run is INCONCLUSIVE; that "
            "is recorded with the result and shown by every later 'show'"
        )
    _observation_lines(after)
    _shown([f"approved request, read again at the return: {request}"])
    if after.handle is None:
        _out(
            "the run has no recorded handle, so the report is tied to it only by the "
            "run number you named"
        )
    # The same statement 'show' prints for this run on every later reading: the
    # result as the common writer recorded it.
    result = after.result or result
    _out(dispatch.report_check_line(result))
    if result.outcome == "mismatched":
        _shown(f"    {reason}" for reason in result.reasons)
        if dispatch.request_inconclusive(result):
            _out(
                "show it as inconclusive, not as a verdict: the run is recorded as "
                "returned with the report exactly as returned and its SHA-256, the "
                "original baseline, the after check and why the request could not "
                "be verified, and 'review dispatch show' prints the same outcome "
                "on every later reading"
            )
        _out(
            "the check is textual and cannot establish what the report concludes; "
            "the report is kept exactly as returned, and 'review dispatch show' "
            "prints it for the owner to read"
        )
    _out(
        "review completion accepts nothing: it records no approval and closes no "
        "package"
    )
    return EXIT_OK if result.outcome == "matched" else EXIT_NOT_READY


def cmd_dispatch_recover(args: argparse.Namespace) -> int:
    path = _ledger_path(args)
    # Read before the records, and printed for the preview to compare
    # (adversarial T-3): a ledger replaced after this has another identity.
    identity = f"ledger identity: {ledger.identity(path)}"
    if not path.exists():
        # The limits are stated here too: an absent directory is what a lost or
        # renamed ledger looks like (review F-5, adversarial T-2).
        _shown(
            [
                f"omnitient review dispatch: there is no ledger directory {path}",
                (
                    "no run is recorded there; name the ledger that holds the run, "
                    "if there is one"
                ),
                identity,
                dispatch.LEDGER_CONTINUITY,
                ledger.UNDETECTED_LOSSES,
            ]
        )
        return EXIT_NOT_READY
    if args.key is not None and not dispatch.KEY_ID.fullmatch(args.key):
        raise refusal(
            "dispatch.key_invalid", "--key is the 64 hexadecimal digits of a key"
        )
    # With --key only that key's records are read, and only its problems are
    # shown: a key-filtered recovery does not print what other reviews hold. The
    # launch checks still read the whole ledger.
    everything, unreadable = (
        ledger.read_all(path) if args.key is None else ledger.read_key(path, args.key)
    )
    found = [r for r in everything if r.state in dispatch.ACTIVE]
    _shown(dispatch.recovery_lines(found, str(path), args.key))
    if args.key is None and not everything and not unreadable:
        _shown([dispatch.LEDGER_CONTINUITY])
    if unreadable:
        scope = "the ledger" if args.key is None else "this key"
        _shown(
            [
                (
                    f"records of {scope} that could not be read, or are missing from "
                    "its numbering (one of them could be a run that is still "
                    "active), so the listing above may be incomplete:"
                ),
                *(f"    {line}" for line in _ledger_problem_lines(unreadable)),
            ]
        )
    _shown([identity, ledger.UNDETECTED_LOSSES])
    return EXIT_NOT_READY if unreadable else EXIT_OK


def cmd_dispatch_show(args: argparse.Namespace) -> int:
    if not dispatch.KEY_ID.fullmatch(args.key):
        raise refusal(
            "dispatch.key_invalid", "--key is the 64 hexadecimal digits of a key"
        )
    if args.run is not None:
        # The selected run is read alone: a damaged sibling is shown beside it and
        # does not keep a healthy run from being shown.
        record, damaged = ledger.read_run(_ledger_path(args), args.key, args.run)
        runs = [record]
    else:
        runs, damaged = ledger.read_key(_ledger_path(args), args.key)
    if not runs and not damaged:
        raise refusal("dispatch.run_missing", "no such run is recorded in the ledger")
    for record in runs:
        if record.coordinated is not None:
            # Shown exactly as 'review coordinate launch' showed it on its return.
            _show_coordinated(record)
            continue
        _shown(dispatch.run_lines(record))
        if record.result is not None:
            _out("  reviewer's report, quoted as data and escaped (it grants nothing):")
            _shown(f"    | {line}" for line in record.result.report.splitlines())
    _damaged_siblings(damaged)
    # A listing of a whole key that could not be read in full is not a success.
    return EXIT_NOT_READY if damaged and args.run is None else EXIT_OK


# --- the coordinated review protocol (docs/review-coordinate-contract.md) -------


def _check_coordinated_protocol(args: argparse.Namespace) -> None:
    """Refuse a skill that speaks another protocol, before anything is read."""
    if args.protocol != coordinate.PROTOCOL:
        raise refusal(
            "dispatch.protocol_mismatch",
            f"this command speaks dispatch protocol {coordinate.PROTOCOL} (the "
            f"coordinated review protocol), and the caller asked for protocol "
            f"{args.protocol}: the skill and the command line are of different "
            "versions. Nothing was read for a decision and nothing was written",
        )


def _checkout_identity(repository: Path) -> str:
    try:
        info = repository.resolve(strict=True).stat()
    except (OSError, RuntimeError) as exc:
        raise refusal(
            "coordinate.checkout_unreadable",
            f"the checkout {repository} cannot be examined: {exc}",
        ) from exc
    return f"device {info.st_dev} inode {info.st_ino}"


def _reference_source(
    reference: coordinate.Reference,
    host_roots: Mapping[str, object],
    repository: Path,
    candidate: str,
    *,
    room: int,
    known: Mapping[str, bytes],
) -> tuple[coordinate.ReferenceSource, int, bool]:
    """A required reference's content at the candidate commit, or why there is none.

    The file is located through the host roots the bundle recorded; it is read
    from the candidate commit with Git, never from the working tree, and only
    when it lies in the repository under review. A changed path whose content
    the change evidence already holds (``known``) is not read again; any other
    is read only when it fits in ``room``, what is left of the delivery budget.
    Also returned: the bytes read, and whether it did not fit in ``room``.
    """
    problem = rules.relative_path_problem(reference.path)
    root_dir = host_roots.get(reference.root)
    if problem is not None:
        return (
            coordinate.ReferenceSource(reference, None, None, f"its path {problem}"),
            0,
            False,
        )
    if not isinstance(root_dir, str) or not root_dir.startswith("/"):
        return (
            coordinate.ReferenceSource(
                reference, None, None, "its root is not mapped in the verified bundle"
            ),
            0,
            False,
        )
    repo = repository.resolve()
    root = Path(root_dir).resolve()
    located = root / reference.path
    if not (repo in located.parents):
        return (
            coordinate.ReferenceSource(
                reference,
                None,
                None,
                "it lies outside the repository under review, so its content at the "
                "candidate cannot be read from the comparison",
            ),
            0,
            False,
        )
    named = located.relative_to(repo).as_posix()
    # Its links are followed in the candidate commit's tree, as 'review prepare'
    # follows them in the file system, and kept inside its root.
    within = root.relative_to(repo).as_posix() if repo in root.parents else ""
    repo_path, problem = gitref.resolve_in_commit(
        repo, commit=candidate, path=named, within=within
    )
    if repo_path is None:
        return coordinate.ReferenceSource(reference, None, None, problem), 0, False
    via_link = repo_path != named
    if repo_path in known:
        return (
            coordinate.ReferenceSource(
                reference, repo_path, known[repo_path], None, via_link
            ),
            0,
            False,
        )
    content, problem, size = gitref.source_at(
        repo, commit=candidate, path=repo_path, max_bytes=max(room, 0)
    )
    too_large = content is None and size is not None and size > room
    return (
        coordinate.ReferenceSource(reference, repo_path, content, problem, via_link),
        len(content or b""),
        too_large,
    )


def _packet_for(
    prepared: dispatch.Prepared,
    request_text: str,
    host_roots: Mapping[str, object],
    manifest: Mapping[str, object],
) -> coordinate.Packet:
    """The packet of a verified bundle's comparison, derived from the repository.

    The bundle is checked against what it was prepared from
    (:func:`_preparation_problems`), and every read is bounded by what is left of
    one delivery budget: the change evidence first, then each required
    reference, so their sum is never read beyond it.
    """
    key = prepared.key
    repository = Path(prepared.repository)
    budget = coordinate.DELIVERY_BUDGET_BYTES
    evidence = gitref.change_evidence(
        repository,
        basis_commit=prepared.basis_commit,
        basis_tree=prepared.basis_tree,
        candidate_commit=key.candidate_commit,
        candidate_tree=key.candidate_tree,
        max_paths=coordinate.MAX_PATHS,
        budget=budget,
    )
    handoff = coordinate.handoff_of(request_text, key.candidate_commit)
    references, reference_problems = coordinate.required_references(handoff)
    collection_problem = evidence.over_budget
    used = sum(len(c.diff) + len(c.source or b"") for c in evidence.changes)
    known = {c.path: c.source for c in evidence.changes if c.source is not None}
    sources: list[coordinate.ReferenceSource] = []
    for reference in references:
        if collection_problem is not None or evidence.total is None:
            skipped = (
                "it was not read: what was read before it already exceeds the "
                "delivery budget"
            )
            sources.append(coordinate.ReferenceSource(reference, None, None, skipped))
            continue
        source, read, too_large = _reference_source(
            reference, host_roots, repository, key.candidate_commit,
            room=budget - used, known=known,
        )  # fmt: skip
        used += read
        if too_large:
            collection_problem = (
                "over the delivery budget: the change evidence and the required "
                f"references read up to the required context "
                f"{escape_text(reference.context_id)[:80]} already exceed the budget "
                f"of {budget} bytes, so the rest was not read; nothing is cut short, "
                "so no launch is offered"
            )
        sources.append(source)
    total = evidence.total
    if total is None:
        collection_problem = (
            f"truncated comparison: more than {coordinate.MAX_PATHS} paths changed; "
            "nothing is cut short, so no launch is offered"
        )
        total = len(evidence.changes)
    return coordinate.build_packet(
        package_id=prepared.package_id,
        key=key,
        basis=prepared.basis,
        basis_commit=prepared.basis_commit,
        basis_tree=prepared.basis_tree,
        handoff=handoff,
        changes=evidence.changes,
        total_paths=total,
        references=sources,
        reference_problems=reference_problems,
        collection_problem=collection_problem,
        preparation_problems=_preparation_problems(
            prepared, handoff, host_roots, manifest
        ),
        delivery_budget=budget,
        context_budget=coordinate.CONTEXT_BUDGET_TOKENS,
    )


def _preparation_problems(
    prepared: dispatch.Prepared,
    handoff: str | None,
    host_roots: Mapping[str, object],
    manifest: Mapping[str, object],
) -> list[str]:
    """Why the bundle is not what its own sources give now, if it is not.

    A bundle that verifies against its manifest can still be restored from an
    older copy or edited consistently, manifest included. So what it says is
    derived again from where it came from: the basis, from the base and the
    candidate in the repository (an exact basis is the base; a merge base is the
    one merge base of the two), and the package's review-stage handoff, rendered
    again from the package file the manifest names, at the revision the bundle
    names, with the host roots it recorded. A changed or dropped required
    reference, a substituted basis, or a package, context or approval changed
    since the preparation gives another result, and withholds the launch.
    """
    key = prepared.key
    found: list[str] = []
    try:
        again = gitref.resolve(
            Path(prepared.repository), key.base_commit, key.candidate_commit,
            cast(review.Basis, prepared.basis),
        )  # fmt: skip
    except OmnitientError as exc:
        found.append(
            "the comparison cannot be resolved again from the repository: "
            + "; ".join(d.message for d in exc.diagnostics)
        )
    else:
        if (again.basis_commit, again.basis_tree, again.candidate_tree) != (
            prepared.basis_commit,
            prepared.basis_tree,
            key.candidate_tree,
        ):
            found.append(
                f"restored or edited preparation: the bundle names the basis "
                f"{prepared.basis_commit} (tree {prepared.basis_tree}), and its base "
                f"and candidate give the {prepared.basis} basis {again.basis_commit} "
                f"(tree {again.basis_tree}) in the repository now; prepare again"
            )
    return found + _package_problems(key, handoff, host_roots, manifest)


def _package_problems(
    key: dispatch.RunKey,
    handoff: str | None,
    host_roots: Mapping[str, object],
    manifest: Mapping[str, object],
) -> list[str]:
    """Why the package and its required inputs are not what was prepared, now.

    The package file the manifest names is read again, its revision compared
    with the one the bundle (and the descriptor) names, its context resolved
    again from the host roots it recorded, its review-stage readiness evaluated
    as 'review prepare' evaluates it, and its review-stage handoff rendered and
    compared with the confirmed one. Each read is of the sources as they are
    now: a withdrawn approval, a changed or vanished required input, another
    revision, or a file that cannot be read gives a reason, and nothing here
    trusts an earlier result.
    """
    found: list[str] = []
    package_file = manifest.get("package_file")
    if not isinstance(package_file, str) or not package_file.startswith("/"):
        found.append("the bundle does not name the package file it was prepared from")
        return found
    try:
        loaded = load_package(Path(package_file))
        mapping = build_host_mapping(
            [f"{name}={path}" for name, path in sorted(host_roots.items())]
        )
    except (OmnitientError, OSError, ValueError) as exc:
        why = (
            "; ".join(d.message for d in exc.diagnostics)
            if isinstance(exc, OmnitientError)
            else str(exc)
        )
        found.append(
            "the package file and the roots the bundle was prepared from cannot be "
            f"read again ({escape_text(why)[:300]}), so its handoff cannot be "
            "established"
        )
        return found
    pkg = loaded.package
    revision = content_digest(pkg)
    if revision != key.package_revision:
        found.append(
            f"the package file now has the revision {revision}, not the revision "
            f"{key.package_revision} the bundle was prepared from; prepare again"
        )
        return found
    resolved = resolve_context(pkg, mapping)
    # The gate 'review prepare' applies (readiness.evaluate for the review stage,
    # as _assess gives it), on the package and context as they are now: a bundle
    # whose handoff matches a package that is blocked (no current review
    # approval, a required embedded context that is unavailable) is no
    # preparation of a ready package, whatever its manifest says.
    report = readiness.evaluate(pkg, resolved, review.REVIEW_STAGE)
    if not report.ready:
        blockers = [
            dispatch.bounded_diagnostic(d.format(), 300) for d in report.blockers[:10]
        ]
        more = len(report.blockers) - len(blockers)
        found.append(
            "the package is not ready for review now, as 'review prepare' "
            "checks it, so no launch is offered from this preparation: "
            + "; ".join(blockers)
            + (f"; and {more} more blocker(s)" if more > 0 else "")
        )
    rendered = render.render_format(
        render.build_handoff(
            review.independent_view(pkg), resolved, review.REVIEW_STAGE
        ),
        "md",
    ).decode("utf-8")
    if handoff != rendered.rstrip("\n") + "\n":
        found.append(
            "restored or edited preparation: the bundle's package handoff is not the "
            "review-stage handoff the package renders now (from the package file it "
            "names, at its revision, with the roots it recorded), so a required "
            "reference, an embedded context or another approved part may have been "
            "dropped or changed; prepare again"
        )
    return found


def _bundle_for_packet(
    bundle: Path,
) -> tuple[dispatch.Prepared, str, Mapping[str, object], Mapping[str, object]]:
    """A verified bundle's identity, its request text, its host roots and manifest."""
    prepared, _, request_text, manifest = _verified_bundle_read(bundle)
    roots = manifest.get("host_roots")
    return prepared, request_text, roots if isinstance(roots, dict) else {}, manifest


def _outside(path: Path, repository: Path, what: str) -> Path:
    resolved = path.resolve()
    root = repository.resolve()
    if resolved == root or root in resolved.parents:
        raise refusal(
            "coordinate.inside_repository",
            f"the {what} lies inside the repository under review; it must be "
            "outside the checkout",
        )
    return resolved


def _write_launch(out: Path, files: Mapping[str, bytes]) -> None:
    """A new private directory holding exactly these files, each flushed."""
    try:
        out.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise refusal(
            "coordinate.launch_exists",
            f"{out} already exists; a frozen launch is written to a new directory",
        ) from exc
    except OSError as exc:
        raise refusal(
            "coordinate.launch_unwritable", f"cannot create {out}: {exc}"
        ) from exc
    for name, data in files.items():
        fd = os.open(
            out / name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())


def _read_launch_file(launch: Path, name: str, limit: int) -> bytes:
    try:
        data = read_regular(launch / name, limit)
    except (OSError, NotRegularFileError) as exc:
        raise refusal(
            "coordinate.launch_unreadable",
            f"{name} of the frozen launch {launch} cannot be read: {exc}",
        ) from exc
    if len(data) > limit:
        raise refusal("coordinate.launch_unreadable", f"{name} is too large")
    return data


@dataclass(frozen=True)
class _Frozen:
    """A frozen launch, read back and checked again against everything it names."""

    launch: Path
    descriptor: dispatch.Descriptor
    coordinator: coordinate.CoordinatorFile
    packet: bytes
    prepared: dispatch.Prepared  # keyed by the packet, as the record is
    again: coordinate.Packet | None
    client: Path
    inputs: coordinate.ClientInputs | None
    problems: list[str]
    # The coordinator's inspection of the packet, as read now, or why it cannot be.
    vetting: coordinate.VettingFile | None = None
    vetting_unreadable: str | None = None
    # What the package was confirmed as: the bundle's review-stage handoff, and
    # the host roots and manifest it was prepared with, from which the launch
    # observes the package and its required inputs again before the reservation.
    handoff: str | None = None
    host_roots: Mapping[str, object] | None = None
    manifest: Mapping[str, object] | None = None

    @property
    def vetting_sha256(self) -> str:
        """The digest the token binds: the vetting record, or that there is none."""
        if self.vetting is not None:
            return self.vetting.sha256
        return "unreadable" if self.vetting_unreadable is not None else "absent"


def _frozen_files(
    launch: Path,
) -> tuple[dispatch.Descriptor, coordinate.CoordinatorFile, bytes, list[str]]:
    """The descriptor, the coordinator file and the packet, and how they disagree."""
    descriptor = dispatch.parse_descriptor(
        _read_launch_file(launch, coordinate.DESCRIPTOR_FILE, 65_536)
    )
    coordinator = coordinate.parse_coordinator(
        _read_launch_file(launch, coordinate.COORDINATOR_FILE, 65_536)
    )
    packet = _read_launch_file(
        launch, coordinate.PACKET_FILE, coordinate.DELIVERY_BUDGET_BYTES + 1
    )
    problems: list[str] = []
    if coordinator.descriptor_sha256 != descriptor.sha256:
        problems.append(
            "the descriptor is not the one this launch was frozen with (its digest "
            "changed): freeze a new launch"
        )
    if (
        len(packet) != descriptor.packet_bytes
        or sha256_hex(packet) != descriptor.packet_sha256
    ):
        problems.append(
            "the frozen packet changed after it was frozen (its bytes are not the "
            "ones the descriptor names): freeze a new launch"
        )
    return descriptor, coordinator, packet, problems


def _read_vetting(launch: Path) -> tuple[coordinate.VettingFile | None, str | None]:
    """The coordinator's vetting file beside the launch, or why it cannot be read."""
    path = launch / coordinate.VETTING_FILE
    if not os.path.lexists(path):
        return None, None
    try:
        raw = _read_launch_file(
            launch, coordinate.VETTING_FILE, coordinate.MAX_VETTING_BYTES
        )
        return coordinate.parse_vetting(raw), None
    except OmnitientError as exc:
        return None, "; ".join(d.message for d in exc.diagnostics)


def _frozen(
    launch_arg: Path, client_arg: Path | None, *, ask_version: bool = True
) -> _Frozen:
    """The frozen launch, and every reason it may not be launched now.

    The descriptor, the packet and the coordinator file must agree, and the
    descriptor must name the qualified route; the bundle must still verify and
    name the same comparison; the packet derived again from the repository must
    be the frozen bytes; the checkout must be the directory the descriptor names;
    and the client, established again from the command line or ``PATH`` (never
    from the frozen launch), must be the same file at the qualified version, with
    the same derived environment and no unbounded input source. A client that is
    not the frozen one is not run at all, not even to ask its version. The
    coordinator's inspection must be recorded beside the launch, of the frozen
    bytes, complete and eligible, and the screens must pass.
    """
    launch = launch_arg.resolve()
    descriptor, coordinator, packet, problems = _frozen_files(launch)
    problems += coordinate.route_problems(descriptor)
    prepared, request_text, host_roots, manifest = _bundle_for_packet(
        Path(coordinator.source_bundle)
    )
    key = coordinate.key_of(descriptor)
    if (
        prepared.key.package_revision,
        prepared.key.base_commit,
        prepared.key.candidate_commit,
        prepared.key.candidate_tree,
        prepared.basis,
        prepared.basis_commit,
        prepared.basis_tree,
        prepared.package_id,
        prepared.repository,
    ) != (
        key.package_revision,
        key.base_commit,
        key.candidate_commit,
        key.candidate_tree,
        descriptor.basis_mode,
        descriptor.basis_commit,
        descriptor.basis_tree,
        descriptor.package_id,
        coordinator.repository,
    ):
        problems.append(
            "the bundle the packet was frozen from no longer names the comparison "
            "the descriptor names: freeze a new launch"
        )
    repository = Path(prepared.repository)
    if _checkout_identity(repository) != descriptor.checkout_identity:
        problems.append(
            f"the checkout {repository} is not the directory the descriptor names "
            f"({descriptor.checkout_identity}): it was moved or replaced; freeze a "
            "new launch"
        )
    again: coordinate.Packet | None = None
    try:
        again = _packet_for(prepared, request_text, host_roots, manifest)
    except OmnitientError as exc:
        problems.append(
            "the packet cannot be derived again from the repository: "
            + "; ".join(d.message for d in exc.diagnostics)
        )
    else:
        problems += list(again.problems)
        if again.data != packet:
            problems.append(
                "the packet derived again from the bundle and the repository is not "
                "the frozen packet: freeze a new launch"
            )
    client = headless.resolve_client(client_arg, repository)
    inputs: coordinate.ClientInputs | None = None
    if str(client) != coordinator.client:
        problems.append(
            f"the client program is now {client}, not the {coordinator.client} this "
            "launch was frozen with; it was not run: freeze a new launch"
        )
    elif headless.file_identity(client) != coordinator.client_identity:
        problems.append(
            f"the client program {client} is another file than the one this launch "
            "was frozen with (it was replaced or changed); it was not run: freeze a "
            "new launch"
        )
    else:
        # Passive inputs first: a client whose inputs are unbounded is not run.
        # With ask_version false (the preview and the launch) it is not run here
        # at all; the launch asks it only once the confirmation, which binds the
        # programs that start it, is accepted (_launch_locked).
        inputs = headless.client_inputs(client, repository, ask_version=ask_version)
        if not ask_version:
            inputs = replace(inputs, version_problem=coordinate.VERSION_NOT_ASKED)
        problems += (
            coordinate.client_problems(inputs, descriptor)
            if ask_version
            else coordinate.input_problems(inputs)
        )
        problems += coordinate.frozen_client_problems(coordinator, inputs)
    vetting, unreadable = _read_vetting(launch)
    problems += coordinate.vetting_problems(
        vetting, unreadable, descriptor=descriptor, packet=packet, again=again
    )
    keyed = dispatch.Prepared(
        key,
        descriptor.package_id,
        descriptor.basis_mode,
        descriptor.basis_commit,
        descriptor.basis_tree,
        prepared.repository,
        prepared.known_ids,
    )
    return _Frozen(
        launch, descriptor, coordinator, packet, keyed, again, client, inputs,
        problems, vetting, unreadable,
        coordinate.handoff_of(request_text, prepared.key.candidate_commit),
        host_roots, manifest,
    )  # fmt: skip


def cmd_coordinate_freeze(args: argparse.Namespace) -> int:
    _check_coordinated_protocol(args)
    prepared, request_text, host_roots, manifest = _bundle_for_packet(args.bundle)
    repository = Path(prepared.repository)
    packet = _packet_for(prepared, request_text, host_roots, manifest)
    client = headless.resolve_client(args.client, repository)
    inputs = headless.client_inputs(client, repository)
    problems = list(packet.problems) + coordinate.client_problems(inputs, None)
    base = coordinate.declared_base(request_text, prepared.key.base_commit)
    if base is None:
        problems.append(
            "the request's generated header does not state the base as it was given"
        )
    key = prepared.key
    _shown(
        [
            "omnitient review coordinate: freeze",
            f"package: {prepared.package_id}",
            f"package revision (content digest, not a Git identity): {key.package_revision}",
            f"base commit: {key.base_commit}",
            f"candidate commit: {key.candidate_commit}",
            f"candidate tree: {key.candidate_tree}",
            (
                f"comparison basis: {prepared.basis}: commit {prepared.basis_commit}, "
                f"tree {prepared.basis_tree}"
            ),
            *coordinate.coverage_lines(packet),
            *coordinate.client_input_lines(inputs, None),
        ]
    )
    if problems:
        _shown(f"launch withheld: {reason}" for reason in problems)
        _out("nothing was frozen, nothing was written and nothing was launched")
        return EXIT_NOT_READY
    out = _outside(args.out, repository, "launch directory")
    descriptor = coordinate.make_descriptor(
        launch_id=str(uuid.uuid4()),
        package_id=prepared.package_id,
        key=key,
        basis=prepared.basis,
        basis_commit=prepared.basis_commit,
        basis_tree=prepared.basis_tree,
        checkout_identity=_checkout_identity(repository),
        base_declared=base or "",
        packet=packet,
    )
    record = coordinate.CoordinatorFile(
        descriptor.sha256,
        str(args.bundle.resolve()),
        prepared.repository,
        str(client),
        inputs.identity,
        inputs.environment_sha256,
    )
    _write_launch(
        out,
        {
            coordinate.PACKET_FILE: packet.data,
            coordinate.DESCRIPTOR_FILE: descriptor.text().encode("ascii"),
            coordinate.COORDINATOR_FILE: record.text().encode("utf-8"),
            coordinate.PROBE_FILE: start.probe_document(),
        },
    )
    _shown(
        [
            f"frozen in: {out}",
            f"packet sha-256: {packet.sha256} ({len(packet.data)} bytes)",
            f"launch descriptor sha-256: {descriptor.sha256}",
            f"launch id (the single-use session id): {descriptor.launch_id}",
            "nothing was launched and no ledger was written",
            (
                "next: 'omnitient review coordinate inspect' with this launch "
                "directory, the coordinator's complete reading of the packet and "
                "'omnitient review coordinate vet'; then 'omnitient review "
                "coordinate preview' (with the same --client) and the owner's "
                "confirmation"
            ),
        ]
    )
    return EXIT_OK


def cmd_coordinate_inspect(args: argparse.Namespace) -> int:
    """How the coordinator reads the frozen packet in full; writes nothing."""
    _check_coordinated_protocol(args)
    launch = args.launch.resolve()
    _, _, packet, problems = _frozen_files(launch)
    try:
        probe = _read_launch_file(launch, coordinate.PROBE_FILE, 65_536)
    except OmnitientError as exc:
        problems.append("; ".join(d.message for d in exc.diagnostics))
    else:
        if probe != start.probe_document():
            problems.append("the reader probe file is not the one freeze wrote")
    try:
        packet.decode("utf-8")
    except UnicodeDecodeError:
        problems.append("the frozen packet is not UTF-8 text")
    if problems:
        _err("omnitient review coordinate: no inspection plan for this launch")
        _shown(f"    {reason}" for reason in problems)
        return EXIT_NOT_READY
    lines, establishable = coordinate.inspection_lines(packet, str(launch))
    _shown(lines)
    return EXIT_OK if establishable else EXIT_NOT_READY


def cmd_coordinate_vet(args: argparse.Namespace) -> int:
    """Record the coordinator's determination about the frozen packet, once."""
    _check_coordinated_protocol(args)
    launch = args.launch.resolve()
    descriptor, _, packet, problems = _frozen_files(launch)
    if problems:
        raise refusal(
            "coordinate.launch_invalid",
            "; ".join(problems) + "; nothing was written",
        )
    vetting = coordinate.make_vetting(
        descriptor=descriptor,
        packet=packet,
        packet_sha256=args.packet_sha256,
        inspection=args.inspection,
        determination=args.determination,
        note=args.note,
    )
    try:
        fd = os.open(
            launch / coordinate.VETTING_FILE,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
    except FileExistsError as exc:
        raise refusal(
            "coordinate.vetting_exists",
            "the coordinator's determination for this frozen launch is already "
            "recorded, and it is recorded once: a changed determination needs a new "
            "freeze; nothing was written",
        ) from exc
    except OSError as exc:
        raise refusal(
            "coordinate.launch_unwritable", f"cannot record the determination: {exc}"
        ) from exc
    with os.fdopen(fd, "wb") as handle:
        handle.write(vetting.text().encode("ascii"))
        handle.flush()
        os.fsync(handle.fileno())
    _shown(
        [
            "omnitient review coordinate: the coordinator's determination is recorded",
            *coordinate.vetting_lines(vetting, None, packet),
            (
                "nothing was launched and no ledger was written; the preview checks "
                "it again and binds it to its token"
            ),
        ]
    )
    return EXIT_OK


@dataclass(frozen=True)
class _CoordinatedLedger:
    path: Path
    identity: str
    runs: list[dispatch.Record]
    everything: list[dispatch.Record]
    unreadable: list[str]


def _coordinated_ledger(frozen: _Frozen, ledger_arg: Path) -> _CoordinatedLedger:
    path = _dispatch_ledger(ledger_arg, frozen.prepared)
    identity = ledger.identity(path)
    everything, unreadable = ledger.read_all(path)
    runs = sorted(
        (r for r in everything if r.key_id == frozen.prepared.key.key_id),
        key=lambda r: r.run,
    )
    return _CoordinatedLedger(path, identity, runs, everything, unreadable)


def _coordinated_blockers(
    frozen: _Frozen,
    runs: Sequence[dispatch.Record],
    everything: Sequence[dispatch.Record],
    unreadable: Sequence[str],
) -> list[str]:
    """Why no launch may follow, from the whole ledger."""
    found = _ledger_blockers(dispatch.siblings(everything, frozen.prepared), unreadable)
    if _active_here(runs):
        found.append(_active_here_text(_active_here(runs)))
    used = coordinate.handle_users(everything, frozen.descriptor.launch_id)
    if used:
        found.append(
            f"the launch id {frozen.descriptor.launch_id} is single-use and is "
            "already recorded ("
            + "; ".join(f"run {r.run:02d} under dispatch key {r.key_id}" for r in used)
            + "): this frozen launch, or a copy of it, was launched before. Freeze "
            "a new one"
        )
    return found


def _coordinated_token(
    frozen: _Frozen,
    inputs: coordinate.ClientInputs,
    path: Path,
    runs: Sequence[dispatch.Record],
    everything: Sequence[dispatch.Record],
    identity: str,
) -> str:
    return coordinate.token(
        frozen.descriptor,
        inputs,
        runs,
        dispatch.history_elsewhere(everything, frozen.prepared),
        str(path),
        identity,
        len(runs) + 1,
        frozen.vetting_sha256,
    )


def cmd_coordinate_preview(args: argparse.Namespace) -> int:
    _check_coordinated_protocol(args)
    # The pre-approved preview runs no program: the client is inspected
    # passively, and its version is asked by the launch alone, once the owner's
    # confirmation is accepted (docs/review-coordinate-contract.md section 4).
    frozen = _frozen(args.launch, args.client, ask_version=False)
    held = _coordinated_ledger(frozen, args.ledger)
    _shown(
        coordinate.preview_lines(
            frozen.descriptor, str(frozen.client), str(frozen.launch), str(held.path)
        )
    )
    if frozen.again is not None:
        _shown(coordinate.coverage_lines(frozen.again))
    _shown(
        coordinate.vetting_lines(
            frozen.vetting, frozen.vetting_unreadable, frozen.packet
        )
    )
    if frozen.inputs is not None:
        _shown(coordinate.client_input_lines(frozen.inputs, frozen.descriptor))
    _shown(
        [
            (
                f"dispatch protocol: {coordinate.PROTOCOL} (the coordinated review "
                "protocol; checked again by 'launch', and a confirmation of another "
                "version is not accepted)"
            ),
            f"ledger identity: {held.identity}",
        ]
    )
    empty = not held.everything and not held.unreadable
    if empty:
        _shown([dispatch.LEDGER_CONTINUITY])
    problems = list(frozen.problems)
    if args.ledger_identity != held.identity:
        problems.append(
            "the ledger directory is not the one recovery read (recovery: "
            f"{args.ledger_identity}; now: {held.identity}): run 'omnitient review "
            "dispatch recover' again before a launch is offered"
        )
    if empty and not args.ledger_reconciled:
        problems.append(dispatch.LEDGER_RECONCILE)
    problems += _coordinated_blockers(frozen, [], held.everything, held.unreadable)
    try:
        now = _observe_checkout(frozen.prepared)
    except OmnitientError as exc:
        problems.append(
            "the checkout cannot be observed, so no baseline could be recorded "
            "before a launch: " + "; ".join(d.message for d in exc.diagnostics)
        )
    else:
        _shown(
            [
                (
                    "the checkout as observed now (this is not the baseline; the "
                    "baseline is recorded with the reservation, before the process "
                    "is started):"
                ),
                (
                    f"    {now.path}, {dispatch.snapshot_name(now.branch)}, HEAD "
                    f"{now.head or 'no commit'}"
                ),
            ]
        )
    _out(f"recorded runs for this key: {len(held.runs)}")
    for record in held.runs:
        _shown(f"  {line}" for line in dispatch.run_lines(record))
    if problems or frozen.inputs is None:
        _shown(f"no usable launch token: {reason}" for reason in problems)
        _out(WITHHELD)
        return EXIT_NOT_READY
    active = _active_here(held.runs)
    if active:
        _shown(
            [
                f"no launch token is offered: {_active_here_text(active)}",
                *_active_selection_lines(active),
            ]
        )
        _out(WITHHELD)
        _out("nothing was launched and nothing was written")
        return EXIT_OK
    ended = dispatch.ended_elsewhere(held.everything, frozen.prepared)
    if ended:
        _shown(_rerun_lines(ended))
    _out(OFFERED)
    token = _coordinated_token(
        frozen, frozen.inputs, held.path, held.runs, held.everything, held.identity
    )
    if held.runs or ended:
        _out(
            "new-run launch token (only for 'launch --new-run', the owner's "
            f"explicit choice): {token}"
        )
    else:
        _out(f"launch token: {token}")
    _out("nothing was launched and nothing was written")
    return EXIT_OK


def _show_coordinated(record: dispatch.Record) -> None:
    _shown(dispatch.run_lines(record))
    if record.result is not None and record.result.report:
        _out("  raw output, quoted as data and escaped (it grants nothing):")
        _shown(f"    | {line}" for line in record.result.report.splitlines())


# The failures of a ledger write that the launch reports instead of raising,
# because a client process may exist whose evidence must not be lost.
_WRITE_FAILURES = (OmnitientError, OSError)


def _failure_text(exc: BaseException) -> str:
    if isinstance(exc, OmnitientError):
        return "; ".join(d.message for d in exc.diagnostics)
    return f"{type(exc).__name__}: {exc}"


def cmd_coordinate_launch(args: argparse.Namespace) -> int:
    _check_coordinated_protocol(args)
    frozen = _frozen(args.launch, args.client, ask_version=False)
    if frozen.problems or frozen.inputs is None:
        _err("omnitient review coordinate: no launch; nothing was written or started")
        _shown(f"    {reason}" for reason in frozen.problems)
        return EXIT_NOT_READY
    inputs = frozen.inputs
    lock_fd, lock_identity = headless.acquire_lock(frozen.launch)
    try:
        return _launch_locked(args, frozen, inputs, lock_fd, lock_identity)
    finally:
        os.close(lock_fd)


def _launch_locked(
    args: argparse.Namespace,
    frozen: _Frozen,
    inputs: coordinate.ClientInputs,
    lock_fd: int,
    lock_identity: str,
) -> int:
    """The launch, with the launch lock held from before the reservation."""
    descriptor = frozen.descriptor
    key = frozen.prepared.key
    path = _dispatch_ledger(args.ledger, frozen.prepared)
    first_use = ledger.identity(path) == ledger.ABSENT
    unconfirmed: str | None = None
    try:
        with ledger.locked(path, create=True) as held:
            here = held.identity()
            runs = held.runs(key.key_id)
            everything, unreadable = held.everything()
            blockers = _coordinated_blockers(frozen, runs, everything, unreadable)
            if blockers:
                _err(
                    "omnitient review coordinate: no launch; nothing was written or "
                    "started"
                )
                _shown(f"    {reason}" for reason in blockers)
                return EXIT_NOT_READY
            ended = dispatch.ended_elsewhere(everything, frozen.prepared)
            rerun = bool(runs) or bool(ended)
            if rerun and not args.new_run:
                if ended:
                    _shown(_rerun_lines(ended))
                _err(
                    "omnitient review coordinate: this review already ran, so a "
                    "launch is a further run; pass --new-run only on the owner's "
                    "explicit choice; nothing was written or started"
                )
                return EXIT_NOT_READY
            if args.new_run and not rerun:
                _err(
                    "omnitient review coordinate: error: --new-run asks for a run "
                    "after an earlier one, and none is recorded"
                )
                return EXIT_USAGE
            accepted = {
                _coordinated_token(frozen, inputs, path, runs, everything, here)
            }
            if first_use and not everything and not unreadable:
                accepted.add(
                    _coordinated_token(
                        frozen, inputs, path, runs, everything, ledger.ABSENT
                    )
                )
            if args.expect_token not in accepted:
                raise refusal(
                    "dispatch.changed",
                    "what the owner confirmed (the descriptor, the packet, the "
                    "coordinator's inspection of it, the client and its file, its "
                    "environment and working directory, the ledger directory, or "
                    "the runs recorded for this review) is not what would be "
                    "launched; nothing was written or started. Show a new preview",
                )
            # Only now, with the confirmed client, its environment and the
            # programs that start it accepted, is the client run to ask its
            # version (headless.asked_version compares them again first).
            inputs = headless.asked_version(inputs, Path(frozen.prepared.repository))
            late = coordinate.version_problems(inputs, descriptor)
            if late:
                raise refusal(
                    "dispatch.changed",
                    "the client the owner confirmed is not eligible now ("
                    + "; ".join(late)
                    + "); nothing was written or started. Show a new preview",
                )
            vetting = _vetting_again(frozen)
            baseline = _observe_checkout(frozen.prepared)
            # The last observation before the reservation, after the version
            # probe and every other slow step: the package and its required
            # inputs, read again from their sources (docs/review-coordinate-
            # contract.md section 6.1). The ledger's lock orders this against
            # other ledger writers only; a file can still change after it.
            changed = _package_problems(
                key, frozen.handoff, frozen.host_roots or {}, frozen.manifest or {}
            )
            if changed:
                _err(
                    "omnitient review coordinate: no launch: the package or its "
                    "required inputs are not what the owner confirmed, as observed "
                    "immediately before the reservation; nothing was reserved or "
                    "started. Updated inputs need a new preparation: prepare again "
                    "and confirm the new preparation"
                )
                _shown(f"    {reason}" for reason in changed)
                return EXIT_NOT_READY
            record = coordinate.reserve(
                descriptor=descriptor,
                source_bundle=frozen.coordinator.source_bundle,
                launch_dir=str(frozen.launch),
                run=len(runs) + 1,
                at=ops.timestamp(_now()),
                established=here,
                baseline=baseline,
                launch_lock=lock_identity,
                vetting=vetting.record(),
            )
            try:
                held.create(record)
            except OSError as exc:
                if not _holds(held, record):
                    raise
                # The reservation became visible and its write then failed (a
                # directory that was not synced, say): it exists, and no process
                # does, which is proven, so it does not stay pending.
                unconfirmed = _failure_text(exc)
    except OSError as exc:
        # The reservation could not be written; no process exists.
        raise refusal(
            "coordinate.ledger_unwritable",
            f"the reservation could not be written to the ledger ({exc}); nothing "
            "was started",
        ) from exc
    if unconfirmed is not None:
        _err(
            "omnitient review coordinate: the reservation is in the ledger, and its "
            f"write then reported a failure ({escape_text(unconfirmed)}); the launch "
            "does not go on with a ledger that may not keep what it records, so no "
            "client process is started"
        )
        code = _record_not_started(
            path,
            here,
            key.key_id,
            record,
            "the reservation's write reported a failure after the reservation "
            f"became visible ({unconfirmed}), so the launch did not go on",
        )
        return EXIT_REFUSED if code == EXIT_NOT_READY else code
    _out("omnitient review coordinate: launch reserved before the process is started")
    _out(f"dispatch key: {record.key_id}")
    _out(f"run: {record.run}")
    _shown(
        [
            f"launch id (session id): {descriptor.launch_id}",
            f"ledger identity: {here}",
            (
                f"launch lock: {lock_identity}, held by this adapter and inherited "
                "by the client process"
            ),
        ]
    )
    notes: list[str] = []

    def on_started(pid: int) -> None:
        try:
            with ledger.locked(path) as start_held:
                # Only this reservation receives the start: a run restored at
                # its number (another launch, or another attempt of this one)
                # is refused here and keeps what it records.
                current = _reserved_again(start_held, here, key.key_id, record)
                if current.state == "launching":
                    start_held.replace(
                        current,
                        coordinate.started(current, pid, ops.timestamp(_now())),
                    )
        except _WRITE_FAILURES as exc:
            notes.append(
                "the ledger reported a failure when the start of the process was "
                f"recorded ({_failure_text(exc)}); the record shown below is what "
                "the ledger holds"
            )

    try:
        evidence = headless.run_client(
            executable=frozen.client,
            descriptor=descriptor,
            packet=frozen.packet,
            inputs=inputs,
            repository=Path(frozen.prepared.repository),
            lock_fd=lock_fd,
            on_started=on_started,
        )
    except headless.NotStarted as exc:
        return _record_not_started(path, here, key.key_id, record, exc.reason)
    _shown(notes)
    decision = coordinate.decide(descriptor, evidence)
    try:
        after = _record_completion(path, here, key.key_id, record, decision)
    except _WRITE_FAILURES as exc:
        visible = _recorded_anyway(path, here, key.key_id, record, decision)
        if visible is None:
            return _evidence_not_recorded(
                frozen.launch, record, descriptor, evidence, decision, exc
            )
        return _recorded_unconfirmed(
            frozen.launch, visible, record, descriptor, evidence, exc
        )
    _out(f"omnitient review coordinate: run {after.run:02d} is now {after.state}")
    _show_coordinated(after)
    matched = after.result is not None and after.result.outcome == "matched"
    return EXIT_OK if after.state == "returned" and matched else EXIT_NOT_READY


def _holds(held: ledger.Ledger, record: dispatch.Record) -> bool:
    """Whether the locked ledger holds exactly this record (read back)."""
    try:
        found = held.run(record.key_id, record.run)
    except _WRITE_FAILURES:
        return False
    return dispatch.dumps_record(found) == dispatch.dumps_record(record)


def _recorded_anyway(
    path: Path,
    here: str,
    key_id: str,
    record: dispatch.Record,
    decision: coordinate.Decision,
) -> dispatch.Record | None:
    """The run as the ledger holds it, if it holds this decision despite a failure.

    A final write can fail after its rename made the record visible (a directory
    that was not synced, say): every reconnect then reads the outcome, so the
    launch reports it as the ledger holds it, never as pending.
    """
    try:
        with ledger.locked(path) as held:
            found = _reserved_again(held, here, key_id, record)
    except _WRITE_FAILURES:
        return None
    section = found.coordinated
    if section is None or section.completion != decision.completion:
        return None
    return found


def _recorded_unconfirmed(
    launch: Path,
    visible: dispatch.Record,
    record: dispatch.Record,
    descriptor: dispatch.Descriptor,
    evidence: coordinate.ProcessEvidence,
    exc: BaseException,
) -> int:
    """The outcome is in the ledger, and its write reported a failure afterwards."""
    _err(
        "omnitient review coordinate: the outcome is in the ledger, and its write "
        "then reported a failure, so its durability is not confirmed; it is shown "
        "as the ledger holds it, as every reconnect reads it"
    )
    _shown([f"    {_failure_text(exc)}"])
    try:
        kept = headless.preserve_evidence(
            launch,
            record=record,
            descriptor=descriptor,
            evidence=evidence,
        )
    except OSError as error:
        _shown(
            [f"    the evidence could not be kept beside the launch as well ({error})"]
        )
    else:
        _shown(
            [
                (
                    f"    the completion evidence is also kept in {kept}: should the "
                    "record not survive, 'omnitient review coordinate reconcile "
                    "--evidence' with that file records it again; delivered to the "
                    "record as it is, it changes nothing"
                )
            ]
        )
    _out(f"omnitient review coordinate: run {visible.run:02d} is now {visible.state}")
    _show_coordinated(visible)
    return EXIT_REFUSED


def _vetting_again(frozen: _Frozen) -> coordinate.VettingFile:
    """The coordinator's inspection, read again immediately before the reservation.

    It must still be the record the preview showed and the token binds, and still
    a complete, eligible determination of the frozen bytes; otherwise nothing is
    written or started.
    """
    vetting, unreadable = _read_vetting(frozen.launch)
    problems = coordinate.vetting_problems(
        vetting,
        unreadable,
        descriptor=frozen.descriptor,
        packet=frozen.packet,
        again=frozen.again,
    )
    if (
        problems
        or vetting is None
        or frozen.vetting is None
        or vetting.sha256 != frozen.vetting.sha256
    ):
        raise refusal(
            "dispatch.changed",
            "the coordinator's inspection of the frozen packet changed after it was "
            "checked, or is no longer a complete, eligible determination of the "
            "frozen bytes"
            + (": " + "; ".join(problems) if problems else "")
            + "; nothing was written or started. Show a new preview",
        )
    return vetting


def _reserved_again(
    held: ledger.Ledger, here: str, key_id: str, record: dispatch.Record
) -> dispatch.Record:
    """The reserved run, read again under the lock, if it is still this launch."""
    before = held.run(key_id, record.run)
    if held.identity() != here:
        raise refusal(
            "dispatch.changed",
            f"the ledger directory is now {held.identity()}, not the directory "
            f"{here} the launch was reserved in",
        )
    if (
        before.coordinated is None
        or record.coordinated is None
        or before.coordinated.descriptor != record.coordinated.descriptor
        or before.handle != record.handle
        or coordinate.reservation_sha256(before)
        != coordinate.reservation_sha256(record)
    ):
        raise refusal(
            "dispatch.changed",
            f"run {record.run:02d} is no longer the reserved launch (another "
            "launch's run, or another reservation of this one, is at its place)",
        )
    return before


def _record_completion(
    path: Path,
    here: str,
    key_id: str,
    record: dispatch.Record,
    decision: coordinate.Decision,
) -> dispatch.Record:
    with ledger.locked(path) as held:
        before = _reserved_again(held, here, key_id, record)
        observation = (
            None if decision.kind == "unattributed" else _observation_after(before)
        )
        after = coordinate.finalize(
            before, decision, at=ops.timestamp(_now()), observation=observation
        )
        if after != before:
            held.replace(before, after)
        # What every later 'show' prints: the run as this ledger holds it, read
        # back under the same lock, so a ledger moved or restored afterwards
        # does not change what the launch reports.
        return held.run(key_id, record.run)


def _record_not_started(
    path: Path, here: str, key_id: str, record: dispatch.Record, reason: str
) -> int:
    """A proven pre-spawn failure: the reservation is recorded as failed.

    A write can fail after its rename made the failed record visible (a
    directory that was not synced, say). The record is then read back under the
    same lock (:func:`_holds`): when the ledger holds it, the launch shows it as
    the ledger holds it, as every reconnect reads it, says that its durability
    is not confirmed, and keeps the proof beside the launch as well. Only when
    the read-back does not show it (it never became visible, or cannot be read)
    does the reservation stay pending, with the proof kept for reconciliation.
    """
    _err(
        "omnitient review coordinate: no client process was started: "
        + escape_text(reason)
    )
    unconfirmed: str | None = None
    try:
        with ledger.locked(path) as held:
            before = _reserved_again(held, here, key_id, record)
            after = coordinate.not_started(
                before,
                reason,
                at=ops.timestamp(_now()),
                observation=_observation_after(before),
            )
            try:
                held.replace(before, after)
            except OSError as exc:
                if not _holds(held, after):
                    raise
                unconfirmed = _failure_text(exc)
    except _WRITE_FAILURES as exc:
        _err(
            "omnitient review coordinate: the reservation could not be recorded as "
            "failed and stays pending; no process exists"
        )
        _shown([f"    {_failure_text(exc)}"])
        _keep_not_started_proof(record, reason, visible=False)
        return EXIT_REFUSED
    if unconfirmed is not None:
        _err(
            "omnitient review coordinate: the reservation is recorded as failed in "
            "the ledger, and the write then reported a failure "
            f"({escape_text(unconfirmed)}), so its durability is not confirmed; it "
            "is shown as the ledger holds it, as every reconnect reads it"
        )
        _keep_not_started_proof(record, reason, visible=True)
        _out(f"omnitient review coordinate: run {after.run:02d} is now {after.state}")
        _show_coordinated(after)
        return EXIT_REFUSED
    _out(f"omnitient review coordinate: run {after.run:02d} is now {after.state}")
    _show_coordinated(after)
    return EXIT_NOT_READY


def _keep_not_started_proof(
    record: dispatch.Record, reason: str, *, visible: bool
) -> None:
    """Keep the proof that no process was started beside the launch, and say so."""
    try:
        kept = headless.preserve_not_started(
            Path(record.bundle or ""),
            record=record,
            descriptor=coordinate.section_of(record).descriptor,
            reason=reason,
        )
    except OSError as error:
        _shown(
            [
                (
                    (
                        f"    the proof could not be kept beside the launch as well "
                        f"({error}); the record shown is what the ledger holds"
                    )
                    if visible
                    else (
                        f"    the proof could not be kept beside the launch either "
                        f"({error}): without it the reservation cannot be told from "
                        "a launch whose start was lost, and it stays pending"
                    )
                )
            ]
        )
        return
    _shown(
        [
            (
                (
                    f"    the proof that no process was started is also kept in {kept}: "
                    "should the record not survive, 'omnitient review coordinate "
                    "reconcile --evidence' with that file records it again; delivered "
                    "to the record as it is, it changes nothing"
                )
                if visible
                else (
                    f"    the proof that no process was started is kept in "
                    f"{kept}; once the ledger can be written, 'omnitient review "
                    "coordinate reconcile --evidence' with that file records the "
                    "reservation as failed, after the launch lock shows that "
                    "this adapter is gone"
                )
            )
        ]
    )


def _evidence_not_recorded(
    launch: Path,
    record: dispatch.Record,
    descriptor: dispatch.Descriptor,
    evidence: coordinate.ProcessEvidence,
    decision: coordinate.Decision,
    exc: BaseException,
) -> int:
    """The final write failed: keep the process-owned evidence for recovery."""
    _err(
        "omnitient review coordinate: the process ended and its evidence was NOT "
        "recorded in the ledger; the run stays pending in the ledger it was "
        "reserved in"
    )
    _shown([f"    {_failure_text(exc)}"])
    try:
        kept = headless.preserve_evidence(
            launch,
            record=record,
            descriptor=descriptor,
            evidence=evidence,
        )
    except OSError as error:
        kept_line = (
            f"    the evidence could not be kept beside the launch either ({error}); "
            "keep this output: it is the only record of the process's end"
        )
    else:
        kept_line = (
            f"    the completion evidence is kept in {kept}; once the ledger can be "
            "written, 'omnitient review coordinate reconcile --evidence' with that "
            "file records it, after the launch lock shows that no process of the "
            "launch runs"
        )
    _shown([*dispatch.completion_lines(decision.completion), kept_line])
    return EXIT_REFUSED


def _preserved_evidence(
    record: dispatch.Record, section: dispatch.Coordinated, given: Path
) -> bytes:
    """The evidence file this run's adapter kept beside its launch, and only that.

    Preserved evidence settles a pending run, so where it comes from matters: it
    must be the file of this run's name in the launch directory the run records,
    whose launch lock is still the file the launch held (not a directory
    restored or copied elsewhere), created there by the adapter as a regular
    file of the current user that no one else can write or read (a link, a copy
    from another place or a file others could have written is no evidence of
    this launch). What this cannot establish is that a process running as the
    same user did not write it: that would need an authority the local account
    does not have (docs/review-coordinate-contract.md section 12).
    """

    def unavailable(why: str) -> OmnitientError:
        return refusal(
            "coordinate.evidence_unavailable",
            f"{escape_text(str(given))[:300]} is not evidence that this run's adapter "
            f"kept: {why}. Only the file it created beside the launch, private to "
            "you, is taken; nothing was changed",
        )

    if not record.bundle:
        raise unavailable("the run records no launch directory")
    launch = Path(record.bundle)
    names = (
        coordinate.evidence_file_name(record.run),
        coordinate.not_started_file_name(record.run),
    )
    try:
        here = given.absolute().parent.resolve(strict=True)
        expected = launch.resolve(strict=True)
        lock = os.lstat(launch / headless.LOCK_FILE)
    except (OSError, RuntimeError) as exc:
        raise unavailable(f"its place cannot be examined ({exc})") from exc
    if here != expected or given.name not in names:
        raise unavailable(
            f"it is not {' or '.join(names)} in the run's launch directory {launch}"
        )
    if f"device {lock.st_dev} inode {lock.st_ino}" != section.launch_lock:
        raise unavailable(
            "the launch directory's lock is not the file the launch held, so the "
            "directory was restored or replaced"
        )
    try:
        fd = os.open(
            launch / given.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
        )
    except OSError as exc:
        raise unavailable(f"it cannot be opened as a file ({exc.strerror})") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise unavailable("it is not a regular file")
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise unavailable(
                "it is not a file of yours that only you can read and write, as the "
                "adapter creates it"
            )
        if info.st_size > coordinate.MAX_EVIDENCE_BYTES:
            raise unavailable("it is larger than preserved evidence can be")
        with os.fdopen(os.dup(fd), "rb") as handle:
            return handle.read(coordinate.MAX_EVIDENCE_BYTES + 1)
    finally:
        os.close(fd)


def cmd_coordinate_reconcile(args: argparse.Namespace) -> int:
    _check_coordinated_protocol(args)
    unconfirmed: str | None = None
    with ledger.locked(_ledger_path(args)) as held:
        before = _run_of(held, args.key, args.run)
        section = coordinate.section_of(before)  # the protocol fence
        decision = None
        never_started: str | None = None
        if args.evidence is not None:
            raw = _preserved_evidence(before, section, args.evidence)
            if coordinate.preserved_schema(raw) == coordinate.NOT_STARTED_SCHEMA:
                never_started = coordinate.parse_not_started(raw, before)
            else:
                decision = coordinate.decide(
                    section.descriptor, coordinate.parse_evidence(raw, before)
                )
        at = ops.timestamp(_now())
        launch = Path(before.bundle) if before.bundle else None
        with headless.probe_lock(launch, section.process) as lock:
            if never_started is not None:
                after = coordinate.recovered_not_started(
                    before,
                    never_started,
                    session_id=args.session_id,
                    at=at,
                    observation=_observation_after(before),
                    lock=lock,
                )
            elif decision is not None:
                after = coordinate.recovered(
                    before,
                    decision,
                    session_id=args.session_id,
                    at=at,
                    observation=(
                        None
                        if decision.kind == "unattributed"
                        else _observation_after(before)
                    ),
                    lock=lock,
                )
            else:
                after = coordinate.reconcile(
                    before,
                    session_id=args.session_id,
                    note=args.note,
                    at=at,
                    observation=_observation_after(before),
                    lock=lock,
                )
            if after != before:
                try:
                    held.replace(before, after)
                except OSError as exc:
                    if not _holds(held, after):
                        raise
                    unconfirmed = _failure_text(exc)
    if unconfirmed is not None:
        _err(
            "omnitient review coordinate: the run is recorded in the ledger, and the "
            f"write then reported a failure ({escape_text(unconfirmed)}), so its "
            "durability is not confirmed; it is shown as the ledger holds it"
        )
    _out(f"omnitient review coordinate: run {after.run:02d} is now {after.state}")
    _show_coordinated(after)
    if unconfirmed is not None:
        return EXIT_REFUSED
    if after.state in dispatch.ACTIVE:
        return EXIT_NOT_READY
    _out(
        "a new run follows only the owner's explicit choice: freeze a new launch, "
        "preview it and launch it with --new-run"
    )
    return EXIT_OK


def cmd_approve(args: argparse.Namespace) -> int:
    loaded = load_package(args.package)
    resolved: list[ResolvedContext] | None = None
    if args.root or args.roots_file:
        resolved = resolve_context(loaded.package, _mapping(args, loaded.package))
    at = _now()
    new = update_package(
        loaded,
        lambda pkg: ops.add_approval(
            pkg,
            stage=args.stage,
            approved_by=args.by,
            note=args.note,
            at=at,
            resolved=resolved,
        ),
    )
    approval = new.approvals[-1]
    _out(
        f"recorded {approval.id}: {approval.stage} approved by {approval.approved_by} "
        f"for revision {approval.content_digest[:12]} (package stage now {new.stage})"
    )
    if resolved is None:
        _err("note: context was not verified (no --root or --roots-file given)")
    _err("note: approval records are workflow provenance, not authentication")
    return EXIT_OK


def cmd_evidence_add(args: argparse.Namespace) -> int:
    loaded = load_package(args.package)
    at = _now()
    new = update_package(
        loaded,
        lambda pkg: ops.add_evidence(
            pkg,
            kind=args.kind,
            ref=args.ref,
            recorded_by=args.by,
            at=at,
            summary=args.summary,
            run_id=args.run_id,
            attempt_id=args.attempt_id,
        ),
    )
    _out(f"recorded {new.evidence[-1].id}: {args.kind} {args.ref}")
    return EXIT_OK


def _split_spec(spec: str) -> tuple[str, str]:
    root, sep, path = spec.partition(":")
    if not sep or not root or not path:
        raise refusal("context.invalid", f"expected ROOT:RELATIVE/PATH, got {spec!r}")
    return root, path


def cmd_context_add(args: argparse.Namespace) -> int:
    loaded = load_package(args.package)
    root, path = _split_spec(args.spec)
    mapping = _mapping(args)
    if root not in mapping.roots:
        raise refusal(
            "context.root_unmapped", f"supply --root {root}=DIRECTORY to hash the file"
        )
    digest, size = digest_file(mapping.roots[root], path, args.mode)
    git = (
        GitProvenance(args.git_revision, args.git_repository, args.git_ref)
        if args.git_revision
        else None
    )
    if (args.git_repository or args.git_ref) and not git:
        raise refusal(
            "context.invalid", "--git-repository and --git-ref need --git-revision"
        )
    ident = args.id or ops.next_id("C", {c.id for c in loaded.package.context})
    ref = ContextRef(
        ident,
        root,
        path,
        digest,
        required=not args.optional,
        mode=args.mode,
        purpose=args.purpose or "",
        git=git,
    )
    update_package(loaded, lambda pkg: ops.add_context(pkg, ref))
    _out(f"added context {ident}: {root}:{path} sha256={digest} ({size} bytes)")
    return EXIT_OK


def cmd_context_pin(args: argparse.Namespace) -> int:
    loaded = load_package(args.package)
    mapping = _mapping(args)
    by_id = {c.id: c for c in loaded.package.context}
    digests: dict[str, str] = {}
    for ident in args.ids:
        if ident not in by_id:
            raise refusal("context.unknown", f"no context reference with id {ident}")
        ref = by_id[ident]
        if ref.root not in mapping.roots:
            raise refusal(
                "context.root_unmapped", f"supply --root {ref.root}=DIRECTORY"
            )
        digests[ident], _ = digest_file(mapping.roots[ref.root], ref.path, ref.mode)
    update_package(loaded, lambda pkg: ops.pin_context(pkg, digests))
    for ident, digest in digests.items():
        changed = "unchanged" if by_id[ident].sha256 == digest else "updated"
        _out(f"{ident}: {changed} sha256={digest}")
    _err("note: pinning changes the package revision; earlier approvals are now stale")
    if any(by_id[ident].git for ident in digests):
        _err(
            "note: supplied git provenance is not updated by pin; edit it by hand if needed"
        )
    return EXIT_OK


Outcome = Literal["saved", "upgraded", "replayed", "none"]
"""What a command did to the package, for the report of an output failure.

``saved``: an acceptance or withdrawal was persisted and a same-operation-id
rerun replays it. ``upgraded``: an upgrade was persisted; it has no operation id
and no replay. ``replayed``: the operation was saved by an earlier run, and this
run wrote nothing. ``none``: a preview or a no-op; nothing was written.
"""


def _note(text: str) -> bool:
    """Write an optional line to standard error. Never raises.

    The caller has usually persisted a change already, so a missing or broken
    standard error must not stop it from reporting that on standard output.
    Returns whether the line was delivered.
    """
    try:
        stream = sys.stderr
        if stream is None:  # descriptor 2 was closed before the command started
            return False
        written = stream.write(text + "\n")
        if written != len(text) + 1:  # a text stream counts characters
            raise OSError("standard error accepted a partial write")
        stream.flush()
    except (OSError, ValueError):
        _abandon_stream(sys.stderr)
        return False
    return True


_STDOUT_FAILURE: dict[Outcome, str] = {
    "saved": (
        "error[delivery.stdout]: standard output failed AFTER the change "
        "was saved; the package was changed and nothing was rolled back. "
        "Run the same command again (same operation id) to replay it "
        "safely and see the record; do not use a new operation id."
    ),
    "upgraded": (
        "error[delivery.stdout]: standard output failed AFTER the change "
        "was saved; the package was upgraded to manifest v2 and nothing was "
        "rolled back. No receipt was printed. An upgrade has no operation id "
        "and no replay: running the same --apply command again is refused "
        "by design, because its expected file hash is the old one. Inspect "
        "the package with 'omnitient show PACKAGE', or run "
        "'omnitient upgrade PACKAGE --to-version 2' (no --apply) to see that "
        "no upgrade is needed and the current file hash."
    ),
    "replayed": (
        "error[delivery.stdout]: standard output failed; nothing was written "
        "to the package by this run (the record was saved by an earlier run). "
        "Run the same command again to see it."
    ),
    "none": (
        "error[delivery.stdout]: standard output failed; nothing was "
        "written to the package"
    ),
}


def _report(lines: Sequence[str], *, outcome: Outcome) -> int:
    """Write the outcome to standard output, and say so if that fails.

    Only a complete write counts as delivery: ``sys.stdout`` is a text stream,
    whose ``write`` returns the number of characters accepted, so anything but
    the document's length (a short count, zero, ``None``) is a failure, as is an
    exception from ``write`` or ``flush``. Nothing is retried, because part of
    the document may already have reached the reader.
    The change (if any) is already persisted when this runs, so a failure here
    must never claim that nothing changed, and nothing is rolled back or
    repeated. Which advice is true depends on the operation (see ``Outcome``).
    The failure message is best-effort: if standard error is unusable too, the
    exit status is all that is left.
    """
    text = "\n".join(lines) + "\n"
    try:
        stream = sys.stdout
        if stream is None:  # the descriptor was closed before the command started
            raise OSError("standard output is closed")
        written = stream.write(text)
        if written != len(text):
            raise OSError(
                f"standard output accepted {written!r} of {len(text)} characters"
            )
        stream.flush()
    except (OSError, ValueError):
        _abandon_stdout()
        _note(_STDOUT_FAILURE[outcome])
        return EXIT_REFUSED
    return EXIT_OK


def _status_text(status: delivery.AcceptanceStatus, pkg: WorkPackage) -> str:
    if status.state == "withdrawn":
        return f"withdrawn by {status.withdrawn_by}"
    if status.state == "current":
        return "active, associated with the present revision"
    return (
        f"active, associated with a prior revision "
        f"(present revision {content_digest(pkg)[:12]})"
    )


def _delivery_lines(planned: delivery.Planned, pkg: WorkPackage) -> list[str]:
    record = planned.record
    verb = "saved" if planned.outcome == "saved" else "replayed"
    tail = "" if planned.outcome == "saved" else " (nothing was written)"
    if isinstance(record, Acceptance):
        ids = ", ".join(e.id for e in record.evidence)
        return [
            (
                f"{verb} acceptance {record.operation_id}: {record.package_id} "
                f"revision {record.revision.digest[:12]} "
                f"({record.revision.scheme}), evidence {ids}; recorded "
                f"{record.recorded_at} by {escape_text(record.actor)}{tail}"
            ),
            f"status: {_status_text(planned.status, pkg)}",
        ]
    return [
        (
            f"{verb} withdrawal {record.operation_id} of acceptance "
            f"{record.target_acceptance_id}; recorded {record.recorded_at} by "
            f"{escape_text(record.actor)}{tail}"
        ),
        f"acceptance {record.target_acceptance_id}: {_status_text(planned.status, pkg)}",
    ]


def _delivery_notes(saved: bool) -> None:
    _note(
        "note: delivery records are workflow provenance, not authentication, "
        "verification of any artifact or permission to run anything"
    )
    if saved:
        _note(
            "note: stage, approvals, context pins and readiness were not "
            "evaluated or changed"
        )


def cmd_closeout(args: argparse.Namespace) -> int:
    loaded = load_package(args.package)
    request = delivery.acceptance_request(
        operation_id=args.operation_id,
        actor=args.by,
        revision=args.revision,
        evidence=args.evidence,
        reason=args.reason,
    )
    planned = delivery.plan_acceptance(loaded.package, request, _now())
    if planned.outcome == "saved":
        update_package(loaded, lambda _pkg: planned.package)
    _delivery_notes(planned.outcome == "saved")
    return _report(_delivery_lines(planned, planned.package), outcome=planned.outcome)


def cmd_withdraw(args: argparse.Namespace) -> int:
    loaded = load_package(args.package)
    request = delivery.withdrawal_request(
        operation_id=args.operation_id,
        actor=args.by,
        target=args.closeout_id,
        reason=args.reason,
    )
    planned = delivery.plan_withdrawal(loaded.package, request, _now())
    if planned.outcome == "saved":
        update_package(loaded, lambda _pkg: planned.package, reserve_recovery=True)
    _delivery_notes(planned.outcome == "saved")
    return _report(_delivery_lines(planned, planned.package), outcome=planned.outcome)


def _upgrade_refusal(code: str, message: str) -> OmnitientError:
    return OmnitientError(Diagnostic(code, "error", message))


def cmd_upgrade(args: argparse.Namespace) -> int:
    if args.to_version != 2:
        raise _upgrade_refusal(
            "upgrade.unsupported_version",
            f"cannot upgrade to version {args.to_version}: only --to-version 2 "
            "exists, and there is no downgrade",
        )
    expected: str | None = args.expected_file_sha256
    if expected is not None and not args.apply:
        raise _upgrade_refusal(
            "upgrade.usage", "--expected-file-sha256 is only used with --apply"
        )
    if args.apply and expected is None:
        raise _upgrade_refusal(
            "upgrade.hash_required",
            "--apply needs --expected-file-sha256 with the file hash the preview "
            "reported",
        )
    if expected is not None and not SHA256.fullmatch(expected):
        raise _upgrade_refusal(
            "upgrade.hash_invalid",
            "--expected-file-sha256 must be 64 lowercase hex characters",
        )
    loaded = load_package(args.package)  # manifest only: no readiness, context or Git
    pkg = loaded.package
    if pkg.schema_version >= 2:
        if not args.apply:
            return _report(
                [
                    (
                        f"no upgrade needed: {pkg.package_id} is already "
                        f"manifest v{pkg.schema_version}"
                    ),
                    f"file sha256: {loaded.file_sha256}",
                ],
                outcome="none",
            )
        if expected == loaded.file_sha256:
            return _report(
                [
                    (
                        f"unchanged: {pkg.package_id} is already manifest "
                        f"v{pkg.schema_version}; nothing was written"
                    ),
                    f"file sha256: {loaded.file_sha256}",
                ],
                outcome="none",
            )
        raise _upgrade_refusal(
            "upgrade.hash_mismatch",
            f"the package is already manifest v{pkg.schema_version} and its file hash "
            f"is {loaded.file_sha256}, not the expected {expected}. An earlier "
            "upgrade or another change may have happened; nothing was written. "
            "Inspect it with 'omnitient show' before doing anything else.",
        )

    new = ops.upgrade_to_v2(pkg)
    data = dumps(new)
    checked = parse_package(data)  # oversized or invalid results refuse here
    if checked.package is None:
        raise OmnitientError(checked.diagnostics)
    delivery.check_reserve(pkg, checked.package, code="upgrade.reserve")
    old_digest, new_digest = content_digest(pkg), content_digest(new)
    current = sum(a.content_digest == old_digest for a in pkg.approvals)
    lines = [
        f"package: {pkg.package_id}",
        f"format: manifest v{pkg.schema_version} -> v2",
        f"revision: {old_digest} ({pkg.digest_scheme})",
        f"      -> {new_digest} ({new.digest_scheme})",
        (
            f"approvals: {len(pkg.approvals)} kept unchanged; {current} current "
            "now, none current after the upgrade (every approval becomes stale)"
        ),
        f"resulting file size: {len(data)} bytes (limit {MAX_PACKAGE_BYTES})",
        f"file sha256: {loaded.file_sha256}",
    ]
    if not args.apply:
        lines.append(
            "preview only; nothing was written. To apply, keep the pre-upgrade file "
            "in Git history first, then run the same command with --apply "
            f"--expected-file-sha256 {loaded.file_sha256}"
        )
        return _report(lines, outcome="none")
    if expected != loaded.file_sha256:
        raise _upgrade_refusal(
            "upgrade.hash_mismatch",
            f"the file hash is {loaded.file_sha256}, not the expected {expected}: "
            "the package is not the one that was previewed. Nothing was written. "
            "Inspect the package and preview again.",
        )
    update_package(loaded, ops.upgrade_to_v2)
    _note("note: the upgrade made no approval, no repin and no stage change")
    lines[0] = f"saved upgrade: {pkg.package_id}"
    return _report(lines, outcome="upgraded")


def _abandon_stream(stream: TextIO | None) -> None:
    """Point a broken standard stream at the null device so the interpreter's own
    flush at exit stays quiet; the command has already failed."""
    try:
        if stream is None:
            return
        fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(fd, stream.fileno())
        finally:
            os.close(fd)
    except (OSError, ValueError):
        pass  # no real descriptor behind the stream (for example a captured stream)


def _abandon_stdout() -> None:
    _abandon_stream(sys.stdout)


def cmd_overview(args: argparse.Namespace) -> int:
    result = collection_overview(args.collection, args.root or (), args.roots_file)
    if args.index:
        render_fn = overview_index.render_index
    elif args.json:
        render_fn = overview_render.render_json
    else:
        render_fn = overview_render.render_text
    rendered = render_fn(result)
    delivered = rendered.overview
    if not (args.json or args.index) and delivered.results_status == "omitted":
        # Text mode reports a refusal like the other commands do; JSON and the
        # index always answer with one envelope on stdout.
        for diag in delivered.diagnostics:
            _err(diag.format())
        return EXIT_REFUSED
    data = rendered.data
    try:
        # An unbuffered or raw stream can accept fewer bytes than offered, or none
        # (None on a full non-blocking pipe), without raising. Only a count equal to
        # the document length is a delivery; anything else is a failure.
        written: int | None = sys.stdout.buffer.write(data)
        delivered_in_full = written == len(data)
        if delivered_in_full:
            sys.stdout.buffer.flush()
    except OSError:
        delivered_in_full = False
    if not delivered_in_full:
        # Whatever reached the reader may be a cut-off document; do not retry.
        _abandon_stdout()
        _err(
            "error[overview.stdout]: standard output failed; the result may be incomplete"
        )
        return EXIT_REFUSED
    return EXIT_OK if delivered.succeeded else EXIT_REFUSED


SCHEMA_RESOURCES = {
    1: "work-package.schema.json",
    2: "work-package.v2.schema.json",
}


def cmd_schema(args: argparse.Namespace) -> int:
    text = (
        resources.files("omnitient") / "data" / SCHEMA_RESOURCES[args.schema_version]
    ).read_text(encoding="utf-8")
    sys.stdout.write(text)
    return EXIT_OK


def _host_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--root",
        action="append",
        metavar="NAME=DIR",
        help="map a logical root to an absolute host directory (repeatable)",
    )
    parent.add_argument(
        "--roots-file",
        type=Path,
        metavar="FILE",
        help='JSON file {"roots": {"NAME": "DIR"}} with host mappings',
    )
    return parent


class _NoteExplicit(argparse.Action):
    """Store the value and note that it was given, whatever the default is."""

    @override
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        setattr(namespace, f"{self.dest}_given", True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="omnitient",
        description="Portable work packages and self-contained agent handoffs.",
    )
    parser.add_argument(
        "--version", action="version", version=f"omnitient {__version__}"
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    host = _host_parent()

    p = sub.add_parser("new", help="scaffold a draft, unapproved package")
    p.add_argument("path", type=Path, metavar="PATH", help="package file to create")
    p.add_argument("--project", required=True)
    p.add_argument("--initiative", required=True)
    p.add_argument("--work-package", required=True)
    p.add_argument("--title", required=True)
    p.set_defaults(func=cmd_new)

    p = sub.add_parser("validate", parents=[host], help="schema validity and readiness")
    _add_package_argument(p)
    p.add_argument(
        "--stage", choices=HANDOFF_STAGES, help="exit 3 if not ready for this stage"
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("show", parents=[host], help="compact read-only inspection")
    _add_package_argument(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("render", parents=[host], help="generate a handoff")
    _add_package_argument(p)
    p.add_argument("--stage", required=True, choices=HANDOFF_STAGES)
    where = p.add_mutually_exclusive_group(required=True)
    where.add_argument(
        "--out",
        metavar="DIR|-",
        help="output directory, or - for stdout",
    )
    where.add_argument(
        "--check",
        type=Path,
        metavar="DIR",
        help="read-only: verify the ordinary bundle in DIR and compare its "
        "documents with a rendering of these inputs (exit 0 equal, 3 different, "
        "1 not verified or not assessable)",
    )
    p.add_argument(
        "--format",
        choices=("md", "json", "both"),
        default="both",
        action=_NoteExplicit,
    )
    p.set_defaults(format_given=False)
    p.add_argument(
        "--allow-blocked",
        action="store_true",
        help="also write a BLOCKED implementation/review document",
    )
    p.add_argument("--force", action="store_true", help="replace existing output files")
    p.set_defaults(func=cmd_render)

    p = sub.add_parser("start", help="preview, then deliver, an implementation handoff")
    _escape_usage_errors(p)
    start_sub = p.add_subparsers(dest="start_command", required=True, metavar="STEP")
    target = argparse.ArgumentParser(add_help=False)
    _add_package_argument(target)
    target.add_argument(
        "--checkout",
        type=Path,
        metavar="DIR",
        help="target checkout (default: the current directory)",
    )
    modes = argparse.ArgumentParser(add_help=False)
    modes.add_argument(
        "--mode",
        choices=start.MODES,
        default="edit",
        help="edit (default): implement without any Git write; commit: also observe "
        "the checkout's Git state and authorize one local commit on a feature branch",
    )
    modes.add_argument(
        "--base",
        metavar="REF",
        help="--mode commit: the Git base, resolved once to a full commit id",
    )
    modes.add_argument(
        "--branch",
        metavar="NAME",
        help="--mode commit: the local feature branch the commit lands on",
    )
    p = start_sub.add_parser(
        "preview",
        parents=[host, target, modes],
        help="read-only preview of package, revision, target and write scope",
    )
    p.add_argument(
        "--out",
        type=Path,
        metavar="DIR",
        help="proposed new directory outside the target for the handoff; "
        "without it the preview prints no token",
    )
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_start_preview)
    p = start_sub.add_parser(
        "handoff",
        parents=[host, target, modes],
        help="after the owner approved the preview, write the verified handoff",
    )
    p.add_argument(
        "--expect-preview",
        required=True,
        metavar="TOKEN",
        help="the preview token the owner confirmed",
    )
    p.add_argument(
        "--out",
        required=True,
        type=Path,
        metavar="DIR",
        help="the new directory the preview proposed, outside the target checkout",
    )
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_start_handoff)
    p = start_sub.add_parser(
        "git-check",
        help="read-only recheck of the confirmed Git facts, immediately before the "
        "first Git write of --mode commit",
    )
    p.add_argument(
        "--checkout",
        type=Path,
        metavar="DIR",
        help="target checkout (default: the current directory)",
    )
    p.add_argument(
        "--base", required=True, metavar="REF", help="the confirmed Git base"
    )
    p.add_argument(
        "--branch", required=True, metavar="NAME", help="the confirmed feature branch"
    )
    p.add_argument(
        "--expect-preview",
        required=True,
        metavar="TOKEN",
        help="the commit-mode preview token the owner confirmed",
    )
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_start_git_check)

    p = sub.add_parser(
        "review", help="prepare a handoff for one independent review (launches none)"
    )
    _escape_usage_errors(p)
    review_sub = p.add_subparsers(dest="review_command", required=True, metavar="STEP")
    p = review_sub.add_parser(
        "prepare",
        parents=[host],
        help="resolve one local comparison and prepare the handoff for one track",
    )
    _add_package_argument(p)
    p.add_argument(
        "--repo",
        required=True,
        type=Path,
        metavar="DIR",
        help="the top directory of the local Git repository",
    )
    p.add_argument("--base", required=True, metavar="REF", help="the base revision")
    p.add_argument(
        "--candidate", required=True, metavar="REF", help="the revision to review"
    )
    p.add_argument(
        "--basis",
        choices=review.BASES,
        default="merge-base",
        help="compare the candidate with the merge base of base and candidate "
        "(default) or with the base commit itself",
    )
    p.add_argument("--track", required=True, choices=review.TRACKS)
    p.add_argument(
        "--out",
        type=Path,
        metavar="DIR",
        help="regular track only: a new directory outside the repository",
    )
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_review_prepare)

    dispatch_parser = review_sub.add_parser(
        "dispatch",
        help="record one regular review's dispatch (launches no reviewer itself)",
    )
    _escape_usage_errors(dispatch_parser)
    dispatch_sub = dispatch_parser.add_subparsers(
        dest="dispatch_command", required=True, metavar="STEP"
    )

    def ledger_option(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--ledger",
            required=True,
            type=Path,
            metavar="DIR",
            help="the ledger directory, outside the checkout (mode 0700)",
        )

    def bundle_option(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--bundle",
            required=True,
            type=Path,
            metavar="DIR",
            help="the directory 'review prepare --track regular --out' wrote",
        )

    def run_options(parser: argparse.ArgumentParser) -> None:
        ledger_option(parser)
        parser.add_argument(
            "--key", required=True, metavar="KEY", help="the dispatch key of the run"
        )
        parser.add_argument("--run", required=True, type=int, metavar="N")

    def requested_options(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--model",
            default="opus",
            help="the requested model alias (default: opus, the owner's choice "
            "for review)",
        )
        parser.add_argument(
            "--effort", default="high", help="the requested effort (default: high)"
        )
        parser.add_argument(
            "--protocol",
            required=True,
            metavar="N",
            help="the dispatch protocol the skill speaks; another one is refused "
            f"before anything is written (this command line: {dispatch.PROTOCOL})",
        )

    p = dispatch_sub.add_parser(
        "preview", help="show what would be launched; writes nothing"
    )
    bundle_option(p)
    ledger_option(p)
    requested_options(p)
    p.add_argument(
        "--ledger-identity",
        required=True,
        metavar="ID",
        help="the 'ledger identity' line that 'recover' printed for this action; "
        "a launch is offered only for that ledger directory",
    )
    p.add_argument(
        "--ledger-reconciled",
        action="store_true",
        help="for a ledger without any record: the owner confirmed in this action "
        "that it was never used for a review, or independent evidence shows that "
        "no reviewer of this review may still be active",
    )
    p.add_argument(
        "--standing-context-eligible",
        action="store_true",
        help="the coordinator inspected its own standing context (instruction "
        "files, memory index, Git status with recent commit subjects) and the owner "
        "confirmed in this action that none of it carries an earlier verdict or an "
        "implementer summary of this review; nothing verifies this statement",
    )
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_dispatch_preview)

    p = dispatch_sub.add_parser(
        "begin", help="record the run as prepared, before any launch"
    )
    bundle_option(p)
    ledger_option(p)
    requested_options(p)
    p.add_argument("--expect-token", required=True, metavar="TOKEN")
    p.add_argument(
        "--new-run",
        action="store_true",
        help="start a further run although one is recorded (the owner's explicit "
        "choice; the earlier record is kept)",
    )
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_dispatch_begin)

    p = dispatch_sub.add_parser("mark", help="record a state change of one run")
    run_options(p)
    p.add_argument("--to", required=True, choices=dispatch.STATES)
    p.add_argument(
        "--bundle",
        type=Path,
        metavar="DIR",
        help="required with --to launching: the prepared bundle whose checkout is "
        "observed for the baseline, recorded together with the transition",
    )
    p.add_argument(
        "--model",
        metavar="ALIAS",
        help="with --to launching: the model alias about to be sent to the runtime",
    )
    p.add_argument(
        "--effort",
        metavar="LEVEL",
        help="with --to launching: the effort level about to be sent to the runtime",
    )
    p.add_argument(
        "--expect-token",
        metavar="TOKEN",
        help="with --to launching: the launch token the preview printed",
    )
    p.add_argument("--handle", metavar="ID", help="the runtime's dispatch handle")
    p.add_argument("--reported-model", metavar="NAME")
    p.add_argument("--reported-effort", metavar="LEVEL")
    p.add_argument("--note", metavar="TEXT")
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_dispatch_mark)

    p = dispatch_sub.add_parser(
        "recover",
        help="list the runs of a ledger that may still be active; needs no bundle "
        "and writes nothing",
    )
    ledger_option(p)
    p.add_argument("--key", metavar="KEY", help="only the runs of this dispatch key")
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_dispatch_recover)

    p = dispatch_sub.add_parser(
        "result", help="check a returned report against the prepared candidate"
    )
    run_options(p)
    p.add_argument(
        "--bundle",
        type=Path,
        metavar="DIR",
        help="only for a record written before it held the whole comparison: the "
        "bundle the run was prepared from",
    )
    p.add_argument("--report-file", required=True, type=Path, metavar="FILE")
    p.add_argument(
        "--runtime-status",
        required=True,
        choices=("completed", "unknown"),
        help="completed only when the runtime reported that the run ended; with "
        "unknown nothing is recorded and the run stays as it is",
    )
    p.add_argument(
        "--handle",
        metavar="ID",
        help="the handle of the run whose notification delivered the report; "
        "required when the run has one, and it must be that one",
    )
    p.add_argument("--reported-model", metavar="NAME")
    p.add_argument("--reported-effort", metavar="LEVEL")
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_dispatch_result)

    p = dispatch_sub.add_parser("show", help="show recorded runs; writes nothing")
    ledger_option(p)
    p.add_argument("--key", required=True, metavar="KEY")
    p.add_argument("--run", type=int, metavar="N")
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_dispatch_show)

    coordinate_parser = review_sub.add_parser(
        "coordinate",
        help="the coordinated regular-review protocol (dispatch protocol 3): freeze "
        "a packet, preview it, and launch one headless reviewer through omnitient's "
        "own adapter",
    )
    _escape_usage_errors(coordinate_parser)
    coordinate_sub = coordinate_parser.add_subparsers(
        dest="coordinate_command", required=True, metavar="STEP"
    )

    def coordinated_options(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--protocol",
            required=True,
            metavar="N",
            help="the dispatch protocol the skill speaks; another one is refused "
            f"before anything is read (this command line: {coordinate.PROTOCOL})",
        )

    def client_option(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--client",
            type=Path,
            metavar="PROGRAM",
            help="the headless client program (default: the first 'claude' on PATH); "
            "freeze, preview and launch establish it each from this, never from the "
            "frozen launch",
        )

    def launch_option(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--launch",
            required=True,
            type=Path,
            metavar="DIR",
            help="the directory 'review coordinate freeze' wrote",
        )

    p = coordinate_sub.add_parser(
        "freeze",
        help="freeze the self-contained packet and the launch descriptor of a "
        "verified regular bundle; launches nothing and writes no ledger",
    )
    bundle_option(p)
    p.add_argument(
        "--out",
        required=True,
        type=Path,
        metavar="DIR",
        help="a new directory outside the repository for the frozen launch",
    )
    client_option(p)
    coordinated_options(p)
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_coordinate_freeze)

    p = coordinate_sub.add_parser(
        "inspect",
        help="print the reading plan by which the coordinator reads the frozen "
        "packet in full, as untrusted data; writes nothing",
    )
    launch_option(p)
    coordinated_options(p)
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_coordinate_inspect)

    p = coordinate_sub.add_parser(
        "vet",
        help="record, once, the coordinator's determination about the frozen packet "
        "it inspected; launches nothing and writes no ledger",
    )
    launch_option(p)
    p.add_argument(
        "--packet-sha256",
        required=True,
        metavar="HEX",
        help="the SHA-256 of the packet the coordinator inspected, as 'inspect' "
        "printed it",
    )
    p.add_argument(
        "--inspection",
        required=True,
        choices=coordinate.INSPECTIONS,
        help="whether the coordinator read the whole packet under the reading plan",
    )
    p.add_argument(
        "--determination",
        required=True,
        choices=coordinate.DETERMINATIONS,
        help="whether the coordinator found the packet free of earlier review "
        "material and other excluded input (eligible), found such material "
        "(ineligible), or could not tell (uncertain)",
    )
    p.add_argument(
        "--note",
        required=True,
        metavar="TEXT",
        help="what the determination rests on, in one line",
    )
    coordinated_options(p)
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_coordinate_vet)

    p = coordinate_sub.add_parser(
        "preview", help="show what one launch would do; writes nothing"
    )
    launch_option(p)
    ledger_option(p)
    p.add_argument(
        "--ledger-identity",
        required=True,
        metavar="ID",
        help="the 'ledger identity' line that 'review dispatch recover' printed",
    )
    p.add_argument(
        "--ledger-reconciled",
        action="store_true",
        help="for a ledger without any record: the owner confirmed in this action "
        "that it was never used for a review, or independent evidence shows that "
        "no reviewer of this review may still be active",
    )
    client_option(p)
    coordinated_options(p)
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_coordinate_preview)

    p = coordinate_sub.add_parser(
        "launch",
        help="reserve the launch in the ledger, run the one headless client "
        "process, and record what its own output establishes",
    )
    launch_option(p)
    ledger_option(p)
    p.add_argument("--expect-token", required=True, metavar="TOKEN")
    p.add_argument(
        "--new-run",
        action="store_true",
        help="launch a further run of a review that already ran (the owner's "
        "explicit choice; the earlier records are kept)",
    )
    client_option(p)
    coordinated_options(p)
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_coordinate_launch)

    p = coordinate_sub.add_parser(
        "reconcile",
        help="record a pending coordinated launch from process-owned evidence, once "
        "its launch lock shows that no process of it runs: from the adapter's "
        "preserved evidence, or as failed when its recorded completion shows that "
        "the adapter observed the end; a run whose end is uncertain stays pending",
    )
    run_options(p)
    p.add_argument(
        "--session-id",
        required=True,
        metavar="UUID",
        help="the launch's session id (its handle)",
    )
    p.add_argument(
        "--note",
        required=True,
        metavar="TEXT",
        help="what is known of the launch's end; recorded beside the lock evidence, "
        "and never enough alone",
    )
    p.add_argument(
        "--evidence",
        type=Path,
        metavar="FILE",
        help="the completion evidence, or the proof that no process was started, "
        "that the adapter preserved in the launch directory when the ledger could "
        "not record it",
    )
    coordinated_options(p)
    _escape_usage_errors(p)
    p.set_defaults(func=cmd_coordinate_reconcile)

    p = sub.add_parser(
        "approve", parents=[host], help="record approval of the present revision"
    )
    _add_package_argument(p)
    p.add_argument("--stage", required=True, choices=HANDOFF_STAGES)
    p.add_argument("--by", required=True, help="who approves (recorded as given)")
    p.add_argument("--note")
    p.set_defaults(func=cmd_approve)

    evidence = sub.add_parser("evidence", help="evidence references").add_subparsers(
        dest="evidence_command", required=True, metavar="ACTION"
    )
    p = evidence.add_parser("add", help="append an evidence reference")
    _add_package_argument(p)
    p.add_argument("--kind", required=True, choices=EVIDENCE_KINDS)
    p.add_argument("--ref", required=True)
    p.add_argument("--by", required=True)
    p.add_argument("--summary")
    p.add_argument("--run-id")
    p.add_argument("--attempt-id")
    p.set_defaults(func=cmd_evidence_add)

    context = sub.add_parser("context", help="context references").add_subparsers(
        dest="context_command", required=True, metavar="ACTION"
    )
    p = context.add_parser("add", parents=[host], help="add a context file reference")
    _add_package_argument(p)
    p.add_argument("spec", metavar="ROOT:PATH")
    p.add_argument("--id")
    p.add_argument("--optional", action="store_true")
    p.add_argument("--mode", choices=CONTEXT_MODES, default="embed")
    p.add_argument("--purpose")
    p.add_argument("--git-revision")
    p.add_argument("--git-repository")
    p.add_argument("--git-ref")
    p.set_defaults(func=cmd_context_add)

    p = context.add_parser("pin", parents=[host], help="accept current file digests")
    _add_package_argument(p)
    p.add_argument("ids", nargs="+", metavar="ID")
    p.set_defaults(func=cmd_context_pin)

    p = sub.add_parser(
        "overview",
        parents=[host],
        help="read-only overview of the work packages in one directory",
    )
    p.add_argument(
        "collection",
        type=Path,
        metavar="COLLECTION",
        help="directory whose immediate subdirectories hold work-package.json",
    )
    form = p.add_mutually_exclusive_group()
    form.add_argument("--json", action="store_true")
    form.add_argument(
        "--index",
        action="store_true",
        help="write the bounded index (omnitient/overview-index v1) instead",
    )
    p.set_defaults(func=cmd_overview)

    p = sub.add_parser(
        "closeout",
        help="record the acceptance of the present revision (manifest v2)",
    )
    _add_package_argument(p)
    p.add_argument("--by", required=True, help="who accepts (recorded as given)")
    p.add_argument(
        "--revision", required=True, metavar="DIGEST", help="the present revision"
    )
    p.add_argument(
        "--evidence",
        required=True,
        nargs="+",
        metavar="ID",
        help="ids of existing evidence entries to snapshot (1 to 20)",
    )
    p.add_argument("--reason", required=True, help="the owner's rationale")
    p.add_argument(
        "--operation-id", required=True, metavar="ID", help="your id for this record"
    )
    p.set_defaults(func=cmd_closeout)

    p = sub.add_parser("withdraw", help="withdraw an earlier acceptance")
    _add_package_argument(p)
    p.add_argument("--closeout-id", required=True, metavar="ID")
    p.add_argument("--by", required=True, help="who withdraws (recorded as given)")
    p.add_argument("--reason", required=True)
    p.add_argument(
        "--operation-id", required=True, metavar="ID", help="your id for this record"
    )
    p.set_defaults(func=cmd_withdraw)

    p = sub.add_parser(
        "upgrade", help="preview or apply the upgrade of one package to manifest v2"
    )
    _add_package_argument(p)
    p.add_argument("--to-version", required=True, type=int, metavar="2")
    p.add_argument("--apply", action="store_true", help="write the upgrade")
    p.add_argument(
        "--expected-file-sha256",
        metavar="HASH",
        help="the file hash the preview reported; required with --apply",
    )
    p.set_defaults(func=cmd_upgrade)

    p = sub.add_parser("schema", help="print a packaged JSON Schema")
    p.add_argument(
        "--schema-version",
        type=int,
        choices=sorted(SCHEMA_RESOURCES),
        default=1,
        help="manifest format to describe (default 1, the original resource)",
    )
    p.set_defaults(func=cmd_schema)
    return parser


def _escape_usage_errors(parser: argparse.ArgumentParser) -> None:
    """Make a usage error of this parser print its text as escapes.

    argparse echoes the offending argument, which is host-supplied.
    """
    original = parser.error

    def error(message: str) -> NoReturn:
        original(escape_text(message))
        raise AssertionError("argparse's error exits")  # pragma: no cover

    parser.error = error  # type: ignore[method-assign]


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    words = sys.argv[1:] if argv is None else list(argv)
    if words[:1] in (["start"], ["review"]):
        _escape_usage_errors(parser)
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except OmnitientError as exc:
        # Every diagnostic of `start` and `review` can quote a host path or a ref, which is data.
        # Other commands keep their long-standing output.
        escaped = args.command in {"start", "review"}
        for diag in exc.diagnostics:
            _err(escape_text(diag.format()) if escaped else diag.format())
        return EXIT_REFUSED
