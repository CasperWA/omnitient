# SPDX-FileCopyrightText: 2026 Casper Welzel Andersen
# SPDX-FileCopyrightText: 2026 SINTEF Ocean AS
#
# SPDX-License-Identifier: MIT

"""Read-only Git resolution for review preparation (docs/review-handoff-contract.md).

This is the only module that starts another program. It asks Git a handful of
read-only questions about one explicitly named local repository and returns
full object ids; it never fetches, never writes to the repository and never
runs a hook, a pager or a configured helper that these questions could reach.

The hardening is deliberate and limited. The Git program is looked up only in
absolute ``PATH`` entries outside the repository, and only a program whose own
location (the entry, the program and every directory above them) only the owner
and root can change is used. Global and system configuration are switched off,
replacement refs cannot change what an id means, optional locks and lazy
fetching are off, every transport is refused, by ``GIT_ALLOW_PROTOCOL`` as well
as ``protocol.allow``, so that a missing object is never fetched, even by a Git
too old to know ``GIT_NO_LAZY_FETCH`` and whatever the repository's own
``protocol.<name>.allow`` says, and the verbs are a fixed allowlist of
``version``, ``rev-parse``, ``symbolic-ref``, ``merge-base`` and
``for-each-ref``, plus ``status`` and ``check-ref-format`` for the commit mode of
``omnitient start`` (docs/start-contract.md), and ``config --local --list`` and
``ls-files --stage`` for the snapshot of a review dispatch, and ``diff-tree`` and
``cat-file`` for the change evidence of a coordinated review packet
(docs/review-coordinate-contract.md): they compare two commits' trees and read
blobs, with external diff programs and text conversion switched off, so they
start no configured helper and never look at the working tree. ``status`` runs with
optional locks off, so it never rewrites the index, and with hooks and the file system
monitor switched off. The repository's own ``.git/config`` still applies, so
this is not a defence against a repository a hostile party prepared. Review
preparation does not look at the working tree, so whether it is clean is not
observed there; only :func:`observe_checkout` and :func:`observe_snapshot` ask.

:func:`observe_snapshot` asks the same read-only questions to take the
coordinator's snapshot of a checkout for a review dispatch
(docs/review-dispatch-contract.md), with the two read-only verbs named above. ``git status`` can start a
helper that the repository's own configuration names (a clean or process filter,
and a submodule's own ``git status``), and the pinned settings cannot switch those
off, so the snapshot first reads the repository's own configuration, which starts
nothing, and refuses to observe a checkout whose configuration or content could
start one. It records ref and branch names as the bytes Git printed
(``os.fsdecode``, which keeps distinct names distinct), and it treats any
diagnostic that Git prints as an observation that is incomplete, so that a warning
about a broken ref or an unreadable directory is never read as a complete listing.

Nothing in this module writes to a repository: the session, never this program,
creates a branch or a commit.
"""

from __future__ import annotations

import os
import re
import selectors
import stat
import subprocess  # nosec B404 - fixed argument vectors, never a shell
import time
from dataclasses import dataclass
from pathlib import Path

from omnitient import dispatch, rules, start
from omnitient.coordinate import RawChange
from omnitient.errors import OmnitientError, refusal
from omnitient.review import PINNED_GIT_CONFIG, PINNED_GIT_ENV, Basis, Comparison

_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_TIMEOUT_SECONDS = 30
_MAX_REF_CHARS = 256
_REF_PREFIX = "refs/heads/"

# GIT_CONFIG_GLOBAL, which switches the user's configuration off, is Git 2.32.
# An older Git would silently apply it, so it is refused rather than used.
MIN_GIT_VERSION = (2, 32)
_VERSION = re.compile(r"git version (\d+)\.(\d+)(?:\.(\d+))?")
# What the repository's own configuration can name that ``git status`` would start:
# a filter's clean or process program, a file-system monitor, an included file
# (which could name any of them) and a per-worktree configuration file.
_STATUS_HELPERS = re.compile(
    r"^(?:filter\..*\.(?:clean|smudge|process)"
    r"|core\.fsmonitor"
    r"|include\..*|includeif\..*"
    r"|extensions\.worktreeconfig)$",
    re.IGNORECASE,
)
_GITLINK = re.compile(rb"^160000 ")
_AMBIGUOUS = re.compile(
    r"^(?:warning: refname '.*' is ambiguous\.|"
    r"error: short object ID \S+ is ambiguous)$",
    re.MULTILINE,
)


def validate_ref(label: str, ref: str) -> str:
    """``ref`` if Git could take it as one revision expression, else a refusal."""
    if not ref or ref != ref.strip():
        raise refusal(
            "review.ref_invalid", f"the {label} is empty or has surrounding space"
        )
    if len(ref) > _MAX_REF_CHARS:
        raise refusal(
            "review.ref_invalid",
            f"the {label} is longer than {_MAX_REF_CHARS} characters",
        )
    if ref.startswith("-"):
        raise refusal(
            "review.ref_invalid",
            f"the {label} begins with '-', which Git would read as an option",
        )
    if any(not (char == " " or char.isprintable()) for char in ref):
        raise refusal(
            "review.ref_invalid",
            f"the {label} holds a control or other unprintable character",
        )
    return ref


def _inside(path: Path, top: Path) -> bool:
    return path == top or top in path.parents


def _trusted_chain(path: Path) -> bool:
    """Whether only the owner and root can change ``path`` or put another in its place.

    ``path`` is a resolved path. It and every directory above it must belong to
    root or to the current user and be writable by neither group nor others. A
    sticky directory (``/tmp``) is accepted although others can write to it,
    because they cannot rename or remove an entry they do not own, and every
    entry on the way is checked to be owned by root or the user. Access control
    lists and a process that runs as the owner are not considered.
    """
    getuid = getattr(os, "getuid", None)
    for item in (path, *path.parents):
        try:
            info = item.stat()
        except OSError:
            return False
        if getuid is not None and info.st_uid not in (0, getuid()):
            return False
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not (
            stat.S_ISDIR(info.st_mode) and info.st_mode & stat.S_ISVTX
        ):
            return False
    return True


