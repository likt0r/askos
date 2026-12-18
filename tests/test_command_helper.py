"""The command helper (agentbox/command_helper.py, #307, ADR 0029): the root service through which
the Control Room runs agentbox, here started without root through its test seams
(command_helper_run.Helper), with fake_command.py as the agentbox it runs.

EnvironmentTest builds what production builds, without AGENTBOX_ROOT: the child's environment,
the seams off, and a helper that exits without systemd's socket. RequestTest sends what the
backend sends, and what a taken-over agentbox-web could send: each refusal comes with its code
before anything runs (the log says so, and the fake ran for nothing). ChildTest looks at what a
child gets; OutputTest at what comes back, and when; StreamTest at watch; RestartTest at a
command that outlives its helper.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from command_helper_run import CALLER, HELPER, REPO, Helper, answer, line, text  # noqa: E402

TESTS = os.path.join(REPO, "tests")


def until(condition, timeout=15, what="the condition"):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"{what} did not come about within {timeout} s")
        time.sleep(0.02)


def gone(pid):
    """Whether no process (or only its zombie) has this PID."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] == "Z"
    except FileNotFoundError:
        return True


class HelperTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)
        self.root = os.path.join(self.dir, "root")
        self.cli = os.path.join(self.dir, "agentbox")
        with open(self.cli, "w") as f:
            f.write(f"#!{sys.executable} -I\nimport sys\nsys.path.insert(0, {TESTS!r})\nimport fake_command\n"
                    f"sys.exit(fake_command.main({self.dir!r}))\n")
        os.chmod(self.cli, 0o755)

    def start(self, **limits):
        self.helper = Helper(self.dir, self.root, self.cli, **limits)
        self.addCleanup(self.helper.stop)
        return self.helper

    def request(self, *argv, stdin=None):
        return self.helper.request(list(argv), stdin)

    def in_background(self, *argv, stdin=None):
        """The answer of a request that runs on while the test goes on: a dict that gets "lines"."""
        result = {}
        thread = threading.Thread(target=lambda: result.update(lines=self.request(*argv, stdin=stdin)), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 30)
        result["thread"] = thread
        return result

    def file(self, name):
        try:
            with open(os.path.join(self.dir, name)) as f:
                return f.read()
        except FileNotFoundError:
            return None

    def done(self, pid):
        return self.file(f"done-{pid}")

    def started(self):
        return [int(pid) for pid in self.helper.running()]

    def release(self):
        open(os.path.join(self.dir, "release"), "w").close()


