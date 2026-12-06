"""What the dispatcher (cli.main) does with a handler's result (issue #277): a handler returns a
Result, which the dispatcher prints as text or, with --json, as one line of JSON; only a command
declared a stream prints itself and returns None. A command that reports progress gets `say`,
whose lines are printed at once in text mode and become the "message" of its JSON result; a
failure after progress still shows them. A declaration may name its positional arguments; the
dispatcher then checks their number and refuses another with "usage: <usage>".

The commands here are made up for the test and run in this process, but for EveryCommandTest,
which reads every real command's handler.

Run from the repo root: python3 -m unittest discover -s tests
"""
import ast
import contextlib
import inspect
import io
import json
import os
import sys
import textwrap
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbox import cli, commands, errors  # noqa: E402
from agentbox.commands import Result, declare  # noqa: E402
from agentbox.errors import Fail  # noqa: E402


NONE = object()          # a handler of SayTest.command that returns None


class DispatchTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.recorded = []
        for patch in (mock.patch.object(cli.os, "geteuid", return_value=0),
                      mock.patch.object(cli.paths, "ROOT", True),
                      mock.patch.object(cli.activity, "known_vm", return_value=None),
                      mock.patch.object(cli.activity, "record", side_effect=self.record)):
            patch.start()
            self.addCleanup(patch.stop)

    def record(self, kind, action, description, vm=None, outcome="ok", **fields):
        self.recorded.append((action, description, outcome, fields.get("error")))

    def run_cli(self, declarations, *argv):
        """(exit code, stdout, stderr) of agentbox <argv> with these commands added."""
        out, err = io.StringIO(), io.StringIO()
        try:
            with mock.patch.object(cli, "DECLARATIONS", {**cli.DECLARATIONS, **declarations}), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(list(argv))
        finally:
            self.streams = (out.getvalue(), err.getvalue())     # also when the run raised
        return code, out.getvalue(), err.getvalue()


