#!/usr/bin/env python3
# 用途：全机测试名额、内存压力等待、降优先级和限线程；运行：aiw slot [选项] -- 命令。
# 依赖：Python 3.11+ 标准库、POSIX flock；macOS 可选 taskpolicy。
from __future__ import annotations

from platform_process import popen_kwargs, kill_tree

import argparse
from contextlib import contextmanager
import datetime as dt
from platform_lock import acquire_lock
import json
import math
import os
import re
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import time


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(64, f"aiw slot: {message}\n")


def positive(value):
    number = int(value)
    if number < 1:
        raise ValueError("名额数必须是正整数")
    return number


def seconds(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError("秒数必须是有限非负数")
    return number


def warn(message):
    print(f"[aiw slot] {message}", file=sys.stderr, flush=True)


def slot_directory():
    directory = Path(os.environ.get("AIW_SLOT_DIR", "/tmp/aiw-slots"))
    try:
        create_directory(directory)
    except OSError:
        directory = Path(os.environ.get("TMPDIR", "/tmp")) / "aiw-slots"
        warn("名额只在本沙箱内生效")
        create_directory(directory)
    return directory


def create_directory(directory):
    try:
        directory.mkdir(parents=True, mode=0o777)
    except FileExistsError:
        if not directory.is_dir():
            raise
    else:
        directory.chmod(0o777)  # 不受 umask 影响；不改已有目录权限。


def open_lock(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    lock = os.fdopen(fd, "a")
    try:
        if hasattr(os, "fchmod"):  # Windows has no fchmod; the lock file keeps its ACL.
            os.fchmod(fd, 0o666)
    except OSError:
        pass  # 已有共享锁可能属于另一用户。
    return lock


def holders(directory, pool="slot"):
    result = []
    for path in sorted(directory.glob(f"{pool}-*.json")):
        with open_lock(path.with_suffix(".lock")) as lock:
            try:
                acquire_lock(lock, blocking=False)
            except BlockingIOError:
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        result.append((path.stem, data))
                except (OSError, ValueError):
                    pass
            else:
                remove_record(path)
    return result


def remove_record(path):
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def pressure_level():
    try:
        command = shlex.split(os.environ.get(
            "AIW_SLOT_PRESSURE_CMD", "sysctl -n kern.memorystatus_vm_pressure_level"))
        result = subprocess.run(command, capture_output=True, text=True, timeout=1)
        return int(result.stdout.strip()) if result.returncode == 0 else 1
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return 1


def read_signal(variable, default):
    try:
        result = subprocess.run(shlex.split(os.environ.get(variable, default)),
                                capture_output=True, text=True, timeout=2)
        return result.stdout if result.returncode == 0 else ""
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return ""


def threshold(name, default, upper=None, allow_zero=False):
    try:
        value = float(os.environ.get(name, str(default)))
        if (not math.isfinite(value) or value < 0 or
                (value == 0 and not allow_zero) or (upper is not None and value > upper)):
            raise ValueError()
        return value
    except ValueError:
        warn(f"{name} 非法，按默认 {default} 处理")
        return default


def swapins():
    match = re.search(r"^Swapins:\s*(\d+)\.?\s*$",
                      read_signal("AIW_SLOT_VMSTAT_CMD", "vm_stat"), re.MULTILINE)
    return int(match[1]) if match else None


def resource_state():
    swap_max = threshold("AIW_SLOT_SWAP_MAX", 0.40, upper=4)
    swapin_max = threshold("AIW_SLOT_SWAPIN_MAX", 200)
    interval = threshold("AIW_SLOT_SAMPLE_SECONDS", 2, allow_zero=True)
    level = pressure_level()
    used = total = 0.0
    output = read_signal("AIW_SLOT_SWAP_CMD", "sysctl vm.swapusage")
    fields = dict(re.findall(r"\b(total|used)\s*=\s*(\d+(?:\.\d+)?[KMGT])", output))
    if "total" in fields and "used" in fields:
        def mb(value):
            return float(value[:-1]) * {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024**2}[value[-1]]
        used, total = mb(fields["used"]), mb(fields["total"])
        if not math.isfinite(used) or not math.isfinite(total):
            used = total = 0.0
    try:
        mem_total = int(read_signal("AIW_SLOT_MEMSIZE_CMD", "sysctl -n hw.memsize").strip()) / 1024**2
        if not math.isfinite(mem_total) or mem_total <= 0:
            mem_total = 0.0
    except (ValueError, OverflowError):
        mem_total = 0.0
    ratio = used / mem_total if mem_total > 0 else 0.0
    first = swapins()
    rate = 0.0
    if first is not None:
        started = time.monotonic()
        time.sleep(interval)
        second = swapins()
        elapsed = time.monotonic() - started
        if second is not None and elapsed > 0:
            rate = max(0, second - first) / elapsed
    reasons = []
    if level >= 4:
        reasons.append(f"内存压力等级 {level} ≥ 4")
    if mem_total > 0 and ratio >= swap_max:
        reasons.append(f"swap 已用 {used:.1f} MB，占物理内存 {ratio:.1%} ≥ {swap_max:.1%}")
    if rate >= swapin_max:
        reasons.append(f"swapins 速率 {rate:.1f}/s ≥ {swapin_max:g}/s")
    return dict(level=level, swap_used_mb=used, swap_total_mb=total, mem_total_mb=mem_total, swap_ratio=ratio,
                swapins_per_s=rate, overloaded=bool(reasons), reason="；".join(reasons) or "未触发过载阈值")


def resource_summary(state):
    return (f"swap 已用 {state['swap_used_mb']:.1f} MB，占物理内存 {state['swap_ratio']:.1%}"
            f"（物理内存 {state['mem_total_mb']:.1f} MB，swap 总量 {state['swap_total_mb']:.1f} MB）；"
            f"swapins/s：{state['swapins_per_s']:.1f}；"
            f"过载：{'是' if state['overloaded'] else '否'}；{state['reason']}")


def reap_orphans(directory):
    if os.environ.get("AIW_REAP") == "0":
        return
    try:
        with open_lock(directory / "reap.lock") as lock:
            try:
                acquire_lock(lock, blocking=False)
            except BlockingIOError:
                return
            stamp = directory / "reap.timestamp"
            now = time.time()
            if stamp.exists() and now - stamp.stat().st_mtime < 600:
                return
            stamp.touch()
            import reap
            count = reap.reap(report=None)
            if count:
                warn(f"孤儿回收合计：{count} 个")
    except Exception as error:
        warn(f"孤儿回收失败（继续准入）：{error}")


def summary(name, data):
    return (f"{name}: pid={data.get('pid', '?')} {data.get('label', '')} "
            f"{data.get('command', '')} cwd={data.get('cwd', '')} "
            f"started={data.get('started', '')}")


@contextmanager
def reservation(command, slots=None, max_wait=900, label="", pool="slot"):
    # pool="slot" 是测试名额，持有期间标记 AIW_SLOT_HELD；其他池（如派单名额）不标记，
    # 执行方自己跑的 aiw slot 仍要排测试名额。
    marks = pool == "slot"
    if marks and os.environ.get("AIW_SLOT_HELD") == "1":
        yield
        return
    slots = positive(os.environ.get("AIW_TEST_SLOTS", "2")) if slots is None else positive(slots)
    deadline = time.monotonic() + seconds(max_wait)
    directory = slot_directory()
    if marks:
        reap_orphans(directory)
    lock = record = None
    queued = False
    saved_held = os.environ.get("AIW_SLOT_HELD")
    try:
        while lock is None:
            for index in range(slots):
                candidate = open_lock(directory / f"{pool}-{index}.lock")
                try:
                    acquire_lock(candidate, blocking=False)
                except BlockingIOError:
                    candidate.close()
                    continue
                lock = candidate
                record = directory / f"{pool}-{index}.json"
                data = dict(pid=os.getpid(), label=label, command=shlex.join(command)[:120],
                            cwd=os.getcwd(), started=dt.datetime.now().astimezone().isoformat())
                try:
                    record.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
                    record.chmod(0o666)
                except OSError as error:
                    warn(f"写持有者记录失败：{error}")
                break
            if lock is not None:
                break
            if not queued:
                warn(f"名额已满（{slots} 个），排队中…")
                for name, data in holders(directory, pool):
                    warn(summary(name, data))
                queued = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                warn("名额等待已超过等待上限，直接运行")
                break
            time.sleep(min(5, remaining))
        waiting = False
        while True:
            state = resource_state()
            if not state["overloaded"]:
                break
            if not waiting:
                warn(f"内存压力高，等待…{state['reason']}")
                waiting = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                warn("内存等待已超过等待上限，直接运行")
                break
            time.sleep(min(15, remaining))
        if marks:
            os.environ["AIW_SLOT_HELD"] = "1"
        yield
    finally:
        if marks and saved_held is None:
            os.environ.pop("AIW_SLOT_HELD", None)
        elif marks:
            os.environ["AIW_SLOT_HELD"] = saved_held
        if record is not None:
            remove_record(record)
        if lock is not None:
            lock.close()


def lower_to(target=10):
    try:
        current = os.getpriority(os.PRIO_PROCESS, 0)
        if current < target:
            os.nice(target - current)
        return True
    except OSError:
        return False


def qos(current=False):
    mode = os.environ.get("AIW_SLOT_QOS", "nice")
    if mode == "0":
        warn("运行方式：普通优先级（AIW_SLOT_QOS=0）")
        return []
    if mode not in ("nice", "bg"):
        warn(f"未知 AIW_SLOT_QOS 值 {mode!r}，按默认 nice 处理")
    if mode == "bg":
        warn("警告：主机繁忙时后台 QoS 可能长时间拿不到 CPU，带超时的测试会误判")
    policy = "/usr/sbin/taskpolicy"
    if mode == "bg" and sys.platform == "darwin" and Path(policy).is_file():
        try:
            probe = subprocess.run([policy, "-b", "/usr/bin/true"],
                                   capture_output=True, timeout=1)
            if probe.returncode == 0:
                if not current or subprocess.run(
                        [policy, "-b", "-p", str(os.getpid())],
                        capture_output=True, timeout=1).returncode == 0:
                    warn("运行方式：taskpolicy -b（后台 QoS，倾向能效核）")
                    return [] if current else [policy, "-b"]
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        already_low = os.getpriority(os.PRIO_PROCESS, 0) >= 10
    except OSError:
        already_low = False
    if lower_to():
        warn("运行方式：nice +10（已是低优先级，未再降）" if already_low
             else "运行方式：nice +10")
    else:
        warn("运行方式：普通优先级（nice 被拒绝）")
    return []


THREAD_VARIABLES = (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS", "POLARS_MAX_THREADS",
    "RAYON_NUM_THREADS",
)


def thread_environment():
    value = os.environ.get("AIW_SLOT_THREADS", "1")
    if not value.isascii() or not value.isdecimal():
        raise ValueError("AIW_SLOT_THREADS 必须是非负整数")
    env = dict(os.environ)
    if value.strip("0"):
        for name in THREAD_VARIABLES:
            env.setdefault(name, value)
    return env


def run(command, **options):
    try:
        env = thread_environment()
    except ValueError as error:
        warn(str(error))
        return 64
    child = None
    pending = []
    launching = False

    def forward(signum, frame):
        if child is None:
            pending.append(signum)
            # 排队阶段终止，避免收到终止信号后继续等到上限。
            if not launching:
                raise SystemExit(128 + signum)
            return
        try:
            kill_tree(child.pid, signum)
        except ProcessLookupError:
            pass

    handlers = {sig: signal.signal(sig, forward) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        with reservation(command, **options):
            env["AIW_SLOT_HELD"] = os.environ["AIW_SLOT_HELD"]
            prefix = qos()
            launching = True
            try:
                child = subprocess.Popen(prefix + command, **popen_kwargs(), env=env)
            except OSError as error:
                warn(f"启动命令失败：{error}")
                return 127 if isinstance(error, FileNotFoundError) else 126
            for sig in pending:
                forward(sig, None)
            return child.wait()
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = Parser(usage="aiw slot [--slots N] [--max-wait 秒] [--label 文本] -- 命令 [参数...] | --status | --check [--json]")
    parser.add_argument("--slots", type=positive)
    parser.add_argument("--max-wait", type=seconds, default=900)
    parser.add_argument("--label", default="")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--json", action="store_true")
    split = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:split])
    command = argv[split + 1:]
    try:
        slots = args.slots if args.slots is not None else positive(os.environ.get("AIW_TEST_SLOTS", "2"))
    except ValueError:
        parser.error("AIW_TEST_SLOTS 必须是正整数")
    if args.json and not args.check:
        parser.error("--json 只能与 --check 一起使用")
    if args.check and (args.status or command):
        parser.error("--check 不接受 --status 或命令")
    if not args.status and not args.check and not command:
        parser.error("缺少 -- 和命令")
    try:
        if args.check:
            state = resource_state()
            print(json.dumps(state, ensure_ascii=False) if args.json else resource_summary(state))
            return 75 if state["overloaded"] else 0
        if args.status:
            active = holders(slot_directory())
            state = resource_state()
            print(f"名额数：{slots}；内存压力等级：{state['level']}")
            print(resource_summary(state))
            for name, data in active:
                print(summary(name, data))
            if not active:
                print("空闲")
            return 0
        return run(command, slots=slots, max_wait=args.max_wait, label=args.label)
    except OSError as error:
        warn(str(error))
        return 1


if __name__ == "__main__":
    rc = main()
    if rc < 0:
        if -rc not in (signal.SIGKILL, signal.SIGSTOP):
            signal.signal(-rc, signal.SIG_DFL)
        os.kill(os.getpid(), -rc)
    sys.exit(rc)