class EnvironmentTest(HelperTest):
    def production(self, code, **env):
        """What the helper module computes in a process without AGENTBOX_ROOT, the test seams set
        nonetheless, as printed JSON."""
        r = subprocess.run([sys.executable, "-I", "-c", f"import json, sys\nsys.path.insert(0, {REPO!r})\n"
                            f"from agentbox import command_helper as h\nprint(json.dumps({code}))"],
                           env={"PATH": "/evil/bin:/usr/bin", "HOME": "/home/alice", "LANG": "de_DE.UTF-8",
                                "LC_ALL": "de_DE.UTF-8", "LD_LIBRARY_PATH": "/evil", "SUDO_USER": "alice", **env},
                           capture_output=True, text=True, check=True)
        return json.loads(r.stdout)

    def test_the_environment_is_built_from_nothing(self):
        seams = {"AGENTBOX_COMMAND_TEST_CLI": "/evil/agentbox", "AGENTBOX_COMMAND_TEST_CALLER": "root:0:0",
                 "AGENTBOX_COMMAND_TEST_PEER_UID": "4711", "AGENTBOX_COMMAND_TEST_SOCKET": "/tmp/evil",
                 "AGENTBOX_COMMAND_CEILING_SECONDS": "1", "AGENTBOX_COMMAND_STDOUT_BYTES": "1"}
        self.assertEqual(self.production('h.child_environment(("agentbox-web", 990, 991))', **seams), {
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin", "HOME": "/root", "LOGNAME": "root",
            "USER": "root", "LANG": "C.UTF-8", "TMPDIR": "/var/lib/agentbox/command-tmp",
            "SUDO_USER": "agentbox-web", "SUDO_UID": "990", "SUDO_GID": "991"})
        # the seams are off
        self.assertEqual(self.production(
            '[h.test_caller(), h.seam("AGENTBOX_COMMAND_TEST_CLI"), h.seam("AGENTBOX_COMMAND_TEST_PEER_UID"), '
            'h.CEILING_SECONDS, h.STDOUT_BYTES, h.paths.COMMAND_OUTPUT]', **seams),
            [None, None, None, 130, 16 * 1024 * 1024, "/var/lib/agentbox/command-output"])

    def test_without_systemds_socket_it_exits_instead_of_binding_one(self):
        path = os.path.join(self.dir, "socket")
        for env in ({}, {"LISTEN_FDS": "1", "LISTEN_PID": "1"}, {"LISTEN_FDS": "2", "LISTEN_PID": "1"}):
            with self.subTest(env=env):
                r = subprocess.run([sys.executable, "-I", HELPER], capture_output=True, text=True, timeout=30,
                                   env={"PATH": os.environ["PATH"], "AGENTBOX_COMMAND_TEST_SOCKET": path,
                                        "AGENTBOX_COMMAND_TEST_CALLER": "agentbox-web:990:990", **env})
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("agentbox-command: ", r.stderr)
                self.assertFalse(os.path.lexists(path))

    def test_it_serves_on_the_socket_systemd_passes(self):
        """fd 3 with LISTEN_FDS=1 and LISTEN_PID its own: what agentbox-command.socket hands it."""
        path = os.path.join(self.dir, "systemd.socket")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(path)
        listener.listen(8)
        log = open(os.path.join(self.dir, "command.log"), "w")
        self.addCleanup(log.close)
        process = subprocess.Popen(
            ["sh", "-c", f'LISTEN_FDS=1 LISTEN_PID=$$ exec "$0" -I "$1" 3<&{listener.fileno()}', sys.executable,
             HELPER], pass_fds=[listener.fileno()], stdout=log, stderr=subprocess.STDOUT,
            env={"PATH": os.environ["PATH"], "AGENTBOX_ROOT": self.root,
                 "AGENTBOX_COMMAND_TEST_PEER_UID": str(os.getuid()),
                 "AGENTBOX_COMMAND_TEST_CALLER": "agentbox-web:990:990", "AGENTBOX_COMMAND_TEST_CLI": self.cli})
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(30)
        conn.connect(path)
        with conn:
            conn.sendall(line(["settings", "exit", "7"]))
            self.assertEqual(answer(conn), [{"exit": 7}])