class ResultTest(DispatchTest):
    def command(self, result, **facts):
        def handler(parsed):
            self.calls.append(parsed)
            return result
        return {"thing": declare(handler, "agentbox thing [--note TEXT] [--json]",
                                 options={"note": True, "json": False}, **facts)}

    def test_a_result_is_printed_as_its_text(self):
        for text, shown in (("one line", "one line\n"), (["two", "lines"], "two\nlines\n"),
                            (("a", "tuple"), "a\ntuple\n"), ("", "\n"), (None, ""),
                            (lambda data: f"{data['n']} things", "3 things\n"),
                            (lambda data: [f"{i}" for i in range(data["n"])], "0\n1\n2\n")):
            with self.subTest(text=text):
                self.assertEqual(self.run_cli(self.command(Result({"n": 3}, text)), "thing"), (0, shown, ""))

    def test_with_json_the_data_as_one_line_without_escaping_non_ascii(self):
        text = mock.Mock(return_value="not shown")
        code, out, err = self.run_cli(self.command(Result({"name": "Grüße ✓", "n": [1, None]}, text)),
                                      "thing", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, '{"name": "Grüße ✓", "n": [1, null]}\n')
        text.assert_not_called()
        # a list is data as well
        self.assertEqual(self.run_cli(self.command(Result([1, 2], "1 2")), "thing", "--json"), (0, "[1, 2]\n", ""))

    def test_text_or_json_is_decided_by_the_command_s_parsed_arguments(self):
        # the note "--json" is the value of --note, not the flag
        declarations = self.command(Result({"n": 1}, "text"))
        self.assertEqual(self.run_cli(declarations, "thing", "--note", "--json"), (0, "text\n", ""))
        self.assertEqual(self.calls[-1].values, {"note": "--json"})
        self.assertEqual(self.run_cli(declarations, "thing", "--note=x", "--json"), (0, '{"n": 1}\n', ""))
        self.assertEqual(self.run_cli(declarations, "--actor", "me", "thing", "--json"), (0, '{"n": 1}\n', ""))

    def test_a_stream_prints_itself_and_returns_none(self):
        def handler(parsed):
            print("printed by the handler")
        declarations = {"thing": declare(handler, "agentbox thing [--json]", options={"json": False}, stream=True)}
        for argv in (["thing"], ["thing", "--json"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(declarations, *argv), (0, "printed by the handler\n", ""))

    def test_a_command_that_is_no_stream_returns_its_result(self):
        def handler(parsed):
            print("printed by the handler")
        declarations = {"thing": declare(handler, "agentbox thing [--json]", options={"json": False})}
        for argv in (["thing"], ["thing", "--json"]):
            with self.subTest(argv=argv), self.assertRaisesRegex(TypeError, "only a stream prints itself"):
                self.run_cli(declarations, *argv)
        self.assertEqual([r[2:] for r in self.recorded], [("failed", "unexpected_error")] * 2)

    def test_a_stream_returns_no_result(self):
        declarations = self.command(Result({"n": 1}, "not shown"), stream=True)
        for argv in (["thing"], ["thing", "--json"]):
            with self.subTest(argv=argv), self.assertRaisesRegex(TypeError, "thing is a stream"):
                self.run_cli(declarations, *argv)
            self.assertEqual(self.streams, ("", ""))

    def test_a_stream_has_no_say(self):
        with self.assertRaises(ValueError):
            declare(print, "agentbox thing", says=True, stream=True)

    def test_the_handler_gets_no_say_unless_it_says_progress(self):
        def handler(parsed, *more):
            self.calls.append(more)
            return Result({})
        self.run_cli({"thing": declare(handler, "agentbox thing [--json]", options={"json": False})}, "thing")
        self.assertEqual(self.calls, [()])

    def test_anything_else_than_a_result_is_a_mistake(self):
        with self.assertRaises(TypeError):
            self.run_cli(self.command({"n": 1}), "thing", "--json")

    def test_an_outcome_is_its_message_or_its_fields_with_the_message_last(self):
        declarations = self.command(commands.outcome("work: x.example removed", scope="work", removed=True))
        self.assertEqual(self.run_cli(declarations, "thing"), (0, "work: x.example removed\n", ""))
        self.assertEqual(self.run_cli(declarations, "thing", "--json"),
                         (0, '{"scope": "work", "removed": true, "message": "work: x.example removed"}\n', ""))

    def test_text_may_be_a_generator_of_lines(self):
        def lines(data):
            for n in range(data["n"]):
                yield f"line {n}"
        self.assertEqual(self.run_cli(self.command(Result({"n": 2}, lines)), "thing"), (0, "line 0\nline 1\n", ""))

    def test_a_recorded_command_is_ok_after_its_result_is_printed(self):
        self.assertEqual(self.run_cli(self.command(Result({}, "done")), "thing"), (0, "done\n", ""))
        self.assertEqual(self.recorded, [("thing", "thing", "ok", None)])

    def test_a_failure_prints_no_result(self):
        def handler(parsed):
            raise Fail("No such VM: x", error="vm_not_found", vm="x")
        declarations = {"thing": declare(handler, "agentbox thing [--json]", options={"json": False})}
        self.assertEqual(self.run_cli(declarations, "thing"), (1, "", "agentbox: No such VM: x\n"))
        code, out, err = self.run_cli(declarations, "thing", "--json")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err), {"error": "vm_not_found", "message": "No such VM: x",
                                           "params": {"vm": "x"}})

    def test_data_may_be_a_function_called_only_with_json(self):
        data = mock.Mock(return_value={"state": "running"})
        declarations = self.command(Result(data, "work is running"))
        self.assertEqual(self.run_cli(declarations, "thing"), (0, "work is running\n", ""))
        data.assert_not_called()
        self.assertEqual(self.run_cli(declarations, "thing", "--json"), (0, '{"state": "running"}\n', ""))
        data.assert_called_once_with()

    def test_a_warning_goes_to_stderr_after_the_result_in_text_and_json(self):
        declarations = self.command(Result({"n": 1}, ["one", "two"], warning="agentbox: output truncated"))
        self.assertEqual(self.run_cli(declarations, "thing"), (0, "one\ntwo\n", "agentbox: output truncated\n"))
        self.assertEqual(self.run_cli(declarations, "thing", "--json"),
                         (0, '{"n": 1}\n', "agentbox: output truncated\n"))


