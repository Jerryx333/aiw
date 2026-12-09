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


def idle_status_without_activity_done():
    from ai_worker import run_group

    with tempfile.TemporaryDirectory() as td:
        status_dir = Path(td)
        result = run_group([sys.executable, "-c", "print('finished')"], 5, status_dir=status_dir)
        check(result.returncode == 0 and result.stdout == "finished\n", str(result))
        status = json.loads((status_dir / "status.json").read_text())
        check(status["state"] == "done", str(status))


def idle_status_without_activity_timeout():
    from ai_worker import run_group

    with tempfile.TemporaryDirectory() as td:
        status_dir = Path(td)
        try:
            run_group([sys.executable, "-c", "import time; time.sleep(10)"], 0.5, status_dir=status_dir)
        except subprocess.TimeoutExpired:
            pass
        else:
            raise AssertionError("应触发总超时")
        status = json.loads((status_dir / "status.json").read_text())
        check(status["state"] == "error", str(status))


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
            "assert sys.argv[sys.argv.index('--timeout') + 1] == '11'\n"
            "out = Path(sys.argv[2]); out.mkdir()\n"
            "(out / 'response.txt').write_text('partial response')\n"
            "time.sleep(30)\n")
        result = worker.run_agent_use_files({"provider": "test", "human_wait_timeout": 7}, script, root / "task.txt",
                                            root / "result", root, str(root), 1)
        check((result["kind"], result["rc"], result["timeout_reason"], result["timeout_s"], result["out"])
              == ("timeout", 124, "idle", 1, "partial response"), str(result))
        check((root / "output.md").read_text() == "partial response", "agent-use 部分产出丢失")


def human_case(root, delay, *, seconds=2, tail="", config=None, command="chrome-use"):
    child = root / command
    child.write_text(f"#!{sys.executable}\nimport time\ntime.sleep({delay})\n")
    child.chmod(0o755)
    body = ("import subprocess\nprint('partial', flush=True)\n"
            f"subprocess.run([{str(child)!r}, 'session', 'handoff', '--wait', "
            "'--note', 'Approve browser login', '--token', 'fixture-secret', "
            "'--until-url', 'https://example.org/?token=fixture-url-secret'])\n" + tail)
    state, argv, env = cli_case(root, body, seconds=seconds)
    cfg = root / "seats.json"
    cfg.write_text(json.dumps(config or {}))
    env.update(AIW_CONFIG=str(cfg), AIW_DISCORD_CHANNEL="")
    return state, argv, env


def human_wait_pauses_total():
    with tempfile.TemporaryDirectory() as td:
        state, argv, env = human_case(Path(td), 9)
        run = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=17)
        row = result_row(state)
        check(run.returncode == 0 and row["kind"] == "ok" and row["secs"] > 8
              and row["human_wait_s"] > 0, repr(run))
        check(run.stderr.count("[ai-worker] 等人：") == 1 and "无动静" not in run.stderr
              and "Approve browser login" in run.stderr and "--until-url" in run.stderr
              and "fixture-secret" not in run.stderr and "fixture-url-secret" not in run.stderr, repr(run))


def human_wait_timeout_preserves_output():
    with tempfile.TemporaryDirectory() as td:
        state, argv, env = human_case(Path(td), 30, config={"seats": {"codex": {"human_wait_timeout": 2}}})
        run = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=10)
        row = result_row(state)
        check(run.returncode == 124 and row["kind"] == "timeout" and row["timeout_reason"] == "human"
              and row["err_tail"] == "timeout (human 2s)" and row["human_wait_s"] >= 2, str(row))
        check((Path(row["run_dir"]) / "output.md").read_text() == "partial\n", "超时产出丢失")


def human_wait_restarts_idle():
    with tempfile.TemporaryDirectory() as td:
        idle_seconds = 2
        state, argv, env = human_case(Path(td), 5, seconds=idle_seconds, tail="time.sleep(30)\n")
        run = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=20)
        row = result_row(state)
        human_wait_s = row.get("human_wait_s", 0)
        check(run.returncode == 124 and row["timeout_reason"] == "idle"
              and human_wait_s > 0 and "无动静" in run.stderr, str(row))
        expected_secs = human_wait_s + 2 * idle_seconds
        check(expected_secs - 0.5 <= row["secs"] <= expected_secs + 4, str(row))


def human_wait_custom_patterns():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        config = {"human_wait_patterns": [r"[/ ]custom-handoff +session +handoff"],
                  "seats": {"codex": {"human_wait_timeout": 1}}}
        state, argv, env = human_case(root, 30, config=config, command="custom-handoff")
        run = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=10)
        row = result_row(state)
        check(run.returncode == 124 and row["timeout_reason"] == "human", str(row))


def human_wait_config_validation():
    import doctor_config
    import seats_config
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as td:
        cfg = Path(td) / "seats.json"
        bad = {"human_wait_patterns": ["["], "seats": {"codex": {"human_wait_timeout": True}}}
        cfg.write_text(json.dumps(bad))
        merged = seats_config.combine(seats_config.load_public(REPO), bad)
        errors = seats_config.validate(merged)
        check(any("human_wait_patterns" in error for error in errors)
              and any("human_wait_timeout" in error for error in errors), str(errors))
        with patch.dict(os.environ, {"AIW_CONFIG": str(cfg)}):
            check(doctor_config.local_config(REPO) == 2, "doctor 应拒绝两处非法配置")