class RequestTest(HelperTest):
    def assertRefused(self, lines, code):
        self.assertEqual(lines, [{"error": code}])

    def assertNothingRan(self):
        self.assertNotIn(" started, pid ", self.helper.log())
        self.assertEqual([n for n in os.listdir(self.dir) if n.startswith("done-")], [])

    def raw(self, data, close_input=False):
        with self.helper.connect() as conn:
            conn.sendall(data)
            if close_input:
                conn.shutdown(socket.SHUT_WR)
            return answer(conn)

    def test_another_uid_is_refused_and_logged(self):
        self.start(peer_uid=os.getuid() + 1)
        self.assertRefused(self.request("settings", "dump"), "peer_refused")
        self.assertIn(f"uid {os.getuid()} pid {os.getpid()}: refused, peer_refused", self.helper.log())
        self.assertNothingRan()

    def test_a_request_over_its_size_is_refused(self):
        self.start(request_bytes=200)
        self.assertRefused(self.request("settings", "dump", "x" * 200), "request_too_large")
        # also before its line ends, without waiting for the rest
        self.assertRefused(self.raw(b"{" * 300), "request_too_large")
        # at the limit it runs
        argv = ["settings", "exit", "0"]
        pad = 200 - len(line(argv, "")) + 1
        self.assertEqual(len(line(argv, "x" * pad)), 201)
        self.assertEqual(self.request(*argv, stdin="x" * pad), [{"exit": 0}])

    def test_a_request_past_its_deadline_is_refused(self):
        self.start(request_seconds=1)
        started = time.monotonic()
        self.assertRefused(self.raw(b'{"v": 1, "argv": ["sett'), "request_timeout")
        self.assertLess(time.monotonic() - started, 10)
        self.assertNothingRan()

    def test_a_malformed_request_is_refused(self):
        self.start()
        good = {"v": 1, "argv": ["settings", "dump"], "stdin": None}
        for request in (b"nonsense\n", b"[]\n", b"null\n", b"\xff\xfe\n", b'"settings"\n',
                        json.dumps({**good, "v": 2}).encode() + b"\n",
                        json.dumps({**good, "v": True}).encode() + b"\n",
                        json.dumps({**good, "v": "1"}).encode() + b"\n",
                        json.dumps({"v": 1, "argv": ["settings"]}).encode() + b"\n",
                        json.dumps({**good, "env": {"LD_PRELOAD": "/x"}}).encode() + b"\n",
                        json.dumps({**good, "argv": "settings dump"}).encode() + b"\n",
                        json.dumps({**good, "argv": []}).encode() + b"\n",
                        json.dumps({**good, "argv": ["settings", 1]}).encode() + b"\n",
                        json.dumps({**good, "argv": ["settings", None]}).encode() + b"\n",
                        json.dumps({**good, "argv": ["settings", "a\0b"]}).encode() + b"\n",
                        json.dumps({**good, "argv": ["settings"] + ["x"] * 512}).encode() + b"\n",
                        b'{"v": 1, "argv": ["settings", "\\ud800"], "stdin": null}\n',
                        b'{"v": 1, "argv": ["settings"], "stdin": "\\udfff"}\n',
                        json.dumps({**good, "stdin": ["x"]}).encode() + b"\n"):
            with self.subTest(request=request):
                self.assertRefused(self.raw(request), "bad_request")
        # its input ends before the line does
        self.assertRefused(self.raw(b'{"v": 1, "argv"', close_input=True), "bad_request")
        self.assertNothingRan()
        self.assertIn(": refused, bad_request", self.helper.log())

    def test_a_command_outside_the_list_or_force_is_refused(self):
        self.start()
        for argv in (["setup"], ["import", "work", "/etc"], ["start setup"], ["--actor=x", "start"], ["Start"],
                     ["status"], ["version"], ["settings\n"], ["allow", "work", "evil.example", "--force"],
                     ["allow", "--force=yes", "work"], ["settings", "dump", "--force"]):
            with self.subTest(argv=argv):
                self.assertRefused(self.request(*argv), "control_room_refused")
        self.assertNothingRan()
        log = self.helper.log()
        # a refused command only truncated and escaped; one of the list by its name, never more of argv
        self.assertIn("'start setup' refused, control_room_refused", log)
        self.assertIn("'settings\\n' refused, control_room_refused", log)
        self.assertIn(": allow refused, control_room_refused", log)
        self.assertNotIn("evil.example", log)
        self.assertRefused(self.request("x" * 1000), "control_room_refused")
        self.assertIn("'" + "x" * 40 + "' refused", self.helper.log())

    def test_connections_waiting_for_their_request_have_a_cap(self):
        self.start(waiting=1)
        waiting = self.helper.connect()
        self.addCleanup(waiting.close)
        until(lambda: True)
        time.sleep(0.2)                 # accepted, and its thread waits for the request
        self.assertRefused(self.request("settings", "exit", "0"), "helper_busy")
        waiting.close()
        until(lambda: self.request("settings", "exit", "0") == [{"exit": 0}], what="a free place")

    def test_running_children_have_a_cap(self):
        self.start(children=1)
        held = self.in_background("settings", "hold")
        until(lambda: self.file("held"), what="the first command")
        self.assertRefused(self.request("allow", "exit", "0"), "helper_busy")
        self.assertRefused(self.request("settings", "exit", "0"), "helper_busy")
        self.release()
        held["thread"].join(30)
        self.assertEqual(held["lines"][-1], {"exit": 0})
        self.assertEqual(self.request("settings", "exit", "0"), [{"exit": 0}])
        self.assertIn("refused, helper_busy", self.helper.log())

    def test_mutating_commands_have_a_lower_cap(self):
        self.start(changes=1)
        held = self.in_background("allow", "hold")
        until(lambda: self.file("held"), what="the first command")
        self.assertRefused(self.request("create", "exit", "0"), "helper_busy")
        self.assertEqual(self.request("settings", "exit", "0"), [{"exit": 0}])
        self.release()
        held["thread"].join(30)
        self.assertEqual(self.request("create", "exit", "0"), [{"exit": 0}])

    def test_streams_have_a_cap_of_their_own(self):
        self.start(children=1)
        streams = []
        for _ in range(2):
            conn = self.helper.connect()
            self.addCleanup(conn.close)
            conn.sendall(line(["watch"]))
            conn.recv(1)
            streams.append(conn)
        self.assertRefused(self.request("watch"), "helper_busy")
        # apart from the cap of the other children
        self.assertEqual(self.request("settings", "exit", "0"), [{"exit": 0}])


