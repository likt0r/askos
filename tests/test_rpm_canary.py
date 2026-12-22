"""rpm/canary.sh: the canary RPM of a maintainer's machine (docs/releasing.md).

The version rule runs through `--print-version`; the build runs with a fake podman on PATH
that stands in for the Node and Fedora containers.
"""
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from agentbox.version import SEMVER  # noqa: E402

CANARY = os.path.join(REPO, "rpm", "canary.sh")
FAKE_PODMAN = r'''#!/usr/bin/env python3
import os, re, sys
args = sys.argv[1:]
with open(os.environ["CALLS"], "a") as f:
    f.write(" ".join(args) + "\n")
mounts = {m.split(":")[1]: m.split(":")[0] for m in (args[i + 1] for i, a in enumerate(args) if a == "-v")}
if "/ui" in mounts:
    os.makedirs(mounts["/ui"] + "/dist")
    open(mounts["/ui"] + "/dist/index.html", "w").close()
else:
    version = open(mounts["/src"] + "/VERSION").read().strip().replace("-", "~")
    fedora = [a for a in args if a.startswith("quay.io/fedora/fedora:")][0].split(":")[-1]
    open(f"{mounts['/out']}/agentbox-{version}-1.fc{fedora}.noarch.rpm", "w").write("rpm")
'''


def run(*args, path=None, env=None):
    env = dict(os.environ, **(env or {}))
    if path:
        env["PATH"] = f"{path}:{env['PATH']}"
    return subprocess.run([CANARY, *args], capture_output=True, text=True, env=env, cwd=REPO)


class CanaryVersionTest(unittest.TestCase):
    def version(self):
        r = run("--print-version")
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_it_is_the_next_patch_with_a_canary_suffix_and_a_semver(self):
        release = open(os.path.join(REPO, "VERSION")).read().strip()
        major, minor, patch = (int(x) for x in release.split("-")[0].split("."))
        version = self.version()
        self.assertRegex(version, rf"^{major}\.{minor}\.{patch + 1}-canary\.\d{{12}}\.g[0-9a-f]{{7,}}$")
        self.assertTrue(SEMVER.fullmatch(version))

    def test_it_sorts_above_the_release_and_below_every_next_one(self):
        try:
            import rpm
        except ImportError:
            rpm = None
        # from the repository root, `rpm` may be the directory rpm/ (a namespace package)
        if not hasattr(rpm, "labelCompare"):
            self.skipTest("no rpm Python bindings")
        release = open(os.path.join(REPO, "VERSION")).read().strip()
        major, minor, patch = (int(x) for x in release.split("-")[0].split("."))
        canary = self.version().replace("-", "~")
        cmp = lambda a, b: rpm.labelCompare(("0", a, "1"), ("0", b, "1"))  # noqa: E731
        self.assertEqual(cmp(canary, release), 1)
        for later in (f"{major}.{minor}.{patch + 1}", f"{major}.{minor}.{patch + 2}",
                      f"{major}.{minor + 1}.0", f"{major + 1}.0.0"):
            self.assertEqual(cmp(canary, later), -1, later)
        earlier = re.sub(r"canary\.\d{12}", "canary.202001010000", canary)
        self.assertEqual(cmp(canary, earlier), 1)


class CanaryRepoVersionTest(unittest.TestCase):
    """--print-version in a small repository of its own, with the VERSION it commits."""

    def repo(self, committed, working=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.mkdir(os.path.join(tmp.name, "rpm"))
        shutil.copy(CANARY, os.path.join(tmp.name, "rpm", "canary.sh"))
        git = lambda *a: subprocess.run(["git", "-C", tmp.name, "-c", "user.name=t", "-c", "user.email=t@t", *a],  # noqa: E731
                                        check=True, capture_output=True)
        git("init", "-q")
        with open(os.path.join(tmp.name, "VERSION"), "w") as f:
            f.write(committed + "\n")
        git("add", "-A")
        git("commit", "-q", "-m", "x")
        if working:
            with open(os.path.join(tmp.name, "VERSION"), "w") as f:
                f.write(working + "\n")
        return subprocess.run([os.path.join(tmp.name, "rpm", "canary.sh"), "--print-version"],
                              capture_output=True, text=True)

    def test_a_pre_release_version_is_refused(self):
        r = self.repo("0.16.0-rc.1")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")
        self.assertIn("pre-release", r.stderr)

    def test_the_version_is_that_of_head_not_of_the_working_tree(self):
        r = self.repo("1.2.3", working="9.9.9")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("1.2.4-canary."), r.stdout)


class CanaryBuildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin = os.path.join(self.tmp.name, "bin")
        os.mkdir(self.bin)
        podman = os.path.join(self.bin, "podman")
        with open(podman, "w") as f:
            f.write(FAKE_PODMAN)
        os.chmod(podman, os.stat(podman).st_mode | stat.S_IXUSR)
        self.calls = os.path.join(self.tmp.name, "calls")
        self.out = os.path.join(self.tmp.name, "out")

    def build(self, *args):
        return run(*args, self.out, path=self.bin, env={"CALLS": self.calls})

    def test_it_builds_one_rpm_per_fedora_and_prints_what_a_maintainer_needs(self):
        r = self.build("--fedora", "44", "--fedora", "45")
        self.assertEqual(r.returncode, 0, r.stderr)
        files = sorted(os.listdir(self.out))
        self.assertEqual(len(files), 2)
        for fedora, name in zip(("44", "45"), files):
            self.assertRegex(name, rf"^agentbox-\d+\.\d+\.\d+~canary\.\d{{12}}\.g[0-9a-f]+-1\.fc{fedora}\.noarch\.rpm$")
            self.assertIn(os.path.join(self.out, name), r.stdout)
        self.assertRegex(r.stdout, r"(?m)^[0-9a-f]{64}  ")
        self.assertIn("sudo dnf upgrade ./agentbox-", r.stdout)
        self.assertIn("rpm -E %fedora", r.stdout)

    def test_it_builds_the_ui_then_the_rpm_in_containers_as_ci_does(self):
        self.assertEqual(self.build("--fedora", "44").returncode, 0)
        ui, build = open(self.calls).read().splitlines()
        self.assertIn("docker.io/library/node:22", ui)
        self.assertIn("npm ci --no-audit --no-fund && npm run generate", ui)
        self.assertIn("quay.io/fedora/fedora:44 /src/rpm/build.sh /out /src/web/ui/dist", build)
        self.assertNotIn("sudo", open(CANARY).read().replace("sudo dnf upgrade", ""))

    def test_an_out_dir_with_a_colon_is_refused(self):
        r = run("--fedora", "44", os.path.join(self.tmp.name, "a:b"), path=self.bin)
        self.assertEqual(r.returncode, 2)
        self.assertIn("':'", r.stderr)
        self.assertFalse(os.path.exists(self.calls))

    def test_it_asks_for_a_number_and_an_out_dir(self):
        self.assertEqual(run("--fedora", "x", self.out, path=self.bin).returncode, 2)
        self.assertEqual(run("--fedora", "44", path=self.bin).returncode, 2)
        self.assertFalse(os.path.exists(self.calls))


if __name__ == "__main__":
    unittest.main()
