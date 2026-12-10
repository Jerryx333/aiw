"""Check outgoing Git commits and manage the local pre-push hook."""
import argparse
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

SCRIPT = Path(__file__).resolve()
HERE = SCRIPT.parent
IDENTITY = "Jerry <atxiesz@gmail.com>"
MARKER = b"# aiw: push-guard\n"
COPY = "aiw-push-guard.py"
BACKUP = "pre-push.before-aiw-push-guard"


def git(repo, *args, check=True):
    return subprocess.run(
        ["git", "--no-replace-objects", *args], cwd=repo, check=check, capture_output=True,
        encoding="utf-8", errors="replace",
    )


def zero(oid):
    return not oid.strip("0")


def expected_identity(repo):
    config = git(repo, "config", "--local", "--get", "aiw.pushIdentity", check=False)
    if config.returncode not in (0, 1):
        raise RuntimeError("读取 aiw.pushIdentity 失败")
    expected = config.stdout.rstrip("\n") if config.returncode == 0 else IDENTITY
    match = re.fullmatch(r"([^<>\r\n]+) <([^<>\s]+)>", expected)
    if not match:
        raise ValueError("aiw.pushIdentity 应为 Name <email>")
    return expected, *match.groups()


def outgoing_commits(repo, tip, remote, remote_tip=None):
    exclusion = f"--remotes={remote}" if remote else "--remotes"
    args = ["rev-list", "--topo-order", "--reverse", tip, "--not", exclusion]
    if remote_tip is not None:
        args.append(remote_tip)
    return git(repo, *args).stdout.splitlines()


def commit_object(repo, *args, data=None):
    return subprocess.run(
        ["git", "--no-replace-objects", *args], cwd=repo, input=data,
        check=True, capture_output=True,
    ).stdout


def rewrite_commit(raw, expected, rewritten):
    headers, separator, message = raw.partition(b"\n\n")
    updated = []
    signature = False
    changed = False
    for line in headers.split(b"\n"):
        if not line.startswith(b" "):
            signature = line.startswith((b"gpgsig ", b"gpgsig-sha256 "))
        if signature:
            continue
        field, _, value = line.partition(b" ")
        replacement = line
        if field in (b"author", b"committer"):
            _, timestamp, _ = value.rsplit(b" ", 2)
            replacement = b" ".join((field, expected, timestamp, b"+0000"))
        elif field == b"parent" and value in rewritten:
            replacement = b"parent " + rewritten[value]
        changed |= replacement != line
        updated.append(replacement)
    return b"\n".join(updated) + separator + message if changed else raw


