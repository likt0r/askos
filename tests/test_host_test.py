"""The whole-Host check on Ubuntu (deb/host-test.sh, #318, ADR 0031).

It runs only by hand, as root on a throwaway Ubuntu 26.04 VM with nested KVM. What is checked
here runs anywhere: bash parses it, its help works, without root it refuses before doing
anything, and the docs say when to run it (docs/releasing.md) and what only it covers
(ARCHITECTURE.md, "What no test covers"). Its checks themselves are driven here too: the script
only defines its functions when sourced, so each test sources it in bash with fake programs of
its own first on PATH and calls one function, to show that a check fails when what it checks
is missing, and passes when it is there.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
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
        self.assertIn("set -Eeuo pipefail", self.text)

    def test_bash_parses_it(self):
        r = subprocess.run(["bash", "-n", SCRIPT], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_pipe_into_grep_q_under_pipefail(self):
        # The script runs with pipefail: `producer | grep -q` fails when grep exits on its
        # first match and the producer then dies of SIGPIPE, which read a present AppArmor
        # rule as missing on Ubuntu 26.04. Inside a `bash -c` string pipefail is off.
        with open(SCRIPT) as f:
            lines = [(n, l) for n, l in enumerate(f, 1)
                     if "| grep -q" in l.replace("|grep", "| grep") and "bash -c" not in l]
        self.assertEqual(lines, [])

    def test_help_names_the_deb_the_resume_and_the_log(self):
        r = subprocess.run([SCRIPT, "--help"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        for words in ("agentbox_*.deb", "--resume", "/var/lib/agentbox-host-test/host-test.log",
                      "--home-network", "--no-reboot", "INCOMPLETE", "tmux"):
            self.assertIn(words, r.stdout)

    @unittest.skipIf(os.geteuid() == 0, "as root the script goes on to the VM checks")
    def test_without_root_it_refuses_before_changing_anything(self):
        r = subprocess.run([SCRIPT], capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("run it as root", r.stderr)
        self.assertFalse(os.path.exists("/var/lib/agentbox-host-test"))

    def test_it_refuses_anything_but_a_fresh_ubuntu_26_04_vm_with_kvm_first(self):
        """It changes the machine it runs on: the guards come before the state directory."""
        main = self.text[self.text.index("\nmain() {"):]
        self.assertLess(main.index("guards"), main.index("check_state_dir"))
        self.assertLess(main.index('"$HOST_JSON"'), main.index("check_state_dir"))
        self.assertLess(main.index("--throwaway-vm"), main.index("check_state_dir"))

    def test_it_checks_every_step_of_the_issue(self):
        for phrase in ("apt-get -y -q install \"$DEB_FILE\"", "agentbox setup",
                       "ufw --force enable", "agentbox build base", "set-secret",
                       "journalctl --namespace=agentbox", "https://127.0.0.1",
                       "agentbox import", "systemctl reboot", "systemctl poweroff",
                       "libvirt-guests", "agentbox-qemu", "aa-status", "log\\.sock",
                       "ip netns", "nftables.service", "sockets.target"):
            self.assertIn(phrase, self.text)

    def test_a_reboot_that_did_not_happen_is_a_failure(self):
        self.assertIn('fail "the Host did not reboot', self.text)
        self.assertIn('fail "the Host did not power off', self.text)


class Driven(unittest.TestCase):
    """Sources the script with fake programs first on PATH and runs a bash body."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="host-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        os.mkdir(self.bin)
        self.state = os.path.join(self.tmp, "state")
        os.mkdir(self.state, 0o700)
        open(os.path.join(self.state, ".agentbox-host-test"), "w").close()
        self.fake("sleep", "exit 0")

    def fake(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\n" + textwrap.dedent(body))
        os.chmod(path, 0o755)

    def drive(self, body, env=None, setup=True):
        prelude = f"source {SCRIPT}\n"
        if setup:
            prelude += textwrap.dedent(f"""\
                STATE={self.state}
                LOG=$STATE/host-test.log
                : > "$LOG"
                : > "$STATE/steps"
                RUNID=abc123
                OWNER=owner
                """)
        full_env = {**os.environ, "PATH": self.bin + os.pathsep + os.environ["PATH"],
                    "FAKE": self.tmp, **(env or {})}
        full_env.pop("SSH_CONNECTION", None)
        return subprocess.run(["bash", "-c", prelude + textwrap.dedent(body)], capture_output=True,
                              text=True, timeout=120, env=full_env, cwd=self.tmp)

    def file(self, *parts):
        path = os.path.join(self.state, *parts)
        if not os.path.exists(path):
            return ""
        with open(path, encoding="utf-8") as f:
            return f.read()

    def assertFailed(self, r, words):
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("host-test: FAIL:", r.stderr)
        self.assertIn(words, r.stderr)

    def assertPassed(self, r):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("RESULT=ok", r.stdout)


def images(running=None, builds=(), current=None):
    return json.dumps({"images": [{"name": "base", "running": running, "builds": list(builds),
                                   "current": current}]})


class BaseBuildTest(Driven):
    """wait_for_base_build: a finished Build ends the wait, a failed or vanished one fails."""

    def sequence(self, answers, active="active"):
        for i, answer in enumerate(answers):
            with open(os.path.join(self.tmp, f"images-{i}"), "w") as f:
                f.write(answer)
        self.fake("agentbox", """\
            n=$(cat "$FAKE/n" 2>/dev/null || echo 0)
            last=$(ls "$FAKE"/images-* | wc -l)
            [ "$n" -lt "$last" ] || n=$((last - 1))
            cat "$FAKE/images-$n"
            echo $((n + 1)) > "$FAKE/n"
            """)
        self.fake("systemctl", f"""\
            case $1 in
                is-failed) exit 1 ;;
                is-active) echo {active}; [ {active} = active ] ;;
            esac
            """)
        self.fake("virsh", "echo agentbox-buildvm-base-b1-build\n")
        self.fake("journalctl", "echo 'the build journal'\n")

    BODY = """\
        collect_apparmor_evidence() { echo "evidence of $1"; }
        POLL=0
        wait_for_base_build none
        echo RESULT=ok
        """

    def test_a_finished_build_ends_the_wait(self):
        """A null `running` once the Build is done: the wait ends with it current."""
        self.sequence([images(running={"build": "b1"}, builds=[{"build": "b1", "status": "running"}]),
                       images(running={"build": "b1"}, builds=[{"build": "b1", "status": "running"}]),
                       images(builds=[{"build": "b1", "status": "ok"}], current="b1")])
        r = self.drive(self.BODY)
        self.assertPassed(r)
        self.assertIn("poll: running=none newest=b1 status=ok current=b1", r.stdout)
        self.assertIn("ok: the new Base Build is current", r.stdout)
        self.assertEqual(self.file("seen-build-vms"), "agentbox-buildvm-base-b1-build\n")

    def test_a_finished_build_that_is_not_current_fails(self):
        self.sequence([images(builds=[{"build": "b1", "status": "ok"}], current="b0")])
        self.assertFailed(self.drive(self.BODY), "the new Base Build is current: expected 'b1', got 'b0'")

    def test_a_failed_build_fails_with_its_journal(self):
        self.sequence([images(builds=[{"build": "b1", "status": "failed"}])])
        r = self.drive(self.BODY)
        self.assertFailed(r, "the Base Build b1 is failed")
        self.assertIn("the build journal", r.stdout)

    def test_a_build_recorded_as_running_without_its_unit_fails(self):
        self.sequence([images(running={"build": "b1"}, builds=[{"build": "b1", "status": "running"}])],
                      active="inactive")
        self.assertFailed(self.drive(self.BODY), "still recorded as running")

    def test_images_failing_fails(self):
        self.fake("agentbox", "exit 4\n")
        self.fake("systemctl", "[ \"$1\" = is-failed ] && exit 1; echo active\n")
        self.assertFailed(self.drive(self.BODY), "agentbox images --json failed (exit 4)")


class BuildRecordTest(Driven):
    """After the wait: the record says build VMs, and none is left (or virsh cannot tell)."""

    def setUp(self):
        super().setUp()
        self.fake("df", "echo header; echo 'dev 1 1 999999999999 1% /'\n")
        self.fake("journalctl", "[ \"$1\" = -k ] && echo 'aboxbuild: port 1(vnet0) entered forwarding state'; exit 0\n")
        self.fake("agentbox", f"""\
            [ "$1" = build ] && exit 0
            cat "$FAKE/images"
            """)

    BODY = """\
        record_apparmor_setup() { :; }
        wait_for_base_build() { echo "seen" ; echo agentbox-buildvm-base-b1-build > "$STATE/seen-build-vms"; }
        base_build_state_into() { printf -v "$1" 'none none none none'; }
        kernel_denials_into() { printf -v "$1" '%s' ""; }
        echo 'summary: agentbox-buildvm-base-b1-build confined=yes rule=yes' > "$STATE/apparmor-evidence.txt"
        step_build_base
        echo RESULT=ok
        """

    def images(self, build_vm):
        with open(os.path.join(self.tmp, "images"), "w") as f:
            f.write(images(builds=[{"build": "b1", "status": "ok", "build_vm": build_vm}], current="b1"))

    def test_a_build_in_build_vms_with_none_left_passes(self):
        self.images(True)
        self.fake("virsh", "echo agentbox-other\n")
        self.assertPassed(self.drive(self.BODY))

    def test_a_build_on_the_host_fails(self):
        """build_vm is the Setting, a boolean: False is not 'a build VM's name'."""
        self.images(False)
        self.fake("virsh", "exit 0\n")
        self.assertFailed(self.drive(self.BODY), "its build_vm Setting): expected 'True', got 'False'")

    def test_a_build_vm_left_over_fails(self):
        self.images(True)
        self.fake("virsh", "echo agentbox-buildvm-base-b1-disk\n")
        self.assertFailed(self.drive(self.BODY), "a build VM is still defined after the Build")

    def test_virsh_failing_is_no_proof_that_none_is_left(self):
        self.images(True)
        self.fake("virsh", "echo 'cannot connect' >&2; exit 1\n")
        self.assertFailed(self.drive(self.BODY), "the command failed (exit 1): virsh list --all --name")

    def test_an_unconfined_build_vm_fails(self):
        self.images(True)
        self.fake("virsh", "exit 0\n")
        body = self.BODY.replace("confined=yes rule=yes", "confined=no rule=yes")
        self.assertFailed(self.drive(body), "QEMU was confined by its own libvirt profile")

    def test_a_denied_virtiofs_socket_fails(self):
        self.images(True)
        self.fake("virsh", "exit 0\n")
        body = self.BODY.replace(
            "printf -v \"$1\" '%s' \"\";",
            "printf -v \"$1\" '%s' 'apparmor=\"DENIED\" name=\"/run/agentbox/build-vm/x/virtiofs.sock\"';")
        self.assertFailed(self.drive(body), "AppArmor denied no build VM its virtiofsd socket")


class HostWarningsTest(Driven):
    BODY = """\
        host_warnings_into w
        echo "WARNINGS=[$w]"
        echo RESULT=ok
        """

    def test_a_failing_status_is_no_empty_warning_list(self):
        self.fake("agentbox", "exit 3\n")
        self.assertFailed(self.drive(self.BODY), "agentbox status --json failed (exit 3)")

    def test_output_that_is_no_json_fails(self):
        self.fake("agentbox", "echo 'Traceback'\n")
        self.assertFailed(self.drive(self.BODY), "did not give the expected JSON")

    def test_the_codes_are_read(self):
        self.fake("agentbox", """echo '{"vm": {"state": "running"}, "host_warnings": [{"code": "host_firewall_not_told", "message": "m"}]}'\n""")
        r = self.drive(self.BODY)
        self.assertPassed(r)
        self.assertIn("WARNINGS=[host_firewall_not_told: m]", r.stdout)

    def test_no_warnings_is_an_empty_list(self):
        self.fake("agentbox", """echo '{"vm": {"state": "running"}}'\n""")
        r = self.drive(self.BODY)
        self.assertPassed(r)
        self.assertIn("WARNINGS=[]", r.stdout)


class StateDirTest(Driven):
    """--state never changes the mode of a directory this script did not make."""

    def check(self, path, resume=0):
        return self.drive(f"STATE={path}\nRESUME={resume}\ncheck_state_dir\necho RESULT=ok\n", setup=False)

    def test_a_new_path_is_made_0711_with_the_marker(self):
        path = os.path.join(self.tmp, "newstate")
        self.assertPassed(self.check(path))
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o711)
        self.assertTrue(os.path.exists(os.path.join(path, ".agentbox-host-test")))

    def test_an_earlier_state_directory_is_taken(self):
        self.assertPassed(self.check(self.state))

    def test_an_existing_directory_of_someone_else_is_refused_untouched(self):
        other = os.path.join(self.tmp, "shared")
        os.mkdir(other)
        os.chmod(other, 0o1777)
        r = self.check(other)
        self.assertFailed(r, "is no state directory of this script")
        self.assertEqual(stat.S_IMODE(os.stat(other).st_mode), 0o1777)

    def test_paths_a_unit_cannot_hold_are_refused(self):
        for path in ("relative/state", self.tmp + "/with space", self.tmp + "/a/../b", "/", self.tmp + "//x"):
            with self.subTest(path=path):
                self.assertEqual(self.check(f"'{path}'").returncode, 1)

    def test_a_symlink_to_a_state_directory_is_refused(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.state, link)
        self.assertFailed(self.check(link), "is no state directory of this script")

    def test_a_missing_or_symlinked_parent_is_refused(self):
        self.assertFailed(self.check(os.path.join(self.tmp, "missing", "state")), "must exist")
        os.symlink(self.tmp, os.path.join(self.tmp, "via"))
        self.assertFailed(self.check(os.path.join(self.tmp, "via", "state")), "hold no symlink")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "state", "state")))

    def test_agentbox_own_directories_are_refused(self):
        self.assertFailed(self.check("/var/lib/agentbox/test"), "not inside Agent Box's own directories")

    def test_resume_needs_the_directory(self):
        self.assertFailed(self.check(os.path.join(self.tmp, "gone"), resume=1), "no")


