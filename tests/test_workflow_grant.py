"""The Workflow grant (ADR 0027): `agentbox allow-workflows` and `end-workflows` write and remove
<CONF>/github/workflows-<vm>.conf, and the token service (github-app/agentbox-gh-tokend) asks
GitHub for workflows: write only while it covers the repository asked for.

Run from the repo root: python3 -m unittest discover -s tests
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vm_records  # noqa: E402
from real_cli import AGENTBOX, REPO  # noqa: E402

sys.path.insert(0, REPO)
from agentbox import activity, workflow_grant  # noqa: E402

TOKEND = os.path.join(REPO, "github-app", "agentbox-gh-tokend")
USUAL = {"contents": "write", "pull_requests": "write", "issues": "write", "checks": "read", "statuses": "read",
         "metadata": "read"}


class GrantTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.github = os.path.join(self.dir, "etc", "agentbox", "github")
        os.makedirs(self.github)
        vm_records.write(self.dir, vm_records.record("priv", 2, github_owners=["likt0r", "Correctiv"]),
                         vm_records.record("work", 1))

    def file(self, vm="priv"):
        return os.path.join(self.github, f"workflows-{vm}.conf")

    def grant(self, text, vm="priv"):
        with open(self.file(vm), "w") as f:
            f.write(text)


class AllowWorkflowsTest(GrantTest):
    def run_agentbox(self, *args):
        env = {"PATH": os.environ["PATH"], "AGENTBOX_ROOT": self.dir, "LANG": "C.UTF-8", "TZ": "UTC"}
        r = subprocess.run([AGENTBOX, *args], capture_output=True, text=True, env=env, timeout=60)
        return r.returncode, r.stdout, r.stderr

    def stored(self, vm="priv"):
        with open(self.file(vm)) as f:
            lines = f.read().splitlines()
        return lines, stat.S_IMODE(os.stat(self.file(vm)).st_mode)

    def test_five_minutes_by_default_for_one_repository(self):
        before = int(time.time())
        code, out, err = self.run_agentbox("allow-workflows", "priv", "likt0r/askos", "--json")
        self.assertEqual((code, err), (0, ""))
        answer = json.loads(out)
        lines, mode = self.stored()
        self.assertEqual(mode, 0o640)
        self.assertEqual(lines[1], "REPO=likt0r/askos")
        until = int(lines[0].removeprefix("UNTIL="))
        self.assertTrue(before + 300 <= until <= int(time.time()) + 300, (before, until))
        self.assertEqual({k: v for k, v in answer.items() if k != "message"},
                         {"vm": "priv", "repository": "likt0r/askos", "minutes": 5,
                          "until": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))})
        with open(self.file(), "rb") as f:
            self.assertEqual(workflow_grant.parse(f.read()), {"repository": "likt0r/askos", "until": until})

    def test_minutes_given_and_an_owner_in_any_case(self):
        code, out, err = self.run_agentbox("allow-workflows", "priv", "correctiv/site", "60")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("priv: tokens for correctiv/site may change workflows until ", out)
        lines, _ = self.stored()
        self.assertAlmostEqual(int(lines[0].removeprefix("UNTIL=")), time.time() + 3600, delta=5)

    def test_a_new_grant_replaces_the_one_before(self):
        self.run_agentbox("allow-workflows", "priv", "likt0r/askos")
        self.run_agentbox("allow-workflows", "priv", "likt0r/other", "2")
        lines, _ = self.stored()
        self.assertEqual(lines[1], "REPO=likt0r/other")
        self.assertEqual(os.listdir(self.github), ["workflows-priv.conf"])

    def test_refused_without_writing_anything(self):
        cases = [
            (("priv", "someone/repo"), "owner_not_allowed",
             "someone is not a GitHub owner of the VM priv (agentbox set-owners)"),
            (("work", "likt0r/askos"), "owner_not_allowed",
             "likt0r is not a GitHub owner of the VM work (agentbox set-owners)"),
            (("priv", "likt0r"), "invalid_repository", "the repository must be <owner>/<repo>"),
            (("priv", "likt0r/askos/x"), "invalid_repository", "the repository must be <owner>/<repo>"),
            (("priv", "-likt0r/askos"), "invalid_repository", "the repository must be <owner>/<repo>"),
            (("priv", "likt0r/askos", "0"), "invalid_workflow_minutes", "minutes must be from 1 to 60"),
            (("priv", "likt0r/askos", "61"), "invalid_workflow_minutes", "minutes must be from 1 to 60"),
            (("priv", "likt0r/askos", "5m"), "invalid_workflow_minutes", "minutes must be from 1 to 60"),
            (("lab", "likt0r/askos"), "vm_not_found", "No such VM: lab"),
        ]
        for args, error, message in cases:
            with self.subTest(args=args):
                code, out, err = self.run_agentbox("allow-workflows", *args, "--json")
                self.assertNotEqual(code, 0)
                self.assertEqual(out, "")
                failure = json.loads(err.splitlines()[-1])
                self.assertEqual((failure["error"], failure["message"]), (error, message))
                self.assertEqual(os.listdir(self.github), [])

    def test_usage(self):
        code, _, err = self.run_agentbox("allow-workflows", "priv")
        self.assertEqual((code, err), (2, "agentbox: usage: agentbox allow-workflows <vm> <owner>/<repo> "
                                          "[<minutes>] [--json]\n"))

    def test_end_workflows_removes_the_grant(self):
        self.run_agentbox("allow-workflows", "priv", "likt0r/askos")
        code, out, err = self.run_agentbox("end-workflows", "priv", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), {"vm": "priv", "ended": True, "message": "priv: Workflow grant ended"})
        self.assertEqual(os.listdir(self.github), [])
        self.assertEqual(self.run_agentbox("end-workflows", "priv"), (0, "priv: no Workflow grant was running\n", ""))

    def test_an_expired_grant_counts_as_none_and_end_removes_it(self):
        self.grant(f"UNTIL={int(time.time()) - 1}\nREPO=likt0r/askos\n")
        self.assertIsNone(workflow_grant.current("priv"))
        self.assertEqual(self.run_agentbox("end-workflows", "priv"), (0, "priv: no Workflow grant was running\n", ""))
        self.assertEqual(os.listdir(self.github), [])


class ParseTest(unittest.TestCase):
    """What counts as a grant: the same rules as the token service's (TokenServiceGrantTest)."""

    def test_rules(self):
        now = 1_800_000_000
        cases = [
            (b"UNTIL=1800000300\nREPO=likt0r/askos\n", {"repository": "likt0r/askos", "until": 1800000300}),
            (b"REPO=likt0r/askos\r\nUNTIL=1800003600\r\n", {"repository": "likt0r/askos", "until": 1800003600}),
            (b"UNTIL=1800000000\nREPO=likt0r/askos\n", None),       # runs out now
            (b"UNTIL=1800003601\nREPO=likt0r/askos\n", None),       # more than an hour away
            (b"UNTIL=soon\nREPO=likt0r/askos\n", None),
            (b"UNTIL=1800000300\nREPO=likt0r\n", None),
            (b"UNTIL=1800000300\n", None),
            (b"", None),
        ]
        for data, expected in cases:
            with self.subTest(data=data):
                self.assertEqual(workflow_grant.parse(data, now), expected)


