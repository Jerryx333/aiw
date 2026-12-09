"""Check outgoing Git commits and manage the local pre-push hook."""
import argparse
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
IDENTITY = "Jerry <atxiesz@gmail.com>"
MARKER = b"# aiw: push-guard\n"
BACKUP = "pre-push.before-aiw-push-guard"


def git(repo, *args, check=True):
    return subprocess.run(
        ["git", "--no-replace-objects", *args], cwd=repo, check=check, capture_output=True,
        encoding="utf-8", errors="replace",
    )


def zero(oid):
    return not oid.strip("0")


def repair(name, email, base=None):
    config = shlex.join(["git", "-c", f"user.name={name}", "-c", f"user.email={email}"])
    amend = 'commit --amend --no-edit --allow-empty --reset-author --date="@$(git log -1 --format=%at)"'
    if base is None:
        return f"TZ=UTC {config} {amend}"
    return (f"TZ=UTC {config} -c rebase.updateRefs=false rebase --rebase-merges --force-rebase "
            f"--exec {shlex.quote('git ' + amend)} {base}")


def check_push(remote, payload):
    repo = Path.cwd()
    config = git(repo, "config", "--local", "--get", "aiw.pushIdentity", check=False)
    if config.returncode not in (0, 1):
        raise RuntimeError("读取 aiw.pushIdentity 失败")
    expected = config.stdout.rstrip("\n") if config.returncode == 0 else IDENTITY
    match = re.fullmatch(r"([^<>\r\n]+) <([^<>\s]+)>", expected)
    if not match:
        raise ValueError("aiw.pushIdentity 应为 Name <email>")
    name, email = match.groups()
    updates = []
    commits = {}
    for line in payload.decode().splitlines():
        local_ref, local, _, remote_oid = line.split()
        if zero(local):
            continue
        base = None
        if not zero(remote_oid) and git(repo, "cat-file", "-e", remote_oid, check=False).returncode == 0:
            base = remote_oid
        # Tags may point to non-commit objects.
        tip = git(repo, "rev-parse", "--verify", f"{local}^{{commit}}", check=False)
        if tip.returncode:
            git(repo, "cat-file", "-e", local)
            continue
        tip = tip.stdout.strip()
        # 按 URL 直接推送时 remote 不是已配置的远端名，退回排除所有远端已有的提交。
        known = git(repo, "config", "--get", f"remote.{remote}.url", check=False).returncode == 0
        args = ["rev-list", "--topo-order", tip, "--not", f"--remotes={remote}" if known else "--remotes"]
        if base:
            args.append(base)
        outgoing = git(repo, *args).stdout.splitlines()
        updates.append((local_ref, tip, base, outgoing))
        for oid in outgoing:
            commits.setdefault(oid, False)
    for oid in commits:
        fields = git(repo, "show", "-s", "--no-notes", "--no-show-signature",
                     "--format=%h%x00%s", oid)
        short, title = fields.stdout.rstrip("\n").split("\0", 1)
        headers = git(repo, "cat-file", "commit", oid).stdout.partition("\n\n")[0].split("\n")
        author, _, authored = next(line[7:] for line in headers if line.startswith("author ")).rsplit(" ", 2)
        committer, _, committed = next(line[10:] for line in headers if line.startswith("committer ")).rsplit(" ", 2)
        values = (author, committer, authored, committed)
        labels = ("作者", "提交者", "作者时区", "提交者时区")
        wrong = [f"{label}实际为 {actual!r}，应为 {wanted!r}"
                 for label, actual, wanted in zip(labels, values, (expected, expected, "+0000", "+0000"))
                 if actual != wanted]
        if wrong:
            commits[oid] = True
            print(f"✗ {short} {title} | " + "、".join(wrong), file=sys.stderr)
    if not any(commits.values()):
        return 0
    head = git(repo, "rev-parse", "--verify", "HEAD", check=False).stdout.strip()
    for ref, tip, base, outgoing in updates:
        if not any(commits[oid] for oid in outgoing):
            continue
        if len(commits) == 1 and tip == head:
            print(repair(name, email), file=sys.stderr)
            break
        if tip != head:
            print(f"请先切换到 {ref} 对应的本地分支，再执行：", file=sys.stderr)
        parents = [git(repo, "show", "-s", "--no-notes", "--no-show-signature", "--format=%P", oid).stdout.split()
                   for oid in outgoing]
        if any(not items for items in parents):
            base = "--root"
        elif base is None:
            base = parents[-1][0]
        print(repair(name, email, base), file=sys.stderr)
    print(f"以后可在仓库中运行 {shlex.join(['git', 'config', 'user.name', name])} 和 "
          f"{shlex.join(['git', 'config', 'user.email', email])}，提交时使用 TZ=UTC。", file=sys.stderr)
    return 1


def run_hook(wrapper, remote, url):
    payload = sys.stdin.buffer.read()
    result = check_push(remote, payload)
    if result:
        return result
    previous = Path(wrapper).resolve().with_name(BACKUP)
    if not os.access(previous, os.X_OK):
        return 0
    with tempfile.TemporaryFile() as stream:
        stream.write(payload)
        stream.seek(0)
        os.dup2(stream.fileno(), 0)
        os.execv(previous, [str(previous), remote, url])


