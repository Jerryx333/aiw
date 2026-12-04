"""Idle and total limits exercised against real local subprocesses."""
import time

from support import Path, REPO, check, json, os, subprocess, sys, tempfile, wait_until


def cli_case(root, body, seconds=2, *, writable=False):
    backend = root / "fake-cli"
    backend.write_text(f"#!{sys.executable}\nimport os, sys, time\nfrom pathlib import Path\n" + body)
    backend.chmod(0o755)
    prompt = root / "prompt.txt"
    prompt.write_text("text")
    state = root / "state"
    env = dict(os.environ, CODEX_BIN=str(backend), AIW_STATE=str(state), AIW_CODEX_SHARED_HOME="1")
    argv = [sys.executable, str(REPO / "ai_worker.py"), "codex", str(root), str(seconds),
            str(prompt), "--no-fallback", "--no-findings"]
    if not writable:
        argv.append("--ro")
    return state, argv, env


def result_row(state):
    return json.loads((state / "seat-ledger.jsonl").read_text().splitlines()[-1])


def idle_active_stdout():
    with tempfile.TemporaryDirectory() as td:
        body = ("start = time.monotonic()\n"
                "for i in range(18):\n"
                " print(i, flush=True)\n"
                " time.sleep(max(0, start + (i + 1) * .5 - time.monotonic()))\n")
        state, argv, env = cli_case(Path(td), body, seconds=3)
        run = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=18)
        check(run.returncode == 0 and result_row(state)["kind"] == "ok", repr(run))
        check(run.stdout.splitlines() == [str(i) for i in range(18)], repr(run))


def idle_warning_and_stop():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        state, argv, env = cli_case(root, "print('partial', flush=True)\ntime.sleep(30)\n", seconds=4)
        env["AIW_QUIET_SECONDS"] = "5.5"
        with (root / "stderr").open("w+") as stderr:
            started = time.monotonic()
            with subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=stderr, text=True) as proc:
                def warned():
                    stderr.seek(0)
                    warning = "秒无动静，再 4 秒无动静将停止" in stderr.read()
                    inflight = state / "inflight" / f"{proc.pid}.json"
                    return warning and inflight.exists() and json.loads(inflight.read_text()).get("idle_warned")
                wait_until(warned, "未在停止前看见提醒与 idle_warned", timeout=8)
                check(proc.poll() is None and time.monotonic() - started >= 3.8, "提醒过早或已经停止")
                inflight = json.loads((state / "inflight" / f"{proc.pid}.json").read_text())
                status_path = Path(inflight["run_dir"]) / "status.json"
                # Publish quiet after the idle warning, while the idle stop deadline is pending.
                wait_until(lambda: json.loads(status_path.read_text())["state"] == "quiet",
                           "停止前未发布 quiet", timeout=4)
                proc.communicate(timeout=12)
                status = json.loads(status_path.read_text())
                check(status["state"] == "error" and status["lastOutputAt"] is not None, str(status))
                check(proc.returncode == 124, str(proc.returncode))
        row = result_row(state)
        check(7.8 <= row["secs"] < 12 and row["kind"] == "timeout" and row["timeout_reason"] == "idle"
              and row["timeout_s"] == 4 and row["err_tail"].startswith("timeout (idle "), str(row))
        check((Path(row["run_dir"]) / "output.md").read_text() == "partial\n", "超时产出丢失")


def idle_total_cap():
    with tempfile.TemporaryDirectory() as td:
        state, argv, env = cli_case(Path(td), "while True:\n print('active', flush=True)\n time.sleep(.5)\n")
        run = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=14)
        row = result_row(state)
        check(run.returncode == 124 and row["kind"] == "timeout" and row["timeout_reason"] == "total"
              and row["timeout_s"] == 2 and row["err_tail"].startswith("timeout (total ")
              and 7.9 <= row["secs"] < 12 and "无动静" not in run.stderr, repr(run))


def idle_scratch_activity():
    with tempfile.TemporaryDirectory() as td:
        body = ("start = time.monotonic()\n"
                "for i in range(14):\n"
                " Path(os.environ['AIW_SCRATCH'], 'heartbeat').write_text(str(i))\n"
                " time.sleep(max(0, start + (i + 1) * .5 - time.monotonic()))\n"
                "print('done')\n")
        state, argv, env = cli_case(Path(td), body, seconds=3)
        run = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=15)
        check(run.returncode == 0 and result_row(state)["kind"] == "ok" and "无动静" not in run.stderr, repr(run))


def idle_workdir_activity():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        body = ("start = time.monotonic()\n"
                "for i in range(11):\n"
                " Path('heartbeat').write_text(str(i))\n"
                " time.sleep(max(0, start + (i + 1) * .5 - time.monotonic()))\n"
                "print('done')\n")
        state, argv, env = cli_case(root, body, seconds=2, writable=True)
        run = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=14)
        check(run.returncode == 0 and result_row(state)["kind"] == "ok" and "无动静" not in run.stderr, repr(run))
        check((root / "heartbeat").read_text() == "10", "工作目录写入未完成")


def idle_timeout_defaults():
    from unittest.mock import patch
    import ai_worker as worker
    import seats_config

    config = {"seats": {"plain": {}, "slow": {"default_timeout": 3100}}}
    with patch.object(worker, "SEATS", config):
        for role, seconds in (("write", 2400), ("review", 1800), ("draft", 1200)):
            check(worker.dispatch_positionals([role, ".", "task.txt"]) == (role, ".", None, "task.txt"), role)
            check(worker.default_timeout("plain", role) == seconds, role)
            check(worker.default_timeout("slow", role) == 3100, role)
        check(worker.default_timeout("plain") == 1800 and worker.default_timeout("slow") == 3100, "点名座位")
        check(worker.dispatch_positionals(["slow", ".", "17", "task.txt"])[2] == 17, "旧格式")
        check(worker.dispatch_positionals(["slow", ".", "./17"])[3] == "./17", "数字文件名")
        try:
            worker.dispatch_positionals(["slow", ".", "17"])
        except worker.AttachError:
            pass
        else:
            raise AssertionError("只给数字超时而缺 prompt 应报错")
    for bad in (0, -1, 1.5, "3", True, None):
        merged = seats_config.load_public(REPO)
        merged["seats"]["codex"]["default_timeout"] = bad
        check(any("seats.codex.default_timeout" in error for error in seats_config.validate(merged)), repr(bad))


def idle_agent_use_partial_response():
    import ai_worker as worker
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        script = root / "agent.py"
        script.write_text(
            "import sys, time\nfrom pathlib import Path\n"
            "assert sys.argv[sys.argv.index('--timeout') + 1] == '4'\n"
            "out = Path(sys.argv[2]); out.mkdir()\n"
            "(out / 'response.txt').write_text('partial response')\n"
            "time.sleep(30)\n")
        result = worker.run_agent_use_files({"provider": "test"}, script, root / "task.txt",
                                            root / "result", root, str(root), 1)
        check((result["kind"], result["rc"], result["timeout_reason"], result["timeout_s"], result["out"])
              == ("timeout", 124, "idle", 1, "partial response"), str(result))
        check((root / "output.md").read_text() == "partial response", "agent-use 部分产出丢失")


CASES = {case.__name__: case for case in (
    idle_active_stdout, idle_warning_and_stop, idle_total_cap, idle_scratch_activity, idle_workdir_activity,
    idle_timeout_defaults, idle_agent_use_partial_response,
)}
