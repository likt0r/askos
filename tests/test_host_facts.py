"""The Host's facts per distribution (agentbox/hostfacts.py) and which group each file gets from
them: QEMU's own group for a VM's System disk, the group that reads QEMU's files for the fw_cfg
files, a build VM's run directory and virtiofsd's socket.

In process, with root and the Host's accounts faked, since the tests run as a normal user:
nothing is chowned for real. paths.DISTRIBUTION is what paths.py reads from os-release
(test_paths.py runs that).

Run from the repo root: python3 -m unittest discover -s tests
"""
import grp
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import namedtuple
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from agentbox import build_vm_run, digests, generate, hostfacts, hoststeps, lifecycle, maintenance, paths, watch  # noqa: E402
from agentbox.errors import Fail  # noqa: E402

QEMU_UID, QEMU_GID = 107, 107
KVM_GID, FILES_GID = 108, 109

User = namedtuple("User", "pw_uid pw_gid")
Group = namedtuple("Group", "gr_gid")


class OwnershipTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.chowned = []
        users = {"qemu": User(QEMU_UID, QEMU_GID), "libvirt-qemu": User(64055, KVM_GID)}
        groups = {"qemu": Group(QEMU_GID), "kvm": Group(KVM_GID), "agentbox-qemu": Group(FILES_GID)}
        for patch in (
                mock.patch.object(os, "geteuid", lambda: 0),
                mock.patch.object(os, "chown", lambda path, uid, gid: self.chowned.append((uid, gid))),
                mock.patch.object(os, "fchown", lambda fd, uid, gid: self.chowned.append((uid, gid))),
                mock.patch.object(pwd, "getpwnam", lambda name: users[name]),
                mock.patch.object(grp, "getgrnam", lambda name: groups[name])):
            patch.start()
            self.addCleanup(patch.stop)

    def test_the_facts_of_each_distribution(self):
        ubuntu, fedora = hostfacts.of("ubuntu"), hostfacts.of("fedora")
        self.assertEqual((ubuntu["qemu_user"], ubuntu["qemu_group"], ubuntu["qemu_files_group"],
                          ubuntu["install"], ubuntu["reboot_check"]),
                         ("libvirt-qemu", "kvm", "agentbox-qemu", "apt install", None))
        self.assertEqual((fedora["qemu_user"], fedora["qemu_group"], fedora["qemu_files_group"],
                          fedora["install"], fedora["reboot_check"]),
                         ("qemu", "qemu", "qemu", "dnf install",
                          ("dnf", "-q", "--disablerepo=*", "needs-restarting")))
        for other in ("debian", "rhel", "", "Fedora"):
            self.assertEqual(hostfacts.of(other), fedora, other)

    def test_the_shared_sysusers_file_names_no_libvirt_qemu(self):
        """The group of Agent Box's own that reads QEMU's files comes from the .deb's sysusers
        file (#317): an m line in the shared one would create a libvirt-qemu user on Fedora."""
        with open(os.path.join(REPO, "rpm", "agentbox.sysusers")) as f:
            self.assertNotIn("libvirt-qemu", f.read())

    def test_it_is_a_leaf_that_reads_no_file(self):
        with open(os.path.join(REPO, "agentbox", "hostfacts.py")) as f:
            source = f.read()
        self.assertNotIn("from .", source)
        self.assertNotIn("from agentbox", source)
        self.assertNotIn("import agentbox", source)
        self.assertNotIn("open(", source)

    def test_the_system_disk_gets_qemus_own_group(self):
        for distribution, user, group in (("ubuntu", "libvirt-qemu", "kvm"), ("fedora", "qemu", "qemu")):
            with self.subTest(distribution), mock.patch.object(paths, "DISTRIBUTION", distribution), \
                    mock.patch("shutil.chown", lambda path, u, g: self.chowned.append((u, g))):
                self.chowned.clear()
                lifecycle._own_system_disk("/var/lib/agentbox/vms/work-system.qcow2")
                self.assertEqual(self.chowned, [(user, group)])

    def test_the_fw_cfg_files_get_the_group_that_reads_qemus_files(self):
        for distribution, gid in (("ubuntu", FILES_GID), ("fedora", QEMU_GID)):
            with self.subTest(distribution), mock.patch.object(paths, "DISTRIBUTION", distribution):
                self.chowned.clear()
                generate.fw_cfg_file(os.path.join(self.tmp.name, distribution, "env-work"), b"A=1\n")
                # the directory (owner root) then the file (its owner left as it is)
                self.assertEqual(self.chowned, [(0, gid), (-1, gid)])

    def test_the_ssh_host_key_and_the_data_disk_get_it_too(self):
        if not shutil.which("openssl"):
            self.skipTest("openssl is not installed")
        for distribution, gid in (("ubuntu", FILES_GID), ("fedora", QEMU_GID)):
            home = os.path.join(self.tmp.name, "key-" + distribution)
            key = os.path.join(home, "work.ssh-host-key")
            with self.subTest(distribution), mock.patch.object(paths, "DISTRIBUTION", distribution), \
                    mock.patch.object(generate.footprint, "ssh_host_key_file", lambda name: key), \
                    mock.patch.object(generate.footprint, "ssh_host_key_public_file", lambda name: key + ".pub"):
                self.chowned.clear()
                generate.ssh_host_key({"name": "work"})
                self.assertTrue(self.chowned)
                self.assertEqual({g for _, g in self.chowned}, {gid})
                self.assertEqual(os.stat(key).st_mode & 0o777, 0o640)
        for distribution, user, gid in (("ubuntu", 64055, FILES_GID), ("fedora", QEMU_UID, QEMU_GID)):
            with self.subTest("data disk " + distribution), mock.patch.object(paths, "DISTRIBUTION", distribution), \
                    mock.patch.object(generate.footprint, "data_disk",
                                      lambda name: os.path.join(self.tmp.name, "data-" + distribution)), \
                    mock.patch.object(generate.programs, "run", lambda *a, **k: None):
                self.chowned.clear()
                generate._data_disk({"name": "work", "data_disk_gib": 1})
                self.assertEqual(self.chowned, [(user, gid)])

    def test_a_build_vms_run_directory_gets_it(self):
        for distribution, gid in (("ubuntu", FILES_GID), ("fedora", QEMU_GID)):
            with self.subTest(distribution), mock.patch.object(paths, "DISTRIBUTION", distribution), \
                    mock.patch.object(build_vm_run, "RUN", os.path.join(self.tmp.name, distribution)), \
                    mock.patch.object(paths, "SELINUX_ENFORCE", os.path.join(os.devnull, "enforce")):
                self.chowned.clear()
                build_vm_run.run_directory({"run": os.path.join(self.tmp.name, distribution, "one")}, print)
                self.assertEqual(self.chowned, [(0, gid)])

    def test_the_skopeo_hint_names_the_distributions_installer(self):
        digest = "sha256:" + "a" * 64
        answered = subprocess.CompletedProcess([], 0, json.dumps(["quay.io/fedora/fedora-bootc@" + digest]), "")
        for distribution, install in (("ubuntu", "apt install"), ("fedora", "dnf install")):
            with self.subTest(distribution), mock.patch.object(paths, "DISTRIBUTION", distribution), \
                    mock.patch.object(digests.shutil, "which", lambda name: None), \
                    mock.patch.object(digests.subprocess, "run", lambda *a, **k: answered), \
                    mock.patch.object(digests, "_is_list", lambda ref: True):
                found, why = digests.instance("fedora-bootc", digest)
                self.assertIsNone(found)
                self.assertIn(f"{install} skopeo", why)

    def test_virtiofsds_socket_gets_it(self):
        vm = {"unit": "agentbox-buildvm-1", "fs_socket": "/run/agentbox/build-vm/1/virtiofs.sock", "out": "/out"}
        for distribution, group in (("ubuntu", "agentbox-qemu"), ("fedora", "qemu")):
            with self.subTest(distribution), mock.patch.object(paths, "DISTRIBUTION", distribution):
                self.assertIn(f"--socket-property=SocketGroup={group}", build_vm_run.virtiofsd_argv(vm, (1000, 1000)))


