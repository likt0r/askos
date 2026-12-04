"""Control Room backend (`web/agentbox-web`): the Images and Builds endpoints of #17, through the
real CLI (test_control_room.RealCliTest: bin/agentbox under AGENTBOX_ROOT, called as the Control
Room's sudo rule calls it, with the fakes of the CLI's tests on PATH: systemctl, journalctl,
qemu-img, ...). The tests check the answer, the state after it (the VM's record, a Build's request
file, the Build unit started through the fake systemctl) and the CLI's Activity with its actor.

A Build runs in its unit (agentbox-build@<image>), which `agentbox build` only starts: the tests
check that start, never run a Build. Builds and their logs are laid out as build-run leaves them
(real_cli.Host.add_build, build_line).

The arguments of the agentbox calls are checked only where nothing ran: a request the backend
refuses itself. What the CLI ran in turn (the fake systemctl's calls) is part of the outcome.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_control_room  # noqa: E402
import vm_records  # noqa: E402
from real_cli import BASE_BUILD, BUILDS, build_line  # noqa: E402
from test_control_room import ACTOR, RealCliTest  # noqa: E402

setUpModule = test_control_room.setUpModule
tearDownModule = test_control_room.tearDownModule

OLD = os.path.basename(BASE_BUILD)[len("base-"):-len(".qcow2")]     # the Build of add_vms(), from before
BUILD = "20261103-120000"
STARTED = 1793595600                 # when the Builds of add_build() started
UNIT = "agentbox-build@base.service"


class ImagesApiTest(RealCliTest):
    """work and priv on the Base image's Build from before, signed in."""

    def lay_out(self):
        super().lay_out()
        self.add_vms()

    def setUp(self):
        super().setUp()
        self.login()

    def cli(self, *args):
        """agentbox's own JSON answer, as root at the Host gets it."""
        code, out, err = self.run_agentbox(*args, "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def record(self, vm):
        return vm_records.read(self.root, vm)


class OverviewTest(ImagesApiTest):
    def test_images_and_their_builds(self):
        self.add_build("base", BUILD, release="0.1.0")
        self.add_build("rust", "20261103-130000", status="running", step="build", base_build=BUILD)
        vm_records.write(self.root, vm_records.record("work", 1), vm_records.record("priv", 2, build=OLD))
        self.scenario(systemctl_active=["agentbox-build@update.service"])
        status, shown = self.get("/api/v1/images")
        self.assertEqual((status, shown), (200, self.cli("images")))
        base, rust = shown["images"]
        self.assertEqual((base["name"], base["base"], base["current"], base["vms"], base["running"]),
                         ("base", True, BUILD, ["priv", "work"], None))
        self.assertEqual([(b["build"], b["status"], b["release"], b["current"], b["pinned_by"])
                          for b in base["builds"]],
                         [(BUILD, "ok", "0.1.0", True, []), (OLD, "migrated", None, False, ["priv"])])
        self.assertEqual((rust["name"], rust["current"], rust["running"]["build"], rust["running"]["step"]),
                         ("rust", None, "20261103-130000", "build"))
        self.assertTrue(shown["updating"])
        # reading is not recorded
        self.assertEqual(self.actions(), [])


class LogTest(ImagesApiTest):
    def setUp(self):
        super().setUp()
        self.add_build("base", BUILD)
        self.add_build("rust-2", "20261101-1530", status="failed", step="build", error="podman build failed")
        self.journal([build_line(1, "before", STARTED - 100),
                      build_line(2, "== base: building the container image", STARTED + 1),
                      build_line(3, "STEP 1/12: FROM quay.io/fedora/fedora-bootc:44", STARTED + 2),
                      build_line(4, "STEP 2/12: RUN dnf -y install git", STARTED + 3),
                      build_line(5, "Error: building at STEP 4/9", STARTED + 4, unit="agentbox-build@rust-2.service")])

    def messages(self, log):
        return [e["message"] for e in log["entries"]]

    def test_the_log_of_a_build(self):
        status, log = self.get("/api/v1/images/base/log")
        self.assertEqual((status, log), (200, self.cli("build-log", "base")))
        self.assertEqual((log["image"], log["build"], log["status"], log["cursor"]), ("base", BUILD, "ok", "c4"))
        self.assertEqual(self.messages(log), ["== base: building the container image",
                                              "STEP 1/12: FROM quay.io/fedora/fedora-bootc:44",
                                              "STEP 2/12: RUN dnf -y install git"])
        # a Build named, what came after a cursor, at most this many lines
        status, log = self.get(f"/api/v1/images/base/log?build={BUILD}&after_cursor=c2&lines=500")
        self.assertEqual((status, log), (200, self.cli("build-log", "base", BUILD, "--after-cursor=c2",
                                                       "--lines=500")))
        self.assertEqual([e["cursor"] for e in log["entries"]], ["c3", "c4"])
        # an earlier Build than the newest
        status, log = self.get(f"/api/v1/images/base/log?build={OLD}")
        self.assertEqual((status, log["build"], log["status"], log["entries"]), (200, OLD, "migrated", []))
        status, log = self.get("/api/v1/images/base/log?after_cursor=c2&lines=1")
        self.assertEqual((status, [e["cursor"] for e in log["entries"]], log["truncated"]), (200, ["c3"], True))
        status, log = self.get("/api/v1/images/base/log?lines=1")
        self.assertEqual((status, [e["cursor"] for e in log["entries"]]), (200, ["c4"]))
        status, log = self.get("/api/v1/images/rust-2/log?build=20261101-1530")
        self.assertEqual(status, 200, log)
        self.assertEqual((log["image"], log["build"], log["status"], log["error"], self.messages(log)),
                         ("rust-2", "20261101-1530", "failed", "podman build failed", ["Error: building at STEP 4/9"]))
        self.assertEqual(self.actions(), [])

    def test_odd_log_requests_never_reach_agentbox(self):
        for path, code in (("/api/v1/images/base/log?build=--all", "invalid_build"),
                           ("/api/v1/images/base/log?build=x", "invalid_build"),
                           ("/api/v1/images/base/log?build=20261103-120000&build=20261103-120001", "invalid_query"),
                           ("/api/v1/images/base/log?lines=1&lines=2", "invalid_query")):
            with self.subTest(path=path):
                self.assertError(self.request("GET", path), 400, code)
        for path in ("/api/v1/images/Base/log", "/api/v1/images/-x/log", "/api/v1/images/base/other",
                     "/api/v1/images/base"):
            with self.subTest(path=path):
                self.assertError(self.request("GET", path), 404, "not_found")
        self.assertEqual(self.cli_calls(), [])

    def test_a_refusal_of_agentbox_is_passed_on(self):
        for path, status, code, detail in (
                ("/api/v1/images/rust/log", 409, "image_has_no_build", "Image rust has no Builds"),
                ("/api/v1/images/base/log?build=20250101-0000", 404, "build_not_found",
                 "Build 20250101-0000 of Image base does not exist"),
                ("/api/v1/images/base/log?lines=0", 400, "invalid_argument", "invalid value for --lines")):
            with self.subTest(path=path):
                answer = self.request("GET", path)
                self.assertError(answer, status, code)
                self.assertTrue(answer[1]["error"]["detail"].startswith(detail), answer[1])
        self.assertEqual(len(self.cli_calls()), 3)


class BuildTest(ImagesApiTest):
    """agentbox build starts the Build's unit, agentbox-build@<image>, naming who asked and the VMs
    to reset after it in its request file."""

    def lay_out(self):
        super().lay_out()
        self.add_build_unit()

    def request_file(self, target="base"):
        """The request a start of the unit left for its run; None without one."""
        if not os.path.exists(self.path(f"{BUILDS}/request-{target}.json")):
            return None
        return json.loads(self.read(f"{BUILDS}/request-{target}.json"))

    def started(self):
        """The units the fake systemctl was asked to start."""
        return [c["argv"][-1] for c in self.calls("systemctl") if c["argv"][0] == "start"]

    def test_starting_a_build(self):
        status, started = self.request("POST", "/api/v1/builds", {"image": "base"})[:2]
        self.assertEqual(status, 202, started)
        self.assertTrue(started.pop("message").startswith(f"Build of base started ({UNIT})"))
        self.assertEqual(started, {"image": "base", "unit": UNIT, "started": True, "reset": []})
        self.assertEqual(self.request_file(), {"actor": ACTOR, "reset": []})
        self.assertEqual([c["argv"] for c in self.calls("systemctl")], [["is-active", UNIT],
                                                                         ["start", "--no-block", UNIT]])
        status, started = self.request("POST", "/api/v1/builds", {"image": "all"})[:2]
        self.assertEqual(status, 202, started)
        self.assertEqual((started["image"], started["unit"], started["started"]),
                         ("all", "agentbox-build@all.service", True))
        self.assertEqual(self.request_file("all"), {"actor": ACTOR, "reset": []})
        status, started = self.request("POST", "/api/v1/builds", {"image": "rust-2"})[:2]
        self.assertEqual((status, started["image"], started["unit"]), (202, "rust-2", "agentbox-build@rust-2.service"))
        self.assertEqual(self.request_file("rust-2"), {"actor": ACTOR, "reset": []})
        self.assertEqual(self.started(), [UNIT, "agentbox-build@all.service", "agentbox-build@rust-2.service"])
        self.assertEqual(self.actions(), [("build", "ok", ACTOR)] * 3)

    def test_an_update_resets_the_vms_after_the_build(self):
        status, started = self.request("POST", "/api/v1/builds", {"image": "base", "reset": ["work", "priv"]})[:2]
        self.assertEqual(status, 202, started)
        self.assertEqual(started["reset"], ["work", "priv"])
        self.assertIn("if it succeeds, then a Reset of work, priv", started["message"])
        self.assertEqual(self.request_file(), {"actor": ACTOR, "reset": ["work", "priv"]})
        self.assertEqual(self.started(), [UNIT])
        self.assertEqual(self.actions(), [("build", "ok", ACTOR)])

    def test_an_update_of_vms_it_would_not_reset_is_refused(self):
        vm_records.write(self.root, vm_records.record("work", 1, image="rust"), vm_records.record("priv", 2, build=OLD))
        for reset, code, detail in ((["work"], "vm_uses_other_image", "work uses Image rust, not base"),
                                    (["priv"], "vm_pinned", f"priv is pinned to Build {OLD}"),
                                    (["lab"], "vm_not_found", "No such VM: lab")):
            with self.subTest(reset=reset):
                answer = self.request("POST", "/api/v1/builds", {"image": "base", "reset": reset})
                self.assertError(answer, 409 if code != "vm_not_found" else 404, code)
                self.assertTrue(answer[1]["error"]["detail"].startswith(detail), answer[1])
        self.assertEqual(self.request_file(), None)
        self.assertEqual(self.started(), [])
        self.assertEqual(self.actions(), [("build", "failed", ACTOR)] * 3)

    def test_a_running_build_is_reported(self):
        self.scenario(systemctl_active=[UNIT])
        answer = self.request("POST", "/api/v1/builds", {"image": "base"})
        self.assertError(answer, 409, "build_running")
        self.assertEqual(answer[1]["error"]["detail"], "a Build of base is running already (agentbox build-log base)")
        self.assertEqual(self.request_file(), None)
        # one being started already: another caller's request, which its unit has not taken yet
        self.scenario()
        os.makedirs(self.path(BUILDS), mode=0o700, exist_ok=True)
        self.write(f"{BUILDS}/request-base.json", '{"actor": "timer", "reset": []}', 0o600)
        answer = self.request("POST", "/api/v1/builds", {"image": "base"})
        self.assertError(answer, 409, "build_running")
        self.assertEqual(answer[1]["error"]["detail"], "a Build of base is being started already")
        self.assertEqual(self.request_file(), {"actor": "timer", "reset": []})
        self.assertEqual(self.started(), [])
        self.assertEqual(self.actions(), [("build", "failed", ACTOR)] * 2)

    def test_without_the_unit_nothing_starts(self):
        os.remove(self.path("etc/systemd/system/agentbox-build@.service"))
        answer = self.request("POST", "/api/v1/builds", {"image": "base"})
        self.assertError(answer, 409, "not_set_up")
        self.assertIn("run agentbox regenerate first", answer[1]["error"]["detail"])
        self.assertEqual((self.request_file(), self.started()), (None, []))

    def test_odd_build_requests_never_reach_agentbox(self):
        before = self.files()
        for body in ({}, {"image": None}, {"image": "--all"}, {"image": "Base"}, {"image": ["base"]},
                     {"image": True}, {"image": "base x"}, {"image": "all", "reset": ["work"]},
                     {"image": "base", "reset": "work"}, {"image": "base", "reset": ["--all"]}):
            with self.subTest(body=body):
                self.assertError(self.request("POST", "/api/v1/builds", body), 400, "invalid_field")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.files(), before)


