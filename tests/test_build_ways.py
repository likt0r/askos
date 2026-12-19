"""The seam of a Build's steps that run Image code (agentbox/build_ways.py, #258, ADR 0025): the
Setting build_vm chooses the way, and the build VM way never falls back to the Host: a build VM
that cannot run fails the step with its reason, its code when the Host lacks what a build VM
needs.

What a Build's steps leave is tested once for both ways (StepOutcomes): HostWayTest with the
Setting off, BuildVmWayTest with it on, the CLI's build-run on the harness of
test_build_vm_run.py (a Host that can run build VMs). What only the build VM way does, its
import, its disk taken as a new file and every security test of it, stays in
test_build_vm_run.py, with SettingTest there: the Setting is read at each run's start, and a
run keeps the way it chose when the Setting changes meanwhile. What only the Host's own podman
calls look like stays in test_images.py.

Run from the repo root: python3 -m unittest discover -s tests
"""
import contextlib
import json
import os
import re
import shutil
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_build_vm_run import BuildVmTest  # noqa: E402
from test_images import BUILDER_REF, IMAGES, OLD, RELEASE  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from agentbox import build_podman, build_record, build_vm, build_vm_run, build_ways, digests  # noqa: E402
from agentbox import disk_take, images, programs  # noqa: E402
from agentbox.errors import Fail  # noqa: E402

REC = {"image": "dms", "build": "20261204-1200", "builder_digest": "sha256:" + "b" * 64,
       "fedora_bootc_digest": "sha256:" + "f" * 64, "system_disk_gib": 30}
TAG = "localhost/agentbox/dms:20261204-1200"
BASE_TAG = "localhost/agentbox/base:20261201-0900"


class ChoiceTest(unittest.TestCase):
    def test_the_setting_chooses_the_way(self):
        on, off = build_ways.of(True, "fedora"), build_ways.of(False, "fedora")
        self.assertIsInstance(on, build_ways.BuildVmWay)
        self.assertIsInstance(off, build_ways.HostWay)
        self.assertEqual((on.setting, off.setting), (True, False))       # what a Build's record keeps

    def test_on_ubuntu_the_setting_off_is_refused(self):
        # ADR 0031: Builds run only in build VMs there, also when the Setting is stored off
        with self.assertRaises(Fail) as e:
            build_ways.of(False, "ubuntu")
        self.assertEqual((e.exception.error, e.exception.message),
                         ("build_vm_required", "on Ubuntu Builds run only in build VMs"))
        self.assertIsInstance(build_ways.of(True, "ubuntu"), build_ways.BuildVmWay)
        self.assertIsInstance(build_ways.of(False, "fedora"), build_ways.HostWay)

    def test_only_the_build_vm_way_needs_a_checked_image(self):
        with mock.patch.object(build_vm, "current", return_value=None):
            self.assertEqual(build_ways.of(True, "fedora").lacks(), "No checked build VM image yet")
            with self.assertRaises(Fail) as e:
                build_ways.of(True, "fedora").require()
            self.assertEqual(e.exception.error, "build_vm_no_image")
            self.assertIsNone(build_ways.of(False, "fedora").lacks())
            build_ways.of(False, "fedora").require()
        with mock.patch.object(build_vm, "current", return_value={"name": "Fedora-Cloud-Base.qcow2"}):
            self.assertIsNone(build_ways.of(True, "fedora").lacks())
            build_ways.of(True, "fedora").require()


