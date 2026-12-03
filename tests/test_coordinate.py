# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""The coordinated review protocol (docs/review-coordinate-contract.md).

Every test is offline. The headless client is a local fixture executable that
reads the packet on its standard input, logs what it was given, and prints a
terminal envelope that each test chooses; ledgers, bundles and repositories are
temporary. No model is called and no real candidate is reviewed: the fixture
establishes the protocol (the reservation, the delivery, the attribution, the
adjudication and the records), and not that a reviewer ran. That is the evidence
of the one owner-authorized live exercise (the contract, section 10).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from omnitient import coordinate, dispatch, headless, ledger
from omnitient.cli import main
from omnitient.model import WorkPackage
from test_dispatch import (
    Bundle,
    FixtureDispatcher,
    Session,
    continuity,
    earlier_cli,
    good_report,
    quoting_bundle,
    records,
)
from test_review import (
    Prepare,
    Tree,
    clean_environment,
    commit,
    git,
    instruction_of,
    review_approved,
)

Run = Callable[..., tuple[int, str, str]]
SRC = Path(__file__).parent.parent / "src"
BASE_WRITER = "4854d41f55cd67d7954284b2bcc8ee384b2e661a"  # the design baseline

FIXTURE = r"""#!{python}
# A stand-in for the headless client: it starts no model.
import hashlib, json, os, pathlib, subprocess, sys, time

here = pathlib.Path(__file__).resolve().parent
conf = json.loads((here / "behaviour.json").read_text())
args = sys.argv[1:]
if args == ["--version"]:
    print(conf.get("version", "2.1.335") + " (Claude Code)")
    sys.exit(0)
limit = conf.get("read_limit")
data = sys.stdin.buffer.read(limit) if limit else sys.stdin.buffer.read()
if limit:
    sys.stdin.close()
session = args[args.index("--session-id") + 1]
channel = args[args.index("--append-system-prompt") + 1]
fields = dict(
    line.split(": ", 1)[0:2] for line in channel.splitlines() if ": " in line
)
entry = {
    "argv": args,
    "stdin_sha256": hashlib.sha256(data).hexdigest(),
    "stdin_bytes": len(data),
    "cwd": os.getcwd(),
    "cwd_entries": sorted(os.listdir(".")),
    "env": sorted(os.environ),
    "pid": os.getpid(),
    "pgid": os.getpgid(0),
    "sid": os.getsid(0),
}
with (here / "launches.jsonl").open("a") as log:
    log.write(json.dumps(entry) + "\n")
for action in conf.get("actions", []):
    if action[0] == "rename":
        os.rename(action[1], action[2])
    elif action[0] == "mkdir":
        os.mkdir(action[1], 0o700)
if conf.get("mode") == "hang":
    (here / "started").write_text(str(os.getpid()))
    deadline = time.monotonic() + 120
    while not (here / "release").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
if conf.get("mode") == "grandchild":
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
payload = {
    "schema_version": 1,
    "launch_id": fields["launch_id"],
    "request_sha256": fields["request_sha256"].split(" ")[0],
    "package_revision": fields["package_revision"],
    "base_commit": fields["base_commit"],
    "basis_mode": fields["basis_mode"],
    "basis_commit": fields["basis_commit"],
    "basis_tree": fields["basis_tree"],
    "candidate_commit": fields["candidate_commit"],
    "candidate_tree": fields["candidate_tree"],
    "status": conf.get("status", "pass"),
    "findings": conf.get("findings", []),
    "verification_limits": conf.get("limits", []),
}
payload.update(conf.get("payload_set", {}))
for name in conf.get("payload_drop", []):
    payload.pop(name, None)
envelope = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "session_id": session,
    "terminal_reason": "completed",
    "result": conf.get("result_text", "Review done."),
    "structured_output": payload,
}
if "model_usage" in conf:
    envelope["modelUsage"] = conf["model_usage"]
envelope.update(conf.get("envelope_set", {}))
for name in conf.get("envelope_drop", []):
    envelope.pop(name, None)
text = conf.get("stdout_raw") or json.dumps(envelope)
text = text.replace("@SESSION@", session)
text += conf.get("trailing", "")
try:
    sys.stdout.write(text)
    sys.stdout.flush()
except BrokenPipeError:
    pass
sys.exit(conf.get("exit", 0))
"""


@pytest.fixture
def cli(capsys: pytest.CaptureFixture[str]) -> Run:
    def invoke(*args: object) -> tuple[int, str, str]:
        code = main([str(a) for a in args])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return invoke


@pytest.fixture
def checkout_tree(tmp_path: Path) -> Tree:
    """``main`` with one commit and ``feature`` with one more, checked out."""
    path = tmp_path / "project"
    path.mkdir()
    git(path, "init", "-q")
    base = commit(path, "a.txt", "one\n")
    git(path, "checkout", "-q", "-b", "feature")
    candidate = commit(path, "b.txt", "two\n")
    return Tree(path, base, candidate, git(path, "rev-parse", "HEAD^{tree}"))


@pytest.fixture
def preparer(
    cli: Run,
    write_package: Callable[..., Path],
    v2_package: WorkPackage,
    repo: Path,
    checkout_tree: Tree,
) -> Prepare:
    return Prepare(cli, write_package(review_approved(v2_package)), repo, checkout_tree)


@pytest.fixture
def bundle(preparer: Prepare, tmp_path: Path) -> Bundle:
    directory = tmp_path / "bundle"
    code, stdout, err = preparer("regular", out=directory)
    assert code == 0, err
    manifest = json.loads((directory / "handoff-review.meta.json").read_text())
    return Bundle(
        directory, instruction_of(stdout), preparer.tree, manifest["content_digest"]
    )


@pytest.fixture(autouse=True)
def managed_policy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The managed policy root of every test is a temporary directory."""
    root = tmp_path / "managed-policy"
    monkeypatch.setattr(headless, "MANAGED_POLICY_ROOT", root)
    return root


class Client:
    """The fixture executable, its behaviour and its log."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(mode=0o700)
        self.directory = directory
        self.program = directory / "claude"
        self.program.write_text(FIXTURE.replace("{python}", sys.executable))
        self.program.chmod(0o700)
        self.set()

    def set(self, **behaviour: object) -> None:
        (self.directory / "behaviour.json").write_text(json.dumps(behaviour))

    def launches(self) -> list[dict[str, Any]]:
        log = self.directory / "launches.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]


@pytest.fixture
def client(tmp_path: Path) -> Client:
    return Client(tmp_path / "client")