def human_wait_chrome_handoff_pattern():
    import ai_worker as worker

    commands = (
        "/usr/local/bin/chrome-use session handoff --wait",
        "/opt/homebrew/Cellar/python@3.15/3.15.2/Frameworks/Python.framework/"
        "Versions/3.15/Resources/Python.app/Contents/MacOS/Python "
        "/var/folders/tmp/chrome-use session handoff --wait",
        "/usr/local/bin/node /tmp/bin/npx --yes chrome-use --session work "
        "--quiet session handoff --wait",
        "/bin/bash -c exec /tmp/bin/chrome-use session handoff --wait",
        "npm exec --yes chrome-use@latest session handoff --wait",
        "npx chrome-use@1.2.3 session handoff",
    )
    for command in commands:
        check(worker.CHROME_HANDOFF.search(command) is not None, command)
        check(worker.human_wait_detail(command)[0] == "chrome-use session handoff", command)
    for command in (
        "grep 'chrome-use session handoff'",
        'grep "/tmp/bin/chrome-use session handoff"',
        "vim notes/chrome-use session handoff.md",
        "grep chrome-use session handoff",
        "/tmp/not-chrome-use session handoff",
    ):
        check(worker.CHROME_HANDOFF.search(command) is None, command)


def human_wait_process_scope():
    from unittest.mock import patch
    import ai_worker as worker

    listing = (
        "88 1 88 chrome-use session handoff --wait\n"
        "11 1 11 /usr/bin/grep chrome-use session handoff\n"
        "21 11 21 /bin/sh -c wrapper\n"
    )
    with (patch.object(worker.sys, "platform", "darwin"),
          patch.object(worker.subprocess, "run") as ps):
        patterns = (worker.CHROME_HANDOFF,)
        ps.return_value.stdout = listing
        check(worker.human_wait_command(11, patterns) is None, "其他进程或说明文字触发等人")
        for child in ("31 1 11 /usr/local/bin/chrome-use session handoff --wait",
                      "31 21 21 npx --yes chrome-use --session work session handoff --wait",
                      "31 21 21 /usr/local/bin/node /tmp/bin/chrome-use session handoff --wait"):
            ps.return_value.stdout = listing + child
            check(worker.human_wait_command(11, patterns) == child.split(None, 3)[3], child)


def human_wait_slow_process_scan():
    from unittest.mock import patch
    import ai_worker as worker

    def slow_ps(argv, *, timeout, **kwargs):
        time.sleep(min(1, timeout))
        if timeout < 1:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 0, "21 1 21 npx chrome-use@latest session handoff --wait\n")

    with (patch.object(worker.sys, "platform", "darwin"),
          patch.object(worker.subprocess, "run", side_effect=slow_ps),
          patch.object(worker, "notify_human_wait"),
          patch.object(worker.RunActivity, "update_inflight")):
        activity = worker.RunActivity("codex", None, None, None, None,
                                      config={"human_wait_timeout": 1})
        output = object.__new__(worker.ProcessOutput)
        output.status = None
        output.process = type("FakeProcess", (), {"pid": 21, "args": ["fake-cli"], "poll": lambda self: None})()
        output.readers = ()
        output.last_bytes = [0.0, 0.0]
        try:
            output.wait(1, activity, time.monotonic())
        except worker.ActivityTimeout as error:
            check(error.reason == "human", str(error))
        else:
            raise AssertionError("应识别等人并触发等人超时")


def human_wait_notifies_once():
    from unittest.mock import patch
    import ai_worker as worker

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        inflight = root / "inflight" / f"{os.getpid()}.json"
        inflight.parent.mkdir()
        inflight.write_text("{}")
        waiting = []
        handoff = "chrome-use session handoff --note Approve browser login"
        with (patch.object(worker, "STATE", root),
              patch.object(worker, "human_wait_command",
                           side_effect=[handoff, worker.PROCESS_SCAN_UNAVAILABLE, handoff]),
              patch.object(worker.sys, "platform", "darwin"),
              patch.object(worker, "discord_channel", return_value="fixture"),
              patch.object(worker, "send_discord") as discord,
              patch.object(worker.subprocess, "run",
                           side_effect=lambda *a, **kw: waiting.append(json.loads(inflight.read_text()))) as osascript):
            activity = worker.RunActivity("codex", None, None, None, None)
            activity.human_timeout = 1
            argv = [sys.executable, "-c", "import time; time.sleep(5)"]
            try:
                worker.run_group(argv, 1, activity=activity)
            except worker.ActivityTimeout as error:
                check(error.reason == "human", str(error))
            else:
                raise AssertionError("应触发等人超时")
            wait_until(lambda: osascript.call_count == 1 and discord.call_count == 1, "等人通知未各发一次")
            data = json.loads(inflight.read_text())
            check("waiting_human" not in data and data["human_wait_total"] >= 1, str(data))
            check(waiting[0]["waiting_human"]["since"]
                  and "Approve browser login" in waiting[0]["waiting_human"]["detail"], str(waiting))
            check(discord.call_args.args[0].endswith("Approve browser login"), str(discord.call_args))
            check(osascript.call_args.args[0][0] == "/usr/bin/osascript", str(osascript.call_args))


CASES = {case.__name__: case for case in (
    idle_status_without_activity_done, idle_status_without_activity_timeout,
    idle_active_stdout, idle_warning_and_stop, idle_total_cap, idle_scratch_activity, idle_workdir_activity,
    idle_timeout_defaults, idle_agent_use_partial_response,
    human_wait_pauses_total, human_wait_timeout_preserves_output, human_wait_restarts_idle,
    human_wait_custom_patterns, human_wait_config_validation, human_wait_chrome_handoff_pattern, human_wait_process_scope,
    human_wait_slow_process_scan, human_wait_notifies_once,
)}