class FailureTest(DispatchTest):
    """A result with a failure (revoke-pairings, reset-check): the result is printed, then the
    failure as any other, and the command ends with its exit code, recorded as failed."""

    def command(self, *lines, failure, data=None, **facts):
        def handler(parsed, *say):
            for line in lines:
                say[0](line)
            return Result({"vm": "work"} if data is None else data, "the result", failure=failure)
        return {"thing": declare(handler, "agentbox thing [--json]", options={"json": False}, **facts)}

    def test_the_result_then_the_failure_with_its_exit_code(self):
        declarations = self.command(failure=Fail("Observer not paired again", 8, error="action_failed", vm="work"))
        self.assertEqual(self.run_cli(declarations, "thing"),
                         (8, "the result\n", "agentbox: Observer not paired again\n"))
        code, out, err = self.run_cli(declarations, "thing", "--json")
        self.assertEqual((code, out), (8, '{"vm": "work"}\n'))
        self.assertEqual(json.loads(err), {"error": "action_failed", "message": "Observer not paired again",
                                           "params": {"vm": "work"}})
        self.assertEqual(self.recorded, [("thing", "thing: Observer not paired again", "failed", "action_failed")] * 2)

    def test_a_failure_without_a_message_is_its_exit_code(self):
        # raw and empty (reset-check): text mode adds nothing, --json its error line
        declarations = self.command(failure=Fail("", 4, error="action_failed", raw=True))
        self.assertEqual(self.run_cli(declarations, "thing"), (4, "the result\n", ""))
        self.assertEqual(self.run_cli(declarations, "thing", "--json"),
                         (4, '{"vm": "work"}\n', '{"error": "action_failed", "message": "", "params": {}}\n'))

    def test_what_was_said_is_in_the_result_and_not_repeated(self):
        failure = Fail("Observer not paired again", 8, error="action_failed")
        declarations = self.command("revoked", "not paired", failure=failure, says=True)
        self.assertEqual(self.run_cli(declarations, "thing"),
                         (8, "revoked\nnot paired\nthe result\n", "agentbox: Observer not paired again\n"))
        code, out, err = self.run_cli(declarations, "thing", "--json")
        self.assertEqual((code, json.loads(out)), (8, {"vm": "work", "message": "revoked\nnot paired"}))
        self.assertEqual(len(err.splitlines()), 1)
        # also when the said lines stay out of the JSON result: the result says it all
        declarations = self.command("work: Reset postponed", failure=failure, data=[{"vm": "work"}], says=True,
                                    said_in_json=False)
        self.assertEqual(self.run_cli(declarations, "thing", "--json")[:2], (8, '[{"vm": "work"}]\n'))
        self.assertEqual(len(self.streams[1].splitlines()), 1)

    def test_a_failure_is_a_fail(self):
        with self.assertRaises(TypeError):
            self.run_cli(self.command(failure=RuntimeError("no")), "thing")