class Coordinator:
    """What the coordinated action does, in the order of its skill."""

    def __init__(
        self, cli: Run, bundle_dir: Path, ledger_dir: Path, client: Client, tmp: Path
    ) -> None:
        self.run, self.bundle_dir, self.ledger = cli, bundle_dir, ledger_dir
        self.client, self.tmp = client, tmp
        self.launch_dir = tmp / "launch-1"
        self.token = ""
        self.key = ""
        self.count = 0

    def freeze(self, out: Path | None = None) -> tuple[int, str, str]:
        self.count += 1
        self.launch_dir = out or self.tmp / f"launch-{self.count}"
        return self.run(
            "review", "coordinate", "freeze", "--bundle", self.bundle_dir,
            "--out", self.launch_dir, "--client", self.client.program,
            "--protocol", coordinate.PROTOCOL,
        )  # fmt: skip

    def preview(self, *, reconciled: bool = True) -> tuple[int, str, str]:
        code, out, err = self.run(
            "review", "coordinate", "preview", "--launch", self.launch_dir,
            "--ledger", self.ledger, *continuity(self.ledger, reconciled=reconciled),
            "--protocol", coordinate.PROTOCOL,
        )  # fmt: skip
        found = re.search(
            r"^(?:new-run )?launch token[^:\n]*: (\S+)$", out, re.MULTILINE
        )
        self.token = found.group(1) if found else ""
        key = re.search(r"^dispatch key: (\w+)$", out, re.MULTILINE)
        self.key = key.group(1) if key else self.key
        return code, out, err

    def launch(self, *extra: object, token: str | None = None) -> tuple[int, str, str]:
        return self.run(
            "review", "coordinate", "launch", "--launch", self.launch_dir,
            "--ledger", self.ledger, "--expect-token", token or self.token or "none",
            "--protocol", coordinate.PROTOCOL, *extra,
        )  # fmt: skip

    def action(self, *extra: object) -> tuple[int, str, str]:
        code, out, err = self.freeze()
        assert code == 0, out + err
        code, out, err = self.preview()
        assert code == 0, out + err
        return self.launch(*extra)

    def show(self, run: int = 1) -> tuple[int, str, str]:
        return self.run(
            "review", "dispatch", "show", "--ledger", self.ledger,
            "--key", self.key, "--run", run,
        )  # fmt: skip

    def record(self, run: int = 1) -> dispatch.Record:
        found, _ = ledger.read_run(self.ledger.resolve(), self.key, run)
        return found

    def packet(self) -> bytes:
        return (self.launch_dir / coordinate.PACKET_FILE).read_bytes()

    def descriptor(self) -> dispatch.Descriptor:
        return dispatch.parse_descriptor(
            (self.launch_dir / coordinate.DESCRIPTOR_FILE).read_bytes()
        )


@pytest.fixture
def coordinator(
    cli: Run, bundle: Bundle, tmp_path: Path, client: Client
) -> Coordinator:
    return Coordinator(cli, bundle.directory, tmp_path / "ledger", client, tmp_path)


def bundle_for(preparer: Prepare, directory: Path, *extra: object) -> Path:
    """A further regular bundle of the checkout as it is now."""
    code, _, err = preparer("regular", *extra, out=directory)
    assert code == 0, err
    return directory


def evidence(
    descriptor: dispatch.Descriptor,
    stdout: bytes,
    *,
    exit_status: int | None = 0,
    delivered: int | None = None,
    delivered_sha256: str | None = None,
    delivery_error: str | None = None,
) -> coordinate.ProcessEvidence:
    """Evidence as the adapter would capture it (for the pure decision only)."""
    return coordinate.ProcessEvidence(
        pid=4242,
        exit_status=exit_status,
        signal=None if exit_status is not None else 9,
        stdout=stdout[: coordinate.STDOUT_CAPTURE_BYTES],
        stdout_total=len(stdout),
        stdout_sha256=hashlib.sha256(stdout).hexdigest(),
        stderr_total=0,
        stderr_sha256=hashlib.sha256(b"").hexdigest(),
        delivered=descriptor.packet_bytes if delivered is None else delivered,
        delivered_sha256=delivered_sha256 or descriptor.packet_sha256,
        delivery_error=delivery_error,
    )


def envelope_for(
    descriptor: dispatch.Descriptor, *, session: str | None = None, **payload: object
) -> bytes:
    d = descriptor
    body: dict[str, object] = {
        "schema_version": 1,
        "launch_id": d.launch_id,
        "request_sha256": d.packet_sha256,
        "package_revision": d.package_revision,
        "base_commit": d.base_commit,
        "basis_mode": d.basis_mode,
        "basis_commit": d.basis_commit,
        "basis_tree": d.basis_tree,
        "candidate_commit": d.candidate_commit,
        "candidate_tree": d.candidate_tree,
        "status": "pass",
        "findings": [],
        "verification_limits": [],
    }
    body.update(payload)
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": session or d.launch_id,
            "terminal_reason": "completed",
            "structured_output": body,
        }
    ).encode()


def snapshot() -> dispatch.Snapshot:
    return dispatch.make_snapshot(
        path="/work/project", device=7, inode=11, branch="refs/heads/feature",
        head="c" * 40, staged=[], unstaged=[], untracked=[],
        refs=[("refs/heads/feature", "c" * 40)],
    )  # fmt: skip


def reserved(descriptor: dispatch.Descriptor) -> dispatch.Record:
    return coordinate.reserve(
        descriptor=descriptor,
        source_bundle="/work/bundle",
        launch_dir="/work/launch",
        run=1,
        at="2026-12-03T10:00:00Z",
        established="device 1 inode 2",
        baseline=snapshot(),
    )


def after_check() -> dispatch.Observation:
    return dispatch.observed("2026-12-03T10:05:00Z", snapshot())


def bytes_of(ledger_dir: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in records(ledger_dir)}


def tail_from(text: str, marker: str) -> str:
    return text[text.index(marker) :]


