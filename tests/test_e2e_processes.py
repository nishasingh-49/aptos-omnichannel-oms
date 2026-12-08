"""End-to-end with REAL processes: mock payment provider + two API replicas sharing one database.
One replica is killed with SIGKILL (kill -9) in the middle of a concurrent checkout run.
This is the SQLite flavour of the docker-compose run; the same harness.load script drives both."""
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_up(url, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if requests.get(url + "/health", timeout=1).status_code == 200:
                return
        except requests.RequestException:
            time.sleep(0.2)
    raise RuntimeError("did not start: " + url)


class KillNineTest(unittest.TestCase):
    def setUp(self):
        self.procs = []
        self.dir = tempfile.mkdtemp()
        self.db_url = "sqlite:///" + os.path.join(self.dir, "e2e.db")
        env = dict(os.environ, PYTHONPATH=ROOT)
        subprocess.check_call([sys.executable, "-m", "harness.seed", "--db", self.db_url, "--units", "700"],
                              cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
        self.pay_port = free_port()
        self.pay_url = "http://127.0.0.1:%d" % self.pay_port
        self._spawn("harness.mock_payment", dict(env, PORT=str(self.pay_port), TIMEOUT_SLEEP_S="1.2"))
        wait_up_pay = time.time() + 15
        while time.time() < wait_up_pay:
            try:
                requests.get(self.pay_url + "/debug/charges", timeout=1)
                break
            except requests.RequestException:
                time.sleep(0.2)
        api_env = dict(env, DB_URL=self.db_url, PAYMENT_URL=self.pay_url, PAYMENT_TIMEOUT_S="0.6",
                       SAGA_LEASE_MS="2000", RECOVER_INTERVAL_MS="300", SWEEP_INTERVAL_MS="300",
                       HOLD_TTL_MS="3000", IDEMPOTENCY_WAIT_MS="30000")
        self.ports = [free_port(), free_port()]
        self.api = [self._spawn("app.wsgi", dict(api_env, PORT=str(p), REPLICA_ID="R%d" % (i + 1)))
                    for i, p in enumerate(self.ports)]
        self.urls = ["http://127.0.0.1:%d" % p for p in self.ports]
        for u in self.urls:
            wait_up(u)

    def _spawn(self, module, env):
        p = subprocess.Popen([sys.executable, "-m", module], cwd=ROOT, env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()

    def test_kill_replica_mid_run_keeps_every_invariant(self):
        load = subprocess.Popen(
            [sys.executable, "-m", "harness.load", "--urls", ",".join(self.urls), "--db", self.db_url,
             "--payment-url", self.pay_url, "--orders", "300", "--concurrency", "40", "--replay", "100",
             "--settle-timeout", "90"],
            cwd=ROOT, env=dict(os.environ, PYTHONPATH=ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        time.sleep(1.5)
        self.api[1].kill()                               # kill -9 on POSIX, TerminateProcess on Windows          # kill -9 replica R2 mid-checkout
        out, _ = load.communicate(timeout=240)
        print("\n" + out)
        self.assertEqual(load.returncode, 0, out)
        self.assertIn("INVARIANTS PASS", out)
        self.assertIn("RESULT: PASS", out)
        # guard against a vacuous pass: real sales happened, stock ran out, and payments failed in every way
        m = requests.get(self.urls[0] + "/metrics", timeout=5).json()
        states = m["orders_by_state"]
        self.assertGreaterEqual(states.get("CONFIRMED", 0), 30, m)
        self.assertGreaterEqual(states.get("PAYMENT_DECLINED", 0), 5, m)
        self.assertIn("409", out)                         # some checkouts hit OUT_OF_STOCK


if __name__ == "__main__":
    unittest.main()
