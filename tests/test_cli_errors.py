"""How the CLI reports a failure (agentbox/errors.py, cli.py): "agentbox: <message>" on
stderr, or with --json one JSON object {"error", "message", "params"} instead, which the
Control Room reads (docs/control-room-api.md); the exit code is the same either way.

The real CLI runs with AGENTBOX_ROOT and fake virsh, as in test_lifecycle.py.

Run from the repo root: python3 -m unittest discover -s tests
"""
import json
import os
import re
import sys
import unittest
from dataclasses import replace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_lifecycle import REPO, START_ERROR, LifecycleTest  # noqa: E402

sys.path.insert(0, REPO)
from agentbox import cli, commands  # noqa: E402


class JsonFailureTest(LifecycleTest):
    def failure(self, *args, exit_code=1):
        """The --json failure of agentbox <args>, checked against the same call in text mode."""
        code, out, err = self.run_agentbox(*args, "--json")
        self.assertEqual((code, out), (exit_code, ""), err)
        self.assertEqual(err.count("\n"), 1, err)
        said = json.loads(err)
        self.assertEqual(set(said), {"error", "message", "params"})
        self.assertIsInstance(said["params"], dict)
        text = self.run_agentbox(*args)
        self.assertEqual(text, (exit_code, "", f"agentbox: {said['message']}\n"))
        return said

    def test_a_failure_names_its_code_message_and_parameters(self):
        said = self.failure("start", "nope")
        self.assertEqual(said["error"], "vm_not_found")
        self.assertEqual(said["params"], {"vm": "nope"})
        self.assertIn("nope", said["message"])
        self.assertEqual(self.calls(), [])

    def test_exit_codes_stay(self):
        # those of `agentbox logs`, which the Control Room falls back on without a code
        said = self.failure("logs", "priv", "--lines=many", exit_code=2)
        self.assertEqual(said["error"], "invalid_argument")
        self.assertEqual(said["params"].get("option"), "--lines")
        self.scenario(state="shut off")
        self.assertEqual(self.failure("logs", "work", exit_code=3)["error"], "vm_not_running")

    def test_every_command_refuses_an_unknown_option(self):
        # also those that once took any argument (allow_unknown) and checked it themselves, or not
        for command in ("status", "describe", "images", "set-settings", "maintenance", "github-app"):
            with self.subTest(command=command):
                said = self.failure(command, "--x", exit_code=2)
                # set-settings never repeats an argument (hide_arguments, as set-github-app): it could be
                # a pasted token
                shown, option = ("?", "--?") if command == "set-settings" else ("--x", "--x")
                self.assertEqual(said, {"error": "invalid_argument", "message": f"unknown option: {shown}",
                                        "params": {"option": option}})
        for args in (["start", "nope", "--x"], ["focus", "off", "--x"]):
            with self.subTest(args=args):
                self.assertEqual(self.failure(*args, exit_code=2)["message"], "unknown option: --x")
        self.assertEqual(self.calls(), [])

    def test_logs_checks_and_cleans_the_vm_before_prefixing_option_errors(self):
        code, out, err = self.run_agentbox("logs", "\x1b[31mnope", "--lines=many")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, "agentbox: No such VM: [31mnope\n")

    def test_github_tokens_checks_the_vm_before_its_options(self):
        code, out, err = self.run_agentbox("github-tokens", "nope", "--bogus")
        self.assertEqual((code, out, err), (1, "", "agentbox: No such VM: nope\n"))

    def test_help_shows_every_command_once_from_its_declaration(self):
        # cli.USAGE is generated (Declaration.help_lines): what is checked here is that each part
        # is consistent with the rest of its declaration, not that two texts are equal
        self.assertEqual(sorted(cli.ORDER), sorted(cli.DECLARATIONS))
        lines = cli.USAGE.splitlines()
        self.assertEqual(lines[:3], cli.HEADER.splitlines())
        self.assertEqual(lines[-3:], ["", *cli.FOOTER.splitlines()])
        commands = [line.split()[1] for line in lines[3:-3] if line.startswith("  agentbox ")]
        self.assertEqual(commands, list(cli.ORDER))
        for name, declaration in cli.DECLARATIONS.items():
            with self.subTest(command=name):
                self.assertTrue(declaration.usage.startswith(f"agentbox {name}"), declaration.usage)
                self.assertNotIn("\n", declaration.usage)
                # the options its usage shows are the ones it takes
                self.assertEqual(set(re.findall(r"--([a-z][a-z-]*)", declaration.usage)), set(declaration.options))
                shown = declaration.help_lines()
                self.assertEqual(shown[0].split("  ")[1], declaration.usage)
                for line in shown:
                    self.assertEqual(line, line.rstrip())
                    self.assertNotIn("\t", line)
                # help lines start below the usage's indentation and never look like a command
                self.assertFalse(any(line.startswith("  agentbox ") for line in shown[1:]), shown)

    def test_declared_arguments_are_in_the_usage_in_their_order(self):
        for name, declaration in cli.DECLARATIONS.items():
            for option, arguments in commands.variants(declaration.arguments).items():
                with self.subTest(command=name, option=option):
                    rest = declaration.usage.removeprefix(f"agentbox {name}")
                    if option is not None:
                        self.assertIn(option, rest)
                    for argument in arguments:
                        self.assertIn(argument, rest, declaration.usage)
                        rest = rest[rest.index(argument) + len(argument):]

    def test_the_global_option_fails_the_same_way(self):
        said = self.failure("--actor=", "status", exit_code=2)
        self.assertEqual(said["error"], "invalid_argument")

    def test_an_option_s_value_is_no_json_flag(self):
        # the note "--json" asks for text, as the command reads it; a later --json counts
        code, out, err = self.run_agentbox("set-note", "nope", "x.org", "--note", "--json")
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err.startswith("agentbox: "), err)
        said = self.failure("set-note", "nope", "x.org", "--note", "--json")
        self.assertEqual((said["error"], said["params"]), ("vm_not_found", {"vm": "nope"}))
        # every option USAGE shows with a value, none of the flags
        valued = {"--" + option for declaration in cli.DECLARATIONS.values()
                  for option, kind in declaration.options.items() if kind is not False}
        valued |= {"--" + name for name, kind in cli.GLOBAL_OPTIONS.items() if kind is not False}
        self.assertLessEqual({"--actor", "--note", "--for", "--confirm", "--since", "--reset", "--mode"}, valued)
        self.assertEqual(valued & {"--json", "--force", "--temporary", "--all", "--no-start", "--no-prompt"},
                         set())

    def test_another_program_s_own_error_output(self):
        # virsh's own message, unchanged in text mode; with --json it is the message
        self.scenario(vms={"work": {"state": "shut off", "start_fails": True}})
        self.assertEqual(self.run_agentbox("start", "work"), (1, "", START_ERROR))
        code, out, err = self.run_agentbox("start", "work", "--json")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err), {"error": "action_failed", "message": START_ERROR.strip(), "params": {}})

    def test_dispatch_parses_once_for_the_handler_and_activity_description(self):
        original = cli.DECLARATIONS["focus"]
        received = []

        def describe(parsed):
            received.append(parsed)
            return "Focus off", {"off": True}

        def handler(parsed):
            received.append(parsed)
            return commands.Result({})

        replacement = replace(original, handler=handler, describe=describe, says=False)
        with mock.patch.object(cli, "DECLARATIONS", {**cli.DECLARATIONS, "focus": replacement}), \
                mock.patch.object(cli.os, "geteuid", return_value=0), \
                mock.patch.object(cli.paths, "ROOT", True), \
                mock.patch.object(cli.activity, "record"), \
                mock.patch.object(cli.options, "parse", wraps=cli.options.parse) as parse:
            self.assertEqual(cli.main(["focus", "off"]), 0)
        self.assertEqual(parse.call_count, 1)
        self.assertIs(received[0], received[1])
        self.assertEqual(received[0].positional, ("off",))


if __name__ == "__main__":
    unittest.main()