class UbuntuRebootTest(unittest.TestCase):
    """watch._reboot_required: the marker file's lines, printable only and at most 50; None when
    the marker cannot be read."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.marker = os.path.join(self.tmp.name, "reboot-required")
        patch = mock.patch.object(paths, "REBOOT_REQUIRED", self.marker)
        patch.start()
        self.addCleanup(patch.stop)

    def test_no_marker_is_no_reboot(self):
        self.assertEqual(watch._reboot_required(), {"needed": False, "packages": []})

    def test_a_marker_without_packages_is_a_reboot(self):
        open(self.marker, "w").close()
        self.assertEqual(watch._reboot_required(), {"needed": True, "packages": []})

    def test_the_packages_are_printable_lines_and_at_most_fifty(self):
        open(self.marker, "w").close()
        with open(self.marker + ".pkgs", "w") as f:
            f.write("linux-image\n\n\x1b[31mred\nlibc6\n" + "".join(f"p{i}\n" for i in range(80)))
        found = watch._reboot_required()
        self.assertEqual(found["packages"][:2], ["linux-image", "libc6"])
        self.assertEqual(len(found["packages"]), 50)

    def test_an_unreadable_marker_is_unknown(self):
        def refused(path):
            raise PermissionError(path)
        with mock.patch.object(watch.os, "stat", refused):
            self.assertEqual(watch._reboot_required(), {"needed": None, "packages": []})


class GetentFailureTest(unittest.TestCase):
    def test_a_getent_that_cannot_tell_adds_no_warning_and_no_error(self):
        def broken(*args):
            raise Fail("getent: timed out", error="action_failed")
        # SELinux off, whatever the machine running the test has: only getent is asked about here
        with mock.patch.object(paths, "DISTRIBUTION", "fedora"), mock.patch.object(hoststeps, "_getent", broken), \
                mock.patch.object(paths, "SELINUX_ENFORCE", os.path.join(os.devnull, "enforce")):
            self.assertEqual(hoststeps.qemu_files_warnings(), [])


class WarningsCacheTest(unittest.TestCase):
    """The watch process polls maintenance.warnings() every few seconds: what it finds about
    QEMU's files (getent, virsh) is kept for a minute, a plain call asks every time."""

    def asked(self, cache, clock_values):
        asked, now = [], [0]
        with mock.patch.object(hoststeps, "qemu_files_warnings", lambda: asked.append(1) or []), \
                mock.patch.object(maintenance, "timer_missing", lambda: False), \
                mock.patch.object(maintenance.settings, "load", lambda: {"build_vm": True}), \
                mock.patch.object(maintenance.time, "monotonic", lambda: now[0]):
            for now[0] in clock_values:
                maintenance.warnings(cache)
        return len(asked)

    def test_a_cache_keeps_it_for_a_minute(self):
        self.assertEqual(self.asked({}, [1000, 1010, 1030, 1059, 1060, 1100]), 2)

    def test_without_a_cache_every_call_asks(self):
        self.assertEqual(self.asked(None, [1000, 1000, 1000]), 3)


if __name__ == "__main__":
    unittest.main()
