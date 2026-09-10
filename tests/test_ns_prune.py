"""
prune_dead_registrations (wsp/daemon/daemon_utils.py): remove name server
entries whose daemon no longer answers, keep live ones, tolerate an
unreachable name server.

Run with:  python -m pytest tests/test_ns_prune.py -v
"""

import os
import subprocess
import sys
import threading
import time

import pytest

import Pyro5.client
import Pyro5.core
import Pyro5.server

WSP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WSP_ROOT)

from wsp.daemon.daemon_utils import (  # noqa: E402
    locate_ns_with_timeout,
    prune_dead_registrations,
)

NS_HOST = "127.0.0.1"


@pytest.fixture(scope="module")
def nameserver():
    proc = subprocess.Popen(
        [sys.executable, "-m", "Pyro5.nameserver", "-n", NS_HOST],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            locate_ns_with_timeout(NS_HOST, 1.0)
            break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        raise AssertionError("name server did not start")
    yield proc
    proc.kill()
    proc.wait(timeout=10)


class Dummy:
    @Pyro5.server.expose
    def ping(self):
        return "pong"


@pytest.fixture
def live_daemon():
    daemon = Pyro5.server.Daemon(host=NS_HOST)
    uri = daemon.register(Dummy())
    t = threading.Thread(target=daemon.requestLoop, daemon=True)
    t.start()
    yield uri
    daemon.shutdown()


def test_prune_removes_dead_keeps_alive(nameserver, live_daemon):
    ns = locate_ns_with_timeout(NS_HOST, 2.0)
    # a dead registration: nothing listens on port 1
    ns.register("SPRINGCamera", "PYRO:obj_dead@127.0.0.1:1", safe=False)
    ns.register("SUMMERCamera", live_daemon, safe=False)

    t0 = time.time()
    result = prune_dead_registrations(
        NS_HOST, ["SPRINGCamera", "SUMMERCamera", "NoSuchCamera"], timeout=2.0
    )
    assert time.time() - t0 < 5.0
    assert result == {"SPRINGCamera": "removed", "SUMMERCamera": "alive", "NoSuchCamera": "absent"}

    names = ns.list()
    assert "SPRINGCamera" not in names
    assert "SUMMERCamera" in names
    ns._pyroRelease()


def test_prune_tolerates_unreachable_name_server():
    # non-routable address: must time out and return, never raise
    t0 = time.time()
    result = prune_dead_registrations("10.255.255.1", ["SPRINGCamera"], timeout=1.0)
    assert time.time() - t0 < 4.0
    assert result == {"SPRINGCamera": "absent"}