class GuardsTest(Driven):
    """main refuses anything but a confirmed throwaway Ubuntu 26.04 VM with KVM, before it
    makes the state directory."""

    def setUp(self):
        super().setUp()
        self.fake("id", '[ "$1" = -u ] && echo 0 || /usr/bin/id "$@"\n')
        self.fake("systemd-detect-virt", '[ "${FAKE_VIRT:-kvm}" = none ] && { echo none; exit 1; }; echo kvm\n')
        self.osr = os.path.join(self.tmp, "os-release")
        self.kvm = os.path.join(self.tmp, "kvm")
        open(self.kvm, "w").close()
        self.deb = os.path.join(self.tmp, "agentbox_1.0.0_amd64.deb")
        open(self.deb, "w").close()
        self.new_state = os.path.join(self.tmp, "run-state")

    def main(self, os_id="ubuntu", version="26.04", *args, env=None):
        with open(self.osr, "w") as f:
            f.write(f'ID={os_id}\nVERSION_ID="{version}"\nPRETTY_NAME="{os_id} {version}"\n')
        argv = " ".join(args)
        return self.drive(f"""\
            OS_RELEASE={self.osr}; KVM_DEV={self.kvm}; SYSTEMD_RUN={self.tmp}; HOST_JSON={self.tmp}/no-host.json
            main --state {self.new_state} {argv}
            """, env=env, setup=False)

    def assertRefusedUntouched(self, r, words):
        self.assertFailed(r, words)
        self.assertFalse(os.path.exists(self.new_state))

    def test_another_os_is_refused(self):
        self.assertRefusedUntouched(self.main("fedora", "44", "--throwaway-vm", self.deb), "Ubuntu 26.04 LTS only")
        self.assertRefusedUntouched(self.main("ubuntu", "24.04", "--throwaway-vm", self.deb), "Ubuntu 26.04 LTS only")

    def test_a_machine_that_is_no_vm_is_refused(self):
        self.assertRefusedUntouched(self.main("ubuntu", "26.04", "--throwaway-vm", self.deb, env={"FAKE_VIRT": "none"}),
                                    "not a VM")

    def test_no_kvm_is_refused(self):
        os.unlink(self.kvm)
        self.assertRefusedUntouched(self.main("ubuntu", "26.04", "--throwaway-vm", self.deb), "nested KVM")

    def test_a_run_without_the_throwaway_confirmation_is_refused(self):
        self.assertRefusedUntouched(self.main("ubuntu", "26.04", self.deb), "give --throwaway-vm")

    def test_a_missing_deb_is_refused(self):
        self.assertRefusedUntouched(self.main("ubuntu", "26.04", "--throwaway-vm", self.deb + ".gone"), "no such file")

    def test_a_home_network_on_the_vm_own_route_is_refused(self):
        self.fake("ip", 'echo "192.0.2.0/24 dev enp1s0 proto kernel scope link src 192.0.2.5"\n')
        self.assertRefusedUntouched(self.main("ubuntu", "26.04", "--throwaway-vm", self.deb),
                                    "overlaps this VM's route 192.0.2.0/24")


