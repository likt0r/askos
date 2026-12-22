"""The .deb (deb/, ADR 0031, #317) and its installation test.

PackageTest needs only the repository: the shared files it takes from the RPM's one place,
its own sysusers file, the dependencies, the Control Room UI, Fedora's keys, the AppArmor
rule and the nftables drop-in, and that the build and release workflows carry it.

MaintainerScriptTest runs the maintainer scripts with stand-ins on PATH, on a temporary
directory: what each dpkg argument makes them call, mapped from the RPM's scriptlets.

InstalledTest is the installation test. deb/install-test.sh runs it as root in a fresh
Ubuntu 26.04 container right after installing the .deb, with AGENTBOX_DEB_STATE naming the
directory of its snapshots (CI, on every pull request); anywhere else it skips. It checks
the installed paths, owners and modes, the `python3 -I` starters, the reported version, the
membership of libvirt-qemu in agentbox-qemu, and that installing wrote no Host setup and
enabled, started or opened nothing.

InstalledSetupTest runs after it in the same container (deb/install-test.sh sets
AGENTBOX_DEB_SETUP as well): the installed `agentbox setup`, twice, as root on the real
files, users and groups, with systemctl, virsh, nft, ufw and the other external programs
faked (no systemd, libvirt or firewall runs there).

Run from the repo root: python3 -m unittest discover -s tests
"""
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
from agentbox import activity, build_vm, build_vm_run, digests, footprint, generate, host_units, hoststeps, paths  # noqa: E402

DEB = os.path.join(REPO, "deb")
RPM = os.path.join(REPO, "rpm")
UNITS = os.path.join(RPM, "units")
STATE = os.environ.get("AGENTBOX_DEB_STATE", "")
# only in a throwaway container, after InstalledTest: it changes /etc of the machine it runs on
SETUP = STATE and os.environ.get("AGENTBOX_DEB_SETUP") and os.geteuid() == 0 and (
    os.path.exists("/run/.containerenv") or os.path.exists("/.dockerenv"))
STARTER = "#!/usr/bin/python3 -I"
# the programs in libexec (agentbox-readings is loaded by agentbox-web, not run)
PROGRAMS = {"agentbox-proxy": "proxy", "agentbox-suspicious": "proxy", "agentbox-feeds": "proxy",
            "agentbox-gh-tokend": "github-app", "agentbox-claude-route": "github-app", "agentbox-web": "web",
            "agentbox-command": "web"}
# what vm/Containerfile copies from outside vm/ (the build context is the repository)
GUEST_TOOLS = ("agentbox-gh-token", "git-credential-agentbox", "gh")
SEEDS = ("allowlist.json", "watchlist.json", "legitimate.json")
# the package's directories in /etc and /var/lib: (owner, group, mode), as the RPM's
DIRECTORIES = {"/etc/agentbox": ("root", "root", 0o755),
               "/etc/agentbox/web": ("root", "agentbox-web", 0o750),
               "/etc/agentbox/github": ("root", "agentbox-gh", 0o750),
               "/etc/agentbox/claude": ("root", "agentbox-claude", 0o750),
               "/var/lib/agentbox": ("root", "root", 0o755),
               "/var/lib/agentbox/images": ("root", "root", 0o711),
               "/var/lib/agentbox/vms": ("root", "root", 0o711),
               "/var/lib/agentbox/command-tmp": ("root", "root", 0o700),
               "/var/lib/agentbox/command-output": ("root", "root", 0o700)}
# what the scriptlets do beyond the macros (agentbox.paths.PACKAGE_SCRIPT), the same script as
# the RPM's
PACKAGE_SCRIPT = os.path.join(RPM, "agentbox-package")
# the units the package's scripts stop and disable on removal, and restart on update
REMOVED_UNITS = ["agentbox-web.service", "agentbox-command.socket", "agentbox-command.service",
                 "agentbox-alert-watch.service", "agentbox-allowlist-expire.timer",
                 "agentbox-container-image-cleanup.timer"]
RESTARTED_UNITS = [u for u in REMOVED_UNITS if u != "agentbox-command.socket"]
# Ubuntu's nftables.service includes /usr/lib/systemd/system/nftables.service.d/*.conf
NFTABLES_DROPIN = "/usr/lib/systemd/system/nftables.service.d/agentbox.conf"
# the .deb's AppArmor rule, a conffile
APPARMOR_RULE = "/etc/apparmor.d/abstractions/libvirt-qemu.d/agentbox"
# Fedora's keys the .deb carries (#317, ADR 0031), where paths.RPM_GPG names them on Ubuntu
FEDORA_KEYS = "/usr/share/agentbox/fedora-keys"
# Each bundled key's fingerprint, as fedoraproject.org/security publishes it: a key replaced or a
# second one added is a new trust anchor of the build VMs' image check
FEDORA_KEY_FINGERPRINTS = {"44": "36F612DCF27F7D1A48A835E4DBFCF71C6D9F90A6",
                           "45": "4F50A6114CD5C6976A7F1179655A4B02F577861E"}