class SetImageTest(ImagesApiTest):
    """priv may go to an earlier Build of the Base image or to rust, which has a current Build."""

    def setUp(self):
        super().setUp()
        self.add_build("base", "20261101-1530", current=False)
        self.add_build("rust", "20261102-040000", base_build=OLD)

    def put(self, body, vm="priv"):
        return self.request("PUT", f"/api/v1/vms/{vm}/image", body)

    def test_setting_a_vms_image_and_build(self):
        status, result = self.put({"image": "base", "build": "20261101-1530"})[:2]
        self.assertEqual(status, 200, result)
        self.assertTrue(result.pop("message").startswith("priv: Image base, pinned to Build 20261101-1530"))
        self.assertEqual(result, {"vm": "priv", "image": "base", "build": "20261101-1530"})
        self.assertEqual((self.record("priv")["image"], self.record("priv")["build"]), ("base", "20261101-1530"))
        status, result = self.put({"image": "rust", "build": None})[:2]
        self.assertEqual((status, result["image"], result["build"]), (200, "rust", None))
        self.assertEqual((self.record("priv")["image"], self.record("priv")["build"]), ("rust", None))
        # the same again changes nothing and records nothing
        self.assertEqual(self.put({"image": "rust"})[0], 200)
        self.assertEqual((self.record("priv")["image"], self.record("priv")["build"]), ("rust", None))
        self.assertEqual(self.record("work")["image"], "base")
        self.assertEqual(self.actions(), [("set-image", "ok", ACTOR)] * 2)

    def test_a_refusal_of_agentbox_is_passed_on(self):
        before = self.files()
        for vm, body, status, code, detail in (
                ("priv", {"image": "base", "build": "20250101-0000"}, 404, "build_not_found",
                 "Build 20250101-0000 of Image base does not exist"),
                ("priv", {"image": "cuda"}, 409, "image_has_no_build", "Image cuda has no Build"),
                ("lab", {"image": "base"}, 404, "vm_not_found", "No such VM: lab")):
            with self.subTest(body=body):
                answer = self.put(body, vm)
                self.assertError(answer, status, code)
                self.assertTrue(answer[1]["error"]["detail"].startswith(detail), answer[1])
        self.assertEqual(self.files(), before)
        self.assertEqual(self.actions(), [("set-image", "failed", ACTOR)] * 3)

    def test_odd_image_choices_never_reach_agentbox(self):
        before = self.files()
        for body in ({}, {"image": "-x"}, {"image": "base", "build": "--force"}, {"image": "base", "build": 20261101},
                     {"image": "base", "build": "latest"}, {"image": 3}):
            with self.subTest(body=body):
                self.assertError(self.put(body), 400, "invalid_field")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.files(), before)


class AccessTest(ImagesApiTest):
    def test_needs_a_session_and_the_csrf_header(self):
        self.add_build_unit()
        before = self.files()
        self.assertError(self.request("POST", "/api/v1/builds", None, header=False), 403, "csrf_header_missing")
        self.assertError(self.request("PUT", "/api/v1/vms/priv/image", None, header=False), 403,
                         "csrf_header_missing")
        self.cookie = None
        for method, path, body in (("GET", "/api/v1/images", None), ("GET", "/api/v1/images/base/log", None),
                                   ("POST", "/api/v1/builds", {"image": "base"}),
                                   ("PUT", "/api/v1/vms/priv/image", {"image": "base"})):
            with self.subTest(path=path):
                self.assertError(self.request(method, path, body), 401, "unauthenticated")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.files(), before)
        self.assertEqual(self.actions(), [])


if __name__ == "__main__":
    unittest.main()