class InputsTest(Driven):
    def setUp(self):
        super().setUp()
        self.fake("ip", 'echo "default via 10.0.2.2 dev enp1s0"; echo "10.0.2.0/24 dev enp1s0 scope link"\n')

    def check(self, net="192.0.2.0/24", bind="192.0.2.10", direct="1.1.1.1"):
        return self.drive(f"HOME_NETWORK={net}; BIND={bind}; DIRECT_IP={direct}\ncheck_inputs\necho RESULT=ok\n")

    def test_the_defaults_pass(self):
        self.assertPassed(self.check())

    def test_bad_inputs_are_refused(self):
        for kwargs, words in (({"net": "192.0.2.0/30"}, "at most a /27"),
                              ({"bind": "192.0.3.10"}, "a host address in 192.0.2.0/24"),
                              ({"bind": "192.0.2.20"}, "not its .20"),
                              ({"direct": "10.0.0.1"}, "a public address"),
                              ({"net": "10.77.5.0/24", "bind": "10.77.5.10"}, "Agent Box's VM and build networks"),
                              ({"net": "10.0.2.0/24", "bind": "10.0.2.10"}, "overlaps this VM's route"),
                              ({"net": "not-a-net"}, "--home-network, --bind or --direct-ip")):
            with self.subTest(**kwargs):
                self.assertFailed(self.check(**kwargs), words)


