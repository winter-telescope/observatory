"""
Name server registration keeper (wsp/daemon/daemon_utils.PyroDaemon).

Runs a Pyro name server and wsp/daemon/test_daemon.py as subprocesses on
127.0.0.1 and checks that a daemon:

1. starts and serves before the name server exists, then registers once
   the name server appears;
2. re-registers after the name server is restarted (empty registry);
3. replaces a stale entry left by a previous instance when restarted;
4. keeps serving direct connections while its name server host is
   unreachable, with the registration checks bounded by the timeout;
5. does all of the above within the configured interval plus a margin.

Run with:  python -m pytest tests/test_ns_registration.py -v
"""

import os
import re
import subprocess
import sys
import threading
import time

import Pyro5.client
import Pyro5.core
import Pyro5.errors

WSP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEST_DAEMON = os.path.join(WSP_ROOT, "wsp", "daemon", "test_daemon.py")
NS_HOST = "127.0.0.1"
NAME = "counter"

REGISTER_INTERVAL = 2.0  # s, passed to the test daemon
POLL_TIMEOUT = 2.0  # Pyro's request loop wakes at least this often
MARGIN = REGISTER_INTERVAL + POLL_TIMEOUT + 4.0  # generous: subprocess startup etc.

ENV = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONUNBUFFERED": "1"}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
class Proc:
    """Subprocess with its stdout captured line by line."""

    def __init__(self, cmd):
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=ENV
        )
        self.lines = []
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def _pump(self):
        for line in self.proc.stdout:
            self.lines.append(line.rstrip("\n"))

    def alive(self):
        return self.proc.poll() is None

    def kill(self):
        if self.alive():
            self.proc.kill()
        try:
            self.proc.wait(timeout=10)
        except Exception:
            pass

    def wait_for_line(self, pattern, timeout):
        rx = re.compile(pattern)
        deadline = time.time() + timeout
        while time.time() < deadline:
            for line in list(self.lines):
                m = rx.search(line)
                if m:
                    return m
            if not self.alive():
                break
            time.sleep(0.1)
        raise AssertionError(
            f"no line matching {pattern!r} within {timeout}s; output:\n" + "\n".join(self.lines)
        )


def start_ns():
    p = Proc([sys.executable, "-m", "Pyro5.nameserver", "-n", NS_HOST])
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            ns_lookup_raw(NAME)
        except Pyro5.errors.NamingError:
            return p  # server up, name not there: fine
        except Exception:
            time.sleep(0.1)
        else:
            return p
    p.kill()
    raise AssertionError("name server did not start:\n" + "\n".join(p.lines))


def start_daemon(ns_host=NS_HOST, interval=REGISTER_INTERVAL):
    p = Proc(
        [sys.executable, "-u", TEST_DAEMON, "-n", ns_host, "--register_interval", str(interval)]
    )
    m = p.wait_for_line(r"serving at (PYRO:[^\s;]+)", 20)
    p.uri = m.group(1)
    return p


def ns_lookup_raw(name, timeout=3.0):
    """Name server lookup with a timeout; raises on any failure."""
    ns_name = getattr(Pyro5.core, "NAMESERVER_NAME", "Pyro.NameServer")
    ns = Pyro5.client.Proxy(f"PYRO:{ns_name}@{NS_HOST}:{Pyro5.config.NS_PORT}")
    ns._pyroTimeout = timeout
    try:
        return str(ns.lookup(name))
    finally:
        ns._pyroRelease()


def ns_lookup(name):
    """Registered URI as a string, or None if the name is missing / NS is down."""
    try:
        return ns_lookup_raw(name)
    except Exception:
        return None


