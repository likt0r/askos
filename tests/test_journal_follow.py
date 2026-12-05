"""Following the journal (agentbox/journal_follow.py, #275), for `agentbox watch` and
`agentbox alert-watch`: start, resume by cursor, back-off, entries skipped, its journalctl
processes ended from outside.

A Follower runs in a thread of the test with fake_journalctl as its journalctl (FAKE_DIR in
its argv, through env); the test writes entries into the fake journal, ends the running
journalctl with end_children() and reads what the Follower handed over, the cursors its argv
was built for and its warnings. Each test stops its Followers: a warning about the next
attempt raises once the test is done.
Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS))
from agentbox import journal_follow  # noqa: E402

FAKE = os.path.join(TESTS, "fake_journalctl.py")
WAIT = 30                            # seconds a test waits for what has to come
RETRY = 0.05


class Stop(BaseException):
    """Ends a Follower at the end of a test (raised by its warn)."""


class FollowTest(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.journal = []
        self.write_journal()
        self.lock = threading.Lock()
        self.warnings, self.handled, self.cursors, self.attempts = [], [], [], []
        self.stopping = False
        self.threads = []

    # --- the journal ------------------------------------------------------------------

    def write_journal(self):
        tmp = os.path.join(self.dir, "journal.json.new")
        with open(tmp, "w") as f:
            json.dump(self.journal, f)
        os.replace(tmp, os.path.join(self.dir, "journal.json"))

    def log(self, message):
        self.journal.append({"MESSAGE": message, "__REALTIME_TIMESTAMP": str(int(time.time() * 1e6)),
                             "__CURSOR": f"c{len(self.journal)}"})
        self.write_journal()

    def scenario(self, **s):
        # whole, by one rename: a fake journalctl starting meanwhile reads the old or the new one
        tmp = os.path.join(self.dir, "scenario.json.new")
        with open(tmp, "w") as f:
            json.dump(s, f)
        os.replace(tmp, os.path.join(self.dir, "scenario.json"))

    def calls(self):
        """The argv of every journalctl started by now."""
        try:
            with open(os.path.join(self.dir, "calls.jsonl")) as f:
                return [json.loads(line)["argv"] for line in f.read().split("\n")[:-1]]
        except FileNotFoundError:
            return []

    # --- the Follower -----------------------------------------------------------------

    def argv(self, cursor):
        with self.lock:
            self.cursors.append(cursor)
            self.attempts.append(time.monotonic())
        return ["env", f"FAKE_DIR={self.dir}", sys.executable, FAKE, "--follow", "--output=json",
                f"--after-cursor={cursor}" if cursor else "--lines=0"]

    def handle(self, e):
        with self.lock:
            self.handled.append(e["MESSAGE"])

    def warn(self, text):
        with self.lock:
            self.warnings.append(text)
        if self.stopping and "next attempt" in text:
            raise Stop()

    def follow(self, argv_for=None, handle=None, **limits):
        follower = journal_follow.Follower(argv_for or self.argv, handle or self.handle, warn=self.warn,
                                           retry=RETRY, **limits)

        def run():
            try:
                follower.run()
            except Stop:
                pass
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        if not self.threads:
            self.addCleanup(self.stop)
        self.threads.append(thread)
        return follower

    def stop(self):
        """End the Followers: their journalctl ends, and the warning that follows raises."""
        self.stopping = True
        deadline = time.monotonic() + WAIT
        for thread in self.threads:
            while thread.is_alive():
                self.assertLess(time.monotonic(), deadline, "a Follower does not end")
                journal_follow.end_children()
                thread.join(0.05)

    def until(self, found, what):
        deadline = time.monotonic() + WAIT
        while True:
            with self.lock:
                value = found()
            if value:
                return value
            if time.monotonic() > deadline:
                self.fail(f"{what}; warnings: {self.warnings}")
            time.sleep(0.01)

    def started(self, n):
        """Wait for the n-th journalctl; its journal is the one it reports changes to."""
        self.until(lambda: len(self.calls()) >= n, f"no journalctl number {n}")


class ResumeTest(FollowTest):
    def test_it_starts_without_a_cursor_and_resumes_after_the_last_entry_taken(self):
        self.follow()
        self.started(1)
        self.log("first")
        self.until(lambda: self.handled == ["first"], "first not handled")
        journal_follow.end_children()            # journalctl ends (journald restarted, ...)
        self.started(2)
        self.log("second")
        self.until(lambda: self.handled == ["first", "second"], "second not handled")
        self.assertEqual(self.cursors, [None, "c0"])
        self.assertEqual([argv[-1] for argv in self.calls()], ["--lines=0", "--after-cursor=c0"])
        self.assertEqual(self.warnings, ["journalctl ends (exit -15), next attempt in 0.1 s"])

    def test_an_entry_passed_over_leaves_the_cursor_as_it_was(self):
        def handle(e):
            self.handle(e)
            return journal_follow.PASSED if e["MESSAGE"].startswith("old") else None
        follower = self.follow(handle=handle)
        self.started(1)
        self.log("old")
        self.until(lambda: self.handled == ["old"], "old not handled")
        self.assertIsNone(follower.cursor)
        journal_follow.end_children()
        self.started(2)
        self.log("new")
        self.log("old again")
        self.until(lambda: len(self.handled) == 3, "new not handled")
        self.assertEqual(follower.cursor, "c1")
        journal_follow.end_children()
        self.started(3)
        self.assertEqual(self.cursors, [None, None, "c1"])

    def test_an_entry_handle_fails_on_is_skipped_with_a_warning_and_its_cursor_taken(self):
        def handle(e):
            if e.get("MESSAGE") == "odd":
                raise KeyError("x")
            self.handle(e)
        follower = journal_follow.Follower(self.argv, handle, warn=self.warn, retry=RETRY)
        follower.read([b"no JSON\n", b"[1, 2]\n", b'"text"\n',
                       json.dumps({"MESSAGE": "one", "__CURSOR": "c0"}).encode() + b"\n",
                       json.dumps({"MESSAGE": "odd", "__CURSOR": "c1"}).encode() + b"\n",
                       json.dumps({"MESSAGE": "two"}).encode() + b"\n"])
        self.assertEqual(self.handled, ["one", "two"])
        self.assertEqual(self.warnings, ["entry skipped (KeyError)"])
        self.assertEqual(follower.cursor, "c1")           # an entry without one keeps the last


class BackOffTest(FollowTest):
    def gaps(self):
        return [b - a for a, b in zip(self.attempts, self.attempts[1:])]

    def test_it_waits_twice_as_long_each_time_up_to_its_limit_and_from_the_start_after_a_long_run(self):
        self.scenario(journalctl_exit=1)         # journalctl ends at once
        self.follow(max_retry=0.2, long_run=1)
        self.until(lambda: len(self.warnings) >= 4, "not four attempts")
        self.assertEqual(self.warnings[:4], [f"journalctl ends (exit 1), next attempt in {d} s"
                                             for d in ("0.1", "0.2", "0.2", "0.2")])
        for gap, delay in zip(self.gaps(), (0.1, 0.2, 0.2)):
            self.assertGreaterEqual(gap, delay)
        cleared = time.monotonic()
        self.scenario()                          # journalctl runs, longer than long_run
        self.until(lambda: self.attempts[-1] > cleared, "not tried again")
        n = len(self.attempts)
        self.started(n)
        time.sleep(1.2)
        with self.lock:
            before = len(self.warnings)
        journal_follow.end_children()
        self.until(lambda: len(self.warnings) > before, "journalctl did not end")
        self.assertEqual(self.warnings[before], "journalctl ends (exit -15), next attempt in 0.05 s")
        # and from there twice as long again
        self.started(n + 1)
        journal_follow.end_children()
        self.until(lambda: len(self.warnings) > before + 1, "journalctl did not end")
        self.assertEqual(self.warnings[before + 1], "journalctl ends (exit -15), next attempt in 0.1 s")

    def test_the_limit_is_never_below_the_first_wait(self):
        self.scenario(journalctl_exit=1)
        self.follow(max_retry=0.01)
        self.until(lambda: len(self.warnings) >= 2, "not two attempts")
        self.assertEqual(self.warnings[:2], ["journalctl ends (exit 1), next attempt in 0.05 s"] * 2)

    def test_not_now_and_a_journalctl_that_does_not_start_are_tried_again_later_too(self):
        answers = iter([journal_follow.Later("no proxy user"), journal_follow.Later("no proxy user"),
                        ["/nonexistent/journalctl"], ["/nonexistent/journalctl"]])

        def argv(cursor):
            answer = next(answers, None)
            if answer is None:
                return self.argv(cursor)
            with self.lock:
                self.attempts.append(time.monotonic())
            if isinstance(answer, Exception):
                raise answer
            return answer
        self.follow(argv_for=argv)
        self.started(1)
        self.assertEqual(self.warnings, ["no proxy user, next attempt in 0.05 s", "no proxy user, next attempt in 0.1 s",
                                         "journalctl does not start (No such file or directory), next attempt in 0.2 s",
                                         "journalctl does not start (No such file or directory), next attempt in 0.4 s"])
        for gap, delay in zip(self.gaps(), (0.05, 0.1, 0.2, 0.4)):
            self.assertGreaterEqual(gap, delay)
        self.log("entry")
        self.until(lambda: self.handled == ["entry"], "entry not handled")


class ChildrenTest(FollowTest):
    def test_end_children_ends_the_journalctl_of_every_follower_and_none_is_left(self):
        self.follow()
        self.follow()
        self.started(2)
        journal_follow.end_children()
        self.until(lambda: self.warnings.count("journalctl ends (exit -15), next attempt in 0.1 s") == 2,
                   "not both ended")
        self.started(4)
        self.log("entry")
        self.until(lambda: self.handled == ["entry", "entry"], "not followed again")
        self.stop()
        running = subprocess.run(["pgrep", "-P", str(os.getpid()), "-f", "fake_journalctl"], capture_output=True,
                                 text=True).stdout
        self.assertEqual(running, "")


if __name__ == "__main__":
    unittest.main()
