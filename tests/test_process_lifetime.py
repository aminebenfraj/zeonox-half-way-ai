import os
import subprocess
import sys
import unittest

from core.process_lifetime import SUPERVISOR_OWNS_CHILDREN


_WORKER_SCRIPT = """
import subprocess
import sys
from core.process_lifetime import bind_child_processes_to_exit

bind_child_processes_to_exit()
browser = subprocess.Popen(
    [sys.executable, '-c', 'import time; time.sleep(60)'],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    creationflags=subprocess.CREATE_NO_WINDOW,
)
print(browser.pid, flush=True)
"""

_SUPERVISOR_SCRIPT = """
import os
import subprocess
import sys
from core.process_lifetime import SUPERVISOR_OWNS_CHILDREN, bind_child_processes_to_exit

bind_child_processes_to_exit()
subprocess.run(
    [sys.executable, '-c', sys.argv[1]],
    env={**os.environ, SUPERVISOR_OWNS_CHILDREN: '1'},
    check=True,
)
print('worker exited', flush=True)
sys.stdin.readline()
"""


@unittest.skipUnless(sys.platform == "win32", "requires Windows process jobs")
class ProcessLifetimeTests(unittest.TestCase):
    def test_supervisor_exit_stops_browser_after_its_worker_has_exited(self):
        import _winapi

        env = os.environ.copy()
        env.pop(SUPERVISOR_OWNS_CHILDREN, None)
        with subprocess.Popen(
            [sys.executable, "-c", _SUPERVISOR_SCRIPT, _WORKER_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ) as supervisor:
            browser = None
            try:
                pid = int(supervisor.stdout.readline())
                browser = _winapi.OpenProcess(0x00100001, False, pid)  # SYNCHRONIZE | PROCESS_TERMINATE
                self.assertEqual(supervisor.stdout.readline().strip(), "worker exited")
                self.assertEqual(_winapi.WaitForSingleObject(browser, 0), _winapi.WAIT_TIMEOUT)

                supervisor.terminate()
                supervisor.wait(timeout=5)
                self.assertEqual(_winapi.WaitForSingleObject(browser, 5000), _winapi.WAIT_OBJECT_0)
            finally:
                if supervisor.poll() is None:
                    supervisor.kill()
                if browser is not None:
                    if _winapi.WaitForSingleObject(browser, 0) == _winapi.WAIT_TIMEOUT:
                        _winapi.TerminateProcess(browser, 1)
                    _winapi.CloseHandle(browser)
