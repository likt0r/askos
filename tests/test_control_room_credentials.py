"""Control Room backend (`web/agentbox-web`), credentials (#18): the Claude token, the secrets of
a VM, its GitHub owners, the GitHub Apps and the GitHub tokens per VM, through the real CLI
(test_control_room.RealCliTest: bin/agentbox under AGENTBOX_ROOT, called as the Control Room's
sudo rule calls it, with curl standing in for Anthropic or GitHub). The tests check the answer,
what is stored after it, and the CLI's Activity with its actor.

The arguments of the calls are checked where they are the contract: a secret goes to agentbox
on stdin only (cli_stdins), never in its arguments, and nothing runs for a refused request. A
secret never shows up in a response, the server's log (stderr, the Host journal in production),
either journal (the CLI's Activity, the server's sign-ins), the arguments of a program the CLI
runs, or a file under the root but where it is kept. That the backend hides a secret agentbox
echoes by mistake is tested with an injected answer (respond): the real CLI never echoes one.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_control_room  # noqa: E402
import vm_records  # noqa: E402
from journal_writers import write_passwd  # noqa: E402
from real_cli import (app_key, fw_cfg_line, installation, journal_entry, key_lines, public,  # noqa: E402
                      store_github_apps)
from test_control_room import ACTOR, RealCliTest, failure  # noqa: E402
from test_credentials import AUTH_ERROR, OK_ANSWER  # noqa: E402

# the throwaway certificate and password of the harness
setUpModule = test_control_room.setUpModule
tearDownModule = test_control_room.tearDownModule

TOKEN = "sk-ant-oat01-Secret-Token_0123456789abcdef"
OLD_TOKEN = "sk-ant-oat01-Old-working-token_000"
TOKEN_FILE = "etc/agentbox/claude/token-priv"
SECRETS_FILE = "var/lib/agentbox/vm-secrets/priv.secrets"
GITHUB = "etc/agentbox/github"
APP_ID = "12345"
KEY_FILE = f"{GITHUB}/app-12345.pem"
# the App as GitHub describes it (fake_github_curl.py) and agentbox passes it on
APP = {"id": 12345, "slug": "agentbox-test", "name": "Agent Box Test", "owner": "likt0r",
       "html_url": "https://github.com/apps/agentbox-test",
       "install_url": "https://github.com/apps/agentbox-test/installations/new"}
HOUR = 3600


def strings(obj):
    """Every text in a JSON value, keys too, one per line: where a secret would show as it is."""
    if isinstance(obj, dict):
        return "\n".join(strings(k) + "\n" + strings(v) for k, v in obj.items())
    if isinstance(obj, list):
        return "\n".join(strings(v) for v in obj)
    return obj if isinstance(obj, str) else json.dumps(obj)


class CredentialsTest(RealCliTest):
    """work and priv, on the Host of real_cli.py."""

    def lay_out(self):
        super().lay_out()
        self.add_vms()

    def setUp(self):
        super().setUp()
        self.login()

    def record(self, vm="priv"):
        return vm_records.read(self.root, vm)

    def assert_on_stdin_only(self, command, secret):
        """The last agentbox call is `command`, told to read its secret from stdin (--no-prompt),
        with the secret on stdin and in none of its arguments: the contract of argv here."""
        argv, stdin = self.cli_calls()[-1], self.cli_stdins()[-1]
        self.assertEqual(argv[0], command)
        self.assertIn("--no-prompt", argv)
        for line in filter(None, (part.strip() for part in secret.splitlines())):
            self.assertFalse(any(line in a for a in argv), argv)
        self.assertEqual(stdin, secret)

    def assert_nowhere(self, secret, *responses, kept_in=()):
        """Neither the secret nor one of its long lines (a PEM key's) is in a response, the server's
        log, either journal, the arguments of an agentbox call, a call of a program the CLI ran
        (but its stdin), or a file under the root but those of kept_in."""
        parts = [secret.strip(), *key_lines(secret.encode())]
        texts = {"response": strings(list(responses)), "server log": self.server_log(),
                 "agentbox's arguments": strings(self.cli_calls()),
                 # but what they read on stdin (the headers curl gets so)
                 "calls of programs": strings([{k: v for k, v in c.items() if k not in ("stdin", "headers")}
                                               for c in self.calls()]),
                 "Activity": b"".join(self.activity.raw()).decode("utf-8", "replace"),
                 "sign-ins": b"".join(self.journald.raw()).decode("utf-8", "replace"),
                 **{path: content.decode("utf-8", "replace") for path, (content, _) in self.snapshot().items()
                    if path not in kept_in}}
        for part in parts:
            for where, text in texts.items():
                self.assertNotIn(part, text, where)


class ClaudeTokenTest(CredentialsTest):
    """No token stored yet (`none`, as regenerate writes it); Anthropic accepts the token."""

    def lay_out(self):
        super().lay_out()
        os.makedirs(self.path("etc/agentbox/claude"))
        self.store_token("none")
        self.anthropic(OK_ANSWER)

    def store_token(self, token):
        if os.path.exists(self.path(TOKEN_FILE)):
            os.chmod(self.path(TOKEN_FILE), 0o600)
        self.write(TOKEN_FILE, token + "\n", mode=0o400)

    def put(self, body):
        return self.request("PUT", "/api/v1/vms/priv/claude-token", body)[:2]

    def test_token_goes_on_stdin_only(self):
        status, obj = self.put({"token": TOKEN})
        self.assertEqual((status, obj), (200, {"vm": "priv", "stored": True, "length": len(TOKEN)}))
        self.assertEqual((self.read(TOKEN_FILE), self.mode(TOKEN_FILE)), (TOKEN + "\n", 0o400))
        # argv is the contract here: the token only on stdin
        self.assertEqual(len(self.cli_calls()), 1)
        self.assert_on_stdin_only("set-claude-token", TOKEN)
        # checked with Anthropic, on curl's stdin as well
        [curl] = self.calls("curl")
        self.assertIn(f"Authorization: Bearer {TOKEN}", curl["headers"])
        self.assertEqual(self.actions(), [("set-claude-token", "ok", ACTOR)])
        self.assertIn("priv v1 PUT put_claude_token -> ok", self.server_log())
        self.assert_nowhere(TOKEN, obj, kept_in=(TOKEN_FILE,))

    def test_a_wrapped_token_is_stored_whole(self):
        # as a long token often arrives after copying
        wrapped = TOKEN[:20] + "\n" + TOKEN[20:] + "\n"
        self.assertEqual(self.put({"token": wrapped}), (200, {"vm": "priv", "stored": True, "length": len(TOKEN)}))
        self.assertEqual(self.read(TOKEN_FILE), TOKEN + "\n")
        self.assertEqual(self.cli_stdins(), [wrapped])

    def test_refusal_is_shown_and_logged_without_the_token(self):
        self.store_token(OLD_TOKEN)
        self.anthropic(AUTH_ERROR)
        answer = self.put({"token": TOKEN})
        self.assertError(answer, 422, "claude_token_rejected")
        self.assertEqual(answer[1]["error"]["detail"], "Anthropic rejects the token: " + AUTH_ERROR)
        # the working token stays
        self.assertEqual(self.read(TOKEN_FILE), OLD_TOKEN + "\n")
        self.assertEqual(self.actions(), [("set-claude-token", "failed", ACTOR)])
        self.assertIn("priv v1 PUT put_claude_token -> FAILED claude_token_rejected", self.server_log())
        self.assert_nowhere(TOKEN, answer[1])

    def test_remove_runs_remove_claude_token(self):
        self.store_token(OLD_TOKEN)
        status, obj = self.request("DELETE", "/api/v1/vms/priv/claude-token")[:2]
        self.assertEqual((status, obj), (200, {"vm": "priv", "removed": True}))
        self.assertEqual((self.read(TOKEN_FILE), self.mode(TOKEN_FILE)), ("none\n", 0o400))
        # Anthropic is not asked
        self.assertEqual(self.calls("curl"), [])
        self.assertEqual(self.request("DELETE", "/api/v1/vms/priv/claude-token")[:2],
                         (200, {"vm": "priv", "removed": False}))
        self.assertEqual(self.actions(), [("remove-claude-token", "ok", ACTOR)] * 2)
        self.assertIn("priv v1 DELETE delete_claude_token -> ok", self.server_log())
        self.assert_nowhere(OLD_TOKEN, obj)

    def test_a_token_echoed_by_mistake_is_hidden(self):
        wrapped = TOKEN[:20] + "\n" + TOKEN[20:] + "\n"
        self.respond("", stderr=failure("action_failed", f"broken: {TOKEN}"), exitcode=1)
        answer = self.put({"token": wrapped})
        self.assertError(answer, 500, "action_failed")
        self.assertEqual(answer[1]["error"]["detail"], "broken: [hidden]")
        self.assertEqual(self.cli_stdins(), [wrapped])
        self.assert_nowhere(TOKEN, answer[1])

    def test_anything_but_text_is_refused(self):
        before = self.files()
        for body in ({}, {"token": ""}, {"token": "  "}, {"token": None}, {"token": [TOKEN]}, {"token": 42},
                     {"token": {"t": TOKEN}}):
            with self.subTest(body=body):
                answer = self.put(body)
                self.assertError(answer, 400, "invalid_field")
                self.assertEqual(answer[1]["error"]["field"], "token")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.files(), before)
        self.assert_nowhere(TOKEN)


class VmSecretTest(CredentialsTest):
    """Secrets per VM (#30): PUT sets or replaces one with its value on stdin, DELETE removes one;
    nothing ever reads a value back. priv runs."""
    VALUE = 'staging-secret "x" $(id) 0123456789'

    def put(self, body, name="API_KEY"):
        return self.request("PUT", f"/api/v1/vms/priv/secrets/{name}", body)[:2]

    def test_the_value_goes_on_stdin_only(self):
        status, obj = self.put({"value": self.VALUE})
        self.assertEqual(status, 200, obj)
        self.assert_nowhere(self.VALUE, obj)          # its message too
        self.assertTrue(obj.pop("message").startswith("priv: secret API_KEY set, applies from the next Restart"))
        self.assertEqual(obj, {"vm": "priv", "secrets": ["API_KEY"], "changed": True, "state": "running",
                               "applies": "next_restart"})
        # the value in the file the VM reads, the name in the record
        self.assertEqual(self.read(SECRETS_FILE), fw_cfg_line("API_KEY", self.VALUE) + "\n")
        self.assertEqual(self.record()["secrets"], ["API_KEY"])
        # argv is the contract here: the value only on stdin
        self.assertEqual(len(self.cli_calls()), 1)
        self.assert_on_stdin_only("set-secret", self.VALUE)
        self.assertEqual(self.actions(), [("set-secret", "ok", ACTOR)])
        self.assertIn("priv v1 PUT put_secret -> ok", self.server_log())
        self.assert_nowhere(self.VALUE, obj)

    def test_delete_removes_it_by_name(self):
        vm_records.write(self.root, vm_records.record("priv", 2, secrets=["API_KEY"]))
        os.makedirs(os.path.dirname(self.path(SECRETS_FILE)))
        self.write(SECRETS_FILE, fw_cfg_line("API_KEY", self.VALUE) + "\n", mode=0o640)
        status, obj = self.request("DELETE", "/api/v1/vms/priv/secrets/API_KEY")[:2]
        self.assertEqual((status, obj["secrets"], obj["changed"]), (200, [], True), obj)
        self.assertEqual(self.read(SECRETS_FILE), "none\n")
        self.assertNotIn("secrets", self.record())
        self.assertEqual(self.actions(), [("unset-secret", "ok", ACTOR)])
        self.assertIn("priv v1 DELETE delete_secret -> ok", self.server_log())
        self.assert_nowhere(self.VALUE, obj)

    def test_refusals_before_agentbox(self):
        before = self.files()
        for body, name, status, code, field in (
                ({}, "API_KEY", 400, "invalid_field", "value"), ({"value": 42}, "API_KEY", 400, "invalid_field", "value"),
                ({"value": None}, "API_KEY", 400, "invalid_field", "value"),
                ({"value": "a\nb"}, "API_KEY", 400, "invalid_secret_value", "value"),
                ({"value": "a\rb"}, "API_KEY", 400, "invalid_secret_value", "value"),
                ({"value": "a\0b"}, "API_KEY", 400, "invalid_secret_value", "value"),
                ({"value": "a\ud800b"}, "API_KEY", 400, "invalid_secret_value", "value"),
                ({"value": self.VALUE}, "1BAD", 400, "invalid_secret_name", "name"),
                ({"value": self.VALUE}, "A-B", 400, "invalid_secret_name", "name"),
                ({"value": self.VALUE}, "A" * 65, 400, "invalid_secret_name", "name")):
            with self.subTest(body=str(body)[:30], name=name):
                answer = self.put(body, name)
                self.assertError(answer, status, code)
                self.assertEqual(answer[1]["error"]["field"], field)
                self.assert_nowhere(self.VALUE, answer[1])
        self.assertError(self.request("DELETE", "/api/v1/vms/priv/secrets/A-B")[:2], 400, "invalid_secret_name")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.files(), before)

    def test_refusals_of_agentbox_name_the_secret_never_its_value(self):
        vm_records.write(self.root, vm_records.record("priv", 2, env={"DATABASE_URL": "postgres://db/x"}))
        before = self.files()
        for name, value, status, code, field in (
                ("NODE_OPTIONS", self.VALUE, 400, "secret_name_reserved", "name"),
                ("DATABASE_URL", self.VALUE, 409, "secret_name_is_env", "name"),
                # a control character agentbox refuses (line breaks and NUL the backend refuses first)
                ("API_KEY", self.VALUE + "\x1b", 400, "invalid_secret_value", "value"),
                ("API_KEY", self.VALUE + "x" * 4096, 400, "secret_too_large", "value")):
            with self.subTest(code=code):
                answer = self.put({"value": value}, name)
                self.assertError(answer, status, code)
                self.assertEqual((answer[1]["error"]["field"], answer[1]["error"]["params"]), (field, {"name": name}))
                self.assertIn(f"priv v1 PUT put_secret -> FAILED {code}", self.server_log())
        self.assertEqual(self.files(), before)
        # saved, but the VM could not be defined again
        self.scenario(virt_install_fails=["agentbox-priv"])
        answer = self.put({"value": self.VALUE})
        self.assertError(answer, 500, "secret_not_applied")
        self.assertEqual(self.record()["secrets"], ["API_KEY"])
        self.assertEqual(self.actions(), [("set-secret", "failed", ACTOR)] * 5)
        self.assert_nowhere(self.VALUE, answer[1])

    def test_a_value_echoed_by_mistake_is_hidden_also_a_short_one(self):
        for value in (self.VALUE, "pw42"):
            with self.subTest(value=value):
                self.respond("", stderr=failure("action_failed", f"broken: {value}"), exitcode=1)
                answer = self.put({"value": value})
                self.assertError(answer, 500, "action_failed")
                self.assertEqual(answer[1]["error"]["detail"], "broken: [hidden]")
                self.assert_nowhere(value, answer[1])
        self.assertEqual(self.cli_stdins(), [self.VALUE, "pw42"])


class SetOwnersTest(CredentialsTest):
    def put(self, body):
        return self.request("PUT", "/api/v1/vms/priv/github-owners", body)

    def test_owners_become_arguments(self):
        status, obj, _ = self.put({"owners": [" likt0r ", "acme-corp", ""]})
        self.assertEqual((status, obj), (200, {"vm": "priv", "owners": ["likt0r", "acme-corp"]}))
        self.assertEqual(self.record()["github_owners"], ["likt0r", "acme-corp"])
        self.assertEqual(self.actions(), [("set-owners", "ok", ACTOR)])

    def test_odd_owners_are_refused(self):
        before = self.files()
        for body, code in (({"owners": "likt0r"}, "invalid_field"), ({"owners": [1]}, "invalid_field"),
                           ({}, "github_owner_required"), ({"owners": ["--json"]}, "invalid_field"),
                           ({"owners": ["ok", "-x"]}, "invalid_field")):
            with self.subTest(body=body):
                answer = self.put(body)
                self.assertError(answer, 400, code)
                self.assertEqual(answer[1]["error"]["field"], "owners")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.files(), before)

    def test_agentbox_refusing_an_owner_is_passed_on(self):
        answer = self.put({"owners": ["likt0r", "bad_name"]})
        self.assertError(answer, 400, "invalid_github_owner")
        self.assertEqual(answer[1]["error"]["detail"], "invalid GitHub name: bad_name")
        self.assertEqual(self.record()["github_owners"], [])
        self.assertEqual(self.actions(), [("set-owners", "failed", ACTOR)])


class WorkflowGrantTest(CredentialsTest):
    """PUT and DELETE /vms/<vm>/workflow-grant (ADR 0027): allow-workflows and end-workflows."""
    GRANT = f"{GITHUB}/workflows-priv.conf"

    def setUp(self):
        super().setUp()
        vm_records.write(self.root, {**self.record(), "github_owners": ["likt0r"]})

    def put(self, body):
        return self.request("PUT", "/api/v1/vms/priv/workflow-grant", body)[:2]

    def last_call(self):
        return [a for a in self.cli_calls()[-1] if not a.startswith("--actor")]

    def test_five_minutes_by_default(self):
        status, obj = self.put({"repository": "likt0r/askos"})
        self.assertEqual(status, 200, obj)
        self.assertEqual((obj["vm"], obj["repository"], obj["minutes"]), ("priv", "likt0r/askos", 5))
        self.assertEqual(self.last_call(), ["allow-workflows", "priv", "likt0r/askos", "5", "--json"])
        self.assertEqual(self.read(self.GRANT).splitlines()[1], "REPO=likt0r/askos")
        self.assertEqual(self.actions(), [("allow-workflows", "ok", ACTOR)])

    def test_minutes_given_and_an_end(self):
        self.assertEqual(self.put({"repository": "likt0r/askos", "minutes": 60})[0], 200)
        self.assertEqual(self.last_call(), ["allow-workflows", "priv", "likt0r/askos", "60", "--json"])
        status, obj = self.request("DELETE", "/api/v1/vms/priv/workflow-grant")[:2]
        self.assertEqual((status, obj["vm"], obj["ended"]), (200, "priv", True))
        self.assertFalse(os.path.exists(self.path(self.GRANT)))
        self.assertEqual(self.actions(), [("allow-workflows", "ok", ACTOR), ("end-workflows", "ok", ACTOR)])

    def test_odd_bodies_run_nothing(self):
        for body, code, field in (({}, "invalid_repository", "repository"),
                                  ({"repository": "likt0r"}, "invalid_repository", "repository"),
                                  ({"repository": "--force/x"}, "invalid_repository", "repository"),
                                  ({"repository": ["likt0r/askos"]}, "invalid_repository", "repository"),
                                  ({"repository": "likt0r/askos", "minutes": True}, "invalid_field", "minutes"),
                                  ({"repository": "likt0r/askos", "minutes": 5.5}, "invalid_field", "minutes"),
                                  ({"repository": "likt0r/askos", "minutes": "5"}, "invalid_field", "minutes")):
            with self.subTest(body=body):
                answer = self.put(body)
                self.assertError(answer, 400, code)
                self.assertEqual(answer[1]["error"]["field"], field)
        self.assertEqual(self.cli_calls(), [])
        self.assertFalse(os.path.exists(self.path(self.GRANT)))

    def test_agentbox_refusing_is_passed_on(self):
        for body, code in (({"repository": "someone/repo"}, "owner_not_allowed"),
                           ({"repository": "likt0r/askos", "minutes": 61}, "invalid_workflow_minutes"),
                           ({"repository": "likt0r/askos", "minutes": 0}, "invalid_workflow_minutes")):
            with self.subTest(body=body):
                self.assertError(self.put(body), 400, code)
        self.assertFalse(os.path.exists(self.path(self.GRANT)))
        self.assertEqual(self.actions(), [("allow-workflows", "failed", ACTOR)] * 3)


class GitHubAppTest(CredentialsTest):
    """The App 12345 with its key KEY; GitHub knows it by the new key OTHER, which replaces it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        keys = tempfile.TemporaryDirectory()
        cls.addClassCleanup(keys.cleanup)
        cls.keys = keys.name
        cls.KEY, cls.OTHER = app_key(), app_key()
        for name, key in (("key", cls.KEY), ("other", cls.OTHER)):
            with open(os.path.join(cls.keys, f"{name}.pub"), "wb") as f:
                f.write(public(key))

    def lay_out(self):
        super().lay_out()
        store_github_apps(self.path(GITHUB), (APP_ID, self.KEY))
        self.knows("other")

    def knows(self, key, **scenario):
        """GitHub knows the App 12345 by this key ("key" or "other")."""
        self.github(12345, os.path.join(self.keys, f"{key}.pub"), **scenario)

    def put(self, body, header=True):
        return self.request("PUT", "/api/v1/github-app", body, header=header)

    def test_replacing_app_id_and_key(self):
        other = self.OTHER.decode()
        # the last as a browser may send it
        for app_id, key in (("12345", other), (12345, other), (" 12345 ", other.replace("\n", "\r\n"))):
            with self.subTest(app_id=app_id):
                status, obj, _ = self.put({"app_id": app_id, "private_key": key})
                self.assertEqual((status, obj), (200, {**APP, "stored": True, "added": False}))
                self.assertEqual(public(self.read(KEY_FILE).encode()), public(self.OTHER))
                self.assertEqual(self.read(f"{GITHUB}/app.conf"), "APP_ID=12345\n")
                # argv is the contract here: the key only on stdin
                self.assert_on_stdin_only("set-github-app", key)
                self.assert_nowhere(other, obj, kept_in=(KEY_FILE,))
        self.assertEqual(self.actions(), [("set-github-app", "ok", ACTOR)] * 3)
        self.assertIn("- v1 PUT put_github_app -> ok", self.server_log())

    def test_refusal_from_agentbox(self):
        before = self.files()
        answer = self.put({"app_id": "54321", "private_key": self.OTHER.decode()})
        self.assertError(answer, 422, "github_app_rejected")
        self.assertEqual(answer[1]["error"]["detail"],
                         "GitHub rejects the App ID or key (HTTP 401: Integration not found); nothing changed")
        self.assertEqual(self.files(), before)
        self.assertEqual(self.actions(), [("set-github-app", "failed", ACTOR)])
        self.assertIn("- v1 PUT put_github_app -> FAILED github_app_rejected", self.server_log())
        self.assert_nowhere(self.OTHER.decode(), answer[1])

    def test_key_echoed_by_mistake_is_hidden(self):
        key = self.OTHER.decode()
        self.respond("", stderr=failure("invalid_private_key", "broken:\n" + key), exitcode=1)
        answer = self.put({"app_id": "1", "private_key": key.replace("\n", "\r\n")})
        self.assertError(answer, 400, "invalid_private_key")
        self.assertEqual(self.cli_stdins(), [key.replace("\n", "\r\n")])
        self.assert_nowhere(key, answer[1])

    def test_odd_input_is_refused_before_agentbox(self):
        key = self.OTHER.decode()
        before = self.files()
        cases = [({"private_key": key}, "invalid_app_id"),
                 ({"app_id": True, "private_key": key}, "invalid_app_id"),
                 ({"app_id": "abc", "private_key": key}, "invalid_app_id"),
                 ({"app_id": "-1", "private_key": key}, "invalid_app_id"),
                 ({"app_id": "--json", "private_key": key}, "invalid_app_id"),
                 ({"app_id": 12.5, "private_key": key}, "invalid_app_id"),
                 ({"app_id": ["1"], "private_key": key}, "invalid_app_id"),
                 # the key in the wrong field is not echoed either
                 ({"app_id": key, "private_key": key}, "invalid_app_id"),
                 ({"app_id": "1"}, "invalid_field"),
                 ({"app_id": "1", "private_key": " "}, "invalid_field"),
                 ({"app_id": "1", "private_key": [key]}, "invalid_field")]
        for body, code in cases:
            with self.subTest(body=str(body)[:40]):
                answer = self.put(body)
                self.assertError(answer, 400, code)
                self.assert_nowhere(key, answer[1])
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.files(), before)

    def test_needs_session_and_header(self):
        before = self.files()
        self.assertError(self.put(None, header=False), 403, "csrf_header_missing")
        self.cookie = None
        self.assertError(self.put({"app_id": "1", "private_key": self.OTHER.decode()}), 401, "unauthenticated")
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.files(), before)
        self.assertEqual(self.actions(), [])

    def test_installations(self):
        vm_records.write(self.root, vm_records.record("work", 1, github_owners=["acme-corp"]),
                         vm_records.record("priv", 2, github_owners=["likt0r"]))
        self.knows("key", installations=[installation(11, "likt0r", "User")])
        status, obj = self.get("/api/v1/github-app")
        self.assertEqual(status, 200, obj)
        # agentbox's own answer, unchanged
        code, out, err = self.run_agentbox("github-app", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(obj, json.loads(out))
        self.assertEqual(obj, {"apps": [{**APP, "error": None, "installations": [
            {"id": 11, "account": "likt0r", "type": "User", "repository_selection": "all", "suspended": False,
             "html_url": "https://github.com/organizations/likt0r/settings/installations/11", "vms": ["priv"]}]}],
            "missing": [{"owner": "acme-corp", "vms": ["work"]}]})
        # reading records nothing
        self.assertEqual(self.actions(), [])
        self.assert_nowhere(self.KEY.decode(), obj, kept_in=(KEY_FILE,))

    def test_no_app_set_up(self):
        store_github_apps(self.path(GITHUB), conf=b"# none\n")
        self.assertError(self.request("GET", "/api/v1/github-app"), 409, "github_app_missing")

    def test_github_failing_is_a_bad_gateway(self):
        self.knows("key", exit=6)
        answer = self.request("GET", "/api/v1/github-app")
        self.assertError(answer, 502, "github_unavailable")
        self.assertEqual(answer[1]["error"]["detail"], "GitHub is not reachable")

    def test_installations_need_a_session(self):
        self.cookie = None
        self.assertError(self.request("GET", "/api/v1/github-app"), 401, "unauthenticated")
        self.assertEqual(self.cli_calls(), [])


class GitHubTokensTest(CredentialsTest):
    """What the token service logged for priv (two tokens for likt0r/askos, one refusal) and work."""

    def lay_out(self):
        super().lay_out()
        write_passwd(self.root)
        self.journal([
            journal_entry("agentbox-gh-priv", "[priv] token for likt0r/askos until 2026-11-03T08:00:00Z", 3 * HOUR),
            journal_entry("agentbox-gh-priv", "[priv] refused: 'evil/repo': owner-not-allowed: evil is not a GitHub "
                                              "owner of the VM priv", 2 * HOUR),
            journal_entry("agentbox-gh-priv", "[priv] token for likt0r/askos until 2026-11-03T10:00:00Z", HOUR),
            journal_entry("agentbox-gh-work", "[work] token for acme-corp/site until 2026-11-03T12:00:00Z", HOUR)])

    def tokens(self, query=""):
        status, obj = self.get("/api/v1/vms/priv/github-tokens" + query)
        self.assertEqual(status, 200, obj)
        return obj

    def test_tokens_of_a_vm(self):
        obj = self.tokens()
        # agentbox's own answer, unchanged
        code, out, err = self.run_agentbox("github-tokens", "priv", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(obj, json.loads(out))
        self.assertEqual([(r["repository"], r["tokens"], r["refused"]) for r in obj["repositories"]],
                         [("likt0r/askos", 2, 0), ("evil/repo", 0, 1)])
        self.assertEqual([(r["outcome"], r["request"]) for r in obj["requests"]],
                         [("issued", "likt0r/askos"), ("refused", "evil/repo"), ("issued", "likt0r/askos")])
        self.assertEqual((obj["vm"], obj["truncated"]), ("priv", False))
        # reading records nothing
        self.assertEqual(self.actions(), [])

    def test_filters_map_to_options(self):
        # agentbox refuses an option it does not know: kind and json are not passed on
        obj = self.tokens(f"?since=-{int(2.5 * 60)}min&until=-90min&lines=50&kind=alert&json=0")
        self.assertEqual([(r["outcome"], r["request"]) for r in obj["requests"]], [("refused", "evil/repo")])
        # the newest
        obj = self.tokens("?lines=1")
        self.assertEqual(([r["expires_at"] for r in obj["requests"]], obj["truncated"]), (["2026-11-03T10:00:00Z"], True))

    def test_values_stay_values(self):
        # --since=--json, which agentbox refuses as a time; a bare --json would have answered
        answer = self.request("GET", "/api/v1/vms/priv/github-tokens?since=--json")
        self.assertError(answer, 400, "invalid_argument")
        self.assertEqual(answer[1]["error"]["detail"], "priv: invalid value for --since: --json")
        # an empty or blank filter is none
        self.assertEqual(len(self.tokens("?lines=%20&since=")["requests"]), 3)

    def test_refusals(self):
        self.assertError(self.request("GET", "/api/v1/vms/priv/github-tokens?since=-1d&since=-2d"), 400,
                         "invalid_query")
        self.assertError(self.request("GET", "/api/v1/vms/WORK/github-tokens"), 404, "not_found")
        self.assertEqual(self.cli_calls(), [])
        answer = self.request("GET", "/api/v1/vms/nope/github-tokens")
        self.assertError(answer, 404, "vm_not_found")
        self.assertEqual(answer[1]["error"]["detail"], "No such VM: nope")


if __name__ == "__main__":
    unittest.main()