class NoFallbackTest(unittest.TestCase):
    """Whatever a build VM fails with, nothing of the step runs on the Host instead."""

    def setUp(self):
        self.host = {}
        for name, target in (("build", build_podman), ("run", build_podman), ("quietly", programs),
                             ("take", disk_take)):
            patcher = mock.patch.object(target, name)
            self.host[name] = patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(build_ways.subprocess, "run")
        self.host["subprocess"] = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(digests, "instance", return_value=("quay.io/x@sha256:" + "c" * 64, None))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.way = build_ways.of(True, "fedora")

    def assert_nothing_on_the_host(self):
        for name, called in self.host.items():
            self.assertFalse(called.called, name)

    def test_the_container_build_fails_with_the_build_vms_reason(self):
        cases = ((build_vm_run.Failed("no KVM", error="build_vm_no_kvm"), Fail, "build_vm_no_kvm"),
                 (build_vm_run.Failed("the build VM handed out no image"), build_record.Failed, None))
        for failure, raised, error in cases:
            with self.subTest(error=error), mock.patch.object(build_vm_run, "build_image", side_effect=failure):
                with self.assertRaises(raised) as e:
                    self.way.build_container("dms", dict(REC), TAG, BASE_TAG, [], "Containerfile", "/nonexistent",
                                             "/nonexistent", lambda line: None)
                self.assertEqual(e.exception.message, failure.message)
                self.assertEqual(getattr(e.exception, "error", None), error)
                self.assert_nothing_on_the_host()

    def test_the_disk_fails_with_the_build_vms_reason(self):
        failure = build_vm_run.Failed("not enough memory", error="build_vm_memory")
        with mock.patch.object(build_vm_run, "make_disk", side_effect=failure):
            with self.assertRaises(Fail) as e:
                self.way.make_disk("dms", REC["build"], TAG, "/nonexistent", dict(REC), "/nonexistent",
                                   lambda line: None)
        self.assertEqual((e.exception.message, e.exception.error), ("not enough memory", "build_vm_memory"))
        self.assert_nothing_on_the_host()

    def test_a_count_that_fails_is_unknown(self):
        with mock.patch.object(build_vm_run, "gives_way", return_value=False), \
                mock.patch.object(build_vm_run, "count_lock", return_value=contextlib.nullcontext(True)), \
                mock.patch.object(build_vm_run, "leftovers"), \
                mock.patch.object(build_vm_run, "count", side_effect=build_vm_run.Failed("libvirt refused it")):
            self.assertEqual(self.way.count("base", "20261201-0900", BASE_TAG, lambda line: None),
                             (None, "libvirt refused it"))
        self.assert_nothing_on_the_host()


PRE_PUSH = "vm/files/usr/lib/agentbox/hooks/pre-push"      # a Safeguard the check finds missing