# Depends, mapped from each of the spec's requirements (the issue's table): firewalld has no
# Ubuntu counterpart (an Ubuntu Host needs none, ADR 0030), fedora-gpg-keys neither (the .deb
# carries Fedora's keys itself), nor SELinux and the tools of its policy module (on Ubuntu
# AppArmor confines QEMU, and the .deb brings the rule of #314 instead)
RPM_TO_DEB = {"python3": {"python3"}, "systemd": {"systemd"},
              "libvirt-daemon-kvm": {"libvirt-daemon-system", "qemu-system-x86"},
              "libvirt-client": {"libvirt-clients"}, "qemu-img": {"qemu-utils"}, "virt-install": {"virtinst"},
              "/usr/bin/setpriv": {"util-linux"}, "/usr/bin/unshare": {"util-linux"}, "iproute": {"iproute2"},
              "shadow-utils": {"passwd"}, "fedora-gpg-keys": set(), "firewalld": set(),
              "podman": {"podman"}, "skopeo": {"skopeo"}, "/usr/bin/gpgv": {"gpgv"}, "virtiofsd": {"virtiofsd"},
              "xorriso": {"xorriso"}, "nftables": {"nftables"}, "socat": {"socat"}, "openssl": {"openssl"},
              "curl": {"curl"}, "e2fsprogs": {"e2fsprogs"}, "selinux-policy-targeted": set(),
              "policycoreutils": set(), "libselinux-utils": set()}
# and the .deb's own: libvirt's confinement and the rule of #314, and dnsmasq for libvirt's
# networks, which libvirt-daemon-system only recommends
DEB_ONLY = {"apparmor", "dnsmasq-base"}


def read(*parts):
    with open(os.path.join(REPO, *parts), encoding="utf-8") as f:
        return f.read()


def meaningful(text):
    """The lines that do something: no comments, no blank lines."""
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def control():
    """deb/control as {field: value}, its continuations joined."""
    fields, name = {}, None
    for line in read("deb", "control").splitlines():
        if line[:1] in (" ", "\t") and name:
            fields[name] += " " + line.strip()
        elif ":" in line:
            name, _, value = line.partition(":")
            fields[name] = value.strip()
    return fields


def depends():
    return {d.strip().split()[0] for d in control()["Depends"].split(",")}


def fedora_releases():
    """The Fedora releases the packages are for: the RPM workflow's matrix, and the release
    fedora-bootc's tag names (the key the build VMs' image check needs)."""
    matrix = re.search(r"fedora: \[([^\]]*)\]", read(".github", "workflows", "rpm.yml")).group(1)
    return {r.strip().strip("'\"") for r in matrix.split(",")} | {digests.UPSTREAM["fedora-bootc"][1]}


