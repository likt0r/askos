"""The SELinux policy module of Agent Box's own for the build VMs' virtiofsd (#345).

On Fedora, SELinux (sVirt) confines each VM's QEMU as svirt_t. selinux/agentbox.te gives the
build VMs' virtiofsd a domain of its own, agentbox_virtiofsd_t, to whose sockets svirt_t may
connect, and nothing more for svirt_t; selinux/agentbox.fc labels each build VM's run directory
and its sockets qemu_var_run_t. These tests check the sources against agentbox/build_vm_run.py,
which starts virtiofsd in that domain and has the directory labelled. The Fedora package
compiles and installs the module (rpm/agentbox.spec); the installation test checks the rules in
the policy it was compiled into (tests/test_rpm.py, InstalledTest).

Run from the repo root: python3 -m unittest discover -s tests
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from real_cli import REPO  # noqa: E402

sys.path.insert(0, REPO)
from agentbox import build_vm_run, paths  # noqa: E402

TE = os.path.join(REPO, "selinux", "agentbox.te")
FC = os.path.join(REPO, "selinux", "agentbox.fc")
INSTALLED_AT = "/usr/share/selinux/packages/targeted/agentbox.pp"


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def meaningful(path):
    """The statements of a policy source: no comments, no blank lines."""
    return [line.strip() for line in read(path).splitlines() if line.strip() and not line.lstrip().startswith("#")]


def on_host(path):
    return path.removeprefix(paths.ROOT)


class ModuleSourceTest(unittest.TestCase):
    def test_the_file_context_names_only_the_build_vms_run_directories(self):
        """RUN/<id> and what lies in it (virtiofsd's socket, the log channel's), as
        build_vm_run names them, and nothing above: a moved run directory or socket fails."""
        lines = meaningful(FC)
        self.assertEqual(len(lines), 1)
        path, context = lines[0].split()
        self.assertEqual(path, build_vm_run.SELINUX_RUN_FILES)
        self.assertEqual(path, on_host(build_vm_run.RUN) + "/[^/]+(/.*)?")
        self.assertEqual(context, "gen_context(system_u:object_r:qemu_var_run_t,s0)")
        self.assertEqual(build_vm_run.SELINUX_RUN_LABEL, "system_u:object_r:qemu_var_run_t:s0")
        vm = build_vm_run.names("base", "20260101-1530", system_disk_gib=30)
        for named in (vm["run"], vm["fs_socket"], vm["log_socket"]):
            self.assertRegex(on_host(named), f"^{path}$")
        for other in (on_host(build_vm_run.RUN), os.path.dirname(on_host(build_vm_run.RUN)), "/run/agentbox/other",
                      "/run/agentbox-command/socket", "/run/libvirt/qemu/x.sock"):
            self.assertNotRegex(other, f"^{path}$")

    def test_a_vms_qemu_gets_one_rule_to_the_build_vms_virtiofsd_only(self):
        """svirt_t may connect to agentbox_virtiofsd_t's sockets and gets nothing else;
        never unconfined_service_t's, which would open every unconfined service's socket to
        every VM's QEMU. The domain is the one the transient unit names."""
        statements = meaningful(TE)
        self.assertEqual([s for s in statements if re.search(r"\bsvirt_t\b", s) and not s.startswith("type ")],
                         ["allow svirt_t agentbox_virtiofsd_t:unix_stream_socket connectto;"])
        self.assertNotIn("unconfined_service_t", "\n".join(statements))
        self.assertIn(f"type {build_vm_run.SELINUX_DOMAIN};", statements)
        self.assertEqual(build_vm_run.SELINUX_CONTEXT, f"system_u:system_r:{build_vm_run.SELINUX_DOMAIN}:s0")
        # only the unit's SELinuxContext= enters it: no type_transition from anything run
        self.assertEqual([s for s in statements if "transition" in s and not s.startswith("allow init_t")], [])

    def test_systemd_alone_starts_it_from_virtiofsds_file(self):
        statements = meaningful(TE)
        self.assertIn("allow agentbox_virtiofsd_t bin_t:file entrypoint;", statements)
        self.assertIn("allow init_t agentbox_virtiofsd_t:process { transition siginh };", statements)
        # the unit has NoNewPrivileges=yes
        self.assertIn("allow init_t agentbox_virtiofsd_t:process2 { nnp_transition nosuid_transition };", statements)
        self.assertEqual([s for s in statements if s.startswith("allow ") and ":process " in s],
                         ["allow init_t agentbox_virtiofsd_t:process { transition siginh };"])

    def test_it_is_the_module_the_package_installs_and_removes(self):
        self.assertEqual(meaningful(TE)[0], "policy_module(agentbox, 1.0.0)")
        spec = read(os.path.join(REPO, "rpm", "agentbox.spec"))
        self.assertIn(f"%selinux_modules_install -s targeted {INSTALLED_AT.replace('/usr/share', '%{_datadir}')}",
                      spec)
        self.assertIn("%selinux_modules_uninstall -s targeted agentbox", spec)

    def test_it_says_what_it_allows_and_why(self):
        comments = "".join(line for line in read(TE).splitlines(keepends=True) if line.lstrip().startswith("#"))
        for words in (INSTALLED_AT, "svirt_t", "unconfined_service_t", "SELinuxContext="):
            self.assertIn(words, comments)
        self.assertTrue([line for line in read(FC).splitlines() if line.startswith("#")])


if __name__ == "__main__":
    unittest.main()
