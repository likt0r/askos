"""What the Control Room may run through the command helper (#50, #307, ADR 0029). The helper runs
agentbox for agentbox-web only with one of the declared Control Room commands as the first
argument and never with --force, and agentbox itself, run by the helper for agentbox-web, runs
only these commands and never --force, before anything runs: two fences.

BackendTest reads web/agentbox-web and finds every agentbox command it runs, which must be
exactly that set and always the first argument. ListTest reads the helper's own list
(command_helper.COMMANDS): the same set, each with the kind its declaration gives it (the stream,
read-only or changing the Host), and a module that imports no part of the CLI; the backend's
tests check every call the backend makes against it
(test_control_room.RealCliTest.assertCallsKeptTheContract). CallerTest runs the real CLI behind
the real command helper (command_helper_run.Helper, without root), and under the environment the
helper gives it, as test_activity.py runs it.

Run from the repo root: python3 -m unittest discover -s tests
"""
import ast
import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from command_helper_run import CALLER, Helper, text  # noqa: E402
from real_cli import AGENTBOX, script  # noqa: E402
from test_activity import FIREFOX, REPO, ActivityTest  # noqa: E402

sys.path.insert(0, REPO)
from agentbox import activity, cli, command_helper  # noqa: E402

SERVER = os.path.join(REPO, "web", "agentbox-web")
HELPER = os.path.join(REPO, "agentbox", "command_helper.py")
# the backend's functions that run agentbox with the command as their first argument
RUNNERS = ("run", "run_json", "stream")
# what only they may use to reach the helper
REQUESTS = ("call", "helper_request", "connect")