class StepOutcomes:
    """What a Build's steps leave, the same whichever way they go: the Build's record and its
    steps, its progress, the container image and the disk, and where a failure ends it. A
    subclass is one way: the Setting build_vm (SETTING), the steps a Build of it records (STEPS,
    in the order of images.STEPS) and how a step of it fails or is held (fail_at,
    hold_podman_build_at, let_podman_build_go)."""
    SETTING = None
    STEPS = ()
    LOG_PREFIX = None       # what is in front of podman's STEP lines in the Build's journal
    DISK_FIELDS = ()        # what the fake disk the way leaves holds

    def fail_at(self, step):
        """Let the next Build fail at its step `step`, a step of the way but check (a Safeguard
        missing fails it on both ways alike); the error its record keeps."""
        raise NotImplementedError

    def hold_podman_build_at(self, step):
        """Let podman build of the next Build wait after its STEP line `step`."""
        raise NotImplementedError

    def let_podman_build_go(self, build):
        raise NotImplementedError

    def runs_of(self, step):
        """The calls the Host records when the way's step `step` starts its program."""
        raise NotImplementedError

    def test_each_step_is_in_the_record_while_its_program_runs(self):
        # what `agentbox images`, watch and the Control Room show of a running Build, and the step
        # a Build killed meanwhile is marked failed at (images._cleanup)
        self.scenario(witness=self.path("var/lib/agentbox/builds") + "/base-*.json")
        self.built()
        for step in self.STEPS[:-1]:
            with self.subTest(step=step):
                runs = self.runs_of(step)
                self.assertTrue(runs, f"no program of the step {step} ran")
                for call in runs:
                    self.assertIn(["running", step], list(call["witness"].values()), call)

    def test_a_build_becomes_the_current_one_with_its_container_image_and_its_disk(self):
        out = self.built()
        new, rec = self.newest(), self.build_record()
        build = new["build"]
        tag = f"localhost/agentbox/base:{build}"
        self.assertRegex(build, r"^\d{8}-\d{6}$")
        self.assertEqual((new["status"], new["current"], new["release"], new["commit"]), ("ok", True, RELEASE, None))
        self.assertEqual((rec["status"], rec["step"], rec["build_vm"], rec["container"]),
                         ("ok", "done", self.SETTING, True))
        self.assertEqual(rec["system_disk_gib"], 30)
        # its container image in the Host's storage under the Build's name: the Base image keeps it
        self.assertTrue(os.path.isdir(self.image_store(tag)))
        # its disk, the Image's current Build
        self.assertEqual(self.current(), f"base-{build}.qcow2")
        self.assertEqual(self.mode(f"{IMAGES}/base-{build}.qcow2"), 0o644)
        with open(self.path(f"{IMAGES}/base-{build}.qcow2")) as f:
            disk = json.load(f)
        self.assertEqual(disk["built-from"], tag)
        self.assertEqual(sorted(disk), sorted(self.DISK_FIELDS))
        self.assertIn("== base: all Safeguards present. Creating the disk", out)
        self.assertIn(f"== base: Build {build} is the current one", out)
        self.assertTrue(rec["safeguards"])
        self.assertEqual(new["agents"], {"claude-code": "2.1.5", "codex": "0.80.0", "opencode": "1.2.3",
                                         "npm": "12.1.0", "pnpm": "10.20.0", "bun": "1.3.1"})
        # the earlier Build stays (builds_kept 3) but is no longer the current one
        self.assertEqual(self.builds()[OLD]["status"], "migrated")
        self.assertFalse(self.builds()[OLD]["current"])
        [entry] = self.activity()
        self.assertEqual((entry["AGENTBOX_ACTION"], entry["AGENTBOX_PARAM_BUILD"]), ("build.ok", build))
        # its work directories are gone
        self.assertEqual([n for n in os.listdir(self.path(IMAGES)) if n.startswith(".")], [])

    def test_the_step_lines_of_podman_build_are_the_builds_progress(self):
        self.hold_podman_build_at(2)
        p = self.build_in_background()
        self.wait_for(lambda: self.running_step() == 2, "progress of step 2")
        rec = self.build_record()
        at = rec["progress"]
        running = self.overview()["base"]["running"]
        # what `agentbox images` shows of a running Build
        self.assertEqual((rec["step"], running["step"], running["progress"], self.newest()["progress"]),
                         ("build", "build", at, at))
        self.let_podman_build_go(rec["build"])
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        # podman's STEP lines in the Build's journal, each with the way's prefix (a build VM's "vm: ")
        steps = re.findall(r"(?m)^(?:vm: )?STEP (\d+)/(\d+): (.*)$", out)
        self.assertEqual(len(re.findall(rf"(?m)^{re.escape(self.LOG_PREFIX)}STEP \d+/\d+: ", out)), len(steps))
        self.assertGreater(len(steps), 3)
        self.assertEqual([int(n) for n, _, _ in steps], list(range(1, len(steps) + 1)))
        self.assertEqual({int(m) for _, m, _ in steps}, {len(steps)})
        self.assertTrue(steps[0][2].startswith("FROM "), steps[0])
        self.assertEqual((at["step"], at["steps"]), (2, len(steps)))
        # one line, its spaces collapsed; a long one shortened
        self.assertTrue(" ".join(steps[1][2].split()).startswith(at["command"].removesuffix("…")), at)
        saved = self.build_record()["progress"]
        self.assertEqual((saved["step"], saved["steps"]), (len(steps), len(steps)))
        self.assertTrue(" ".join(steps[-1][2].split()).startswith(saved["command"].removesuffix("…")), saved)
        # beyond its step build a Build shows none
        new = self.newest()
        self.assertEqual((new["status"], new["progress"], self.overview()["base"]["running"]), ("ok", None, None))

    def test_a_build_records_the_steps_of_its_way_and_ends_at_the_one_that_fails(self):
        """Each step but done failed in turn: the Build ends at it, failed (rejected by the check)
        with its error; the steps after it never run, its container image goes and the previous
        Build stays in use. A Build that fails runs none of its later steps, so the steps a
        failure ends it at, in the order the steps run, are the steps the Build records."""
        self.assertEqual(self.STEPS[-1], "done")
        self.assertEqual([s for s in images.STEPS if s in self.STEPS], list(self.STEPS))
        hook = os.path.join(self.source, PRE_PUSH)
        for step in self.STEPS[:-1]:
            with self.subTest(step=step):
                self.scenario()
                self.forget_calls()
                if step == "check":
                    os.remove(hook)
                    status, error = "rejected", f"Git: {PRE_PUSH.removeprefix('vm/files')} is missing"
                else:
                    status, error = "failed", self.fail_at(step)
                code, out = self.build()
                if step == "check":
                    shutil.copy2(os.path.join(REPO, PRE_PUSH), hook)
                rec = self.build_record()
                build, tag = rec["build"], f"localhost/agentbox/base:{rec['build']}"
                self.assertEqual(code, 1, out)
                self.assertEqual((rec["status"], rec["step"], rec["build_vm"], rec["container"]),
                                 (status, step, self.SETTING, False))
                self.assertTrue(rec["error"].startswith(error), rec["error"])
                if step != "check":
                    self.assertEqual(rec["error"], error)
                    self.assertEqual(rec["problems"], [])
                else:
                    self.assertEqual(rec["error"], rec["problems"][0])
                # the steps after it never ran: neither their programs nor their lines
                later = self.STEPS[self.STEPS.index(step) + 1:-1]
                self.assertEqual({s: self.runs_of(s) for s in later}, {s: [] for s in later})
                ran = [s for s, said in (("check", "== base: checking the Safeguards"),
                                         ("disk", "Creating the disk")) if said in out]
                self.assertEqual(ran, [s for s in ("check", "disk") if s in self.STEPS[:self.STEPS.index(step) + 1]])
                self.assertFalse(os.path.exists(self.image_store(tag)))
                self.assertFalse(self.exists(f"{IMAGES}/base-{build}.qcow2"))
                self.assertEqual(self.current(), f"base-{OLD}.qcow2")
                self.assertIn(f"The previous Build stays in use ({OLD})", out)
                # in Activity: what failed, in English, and no error code
                entry = self.activity()[-1]
                self.assertEqual((entry["AGENTBOX_ACTION"], entry["AGENTBOX_OUTCOME"]), (f"build.{status}", "failed"))
                self.assertEqual((entry["AGENTBOX_PARAM_IMAGE"], entry["AGENTBOX_PARAM_BUILD"],
                                  entry["AGENTBOX_PARAM_MESSAGE"]), ("base", build, rec["error"]))
                self.assertIn(f"Build base-{build} {status}: {rec['error']}", entry["AGENTBOX_DESCRIPTION"])
                self.assertNotIn("AGENTBOX_ERROR", entry)
        self.assertEqual([b["status"] for b in self.overview()["base"]["builds"][:len(self.STEPS) - 1]],
                         ["rejected" if s == "check" else "failed" for s in reversed(self.STEPS[:-1])])


