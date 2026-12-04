"""The seam of a Build's steps that run Image code (agentbox/build_ways.py, #258, ADR 0025): the
Setting build_vm chooses the way, and the build VM way never falls back to the Host: a build VM
that cannot run fails the step with its reason, its code when the Host lacks what a build VM
needs. What each step leaves is tested through the CLI in test_images.py (on the Host) and
test_build_vm_run.py (in build VMs), with SettingTest there: the Setting is read at each run's
start, and a run keeps the way it chose when the Setting changes meanwhile.

Run from the repo root: python3 -m unittest discover -s tests
"""
import contextlib
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbox import build_podman, build_record, build_vm, build_vm_run, build_ways, digests  # noqa: E402
from agentbox import disk_take, programs  # noqa: E402
from agentbox.errors import Fail  # noqa: E402

REC = {"image": "dms", "build": "20261204-1200", "builder_digest": "sha256:" + "b" * 64,
       "fedora_bootc_digest": "sha256:" + "f" * 64}
TAG = "localhost/agentbox/dms:20261204-1200"
BASE_TAG = "localhost/agentbox/base:20261201-0900"


class ChoiceTest(unittest.TestCase):
    def test_the_setting_chooses_the_way(self):
        on, off = build_ways.of(True), build_ways.of(False)
        self.assertIsInstance(on, build_ways.BuildVmWay)
        self.assertIsInstance(off, build_ways.HostWay)
        self.assertEqual((on.setting, off.setting), (True, False))       # what a Build's record keeps

    def test_only_the_build_vm_way_needs_a_checked_image(self):
        with mock.patch.object(build_vm, "current", return_value=None):
            self.assertEqual(build_ways.of(True).lacks(), "No checked build VM image yet")
            with self.assertRaises(Fail) as e:
                build_ways.of(True).require()
            self.assertEqual(e.exception.error, "build_vm_no_image")
            self.assertIsNone(build_ways.of(False).lacks())
            build_ways.of(False).require()
        with mock.patch.object(build_vm, "current", return_value={"name": "Fedora-Cloud-Base.qcow2"}):
            self.assertIsNone(build_ways.of(True).lacks())
            build_ways.of(True).require()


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
        self.way = build_ways.of(True)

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


if __name__ == "__main__":
    unittest.main()
