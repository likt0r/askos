"""The RPM (rpm/agentbox.spec, ADR 0009) and its installation test.

PackageTest needs only the repository: the spec with the service users and units it installs
under the prefix /usr, what it requires, and scriptlets that enable, start
and open nothing. PackageScriptTest runs the subcommands of rpm/agentbox-package, which the
scriptlets call, on a temporary directory.

InstalledTest is the installation test. rpm/install-test.sh runs it as root in a fresh
Fedora container right after installing the RPM, with AGENTBOX_RPM_STATE naming the
directory of its snapshots (CI, on every pull request); anywhere else it skips. It checks
the installed paths, owners and modes, the `python3 -I` starters, the reported version, and
that installing wrote no Host setup and enabled, started or opened nothing.

InstalledSetupTest runs after it in the same container (rpm/install-test.sh sets
AGENTBOX_RPM_SETUP as well): the installed `agentbox setup`, twice, as root on the real files,
users and groups, with only systemctl, firewall-cmd and virsh faked (no systemd, firewalld or
libvirt run there). It checks what a container can show of the Host steps: users and groups,
the records and files with their owners and modes, and that the second run changes nothing.

Run from the repo root: python3 -m unittest discover -s tests
"""
import glob
import grp
import hashlib
import json
import os
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from agentbox import activity, build_vm, build_vm_run, footprint, generate, host_units, hoststeps, paths  # noqa: E402

RPM = os.path.join(REPO, "rpm")
UNITS = os.path.join(RPM, "units")
STATE = os.environ.get("AGENTBOX_RPM_STATE", "")
# only in a throwaway container, after InstalledTest: it changes /etc of the machine it runs on
SETUP = STATE and os.environ.get("AGENTBOX_RPM_SETUP") and os.geteuid() == 0 and (
    os.path.exists("/run/.containerenv") or os.path.exists("/.dockerenv"))
STARTER = "#!/usr/bin/python3 -I"
# the programs in libexec (agentbox-readings is loaded by agentbox-web, not run)
PROGRAMS = {"agentbox-proxy": "proxy", "agentbox-suspicious": "proxy", "agentbox-feeds": "proxy",
            "agentbox-gh-tokend": "github-app", "agentbox-claude-route": "github-app", "agentbox-web": "web",
            "agentbox-command": "web"}
# what vm/Containerfile copies from outside vm/ (the build context is the repository)
GUEST_TOOLS = ("agentbox-gh-token", "git-credential-agentbox", "gh")
SEEDS = ("allowlist.json", "watchlist.json", "legitimate.json")
# the RPM's own directories in /etc and /var/lib: (owner, group, mode)
DIRECTORIES = {"/etc/agentbox": ("root", "root", 0o755),
               "/etc/agentbox/web": ("root", "agentbox-web", 0o750),
               "/etc/agentbox/github": ("root", "agentbox-gh", 0o750),
               "/etc/agentbox/claude": ("root", "agentbox-claude", 0o750),
               "/var/lib/agentbox": ("root", "root", 0o755),
               "/var/lib/agentbox/images": ("root", "root", 0o711),
               "/var/lib/agentbox/vms": ("root", "root", 0o711),
               "/var/lib/agentbox/command-tmp": ("root", "root", 0o700),
               "/var/lib/agentbox/command-output": ("root", "root", 0o700)}
# what the scriptlets do beyond rpm's macros (agentbox.paths.PACKAGE_SCRIPT)
PACKAGE_SCRIPT = os.path.join(RPM, "agentbox-package")
SCRIPTLETS = ("pre", "post", "preun", "postun", "pretrans", "posttrans", "preuntrans", "postuntrans")
# the systemctl calls of the scriptlets (tests/test_rpm_upgrade.py): an update that changes the
# proxy code restarts the proxies that run and starts none, and removal has systemd forget the
# units it deleted
SYSTEMCTL_CALLS = ("systemctl try-restart 'agentbox-proxy-*.service'", "systemctl daemon-reload")
# where semodule keeps the SELinux policy modules and writes the policy and file contexts it
# compiles from them: installing the package's module changes them
SELINUX_STORE = ("/etc/selinux/", "/var/lib/selinux/")


def without_systemctl_calls(text):
    for call in SYSTEMCTL_CALLS:
        text = text.replace(call, "")
    return text


def read(*parts):
    with open(os.path.join(REPO, *parts), encoding="utf-8") as f:
        return f.read()


def meaningful(text):
    """The lines that do something: no comments, no blank lines."""
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def sysusers():
    """(users, groups) the package creates."""
    users, groups = set(), set()
    for line in meaningful(read("rpm", "agentbox.sysusers")):
        kind, name = line.split()[:2]
        (users if kind == "u" else groups).add(name)
    return users, groups


def spec_sections(spec, names):
    """The text of the spec's sections with these names (e.g. post, preun), comments left out."""
    out, current = [], None
    for line in spec.splitlines():
        m = re.match(r"^%(\w+)\b", line)
        if m and m.group(1) in names + ("prep", "build", "install", "check", "files", "changelog", "description",
                                        "package"):
            current = m.group(1)
            continue
        if current in names and not line.lstrip().startswith("#"):
            out.append(line)
    return "\n".join(out)


