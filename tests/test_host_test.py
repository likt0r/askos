"""The whole-Host check on Ubuntu (deb/host-test.sh, #318, ADR 0031).

It runs only by hand, as root on a throwaway Ubuntu 26.04 VM with nested KVM, so what is
checked here runs anywhere: bash parses it, its help works, without root it refuses before
doing anything, and it names each step the issue lists and the guards that keep it inside one
VM. The docs must say when to run it (docs/releasing.md) and what only it covers
(ARCHITECTURE.md, "What no test covers").

Run from the repo root: python3 -m unittest discover -s tests
"""
import os
import stat
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "deb", "host-test.sh")


def read(*parts):
    with open(os.path.join(REPO, *parts), encoding="utf-8") as f:
        return f.read()


class ScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = read("deb", "host-test.sh")

    def test_it_is_an_executable_bash_script(self):
        self.assertEqual(os.stat(SCRIPT).st_mode & stat.S_IXUSR, stat.S_IXUSR)
        self.assertTrue(self.text.startswith("#!/usr/bin/env bash\n"))
        self.assertIn("set -euo pipefail", self.text)

    def test_bash_parses_it(self):
        r = subprocess.run(["bash", "-n", SCRIPT], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_help_names_the_deb_the_resume_and_the_log(self):
        r = subprocess.run([SCRIPT, "--help"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        for words in ("agentbox_*.deb", "--resume", "/var/lib/agentbox-host-test/host-test.log",
                      "--home-network", "--no-reboot"):
            self.assertIn(words, r.stdout)

    @unittest.skipIf(os.geteuid() == 0, "as root the script goes on to the VM checks")
    def test_without_root_it_refuses_before_changing_anything(self):
        r = subprocess.run([SCRIPT], capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("run it as root", r.stderr)
        self.assertFalse(os.path.exists("/var/lib/agentbox-host-test"))

    def test_it_refuses_anything_but_ubuntu_26_04_on_a_vm_with_kvm(self):
        """It changes the machine it runs on: the guards come before anything else."""
        guards = self.text.index("[ \"$(id -u)\" -eq 0 ]")
        self.assertLess(guards, self.text.index("mkdir -p \"$STATE\""))
        for phrase in ('[ "${ID:-}" = ubuntu ]', 'VERSION_ID:-}" = 26.04', "systemd-detect-virt --vm",
                       "[ -e /dev/kvm ]"):
            self.assertIn(phrase, self.text)

    def test_it_checks_every_step_of_the_issue(self):
        for phrase in ("apt-get -y -q install \"$DEB_FILE\"", "agentbox setup",
                       "ufw --force enable", "agentbox build base", "set-secret",
                       "journalctl --namespace=agentbox", "https://127.0.0.1",
                       "agentbox import", "systemctl reboot", "systemctl poweroff",
                       "libvirt-guests", "agentbox-qemu", "aa-status", "log\\.sock",
                       "ip netns", "nftables.service", "sockets.target"):
            self.assertIn(phrase, self.text)

    def test_each_phase_records_a_result_and_stops_at_the_first_failure(self):
        self.assertIn("fail() {", self.text)
        self.assertIn("set_phase after-reboot", self.text)
        self.assertIn("set_phase after-shutdown", self.text)
        self.assertIn('"$STATE/result"', self.text)
        # a reboot that did not happen is a failure, not the end of a passing run
        self.assertIn('fail "the Host did not reboot', self.text)
        self.assertIn('fail "the Host did not power off', self.text)


class DocsTest(unittest.TestCase):
    def test_releasing_says_when_and_how_to_run_it(self):
        text = " ".join(read("docs", "releasing.md").split())
        self.assertIn("deb/host-test.sh", text)
        self.assertIn("before each Release that changes the Host", text)
        self.assertIn("fresh Ubuntu 26.04", text)
        self.assertIn("host-test.log", text)

    def test_architecture_names_what_only_this_check_covers(self):
        text = read("ARCHITECTURE.md")
        heading = text.index("### What no test covers")
        section = text[heading:]
        following = section.find("\n## ")
        if following >= 0:
            section = section[:following]
        self.assertIn("deb/host-test.sh", section)
        self.assertIn("only check", section)
