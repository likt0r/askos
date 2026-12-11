"""Programs in a VM through its guest agent (guest.execute, guest.numbers): starting a
wrapper, waiting for it with backoff, decoding its output, and what fails how.

virsh's answer to guest-exec and the guest agent's guest-exec-status answers are mocked,
and so is the clock; tests/fake_virsh.py covers the same through the CLI, and the limit of
a whole run here (LimitTest), with a real clock.

Run from the repo root: python3 -m unittest discover -s tests
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from agentbox import guest, virsh  # noqa: E402
from agentbox.errors import Fail  # noqa: E402
from fake_virsh import words  # noqa: E402

WRAPPER = "/usr/libexec/qemu-ga/fsfreeze-hook.d/agentbox-x"
MISSING = ("error: internal error: unable to execute QEMU agent command 'guest-exec': Failed to execute child "
           f"process “{WRAPPER}” (No such file or directory)\n")


def b64(text):
    return base64.b64encode(text.encode()).decode()


def ended(out="", err="", **status):
    return {"exited": True, "exitcode": 0, "out-data": b64(out), "err-data": b64(err), **status}


class ExecuteTest(unittest.TestCase):
    def setUp(self):
        self.started = subprocess.CompletedProcess([], 0, json.dumps({"return": {"pid": 4001}}), "")
        self.statuses = []
        self.asked = []
        self.now = 1000.0
        self.slept = []

        def agent(ctx, cmd, *limits):
            self.asked.append(cmd)
            return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]

        def sleep(seconds):
            self.slept.append(seconds)
            self.now += seconds

        for patch in (mock.patch.object(guest.virsh, "run", lambda *a, **kw: self.started),
                      mock.patch.object(guest, "agent", agent),
                      mock.patch.object(guest.time, "monotonic", lambda: self.now),
                      mock.patch.object(guest.time, "sleep", sleep)):
            patch.start()
            self.addCleanup(patch.stop)

    def run_it(self, wait=60, **kw):
        return guest.execute("work", WRAPPER, ["a", "b"], wait, **kw)

    def fails(self, **kw):
        with self.assertRaises(Fail) as caught:
            self.run_it(**kw)
        return caught.exception

    def test_output_once_the_wrapper_ended(self):
        self.statuses = [{"exited": False}, ended("out\xe9\n", "err", exitcode=3, **{"err-truncated": True})]
        self.assertEqual(self.run_it(), (3, "out\xe9\n", "err", True))
        self.assertEqual(self.asked, [{"execute": "guest-exec-status", "arguments": {"pid": 4001}}] * 2)

    def test_it_asks_ever_less_often_up_to_every_two_seconds(self):
        self.statuses = [{"exited": False}] * 7 + [ended()]
        self.run_it()
        self.assertEqual(self.slept, [0.2, 0.4, 0.8, 1.6, 2, 2, 2])

    def test_a_wrapper_that_does_not_end_in_time_or_is_stopped_gives_124(self):
        self.statuses = [{"exited": False}]
        self.assertEqual(self.run_it(wait=10)[0], 124)
        # the last pause ends before the limit, not after it, and one question follows it
        self.assertAlmostEqual(self.now, 1010 - guest.LAST_ASK)
        self.assertEqual(len(self.asked), 9)
        self.statuses = [ended("x", signal=9, exitcode=None)]
        self.assertEqual(self.run_it()[0], 124)

    def test_a_wrapper_that_ends_in_the_last_pause_is_seen(self):
        # asked at 0, 0.2, 0.6, 1.4, 3, 5, 7 and 9 s; it ends at 9.5 s, within the 10 s
        end = self.now + 10 - guest.LAST_ASK
        asked_at = []

        def agent(ctx, cmd, seconds, timeout):
            asked_at.append(self.now)
            self.assertLessEqual(timeout, 1010 - self.now)    # the last question gets the time left
            return ended("done") if self.now >= end else {"exited": False}

        with mock.patch.object(guest, "agent", agent):
            self.assertEqual(self.run_it(wait=10), (0, "done", "", False))
        self.assertEqual(len(asked_at), 9)
        self.assertAlmostEqual(asked_at[-1], end)

    def test_a_missing_wrapper(self):
        self.started = subprocess.CompletedProcess([], 1, "", MISSING)
        called = []

        def missing():
            called.append(True)
            raise Fail("no wrapper", error="inbox_missing")

        self.assertEqual(self.fails(missing=missing).error, "inbox_missing")
        self.assertEqual(called, [True])
        # without a callback it is a guest agent that does not answer
        f = self.fails()
        self.assertEqual((f.error, f.exit, f.params), ("guest_agent_unavailable", 4, {"vm": "work"}))
        self.assertTrue(f.message.startswith("work: the guest agent does not answer (error: internal error"))

    def test_a_guest_agent_that_does_not_answer(self):
        self.started = subprocess.CompletedProcess([], 1, "", "error: Guest agent is not responding\n")
        f = self.fails(missing=lambda: self.fail("not a missing wrapper"))
        self.assertEqual((f.message, f.error, f.exit),
                         ("work: the guest agent does not answer (error: Guest agent is not responding)",
                          "guest_agent_unavailable", 4))

    def test_a_pid_that_is_no_whole_number(self):
        for answer in ('{"return": {"pid": true}}', '{"return": {"pid": "4"}}', '{"return": {}}', "[]", "no"):
            with self.subTest(answer=answer):
                self.started = subprocess.CompletedProcess([], 0, answer, "")
                f = self.fails()
                self.assertEqual((f.message, f.error), ("work: unexpected answer from the guest agent",
                                                        "guest_agent_unavailable"))

    def test_lenient_decoding_replaces_bad_utf8_but_needs_base64(self):
        self.statuses = [{"exited": True, "exitcode": 0, "out-data": base64.b64encode(b"a\xff").decode()}]
        self.assertEqual(self.run_it(), (0, "a�", "", False))
        self.statuses = [{"exited": True, "exitcode": 0, "out-data": "abc"}]
        self.assertEqual(self.fails().message, "work: unexpected answer from the guest agent")

    def test_an_answer_is_decoded_strictly_with_a_size_cap(self):
        self.statuses = [ended('{"n": 1}', "ignored", exitcode=2)]
        self.assertEqual(self.run_it(answer=16), (2, '{"n": 1}', None, False))
        for status in (ended("x" * 17), ended("x", **{"out-truncated": True}),
                       {"exited": True, "exitcode": 0, "out-data": base64.b64encode(b"\xff").decode()},
                       {"exited": True, "exitcode": 0, "out-data": b64("ok") + "!"},
                       {"exited": True, "exitcode": 0, "out-data": 5}):
            with self.subTest(status=status):
                self.statuses = [status]
                self.assertIsNone(self.run_it(answer=16)[1])


class LimitTest(unittest.TestCase):
    """`wait` is the limit of the whole run, guest-exec and every guest-exec-status included: a
    guest agent that answers slowly (root in the VM can make it) is cut at the limit, also in
    the middle of a call, and the run ends with 124. virsh is tests/fake_virsh.py, the clock real."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        virsh_path = os.path.join(self.dir, "bin", "virsh")
        os.makedirs(os.path.dirname(virsh_path))
        with open(virsh_path, "w") as f:
            f.write(f'#!/bin/sh\nexec python3 "{os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_virsh.py")}" "$@"\n')
        os.chmod(virsh_path, 0o755)
        patch = mock.patch.dict(os.environ, {"PATH": os.path.dirname(virsh_path) + ":" + os.environ["PATH"],
                                             "FAKE_VIRSH_DIR": self.dir})
        patch.start()
        self.addCleanup(patch.stop)

    def scenario(self, **s):
        with open(os.path.join(self.dir, "scenario.json"), "w") as f:
            json.dump(s, f)

    def timed(self, wait):
        start = time.monotonic()
        try:
            result = guest.execute("work", WRAPPER, ["a"], wait)
        except Fail as f:
            result = f.error
        return result, time.monotonic() - start

    def test_a_guest_exec_that_does_not_answer_in_time(self):
        self.scenario(agent_hangs=10)
        result, took = self.timed(2)
        self.assertEqual(result, (124, "", "", False))
        self.assertLess(took, 3)

    def test_a_question_that_does_not_answer_in_time(self):
        self.scenario(status_hangs=10)
        result, took = self.timed(2)
        self.assertEqual(result, (124, "", "", False))
        self.assertLess(took, 3)

    def test_slow_answers_each_well_within_virshs_limits_end_at_the_limit_too(self):
        # 0.9 s for each answer: the start and two questions take longer than the 2 s together
        self.scenario(agent_hangs=0.9, still_running=True)
        result, took = self.timed(2)
        self.assertEqual(result, (124, "", "", False))
        self.assertLess(took, 2.5)

    def test_a_look_at_the_paired_devices_waits_at_most_30_s(self):
        from agentbox import pairings
        waits = []

        def execute(ctx, wrapper, argv, wait, **kw):
            waits.append((wrapper, argv, wait))
            return 0, '{"devices": []}', "", False

        with mock.patch.object(guest.states, "running", lambda ctx: True), \
                mock.patch.object(guest, "execute", execute), \
                mock.patch.object(pairings, "observer_ids", lambda ctx: None):
            self.assertEqual(pairings.devices("work"), ([], None))
        self.assertEqual(waits, [(pairings.DEVICES, ["list"], 30)])

    def test_a_guest_agent_that_fails_within_the_limit_is_no_timeout(self):
        self.scenario(agent_down=True)
        self.assertEqual(self.timed(2)[0], "guest_agent_unavailable")