class OnExitTest(Driven):
    """A run that ends early leaves no resume, no namespaces of its own, and ufw on."""

    def setUp(self):
        super().setUp()
        self.fake("systemctl", 'echo "systemctl $*" >> "$FAKE/calls"\n')
        self.fake("ufw", 'echo "ufw $*" >> "$FAKE/calls"\n')
        self.fake("ip", 'echo "ip $*" >> "$FAKE/calls"\n')

    def calls(self):
        path = os.path.join(self.tmp, "calls")
        return open(path).read() if os.path.exists(path) else ""

    PRELUDE = """\
        UNIT_DIR=$FAKE; SELF=$STATE/host-test.sh
        trap 'on_exit $?' EXIT
        write_resume_unit
        set_phase after-reboot
        """

    def test_a_failure_removes_the_resume_unit_and_the_phase(self):
        r = self.drive(self.PRELUDE + 'echo hthome-abc123 > "$STATE/netns-made"\nfail "the Host did not reboot"\n')
        self.assertFailed(r, "the Host did not reboot")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "agentbox-host-test-resume.service")))
        self.assertFalse(os.path.exists(os.path.join(self.state, "phase")))
        self.assertIn("systemctl disable agentbox-host-test-resume.service", self.calls())
        self.assertIn("ip netns del hthome-abc123", self.calls())

    def test_a_reboot_on_its_way_keeps_them(self):
        r = self.drive(self.PRELUDE + "STOPPING_FOR=reboot\nexit 143\n")
        self.assertEqual(r.returncode, 143, r.stdout + r.stderr)
        self.assertIn("the run stops here for the reboot", r.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "agentbox-host-test-resume.service")))
        self.assertTrue(os.path.exists(os.path.join(self.state, "phase")))

    def test_a_failed_reboot_request_is_a_failure(self):
        self.fake("systemctl", '[ "$1" = reboot ] && exit 1; echo "systemctl $*" >> "$FAKE/calls"\n')
        self.fake("agentbox", 'exit 0\n')
        r = self.drive("UNIT_DIR=$FAKE; SELF=$STATE/host-test.sh\ntrap 'on_exit $?' EXIT\n"
                       "vm_runs_unsaved() { :; }\nstep_reboot\n")
        self.assertFailed(r, "systemctl reboot --no-block failed")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "agentbox-host-test-resume.service")))

    def test_ufw_turned_off_by_the_run_is_turned_on_again(self):
        r = self.drive("trap 'on_exit $?' EXIT\nUFW_OFF_BY_US=1\nfail 'broke while ufw was off'\n")
        self.assertFailed(r, "broke while ufw was off")
        self.assertIn("ufw --force enable", self.calls())


