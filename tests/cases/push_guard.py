"""Exercise the push guard with real pushes to disposable bare repositories."""
from contextlib import contextmanager
import os
from pathlib import Path
import shlex
import shutil
import subprocess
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
    lines = [line for line in result.stderr.splitlines() if line.startswith("/usr/bin/env python3 ")]
    check(len(lines) == 1, result.stderr)
    print(result.stderr, end="")
    run(*shlex.split(lines[0]))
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
        git("commit", "-qm", "错误时区", "--allow-empty", TZ="Asia/Jakarta",
            GIT_AUTHOR_NAME="GitHub", GIT_AUTHOR_EMAIL="noreply@github.com",
            GIT_COMMITTER_NAME="other", GIT_COMMITTER_EMAIL="other@example.invalid")
        git("push", "origin", "HEAD:refs/heads/rejected-new-branch", fail=True)
        timestamp = git("log", "-1", "--format=%at/%ct").stdout
        blocked = git("push", "origin", "main", fail=True)
        check("作者时区" in blocked.stderr and "提交者时区" in blocked.stderr and "+0700" in blocked.stderr,
              blocked.stderr)
        check(correction(blocked, run).endswith(" fix --remote origin"), blocked.stderr)
        check(git("log", "-1", "--format=%at/%ct").stdout == timestamp, "作者时间点变化")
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
            wanted = " fix --remote origin" if shared else " fix --remote origin --all"
            check(command.endswith(wanted), "第一次推送的提示应带 --all，否则不带：" + command)
            check(len(git("log", "-1", "--format=%P").stdout.split()) == 2, "合并拓扑丢失")
            check(git("rev-parse", "HEAD").stdout != old_merge, "合并提交没有修正")
            git("push", "origin", "main")


def push_guard_new_branch():
    with fixture() as (local, remote, git, guard, run):
        shared = local / "shared"
        shared.write_text("base\n")
        git("add", "shared")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD").stdout
        git("push", "origin", "main")
        git("switch", "-qc", "side")
        shared.write_text("side\n")
        git("commit", "-qam", "remote side", TZ="Asia/Jakarta")
        side = git("rev-parse", "HEAD").stdout
        git("push", "--no-verify", "origin", "side")
        git("switch", "-qc", "feature", "main")
        shared.write_text("feature\n")
        git("commit", "-qam", "feature", TZ="Asia/Jakarta")
        git("merge", "--no-ff", "side", fail=True)
        shared.write_text("manual resolution\n")
        git("add", "shared")
        git("commit", "-qm", "merge", TZ="Asia/Jakarta")
        tree = git("rev-parse", "HEAD^{tree}").stdout
        tip = git("rev-parse", "HEAD").stdout.strip()
        git("branch", "old-feature")
        git("tag", "-am", "old merge", "old-merge")
        git("remote", "rename", "origin", "upstream")
        git("branch", "--set-upstream-to=upstream/main")
        guard("install", str(local))
        shared.write_text("staged\n")
        git("add", "shared")
        shared.write_text("unstaged\n")
        status = git("status", "--porcelain").stdout
        staged = git("diff", "--cached").stdout
        dirty = git("diff").stdout
        git("switch", "-q", "old-feature")
        blocked = git("push", "upstream", "feature", fail=True)
        check("请先切换到 refs/heads/feature" in blocked.stderr
              and " fix --remote upstream" in blocked.stderr, blocked.stderr)
        git("switch", "-q", "feature")
        result = guard("fix")
        for expected in ("修正 2 个提交", tip, "refs/heads/old-feature", "refs/tags/old-merge"):
            check(expected in result.stdout, result.stdout)
        check(git("rev-parse", "HEAD^{tree}").stdout == tree, "手工解决冲突后的树变化")
        check(git("rev-parse", "HEAD^2").stdout == side, "远端侧分支提交被改写")
        check(git("rev-parse", "HEAD^^").stdout == base, "远端主分支提交被改写")
        check(git("status", "--porcelain").stdout == status and git("diff", "--cached").stdout == staged
              and git("diff").stdout == dirty, "暂存区或工作区变化")
        check(git("rev-parse", "old-feature", "old-merge^{commit}").stdout.splitlines() == [tip, tip],
              "其他本地分支或标签被移动")
        identities = git("log", "upstream/main..HEAD", "--not", "upstream/side",
                         "--format=%an <%ae> %ai | %cn <%ce> %ci").stdout.splitlines()
        check(len(identities) == 2 and all(
            line.count("Jerry <atxiesz@gmail.com>") == 2 and line.count("+0000") == 2
            for line in identities
        ), str(identities))
        git("push", "upstream", "feature")
        check(git("--git-dir", str(remote), "rev-parse", "main", "side").stdout == base + side, "远端已有分支变化")