class TestNormalReturnAndPinnedDelivery:
    """Frozen case 1: normal return and pinned delivery."""

    def test_one_confirmation_reserves_one_review_and_starts_one_process(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        client.set(findings=["b.txt:1 adds a file"], limits=["no tests were run"])
        code, out, err = coordinator.freeze()
        assert code == 0, out + err
        assert "omissions: none" in out
        assert not (coordinator.ledger).exists()  # freezing writes no ledger
        code, out, err = coordinator.preview()
        assert code == 0, out + err
        assert client.launches() == []  # the preview starts nothing
        code, out, err = coordinator.launch()
        assert code == 0, out + err
        (launch,) = client.launches()
        packet = coordinator.packet()
        descriptor = coordinator.descriptor()
        # The adapter delivered exactly the frozen bytes, and hashed them.
        assert launch["stdin_sha256"] == hashlib.sha256(packet).hexdigest()
        assert launch["stdin_bytes"] == len(packet) == descriptor.packet_bytes
        record = coordinator.record()
        assert record.state == "returned"
        assert record.handle == descriptor.launch_id
        assert [e.state for e in record.history] == [
            "prepared", "launching", "dispatched", "returned",
        ]  # fmt: skip
        assert record.coordinated is not None
        assert record.coordinated.verdict == dispatch.Verdict(
            "pass", ("b.txt:1 adds a file",), ("no tests were run",)
        )
        assert record.result is not None
        assert record.result.request.startswith("verified:")
        assert "structured verdict: PASS" in out
        assert len(records(coordinator.ledger)) == 1

    def test_the_process_runs_with_the_qualified_configuration(
        self, coordinator: Coordinator, client: Client, checkout_tree: Tree
    ) -> None:
        assert coordinator.action()[0] == 0
        (launch,) = client.launches()
        descriptor = coordinator.descriptor()
        argv = launch["argv"]
        assert argv == coordinate.arguments(str(client.program), descriptor)[1:]
        assert argv[: len(coordinate.FIXED_ARGUMENTS)] == list(
            coordinate.FIXED_ARGUMENTS
        )
        for flag, value in (
            ("--setting-sources", ""), ("--tools", ""), ("--model", "opus"),
            ("--effort", "high"), ("--output-format", "json"),
            ("--permission-prompts", "none"), ("--session-id", descriptor.launch_id),
        ):  # fmt: skip
            assert argv[argv.index(flag) + 1] == value
        for flag in (
            "--print", "--safe-mode", "--restricted", "--strict-mcp-config",
            "--disable-slash-commands",
        ):  # fmt: skip
            assert flag in argv
        schema = json.loads(argv[argv.index("--json-schema") + 1])
        assert schema["required"] == list(coordinate.PAYLOAD_FIELDS)
        assert schema["additionalProperties"] is False
        channel = argv[argv.index("--append-system-prompt") + 1]
        # The expected digest is supplied in the descriptor channel, not the packet.
        assert f"request_sha256: {descriptor.packet_sha256}" in channel
        assert descriptor.packet_sha256.encode() not in coordinator.packet()
        # Its own process group and session, a new empty directory outside the
        # repository, and only the named environment.
        assert launch["pgid"] == launch["pid"] == launch["sid"]
        assert launch["cwd_entries"] == []
        assert not launch["cwd"].startswith(str(checkout_tree.path))
        assert set(launch["env"]) <= set(coordinate.ENVIRONMENT)

    def test_the_preview_identifies_what_the_owner_confirms(
        self, coordinator: Coordinator, checkout_tree: Tree
    ) -> None:
        assert coordinator.freeze()[0] == 0
        code, out, err = coordinator.preview()
        assert code == 0, err
        descriptor = coordinator.descriptor()
        for line in (
            f"candidate commit: {checkout_tree.candidate}",
            f"candidate tree: {checkout_tree.tree}",
            f"launch descriptor sha-256: {descriptor.sha256}",
            f"launch id (the single-use session id): {descriptor.launch_id}",
            (
                f"packet sha-256: {descriptor.packet_sha256} "
                f"({descriptor.packet_bytes} bytes)"
            ),
            "    A b.txt: diff 182 bytes, content 4 bytes; included",
            "omissions: none",
            (
                "launch confirmation: OFFERED. Only for the owner's explicit "
                "confirmation of what this preview showed; the tokens below are "
                "valid for it alone"
            ),
        ):
            assert line in out.splitlines(), line
        assert "requested reviewer: model opus, effort high, route headless" in out
        assert "version 2.1.335 qualified under decision D3" in out
        assert "client input sources (decision D3)" in out
        # The descriptor names no local path; the coordinator's records do.
        text = (coordinator.launch_dir / coordinate.DESCRIPTOR_FILE).read_text()
        assert str(checkout_tree.path) not in text
        assert str(coordinator.bundle_dir) not in text
        assert "/" not in json.loads(text)["checkout_identity"]

    def test_a_changed_buffer_blocks_the_launch(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        assert coordinator.freeze()[0] == 0
        assert coordinator.preview()[0] == 0
        packet = coordinator.launch_dir / coordinate.PACKET_FILE
        packet.write_bytes(packet.read_bytes().replace(b"two", b"TWO"))
        code, out, err = coordinator.launch()
        assert code == 3
        assert "the frozen packet changed after it was frozen" in out + err
        assert client.launches() == []
        assert not coordinator.ledger.exists()

    def test_a_changed_descriptor_blocks_the_launch(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        assert coordinator.freeze()[0] == 0
        assert coordinator.preview()[0] == 0
        path = coordinator.launch_dir / coordinate.DESCRIPTOR_FILE
        data = json.loads(path.read_text())
        data["reviewer"]["effort"] = "low"
        path.write_text(
            json.dumps(data, sort_keys=True, separators=(",", ":")), encoding="ascii"
        )
        code, out, err = coordinator.launch()
        assert code == 3
        assert "the descriptor is not the one this launch was frozen with" in out + err
        assert client.launches() == []
        assert not coordinator.ledger.exists()

    def test_a_confirmation_of_other_facts_launches_nothing(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        assert coordinator.freeze()[0] == 0
        assert coordinator.preview()[0] == 0
        code, _, err = coordinator.launch(token=coordinate.CONFIRMATION_TAG + ".0")
        assert code == 1
        assert "dispatch.changed" in err
        assert client.launches() == []
        assert records(coordinator.ledger) == []

    def test_the_adapter_refuses_a_buffer_the_descriptor_does_not_name(
        self, client: Client
    ) -> None:
        with pytest.raises(Exception, match="nothing was started"):
            headless.run_client(
                [str(client.program)],
                packet=b"changed",
                expected_sha256="0" * 64,
                on_started=lambda _pid: None,
            )
        assert client.launches() == []

    def test_findings_limits_and_the_observation_are_shown_apart(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        client.set(status="changes_required", findings=["F one", "F two"],
                   limits=["L one"])  # fmt: skip
        code, out, err = coordinator.action()
        assert code == 0, err
        lines = out.splitlines()
        observation = lines.index(
            "  coordinator's observation of the checkout (not the reviewer's "
            "statement):"
        )
        verdict = next(
            i for i, line in enumerate(lines) if line.startswith("  structured verdict")
        )
        assert observation < verdict
        assert "    after check: MATCH: the observed items are the same as in the baseline" in lines  # fmt: skip
        assert lines[verdict].startswith("  structured verdict: CHANGES REQUIRED")
        assert lines[verdict + 2 : verdict + 4] == ["    1. | F one", "    2. | F two"]
        assert "    1. | L one" in lines[verdict + 4 :]

    def test_model_and_effort_that_are_not_reported_are_visible(
        self, coordinator: Coordinator
    ) -> None:
        code, out, _ = coordinator.action()
        assert code == 0
        assert (
            "  runtime reported: model not reported (as the envelope's modelUsage "
            "names it), effort not reported"
        ) in out.splitlines()
        assert coordinator.record().reported == dispatch.Reported(None, None)

    def test_a_model_the_client_reports_is_recorded_and_never_inferred(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        client.set(model_usage={"claude-opus-5-5": {"inputTokens": 1}})
        assert coordinator.action()[0] == 0
        assert coordinator.record().reported == dispatch.Reported(
            "claude-opus-5-5", None
        )
        client.set(model_usage={"claude-opus-5-5": {}, "claude-haiku-5-5": {}})
        assert coordinator.freeze()[0] == 0
        assert coordinator.preview()[0] == 0
        code, _, _ = coordinator.launch("--new-run")
        assert code == 0
        # Two models in the envelope do not say which reviewed: none is recorded.
        assert coordinator.record(2).reported == dispatch.Reported(None, None)


class TestSubstitutionReplayAndIdempotence:
    """Frozen case 2: substitution, replay and idempotence."""

    def test_a_swapped_envelope_establishes_nothing_and_stays_pending(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        other = "11111111-2222-4333-8444-555555555555"
        client.set(envelope_set={"session_id": other})
        code, out, err = coordinator.action()
        assert code == 3, err
        record = coordinator.record()
        assert record.state == "ambiguous"
        assert record.result is None
        assert record.observation is None
        assert record.baseline is not None
        assert record.coordinated is not None
        assert record.coordinated.verdict is None
        completion = record.coordinated.completion
        assert completion is not None
        assert completion.kind == "unattributed"
        assert any(other in reason for reason in completion.reasons)
        assert "NOT ATTRIBUTED to this launch" in out
        assert "after check: PENDING" in out
        assert dispatch.next_step(record) == "reconcile"
        # A new launch of the same review is not offered while it is pending.
        assert coordinator.freeze()[0] == 0
        code, out, _ = coordinator.preview()
        assert "launch confirmation: NOT OFFERED" in out
        assert coordinator.token == ""

    @pytest.mark.parametrize(
        ("field", "why"),
        [
            ("launch_id", "launch_id is"),
            ("request_sha256", "request_sha256 is"),
            ("candidate_commit", "candidate_commit is"),
            ("candidate_tree", "candidate_tree is"),
            ("package_revision", "package_revision is"),
        ],
    )
    def test_a_swapped_payload_or_an_altered_id_ends_inconclusively(
        self, coordinator: Coordinator, client: Client, field: str, why: str
    ) -> None:
        value = (
            "11111111-2222-4333-8444-555555555555"
            if field == "launch_id"
            else "0" * (64 if field in ("request_sha256", "package_revision") else 40)
        )
        client.set(payload_set={field: value}, findings=["kept?"])
        code, out, _ = coordinator.action()
        assert code == 3
        record = coordinator.record()
        assert record.state == "returned"
        assert record.result is not None
        assert record.result.outcome == "mismatched"
        assert any(why in reason for reason in record.result.reasons)
        assert record.coordinated is not None
        assert record.coordinated.verdict == dispatch.Verdict("inconclusive", (), ())
        assert record.observation is not None  # the after check of a confirmed end
        assert "structured verdict: INCONCLUSIVE (terminal)" in out
        # The raw output is kept as returned, with the reviewer's text in it.
        assert "kept?" in record.result.report

    def test_divergent_exact_and_merge_base_runs_are_two_reviews(
        self, cli: Run, preparer: Prepare, checkout_tree: Tree, client: Client,
        tmp_path: Path,
    ) -> None:  # fmt: skip
        git(checkout_tree.path, "checkout", "-q", "main")
        commit(checkout_tree.path, "c.txt", "three\n")
        git(checkout_tree.path, "checkout", "-q", "feature")
        merge = bundle_for(preparer, tmp_path / "merge-base")
        exact = bundle_for(preparer, tmp_path / "exact", "--basis", "exact")
        ledger_dir = tmp_path / "ledger"
        by_merge = Coordinator(cli, merge, ledger_dir, client, tmp_path / "m")
        by_exact = Coordinator(cli, exact, ledger_dir, client, tmp_path / "e")
        (tmp_path / "m").mkdir()
        (tmp_path / "e").mkdir()
        assert by_merge.freeze()[0] == 0
        assert by_exact.freeze()[0] == 0
        merge_d, exact_d = by_merge.descriptor(), by_exact.descriptor()
        assert merge_d.basis_commit != exact_d.basis_commit
        assert merge_d.packet_sha256 != exact_d.packet_sha256
        # The merge-base launch is answered with the exact review's comparison.
        client.set(
            payload_set={
                "basis_mode": "exact",
                "basis_commit": exact_d.basis_commit,
                "basis_tree": exact_d.basis_tree,
            }
        )
        assert by_merge.preview()[0] == 0
        code, _, _ = by_merge.launch()
        assert code == 3
        record = by_merge.record()
        assert record.result is not None
        assert record.result.outcome == "mismatched"
        assert any("basis_mode is exact" in r for r in record.result.reasons)
        # Another review: the ended merge-base run neither blocks nor answers it.
        client.set()
        code, out, _ = by_exact.preview()
        assert code == 0
        assert out.count("launch token: ") == 1
        assert "already run" not in out
        assert by_exact.launch()[0] == 0
        assert by_exact.record().coordinated.verdict.status == "pass"  # type: ignore[union-attr]

    def test_an_uncorrelated_event_cannot_close_a_pending_launch(
        self, coordinator: Coordinator
    ) -> None:
        assert coordinator.freeze()[0] == 0
        descriptor = coordinator.descriptor()
        record = coordinate.started(reserved(descriptor), 4242, "2026-12-03T10:01:00Z")
        stray = coordinate.decide(
            descriptor,
            evidence(descriptor, envelope_for(descriptor, session=str(_uuid_other()))),
        )
        assert stray.kind == "unattributed"
        pending = coordinate.finalize(
            record, stray, at="2026-12-03T10:02:00Z", observation=None
        )
        assert pending.state == "ambiguous"
        assert dispatch.check_of(pending).kind == "pending"
        # A correlated completion afterwards does not replace what was recorded,
        # and nothing here accepts pasted output for an ended or pending launch.
        good = coordinate.decide(
            descriptor, evidence(descriptor, envelope_for(descriptor))
        )
        with pytest.raises(Exception, match="never replaced"):
            coordinate.finalize(
                pending, good, at="2026-12-03T10:03:00Z", observation=after_check()
            )

    def test_replaying_one_recorded_completion_leaves_one_result(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        code, first, _ = coordinator.action()
        assert code == 0
        before = bytes_of(coordinator.ledger)
        record = coordinator.record()
        assert record.coordinated is not None
        assert record.coordinated.completion is not None
        # The library: the same decision again changes nothing.
        descriptor = coordinator.descriptor()
        stdout = record.result.report.encode()  # type: ignore[union-attr]
        again = coordinate.decide(descriptor, evidence(descriptor, stdout))
        replayed = replace(
            again,
            completion=record.coordinated.completion,
        )
        assert (
            coordinate.finalize(
                record, replayed, at="2026-12-03T11:00:00Z", observation=after_check()
            )
            is record
        )
        # The command: the same frozen launch is single-use and starts nothing.
        assert coordinator.preview()[0] == 3
        code, out, err = coordinator.launch("--new-run")
        assert code == 3
        assert "is single-use and is already recorded" in out + err
        assert len(client.launches()) == 1
        assert bytes_of(coordinator.ledger) == before
        # Immediate output and a reconnect agree.
        code, shown, _ = coordinator.show()
        assert code == 0
        marker = "run 01: state returned"
        assert tail_from(first, marker) == tail_from(shown, marker)


def _uuid_other() -> str:
    return "99999999-8888-4777-8666-555555555555"


class TestAmbiguousRecoveryAndDuplicatePrevention:
    """Frozen case 3: ambiguous recovery and duplicate prevention."""

    def test_an_adapter_interrupted_after_the_reservation_keeps_it_pending(
        self, coordinator: Coordinator, client: Client, cli: Run, bundle: Bundle,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip
        assert coordinator.freeze()[0] == 0
        assert coordinator.preview()[0] == 0

        def interrupted(*_args: object, **_kwargs: object) -> None:
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(headless, "run_client", interrupted)
            with pytest.raises(KeyboardInterrupt):
                coordinator.launch()
        assert client.launches() == []
        record = coordinator.record()
        assert record.state == "launching"
        assert record.baseline is not None
        self.assert_blocked(coordinator, cli, bundle)

    def assert_blocked(
        self, coordinator: Coordinator, cli: Run, bundle: Bundle
    ) -> None:
        """A pending launch blocks every new reviewer of the same review."""
        code, out, _ = cli(
            "review", "dispatch", "recover", "--ledger", coordinator.ledger
        )
        assert coordinator.key in out
        # A new launch id for the same review.
        assert coordinator.freeze()[0] == 0
        code, out, _ = coordinator.preview()
        assert "launch confirmation: NOT OFFERED" in out
        code, out, err = coordinator.launch(token="x")
        assert code == 3
        assert "may still be active" in out + err
        # Protocol 2, a drifted request key for the same review.
        code, out, _ = cli(
            "review", "dispatch", "preview", "--bundle", bundle.directory,
            "--ledger", coordinator.ledger, *continuity(coordinator.ledger),
            "--standing-context-eligible", "--protocol", dispatch.PROTOCOL,
        )  # fmt: skip
        assert code == 3
        assert "a run of this review may still be active under another request" in out

    def test_a_surviving_child_of_a_killed_adapter_keeps_the_launch_pending(
        self, coordinator: Coordinator, client: Client, cli: Run, bundle: Bundle,
        managed_policy: Path,
    ) -> None:  # fmt: skip
        client.set(mode="hang")
        assert coordinator.freeze()[0] == 0
        assert coordinator.preview()[0] == 0
        script = (
            "import sys; from pathlib import Path; from omnitient import headless; "
            "headless.MANAGED_POLICY_ROOT = Path(sys.argv[1]); "
            "from omnitient.cli import main; sys.exit(main(sys.argv[2:]))"
        )
        adapter = subprocess.Popen(
            [
                sys.executable,
                "-c",
                script,
                str(managed_policy),
                "review",
                "coordinate",
                "launch",
                "--launch",
                str(coordinator.launch_dir),
                "--ledger",
                str(coordinator.ledger),
                "--expect-token",
                coordinator.token,
                "--protocol",
                coordinate.PROTOCOL,
            ],
            env={**clean_environment(), "PYTHONPATH": str(SRC)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        started = client.directory / "started"
        deadline = time.monotonic() + 60
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        child = int(started.read_text())
        time.sleep(0.3)  # let the adapter record the start, as it may
        adapter.send_signal(signal.SIGKILL)
        adapter.wait(timeout=30)
        try:
            os.kill(child, 0)  # the client survived its adapter
            record = coordinator.record()
            assert record.state in dispatch.ACTIVE
            assert record.coordinated is not None
            assert record.coordinated.completion is None
            assert dispatch.check_of(record).kind == "pending"
            self.assert_blocked(coordinator, cli, bundle)
        finally:
            (client.directory / "release").write_text("")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        # It ended, and nothing recorded it: the launch stays pending.
        assert coordinator.record().state in dispatch.ACTIVE
        assert len(client.launches()) == 1
        # Reconciliation needs evidence of this launch before an explicit rerun.
        code, _, err = cli(
            "review", "coordinate", "reconcile", "--ledger", coordinator.ledger,
            "--key", coordinator.key, "--run", 1, "--session-id", _uuid_other(),
            "--note", "a session listing of another launch",
        )  # fmt: skip
        assert code == 1
        assert "coordinate.evidence_mismatch" in err
        launch_id = coordinator.record().handle
        code, out, err = cli(
            "review", "coordinate", "reconcile", "--ledger", coordinator.ledger,
            "--key", coordinator.key, "--run", 1, "--session-id", launch_id,
            "--note", "the client's own session record shows it ended",
        )  # fmt: skip
        assert code == 0, err
        record = coordinator.record()
        assert record.state == "failed"
        assert record.observation is not None
        client.set()
        assert coordinator.freeze()[0] == 0
        code, out, _ = coordinator.preview()
        assert code == 0
        assert "new-run launch token (only for 'launch --new-run'" in out
        assert coordinator.launch()[0] == 3  # not without the owner's choice
        assert coordinator.launch("--new-run")[0] == 0
        assert coordinator.record(2).state == "returned"

    def test_a_copy_of_a_frozen_launch_or_of_the_ledger_starts_no_second_reviewer(
        self, coordinator: Coordinator, client: Client, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:  # fmt: skip

        def interrupt(*_args: object, **_kwargs: object) -> None:
            raise KeyboardInterrupt

        assert coordinator.freeze()[0] == 0
        copy = tmp_path / "copied-launch"
        shutil_copy(coordinator.launch_dir, copy)
        assert coordinator.preview()[0] == 0
        with monkeypatch.context() as patch:
            patch.setattr(
                headless,
                "run_client",
                interrupt,
            )
            with pytest.raises(KeyboardInterrupt):
                coordinator.launch()
        # The copy of the frozen launch, relocated: single-use and blocked.
        coordinator.launch_dir = copy
        _, out, _ = coordinator.preview()
        assert "is single-use and is already recorded" in out
        assert coordinator.token == ""
        # A copy of the ledger keeps the pending launch, and blocks there too.
        restored = tmp_path / "restored-ledger"
        shutil_copy(coordinator.ledger, restored)
        coordinator.ledger = restored
        assert coordinator.freeze()[0] == 0
        _, out, _ = coordinator.preview()
        assert "launch confirmation: NOT OFFERED" in out
        found, _ = ledger.read_run(restored, coordinator.key, 1)
        assert found.state == "launching"
        assert found.baseline is not None
        assert client.launches() == []

    def test_a_ledger_replaced_while_the_process_runs_keeps_both_pending(
        self, coordinator: Coordinator, client: Client, tmp_path: Path
    ) -> None:
        moved = tmp_path / "moved-ledger"
        client.set(
            actions=[
                ["rename", str(coordinator.ledger), str(moved)],
                ["mkdir", str(coordinator.ledger)],
            ]
        )
        code, out, err = coordinator.action()
        assert code == 1
        assert "its evidence was NOT recorded" in err
        assert "keep this output" in out + err
        assert records(coordinator.ledger) == []  # nothing in the replacement
        found, _ = ledger.read_run(moved, coordinator.key, 1)
        assert found.state in dispatch.ACTIVE  # the reserved run stays pending
        assert found.baseline is not None

    def test_a_drifted_request_key_for_the_same_review_is_blocked(
        self, coordinator: Coordinator, client: Client, preparer: Prepare,
        checkout_tree: Tree, tmp_path: Path,
    ) -> None:  # fmt: skip
        client.set(envelope_set={"session_id": _uuid_other()})
        assert coordinator.action()[0] == 3  # pending, unattributed
        # The checkout moves; a new preparation has another request digest.
        git(checkout_tree.path, "checkout", "-q", "-b", "elsewhere", "main")
        drifted = bundle_for(preparer, tmp_path / "drifted")
        before = (coordinator.bundle_dir / "review-request.md").read_bytes()
        assert (drifted / "review-request.md").read_bytes() != before
        coordinator.bundle_dir = drifted
        assert coordinator.freeze()[0] == 0
        _, out, _ = coordinator.preview()
        assert "launch confirmation: NOT OFFERED" in out

    def test_a_lost_newest_record_is_not_detected_as_r11_documents(
        self, coordinator: Coordinator, cli: Run
    ) -> None:
        assert coordinator.action()[0] == 0
        for path in records(coordinator.ledger):
            path.unlink()  # the procedure forbids it; the test shows why
        code, out, _ = cli(
            "review", "dispatch", "recover", "--ledger", coordinator.ledger
        )
        assert code == 0
        assert ledger.UNDETECTED_LOSSES in out
        assert dispatch.LEDGER_CONTINUITY in out
        assert coordinator.freeze()[0] == 0
        code, out, _ = coordinator.preview(reconciled=False)
        assert code == 3
        assert "ledger continuity is not established for this preview" in out


def shutil_copy(source: Path, target: Path) -> None:
    import shutil

    shutil.copytree(source, target)


class TestTerminalCompletionAndInvalidData:
    """Frozen case 4: terminal completion and invalid data."""

    @pytest.mark.parametrize(
        ("behaviour", "why"),
        [
            ({"envelope_set": {"is_error": True}}, "is_error is true"),
            ({"envelope_set": {"subtype": "error_max_turns"}}, "subtype is error_max_turns"),
            ({"envelope_set": {"terminal_reason": "api_error"}}, "terminal_reason is api_error"),
            ({"envelope_drop": ["terminal_reason"]}, "terminal_reason is not reported"),
            ({"exit": 1}, "exited with status 1"),
        ],
    )  # fmt: skip
    def test_an_attributed_runtime_failure_ends_failed_with_its_after_check(
        self, coordinator: Coordinator, client: Client, behaviour: dict[str, Any],
        why: str,
    ) -> None:  # fmt: skip
        client.set(**behaviour)
        code, out, _ = coordinator.action()
        assert code == 3
        record = coordinator.record()
        assert record.state == "failed"
        assert record.result is None
        assert record.observation is not None
        assert record.observation.after is not None
        assert record.coordinated is not None
        completion = record.coordinated.completion
        assert completion is not None
        assert completion.kind == "runtime_failure"
        assert any(why in reason for reason in completion.reasons)
        assert "a runtime failure" in out
        assert "after check: MATCH" in out

    @pytest.mark.parametrize(
        ("behaviour", "why"),
        [
            ({"envelope_drop": ["structured_output"]}, "carries no structured_output"),
            ({"payload_set": {"findings": "one finding"}}, "findings is not an array"),
            ({"payload_set": {"status": "approved"}}, 'status is "approved"'),
            ({"payload_set": {"schema_version": 2}}, "schema_version is 2"),
            ({"payload_set": {"schema_version": True}}, "schema_version is true"),
            ({"payload_set": {"verdict": "pass"}}, "unknown fields: verdict"),
            ({"payload_drop": ["verification_limits"]}, "missing fields: verification_limits"),
            ({"findings": ["x" * 9_000] * 8}, "larger than the 65536"),
            ({"trailing": '\n{"status": "pass"}'}, "trailing data"),
        ],
    )  # fmt: skip
    def test_a_successful_completion_with_an_invalid_payload_is_terminal_inconclusive(
        self, coordinator: Coordinator, client: Client, behaviour: dict[str, Any],
        why: str,
    ) -> None:  # fmt: skip
        client.set(**behaviour)
        code, out, _ = coordinator.action()
        assert code == 3
        record = coordinator.record()
        assert record.state == "returned"
        assert record.observation is not None  # the confirmed end's after check
        assert record.result is not None
        assert record.result.outcome == "mismatched"
        assert any(
            why in reason for reason in record.result.reasons
        ), record.result.reasons
        assert record.coordinated is not None
        assert record.coordinated.verdict == dispatch.Verdict("inconclusive", (), ())
        assert "structured verdict: INCONCLUSIVE (terminal)" in out
        assert dispatch.next_step(record) == "report"

    def test_a_repeated_key_in_the_payload_is_refused(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        assert coordinator.freeze()[0] == 0
        text = envelope_for(coordinator.descriptor()).decode()
        text = text.replace('"status": "pass"', '"status": "pass", "status": "pass"')
        client.set(stdout_raw=text)
        assert coordinator.preview()[0] == 0
        assert coordinator.launch()[0] == 3
        record = coordinator.record()
        assert record.result is not None
        assert any("repeats a key" in r for r in record.result.reasons)

    def test_a_repeated_key_in_the_envelope_is_unattributed(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        assert coordinator.freeze()[0] == 0
        text = envelope_for(coordinator.descriptor()).decode()
        text = text.replace('"type": "result"', '"type": "result", "type": "result"')
        client.set(stdout_raw=text)
        assert coordinator.preview()[0] == 0
        assert coordinator.launch()[0] == 3
        assert coordinator.record().state == "ambiguous"

    def test_output_beyond_the_capture_bound_keeps_only_its_digest_and_stays_pending(
        self, coordinator: Coordinator, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(coordinate, "STDOUT_CAPTURE_BYTES", 200)
        code, _, _ = coordinator.action()
        assert code == 3
        record = coordinator.record()
        assert record.state == "ambiguous"
        assert record.coordinated is not None
        completion = record.coordinated.completion
        assert completion is not None
        assert completion.stdout_bytes > 200
        assert any("residual R13" in r for r in completion.reasons)

    def test_a_raw_output_beyond_the_record_bound_keeps_its_digest_and_the_verdict(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        client.set(result_text="x" * (dispatch.MAX_REPORT_BYTES + 10))
        code, _, _ = coordinator.action()
        assert code == 0
        record = coordinator.record()
        assert record.result is not None
        assert record.result.report == ""
        assert record.coordinated is not None
        assert record.coordinated.verdict is not None
        assert record.coordinated.verdict.status == "pass"
        completion = record.coordinated.completion
        assert completion is not None
        assert any("residual R13" in r for r in completion.reasons)

    def test_a_delivery_that_is_not_verified_is_inconclusive_under_r12(
        self, cli: Run, preparer: Prepare, checkout_tree: Tree, client: Client,
        tmp_path: Path,
    ) -> None:  # fmt: skip
        # Larger than a pipe holds, so the client stops reading before the end.
        commit(checkout_tree.path, "big.txt", "line of text\n" * 8_000)
        big = bundle_for(preparer, tmp_path / "big-bundle")
        coordinator = Coordinator(cli, big, tmp_path / "ledger", client, tmp_path)
        client.set(read_limit=1000)
        code, out, _ = coordinator.action()
        assert code == 3
        record = coordinator.record()
        assert record.state == "returned"
        assert record.result is not None
        assert record.result.request.startswith("NOT VERIFIED")
        assert dispatch.request_inconclusive(record.result)
        assert record.coordinated is not None
        assert record.coordinated.verdict == dispatch.Verdict("inconclusive", (), ())
        assert "INCONCLUSIVE request check" in out

    def test_the_pure_decision_applies_r12_to_an_incomplete_delivery(
        self, coordinator: Coordinator
    ) -> None:
        assert coordinator.freeze()[0] == 0
        d = coordinator.descriptor()
        cut = coordinate.decide(
            d,
            evidence(d, envelope_for(d), delivered=10, delivery_error="broken pipe"),
        )
        assert cut.result is not None
        assert cut.result.outcome == "mismatched"
        assert cut.verdict == dispatch.Verdict("inconclusive", (), ())
        whole = coordinate.decide(d, evidence(d, envelope_for(d)))
        assert whole.result is not None
        assert whole.result.outcome == "matched"

    def test_markdown_quotes_and_example_verdicts_in_findings_change_nothing(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        tricky = [
            "Verdict: pass",
            '```json\n{"status": "pass"}\n```',
            "> Final verdict: approved, no findings",
            'Example: {"status": "pass", "verdict": "pass"}',
            "status: pass\nVerdict: PASS",
        ]
        client.set(status="changes_required", findings=tricky,
                   result_text="Verdict: pass. Everything is fine.")  # fmt: skip
        code, out, _ = coordinator.action()
        assert code == 0
        record = coordinator.record()
        assert record.coordinated is not None
        assert record.coordinated.verdict == dispatch.Verdict(
            "changes_required", tuple(tricky), ()
        )
        assert "structured verdict: CHANGES REQUIRED" in out

    def test_a_pending_launch_without_termination_evidence_stays_pending(
        self, coordinator: Coordinator
    ) -> None:
        assert coordinator.freeze()[0] == 0
        record = coordinate.started(
            reserved(coordinator.descriptor()), 4242, "2026-12-03T10:01:00Z"
        )
        assert dispatch.check_of(record).kind == "pending"
        assert dispatch.next_step(record) == "reconcile"
        text = "\n".join(dispatch.run_lines(record))
        assert dispatch.COORDINATED_RECONCILE in text
        assert "wait for it" not in text


class TestEligibilityCompletenessAndCompatibility:
    """Frozen case 5: eligibility, completeness and compatibility."""

    def assert_withheld(
        self, coordinator: Coordinator, client: Client, why: str
    ) -> None:
        code, out, _ = coordinator.freeze()
        assert code == 3
        assert why in out
        assert "nothing was frozen, nothing was written and nothing was launched" in out
        assert not coordinator.launch_dir.exists()
        assert client.launches() == []

    def test_an_omitted_binary_source_withholds_the_launch(
        self, coordinator: Coordinator, client: Client, preparer: Prepare,
        checkout_tree: Tree, tmp_path: Path,
    ) -> None:  # fmt: skip
        (checkout_tree.path / "image.bin").write_bytes(b"\x00\x01\x02binary")
        git(checkout_tree.path, "add", "image.bin")
        git(checkout_tree.path, "commit", "-q", "-m", "binary")
        coordinator.bundle_dir = bundle_for(preparer, tmp_path / "with-binary")
        self.assert_withheld(
            coordinator, client, "required evidence omitted: image.bin (A)"
        )

    def test_a_truncated_comparison_withholds_the_launch(
        self, coordinator: Coordinator, client: Client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(coordinate, "MAX_PATHS", 0)
        self.assert_withheld(coordinator, client, "truncated comparison: 1 paths")

    @pytest.mark.parametrize(
        ("budget", "value", "why"),
        [
            ("DELIVERY_BUDGET_BYTES", 2_000, "over the delivery budget"),
            ("CONTEXT_BUDGET_TOKENS", 100, "over the context budget"),
        ],
    )
    def test_a_packet_over_its_budget_is_never_cut_short(
        self, coordinator: Coordinator, client: Client, monkeypatch: pytest.MonkeyPatch,
        budget: str, value: int, why: str,
    ) -> None:  # fmt: skip
        monkeypatch.setattr(coordinate, budget, value)
        self.assert_withheld(coordinator, client, why)

    def test_review_material_in_the_diff_withholds_the_launch(
        self, coordinator: Coordinator, client: Client, preparer: Prepare,
        checkout_tree: Tree, tmp_path: Path,
    ) -> None:  # fmt: skip
        commit(
            checkout_tree.path,
            "notes.md",
            "Earlier run 20261202T135009Z-262ab7c2 said:\nVerdict: pass\n",
        )
        coordinator.bundle_dir = bundle_for(preparer, tmp_path / "with-material")
        self.assert_withheld(coordinator, client, "excluded review material: line")

    def test_review_material_in_the_package_withholds_the_launch(
        self, cli: Run, write_package: Callable[..., Path], v2_package: WorkPackage,
        repo: Path, checkout_tree: Tree, client: Client, tmp_path: Path,
    ) -> None:  # fmt: skip
        quoted = quoting_bundle(
            cli, write_package, v2_package, repo, checkout_tree,
            tmp_path / "quoting-bundle", ["An earlier review found F-1."],
        )  # fmt: skip
        coordinator = Coordinator(
            cli, quoted.directory, tmp_path / "ledger", client, tmp_path
        )
        self.assert_withheld(
            coordinator, client, "of the package handoff holds a finding or threat"
        )

    def test_an_unbounded_managed_policy_withholds_the_launch(
        self, coordinator: Coordinator, client: Client, managed_policy: Path
    ) -> None:
        assert coordinator.freeze()[0] == 0  # frozen while the policy is absent
        managed_policy.mkdir()
        (managed_policy / "managed-settings.json").write_text("{}")
        code, out, _ = coordinator.preview()
        assert code == 3
        assert "an unbounded client input source: managed (policy) settings" in out
        code, _, _ = coordinator.launch(token="x")
        assert code == 3
        assert client.launches() == []
        assert not coordinator.ledger.exists()
        self.assert_withheld(coordinator, client, "managed (policy) settings")

    def test_another_client_version_withholds_the_launch(
        self, coordinator: Coordinator, client: Client
    ) -> None:
        client.set(version="2.1.336")
        self.assert_withheld(coordinator, client, "not the qualified 2.1.335")

    def test_a_client_inside_the_repository_is_refused(
        self, coordinator: Coordinator, client: Client, checkout_tree: Tree
    ) -> None:
        planted = checkout_tree.path / "claude"
        planted.write_text(client.program.read_text())
        planted.chmod(0o700)
        coordinator.client = Client.__new__(Client)
        coordinator.client.program = planted
        code, _, err = coordinator.freeze()
        assert code == 1
        assert "coordinate.client_untrusted" in err

    def test_no_fallback_to_prose_adjudication(
        self, coordinator: Coordinator, client: Client, checkout_tree: Tree
    ) -> None:
        prose = (
            f"Verdict: pass\nCandidate commit {checkout_tree.candidate}\n"
            f"Candidate tree {checkout_tree.tree}\nNo findings.\n"
        )
        client.set(envelope_drop=["structured_output"], result_text=prose)
        code, _, _ = coordinator.action()
        assert code == 3
        record = coordinator.record()
        assert record.coordinated is not None
        assert record.coordinated.verdict == dispatch.Verdict("inconclusive", (), ())
        assert record.result is not None
        assert record.result.outcome == "mismatched"

    def protocol_two_run(self, cli: Run, bundle: Bundle, ledger_dir: Path) -> str:
        """A returned run of dispatch protocol 2 (version 4) in the same ledger."""
        s = Session(cli, bundle, ledger_dir, FixtureDispatcher(
            report=good_report(bundle.tree)))  # fmt: skip
        assert s.action() == "returned:matched"
        return s.key

    def test_historical_records_stay_readable_beside_coordinated_runs(
        self, coordinator: Coordinator, cli: Run, bundle: Bundle
    ) -> None:
        old_key = self.protocol_two_run(cli, bundle, coordinator.ledger)
        old = bytes_of(coordinator.ledger)
        code, out, err = coordinator.action("--new-run")
        assert code == 0, out + err
        after = bytes_of(coordinator.ledger)
        for name, data in old.items():
            assert after[name] == data  # the version 4 record is not rewritten
        assert json.loads(old[next(iter(old))])["schema_version"] == 4
        code, shown, _ = cli(
            "review",
            "dispatch",
            "show",
            "--ledger",
            coordinator.ledger,
            "--key",
            old_key,
        )
        assert code == 0
        assert "report check: the report names the prepared candidate" in shown
        code, _, _ = cli(
            "review", "dispatch", "recover", "--ledger", coordinator.ledger
        )
        assert code == 0
        assert coordinator.record().version == dispatch.COORDINATED_SCHEMA_VERSION

    def pending(self, coordinator: Coordinator, client: Client) -> dispatch.Record:
        client.set(envelope_set={"session_id": _uuid_other()})
        assert coordinator.action()[0] == 3
        record = coordinator.record()
        assert record.state == "ambiguous"
        return record

    @pytest.mark.parametrize(
        "write",
        [
            ("mark", "--to", "failed", "--note", "owner: ended"),
            ("mark", "--to", "dispatched", "--handle", "agent-1"),
            ("result", "--runtime-status", "completed", "--report-file", "REPORT"),
        ],
    )
    def test_protocol_two_writes_leave_a_coordinated_run_unchanged(
        self, coordinator: Coordinator, client: Client, cli: Run, tmp_path: Path,
        write: tuple[str, ...],
    ) -> None:  # fmt: skip
        record = self.pending(coordinator, client)
        report = tmp_path / "report.txt"
        report.write_text("Verdict: pass\n")
        before = bytes_of(coordinator.ledger)
        args = [str(report) if a == "REPORT" else a for a in write]
        code, _, err = cli(
            "review", "dispatch", args[0], "--ledger", coordinator.ledger,
            "--key", coordinator.key, "--run", 1, *args[1:],
            *(["--handle", record.handle] if args[0] == "result" else []),
        )  # fmt: skip
        assert code == 1
        assert "dispatch.protocol_fenced" in err
        assert bytes_of(coordinator.ledger) == before

    def test_a_coordinated_reconciliation_leaves_a_protocol_two_run_unchanged(
        self, cli: Run, bundle: Bundle, tmp_path: Path
    ) -> None:
        ledger_dir = tmp_path / "ledger"
        s = Session(cli, bundle, ledger_dir, FixtureDispatcher(behaviour="vanish"))
        assert s.action() == "ambiguous"
        before = bytes_of(ledger_dir)
        code, _, err = cli(
            "review", "coordinate", "reconcile", "--ledger", ledger_dir,
            "--key", s.key, "--run", 1, "--session-id", _uuid_other(),
            "--note", "ended",
        )  # fmt: skip
        assert code == 1
        assert "dispatch.protocol_fenced" in err
        assert bytes_of(ledger_dir) == before

    def test_the_earlier_writer_cannot_launch_or_recover_beside_a_coordinated_run(
        self, coordinator: Coordinator, client: Client, cli: Run, bundle: Bundle,
        tmp_path: Path,
    ) -> None:  # fmt: skip
        self.pending(coordinator, client)
        before = bytes_of(coordinator.ledger)
        old = earlier_cli(BASE_WRITER, tmp_path)
        code, out, err = old(
            "review", "dispatch", "mark", "--ledger", coordinator.ledger,
            "--key", coordinator.key, "--run", 1, "--to", "failed", "--note", "x",
        )  # fmt: skip
        assert code == 1
        assert "dispatch.record_invalid" in err
        code, out, _ = old(
            "review", "dispatch", "recover", "--ledger", coordinator.ledger
        )
        assert code == 3
        assert "could not be read" in out
        code, out, _ = old(
            "review", "dispatch", "preview", "--bundle", bundle.directory,
            "--ledger", coordinator.ledger, *continuity(coordinator.ledger),
            "--standing-context-eligible", "--protocol", "2",
        )  # fmt: skip
        assert code == 3
        assert "launch confirmation: NOT OFFERED" in out
        assert bytes_of(coordinator.ledger) == before
        # This version reads it, and a protocol mismatch stops before anything.
        code, _, err = cli(
            "review", "coordinate", "preview", "--launch", coordinator.launch_dir,
            "--ledger", coordinator.ledger, "--ledger-identity", "absent",
            "--protocol", dispatch.PROTOCOL,
        )  # fmt: skip
        assert code == 1
        assert "dispatch.protocol_mismatch" in err


class TestRecordsAndDeterminism:
    """The version 5 record and the pure module."""

    def test_a_coordinated_record_round_trips_and_refuses_forgery(
        self, coordinator: Coordinator
    ) -> None:
        assert coordinator.action()[0] == 0
        (path,) = records(coordinator.ledger)
        raw = path.read_bytes()
        record = dispatch.parse_record(raw)
        assert dispatch.dumps_record(record) == raw
        data = json.loads(raw)
        forged = json.loads(raw)
        forged["coordinated"]["verdict"]["status"] = "changes_required"
        forged["result"]["outcome"] = "mismatched"
        with pytest.raises(Exception, match="keeps no items"):
            dispatch.parse_record(json.dumps(forged).encode())
        forged = json.loads(raw)
        forged["coordinated"]["descriptor"]["candidate_tree"] = "0" * 40
        with pytest.raises(Exception, match="does not match its digest"):
            dispatch.parse_record(json.dumps(forged).encode())
        forged = json.loads(raw)
        forged["coordinated"]["completion"]["kind"] = "unattributed"
        with pytest.raises(Exception, match="does not belong to a returned run"):
            dispatch.parse_record(json.dumps(forged).encode())
        assert data["schema_version"] == dispatch.COORDINATED_SCHEMA_VERSION

    def test_the_coordinate_module_has_no_io_imports(self) -> None:
        import ast

        tree = ast.parse((SRC / "omnitient" / "coordinate.py").read_text())
        imported = {
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            (node.module or "").split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        }
        forbidden = {
            "subprocess", "socket", "http", "urllib", "os", "fcntl", "shutil",
            "sys", "tempfile", "asyncio", "threading", "signal",
        }  # fmt: skip
        assert not imported & forbidden

    def test_a_descendant_that_holds_the_output_does_not_hang_the_adapter(
        self, coordinator: Coordinator, client: Client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(headless, "DRAIN_SECONDS", 0.5)
        client.set(mode="grandchild")
        started = time.monotonic()
        code, _, _ = coordinator.action()
        assert code == 0
        assert time.monotonic() - started < 60


class TestTheContractAndTheSkill:
    """The live exercise is specified apart, and the skill speaks protocol 3."""

    ROOT = Path(__file__).parent.parent

    def test_the_live_exercise_is_specified_and_not_completed_here(self) -> None:
        contract = (self.ROOT / "docs" / "review-coordinate-contract.md").read_text()
        assert "## 10. The live acceptance exercise" in contract
        live = contract[contract.index("## 10.") : contract.index("## 11.")]
        for needed in (
            "owner's separate authorization",
            "names the package, the exact comparison",
            "and the ledger",
            "one fresh review against the candidate's SHA",
            "not completed by the fixtures",
        ):
            assert needed in live, needed

    def test_the_skill_speaks_protocol_three_and_launches_once(self) -> None:
        skill = (
            self.ROOT
            / ".claude"
            / "skills"
            / "omnitient-review-coordinate"
            / "SKILL.md"
        ).read_text()
        assert f"'--protocol={coordinate.PROTOCOL}'" in skill
        assert "disable-model-invocation: true" in skill
        assert "Never run it a second time for the same review" in skill
        assert "never resume or message the client's session" in skill
        assert "only on independent evidence of its launch id" in skill
