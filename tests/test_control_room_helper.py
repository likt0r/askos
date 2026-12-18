"""The Control Room's side of the command helper (web/agentbox-web, #307, ADR 0029): what the
backend checks before it trusts the helper's socket, and what it makes of the helper's answers.

The server and the real helper run as test_control_room.ControlRoomTest runs them, without root,
with the test's UID in place of root's as the owner of the socket's directory, node and server
(AGENTBOX_WEB_TEST_SOCKET_OWNER, a seam read only with AGENTBOX_ROOT). SocketTest breaks what the
backend checks (OwnerTest with a server that is not the test's); BusyTest and AnswerTest give it the
helper's limits and its stderr; NoAnswerTest stops the helper under a running command;
TemporaryFileTest looks where a command's temporary files go; SeamTest loads the backend as a
module.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_control_room  # noqa: E402
from test_control_room import ACTOR, RealCliTest, failure  # noqa: E402
from test_control_room_v1 import server_module  # noqa: E402
from test_control_room_vms import VmsTest  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(REPO, "web", "agentbox-web")

setUpModule = test_control_room.setUpModule
tearDownModule = test_control_room.tearDownModule


def until(condition, timeout=20, what="the condition"):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"{what} did not come about within {timeout} s")
        time.sleep(0.02)


class SocketTest(RealCliTest):
    """helper_unavailable, before anything is sent: nothing else may answer for root."""

    def setUp(self):
        super().setUp()
        self.login()

    def assertUnavailable(self, detail):
        answer = self.request("GET", "/api/v1/settings")
        self.assertError(answer, 503, "helper_unavailable")
        self.assertIn(detail, answer[1]["error"]["detail"])
        self.assertEqual(self.cli_calls(), [])

    def test_no_socket(self):
        self.helper.kill()
        os.unlink(self.helper.socket)
        self.assertUnavailable("No such file or directory")

    def test_a_socket_nobody_listens_on(self):
        self.helper.kill()
        self.assertUnavailable("Connection refused")

    def test_a_directory_others_may_write(self):
        for mode in (0o775, 0o757, 0o777):
            with self.subTest(mode=oct(mode)):
                os.chmod(self.helper.socket_dir, mode)
                self.assertUnavailable("is not a directory of root's that only root writes")
        os.chmod(self.helper.socket_dir, 0o755)
        self.assertEqual(self.request("GET", "/api/v1/settings")[0], 200)

    def test_a_node_that_is_no_socket(self):
        self.helper.kill()
        os.unlink(self.helper.socket)
        with open(self.helper.socket, "w") as f:
            f.write("not a socket")
        self.assertUnavailable("is not a socket of root's")
        os.unlink(self.helper.socket)
        os.symlink(os.path.join(self.dir, "elsewhere"), self.helper.socket)
        self.assertUnavailable("is not a socket of root's")


class OwnerTest(RealCliTest):
    """A directory and node that root does not own (here: not the UID the seam names)."""

    def server_env(self):
        return {**super().server_env(), "AGENTBOX_WEB_TEST_SOCKET_OWNER": str(os.getuid() + 1)}

    def test_a_directory_and_node_root_does_not_own(self):
        self.login()
        answer = self.request("GET", "/api/v1/settings")
        self.assertError(answer, 503, "helper_unavailable")
        self.assertIn("is not a directory of root's", answer[1]["error"]["detail"])
        self.assertEqual(self.cli_calls(), [])


class BusyTest(RealCliTest):
    """The helper turns every connection away before reading its request (no place among those
    waiting): its answer may come before the backend has sent the request, which then fails."""
    HELPER_LIMITS = {"waiting": 0}

    def test_a_connection_turned_away_is_helper_busy(self):
        self.login()
        for _ in range(20):
            self.assertError(self.request("GET", "/api/v1/settings"), 503, "helper_busy")


class AnswerTest(RealCliTest):
    HELPER_LIMITS = {"stdout_bytes": 4096}

    def setUp(self):
        super().setUp()
        self.login()

    def test_output_past_its_cap_is_output_too_large_with_the_exit(self):
        self.respond(stdout={"x": "y" * 10000})
        answer = self.request("GET", "/api/v1/settings")
        self.assertError(answer, 502, "output_too_large")
        self.assertEqual(answer[1]["error"]["params"], {"exit": 0})
        self.assertEqual(answer[1]["error"]["detail"],
                         "agentbox settings finished with exit 0; its output was too large to pass on")

    def test_the_failure_after_much_stderr_still_names_its_code(self):
        """agentbox's --json failure is the last line of its stderr, after 100 KiB of progress: the
        helper keeps the tail, for a read (pipes) and a change (its output files) alike."""
        progress = "\n".join(f"agentbox: step {i} " + "." * 80 for i in range(1200))
        self.assertGreater(len(progress), 100 * 1024)
        self.respond(stderr=progress + "\n" + failure("vm_not_found", "No such VM: nope"), exitcode=1)
        for method, path, body in (("GET", "/api/v1/settings", None),
                                   ("PATCH", "/api/v1/settings", {"builds_kept": 4})):
            with self.subTest(method=method):
                answer = self.request(method, path, body)
                self.assertError(answer, 404, "vm_not_found")
                self.assertEqual(answer[1]["error"]["detail"], "No such VM: nope")


class NoAnswerTest(VmsTest):
    """A connection that ends without the command's end is helper_no_answer, never success; the
    command, one that changes the Host, goes on and finishes behind a new helper."""

    def setUp(self):
        super().setUp()
        self.login()

    def in_background(self, method, path, body):
        result = {}
        thread = threading.Thread(target=lambda: result.update(answer=self.request(method, path, body)), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 60)
        return thread, result

    def test_a_create_outlives_a_restart_of_the_helper(self):
        open(os.path.join(self.dir, "hold-create"), "w").close()
        thread, result = self.in_background("POST", "/api/v1/vms", {"name": "lab", "image": "base"})
        until(lambda: os.path.exists(os.path.join(self.dir, "held")), what="create")
        self.helper.kill()
        thread.join(60)
        self.assertError(result["answer"], 502, "helper_no_answer")
        self.assertIn("may have happened or may still be running", result["answer"][1]["error"]["message"])
        self.helper.start()
        open(os.path.join(self.dir, "release"), "w").close()
        until(lambda: ("create", "ok", ACTOR) in self.actions(), what="the create's Activity")
        self.assertEqual(self.record("lab")["image"], "base")
        self.assertIn("ready; commands an earlier helper started, if any, run on untracked", self.helper.log())
        # the new helper serves
        self.assertEqual(self.request("GET", "/api/v1/settings")[0], 200)


class TemporaryFileTest(VmsTest):
    def test_a_commands_temporary_files_lie_on_the_state_disk(self):
        """Not in the helper's PrivateTmp, which goes when it restarts under a running create: the
        definition create hands virsh in a temporary file lies in TMPDIR, root's directory on the
        state disk."""
        self.login()
        args = os.path.join(self.dir, "virsh-args")
        real_cli_script = os.path.join(self.dir, "bin", "virsh")
        with open(real_cli_script) as f:
            fake = f.read().splitlines()[-1]
        with open(real_cli_script, "w") as f:
            f.write(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {args}\n{fake}\n")
        self.assertEqual(self.request("POST", "/api/v1/vms", {"name": "lab", "image": "base"})[0], 201)
        with open(args) as f:
            defined = [w[w.index("define") + 1] for w in map(str.split, f) if "define" in w]
        tmp = self.path("var/lib/agentbox/command-tmp")
        self.assertTrue(defined)
        self.assertEqual({os.path.dirname(path) for path in defined}, {tmp})
        self.assertEqual(os.listdir(tmp), [])


class SeamTest(unittest.TestCase):
    def test_the_seams_are_off_without_agentbox_root(self):
        code = (f"import importlib.machinery, importlib.util, json\n"
                f"loader = importlib.machinery.SourceFileLoader('agentbox_web', {SERVER!r})\n"
                f"m = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))\n"
                f"loader.exec_module(m)\nprint(json.dumps([m.COMMAND_SOCKET, m.SOCKET_OWNER]))")
        env = {"PATH": "/usr/bin", "AGENTBOX_WEB_COMMAND_SOCKET": "/tmp/evil/socket",
               "AGENTBOX_WEB_TEST_SOCKET_OWNER": str(os.getuid())}
        r = subprocess.run([sys.executable, "-I", "-c", code], env=env, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(r.stdout), ["/run/agentbox-command/socket", 0])
        r = subprocess.run([sys.executable, "-I", "-c", code], env={**env, "AGENTBOX_ROOT": "/tmp/root"},
                           capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(r.stdout), ["/tmp/evil/socket", os.getuid()])

    def test_a_server_that_is_not_root_is_refused(self):
        """Should the directory and node be root's, the server's UID still decides (SO_PEERCRED)."""
        web = server_module()
        with tempfile_socket() as (path, listener):
            web.COMMAND_SOCKET, web.SOCKET_OWNER = path, os.getuid() + 1
            real_lstat = os.lstat

            def owned_by_root(p):
                st = real_lstat(p)
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, web.SOCKET_OWNER, st.st_gid,
                                       st.st_size, int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))
            with mock.patch.object(web.os, "lstat", owned_by_root):
                with self.assertRaises(web.ApiError) as raised:
                    web.connect()
            self.assertEqual(raised.exception.code, "helper_unavailable")
            self.assertIn("is not root", raised.exception.detail)
            # and the server it would accept: the UID the seam names
            web.SOCKET_OWNER = os.getuid()
            web.connect().close()
        a, b = socket.socketpair()
        with a, b:
            self.assertEqual(web.server_uid(a), os.getuid())

    def test_an_answer_before_the_request_was_sent_is_still_read(self):
        """The helper turns a connection away at once (helper_busy) and hangs up as it does, while
        the backend still sends a request larger than the socket takes: the send fails, the answer
        counts. Without an answer, nothing ran: helper_unavailable, not helper_no_answer."""
        sys.path.insert(0, REPO)
        self.addCleanup(sys.path.remove, REPO)
        from agentbox import command_helper
        web = server_module()
        for answer, code in ((b'{"error": "helper_busy"}\n', "helper_busy"), (b"", "helper_unavailable")):
            with self.subTest(code=code), tempfile_socket() as (path, listener):
                web.COMMAND_SOCKET, web.SOCKET_OWNER = path, os.getuid()

                def turn_away():
                    conn, _ = listener.accept()
                    if answer:
                        conn.sendall(answer)
                    command_helper.hang_up(conn)
                thread = threading.Thread(target=turn_away)
                thread.start()
                try:
                    if answer:
                        self.assertEqual(web.call(["settings"], "x" * (4 * 1024 * 1024), 20),
                                         (None, "", "", code))
                    else:
                        with self.assertRaises(web.ApiError) as raised:
                            web.call(["settings"], "x" * (4 * 1024 * 1024), 20)
                        self.assertEqual(raised.exception.code, code)
                finally:
                    thread.join()


class tempfile_socket:
    """(path, listening socket) in a directory of the test's, mode 0755."""

    def __enter__(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        os.chmod(self.tmp.name, 0o755)
        path = os.path.join(self.tmp.name, "socket")
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(path)
        self.listener.listen(8)
        return path, self.listener

    def __exit__(self, *exc):
        self.listener.close()
        self.tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