class PackageTest(unittest.TestCase):
    """The spec and the files it installs, from the repository."""

    @classmethod
    def setUpClass(cls):
        cls.spec = read("rpm", "agentbox.spec")

    def test_the_package_brings_the_units_setup_enables(self):
        """The Control Room, the command helper and its socket, both tables' rules, the Alert
        watch, the expiry timer, the timer of the Container image cleanup and the drop-in of
        the Activity journal's sockets; agentbox setup enables the units (libvirt-guests is
        libvirt's own). The Control Room's address and port come from the Host setup instead of
        its unit (agentbox setup), so the package's unit binds nothing on its own."""
        shipped = sorted(os.listdir(UNITS))
        self.assertEqual(shipped, ["agentbox-alert-watch.service",
                                   "agentbox-allowlist-expire.service", "agentbox-allowlist-expire.timer",
                                   "agentbox-command.service", "agentbox-command.socket",
                                   "agentbox-container-image-cleanup.service", "agentbox-container-image-cleanup.timer",
                                   "agentbox-journal.conf", "agentbox-ports.service",
                                   "agentbox-vmnet.service", "agentbox-web.service"])
        self.assertLessEqual({host_units.EXPIRY_TIMER, host_units.CONTAINER_IMAGE_CLEANUP_TIMER, host_units.ALERT_WATCH,
                              host_units.VMNET, host_units.PORTS, host_units.WEB, host_units.COMMAND_HELPER,
                              host_units.COMMAND_HELPER_SOCKET}, set(shipped))
        self.assertNotIn("AGENTBOX_WEB_BIND", read("rpm", "units", host_units.WEB))
        # all of them installed, the journald drop-in where systemd looks for it
        for name in shipped:
            self.assertRegex(self.spec, rf"rpm/units/{re.escape(name)}\b")
        self.assertIn("%{_unitdir}/systemd-journald@agentbox.socket.d/", self.spec)
        # the rules agentbox regenerate writes, loaded at boot and taken away when stopped
        vmnet = meaningful(read("rpm", "units", host_units.VMNET))
        self.assertIn(f"ExecStart=/usr/sbin/nft -f {generate.VM_RULES}", vmnet)
        self.assertIn("ExecStop=/usr/sbin/nft delete table inet agentbox_vm", vmnet)
        # the Own table: loaded at boot before every port socket, deliberately never deleted
        ports = meaningful(read("rpm", "units", host_units.PORTS))
        self.assertEqual([line for line in ports if line.startswith(("ExecStart=", "ExecReload=", "ExecStop="))],
                         [f"ExecStart=/usr/sbin/nft -f {generate.PORT_RULES}",
                          f"ExecReload=/usr/sbin/nft -f {generate.PORT_RULES}"])
        for line in ("DefaultDependencies=no", "After=local-fs.target", "Before=sockets.target",
                     "WantedBy=sockets.target", "Type=oneshot", "RemainAfterExit=yes"):
            self.assertIn(line, ports)
        web = meaningful(read("rpm", "units", host_units.WEB))
        self.assertIn(f"Requires={host_units.PORTS}", web)
        self.assertIn(f"After={host_units.PORTS}", web)

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze is not installed")
    def test_the_shipped_units_pass_systemd_analyze_verify(self):
        names = sorted(name for name in os.listdir(UNITS) if name != "agentbox-journal.conf")
        r = subprocess.run(["systemd-analyze", "verify", *(os.path.join(UNITS, n) for n in names)],
                           capture_output=True, text=True, timeout=120,
                           env={**os.environ, "LC_ALL": "C"})
        # where the package is not installed (CI) its programs are missing; that alone is no fault
        # of the unit, and complaints about the machine's other units are not ours
        problems = [line for line in r.stderr.splitlines()
                    if any(n in line for n in names) and "is not executable: No such file or directory" not in line]
        self.assertEqual(problems, [], r.stderr)

    def test_the_spec_lists_the_units_host_units_names_shipped(self):
        """agentbox/host_units.py names every unit of the package: rpm/units holds them (beside the
        journald drop-in), the spec installs them and lists them in %files, and its scriptlets stop
        on removal and restart on update each that runs on its own, all but agentbox-vmnet (whose
        rules keep the VM networks closed) and the services their timers start; of the command
        helper an update restarts only its service, never the socket, which stays bound."""
        named = [v for v in vars(host_units).values() if isinstance(v, str)
                 and v.endswith((".service", ".timer", ".socket"))]
        self.assertEqual(sorted(named), sorted(host_units.SHIPPED + host_units.GENERATED))
        self.assertEqual(set(host_units.SHIPPED) & set(host_units.GENERATED), set())
        shipped = sorted(host_units.SHIPPED)
        self.assertEqual(sorted(n for n in os.listdir(UNITS) if n != "agentbox-journal.conf"), shipped)
        install = re.search(r"^install -m 0644 rpm/units/.*?%\{buildroot\}%\{_unitdir\}/$", self.spec,
                            re.MULTILINE | re.DOTALL).group(0)
        self.assertEqual(sorted(re.findall(r"rpm/units/(\S+)", install)), shipped)
        self.assertEqual(sorted(re.findall(r"^%\{_unitdir\}/(agentbox-\S+)$", spec_sections(self.spec, ("files",)),
                                           re.MULTILINE)), shipped)
        started_by_timers = {t.replace(".timer", ".service") for t in shipped if t.endswith(".timer")}
        running = sorted(set(shipped) - {host_units.VMNET, host_units.PORTS} - started_by_timers)
        scriptlets = spec_sections(self.spec, SCRIPTLETS)
        for macro, units in (("systemd_preun", running),
                             ("systemd_postun_with_restart", sorted(set(running) - {host_units.COMMAND_HELPER_SOCKET}))):
            self.assertEqual(sorted(re.search(rf"^%{macro} (.*)$", scriptlets, re.MULTILINE).group(1).split()), units)
        self.assertIn(host_units.COMMAND_HELPER_SOCKET, running)

    def test_the_package_script_removes_the_units_host_units_names_generated(self):
        """rpm/agentbox-package's list of the units agentbox regenerate writes: each VM's (the templates
        of agentbox/footprint.py, the VM's name a pattern) and those agentbox/host_units.py names
        generated (tests/test_rpm_upgrade.py runs regenerate against it)."""
        per_vm = [footprint.UNIT_TEMPLATES[kind].format(vm="*") for kind in footprint.UNIT_KINDS]
        listed = re.search(r'^generated="([^"]*)"', read("rpm", "agentbox-package"), re.MULTILINE).group(1).split()
        self.assertEqual(sorted(listed), sorted(per_vm + list(host_units.GENERATED)))

    def test_the_units_name_the_files_of_the_package(self):
        for name in ("agentbox-web.service", "agentbox-command.service", "agentbox-allowlist-expire.service",
                     "agentbox-container-image-cleanup.service", "agentbox-alert-watch.service"):
            text = read("rpm", "units", name)
            program = re.search(r"^ExecStart=(\S+)", text, re.MULTILINE).group(1)
            self.assertIn(program, (paths.CLI, paths.WEB_BACKEND, paths.COMMAND_HELPER))
            self.assertNotIn("/usr/local", text)
        socket_unit = meaningful(read("rpm", "units", host_units.COMMAND_HELPER_SOCKET))
        self.assertIn(f"ListenStream={paths.COMMAND_SOCKET}", socket_unit)

    def test_the_command_helpers_socket_reaches_only_root_and_the_control_room(self):
        """ADR 0029: the node root:agentbox-web 0660 in root's 0755 directory, which the package's
        tmpfiles entry makes (no RuntimeDirectory=, which goes with the service and the socket with it)."""
        socket_unit = meaningful(read("rpm", "units", host_units.COMMAND_HELPER_SOCKET))
        for line in ("SocketUser=root", f"SocketGroup={activity.CONTROL_ROOM[0]}", "SocketMode=0660",
                     "DirectoryMode=0755", "Accept=no", "WantedBy=sockets.target"):
            self.assertIn(line, socket_unit)
        tmpfiles = meaningful(read("rpm", "agentbox.tmpfiles"))
        self.assertIn(f"d {os.path.dirname(paths.COMMAND_SOCKET)} 0755 root root -", tmpfiles)
        # what a killed command left in TMPDIR goes in time; the private /tmp no longer takes it
        self.assertIn("e /var/lib/agentbox/command-tmp - - - 10d", tmpfiles)
        service = meaningful(read("rpm", "units", host_units.COMMAND_HELPER))
        # a restart stops only the helper, whose commands finish; its log apart from Activity's
        for line in ("KillMode=process", "Restart=on-failure", "SyslogIdentifier=agentbox-command",
                     f"Requires={host_units.COMMAND_HELPER_SOCKET}", "ProtectHome=yes", "PrivateTmp=yes",
                     "ProtectKernelTunables=yes", "ProtectControlGroups=yes"):
            self.assertIn(line, service)
        self.assertNotIn("RuntimeDirectory", "\n".join(service + socket_unit))
        self.assertNotEqual(activity.IDENTIFIER, "agentbox-command")
        self.assertIsNone(activity.SERVICE_UNIT.fullmatch(host_units.COMMAND_HELPER))
        # its directories on the state disk are the package's, root's only
        install = spec_sections(self.spec, ("install",))
        self.assertIn("install -d -m 0700 %{buildroot}%{_sharedstatedir}/agentbox/command-tmp "
                      "%{buildroot}%{_sharedstatedir}/agentbox/command-output", install)
        files = spec_sections(self.spec, ("files",))
        for directory in (paths.COMMAND_TMP, paths.COMMAND_OUTPUT):
            self.assertIn(f"%dir %attr(0700,root,root) %{{_sharedstatedir}}{directory.removeprefix('/var/lib')}",
                          files)

    def test_the_control_room_runs_without_privileges(self):
        """No sudo, no setuid: no new privileges, no capabilities (its port is 1024 or higher), and
        the command helper's socket before it, which it needs not to start."""
        web = meaningful(read("rpm", "units", host_units.WEB))
        for line in ("NoNewPrivileges=yes", "CapabilityBoundingSet=", "RestrictSUIDSGID=yes",
                     f"After=network-online.target {host_units.COMMAND_HELPER_SOCKET}",
                     f"Wants=network-online.target {host_units.COMMAND_HELPER_SOCKET}"):
            self.assertIn(line, web)
        # the command helper is only wanted (without it the Control Room serves and says
        # helper_unavailable); the Own table is required (agentbox-ports.service, see above)
        self.assertEqual([line for line in web if line.startswith("Requires=")],
                         [f"Requires={host_units.PORTS}"])
        self.assertFalse(os.path.exists(os.path.join(RPM, "agentbox-web.sudoers")))
        self.assertNotIn("sudoers", self.spec)
        self.assertNotIn("visudo", self.spec + read("rpm", "agentbox-package"))

    def test_the_service_users_are_those_agentbox_names(self):
        """The users of the Control Room, the proxies, the Feeds and the token service, the one
        gpgv runs as for the build VMs' image, the one of a build VM's virtiofsd, and the group
        that may write into the Activity journal."""
        users, groups = sysusers()
        self.assertEqual(users, {"agentbox-web", "agentbox-proxy", "agentbox-feeds", "agentbox-gh", "agentbox-claude",
                                 "agentbox-gpgv", "agentbox-buildvm"})
        self.assertLessEqual({activity.CONTROL_ROOM[0], activity.PROXY_USER, activity.TOKEN_USER,
                              build_vm.GPGV_USER, build_vm_run.USER}, users)
        # never taken for the owner
        self.assertEqual(set(hoststeps.SERVICE_USERS), users)
        # gpgv's user runs nothing else: no unit, no other module of the package names it
        package = os.path.join(REPO, "agentbox")
        naming = set()
        for name in os.listdir(package):
            if name.endswith(".py"):
                with open(os.path.join(package, name)) as f:
                    if build_vm.GPGV_USER in f.read():
                        naming.add(name)
        self.assertEqual(naming, {"build_vm.py", "hoststeps.py"})
        # nor does virtiofsd's: only build_vm_run.py starts something as it
        naming = set()
        for name in os.listdir(package):
            if name.endswith(".py"):
                with open(os.path.join(package, name)) as f:
                    if build_vm_run.USER in f.read():
                        naming.add(name)
        self.assertEqual(naming, {"build_vm_run.py", "hoststeps.py"})
        self.assertEqual(groups, {activity.JOURNAL_GROUP})
        self.assertIn("install -D -m 0644 rpm/agentbox.sysusers %{buildroot}%{_sysusersdir}/agentbox.conf", self.spec)

    def test_the_runtime_directory_of_the_activity_journal_has_journalds_owner_before_it_starts(self):
        """Else journald's first start per boot chowns the directory and the sockets in it to
        root:systemd-journal, and the proxies cannot connect their stdout."""
        self.assertIn("d /run/systemd/journal.agentbox 0755 root systemd-journal -",
                      meaningful(read("rpm", "agentbox.tmpfiles")))
        self.assertIn("install -D -m 0644 rpm/agentbox.tmpfiles %{buildroot}%{_tmpfilesdir}/agentbox.conf", self.spec)
        self.assertIn("%{_tmpfilesdir}/agentbox.conf", spec_sections(self.spec, ("files",)))
        self.assertIn("%tmpfiles_create agentbox.conf", spec_sections(self.spec, ("post",)))

    def test_the_sign_in_links_are_the_control_rooms_and_only_libvirt_adds_one(self):
        """#137: the directory agentbox sign-in-link writes into and the Control Room reads, at
        every boot: agentbox-web reads and removes, the members of libvirt may only add (no
        read bit, so they cannot list it; sticky bit, so they cannot remove another's link), nobody else reaches it."""
        from agentbox import sign_in_links
        self.assertEqual(meaningful(read("rpm", "agentbox.tmpfiles")),
                         ["d /run/systemd/journal.agentbox 0755 root systemd-journal -",
                          f"d {paths.SIGN_IN_LINKS} 1730 {activity.CONTROL_ROOM[0]} {sign_in_links.LIBVIRT} -",
                          f"d {os.path.dirname(paths.COMMAND_SOCKET)} 0755 root root -",
                          "e /var/lib/agentbox/command-tmp - - - 10d"])
        self.assertEqual(sign_in_links.LIBVIRT, hoststeps.LIBVIRT_GROUP)

    def test_it_requires_what_a_host_needs(self):
        requires = set(re.findall(r"^Requires:\s+(\S+)", self.spec, re.MULTILINE))
        # the dependencies the parent spec (#73) names
        self.assertLessEqual({"libvirt-daemon-kvm", "qemu-img", "virt-install", "podman", "nftables", "firewalld",
                              "socat", "openssl", "python3"}, requires)
        # and no sudo: the Control Room reaches root through the command helper (ADR 0029)
        self.assertNotIn("sudo", "".join(requires) + " ".join(re.findall(r"^(?:Build)?Requires\S*:\s+(\S+)",
                                                                           self.spec, re.MULTILINE)))
        # and the programs agentbox setup runs for the Host steps (agentbox/hoststeps.py)
        self.assertLessEqual({"shadow-utils", "e2fsprogs", "systemd", "firewalld"}, requires)
        # and what checks the build VMs' image (agentbox/build_vm.py)
        self.assertLessEqual({"/usr/bin/gpgv", "/usr/bin/setpriv", "/usr/bin/unshare", "fedora-gpg-keys", "qemu-img"},
                             requires)

    def test_it_builds_installs_and_removes_the_selinux_policy_module(self):
        """The module of the build VMs' virtiofsd (selinux/, tests/test_selinux.py): compiled
        against the Fedora it is built for, installed into the targeted policy on install and
        update and removed with the package, by selinux-policy's macros, not agentbox-package."""
        self.assertIn("selinux-policy-devel", re.findall(r"^BuildRequires:\s+(\S+)", self.spec, re.MULTILINE))
        self.assertIn("make -C selinux -f %{_datadir}/selinux/devel/Makefile NAME=targeted agentbox.pp",
                      spec_sections(self.spec, ("build",)))
        self.assertIn("install -D -m 0644 selinux/agentbox.pp "
                      "%{buildroot}%{_datadir}/selinux/packages/targeted/agentbox.pp", self.spec)
        self.assertIn("%{_datadir}/selinux/packages/targeted/agentbox.pp", spec_sections(self.spec, ("files",)))
        selinux = [line for line in spec_sections(self.spec, SCRIPTLETS).splitlines() if "selinux" in line]
        self.assertEqual(selinux, ["%selinux_modules_install -s targeted "
                                   "%{_datadir}/selinux/packages/targeted/agentbox.pp",
                                   "%selinux_modules_uninstall -s targeted agentbox"])
        # in %post on install and update, in %postun, whose macro removes it only when the
        # package goes ($1 = 0)
        sections, current = {}, None
        for line in self.spec.splitlines():
            m = re.match(r"^%(\w+)$", line)
            if m and m.group(1) in SCRIPTLETS + ("prep", "build", "install", "check", "files"):
                current = m.group(1)
            elif current:
                sections.setdefault(current, []).append(line)
        self.assertEqual([n for n, lines in sections.items() if any("%selinux_modules_install" in x for x in lines)],
                         ["post"])
        self.assertEqual([n for n, lines in sections.items()
                          if any("%selinux_modules_uninstall" in x for x in lines)], ["postun"])
        self.assertNotIn("semodule", read("rpm", "agentbox-package"))
        requires = re.findall(r"^Requires(\([^)]*\))?:\s+(\S+)", self.spec, re.MULTILINE)
        self.assertLessEqual({("", "selinux-policy-targeted"), ("", "policycoreutils"),
                              ("(post)", "policycoreutils"), ("(post)", "libselinux-utils"),
                              ("(postun)", "policycoreutils")}, set(requires))

    def test_it_carries_the_license_of_the_repository(self):
        self.assertRegex(self.spec, r"(?m)^License:\s+MIT$")
        self.assertRegex(self.spec, r"(?m)^%license LICENSE$")

    def test_the_version_comes_from_the_version_file(self):
        self.assertRegex(self.spec, r"(?m)^Version:\s+@VERSION@$")
        self.assertIn('sed "s/@VERSION@/$version/"', read("rpm", "build.sh"))
        self.assertIn('release=$(tr -d \'[:space:]\' < "$src/VERSION")', read("rpm", "build.sh"))

    def test_the_scriptlets_enable_start_and_open_nothing(self):
        """No preset on install (it could also disable what an existing Host has enabled), no
        firewall, no agentbox call; on update and removal never the rules of the VM networks.
        Neither does agentbox-package, which they call."""
        scriptlets = without_systemctl_calls(spec_sections(self.spec, SCRIPTLETS))
        script = without_systemctl_calls("\n".join(meaningful(read("rpm", "agentbox-package"))))
        for text in (scriptlets, script):
            for forbidden in ("systemctl", "firewall-cmd", "nft ", "%{_bindir}/agentbox", "/usr/bin/agentbox",
                              "agentbox setup", "vmnet"):
                self.assertNotIn(forbidden, text)
        self.assertNotRegex(scriptlets, r"%systemd_(user_)?post\b")
        # beyond rpm's macros the scriptlets only call agentbox-package and systemd-update-helper
        for forbidden in ("chattr", "sha256sum", "rm ", "mv ", "/run/"):
            self.assertNotIn(forbidden, scriptlets)
        self.assertEqual(set(re.findall(r"agentbox-package ([a-z-]+)", scriptlets)),
                         {"proxy-code-snapshot", "nocow-directories", "generated-units",
                          "forget-generated-units", "proxy-code-restart"})
        self.assertIn("install -m 0755 rpm/agentbox-package %{buildroot}%{_libexecdir}/", self.spec)
        self.assertIn("%{_libexecdir}/agentbox-package", spec_sections(self.spec, ("files",)))
        self.assertEqual(paths.PACKAGE_SCRIPT, "/usr/libexec/agentbox-package")
        self.assertIn("%systemd_preun agentbox-web.service agentbox-command.socket agentbox-command.service "
                      "agentbox-alert-watch.service agentbox-allowlist-expire.timer "
                      "agentbox-container-image-cleanup.timer", scriptlets)
        self.assertIn("%systemd_postun_with_restart agentbox-web.service agentbox-command.service "
                      "agentbox-alert-watch.service agentbox-allowlist-expire.timer "
                      "agentbox-container-image-cleanup.timer", scriptlets)


