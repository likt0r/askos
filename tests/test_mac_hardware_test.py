"""The Mac hardware test (mac/hardware-test.sh, #303).

It runs only by hand, on a rented Mac: the real run there is the test of what it checks.
What is checked here runs anywhere on Linux: that it parses, that it keeps to bash 3.2 and
BSD tools, that its summary lists every question of the issue, that its pf save/restore
puts the Mac's state back also when the run ends early, and pieces of its shell code
sourced with stubs: the pf.conf builder and the counter parsers fed what macOS's pfctl
prints, the Pause's save-and-wake decisions, the sleep's clock-jump wait, the launchd
cleanup record, the listeners and the helper files. Fake `sudo` and `pfctl` stand in for
macOS, as fake programs do in the rest of the suite.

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
        # HUP too: a dropped SSH session must still put pf back
        for words in ("trap on_exit EXIT", "on_signal 130", "on_signal 143", "on_signal 129", "HUP"):
            self.assertIn(words, self.text)
        self.assertIn("trap - INT TERM HUP EXIT", self.text)


class Driven(unittest.TestCase):
    """Sources the script with fake programs first on PATH and runs a bash body."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mac-hwtest-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        os.mkdir(self.bin)
        # sudo -n and sudo -u USER are taken as plain runs as this user
        self.fake("sudo", """\
            while :; do
                case $1 in -n) shift ;; -u) shift 2 ;; -v) exit 0 ;; *) break ;; esac
            done
            exec "$@"
            """)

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
        # -F all: the anchor's nat rules (C2) as well as its filter rules
        self.assertIn("-a agentbox-hwtest -F all", self.calls())
        self.assertIn("-a com.apple/agentbox-hwtest -F all", self.calls())
        self.assertIn("-f /etc/pf.conf", self.calls())

    def test_restore_twice_puts_nothing_back_twice(self):
        r = self.drive(self.PRELUDE + """\
            PF_SAVED=1; PF_LOADED=1; PF_ENABLED_TOKEN=
            pf_restore
            pf_restore
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls().count("-a agentbox-hwtest -F all"), 1)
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
        self.assertIn("-a agentbox-hwtest -F all", self.calls())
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


# macOS's own /etc/pf.conf, as shipped.
MACOS_PF_CONF = """\
#
# Default PF configuration file.
#
# This file contains the main ruleset, which gets automatically loaded
# at startup.  PF will not be automatically enabled, however.  Instead,
# each component which utilizes PF is responsible for enabling and disabling
# PF via -E and -X as documented in pfctl(8).  That will ensure that PF
# is disabled only when the last enable reference is released.
#
# Care must be taken to ensure that the main ruleset does not get flushed,
# as the nested anchors rely on the anchor point defined here. In addition,
# to the anchors loaded by this file, some system services would dynamically
# insert anchors into the main ruleset. These anchors will be added only when
# the system service is used and would removed on termination of the service.
#
# See pf.conf(5) for syntax.
#

#
# com.apple anchor point
#
scrub-anchor "com.apple/*"
nat-anchor "com.apple/*"
rdr-anchor "com.apple/*"
dummynet-anchor "com.apple/*"
anchor "com.apple/*"
load anchor "com.apple" from "/etc/pf.anchors/com.apple"
"""

# pfctl -a ANCHOR -vvsr: each rule line, then its counters on the lines after it.
PFCTL_VVSR = """\
@0 block drop in log quick on bridge100 inet6 all label "abox-hwtest-v6"
  [ Evaluations: 120       Packets: 3         Bytes: 216         States: 0     ]
  [ Inserted: uid 0 pid 4242 State Creations: 0     ]
@1 pass in quick on bridge100 proto udp from any to any port = 67 keep state label "abox-hwtest-dhcp"
  [ Evaluations: 117       Packets: 2         Bytes: 656         States: 0     ]
  [ Inserted: uid 0 pid 4242 State Creations: 1     ]
@2 pass in quick on bridge100 inet proto tcp from any to 192.168.64.1 port = 443 flags S/SA keep state label "abox-hwtest-services"
  [ Evaluations: 50        Packets: 7         Bytes: 500         States: 1     ]
  [ Inserted: uid 0 pid 4242 State Creations: 1     ]
@3 pass in quick on bridge100 inet proto tcp from any to 192.168.64.1 port = 9100 flags S/SA keep state label "abox-hwtest-services"
  [ Evaluations: 40        Packets: 5         Bytes: 300         States: 0     ]
  [ Inserted: uid 0 pid 4242 State Creations: 1     ]
@4 block return-rst in log quick on bridge100 inet proto tcp from any to 192.168.64.1 label "abox-hwtest-reject-tcp"
  [ Evaluations: 30        Packets: 0         Bytes: 0           States: 0     ]
  [ Inserted: uid 0 pid 4242 State Creations: 0     ]
@5 block drop in log quick on bridge100 all label "abox-hwtest-drop"
  [ Evaluations: 25        Packets: 9         Bytes: 540         States: 0     ]
  [ Inserted: uid 0 pid 4242 State Creations: 0     ]
@6 pass out quick on bridge100 all flags S/SA keep state
  [ Evaluations: 90        Packets: 80        Bytes: 9000        States: 2     ]
  [ Inserted: uid 0 pid 4242 State Creations: 2     ]
"""

# pfctl -vvs Interfaces -i bridge100
PFCTL_INTERFACES = """\
bridge100
\tCleared:     Fri Dec 19 10:00:00 2026
\tReferences:  [ States:  2                  Rules: 9                  ]
\tIn4/Pass:    [ Packets: 1520               Bytes: 141310             ]
\tIn4/Block:   [ Packets: 12                 Bytes: 720                ]
\tOut4/Pass:   [ Packets: 1490               Bytes: 401934             ]
\tOut4/Block:  [ Packets: 0                  Bytes: 0                  ]
\tIn6/Pass:    [ Packets: 0                  Bytes: 0                  ]
\tIn6/Block:   [ Packets: 3                  Bytes: 216                ]
\tOut6/Pass:   [ Packets: 4                  Bytes: 288                ]
\tOut6/Block:  [ Packets: 0                  Bytes: 0                  ]
"""


class PfParseTest(Driven):
    """The pf.conf builder and the counter parsers, fed what macOS's pfctl prints."""

    def piped(self, text, body):
        path = os.path.join(self.tmp, "input")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        r = self.drive(body.replace("INPUT", path))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_the_anchor_goes_into_the_filter_section_of_macos_pf_conf(self):
        out = self.piped(MACOS_PF_CONF, "pf_conf_with_anchor INPUT agentbox-hwtest\n")
        lines = [l for l in out.splitlines() if l and not l.startswith("#")]
        order = [
            'scrub-anchor "com.apple/*"',
            'nat-anchor "com.apple/*"',
            'nat-anchor "agentbox-hwtest"',
            'rdr-anchor "com.apple/*"',
            'dummynet-anchor "com.apple/*"',
            'anchor "agentbox-hwtest"',
            'anchor "com.apple/*"',
            'load anchor "com.apple" from "/etc/pf.anchors/com.apple"',
        ]
        self.assertEqual(lines, order)
        # Apple's comments are kept as they are
        self.assertIn("# com.apple anchor point", out)

    def test_an_empty_pf_conf_gets_the_translation_anchor_before_the_filter_one(self):
        out = self.piped("", "pf_conf_with_anchor INPUT agentbox-hwtest\n")
        self.assertEqual(out.splitlines(), ['nat-anchor "agentbox-hwtest"', 'anchor "agentbox-hwtest"'])

    def test_a_pf_conf_with_filter_rules_only(self):
        out = self.piped("set skip on lo0\npass in all\n", "pf_conf_with_anchor INPUT x\n")
        self.assertEqual(out.splitlines(), ["set skip on lo0", 'nat-anchor "x"', 'anchor "x"', "pass in all"])

    def test_a_rule_s_packets_are_the_counters_after_its_line(self):
        out = self.piped(PFCTL_VVSR, """\
            for l in abox-hwtest-v6 abox-hwtest-dhcp abox-hwtest-reject-tcp abox-hwtest-drop; do
                printf '%s=%s\\n' "$l" "$(pf_parse_rule_packets "$l" < INPUT)"
            done
            """)
        self.assertIn("abox-hwtest-v6=3\n", out)
        self.assertIn("abox-hwtest-dhcp=2\n", out)
        self.assertIn("abox-hwtest-reject-tcp=0\n", out)
        self.assertIn("abox-hwtest-drop=9\n", out)

    def test_a_label_on_several_rules_adds_their_packets(self):
        # pfctl expands port { 443, 9100, 9101 } into one rule per port, each with the label
        out = self.piped(PFCTL_VVSR, "pf_parse_rule_packets abox-hwtest-services < INPUT\n")
        self.assertEqual(out.strip(), "12")

    def test_a_label_no_rule_has_is_unknown(self):
        out = self.piped(PFCTL_VVSR, "pf_parse_rule_packets abox-hwtest-nothing < INPUT\n")
        self.assertEqual(out.strip(), "unknown")

    def test_the_block_rules_packets_are_added(self):
        out = self.piped(PFCTL_VVSR, "pf_parse_block_packets < INPUT\n")
        self.assertEqual(out.strip(), "12")    # 3 + 0 + 9, the pass rules left out

    def test_the_interface_s_block_counters_are_added(self):
        out = self.piped(PFCTL_INTERFACES, "pf_parse_iface_packets Block < INPUT\n")
        self.assertEqual(out.strip(), "15")    # In4 12 + In6 3

    def test_the_interface_s_pass_counters_are_added(self):
        out = self.piped(PFCTL_INTERFACES, "pf_parse_iface_packets Pass < INPUT\n")
        self.assertEqual(out.strip(), "3014")

    def test_no_interface_output_is_zero(self):
        out = self.piped("pfctl: Operation not permitted\n", "pf_parse_iface_packets Block < INPUT\n")
        self.assertEqual(out.strip(), "0")


class PfLoadTest(Driven):
    """pf_load builds the test pf.conf from the Mac's own and loads it before the anchor."""

    def test_the_test_pf_conf_has_the_anchor_after_apple_s_translation_anchors(self):
        conf = os.path.join(self.tmp, "pf.conf")
        with open(conf, "w", encoding="utf-8") as f:
            f.write(MACOS_PF_CONF)
        self.fake("pfctl", 'printf "%s\\n" "$*" >> "$FAKE/pfctl.calls"\n')
        r = self.drive(f"""\
            STATE=$FAKE/state; mkdir -p "$STATE/pf" "$STATE/logs"; LOG_DIR=$STATE/logs
            : > "$LOG_DIR/answers.tsv"; LOG_FILE=$STATE/log; QID=C1
            PF_CONF={conf}
            echo 'block drop all' > "$STATE/rules"
            pf_load "$STATE/rules"
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = [c for c in open(os.path.join(self.tmp, "pfctl.calls"), encoding="utf-8").read().splitlines()
                 if " -n " not in " " + c + " "]    # the pfctl -n checks: PfCheckFirstTest
        self.assertTrue(calls[0].startswith("-f ") and calls[0].endswith("pf.conf.test"), calls)
        self.assertTrue(calls[1].startswith("-a agentbox-hwtest -f "), calls)
        test_conf = open(os.path.join(self.tmp, "state", "pf", "pf.conf.test"), encoding="utf-8").read()
        rules = [l for l in test_conf.splitlines() if l and not l.startswith("#")]
        self.assertLess(rules.index('rdr-anchor "com.apple/*"'), rules.index('anchor "agentbox-hwtest"'))
        self.assertEqual(rules.index('anchor "agentbox-hwtest"') + 1, rules.index('anchor "com.apple/*"'))


class ParseTest(Driven):
    def test_kern_boottime_gives_its_seconds(self):
        r = self.drive("printf '%s\\n' '{ sec = 1766138400, usec = 123456 } Fri Dec 19 10:00:00 2026' | boottime_sec\n")
        self.assertEqual(r.stdout.strip(), "1766138400")

    def test_a_bind_error_is_told_apart(self):
        r = self.drive("""\
            printf 'PermissionError: [Errno 13] Permission denied\\n' > "$FAKE/a"
            printf 'OSError: [Errno 48] Address already in use\\n' > "$FAKE/b"
            printf 'dnsmasq: failed to create listening socket for 192.168.64.1: Permission denied\\n' > "$FAKE/c"
            printf 'something else\\n' > "$FAKE/d"
            for f in a b c d; do bind_error_kind "$FAKE/$f"; done
            """)
        self.assertEqual(r.stdout.splitlines(),
                         ["permission denied", "address in use", "permission denied", "other"])

    def test_the_job_epochs_are_read(self):
        r = self.drive("""\
            printf 'ran 2026-12-19T10:00:00 epoch=100\\nran 2026-12-19T10:01:00 epoch=160\\n' > "$FAKE/out"
            job_epochs "$FAKE/out"
            job_epochs "$FAKE/missing"; echo "[$?]"
            """)
        self.assertEqual(r.stdout.splitlines(), ["100", "160", "[0]"])

    def test_the_next_minute_is_a_whole_minute_far_enough_ahead(self):
        r = self.drive("next_minute 1000 60; next_minute 1020 60; next_minute 1000 0\n")
        # 1000 + 60 = 1060 -> 1080; 1020 + 60 = 1080 -> 1080; 1000 -> 1020
        self.assertEqual(r.stdout.split(), ["1080", "1080", "1020"])


class DownloadResultTest(Driven):
    def test_a_short_download_fails_e1(self):
        r = self.drive("""\
            STATE=$FAKE/state; mkdir -p "$STATE/logs"; LOG_DIR=$STATE/logs
            : > "$LOG_DIR/answers.tsv"; LOG_FILE=$STATE/log; QID=E1
            e1_result "full" 0 "status='HTTP/1.1 206 Partial Content' bytes=104857600 seconds=2.00 MiB/s=50.00"
            e1_result "a redirect" 0 "status='HTTP/1.1 302 Found' bytes=0 seconds=0.10 MiB/s=0.00"
            e1_result "short" 1 "status='HTTP/1.1 200 OK' bytes=1000 seconds=0.10 MiB/s=0.01"
            cat "$LOG_DIR/answers.tsv"
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("E1\tPASS\tfull: MiB/s=50.00", r.stdout)
        self.assertRegex(r.stdout, r"E1\tFAIL\ta redirect: not the 104857600 bytes")
        self.assertRegex(r.stdout, r"E1\tFAIL\tshort: not the 104857600 bytes")


class ClockJumpTest(Driven):
    """The sleep check waits until the wall clock jumps: pmset sleepnow returns at once."""

    def setUp(self):
        super().setUp()
        self.fake("sleep", ":\n")
        self.fake("date", """\
            if [ "$1" = +%s ]; then
                n=$(cat "$FAKE/clock.n" 2>/dev/null || echo 1)
                sed -n "${n}p" "$FAKE/clock"
                echo $((n + 1)) > "$FAKE/clock.n"
            else
                exec /bin/date "$@"
            fi
            """)

    def clock(self, *values):
        with open(os.path.join(self.tmp, "clock"), "w", encoding="utf-8") as f:
            f.write("".join("%d\n" % v for v in values))

    def test_a_gap_is_found(self):
        self.clock(1000, 1005, 1010, 1160, 1165)
        r = self.drive('wait_for_clock_jump 600 30 && echo "jump $CLOCK_BEFORE $CLOCK_AFTER"\n')
        self.assertEqual(r.stdout.strip(), "jump 1010 1160")

    def test_no_gap_within_the_limit_is_a_failure(self):
        self.clock(*range(1000, 1100, 5))
        r = self.drive("wait_for_clock_jump 30 30 || echo NOJUMP\n")
        self.assertEqual(r.stdout.strip(), "NOJUMP")


class PauseTest(Driven):
    """A4 never quits VM1 unless its RAM is saved, and brings VM1 back when the wake fails."""

    PRELUDE = r"""
        STATE=$FAKE/state; mkdir -p "$STATE/logs" "$STATE/vms/vm1"; LOG_DIR=$STATE/logs
        : > "$LOG_DIR/answers.tsv"; : > "$STATE/runner-facts.tsv"; : > "$STATE/running.tsv"
        HAVE_VM1=1; VMSTATE=running
        vm_check() { ok "$2"; }
        vm_ready() { return 0; }
        CAPS=0
        vm_capture() {    # the VM's answers in turn: BOOT1 before the Pause, AFTER after the wake
            CAPS=$((CAPS + 1))
            if [ $CAPS = 1 ]; then printf -v "$1" '%s' "${BOOT1:-id-1}"; else printf -v "$1" '%s' "${AFTER:-marker=alive boot=id-1}"; fi
        }
        vm_sudo_of() { :; }
        vm_vmnet_of() { echo 1; }
        vm_args() { ARGS=(); }
        stop_vm() { echo "stop_vm $1" >> "$FAKE/calls"; }
        vmnet_recheck() { :; }
        wait_for() { [ "${WAIT_FAILS:-0}" = 0 ]; }
        vm_launch() { echo "vm_launch $*" >> "$FAKE/calls"; [ "${LAUNCH_FAILS:-}" != "$*" ]; }
        sleep() { :; }
        qmp() {
            echo "$2" >> "$FAKE/calls"
            case $2 in
                *'"stop"'*) VMSTATE=paused; QMP_ANSWER='{"return": {}}' ;;
                *'"cont"'*) VMSTATE=running; QMP_ANSWER='{"return": {}}' ;;
                *query-status*) QMP_ANSWER="{\"return\": {\"status\": \"$VMSTATE\", \"running\": true}}" ;;
                *'"migrate"'*) QMP_ANSWER=$MIGRATE ;;
                *query-migrate*) QMP_ANSWER=$QUERY ;;
                *) QMP_ANSWER='{"return": {}}' ;;
            esac
        }
        """

    def calls(self):
        path = os.path.join(self.tmp, "calls")
        return open(path, encoding="utf-8").read() if os.path.exists(path) else ""

    def answers(self):
        return open(os.path.join(self.tmp, "state", "logs", "answers.tsv"), encoding="utf-8").read()

    def test_a_refused_migration_does_not_quit_the_vm(self):
        r = self.drive(self.PRELUDE + """\
            MIGRATE='{"error": {"class": "GenericError", "desc": "migration is not supported with hvf"}}'
            QUERY='{"return": {}}'
            check_pause
            echo "HAVE_VM1=$HAVE_VM1"
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('"quit"', self.calls())
        self.assertNotIn("vm_launch", self.calls())
        self.assertNotIn("query-migrate", self.calls())
        self.assertIn("HAVE_VM1=1", r.stdout)
        self.assertRegex(self.answers(), r"A4\tFAIL\t.*not supported with hvf")

    def test_no_migration_in_progress_does_not_spin_or_quit(self):
        r = self.drive(self.PRELUDE + """\
            MIGRATE='{"return": {}}'
            QUERY='{"return": {}}'
            check_pause
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls().count("query-migrate"), 1)
        self.assertNotIn('"quit"', self.calls())

    def test_a_failed_wake_cold_boots_vm1(self):
        r = self.drive(self.PRELUDE + """\
            MIGRATE='{"return": {}}'
            QUERY='{"return": {"status": "completed"}}'
            : > "$STATE/vms/vm1/ram.save"
            WAIT_FAILS=1
            check_pause
            echo "HAVE_VM1=$HAVE_VM1"
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertIn('"quit"', calls)
        self.assertIn("-incoming", calls)
        # the wake failed: VM1 started again from its disk, and with SSH not back it is given up
        launches = [l for l in calls.splitlines() if l.startswith("vm_launch")]
        self.assertEqual(len(launches), 2, calls)
        self.assertNotIn("-incoming", launches[1])
        self.assertIn("HAVE_VM1=0", r.stdout)

    def test_a_cold_boot_in_place_of_the_wake_fails(self):
        # the RAM's own proof: the same boot id and the marker in /dev/shm, not a file on disk
        r = self.drive(self.PRELUDE + """\
            MIGRATE='{"return": {}}'
            QUERY='{"return": {"status": "completed"}}'
            : > "$STATE/vms/vm1/ram.save"
            AFTER='marker= boot=id-2'
            check_pause
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(self.answers(), r"A4\tFAIL\t.*booted anew")

    def test_a_good_wake_keeps_vm1(self):
        r = self.drive(self.PRELUDE + """\
            MIGRATE='{"return": {}}'
            QUERY='{"return": {"status": "completed"}}'
            : > "$STATE/vms/vm1/ram.save"
            check_pause
            echo "HAVE_VM1=$HAVE_VM1"
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        launches = [l for l in self.calls().splitlines() if l.startswith("vm_launch")]
        self.assertEqual(len(launches), 1)
        self.assertIn("HAVE_VM1=1", r.stdout)
        self.assertNotRegex(self.answers(), r"A4\tFAIL")


class LaunchdTest(Driven):
    def test_a_label_is_recorded_for_cleanup_before_launchd_loads_it(self):
        self.fake("launchctl", "exit 5\n")
        self.fake("chown", "exit 0\n")
        r = self.drive("""\
            STATE=$FAKE/state; mkdir -p "$STATE/logs" "$STATE/launchd" "$FAKE/daemons"; LOG_DIR=$STATE/logs
            : > "$LOG_DIR/answers.tsv"; LOG_FILE=$STATE/log; QID=D1
            LAUNCHD_DIR=$FAKE/daemons
            echo '<plist/>' | launchd_write com.agentbox.hwtest.socket
            echo "rc=$?"
            """)
        self.assertIn("rc=1", r.stdout)
        labels = open(os.path.join(self.tmp, "state", "launchd", "labels"), encoding="utf-8").read()
        self.assertEqual(labels, "com.agentbox.hwtest.socket\n")


class HelpersTest(Driven):
    """The helper files the script writes, run where they can run on Linux."""

    def setUp(self):
        super().setUp()
        r = self.drive('STATE=$FAKE/state; mkdir -p "$STATE/bin"; helpers_write\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.state = os.path.join(self.tmp, "state")

    def test_the_sandbox_profile_allows_by_default_and_denies_the_network(self):
        with open(os.path.join(self.state, "bin", "deny-network.sb"), encoding="utf-8") as f:
            profile = f.read()
        self.assertIn("(allow default)", profile)
        self.assertIn("(deny network*)", profile)
        self.assertLess(profile.index("(allow default)"), profile.index("(deny network*)"))

    def test_udp_to_a_closed_port_is_refused(self):
        # a connected UDP socket sees the ICMP port unreachable
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        r = subprocess.run(["python3", "-I", os.path.join(self.state, "bin", "probe.py"), "udp", "127.0.0.1", str(port), "2"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("refused", r.stdout)


class SetupSummaryTest(Driven):
    def test_a_setup_failure_is_in_the_summary_and_the_exit_code(self):
        path = os.path.join(self.tmp, "logs")
        os.makedirs(path)
        with open(os.path.join(path, "answers.tsv"), "w", encoding="utf-8") as f:
            f.write("setup\tFAIL\tbrew install dnsmasq failed (exit 1)\nA1\tPASS\tboots\n")
        r = self.drive("LOG_DIR=$FAKE/logs; finish\n")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"(?m)^setup\s+FAIL\s+logs/machine\.log\s+brew install dnsmasq")
        self.assertIn("FAILED: 1 check(s) failed", r.stdout)

    def test_no_setup_record_means_no_setup_row(self):
        path = os.path.join(self.tmp, "logs")
        os.makedirs(path)
        with open(os.path.join(path, "answers.tsv"), "w", encoding="utf-8") as f:
            f.write("A1\tPASS\tboots\n")
        r = self.drive("LOG_DIR=$FAKE/logs; summary\n")
        self.assertNotIn("setup", r.stdout)


class CleanupTest(Driven):
    PRELUDE = """\
        STATE=$FAKE/state; mkdir -p "$STATE/logs" "$STATE/launchd"; LOG_DIR=$STATE/logs
        : > "$LOG_DIR/answers.tsv"; LOG_FILE=$STATE/log; : > "$STATE/running.tsv"
        """

    def test_a_pid_that_is_no_qemu_is_never_killed(self):
        # after the reboot the recorded pid of a VM may be some other process's
        r = self.drive(self.PRELUDE + """\
            sleep 30 &
            other=$!
            printf 'vm1\\t22022\\t%s\\t%s\\t\\n' "$other" "$STATE" > "$STATE/running.tsv"
            cleanup
            if ps -p "$other" >/dev/null; then echo STILL-THERE; kill "$other"; fi
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("STILL-THERE", r.stdout)

    def test_cleanup_stops_the_sudo_keepalive_and_the_listeners(self):
        r = self.drive(self.PRELUDE + """\
            sleep 30 & SUDO_KEEPALIVE_PID=$!; k=$!
            sleep 30 & LISTENER_SUDO_PIDS=" $!"; l=$!
            sleep 30 & LISTENER_PIDS=" $!"; m=$!
            cleanup
            sleep 0.2
            for p in $k $l $m; do ps -p "$p" >/dev/null && echo "ALIVE $p"; done
            echo done
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("ALIVE", r.stdout)

    def test_a_privileged_port_denied_to_the_user_is_tried_with_sudo(self):
        try:
            with open("/proc/sys/net/ipv4/ip_unprivileged_port_start", encoding="utf-8") as f:
                if int(f.read()) <= 80:
                    self.skipTest("this machine lets a user bind port 80")
        except OSError:
            self.skipTest("no ip_unprivileged_port_start")
        r = self.drive(self.PRELUDE + """\
            QID=C1
            listen_start 127.0.0.1 80 tcp; echo "rc=$?"
            stop_listeners
            """)
        self.assertIn("rc=1", r.stdout)
        log = open(os.path.join(self.tmp, "state", "log"), encoding="utf-8").read()
        self.assertIn("is started with sudo", log)
        answers = open(os.path.join(self.tmp, "state", "logs", "answers.tsv"), encoding="utf-8").read()
        self.assertIn("C1\tFAIL\tno listener on 127.0.0.1:80/tcp: permission denied, also as root", answers)


class NetworkOfTest(Driven):
    """ifconfig prints the mask as 0xffffff00; route and others as 255.255.255.0."""

    def test_hex_and_dotted_masks(self):
        r = self.drive("""\
            net_of 192.168.64.1 0xffffff00
            net_of 10.1.2.3 0xffff0000
            net_of 172.16.5.9 255.255.240.0
            net_of 192.168.64.1 '' || echo NONE
            """)
        self.assertEqual(r.stdout.split(), ["192.168.64.0/24", "10.1.0.0/16", "172.16.0.0/20", "NONE"])


class PfRulesSyntaxTest(Driven):
    """What can be told about pf.conf(5) syntax without pfctl: the generated rule files."""

    def rules(self):
        r = self.drive("""\
            STATE=$FAKE/state; mkdir -p "$STATE/pf"
            VIF=bridge100 HADDR=192.168.64.1 VNET=192.168.64.0/24 VMADDR=192.168.64.2
            LAN_IF=en0 LAN_NET=10.0.0.0/24
            pf_rules_vm; pf_rules_build; pf_rules_in_local; cp "$STATE/pf/rules-in" "$STATE/pf/rules-in-local"
            pf_rules_in_network 10.0.0.0/24; pf_rules_boot
            cat "$STATE"/pf/rules-*
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        return [l for l in r.stdout.splitlines() if l.strip() and not l.startswith("#")]

    def test_icmp_codes_are_pf_s_names(self):
        text = "\n".join(self.rules())
        self.assertNotIn("port-unreach", text)
        self.assertIn("return-icmp(port-unr)", text)

    def test_the_address_family_comes_after_the_interface(self):
        # pf.conf(5): action [direction] [log] [quick] [on interface] [af] [proto] hosts
        for line in self.rules():
            self.assertNotRegex(line, r"\binet6?\b.*\bon\b", line)

    def test_translation_comes_before_filtering_in_the_build_rules(self):
        lines = self.rules()
        nat = [i for i, l in enumerate(lines) if l.startswith("nat ")]
        self.assertTrue(nat)
        self.assertIn("nat on en0 inet from 192.168.64.0/24 to any -> (en0)", lines)

    def test_no_rule_has_an_empty_address(self):
        for line in self.rules():
            self.assertNotRegex(line, r"\bfrom\s+to\b|\bfrom\s*$|\bto\s+label\b", line)

    def test_the_lan_listener_is_guarded(self):
        self.assertTrue(any("on en0" in l and "9998" in l and l.startswith("block") for l in self.rules()))


class PfCheckFirstTest(Driven):
    def test_every_rules_file_is_checked_with_pfctl_n_before_it_is_loaded(self):
        conf = os.path.join(self.tmp, "pf.conf")
        with open(conf, "w", encoding="utf-8") as f:
            f.write(MACOS_PF_CONF)
        self.fake("pfctl", 'printf "%s\\n" "$*" >> "$FAKE/pfctl.calls"\n')
        r = self.drive(f"""\
            STATE=$FAKE/state; mkdir -p "$STATE/pf" "$STATE/logs"; LOG_DIR=$STATE/logs
            : > "$LOG_DIR/answers.tsv"; LOG_FILE=$STATE/log; QID=C1; PF_CONF={conf}
            echo 'block drop all' > "$STATE/rules"
            pf_load "$STATE/rules"
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = open(os.path.join(self.tmp, "pfctl.calls"), encoding="utf-8").read().splitlines()
        self.assertRegex(calls[0], r"^-n -f .*pf\.conf\.test$")
        self.assertRegex(calls[1], r"^-a agentbox-hwtest -n -f .*rules$")
        self.assertRegex(calls[2], r"^-f .*pf\.conf\.test$")
        self.assertRegex(calls[3], r"^-a agentbox-hwtest -f .*rules$")

    def test_a_syntax_error_is_reported_as_one_and_nothing_is_loaded(self):
        self.fake("pfctl", """\
            printf "%s\\n" "$*" >> "$FAKE/pfctl.calls"
            case "$*" in *"-n -f"*rules*) echo 'rules:3: syntax error' >&2; exit 1 ;; esac
            """)
        r = self.drive("""\
            STATE=$FAKE/state; mkdir -p "$STATE/pf" "$STATE/logs"; LOG_DIR=$STATE/logs
            : > "$LOG_DIR/answers.tsv"; LOG_FILE=$STATE/log; QID=C1; PF_CONF=/dev/null
            echo 'block drop all' > "$STATE/rules"
            pf_load "$STATE/rules"; echo "rc=$?"
            cat "$LOG_DIR/answers.tsv"
            """)
        self.assertIn("rc=1", r.stdout)
        self.assertRegex(r.stdout, r"C1\tFAIL\t.*syntax.*rules:3: syntax error")
        calls = open(os.path.join(self.tmp, "pfctl.calls"), encoding="utf-8").read()
        self.assertNotRegex(calls, r"(?m)^-a agentbox-hwtest -f ")


class PfBootTest(Driven):
    """C4: the boot-time LaunchDaemon's script loads the anchor as Agent Box would."""

    def test_the_boot_script_enables_pf_loads_the_anchors_and_records_it(self):
        self.fake("pfctl", """\
            printf "%s\\n" "$*" >> "$FAKE/pfctl.calls"
            case "$1" in -E) echo 'pf enabled'; echo 'Token : 777' ;; esac
            """)
        r = self.drive("""\
            STATE=$FAKE/state; mkdir -p "$STATE/pf" "$STATE/bin"
            PFCTL=$FAKE/bin/pfctl
            pf_boot_write
            sh "$STATE/bin/pf-boot.sh"
            cat "$STATE/pf/token-boot"; cat "$STATE/pf/boot.record"
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = open(os.path.join(self.tmp, "pfctl.calls"), encoding="utf-8").read().splitlines()
        self.assertEqual(calls[0], "-E")
        self.assertTrue(calls[1].startswith("-f ") and calls[1].endswith("pf.conf.test"), calls)
        self.assertTrue(calls[2].startswith("-a agentbox-hwtest -f "), calls)
        self.assertTrue(calls[3].startswith("-a com.apple/agentbox-hwtest -f "), calls)
        self.assertIn("777", r.stdout)
        self.assertRegex(r.stdout, r"loaded epoch=\d+")


class CleanupModeTest(Driven):
    """--cleanup gives back what a run that never finished left in pf, pmset and launchd."""

    def setUp(self):
        super().setUp()
        self.fake("pfctl", """\
            printf "%s\\n" "$*" >> "$FAKE/pfctl.calls"
            case "$*" in "-s info") echo 'Status: Enabled' ;; esac
            """)
        self.fake("pmset", 'printf "%s\\n" "$*" >> "$FAKE/pmset.calls"\n')
        self.fake("launchctl", 'printf "%s\\n" "$*" >> "$FAKE/launchctl.calls"\n')
        self.fake("sysadminctl", 'printf "%s\\n" "$*" >> "$FAKE/sysadminctl.calls"\n')
        self.fake("sysctl", 'printf "%s\\n" "$*" >> "$FAKE/sysctl.calls"; [ "$1" != -n ] || echo 1\n')

    def read(self, name):
        path = os.path.join(self.tmp, name)
        return open(path, encoding="utf-8").read() if os.path.exists(path) else ""

    def test_the_token_the_wake_and_the_daemons_are_given_back(self):
        r = self.drive("""\
            STATE=$FAKE/state; mkdir -p "$STATE/logs" "$STATE/pf" "$STATE/launchd" "$FAKE/daemons"
            : > "$STATE/.agentbox-mac-hardware-test"; : > "$STATE/logs/answers.tsv"
            LAUNCHD_DIR=$FAKE/daemons; : > "$FAKE/daemons/com.agentbox.hwtest.pfboot.plist"
            printf '4242\\n' > "$STATE/pf/token"; printf '777\\n' > "$STATE/pf/token-boot"
            printf 'Status: Disabled\\n' > "$STATE/pf/info.original"
            printf '12/19/26 10:00:00\\n' > "$STATE/wake-scheduled"
            printf '0\\n' > "$STATE/fwd.original"
            cleanup_mode
            """)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        pf = self.read("pfctl.calls")
        self.assertIn("-X 4242", pf)
        self.assertIn("-X 777", pf)
        self.assertIn("-a agentbox-hwtest -F all", pf)
        self.assertIn("-d", pf.splitlines())      # it was disabled before the run, and is enabled now
        self.assertIn("schedule cancel wake 12/19/26 10:00:00", self.read("pmset.calls"))
        self.assertIn("bootout system/com.agentbox.hwtest.pfboot", self.read("launchctl.calls"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "state", "pf", "token")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "state", "wake-scheduled")))
        # forwarding was 0 before the run and is 1 now: set back
        self.assertIn("-w net.inet.ip.forwarding=0", self.read("sysctl.calls"))

    def test_the_test_user_is_deleted_keeping_its_home(self):
        # its home is /var/empty: without -keepHome sysadminctl would delete that
        self.fake("id", 'exit 0\n')
        r = self.drive("""\
            STATE=$FAKE/state; mkdir -p "$STATE/logs" "$STATE/launchd"; LOG_FILE=$STATE/log
            : > "$STATE/launchd/user-created"
            launchd_cleanup
            """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-deleteUser agentbox-hwtest -keepHome", self.read("sysadminctl.calls"))


class SignalTest(Driven):
    def setUp(self):
        super().setUp()
        self.fake("launchctl", 'printf "%s\\n" "$*" >> "$FAKE/launchctl.calls"\n')
        self.fake("pfctl", ":\n")

    PRELUDE = """\
        STATE=$FAKE/state; mkdir -p "$STATE/logs" "$STATE/launchd" "$FAKE/daemons"; LOG_DIR=$STATE/logs
        : > "$LOG_DIR/answers.tsv"; LOG_FILE=$STATE/log; LAUNCHD_DIR=$FAKE/daemons
        echo com.agentbox.hwtest.reboot > "$STATE/launchd/labels"
        LAUNCHD_KEEP=1; phase_set after-reboot
        """

    def calls(self):
        path = os.path.join(self.tmp, "launchctl.calls")
        return open(path, encoding="utf-8").read() if os.path.exists(path) else ""

    def test_a_signal_before_the_reboot_removes_the_daemons(self):
        r = self.drive(self.PRELUDE + "on_signal 130\n")
        self.assertEqual(r.returncode, 130)
        self.assertIn("bootout system/com.agentbox.hwtest.reboot", self.calls())
        self.assertEqual(open(os.path.join(self.tmp, "state", "phase")).read().strip(), "interrupted")

    def test_a_signal_once_the_reboot_is_asked_for_keeps_them(self):
        # shutdown's own SIGTERM must not undo the handoff to the second part
        r = self.drive(self.PRELUDE + ': > "$STATE/reboot-requested"\non_signal 143\n')
        self.assertEqual(r.returncode, 143)
        self.assertNotIn("bootout", self.calls())


class SmallChecksTest(Driven):
    def test_validsig_must_name_the_pinned_key(self):
        r = self.drive("""\
            printf '[GNUPG:] GOODSIG 1234 Fedora\\n[GNUPG:] VALIDSIG AAAA 2026-01-01 0 4 0 1 10 01 BBBB\\n' > "$FAKE/s"
            validsig_ok "$FAKE/s" BBBB && echo PRIMARY
            validsig_ok "$FAKE/s" AAAA && echo SIGNING
            validsig_ok "$FAKE/s" CCCC || echo OTHER
            printf '[GNUPG:] GOODSIG 1234 x\\n' > "$FAKE/t"
            validsig_ok "$FAKE/t" BBBB || echo NOVALIDSIG
            """)
        self.assertEqual(r.stdout.split(), ["PRIMARY", "SIGNING", "OTHER", "NOVALIDSIG"])

    def test_filevault_on_blocks_the_self_reboot(self):
        self.fake("fdesetup", 'echo "FileVault is ${FV:-Off}."\n')
        r = self.drive("""\
            export FV=On; filevault_blocks_reboot && echo BLOCKS
            NO_REBOOT=1; filevault_blocks_reboot || echo FINE-NO-REBOOT
            export FV=Off; NO_REBOOT=0; filevault_blocks_reboot || echo FINE-OFF
            """)
        self.assertEqual(r.stdout.split(), ["BLOCKS", "FINE-NO-REBOOT", "FINE-OFF"])


class PrereqTest(Driven):
    def test_it_refuses_a_machine_that_is_not_a_mac_first(self):
        """On Linux (where this test runs) the guard comes before anything else."""
        r = self.drive("prereqs || echo REFUSED\n")
        self.assertIn("runs on macOS only", r.stdout)
        self.assertIn("REFUSED", r.stdout)


if __name__ == "__main__":
    unittest.main()


class ResumeTest(Driven):
    def test_no_sleep_is_kept_across_the_reboot(self):
        state = os.path.join(self.tmp, "state")
        os.mkdir(state)
        open(os.path.join(state, ".agentbox-mac-hardware-test"), "w").close()
        open(os.path.join(state, "no-sleep"), "w").close()
        r = self.drive(f"STATE={state}; NO_SLEEP=0; state_resume; echo NO_SLEEP=$NO_SLEEP\n")
        self.assertIn("NO_SLEEP=1", r.stdout, r.stderr)

    def test_without_the_record_the_sleep_check_stays_on(self):
        state = os.path.join(self.tmp, "state")
        os.mkdir(state)
        open(os.path.join(state, ".agentbox-mac-hardware-test"), "w").close()
        r = self.drive(f"STATE={state}; NO_SLEEP=0; state_resume; echo NO_SLEEP=$NO_SLEEP\n")
        self.assertIn("NO_SLEEP=0", r.stdout, r.stderr)

    def test_the_reboot_records_no_sleep_before_it_goes_on(self):
        with open(SCRIPT, encoding="utf-8") as f:
            text = f.read()
        body = text[text.index("prepare_reboot() {"):]
        body = body[:body.index("\n}\n")]
        self.assertLess(body.index('"$STATE/no-sleep"'), body.index("check_other_pf_change"))


class LiveDiskTest(unittest.TestCase):
    def test_qemu_img_info_on_a_running_vm_s_disk_shares_the_lock(self):
        # a running QEMU holds the write lock; qemu-img info needs -U (--force-share) there
        with open(SCRIPT, encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                if "qemu-img info" in line and "system.qcow2" in line:
                    self.assertIn("-U", line, f"line {n}: {line.strip()}")