def fix(repo, remote, dry_run, all_history=False):
    branch = git(repo, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip()
    if not branch.startswith("refs/heads/"):
        raise ValueError("HEAD 已分离，请先检出要修正的本地分支")
    old = git(repo, "rev-parse", "--verify", branch).stdout.strip()
    if remote is None:
        remote = git(repo, "for-each-ref", "--format=%(upstream:remotename)", branch).stdout.strip()
        if remote in ("", "."):
            remote = "origin"
    # 远端名错或没有跟踪引用时 --remotes 匹配不到任何提交，会把整条历史当成待修正，必须先拦下。
    if remote and remote not in git(repo, "remote").stdout.split():
        raise ValueError(f"没有名为 {remote} 的远端")
    pattern = f"refs/remotes/{remote}/" if remote else "refs/remotes/"
    if not all_history and not git(repo, "for-each-ref", "--count=1", pattern).stdout.strip():
        raise ValueError(f"{pattern} 下没有跟踪引用：先 git fetch {remote}；"
                         "确认是第一次推送、要修正整条历史时加 --all")
    expected, _, _ = expected_identity(repo)
    rewritten = {}
    for oid in outgoing_commits(repo, old, remote):
        raw = commit_object(repo, "cat-file", "commit", oid)
        updated = rewrite_commit(raw, expected.encode(), rewritten)
        if updated == raw:
            continue
        args = ["hash-object", "-t", "commit", "--stdin"]
        if not dry_run:
            args.append("-w")
        rewritten[oid.encode()] = commit_object(repo, *args, data=updated).strip()
        if dry_run:
            print(oid)
    if dry_run:
        return 0
    new = rewritten.get(old.encode())
    if new is not None:
        if git(repo, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip() != branch:
            raise ValueError("当前检出的分支已变化，请重新执行")
        git(repo, "update-ref", "--no-deref", "-m", "aiw push-guard fix", branch, new.decode(), old)
    print(f"修正 {len(rewritten)} 个提交，旧 HEAD 为 {old}（可用 git reset --hard {old} 或 reflog 撤回）")
    refs = git(repo, "for-each-ref", "--format=%(refname) %(objectname) %(*objectname)",
               "refs/heads", "refs/tags").stdout
    for entry in refs.splitlines():
        ref, oid, peeled = entry.split(" ", 2)
        if ref != branch and (oid.encode() in rewritten or peeled.encode() in rewritten):
            print(f"提醒：{ref} 仍指向修正前的提交")
    return 0


def check_push(remote, payload):
    repo = Path.cwd()
    expected, name, email = expected_identity(repo)
    # URL 推送沿用原有口径，排除所有已知远端的跟踪分支。提示命令不回显 URL。
    known = git(repo, "config", "--get", f"remote.{remote}.url", check=False).returncode == 0
    remote_name = remote if known else ""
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
        outgoing = outgoing_commits(repo, tip, remote_name, base)
        updates.append((local_ref, outgoing))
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
    branch = git(repo, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip()
    command = ["/usr/bin/env", "python3", str(SCRIPT), "fix", "--remote", remote_name]
    # 第一次推送时没有跟踪引用，钩子检查的就是整条历史，提示照同一口径带 --all。
    pattern = f"refs/remotes/{remote_name}/" if remote_name else "refs/remotes/"
    if not git(repo, "for-each-ref", "--count=1", pattern).stdout.strip():
        command.append("--all")
    command = shlex.join(command)
    for ref, outgoing in updates:
        if not any(commits[oid] for oid in outgoing):
            continue
        if ref.startswith("refs/heads/") and ref != branch:
            print(f"请先切换到 {ref} 对应的本地分支，再执行：", file=sys.stderr)
        elif not ref.startswith("refs/heads/") and ref != "HEAD":
            print(f"{ref} 不是分支，请检出指向这些提交的本地分支后执行：", file=sys.stderr)
        print(command, file=sys.stderr)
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


def wrapper_body(hook):
    command = shlex.join(["/usr/bin/env", "python3", str(hook.with_name(COPY)), "--hook"])
    return b"#!/bin/sh\n" + MARKER + f'exec {command} "$0" "$@"\n'.encode()


def hook_status(hook):
    if not managed(hook) or not os.access(hook, os.X_OK):
        return "未安装"
    script = hook.with_name(COPY)
    if (hook.read_bytes() != wrapper_body(hook) or script.is_symlink()
            or not script.is_file() or not os.access(script, os.X_OK)
            or script.read_bytes() != SCRIPT.read_bytes()):
        return "副本过期，请重新运行 aiw push-guard install"
    return "已安装"


def change_hook(repo, action):
    hook = hook_path(repo)
    if action == "status":
        return hook_status(hook)
    if action == "uninstall" and not hook.parent.is_dir():
        return True
    if action == "uninstall" and not os.path.lexists(hook) and not os.path.lexists(hook.with_name(BACKUP)):
        hook.with_name(COPY).unlink(missing_ok=True)  # 只剩孤立副本时一并清掉，免得之后 install 拒装。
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
        hook.with_name(COPY).unlink(missing_ok=True)
        return True
    if not installed and os.path.lexists(previous):
        raise ValueError(f"原钩子备份已存在，请手动核对 {previous}")
    if hook.is_dir():
        raise ValueError(f"{hook} 是目录")
    script = hook.with_name(COPY)
    if not installed and os.path.lexists(script):
        raise ValueError(f"发现同名钩子脚本 {script}，请手动核对")
    if hook_status(hook) == "已安装":
        return True
    moved = False
    copied = False
    with tempfile.NamedTemporaryFile(dir=hook.parent, delete=False) as stream:
        staged = Path(stream.name)
    try:
        staged.write_bytes(wrapper_body(hook))
        staged.chmod(0o755)
        with tempfile.NamedTemporaryFile(dir=hook.parent, delete=False) as stream:
            staged_script = Path(stream.name)
        try:
            staged_script.write_bytes(SCRIPT.read_bytes())
            staged_script.chmod(0o755)
            staged_script.replace(script)
            copied = True
        finally:
            staged_script.unlink(missing_ok=True)
        if not installed and os.path.lexists(hook):
            hook.rename(previous)
            moved = True
        staged.replace(hook)
    except OSError:
        if moved:
            previous.rename(hook)
        if copied and not installed:
            script.unlink()
        raise
    finally:
        staged.unlink(missing_ok=True)
    return True


def doctor_line():
    problems = []
    for repo in default_repos():
        if not repo.exists() or (repo == HERE and not (repo / ".git").exists()):
            continue
        try:
            status = change_hook(repo, "status")
        except (OSError, ValueError, subprocess.CalledProcessError):
            status = "未安装"
        if status != "已安装":
            problems.append(f"{repo.name} {status}")
    if problems:
        return "  ✗ pre-push 身份检查（" + "、".join(problems) + "），运行 aiw push-guard install"
    return "  ✓ 默认仓库已安装 pre-push 身份检查"


def main(argv):
    try:
        if argv[:1] == ["--hook"]:
            return run_hook(*argv[1:])
        parser = argparse.ArgumentParser(prog="aiw push-guard", description="管理 pre-push 身份与时区检查")
        commands = parser.add_subparsers(dest="action", required=True)
        for action in ("install", "status", "uninstall"):
            commands.add_parser(action).add_argument("repos", nargs="*", type=Path, metavar="仓库")
        fix_parser = commands.add_parser("fix", help="修正当前分支待推送的提交")
        fix_parser.add_argument("--remote", metavar="远端")
        fix_parser.add_argument("--dry-run", action="store_true")
        fix_parser.add_argument("--all", action="store_true", help="远端还没有跟踪引用（第一次推送）时修正整条历史")
        args = parser.parse_args(argv)
        if args.action == "fix":
            return fix(Path.cwd(), args.remote, args.dry_run, args.all)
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
            if args.action == "status":
                label = ok
                ok = label == "已安装"
            else:
                label = "已安装" if args.action == "install" else "已卸载"
            print(f"{'✓' if ok else '✗'} {repo}：{label}")
            success &= ok
        return 0 if success else 1
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"✗ pre-push 检查失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
