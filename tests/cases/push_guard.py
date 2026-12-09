"""Exercise the push guard with real pushes to disposable bare repositories."""
from contextlib import contextmanager
import os
from pathlib import Path
import sys
import tempfile

from support import REPO, check, fake_home, sh


@contextmanager
def fixture():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        home = root / "home"
        home.mkdir()
        local = home / "code/ai/agent-use"
        local.mkdir(parents=True)
        remote = root / "remote.git"
        env = {"HOME": str(home), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
               "TZ": "UTC", "AIW_PYTHON": sys.executable, "LC_ALL": "C"}

        def run(*args, fail=False, **overrides):
            result = sh(list(args), env=dict(env, **overrides), cwd=local)
            check((result.returncode != 0) == fail, f"{args}: {result.stdout}{result.stderr}")
            return result

        def git(*args, **kwargs):
            return run("git", *args, **kwargs)

        def guard(action, *paths, **kwargs):
            return run("bash", str(REPO / "bin/aiw"), "push-guard", action, *paths, **kwargs)

        git("init", "-q", "-b", "main")
        git("init", "-q", "--bare", str(remote))
        git("remote", "add", "origin", str(remote))
        git("config", "user.name", "Jerry")
        git("config", "user.email", "atxiesz@gmail.com")
        yield local, remote, git, guard, run


def correction(result, run):
    lines = [line for line in result.stderr.splitlines() if line.startswith("TZ=UTC git ")]
    check(len(lines) == 1, result.stderr)
    print(result.stderr, end="")
    run("sh", "-c", lines[0])
    return lines[0]


def push_guard_single_and_history():
    with fixture() as (local, _, git, guard, run):
        git("commit", "-qm", "旧历史", "--allow-empty", TZ="Asia/Jakarta",
            GIT_COMMITTER_NAME="GitHub", GIT_COMMITTER_EMAIL="noreply@github.com")
        git("push", "--no-verify", "origin", "main")
        guard("install", str(local))
        git("update-ref", "-d", "refs/remotes/origin/main")
        git("commit", "-qm", "正常提交", "--allow-empty")
        git("push", "origin", "main")
        git("commit", "-qm", "错误时区", "--allow-empty", TZ="Asia/Jakarta")
        git("push", "origin", "HEAD:refs/heads/rejected-new-branch", fail=True)
        timestamp = git("log", "-1", "--format=%at").stdout
        blocked = git("push", "origin", "main", fail=True)
        check("作者时区" in blocked.stderr and "提交者时区" in blocked.stderr and "+0700" in blocked.stderr,
              blocked.stderr)
        check(" commit --amend " in correction(blocked, run), blocked.stderr)
        check(git("log", "-1", "--format=%at").stdout == timestamp, "作者时间点变化")
        print(git("push", "origin", "main").stderr, end="")
        git("push", "origin", "HEAD:refs/heads/new-branch")
        git("push", "origin", "--delete", "new-branch")


def push_guard_identities():
    with fixture() as (local, _, git, guard, run):
        guard("install", str(local))
        git("commit", "--allow-empty", "-qm", "错误作者", "--author=x <noreply@github.com>")
        bad = git("push", "origin", "main", fail=True).stderr
        check("作者实际为 'x <noreply@github.com>'" in bad, bad)
        git("commit", "--amend", "--allow-empty", "--reset-author", "--no-edit",
            GIT_COMMITTER_NAME="x", GIT_COMMITTER_EMAIL="x@example.invalid")
        bad = git("push", "origin", "main", fail=True).stderr
        check("提交者实际为 'x <x@example.invalid>'" in bad, bad)
        git("config", "aiw.pushIdentity", "O'Neil Test <test@example.invalid>")
        correction(git("push", "origin", "main", fail=True), run)
        git("push", "origin", "main")


