"""The command helper in tests (agentbox/command_helper.py): web/agentbox-command started without
root, with its test seams, and a client for it.

Helper(dir, root, cli) starts it with AGENTBOX_ROOT=root, binding its own socket <dir>/command/socket
(the directory 0755, as the package's tmpfiles entry makes it), allowing this test's UID as its
peer, naming agentbox-web with uid and gid 990 in SUDO_* (a service user: hoststeps.check_caller
refuses it, as on a Host) and running the program cli instead of /usr/bin/agentbox, which gets
only the environment the helper builds, AGENTBOX_ROOT and PATH included. Its log, what it prints
for the journal, goes to <dir>/command.log. stop() ends it and then every child it started that
has not ended, by its process group, before the test's directory goes.

The backend reaches it through backend_env(): its socket and this test's UID as the owner of the
socket's directory, node and server, instead of root.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HELPER = os.path.join(REPO, "web", "agentbox-command")
FAKE_AGENTBOX = os.path.join(REPO, "tests", "fake_agentbox.py")
CALLER = ("agentbox-web", 990, 990)
STARTED = re.compile(r": (\S+) started, pid (\d+)$", re.M)
ENDED = re.compile(r": (\S+) ended, pid (\d+), ", re.M)


class Helper:
    def __init__(self, dir, root, cli, path=None, peer_uid=None, **limits):
        """limits: AGENTBOX_COMMAND_<NAME>=value for each name=value (the limit seams)."""
        self.dir, self.root, self.cli = dir, root, cli
        self.socket_dir = os.path.join(dir, "command")
        self.socket = os.path.join(self.socket_dir, "socket")
        self.log_path = os.path.join(dir, "command.log")
        os.makedirs(self.socket_dir, exist_ok=True)
        os.chmod(self.socket_dir, 0o755)
        self.env = {"PATH": path or os.environ["PATH"], "AGENTBOX_ROOT": root,
                    "AGENTBOX_COMMAND_TEST_SOCKET": self.socket,
                    "AGENTBOX_COMMAND_TEST_PEER_UID": str(os.getuid() if peer_uid is None else peer_uid),
                    "AGENTBOX_COMMAND_TEST_CALLER": ":".join(map(str, CALLER)),
                    "AGENTBOX_COMMAND_TEST_CLI": cli,
                    **{f"AGENTBOX_COMMAND_{name.upper()}": str(value) for name, value in limits.items()}}
        self.process = None
        self.start()

    def start(self):
        """The helper (again, as after a restart: its socket bound anew), until it is ready."""
        if os.path.lexists(self.socket):
            os.unlink(self.socket)
        ready = self.log().count("ready;") + 1
        with open(self.log_path, "a") as log:
            self.process = subprocess.Popen([sys.executable, "-I", HELPER], env=self.env, stdin=subprocess.DEVNULL,
                                            stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 15
        while self.log().count("ready;") < ready:
            if self.process.poll() is not None or time.monotonic() > deadline:
                raise AssertionError("the command helper did not start: " + self.log())
            time.sleep(0.02)

    def log(self):
        try:
            with open(self.log_path) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def running(self):
        """{pid: command} of the children the log shows started and not ended."""
        log = self.log()
        ended = {int(pid) for _, pid in ENDED.findall(log)}
        return {int(pid): command for command, pid in STARTED.findall(log) if int(pid) not in ended}

    def kill(self):
        """The helper killed, as a restart stops it (KillMode=process): its children go on."""
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()

    def stop(self):
        self.kill()
        deadline = time.monotonic() + 10
        for pid in self.running():
            while True:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    break
                if time.monotonic() > deadline:
                    raise AssertionError(f"the children of process group {pid} do not end")
                time.sleep(0.02)

    def backend_env(self):
        """What the backend needs to reach this helper as it reaches root's."""
        return {"AGENTBOX_WEB_COMMAND_SOCKET": self.socket, "AGENTBOX_WEB_TEST_SOCKET_OWNER": str(os.getuid())}

    def connect(self):
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(30)
        conn.connect(self.socket)
        return conn

    def request(self, argv, stdin=None, raw=None):
        """The answer lines (parsed) to one request: argv and stdin, or raw bytes as the line."""
        with self.connect() as conn:
            try:
                conn.sendall(raw if raw is not None else line(argv, stdin))
            except (BrokenPipeError, ConnectionResetError):
                pass        # turned away before it read the request: its answer is still there
            return answer(conn)


def fake_agentbox(dir):
    """A program for the helper to run as agentbox: fake_agentbox.py, finding its files in dir (it
    gets only the helper's environment)."""
    path = os.path.join(dir, "fake-agentbox")
    with open(path, "w") as f:
        f.write(f"#!{sys.executable} -I\nimport os, sys\nos.environ['FAKE_AGENTBOX_DIR'] = {dir!r}\n"
                f"os.execv(sys.executable, [sys.executable, '-I', {FAKE_AGENTBOX!r}, *sys.argv[1:]])\n")
    os.chmod(path, 0o755)
    return path


def line(argv, stdin=None):
    return (json.dumps({"v": 1, "argv": argv, "stdin": stdin}) + "\n").encode()


def answer(conn):
    """Every answer line until the helper closes the connection."""
    data = b""
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            return [json.loads(raw) for raw in data.splitlines()]
        data += chunk


def text(lines, key):
    """The text of every line with key ("out", "err"), put together."""
    return "".join(m[key] for m in lines if key in m)