class UfwActiveTest(Driven):
    def test_ssh_is_allowed_before_ufw_is_enabled(self):
        self.fake("ufw", """\
            echo "ufw $*" >> "$FAKE/calls"
            case $1 in
                --force) [ "$2" = enable ] && touch "$FAKE/ufw-on" ;;
                status) if [ -f "$FAKE/ufw-on" ]; then echo 'Status: active'; echo 'on aboxbuild # Agent Box VM ports'; else echo 'Status: inactive'; fi ;;
            esac
            """)
        self.fake("systemctl", '[ "$*" = "show -p Listen --value ssh.socket" ] && echo "[::]:22 (Stream)"; exit 0\n')
        self.fake("sshd", "exit 1\n")
        self.fake("ss", "exit 0\n")
        self.fake("agentbox", """[ "$1" = status ] && echo '{}'; exit 0\n""")
        r = self.drive("step_setup_ufw_active\necho RESULT=ok\n")
        self.assertPassed(r)
        calls = open(os.path.join(self.tmp, "calls")).read().splitlines()
        self.assertLess(calls.index("ufw allow 22/tcp comment agentbox host-test: SSH into this VM"),
                        calls.index("ufw --force enable"))


class ExpectExitTest(Driven):
    def test_only_the_named_exit_codes_pass(self):
        self.assertPassed(self.drive("expect_exit 'a timeout' 7,28 bash -c 'exit 28'\necho RESULT=ok\n"))
        self.assertFailed(self.drive("expect_exit 'a refusal' 7 bash -c 'exit 6'\n"), "exit 6, expected 7")
        self.assertFailed(self.drive("expect_exit 'a refusal' 7 true\n"), "exit 0, expected 7")


class VmSecretTest(Driven):
    """The secret arrives, and its value is never written to the log or the terminal."""

    def setUp(self):
        super().setUp()
        self.fake("agentbox", """\
            case $1 in
                set-secret) cat > "$FAKE/secret-set" ;;
                restart) ;;
                env) cat "$FAKE/env-output" 2>/dev/null || echo 'HOST_TEST_SECRET (secret, its value is not shown)' ;;
            esac
            """)
        # ssh runs the command here, with the secret as the VM's login shell would have it
        self.fake("ssh", """\
            HOST_TEST_SECRET=$(cat "$FAKE/${FAKE_SECRET_FILE:-secret-set}" 2>/dev/null | tr -d '\\n') \\
                exec bash -c "${@: -1}"
            """)

    BODY = """\
        VM=v; ssh_port=2201; SSH_OPTS=()
        check_vm_secret
        echo RESULT=ok
        """

    def secret(self):
        with open(os.path.join(self.tmp, "secret-set")) as f:
            return f.read().strip()

    def test_it_arrives_and_is_never_shown(self):
        r = self.drive(self.BODY)
        self.assertPassed(r)
        self.assertIn("ok: the VM secret arrives in a login shell", r.stdout)
        secret = self.secret()
        self.assertEqual(len(secret), 32)
        self.assertNotIn(secret, r.stdout + r.stderr + self.file("host-test.log"))
        self.assertFalse(os.path.exists(os.path.join(self.state, "secret")))

    def test_a_secret_that_did_not_arrive_fails(self):
        with open(os.path.join(self.tmp, "other"), "w") as f:
            f.write("something else")
        r = self.drive(self.BODY, env={"FAKE_SECRET_FILE": "other"})
        self.assertFailed(r, "the VM secret arrives in a login shell (its sha256)")

    def test_env_showing_the_value_fails_without_logging_it(self):
        self.fake("agentbox", """\
            case $1 in
                set-secret) cat > "$FAKE/secret-set" ;;
                env) echo "HOST_TEST_SECRET=$(cat "$FAKE/secret-set")" ;;
            esac
            """)
        r = self.drive(self.BODY)
        self.assertFailed(r, "agentbox env shows the secret's value")
        self.assertNotIn(self.secret(), r.stdout + r.stderr)