def backend_commands():
    """{command: [line, ...]} of every agentbox command web/agentbox-web runs. A call whose
    command cannot be told from the source, or a request to the helper made outside the runners,
    fails the test instead of being left out."""
    with open(SERVER, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def function(node):
        while node in parent:
            node = parent[node]
            if isinstance(node, ast.FunctionDef):
                return node
        return None

    def passed_on(arg, node):
        """What a runner got, handed on unchanged: its *args (run_json -> run), or its own first
        parameter, the command."""
        f = function(node)
        if f is None or f.name not in RUNNERS:
            return False
        if isinstance(arg, ast.Starred):
            return isinstance(arg.value, ast.Name) and f.args.vararg is not None and arg.value.id == f.args.vararg.arg
        return isinstance(arg, ast.Name) and bool(f.args.args) and arg.id == f.args.args[0].arg

    def loop_values(name, node):
        """The texts a loop variable takes: `for name in ("a", "b"):` around node."""
        while node in parent:
            node = parent[node]
            if isinstance(node, ast.For) and isinstance(node.target, ast.Name) and node.target.id == name:
                if isinstance(node.iter, (ast.Tuple, ast.List)) and all(
                        isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.iter.elts):
                    return [e.value for e in node.iter.elts]
        return None

    def values(arg, node):
        """The commands an argument can be: a text, a loop variable over texts, or a parameter
        of an enclosing function that every caller passes as one of these."""
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return [arg.value]
        if not isinstance(arg, ast.Name):
            return None
        found = loop_values(arg.id, node)
        if found is not None:
            return found
        f = function(node)              # the innermost function with that parameter (closures)
        while f is not None and arg.id not in [a.arg for a in f.args.args]:
            f = function(f)
        if f is None:
            return None
        params = [a.arg for a in f.args.args]
        index, out, callers = params.index(arg.id), [], 0
        for call in ast.walk(tree):
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == f.name:
                callers += 1
                given = values(call.args[index], call) if len(call.args) > index else None
                if given is None:
                    return None
                out += given
        return out if callers else None

    commands, unknown = {}, []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id in REQUESTS:
            # only the runners (and connect, through stream and call) reach the helper
            f = function(node)
            if f is None or f.name not in (*RUNNERS, *REQUESTS):
                unknown.append(node.lineno)
            continue
        if node.func.id not in RUNNERS:
            continue
        first = node.args[0] if node.args else None
        if first is not None and passed_on(first, node):
            continue
        found = values(first, node) if first is not None else None
        if found is None:
            unknown.append(node.lineno)
        for command in found or ():
            commands.setdefault(command, []).append(node.lineno)
    if unknown:
        raise AssertionError(f"web/agentbox-web runs agentbox with a command the test cannot tell, lines {unknown}")
    return commands


def kind(declaration):
    return command_helper.STREAM if declaration.stream else \
        command_helper.READ if declaration.read_only else command_helper.CHANGE


class BackendTest(unittest.TestCase):
    def test_the_backend_runs_exactly_the_control_rooms_commands(self):
        """A command the backend runs but the set lacks would be refused by the command helper; one
        the set has but the backend no longer runs would be allowed for nothing. Each is the first
        argument, as the helper's list wants it."""
        commands = backend_commands()
        self.assertGreater(len(commands), 50)
        self.assertEqual(sorted(set(commands) - cli.control_room_commands()), [], "run by the backend, not declared")
        self.assertEqual(sorted(cli.control_room_commands() - set(commands)), [], "declared, not run by the backend")
        # the event helper, and the loop of POST /vms/<vm>/start etc.
        self.assertIn("watch", commands)
        self.assertIn("restart", commands)

    def test_the_set_names_commands_of_the_cli(self):
        self.assertLessEqual(cli.control_room_commands(), set(cli.DECLARATIONS))
        # what only the owner at the Host runs
        for command in ("setup", "import", "regenerate", "reset-check", "unset-env", "build-run"):
            self.assertNotIn(command, cli.control_room_commands())

    def test_every_declared_option_is_documented_in_the_command_usage(self):
        for name, declaration in cli.DECLARATIONS.items():
            with self.subTest(command=name):
                self.assertTrue(declaration.usage, "missing usage")
                for option in declaration.options:
                    self.assertIn(f"--{option}", declaration.usage, f"--{option} is not documented")

    def test_the_backend_never_passes_force(self):
        with open(SERVER, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        self.assertEqual([node.lineno for node in ast.walk(tree) if isinstance(node, ast.Constant)
                          and isinstance(node.value, str) and node.value.startswith("--force")], [])

    def test_the_backend_runs_no_program(self):
        """No sudo, no subprocess: its one way to root is the command helper's socket."""
        with open(SERVER, encoding="utf-8") as f:
            source = f.read()
        imported = {alias.name for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Import)
                    for alias in node.names}
        self.assertNotIn("subprocess", imported)
        self.assertNotIn("sudo", source.replace("sudo_failed", ""))


class ListTest(unittest.TestCase):
    def test_the_helpers_list_is_the_control_rooms_commands_with_their_kind(self):
        self.assertEqual(set(command_helper.COMMANDS), cli.control_room_commands())
        self.assertEqual(command_helper.COMMANDS,
                         {name: kind(cli.DECLARATIONS[name]) for name in cli.control_room_commands()})
        self.assertEqual(list(command_helper.COMMANDS), sorted(command_helper.COMMANDS),
                         "sorted, so that a change shows as one line")
        # watch is the only stream, and most commands change the Host
        self.assertEqual([n for n, k in command_helper.COMMANDS.items() if k == command_helper.STREAM], ["watch"])
        self.assertEqual(sum(k == command_helper.CHANGE for k in command_helper.COMMANDS.values()), 52)

    def test_the_ceiling_applies_to_exactly_the_read_only_commands_but_watch(self):
        under = {n for n, k in command_helper.COMMANDS.items() if k == command_helper.READ}
        self.assertEqual(under, {n for n in cli.control_room_commands()
                                 if cli.DECLARATIONS[n].read_only and not cli.DECLARATIONS[n].stream})
        self.assertNotIn("watch", under)

    def test_the_limits_are_those_architecture_md_names(self):
        """Without AGENTBOX_ROOT, as on a Host: the seams are off, the limits the documented ones."""
        names = ("REQUEST_BYTES", "REQUEST_SECONDS", "CEILING_SECONDS", "STDOUT_BYTES", "STDERR_HEAD_BYTES",
                 "STDERR_TAIL_BYTES", "CHILDREN", "CHANGES", "STREAMS", "WAITING")
        out = subprocess.run([sys.executable, "-I", "-c", """if True:
            import json, sys
            sys.path.insert(0, sys.argv[1])
            from agentbox import command_helper
            print(json.dumps({name: getattr(command_helper, name) for name in sys.argv[2:]}))
            """, REPO, *names], capture_output=True, text=True, env={"PATH": os.environ["PATH"]},
                             timeout=60, check=True).stdout
        self.assertEqual(json.loads(out), {
            "REQUEST_BYTES": 64 * 1024, "REQUEST_SECONDS": 5, "CEILING_SECONDS": 130,
            "STDOUT_BYTES": 16 * 1024 * 1024, "STDERR_HEAD_BYTES": 16 * 1024, "STDERR_TAIL_BYTES": 48 * 1024,
            "CHILDREN": 16, "CHANGES": 4, "STREAMS": 2, "WAITING": 16})

    def test_every_code_of_the_helper_and_its_client_is_in_the_table_the_docs_and_both_locales(self):
        """ADR 0012: a code the backend's table does not know would turn into action_failed."""
        import re

        def source(*parts):
            with open(os.path.join(REPO, *parts), encoding="utf-8") as f:
                return f.read()
        codes = set(re.findall(r'Refusal\("(\w+)"|"error": "(\w+)"|turn_away\(conn, who, "(\w+)"',
                               source("agentbox", "command_helper.py")))
        codes = {c for found in codes for c in found if c}
        codes |= set(re.findall(r'refused\("(helper_\w+)"', source("web", "agentbox-web")))
        self.assertEqual(codes, {"request_too_large", "request_timeout", "bad_request", "control_room_refused",
                                 "helper_busy", "peer_refused", "command_timeout", "output_too_large",
                                 "action_failed", "helper_unavailable", "helper_no_answer"})
        backend, docs = source("web", "agentbox-web"), source("docs", "control-room-api.md")
        locales = [source("web", "ui", "i18n", "locales", f"{lang}.ts") for lang in ("en", "de")]
        for code in sorted(codes):
            with self.subTest(code=code):
                self.assertIn(f'"{code}": (', backend)
                self.assertIn(f"`{code}`", docs)
                for locale in locales:
                    self.assertRegex(locale, rf"\n\s*{code}: ")

    def test_the_helper_imports_no_part_of_the_cli(self):
        """Its list is its own fence: neither agentbox.cli nor a command module, only the standard
        library and agentbox.paths (ADR 0006)."""
        with open(HELPER, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        own = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level or (node.module or "").startswith("agentbox"):
                    own |= {f"{node.module or ''}.{a.name}".strip(".") for a in node.names}
                else:
                    self.assertIn(node.module.split(".")[0], sys.stdlib_module_names)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name.split(".")[0], sys.stdlib_module_names, alias.name)
        self.assertEqual(own, {"paths"})


class CallerTest(ActivityTest):
    """The real CLI behind the real command helper, and under the environment the helper gives
    it (SUDO_USER agentbox-web, its uid and gid 990), as the Control Room runs it."""

    def setUp(self):
        super().setUp()
        self.bin = os.path.join(self.dir, "bin") + ":" + os.environ["PATH"]
        wrapper = os.path.join(self.dir, "helper-agentbox")
        script(wrapper, f"#!/bin/sh\nexport FAKE_VIRSH_DIR={self.dir} FAKE_DIR={self.dir} TZ=UTC\n"
                        f'exec {AGENTBOX} "$@"\n')
        self.helper = Helper(self.dir, self.root, wrapper, path=self.bin)
        self.addCleanup(self.helper.stop)

    def through_helper(self, *argv, stdin=None):
        """(exit or the helper's code, stdout, stderr) of argv sent to the helper as the backend sends it."""
        lines = self.helper.request(list(argv), stdin)
        last = lines[-1]
        return last.get("error", last.get("exit")), text(lines, "out"), text(lines, "err")

    def under_helpers_environment(self, *args):
        """(exit, stdout, stderr) of agentbox <args> with the environment the helper builds
        (command_helper.child_environment), as its test seams give it (AGENTBOX_ROOT, the PATH
        with the fakes), and where the fakes find their files."""
        env = {**command_helper.child_environment(CALLER), "AGENTBOX_ROOT": self.root, "PATH": self.bin,
               "TMPDIR": self.dir, "FAKE_VIRSH_DIR": self.dir, "FAKE_DIR": self.dir, "TZ": "UTC"}
        self.assertEqual((env["SUDO_USER"], env["SUDO_UID"], env["SUDO_GID"]), ("agentbox-web", "990", "990"))
        return self.run_agentbox(*args, **env)

    def refused(self, command, *args):
        """The --json failure of agentbox <command> --actor=… <args> run for the Control Room;
        nothing ran."""
        code, out, err = self.under_helpers_environment(command, f"--actor={FIREFOX}", *args, "--json")
        self.assertEqual((code, out), (1, ""), err)
        said = json.loads(err.strip().splitlines()[-1])
        self.assertEqual(said["error"], "control_room_refused")
        self.assertNothingRan()
        return said

    def assertNothingRan(self):
        self.assertEqual(self.calls(), [], "a program ran")
        self.assertEqual(self.entries(), [], "recorded in Activity")
        self.assertEqual(self.helper.running(), {})

    def test_commands_outside_the_control_rooms_set_are_refused(self):
        for command in sorted(set(cli.DECLARATIONS) - cli.control_room_commands()):
            with self.subTest(command=command):
                # the helper refuses it, and agentbox would too
                self.assertEqual(self.through_helper(command, f"--actor={FIREFOX}", "--json"),
                                 ("control_room_refused", "", ""))
                said = self.refused(command)
                self.assertEqual(said["params"], {"command": command})
                self.assertEqual(said["message"], f"{command} is not for the Control Room: only the CLI at the "
                                                  "Host runs it")
        # with arguments that would do something, and with --actor before the command in both forms
        for args in (["import", "work", REPO], ["unset-env", "work", "A"], ["regenerate"], ["setup", "--force"],
                     ["version"], ["--version"]):
            for actor in ([f"--actor={FIREFOX}"], ["--actor", FIREFOX]):
                with self.subTest(args=args, actor=actor):
                    self.assertEqual(self.through_helper(*actor, *args, "--json")[0], "control_room_refused")
                    code, _, err = self.under_helpers_environment(*actor, *args, "--json")
                    self.assertEqual(code, 1, err)
                    self.assertEqual(json.loads(err.strip().splitlines()[-1])["error"], "control_room_refused")
        self.assertNothingRan()

    def test_an_argument_with_a_command_and_more_is_no_command(self):
        """argv is matched element by element: "start setup" as one argument is no command of the
        helper's list, and agentbox, should it get it, only shows its usage."""
        for first in ("start setup", "start --force", "allow work evil.example --force", "start\nsetup", " start"):
            with self.subTest(first=first):
                self.assertEqual(self.through_helper(first, f"--actor={FIREFOX}", "--json"),
                                 ("control_room_refused", "", ""))
                code, out, err = self.under_helpers_environment(first, f"--actor={FIREFOX}", "--json")
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(err, cli.USAGE + "\n")
        self.assertNothingRan()
        self.assertFalse(self.allowlist_exists())
        self.assertIn("'start setup' refused, control_room_refused", self.helper.log())

    def test_force_is_refused(self):
        """ADR 0009: the Control Room never lifts strong Signals, here not even if its backend
        were taken over: neither the helper nor agentbox takes --force from it."""
        for args in (["allow", "work", "evil.example", "--force"], ["allow", "work", "evil.example", "--force=1"],
                     ["extend", "all", "evil.example", "--for=8h", "--force"],
                     ["make-permanent", "work", "evil.example", "--force"],
                     ["watch-remove", "webhook.site", "--force"],
                     ["watch-add", "webhook.site", "--category=paste", "--force"],
                     ["legitimate-add", "evil.example", "--force"],
                     # also where the command would read it as the value of an option
                     ["allow", "work", "a.example", "--note", "--force"]):
            with self.subTest(args=args):
                self.assertEqual(self.through_helper(args[0], f"--actor={FIREFOX}", *args[1:], "--json"),
                                 ("control_room_refused", "", ""))
                said = self.refused(*args)
                self.assertEqual(said["params"], {"command": args[0], "option": "--force"})
        self.assertFalse(self.allowlist_exists())
        self.assertIn("allow refused, control_room_refused", self.helper.log())

    def test_agentbox_refuses_what_passes_the_helper_but_is_the_clis(self):
        """The second fence behind the helper: an option a command keeps for the CLI at the Host
        passes the helper's list, and agentbox refuses it before anything runs."""
        code, out, err = self.through_helper("add-ssh-key", f"--actor={FIREFOX}", "work", "--mine", "--json")
        self.assertEqual((code, out), (1, ""), err)
        said = json.loads(err.strip().splitlines()[-1])
        self.assertEqual((said["error"], said["params"]), ("control_room_refused",
                                                           {"command": "add-ssh-key", "option": "--mine"}))
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.entries(), [])

    def test_setup_is_refused(self):
        self.assertEqual(self.through_helper("setup", f"--actor={FIREFOX}", "--json"), ("control_room_refused", "", ""))
        code, _, err = self.under_helpers_environment("setup", "--json")
        self.assertEqual(code, 1, err)
        self.assertIn("setup is not for the Control Room", err)
        self.assertFalse(os.path.exists(self.path("etc/agentbox/host.json")))
        self.assertNothingRan()

    def test_build_vm_is_turned_off_only_on_the_cli(self):
        """ADR 0025: a stolen Control Room session that turned the build VMs off could build a
        Recipe as root on the Host; turning them on is the Control Room's too."""
        settings_file = self.path("etc/agentbox/settings.json")
        for value in ("false", "False"):
            with self.subTest(value=value):
                code, out, err = self.through_helper("set-settings", f"--actor={FIREFOX}", f"build_vm={value}",
                                                     "--json")
                self.assertEqual((code, out), (1, ""), err)
                said = json.loads(err.strip().splitlines()[-1])
                if value == "false":
                    self.assertEqual((said["error"], said["params"]), ("setting_cli_only", {"setting": "build_vm"}))
                    self.assertIn("only root on the CLI at the Host turns it off", said["message"])
                else:
                    self.assertEqual(said["error"], "invalid_setting")
                self.assertFalse(os.path.exists(settings_file))
        # with other Settings in the same call nothing is saved
        code, _, err = self.through_helper("set-settings", f"--actor={FIREFOX}", "builds_kept=4", "build_vm=false",
                                           "--json")
        self.assertEqual(code, 1, err)
        self.assertFalse(os.path.exists(settings_file))
        # root on the CLI turns it off; the Control Room turns it on again, also as its default
        code, _, err = self.run_agentbox("set-settings", "build_vm=false")
        self.assertEqual(code, 0, err)
        for value in ("true", "default"):
            with self.subTest(on=value):
                code, out, err = self.through_helper("set-settings", f"--actor={FIREFOX}", f"build_vm={value}",
                                                     "--json")
                self.assertEqual(code, 0, err)
                with open(settings_file) as f:
                    self.assertNotIn("build_vm", {k for k, v in json.load(f).items() if v is False})
                self.run_agentbox("set-settings", "build_vm=false")

    def test_on_ubuntu_the_control_rooms_refusal_stays_and_root_cannot_turn_them_off(self):
        """ADR 0031: setting_cli_only comes first for the Control Room's calls, as before; on
        the CLI the Ubuntu refusal takes over, also for root."""
        with open(self.path("etc/os-release"), "w") as f:
            f.write('ID=ubuntu\nVERSION_ID="26.04"\n')
        settings_file = self.path("etc/agentbox/settings.json")
        code, out, err = self.through_helper("set-settings", f"--actor={FIREFOX}", "build_vm=false", "--json")
        self.assertEqual((code, out), (1, ""), err)
        self.assertEqual(json.loads(err.strip().splitlines()[-1])["error"], "setting_cli_only")
        code, out, err = self.run_agentbox("set-settings", "build_vm=false", "--json")
        self.assertEqual((code, out), (1, ""), err)
        said = json.loads(err.strip().splitlines()[-1])
        self.assertEqual((said["error"], said["params"]), ("build_vm_required", {"setting": "build_vm"}))
        self.assertFalse(os.path.exists(settings_file))

    def test_the_control_rooms_commands_run_and_their_activity_is_trusted(self):
        code, out, err = self.through_helper("allow", f"--actor={FIREFOX}", "work", "a.example", "--note=--force",
                                             "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["note"], "--force")
        self.assertEqual(self.through_helper("close-web", f"--actor={FIREFOX}", "work")[0], 0)
        entries = self.entries()
        self.assertEqual([(e["AGENTBOX_ACTION"], e["AGENTBOX_ACTOR"]) for e in entries],
                         [("allow", FIREFOX), ("close-web", FIREFOX)])
        # as journald records them: root, in the helper's unit, which no service of a VM shares
        for e in entries:
            self.assertTrue(activity.trusted({**e, "_UID": "0", "_SYSTEMD_UNIT": "agentbox-command.service"}), e)
        self.assertEqual(self.helper.running(), {})
        log = self.helper.log()
        self.assertRegex(log, r"uid \d+ pid \d+: allow started, pid \d+\n")
        self.assertRegex(log, r"uid \d+ pid \d+: close-web ended, pid \d+, exit 0\n")
        # never an argument after the command
        self.assertNotIn("a.example", log)
        self.assertNotIn(FIREFOX, log)

    def test_anyone_else_through_sudo_is_not_limited(self):
        code, _, err = self.run_agentbox("allow", "work", "plain.example", "--force", SUDO_USER="alice",
                                         SUDO_UID="1000")
        self.assertEqual(code, 0, err)
        code, _, err = self.run_agentbox("version", SUDO_USER="alice", SUDO_UID="1000")
        self.assertEqual(code, 0, err)


if __name__ == "__main__":
    unittest.main()
