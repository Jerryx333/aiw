#!/usr/bin/env python3
"""只回收同用户、ppid=1、带已结束代理 owner 的白名单开发/测试进程。"""
from __future__ import annotations

import argparse
import math
import os
import re
import shlex
import signal
import subprocess
import time

# 匹配 argv 的可执行文件（或解释器后的脚本），不搜索任意参数中的词。
WHITELIST = (
    (r"python(?:\d+(?:\.\d+)*)?", r"-m", r"http\.server"),
    (r"http-server|vite|webpack-dev-server|vitest|jest|pytest|xcodebuild",),
    (r"next", r"dev"),
    (r"webpack", r"serve"),
    (r"npm|pnpm", r"run", r"dev|start|serve|preview"),
    (r"node", r"--test"),
)
EXCLUSIONS = ("hc ", "herdr", "chrome-use", "ChromeUse", "Google Chrome", "claude", "codex")


def allowed(command):
    if any(word in command for word in EXCLUSIONS):
        return False
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if not argv:
        return False
    argv[0] = os.path.basename(argv[0])
    if argv[0] in ("node", "nodejs") and len(argv) > 1 and not argv[1].startswith("-"):
        argv = argv[1:]
        argv[0] = os.path.basename(argv[0])
    elif re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", argv[0]) and len(argv) > 1 and not argv[1].startswith("-"):
        argv = argv[1:]
        argv[0] = os.path.basename(argv[0])
    return any(len(argv) >= len(pattern) and all(re.fullmatch(p, a) for p, a in zip(pattern, argv))
               for pattern in WHITELIST)


def age_seconds(value):
    days, sep, clock = value.partition("-")
    parts = [int(part) for part in (clock if sep else days).split(":")]
    if len(parts) not in (2, 3):
        raise ValueError("未知 etime")
    result = 0
    for part in parts:
        result = result * 60 + part
    return result + (int(days) * 86400 if sep else 0)


def ps(*args):
    result = subprocess.run(["ps", *args], capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise OSError(result.stderr.strip() or "ps 读取失败")
    return result.stdout


def owner_dead(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def candidates(owner=None, min_age=1800):
    listing = ps("-A", "-o", "pid=,ppid=,uid=,etime=,command=")
    for line in listing.splitlines():
        try:
            pid, ppid, uid, elapsed, command = line.strip().split(None, 4)
            pid, ppid, uid = int(pid), int(ppid), int(uid)
            age = age_seconds(elapsed)
        except ValueError:
            continue
        if uid != os.getuid() or ppid != 1 or age < min_age or not allowed(command):
            continue
        try:
            environment = ps("-Eww", "-o", "command=", "-p", str(pid))
        except OSError:
            continue  # 进程已退出或无权读取，不推测归属。
        fields = dict(re.findall(r"(?:^|\s)(AIW_OWNER_PID|CLAUDE_PID|AIW_KEEP)=([^\s]+)", environment))
        if fields.get("AIW_KEEP") == "1":
            continue
        value = fields.get("AIW_OWNER_PID", fields.get("CLAUDE_PID", ""))
        if not value.isascii() or not value.isdecimal() or int(value) <= 0:
            continue
        parent = int(value)
        if (owner is not None and parent != owner) or (owner is None and not owner_dead(parent)):
            continue
        yield dict(pid=pid, age=age, owner=parent, command=command)


def terminate(pid):
    try:
        group = os.getpgid(pid) == pid
        send = (lambda sig: os.killpg(pid, sig)) if group else (lambda sig: os.kill(pid, sig))
        send(signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return False
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            send(0)
        except (ProcessLookupError, PermissionError):
            # macOS may report EPERM once the group leader has exited.
            return True
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    try:
        send(signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    return True


def reap(*, dry_run=False, owner=None, min_age=1800, report=print):
    count = 0
    for item in candidates(owner, min_age):
        if not dry_run and not terminate(item['pid']):
            continue
        count += 1
        if report:
            report(f"{'将回收' if dry_run else '已回收'} pid={item['pid']} 存活={item['age']}秒 "
                   f"owner={item['owner']} {item['command'][:120]}")
    if report:
        report(f"{'将回收' if dry_run else '回收'}合计：{count} 个")
    return count


def nonnegative(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("存活秒数必须为有限非负数")
    return number


def positive_pid(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("owner 必须为正 PID")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--owner", type=positive_pid)
    parser.add_argument("--min-age", type=nonnegative)
    args = parser.parse_args(argv)
    reap(dry_run=args.dry_run, owner=args.owner,
         min_age=args.min_age if args.min_age is not None else (0 if args.owner is not None else 1800))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
