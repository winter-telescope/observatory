"""
WSP-side camera client (wsp/camera/camera.py BaseCamera) freshness checks.

With the spring daemon on the same machine as WSP, an unreachable daemon is
a fast connection refusal, so the remaining failure to detect is a daemon
that is alive but whose status has stopped advancing (its poll loop stuck
behind a hung GUI). These tests drive update_state() with a fake remote
object and check the daemon_status_age / daemon_status_stale keys, that a
dead daemon is reported without raising, and (against a real Pyro daemon
that hangs) that a call never blocks the caller past camera_link.pyro_timeout.

Run with:  python -m pytest tests/test_camera_link.py -v
"""

import os
import subprocess
import sys
import threading
import time
from datetime import datetime

import pytest

import Pyro5.core
import Pyro5.server

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

WSP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WSP_ROOT)

from PyQt5 import QtCore  # noqa: E402

from wsp.camera.camera import BaseCamera  # noqa: E402
from wsp.camera.state import CameraState  # noqa: E402


class FakeRemote:
    """Stands in for the Pyro proxy to a camera interface daemon."""

    def __init__(self):
        self.age_s = 0.0
        self.dead = False
        self.camera_state = "READY"

    def getStatus(self):
        if self.dead:
            raise ConnectionRefusedError("daemon gone")
        return {
            "camera_state": self.camera_state,
            "connected": True,
            "timestamp": datetime.utcnow().timestamp() - self.age_s,
            "tec_temp": -60.0,
            "exptime": 1.0,
        }


@pytest.fixture
def cam():
    QtCore.QCoreApplication.instance() or QtCore.QCoreApplication([])
    config = {"camera_link": {"stale_status_s": 5.0}}
    # ns host with nothing listening: init fails fast, we inject the remote
    c = BaseCamera(WSP_ROOT, config, "fake", "FakeCamera",
                   ns_host_camera="127.0.0.1", ns_host_hk="127.0.0.1")
    c.remote_object = FakeRemote()
    c.connected = True
    c.is_connected = True
    return c


def test_fresh_status_is_not_stale(cam):
    cam.update_state()
    assert cam.state["is_connected"] is True
    assert cam.state["camera_state"] == CameraState.READY.value
    assert cam.state["daemon_status_stale"] is False
    assert abs(cam.state["daemon_status_age"]) < 2.0


def test_stale_status_is_flagged_and_clears(cam):
    cam.update_state()
    cam.remote_object.age_s = 30.0  # daemon stamp stopped advancing
    cam.update_state()
    assert cam.state["daemon_status_stale"] is True
    assert cam.state["daemon_status_age"] > 5.0
    # link itself is still up, values still delivered
    assert cam.state["is_connected"] is True
    assert cam.state["tec_temp"] == -60.0

    cam.remote_object.age_s = 0.0
    cam.update_state()
    assert cam.state["daemon_status_stale"] is False


def test_dead_daemon_is_reported_without_raising(cam):
    cam.update_state()
    cam.remote_object.dead = True
    cam.update_state()  # must not raise into the housekeeping loop
    assert cam.state["is_connected"] is False
    assert cam.camera_state == CameraState.ERROR
    # a second tick with the daemon still gone is equally harmless
    cam.update_state()
    assert cam.state["is_connected"] is False


# ---------------------------------------------------------------------------
# bounded Pyro timeout against a real daemon that hangs
# ---------------------------------------------------------------------------
NS_HOST = "127.0.0.1"


class HangingCamera:
    """A daemon whose getStatus never returns in time (poll loop stuck)."""

    @Pyro5.server.expose
    def getStatus(self):
        time.sleep(20)
        return {}


@pytest.fixture
def hanging_daemon():
    ns_proc = subprocess.Popen(
        [sys.executable, "-m", "Pyro5.nameserver", "-n", NS_HOST],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            ns = Pyro5.core.locate_ns(host=NS_HOST)
            break
        except Exception:
            time.sleep(0.1)
    else:
        ns_proc.kill()
        raise AssertionError("name server did not start")

    daemon = Pyro5.server.Daemon(host=NS_HOST)
    uri = daemon.register(HangingCamera())
    ns.register("HangingCamera", uri, safe=False)
    threading.Thread(target=daemon.requestLoop, daemon=True).start()
    yield "HangingCamera"
    daemon.shutdown()
    ns_proc.kill()
    ns_proc.wait(timeout=10)


def test_hung_daemon_costs_at_most_pyro_timeout(hanging_daemon):
    QtCore.QCoreApplication.instance() or QtCore.QCoreApplication([])
    config = {"camera_link": {"pyro_timeout": 1.0}}
    cam = BaseCamera(WSP_ROOT, config, "hung", hanging_daemon,
                     ns_host_camera=NS_HOST, ns_host_hk=NS_HOST)
    # constructor already did one update_state; time a second one explicitly
    t0 = time.perf_counter()
    cam.update_state()
    dt = time.perf_counter() - t0
    assert dt < 2.5, f"update_state blocked for {dt:.1f}s"
    assert cam.state["is_connected"] is False
    assert cam.camera_state == CameraState.ERROR
