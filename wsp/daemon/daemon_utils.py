#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Thu Mar  4 14:46:42 2021

daemon_utils.py

This is part of wsp

# Purpose #

This program is a module of common functions used for many of the hardware
daemons. In particular these are common functions which allow daemons to be
easily used within the PyQt framework which allows the daemons to be
multithreaded programs.


@author: nlourie
"""

import logging
import os
import signal
import subprocess

# import numpy as np
import sys
import threading
import time

import psutil
import Pyro5.client
import Pyro5.core
import Pyro5.errors
import Pyro5.server
import Pyro5.socketutil

# import time
# from PyQt5 import uic, QtGui, QtWidgets
from PyQt5 import QtCore

# add the wsp directory to the PATH
wsp_path = os.path.dirname(os.getcwd())
sys.path.insert(1, wsp_path)


class PyroDaemon(QtCore.QThread):
    """
    This creates a dedicated QThread which operates the Pyro5 requestLoop.
    In a PyQt program this must happen in it's own thread, otherwise it will
    block the main thread. This class instantiates a new thread dedicated
    to handling communications with the daemon. It registers some object (obj)
    with the name server with name (name).

    Name server registration is kept alive rather than done once:
      * the Pyro daemon starts serving immediately, whether or not the name
        server can be reached, so a daemon may come up before the name server
        (e.g. a remote daemon while the main computer is rebooting);
      * every ``register_interval`` seconds the request loop checks that the
        name server still maps ``name`` to this daemon's URI and re-registers
        if the entry is missing (name server restarted with an empty registry)
        or points elsewhere (stale entry from a previous instance).
    The check runs inside Pyro's own request loop via its loopCondition hook,
    so no extra thread is involved. Name server calls use ``ns_timeout`` so an
    unreachable name server host can only delay the accept loop briefly;
    connections already open are served by Pyro's worker threads regardless.

    ``registered`` and ``last_registered_time`` report the current state.
    """

    DEFAULT_REGISTER_INTERVAL = 15.0  # s between registration checks
    DEFAULT_NS_TIMEOUT = 3.0  # s for name server connect/call
    REMINDER_INTERVAL = 300.0  # s between "still not registered" log lines

    def __init__(
        self,
        obj,
        name,
        ns_host=None,
        daemon_host=None,
        verbose=False,
        register_interval=DEFAULT_REGISTER_INTERVAL,
        ns_timeout=DEFAULT_NS_TIMEOUT,
        logger=None,
    ):
        QtCore.QThread.__init__(self)

        # the object is the remote object which will be registered with the name server
        self.obj = obj
        if ns_host is None:
            self.ns_host = Pyro5.socketutil.get_ip_address(
                "localhost", workaround127=True, version=4
            )
        else:
            self.ns_host = ns_host
        if daemon_host is None:
            self.daemon_host = Pyro5.socketutil.get_ip_address(
                "localhost", workaround127=True, version=4
            )
        else:
            self.daemon_host = daemon_host
        # the name will be used to register it in the name server
        self.name = name
        self.verbose = verbose
        self.logger = logger

        self.register_interval = register_interval
        self.ns_timeout = ns_timeout

        # registration state
        self.uri = None
        self.registered = False
        self.last_registered_time = None
        self._last_check_time = None
        self._last_reminder_time = 0.0
        self._loss_logged = False

    def log(self, msg, level=logging.INFO):
        msg = f"PyroDaemon[{self.name}]: {msg}"
        if self.logger is None:
            print(msg)
        else:
            self.logger.log(level=level, msg=msg)

    def run(self):
        # Serve first; name server registration is handled by the request
        # loop so a missing name server never prevents the daemon from running.
        daemon = Pyro5.server.Daemon(host=self.daemon_host)
        self.uri = daemon.register(self.obj)
        self.log(
            f"serving at {self.uri}; registering as '{self.name}' "
            f"with name server at {self.ns_host} every {self.register_interval:.0f} s"
        )
        daemon.requestLoop(loopCondition=self._keep_registered)

    # --- name server registration --------------------------------------
    def _locate_ns(self):
        """Name server proxy with a bounded timeout (Pyro5.core.locate_ns has none)."""
        ns_name = getattr(Pyro5.core, "NAMESERVER_NAME", "Pyro.NameServer")
        ns = Pyro5.client.Proxy(f"PYRO:{ns_name}@{self.ns_host}:{Pyro5.config.NS_PORT}")
        ns._pyroTimeout = self.ns_timeout
        ns._pyroBind()
        return ns

    def _keep_registered(self):
        """requestLoop loopCondition: periodically make sure we are registered.

        Always returns True (keep looping); never raises.
        """
        now = time.monotonic()
        if (
            self._last_check_time is not None
            and now - self._last_check_time < self.register_interval
        ):
            return True
        self._last_check_time = now

        try:
            self._check_registration()
        except Exception as e:
            self._registration_lost(f"{type(e).__name__}: {e}")
        return True

    def _check_registration(self):
        ns = self._locate_ns()
        try:
            try:
                current = ns.lookup(self.name)
            except Pyro5.errors.NamingError:
                current = None

            if current is not None and str(current) == str(self.uri):
                self._registration_ok()
                return

            ns.register(self.name, self.uri, safe=False)
            if current is not None:
                self.log(
                    f"name server had '{self.name}' -> {current}; replaced with {self.uri}",
                    level=logging.WARNING,
                )
            self._registration_ok()
        finally:
            try:
                ns._pyroRelease()
            except Exception:
                pass

    def _registration_ok(self):
        was_registered = self.registered
        self.registered = True
        self.last_registered_time = time.time()
        if not was_registered:
            self.log(
                f"registered '{self.name}' -> {self.uri} with name server at {self.ns_host}"
            )
        self._loss_logged = False

    def _registration_lost(self, reason):
        now = time.monotonic()
        if self.registered or not self._loss_logged:
            self.log(
                f"not registered with name server at {self.ns_host} ({reason}); "
                f"still serving at {self.uri}, retrying every {self.register_interval:.0f} s",
                level=logging.WARNING,
            )
            self._loss_logged = True
            self._last_reminder_time = now
        elif now - self._last_reminder_time >= self.REMINDER_INTERVAL:
            self.log(
                f"still not registered with name server at {self.ns_host} ({reason})",
                level=logging.WARNING,
            )
            self._last_reminder_time = now
        self.registered = False


class PyroGUI(QtCore.QObject):

    def __init__(self, Object, name, ns_host=None, daemon_host=None, parent=None):
        super(PyroGUI, self).__init__(parent)
        print(f"PyroGUI {name}: main thread = {threading.get_ident()}")

        self.Object = Object

        self.pyro_thread = PyroDaemon(
            obj=self.Object, name=name, ns_host=ns_host, daemon_host=daemon_host
        )
        self.pyro_thread.start()


class daemon_list:
    def __init__(self):
        self.daemons = dict()

    def add_daemon(self, daemon):
        self.daemons.update({daemon.name: daemon})
        # self.pids.update({daemon.name : daemon.pid})

    def launch_all(self):
        for key in self.daemons.keys():
            try:
                self.daemons[key].launch()
                print(
                    f"launching {key} daemon in system PID {self.daemons[key].process.pid}"
                )
            except Exception as e:
                print(f"could not launch {key} daemon due to error: {e}")

    def kill_all(self):
        for key in self.daemons.keys():
            pid = self.daemons[key].process.pid
            try:
                print(f"> killing {key} process with PID {pid}...")
                # os.kill(self.pids[key], signal.SIGKILL)
                os.kill(pid, signal.SIGKILL)
                time.sleep(0.5)
            except Exception as e:
                print(f"could not kill {key} daemon, {e}")


class PyDaemon(object):
    """
    this is a general class for creating new instances of daemon python programs
    there will be an instance for each daemon that wsp launches

    each daemon has the following attributes:
        name: this is the way that it will be tracked
        pid: process id of the launched program
        filepath: this is the full file path of the program to launch
        args: additional command line arguments that will be used as argv to launch the program
    """

    def __init__(self, name, filepath, args=None, python=True):

        self.name = name
        self.filepath = filepath
        self.args = args
        self.pid = None
        self.process = None
        if python == True:
            self._processargs_ = ["python", self.filepath]
        else:
            self._processargs_ = [self.filepath]
        if not args is None:
            for arg in args:
                self._processargs_.append(arg)

    def launch(self):
        self.process = subprocess.Popen(self._processargs_, shell=False)
        self.pid = self.process.pid

        return self.process

    """def add_to_list(self,daemonlist):
        # adds the daemon to the specified list
        daemonlist.add_daemon(self)"""


def getPIDS(progname):
    """
    get any pids of programs that are running with the specified program name
    """
    pidlist = list()
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if progname in p.name():
                pidlist.append(p.pid)
        except:
            pass
    return pidlist


def cleanup(daemons_to_kill=list(), logger=None):
    py_processes = list()

    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        # p = psutil.Process(pid)
        try:
            if "python" in p.name():
                py_processes.append(p)
        except:
            pass

    for p in py_processes:
        try:
            if any(
                daemon_to_kill in p.cmdline()[1] for daemon_to_kill in daemons_to_kill
            ):
                msg = f"killing {p.cmdline()[1]} process with PID {p.pid}"
                if logger is None:
                    print(msg)
                else:
                    logger.info(msg)
                os.kill(p.pid, signal.SIGKILL)
        except:
            pass


def killPIDS(pidlist, logger=None):

    if type(pidlist) is int:
        pidlist = [pidlist]

    for pid in pidlist:
        try:
            msg = f">> killing process with PID {pid}"
            os.kill(pid, signal.SIGTERM)
        except:
            msg = f"could not kill process with PID {pid}"

        if logger is None:
            print(msg)
        else:
            logger.info(msg)


# %%


def checkParent(main_program_name, printall=False, verbose=False):
    main_pid = None
    child_pids = []

    py_processes = []
    main_process = None
    child_processes = []
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        # p = psutil.Process(pid)
        try:
            if "python" in p.name():
                py_processes.append(p)
        except:
            pass

    # main_program_name = 'wsp.py'
    for p in py_processes:
        # print(p.cmdline())
        try:
            if main_program_name in p.cmdline()[1]:
                main_process = p
                main_pid = p.pid
        except:
            pass

    if main_process is None:
        if verbose:
            print(f"No {main_program_name} process running.")

    else:
        for p in py_processes:
            if p.parent().pid == main_process.pid:
                child_processes.append(p)
        if verbose:
            print()
            print(f"Main Process:")
            for p in [main_process]:
                print(f"\t pid     = \t {p.pid}")
                print(f"\t name    = \t {p.name()}")
                print(f'\t program = \t {p.cmdline()[1].split("/")[-1]}')
                print()
            print(f"Child Processes:")
            for p in child_processes:
                try:
                    print(f"\t pid     = \t {p.pid}")
                    child_pids.append(p.pid)
                    print(f"\t name    = \t {p.name()}")
                    print(f'\t program = \t {p.cmdline()[1].split("/")[-1]}')
                    print(f'\t parent  = \t {p.parent().cmdline()[1].split("/")[-1]}')
                    print()
                except Exception as e:
                    print(f"Could not parse process with PID = {p.pid}, {e}")

    # print all the process info
    # printall = False
    if verbose:
        print()
    if printall:
        print("All info for currently running Python Processes")
        for p in py_processes:
            try:
                print(f"PID {p.pid}: \t{p.cmdline()}")
                print(
                    f'\t\t\tParent Process = {p.parent().cmdline()[1].split("/")[-1]}'
                )
                print()
            except:
                pass
    return main_pid, child_pids
