"""Deep, permission-gated git workflows for Mitsu.

Read-only inspection (status, diff, log, branches, stashes, PR list) uses
fixed argv via ``create_subprocess_exec`` — never a shell — and logs at SAFE.
Every mutation (stage, commit, branch, stash, push, PR create) requires a live
approval grant token, validates its inputs, and records the action in the
policy audit history. Nothing here force-pushes or rewrites history.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
from pathlib import Path
from typing import Any, Sequence

from ..permissions import isolation, policy


class GitError(RuntimeError):
    """A git step failed with a message safe to show the user."""


_MAX_OUTPUT = 80_000
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_BAD_REF = re.compile(r"[\s~^:?*\[\\\x00-\x1f\x7f]")
_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _inside(path: Path, roots: Sequence[Path]) -> bool:
    return any(path == r or r in path.parents for r in roots)


def _resolve_roots(allowed_roots: Sequence[str | Path] | None) -> list[Path]:
    out: list[Path] = []
    for raw in allowed_roots or ():
        if raw is None or not str(raw).strip():
            continue
        try:
            p = Path(str(raw)).expanduser().resolve()
        except OSError:
            continue
        if p not in out:
            out.append(p)
    return out


def _resolve_folder(cwd: str | Path,
                    allowed_roots: Sequence[str | Path] | None) -> tuple[Path, list[Path]]:
    raw = str(cwd or "").strip() or "~"
    try:
        base = Path(raw).expanduser().resolve()
    except OSError as exc:
        raise GitError(f"Invalid folder: {raw} ({exc})") from exc
    if not base.exists():
        raise GitError(f"Folder does not exist: {base}")
    if not base.is_dir():
        raise GitError(f"Not a folder: {base}")
    roots = _resolve_roots(allowed_roots)
    if roots and not _inside(base, roots):
        raise PermissionError(f"Git folder is outside the allowed workspace: {base}")
    return base, roots


async def _run(argv: Sequence[str], cwd: Path, timeout: float = 60.0,
               binary: str = "git") -> dict:
    """Run a command with an argument vector (no shell) and capture output."""
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    env["GIT_EDITOR"] = "true"
    env["GH_PROMPT_DISABLED"] = "1"
    try:
        proc = await asyncio.create_subprocess_exec(
            binary, *[str(a) for a in argv], cwd=str(cwd),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env)
    except FileNotFoundError as exc:
        raise GitError(f"{binary} is not installed or not on PATH.") from exc
    except OSError as exc:
        raise GitError(f"Could not start {binary}: {exc}") from exc
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.communicate()
        except Exception:
            pass
        raise GitError(f"{binary} {argv[0] if argv else ''} timed out after {int(timeout)}s.")
    return {
        "rc": int(proc.returncode or 0),
        "stdout": out.decode("utf-8", "replace"),
        "stderr": err.decode("utf-8", "replace"),
    }


def _git(argv: Sequence[str], cwd: Path, timeout: float = 60.0) -> dict:
    return _run(argv, cwd, timeout=timeout, binary="git")


def _fail(res: dict, what: str) -> str:
    msg = (res.get("stderr") or "").strip() or (res.get("stdout") or "").strip()
    if not msg:
        msg = f"exit code {res.get('rc')}"
    return msg[:2000]


def _raise_if_failed(res: dict, what: str) -> None:
    if res.get("rc", 1) != 0:
        raise GitError(f"{what} failed: {_fail(res, what)}")


async def _repo(cwd: str | Path,
                allowed_roots: Sequence[str | Path] | None) -> tuple[Path, Path, list[Path]]:
    base, roots = _resolve_folder(cwd, allowed_roots)
    res = await _git(["rev-parse", "--show-toplevel"], base, timeout=10.0)
    if res["rc"] != 0:
        msg = _fail(res, "git rev-parse")
        if "not a git repository" in msg.lower():
            raise GitError(f"Not a git repository: {base}")
        raise GitError(f"Could not open git repository at {base}: {msg}")
    repo = Path(res["stdout"].strip()).resolve()
    if roots and not _inside(repo, roots):
        raise PermissionError(
            f"Git repository root is outside the allowed workspace: {repo}")
    return base, repo, roots


def _check_refname(name: str, label: str = "branch name") -> str:
    name = str(name or "").strip()
    if not name:
        raise GitError(f"{label} is required.")
    if len(name) > 200:
        raise GitError(f"{label} is too long (max 200 characters).")
    if (name.startswith("-") or name.startswith("/") or name.endswith("/")
            or name.endswith(".") or name.endswith(".lock") or ".." in name
            or "@{" in name or "//" in name or _BAD_REF.search(name)
            or name in ("HEAD", "@") or name.startswith("refs/")):
        raise GitError(f"Invalid {label}: {name!r}")
    return name


def _check_rev(value: str, label: str = "revision", allow_empty: bool = False) -> str:
    """Validate an existing revision or revision range (HEAD~1, a..b, sha)."""
    raw = str(value or "").strip()
    if not raw:
        if allow_empty:
            return ""
        raise GitError(f"{label} is required.")
    if len(raw) > 255:
        raise GitError(f"{label} is too long.")
    if raw.startswith("-"):
        raise GitError(f"Invalid {label}: {raw!r}")
    if "@{" in raw or re.search(r"[\s\x00-\x1f\x7f\\:?*\[]", raw):
        raise GitError(f"Invalid {label}: {raw!r}")
    if not re.fullmatch(r"[A-Za-z0-9._/@{}~^+-]+", raw):
        raise GitError(f"Invalid {label}: {raw!r}")
    if raw in (".", "..", "..."):
        raise GitError(f"Invalid {label}: {raw!r}")
    return raw


def _check_remote(remote: str) -> str:
    remote = str(remote or "origin").strip()
    if not remote or len(remote) > 80 or not _REMOTE_RE.fullmatch(remote):
        raise GitError(f"Invalid remote name: {remote!r}")
    return remote


def _check_text(value: Any, label: str, max_len: int = 5000,
                required: bool = True, multiline: bool = True) -> str:
    text = str(value or "")
    if "\x00" in text:
        raise GitError(f"{label} contains a NUL byte.")
    text = text.strip()
    if required and not text:
        raise GitError(f"{label} is required.")
    if len(text) > max_len:
        raise GitError(f"{label} is too long (max {max_len} characters).")
    if not multiline and ("\n" in text or "\r" in text):
        raise GitError(f"{label} must be a single line.")
    return text


def _pathspecs(raw: Any) -> list[str]:
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for item in items:
        s = str(item or "").strip()
        if not s:
            continue
        if "\x00" in s or "\n" in s or "\r" in s:
            raise GitError(f"Invalid path: {s!r}")
        if len(s) > 500:
            raise GitError("Path is too long.")
        if s.startswith("-"):
            raise GitError(f"Paths cannot start with '-': {s}")
        if s.startswith("/") or s.startswith("\\"):
            raise GitError(f"Paths must be relative to the repository: {s}")
        norm = s.replace("\\", "/")
        parts = [part for part in norm.split("/") if part not in ("", ".")]
        if any(part == ".." for part in parts):
            raise GitError(f"Paths cannot contain '..': {s}")
        if not parts and s != ".":
            raise GitError(f"Invalid path: {s!r}")
        if s not in out:
            out.append(s)
    return out


def _single_path(raw: str) -> str:
    paths = _pathspecs(raw)
    if len(paths) > 1:
        raise GitError("Only one path is supported here.")
    return paths[0] if paths else ""


def _require_grant(action: str, token: str, level: str) -> None:
    isolation.require_writable(f"git {action}")
    if not token or not policy.is_granted(token):
        policy.log("git", f"{action} (denied: no grant)", level, granted=False)
        raise PermissionError(
            f"Git {action} needs user approval ({level}). Approve in Mitsu first.")


def _truncate(text: str) -> tuple[str, bool]:
    if len(text) > _MAX_OUTPUT:
        return text[:_MAX_OUTPUT] + "\n… [diff truncated]", True
    return text, False


# ---------------------------------------------------------------------------
# Read-only inspection
# ---------------------------------------------------------------------------

_STATUS_NAMES = {
    "M": "modified", "A": "added", "D": "deleted", "R": "renamed",
    "C": "copied", "T": "typechange", "U": "unmerged", "?": "untracked",
    "!": "ignored",
}


def _entry(path: str, code: str, orig: str = "") -> dict:
    letter = (code or "?")[0]
    entry = {"path": path, "status": letter,
             "status_name": _STATUS_NAMES.get(letter, "changed")}
    if orig:
        entry["orig_path"] = orig
    return entry


def _parse_status_z(raw: str) -> dict:
    staged: list[dict] = []
    unstaged: list[dict] = []
    untracked: list[str] = []
    conflicted: list[dict] = []
    branch = ""
    oid = ""
    upstream = ""
    ahead = 0
    behind = 0
    tokens = raw.split("\x00")
    i = 0
    while i < len(tokens):
        rec = tokens[i]
        i += 1
        if not rec:
            continue
        if rec.startswith("# branch.oid "):
            oid = rec[len("# branch.oid "):].strip()
            if oid == "(initial)":
                oid = ""
        elif rec.startswith("# branch.head "):
            branch = rec[len("# branch.head "):].strip()
        elif rec.startswith("# branch.upstream "):
            upstream = rec[len("# branch.upstream "):].strip()
        elif rec.startswith("# branch.ab "):
            m = re.search(r"\+(\d+)\s+-(\d+)", rec)
            if m:
                ahead, behind = int(m.group(1)), int(m.group(2))
        elif rec.startswith("1 "):
            parts = rec.split(" ", 8)
            if len(parts) >= 9:
                xy, path = parts[1], parts[8]
                if xy[0] not in ".?!":
                    staged.append(_entry(path, xy[0]))
                if xy[1] not in ".?!":
                    unstaged.append(_entry(path, xy[1]))
        elif rec.startswith("2 "):
            parts = rec.split(" ", 9)
            orig = tokens[i] if i < len(tokens) else ""
            i += 1
            if len(parts) >= 10:
                xy, path = parts[1], parts[9]
                if xy[0] not in ".?!":
                    staged.append(_entry(path, xy[0], orig))
                if xy[1] not in ".?!":
                    unstaged.append(_entry(path, xy[1], orig))
        elif rec.startswith("u "):
            parts = rec.split(" ", 10)
            if len(parts) >= 11:
                conflicted.append(_entry(parts[10], "U"))
        elif rec.startswith("? "):
            untracked.append(rec[2:])
        elif rec.startswith("! "):
            continue
    detached = branch in ("(detached)", "") and not branch
    if branch == "(detached)":
        detached = True
    return {
        "branch": "" if branch in ("(detached)", "") else branch,
        "detached": detached,
        "oid": oid,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "staged": staged,
        "unstaged": unstaged,
        "untracked": untracked,
        "conflicted": conflicted,
    }


async def _head_info(repo: Path) -> dict | None:
    res = await _git(["log", "-1", "--no-color",
                      "--format=%H%x1f%h%x1f%an%x1f%aI%x1f%s"], repo, timeout=10.0)
    if res["rc"] != 0:
        return None
    line = res["stdout"].strip("\n")
    if not line:
        return None
    parts = line.split("\x1f")
    if len(parts) < 5:
        return None
    return {"hash": parts[0], "short": parts[1], "author": parts[2],
            "date": parts[3], "subject": parts[4]}


async def _stash_list(repo: Path) -> list[dict]:
    res = await _git(["stash", "list", "--format=%gd%x1f%H%x1f%aI%x1f%an%x1f%s"],
                     repo, timeout=10.0)
    if res["rc"] != 0:
        return []
    out: list[dict] = []
    for line in res["stdout"].splitlines():
        parts = line.split("\x1f")
        if len(parts) >= 5:
            out.append({"ref": parts[0], "hash": parts[1], "date": parts[2],
                        "author": parts[3], "subject": parts[4]})
    return out


async def status(cwd: str | Path, allowed_roots: Sequence[str | Path] | None = None) -> dict:
    """Structured working-tree status (porcelain v2, branch + stash info)."""
    base, repo, _ = await _repo(cwd, allowed_roots)
    res = await _git(["status", "--porcelain=v2", "--branch", "-z"], repo)
    _raise_if_failed(res, "git status")
    parsed = _parse_status_z(res["stdout"])
    head_res, stashes = await asyncio.gather(
        _head_info(repo), _stash_list(repo))
    clean = not (parsed["staged"] or parsed["unstaged"]
                 or parsed["untracked"] or parsed["conflicted"])
    policy.log("git", f"status in {repo}", policy.SAFE)
    return {
        "ok": True, "action": "status", "root": str(repo), "cwd": str(base),
        **parsed, "head": head_res, "clean": clean,
        "stashes": stashes, "stash_count": len(stashes),
    }


def _parse_numstat_z(raw: str) -> list[dict]:
    """Parse ``git diff --numstat -z`` output.

    Records are ``adds<TAB>dels<TAB>path NUL``; renames/copies use an
    empty path field followed by old and new path records. Binary
    files report ``-`` for both counts.
    """
    entries: list[dict] = []
    tokens = (raw or "").split("\x00")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        parts = tok.split("\t", 2)
        if len(parts) < 3:
            continue
        adds_s, dels_s, path = parts
        old_path = ""
        if path == "":
            old_path = tokens[i] if i < len(tokens) else ""
            i += 1
            path = tokens[i] if i < len(tokens) else ""
            i += 1
        binary = adds_s == "-" or dels_s == "-"

        def _count(s: str):
            if binary:
                return None
            try:
                return int(s)
            except ValueError:
                return None

        entries.append({"path": path, "old_path": old_path,
                        "adds": _count(adds_s), "dels": _count(dels_s),
                        "binary": binary})
    return entries


async def diff(cwd: str | Path, staged: bool = False, ref: str = "",
               path: str = "", context: int = 3,
               allowed_roots: Sequence[str | Path] | None = None) -> dict:
    base, repo, _ = await _repo(cwd, allowed_roots)
    ref = _check_rev(ref, "diff revision", allow_empty=True)
    paths = _pathspecs(path)
    try:
        ctx = max(0, min(int(context if context is not None else 3), 20))
    except (TypeError, ValueError):
        ctx = 3
    argv = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", f"-U{ctx}"]
    if staged:
        argv.append("--cached")
    if ref:
        argv.append(ref)
    argv.append("--")
    argv.extend(paths)
    res = await _git(argv, repo)
    if res["rc"] not in (0, 1):
        raise GitError(f"git diff failed: {_fail(res, 'git diff')}")
    full = res["stdout"]
    text, truncated = _truncate(full)
    # Structured per-file summary for diff review UIs (same diff scope).
    files: list[dict] = []
    if full.strip():
        ns_argv = ["diff", "--numstat", "-z", "--no-color"]
        if staged:
            ns_argv.append("--cached")
        if ref:
            ns_argv.append(ref)
        ns_argv.append("--")
        ns_argv.extend(paths)
        ns = await _git(ns_argv, repo)
        if ns["rc"] in (0, 1):
            files = _parse_numstat_z(ns["stdout"])
    policy.log("git", f"diff{' --staged' if staged else ''} in {repo}", policy.SAFE)
    return {"ok": True, "action": "diff", "root": str(repo), "cwd": str(base),
            "staged": bool(staged), "ref": ref, "path": path or "",
            "text": text, "truncated": truncated, "empty": not bool(full.strip()),
            "files": files, "file_count": len(files),
            "total_adds": sum(f["adds"] or 0 for f in files),
            "total_dels": sum(f["dels"] or 0 for f in files)}


async def log(cwd: str | Path, limit: int = 20, path: str = "",
              ref: str = "HEAD",
              allowed_roots: Sequence[str | Path] | None = None) -> dict:
    base, repo, _ = await _repo(cwd, allowed_roots)
    ref = _check_rev(ref, "log revision", allow_empty=True) or "HEAD"
    paths = _pathspecs(path)
    try:
        n = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        n = 20
    argv = ["log", "--no-color", "--no-decorate", f"-n{n}",
            "--format=%H%x1f%h%x1f%an%x1f%ae%x1f%aI%x1f%D%x1f%s%x1e",
            ref, "--"]
    argv.extend(paths)
    res = await _git(argv, repo)
    if res["rc"] != 0:
        msg = _fail(res, "git log")
        low = msg.lower()
        if ref == "HEAD" and ("does not have any commits" in low
                              or "unknown revision" in low
                              or "bad default revision" in low
                              or "bad revision" in low
                              or "needed a single revision" in low):
            policy.log("git", f"log in {repo}", policy.SAFE)
            return {"ok": True, "action": "log", "root": str(repo),
                    "ref": ref, "commits": [], "count": 0}
        raise GitError(f"git log failed: {msg}")
    commits: list[dict] = []
    for rec in res["stdout"].split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        parts = rec.split("\x1f")
        if len(parts) < 7:
            continue
        commits.append({
            "hash": parts[0], "short": parts[1], "author": parts[2],
            "email": parts[3], "date": parts[4], "refs": parts[5],
            "subject": parts[6],
        })
    policy.log("git", f"log in {repo}", policy.SAFE)
    return {"ok": True, "action": "log", "root": str(repo), "ref": ref,
            "commits": commits, "count": len(commits)}


async def branches(cwd: str | Path,
                   allowed_roots: Sequence[str | Path] | None = None) -> dict:
    base, repo, _ = await _repo(cwd, allowed_roots)
    fmt = "%(HEAD)%1f%(refname)%1f%(refname:short)%1f%(upstream:short)%1f%(objectname:short)%1f%(subject)%1f%(symref)"
    res = await _git(["for-each-ref", f"--format={fmt}", "refs/heads", "refs/remotes"], repo)
    if res["rc"] != 0:
        raise GitError(f"git branch listing failed: {_fail(res, 'git for-each-ref')}")
    local: list[dict] = []
    remote: list[dict] = []
    current = ""
    for line in res["stdout"].splitlines():
        parts = line.split("\x1f")
        if len(parts) < 7:
            continue
        head, refname, short, upstream, oid, subject, symref = parts[:7]
        if symref and refname.startswith("refs/remotes/"):
            continue
        entry = {"name": short, "ref": refname, "current": head.strip() == "*",
                 "upstream": upstream, "oid": oid, "subject": subject}
        if refname.startswith("refs/heads/"):
            if entry["current"]:
                current = short
            local.append(entry)
        elif refname.startswith("refs/remotes/"):
            entry["name"] = short.removeprefix("remotes/")
            remote.append(entry)
    policy.log("git", f"branches in {repo}", policy.SAFE)
    return {"ok": True, "action": "branches", "root": str(repo),
            "current": current, "locals": local, "remotes": remote,
            "detached": not bool(current)}


async def stashes(cwd: str | Path,
                  allowed_roots: Sequence[str | Path] | None = None) -> dict:
    base, repo, _ = await _repo(cwd, allowed_roots)
    items = await _stash_list(repo)
    policy.log("git", f"stash list in {repo}", policy.SAFE)
    return {"ok": True, "action": "stashes", "root": str(repo),
            "stashes": items, "count": len(items)}


async def pr_list(cwd: str | Path, limit: int = 10, state: str = "open",
                  allowed_roots: Sequence[str | Path] | None = None) -> dict:
    base, repo, _ = await _repo(cwd, allowed_roots)
    gh = shutil.which("gh")
    if not gh:
        raise GitError(
            "GitHub CLI `gh` is not installed. Install it and run `gh auth login` to list pull requests.")
    state = str(state or "open").strip().lower()
    if state not in ("open", "closed", "merged", "all"):
        raise GitError("PR state must be one of: open, closed, merged, all.")
    try:
        n = max(1, min(int(limit), 50))
    except (TypeError, ValueError):
        n = 10
    argv = ["pr", "list", "--state", state, "--limit", str(n),
            "--json", "number,title,state,headRefName,baseRefName,url,author,updatedAt"]
    res = await _run(argv, repo, timeout=30.0, binary="gh")
    if res["rc"] != 0:
        raise GitError(f"Could not list pull requests: {_fail(res, 'gh pr list')}")
    import json as _json
    try:
        raw = _json.loads(res["stdout"] or "[]")
    except Exception as exc:
        raise GitError(f"Could not parse `gh pr list` output: {exc}") from exc
    prs = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        author = item.get("author") or {}
        prs.append({
            "number": item.get("number"),
            "title": str(item.get("title") or ""),
            "state": str(item.get("state") or ""),
            "head": str(item.get("headRefName") or ""),
            "base": str(item.get("baseRefName") or ""),
            "url": str(item.get("url") or ""),
            "author": author.get("login") if isinstance(author, dict) else str(author or ""),
            "updated": str(item.get("updatedAt") or ""),
        })
    policy.log("git", f"list PRs in {repo}", policy.SAFE)
    return {"ok": True, "action": "prs", "root": str(repo), "prs": prs,
            "count": len(prs)}


# ---------------------------------------------------------------------------
# Worktrees (managed ones live beside the repo)
# ---------------------------------------------------------------------------

_WT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _managed_root(repo: Path) -> Path:
    """Where Mitsu-managed worktrees live: ``<repo>.mitsu-worktrees/``."""
    return repo.parent / (repo.name + ".mitsu-worktrees")


def _check_wt_name(name: str) -> str:
    clean = str(name or "").strip()
    if not clean or not _WT_NAME_RE.fullmatch(clean) or ".." in clean \
            or clean.endswith("."):
        raise GitError(f"Invalid worktree name: {name!r} "
                       "(letters, digits, '.', '_' and '-' only, max 64).")
    return clean


def _parse_worktree_list(raw: str) -> list[dict]:
    """Parse ``git worktree list --porcelain`` output into entry dicts."""
    entries: list[dict] = []
    cur: dict = {}
    for line in (raw or "").splitlines():
        if not line.strip():
            if cur:
                entries.append(cur)
                cur = {}
            continue
        key, _, val = line.partition(" ")
        if key == "worktree":
            cur["path"] = val.strip()
        elif key == "HEAD":
            cur["head"] = val.strip()
        elif key == "branch":
            cur["branch"] = val.strip().removeprefix("refs/heads/")
        elif key == "detached":
            cur["detached"] = True
        elif key == "bare":
            cur["bare"] = True
        elif key == "locked":
            cur["locked"] = True
        elif key == "prunable":
            cur["prunable"] = True
    if cur:
        entries.append(cur)
    return entries


async def _worktree_context(cwd: str | Path,
                            allowed_roots: Sequence[str | Path] | None
                            ) -> tuple[Path, Path, Path, Path, list[Path]]:
    """Resolve ``(base, current_toplevel, main, run_from, roots)``.

    ``--show-toplevel`` returns the *linked* checkout when cwd is inside
    one, which would put the managed folder beside the wrong repo and
    break removal of the very folder you are standing in. The main
    checkout is the first ``git worktree list --porcelain`` entry; run
    worktree-mutating commands from there (falling back to the current
    toplevel if the main folder itself is gone/prunable).
    """
    base, toplevel, roots = await _repo(cwd, allowed_roots)
    res = await _git(["worktree", "list", "--porcelain"], toplevel, timeout=10.0)
    if res["rc"] != 0:
        raise GitError(f"git worktree list failed: {_fail(res, 'git worktree list')}")
    parsed = _parse_worktree_list(res["stdout"])
    main = toplevel
    if parsed and (parsed[0].get("path") or "").strip():
        try:
            main = Path(parsed[0]["path"]).expanduser().resolve()
        except OSError:
            main = toplevel
    run_from = main if main.is_dir() else toplevel
    return base, toplevel, main, run_from, roots


async def _list_entries(run_from: Path, main: Path, current: Path) -> list[dict]:
    res = await _git(["worktree", "list", "--porcelain"], run_from)
    if res["rc"] != 0:
        raise GitError(f"git worktree list failed: {_fail(res, 'git worktree list')}")
    managed_root = _managed_root(main)
    entries = []
    for i, entry in enumerate(_parse_worktree_list(res["stdout"])):
        path = Path(entry.get("path", "")).resolve()
        entries.append({
            "path": str(path),
            "head": entry.get("head", ""),
            "branch": entry.get("branch", ""),
            "detached": bool(entry.get("detached")),
            "bare": bool(entry.get("bare")),
            "locked": bool(entry.get("locked")),
            "prunable": bool(entry.get("prunable")),
            "main": i == 0,
            "current": path == current,
            "managed": _inside(path, [managed_root]),
        })
    return entries


async def worktree_list(cwd: str | Path,
                        allowed_roots: Sequence[str | Path] | None = None) -> dict:
    """All linked worktrees of the repo at ``cwd`` (main marked first)."""
    base, toplevel, main, run_from, _roots = await _worktree_context(
        cwd, allowed_roots)
    entries = await _list_entries(run_from, main, toplevel)
    policy.log("git", f"list worktrees in {main}", policy.SAFE)
    return {"ok": True, "action": "worktrees", "root": str(main),
            "cwd": str(base), "managed_root": str(_managed_root(main)),
            "worktrees": entries, "count": len(entries)}


async def _branch_exists(repo: Path, branch: str) -> bool:
    res = await _git(["rev-parse", "--verify", "--quiet",
                      f"refs/heads/{branch}"], repo, timeout=10.0)
    return res["rc"] == 0


async def worktree_create(cwd: str | Path, name: str = "", branch: str = "",
                          start_point: str = "", token: str = "",
                          allowed_roots: Sequence[str | Path] | None = None) -> dict:
    """Create a managed worktree (+ branch unless it already exists)."""
    _require_grant("worktree create", token, policy.CONFIRM)
    clean_name = _check_wt_name(name)
    branch_name = _check_refname(branch) if str(branch or "").strip() else clean_name
    start = _check_rev(start_point, "start point", allow_empty=True)
    base, _toplevel, repo, run_from, roots = await _worktree_context(
        cwd, allowed_roots)
    managed_root = _managed_root(repo)
    if roots and not _inside(managed_root, roots):
        raise PermissionError(
            f"Managed worktrees folder is outside the allowed workspace: "
            f"{managed_root}")
    dest = managed_root / clean_name
    if dest.exists():
        raise GitError(f"Worktree folder already exists: {dest}")
    try:
        managed_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise GitError(f"Could not create worktrees folder {managed_root}: {exc}") from exc
    if await _branch_exists(run_from, branch_name):
        argv = ["worktree", "add", str(dest), branch_name]
    else:
        argv = ["worktree", "add", "-b", branch_name, str(dest)]
        if start:
            argv.append(start)
    res = await _git(argv, run_from, timeout=120.0)
    if res["rc"] != 0:
        raise GitError(f"git worktree add failed: {_fail(res, 'git worktree add')}")
    policy.log("git", f"create worktree {clean_name} (branch {branch_name}) "
                      f"in {repo}", policy.CONFIRM)
    entries = await _list_entries(run_from, repo, _toplevel)
    entry = next((e for e in entries if e["path"] == str(dest)), {
        "path": str(dest), "branch": branch_name, "head": "", "detached": False,
        "bare": False, "locked": False, "prunable": False,
        "main": False, "current": False, "managed": True})
    st = await _status_after(dest, allowed_roots)
    return {"ok": True, "action": "worktree-create", "root": str(repo),
            "message": f"Created worktree {clean_name} on branch {branch_name}.",
            "output": (res["stdout"] + res["stderr"]).strip(),
            "worktree": entry, "worktrees": entries, "status": st}


async def worktree_remove(cwd: str | Path, path: str = "", force: bool = False,
                          token: str = "",
                          allowed_roots: Sequence[str | Path] | None = None) -> dict:
    """Remove a linked worktree. Main refused; dirty needs ``force``."""
    level = policy.SENSITIVE if force else policy.CONFIRM
    _require_grant("worktree remove", token, level)
    raw = str(path or "").strip()
    if not raw or "\x00" in raw or "\n" in raw:
        raise GitError("A worktree path is required.")
    base, toplevel, repo, run_from, roots = await _worktree_context(
        cwd, allowed_roots)
    try:
        target = Path(raw).expanduser().resolve()
    except OSError as exc:
        raise GitError(f"Invalid worktree path: {raw!r}") from exc
    if roots and not _inside(target, roots):
        raise PermissionError(
            f"Worktree is outside the allowed workspace: {target}")
    entries = await _list_entries(run_from, repo, toplevel)
    entry = next((e for e in entries if e["path"] == str(target)), None)
    if entry is None:
        raise GitError(f"Not a worktree of this repository: {target}")
    if entry["main"]:
        raise GitError("Refusing to remove the main worktree.")
    argv = ["worktree", "remove"] + (["--force"] if force else []) + [str(target)]
    res = await _git(argv, run_from, timeout=120.0)
    if res["rc"] != 0:
        raise GitError(f"git worktree remove failed: {_fail(res, 'git worktree remove')}")
    policy.log("git", f"remove worktree {target} in {repo}", level)
    after = await _list_entries(run_from, repo, toplevel)
    return {"ok": True, "action": "worktree-remove", "root": str(repo),
            "path": str(target),
            "message": f"Removed worktree {target}.",
            "output": (res["stdout"] + res["stderr"]).strip(),
            "worktrees": after}


async def worktree_prune(cwd: str | Path, token: str = "",
                         allowed_roots: Sequence[str | Path] | None = None) -> dict:
    """Drop registrations for worktrees whose folders are gone."""
    _require_grant("worktree prune", token, policy.CONFIRM)
    base, toplevel, repo, run_from, _roots = await _worktree_context(
        cwd, allowed_roots)
    res = await _git(["worktree", "prune"], run_from, timeout=60.0)
    if res["rc"] != 0:
        raise GitError(f"git worktree prune failed: {_fail(res, 'git worktree prune')}")
    policy.log("git", f"prune worktrees in {repo}", policy.CONFIRM)
    entries = await _list_entries(run_from, repo, toplevel)
    return {"ok": True, "action": "worktree-prune", "root": str(repo),
            "message": "Pruned stale worktree registrations.",
            "output": (res["stdout"] + res["stderr"]).strip(),
            "worktrees": entries}


# ---------------------------------------------------------------------------
# Approval-gated mutations
# ---------------------------------------------------------------------------

async def _status_after(cwd: str | Path,
                        allowed_roots: Sequence[str | Path] | None) -> dict:
    try:
        return await status(cwd, allowed_roots=allowed_roots)
    except Exception:
        return {}


async def stage(cwd: str | Path, paths: Any = None, all: bool = False,
                token: str = "",
                allowed_roots: Sequence[str | Path] | None = None) -> dict:
    _require_grant("stage", token, policy.CONFIRM)
    if all and paths:
        raise GitError("Use either all=true or explicit paths, not both.")
    base, repo, _ = await _repo(cwd, allowed_roots)
    cleaned = _pathspecs(paths)
    if all:
        cleaned = []
    elif not cleaned:
        raise GitError("No paths to stage. Pass paths or all=true.")
    argv = ["add"] + (["-A"] if all else []) + ["--"] + (["."] if all else cleaned)
    res = await _git(argv, repo)
    if res["rc"] != 0:
        raise GitError(f"git add failed: {_fail(res, 'git add')}")
    what = "all changes" if all else ", ".join(cleaned)
    policy.log("git", f"stage {what} in {repo}", policy.CONFIRM)
    st = await _status_after(base, allowed_roots)
    return {"ok": True, "action": "stage", "root": str(repo),
            "message": f"Staged {what}.", "output": (res["stdout"] + res["stderr"]).strip(),
            "status": st}


async def commit(cwd: str | Path, message: str, token: str = "",
                 stage_all: bool = False, amend: bool = False,
                 allowed_roots: Sequence[str | Path] | None = None) -> dict:
    _require_grant("commit", token, policy.CONFIRM)
    msg = _check_text(message, "Commit message", max_len=5000,
                      required=True, multiline=True)
    base, repo, _ = await _repo(cwd, allowed_roots)
    if stage_all:
        add = await _git(["add", "-A", "--", "."], repo)
        if add["rc"] != 0:
            raise GitError(f"git add failed: {_fail(add, 'git add')}")
    argv = ["commit", "-m", msg]
    if amend:
        argv.append("--amend")
    res = await _git(argv, repo, timeout=60.0)
    if res["rc"] != 0:
        policy.log("git", f"commit failed in {repo}", policy.CONFIRM)
        raise GitError(f"Commit failed: {_fail(res, 'git commit')}")
    policy.log("git", f"commit in {repo}: {msg.splitlines()[0][:80]}", policy.CONFIRM)
    sha_res = await _git(["rev-parse", "--short", "HEAD"], repo, timeout=10.0)
    sha = sha_res["stdout"].strip() if sha_res["rc"] == 0 else ""
    subj_res = await _git(["log", "-1", "--format=%s"], repo, timeout=10.0)
    subject = subj_res["stdout"].strip() if subj_res["rc"] == 0 else msg.splitlines()[0]
    st = await _status_after(base, allowed_roots)
    return {"ok": True, "action": "commit", "root": str(repo), "commit": sha,
            "subject": subject,
            "message": f"Committed {sha}: {subject}".strip(),
            "output": (res["stdout"] + res["stderr"]).strip(), "status": st}


async def branch_create(cwd: str | Path, name: str, checkout: bool = True,
                        start_point: str = "", token: str = "",
                        allowed_roots: Sequence[str | Path] | None = None) -> dict:
    _require_grant("branch", token, policy.CONFIRM)
    name = _check_refname(name, "branch name")
    start = _check_rev(start_point, "start point", allow_empty=True)
    base, repo, _ = await _repo(cwd, allowed_roots)
    chk = await _git(["check-ref-format", "--branch", name], repo, timeout=10.0)
    if chk["rc"] != 0:
        raise GitError(f"Invalid branch name: {name!r}")
    if checkout:
        argv = ["checkout", "-b", name] + ([start] if start else [])
    else:
        argv = ["branch", name] + ([start] if start else [])
    res = await _git(argv, repo)
    if res["rc"] != 0:
        raise GitError(f"Could not create branch {name!r}: {_fail(res, 'git branch')}")
    policy.log("git", f"create branch {name} in {repo}", policy.CONFIRM)
    st = await _status_after(base, allowed_roots)
    verb = "Created and switched to" if checkout else "Created"
    return {"ok": True, "action": "branch", "root": str(repo),
            "branch": name, "checkout": bool(checkout),
            "message": f"{verb} branch {name}.",
            "output": (res["stdout"] + res["stderr"]).strip(), "status": st}


async def stash(cwd: str | Path, action: str = "push", message: str = "",
                index: int = 0, include_untracked: bool = False, token: str = "",
                allowed_roots: Sequence[str | Path] | None = None) -> dict:
    act = str(action or "push").strip().lower()
    if act not in ("push", "pop", "apply", "drop"):
        raise GitError("Stash action must be one of: push, pop, apply, drop.")
    level = policy.SENSITIVE if act == "drop" else policy.CONFIRM
    _require_grant(f"stash {act}", token, level)
    try:
        idx = int(index)
    except (TypeError, ValueError) as exc:
        raise GitError("Stash index must be an integer.") from exc
    if idx < 0 or idx > 999:
        raise GitError("Stash index must be between 0 and 999.")
    base, repo, _ = await _repo(cwd, allowed_roots)
    if act == "push":
        msg = _check_text(message, "Stash message", max_len=200,
                          required=False, multiline=False)
        argv = ["stash", "push"]
        if include_untracked:
            argv.append("-u")
        if msg:
            argv.extend(["-m", msg])
        res = await _git(argv, repo)
        if res["rc"] != 0:
            raise GitError(f"git stash failed: {_fail(res, 'git stash')}")
        text = (res["stdout"] + res["stderr"]).strip()
        label = "Stashed changes." if "no local changes" not in text.lower() else "No local changes to stash."
    else:
        ref = f"stash@{{{idx}}}"
        res = await _git(["stash", act, ref], repo)
        if res["rc"] != 0:
            raise GitError(f"git stash {act} failed: {_fail(res, f'git stash {act}')}")
        if act == "drop":
            label = f"Dropped {ref}."
        elif act == "pop":
            label = f"Popped {ref}."
        else:
            label = f"Applied {ref}."
    policy.log("git", f"stash {act} in {repo}", level)
    st = await _status_after(base, allowed_roots)
    return {"ok": True, "action": f"stash-{act}", "root": str(repo),
            "stash_action": act, "message": label,
            "output": (res["stdout"] + res["stderr"]).strip(), "status": st}


async def push(cwd: str | Path, remote: str = "origin", branch: str = "",
               set_upstream: bool = False, token: str = "",
               allowed_roots: Sequence[str | Path] | None = None) -> dict:
    _require_grant("push", token, policy.SENSITIVE)
    remote = _check_remote(remote)
    branch_name = _check_refname(branch, "branch name") if branch else ""
    base, repo, _ = await _repo(cwd, allowed_roots)
    if not branch_name:
        cur = await _git(["symbolic-ref", "--short", "-q", "HEAD"], repo, timeout=10.0)
        branch_name = cur["stdout"].strip()
        if cur["rc"] != 0 or not branch_name:
            raise GitError("Cannot push a detached HEAD. Pass an explicit branch name.")
    argv = ["push"]
    if set_upstream:
        argv.append("--set-upstream")
    argv.extend([remote, branch_name])
    res = await _git(argv, repo, timeout=90.0)
    if res["rc"] != 0:
        policy.log("git", f"push failed in {repo}", policy.SENSITIVE)
        raise GitError(f"Push failed: {_fail(res, 'git push')}")
    policy.log("git", f"push {branch_name} to {remote} in {repo}", policy.SENSITIVE)
    st = await _status_after(base, allowed_roots)
    return {"ok": True, "action": "push", "root": str(repo),
            "remote": remote, "branch": branch_name,
            "set_upstream": bool(set_upstream),
            "message": f"Pushed {branch_name} to {remote}.",
            "output": (res["stdout"] + res["stderr"]).strip(), "status": st}


async def pr_create(cwd: str | Path, title: str, body: str = "", base_branch: str = "",
                    head: str = "", draft: bool = False, token: str = "",
                    allowed_roots: Sequence[str | Path] | None = None) -> dict:
    _require_grant("pull request", token, policy.SENSITIVE)
    title = _check_text(title, "PR title", max_len=256, required=True, multiline=False)
    body = _check_text(body, "PR body", max_len=8000, required=False, multiline=True)
    base_ref = _check_rev(base_branch, "base branch", allow_empty=True)
    head_ref = _check_rev(head, "head branch", allow_empty=True)
    base, repo, _ = await _repo(cwd, allowed_roots)
    gh = shutil.which("gh")
    if not gh:
        raise GitError(
            "GitHub CLI `gh` is not installed. Install it and run `gh auth login` to create pull requests.")
    argv = ["pr", "create", "--title", title, "--body", body]
    if base_ref:
        argv.extend(["--base", base_ref])
    if head_ref:
        argv.extend(["--head", head_ref])
    if draft:
        argv.append("--draft")
    res = await _run(argv, repo, timeout=90.0, binary="gh")
    if res["rc"] != 0:
        policy.log("git", f"PR create failed in {repo}", policy.SENSITIVE)
        raise GitError(f"Could not create pull request: {_fail(res, 'gh pr create')}")
    output = (res["stdout"] + res["stderr"]).strip()
    url = ""
    for line in reversed(output.splitlines()):
        token_line = line.strip()
        if token_line.startswith("http://") or token_line.startswith("https://"):
            url = token_line
            break
    policy.log("git", f"open PR in {repo}: {title[:80]}", policy.SENSITIVE)
    return {"ok": True, "action": "pr", "root": str(repo), "url": url,
            "title": title, "message": "Pull request created: " + (url or title),
            "output": output}


# ---------------------------------------------------------------------------
# Legacy dispatcher (read-only commands only)
# ---------------------------------------------------------------------------

async def run_git(args: list[str], cwd: str, granted_token: str = "",
                  allowed_roots: Sequence[str | Path] | None = None) -> dict:
    """Backward-compatible read-only dispatcher for ``POST /api/git``.

    Mutating operations use the dedicated approval-gated functions above.
    """
    items = [str(a) for a in (args or [])]
    _ = granted_token  # read-only; never required
    if not items:
        return await status(cwd, allowed_roots=allowed_roots)
    head = items[0].lower()
    rest = items[1:]
    if head == "status":
        if rest:
            raise GitError("Legacy git status takes no arguments.")
        return await status(cwd, allowed_roots=allowed_roots)
    if head == "branches" or (head == "branch" and not rest):
        if rest and head == "branches":
            raise GitError("Legacy git branch listing takes no arguments.")
        return await branches(cwd, allowed_roots=allowed_roots)
    if head == "log":
        limit = 20
        if rest:
            if len(rest) > 1 or not rest[0].isdigit():
                raise GitError("Legacy git log takes an optional numeric limit.")
            limit = int(rest[0])
        return await log(cwd, limit=limit, allowed_roots=allowed_roots)
    if head == "diff":
        staged = False
        ref = ""
        paths: list[str] = []
        for item in rest:
            if item in ("--staged", "--cached"):
                staged = True
            elif item == "--":
                continue
            elif item.startswith("-"):
                raise GitError(f"Unsupported legacy git diff option: {item}")
            elif not paths:
                if "/" in item or item.endswith(".") or not ref:
                    paths.append(item)
                else:
                    ref = item
            elif not ref and not paths:
                ref = item
            else:
                paths.append(item)
        return await diff(cwd, staged=staged, ref=ref,
                          path=paths[0] if paths else "",
                          allowed_roots=allowed_roots)
    raise GitError(
        "Unsupported legacy git arguments. Use the structured /api/git/status, "
        "/api/git/diff, /api/git/log, /api/git/branches and approval-gated "
        "mutation endpoints.")