def wait_for_registration(uri, timeout=MARGIN):
    """Block until the name server maps NAME to `uri`; return elapsed seconds."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if ns_lookup(NAME) == uri:
            return time.time() - t0
        time.sleep(0.2)
    raise AssertionError(f"{NAME} not registered as {uri} within {timeout}s (have {ns_lookup(NAME)})")


def get_count(uri, timeout=5.0):
    proxy = Pyro5.client.Proxy(uri)
    proxy._pyroTimeout = timeout
    try:
        return proxy.getCount()
    finally:
        proxy._pyroRelease()


# ---------------------------------------------------------------------------
# tests
# ---------------------------------------------------------------------------
def test_daemon_starts_before_name_server_and_registers_later():
    assert ns_lookup(NAME) is None, "a name server is already running on 127.0.0.1"
    daemon = start_daemon()
    ns = None
    try:
        # 1) no name server: daemon must serve and stay alive
        daemon.wait_for_line(r"not registered with name server", MARGIN)
        time.sleep(2.0)
        assert daemon.alive(), "daemon died without a name server:\n" + "\n".join(daemon.lines)
        assert isinstance(get_count(daemon.uri), int)  # direct connection works

        # name server appears: registration follows within the interval
        ns = start_ns()
        elapsed = wait_for_registration(daemon.uri)
        assert elapsed < MARGIN
        daemon.wait_for_line(r"registered 'counter' ->", 5)
        # and a normal client lookup + call works
        assert isinstance(get_count(ns_lookup(NAME)), int)
    finally:
        daemon.kill()
        if ns:
            ns.kill()


def test_daemon_reregisters_after_name_server_restart():
    ns = start_ns()
    daemon = start_daemon()
    try:
        wait_for_registration(daemon.uri)
        count_before = get_count(daemon.uri)

        # 2) name server restarts with an empty registry
        ns.kill()
        ns = start_ns()
        assert ns_lookup(NAME) is None  # empty right after restart
        elapsed = wait_for_registration(daemon.uri)
        assert elapsed < MARGIN
        # same daemon instance, never restarted
        assert daemon.alive()
        assert get_count(ns_lookup(NAME)) >= count_before
    finally:
        daemon.kill()
        ns.kill()


def test_restarted_daemon_replaces_stale_entry():
    ns = start_ns()
    daemon = start_daemon()
    daemon2 = None
    try:
        wait_for_registration(daemon.uri)
        old_uri = daemon.uri

        # 3) daemon restarts; its stale entry is still in the name server
        daemon.kill()
        assert ns_lookup(NAME) == old_uri
        daemon2 = start_daemon()
        assert daemon2.uri != old_uri
        elapsed = wait_for_registration(daemon2.uri)
        assert elapsed < MARGIN
        daemon2.wait_for_line(r"replaced with", 5)
        assert isinstance(get_count(ns_lookup(NAME)), int)
    finally:
        daemon.kill()
        if daemon2:
            daemon2.kill()
        ns.kill()


def test_unreachable_name_server_host_does_not_wedge_serving():
    # 4) name server host that drops packets: connects hang until the timeout
    daemon = start_daemon(ns_host="10.255.255.1", interval=5.0)
    try:
        daemon.wait_for_line(r"not registered with name server", 30)
        assert daemon.alive()

        # a client connecting directly by URI is served; the first call may
        # wait for an in-progress registration check (<= ns_timeout = 3 s),
        # later calls reuse the connection and are handled by worker threads
        proxy = Pyro5.client.Proxy(daemon.uri)
        proxy._pyroTimeout = 10.0
        try:
            t0 = time.time()
            first = proxy.getCount()
            first_dt = time.time() - t0
            assert first_dt < 4.5, f"first call took {first_dt:.1f}s"
            worst = 0.0
            for _ in range(10):
                t0 = time.time()
                proxy.getCount()
                worst = max(worst, time.time() - t0)
                time.sleep(0.3)
            assert worst < 1.0, f"established connection stalled {worst:.1f}s"
        finally:
            proxy._pyroRelease()

        # still alive and still trying after the checks
        time.sleep(6.0)
        assert daemon.alive()
        assert isinstance(first, int)
    finally:
        daemon.kill()