class SayTest(DispatchTest):
    def command(self, *lines, result=None, fail=None):
        """A command that says these lines, then fails with `fail` or returns its result."""
        def handler(parsed, say):
            for line in lines:
                say(line)
            if fail:
                raise fail
            if result is NONE:
                return None
            return Result({"vm": "work"}, "result text") if result is None else result
        return {"step": declare(handler, "agentbox step [--json]", options={"json": False}, says=True)}

    def test_text_prints_each_line_at_once_then_the_result(self):
        printed = []

        def handler(parsed, say):
            say("first")
            printed.append(sys.stdout.getvalue())
            say("second")
            return Result({}, "done")
        declarations = {"step": declare(handler, "agentbox step [--json]", options={"json": False}, says=True)}
        self.assertEqual(self.run_cli(declarations, "step"), (0, "first\nsecond\ndone\n", ""))
        self.assertEqual(printed, ["first\n"])

    def test_json_has_the_lines_as_message_and_prints_none_of_them(self):
        code, out, err = self.run_cli(self.command("stopped", "System disk replaced"), "step", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.count("\n"), 1, out)
        self.assertEqual(json.loads(out), {"vm": "work", "message": "stopped\nSystem disk replaced"})
        # without a line the message is null, as the commands' "message" has it
        self.assertEqual(json.loads(self.run_cli(self.command(), "step", "--json")[1]),
                         {"vm": "work", "message": None})

    def test_progress_kept_out_of_json_needs_progress(self):
        with self.assertRaises(ValueError):
            declare(print, "agentbox x", said_in_json=False)

    def test_progress_may_stay_out_of_the_json_result(self):
        # said_in_json=False (the version check): with --json the result is the data alone, the
        # lines go out only before a failure; text mode prints them as ever
        def handler(parsed, say):
            say("checked")
            if "fail" in parsed.positional:
                raise Fail("cannot save", error="action_failed")
            return Result({"checked": 1, "message": "the record's own"})
        declarations = {"check": declare(handler, "agentbox check [fail] [--json]", options={"json": False},
                                         says=True, said_in_json=False, arguments=("[fail]",))}
        self.assertEqual(self.run_cli(declarations, "check", "--json"),
                         (0, '{"checked": 1, "message": "the record\'s own"}\n', ""))
        self.assertEqual(self.run_cli(declarations, "check"), (0, "checked\n", ""))
        code, out, err = self.run_cli(declarations, "check", "fail", "--json")
        self.assertEqual((code, out, err.splitlines()[0]), (1, "", "checked"))
        self.assertEqual(json.loads(err.splitlines()[1])["error"], "action_failed")

    def test_a_warning_goes_to_stderr_in_text_and_stays_out_of_the_message(self):
        def handler(parsed, say):
            say("work: fresh System disk")
            say.warn("agentbox: priv: no Build of Image base")
            say("lab: Reset postponed")
            if "fail" in parsed.positional:
                raise Fail("cannot go on", error="action_failed")
            return Result({"checked": 3})
        declarations = {"check": declare(handler, "agentbox check [fail] [--json]", options={"json": False},
                                         says=True, arguments=("[fail]",))}
        self.assertEqual(self.run_cli(declarations, "check"),
                         (0, "work: fresh System disk\nlab: Reset postponed\n",
                          "agentbox: priv: no Build of Image base\n"))
        code, out, err = self.run_cli(declarations, "check", "--json")
        self.assertEqual((code, json.loads(out), err),
                         (0, {"checked": 3, "message": "work: fresh System disk\nlab: Reset postponed"}, ""))
        # before a failure, with --json, everything text mode would have printed, in its order
        code, out, err = self.run_cli(declarations, "check", "fail", "--json")
        self.assertEqual((code, out, err.splitlines()[:3]),
                         (1, "", ["work: fresh System disk", "agentbox: priv: no Build of Image base",
                                  "lab: Reset postponed"]))
        self.assertEqual(json.loads(err.splitlines()[3])["message"], "cannot go on")

    def test_a_command_that_says_returns_a_dict_without_message(self):
        for result in (Result([1]), Result({"message": "mine"})):
            with self.subTest(result=result), self.assertRaises(TypeError):
                self.run_cli(self.command("x", result=result), "step", "--json")

    def test_a_failure_after_progress_still_shows_the_progress(self):
        fail = Fail("work: Orca does not answer", 4, error="action_failed", vm="work")
        declarations = self.command("stopped", "started", fail=fail)
        self.assertEqual(self.run_cli(declarations, "step"),
                         (4, "stopped\nstarted\n", "agentbox: work: Orca does not answer\n"))
        # with --json the lines go to stderr before the failure, which stays its last line
        code, out, err = self.run_cli(declarations, "step", "--json")
        self.assertEqual((code, out), (4, ""))
        *before, last = err.splitlines()
        self.assertEqual(before, ["stopped", "started"])
        self.assertEqual(json.loads(last), {"error": "action_failed", "message": "work: Orca does not answer",
                                            "params": {"vm": "work"}})
        self.assertEqual([r[2:] for r in self.recorded], [("failed", "action_failed")] * 2)

    def test_a_failure_before_any_progress_is_only_the_failure(self):
        declarations = self.command(fail=Fail("nope", error="action_failed"))
        code, out, err = self.run_cli(declarations, "step", "--json")
        self.assertEqual((code, out, err.count("\n")), (1, "", 1))

    def test_an_unexpected_error_after_progress_shows_it_as_well(self):
        # what was said goes out before the error: on stderr with --json, on stdout in text mode
        declarations = self.command("stopped", fail=OSError(5, "Input/output error"))
        for argv, streams in ((("step", "--json"), ("", "stopped\n")), (("step",), ("stopped\n", ""))):
            with self.subTest(argv=argv):
                with self.assertRaises(OSError):
                    self.run_cli(declarations, *argv)
                self.assertEqual(self.streams, streams)

    def test_an_unexpected_error_reading_the_json_after_progress_shows_it_as_well(self):
        # the data read only for --json (a VM's state after a start) fails unexpectedly
        def unreadable():
            raise OSError(5, "Input/output error")
        declarations = self.command("stopped", result=Result(unreadable))
        with self.assertRaises(OSError):
            self.run_cli(declarations, "step", "--json")
        self.assertEqual(self.streams, ("", "stopped\n"))

    def test_a_command_that_says_returns_its_result(self):
        # what it said goes out before the error: on stderr with --json, on stdout in text mode
        for argv, streams in ((("step", "--json"), ("", "stopped\n")), (("step",), ("stopped\n", ""))):
            with self.subTest(argv=argv):
                with self.assertRaises(TypeError):
                    self.run_cli(self.command("stopped", result=NONE), *argv)
                self.assertEqual(self.streams, streams)

    def test_an_interrupt_after_progress_shows_it_as_well(self):
        declarations = self.command("stopped", fail=KeyboardInterrupt())
        self.assertEqual(self.run_cli(declarations, "step", "--json"), (130, "", "stopped\n"))
        self.assertEqual(self.run_cli(declarations, "step"), (130, "stopped\n", ""))