class TokenServiceGrantTest(GrantTest):
    """agentbox-gh-tokend with GitHub and the App's key stood in for in-process, as in
    test_registry.SeveralAppsTest."""

    def setUp(self):
        super().setUp()
        with open(os.path.join(self.github, "app.conf"), "w") as f:
            f.write("APP_ID=9\nAPP_ID=10\n")
        loader = importlib.machinery.SourceFileLoader("agentbox_gh_tokend", TOKEND)
        self.tokend = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(self.tokend)
        self.asked = []            # (App ID, path, permissions asked for or None)
        self.refuse_workflows = set()   # Apps whose installation has not accepted workflows

    def urlopen(self, req, timeout=None):
        app = req.get_header("Authorization").removeprefix("Bearer jwt-")
        path = req.full_url.removeprefix("https://api.github.com")
        body = json.loads(req.data) if req.data else None
        self.asked.append((app, path, body and body["permissions"]))
        if path.endswith("/installation"):
            return io.BytesIO(json.dumps({"id": int(app) * 10}).encode())
        if "workflows" in body["permissions"] and app in self.refuse_workflows:
            raise urllib.error.HTTPError(req.full_url, 422, "x", {}, io.BytesIO(
                b'{"message": "The permissions requested are not granted to this installation.", '
                b'"documentation_url": "https://docs.github.com/rest/apps/apps"}'))
        return io.BytesIO(json.dumps({"token": f"ghs_from_{app}", "expires_at": "2026-12-17T13:00:00Z"}).encode())

    def request(self, line, vm="priv"):
        err, out = io.StringIO(), io.StringIO()
        with mock.patch.object(self.tokend, "REGISTRY", self.dir + "/etc/agentbox/vms"), \
                mock.patch.object(self.tokend, "CONF_DIR", self.github), \
                mock.patch.object(self.tokend, "app_jwt", lambda app_id: f"jwt-{app_id}"), \
                mock.patch.object(self.tokend.urllib.request, "urlopen", self.urlopen), \
                mock.patch.object(sys, "argv", ["agentbox-gh-tokend", vm]), \
                mock.patch.object(sys, "stdin", io.StringIO(line + "\n")), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            self.tokend.main()
        return json.loads(out.getvalue()), err.getvalue()

    def asked_for(self):
        return [perms for _, path, perms in self.asked if path.endswith("/access_tokens")]

    def entry(self, log, vm="priv"):
        return activity.github_entry({"__REALTIME_TIMESTAMP": "1793700000000000",
                                      "SYSLOG_IDENTIFIER": f"agentbox-gh-{vm}", "MESSAGE": log.strip()})

    def test_without_a_grant_the_usual_permissions(self):
        answer, log = self.request("likt0r/askos")
        self.assertEqual(answer["token"], "ghs_from_9")
        self.assertEqual(self.asked_for(), [USUAL])
        self.assertEqual(log, "[priv] token for likt0r/askos until 2026-12-17T13:00:00Z by App 9\n")
        self.assertNotIn("workflows", self.entry(log)["params"])

    def test_with_a_grant_workflows_for_exactly_that_repository(self):
        self.grant(f"UNTIL={int(time.time()) + 300}\nREPO=likt0r/askos\n")
        answer, log = self.request("Likt0r/Askos")
        self.assertEqual(answer, {"token": "ghs_from_9", "expires_at": "2026-12-17T13:00:00Z"})
        self.assertEqual(self.asked_for(), [{**USUAL, "workflows": "write"}])
        self.assertEqual(log, "[priv] token for Likt0r/Askos until 2026-12-17T13:00:00Z by App 9 with workflows\n")
        entry = self.entry(log)
        self.assertEqual((entry["code"], entry["params"]["workflows"], entry["params"]["app_id"]),
                         ("github.token", True, "9"))
        self.assertEqual(entry["description"],
                         "GitHub token for Likt0r/Askos until 2026-12-17T13:00:00Z by App 9, may change workflows")

    def test_no_workflows_outside_the_grant(self):
        now = int(time.time())
        cases = [
            ("another repository of the VM", f"UNTIL={now + 300}\nREPO=likt0r/askos\n", "likt0r/other", "priv"),
            ("another VM's grant", f"UNTIL={now + 300}\nREPO=likt0r/askos\n", "likt0r/askos", "other"),
            ("run out", f"UNTIL={now - 1}\nREPO=likt0r/askos\n", "likt0r/askos", "priv"),
            ("more than an hour away", f"UNTIL={now + 3700}\nREPO=likt0r/askos\n", "likt0r/askos", "priv"),
            ("broken", "UNTIL=tomorrow\nREPO=likt0r/askos\n", "likt0r/askos", "priv"),
            ("without a repository", f"UNTIL={now + 300}\n", "likt0r/askos", "priv"),
            ("a prefix of the repository", f"UNTIL={now + 300}\nREPO=likt0r/ask\n", "likt0r/askos", "priv"),
        ]
        vm_records.write(self.dir, vm_records.record("other", 3, github_owners=["likt0r"]))
        for what, text, repo, owner_of_grant in cases:
            with self.subTest(what):
                for name in os.listdir(self.github):
                    if name.startswith("workflows-"):
                        os.remove(os.path.join(self.github, name))
                self.grant(text, vm=owner_of_grant)
                self.asked = []
                answer, log = self.request(repo)
                self.assertIn("token", answer)
                self.assertEqual(self.asked_for(), [USUAL])
                self.assertNotIn("with workflows", log)

    def test_the_owner_check_comes_first(self):
        self.grant(f"UNTIL={int(time.time()) + 300}\nREPO=someone/repo\n")
        answer, _ = self.request("someone/repo")
        self.assertEqual(answer, {"error": "someone is not a GitHub owner of the VM priv"})
        self.assertEqual(self.asked, [])

    def test_an_installation_without_the_permission_is_refused_by_name(self):
        self.grant(f"UNTIL={int(time.time()) + 300}\nREPO=likt0r/askos\n")
        self.refuse_workflows = {"9"}
        answer, log = self.request("likt0r/askos")
        message = ("the installation of GitHub App 9 on likt0r has no workflows permission (enable Workflows: Read "
                   "and write in the App, then accept it on the installation)")
        self.assertEqual(answer, {"error": message})
        self.assertEqual(log, f"[priv] refused: 'likt0r/askos': workflows-not-granted app_id=9: {message}\n")
        # never a token without workflows in its place, and no other App
        self.assertEqual(self.asked_for(), [{**USUAL, "workflows": "write"}])
        self.assertEqual({a for a, _, _ in self.asked}, {"9"})
        entry = self.entry(log)
        self.assertEqual((entry["reason"], entry["params"]["app_id"]), ("workflows-not-granted", "9"))

    def test_another_422_stays_github_status(self):
        """Without a grant, and during one when GitHub's message is not about permissions (a
        repository the installation cannot reach), or there is none."""
        bodies = [b'{"message": "The permissions requested are not granted to this installation."}',
                  b'{"message": "There is at least one repository that does not exist or is not accessible '
                  b'to the parent installation."}', b"", b"<html>no JSON</html>"]
        for grant in (False, True):
            for body in bodies[0 if not grant else 1:]:
                with self.subTest(grant=grant, body=body):
                    def unprocessable(req, timeout=None):
                        if req.full_url.endswith("/installation"):
                            return io.BytesIO(b'{"id": 90}')
                        raise urllib.error.HTTPError(req.full_url, 422, "x", {}, io.BytesIO(body))
                    self.urlopen = unprocessable
                    if grant:
                        self.grant(f"UNTIL={int(time.time()) + 300}\nREPO=likt0r/askos\n")
                    answer, log = self.request("likt0r/askos")
                    self.assertEqual(answer, {"error": "GitHub answered 422 (GitHub App 9)"})
                    self.assertEqual(log, "[priv] refused: 'likt0r/askos': github-status status=422 app_id=9: "
                                          "GitHub answered 422 (GitHub App 9)\n")


if __name__ == "__main__":
    unittest.main()
