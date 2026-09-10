"""
SpringCameraInterface <-> GUI link behavior against a fake pirtcam GUI server.

The spring camera daemon now runs on the main computer and reaches the GUI
over the network, so the GUI link is the thing that breaks. Checks that the
daemon:

* connects, sends its init commands once, and mirrors GUI status;
* reports connected=False and camera_state ERROR when the GUI goes away,
  and keeps retrying;
* reconnects by itself when a GUI comes back (what pirtcam-watchdog
  produces), re-sending the init commands, and returns to READY;
* goes to ERROR when the GUI reports camera_connected False (camera off)
  and back to its previous state when it reports the camera again;
* never declares an in-flight exposure complete while it has no status.

The sibling pirt-camera-control checkout (../pirt-camera-control/src) is
used for the client if present; set WSP_TEST_INSTALLED_PIRTCAM=1 to test
against the installed pirtcam instead (an old client without fail-fast
makes loss detection take minutes, so expect timeouts there).

Run with:  python -m pytest tests/test_spring_daemon_link.py -v
"""

import json
import os
import socket
import sys
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

WSP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WSP_ROOT)
_PIRT_SRC = os.path.join(os.path.dirname(WSP_ROOT), "pirt-camera-control", "src")
if os.path.isdir(_PIRT_SRC) and not os.environ.get("WSP_TEST_INSTALLED_PIRTCAM"):
    sys.path.insert(0, _PIRT_SRC)

pytest.importorskip("pirtcam")

from PyQt5 import QtCore  # noqa: E402

from wsp.camera.daemons.spring_camera_daemon import SpringCameraInterface  # noqa: E402
from wsp.camera.state import CameraState  # noqa: E402


class FakeGui:
    """Minimal stand-in for the pirtcam GUI command server (JSON lines)."""

    def __init__(self, port=0):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.conns = []
        self.commands = []
        self.is_capturing = False
        self.camera_connected = True
        self.running = True
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while self.running:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        buf = b""
        while self.running:
            try:
                data = conn.recv(4096)
            except OSError:
                return
            if not data:
                return
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                cmd = json.loads(line)
                self.commands.append(cmd)
                name = cmd.get("command", "").upper()
                if name == "GET_STATUS":
                    reply = {
                        "status": "success",
                        "data": {
                            "camera_state": "READY" if self.camera_connected else "ERROR",
                            "camera_connected": self.camera_connected,
                            "exposure": 1.0,
                            "tec_temp": -60.0,
                            "tec_setpoint": -60.0,
                            "tec_enabled": 1,
                            "tec_locked": 1,
                            "tec_voltage": 5.0,
                            "is_capturing": self.is_capturing,
                            "current_frame": 0,
                            "total_frames": 1,
                            "capture_time_remaining": 0.0,
                        },
                    }
                else:
                    reply = {"status": "success", "message": f"{name} ok"}
                try:
                    conn.sendall((json.dumps(reply) + "\n").encode())
                except OSError:
                    return

    def close(self):
        self.running = False
        for c in self.conns:
            try:
                c.close()
            except OSError:
                pass
        self.sock.close()


def pump(seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        QtCore.QCoreApplication.processEvents(QtCore.QEventLoop.AllEvents, 50)
        time.sleep(0.02)


def wait_for(pred, timeout, what):
    deadline = time.time() + timeout
    while time.time() < deadline:
        QtCore.QCoreApplication.processEvents(QtCore.QEventLoop.AllEvents, 50)
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture
def app():
    return QtCore.QCoreApplication.instance() or QtCore.QCoreApplication([])


def make_config(port):
    return {
        "spring_camera": {
            "gui_host": "127.0.0.1",
            "gui_port": port,
            "status_timeout": 2.0,
            "reconnect_interval": 1.0,
            "status_failures_before_disconnect": 2,
        }
    }


@pytest.fixture
def iface_factory(app):
    made = []

    def make(gui):
        iface = SpringCameraInterface(name="SPRINGtest", config=make_config(gui.port))
        made.append(iface)
        return iface

    yield make
    for iface in made:
        iface.pollTimer.stop()
        iface.timeout_timer.stop()


def state_of(iface):
    return iface.state["camera_state"]


def test_daemon_reconnects_after_gui_restart(iface_factory):
    gui = FakeGui()
    iface = iface_factory(gui)
    assert iface.connected
    assert [c.get("command") for c in gui.commands].count("SET_CORRECTION") == 3
    wait_for(lambda: iface.state.get("tec_temp") == -60.0, 5, "status mirrored")
    assert iface.state["connected"] is True
    # a freshly started daemon is OFF until a startup command; the link
    # logic must not invent READY
    assert state_of(iface) == CameraState.OFF.value
    iface.update_camera_state(CameraState.READY)  # as a startup command would

    # GUI dies: link down, camera_state ERROR, values back to defaults
    gui.close()
    wait_for(lambda: iface.connected is False, 10, "GUI loss detected")
    pump(1.5)
    assert iface.state["connected"] is False
    assert state_of(iface) == CameraState.ERROR.value
    assert iface.camera_status == {}
    assert iface.tecGetTemp() == -888  # DEFAULT_STATUS_VALUE, not stale data

    # GUI comes back on the same port (what pirtcam-watchdog produces)
    gui2 = FakeGui(port=gui.port)
    try:
        wait_for(lambda: iface.connected is True, 10, "reconnect")
        wait_for(lambda: iface.state.get("tec_temp") == -60.0, 5, "status after reconnect")
        assert [c.get("command") for c in gui2.commands].count("SET_CORRECTION") == 3
        wait_for(lambda: state_of(iface) == CameraState.READY.value, 5, "READY restored")
    finally:
        gui2.close()


def test_camera_off_maps_to_error_and_recovers(iface_factory):
    gui = FakeGui()
    iface = iface_factory(gui)
    try:
        iface.update_camera_state(CameraState.READY)  # started camera
        pump(1.5)
        assert state_of(iface) == CameraState.READY.value

        gui.camera_connected = False  # camera powered off, GUI still up
        wait_for(lambda: state_of(iface) == CameraState.ERROR.value, 5, "ERROR on camera off")
        assert iface.connected is True  # GUI link itself is fine
        assert iface.state["connected"] is True

        gui.camera_connected = True
        wait_for(lambda: state_of(iface) == CameraState.READY.value, 5, "READY on camera back")
    finally:
        gui.close()


def test_command_error_is_not_cleared_by_link_logic(iface_factory):
    """ERROR set by a failed command must persist until a command succeeds."""
    gui = FakeGui()
    iface = iface_factory(gui)
    try:
        pump(1.5)
        iface.update_camera_state(CameraState.ERROR)  # as _on_command_error would
        pump(2.5)  # several healthy polls
        assert state_of(iface) == CameraState.ERROR.value
    finally:
        gui.close()


def test_exposure_not_declared_complete_while_gui_down(iface_factory):
    gui = FakeGui()
    iface = iface_factory(gui)
    try:
        gui.is_capturing = True
        pump(1.5)
        assert iface.camera_status["data"]["is_capturing"] is True
        iface.imdir, iface.imname = "/tmp", "x"
        assert iface._check_exposure_complete() is False  # still capturing

        gui.close()
        wait_for(lambda: iface.connected is False, 10, "GUI loss detected")
        # no status => must NOT claim the exposure finished
        assert iface._check_exposure_complete() is False
    finally:
        gui.close()