class ArityTest(DispatchTest):
    USAGE = "agentbox copy <vm> <folder> [<target>] [--json]"

    def command(self, arguments, usage=USAGE, **facts):
        def handler(parsed):
            self.calls.append(parsed.positional)
            return Result({}, "ok")
        return {"copy": declare(handler, usage, options={"json": False}, arguments=arguments, **facts)}

    def test_the_declared_number_of_arguments_runs_the_handler(self):
        declarations = self.command(("<vm>", "<folder>", "[<target>]"))
        for argv in (["work", "src"], ["work", "src", "dst"], ["work", "--json", "src"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(declarations, "copy", *argv)[0], 0)
        self.assertEqual(self.calls, [("work", "src"), ("work", "src", "dst"), ("work", "src")])

    def test_another_number_is_the_usage_the_same_way_for_every_command(self):
        declarations = self.command(("<vm>", "<folder>", "[<target>]"))
        for argv in ([], ["work"], ["work", "src", "dst", "more"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(declarations, "copy", *argv),
                                 (2, "", f"agentbox: usage: {self.USAGE}\n"))
                code, out, err = self.run_cli(declarations, "copy", *argv, "--json")
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(json.loads(err), {"error": "invalid_argument", "message": f"usage: {self.USAGE}",
                                                   "params": {}})
        self.assertEqual(self.calls, [])

    def test_the_exit_code_is_the_command_s_option_exit(self):
        declarations = self.command(("<vm>",), "agentbox copy <vm> [--json]", option_exit=1)
        self.assertEqual(self.run_cli(declarations, "copy"), (1, "", "agentbox: usage: agentbox copy <vm> [--json]\n"))

    def test_repeated_and_optional_arguments(self):
        cases = {("<vm>", "<owner>..."): ([1], [2, 3, 9]), ("[<vm>...]",): ([], [0, 1, 7]),
                 ("[<vm>]...",): ([], [0, 4]), ("[<vm|all>]",): ([2], [0, 1]), (): ([1], [0]),
                 ("<vm>", "on|off"): ([1, 3], [2])}
        for arguments, (refused, taken) in cases.items():
            declarations = self.command(arguments, "agentbox copy " + " ".join(arguments))
            for n in refused + taken:
                with self.subTest(arguments=arguments, n=n):
                    code = self.run_cli(declarations, "copy", *[f"a{i}" for i in range(n)])[0]
                    self.assertEqual(code, 2 if n in refused else 0)

    def test_arguments_before_the_options_count(self):
        # option_offset: the VM comes first, then only options (agentbox logs <vm> ...); the
        # handler gets it as its first positional argument
        declarations = self.command(("<vm>",), "agentbox copy <vm> [--json]", option_offset=1, positional=False)
        self.assertEqual(self.run_cli(declarations, "copy", "work", "--json"), (0, "{}\n", ""))
        self.assertEqual(self.calls, [("work",)])
        self.assertEqual(self.run_cli(declarations, "copy")[0], 2)

    def test_without_declared_arguments_a_command_takes_none(self):
        declarations = {"copy": declare(lambda parsed: Result({}, "ok"), "agentbox copy [--json]",
                                        options={"json": False})}
        self.assertEqual(self.run_cli(declarations, "copy")[0], 0)
        self.assertEqual(self.run_cli(declarations, "copy", "x"), (2, "", "agentbox: usage: agentbox copy [--json]\n"))

    def test_an_option_chooses_the_variant_of_the_arguments(self):
        usage = "agentbox copy <vm> <domain>|--regex PATTERN | --all [--json]"
        declarations = {"copy": declare(lambda parsed: Result({}, "ok"), usage,
                                        options={"regex": True, "all": False, "json": False},
                                        arguments={"--regex": ("<vm>",), "--all": (),
                                                   None: ("<vm>", "<domain>")})}
        for argv in (["work", "a.org"], ["work", "--regex", "^a$"], ["--all"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(declarations, "copy", *argv)[0], 0)
        # each variant's own number, and two options that choose a variant at once
        for argv in (["work"], ["work", "a.org", "--regex", "^a$"], ["work", "--all"],
                     ["work", "--regex", "^a$", "--all"], ["--regex", "^a$", "--all"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(declarations, "copy", *argv), (2, "", f"agentbox: usage: {usage}\n"))

    def test_without_a_variant_for_no_option_one_of_the_options_is_needed(self):
        declarations = {"copy": declare(lambda parsed: Result({}, "ok"), "agentbox copy --a|--b <x>",
                                        options={"a": False, "b": False},
                                        arguments={"--a": ("<x>",), "--b": ("<x>",)})}
        self.assertEqual(self.run_cli(declarations, "copy", "--b", "x")[0], 0)
        self.assertEqual(self.run_cli(declarations, "copy", "x")[0], 2)

    def test_a_refusal_is_recorded_with_the_command_s_description(self):
        declarations = self.command(("<vm>",), "agentbox copy <vm> [--json]",
                                    describe=lambda parsed: (f"Copy {len(parsed.positional)}", {}))
        self.run_cli(declarations, "copy", "a", "b")
        self.assertEqual(self.recorded, [("copy", "Copy 2: usage: agentbox copy <vm> [--json]", "failed",
                                          "invalid_argument")])


class EveryCommandTest(unittest.TestCase):
    """Over every declaration: a stream's handler returns nothing, every other one returns its
    Result on every path. Read from the handlers' source (ast) rather than by running them:
    running each command needs a Host set up for it and sees only the paths a test takes, while
    the source shows every return. A return hands on what a helper of the package gives (a VM
    command's _result), and that helper is held to the same. cli.main refuses a wrong return at
    run time as well (ResultTest)."""

    def own(self, function):
        """The function's ast and its return statements, not those of a function inside it."""
        tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
        node = tree.body[0]
        found, todo = [], list(node.body)
        while todo:
            n = todo.pop()
            if isinstance(n, ast.Return):
                found.append(n)
            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                todo.extend(ast.iter_child_nodes(n))
        return node, found

    def resolve(self, expr, function):
        """What a name (or module.name) in function's module stands for, else None."""
        if isinstance(expr, ast.Name):
            return function.__globals__.get(expr.id)
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            return getattr(function.__globals__.get(expr.value.id), expr.attr, None)
        return None

    def ends(self, body, function):
        """No path runs off the end of these statements: each ends in a return or a raise (die)."""
        if not body:
            return False
        last = body[-1]
        if isinstance(last, (ast.Return, ast.Raise)):
            return True
        if isinstance(last, ast.Expr) and isinstance(last.value, ast.Call):
            return self.resolve(last.value.func, function) is errors.die
        if isinstance(last, ast.If):
            return self.ends(last.body, function) and self.ends(last.orelse, function)
        # a with block never counts: its context manager may swallow the exception that would
        # have ended it (contextlib.suppress), and the handler then runs off its end
        if isinstance(last, ast.Try):
            return self.ends(last.finalbody, function) or (
                self.ends(last.orelse or last.body, function) and all(self.ends(h.body, function) for h in last.handlers))
        return False

    def check_returns_result(self, function, checked):
        if function in checked:
            return
        checked.add(function)
        node, returns = self.own(function)
        where = f"{function.__module__}.{function.__qualname__}"
        self.assertTrue(self.ends(node.body, function), f"{where} may end without returning its Result")
        for r in returns:
            call = r.value if isinstance(r.value, ast.Call) else None
            target = self.resolve(call.func, function) if call else None
            if target in (Result, commands.outcome):
                continue
            self.assertTrue(inspect.isfunction(target) and target.__module__.startswith("agentbox."),
                            f"{where} returns {ast.unparse(r.value) if r.value else 'None'} "
                            f"(line {function.__code__.co_firstlineno + r.lineno - 1}), not a Result")
            self.check_returns_result(target, checked)

    def test_every_handler_but_a_stream_returns_its_result(self):
        checked = set()
        for name, declaration in cli.DECLARATIONS.items():
            with self.subTest(command=name):
                if declaration.stream:
                    _, returns = self.own(declaration.handler)
                    self.assertEqual([ast.unparse(r.value) for r in returns if r.value is not None], [])
                else:
                    self.check_returns_result(declaration.handler, checked)

    def test_a_with_block_never_ends_a_handler(self):
        # its context manager may swallow the exception that ended it: the handler runs on
        src = "def h(parsed):\n    with contextlib.suppress(Exception):\n        return Result(1)\n"
        self.assertFalse(self.ends(ast.parse(src).body[0].body, None))

    def test_the_streams(self):
        self.assertEqual(sorted(name for name, d in cli.DECLARATIONS.items() if d.stream),
                         ["alert-watch", "build-run", "recipe-pack", "watch"])


class ArityNotationTest(unittest.TestCase):
    def test_least_and_most(self):
        self.assertEqual(commands.arity(()), (0, 0))
        self.assertEqual(commands.arity(("<vm>", "<folder>", "[<target>]")), (2, 3))
        self.assertEqual(commands.arity(("<owner>...",)), (1, None))
        self.assertEqual(commands.arity(("<vm>", "[<vm>...]")), (1, None))
        self.assertEqual(commands.arity(("[<a>]", "[<b>]...")), (0, None))
        self.assertEqual(commands.arity(("<vm|all>", "NAME=VALUE...")), (2, None))
        self.assertEqual(commands.arity(("<vm>", "NAME", "[NAME ...]")), (2, None))
        self.assertEqual(declare(print, "agentbox x").arguments, ())
        self.assertEqual(declare(print, "agentbox x").arity({}), (0, 0))
        self.assertEqual(declare(print, "agentbox x <vm>", arguments=["<vm>"]).arguments, ("<vm>",))
        x = declare(print, "agentbox x <vm> [<a>]|--all", options={"all": False},
                    arguments={"--all": ["<vm>"], None: ("<vm>", "[<a>]")})
        self.assertEqual(x.arguments, {"--all": ("<vm>",), None: ("<vm>", "[<a>]")})
        self.assertEqual((x.arity({}), x.arity({"all": True})), ((1, 2), (1, 1)))

    def test_mistakes_fail_when_declared(self):
        for arguments in (("[<a>]", "<b>"), ("<a>...", "<b>"), ("[<a>...]", "[<b>]"), ("",), ("[]",),
                          ("<a> <b>",), ("<a>|--regex PATTERN",), ("[[<a>]]",), ("<a>......",),
                          ("--json",), ("[--force]",), ("<--x>",)):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                declare(print, "agentbox x", arguments=arguments)
        # variants: chosen by a declared option, two or more, each well formed
        for arguments in ({"--all": ()}, {"--other": (), None: ("<a>",)}, {"all": (), None: ("<a>",)},
                          {"--all": ("[<a>]", "<b>"), None: ()}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                declare(print, "agentbox x", options={"all": False}, arguments=arguments)

    def test_a_control_room_limit_is_below_what_the_arguments_take(self):
        self.assertEqual(declare(print, "agentbox x <vm> [FILE]", arguments=("<vm>", "[FILE]"),
                                 control_room_positional=1).control_room_positional, 1)
        with self.assertRaises(ValueError):
            declare(print, "agentbox x <vm>", arguments=("<vm>",), control_room_positional=1)


class HelpLinesTest(unittest.TestCase):
    def lines(self, usage, help, **facts):
        return declare(print, usage, help=help, **facts).help_lines()

    def test_beside_the_usage_then_below_it_at_the_same_column(self):
        self.assertEqual(self.lines("agentbox x <vm>", "does x\nto <vm>"),
                         ["  agentbox x <vm>" + " " * 36 + "does x", " " * 53 + "to <vm>"])
        self.assertEqual(self.lines("agentbox x", ""), ["  agentbox x"])

    def test_a_usage_that_reaches_the_column_keeps_three_spaces(self):
        usage = "agentbox x " + "y" * 50
        self.assertEqual(self.lines(usage, "does x")[0], f"  {usage}   does x")

    def test_a_leading_newline_starts_below_and_indents_further_spaces(self):
        self.assertEqual(self.lines("agentbox x", "\ndoes x\n  in detail"),
                         ["  agentbox x", " " * 16 + "does x", " " * 18 + "in detail"])
        self.assertEqual(self.lines("agentbox x", "\ndoes x", help_column=53), ["  agentbox x", " " * 53 + "does x"])
        self.assertEqual(self.lines("agentbox x", "does x\nmore", help_column=20),
                         ["  agentbox x" + " " * 8 + "does x", " " * 20 + "more"])


if __name__ == "__main__":
    unittest.main()