class ChildTest(HelperTest):
    def dump(self, *argv, stdin=None):
        lines = self.request(*argv, "dump", stdin=stdin)
        self.assertEqual(lines[-1], {"exit": 0}, lines)
        return json.loads(text(lines, "out"))

    def test_what_a_child_gets(self):
        self.start()
        for command in ("allow", "settings"):              # changing the Host, and a read
            for stdin, read_from in (("a secret\nand more", "/memfd:agentbox-command-stdin"), (None, "/dev/null")):
                with self.subTest(command=command, stdin=stdin):
                    got = self.dump(command, stdin=stdin)
                    self.assertEqual(got["argv"], [command, "dump"])
                    self.assertEqual(got["cwd"], "/")
                    self.assertEqual(got["umask"], 0o022)
                    # 0, 1, 2 and the one listing them
                    self.assertEqual(got["fds"], [0, 1, 2, 3])
                    self.assertTrue(got["stdin"].startswith(read_from), got["stdin"])
                    self.assertEqual(got["data"], stdin or "")
                    self.assertTrue(got["session"] and got["group"])
                    # exactly what the helper builds, with what its seams add (AGENTBOX_ROOT, PATH):
                    # nothing of the helper's own environment, its seams included
                    self.assertEqual(got["env"], {
                        "PATH": os.environ["PATH"], "HOME": "/root", "LOGNAME": "root", "USER": "root",
                        "LANG": "C.UTF-8", "TMPDIR": os.path.join(self.root, "var/lib/agentbox/command-tmp"),
                        "SUDO_USER": CALLER[0], "SUDO_UID": str(CALLER[1]), "SUDO_GID": str(CALLER[2]),
                        "AGENTBOX_ROOT": self.root})

    def test_temporary_files_go_to_the_state_disk(self):
        """Not into the unit's PrivateTmp, which goes when the helper stops, under a running create."""
        self.start()
        tmp = os.path.join(self.root, "var/lib/agentbox/command-tmp")
        self.assertEqual(os.stat(tmp).st_mode & 0o777, 0o700)
        lines = self.request("create", "tmp")
        self.assertEqual(lines[-1], {"exit": 0})
        self.assertEqual(os.path.dirname(text(lines, "out").strip()), tmp)


