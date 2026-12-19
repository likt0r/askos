"""The record of a Build (agentbox/build_record.py, #258): its first form, a new Build's id and
which files count as records. The steps that write it are tested through the CLI in
test_images.py and test_build_vm_run.py.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agentbox import build_record, paths  # noqa: E402


class BuildRecordTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        for name in ("BUILDS", "IMAGES"):
            os.makedirs(os.path.join(self.dir, name.lower()))
            patcher = mock.patch.object(paths, name, os.path.join(self.dir, name.lower()))
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name, rec):
        with open(os.path.join(paths.BUILDS, name), "w") as f:
            json.dump(rec, f)

    def test_the_first_form_has_every_key_with_what_is_found_later_empty(self):
        rec = build_record.new("dms", "20261204-100000", status="running", step="build", started=1, finished=None,
                               unit="agentbox-build@dms.service", actor="cli", build_vm=True, release="0.12.0")
        self.assertEqual(list(rec), [
            "image", "build", "status", "step", "started", "finished", "release", "base_build", "recipe_sha256",
            "package_min_age_days", "orca_version", "playwright_version", "system_disk_gib",
            "fedora_bootc_digest", "builder_digest",
            "unit", "actor", "agents", "tools", "problems", "error", "safeguards", "container", "build_vm"])
        self.assertEqual((rec["base_build"], rec["agents"], rec["tools"], rec["problems"], rec["safeguards"],
                          rec["container"]), (None, None, None, [], None, False))

    def test_saved_it_is_read_back(self):
        rec = build_record.new("dms", "20261204-100000", status="running", step="build", started=1, finished=None,
                               unit="u", actor="cli", build_vm=False)
        build_record.save(rec)
        self.assertEqual(build_record.records(), [rec])

    def test_the_first_save_makes_the_directory_roots_alone(self):
        os.rmdir(paths.BUILDS)
        build_record.save(build_record.new("dms", "20261204-100000", status="running", step="build", started=1,
                                           finished=None, unit="u", actor="cli", build_vm=False))
        self.assertEqual(stat.S_IMODE(os.stat(paths.BUILDS).st_mode), 0o700)

    def test_only_a_file_named_by_its_image_and_build_is_a_record(self):
        rec = {"image": "dms", "build": "20261204-100000"}
        self.write("dms-20261204-100000.json", rec)
        self.write("other-20261204-100000.json", rec)          # a copy under another name
        self.write("dms-20261204-100001.json", rec)
        self.write("notes.json", rec)
        with open(os.path.join(paths.BUILDS, "dms-20261204-100002.json"), "w") as f:
            f.write("[]")                                       # no object
        self.assertEqual(build_record.records(), [rec])

    def test_a_new_id_names_no_record_and_no_disk_yet(self):
        stamps = iter(["20261204-100000", "20261204-100001", "20261204-100002"])
        self.write("dms-20261204-100000.json", {})
        open(build_record.build_file("dms", "20261204-100001"), "w").close()
        with mock.patch.object(build_record, "stamp", lambda: next(stamps)), \
                mock.patch.object(build_record.time, "sleep", lambda s: None):
            self.assertEqual(build_record.new_id("dms"), "20261204-100002")


if __name__ == "__main__":
    unittest.main()
