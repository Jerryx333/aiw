"""Reaper tests: fake ps inventory, real child signalling, no host inventory."""
import os
import signal
import subprocess
import sys
import threading
from unittest.mock import call, patch

import reap
from support import check


def reap_filters():
    uid = os.getuid()
    commands = {
        101: 'python3 -m http.server 8000',
        102: 'python3 -m http.server 8001',
        103: 'hc serve vite',
        104: 'chrome-use __panel-service pytest',
        105: 'python3 -m http.server 8002',
        106: 'vite',
        107: 'python3 -c "print(\'pytest\')"',
        108: 'python3 -m http.server 8003',
    }
    env = {101: 'CLAUDE_PID=900', 102: 'CLAUDE_PID=901', 105: 'CLAUDE_PID=900 AIW_KEEP=1',
           106: 'CLAUDE_PID=900 AIW_OWNER_PID=902', 108: 'CLAUDE_PID=900'}
    reads = []
    def ps(*args):
        if args[0] == '-A':
            return '\n'.join(f'{pid} {2 if pid == 108 else 1} {uid} 01:00:00 {cmd}'
                             for pid, cmd in commands.items())
        pid = int(args[-1]); reads.append(pid)
        return commands[pid] + ' ' + env[pid]
    with patch.object(reap, 'ps', side_effect=ps), patch.object(reap, 'owner_dead', side_effect=lambda p: p != 901):
        check([p['pid'] for p in reap.candidates()] == [101, 106], 'dead owners only')
        check(set(reads) == {101, 102, 105, 106}, 'filter before reading environment')
        check([p['pid'] for p in reap.candidates(owner=901, min_age=0)] == [102], 'explicit live owner')
        check([p['pid'] for p in reap.candidates(owner=900)] == [101], 'owner precedence and keep')
        check(list(reap.candidates(min_age=4000)) == [], 'age filter')
        with patch.object(reap, 'terminate') as terminate:
            lines = []
            check(reap.reap(dry_run=True, report=lines.append) == 2, 'dry run count')
            terminate.assert_not_called()
            check(all('将回收' in line for line in lines), lines)
    for command in ('herdr pytest', 'claude pytest', 'codex vite', 'Google Chrome vite',
                    'ChromeUse pytest', 'hc serve', 'unrelated --name pytest'):
        check(not reap.allowed(command), command)
    for command in ('/usr/bin/python3 -m http.server', '/bin/node /tmp/node_modules/.bin/vite',
                    'next dev', 'webpack serve', 'webpack-dev-server', 'npm run preview',
                    'pnpm run dev', 'node --test', 'vitest', 'jest', 'pytest', 'xcodebuild'):
        check(reap.allowed(command), command)
    check(reap.age_seconds('2-01:02:03') == 176523, 'etime days')


def reap_real_child():
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    # A waiter reaps the test child, unlike a real orphan which launchd reaps.
    waiter = threading.Thread(target=child.wait)
    waiter.start()
    try:
        def ps(*args):
            if args[0] == '-A':
                return f'{child.pid} 1 {os.getuid()} 01:00:00 python3 -m http.server 9876'
            return 'python3 -m http.server 9876 CLAUDE_PID=99999999'
        with patch.object(reap, 'ps', side_effect=ps), patch.object(reap, 'owner_dead', return_value=True):
            check(reap.reap(report=None) == 1, 'real child reclaimed')
        waiter.join(timeout=2)
        check(child.returncode == -signal.SIGTERM, child.returncode)
    finally:
        if child.poll() is None:
            child.kill()
        waiter.join(timeout=3)


def reap_owner_liveness_and_escalation():
    check(not reap.owner_dead(os.getpid()), 'current process owner is alive')
    with patch.object(reap.os, 'kill', side_effect=ProcessLookupError):
        check(reap.owner_dead(99999), 'missing owner')
    with patch.object(reap.os, 'kill', side_effect=PermissionError):
        check(not reap.owner_dead(99999), 'unreadable owner is not dead')
    for group in (True, False):
        with patch.object(reap.os, 'getpgid', return_value=123 if group else 456), \
                patch.object(reap.os, 'kill') as kill, patch.object(reap.os, 'killpg') as killpg, \
                patch.object(reap.time, 'monotonic', side_effect=[0, 6]):
            check(reap.terminate(123), 'terminate count')
            sender = killpg if group else kill
            check(sender.call_args_list == [((123, signal.SIGTERM), {}), ((123, signal.SIGKILL), {})], sender.call_args_list)
            (kill if group else killpg).assert_not_called()
    with patch.object(reap, 'reap') as run:
        reap.main(['--dry-run', '--owner', '123'])
        check(run.call_args.kwargs == dict(dry_run=True, owner=123, min_age=0), run.call_args)
        reap.main([])
        check(run.call_args.kwargs['min_age'] == 1800, run.call_args)


def reap_group_poll_permission_error():
    pid = 123
    with patch.object(reap.os, 'getpgid', return_value=pid), \
            patch.object(reap.os, 'killpg', side_effect=[None, PermissionError]) as killpg:
        check(reap.terminate(pid), 'group counted after SIGTERM')
        check(killpg.call_args_list == [call(pid, signal.SIGTERM), call(pid, 0)], killpg.call_args_list)


CASES = {name: value for name, value in globals().copy().items()
         if name.startswith('reap_') and callable(value)}
