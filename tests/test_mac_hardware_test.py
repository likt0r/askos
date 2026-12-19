"""The Mac hardware test (mac/hardware-test.sh, #303).

It runs only by hand, on a rented Mac: the real run there is the test of what it checks.
What is checked here runs anywhere on Linux: that it parses, that it keeps to bash 3.2 and
BSD tools, that its summary lists every question of the issue, and that its pf save/restore
puts the Mac's state back also when the run ends early. Fake `sudo` and `pfctl` stand in
for macOS, as fake programs do in the rest of the suite.

Run from the repo root: python3 -m unittest discover -s tests
"""
import os
import re
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "mac", "hardware-test.sh")

# The questions of #303, section by section: the summary must list all of them.
ISSUE_QUESTIONS = (
    ["A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8"]      # a VM
    + ["B1", "B2", "B3"]                                   # the network of a VM
    + ["C1", "C2", "C3", "C4", "C5"]                        # the firewall
    + ["D1", "D2", "D3"]                                   # services
    + ["E1", "E2"]                                         # numbers
    + ["F1"]                                               # Intel
)

# Constructs of bash 4+ or GNU tools, which macOS's /bin/bash 3.2 and BSD userland lack.
GNU_ONLY = [
    (r"\bdeclare\s+-A\b", "declare -A (bash 4)"),
    (r"\bmapfile\b", "mapfile (bash 4)"),
    (r"\breadarray\b", "readarray (bash 4)"),
    (r"\bsed\s+-i\b", "sed -i (GNU form)"),
    (r"\bgrep\s+-P\b", "grep -P"),
    (r"\bdate\s+-d\b", "date -d"),
    (r"\bstat\s+-c\b", "stat -c"),
    (r"\breadlink\s+-f\b", "readlink -f"),
    (r"(^|[;&|]\s*)timeout\s", "timeout"),
    (r"\bsha256sum\b", "sha256sum"),
    (r"\bbase64\s+-d\b", "base64 -d"),
    (r"\$\{[A-Za-z_][A-Za-z0-9_]*(,,|\^\^)", "${var,,} or ${var^^} (bash 4)"),
    (r"\|\&", "|& (bash 4)"),
    (r"&\>", "&>"),
    (r"\bwait\s+-n\b", "wait -n (bash 4.3)"),
    (r"\blocal\s+-n\b", "local -n (bash 4.3)"),
    (r"\bfind\b.*-printf\b", "find -printf"),
    (r"\bhead\s+-n\s*-\d", "head -n -N"),
    (r"\btail\s+-n\s*-\d", "tail -n -N"),
]


def read_script():
    with open(SCRIPT, encoding="utf-8") as f:
        return f.read()


def code_lines(text):
    """The script's lines that are code: comments left out."""
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        yield number, line


class ScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = read_script()

    def test_it_is_an_executable_bash_script(self):
        self.assertEqual(os.stat(SCRIPT).st_mode & stat.S_IXUSR, stat.S_IXUSR)
        # /bin/bash, not /usr/bin/env bash: a Homebrew bash 5 must not hide what 3.2 lacks
        self.assertTrue(self.text.startswith("#!/bin/bash\n"))

    def test_bash_parses_it(self):
        r = subprocess.run(["bash", "-n", SCRIPT], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_it_keeps_to_bash_3_2_and_bsd_tools(self):
        found = []
        for number, line in code_lines(self.text):
            for pattern, what in GNU_ONLY:
                if re.search(pattern, line):
                    found.append(f"line {number}: {what}: {line.strip()}")
        self.assertEqual(found, [], "\n".join(found))

    def test_help_names_the_state_the_resume_and_the_reboot(self):
        r = subprocess.run([SCRIPT, "--help"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        for words in ("--state", "--resume", "--no-reboot", "--no-sleep", "sudo",
                      "agentbox-mac-hardware-test", "reboot"):
            self.assertIn(words, r.stdout)

    def test_no_question_of_the_issue_is_missing_or_unused(self):
        ids = re.search(r'^QUESTIONS="([^"]+)"', self.text, re.M).group(1).split()
        self.assertEqual(sorted(ids), sorted(ISSUE_QUESTIONS))
        for qid in ISSUE_QUESTIONS:
            self.assertRegex(self.text, r"(?m)^\s*question %s " % qid,
                             f"{qid} is in QUESTIONS but no check runs it")

    def test_it_is_sourced_safe(self):
        self.assertIn('if [ "${BASH_SOURCE[0]}" = "$0" ]; then', self.text)

    def test_the_traps_are_set(self):
        for words in ("trap on_exit EXIT", "on_signal 130", "on_signal 143"):
            self.assertIn(words, self.text)


class Driven(unittest.TestCase):
    """Sources the script with fake programs first on PATH and runs a bash body."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mac-hwtest-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        os.mkdir(self.bin)
        self.fake("sudo", 'exec "$@"\n')

    def fake(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\n" + textwrap.dedent(body))
        os.chmod(path, 0o755)

    def drive(self, body, env=None):
        full_env = {**os.environ, "PATH": self.bin + os.pathsep + os.environ["PATH"],
                    "FAKE": self.tmp, **(env or {})}
        return subprocess.run(["bash", "-c", f"source {SCRIPT}\n" + textwrap.dedent(body)],
                              capture_output=True, text=True, timeout=120, env=full_env, cwd=self.tmp)

    def calls(self):
        path = os.path.join(self.tmp, "pfctl.calls")
        if not os.path.exists(path):
            return ""
        with open(path, encoding="utf-8") as f:
            return f.read()


class PfRestoreTest(Driven):
    """The Mac's pf state is put back, once, also when the run ends early."""

    def setUp(self):
        super().setUp()
        self.fake("pfctl", 'printf "%s\\n" "$*" >> "$FAKE/pfctl.calls"\n')

    PRELUDE = """\
        STATE=$FAKE/state
        mkdir -p "$STATE/logs"
        LOG_DIR=$STATE/logs
        : > "$LOG_DIR/answers.tsv"
        LOG_FILE=$STATE/log
        : > "$LOG_FILE"
        """

    def test_restore_flushes_the_anchor_and_loads_pf_conf_again(self):
        r = self.drive(self.PRELUDE + """\
            PF_SAVED=1; PF_LOADED=1; PF_ENABLED_TOKEN=
            pf_restore
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-a agentbox-hwtest -F rules", self.calls())
        self.assertIn("-f /etc/pf.conf", self.calls())

    def test_restore_twice_puts_nothing_back_twice(self):
        r = self.drive(self.PRELUDE + """\
            PF_SAVED=1; PF_LOADED=1; PF_ENABLED_TOKEN=
            pf_restore
            pf_restore
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls().count("-F rules"), 1)
        self.assertEqual(self.calls().count("-f /etc/pf.conf"), 1)

    def test_nothing_to_restore_calls_nothing(self):
        r = self.drive(self.PRELUDE + "pf_restore\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), "")

    def test_the_exit_handler_restores_before_it_exits(self):
        r = self.drive(self.PRELUDE + """\
            PF_SAVED=1; PF_LOADED=1; PF_ENABLED_TOKEN=
            on_exit
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-a agentbox-hwtest -F rules", self.calls())
        self.assertIn("-f /etc/pf.conf", self.calls())

    def test_a_token_pf_was_enabled_with_is_given_back(self):
        self.fake("pfctl", 'printf "%s\\n" "$*" >> "$FAKE/pfctl.calls"\n')
        r = self.drive(self.PRELUDE + """\
            PF_SAVED=1; PF_LOADED=0; PF_ENABLED_TOKEN=123456
            pf_restore
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-X 123456", self.calls())


class NoStopTest(Driven):
    """A failed check is recorded and the next independent one runs."""

    def test_a_failed_check_does_not_stop_the_run(self):
        self.fake("falsecmd", "exit 1\n")
        r = self.drive("""\
            LOG_DIR=$FAKE/logs
            mkdir -p "$LOG_DIR"
            : > "$LOG_DIR/answers.tsv"
            LOG_FILE=$FAKE/log
            : > "$LOG_FILE"
            QID=T1
            check "the first" falsecmd
            check "the second" true
            echo STILL-RUNNING
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("STILL-RUNNING", r.stdout)
        answers = open(os.path.join(self.tmp, "logs", "answers.tsv"), encoding="utf-8").read()
        self.assertIn("T1\tFAIL\tthe first (exit 1)", answers)
        self.assertIn("T1\tPASS\tthe second", answers)


class SummaryTest(Driven):
    def summary(self, answers):
        path = os.path.join(self.tmp, "logs")
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "answers.tsv"), "w", encoding="utf-8") as f:
            f.write(answers)
        r = self.drive("""\
            LOG_DIR=$FAKE/logs
            summary
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_every_question_is_listed_with_no_answer(self):
        out = self.summary("")
        for qid in ISSUE_QUESTIONS:
            self.assertRegex(out, r"(?m)^%s\s+NOT RUN" % qid)

    def test_the_worst_status_of_a_question_wins(self):
        out = self.summary("A1\tPASS\tone\nA1\tFAIL\ttwo\nC1\tMANUAL\tlook\nD1\tSKIPPED\twhy\n")
        self.assertRegex(out, r"(?m)^A1\s+FAIL\s+logs/A1\.log\s+two")
        self.assertRegex(out, r"(?m)^C1\s+MANUAL")
        self.assertRegex(out, r"(?m)^D1\s+SKIPPED")
        self.assertRegex(out, r"(?m)^B1\s+NOT RUN")

    def test_the_summary_names_each_question_s_log(self):
        out = self.summary("E1\tANSWERED\tnumbers\n")
        self.assertRegex(out, r"(?m)^E1\s+ANSWERED\s+logs/E1\.log")


class PrereqTest(Driven):
    def test_it_refuses_a_machine_that_is_not_a_mac_first(self):
        """On Linux (where this test runs) the guard comes before anything else."""
        r = self.drive("prereqs || echo REFUSED\n")
        self.assertIn("runs on macOS only", r.stdout)
        self.assertIn("REFUSED", r.stdout)


if __name__ == "__main__":
    unittest.main()