class OutputTest(HelperTest):
    def test_stdout_past_its_cap_is_refused_after_the_command_finished(self):
        self.start(stdout_bytes=1000)
        for command in ("settings", "allow"):
            with self.subTest(command=command):
                lines = self.request(command, "out", "5000")
                self.assertEqual(lines[-1], {"error": "output_too_large", "exit": 0})
                self.assertEqual(text(lines, "out"), "x" * 1000)
                self.assertEqual(self.request(command, "out", "1000")[-1], {"exit": 0})
        self.assertIn("settings ended, pid", self.helper.log())
        self.assertIn(", error output_too_large", self.helper.log())

    def test_the_tail_of_stderr_survives(self):
        """The backend reads agentbox's --json failure from the last line of stderr."""
        self.start()
        for command in ("settings", "allow"):
            with self.subTest(command=command):
                lines = self.request(command, "err", str(100 * 1024), "vm_not_found")
                self.assertEqual(lines[-1], {"exit": 1})
                err = text(lines, "err")
                self.assertTrue(err.startswith("agentbox: progress ..."), err[:100])
                self.assertTrue(err.endswith('{"error": "vm_not_found", "message": "it failed", "params": {}}\n'))
                self.assertIn("bytes of stderr left out]", err)
                self.assertLessEqual(len(err.encode()), 64 * 1024 + 100)
                # stderr comes at the end, in one line, before the last
                self.assertEqual([k for m in lines for k in m], ["err", "exit"])

    def test_head_and_tail_of_stderr_at_small_limits(self):
        self.start(stderr_head_bytes=100, stderr_tail_bytes=300)
        err = text(self.request("settings", "err", "5000", "vm_not_found"), "err")
        head, gap, tail = err.partition("\n[agentbox-command: ")
        self.assertEqual(len(head), 100)
        left_out, _, tail = tail.partition(" bytes of stderr left out]\n")
        self.assertEqual(len(tail), 300)
        self.assertEqual(int(left_out) + 400, 5000 + len('{"error": "vm_not_found", "message": "it failed", '
                                                         '"params": {}}\n'))
        self.assertTrue(tail.endswith('"params": {}}\n'))

    def test_output_is_decoded_whole_and_invalid_bytes_replaced(self):
        self.start()
        for command in ("settings", "allow"):
            with self.subTest(command=command):
                lines = self.request(command, "split")
                self.assertEqual(text(lines, "out"), "café \ufffd!\n")
                self.assertEqual(lines[-1], {"exit": 0})

    def test_a_child_killed_by_a_signal_reports_128_and_its_number(self):
        self.start()
        self.assertEqual(self.request("settings", "kill", "SIGTERM"), [{"exit": 128 + signal.SIGTERM}])
        self.assertEqual(self.request("allow", "kill", "SIGKILL"), [{"exit": 128 + signal.SIGKILL}])

    def test_a_mutating_commands_output_file_stays_near_its_cap(self):
        """The helper truncates it once it has read it: it does not grow with the output (here 24
        MiB at a cap of 64 KiB), only by what the child writes between two of its reads."""
        self.start(stdout_bytes=64 * 1024)
        lines = self.request("allow", "grow", str(24 * 1024 * 1024))
        self.assertEqual(lines[-1], {"error": "output_too_large", "exit": 0})
        self.assertLess(int(self.file("largest")), 8 * 1024 * 1024)
        # nothing is left on the state disk
        self.assertEqual(os.listdir(os.path.join(self.root, "var/lib/agentbox/command-output")), [])

    def test_a_writer_faster_than_the_reads_does_not_grow_it(self):
        """32 MiB in pieces of 1 MiB, 5 ms apart: faster than reading 1 MiB per poll would keep
        up with, so the helper reads what is there at each poll and leaves out what came meanwhile."""
        self.start(stdout_bytes=64 * 1024)
        lines = self.request("allow", "grow", str(32 * 1024 * 1024), str(1024 * 1024), "5")
        self.assertEqual(lines[-1], {"error": "output_too_large", "exit": 0})
        self.assertLess(int(self.file("largest")), 20 * 1024 * 1024)

    def test_a_read_past_the_ceiling_is_killed_and_a_change_is_not(self):
        self.start(ceiling_seconds=1)
        started = time.monotonic()
        self.assertEqual(self.request("settings", "sleep", "60"), [{"error": "command_timeout"}])
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(self.helper.running(), {})
        self.assertEqual(self.request("allow", "sleep", "2"), [{"exit": 0}])
        self.assertEqual([self.done(pid) for pid in map(int, self.done_pids())], ["slept\n"])
        self.assertIn("settings ended, pid", self.helper.log())
        self.assertIn(", error command_timeout", self.helper.log())

    def test_what_ignores_the_term_goes_with_the_kill_also_after_its_leader_ended(self):
        """The TERM past the ceiling ends the command, not a process of its group that ignores
        TERM: the KILL reaches that one too, though the command it belongs to has ended."""
        self.start(ceiling_seconds=1)
        self.assertEqual(self.request("settings", "stubborn"), [{"error": "command_timeout"}])
        pids = json.loads(self.file("group"))
        until(lambda: all(gone(pid) for pid in pids), what="the end of the command's process group")

    def done_pids(self):
        return [n.split("-", 1)[1] for n in os.listdir(self.dir) if n.startswith("done-")]

    def test_a_command_whose_client_went_away_finishes(self):
        self.start()
        for command in ("allow", "settings"):
            with self.subTest(command=command):
                with self.helper.connect() as conn:
                    conn.sendall(line([command, "sleep", "0.5"]))
                    until(lambda: f": {command} started" in self.helper.log(), what="the start")
                until(lambda: f": {command} ended" in self.helper.log(), what="the end")
                self.assertRegex(self.helper.log(), rf": {command} ended, pid \d+, exit 0\n")
        self.assertEqual(sorted(self.done(int(pid)) for pid in self.done_pids()), ["slept\n", "slept\n"])