def push_guard_commit_bytes():
    with fixture() as (local, _, git, guard, _):
        git("commit", "-qm", "base", "--allow-empty")
        base = git("rev-parse", "HEAD").stdout.strip()
        git("push", "-q", "origin", "main")
        tree = git("rev-parse", "HEAD^{tree}").stdout.strip()
        env = dict(os.environ, HOME=str(local.parents[2]), GIT_CONFIG_NOSYSTEM="1")

        def write_commit(raw):
            return subprocess.check_output(
                ["git", "hash-object", "-t", "commit", "-w", "--stdin"],
                cwd=local, input=raw, env=env,
            ).decode().strip()

        def read_commit(ref):
            return subprocess.check_output(["git", "cat-file", "commit", ref], cwd=local, env=env)

        signatures = b"gpgsig test\n continued\ngpgsig-sha256 test\n continued\n"
        signed = (f"tree {tree}\nparent {base}\nauthor Jerry <atxiesz@gmail.com> 1234567890 +0000\n"
                  "committer Jerry <atxiesz@gmail.com> 1234567891 +0000\n").encode() + signatures
        signed += b"encoding ISO-8859-1\nx-extra abc\n continued\n\ncaf\xe9\r\n"
        unchanged = write_commit(signed)
        raw = signed.replace(base.encode(), unchanged.encode()).replace(b"+0000", b"+0700")
        oid = write_commit(raw)
        child = signed.replace(base.encode(), oid.encode())
        old_tip = write_commit(child)
        git("update-ref", "refs/heads/main", old_tip)
        objects = git("count-objects", "-v").stdout
        check(guard("fix", "--dry-run").stdout.splitlines() == [oid, old_tip], "预览应只列出待修正提交")
        check(git("count-objects", "-v").stdout == objects and git("rev-parse", "HEAD").stdout.strip() == old_tip,
              "预览写入了对象或移动了引用")
        guard("fix")
        new_parent = git("rev-parse", "HEAD^").stdout.strip()
        check(git("rev-parse", "HEAD^^").stdout.strip() == unchanged, "合规的签名祖先哈希变化")
        wanted = raw.replace(b"+0700", b"+0000").replace(signatures, b"")
        check(read_commit("HEAD^") == wanted, "修正后原始提交信息变化")
        wanted_child = child.replace(oid.encode(), new_parent.encode()).replace(signatures, b"")
        check(read_commit("HEAD") == wanted_child, "父提交变化应重建并移除签名")
        check(guard("fix", "--dry-run").stdout == "", "合规提交仍被预览为待修正")
        git("switch", "--detach", "-q")
        check("HEAD 已分离" in guard("fix", fail=True).stderr, "分离 HEAD 应报错")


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
        copied = hooks / "aiw-push-guard.py"
        source = local.parents[3] / "push_guard.py"
        shutil.copyfile(REPO / "push_guard.py", source)
        hook.write_text(f'#!/bin/sh\n# aiw: push-guard\nexec /usr/bin/env python3 {shlex.quote(str(source))} --hook "$0" "$@"\n')
        copied.unlink()
        check("过期" in guard("status", str(local), fail=True).stdout, "旧包装应提示升级")
        run(sys.executable, str(source), "install", str(local))
        check(hook.read_bytes() == installed and copied.stat().st_mode & 0o777 == 0o755, "升级未安装副本")
        source.unlink()
        git("commit", "-qm", "first", "--allow-empty", TZ="Asia/Jakarta")
        git("push", "origin", "main", fail=True)
        check(not (local / "hook-input").exists(), "检查失败仍执行原钩子")
        correction(git("push", "origin", "main", fail=True), run)
        copied.write_bytes(copied.read_bytes() + b"\n")
        check("过期" in guard("status", str(local), fail=True).stdout, "不同版本应提示过期")
        guard("install", str(local))
        guard("status", str(local))
        git("push", "origin", "main")
        check((local / "hook-args").read_text().splitlines() == ["origin", str(remote)], "原钩子参数变化")
        oid = git("rev-parse", "HEAD").stdout.strip()
        check((local / "hook-input").read_text() == f"refs/heads/main {oid} refs/heads/main {'0' * len(oid)}\n",
              "原钩子 stdin 变化")
        guard("uninstall", str(local))
        check(not copied.exists(), "卸载后脚本副本仍存在")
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
        source = repo / "push_guard.py"
        source.write_bytes(source.read_bytes() + b"\n")
        stale = sh(command, env=env)
        check("副本过期" in stale.stdout, stale.stdout + stale.stderr)
        uninstall = ["bash", str(repo / "uninstall.sh")]
        preview = sh(uninstall + ["--dry-run"], env=env)
        check(preview.returncode == 0 and hook.is_file(), preview.stdout + preview.stderr)
        removed = sh(uninstall, env=env)
        check(removed.returncode == 0 and not hook.exists(), removed.stdout + removed.stderr)


def push_guard_fix_remote_checks():
    with fixture() as (local, _, git, guard, _):
        git("commit", "-qm", "base", "--allow-empty")
        base = git("rev-parse", "HEAD").stdout.strip()
        git("push", "-q", "origin", "main")
        git("commit", "-qm", "bad", "--allow-empty", TZ="Asia/Jakarta")
        check("没有名为 orign 的远端" in guard("fix", "--remote", "orign", fail=True).stderr, "远端名写错应报错")
        git("branch", "-q", "other", base)
        git("branch", "-q", "--set-upstream-to=other")
        guard("fix")  # upstream 是本地分支时退回 origin，只改远端没有的提交
        check(git("rev-parse", "HEAD^").stdout.strip() == base, "远端已有的提交被改写")
        check(git("log", "-1", "--format=%ai").stdout.strip().endswith("+0000"), "未修正时区")
    with fixture() as (local, _, git, guard, _):
        git("commit", "-qm", "first", "--allow-empty", TZ="Asia/Jakarta")
        check("--all" in guard("fix", fail=True).stderr, "没有跟踪引用时应要求 --all")
        guard("fix", "--all")
        check(git("log", "-1", "--format=%ai").stdout.strip().endswith("+0000"), "--all 未修正")


CASES = {case.__name__: case for case in (
    push_guard_single_and_history, push_guard_identities, push_guard_merge,
    push_guard_new_branch, push_guard_commit_bytes, push_guard_fix_remote_checks, push_guard_install, push_guard_doctor,
)}
