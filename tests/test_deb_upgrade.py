"""Updating and removing the .deb (deb/upgrade-test.sh, ADR 0031, #317).

GeneratedUnitsTest needs only the repository: every unit `agentbox regenerate` writes is one the
package disables and deletes on removal, and none of the package's own units is.

The other classes are the update and removal test. deb/upgrade-test.sh runs them as root in a
fresh Ubuntu 26.04 container, after each of its steps on a Host in use (tests/deb_host.py):
the update from an older Release to this one (where restarting the proxies fails once), two
reinstalls of this one, the removal, the purge. It names the step in AGENTBOX_DEB_STEP and its
directory in AGENTBOX_DEB_UPGRADE_STATE, which holds the file system snapshots (`before` the
update, then one per step), the calls of systemctl, deb-systemd-invoke, deb-systemd-helper,
virsh, virt-install, qemu-img, podman, nft, ufw, firewall-cmd and apparmor_parser during each
step (`calls-<step>`), the files of both Releases (`files-older`, `files-current`), and the
older Release's Control Room unit (`unit-older`), which differs from this one's.
Anywhere else they skip.

Run from the repo root: python3 -m unittest discover -s tests
"""
import fnmatch
import json
import os
import pwd
import re
import subprocess
import sys
import tempfile
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TESTS)
sys.path.insert(0, TESTS)
import vm_records  # noqa: E402

STATE = os.environ.get("AGENTBOX_DEB_UPGRADE_STATE", "")
STEP = os.environ.get("AGENTBOX_DEB_STEP", "")
RECORDS = ("/etc/agentbox", "/var/lib/agentbox")      # the Host's records and state
SYSTEMD = "/etc/systemd"
PACKAGE_UNITS = sorted(n for n in os.listdir(os.path.join(REPO, "rpm", "units")) if n.endswith((".service", ".timer")))
# on every update (postinst configure with an old version)
# (of the command helper only its service: its socket stays bound, and its running commands finish)
RESTARTED = {"agentbox-web.service", "agentbox-command.service", "agentbox-alert-watch.service",
             "agentbox-allowlist-expire.timer", "agentbox-container-image-cleanup.timer"}
# on removal (prerm): those, and the command helper's socket with its service
REMOVED = RESTARTED | {"agentbox-command.socket"}
# the command helper's own directories: the package's, empty while no command runs, so they go with it
HELPER_DIRS = ["/var/lib/agentbox/command-output", "/var/lib/agentbox/command-tmp"]
# on an update that changes the proxy code (postinst, agentbox-package): the proxies that run, at once
PROXY_RESTART = ["systemctl", "try-restart", "agentbox-proxy-*.service"]
# systemd reads the units again on every configure, before anything restarts
RELOAD = ["systemctl", "daemon-reload"]
PENDING = "/run/agentbox-proxy-restart"      # a restart of the proxies that failed, for the next update
# the AppArmor rule is a conffile: apt remove keeps it, apt purge removes it
APPARMOR_RULE = "/etc/apparmor.d/abstractions/libvirt-qemu.d/agentbox"
# the profile of a running VM (tests/deb_host.py); its .files include is no profile
LIBVIRT_PROFILE = "/etc/apparmor.d/libvirt/libvirt-6f1c2b9e-0d4a-4c1e-9a53-2e1f8b7d4c10"


def apparmor_enabled():
    """Whether the kernel the container runs on has AppArmor on, as the maintainer scripts ask."""
    try:
        with open("/sys/module/apparmor/parameters/enabled", encoding="utf-8") as f:
            return f.read().strip() == "Y"
    except OSError:
        return False


def read(*parts):
    with open(os.path.join(REPO, *parts), encoding="utf-8") as f:
        return f.read()


def host_os_release():
    """ID and VERSION_ID of this machine's os-release, as a test root's."""
    values = {}
    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            for line in f:
                if "=" in line:
                    name, _, value = line.strip().partition("=")
                    values[name] = value.strip("'\"")
    except OSError:
        pass
    return f'ID={values.get("ID", "fedora")}\nVERSION_ID="{values.get("VERSION_ID", "")}"\n'


