"""scripts/sync_bwton.py 与 .githooks 双向镜像同步端到端回归测试。"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import sync_bwton  # noqa: E402

_BWTON_PRE_RECEIVE = """#!/usr/bin/env python3
import subprocess
import sys

for line in sys.stdin:
    parts = line.strip().split()
    if len(parts) != 3:
        continue
    old_sha, new_sha, ref = parts
    if new_sha == "0" * 40:
        continue
    rev_range = new_sha if old_sha == "0" * 40 else f"{old_sha}..{new_sha}"
    out = subprocess.check_output(
        ["git", "log", "--format=%H %ae %ce", rev_range],
        text=True,
    )
    for row in out.splitlines():
        sha, ae, ce = row.split()
        if not ae.endswith("@bwton.com") or not ce.endswith("@bwton.com"):
            sys.stderr.write(f"提交 {sha} 的邮箱 {ae}/{ce} 不是 @bwton.com。请修正提交的 Author 和 Committer 邮箱；本次推送整体拒绝。\\n")
            sys.exit(1)
"""


def _run_git(cwd: Path, *args: str, env_extra: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc


class SyncBwtonIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test-sync-bwton-"))
        self.origin_bare = self.tmp / "origin.git"
        self.bwton_bare = self.tmp / "bwton.git"
        self.work_origin = self.tmp / "work-origin"
        self.work_bwton = self.tmp / "work-bwton"

        _run_git(self.tmp, "init", "--bare", "--initial-branch=main", str(self.origin_bare))
        _run_git(self.tmp, "init", "--bare", "--initial-branch=main", str(self.bwton_bare))

        pre_receive = self.bwton_bare / "hooks" / "pre-receive"
        pre_receive.write_text(_BWTON_PRE_RECEIVE, encoding="utf-8")
        pre_receive.chmod(pre_receive.stat().st_mode | stat.S_IXUSR)

        # 初始化主工作副本（模拟 fanqbu@163.com 在 origin 工作）。
        _run_git(self.tmp, "clone", str(self.origin_bare), str(self.work_origin))
        _run_git(self.work_origin, "config", "user.name", "bufanqi")
        _run_git(self.work_origin, "config", "user.email", "fanqbu@163.com")
        _run_git(self.work_origin, "remote", "add", "bwton", str(self.bwton_bare))

        # 放入项目脚本与钩子（模拟仓库内自带脚本）。
        (self.work_origin / "scripts").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "scripts" / "sync_bwton.py", self.work_origin / "scripts" / "sync_bwton.py")
        shutil.copytree(REPO_ROOT / ".githooks", self.work_origin / ".githooks")
        for hook in (self.work_origin / ".githooks").iterdir():
            hook.chmod(hook.stat().st_mode | stat.S_IXUSR)

        (self.work_origin / "README.md").write_text("init\n", encoding="utf-8")
        _run_git(self.work_origin, "add", ".")
        _run_git(
            self.work_origin,
            "commit",
            "-m",
            "feat(project): init",
            env_extra={
                "GIT_AUTHOR_EMAIL": "bufanqi@bwton.com",
                "GIT_COMMITTER_EMAIL": "bufanqi@bwton.com",
            },
        )
        _run_git(self.work_origin, "push", "-u", "origin", "main")
        _run_git(self.work_origin, "push", "-u", "bwton", "main")

        _run_git(self.work_origin, "checkout", "-b", "feature/dev")
        (self.work_origin / "app.py").write_text("v1\n", encoding="utf-8")
        _run_git(self.work_origin, "add", "app.py")
        _run_git(self.work_origin, "commit", "-m", "feat: add app v1 (163 email)")
        _run_git(self.work_origin, "push", "-u", "origin", "feature/dev")

        # 安装仓库级钩子。
        rc = sync_bwton.main(["--repo-root", str(self.work_origin), "install-hooks"])
        self.assertEqual(rc, 0)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _clone_bwton_peer(self) -> Path:
        if self.work_bwton.exists():
            shutil.rmtree(self.work_bwton)
        _run_git(self.tmp, "clone", "-b", "feature/dev", str(self.bwton_bare), str(self.work_bwton))
        _run_git(self.work_bwton, "config", "user.name", "teammate")
        _run_git(self.work_bwton, "config", "user.email", "teammate@bwton.com")
        return self.work_bwton

    def test_forward_push_accepts_163_history_via_bwton_snapshot(self) -> None:
        rc = sync_bwton.main(["--repo-root", str(self.work_origin), "push", "--branch", "feature/dev"])
        self.assertEqual(rc, 0)

        # bwton 上应成功接收且提交邮箱全部为 @bwton.com。
        emails = _run_git(self.bwton_bare, "log", "--format=%ae|%ce", "refs/heads/feature/dev").stdout.splitlines()
        self.assertTrue(emails)
        for line in emails:
            self.assertEqual(line, "bufanqi@bwton.com|bufanqi@bwton.com")

        # origin 历史保持 fanqbu@163.com 不变。
        origin_head_email = _run_git(self.origin_bare, "log", "-1", "--format=%ae|%ce", "refs/heads/feature/dev").stdout.strip()
        self.assertEqual(origin_head_email, "fanqbu@163.com|fanqbu@163.com")

        # 再次推送幂等。
        cfg = sync_bwton.load_sync_config(self.work_origin)
        msg = sync_bwton.push_branch_to_bwton(cfg, "feature/dev")
        self.assertIn("无需推送", msg)

    def test_commit_and_push_hooks_auto_sync_to_bwton(self) -> None:
        # 先首次同步基线。
        self.assertEqual(sync_bwton.main(["--repo-root", str(self.work_origin), "push"]), 0)

        # git commit 触发 post-commit 自动同步到 bwton。
        (self.work_origin / "app.py").write_text("v2\n", encoding="utf-8")
        _run_git(self.work_origin, "add", "app.py")
        commit_proc = _run_git(self.work_origin, "commit", "-m", "feat: update app to v2")
        self.assertIn("已同步至 bwton/feature/dev", commit_proc.stdout + commit_proc.stderr)

        bwton_app = _run_git(self.bwton_bare, "show", "refs/heads/feature/dev:app.py").stdout
        self.assertEqual(bwton_app, "v2\n")

        # 模拟离线 commit 后再 git push origin 触发 pre-push 自动补同步。
        (self.work_origin / "app.py").write_text("v3\n", encoding="utf-8")
        _run_git(self.work_origin, "add", "app.py")
        _run_git(
            self.work_origin,
            "commit",
            "-m",
            "feat: update app to v3",
            env_extra={"UHARNESS_SKIP_BWTON_SYNC": "1"},
        )
        push_proc = _run_git(self.work_origin, "push", "origin", "feature/dev")
        self.assertIn("已同步至 bwton/feature/dev", push_proc.stdout + push_proc.stderr)
        self.assertEqual(_run_git(self.bwton_bare, "show", "refs/heads/feature/dev:app.py").stdout, "v3\n")
        self.assertEqual(_run_git(self.origin_bare, "show", "refs/heads/feature/dev:app.py").stdout, "v3\n")

    def test_reverse_sync_and_bidirectional_three_way_merge(self) -> None:
        self.assertEqual(sync_bwton.main(["--repo-root", str(self.work_origin), "push"]), 0)

        # 1) 在 bwton 侧直接提交新改动（模拟反向修改）。
        peer = self._clone_bwton_peer()
        (peer / "bwton_only.txt").write_text("from bwton\n", encoding="utf-8")
        _run_git(peer, "add", "bwton_only.txt")
        _run_git(peer, "commit", "-m", "feat(bwton): add bwton_only.txt")
        _run_git(peer, "push", "origin", "feature/dev")

        # 2) 本地也同时修改另一个文件（不冲突），验证双向合并及先阻断直接覆盖。
        (self.work_origin / "local_only.txt").write_text("from origin\n", encoding="utf-8")
        _run_git(self.work_origin, "add", "local_only.txt")
        # 此时 post-commit 会因 bwton 有未拉取提交而保护性拒绝覆盖，保留本地提交。
        commit_proc = _run_git(self.work_origin, "commit", "-m", "feat(origin): add local_only.txt")
        self.assertIn("尚未反向同步的提交", commit_proc.stdout + commit_proc.stderr)

        # 3) 执行双向 sync：先反向三方合并到 local（fanqbu@163.com），再推回 bwton（bufanqi@bwton.com）。
        self.assertEqual(
            sync_bwton.main(["--repo-root", str(self.work_origin), "sync", "--branch", "feature/dev", "--push-origin"]),
            0,
        )
        self.assertEqual((self.work_origin / "bwton_only.txt").read_text(encoding="utf-8"), "from bwton\n")
        self.assertEqual((self.work_origin / "local_only.txt").read_text(encoding="utf-8"), "from origin\n")
        self.assertEqual(_run_git(self.bwton_bare, "show", "refs/heads/feature/dev:local_only.txt").stdout, "from origin\n")
        self.assertEqual(_run_git(self.origin_bare, "show", "refs/heads/feature/dev:bwton_only.txt").stdout, "from bwton\n")

        # 4) 验证下一轮本地提交可继续无阻塞同步到 bwton（无 ping-pong 回环）。
        (self.work_origin / "app.py").write_text("v4\n", encoding="utf-8")
        _run_git(self.work_origin, "add", "app.py")
        next_commit = _run_git(self.work_origin, "commit", "-m", "feat: app v4 after sync")
        self.assertIn("已同步至 bwton/feature/dev", next_commit.stdout + next_commit.stderr)
        self.assertEqual(_run_git(self.bwton_bare, "show", "refs/heads/feature/dev:app.py").stdout, "v4\n")

    def test_reverse_sync_conflict_keeps_worktree_clean(self) -> None:
        self.assertEqual(sync_bwton.main(["--repo-root", str(self.work_origin), "push"]), 0)

        peer = self._clone_bwton_peer()
        (peer / "app.py").write_text("bwton conflict\n", encoding="utf-8")
        _run_git(peer, "add", "app.py")
        _run_git(peer, "commit", "-m", "feat: bwton edit app.py")
        _run_git(peer, "push", "origin", "feature/dev")

        (self.work_origin / "app.py").write_text("origin conflict\n", encoding="utf-8")
        _run_git(self.work_origin, "add", "app.py")
        _run_git(self.work_origin, "commit", "-m", "feat: origin edit app.py", env_extra={"UHARNESS_SKIP_BWTON_SYNC": "1"})

        rc = sync_bwton.main(["--repo-root", str(self.work_origin), "pull", "--branch", "feature/dev"])
        self.assertEqual(rc, 1)
        # 冲突时保持工作区干净，不破坏本地文件。
        self.assertEqual(_run_git(self.work_origin, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual((self.work_origin / "app.py").read_text(encoding="utf-8"), "origin conflict\n")

    def test_pre_push_does_not_block_origin_when_bwton_unreachable(self) -> None:
        self.assertEqual(sync_bwton.main(["--repo-root", str(self.work_origin), "push"]), 0)
        _run_git(self.work_origin, "remote", "set-url", "bwton", str(self.tmp / "missing-bwton.git"))

        (self.work_origin / "app.py").write_text("offline\n", encoding="utf-8")
        _run_git(self.work_origin, "add", "app.py")
        _run_git(self.work_origin, "commit", "-m", "feat: offline commit")
        push_proc = _run_git(self.work_origin, "push", "origin", "feature/dev")
        self.assertIn("继续放行本次 origin 推送", push_proc.stderr)
        self.assertEqual(_run_git(self.origin_bare, "show", "refs/heads/feature/dev:app.py").stdout, "offline\n")

    def test_new_branches_auto_supported_both_directions_without_config(self) -> None:
        self.assertEqual(sync_bwton.main(["--repo-root", str(self.work_origin), "push"]), 0)

        # 1) 本地新建分支 feat/topic-a：无需任何配置，commit 与 push origin 自动创建并同步 bwton/feat/topic-a。
        _run_git(self.work_origin, "checkout", "-b", "feat/topic-a")
        (self.work_origin / "topic_a.txt").write_text("topic-a\n", encoding="utf-8")
        _run_git(self.work_origin, "add", "topic_a.txt")
        commit_proc = _run_git(self.work_origin, "commit", "-m", "feat: add topic-a")
        self.assertIn("已同步至 bwton/feat/topic-a", commit_proc.stdout + commit_proc.stderr)
        _run_git(self.work_origin, "push", "-u", "origin", "feat/topic-a")
        self.assertEqual(_run_git(self.bwton_bare, "show", "refs/heads/feat/topic-a:topic_a.txt").stdout, "topic-a\n")

        # 2) bwton 侧新建分支 feat/topic-b：无需传 --branch 与任何配置，pull 自动发现并同步到本地与 origin。
        peer = self._clone_bwton_peer()
        _run_git(peer, "checkout", "-b", "feat/topic-b")
        (peer / "topic_b.txt").write_text("topic-b\n", encoding="utf-8")
        _run_git(peer, "add", "topic_b.txt")
        _run_git(peer, "commit", "-m", "feat: add topic-b on bwton")
        _run_git(peer, "push", "origin", "feat/topic-b")

        self.assertEqual(sync_bwton.main(["--repo-root", str(self.work_origin), "pull", "--push-origin"]), 0)
        self.assertEqual(_run_git(self.origin_bare, "show", "refs/heads/feat/topic-b:topic_b.txt").stdout, "topic-b\n")
        self.assertEqual(
            _run_git(self.origin_bare, "log", "-1", "--format=%ae|%ce", "refs/heads/feat/topic-b").stdout.strip(),
            "fanqbu@163.com|fanqbu@163.com",
        )

    def test_multi_mirror_origin_gitee_and_bwton_sync(self) -> None:
        gitee_bare = self.tmp / "gitee.git"
        _run_git(self.tmp, "init", "--bare", "--initial-branch=main", str(gitee_bare))
        _run_git(self.work_origin, "remote", "add", "gitee", str(gitee_bare))
        _run_git(self.work_origin, "push", "gitee", "main")
        _run_git(self.work_origin, "push", "gitee", "feature/dev")
        self.assertEqual(sync_bwton.main(["--repo-root", str(self.work_origin), "push"]), 0)

        # 1) 本地离线提交后仅 push origin，自动把 bwton 与 gitee 一并同步。
        (self.work_origin / "app.py").write_text("v-mirror\n", encoding="utf-8")
        _run_git(self.work_origin, "add", "app.py")
        _run_git(
            self.work_origin,
            "commit",
            "-m",
            "feat: mirror test",
            env_extra={"UHARNESS_SKIP_BWTON_SYNC": "1"},
        )
        _run_git(self.work_origin, "push", "origin", "feature/dev")
        self.assertEqual(_run_git(self.origin_bare, "show", "refs/heads/feature/dev:app.py").stdout, "v-mirror\n")
        self.assertEqual(_run_git(gitee_bare, "show", "refs/heads/feature/dev:app.py").stdout, "v-mirror\n")
        self.assertEqual(_run_git(self.bwton_bare, "show", "refs/heads/feature/dev:app.py").stdout, "v-mirror\n")

        # 2) bwton 侧新增提交后执行 pull --push-mirrors，同时更新本地、origin 与 gitee。
        peer = self._clone_bwton_peer()
        (peer / "from_bwton_3way.txt").write_text("ok\n", encoding="utf-8")
        _run_git(peer, "add", "from_bwton_3way.txt")
        _run_git(peer, "commit", "-m", "feat: bwton 3way")
        _run_git(peer, "push", "origin", "feature/dev")

        self.assertEqual(
            sync_bwton.main(["--repo-root", str(self.work_origin), "pull", "--branch", "feature/dev", "--push-mirrors"]),
            0,
        )
        self.assertEqual(_run_git(self.origin_bare, "show", "refs/heads/feature/dev:from_bwton_3way.txt").stdout, "ok\n")
        self.assertEqual(_run_git(gitee_bare, "show", "refs/heads/feature/dev:from_bwton_3way.txt").stdout, "ok\n")

    def test_checkout_new_remote_branch_auto_syncs_to_bwton_and_mirrors(self) -> None:
        gitee_bare = self.tmp / "gitee.git"
        _run_git(self.tmp, "init", "--bare", "--initial-branch=main", str(gitee_bare))
        _run_git(self.work_origin, "remote", "add", "gitee", str(gitee_bare))
        _run_git(self.work_origin, "push", "gitee", "main")
        self.assertEqual(sync_bwton.main(["--repo-root", str(self.work_origin), "push"]), 0)

        # 远端 origin 新建分支 feat/from-origin（此时 bwton 与 gitee 均没有该分支）。
        peer_origin = self.tmp / "peer-origin"
        _run_git(self.tmp, "clone", str(self.origin_bare), str(peer_origin))
        _run_git(peer_origin, "config", "user.name", "bufanqi")
        _run_git(peer_origin, "config", "user.email", "fanqbu@163.com")
        _run_git(peer_origin, "checkout", "-b", "feat/from-origin", "main")
        (peer_origin / "remote_new.txt").write_text("hello\n", encoding="utf-8")
        _run_git(peer_origin, "add", "remote_new.txt")
        _run_git(peer_origin, "commit", "-m", "feat: new branch on origin")
        _run_git(peer_origin, "push", "origin", "feat/from-origin")

        _run_git(self.work_origin, "fetch", "origin")
        co_proc = _run_git(self.work_origin, "checkout", "-b", "feat/from-origin", "origin/feat/from-origin")
        self.assertIn("已同步至 bwton/feat/from-origin", co_proc.stdout + co_proc.stderr)
        self.assertEqual(_run_git(self.bwton_bare, "show", "refs/heads/feat/from-origin:remote_new.txt").stdout, "hello\n")
        self.assertEqual(_run_git(gitee_bare, "show", "refs/heads/feat/from-origin:remote_new.txt").stdout, "hello\n")

        # 切到纯本地未跟踪分支时，不应提前推送到 origin/gitee。
        _run_git(self.work_origin, "checkout", "-b", "feat/local-scratch", "main")
        self.assertEqual(_run_git(self.origin_bare, "rev-parse", "--verify", "--quiet", "refs/heads/feat/local-scratch", check=False).returncode, 1)
        self.assertEqual(_run_git(gitee_bare, "rev-parse", "--verify", "--quiet", "refs/heads/feat/local-scratch", check=False).returncode, 1)

    def test_pull_merge_and_pull_rebase_auto_sync_to_bwton_and_mirrors(self) -> None:
        gitee_bare = self.tmp / "gitee.git"
        _run_git(self.tmp, "init", "--bare", "--initial-branch=main", str(gitee_bare))
        _run_git(self.work_origin, "remote", "add", "gitee", str(gitee_bare))
        _run_git(self.work_origin, "push", "gitee", "main")
        _run_git(self.work_origin, "push", "gitee", "feature/dev")
        self.assertEqual(sync_bwton.main(["--repo-root", str(self.work_origin), "push"]), 0)

        # 1) 另一端推送新提交到 origin/feature/dev，本机 git pull（fast-forward/post-merge）自动同步 bwton 与 gitee。
        peer_origin = self.tmp / "peer-origin-pull"
        _run_git(self.tmp, "clone", "-b", "feature/dev", str(self.origin_bare), str(peer_origin))
        _run_git(peer_origin, "config", "user.name", "bufanqi")
        _run_git(peer_origin, "config", "user.email", "fanqbu@163.com")
        (peer_origin / "pulled_ff.txt").write_text("ff\n", encoding="utf-8")
        _run_git(peer_origin, "add", "pulled_ff.txt")
        _run_git(peer_origin, "commit", "-m", "feat: remote ff commit")
        _run_git(peer_origin, "push", "origin", "feature/dev")

        pull_proc = _run_git(self.work_origin, "pull", "origin", "feature/dev")
        self.assertIn("已同步至 bwton/feature/dev", pull_proc.stdout + pull_proc.stderr)
        self.assertEqual(_run_git(self.bwton_bare, "show", "refs/heads/feature/dev:pulled_ff.txt").stdout, "ff\n")
        self.assertEqual(_run_git(gitee_bare, "show", "refs/heads/feature/dev:pulled_ff.txt").stdout, "ff\n")

        # 2) git pull --rebase（post-rewrite rebase）自动同步 bwton、origin 与 gitee。
        (peer_origin / "pulled_rebase.txt").write_text("rebased-remote\n", encoding="utf-8")
        _run_git(peer_origin, "add", "pulled_rebase.txt")
        _run_git(peer_origin, "commit", "-m", "feat: remote commit before rebase")
        _run_git(peer_origin, "push", "origin", "feature/dev")

        (self.work_origin / "local_rebased.txt").write_text("local-ahead\n", encoding="utf-8")
        _run_git(self.work_origin, "add", "local_rebased.txt")
        _run_git(self.work_origin, "commit", "-m", "feat: local commit before rebase", env_extra={"UHARNESS_SKIP_BWTON_SYNC": "1"})

        rebase_proc = _run_git(self.work_origin, "pull", "--rebase", "origin", "feature/dev")
        self.assertIn("已同步至 bwton/feature/dev", rebase_proc.stdout + rebase_proc.stderr)
        self.assertEqual(_run_git(self.bwton_bare, "show", "refs/heads/feature/dev:local_rebased.txt").stdout, "local-ahead\n")
        self.assertEqual(_run_git(self.origin_bare, "show", "refs/heads/feature/dev:local_rebased.txt").stdout, "local-ahead\n")
        self.assertEqual(_run_git(gitee_bare, "show", "refs/heads/feature/dev:local_rebased.txt").stdout, "local-ahead\n")


if __name__ == "__main__":
    unittest.main()