class VmCaptureTest(Driven):
    def test_a_command_failing_in_the_vm_fails(self):
        """The end marker comes after the command: its exit code must still come back."""
        self.fake("ssh", 'exec bash -c "${@: -1}"\n')
        r = self.drive("VM=v; ssh_port=1; SSH_OPTS=()\nvm_capture x 'echo partial; false'\n")
        self.assertFailed(r, "the command in v failed (exit 1)")
        r = self.drive("VM=v; ssh_port=1; SSH_OPTS=()\nvm_capture x 'echo fine'\necho \"RESULT=ok [$x]\"\n")
        self.assertPassed(r)
        self.assertIn("RESULT=ok [fine]", r.stdout)


class QemuGroupTest(Driven):
    def group(self, passwd):
        self.fake("getent", f"""\
            case $1 in
                group) echo 'agentbox-qemu:x:990:libvirt-qemu' ;;
                passwd) printf '%s\\n' {passwd} ;;
            esac
            """)

    def test_libvirt_qemu_alone_passes(self):
        self.group("'root:x:0:0::/root:/bin/sh' 'libvirt-qemu:x:64055:108::/:/bin/false'")
        self.assertPassed(self.drive("check_qemu_group_members\necho RESULT=ok\n"))

    def test_a_user_with_it_as_primary_group_fails(self):
        self.group("'libvirt-qemu:x:64055:108::/:/bin/false' 'intruder:x:1001:990::/home/i:/bin/sh'")
        self.assertFailed(self.drive("check_qemu_group_members\n"), "got 'intruder'")


class KeepSshOpenTest(Driven):
    def test_the_ssh_socket_port_is_allowed_without_ssh_connection(self):
        """sudo drops SSH_CONNECTION: the port comes from ssh.socket and sshd -T."""
        self.fake("systemctl", """\
            case "$*" in
                "show -p Listen --value ssh.socket") echo '[::]:2222 (Stream)' ;;
                "is-active --quiet ssh.service") exit 3 ;;
                "is-active --quiet ssh.socket") exit 0 ;;
            esac
            """)
        self.fake("sshd", "echo 'port 2222'\n")
        self.fake("ss", "exit 0\n")
        self.fake("ufw", 'echo "$*" >> "$FAKE/ufw-calls"\n')
        self.assertPassed(self.drive("keep_ssh_open\necho RESULT=ok\n"))
        with open(os.path.join(self.tmp, "ufw-calls")) as f:
            self.assertEqual(f.read(), "allow 2222/tcp comment agentbox host-test: SSH into this VM\n")

    def test_no_ssh_server_allows_nothing(self):
        self.fake("systemctl", "exit 3\n")
        self.fake("sshd", "exit 1\n")
        self.fake("ss", "exit 0\n")
        self.fake("ufw", 'echo "$*" >> "$FAKE/ufw-calls"\n')
        r = self.drive("keep_ssh_open\necho RESULT=ok\n")
        self.assertPassed(r)
        self.assertIn("no SSH server listens", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "ufw-calls")))


class ListenersTest(Driven):
    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.tmp, "proc", "42"))
        with open(os.path.join(self.tmp, "proc", "42", "cgroup"), "w") as f:
            f.write("0::/system.slice/agentbox-web.service\n")
        os.makedirs(os.path.join(self.tmp, "proc", "43"))
        with open(os.path.join(self.tmp, "proc", "43", "cgroup"), "w") as f:
            f.write("0::/system.slice/other.service\n")

    def ss(self, *lines):
        self.fake("ss", "".join(f"echo '{line}'\n" for line in lines))
        return self.drive(f"PROC={self.tmp}/proc\ncheck_listeners 8800 127.0.0.1\necho RESULT=ok\n")

    def test_agentbox_web_on_loopback_only_passes(self):
        self.assertPassed(self.ss('LISTEN 0 5 127.0.0.1:8800 0.0.0.0:* users:(("agentbox-web",pid=42,fd=3))'))

    def test_a_second_listener_on_another_address_fails(self):
        r = self.ss('LISTEN 0 5 127.0.0.1:8800 0.0.0.0:* users:(("agentbox-web",pid=42,fd=3))',
                    'LISTEN 0 5 0.0.0.0:8800 0.0.0.0:* users:(("agentbox-web",pid=42,fd=4))')
        self.assertFailed(r, "TCP 8800 listens on 0.0.0.0:8800")

    def test_another_program_on_the_port_fails(self):
        r = self.ss('LISTEN 0 5 127.0.0.1:8800 0.0.0.0:* users:(("python3",pid=43,fd=3))')
        self.assertFailed(r, "is not agentbox-web.service")

    def test_nothing_listening_fails(self):
        self.assertFailed(self.ss(), "nothing listens on TCP 8800")


