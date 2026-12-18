"""Where Agent Box finds its own files (agentbox/paths.py, ARCHITECTURE.md "Where the files
live"): one layout under the prefix /usr, where the RPM puts it, the files agentbox opens or
runs under AGENTBOX_ROOT in tests.

The CLI and the Control Room backend run from copies installed under the test root the way
the RPM lays them out, so what they name and open is that installation's.

Run from the repo root: python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vm_records  # noqa: E402
from real_cli import AGENTBOX, REPO  # noqa: E402
from test_registry import PRIV_UUID, RegistryTest  # noqa: E402

RELEASE = "1.2.3"
# a path in a unit that is a file of Agent Box (socat and the like are not)
NAMED = re.compile(r"^ExecStart(?:Pre)?=(/\S*agentbox\S*)", re.MULTILINE)


def rpm(prefix):
    """The files the units name, under prefix."""
    return {f"{prefix}/bin/agentbox", f"{prefix}/libexec/agentbox-proxy", f"{prefix}/libexec/agentbox-gh-tokend",
            f"{prefix}/libexec/agentbox-claude-route", f"{prefix}/libexec/agentbox-feeds"}


class InstalledTest(RegistryTest):
    def setUp(self):
        super().setUp()
        vm_records.write(self.root)
        vm_records.write_host_setup(self.root)
        self.scenario(vms={"priv": {"uuid": PRIV_UUID}})

    def install(self, prefix):
        """The CLI as installed under prefix (package, VERSION, starter, Control Room backend);
        returns the starter."""
        lib = self.path(f"{prefix[1:]}/lib/agentbox")
        shutil.copytree(os.path.join(REPO, "agentbox"), os.path.join(lib, "agentbox"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        with open(os.path.join(lib, "VERSION"), "w") as f:
            f.write(RELEASE + "\n")
        os.makedirs(self.path(f"{prefix[1:]}/libexec"))
        for program in ("agentbox-web", "agentbox-command"):
            shutil.copy2(os.path.join(REPO, "web", program), self.path(f"{prefix[1:]}/libexec/{program}"))
        starter = self.path(f"{prefix[1:]}/bin/agentbox")
        os.makedirs(os.path.dirname(starter))
        shutil.copy2(AGENTBOX, starter)
        return starter

    def run_with(self, starter, *args):
        env = {"PATH": os.path.join(self.dir, "bin") + ":" + os.environ["PATH"], "FAKE_VIRSH_DIR": self.dir,
               "FAKE_DIR": self.dir, "AGENTBOX_ROOT": self.root, "LANG": "C.UTF-8", "TZ": "UTC"}
        r = subprocess.run([starter, *args], capture_output=True, text=True, env=env, timeout=60)
        return r.returncode, r.stdout, r.stderr

    def units(self):
        """Every unit agentbox regenerate wrote, by name."""
        directory = self.path("etc/systemd/system")
        units = {}
        for name in os.listdir(directory):
            if os.path.isfile(os.path.join(directory, name)):
                with open(os.path.join(directory, name)) as f:
                    units[name] = f.read()
        return units

    def regenerate(self, starter):
        self.assertEqual(self.run_with(starter, "regenerate")[::2], (0, ""))
        return self.units()

    def named(self, units):
        return {path for text in units.values() for path in NAMED.findall(text)}

    def test_a_checkout_names_the_files_of_the_rpm(self):
        self.assertEqual(self.named(self.regenerate(AGENTBOX)), rpm("/usr"))

    def test_the_rpm_installation_names_its_own_files_and_reads_its_version(self):
        starter = self.install("/usr")
        self.assertEqual(self.named(self.regenerate(starter)), rpm("/usr"))
        self.assertEqual(self.run_with(starter, "version"), (0, f"agentbox {RELEASE}\n", ""))

    def test_the_classifier_it_runs_is_the_one_of_its_installation(self):
        for name, starter in (("checkout", AGENTBOX), ("rpm", self.install("/usr"))):
            with self.subTest(name):
                self.assertEqual(self.run_with(starter, "check-domain", "example.org"),
                                 (127, "", f"agentbox: {self.root}/usr/libexec/agentbox-suspicious is missing\n"))

    def test_the_control_room_calls_and_serves_the_files_of_its_installation(self):
        self.install("/usr")
        backend = self.path("usr/libexec/agentbox-web")
        env = {"PATH": os.environ["PATH"], "AGENTBOX_ROOT": self.root, "LANG": "C.UTF-8"}
        out = subprocess.run([sys.executable, "-I", "-c", """if True:
            import importlib.machinery, importlib.util, json, sys
            loader = importlib.machinery.SourceFileLoader("agentbox_web", sys.argv[1])
            web = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(web)
            print(json.dumps([web.COMMAND_SOCKET, web.UI, web.release()]))
            """, backend], capture_output=True, text=True, env=env, timeout=60, check=True).stdout
        self.assertEqual(json.loads(out), ["/run/agentbox-command/socket",
                                           f"{self.root}/usr/share/agentbox/web/ui", RELEASE])

    def test_the_command_helper_runs_the_package_of_its_installation(self):
        """Its starter finds the installed package (and without systemd's socket ends there)."""
        self.install("/usr")
        r = subprocess.run([sys.executable, "-I", self.path("usr/libexec/agentbox-command")], capture_output=True,
                           text=True, timeout=60, env={"PATH": os.environ["PATH"], "AGENTBOX_ROOT": self.root,
                                                       "AGENTBOX_COMMAND_TEST_CALLER": "agentbox-web:990:990"})
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertEqual(r.stderr, "agentbox-command: no listening socket from systemd (agentbox-command.socket)\n")


class CheckoutTest(unittest.TestCase):
    """A checkout's CLI names the RPM's files, not its own, which need not be there: without
    AGENTBOX_ROOT it changes nothing, it only reads.

    In process, with every way to the Host cut off: no test root, so the guard applies, but
    every command and the Activity journal replaced by recorders, so even a broken guard
    reaches nothing real. Root is pretended, so the root check lets every command through."""

    def setUp(self):
        sys.path.insert(0, REPO)
        self.addCleanup(sys.path.remove, REPO)
        from agentbox import activity, cli, paths
        from agentbox.commands import Result
        self.cli, self.ran, self.recorded = cli, [], []

        @contextlib.contextmanager
        def command(cmd, args, declaration, parse_args):
            self.recorded.append(cmd)
            yield parse_args()

        def journal(*args, **kw):
            raise AssertionError(f"the Activity journal was reached: {args}")

        from dataclasses import replace
        declarations = {n: replace(d, handler=lambda parsed, name=n: self.ran.append(name) or Result({}))
                        for n, d in cli.DECLARATIONS.items()}

        for target, name, value in ((paths, "ROOT", ""), (paths, "INSTALLED", False),
                                    (cli, "DECLARATIONS", declarations),
                                    (activity, "command", command), (activity, "record", journal),
                                    (cli.os, "geteuid", lambda: 0)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def main(self, *args):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            code = self.cli.main(["--actor=test", *args])
        return code, stderr.getvalue()

    def test_commands_that_change_the_host_refuse_before_anything_runs(self):
        for args in (["regenerate"], ["set-settings", "maintenance_time=05:00"], ["create", "lab"], ["setup"],
                     ["reset-check"], ["maintenance"], ["build", "base"], ["allow", "work", "example.org"],
                     ["pair", "work"]):
            with self.subTest(args=args):
                self.assertEqual(self.main(*args), (
                    1, f"agentbox: {args[0]}: this agentbox is not installed ({REPO}) and does not change the "
                       "Host, its units would name files that need not exist here; use the installed one: "
                       f"sudo agentbox {' '.join(args)}\n"))
        self.assertEqual((self.ran, self.recorded), ([], []))

    def test_reading_still_works(self):
        self.assertEqual(self.main("version"), (0, ""))
        self.assertEqual(self.ran, ["version"])


class SystemTest(unittest.TestCase):
    """The module itself: AGENTBOX_ROOT moving what agentbox opens, not what it names."""

    def paths(self, **env):
        out = subprocess.run([sys.executable, "-I", "-c", """if True:
            import json, sys
            sys.path.insert(0, sys.argv[1])
            from agentbox import paths
            print(json.dumps({name: getattr(paths, name) for name in (
                "PREFIX", "CLI", "PROXY", "TOKEND", "FEEDS_PROGRAM", "SUSPICIOUS", "WEB_BACKEND", "WEB_UI",
                "VM_SOURCE", "SEED_LISTS", "VERSION", "CONF", "STATE", "SYSTEMD",
                "DISTRIBUTION", "VERSION_ID", "RPM_GPG")}))
            """, REPO], capture_output=True, text=True, env={"PATH": os.environ["PATH"], **env}, timeout=60,
                             check=True).stdout
        return json.loads(out)

    def test_the_distribution_comes_from_os_release_with_or_without_quotes(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        os.makedirs(os.path.join(root, "etc"))
        for text, distribution, version, keys in (
                ('ID=ubuntu\nVERSION_ID="26.04"\n', "ubuntu", "26.04", "/usr/share/distribution-gpg-keys/fedora"),
                ('ID="fedora"\nVERSION_ID=44\n', "fedora", "44", "/etc/pki/rpm-gpg"),
                ("ID='ubuntu'\n", "ubuntu", "", "/usr/share/distribution-gpg-keys/fedora")):
            with self.subTest(text=text):
                with open(os.path.join(root, "etc", "os-release"), "w") as f:
                    f.write(text)
                found = self.paths(AGENTBOX_ROOT=root)
                self.assertEqual((found["DISTRIBUTION"], found["VERSION_ID"]), (distribution, version))
                self.assertEqual(found["RPM_GPG"], root + keys)
        os.remove(os.path.join(root, "etc", "os-release"))
        self.assertEqual(self.paths(AGENTBOX_ROOT=root)["DISTRIBUTION"], "fedora")

    def test_under_agentbox_root_what_agentbox_opens_moves_and_what_it_names_stays(self):
        root = "/tmp/agentbox-test-root"
        moved = self.paths(AGENTBOX_ROOT=root)
        system = self.paths()
        for name in ("SUSPICIOUS", "WEB_BACKEND", "WEB_UI", "VM_SOURCE", "SEED_LISTS", "CONF", "STATE", "SYSTEMD"):
            self.assertEqual(moved[name], root + system[name], name)
        for name in ("PREFIX", "CLI", "PROXY", "TOKEND", "FEEDS_PROGRAM", "VERSION"):
            self.assertEqual(moved[name], system[name], name)


if __name__ == "__main__":
    unittest.main()