def trusted_chain(path: Path) -> bool:
    """Whether only the owner and root can change ``path`` (:func:`_trusted_chain`).

    For another program this module does not run, such as the coordinated
    review's client (:mod:`omnitient.headless`)."""
    return _trusted_chain(path.resolve())


def trusted_git(repo: Path) -> Path:
    """The Git program to run: the first acceptable ``git`` on the caller's ``PATH``.

    A ``PATH`` entry that is empty or relative (it would mean the current
    directory), that lies inside the repository, or whose program, directory or
    any directory above them others can change (:func:`_trusted_chain`), is
    skipped, so a program planted in the work tree or in a shared directory is
    never started. The program is used by its real path. Nothing is looked up
    anywhere else.
    """
    skipped: list[str] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not Path(entry).is_absolute():
            continue
        try:
            real = (Path(entry) / "git").resolve(strict=True)
            folder = Path(entry).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not real.is_file() or not os.access(real, os.X_OK):
            continue
        if _inside(real, repo) or _inside(folder, repo):
            skipped.append("inside the repository")
        elif not (_trusted_chain(real) and _trusted_chain(folder)):
            skipped.append("changeable by others")
        else:
            return real
    if skipped:
        raise refusal(
            "review.git_untrusted",
            "every git program on PATH is "
            + " or ".join(sorted(set(skipped)))
            + "; put a git that only you and root can change, in a directory that "
            "only you and root can change and whose parents only you and root can "
            "change, in an absolute PATH entry outside the repository",
        )
    raise refusal(
        "review.git_missing",
        "no git program was found in an absolute PATH directory (empty and "
        "relative entries are not searched)",
    )


def _environment(executable: Path) -> dict[str, str]:
    # Only the Git program's own directory: Git finds its helpers there and a
    # PATH entry of the caller cannot add one. Nothing else is inherited.
    return {**dict(PINNED_GIT_ENV), "PATH": str(executable.parent)}


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


