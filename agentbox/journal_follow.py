"""Following the journal (`journalctl --follow --output=json`) for ever, for `agentbox watch` and
`agentbox alert-watch` (#275).

A Follower runs journalctl with the argv its caller builds for the cursor it has (None before
the first entry), hands each entry to the caller, and when journalctl ends starts it again after
the last entry it took (the caller puts `--after-cursor=` into the argv). Between attempts it
waits, from `retry` on, twice as long each time up to max(retry, max_retry); after a run of more
than `long_run` seconds it starts from `retry` again. A line that is no JSON object is passed
over; an entry the caller's handle() fails on is skipped with a warning, so one odd entry does
not end the follower.

Every journalctl a Follower runs is registered while it runs, so that end_children() can end
them from a signal handler: it takes no lock (the handler may interrupt a holder of one), and
copying the set is one step under the GIL (#274).
"""
import json
import subprocess
import time

from .sanitize import field

MAX_RETRY = 300                      # seconds, at least: the longest wait between attempts
LONG_RUN = 60                        # seconds: a run this long starts the back-off from the beginning
PASSED = object()                    # handle()'s answer for an entry that does not count: its cursor is not taken

_children = set()                    # the journalctl processes running now, of every Follower


class Later(Exception):
    """Raised by argv_for(): not now (why: the text); the Follower says so and tries again later."""


def end_children():
    """End every journalctl the Followers run, from any thread or a signal handler."""
    for p in list(_children):
        try:
            p.terminate()
        except OSError:
            pass


class Follower:
    """argv_for(cursor) -> the argv of journalctl, or raises Later; handle(entry) for each
    entry, in the journal's order, may return PASSED; warn(text) says what went wrong."""

    def __init__(self, argv_for, handle, *, warn, retry, max_retry=MAX_RETRY, long_run=LONG_RUN):
        self.argv_for, self.handle, self.warn = argv_for, handle, warn
        self.retry, self.max_retry, self.long_run = retry, max(retry, max_retry), long_run
        self.cursor = None           # of the last entry taken; None before the first

    def run(self):
        """Follow for ever."""
        delay = self.retry
        while True:
            started = time.monotonic()
            try:
                argv = self.argv_for(self.cursor)
            except Later as why:
                delay = self.wait(str(why), delay)
                continue
            try:
                p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
            except OSError as e:
                delay = self.wait(f"journalctl does not start ({e.strerror or e})", delay)
                continue
            _children.add(p)
            try:
                self.read(p.stdout)
            finally:
                code = p.wait()
                _children.discard(p)
            # ending quickly again and again (no namespace, ...): try less often
            delay = self.retry if time.monotonic() - started > self.long_run else min(delay * 2, self.max_retry)
            self.warn(f"journalctl ends (exit {code}), next attempt in {delay:g} s")
            time.sleep(delay)

    def wait(self, why, delay):
        """Say why there is no journalctl now, wait, and give the next wait."""
        self.warn(f"{why}, next attempt in {delay:g} s")
        time.sleep(delay)
        return min(delay * 2, self.max_retry)

    def read(self, lines):
        for raw in lines:
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            try:
                taken = self.handle(e) is not PASSED
            except Exception as ex:          # one odd entry must not end the follower
                taken = True
                self.warn(f"entry skipped ({type(ex).__name__})")
            c = field(e, "__CURSOR", limit=512)
            if taken and c:
                self.cursor = c