def default_repos():
    return [HERE, *(Path.home() / "code/ai" / name
                    for name in ("agent-use", "aiw-board", "agent-use-adapters"))]


def hook_path(repo):
    prefix = git(repo, "rev-parse", "--show-prefix").stdout.rstrip("\n")
    if prefix:
        raise ValueError("请指定仓库根目录")
    hooks = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks").stdout.rstrip("\n"))
    return hooks / "pre-push"


def managed(hook):
    if hook.is_symlink() or not hook.is_file():
        return False
    with hook.open("rb") as stream:
        return stream.readline(100) == b"#!/bin/sh\n" and stream.readline(100) == MARKER


def ensure_untracked(repo, hook):
    for directory in {hook.parent, hook.parent.resolve()}:
        if directory.is_relative_to(repo):
            relative = directory.relative_to(repo)
            tracked = git(repo, "--literal-pathspecs", "ls-files", "--", str(relative)).stdout
            if tracked:
                raise ValueError("钩子目录含受 Git 管理的文件，请手动接入 pre-push")


def change_hook(repo, action):
    hook = hook_path(repo)
    if action == "status":
        return managed(hook) and os.access(hook, os.X_OK)
    if action == "uninstall" and not hook.parent.is_dir():
        return True
    if action == "uninstall" and not os.path.lexists(hook) and not os.path.lexists(hook.with_name(BACKUP)):
        return True
    ensure_untracked(repo, hook)
    hook.parent.mkdir(parents=True, exist_ok=True)
    lock = hook.with_name(".aiw-push-guard.lock")
    try:
        lock.mkdir()
    except FileExistsError:
        raise ValueError(f"锁目录 {lock} 已存在：确认没有别的安装在跑后删除它再重试") from None
    try:
        return update_hook(hook, action)
    finally:
        lock.rmdir()


def update_hook(hook, action):
    previous = hook.with_name(BACKUP)
    installed = managed(hook)
    if action == "uninstall" and not installed:
        if os.path.lexists(previous):
            raise ValueError(f"发现原钩子备份 {previous}，请手动核对")
        return True
    if action == "uninstall":
        if os.path.lexists(previous):
            previous.replace(hook)
        else:
            hook.unlink()
        return True
    if not installed and os.path.lexists(previous):
        raise ValueError(f"原钩子备份已存在，请手动核对 {previous}")
    if hook.is_dir():
        raise ValueError(f"{hook} 是目录")
    # 固定使用安装时解析出的 aiw 绝对路径，钩子不依赖 ~/.claude 下的链接。
    # 解释器走 PATH，Homebrew 升级 Python 换路径后钩子仍可用。
    command = shlex.join(["/usr/bin/env", "python3", str(HERE / "push_guard.py"), "--hook"])
    body = b"#!/bin/sh\n" + MARKER + f'exec {command} "$0" "$@"\n'.encode()
    moved = False
    with tempfile.NamedTemporaryFile(dir=hook.parent, delete=False) as stream:
        staged = Path(stream.name)
    try:
        staged.write_bytes(body)
        staged.chmod(0o755)
        if not installed and os.path.lexists(hook):
            hook.rename(previous)
            moved = True
        staged.replace(hook)
    except OSError:
        if moved:
            previous.rename(hook)
        raise
    finally:
        staged.unlink(missing_ok=True)
    return True


def doctor_line():
    missing = []
    for repo in default_repos():
        if not repo.exists() or (repo == HERE and not (repo / ".git").exists()):
            continue
        try:
            if change_hook(repo, "status"):
                continue
        except (OSError, ValueError, subprocess.CalledProcessError):
            pass
        missing.append(repo.name)
    if missing:
        return "  ✗ pre-push 身份检查缺失（" + "、".join(missing) + "），运行 aiw push-guard install"
    return "  ✓ 默认仓库已安装 pre-push 身份检查"


def main(argv):
    try:
        if argv[:1] == ["--hook"]:
            return run_hook(*argv[1:])
        parser = argparse.ArgumentParser(prog="aiw push-guard", description="管理 pre-push 身份与时区检查")
        parser.add_argument("action", choices=("install", "status", "uninstall"))
        parser.add_argument("repos", nargs="*", type=Path, metavar="仓库")
        args = parser.parse_args(argv)
        success = True
        for repo in args.repos or default_repos():
            repo = repo.expanduser().resolve()
            if not args.repos and not repo.exists():
                print(f"· 跳过不存在的仓库 {repo}")
                continue
            if not args.repos and repo == HERE and not (repo / ".git").exists():
                print(f"· 跳过不含 Git 元数据的 aiw 目录 {repo}")
                continue
            try:
                ok = change_hook(repo, args.action)
            except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                print(f"✗ {repo}：{exc}", file=sys.stderr)
                success = False
                continue
            labels = {"install": "已安装", "status": "已安装", "uninstall": "已卸载"}
            print(f"✓ {repo}：{labels[args.action]}" if ok else f"✗ {repo}：未安装")
            success &= ok
        return 0 if success else 1
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"✗ pre-push 检查失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