class PackageTest(unittest.TestCase):
    """The .deb's files, from the repository."""

    @classmethod
    def setUpClass(cls):
        cls.build = read("deb", "build.sh")

    def test_the_shared_files_come_from_the_rpms_one_place(self):
        """The units, the shared sysusers file, tmpfiles and agentbox-package are staged from
        rpm/, never copied into deb/: the equal check is that there is one file."""
        for rel in ("rpm/units", "rpm/agentbox.sysusers", "rpm/agentbox.tmpfiles", "rpm/agentbox-package"):
            self.assertIn(rel, self.build)
            self.assertIn(rel, read("rpm", "agentbox.spec"))
        for name in ("agentbox.sysusers", "agentbox.tmpfiles", "agentbox-package"):
            self.assertFalse(os.path.exists(os.path.join(DEB, name)), name)
        self.assertFalse(os.path.isdir(os.path.join(DEB, "units")))

    def test_the_deb_only_sysusers_file_is_outside_the_shared_one(self):
        """libvirt-qemu into agentbox-qemu (#313, ADR 0031): an `m` line in the shared file
        would create a libvirt-qemu user on Fedora."""
        self.assertEqual(meaningful(read("deb", "agentbox-qemu.sysusers")),
                         ["m libvirt-qemu agentbox-qemu"])
        self.assertNotIn("libvirt-qemu", read("rpm", "agentbox.sysusers"))
        self.assertNotIn("agentbox-qemu", read("rpm", "agentbox.spec"))
        self.assertIn("deb/agentbox-qemu.sysusers", self.build)
        self.assertIn("/usr/lib/sysusers.d/agentbox-qemu.conf", self.build)

    def test_the_package_brings_the_units_setup_enables(self):
        shipped = sorted(n for n in os.listdir(UNITS) if n != "agentbox-journal.conf")
        self.assertEqual(shipped, sorted(host_units.SHIPPED))
        self.assertIn("rpm/units", self.build)
        self.assertIn("rpm/units/agentbox-journal.conf", self.build)

    def test_the_control_room_ui_comes_from_ci(self):
        """ADR 0011: CI builds it once from the lockfile; both packages take the same build."""
        self.assertIn("[<ui-build>]", self.build)
        self.assertIn('ui=${2:-$src/web/ui/dist}', self.build)
        self.assertIn("[ -f \"$ui/index.html\" ]", self.build)
        self.assertIn("Source1:        agentbox-ui-%{version}.tar.gz", read("rpm", "agentbox.spec"))

    def test_it_installs_the_apparmor_rule_as_a_conffile(self):
        """#314: apt remove keeps it (a package file, not the Host's), apt purge takes it."""
        self.assertIn("apparmor/libvirt-qemu.d/agentbox", self.build)
        self.assertIn(APPARMOR_RULE, self.build)
        self.assertEqual(meaningful(read("deb", "conffiles")), [APPARMOR_RULE])
        releasing = read("docs", "releasing.md")
        self.assertIn("`apt remove` keeps it", releasing)
        self.assertIn("`apt purge agentbox` removes it", releasing)

    def test_it_installs_the_nftables_dropin(self):
        """#316: Ubuntu's nftables.service flushes the ruleset; the drop-in loads the Own
        tables again."""
        self.assertIn("rpm/nftables.service.d/agentbox.conf", self.build)
        self.assertIn('"$tree/usr/lib/systemd/system/nftables.service.d/"', self.build)
        self.assertEqual(os.path.dirname(NFTABLES_DROPIN) + "/", "/usr/lib/systemd/system/nftables.service.d/")

    def test_it_carries_fedoras_keys_itself(self):
        """#317, ADR 0031: for every Fedora release the packages are for, so a Release that
        moves fedora-bootc does not wait for Ubuntu's frozen distribution-gpg-keys."""
        releases = fedora_releases()
        self.assertIn("44", releases)
        files = sorted(os.listdir(os.path.join(DEB, "fedora-keys")))
        self.assertEqual(files, sorted(f"RPM-GPG-KEY-fedora-{r}-primary" for r in releases))
        for name in files:
            with open(os.path.join(DEB, "fedora-keys", name), encoding="utf-8") as f:
                self.assertTrue(f.readline().startswith("-----BEGIN PGP PUBLIC KEY BLOCK-----"), name)
        self.assertIn("deb/fedora-keys/RPM-GPG-KEY-fedora-*-primary", self.build)
        self.assertIn(FEDORA_KEYS, self.build)
        # where Ubuntu's Host facts read them (agentbox/paths.py)
        self.assertEqual(paths.RPM_GPG,
                         FEDORA_KEYS if paths.DISTRIBUTION == "ubuntu" else "/etc/pki/rpm-gpg")

    @unittest.skipUnless(shutil.which("gpg"), "gpg is not installed: the keys' fingerprints are not checked")
    def test_fedoras_keys_are_the_published_ones_and_only_those(self):
        """Every fingerprint in each file, primary keys and subkeys: exactly the published one."""
        self.assertEqual(sorted(os.listdir(os.path.join(DEB, "fedora-keys"))),
                         sorted(f"RPM-GPG-KEY-fedora-{r}-primary" for r in FEDORA_KEY_FINGERPRINTS))
        for release, fingerprint in FEDORA_KEY_FINGERPRINTS.items():
            with tempfile.TemporaryDirectory() as home:
                r = subprocess.run(["gpg", "--batch", "--no-options", "--homedir", home, "--show-keys",
                                    "--with-colons", "--with-fingerprint",
                                    os.path.join(DEB, "fedora-keys", f"RPM-GPG-KEY-fedora-{release}-primary")],
                                   capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            records = [line.split(":") for line in r.stdout.splitlines()]
            self.assertEqual([f[0] for f in records if f[0] in ("pub", "sub", "sec", "ssb")], ["pub"], release)
            self.assertEqual([f[9] for f in records if f[0] == "fpr"], [fingerprint], release)

    def test_it_requires_what_a_host_needs(self):
        """Each of the RPM's requirements is mapped (a new one needs a decision here), and
        Depends is exactly what they map to, with the .deb's own."""
        requires = set(re.findall(r"^Requires(?:\([^)]*\))?:\s+(\S+)", read("rpm", "agentbox.spec"), re.MULTILINE))
        self.assertEqual(requires, set(RPM_TO_DEB))
        self.assertEqual(depends(), set().union(*RPM_TO_DEB.values()) | DEB_ONLY)
        for absent in ("firewalld", "sudo", "distribution-gpg-keys", "fedora-gpg-keys"):
            self.assertNotIn(absent, depends())

    def test_the_architecture_is_amd64(self):
        """Not all: the Host's facts name x86_64 only, and qemu-system-x86 is a dependency."""
        self.assertEqual(control()["Architecture"], "amd64")

    def test_the_version_comes_from_the_version_file(self):
        self.assertEqual(control()["Version"], "@VERSION@")
        self.assertIn("release=$(tr -d '[:space:]' < \"$src/VERSION\")", self.build)
        # rpm cannot hold "-" in a version either: both map it to a pre-release that sorts first
        self.assertIn("version=${release//-/\\~}", self.build)
        self.assertIn('mkdir -p "$out"\ndpkg-deb --build --root-owner-group "$tree" '
                      '"$out/agentbox_${version}_amd64.deb"', self.build)

    def test_the_maintainer_scripts_carry_the_package_logic(self):
        """Every subcommand of agentbox-package the RPM's scriptlets call has its place in
        the .deb's scripts, and the .deb adds only steps outside its rule."""
        scripts = "\n".join(read("deb", "scripts", n) for n in ("preinst", "postinst", "prerm", "postrm"))
        spec = read("rpm", "agentbox.spec")
        for subcommand in ("proxy-code-snapshot", "nocow-directories", "generated-units",
                           "forget-generated-units", "proxy-code-restart"):
            self.assertIn(f"agentbox-package {subcommand}", scripts)
            self.assertIn(f"agentbox-package {subcommand}", spec)
        # the AppArmor reload is the .deb's own, in postinst, never a restart of libvirtd
        self.assertIn("apparmor_parser -r", read("deb", "scripts", "postinst"))
        self.assertNotIn("apparmor", spec)
        self.assertNotIn("libvirtd", scripts.replace("never restart libvirtd", ""))
        # no Fedora macro or helper
        self.assertNotIn("systemd-update-helper", scripts)
        self.assertNotIn("%", "\n".join(meaningful(scripts)))

    def test_the_license_is_installed(self):
        self.assertIn('"$source/LICENSE" "$tree/usr/share/doc/agentbox/copyright"', self.build)

    def test_the_ci_workflow_builds_installs_and_updates_it(self):
        workflow = read(".github", "workflows", "deb.yml")
        for step in ("deb/build.sh", "deb/install-test.sh", "deb/upgrade-test.sh"):
            self.assertIn(step, workflow)
        self.assertIn("ubuntu:26.04", workflow)

    def test_the_release_workflow_attaches_it_and_its_sha256(self):
        release = read(".github", "workflows", "release.yml")
        self.assertIn("deb/build.sh", release)
        self.assertIn("agentbox_*_amd64.deb", release)
        self.assertIn("sha256sum agentbox-*.noarch.rpm agentbox_*_amd64.deb agentbox-ui-*.tar.gz > SHA256SUMS",
                      release)


class MaintainerScriptTest(unittest.TestCase):
    """The .deb's maintainer scripts with stand-ins for what they call, on a temporary
    directory: the RPM's scriptlet count becomes dpkg's arguments."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        os.makedirs(os.path.join(self.dir, "bin"))
        self.calls = os.path.join(self.dir, "calls")
        for name in ("agentbox-package", "systemd-sysusers", "systemd-tmpfiles", "chgrp",
                     "deb-systemd-invoke", "systemctl", "apparmor_parser"):
            path = os.path.join(self.dir, "bin", name)
            with open(path, "w") as f:
                f.write('#!/bin/sh\n'
                        f'{{ printf "%s" "{name}"; printf "\\t%s" "$@"; printf "\\n"; }} >> "{self.calls}"\n'
                        'if [ "' + name + '" = agentbox-package ] && [ "$1" = generated-units ]; then\n'
                        '    echo agentbox-proxy-work.service\n'
                        'fi\n'
                        'exit 0\n')
            os.chmod(path, 0o755)
        for sub in ("etc/agentbox/web", "etc/agentbox/github", "etc/agentbox/claude",
                    "etc/apparmor.d/libvirt", "sys/module/apparmor/parameters",
                    "usr/lib/sysusers.d", "usr/lib/tmpfiles.d"):
            os.makedirs(os.path.join(self.dir, sub))

    def script(self, name):
        """The script with every Host path under the temporary directory."""
        text = read("deb", "scripts", name)
        for path, replacement in (
                ("/usr/libexec/agentbox-package", os.path.join(self.dir, "bin", "agentbox-package")),
                ("/usr/lib/sysusers.d", os.path.join(self.dir, "usr/lib/sysusers.d")),
                ("/usr/lib/tmpfiles.d", os.path.join(self.dir, "usr/lib/tmpfiles.d")),
                ("/etc/agentbox", os.path.join(self.dir, "etc/agentbox")),
                ("/etc/apparmor.d", os.path.join(self.dir, "etc/apparmor.d")),
                ("/sys/module/apparmor/parameters", os.path.join(self.dir, "sys/module/apparmor/parameters"))):
            text = text.replace(path, replacement)
        return text

    def run_script(self, name, *args):
        r = subprocess.run(["/bin/sh", "-c", self.script(name), name, *args], capture_output=True,
                           text=True, env={"PATH": os.path.join(self.dir, "bin") + ":/usr/bin:/bin"})
        try:
            with open(self.calls) as f:
                calls = [line.split("\t") for line in f.read().splitlines()]
            os.remove(self.calls)
        except FileNotFoundError:
            calls = []
        return r.returncode, calls

    def test_a_first_install_creates_users_and_directories_and_nothing_else(self):
        self.assertEqual(self.run_script("postinst", "configure", ""), (0, [
            ["systemd-sysusers", self.dir + "/usr/lib/sysusers.d/agentbox.conf"],
            ["systemd-sysusers", self.dir + "/usr/lib/sysusers.d/agentbox-qemu.conf"],
            ["systemd-tmpfiles", "--create", self.dir + "/usr/lib/tmpfiles.d/agentbox.conf"],
            ["chgrp", "agentbox-web", self.dir + "/etc/agentbox/web"],
            ["chgrp", "agentbox-gh", self.dir + "/etc/agentbox/github"],
            ["chgrp", "agentbox-claude", self.dir + "/etc/agentbox/claude"],
            ["agentbox-package", "nocow-directories"],
            ["systemctl", "daemon-reload"],
            ["agentbox-package", "proxy-code-restart"]]))

    def test_an_update_restarts_what_runs_and_the_proxies(self):
        """No nocow again (a first install only); the units and then the proxies restart."""
        code, calls = self.run_script("postinst", "configure", "0.1.0")
        self.assertEqual(code, 0)
        self.assertEqual(calls[-2:], [["deb-systemd-invoke", "try-restart", *RESTARTED_UNITS],
                                      ["agentbox-package", "proxy-code-restart"]])
        self.assertNotIn(["agentbox-package", "nocow-directories"], calls)

    def test_an_update_reloads_systemd_before_anything_restarts(self):
        """The update replaced the units and the nftables.service drop-in: try-restart alone
        would run the new programs under the unit definitions systemd still holds."""
        code, calls = self.run_script("postinst", "configure", "0.1.0")
        self.assertEqual(code, 0)
        self.assertEqual(calls[-3:], [["systemctl", "daemon-reload"],
                                      ["deb-systemd-invoke", "try-restart", *RESTARTED_UNITS],
                                      ["agentbox-package", "proxy-code-restart"]])
        self.assertEqual(calls.count(["systemctl", "daemon-reload"]), 1)

    def test_an_update_snapshots_the_proxy_code_and_an_install_does_not(self):
        self.assertEqual(self.run_script("preinst", "install", ""),
                         (0, []))
        self.assertEqual(self.run_script("preinst", "upgrade", "0.1.0", "0.2.0"),
                         (0, [["agentbox-package", "proxy-code-snapshot"]]))

    def test_removal_stops_and_disables_the_units_and_the_generated_ones(self):
        code, calls = self.run_script("prerm", "remove")
        self.assertEqual(code, 0)
        self.assertEqual(calls, [
            ["deb-systemd-invoke", "stop", *REMOVED_UNITS],
            ["systemctl", "--no-reload", "disable", *REMOVED_UNITS],
            ["agentbox-package", "generated-units"],
            ["deb-systemd-invoke", "stop", "agentbox-proxy-work.service"],
            ["systemctl", "--no-reload", "disable", "agentbox-proxy-work.service"],
            ["agentbox-package", "forget-generated-units"]])
        # an update removes nothing
        self.assertEqual(self.run_script("prerm", "upgrade", "0.2.0"), (0, []))

    def test_nothing_of_the_hosts_goes_on_remove_or_purge(self):
        for action in ("remove", "purge"):
            code, calls = self.run_script("postrm", action)
            self.assertEqual((code, calls), (0, [["systemctl", "daemon-reload"]]))
        for name in ("prerm", "postrm"):
            text = "\n".join(meaningful(read("deb", "scripts", name)))
            self.assertNotRegex(text, r"\brm\b|\bmv\b")
            for kept in ("/etc/agentbox", "/var/lib/agentbox"):
                self.assertNotIn(kept, text)

    def apparmor_on(self):
        """AppArmor enabled, and a libvirt profile with its .files include, as virt-aa-helper
        writes them for a domain."""
        profile = os.path.join(self.dir, "etc/apparmor.d/libvirt/libvirt-1234")
        with open(profile, "w") as f:
            f.write("profile libvirt-1234 {\n  #include <libvirt/libvirt-1234.files>\n}\n")
        with open(profile + ".files", "w") as f:
            f.write('  "/var/lib/agentbox/vms/work-data.qcow2" rwk,\n')
        with open(os.path.join(self.dir, "sys/module/apparmor/parameters/enabled"), "w") as f:
            f.write("Y\n")
        return profile

    def test_the_apparmor_profiles_are_reloaded_and_libvirtd_never_restarted(self):
        """Each profile, not its .files include (no profile of its own)."""
        profile = self.apparmor_on()
        for version in ("", "0.1.0"):
            code, calls = self.run_script("postinst", "configure", version)
            self.assertEqual(code, 0)
            self.assertEqual([c for c in calls if c[0] == "apparmor_parser"], [["apparmor_parser", "-r", profile]])
            self.assertEqual([c for c in calls if c[0] == "systemctl"], [["systemctl", "daemon-reload"]])

    def test_purge_reloads_the_apparmor_profiles_without_the_rule(self):
        """dpkg deletes the conffile before postrm purge; the profiles libvirt loaded keep the
        rule until they are replaced. On remove the conffile stays, so nothing is reloaded."""
        profile = self.apparmor_on()
        self.assertEqual(self.run_script("postrm", "purge"),
                         (0, [["systemctl", "daemon-reload"], ["apparmor_parser", "-r", profile]]))
        self.assertEqual(self.run_script("postrm", "remove"), (0, [["systemctl", "daemon-reload"]]))

    def test_postinst_and_postrm_reload_the_profiles_alike(self):
        """One function, in both scripts (postrm runs after the package's files are gone)."""
        function = re.compile(r"^reload_libvirt_profiles\(\) \{\n.*?^\}\n", re.MULTILINE | re.DOTALL)
        found = [function.findall(read("deb", "scripts", name)) for name in ("postinst", "postrm")]
        self.assertEqual(len(found[0]), 1)
        self.assertEqual(found[0], found[1])

    def test_without_apparmor_nothing_is_parsed(self):
        profile = self.apparmor_on()
        with open(os.path.join(self.dir, "sys/module/apparmor/parameters/enabled"), "w") as f:
            f.write("N\n")
        for name, args in (("postinst", ("configure", "")), ("postrm", ("purge",))):
            code, calls = self.run_script(name, *args)
            self.assertEqual(code, 0)
            self.assertNotIn("apparmor_parser", [c[0] for c in calls], profile)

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


@unittest.skipUnless(STATE, "only in the installation test (deb/install-test.sh)")
class InstalledTest(unittest.TestCase):
    """The installed .deb, as root in a fresh Ubuntu 26.04 container."""

    @classmethod
    def setUpClass(cls):
        cls.files = {path for path in subprocess.run(["dpkg-query", "-L", "agentbox"], capture_output=True,
                                                    text=True, check=True).stdout.splitlines() if path}
        cls.release = read("VERSION").strip()

    def assertOwned(self, path, owner, group, mode):
        st = os.lstat(path)
        self.assertEqual((pwd.getpwuid(st.st_uid).pw_name, grp.getgrgid(st.st_gid).gr_name, oct(stat.S_IMODE(st.st_mode))),
                         (owner, group, oct(mode)), path)

    def run_as(self, user, argv, env=None, **kwargs):
        return subprocess.run(argv, capture_output=True, text=True, timeout=120, user=user,
                              extra_groups=[], env=env or {"PATH": "/usr/bin", "LANG": "C.UTF-8"}, **kwargs)

    def installed_paths(self):
        """agentbox.paths as the installed package sees itself (no AGENTBOX_ROOT)."""
        code = ("import json, sys; sys.path.insert(0, '/usr/lib/agentbox'); from agentbox import paths; "
                "print(json.dumps({k: getattr(paths, k) for k in ('PREFIX', 'INSTALLED', 'CLI', 'VERSION', "
                "'PROXY', 'TOKEND', 'FEEDS_PROGRAM', 'SUSPICIOUS', 'WEB_BACKEND', 'PACKAGE_SCRIPT', 'WEB_UI', "
                "'VM_SOURCE', 'SEED_LISTS', 'CONF', 'STATE', 'SYSTEMD', 'RPM_GPG')}))")
        r = subprocess.run(["/usr/bin/python3", "-I", "-c", code], capture_output=True, text=True, check=True,
                           env={"PATH": "/usr/bin"})
        return json.loads(r.stdout)

    def test_the_files_lie_where_agentbox_paths_names_them(self):
        p = self.installed_paths()
        self.assertEqual((p["PREFIX"], p["INSTALLED"], p["CLI"], p["CONF"], p["STATE"], p["SYSTEMD"],
                          p["RPM_GPG"]),
                         ("/usr", True, "/usr/bin/agentbox", "/etc/agentbox", "/var/lib/agentbox",
                          "/etc/systemd/system", FEDORA_KEYS))
        named = [p[k] for k in ("CLI", "VERSION", "PROXY", "TOKEND", "FEEDS_PROGRAM", "SUSPICIOUS", "WEB_BACKEND",
                                "PACKAGE_SCRIPT")]
        named += [os.path.join(p["WEB_UI"], "index.html"), os.path.join(p["VM_SOURCE"], "vm", "Containerfile")]
        named += [os.path.join(p["SEED_LISTS"], name) for name in SEEDS]
        named += [os.path.join(p["RPM_GPG"], f"RPM-GPG-KEY-fedora-{r}-primary") for r in fedora_releases()]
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
                 (PACKAGE_SCRIPT, "/usr/libexec/agentbox-package"),
                 (os.path.join(REPO, "apparmor", "libvirt-qemu.d", "agentbox"), APPARMOR_RULE),
                 (os.path.join(RPM, "nftables.service.d", "agentbox.conf"), NFTABLES_DROPIN),
                 (os.path.join(REPO, "README.md"), "/usr/share/agentbox/README.md")]
        pairs += [(os.path.join(REPO, d, name), f"/usr/libexec/{name}") for name, d in PROGRAMS.items()]
        pairs += [(os.path.join(REPO, "agentbox", n), f"/usr/lib/agentbox/agentbox/{n}")
                  for n in os.listdir(os.path.join(REPO, "agentbox")) if n.endswith(".py")]
        pairs += [(os.path.join(REPO, "proxy", n), f"/usr/share/agentbox/lists/{n}") for n in SEEDS]
        pairs += [(os.path.join(REPO, "github-app", n), f"/usr/share/agentbox/vm/github-app/{n}") for n in GUEST_TOOLS]
        pairs += [(os.path.join(DEB, "fedora-keys", n), f"{FEDORA_KEYS}/{n}")
                  for n in os.listdir(os.path.join(DEB, "fedora-keys"))]
        # the files both packages ship, from the RPM's one place, and the .deb's own sysusers file
        pairs += [(os.path.join(UNITS, n), f"/usr/lib/systemd/system/{n}")
                  for n in os.listdir(UNITS) if n != "agentbox-journal.conf"]
        pairs += [(os.path.join(UNITS, "agentbox-journal.conf"),
                   "/usr/lib/systemd/system/systemd-journald@agentbox.socket.d/agentbox-journal.conf"),
                  (os.path.join(RPM, "agentbox.sysusers"), "/usr/lib/sysusers.d/agentbox.conf"),
                  (os.path.join(RPM, "agentbox.tmpfiles"), "/usr/lib/tmpfiles.d/agentbox.conf"),
                  (os.path.join(DEB, "agentbox-qemu.sysusers"), "/usr/lib/sysusers.d/agentbox-qemu.conf")]
        for top, dirs, names in os.walk(os.path.join(REPO, "vm")):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for n in names:
                rel = os.path.relpath(os.path.join(top, n), REPO)
                pairs.append((os.path.join(REPO, rel), f"/usr/share/agentbox/vm/{rel}"))
        ui = os.path.join(REPO, "web", "ui", "dist")
        for top, dirs, names in os.walk(ui):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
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
            if not os.path.lexists(path):
                continue
            st = os.lstat(path)
            if path not in DIRECTORIES and not path.startswith("/usr/lib/agentbox/agentbox/__pycache__"):
                self.assertEqual((st.st_uid, st.st_gid), (0, 0), path)
            self.assertEqual(st.st_mode & 0o022, 0, path)
            self.assertFalse(stat.S_ISLNK(st.st_mode), path)

    def test_reports_the_release(self):
        """The installed CLI reports the file VERSION of this commit, which at a Release is its
        tag; the package carries the same version."""
        tag = os.environ.get("AGENTBOX_DEB_TAG", "")
        if tag:
            self.assertEqual(f"v{self.release}", tag)
        r = self.run_as("nobody", ["/usr/bin/agentbox", "version"])
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, f"agentbox {self.release}\n", ""))
        version = subprocess.run(["dpkg-query", "-W", "-f=${Version}", "agentbox"], capture_output=True, text=True,
                                 check=True).stdout
        self.assertEqual(version, self.release.replace("-", "~"))

    def test_creates_the_service_users_and_the_group_of_qemus_files(self):
        users, groups = set(), set()
        for line in meaningful(read("rpm", "agentbox.sysusers")):
            kind, name = line.split()[:2]
            (users if kind == "u" else groups).add(name)
        for name in users:
            user = pwd.getpwnam(name)
            self.assertLess(user.pw_uid, 1000, name)
            self.assertIn(user.pw_shell, ("/usr/sbin/nologin", "/sbin/nologin"), name)
        for name in groups:
            self.assertLess(grp.getgrnam(name).gr_gid, 1000, name)
        # the .deb-only sysusers file: libvirt-qemu in agentbox-qemu, and no other member
        group = grp.getgrnam("agentbox-qemu")
        self.assertEqual(group.gr_mem, ["libvirt-qemu"])

    def test_the_license_is_installed(self):
        path = "/usr/share/doc/agentbox/copyright"
        self.assertIn(path, self.files)
        self.assertOwned(path, "root", "root", 0o644)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), read("LICENSE"))

    def test_the_apparmor_rule_is_a_conffile(self):
        conffiles = subprocess.run(["dpkg-query", "-W", "-f=${Conffiles}", "agentbox"], capture_output=True,
                                   text=True, check=True).stdout
        self.assertIn(APPARMOR_RULE, conffiles)

    def test_the_installed_maintainer_scripts_are_the_debs(self):
        for name in ("preinst", "postinst", "prerm", "postrm"):
            with open(os.path.join(STATE, name), encoding="utf-8") as a, \
                    open(os.path.join(DEB, "scripts", name), encoding="utf-8") as b:
                self.assertEqual(a.read(), b.read(), name)

    def test_the_activity_journal_admits_only_root_and_its_group(self):
        dropin = "/usr/lib/systemd/system/systemd-journald@agentbox.socket.d/agentbox-journal.conf"
        self.assertIn(dropin, self.files)
        self.assertOwned(dropin, "root", "root", 0o644)
        self.assertTrue(os.path.isfile("/usr/lib/systemd/system/systemd-journald@.socket"))
        with open(dropin, encoding="utf-8") as f:
            self.assertEqual(meaningful(f.read()), ["[Socket]", "SocketMode=0660", "SocketGroup=agentbox-journal"])
        grp.getgrnam("agentbox-journal")

    def test_installing_wrote_no_host_setup_and_enabled_nothing(self):
        """Between the snapshots before and after installing the .deb: new or changed paths are
        the package's own files, the user and group databases and the library cache. Nothing
        else in /etc (no Host setup, password, certificate, Settings or lists, no unit enabled,
        no firewall rule), nothing in /var/lib/agentbox."""
        before, after = self.snapshot("before"), self.snapshot("after")
        system = {f"/etc/{name}{suffix}" for name in ("passwd", "group", "shadow", "gshadow")
                  for suffix in ("", "-")} | {"/etc/.pwd.lock", "/etc/ld.so.cache"}
        changed = sorted(path for path, entry in after.items()
                         if before.get(path) != entry and path not in self.files and path not in system)
        self.assertEqual(changed, [])
        self.assertEqual([path for path in before if path not in after], [])
        self.assertEqual(sorted(p for p in after if p.startswith("/etc/agentbox/")),
                         ["/etc/agentbox/claude", "/etc/agentbox/github", "/etc/agentbox/web"])
        self.assertEqual(sorted(p for p in after if p.startswith("/var/lib/agentbox/")),
                         ["/var/lib/agentbox/command-output", "/var/lib/agentbox/command-tmp",
                          "/var/lib/agentbox/images", "/var/lib/agentbox/vms"])
        self.assertFalse(any(p.startswith(("/etc/systemd/system/", "/etc/ufw/")) and before.get(p) != after[p]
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

    def test_the_scripts_start_and_open_nothing(self):
        """No unit enabled or started on install, units stopped and disabled only on removal,
        restarted only on update; never the rules of the VM networks."""
        scripts = ""
        for name in ("preinst", "postinst", "prerm", "postrm"):
            scripts += "\n".join(meaningful(read("deb", "scripts", name))) + "\n"
        for forbidden in ("firewall-cmd", "agentbox-vmnet", "/usr/bin/agentbox", "agentbox setup"):
            self.assertNotIn(forbidden, scripts)
        self.assertNotRegex(scripts, r"systemctl\s+(start|enable|restart)\b")
        self.assertNotIn("ufw", scripts)
        self.assertNotIn("nft ", scripts)

    def test_root_running_it_leaves_the_package_as_installed(self):
        """Compiled when built: root running the CLI writes no bytecode next to it."""
        for argv in (["/usr/bin/agentbox", "version"], ["/usr/bin/agentbox", "version", "--json"]):
            subprocess.run(argv, capture_output=True, timeout=60, env={"PATH": "/usr/bin:/usr/sbin"})
        r = subprocess.run(["dpkg", "-V", "agentbox"], capture_output=True, text=True)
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


@unittest.skipUnless(SETUP, "only in the installation test's container, after InstalledTest (deb/install-test.sh)")
class InstalledSetupTest(unittest.TestCase):
    """`agentbox setup` of the installed .deb, twice, as root on the container's files, users and
    groups. systemd, libvirt and the firewalls do not run in a container: their programs are
    the fakes of the CLI tests."""

    OWNER = "owner"
    # setup leaves libvirt-guests.service alone on Ubuntu (its defaults are the libvirt package's)
    ENABLED = ["agentbox-alert-watch.service", "agentbox-allowlist-expire.timer", "agentbox-command.socket",
               "agentbox-container-image-cleanup.timer",
               "agentbox-vmnet.service", "agentbox-ports.service", "agentbox-web.service"]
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
        os.makedirs(cls.JOURNAL, exist_ok=True)
        os.chown(cls.JOURNAL, 0, 0)
        for name in ("stdout", "dev-log"):
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.bind(os.path.join(cls.JOURNAL, name))
            os.chmod(os.path.join(cls.JOURNAL, name), 0o666)
            os.chown(os.path.join(cls.JOURNAL, name), 0, grp.getgrnam("systemd-journal").gr_gid)
        cls.scenario(vms={"work": {"defined": False}, "priv": {"defined": False}})
        cls.first = cls.setup("--password-stdin", "--cert-name", "deb-test",
                              stdin="a password of twenty characters\n")
        cls.first_calls = cls.calls()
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

    def test_the_host_setup_and_the_control_rooms_files(self):
        with open("/etc/agentbox/host.json") as f:
            self.assertEqual(json.load(f), {"mode": "local", "bind": "127.0.0.1", "web_port": 8800,
                                            "cert_name": "deb-test", "owner_user": self.OWNER})
        self.assertOwned("/etc/agentbox/host.json", "root", "root", 0o644)
        self.assertOwned("/etc/agentbox/web/password", "root", "agentbox-web", 0o640)
        self.assertOwned("/etc/agentbox/web/key.pem", "root", "agentbox-web", 0o640)
        self.assertOwned("/etc/agentbox/web/cert.pem", "root", "agentbox-web", 0o644)

    def test_the_lists_of_a_new_host_become_its_records(self):
        for record in SEEDS:
            self.assertOwned(f"/etc/agentbox/{record}", "root", "root", 0o644)
            with open(f"/etc/agentbox/{record}") as a, open(f"/usr/share/agentbox/lists/{record}") as b:
                self.assertEqual([{**e, "added": 0} for e in json.load(a)["entries"]], json.load(b)["entries"],
                                 record)
        self.assertOwned("/etc/agentbox/harmless", "root", "root", 0o644)

    def test_ubuntu_keeps_libvirts_own_configuration(self):
        """setup writes no /etc/default/libvirt-guests on Ubuntu: it is the libvirt package's."""
        with open("/etc/default/libvirt-guests") as f:
            before = f.read()
        self.assertIn("libvirt-guests keeps its defaults", self.first[1])
        with open("/etc/default/libvirt-guests") as f:
            self.assertEqual(f.read(), before)
        self.assertFalse(os.path.exists("/etc/sysconfig/libvirt-guests"))

    def test_the_units_and_the_zone_of_the_vm_networks(self):
        self.assertLessEqual(set(self.ENABLED), set(self.fake_state("systemctl.json")["enabled"]))

    def test_a_second_run_changes_nothing(self):
        changed = sorted(p for p in set(self.after_first) | set(self.after_second)
                         if self.after_first.get(p) != self.after_second.get(p))
        self.assertEqual(changed, [])


if __name__ == "__main__":
    unittest.main()