class NftTableTest(Driven):
    """The kernel's table against what its file loads, in a namespace of its own."""

    def setUp(self):
        super().setUp()
        self.fake("ip", """\
            if [ "$1 $2" = "netns exec" ]; then ns=$3; shift 3; FAKE_NS=$ns exec "$@"; fi
            echo "ip $*" >> "$FAKE/ip-calls"
            """)
        # in a namespace, nft -f keeps the file and lists it without its first two lines (the
        # create-then-delete prelude); outside, it lists the "kernel" file
        self.fake("nft", """\
            if [ -n "${FAKE_NS:-}" ]; then
                [ "$1" = -f ] && { cp "$2" "$FAKE/loaded"; exit 0; }
                tail -n +3 "$FAKE/loaded"; exit 0
            fi
            [ -f "$FAKE/kernel" ] || { echo "Error: No such file or directory" >&2; exit 1; }
            cat "$FAKE/kernel"
            """)
        self.rules = os.path.join(self.tmp, "ports.nft")
        with open(self.rules, "w") as f:
            f.write("table inet t\ndelete table inet t\ntable inet t {\n  chain input {\n  }\n}\n")

    def kernel(self, text):
        with open(os.path.join(self.tmp, "kernel"), "w") as f:
            f.write(text)

    def body(self):
        return f"nft_table_matches_file 'the table' t {self.rules}\necho RESULT=ok\n"

    def test_the_same_table_passes_and_the_namespace_goes(self):
        self.kernel("table inet t {\n  chain input {\n  }\n}\n")
        self.assertPassed(self.drive(self.body()))
        with open(os.path.join(self.tmp, "ip-calls")) as f:
            calls = f.read()
        self.assertIn("ip netns add hostcmp-abc123", calls)
        self.assertIn("ip netns del hostcmp-abc123", calls)

    def test_an_empty_table_fails_with_the_difference(self):
        self.kernel("table inet t {\n}\n")
        r = self.drive(self.body())
        self.assertFailed(r, "the kernel's inet t is not what")
        self.assertIn("the difference (file, then kernel)", r.stdout)

    def test_a_missing_table_fails(self):
        self.assertFailed(self.drive(self.body()), "inet t is not loaded in the kernel")


class NetnsTest(Driven):
    def setUp(self):
        super().setUp()
        self.fake("ip", """\
            echo "ip $*" >> "$FAKE/ip-calls"
            [ "$1 $2" = "netns list" ] && echo 'hthome-abc123 (id: 0)'
            exit 0
            """)

    def calls(self):
        path = os.path.join(self.tmp, "ip-calls")
        return open(path).read() if os.path.exists(path) else ""

    def test_a_namespace_that_exists_is_refused_and_left_alone(self):
        r = self.drive("make_netns hthome-abc123\n")
        self.assertFailed(r, "exists already")
        self.assertNotIn("netns del", self.calls())
        self.assertNotIn("netns add", self.calls())

    def test_cleanup_removes_only_what_this_run_made(self):
        r = self.drive("make_netns htout-abc123\nnetns_cleanup\necho RESULT=ok\n")
        self.assertPassed(r)
        self.assertIn("ip netns add htout-abc123", self.calls())
        self.assertIn("ip netns del htout-abc123", self.calls())
        self.assertNotIn("del hthome-abc123", self.calls())

    def test_its_names_are_no_vm_bridge(self):
        r = self.drive("netns_names\necho \"$LINK_HOME $LINK_OUT $NS_HOME $NS_OUT\"\n")
        for name in r.stdout.split():
            self.assertFalse(name.startswith("abox"), name)
            self.assertLessEqual(len(name) + 1, 15, name)