def generated_patterns():
    """The file names the spec's %preun disables and deletes on removal (rpm/agentbox-package)."""
    return re.search(r'^\s*generated="([^"]*)"', read("rpm", "agentbox-package"), re.MULTILINE).group(1).split()


class GeneratedUnitsTest(unittest.TestCase):
    """The checkout's `agentbox regenerate` for two VMs, one with SSH access, with fake virsh,
    virt-install, qemu-img and systemctl, as in test_registry.py."""

    def test_removal_takes_every_unit_regenerate_writes_and_none_of_the_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            for sub in ("var/lib/agentbox/vms", "etc/agentbox/github", "etc/systemd/system"):
                os.makedirs(os.path.join(root, sub))
            # the Host's own distribution, whose QEMU user exists here (paths.py reads it
            # through AGENTBOX_ROOT too)
            with open(os.path.join(root, "etc", "os-release"), "w") as f:
                f.write(host_os_release())
            os.makedirs(os.path.join(tmp, "bin"))
            for name, program in (("virsh", "fake_virsh.py"), ("virt-install", "fake_virt_install.py"),
                                  ("qemu-img", "fake_qemu_img.py"), ("systemctl", "fake_systemctl.py"),
                                  ("firewall-cmd", "fake_firewall_cmd.py")):
                with open(os.path.join(tmp, "bin", name), "w") as f:
                    f.write(f'#!/bin/sh\nexec python3 "{os.path.join(TESTS, program)}" "$@"\n')
                os.chmod(os.path.join(tmp, "bin", name), 0o755)
            # work with SSH access: its SSH port's units too (ADR 0020)
            vm_records.write(root, vm_records.record("work", 1, ssh_access=True), vm_records.record("priv", 2))
            vm_records.write_host_setup(root)
            env = {"PATH": os.path.join(tmp, "bin") + ":" + os.environ["PATH"], "FAKE_DIR": tmp,
                   "FAKE_VIRSH_DIR": tmp, "AGENTBOX_ROOT": root, "LANG": "C.UTF-8", "TZ": "UTC"}
            r = subprocess.run([os.path.join(REPO, "bin", "agentbox"), "regenerate"], capture_output=True, text=True,
                               env=env, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            written = sorted(os.listdir(os.path.join(root, "etc", "systemd", "system")))
        patterns = generated_patterns()
        # the Host's own units it writes are those agentbox/host_units.py names generated
        sys.path.insert(0, REPO)
        from agentbox import footprint, host_units
        per_vm = [footprint.UNIT_TEMPLATES[kind].format(vm="*") for kind in footprint.UNIT_KINDS]
        self.assertEqual([n for n in written if not any(fnmatch.fnmatchcase(n, p) for p in per_vm)],
                         sorted(host_units.GENERATED))
        self.assertIn("agentbox-proxy-work.service", written)
        self.assertIn("agentbox-maintenance.timer", written)
        self.assertIn("agentbox-ssh-work.socket", written)
        self.assertEqual([n for n in written if not any(fnmatch.fnmatchcase(n, p) for p in patterns)], [])
        # never the Control Room, the VM network rules (agentbox-vmnet) or the expiry timer
        self.assertEqual([n for n in PACKAGE_UNITS if any(fnmatch.fnmatchcase(n, p) for p in patterns)], [])


def load(name):
    with open(os.path.join(STATE, name), encoding="utf-8") as f:
        return json.load(f)


def lines(name):
    with open(os.path.join(STATE, name), encoding="utf-8") as f:
        return f.read().splitlines()


def same(a, b):
    """Two snapshot entries alike: everything for files and links; for directories type, mode
    and owners, since an entry added or removed elsewhere changes their time."""
    if a is None or b is None or a[0] != b[0]:
        return a == b
    return a[:4] == b[:4] if a[0] == "d" else a == b


class StepTest(unittest.TestCase):
    """One step of deb/upgrade-test.sh, compared with the Host before the update."""
    step = None

    @classmethod
    def setUpClass(cls):
        if STEP != cls.step:
            raise unittest.SkipTest(f"only after the step {cls.step} of deb/upgrade-test.sh")
        cls.before, cls.after = load("before"), load(STEP)
        cls.package = set(lines("files-older"))
        if os.path.exists(os.path.join(STATE, "files-current")):
            cls.package |= set(lines("files-current"))
        cls.calls = [line.split("\t") for line in lines(f"calls-{STEP}")]
        cls.release = read("VERSION").strip()

    def changed(self, paths):
        """Of these paths: those whose entry differs after the step, gone or new."""
        return sorted(p for p in paths if not same(self.before.get(p), self.after.get(p)))

    def under(self, tops):
        """The paths in these directories, before or after the step, with the directories."""
        inside = tuple(top + "/" for top in tops)
        return {p for p in self.before.keys() | self.after.keys() if p in tops or p.startswith(inside)}

    def restarted(self):
        """(the units deb-systemd-invoke try-restarted, the calls of systemctl)."""
        restarts = [call for call in self.calls if call[0] == "deb-systemd-invoke" and call[1] == "try-restart"]
        self.assertEqual(len(restarts), 1, self.calls)
        return sorted(restarts[0][2:]), [call for call in self.calls if call[0] == "systemctl"]

    def assertRecordsUntouched(self, beside=()):
        """The Host setup, Settings, the VM registry, the lists, password, certificate, GitHub
        App, Builds, disks, domain definitions and every other file of the Host's in
        /etc/agentbox and /var/lib/agentbox: byte for byte, with their modes, owners and times."""
        records = self.under(RECORDS)
        self.assertIn("/etc/agentbox/vms/work.json", records)
        self.assertIn("/var/lib/agentbox/vms/work-data.qcow2", records)
        self.assertEqual([p for p in self.changed(records) if p not in beside], [])

    def assertNothingElseChanged(self, beside=()):
        """Outside the package's own files (and the paths named), nothing on the file system
        changed: no file written, no unit enabled or disabled, no user added. Only the library
        cache, which glibc's trigger writes again for anything installed in /usr/lib."""
        everything = self.before.keys() | self.after.keys()
        self.assertEqual([p for p in self.changed(everything)
                          if p not in self.package and p not in beside and p != "/etc/ld.so.cache"], [])

    def assertNoVmOperation(self, programs):
        """Nothing ran virsh, virt-install, qemu-img, podman, nft, ufw or firewall-cmd: no VM
        started, stopped, paused, reset or defined, no Build, no network rule or firewall
        change."""
        self.assertLessEqual({call[0] for call in self.calls}, programs, self.calls)

    def assertProfilesReloaded(self):
        """The running VM's libvirt profile is replaced (when AppArmor is on), never libvirtd
        restarted; without AppArmor nothing is parsed."""
        parsed = [call for call in self.calls if call[0] == "apparmor_parser"]
        self.assertEqual(parsed, [["apparmor_parser", "-r", LIBVIRT_PROFILE]] if apparmor_enabled() else [])


class UpgradedTest(StepTest):
    """`dpkg -i` over the older Release, whose proxy code differs."""
    step = "upgraded"

    def test_the_host_runs_the_new_release(self):
        version = subprocess.run(["dpkg-query", "-W", "-f=${Version}", "agentbox"], capture_output=True, text=True,
                                 check=True).stdout
        self.assertEqual(version, self.release.replace("-", "~"))
        r = subprocess.run(["/usr/bin/agentbox", "version"], capture_output=True, text=True, user="nobody",
                           extra_groups=[], env={"PATH": "/usr/bin"})
        self.assertEqual((r.returncode, r.stdout), (0, f"agentbox {self.release}\n"))
        r = subprocess.run(["dpkg", "-V", "agentbox"], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_the_records_and_state_of_the_host_are_untouched(self):
        self.assertRecordsUntouched()

    def test_nothing_is_enabled_disabled_or_rewritten(self):
        """Units, the links that enable them, the journald namespace: as before."""
        self.assertIn("/etc/systemd/system/sockets.target.wants/agentbox-proxy-work.socket", self.before)
        self.assertEqual(self.changed(self.under((SYSTEMD,))), [])
        self.assertNothingElseChanged()

    def test_no_vm_is_touched(self):
        self.assertNoVmOperation({"systemctl", "deb-systemd-invoke", "apparmor_parser"})
        self.assertEqual([call for call in self.calls if call[0] == "systemctl" and call[1] == "enable"], [])
        self.assertProfilesReloaded()

    def test_restarts_the_control_room_the_timer_and_the_proxies_whose_code_changed(self):
        """try-restart: only what runs. The token service, the Orca ports and agentbox-vmnet
        are not restarted. Here the restart of the proxies fails, so it stays pending."""
        self.assertEqual(self.restarted(), (sorted(RESTARTED), [RELOAD, PROXY_RESTART]))
        self.assertTrue(os.path.exists(PENDING))

    def test_systemd_reads_the_changed_units_before_anything_restarts(self):
        """The older Release's Control Room unit differs: without daemon-reload, try-restart
        would run the new Control Room under the old unit's definition."""
        with open(os.path.join(STATE, "unit-older"), encoding="utf-8") as f:
            older = f.read()
        with open("/usr/lib/systemd/system/agentbox-web.service", encoding="utf-8") as f:
            installed = f.read()
        self.assertEqual(installed, read("rpm", "units", "agentbox-web.service"))
        self.assertNotEqual(older, installed)
        self.assertEqual(self.calls.count(RELOAD), 1, self.calls)
        restarts = [i for i, call in enumerate(self.calls) if call[1:2] == ["try-restart"]]
        self.assertEqual(len(restarts), 2, self.calls)
        self.assertLess(self.calls.index(RELOAD), min(restarts), self.calls)


class RetriedTest(StepTest):
    """`dpkg -i` of this Release after the update whose restart of the proxies failed: the same
    proxy code, but the proxies still run the old one."""
    step = "retried"

    def test_the_pending_restart_of_the_proxies_is_done(self):
        self.assertEqual(self.restarted(), (sorted(RESTARTED), [RELOAD, PROXY_RESTART]))
        self.assertFalse(os.path.exists(PENDING))

    def test_the_host_is_untouched(self):
        self.assertRecordsUntouched()
        self.assertEqual(self.changed(self.under((SYSTEMD,))), [])
        self.assertNothingElseChanged()
        self.assertNoVmOperation({"systemctl", "deb-systemd-invoke", "apparmor_parser"})
        self.assertProfilesReloaded()


class ReinstalledTest(StepTest):
    """`dpkg -i` of this Release again: an update that brings the same proxy code."""
    step = "reinstalled"

    def test_the_proxies_keep_running(self):
        self.assertEqual(self.restarted(), (sorted(RESTARTED), [RELOAD]))
        self.assertFalse(os.path.exists(PENDING))

    def test_the_host_is_untouched(self):
        self.assertRecordsUntouched()
        self.assertEqual(self.changed(self.under((SYSTEMD,))), [])
        self.assertNothingElseChanged()
        self.assertNoVmOperation({"systemctl", "deb-systemd-invoke", "apparmor_parser"})
        self.assertProfilesReloaded()


class RemovedTest(StepTest):
    """`dpkg -r agentbox`: the package's files and units go, the conffile and the Host's stay."""
    step = "removed"

    def generated(self):
        """The units agentbox regenerate wrote, as found before the update."""
        return {p for p, e in self.before.items()
                if os.path.dirname(p) == SYSTEMD + "/system" and e[0] == "f"
                and any(fnmatch.fnmatchcase(os.path.basename(p), pattern) for pattern in generated_patterns())}

    def test_the_package_is_gone_but_its_conffile_stays(self):
        r = subprocess.run(["dpkg-query", "-W", "-f=${Status}", "agentbox"], capture_output=True, text=True)
        self.assertEqual(r.stdout, "deinstall ok config-files")
        # the directories that hold the Host's records stay with them; of the package's files
        # the AppArmor conffile stays
        left = sorted(p for p in lines("files-current") if os.path.lexists(p) and not p.startswith(RECORDS)
                      and not os.path.isdir(p))
        self.assertEqual(left, [APPARMOR_RULE])

    def test_the_records_and_state_of_the_host_stay(self):
        self.assertRecordsUntouched(beside=HELPER_DIRS)
        self.assertEqual([p for p in HELPER_DIRS if os.path.lexists(p)], [])

    def test_the_units_regenerate_wrote_are_disabled_and_deleted(self):
        """With the links that enabled them, and the links of the Control Room and the expiry
        timer. The rest of systemd's configuration stays: the links of agentbox-vmnet and
        agentbox-ports (whose rules stay loaded until the Host restarts, and which a new install
        brings back; the ports unit's link dangles), the journald namespace of Activity."""
        generated = self.generated()
        self.assertIn(SYSTEMD + "/system/agentbox-proxy-work.socket", generated)
        self.assertIn(SYSTEMD + "/system/agentbox-gui-priv@.service", generated)
        names = {os.path.basename(p) for p in generated} | REMOVED
        links = {p for p, e in self.before.items() if p.startswith(SYSTEMD + "/") and e[0] == "l"
                 and os.path.basename(p) in names}
        self.assertIn(SYSTEMD + "/system/timers.target.wants/agentbox-maintenance.timer", links)
        self.assertEqual(self.changed(self.under((SYSTEMD,))), sorted(generated | links))
        self.assertEqual({p for p in self.after if p.startswith(SYSTEMD + "/")} - self.before.keys(), set())
        self.assertIn(SYSTEMD + "/system/multi-user.target.wants/agentbox-vmnet.service", self.after)
        self.assertIn(SYSTEMD + "/system/sockets.target.wants/agentbox-ports.service", self.after)
        self.assertNothingElseChanged(beside=generated | links)

    def test_no_vm_is_touched(self):
        """Only units are stopped and disabled: sockets, services and timers of what agentbox
        regenerate wrote, never a template, never agentbox-vmnet. Then systemd forgets the
        units deleted."""
        self.assertNoVmOperation({"systemctl", "deb-systemd-invoke"})
        stopped = [unit for call in self.calls if call[0] == "deb-systemd-invoke" and call[1] == "stop"
                   for unit in call[2:]]
        expected = {os.path.basename(p) for p in self.generated() if not p.endswith("@.service")} | REMOVED
        self.assertEqual(sorted(stopped), sorted(expected))
        disabled = [unit for call in self.calls if call[0] == "systemctl" and call[1:2] == ["--no-reload"]
                    and call[2] == "disable" for unit in call[3:]]
        self.assertEqual(sorted(disabled), sorted(expected))
        systemctl = [call for call in self.calls if call[0] == "systemctl"]
        self.assertEqual(systemctl[-1], ["systemctl", "daemon-reload"])

    def test_the_service_users_stay(self):
        for user in ("agentbox-web", "agentbox-proxy", "agentbox-feeds", "agentbox-gh"):
            pwd.getpwnam(user)


class PurgedTest(StepTest):
    """`dpkg -P agentbox`: the conffile goes too, nothing of the Host's."""
    step = "purged"

    def test_the_package_and_its_conffile_are_gone(self):
        r = subprocess.run(["dpkg-query", "-W", "-f=${Status}", "agentbox"], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(os.path.lexists(APPARMOR_RULE))

    def test_the_records_and_state_of_the_host_stay(self):
        self.assertRecordsUntouched(beside=HELPER_DIRS)
        self.assertTrue(os.path.isfile(LIBVIRT_PROFILE))

    def test_the_loaded_profiles_lose_the_rule(self):
        """dpkg deleted the conffile before postrm purge; the running VM's profile is replaced,
        so the loaded policy no longer holds the rule. Nothing else runs but systemd's reload."""
        self.assertNoVmOperation({"systemctl", "apparmor_parser"})
        self.assertEqual([call for call in self.calls if call[0] == "systemctl"], [RELOAD])
        self.assertProfilesReloaded()


if __name__ == "__main__":
    unittest.main()
