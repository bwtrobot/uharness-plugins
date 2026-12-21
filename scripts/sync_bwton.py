#!/usr/bin/env python3
"""origin（fanqbu@163.com）与 bwton（bufanqi@bwton.com）双向镜像同步脚本。

设计目标：
1. 保持本地分支与 origin 历史不被重写，origin 上的提交与推送完全按原流程运行。
2. 正向同步（local -> bwton）：将目标分支最新代码树以 bufanqi@bwton.com 快照提交并推送到 bwton，
   携带 Synced-Source-Commit 尾注以支持跨机器识别同步基点。
3. 反向同步（bwton -> local）：拉取 bwton 上新增的提交，通过 git merge-tree 三方合并应用到本地分支，
   以 fanqbu@163.com 生成同步提交并记录 Synced-Source-Commit，避免双向回环重复提交。
4. 配合 .githooks/（post-commit / post-checkout / post-merge / post-rewrite / pre-push）自动执行同步。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import fnmatch
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

DEFAULT_BWTON_REMOTE = "bwton"
DEFAULT_ORIGIN_REMOTE = "origin"
DEFAULT_BWTON_NAME = "bufanqi"
DEFAULT_BWTON_EMAIL = "bufanqi@bwton.com"
DEFAULT_ORIGIN_NAME = "bufanqi"
DEFAULT_ORIGIN_EMAIL = "fanqbu@163.com"
HOOK_NAMES = ("post-commit", "pre-push", "post-merge", "post-checkout", "post-rewrite")

_TRAILER_SOURCE_RE = re.compile(r"^Synced-Source-Commit:\s*([0-9a-fA-F]{7,40})\s*$", re.MULTILINE)
_LEGACY_SNAPSHOT_RE = re.compile(
    r"^Squashed snapshot of .+ at ([0-9a-fA-F]{7,40}) for bwton\.?$",
    re.MULTILINE,
)


class SyncBwtonError(RuntimeError):
    """bwton 双向同步过程中的可预期业务或 Git 执行错误。"""


@dataclass(frozen=True)
class SyncConfig:
    """从仓库 git config 与默认值解析出的不可变同步配置。"""

    repo_root: Path
    bwton_remote: str
    origin_remote: str
    mirror_remotes: tuple[str, ...]
    bwton_name: str
    bwton_email: str
    origin_name: str
    origin_email: str
    sync_branches: tuple[str, ...] | None
    ignore_branches: tuple[str, ...]
    sync_mirrors_on_push: bool
    strict_push: bool


@dataclass(frozen=True)
class CommitRecord:
    """精简的 Git 提交记录，用于解析同步尾注与树比较。"""

    sha: str
    tree: str
    subject: str
    body: str
    synced_sources: tuple[str, ...]


@dataclass(frozen=True)
class BranchSyncState:
    """单分支在 local / bwton 两端的同步状态评估结果。"""

    branch: str
    local_sha: str | None
    bwton_sha: str | None
    origin_sha: str | None
    trees_equal: bool
    bwton_base_sha: str | None
    bwton_ahead_commits: tuple[str, ...]
    local_ahead: bool


def _git(
    repo_root: Path,
    *args: str,
    env_extra: dict[str, str] | None = None,
    check: bool = True,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit={proc.returncode}"
        raise SyncBwtonError(f"git {' '.join(args)} 失败：{detail}")
    return proc


def resolve_repo_root(start: Path | None = None) -> Path:
    """解析当前 Git 仓库根目录。"""
    cwd = (start or Path.cwd()).resolve()
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise SyncBwtonError("当前目录不在 Git 仓库中")
    return Path(proc.stdout.strip()).resolve()


def _git_config_value(repo_root: Path, key: str, default: str) -> str:
    proc = _git(repo_root, "config", "--get", key, check=False)
    val = proc.stdout.strip()
    return val if proc.returncode == 0 and val else default


def _git_config_bool(repo_root: Path, key: str, default: bool) -> bool:
    proc = _git(repo_root, "config", "--bool", "--get", key, check=False)
    if proc.returncode != 0:
        return default
    return proc.stdout.strip().lower() == "true"


def _list_remotes(repo_root: Path) -> tuple[str, ...]:
    proc = _git(repo_root, "remote")
    return tuple(line.strip() for line in proc.stdout.splitlines() if line.strip())


def _resolve_mirror_remotes(repo_root: Path, bwton_remote: str, origin_remote: str) -> tuple[str, ...]:
    raw = _git_config_value(repo_root, "bwton.mirrorRemotes", "")
    if raw:
        return tuple(r.strip() for r in raw.split(",") if r.strip() and r.strip() != bwton_remote)
    remotes = [r for r in _list_remotes(repo_root) if r != bwton_remote]
    priority = {origin_remote: 0, "gitee": 1}
    return tuple(sorted(remotes, key=lambda r: (priority.get(r, 2), r)))


def load_sync_config(repo_root: Path) -> SyncConfig:
    """读取仓库级 bwton 同步配置；未显式设置 bwton.syncBranches 时自动适配全部分支。"""
    bwton_remote = _git_config_value(repo_root, "bwton.remote", DEFAULT_BWTON_REMOTE)
    origin_remote = _git_config_value(repo_root, "bwton.originRemote", DEFAULT_ORIGIN_REMOTE)
    raw_branches = _git_config_value(repo_root, "bwton.syncBranches", "")
    branches = tuple(b.strip() for b in raw_branches.split(",") if b.strip()) if raw_branches else None
    raw_ignores = _git_config_value(repo_root, "bwton.ignoreBranches", "")
    ignores = tuple(b.strip() for b in raw_ignores.split(",") if b.strip())
    return SyncConfig(
        repo_root=repo_root,
        bwton_remote=bwton_remote,
        origin_remote=origin_remote,
        mirror_remotes=_resolve_mirror_remotes(repo_root, bwton_remote, origin_remote),
        bwton_name=_git_config_value(repo_root, "bwton.syncName", DEFAULT_BWTON_NAME),
        bwton_email=_git_config_value(repo_root, "bwton.syncEmail", DEFAULT_BWTON_EMAIL),
        origin_name=_git_config_value(repo_root, "bwton.originName", DEFAULT_ORIGIN_NAME),
        origin_email=_git_config_value(repo_root, "bwton.originEmail", DEFAULT_ORIGIN_EMAIL),
        sync_branches=branches,
        ignore_branches=ignores,
        sync_mirrors_on_push=_git_config_bool(repo_root, "bwton.syncMirrorsOnPush", True),
        strict_push=_git_config_bool(repo_root, "bwton.strictPush", False),
    )


def _should_sync_branch(cfg: SyncConfig, branch: str) -> bool:
    if any(fnmatch.fnmatchcase(branch, pat) for pat in cfg.ignore_branches):
        return False
    if cfg.sync_branches is not None:
        return branch in cfg.sync_branches
    return True


def _list_local_branches(repo_root: Path) -> tuple[str, ...]:
    proc = _git(repo_root, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return tuple(line.strip() for line in proc.stdout.splitlines() if line.strip())


def _list_remote_branches(repo_root: Path, remote_name: str) -> tuple[str, ...]:
    prefix = f"refs/remotes/{remote_name}/"
    proc = _git(repo_root, "for-each-ref", "--format=%(refname)", prefix)
    branches: list[str] = []
    for line in proc.stdout.splitlines():
        full_ref = line.strip()
        if not full_ref.startswith(prefix):
            continue
        short = full_ref[len(prefix) :]
        if short and short != "HEAD":
            branches.append(short)
    return tuple(branches)


def _sort_branches(branches: set[str]) -> tuple[str, ...]:
    priority = {"main": 0, "feature/dev": 1}
    return tuple(sorted(branches, key=lambda b: (priority.get(b, 2), b)))


def _remote_exists(repo_root: Path, remote_name: str) -> bool:
    proc = _git(repo_root, "remote", "get-url", remote_name, check=False)
    return proc.returncode == 0


def _ref_sha(repo_root: Path, ref: str) -> str | None:
    proc = _git(repo_root, "rev-parse", "--verify", "--quiet", ref, check=False)
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and sha else None


def _tree_sha(repo_root: Path, commit_sha: str) -> str:
    return _git(repo_root, "rev-parse", f"{commit_sha}^{{tree}}").stdout.strip()


def _is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    proc = _git(repo_root, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    return proc.returncode == 0


def _resolve_full_sha(repo_root: Path, sha_prefix: str) -> str | None:
    proc = _git(repo_root, "rev-parse", "--verify", "--quiet", f"{sha_prefix}^{{commit}}", check=False)
    val = proc.stdout.strip()
    return val if proc.returncode == 0 and val else None


def _extract_synced_sources(repo_root: Path, text: str) -> tuple[str, ...]:
    matches = [*_TRAILER_SOURCE_RE.findall(text), *_LEGACY_SNAPSHOT_RE.findall(text)]
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in matches:
        full = _resolve_full_sha(repo_root, raw) or raw.lower()
        if full not in seen:
            seen.add(full)
            resolved.append(full)
    return tuple(resolved)


def _read_commit_history(repo_root: Path, rev: str) -> list[CommitRecord]:
    """按拓扑顺序从新到旧读取指定引用的提交历史及同步尾注。"""
    proc = _git(repo_root, "log", "--topo-order", "--format=%H%x00%T%x00%s%x00%B%x1e", rev)
    records: list[CommitRecord] = []
    for chunk in proc.stdout.split("\x1e"):
        stripped = chunk.strip("\n")
        if not stripped:
            continue
        parts = stripped.split("\x00", 3)
        if len(parts) != 4:
            continue
        sha, tree, subject, body = parts
        records.append(
            CommitRecord(
                sha=sha.strip(),
                tree=tree.strip(),
                subject=subject.strip(),
                body=body.strip(),
                synced_sources=_extract_synced_sources(repo_root, body),
            )
        )
    return records


def _fetch_remote(repo_root: Path, remote_name: str, branch: str | None = None, timeout: int = 30) -> None:
    if not _remote_exists(repo_root, remote_name):
        raise SyncBwtonError(f"未配置远端 '{remote_name}'")
    args = ["fetch", "--prune", remote_name]
    if branch:
        # 显式拉取目标分支到远程跟踪引用，确保本地新建分支也能正确刷新或感知缺失。
        proc = _git(
            repo_root,
            "ls-remote",
            "--heads",
            remote_name,
            f"refs/heads/{branch}",
            timeout=timeout,
        )
        if not proc.stdout.strip():
            _git(repo_root, "update-ref", "-d", f"refs/remotes/{remote_name}/{branch}", check=False)
            return
        args = ["fetch", remote_name, f"refs/heads/{branch}:refs/remotes/{remote_name}/{branch}"]
    try:
        _git(repo_root, *args, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise SyncBwtonError(f"连接远端 '{remote_name}' 超时（>{timeout}s）") from exc


def _find_bwton_sync_base(
    cfg: SyncConfig,
    branch: str,
    local_sha: str,
    bwton_sha: str,
) -> str | None:
    """在 bwton 分支历史中定位最近一次与 local 已对齐的基点提交。"""
    local_history = _read_commit_history(cfg.repo_root, local_sha)
    local_synced_bwton_shas: set[str] = set()
    for rec in local_history:
        local_synced_bwton_shas.update(rec.synced_sources)

    ref_bwton = _ref_sha(cfg.repo_root, f"refs/bwton-sync/bwton/{branch}")
    ref_local = _ref_sha(cfg.repo_root, f"refs/bwton-sync/local/{branch}")
    ref_pair_valid = bool(ref_bwton and ref_local and _is_ancestor(cfg.repo_root, ref_local, local_sha))

    bwton_history = _read_commit_history(cfg.repo_root, bwton_sha)
    for rec in bwton_history:
        if rec.sha in local_synced_bwton_shas:
            return rec.sha
        if _is_ancestor(cfg.repo_root, rec.sha, local_sha):
            return rec.sha
        for src_sha in rec.synced_sources:
            if _is_ancestor(cfg.repo_root, src_sha, local_sha):
                return rec.sha
        if ref_pair_valid and rec.sha == ref_bwton:
            return rec.sha

    # 兜底：若历史无尾注但某次历史提交树与当前本地树完全一致，以该提交作为基点。
    local_tree = _tree_sha(cfg.repo_root, local_sha)
    for rec in bwton_history:
        if rec.tree == local_tree:
            return rec.sha
    return None


def inspect_branch_state(cfg: SyncConfig, branch: str, *, fetch: bool = True) -> BranchSyncState:
    """评估指定分支在 local、origin 与 bwton 之间的树一致性与领先关系。"""
    if fetch and _remote_exists(cfg.repo_root, cfg.bwton_remote):
        _fetch_remote(cfg.repo_root, cfg.bwton_remote, branch=branch)

    local_sha = _ref_sha(cfg.repo_root, f"refs/heads/{branch}")
    bwton_sha = _ref_sha(cfg.repo_root, f"refs/remotes/{cfg.bwton_remote}/{branch}")
    origin_sha = _ref_sha(cfg.repo_root, f"refs/remotes/{cfg.origin_remote}/{branch}")

    if not local_sha or not bwton_sha:
        return BranchSyncState(
            branch=branch,
            local_sha=local_sha,
            bwton_sha=bwton_sha,
            origin_sha=origin_sha,
            trees_equal=False,
            bwton_base_sha=None,
            bwton_ahead_commits=(),
            local_ahead=bool(local_sha and not bwton_sha),
        )

    local_tree = _tree_sha(cfg.repo_root, local_sha)
    bwton_tree = _tree_sha(cfg.repo_root, bwton_sha)
    trees_equal = local_tree == bwton_tree
    base_sha = _find_bwton_sync_base(cfg, branch, local_sha, bwton_sha)

    ahead_commits: tuple[str, ...] = ()
    if base_sha and base_sha != bwton_sha:
        proc = _git(cfg.repo_root, "rev-list", "--reverse", f"{base_sha}..{bwton_sha}")
        ahead_commits = tuple(line.strip() for line in proc.stdout.splitlines() if line.strip())

    local_ahead = (not trees_equal) and (
        base_sha is None or _tree_sha(cfg.repo_root, base_sha) != local_tree
    )
    return BranchSyncState(
        branch=branch,
        local_sha=local_sha,
        bwton_sha=bwton_sha,
        origin_sha=origin_sha,
        trees_equal=trees_equal,
        bwton_base_sha=base_sha,
        bwton_ahead_commits=ahead_commits,
        local_ahead=local_ahead,
    )


def _record_sync_refs(cfg: SyncConfig, branch: str, local_sha: str, bwton_sha: str) -> None:
    _git(cfg.repo_root, "update-ref", f"refs/bwton-sync/local/{branch}", local_sha)
    _git(cfg.repo_root, "update-ref", f"refs/bwton-sync/bwton/{branch}", bwton_sha)


def _commit_tree(
    cfg: SyncConfig,
    tree_sha: str,
    parent_shas: tuple[str, ...],
    subject: str,
    body_paragraphs: tuple[str, ...],
    *,
    author_name: str,
    author_email: str,
) -> str:
    args = ["commit-tree", tree_sha]
    for parent in parent_shas:
        args.extend(["-p", parent])
    args.extend(["-m", subject])
    for para in body_paragraphs:
        if para.strip():
            args.extend(["-m", para.strip()])
    env_extra = {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
    }
    return _git(cfg.repo_root, *args, env_extra=env_extra).stdout.strip()


def _sync_env() -> dict[str, str]:
    return {"UHARNESS_BWTON_SYNC_ACTIVE": "1"}


def _resolve_new_bwton_parent(cfg: SyncConfig, branch: str, local_sha: str) -> tuple[str, ...]:
    """为首次推送到 bwton 的新分支选择最贴近分叉基点的 bwton 父提交。"""
    best: tuple[int, str] | None = None
    for other in _list_remote_branches(cfg.repo_root, cfg.bwton_remote):
        if other == branch:
            continue
        other_sha = _ref_sha(cfg.repo_root, f"refs/remotes/{cfg.bwton_remote}/{other}")
        if not other_sha:
            continue
        candidates = [other_sha]
        top_body = _git(cfg.repo_root, "log", "-1", "--format=%B", other_sha).stdout
        candidates.extend(_extract_synced_sources(cfg.repo_root, top_body))
        for cand in candidates:
            if not _resolve_full_sha(cfg.repo_root, cand):
                continue
            if _is_ancestor(cfg.repo_root, cand, local_sha):
                dist = int(_git(cfg.repo_root, "rev-list", "--count", f"{cand}..{local_sha}").stdout.strip())
                if best is None or dist < best[0]:
                    best = (dist, other_sha)
    if best is not None:
        return (best[1],)
    if branch != "main":
        bwton_main = _ref_sha(cfg.repo_root, f"refs/remotes/{cfg.bwton_remote}/main")
        if bwton_main:
            return (bwton_main,)
    return ()


def _resolve_new_local_parent(cfg: SyncConfig, branch: str, bwton_sha: str) -> tuple[str, ...]:
    """为首次从 bwton 拉取的新分支选择最贴近本地历史的分叉父提交。"""
    for rec in _read_commit_history(cfg.repo_root, bwton_sha):
        for cand in (rec.sha, *rec.synced_sources):
            full = _resolve_full_sha(cfg.repo_root, cand)
            if not full:
                continue
            contains = _git(cfg.repo_root, "branch", "--contains", full, check=False)
            if contains.returncode == 0 and contains.stdout.strip():
                return (full,)
    if branch != "main":
        local_main = _ref_sha(cfg.repo_root, "refs/heads/main")
        if local_main:
            return (local_main,)
    return ()


def push_branch_to_bwton(
    cfg: SyncConfig,
    branch: str,
    *,
    dry_run: bool = False,
    fetch: bool = True,
) -> str:
    """将本地分支最新代码树以 @bwton.com 快照提交并推送到 bwton。"""
    state = inspect_branch_state(cfg, branch, fetch=fetch)
    if not state.local_sha:
        raise SyncBwtonError(f"本地不存在分支 '{branch}'")

    if state.bwton_sha and state.trees_equal:
        _record_sync_refs(cfg, branch, state.local_sha, state.bwton_sha)
        return f"[bwton-sync] {branch}: 已与 {cfg.bwton_remote} 一致，无需推送"

    if state.bwton_sha and state.bwton_base_sha is None:
        raise SyncBwtonError(
            f"{cfg.bwton_remote}/{branch} 与本地分支历史无共同同步基点，已拒绝覆盖；请先人工核对或执行反向同步"
        )

    if state.bwton_ahead_commits:
        raise SyncBwtonError(
            f"{cfg.bwton_remote}/{branch} 存在 {len(state.bwton_ahead_commits)} 个尚未反向同步的提交，"
            f"请先执行 `python3 scripts/sync_bwton.py pull --branch {branch}`"
        )

    local_subject = _git(cfg.repo_root, "log", "-1", "--format=%s", state.local_sha).stdout.strip()
    local_tree = _tree_sha(cfg.repo_root, state.local_sha)

    parents: tuple[str, ...]
    if state.bwton_sha:
        parents = (state.bwton_sha,)
    else:
        parents = _resolve_new_bwton_parent(cfg, branch, state.local_sha)

    trailers = (
        f"Synced-From-Remote: {cfg.origin_remote}\n"
        f"Synced-Source-Commit: {state.local_sha}\n"
        f"Synced-Branch: {branch}"
    )

    if dry_run:
        return (
            f"[bwton-sync] [dry-run] {branch}: 将基于 local={state.local_sha[:7]} "
            f"以 {cfg.bwton_email} 生成快照并推送至 {cfg.bwton_remote}/{branch}"
        )

    snapshot_sha = _commit_tree(
        cfg,
        local_tree,
        parents,
        local_subject or f"sync: {branch} snapshot",
        (trailers,),
        author_name=cfg.bwton_name,
        author_email=cfg.bwton_email,
    )
    _git(
        cfg.repo_root,
        "push",
        cfg.bwton_remote,
        f"{snapshot_sha}:refs/heads/{branch}",
        env_extra=_sync_env(),
        timeout=60,
    )
    _git(
        cfg.repo_root,
        "update-ref",
        f"refs/remotes/{cfg.bwton_remote}/{branch}",
        snapshot_sha,
    )
    _record_sync_refs(cfg, branch, state.local_sha, snapshot_sha)
    return f"[bwton-sync] {branch}: 已同步至 {cfg.bwton_remote}/{branch} ({snapshot_sha[:7]})"


def _current_branch(repo_root: Path) -> str | None:
    proc = _git(repo_root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    val = proc.stdout.strip()
    return val if proc.returncode == 0 and val else None


def _ensure_clean_worktree(repo_root: Path) -> None:
    proc = _git(repo_root, "status", "--porcelain")
    if proc.stdout.strip():
        raise SyncBwtonError("工作区存在未提交改动，请先提交或暂存后再执行反向同步")


def _three_way_merge_tree(repo_root: Path, base_sha: str, ours_sha: str, theirs_sha: str) -> str:
    """在临时索引与工作目录中执行跨版本兼容的 Git 三方合并，返回合并后的 tree SHA。"""
    with tempfile.TemporaryDirectory(prefix="bwton-merge-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        wt_dir = tmp_path / "wt"
        wt_dir.mkdir()
        merge_env = {
            "GIT_INDEX_FILE": str(tmp_path / "index"),
            "GIT_WORK_TREE": str(wt_dir),
        }
        _git(repo_root, "read-tree", ours_sha, env_extra=merge_env)
        merge_proc = _git(
            repo_root,
            "merge-recursive",
            base_sha,
            "--",
            ours_sha,
            theirs_sha,
            env_extra=merge_env,
            check=False,
        )
        if merge_proc.returncode != 0:
            detail = merge_proc.stdout.strip() or merge_proc.stderr.strip() or f"exit={merge_proc.returncode}"
            raise SyncBwtonError(f"存在合并冲突，工作区未被改动：\n{detail}")
        return _git(repo_root, "write-tree", env_extra=merge_env).stdout.strip()


def _advance_local_branch(cfg: SyncConfig, branch: str, new_sha: str) -> None:
    cur = _current_branch(cfg.repo_root)
    if cur == branch:
        _git(cfg.repo_root, "merge", "--ff-only", new_sha, env_extra=_sync_env())
    else:
        _git(cfg.repo_root, "branch", "-f", branch, new_sha)


def _branch_has_upstream(repo_root: Path, branch: str) -> bool:
    proc = _git(repo_root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", f"{branch}@{{upstream}}", check=False)
    return proc.returncode == 0


def _is_branch_locally_synced(cfg: SyncConfig, branch: str, *, check_mirrors: bool) -> bool:
    """基于本地跟踪引用快速判断分支是否已与 bwton 及镜像对齐，避免切分支时触发无谓网络请求。"""
    local_sha = _ref_sha(cfg.repo_root, f"refs/heads/{branch}")
    bwton_sha = _ref_sha(cfg.repo_root, f"refs/remotes/{cfg.bwton_remote}/{branch}")
    if not local_sha or not bwton_sha:
        return False
    if _ref_sha(cfg.repo_root, f"refs/bwton-sync/local/{branch}") != local_sha:
        if _tree_sha(cfg.repo_root, local_sha) != _tree_sha(cfg.repo_root, bwton_sha):
            return False
    if check_mirrors:
        for remote in cfg.mirror_remotes:
            if _remote_exists(cfg.repo_root, remote) and _ref_sha(cfg.repo_root, f"refs/remotes/{remote}/{branch}") != local_sha:
                return False
    return True


def push_branch_to_mirrors(
    cfg: SyncConfig,
    branch: str,
    *,
    exclude_remote: str = "",
    skip_if_matching_sha: bool = False,
    dry_run: bool = False,
) -> list[str]:
    """将本地分支同步推送到非 bwton 镜像远端（如 origin / gitee）。"""
    local_sha = _ref_sha(cfg.repo_root, f"refs/heads/{branch}") if skip_if_matching_sha else None
    targets = [r for r in cfg.mirror_remotes if r != exclude_remote and _remote_exists(cfg.repo_root, r)]
    results: list[str] = []
    errors: list[str] = []
    for remote in targets:
        if local_sha and _ref_sha(cfg.repo_root, f"refs/remotes/{remote}/{branch}") == local_sha:
            continue
        if dry_run:
            results.append(f"[bwton-sync] [dry-run] {branch}: 将推送至镜像远端 {remote}/{branch}")
            continue
        try:
            _git(
                cfg.repo_root,
                "push",
                remote,
                f"refs/heads/{branch}:refs/heads/{branch}",
                env_extra=_sync_env(),
                timeout=60,
            )
            results.append(f"[bwton-sync] {branch}: 已推送至 {remote}/{branch}")
        except SyncBwtonError as exc:
            errors.append(f"{remote}: {exc}")
    if errors:
        raise SyncBwtonError("; ".join(errors))
    return results


def pull_branch_from_bwton(
    cfg: SyncConfig,
    branch: str,
    *,
    push_origin: bool = False,
    dry_run: bool = False,
    fetch: bool = True,
) -> str:
    """将 bwton 分支新增改动反向三方合并到本地分支（使用 fanqbu@163.com）。"""
    state = inspect_branch_state(cfg, branch, fetch=fetch)
    if not state.bwton_sha:
        raise SyncBwtonError(f"远端 {cfg.bwton_remote} 不存在分支 '{branch}'")

    if not state.local_sha:
        if dry_run:
            return f"[bwton-sync] [dry-run] {branch}: 将基于 {cfg.bwton_remote}/{branch} 创建本地分支"
        bwton_tree = _tree_sha(cfg.repo_root, state.bwton_sha)
        subject = _git(cfg.repo_root, "log", "-1", "--format=%s", state.bwton_sha).stdout.strip()
        trailers = (
            f"Synced-From-Remote: {cfg.bwton_remote}\n"
            f"Synced-Source-Commit: {state.bwton_sha}\n"
            f"Synced-Branch: {branch}"
        )
        new_local = _commit_tree(
            cfg,
            bwton_tree,
            _resolve_new_local_parent(cfg, branch, state.bwton_sha),
            subject or f"sync: import {branch} from {cfg.bwton_remote}",
            (trailers,),
            author_name=cfg.origin_name,
            author_email=cfg.origin_email,
        )
        _git(cfg.repo_root, "branch", branch, new_local)
        _record_sync_refs(cfg, branch, new_local, state.bwton_sha)
        if push_origin:
            push_branch_to_mirrors(cfg, branch, dry_run=dry_run)
        return f"[bwton-sync] {branch}: 已从 {cfg.bwton_remote} 创建本地分支 ({new_local[:7]})"

    if state.trees_equal or not state.bwton_ahead_commits:
        _record_sync_refs(cfg, branch, state.local_sha, state.bwton_sha)
        return f"[bwton-sync] {branch}: {cfg.bwton_remote} 无新增提交，无需反向同步"

    if not state.bwton_base_sha:
        raise SyncBwtonError(
            f"{cfg.bwton_remote}/{branch} 与本地分支无共同同步基点，无法自动三方合并"
        )

    cur = _current_branch(cfg.repo_root)
    if cur == branch and not dry_run:
        _ensure_clean_worktree(cfg.repo_root)

    merged_tree = _three_way_merge_tree(
        cfg.repo_root,
        state.bwton_base_sha,
        state.local_sha,
        state.bwton_sha,
    )
    commits_summary = _git(
        cfg.repo_root,
        "log",
        "--oneline",
        f"{state.bwton_base_sha}..{state.bwton_sha}",
    ).stdout.strip()
    top_subject = _git(cfg.repo_root, "log", "-1", "--format=%s", state.bwton_sha).stdout.strip()
    subject = (
        top_subject
        if len(state.bwton_ahead_commits) == 1 and top_subject
        else f"chore(sync): reverse-sync {len(state.bwton_ahead_commits)} commits from {cfg.bwton_remote}/{branch}"
    )

    if dry_run:
        return (
            f"[bwton-sync] [dry-run] {branch}: 将把 {cfg.bwton_remote}/{branch} 的 "
            f"{len(state.bwton_ahead_commits)} 个提交反向合并到本地 ({cfg.origin_email})"
        )

    trailers = (
        f"Synced-From-Remote: {cfg.bwton_remote}\n"
        f"Synced-Source-Commit: {state.bwton_sha}\n"
        f"Synced-Branch: {branch}"
    )
    new_local = _commit_tree(
        cfg,
        merged_tree,
        (state.local_sha,),
        subject,
        (f"Pulled commits:\n{commits_summary}", trailers),
        author_name=cfg.origin_name,
        author_email=cfg.origin_email,
    )
    _advance_local_branch(cfg, branch, new_local)
    _record_sync_refs(cfg, branch, new_local, state.bwton_sha)

    if push_origin and cfg.mirror_remotes:
        pushed_msgs = push_branch_to_mirrors(cfg, branch, dry_run=dry_run)
        pushed_remotes = ", ".join(r for r in cfg.mirror_remotes if _remote_exists(cfg.repo_root, r))
        if pushed_msgs and pushed_remotes:
            return (
                f"[bwton-sync] {branch}: 已反向同步 {len(state.bwton_ahead_commits)} 个提交 "
                f"({new_local[:7]}) 并推送到 {pushed_remotes}"
            )

    return (
        f"[bwton-sync] {branch}: 已反向同步 {len(state.bwton_ahead_commits)} 个提交到本地 "
        f"({new_local[:7]})"
    )


def sync_branch_bidirectional(
    cfg: SyncConfig,
    branch: str,
    *,
    push_origin: bool = False,
    dry_run: bool = False,
    fetch: bool = True,
) -> list[str]:
    """双向同步：若 bwton 领先则先反向合并到本地，再将合并结果或本地新改动正向推回 bwton。"""
    messages: list[str] = []
    state = inspect_branch_state(cfg, branch, fetch=fetch)
    if state.bwton_ahead_commits or (state.bwton_sha and not state.local_sha):
        messages.append(
            pull_branch_from_bwton(cfg, branch, push_origin=push_origin, dry_run=dry_run, fetch=False)
        )
    elif push_origin and state.local_sha and cfg.mirror_remotes:
        messages.extend(push_branch_to_mirrors(cfg, branch, dry_run=dry_run))

    # 若双方曾同时修改或本地本就领先，反向合并后的最新树需再正向推回 bwton。
    after_state = inspect_branch_state(cfg, branch, fetch=False)
    if not after_state.trees_equal and after_state.local_sha:
        messages.append(push_branch_to_bwton(cfg, branch, dry_run=dry_run, fetch=False))
    elif not messages:
        messages.append(f"[bwton-sync] {branch}: 双向已一致，无需操作")
    return messages


def install_hooks(cfg: SyncConfig) -> str:
    """将仓库 Git core.hooksPath 设为 .githooks 并确保钩子脚本可执行。"""
    hooks_dir = cfg.repo_root / ".githooks"
    if not hooks_dir.is_dir():
        raise SyncBwtonError(f"缺少钩子目录：{hooks_dir}")
    missing = [name for name in HOOK_NAMES if not (hooks_dir / name).is_file()]
    if missing:
        raise SyncBwtonError(f".githooks 缺少钩子脚本：{', '.join(missing)}")
    for name in HOOK_NAMES:
        hook_path = hooks_dir / name
        hook_path.chmod(hook_path.stat().st_mode | 0o111)
    _git(cfg.repo_root, "config", "--local", "core.hooksPath", ".githooks")
    return f"[bwton-sync] 已启用仓库级 Git 钩子：core.hooksPath=.githooks ({', '.join(HOOK_NAMES)})"


def format_status(cfg: SyncConfig, branches: tuple[str, ...], *, fetch: bool = True) -> str:
    """生成分支与钩子状态的只读报告。"""
    hooks_path = _git_config_value(cfg.repo_root, "core.hooksPath", "<default:.git/hooks>")
    mirrors_label = ",".join(cfg.mirror_remotes) if cfg.mirror_remotes else cfg.origin_remote
    lines = [
        f"hooksPath={hooks_path} | bwton={cfg.bwton_remote} ({cfg.bwton_email}) | "
        f"mirrors={mirrors_label} ({cfg.origin_email})"
    ]
    for branch in branches:
        if fetch and _remote_exists(cfg.repo_root, cfg.bwton_remote):
            _fetch_remote(cfg.repo_root, cfg.bwton_remote, branch=branch)
        state = inspect_branch_state(cfg, branch, fetch=False)
        l_short = state.local_sha[:7] if state.local_sha else "missing"
        b_short = state.bwton_sha[:7] if state.bwton_sha else "missing"
        mirror_parts: list[str] = []
        for remote in cfg.mirror_remotes or (cfg.origin_remote,):
            r_sha = _ref_sha(cfg.repo_root, f"refs/remotes/{remote}/{branch}")
            mirror_parts.append(f"{remote}={r_sha[:7] if r_sha else 'missing'}")
        parity = "tree-equal" if state.trees_equal else "tree-diff"
        lines.append(
            f"- {branch}: local={l_short} {' '.join(mirror_parts)} bwton={b_short} | {parity} | "
            f"bwton_ahead={len(state.bwton_ahead_commits)} local_ahead={state.local_ahead}"
        )
    return "\n".join(lines)


def _discover_target_branches(
    cfg: SyncConfig,
    explicit: list[str] | None,
    mode: str,
    *,
    fetch: bool,
) -> tuple[str, ...]:
    if explicit:
        return tuple(explicit)
    if fetch and _remote_exists(cfg.repo_root, cfg.bwton_remote):
        _fetch_remote(cfg.repo_root, cfg.bwton_remote, branch=None)

    if cfg.sync_branches is not None:
        return tuple(b for b in cfg.sync_branches if _should_sync_branch(cfg, b))

    local_set = set(_list_local_branches(cfg.repo_root))
    bwton_set = set(_list_remote_branches(cfg.repo_root, cfg.bwton_remote))
    if mode == "push":
        candidates = local_set
    elif mode == "pull":
        candidates = bwton_set
    else:
        candidates = local_set | bwton_set
    return _sort_branches({b for b in candidates if _should_sync_branch(cfg, b)})


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="origin 与 bwton 双向镜像同步工具")
    parser.add_argument("--repo-root", type=Path, default=None, help="Git 仓库根目录（默认自动探测）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="查看本地、origin 与 bwton 同步状态")
    p_status.add_argument("--branch", action="append", help="指定分支（可多次传参）")
    p_status.add_argument("--no-fetch", action="store_true", help="跳过远端 fetch，仅查本地跟踪引用")

    p_push = sub.add_parser("push", help="正向同步：将本地分支最新树以 @bwton.com 推送到 bwton")
    p_push.add_argument("--branch", action="append", help="指定分支（默认配置的 syncBranches）")
    p_push.add_argument("--dry-run", action="store_true")
    p_push.add_argument("--from-hook", default="", help="由 Git 钩子调用时传入来源钩子名")
    p_push.add_argument("--source-remote", default="", help="由 pre-push 传入正在推送的目标远端名")
    p_push.add_argument("--push-mirrors", action="store_true", help="同时将分支推送到所有镜像远端（如 origin/gitee）")

    p_pull = sub.add_parser("pull", aliases=["reverse"], help="反向同步：从 bwton 拉取新增提交并三方合并到本地")
    p_pull.add_argument("--branch", action="append", help="指定分支（默认自动发现全部）")
    p_pull.add_argument("--push-origin", "--push-mirrors", dest="push_origin", action="store_true", help="反向合并完成后同步推送到所有镜像远端（origin/gitee）")
    p_pull.add_argument("--dry-run", action="store_true")

    p_sync = sub.add_parser("sync", help="双向同步：先拉取 bwton 新增提交，再将差异推回 bwton")
    p_sync.add_argument("--branch", action="append", help="指定分支（默认自动发现全部）")
    p_sync.add_argument("--push-origin", "--push-mirrors", dest="push_origin", action="store_true", help="同步完成后同时推送本地分支到所有镜像远端（origin/gitee）")
    p_sync.add_argument("--dry-run", action="store_true")

    sub.add_parser("install-hooks", help="启用 .githooks/ 下的自动同步钩子")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        repo_root = resolve_repo_root(args.repo_root)
        cfg = load_sync_config(repo_root)

        if args.command == "install-hooks":
            print(install_hooks(cfg))
            return 0

        if args.command == "status":
            do_fetch = not args.no_fetch
            branches = _discover_target_branches(cfg, args.branch, "status", fetch=do_fetch)
            print(format_status(cfg, branches, fetch=bool(args.branch and do_fetch)))
            return 0

        if args.command == "push":
            target_branches: tuple[str, ...]
            if args.branch:
                target_branches = tuple(
                    b
                    for b in args.branch
                    if (not args.from_hook or _should_sync_branch(cfg, b))
                    and _ref_sha(cfg.repo_root, f"refs/heads/{b}")
                )
                fetch_each = True
            else:
                target_branches = _discover_target_branches(cfg, None, "push", fetch=True)
                fetch_each = False

            mirror_errors: list[str] = []
            for branch in target_branches:
                has_upstream = _branch_has_upstream(cfg.repo_root, branch)
                should_sync_mirrors = args.push_mirrors or (
                    cfg.sync_mirrors_on_push
                    and len(cfg.mirror_remotes) >= 1
                    and (
                        args.from_hook in ("pre-push", "post-merge", "post-rewrite")
                        or (args.from_hook == "post-checkout" and has_upstream)
                    )
                )
                if args.from_hook == "post-checkout" and _is_branch_locally_synced(
                    cfg, branch, check_mirrors=should_sync_mirrors
                ):
                    continue
                print(push_branch_to_bwton(cfg, branch, dry_run=args.dry_run, fetch=fetch_each))
                if should_sync_mirrors:
                    try:
                        for line in push_branch_to_mirrors(
                            cfg,
                            branch,
                            exclude_remote=args.source_remote,
                            skip_if_matching_sha=args.from_hook in ("post-merge", "post-rewrite", "post-checkout"),
                            dry_run=args.dry_run,
                        ):
                            print(line)
                    except SyncBwtonError as exc:
                        mirror_errors.append(f"{branch}: {exc}")
            if mirror_errors:
                raise SyncBwtonError("部分镜像远端同步失败：" + "; ".join(mirror_errors))
            return 0

        if args.command in ("pull", "reverse"):
            branches = _discover_target_branches(cfg, args.branch, "pull", fetch=not args.branch)
            for branch in branches:
                print(
                    pull_branch_from_bwton(
                        cfg,
                        branch,
                        push_origin=args.push_origin,
                        dry_run=args.dry_run,
                        fetch=bool(args.branch),
                    )
                )
            return 0

        if args.command == "sync":
            branches = _discover_target_branches(cfg, args.branch, "sync", fetch=not args.branch)
            for branch in branches:
                for line in sync_branch_bidirectional(
                    cfg,
                    branch,
                    push_origin=args.push_origin,
                    dry_run=args.dry_run,
                    fetch=bool(args.branch),
                ):
                    print(line)
            return 0
    except SyncBwtonError as exc:
        print(f"[bwton-sync] 错误：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