class GuestsJournalTest(Driven):
    SCOPE_ENDED = ("machine-qemu\\x2d4\\x2dagentbox\\x2dv.scope: Deactivated successfully.\n"
                   "Stopped machine-qemu\\x2d4\\x2dagentbox\\x2dv.scope - Virtual Machine qemu-4-agentbox-v.")

    def judge(self, text, scope=""):
        return self.drive(f"judge_guests_journal agentbox-v {json.dumps(text)} {json.dumps(scope)}\necho RESULT=ok\n")

    def test_a_completed_shutdown_passes(self):
        self.assertPassed(self.judge("Starting shutdown on guest: agentbox-v\n"
                                     "Shutdown of guest agentbox-v complete."))

    def test_a_suspend_fails(self):
        self.assertFailed(self.judge("Suspending agentbox-v: done"), "saved agentbox-v instead of shutting it down")

    def test_a_timeout_fails(self):
        self.assertFailed(self.judge("Starting shutdown on guest: agentbox-v\nTimeout expired while shutting down domains"),
                          "a timeout, a failure or a forced stop")

    def test_nothing_fails(self):
        self.assertFailed(self.judge(""), "libvirt-guests logged nothing")

    def test_a_shutdown_that_never_completed_fails(self):
        self.assertFailed(self.judge("Starting shutdown on guest: agentbox-v"), "no completed shutdown of agentbox-v")

    def test_a_started_shutdown_whose_qemu_ended_by_itself_passes(self):
        """Ubuntu 26.04: libvirtd stops beside libvirt-guests, which then logs no 'complete'."""
        r = self.judge("Starting shutdown on guest: agentbox-v\nWaiting for 1 guests to shut down, 120 seconds left",
                       self.SCOPE_ENDED)
        self.assertPassed(r)
        self.assertIn("QEMU ended by itself", r.stdout)

    def test_a_scope_systemd_killed_fails(self):
        scope = "machine-qemu\\x2d4\\x2dagentbox\\x2dv.scope: Killing process 9 (qemu-system-x86) with signal SIGKILL.\n" \
                + self.SCOPE_ENDED
        self.assertFailed(self.judge("Starting shutdown on guest: agentbox-v", scope), "no completed shutdown of agentbox-v")

    def test_a_domain_named_with_kill_still_passes(self):
        scope = self.SCOPE_ENDED.replace("agentbox\\x2dv", "agentbox\\x2dkill\\x2dfailed")
        r = self.drive(f"judge_guests_journal agentbox-kill-failed "
                       f"{json.dumps('Starting shutdown on guest: agentbox-kill-failed')} {json.dumps(scope)}\n"
                       "echo RESULT=ok\n")
        self.assertPassed(r)

    def test_a_scope_that_ended_without_a_started_shutdown_fails(self):
        self.assertFailed(self.judge("Running guests on default URI:\nagentbox-v", self.SCOPE_ENDED),
                          "no completed shutdown of agentbox-v")


class ShutDownCleanlyTest(Driven):
    def test_a_paused_vm_after_the_boot_fails(self):
        """A managed save shows as paused: that is no clean shutdown."""
        self.fake("agentbox", """echo '{"v": {"state": "paused"}}'\n""")
        r = self.drive("VM=v\nvm_shut_down_cleanly reboot\n")
        self.assertFailed(r, "v is shut off after the reboot (agentbox status): expected 'shut off', got 'paused'")


class ResultTest(Driven):
    def test_skipped_steps_make_it_incomplete_never_passed(self):
        r = self.drive("""\
            step_end 1 "installed"
            step_skipped 8 "the Host reboot (--no-reboot)"
            finish
            """)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("host-test: INCOMPLETE", r.stdout)
        self.assertIn("8 SKIPPED: the Host reboot", r.stdout)
        self.assertNotIn("PASSED", r.stdout)
        self.assertEqual(self.file("result"), "incomplete\n")

    def test_every_step_done_is_passed(self):
        r = self.drive('step_end 1 "installed"\nfinish\n')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("host-test: PASSED", r.stdout)
        self.assertEqual(self.file("result"), "passed\n")

    def test_a_failure_is_recorded(self):
        r = self.drive('fail "something broke"\n')
        self.assertFailed(r, "something broke")
        self.assertEqual(self.file("result"), "failed: something broke\n")


class ResumeUnitTest(Driven):
    def test_the_unit_is_no_ordering_cycle_and_its_paths_are_plain(self):
        self.fake("systemctl", "exit 0\n")
        r = self.drive(f"UNIT_DIR={self.tmp}\nSELF=$STATE/host-test.sh\nwrite_resume_unit\necho RESULT=ok\n")
        self.assertPassed(r)
        unit = open(os.path.join(self.tmp, "agentbox-host-test-resume.service")).read()
        self.assertIn("WantedBy=multi-user.target", unit)
        self.assertIn("Type=exec", unit)
        after = [line for line in unit.splitlines() if line.startswith("After=")]
        self.assertNotIn("multi-user.target", " ".join(after))
        self.assertIn(f"ConditionPathExists={self.state}/phase\n", unit)
        self.assertIn(f"ExecStart={self.state}/host-test.sh --resume --state {self.state}\n", unit)
        self.assertNotIn('"', unit)


class DocsTest(unittest.TestCase):
    def test_releasing_says_when_and_how_to_run_it(self):
        text = " ".join(read("docs", "releasing.md").split())
        self.assertIn("deb/host-test.sh", text)
        self.assertIn("before each Release that changes the Host", text)
        self.assertIn("fresh Ubuntu 26.04", text)
        self.assertIn("host-test.log", text)
        self.assertIn("SSH", text)
        self.assertIn("INCOMPLETE", text)
        self.assertIn("sudo deb/host-test.sh --throwaway-vm agentbox_X.Y.Z_amd64.deb", text)

    def test_architecture_names_what_only_this_check_covers(self):
        text = read("ARCHITECTURE.md")
        heading = text.index("### What no test covers")
        section = text[heading:]
        following = section.find("\n## ")
        if following >= 0:
            section = section[:following]
        self.assertIn("deb/host-test.sh", section)
        self.assertIn("only check", section)
