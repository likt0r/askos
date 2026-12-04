"""Control Room backend (`web/agentbox-web`): creating and deleting a VM and its SSH access, through
the real CLI (test_control_room.RealCliTest: bin/agentbox under AGENTBOX_ROOT, called as the
Control Room's sudo rule calls it, with the fakes of the CLI's tests on PATH: virsh, qemu-img,
virt-install, ...). The tests check the answer, the VM's record and files after it, and the CLI's
Activity with its actor.

The arguments of the calls are checked where they are the contract: an SSH key goes to agentbox
as its text on stdin only, never as an argument or a file; and nothing runs for a request the
backend refuses itself.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_control_room  # noqa: E402
import vm_records  # noqa: E402
from real_cli import (ARCHIVED, LAPTOP, LAPTOP_FP, PHONE, NewVms, entry, fingerprint, in_libvirt,  # noqa: E402
                      key, store_allowlist, stored_allowlist)
from test_control_room import ACTOR, RealCliTest  # noqa: E402

# the throwaway certificate and password of the harness
setUpModule = test_control_room.setUpModule
tearDownModule = test_control_room.tearDownModule

CONF = "etc/agentbox"
DATA_DISK = "var/lib/agentbox/vms/lab-data.qcow2"
SSH_SOCKET = "etc/systemd/system/agentbox-ssh-work.socket"


class VmsTest(NewVms, RealCliTest):
    """work and priv on the Host of real_cli.py, signed in; lab and lab2 are free to create."""

    def lay_out(self):
        super().lay_out()
        self.add_vms()

    def setUp(self):
        super().setUp()
        self.login()

    def root_runs(self, *args, stdin=None):
        """agentbox as root at the Host, for the state a test starts from; its Activity does not count."""
        code, out, err = self.run_agentbox(*args, "--json", stdin=stdin)
        self.assertEqual(code, 0, err)
        self.forget_activity()
        self.forget_calls()
        return json.loads(out) if out else None

    def record(self, vm):
        return vm_records.read(self.root, vm)

    def registry(self):
        return sorted(os.listdir(self.path(f"{CONF}/vms")))

    def files(self):
        """Every file under the root but the locks, which a refused change may leave."""
        return {k: v for k, v in self.snapshot().items() if "/locks/" not in k}


class CreateTest(VmsTest):
    def create(self, body, name="lab"):
        return self.request("POST", "/api/v1/vms", {"name": name, **body})[:2]

    def test_fields_map_to_options(self):
        store_allowlist(self.path(CONF), entry("docs.rs", "priv", note="Rust docs"), entry("crates.io", "work"))
        status, obj = self.create({"image": "base", "memory_mib": 8192, "data_disk_gib": "50",
                                   "github_owners": ["likt0r", " acme-corp ", ""], "copy_allowlist_from": "priv"})
        self.assertEqual(status, 201, obj)
        self.assertTrue(obj.pop("message").startswith("lab: entered into the registry"))
        self.assertEqual(obj, {"vm": "lab", "network": 3, "orca_port": 6803, "image": "base", "memory_mib": 8192,
                               "data_disk_gib": 50, "container_image_cleanup": True,
                               "container_image_cleanup_days": 7, "github_owners": ["likt0r", "acme-corp"],
                               "allowlist_from": "priv", "ssh_keys_from": None, "ssh_keys": []})
        rec = self.record("lab")
        self.assertEqual((rec["image"], rec["memory_mib"], rec["data_disk_gib"], rec["github_owners"]),
                         ("base", 8192, 50, ["likt0r", "acme-corp"]))
        self.assertIn(["create", "-q", "-f", "qcow2", self.path(DATA_DISK), "50G"],
                      [c["argv"] for c in self.calls("qemu-img")])
        lab = [e for e in stored_allowlist(self.path(CONF)) if e["scope"] == "lab"]
        self.assertEqual([(e["domain"], e["note"]) for e in lab], [("docs.rs", "Rust docs")])
        self.assertEqual(self.actions(), [("create", "ok", ACTOR)])

    def test_without_fields_agentbox_uses_its_defaults(self):
        for name, body in (("lab", {}), ("lab2", {"image": None, "memory_mib": "", "github_owners": None,
                                                  "copy_allowlist_from": None})):
            with self.subTest(body=body):
                status, obj = self.create(body, name)
                self.assertEqual(status, 201, obj)
                self.assertEqual((obj["allowlist_from"], obj["ssh_keys_from"]), (None, None))
                rec = self.record(name)
                self.assertEqual((rec["image"], rec["build"], rec["memory_mib"], rec["data_disk_gib"],
                                  rec["github_owners"]), ("base", None, 26624, 300, []))
        self.assertEqual(self.actions(), [("create", "ok", ACTOR)] * 2)

    def test_values_stay_values(self):
        """Each value reaches agentbox whole, as the value of its option: agentbox names it as given."""
        before = self.files()
        for body, status, code, detail in (
                ({"image": "--delete-data-disk"}, 404, "image_not_found",
                 "No such Image: --delete-data-disk (available: base)"),
                ({"copy_allowlist_from": "priv --json"}, 404, "vm_not_found", "No such VM: priv --json"),
                ({"memory_mib": "8192 --data-disk-gib=1"}, 400, "invalid_memory",
                 "--memory-mib must be a whole number from 1024 to")):
            with self.subTest(body=body):
                answer = self.request("POST", "/api/v1/vms", {"name": "lab", **body})
                self.assertError(answer, status, code)
                self.assertTrue(answer[1]["error"]["detail"].startswith(detail), answer[1])
        self.assertEqual(len(self.cli_calls()), 3)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.registry(), ["priv.json", "work.json"])

    def test_odd_values_are_rejected_not_converted(self):
        before = self.files()
        for body in ({"memory_mib": True}, {"data_disk_gib": 5.5}, {"image": ["base"]}, {"github_owners": "likt0r"},
                     {"github_owners": [1]}, {"github_owners": ["-x"]}, {"copy_allowlist_from": {"vm": "priv"}}):
            with self.subTest(body=body):
                self.assertError(self.request("POST", "/api/v1/vms", {"name": "lab", **body}), 400, "invalid_field")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.files(), before)
        self.assertEqual(self.actions(), [])

    def test_refusal_of_agentbox_is_passed_on(self):
        before = self.files()
        answer = self.request("POST", "/api/v1/vms", {"name": "status"})
        self.assertError(answer, 400, "name_reserved")
        self.assertEqual(answer[1]["error"]["detail"], "the name status is reserved")
        self.assertIn("v1 POST post_vms -> FAILED name_reserved", self.server_log())
        self.assertEqual(self.files(), before)
        self.assertEqual(self.actions(), [("create", "failed", ACTOR)])

    def test_ssh_keys_are_copied_only_from_a_vm_name(self):
        """#136: copy_ssh_keys_from goes only as the value of --copy-ssh-keys-from, and only a VM
        name: anything else is no VM before agentbox runs."""
        self.root_runs("add-ssh-key", "priv", stdin=LAPTOP + "\n")
        status, obj = self.create({"copy_ssh_keys_from": " priv "})
        self.assertEqual(status, 201, obj)
        self.assertEqual((obj["ssh_keys_from"], obj["ssh_keys"]),
                         ("priv", [{"fingerprint": LAPTOP_FP, "name": "laptop", "type": "ssh-ed25519"}]))
        rec = self.record("lab")
        self.assertEqual([(k["fingerprint"], k["name"]) for k in rec["ssh_keys"]], [(LAPTOP_FP, "laptop")])
        self.assertNotIn("ssh_access", rec)
        for odd in ("priv --json", "--mine", "Priv", "../priv", "a" * 17, 5):
            with self.subTest(copy_ssh_keys_from=odd):
                answer = self.request("POST", "/api/v1/vms", {"name": "lab2", "copy_ssh_keys_from": odd})
                self.assertError(answer, 404, "vm_not_found")
                self.assertEqual(answer[1]["error"]["field"], "copy_ssh_keys_from")
        for odd in ({"vm": "priv"}, ["priv"], True):
            with self.subTest(copy_ssh_keys_from=odd):
                answer = self.request("POST", "/api/v1/vms", {"name": "lab2", "copy_ssh_keys_from": odd})
                self.assertError(answer, 400, "invalid_field")
        self.assertEqual(len(self.cli_calls()), 1)
        self.assertEqual(self.registry(), ["lab.json", "priv.json", "work.json"])

    def test_invalid_names_never_reach_agentbox(self):
        for name in ("Lab", "x", "a" * 17, "--all", "..", 5):
            with self.subTest(name=name):
                answer = self.request("POST", "/api/v1/vms", {"name": name})
                self.assertEqual(answer[0], 400)
                self.assertIn(answer[1]["error"]["code"], ("invalid_name", "invalid_field"))
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.registry(), ["priv.json", "work.json"])


class DeleteTest(VmsTest):
    WORK = '{"repos": "unpushed work"}'

    def add_lab(self, name="lab"):
        """A VM created by root, with work on its Data disk."""
        self.root_runs("create", name)
        self.write(f"var/lib/agentbox/vms/{name}-data.qcow2", self.WORK)

    def delete(self, body, name="lab"):
        return self.request("DELETE", f"/api/v1/vms/{name}", body)

    def archive(self):
        try:
            return sorted(os.listdir(self.path("var/lib/agentbox/archive")))
        except FileNotFoundError:
            return []

    def test_requires_the_typed_name(self):
        before = self.files()
        for body in ({}, {"confirm": "priv"}, {"confirm": "WORK"}, {"confirm": " work"}, {"confirm": None},
                     {"confirm": ["work"]}):
            with self.subTest(body=body):
                self.assertError(self.delete(body, name="work"), 400, "confirmation_required")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.files(), before)
        self.assertEqual(self.actions(), [])

    def test_archives_the_data_disk_by_default(self):
        self.add_lab()
        status, obj, _ = self.delete({"confirm": "lab"})
        self.assertEqual(status, 200, obj)
        self.assertEqual((obj["vm"], obj["data_disk"]), ("lab", "archived"))
        [archived] = self.archive()
        self.assertRegex(archived, ARCHIVED)
        self.assertEqual(os.path.basename(obj["archive"]), archived)
        self.assertEqual(self.read(f"var/lib/agentbox/archive/{archived}"), self.WORK)
        self.assertEqual(self.registry(), ["priv.json", "work.json"])
        self.assertFalse(os.path.exists(self.path(DATA_DISK)))
        self.assertEqual(self.actions(), [("delete", "ok", ACTOR)])
        self.assertIn("lab v1 DELETE delete_vm -> ok", self.server_log())

    def test_deletes_the_data_disk_only_when_asked(self):
        self.add_lab()
        self.add_lab("lab2")
        status, obj, _ = self.delete({"confirm": "lab", "delete_data_disk": False})
        self.assertEqual((status, obj["data_disk"]), (200, "archived"), obj)
        status, obj, _ = self.delete({"confirm": "lab2", "delete_data_disk": True}, name="lab2")
        self.assertEqual((status, obj["data_disk"], obj["archive"]), (200, "deleted", None), obj)
        self.assertRegex(" ".join(self.archive()), ARCHIVED)
        self.assertEqual(len(self.archive()), 1)
        self.assertFalse(os.path.exists(self.path("var/lib/agentbox/vms/lab2-data.qcow2")))
        self.assertEqual(self.registry(), ["priv.json", "work.json"])
        for odd in ("true", 1, "yes", None):
            with self.subTest(delete_data_disk=odd):
                self.assertError(self.delete({"confirm": "work", "delete_data_disk": odd}, name="work"), 400,
                                 "invalid_field")
        self.assertEqual(len(self.cli_calls()), 2)
        self.assertEqual(self.actions(), [("delete", "ok", ACTOR)] * 2)

    def test_failure_is_reported(self):
        answer = self.delete({"confirm": "nope"}, name="nope")
        self.assertError(answer, 404, "vm_not_found")
        self.assertEqual(answer[1]["error"]["detail"], "No such VM: nope")
        self.assertEqual(self.registry(), ["priv.json", "work.json"])
        self.assertEqual(self.actions(), [("delete", "failed", ACTOR)])


class SshAccessTest(VmsTest):
    """#135: SSH access from the Control Room. The key goes to agentbox only on stdin, never as
    an argument (agentbox reads no file for the Control Room); the body limit leaves room for
    any RSA key agentbox takes."""

    def keys(self, vm="work"):
        return [(k["fingerprint"], k["name"]) for k in self.record(vm).get("ssh_keys", [])]

    def assert_on_stdin_only(self, line):
        """The last agentbox call is add-ssh-key for work with the key's text on stdin, and neither
        the key nor a file in its arguments: the contract of argv here."""
        argv, stdin = self.cli_calls()[-1], self.cli_stdins()[-1]
        self.assertEqual(argv[0], "add-ssh-key")
        self.assertEqual([a for a in argv[1:] if not a.startswith("--")], ["work"])
        self.assertFalse({"--mine", "--yes"} & {a.partition("=")[0] for a in argv}, argv)
        self.assertNotIn(line.split()[1], json.dumps(self.cli_calls()))
        self.assertEqual(stdin, line + "\n")

    def test_the_key_goes_only_on_stdin(self):
        line = key("ssh-rsa", bits=4096, comment="my laptop")
        status, obj, _ = self.request("POST", "/api/v1/vms/work/ssh-keys", {"key": line + "\n", "name": " laptop "})
        self.assertEqual(status, 201, obj)
        self.assertEqual({k: obj[k] for k in ("vm", "fingerprint", "name", "type", "enabled", "keys")},
                         {"vm": "work", "fingerprint": fingerprint(line), "name": "laptop", "type": "ssh-rsa",
                          "enabled": False, "keys": 1})
        [stored] = self.record("work")["ssh_keys"]
        self.assertEqual((stored["key"], stored["name"], stored["added_by"]),
                         (" ".join(line.split()[:2]), "laptop", ACTOR))
        # argv is the contract here: the key only on stdin
        self.assertEqual(len(self.cli_calls()), 1)
        self.assert_on_stdin_only(line)
        self.assertEqual(self.actions(), [("ssh.key-added", "ok", ACTOR)])
        self.assertIn("work v1 POST post_ssh_key -> ok", self.server_log())
        self.assertNotIn(line.split()[1], self.server_log())

    def test_the_body_limit_holds_and_takes_the_largest_rsa_key(self):
        """RSA 4096 is the usual large key; agentbox takes RSA up to 16384 bits, ~2.8 KiB."""
        lines = [key("ssh-rsa", seed=bits, bits=bits, comment="laptop") for bits in (4096, 16384)]
        for line in lines:
            with self.subTest(bits=len(line)):
                status, obj, _ = self.request("POST", "/api/v1/vms/work/ssh-keys", {"key": line})
                self.assertEqual(status, 201, obj)
        self.assertEqual(self.keys(), [(fingerprint(line), "laptop") for line in lines])
        answer = self.request("POST", "/api/v1/vms/work/ssh-keys",
                              {"key": key("ssh-rsa", seed=3, bits=4096) + " " * 8192})
        self.assertError(answer, 413, "body_too_large")
        self.assertEqual(len(self.cli_calls()), 2)
        self.assertEqual(len(self.keys()), 2)

    def test_the_connection_help_is_ssh_config_unchanged(self):
        in_libvirt(self.root)       # root through sudo: here, a member of libvirt
        self.root_runs("set-ssh", "work", "on")
        self.root_runs("add-ssh-key", "work", stdin=LAPTOP + "\n")
        status, obj = self.get("/api/v1/vms/work/ssh-config")
        self.assertEqual(status, 200, obj)
        self.assertEqual(obj, self.root_runs("ssh-config", "work"))
        self.assertEqual([h["command"] for h in obj["hosts"]], ["ssh work.agentbox"])
        # priv has no SSH access: no host
        self.assertEqual(self.get("/api/v1/vms/priv/ssh-config"), (200, {"mode": "local", "hosts": []}))

    def test_a_copy_names_only_the_other_vm(self):
        """#136: {"from": <vm>} is add-ssh-key --from=<vm>, nothing on stdin, nothing else: the
        answer, with which keys went in and which not, passes through unchanged."""
        self.root_runs("add-ssh-key", "priv", stdin=LAPTOP + "\n")
        self.root_runs("add-ssh-key", "priv", stdin=PHONE + "\n")
        self.root_runs("add-ssh-key", "work", "--name=mine", stdin=LAPTOP + "\n")
        status, obj = self.request("POST", "/api/v1/vms/work/ssh-keys", {"from": "priv"})[:2]
        self.assertEqual(status, 200, obj)
        self.assertEqual((obj["vm"], obj["from"], obj["keys"]), ("work", "priv", 2))
        self.assertEqual(obj["added"], [{"type": "ssh-ed25519", "fingerprint": fingerprint(PHONE), "name": "phone"}])
        self.assertEqual([(k["fingerprint"], k["error"]) for k in obj["skipped"]], [(LAPTOP_FP, "ssh_key_duplicate")])
        self.assertEqual(self.keys(), [(LAPTOP_FP, "mine"), (fingerprint(PHONE), "phone")])
        self.assertEqual(self.actions(), [("ssh.key-added", "ok", ACTOR)])
        # nothing on stdin: agentbox reads none with --from, so only the call itself shows it
        self.assertEqual(self.cli_stdins(), [""])
        before = self.files()
        for body, status, code in (({"from": "priv", "key": "ssh-ed25519 AAAA"}, 400, "invalid_field"),
                                   ({"from": "priv", "name": "x"}, 400, "invalid_field"),
                                   ({"from": "priv", "key": ""}, 400, "invalid_field"),
                                   ({"from": "work"}, 400, "invalid_field"),
                                   ({"from": "--mine"}, 404, "vm_not_found"),
                                   ({"from": "priv --yes"}, 404, "vm_not_found"),
                                   ({"from": "/root/.ssh/id_ed25519.pub"}, 404, "vm_not_found"),
                                   ({"from": ["priv"]}, 404, "vm_not_found"),
                                   ({"from": None}, 404, "vm_not_found")):
            with self.subTest(body=body):
                answer = self.request("POST", "/api/v1/vms/work/ssh-keys", body)
                self.assertError(answer, status, code)
                self.assertEqual(answer[1]["error"]["field"], "from")
        self.assertEqual(len(self.cli_calls()), 1)
        self.assertEqual(self.files(), before)
        # a VM name agentbox does not know: its own refusal
        answer = self.request("POST", "/api/v1/vms/work/ssh-keys", {"from": "nope"})
        self.assertError(answer, 404, "vm_not_found")
        self.assertEqual(answer[1]["error"]["detail"], "No such VM: nope")

    def test_refusals_of_agentbox_pass_through(self):
        answer = self.request("POST", "/api/v1/vms/work/ssh-keys", {"key": key("ssh-rsa", bits=2048)})
        self.assertError(answer, 400, "ssh_key_too_weak")
        self.assertEqual(self.keys(), [])
        self.assertEqual(self.actions(), [("ssh.key-added", "failed", ACTOR)])
        # SSH access off for a VM whose guest agent does not answer: saved, but not taken
        self.root_runs("set-ssh", "work", "on")
        self.scenario(agent_down=True)
        answer = self.request("PUT", "/api/v1/vms/work/ssh", {"enabled": False})
        self.assertError(answer, 503, "ssh_pending")
        self.assertTrue(answer[1]["error"]["detail"].startswith("work: the change is saved, but the VM did not "
                                                                "take it"), answer[1])
        self.assertIs(self.record("work")["ssh_access"], False)
        self.assertFalse(os.path.exists(self.path(SSH_SOCKET)))
        self.assertEqual(self.actions(), [("ssh.disabled", "failed", ACTOR)])


    def test_ssh_access_on_and_off(self):
        self.assertFalse(self.record("work").get("ssh_access"))
        status, obj = self.request("PUT", "/api/v1/vms/work/ssh", {"enabled": True})[:2]
        self.assertEqual(status, 200, obj)
        self.assertIs(self.record("work")["ssh_access"], True)
        self.assertTrue(os.path.exists(self.path(SSH_SOCKET)))
        status, obj = self.request("PUT", "/api/v1/vms/work/ssh", {"enabled": False})[:2]
        self.assertEqual(status, 200, obj)
        self.assertIs(self.record("work")["ssh_access"], False)
        self.assertFalse(os.path.exists(self.path(SSH_SOCKET)))
        self.assertEqual(self.actions(), [("ssh.enabled", "ok", ACTOR), ("ssh.disabled", "ok", ACTOR)])

class AccessTest(RealCliTest):
    def test_create_and_delete_need_a_session(self):
        before = self.snapshot()
        for method, path, body in (("POST", "/api/v1/vms", {"name": "lab"}),
                                   ("DELETE", "/api/v1/vms/lab", {"confirm": "lab"})):
            with self.subTest(method=method):
                self.assertError(self.request(method, path, body), 401, "unauthenticated")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.snapshot(), before)

    def test_create_and_delete_need_the_x_agentbox_header(self):
        self.login()
        before = self.snapshot()
        for method, path in (("POST", "/api/v1/vms"), ("DELETE", "/api/v1/vms/lab")):
            with self.subTest(method=method):
                # no body: the server answers 403 before reading it (see test_control_room.py)
                self.assertError(self.request(method, path, None, header=False), 403, "csrf_header_missing")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