class _Git:
    def __init__(self, executable: Path, repo: Path) -> None:
        self._base = [
            str(executable),
            "--no-optional-locks",
            "--no-replace-objects",
            *(arg for k, v in PINNED_GIT_CONFIG for arg in ("-c", f"{k}={v}")),
            "-C",
            str(repo),
        ]
        self._env = _environment(executable)

    def run(self, *args: str) -> tuple[int, str, str]:
        code, out, err = self.run_bytes(*args)
        return code, _text(out), _text(err)

    def run_bytes(self, *args: str) -> tuple[int, bytes, bytes]:
        """The exit status and the exact output: bytes, so that no path is altered."""
        try:
            done = subprocess.run(  # nosec B603 - allowlisted verbs
                [*self._base, *args],
                capture_output=True,
                timeout=_TIMEOUT_SECONDS,
                check=False,
                stdin=subprocess.DEVNULL,
                env=self._env,
            )
        except subprocess.TimeoutExpired as exc:
            raise refusal(
                "review.git_failed",
                f"Git did not answer within {_TIMEOUT_SECONDS} seconds",
            ) from exc
        except OSError as exc:
            raise refusal("review.git_failed", f"cannot run Git: {exc}") from exc
        return done.returncode, done.stdout, done.stderr

    def run_bounded(self, limit: int, *args: str) -> tuple[int, bytes, bytes, bool]:
        """Like :meth:`run_bytes`, but at most ``limit`` bytes of standard output.

        Git's output is read as it is written, and Git is stopped as soon as it
        writes more, so an output larger than the bound is never held in memory.
        The last value says whether that happened (the output is then partial).
        """
        try:
            process = subprocess.Popen(  # nosec B603 - allowlisted verbs
                [*self._base, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._env,
            )
        except OSError as exc:
            raise refusal("review.git_failed", f"cannot run Git: {exc}") from exc
        assert process.stdout is not None  # nosec B101
        assert process.stderr is not None  # nosec B101
        deadline = time.monotonic() + _TIMEOUT_SECONDS
        out = bytearray()
        err = bytearray()
        exceeded = False
        streams = {process.stdout.fileno(): out, process.stderr.fileno(): err}
        selector = selectors.DefaultSelector()
        for fd in streams:
            selector.register(fd, selectors.EVENT_READ)
        try:
            while streams and not exceeded:
                left = deadline - time.monotonic()
                if left <= 0:
                    process.kill()
                    process.wait()
                    raise refusal(
                        "review.git_failed",
                        f"Git did not answer within {_TIMEOUT_SECONDS} seconds",
                    )
                for event, _ in selector.select(min(left, 1.0)):
                    fd = int(event.fd)
                    chunk = os.read(fd, 65_536)
                    if not chunk:
                        selector.unregister(fd)
                        del streams[fd]
                        continue
                    target = streams[fd]
                    room = (limit + 1 if target is out else 65_536) - len(target)
                    target += chunk[: max(room, 0)]
                    if target is out and len(out) > limit:
                        exceeded = True
                        break
        finally:
            selector.close()
            if exceeded:
                process.kill()
            code = process.wait()
            process.stdout.close()
            process.stderr.close()
        return code, bytes(out[:limit]), bytes(err), exceeded

    def commit_or_tree(self, spec: str, kind: str) -> str | None:
        """The full id ``spec`` names as a ``kind`` ("commit" or "tree"), if any."""
        return self.verify(spec, kind)[0]

    def verify(self, spec: str, kind: str) -> tuple[str | None, bool]:
        """The id ``spec`` names as a ``kind``, and whether Git found it ambiguous.

        Git warns about a name that is both a branch and a tag, or a ref and an
        abbreviated object id, and resolves it silently under ``--quiet``, so
        the warning is read instead.
        """
        code, out, err = self.run(
            "rev-parse", "--verify", "--end-of-options", f"{spec}^{{{kind}}}"
        )
        answer = out.strip()
        found = answer if code == 0 and _ID.fullmatch(answer) else None
        return found, _AMBIGUOUS.search(err) is not None

    def given(self, label: str, spec: str) -> str:
        """The commit a ref the operator named stands for, or a refusal."""
        found, ambiguous = self.verify(spec, "commit")
        if ambiguous:
            raise refusal(
                "review.ref_ambiguous",
                f"the {label} names more than one thing in this repository (for "
                "example a branch and a tag, or a ref and an abbreviated commit "
                "id), and Git would pick one silently; name it in full, such as "
                "refs/heads/NAME or refs/tags/NAME, or give the full commit id",
            )
        if found is None:
            raise refusal(
                "review.ref_unresolved",
                f"the {label} does not name a commit in this repository (nothing is "
                "fetched, so a remote branch must exist as a local ref, and a "
                "commit that is missing locally, for example in a partial or "
                "shallow clone, must be fetched by you first)",
            )
        return found

    def version(self) -> tuple[int, int, str]:
        code, out, _ = self.run("version")
        match = _VERSION.match(out.strip())
        if code != 0 or match is None:
            raise refusal("review.git_failed", "Git did not report its version")
        return int(match[1]), int(match[2]), out.strip()

    def directory(self, flag: str, root: Path) -> Path:
        # A path's leading and trailing spaces are part of it: only the one
        # newline that ends the line is removed, and the bytes are decoded as
        # the file system names them.
        code, out, err = self.run_bytes("rev-parse", flag)
        text = os.fsdecode(out.removesuffix(b"\n"))
        if code != 0 or not text:
            raise refusal(
                "review.git_failed",
                "Git did not name its directory "
                f"({_text(err).strip() or 'no reason given'})",
            )
        try:
            return (root / text).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise refusal(
                "review.git_failed", f"cannot resolve the Git directory: {exc}"
            ) from exc


def _identities(paths: tuple[Path, ...]) -> tuple[tuple[int, int], ...]:
    ids: list[tuple[int, int]] = []
    for path in paths:
        try:
            info = path.stat()
        except OSError as exc:
            raise refusal(
                "review.git_failed", f"cannot examine the repository: {exc.strerror}"
            ) from exc
        ids.append((info.st_dev, info.st_ino))
    return tuple(dict.fromkeys(ids))


def resolve(repo: Path, base: str, candidate: str, basis: Basis) -> Comparison:
    """Resolve the base and the candidate once, to full commit ids and trees.

    ``repo`` must be the top of a work tree. Nothing is fetched, so a ref that
    exists only on a remote must already be a local ref. Each ref is resolved
    exactly once here; every later use is of the ids this returns.
    """
    try:
        root = repo.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise refusal(
            "review.repo", f"cannot resolve the repository path: {exc}"
        ) from exc
    if not root.is_dir():
        raise refusal("review.repo", "the repository path is not a directory")
    executable = trusted_git(root)
    git = _Git(executable, root)
    major, minor, version = git.version()
    if (major, minor) < MIN_GIT_VERSION:
        raise refusal(
            "review.git_version",
            f"this Git is too old ({version}); version "
            f"{MIN_GIT_VERSION[0]}.{MIN_GIT_VERSION[1]} or later is needed, "
            "because an older one cannot be told to ignore the user's configuration",
        )

    code, out, err = git.run("rev-parse", "--is-inside-work-tree")
    if code != 0:
        raise refusal(
            "review.repo",
            "the directory is not a Git work tree that Git will open "
            f"({err.strip() or 'no reason given'})",
        )
    if out.strip() != "true":
        raise refusal("review.repo", "the directory is not inside a Git work tree")
    code, out, _ = git.run("rev-parse", "--show-prefix")
    if code != 0 or out != "\n":
        raise refusal(
            "review.repo",
            "the directory is inside a work tree but is not its top; name the "
            "top directory of the repository",
        )

    git_dir = git.directory("--absolute-git-dir", root)
    common_dir = git.directory("--git-common-dir", root)
    git_dirs = tuple(dict.fromkeys((git_dir, common_dir)))
    # Git still reads this deprecated file under --no-replace-objects, and it
    # can rewrite parents, so it could move a merge base.
    if any(os.path.lexists(d / "info" / "grafts") for d in git_dirs):
        raise refusal(
            "review.history_rewritten",
            "the repository has a graft file (info/grafts), which rewrites "
            "history in a way that cannot be switched off, so the comparison "
            "could differ from the commits' own; convert or remove it first "
            "(git replace --convert-graft-file)",
        )
    code, listed, err = git.run(
        "for-each-ref", "--count=1", "--format=%(refname)", "refs/replace/"
    )
    if code != 0:
        raise refusal(
            "review.git_failed",
            f"Git could not list replacement refs ({err.strip() or 'no reason given'})",
        )

    base_id = git.given("base", base)
    candidate_id = git.given("candidate", candidate)
    candidate_tree = git.commit_or_tree(candidate_id, "tree")
    if candidate_tree is None:
        raise refusal(
            "review.ref_unresolved", "the candidate commit has no readable tree"
        )

    if basis == "exact":
        basis_id = base_id
    else:
        code, out, err = git.run("merge-base", "--all", base_id, candidate_id)
        heads = out.split()
        if code == 1 and not heads:
            raise refusal(
                "review.no_merge_base",
                "the base and the candidate have no common ancestor; use "
                "--basis exact to compare them directly",
            )
        if code != 0 or not all(_ID.fullmatch(h) for h in heads):
            raise refusal(
                "review.git_failed",
                f"Git could not find a merge base ({err.strip() or 'no reason given'})",
            )
        if len(heads) > 1:
            raise refusal(
                "review.ambiguous_base",
                f"the history has {len(heads)} merge bases, so the comparison is "
                "ambiguous; name the base commit you mean and use --basis exact",
            )
        basis_id = heads[0]
    basis_tree = git.commit_or_tree(basis_id, "tree")
    if basis_tree is None:
        raise refusal("review.ref_unresolved", "the basis commit has no readable tree")
    if basis_id == candidate_id or basis_tree == candidate_tree:
        raise refusal(
            "review.empty_comparison",
            "the basis and the candidate have the same tree, so there is nothing "
            "to review",
        )

    code, out, _ = git.run("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    head = out.strip() if code == 0 and _ID.fullmatch(out.strip()) else None
    code, out, _ = git.run("symbolic-ref", "--quiet", "HEAD")
    ref = out.removesuffix("\n")
    branch = ref.removeprefix(_REF_PREFIX) if code == 0 and ref else None
    return Comparison(
        repo=root,
        base_ref=base,
        candidate_ref=candidate,
        base=base_id,
        candidate=candidate_id,
        candidate_tree=candidate_tree,
        basis=basis,
        basis_commit=basis_id,
        basis_tree=basis_tree,
        head=head,
        branch=branch,
        git_executable=executable,
        git_version=version,
        git_dirs=git_dirs,
        has_replacements=bool(listed.strip()),
        protected_ids=_identities((root, *git_dirs)),
    )


_IN_PROGRESS = (
    ("MERGE_HEAD", "merge"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
    ("REVERT_HEAD", "revert"),
    ("rebase-merge", "rebase"),
    ("rebase-apply", "rebase or am"),
    ("BISECT_LOG", "bisect"),
    ("sequencer", "sequencer"),
)


def _status_paths(out: bytes) -> tuple[list[str], list[str], list[str], list[str]]:
    """Staged, unstaged, untracked and unmerged paths from ``status --porcelain -z``."""
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []
    unmerged: list[str] = []
    for entry in out.split(b"\0"):
        if len(entry) < 4:
            continue
        x, y, path = chr(entry[0]), chr(entry[1]), os.fsdecode(entry[3:])
        if x == "?" and y == "?":
            untracked.append(path)
        elif "U" in (x, y) or (x, y) in {("A", "A"), ("D", "D")}:
            unmerged.append(path)
        else:
            if x not in " !":
                staged.append(path)
            if y not in " !":
                unstaged.append(path)
    return staged, unstaged, untracked, unmerged


def _branch_problem(git: _Git, root: Path, name: str) -> tuple[str | None, str | None]:
    """The commit an existing local branch of that name points at, and any problem."""
    if (
        not name
        or name != name.strip()
        or name.startswith(("-", "refs/"))
        or name == "HEAD"
        or len(name) > _MAX_REF_CHARS
        or any(not char.isprintable() for char in name)
    ):
        return (
            None,
            "the name is empty, starts with '-' or 'refs/', is HEAD, or holds a control character",
        )
    full = _REF_PREFIX + name
    code, _, _ = git.run("check-ref-format", full)
    if code != 0:
        return None, "Git does not accept it as a branch name"
    code, out, err = git.run(
        "for-each-ref",
        "--format=%(refname)%09%(objectname)%09%(worktreepath)",
        "refs/heads/",
    )
    if code != 0:
        return (
            None,
            f"Git could not list the local branches ({err.strip() or 'no reason given'})",
        )
    found: str | None = None
    for line in out.split("\n"):
        ref, _, rest = line.partition("\t")
        if not ref:
            continue
        if ref == full:
            found, _, worktree = rest.partition("\t")
            if not _ID.fullmatch(found):
                return None, "Git did not name the commit it points at"
            if worktree and Path(worktree) != root:
                return found, "it is checked out in another work tree"
        elif ref.startswith(full + "/") or full.startswith(ref + "/"):
            return (
                None,
                f"it collides with the existing branch '{ref.removeprefix(_REF_PREFIX)}'",
            )
    code, _, _ = git.run("rev-parse", "--verify", "--quiet", f"refs/tags/{name}")
    if code == 0:
        return (
            found,
            "a tag with the same name exists, so Git would read the name ambiguously",
        )
    return found, None


def observe_checkout(checkout: Path, base: str, branch: str) -> start.GitObservation:
    """Ask read-only questions about ``checkout``, ``base`` and ``branch`` once.

    ``checkout`` is a resolved directory. Every difficulty is returned in the
    observation instead of raised, because a commit-mode preview shows it as the
    reason the start is withheld.
    """
    seen = start.GitObservation(checkout=checkout, base_ref=base, branch_name=branch)
    try:
        return _observe(checkout, seen)
    except OmnitientError as exc:
        return start.GitObservation(
            checkout=checkout,
            base_ref=base,
            branch_name=branch,
            error="; ".join(d.message for d in exc.diagnostics),
        )


def _observe(root: Path, seen: start.GitObservation) -> start.GitObservation:
    git = _Git(trusted_git(root), root)
    major, minor, version = git.version()
    if (major, minor) < MIN_GIT_VERSION:
        raise refusal("start.git", f"this Git is too old ({version})")
    code, out, err = git.run("rev-parse", "--is-inside-work-tree")
    if code != 0 or out.strip() != "true":
        raise refusal(
            "start.git",
            "the target is not a Git work tree that Git will open "
            f"({err.strip() or 'no reason given'})",
        )
    code, out, _ = git.run("rev-parse", "--show-prefix")
    if code != 0 or out != "\n":
        raise refusal(
            "start.git",
            "the target is inside a work tree but is not its top directory",
        )
    git_dir = git.directory("--absolute-git-dir", root)
    in_progress = tuple(
        label for name, label in _IN_PROGRESS if os.path.lexists(git_dir / name)
    )
    code, out, _ = git.run("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    head = out.strip() if code == 0 and _ID.fullmatch(out.strip()) else None
    code, out, _ = git.run("rev-parse", "--verify", "--quiet", "HEAD^{tree}")
    head_tree = out.strip() if code == 0 and _ID.fullmatch(out.strip()) else None
    code, out, _ = git.run("symbolic-ref", "--quiet", "HEAD")
    ref = out.removesuffix("\n")
    current = (
        ref.removeprefix(_REF_PREFIX)
        if code == 0 and ref.startswith(_REF_PREFIX)
        else None
    )

    code, raw, status_err = git.run_bytes(
        "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames",
        "--ignore-submodules=none",
    )  # fmt: skip
    if code != 0:
        raise refusal(
            "start.git",
            f"Git could not report the status "
            f"({_text(status_err).strip() or 'no reason given'})",
        )
    staged, unstaged, untracked, unmerged = _status_paths(raw)

    base_id: str | None = None
    base_tree: str | None = None
    base_problem: str | None = None
    try:
        validate_ref("base", seen.base_ref)
        base_id = git.given("base", seen.base_ref)
        base_tree = git.commit_or_tree(base_id, "tree")
        if base_tree is None:
            base_problem = "the base commit has no readable tree"
    except OmnitientError as exc:
        base_problem = "; ".join(d.message for d in exc.diagnostics)
    branch_id, branch_problem = _branch_problem(git, root, seen.branch_name)

    return start.GitObservation(
        checkout=root,
        base_ref=seen.base_ref,
        branch_name=seen.branch_name,
        branch=current,
        head=head,
        head_tree=head_tree,
        staged=tuple(staged),
        unstaged=tuple(unstaged),
        untracked=tuple(untracked),
        unmerged=tuple(unmerged),
        in_progress=in_progress,
        base=base_id,
        base_tree=base_tree,
        base_problem=base_problem,
        branch_problem=branch_problem,
        branch_id=branch_id,
    )


def _require_safe_status(git: _Git) -> None:
    """Refuse unless ``git status`` can run without starting a configured helper.

    Reading the configuration and the index starts no helper. A checkout whose
    configuration names a filter, a file-system monitor or an include, or whose
    index holds a submodule (``git status`` then runs another Git in it, with its
    own configuration), is refused: it is not observed, so nothing is launched
    against a baseline that could not be taken safely.
    """
    code, raw, err = git.run_bytes("config", "--local", "--list", "-z")
    if code not in (0, 1) or (code == 1 and raw):
        raise _incomplete(
            "the repository's own configuration could not be read "
            f"({_text(err).strip() or 'no reason given'})"
        )
    named = []
    for entry in raw.split(b"\0"):
        key = entry.split(b"\n", 1)[0].decode("utf-8", errors="replace")
        if key and _STATUS_HELPERS.fullmatch(key):
            named.append(key)
    if named:
        raise _incomplete(
            "the repository's configuration names "
            + ", ".join(sorted(set(named)))
            + ", which Git could start (or load more configuration that could) "
            "when it reports the status, so the checkout is not observed; "
            "this is a refusal, not a finding about the repository"
        )
    code, staged, err = git.run_bytes("ls-files", "--stage", "-z")
    if code != 0 or err.strip():
        raise _incomplete(
            "Git could not list the index "
            f"({_text(err).strip() or 'no reason given'})"
        )
    if any(_GITLINK.match(item) for item in staged.split(b"\0")):
        raise _incomplete(
            "the index holds a submodule, and Git would run another Git in it "
            "with that repository's own configuration when it reports the "
            "status, so the checkout is not observed"
        )


def _head_state(git: _Git) -> tuple[str | None, str | None]:
    """The branch HEAD names and the commit it resolves to, or a refusal.

    Git answers with exit status 1 where the answer is "no": HEAD is not a
    symbolic ref (detached), or the branch it names has no commit yet. Any other
    failure, including a fatal error (status 128) or a HEAD that names no commit,
    is not an answer and is never read as one, so it cannot appear as a branch
    that "became" detached or as two snapshots that agree.
    """
    code, raw_out, raw_err = git.run_bytes("symbolic-ref", "--quiet", "HEAD")
    if code not in (0, 1) or (code == 0 and raw_err.strip()):
        raise _incomplete(
            f"Git could not read HEAD ({_text(raw_err).strip() or 'no reason given'})"
        )
    # The name is kept as the bytes Git printed, so two branch names that differ
    # in bytes that cannot be decoded stay two names.
    branch = os.fsdecode(raw_out.removesuffix(b"\n")) if code == 0 else None
    if code == 0 and not branch.startswith("refs/"):  # type: ignore[union-attr]
        raise _incomplete("HEAD names something that is not a ref")
    code, out, err = git.run("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if code == 0:
        if not _ID.fullmatch(out.strip()):
            raise _incomplete("Git did not name the commit HEAD resolves to")
        return branch, out.strip()
    if code != 1:
        raise _incomplete(
            f"Git could not resolve HEAD ({err.strip() or 'no reason given'})"
        )
    if branch is None:
        raise _incomplete("a detached HEAD does not name a commit that exists")
    # Only a branch that does not exist yet is a checkout without a commit. A ref
    # that exists but names no commit (a missing object) is a fatal difficulty.
    code, _, err = git.run("rev-parse", "--verify", "--quiet", branch)
    if code == 0:
        raise _incomplete(
            f"HEAD names {branch}, which exists but does not resolve to a commit"
        )
    if code != 1:
        raise _incomplete(
            f"Git could not look up {branch} ({err.strip() or 'no reason given'})"
        )
    return branch, None


def _incomplete(why: str) -> OmnitientError:
    return refusal(
        "dispatch.observation_failed", f"the checkout could not be observed: {why}"
    )


def observe_snapshot(checkout: Path) -> dispatch.Snapshot:
    """The coordinator's snapshot of one checkout, or a refusal that says why not.

    It records the checkout's identity, the branch and full HEAD, the staged and
    unstaged status, the non-ignored untracked paths, and every ref name with its
    object id. Nothing is changed: the questions are the read-only ones of
    :func:`observe_checkout`, and a difficulty is a refusal, never a guess.
    """
    try:
        root = checkout.resolve(strict=True)
        info = root.stat()
    except (OSError, RuntimeError) as exc:
        raise _incomplete(f"cannot examine {checkout}: {exc}") from exc
    if not root.is_dir():
        raise _incomplete(f"{root} is not a directory")
    git = _Git(trusted_git(root), root)
    major, minor, version = git.version()
    if (major, minor) < MIN_GIT_VERSION:
        raise _incomplete(f"this Git is too old ({version})")
    code, out, err = git.run("rev-parse", "--is-inside-work-tree")
    if code != 0 or out.strip() != "true":
        raise _incomplete(
            f"{root} is not a Git work tree ({err.strip() or 'no reason given'})"
        )
    code, out, _ = git.run("rev-parse", "--show-prefix")
    if code != 0 or out != "\n":
        raise _incomplete(f"{root} is not the top directory of its work tree")
    _require_safe_status(git)
    branch, head = _head_state(git)
    code, raw, err_bytes = git.run_bytes(
        "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames",
        "--ignore-submodules=none",
    )  # fmt: skip
    if code != 0 or err_bytes.strip():
        # A warning (an unreadable directory, say) means the listing may be partial.
        raise _incomplete(
            "Git could not report the status completely "
            f"({_text(err_bytes).strip() or 'no reason given'})"
        )
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []
    for entry in raw.split(b"\0"):
        if len(entry) < 4:
            continue
        x, y, path = chr(entry[0]), chr(entry[1]), os.fsdecode(entry[3:])
        if (x, y) == ("?", "?"):
            untracked.append(path)
        elif (x, y) == ("!", "!"):
            continue
        else:
            if x != " ":
                staged.append(f"{x} {path}")
            if y != " ":
                unstaged.append(f"{y} {path}")
    code, listing, err_bytes = git.run_bytes(
        "for-each-ref", "--format=%(refname)%09%(objectname)"
    )
    if code != 0 or err_bytes.strip():
        # Exit status 0 with a warning ("ignoring broken ref") is a listing that
        # left a ref out.
        raise _incomplete(
            "Git could not list the refs completely "
            f"({_text(err_bytes).strip() or 'no reason given'})"
        )
    if listing and not listing.endswith(b"\n"):
        raise _incomplete("the listing of the refs ended in the middle of a line")
    refs: list[tuple[str, str]] = []
    for line in listing.split(b"\n"):
        if not line:
            continue
        raw_name, _, raw_oid = line.partition(b"\t")
        oid = raw_oid.decode("ascii", errors="replace")
        if not raw_name or not _ID.fullmatch(oid):
            raise _incomplete("Git named a ref that cannot be recorded")
        refs.append((os.fsdecode(raw_name), oid))
    if len({name for name, _ in refs}) != len(refs):
        raise _incomplete("Git listed one ref name twice")
    # The listing must agree with what HEAD said, or one of the two is partial.
    if branch is not None and head is not None and (branch, head) not in refs:
        raise _incomplete(
            f"HEAD names {branch} at {head}, which the listing of the refs does "
            "not hold"
        )
    return dispatch.make_snapshot(
        path=os.fsdecode(root),
        device=info.st_dev,
        inode=info.st_ino,
        branch=branch,
        head=head,
        staged=staged,
        unstaged=unstaged,
        untracked=untracked,
        refs=refs,
    )


# --- the change evidence of a coordinated review packet -------------------------

# The diff is asked for in one fixed form, whatever the repository's own diff
# settings say, so that the packet frozen before the confirmation is the packet
# derived again at the launch: no external diff program, no text conversion, no
# colour, no rename detection (a rename is a deletion and an addition, each in
# full), full object ids and fixed prefixes.
_DIFF_FORM = (
    "--no-ext-diff",
    "--no-textconv",
    "--no-color",
    "--no-renames",
    "--full-index",
    "--no-relative",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--unified=3",
)
_RAW_ENTRY = re.compile(
    rb":(\d{6}) (\d{6}) ([0-9a-f]{40,64}) ([0-9a-f]{40,64}) ([ADMT])"
)
_SOURCE_MODES = ("100644", "100755", "120000")
_TREE_ENTRY = re.compile(rb"(\d{6}) (\w+) ([0-9a-f]{40,64})\t(.+)", re.DOTALL)


def _evidence_failed(why: str) -> OmnitientError:
    return refusal(
        "coordinate.git_failed", f"the change evidence could not be read: {why}"
    )


# The bytes of one entry of the raw listing at most: its metadata, a path of at
# most 4096 bytes and the two NUL separators. The listing of ``max_paths`` paths
# and one more is read, never more, so a huge comparison is counted as too large
# without being held in memory.
_RAW_ENTRY_BYTES = 200 + 4096


@dataclass(frozen=True)
class Evidence:
    """The change evidence of one comparison, as far as it could be read.

    ``total`` is the number of changed paths, or ``None`` when there are more than
    could be listed. ``over_budget`` says that the evidence read so far already
    exceeds the delivery budget, so the rest was not read: nothing is cut short
    silently, and a packet built from it is never offered.
    """

    changes: list[RawChange]
    total: int | None
    over_budget: str | None


def change_evidence(
    repo: Path,
    *,
    basis_commit: str,
    basis_tree: str,
    candidate_commit: str,
    candidate_tree: str,
    max_paths: int,
    budget: int,
) -> Evidence:
    """Every changed path from the basis commit to the candidate commit.

    For each path: its status, modes and blobs, its complete diff, and its
    complete content at the candidate when it is a file or a link there. The
    commits must still have the trees the comparison was resolved to. A path the
    credential exclusions name (:func:`omnitient.rules.forbidden_reason`), at
    either end and also when it is deleted, is listed with the reason and nothing
    of it is read, also below a path that is a file at one end and a directory at
    the other: each diff is asked for its own path alone (:func:`_exactly`).
    Every read is bounded as it happens: the listing, each diff and
    each content stop at what is left of ``budget`` (the delivery budget), so no
    comparison is held in memory beyond it before the budget is reported.
    """
    try:
        root = repo.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise _evidence_failed(f"cannot resolve {repo}: {exc}") from exc
    git = _Git(trusted_git(root), root)
    major, minor, version = git.version()
    if (major, minor) < MIN_GIT_VERSION:
        raise _evidence_failed(f"this Git is too old ({version})")
    for commit, tree, what in (
        (basis_commit, basis_tree, "basis"),
        (candidate_commit, candidate_tree, "candidate"),
    ):
        if git.commit_or_tree(commit, "commit") != commit or (
            git.commit_or_tree(commit, "tree") != tree
        ):
            raise refusal(
                "coordinate.comparison_changed",
                f"the {what} commit {commit} is no longer in this repository with "
                f"the tree {tree}, so the comparison the bundle names cannot be "
                "read again; prepare again",
            )
    listing_limit = (max_paths + 1) * _RAW_ENTRY_BYTES
    code, raw, err, exceeded = git.run_bounded(
        listing_limit,
        "diff-tree", "-r", "-z", "--no-renames", "--no-abbrev", "--raw",
        basis_commit, candidate_commit,
    )  # fmt: skip
    if exceeded:
        return Evidence([], None, None)
    if code != 0 or err.strip():
        raise _evidence_failed(_text(err).strip() or "Git did not list the changes")
    fields = raw.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 2:
        raise _evidence_failed("the listing of the changes ended in the middle")
    entries: list[tuple[str, str, str, str, str, bytes]] = []
    for meta, name in zip(fields[::2], fields[1::2], strict=True):
        match = _RAW_ENTRY.fullmatch(meta)
        if match is None or not name:
            raise _evidence_failed("Git listed a change that cannot be read")
        old_mode, new_mode, old_blob, new_blob, status = (
            g.decode("ascii") for g in match.groups()
        )
        entries.append((status, old_mode, new_mode, old_blob, new_blob, name))
    changes: list[RawChange] = []
    used = 0
    for status, old_mode, new_mode, old_blob, new_blob, name in entries[:max_paths]:
        path = os.fsdecode(name)
        excluded = rules.forbidden_reason(path)
        if excluded is not None:
            changes.append(
                RawChange(
                    path, status, old_mode, new_mode, old_blob, new_blob, b"", None,
                    None, excluded,
                )
            )  # fmt: skip
            continue
        left = budget - used
        code, diff, err, exceeded = git.run_bounded(
            max(left, 0),
            "diff-tree", "-p", "-r", *_DIFF_FORM,
            basis_commit, candidate_commit, "--", *_exactly(path),
        )  # fmt: skip
        if exceeded:
            return Evidence(changes, len(entries), _over_budget(budget, path))
        if code != 0 or err.strip():
            raise _evidence_failed(
                _text(err).strip() or f"Git did not give the diff of {path!r}"
            )
        problem = _patch_problem(diff, status, old_mode, new_mode, old_blob, new_blob)
        if problem is not None:
            # Defensive: the pathspecs name exactly one path, so this is never
            # another path's diff; nothing of it is kept or shown.
            raise _evidence_failed(
                f"Git gave a diff for {_escaped_path(path)} {problem}"
            )
        used += len(diff)
        source: bytes | None = None
        size: int | None = None
        if status != "D" and new_mode in _SOURCE_MODES:
            size, source = _blob(git, new_blob, path, budget - used)
            if source is None and size is not None and size > budget - used:
                return Evidence(changes, len(entries), _over_budget(budget, path))
            used += len(source or b"")
        changes.append(
            RawChange(
                path, status, old_mode, new_mode, old_blob, new_blob, diff, source, size
            )
        )
    return Evidence(changes, len(entries), None)


_DIFF_HEADER = re.compile(rb"^diff --git ", re.MULTILINE)


def _patch_problem(
    diff: bytes, status: str, old_mode: str, new_mode: str, old_blob: str,
    new_blob: str,
) -> str | None:  # fmt: skip
    """Why the patch of one listed path is not that path's alone, if it is not.

    One ``diff --git`` part, except at a type change (``T``, a file that
    became a link, or the reverse): Git gives it as the deletion of the old
    object and the addition of the new one, two parts with the same header,
    each of which must name exactly the modes and blobs the listing pinned.
    """
    starts = [m.start() for m in _DIFF_HEADER.finditer(diff)]
    if status != "T":
        return None if len(starts) == 1 else "that is not of that path alone"
    if len(starts) != 2 or starts[0] != 0:
        return "that is not one deletion and one addition, as a type change is"
    zero = "0" * len(old_blob)
    parts = (diff[: starts[1]], diff[starts[1] :])
    expected = (
        (f"deleted file mode {old_mode}", f"index {old_blob}..{zero}"),
        (f"new file mode {new_mode}", f"index {zero}..{new_blob}"),
    )
    heads = []
    for part, (mode_line, index_line) in zip(parts, expected, strict=True):
        lines = part.split(b"\n", 3)
        if len(lines) < 3 or (
            lines[1].decode("ascii", "replace"),
            lines[2].decode("ascii", "replace"),
        ) != (mode_line, index_line):
            return (
                "whose parts are not of the objects the listing pinned (the "
                "deletion of the old object and the addition of the new one)"
            )
        heads.append(lines[0])
    if heads[0] != heads[1]:
        return "whose parts name different paths"
    return None


def _exactly(path: str) -> tuple[str, str]:
    """The pathspecs of exactly one path of the listing, and nothing below it.

    A path is also a directory prefix: at a file-to-directory or a
    directory-to-file change, the pathspec ``conf`` matches ``conf/.env`` as
    well, so the diff of ``conf`` would carry the patch of a path the credential
    exclusions name, added or deleted, before its own entry is rejected. The
    second pathspec excludes everything below the path, and both are literal,
    so a name with glob characters is only itself.
    """
    return f":(literal){path}", f":(literal,exclude){path}/"


def _over_budget(budget: int, path: str) -> str:
    return (
        f"over the delivery budget: the change evidence read up to "
        f"{_escaped_path(path)} already exceeds the budget of {budget} bytes, so the "
        "rest was not read; nothing is cut short, so no launch is offered"
    )


def _escaped_path(path: str) -> str:
    return path.encode("unicode_escape").decode("ascii")[:200]


def _blob(git: _Git, blob: str, path: str, room: int) -> tuple[int, bytes | None]:
    """A blob's size, and its content when it fits in ``room`` bytes."""
    code, out, err_text = git.run("cat-file", "-s", blob)
    if code != 0 or not out.strip().isdigit():
        raise _evidence_failed(
            err_text.strip() or f"Git did not give the size of {path!r}"
        )
    size = int(out.strip())
    if size > room:
        return size, None
    code, source, err, exceeded = git.run_bounded(size, "cat-file", "blob", blob)
    if exceeded or code != 0 or err.strip() or len(source) != size:
        raise _evidence_failed(
            _text(err).strip() or f"Git did not give the content of {path!r}"
        )
    return size, source


# How many links a required reference may pass through, as the system's own
# bound on following symbolic links (Linux's is 40).
MAX_LINKS = 40
_LINK_BYTES = 4096
_REGULAR_MODES = ("100644", "100755")


def source_at(
    repo: Path, *, commit: str, path: str, max_bytes: int
) -> tuple[bytes | None, str | None, int | None]:
    """The content of one file at ``commit``, or why it cannot be given; its size.

    For a required context the package gives by reference: a regular file of
    the commit's tree at exactly ``path`` (a literal path, never a pattern; the
    links on the way to it are resolved first, :func:`resolve_in_commit`), at
    most ``max_bytes`` long; a larger one is not read, and its size (known before
    anything is read) says so. A path the credential exclusions name is never
    read.
    """
    excluded = rules.forbidden_reason(path)
    if excluded is not None:
        return (
            None,
            f"a credential path ({excluded}), which is never read or sent",
            None,
        )
    try:
        root = repo.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise _evidence_failed(f"cannot resolve {repo}: {exc}") from exc
    git = _Git(trusted_git(root), root)
    entry = _tree_entry(git, commit, path)
    if entry is None:
        return None, "it is not a file of the candidate commit at that path", None
    mode, kind, blob = entry
    if kind != "blob" or mode not in _REGULAR_MODES:
        return None, f"it is not a file at the candidate (mode {mode})", None
    size, content = _blob(git, blob, path, max_bytes)
    if content is None:
        too_large = (
            f"its content at the candidate is {size} bytes, more than can be "
            "delivered whole"
        )
        return None, too_large, size
    return content, None, size


def _tree_entry(git: _Git, commit: str, path: str) -> tuple[str, str, str] | None:
    """The mode, kind and object of exactly ``path`` in ``commit``'s tree, if any."""
    code, out, err, exceeded = git.run_bounded(
        _RAW_ENTRY_BYTES * 2,
        "--literal-pathspecs", "ls-tree", "-z", "--full-tree", "--full-name",
        "--no-abbrev", commit, "--", path,
    )  # fmt: skip
    if exceeded or code != 0 or err.strip():
        raise _evidence_failed(
            _text(err).strip() or f"Git did not list {path!r} at {commit}"
        )
    entries = [e for e in out.split(b"\0") if e]
    match = _TREE_ENTRY.fullmatch(entries[0]) if len(entries) == 1 else None
    if match is None or os.fsdecode(match.group(4)) != path:
        return None
    mode, kind, blob = (g.decode("ascii") for g in match.groups()[:3])
    return mode, kind, blob


def _joined(parts: list[str]) -> list[str] | None:
    """``parts`` with ``.`` and ``..`` resolved, or ``None`` above the top."""
    out: list[str] = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not out:
                return None
            out.pop()
        else:
            out.append(part)
    return out


def resolve_in_commit(
    repo: Path, *, commit: str, path: str, within: str
) -> tuple[str | None, str | None]:
    """Where ``path`` leads in ``commit``'s tree, through its links, or why not.

    Each component is looked up in the pinned tree, never in the working tree;
    a link (mode ``120000``) is followed by its target as the commit holds it,
    relative to the directory that holds the link, as the system follows it.
    The target must be a regular file of the commit. Refused, with the reason:
    an absolute target (where it leads depends on the checkout), one that is
    not plain text, a path that leads above the repository or outside
    ``within`` (the root's directory in the repository, ``""`` for all of it),
    more than :data:`MAX_LINKS` links, a component that is missing or not a
    directory, a target that is a directory or a submodule, and a path the
    credential exclusions name, as named or as resolved.
    """
    for named in (path, *((path[len(within) + 1 :],) if within else ())):
        excluded = rules.forbidden_reason(named)
        if excluded is not None:
            return None, f"a credential path ({excluded}), which is never read or sent"
    try:
        root = repo.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise _evidence_failed(f"cannot resolve {repo}: {exc}") from exc
    git = _Git(trusted_git(root), root)
    current = path.split("/")
    links = 0
    while True:
        for index in range(1, len(current) + 1):
            prefix = "/".join(current[:index])
            entry = _tree_entry(git, commit, prefix)
            if entry is None:
                return None, (
                    f"it is not a file of the candidate commit at that path "
                    f"({_escaped_path(prefix)} is missing there)"
                )
            mode, kind, blob = entry
            last = index == len(current)
            if mode == "120000":
                links += 1
                if links > MAX_LINKS:
                    return None, f"it passes through more than {MAX_LINKS} links"
                _, target = _blob(git, blob, prefix, _LINK_BYTES)
                text = None if target is None else os.fsdecode(target)
                if text is None or not text or not text.isprintable() or "\\" in text:
                    return None, (
                        f"the link {_escaped_path(prefix)} has a target that is not "
                        "a plain relative path"
                    )
                if text.startswith("/"):
                    return None, (
                        f"the link {_escaped_path(prefix)} has an absolute target, "
                        "so where it leads depends on the checkout"
                    )
                joined = _joined(
                    current[: index - 1] + text.split("/") + current[index:]
                )
                if joined is None or not joined:
                    return None, (
                        f"the link {_escaped_path(prefix)} leads outside the "
                        "repository under review"
                    )
                current = joined
                break
            if kind == "tree" and not last:
                continue
            if last and kind == "blob" and mode in _REGULAR_MODES:
                resolved = "/".join(current)
                if within and not resolved.startswith(within + "/"):
                    return None, (
                        f"it resolves to {_escaped_path(resolved)}, outside its root "
                        "(a link escape)"
                    )
                for named in (
                    resolved,
                    *((resolved[len(within) + 1 :],) if within else ()),
                ):
                    excluded = rules.forbidden_reason(named)
                    if excluded is not None:
                        return None, (
                            f"it resolves to {_escaped_path(resolved)}, a credential "
                            f"path ({excluded}), which is never read or sent"
                        )
                return resolved, None
            return None, (
                f"it is not a file at the candidate ({_escaped_path(prefix)} is "
                f"of mode {mode})"
            )