class StreamTest(HelperTest):
    def watch(self, *args):
        conn = self.helper.connect()
        self.addCleanup(conn.close)
        conn.sendall(line(["watch", *args]))
        return conn

    def test_events_arrive_without_a_cap(self):
        self.start(stdout_bytes=1000)
        conn = self.watch("flood")
        reader, got = conn.makefile("rb"), ""
        while len(got) < 200 * 1024:
            msg = json.loads(reader.readline())
            got += msg["out"]
        self.assertTrue(got.startswith('{"event": "vms"'))
        conn.close()
        until(lambda: self.helper.running() == {}, what="the end of watch")

    def test_an_idle_client_going_away_kills_the_process_group(self):
        self.start()
        conn = self.watch("group")
        until(lambda: self.file("group"), what="watch and its child")
        pids = json.loads(self.file("group"))
        conn.close()
        until(lambda: all(gone(pid) for pid in pids), what="the end of watch's process group")
        until(lambda: self.helper.running() == {}, what="the end line")
        self.assertRegex(self.helper.log(), r": watch ended, pid \d+, exit 143\n")

    def test_a_client_that_stops_reading_has_its_stream_killed(self):
        self.start(write_seconds=1)
        conn = self.watch("flood")
        until(lambda: self.started(), what="watch")
        [pid] = self.started()
        until(lambda: gone(pid), timeout=20, what="the end of watch")
        conn.close()

    def test_watch_ends_on_its_own(self):
        self.start()
        self.assertEqual(self.request("watch", "exit", "3"), [{"exit": 3}])

    def test_the_last_of_its_stderr_arrives_decoded(self):
        self.start()
        lines = self.request("watch", "cut")
        self.assertEqual((text(lines, "err"), lines[-1]), ("caf\ufffd", {"exit": 0}))