class HostWayTest(StepOutcomes, BuildVmTest):
    """The Setting build_vm off, on a Host that could run build VMs: podman as root on the Host."""
    SETTING = False
    STEPS = ("build", "check", "disk", "done")
    LOG_PREFIX = ""
    DISK_FIELDS = ("built-from",)

    def setUp(self):
        super().setUp()
        self.ok("set-settings", "build_vm=false")

    def test_the_roots_filesystem_follows_the_system_disk_setting(self):
        self.assertEqual(build_ways.disk_config(30),
                         '[[customizations.filesystem]]\nmountpoint = "/"\nminsize = "30 GiB"\n')
        self.ok("set-settings", "system_disk_gib=40")
        self.built()
        self.assertEqual(self.build_record()["system_disk_gib"], 40)

    def fail_at(self, step):
        verb, error = {"build": ("build", "podman build failed (exit 1)"),
                       "disk": ("run", "bootc-image-builder failed (exit 1)")}[step]
        self.scenario(podman_fails={verb: ["localhost/agentbox/base:"]})
        return error

    def hold_podman_build_at(self, step):
        self.scenario(build_waits={"step": step, "file": "go"})

    def let_podman_build_go(self, build):
        open(os.path.join(self.dir, "go"), "w").close()

    def runs_of(self, step):
        podman = self.calls("podman")
        return {"build": [c for c in podman if c["argv"][:1] == ["build"]],
                "check": [c for c in podman if c["argv"][:2] == ["image", "mount"]],
                "disk": [c for c in podman if c["argv"][:1] == ["run"] and BUILDER_REF in c["argv"]]}[step]


class BuildVmWayTest(StepOutcomes, BuildVmTest):
    """The Setting build_vm on, its default: the steps that run Image code in build VMs; the Host
    imports the image archive (its step import) and takes the disk."""
    SETTING = True
    STEPS = ("build", "import", "check", "disk", "done")
    LOG_PREFIX = "vm: "
    DISK_FIELDS = ("built-from", "converted-from")      # the Host's rewrite of the build VM's disk

    def fail_at(self, step):
        fails = {"podman_fails": {"build": ["localhost/agentbox/base:"]}}
        if step == "build":
            self.scenario(build_vm={"podman": fails})
            return "in the build VM: podman build failed (exit 1)"
        if step == "import":
            self.scenario(skopeo_import_fails=True)
            return ("the build VM's image archive cannot be imported: skopeo copy failed (exit 1): FATA[0000] "
                    "writing blob: storing blob to file: digest mismatch")
        self.scenario(disk_vm={"podman": {"podman_fails": {"run": ["localhost/agentbox/base:"]}}})
        return "in the build VM: bootc-image-builder failed (exit 1)"

    def hold_podman_build_at(self, step):
        self.scenario(build_vm={"podman": {"build_waits": {"step": step, "file": "go"}}})

    def let_podman_build_go(self, build):
        open(os.path.join(self.guest(build=build), "go"), "w").close()

    def runs_of(self, step):
        vms = self.calls("create")             # the build VM, then the disk VM
        return {"build": vms[:1],
                # skopeo copy into the Host's storage, with a tmpdir of its own (the hand-in, a copy
                # out of it, belongs to the step build)
                "import": [c for c in self.calls("skopeo") if c["argv"][:1] == ["--tmpdir"]],
                "check": [c for c in self.calls("podman") if c["argv"][:2] == ["image", "mount"]],
                "disk": vms[1:]}[step]


if __name__ == "__main__":
    unittest.main()