class UnseenTest(unittest.TestCase):
    """A guest-agent command that carries data for the VM reaches virsh on its stdin, which virsh
    reads as its interactive shell does (virsh.run_unseen); every other one stays an argument.
    subprocess is mocked with what virsh 12 gives on a dumb terminal."""

    def setUp(self):
        self.ran = []
        self.answer = ("virsh # \n<AAAA\"]}}' --timeout 10\n" + json.dumps({"return": {"pid": 7}}) + "\nvirsh # \n", "")

        def run(argv, **kw):
            self.ran.append((argv, kw))
            self.cache = kw["env"].get("XDG_CACHE_HOME")
            self.assertTrue(self.cache is None or os.path.isdir(self.cache))
            return subprocess.CompletedProcess(argv, 0, *self.answer)

        for patch in (mock.patch.object(virsh.subprocess, "run", run),
                      mock.patch.object(guest, "agent", lambda ctx, cmd, *limits: {"exited": True, "exitcode": 0})):
            patch.start()
            self.addCleanup(patch.stop)

    def test_input_data_goes_to_stdin_as_virsh_parses_it(self):
        secret = b"host_key it's a \"secret\" \\ ;#\n"
        args = ["it's", 'a "b"', "c\\d", "e;f", "#g", " "]
        self.assertEqual(guest.execute("work", WRAPPER, args, 10, stdin=secret)[0], 0)
        [(argv, kw)] = self.ran
        self.assertEqual(argv, ["virsh", "-q", "-c", "qemu:///system"])
        self.assertEqual(kw["input"].count("\n"), 1)
        said = words(kw["input"].rstrip("\n"))
        self.assertEqual(said[:2] + said[3:], ["qemu-agent-command", "agentbox-work", "--timeout", "10"])
        sent = json.loads(said[2])
        self.assertEqual(sent["arguments"]["arg"], args)
        self.assertEqual(base64.b64decode(sent["arguments"]["input-data"]), secret)
        # no readline settings of the user, no history that could keep the line
        self.assertEqual({k: kw["env"][k] for k in ("TERM", "INPUTRC", "VIRSH_HISTSIZE", "LC_ALL")},
                         {"TERM": "dumb", "INPUTRC": "/dev/null", "VIRSH_HISTSIZE": "0", "LC_ALL": "C"})
        self.assertFalse(os.path.exists(self.cache))

    def test_without_input_data_it_stays_an_argument(self):
        self.answer = (json.dumps({"return": {"pid": 7}}) + "\n", "")
        guest.execute("work", WRAPPER, ["a"], 10)
        [(argv, kw)] = self.ran
        self.assertEqual(argv[:5], ["virsh", "-q", "-c", "qemu:///system", "qemu-agent-command"])
        self.assertNotIn("input", kw)

    def test_the_answer_is_the_line_before_the_last_prompt_and_a_failure_its_error(self):
        r = virsh.run_unseen("qemu-agent-command", "agentbox-work", "{}")
        self.assertEqual((r.returncode, r.stdout), (0, '{"return": {"pid": 7}}\n'))
        # virsh ends with 0 after a failed command too
        self.answer = ("virsh # qemu-agent-command 'agentbox-work' '{}'\nvirsh # \n",
                       "error: Guest agent is not responding: QEMU guest agent is not connected\n")
        r = virsh.run_unseen("qemu-agent-command", "agentbox-work", "{}")
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertTrue(r.stderr.startswith("error: Guest agent is not responding"))
        self.answer = ("virsh # \n", "")
        self.assertEqual(virsh.run_unseen("qemu-agent-command", "agentbox-work", "{}").returncode, 1)

    def test_a_command_is_one_line_of_printable_characters(self):
        for word in ("a\nb", "a\tb", "a\x7fb", "a\x1bb"):
            with self.subTest(word=word), self.assertRaises(ValueError):
                virsh.run_unseen("qemu-agent-command", word)
        self.assertEqual(self.ran, [])


class NumbersTest(unittest.TestCase):
    def test_only_small_whole_numbers_under_the_keys(self):
        keys = ("files", "bytes")
        self.assertEqual(guest.numbers('{"files": 2, "bytes": 0, "x": 1}', keys, 10), [2, 0])
        for out in ('{"files": 2}', '{"files": 2, "bytes": 10}', '{"files": -1, "bytes": 1}',
                    '{"files": true, "bytes": 1}', '{"files": 1.0, "bytes": 1}', "[1, 2]", '"x"', "no", "",
                    "[" * 100000):
            with self.subTest(out=out[:40]):
                self.assertIsNone(guest.numbers(out, keys, 10))


if __name__ == "__main__":
    unittest.main()