class ReapRaceTest(unittest.TestCase):
    """In process, no root: a real process group whose leader has ended and whose descendant ignores
    TERM, and a terminate() that arrives while wait() is in the middle of reaping the leader."""

    def test_a_terminate_during_the_reap_is_never_recorded_and_then_not_acted_on(self):
        sys.path.insert(0, REPO)
        self.addCleanup(sys.path.remove, REPO)
        from agentbox import command_helper
        process = subprocess.Popen(["sh", "-c", "(trap '' TERM; exec sleep 60) >/dev/null 2>&1 & echo $!"],
                                   stdout=subprocess.PIPE, start_new_session=True)
        descendant = int(process.stdout.readline())
        process.stdout.close()
        self.addCleanup(lambda: gone(descendant) or os.kill(descendant, signal.SIGKILL))
        run = command_helper.Run(None, None, "test", ["settings"], None)
        run.process = process
        inside, release, reap = threading.Event(), threading.Event(), process.wait

        def gated_wait():
            inside.set()                        # wait() decided, the leader is not reaped yet
            release.wait(15)
            return reap()

        process.wait = gated_wait
        waiter = threading.Thread(target=run.wait)
        waiter.start()
        self.assertTrue(inside.wait(15))
        terminator = threading.Thread(target=run.terminate)
        terminator.start()
        time.sleep(0.3)                         # it has the request, or waits for the lock to
        release.set()
        waiter.join(15)
        terminator.join(15)
        self.assertTrue(run.exited.is_set())
        # a request the helper took must have reached the group before the leader went; one that came
        # after the reap has no safe group ID and is not recorded either
        self.assertTrue(gone(descendant) or not run.terminating,
                        "terminate() was recorded, and the group not killed before its leader was reaped")


class FailureTest(unittest.TestCase):
    """In process: the helper's own failure once a command started, here reading its pipes."""

    def test_it_answers_nothing_and_keeps_the_place_until_the_command_ends(self):
        sys.path.insert(0, REPO)
        self.addCleanup(sys.path.remove, REPO)
        from unittest import mock
        from agentbox import command_helper
        with tempfile.TemporaryDirectory() as tmp:
            cli = os.path.join(tmp, "cli")
            with open(cli, "w") as f:
                f.write("#!/bin/sh\nsleep 1\n")
            os.chmod(cli, 0o755)
            helper = command_helper.Helper(None, os.getuid(), CALLER, cli)
            helper.waiting = 1                  # as admit counts it
            client, server = socket.socketpair()
            with client, mock.patch.object(command_helper.Run, "pipes", side_effect=OSError(5, "I/O error")), \
                    mock.patch.object(command_helper, "log"):
                client.sendall(line(["settings"]))
                helper.connection(server, "test")
                # not action_failed: the command may still run (helper_no_answer in the backend)
                self.assertEqual(answer(client), [])
                self.assertEqual(helper.children, 1)
                until(lambda: helper.children == 0, what="its place given back")


class RestartTest(HelperTest):
    def test_a_mutating_command_outlives_its_helper(self):
        """A restart kills only the helper (KillMode=process): a command that changes the Host goes
        on, and its writes after the helper went succeed; the client gets no last line. The new
        helper says that such commands run on untracked."""
        self.start()
        with self.helper.connect() as conn:
            conn.sendall(line(["create", "hold"]))
            until(lambda: self.file("held"), what="the command")
            pid = int(self.file("held"))
            self.helper.kill()
            self.release()
            self.assertEqual(answer(conn), [])
        until(lambda: self.done(pid), what="the command's end")
        self.assertEqual(self.done(pid), "done\n")
        self.helper.start()
        self.assertEqual(self.helper.log().count("ready; commands an earlier helper started, if any, run on "
                                                 "untracked\n"), 2)
        self.assertEqual(self.request("settings", "exit", "0"), [{"exit": 0}])


if __name__ == "__main__":
    unittest.main()