class PackageScriptTest(unittest.TestCase):
    """The subcommands of rpm/agentbox-package as the scriptlets call them, with its paths under a
    temporary directory and stand-ins for systemctl and chattr that record their arguments."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.units = os.path.join(self.dir, "etc", "systemd", "system")
        for sub in ("etc/systemd/system", "var/lib/agentbox/images", "var/lib/agentbox/vms", "run",
                    "usr/libexec", "usr/lib/agentbox/agentbox", "bin"):
            os.makedirs(os.path.join(self.dir, sub))
        for name in ("systemctl", "chattr"):
            with open(os.path.join(self.dir, "bin", name), "w") as f:
                # a program named in the file "fails" fails
                f.write(f'#!/bin/sh\necho "{name} $*" >> "{self.dir}/calls"\n'
                        f'grep -qxF {name} "{self.dir}/fails" 2>/dev/null && exit 1\nexit 0\n')
            os.chmod(os.path.join(self.dir, "bin", name), 0o755)
        self.script = read("rpm", "agentbox-package")
        for path in ("/etc/", "/var/lib/", "/run/", "/usr/"):
            self.script = self.script.replace(path, self.dir + path)

    def run_script(self, subcommand):
        """(exit code, stdout, stderr, the calls of the stand-ins)."""
        r = subprocess.run(["/bin/sh", "-c", self.script, "agentbox-package", subcommand], capture_output=True,
                           text=True, env={"PATH": os.path.join(self.dir, "bin") + ":/usr/bin:/bin"})
        try:
            with open(os.path.join(self.dir, "calls")) as f:
                calls = f.read().splitlines()
            os.remove(os.path.join(self.dir, "calls"))
        except FileNotFoundError:
            calls = []
        return r.returncode, r.stdout, r.stderr, calls

    def fails(self, *names):
        with open(os.path.join(self.dir, "fails"), "w") as f:
            f.write("".join(name + "\n" for name in names))

    def write(self, rel, text="x\n"):
        with open(os.path.join(self.dir, rel), "w") as f:
            f.write(text)

    def read(self, rel):
        with open(os.path.join(self.dir, rel)) as f:
            return f.read()

    def exists(self, rel):
        return os.path.exists(os.path.join(self.dir, rel))

    def test_only_empty_disk_directories_lose_copy_on_write(self):
        self.write("var/lib/agentbox/vms/work-data.qcow2")
        self.fails("chattr")         # as on a file system other than btrfs: nothing said
        self.assertEqual(self.run_script("nocow-directories"),
                         (0, "", "", [f"chattr +C {self.dir}/var/lib/agentbox/images"]))

    def test_the_proxies_restart_only_when_their_code_changed_and_a_failed_restart_stays_pending(self):
        for rel in ("libexec/agentbox-proxy", "libexec/agentbox-suspicious", "lib/agentbox/agentbox/__init__.py",
                    "lib/agentbox/agentbox/list_records.py", "lib/agentbox/agentbox/proxy_log.py"):
            self.write("usr/" + rel)
        self.assertEqual(self.run_script("proxy-code-snapshot"), (0, "", "", []))
        # the same code: nothing restarts
        self.assertEqual(self.run_script("proxy-code-restart"), (0, "", "", []))
        self.assertFalse(self.exists("run/agentbox-proxy-code"))
        # other code (an update that stopped half way and is done again keeps the first hash),
        # and the restart fails: it stays pending
        self.run_script("proxy-code-snapshot")
        snapshot = self.read("run/agentbox-proxy-code")
        self.write("usr/lib/agentbox/agentbox/proxy_log.py", "y\n")
        self.run_script("proxy-code-snapshot")
        self.assertEqual(self.read("run/agentbox-proxy-code"), snapshot)
        self.fails("systemctl")
        self.assertEqual(self.run_script("proxy-code-restart"),
                         (0, "", "agentbox: the proxies keep the old code; the next update restarts them again\n",
                          ["systemctl try-restart agentbox-proxy-*.service"]))
        self.assertTrue(self.exists("run/agentbox-proxy-restart"))
        self.assertFalse(self.exists("run/agentbox-proxy-code"))
        # the next update, whatever it changes, restarts them
        self.fails()
        self.assertEqual(self.run_script("proxy-code-restart"),
                         (0, "", "", ["systemctl try-restart agentbox-proxy-*.service"]))
        self.assertFalse(self.exists("run/agentbox-proxy-restart"))

    def test_the_generated_units_are_named_and_forgotten(self):
        generated = ("agentbox-proxy-work.socket", "agentbox-proxy-work.service", "agentbox-ghvm-work@.service",
                     "agentbox-maintenance.timer", "agentbox-build@.service")
        kept = ("agentbox-web.service", "agentbox-vmnet.service", "other.service")
        for name in generated + kept:
            self.write("etc/systemd/system/" + name, "[Unit]\n")
        code, out, err, calls = self.run_script("generated-units")
        # without the templates, whose instances end on their own
        self.assertEqual((code, sorted(out.split()), err, calls),
                         (0, ["agentbox-maintenance.timer", "agentbox-proxy-work.service",
                              "agentbox-proxy-work.socket"], "", []))
        self.assertEqual(self.run_script("forget-generated-units"), (0, "", "", ["systemctl daemon-reload"]))
        self.assertEqual(sorted(os.listdir(self.units)), sorted(kept))

    def test_without_the_unit_directory_nothing_is_done(self):
        os.rmdir(self.units)
        self.assertEqual(self.run_script("generated-units"), (0, "", "", []))
        self.assertEqual(self.run_script("forget-generated-units"), (0, "", "", []))

    def test_an_unknown_subcommand_is_refused(self):
        self.assertEqual(self.run_script("setup")[0], 2)


@unittest.skipUnless(STATE, "only in the installation test (rpm/install-test.sh)")
class InstalledTest(unittest.TestCase):
    """The installed RPM, as root in a fresh Fedora container."""

    @classmethod
    def setUpClass(cls):
        # without the documentation, which Fedora's containers do not install (tsflags=nodocs)
        cls.files = {path for path in subprocess.run(["rpm", "-ql", "agentbox"], capture_output=True, text=True,
                                                     check=True).stdout.splitlines()
                     if not path.startswith("/usr/share/doc/")}
        cls.release = read("VERSION").strip()

    def assertOwned(self, path, owner, group, mode):
        st = os.lstat(path)
        self.assertEqual((pwd.getpwuid(st.st_uid).pw_name, grp.getgrgid(st.st_gid).gr_name, oct(stat.S_IMODE(st.st_mode))),
                         (owner, group, oct(mode)), path)

    def run_as(self, user, argv, env=None, **kwargs):
        return subprocess.run(argv, capture_output=True, text=True, timeout=120, user=user, group=user,
                              extra_groups=[], env=env or {"PATH": "/usr/bin", "LANG": "C.UTF-8"}, **kwargs)

    def installed_paths(self):
        """agentbox.paths as the installed package sees itself (no AGENTBOX_ROOT)."""
        code = ("import json, sys; sys.path.insert(0, '/usr/lib/agentbox'); from agentbox import paths; "
                "print(json.dumps({k: getattr(paths, k) for k in ('PREFIX', 'INSTALLED', 'CLI', 'VERSION', "
                "'PROXY', 'TOKEND', 'FEEDS_PROGRAM', 'SUSPICIOUS', 'WEB_BACKEND', 'PACKAGE_SCRIPT', 'WEB_UI', "
                "'VM_SOURCE', 'SEED_LISTS', 'CONF', 'STATE', 'SYSTEMD')}))")
        r = subprocess.run(["/usr/bin/python3", "-I", "-c", code], capture_output=True, text=True, check=True,
                           env={"PATH": "/usr/bin"})
        return json.loads(r.stdout)

    def test_the_files_lie_where_agentbox_paths_names_them(self):
        p = self.installed_paths()
        self.assertEqual((p["PREFIX"], p["INSTALLED"], p["CLI"], p["CONF"], p["STATE"], p["SYSTEMD"]),
                         ("/usr", True, "/usr/bin/agentbox", "/etc/agentbox", "/var/lib/agentbox",
                          "/etc/systemd/system"))
        named = [p[k] for k in ("CLI", "VERSION", "PROXY", "TOKEND", "FEEDS_PROGRAM", "SUSPICIOUS", "WEB_BACKEND",
                                "PACKAGE_SCRIPT")]
        named += [os.path.join(p["WEB_UI"], "index.html"), os.path.join(p["VM_SOURCE"], "vm", "Containerfile")]
        named += [os.path.join(p["SEED_LISTS"], name) for name in SEEDS]
        for path in named:
            self.assertIn(path, self.files)
            self.assertTrue(os.path.isfile(path), path)

    def test_the_starters_run_python3_isolated(self):
        """ADR 0006: root-owned, not writable by others, and -I keeps PYTHONPATH and the current
        directory out of the import path."""
        for path in ["/usr/bin/agentbox"] + [f"/usr/libexec/{name}" for name in PROGRAMS]:
            self.assertOwned(path, "root", "root", 0o755)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.readline().rstrip("\n"), STARTER, path)
        self.assertOwned("/usr/libexec/agentbox-readings", "root", "root", 0o644)

    def test_it_holds_the_files_of_this_commit(self):
        """Byte for byte, so nothing rewrote a shebang or a guest file on the way."""
        pairs = [(os.path.join(REPO, "bin", "agentbox"), "/usr/bin/agentbox"),
                 (os.path.join(REPO, "VERSION"), "/usr/lib/agentbox/VERSION"),
                 (os.path.join(REPO, "web", "agentbox-readings"), "/usr/libexec/agentbox-readings"),
                 (PACKAGE_SCRIPT, "/usr/libexec/agentbox-package")]
        pairs += [(os.path.join(REPO, d, name), f"/usr/libexec/{name}") for name, d in PROGRAMS.items()]
        pairs += [(os.path.join(REPO, "agentbox", n), f"/usr/lib/agentbox/agentbox/{n}")
                  for n in os.listdir(os.path.join(REPO, "agentbox")) if n.endswith(".py")]
        pairs += [(os.path.join(REPO, "proxy", n), f"/usr/share/agentbox/lists/{n}") for n in SEEDS]
        pairs += [(os.path.join(REPO, "github-app", n), f"/usr/share/agentbox/vm/github-app/{n}") for n in GUEST_TOOLS]
        for top, _, names in os.walk(os.path.join(REPO, "vm")):
            for n in names:
                rel = os.path.relpath(os.path.join(top, n), REPO)
                pairs.append((os.path.join(REPO, rel), f"/usr/share/agentbox/vm/{rel}"))
        ui = os.path.join(REPO, "web", "ui", "dist")
        for top, _, names in os.walk(ui):
            for n in names:
                rel = os.path.relpath(os.path.join(top, n), ui)
                pairs.append((os.path.join(ui, rel), f"/usr/share/agentbox/web/ui/{rel}"))
        for source, installed in pairs:
            self.assertIn(installed, self.files)
            with open(source, "rb") as a, open(installed, "rb") as b:
                self.assertEqual(a.read(), b.read(), installed)
            # executable exactly where the repository has it so
            self.assertEqual(bool(os.stat(installed).st_mode & 0o111), bool(os.stat(source).st_mode & 0o111),
                             installed)

    def test_owners_and_modes(self):
        """Everything root's and writable only by root; the directories the services read are
        their group's."""
        for path, (owner, group, mode) in DIRECTORIES.items():
            self.assertIn(path, self.files)
            self.assertOwned(path, owner, group, mode)
        for path in self.files:
            st = os.lstat(path)
            if path not in DIRECTORIES:
                self.assertEqual((st.st_uid, st.st_gid), (0, 0), path)
            self.assertEqual(st.st_mode & 0o022, 0, path)
            self.assertFalse(stat.S_ISLNK(st.st_mode), path)

    def test_reports_the_release(self):
        """The installed CLI reports the file VERSION of this commit, which at a Release is its
        tag; the package carries the same version."""
        tag = os.environ.get("AGENTBOX_RPM_TAG", "")
        if tag:
            self.assertEqual(f"v{self.release}", tag)
        r = self.run_as("nobody", ["/usr/bin/agentbox", "version"])
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, f"agentbox {self.release}\n", ""))
        version = subprocess.run(["rpm", "-q", "--qf", "%{VERSION}", "agentbox"], capture_output=True, text=True,
                                 check=True).stdout
        self.assertEqual(version, self.release.replace("-", "~"))

    def test_creates_the_service_users(self):
        users, groups = sysusers()
        for name in users:
            user = pwd.getpwnam(name)
            self.assertLess(user.pw_uid, 1000, name)
            self.assertIn(user.pw_shell, ("/usr/sbin/nologin", "/sbin/nologin"), name)
        for name in groups:
            self.assertLess(grp.getgrnam(name).gr_gid, 1000, name)

    def test_the_license_is_installed(self):
        """Also where documentation is left out (tsflags=nodocs, as in this container)."""
        path = "/usr/share/licenses/agentbox/LICENSE"
        self.assertIn(path, self.files)
        self.assertOwned(path, "root", "root", 0o644)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), read("LICENSE"))
        r = subprocess.run(["rpm", "-q", "--qf", "%{LICENSE}", "agentbox"], capture_output=True, text=True, check=True)
        self.assertEqual(r.stdout, "MIT")

    def test_the_activity_journal_admits_only_root_and_its_group(self):
        """The drop-in for the Activity namespace's sockets (ADR 0007), where systemd reads it for
        the instance agentbox of the journald socket its own package ships."""
        dropin = "/usr/lib/systemd/system/systemd-journald@agentbox.socket.d/agentbox-journal.conf"
        self.assertIn(dropin, self.files)
        self.assertOwned(dropin, "root", "root", 0o644)
        self.assertTrue(os.path.isfile("/usr/lib/systemd/system/systemd-journald@.socket"))
        with open(dropin, encoding="utf-8") as f:
            self.assertEqual(meaningful(f.read()), ["[Socket]", "SocketMode=0660", "SocketGroup=agentbox-journal"])
        grp.getgrnam("agentbox-journal")

    def test_installing_wrote_no_host_setup_and_enabled_nothing(self):
        """Between the snapshots before and after `dnf install`: new or changed paths are the
        package's own files, the user and group databases, the library cache (glibc's
        trigger for anything installed in /usr/lib) and SELinux's policy store, with the policy
        compiled from it (the package's policy module, test_the_selinux_policy_module_is_in_the_policy).
        Nothing else in /etc (no Host setup, password, certificate, Settings or lists, no unit
        enabled, no firewall rule), nothing in /var/lib/agentbox."""
        before, after = self.snapshot("before"), self.snapshot("after")
        system = {f"/etc/{name}{suffix}" for name in ("passwd", "group", "shadow", "gshadow")
                  for suffix in ("", "-")} | {"/etc/.pwd.lock", "/etc/ld.so.cache"}
        changed = sorted(path for path, entry in after.items()
                         if before.get(path) != entry and path not in self.files and path not in system
                         and not path.startswith(SELINUX_STORE))
        self.assertEqual(changed, [])
        self.assertEqual([path for path in before if path not in after and not path.startswith(SELINUX_STORE)], [])
        self.assertEqual(sorted(p for p in after if p.startswith("/etc/agentbox/")),
                         ["/etc/agentbox/claude", "/etc/agentbox/github", "/etc/agentbox/web"])
        self.assertEqual(sorted(p for p in after if p.startswith("/var/lib/agentbox/")),
                         ["/var/lib/agentbox/command-output", "/var/lib/agentbox/command-tmp",
                          "/var/lib/agentbox/images", "/var/lib/agentbox/vms"])
        self.assertFalse(any(p.startswith(("/etc/systemd/system/", "/etc/firewalld/")) and before.get(p) != after[p]
                             for p in after))

    def snapshot(self, name):
        """path -> (type, mode, owner, group, size, time, link target); for directories only
        type, mode and owners, since adding an entry changes their size and time."""
        out = {}
        with open(os.path.join(STATE, name), encoding="utf-8", errors="surrogateescape") as f:
            for line in f:
                path, kind, mode, owner, group, size, time, target = line.rstrip("\n").split("\t")
                out[path] = (kind, mode, owner, group) if kind == "d" else (kind, mode, owner, group, size, time,
                                                                          target)
        return out

    def test_the_selinux_policy_module_is_in_the_policy(self):
        """semodule compiled it into this Fedora's targeted policy (SELinux is disabled in a
        container, so nothing loads it): its file context, and in the policy file the one new
        rule for a VM's QEMU, svirt_t's connect to the build VMs' virtiofsd, and nothing more
        of svirt_t's than towards unconfined_service_t, whose sockets stay closed to it."""
        self.assertOwned("/usr/share/selinux/packages/targeted/agentbox.pp", "root", "root", 0o644)
        modules = subprocess.run(["semodule", "-l"], capture_output=True, text=True, check=True).stdout.split()
        self.assertIn("agentbox", modules)
        with open("/etc/selinux/targeted/contexts/files/file_contexts", encoding="utf-8") as f:
            self.assertIn(f"{build_vm_run.SELINUX_RUN_FILES}\t{build_vm_run.SELINUX_RUN_LABEL}",
                          f.read().splitlines())
        import setools
        policy = max(glob.glob("/etc/selinux/targeted/policy/policy.*"), key=lambda p: int(p.rsplit(".", 1)[1]))
        found = setools.SELinuxPolicy(policy)
        domain = build_vm_run.SELINUX_DOMAIN

        def perms(source, target, tclass=None):
            out = {}
            for rule in setools.TERuleQuery(found, ruletype=("allow",), source=source, target=target,
                                            tclass=[tclass] if tclass else None, source_indirect=True,
                                            target_indirect=True).results():
                out.setdefault(str(rule.tclass), set()).update(rule.perms)
            return out

        to_domain, to_unconfined = perms("svirt_t", domain), perms("svirt_t", "unconfined_service_t")
        self.assertIn("connectto", to_domain["unix_stream_socket"])
        self.assertNotIn("connectto", to_unconfined.get("unix_stream_socket", set()))
        added = {c: p - to_unconfined.get(c, set()) for c, p in to_domain.items() if p - to_unconfined.get(c, set())}
        self.assertEqual(added, {"unix_stream_socket": {"connectto"}})
        # systemd starts it from virtiofsd's file, with NoNewPrivileges
        self.assertLessEqual({"transition", "siginh"}, perms("init_t", domain, "process")["process"])
        self.assertIn("nnp_transition", perms("init_t", domain, "process2")["process2"])
        self.assertIn("entrypoint", perms(domain, "bin_t", "file")["file"])

    def test_the_scriptlets_start_and_open_nothing(self):
        """As rpm runs them (macros expanded): no preset on install, units stopped and disabled
        only on removal and restarted only on update, never the rules of the VM networks."""
        scripts = ""
        for path in (os.path.join(STATE, "scripts"), "/usr/libexec/agentbox-package"):
            with open(path, encoding="utf-8") as f:
                scripts += without_systemctl_calls("\n".join(meaningful(f.read()))) + "\n"
        for forbidden in ("systemctl", "firewall-cmd", "install-system-units", "agentbox-vmnet", "/usr/bin/agentbox"):
            self.assertNotIn(forbidden, scripts)
        verbs = set(re.findall(r"systemd-update-helper (\S+)", scripts))
        self.assertLessEqual(verbs, {"remove-system-units", "mark-restart-system-units"})

    def test_root_running_it_leaves_the_package_as_installed(self):
        """Compiled when built: root running the CLI writes no bytecode next to it."""
        for argv in (["/usr/bin/agentbox", "version"], ["/usr/bin/agentbox", "version", "--json"]):
            subprocess.run(argv, capture_output=True, timeout=60, env={"PATH": "/usr/bin:/usr/sbin"})
        r = subprocess.run(["rpm", "-V", "agentbox"], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        for top, dirs, names in os.walk("/usr/lib/agentbox"):
            for n in dirs + names:
                self.assertIn(os.path.join(top, n), self.files)

    def test_the_control_room_backend_runs_as_its_user(self):
        r = self.run_as("agentbox-web", ["/usr/libexec/agentbox-web", "--hash-password"],
                        input="a password of twenty characters\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.strip())

    def test_the_detection_self_test_passes_from_the_installed_files(self):
        """The check agentbox setup runs before it changes anything: the installed proxy and
        classifier with the lists a new Host starts with."""
        with tempfile.TemporaryDirectory() as lists:
            for name in ("watchlist.json", "legitimate.json"):
                shutil.copy(f"/usr/share/agentbox/lists/{name}", lists)
            os.chmod(lists, 0o755)
            r = self.run_as("agentbox-proxy", ["/usr/libexec/agentbox-suspicious", "--self-test"],
                            env={"PATH": "/usr/bin", "LANG": "C.UTF-8", "AGENTBOX_CONF_DIR": lists})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


def tree(*tops):
    """path -> (type, mode, owner, group, sha256 or link target, time) of everything under tops."""
    out = {}
    for top in tops:
        for folder, dirs, names in os.walk(top):
            for name in [""] + dirs + names:
                path = os.path.join(folder, name) if name else folder
                st = os.lstat(path)
                if stat.S_ISREG(st.st_mode):
                    with open(path, "rb") as f:
                        what = hashlib.sha256(f.read()).hexdigest()
                elif stat.S_ISLNK(st.st_mode):
                    what = os.readlink(path)
                else:
                    what = None
                out[path] = (stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid, what,
                             None if stat.S_ISDIR(st.st_mode) else st.st_mtime_ns)
    return out


@unittest.skipUnless(SETUP, "only in the installation test's container, after InstalledTest (rpm/install-test.sh)")
class InstalledSetupTest(unittest.TestCase):
    """`agentbox setup` of the installed RPM, twice, as root on the container's files, users and
    groups. systemd, firewalld and libvirt do not run in a container: systemctl, firewall-cmd and
    virsh are the fakes of the CLI tests (tests/test_setup.py checks what goes through them)."""

    OWNER = "owner"
    # the units setup enables itself (agentbox/hoststeps.py, agentbox/setup.py)
    ENABLED = ["agentbox-alert-watch.service", "agentbox-allowlist-expire.timer", "agentbox-command.socket",
               "agentbox-container-image-cleanup.timer",
               "agentbox-vmnet.service", "agentbox-ports.service", "agentbox-web.service",
               "libvirt-guests.service"]
    WATCHED = ("/etc", "/var/lib/agentbox", "/var/lib/systemd")
    JOURNAL = "/run/systemd/journal.agentbox"

    @classmethod
    def setUpClass(cls):
        subprocess.run(["useradd", "--create-home", cls.OWNER], check=True)
        cls.fakes = tempfile.mkdtemp()
        os.makedirs(os.path.join(cls.fakes, "bin"))
        for name, program in (("systemctl", "fake_systemctl.py"), ("firewall-cmd", "fake_firewall_cmd.py"),
                              ("virsh", "fake_virsh.py"), ("nft", "fake_nft.py"), ("ufw", "fake_ufw.py"),
                              ("firewall-offline-cmd", "fake_firewall_offline_cmd.py"), ("ip", "fake_ip.py")):
            path = os.path.join(cls.fakes, "bin", name)
            with open(path, "w") as f:
                f.write(f'#!/bin/sh\nexec python3 -B "{os.path.join(REPO, "tests", program)}" "$@"\n')
            os.chmod(path, 0o755)
        # the state journald's first start leaves when the directory was root:root: all of it
        # root:systemd-journal (not socket: agentbox would write there, and nothing reads it here).
        # %post made the directory already, so it is set back explicitly.
        os.makedirs(cls.JOURNAL, exist_ok=True)
        os.chown(cls.JOURNAL, 0, 0)
        for name in ("stdout", "dev-log"):
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.bind(os.path.join(cls.JOURNAL, name))
            os.chmod(os.path.join(cls.JOURNAL, name), 0o666)
            os.chown(os.path.join(cls.JOURNAL, name), 0, grp.getgrnam("systemd-journal").gr_gid)
        # a new Host: no VMs in libvirt
        cls.scenario(vms={"work": {"defined": False}, "priv": {"defined": False}},
                     systemctl_active=["firewalld.service"])
        cls.first = cls.setup("--password-stdin", "--cert-name", "rpm-test", stdin="a password of twenty characters\n")
        cls.first_calls = cls.calls()
        # what the first run started runs, and the first Feeds are there
        cls.scenario(vms={"work": {"defined": False}, "priv": {"defined": False}}, systemctl_active=cls.ENABLED)
        os.makedirs("/var/lib/agentbox/feeds", exist_ok=True)
        with open("/var/lib/agentbox/feeds/status.json", "w") as f:
            f.write("{}\n")
        cls.after_first = tree(*cls.WATCHED)
        os.remove(os.path.join(cls.fakes, "calls.jsonl"))
        cls.second = cls.setup()
        cls.after_second = tree(*cls.WATCHED)

    @classmethod
    def scenario(cls, **s):
        with open(os.path.join(cls.fakes, "scenario.json"), "w") as f:
            json.dump(s, f)

    @classmethod
    def setup(cls, *args, stdin=""):
        env = {"PATH": os.path.join(cls.fakes, "bin") + ":/usr/bin:/usr/sbin", "LANG": "C.UTF-8",
               "SUDO_USER": cls.OWNER, "FAKE_DIR": cls.fakes, "FAKE_VIRSH_DIR": cls.fakes}
        r = subprocess.run(["/usr/bin/agentbox", "setup", *args], capture_output=True, text=True, env=env,
                           input=stdin, timeout=600)
        return r.returncode, r.stdout, r.stderr

    @classmethod
    def calls(cls):
        try:
            with open(os.path.join(cls.fakes, "calls.jsonl")) as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []

    def fake_state(self, name):
        with open(os.path.join(self.fakes, name)) as f:
            return json.load(f)

    def assertOwned(self, path, owner, group, mode):
        st = os.lstat(path)
        self.assertEqual((pwd.getpwuid(st.st_uid).pw_name, grp.getgrgid(st.st_gid).gr_name,
                          oct(stat.S_IMODE(st.st_mode))), (owner, group, oct(mode)), path)

    def test_both_runs_succeed(self):
        self.assertEqual(self.first[0], 0, self.first[1] + self.first[2])
        self.assertIn("Host set up: Local-only", self.first[1])
        self.assertEqual(self.second[0], 0, self.second[1] + self.second[2])
        self.assertIn("Host setup unchanged: Local-only", self.second[1])
        self.assertIn("\nActivity journal: up to date\n", self.second[1])

    def test_the_running_activity_journal_admits_only_root_and_its_group(self):
        for name in ("stdout", "dev-log"):
            self.assertOwned(os.path.join(self.JOURNAL, name), "root", "agentbox-journal", 0o660)
        self.assertOwned(self.JOURNAL, "root", "systemd-journal", 0o755)

    def test_proxies_that_lost_their_log_stream_restart(self):
        self.assertIn(["try-restart", "agentbox-proxy-*.service", "agentbox-web.service"],
                      [c["argv"] for c in self.first_calls if c["cmd"] == "systemctl"])

    def test_the_owner_controls_the_vms_and_may_write_activity(self):
        libvirt = grp.getgrnam("libvirt")
        self.assertIn(self.OWNER, libvirt.gr_mem)
        primary = {u.pw_name for u in pwd.getpwall() if u.pw_gid == libvirt.gr_gid}
        self.assertEqual(sorted(grp.getgrnam("agentbox-journal").gr_mem), sorted(set(libvirt.gr_mem) | primary))

    def test_the_host_setup_and_the_control_rooms_files(self):
        with open("/etc/agentbox/host.json") as f:
            self.assertEqual(json.load(f), {"mode": "local", "bind": "127.0.0.1", "web_port": 8800,
                                            "cert_name": "rpm-test", "owner_user": self.OWNER})
        self.assertOwned("/etc/agentbox/host.json", "root", "root", 0o644)
        self.assertOwned("/etc/agentbox/web/password", "root", "agentbox-web", 0o640)
        self.assertOwned("/etc/agentbox/web/key.pem", "root", "agentbox-web", 0o640)
        self.assertOwned("/etc/agentbox/web/cert.pem", "root", "agentbox-web", 0o644)

    def test_the_lists_of_a_new_host_become_its_records(self):
        for record in SEEDS:
            self.assertOwned(f"/etc/agentbox/{record}", "root", "root", 0o644)
            # the Release's entries, added at the first setup
            with open(f"/etc/agentbox/{record}") as a, open(f"/usr/share/agentbox/lists/{record}") as b:
                self.assertEqual([{**e, "added": 0} for e in json.load(a)["entries"]], json.load(b)["entries"],
                                 record)
        self.assertOwned("/etc/agentbox/harmless", "root", "root", 0o644)

    def test_the_files_of_the_host_steps(self):
        # Builds need nothing of the owner's (#113): no build.conf
        self.assertFalse(os.path.lexists("/etc/agentbox/build.conf"))
        with open("/etc/sysconfig/libvirt-guests") as f:
            self.assertIn("ON_BOOT=ignore\n", f.read())
        for path in ("/etc/sysconfig/libvirt-guests", "/etc/agentbox/vm-input.nft", "/etc/agentbox/ports.nft"):
            self.assertOwned(path, "root", "root", 0o644)
        # the units regenerate wrote name the package's programs
        for name in os.listdir("/etc/systemd/system"):
            path = os.path.join("/etc/systemd/system", name)
            if name.startswith("agentbox-") and os.path.isfile(path):
                with open(path) as f:
                    for program in re.findall(r"^ExecStart=(/\S+)", f.read(), re.MULTILINE):
                        self.assertTrue(os.path.isfile(program), f"{name}: {program}")

    def test_the_units_and_the_zone_of_the_vm_networks(self):
        self.assertLessEqual(set(self.ENABLED), set(self.fake_state("systemctl.json")["enabled"]))
        libvirt = self.fake_state("firewall.json")["permanent"]["libvirt"]
        self.assertEqual(sorted(libvirt["ports"]), ["443/tcp", "53/tcp", "53/udp", "9100/tcp", "9101/tcp"])
        self.assertNotIn("ssh", libvirt["services"])
        self.assertFalse(any(c["cmd"] == "firewall-cmd" and any("rich-rule" in a for a in c["argv"])
                             for c in self.first_calls))

    def test_a_second_run_changes_nothing(self):
        changed = sorted(p for p in set(self.after_first) | set(self.after_second)
                         if self.after_first.get(p) != self.after_second.get(p))
        self.assertEqual(changed, [])
        changing = [c for c in self.calls()
                    if (c["cmd"] == "firewall-cmd" and any(a.startswith(("--add-", "--remove-")) or a == "--reload"
                                                           for a in c["argv"]))
                    or (c["cmd"] == "systemctl" and c["argv"][0] not in ("is-enabled", "is-active", "enable")
                        and c["argv"] != ["reload-or-restart", "agentbox-ports.service"])
                    or (c["cmd"] == "systemctl" and c["argv"][0] == "enable" and set(c["argv"]) & set(self.ENABLED))]
        self.assertEqual(changing, [])

    def test_the_package_stays_as_installed(self):
        r = subprocess.run(["rpm", "-V", "agentbox"], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