def push_guard_merge():
    for shared in (True, False):
        with fixture() as (local, _, git, guard, run):
            guard("install", str(local))
            git("commit", "-qm", "base", "--allow-empty", TZ="UTC" if shared else "Asia/Jakarta")
            if shared:
                git("push", "origin", "main")
            git("switch", "-qc", "side")
            (local / "side").touch()
            git("add", "side")
            git("commit", "-qm", "side", TZ="Asia/Jakarta")
            git("switch", "-q", "main")
            git("commit", "-qm", "main", "--allow-empty", TZ="Asia/Jakarta")
            git("merge", "--no-ff", "-m", "merge", "side", TZ="Asia/Jakarta")
            old_merge = git("rev-parse", "HEAD").stdout
            rejected = git("push", "origin", "main", fail=True)
            check(" merge | " in rejected.stderr, rejected.stderr)
            command = correction(rejected, run)
            check(shared or command.endswith("--root"), command)
            check(len(git("log", "-1", "--format=%P").stdout.split()) == 2, "合并拓扑丢失")
            check(git("rev-parse", "HEAD").stdout != old_merge, "合并提交没有修正")
            git("push", "origin", "main")


def push_guard_install():
    with fixture() as (local, remote, git, guard, run):
        hooks = local / ".git/hooks"
        hook = hooks / "pre-push"
        original = '#!/bin/sh\nprintf "%s\\n" "$@" > hook-args\ncat > hook-input\n'
        hook.write_text(original)
        hook.chmod(0o755)
        guard("status", str(local), fail=True)
        guard("install", str(local))
        installed = hook.read_bytes()
        guard("install", str(local))
        check(hook.read_bytes() == installed, "重复安装改了包装")
        guard("status", str(local))
        git("commit", "-qm", "first", "--allow-empty", TZ="Asia/Jakarta")
        git("push", "origin", "main", fail=True)
        check(not (local / "hook-input").exists(), "检查失败仍执行原钩子")
        git("commit", "--amend", "-q", "--no-edit", "--reset-author", "--allow-empty")
        git("push", "origin", "main")
        check((local / "hook-args").read_text().splitlines() == ["origin", str(remote)], "原钩子参数变化")
        oid = git("rev-parse", "HEAD").stdout.strip()
        check((local / "hook-input").read_text() == f"refs/heads/main {oid} refs/heads/main {'0' * len(oid)}\n",
              "原钩子 stdin 变化")
        guard("uninstall", str(local))
        check(hook.read_text() == original and os.access(hook, os.X_OK), "原钩子未还原")
        guard("uninstall", str(local))
        (local / "hooks").mkdir()
        tracked_hook = local / "hooks/pre-push"
        tracked_hook.write_text(original)
        git("add", "hooks/pre-push")
        git("config", "--local", "core.hooksPath", "hooks")
        denied = guard("install", str(local), fail=True)
        check("请手动接入" in denied.stderr and tracked_hook.read_text() == original, denied.stderr)
        git("config", "core.hooksPath", ".git/other-hooks")
        guard("install", str(local))
        check((local / ".git/other-hooks/pre-push").is_file(), "未采用自定义 hooks 目录")
        guard("uninstall", str(local))


def push_guard_doctor():
    with fixture() as (local, _, _, _, _):
        home, env = fake_home(local.parents[3] / "installer")
        env.update(GIT_CONFIG_NOSYSTEM="1", AIW_PYTHON=sys.executable)
        repo = home / ".claude/aiw"
        initialized = sh(["git", "init", "-q", str(repo)], env=env)
        check(initialized.returncode == 0, initialized.stderr)
        command = ["bash", str(repo / "bin/aiw"), "doctor"]
        initial = sh(command, env=env)
        check("✗ pre-push" in initial.stdout and "aiw push-guard install" in initial.stdout, initial.stdout)
        install = ["bash", str(repo / "install.sh")]
        minimal = sh(install + ["--minimal"], env=env)
        hook = repo / ".git/hooks/pre-push"
        check(minimal.returncode == 0 and not hook.exists(), minimal.stdout + minimal.stderr)
        full = sh(install, env=env)
        check(full.returncode == 0 and hook.is_file(), full.stdout + full.stderr)
        present = sh(command, env=env)
        check(present.returncode == initial.returncode and "✓ 默认仓库已安装 pre-push" in present.stdout,
              present.stdout + present.stderr)
        uninstall = ["bash", str(repo / "uninstall.sh")]
        preview = sh(uninstall + ["--dry-run"], env=env)
        check(preview.returncode == 0 and hook.is_file(), preview.stdout + preview.stderr)
        removed = sh(uninstall, env=env)
        check(removed.returncode == 0 and not hook.exists(), removed.stdout + removed.stderr)


CASES = {case.__name__: case for case in (
    push_guard_single_and_history, push_guard_identities, push_guard_merge,
    push_guard_install, push_guard_doctor,
)}
