"""One JSON encoding for every command (issue #277): a command's --json result on stdout, its
failure on stderr and the events of `agentbox watch` are encoded by commands.json_line, so
non-ASCII text is written as UTF-8, not as \\u escapes. Files keep their own encoding.

The source scan holds every command to it: no JSON is encoded in agentbox/ but through
json_line, apart from the uses listed here that print nothing. The CLI tests show the bytes
for a command's result, its failure and the watch stream.

Run from the repo root: python3 -m unittest discover -s tests
"""
import ast
import collections
import contextlib
import glob
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_lists  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbox import cli, commands, watch  # noqa: E402
from agentbox.errors import Fail  # noqa: E402

# json.dumps and json.dump in agentbox/ that encode no output of a command, by module and the
# function they are in (one entry per call): the encoding of a file, a pipe, a request or a
# comparison stays its own
NOT_OUTPUT = {
    ("archive_import", "_in_child"): 1,       # the reading child's answer on a pipe
    ("archive_import", "_unpack"): 1,         # index.json of the layout
    ("build_vm_run", "_input_disk"): 1,       # job.json in the build VM's tar
    ("command_helper", "answer"): 1,          # the command helper's answer lines
    ("command_helper", "send"): 1,
    ("command_helper", "turn_away"): 1,
    ("commands", "json_line"): 1,             # json_line itself
    ("disk_take", "rewrite"): 1,              # qemu-img's json: source
    ("entry_store", "changing"): 2,           # a comparison of the entries before and after
    ("github", "_jwt"): 2,                    # the JWT's header and claims
    ("guest", "_command"): 1,                 # the guest agent's command
    ("guest", "records"): 1,                  # a comparison of scopes
    ("images", "start"): 1,                   # a Build's request file
    ("safeguards", "_concern"): 1,            # the content a Safeguard check reads
    ("sign_in_links", "create"): 1,           # a sign-in link's file
    ("ssh_access", "_as_caller"): 1,          # the child's answer on a pipe
    ("state_files", "write_json"): 1,         # every JSON file
    ("transfer", "pack"): 1,                  # the child's answer on a pipe
}


def json_encodings(path):
    """(the function it is in, line) of each json.dumps and json.dump call in a module."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    found = []

    def walk(node, function):
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) \
                    and child.func.attr in ("dumps", "dump") \
                    and isinstance(child.func.value, ast.Name) and child.func.value.id == "json":
                found.append((function, child.lineno))
            walk(child, inner)
    walk(tree, "<module>")
    return found


class SourceTest(unittest.TestCase):
    def test_commands_encode_json_only_through_json_line(self):
        found = collections.defaultdict(list)
        for path in sorted(glob.glob(os.path.join(ROOT, "agentbox", "*.py"))):
            for function, line in json_encodings(path):
                found[(os.path.basename(path)[:-3], function)].append(line)
        self.assertEqual({where: len(lines) for where, lines in found.items()}, NOT_OUTPUT,
                         "JSON a command prints is encoded with commands.json_line; "
                         f"any other use of json.dumps belongs in NOT_OUTPUT: {dict(found)}")

    def test_json_line_writes_non_ascii_as_it_is(self):
        self.assertEqual(commands.json_line({"note": "Grüße ✓", "n": None}), '{"note": "Grüße ✓", "n": null}')

    def test_what_utf8_cannot_write_or_a_terminal_would_obey_stays_escaped(self):
        # by the categories sanitize.clean drops: a lone surrogate (a VM's answer may carry one),
        # C1 controls, line separators, bidi and zero-width marks, tag characters (as a pair)
        value = {"\ud800": "x\udcff", "c1": "\x85\x9b", "lines": "\u2028\u2029", "bidi": "\u202e\u2066\u200f\u061c",
                 "hidden": "a\u200bb\ufeff\xad\U000E0041", "plain": "Grüße ✓ 😀"}
        line = commands.json_line(value)
        self.assertEqual(line, '{"\\ud800": "x\\udcff", "c1": "\\u0085\\u009b", "lines": "\\u2028\\u2029", '
                               '"bidi": "\\u202e\\u2066\\u200f\\u061c", "hidden": "a\\u200bb\\ufeff\\u00ad\\udb40\\udc41", '
                               '"plain": "Grüße ✓ 😀"}')
        self.assertEqual(json.loads(line), value)
        line.encode("utf-8")                       # strict: nothing UTF-8 cannot write


class CliTest(test_lists.CliTest):
    """Through the real CLI with LANG=C.UTF-8, as the Control Room calls it through the command helper."""

    def setUp(self):
        super().setUp()
        test_lists.write(os.path.join(self.conf, "watchlist.json"), test_lists.record())
        test_lists.write(os.path.join(self.conf, "legitimate.json"), test_lists.record())

    def test_a_command_s_result(self):
        out = self.ok("--actor", "Firefox/Linux (Zürich)", "watch-add", "drop.example", "--category", "paste",
                      "--source=Vorfall Ü-11", "--note", "gesehen – ✓", "--json")
        self.assertNotIn("\\u", out)
        for field in ('"source": "Vorfall Ü-11"', '"note": "gesehen – ✓"', '"added_by": "Firefox/Linux (Zürich)"'):
            self.assertIn(field, out)
        self.assertEqual(json.loads(out)["note"], "gesehen – ✓")
        # check-domain names the Watchlist entry's source
        out = self.ok("check-domain", "cdn.drop.example", "--json")
        self.assertIn('"reason": "Watchlist: drop.example (Vorfall Ü-11)"', out)
        # the record keeps its own encoding (it was UTF-8 already)
        with open(os.path.join(self.conf, "watchlist.json"), encoding="utf-8") as f:
            self.assertIn('"note": "gesehen – ✓"', f.read())

    def test_a_failure(self):
        code, out, err = self.run_agentbox("watch-add", "bücher.example", "--category", "exfil", "--json")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, '{"error": "invalid_domain", "message": "invalid domain: bücher.example", '
                              '"params": {"domain": "bücher.example"}}\n')


class StreamTest(unittest.TestCase):
    def test_a_watch_event(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            watch.emit("vm", {"name": "lab", "owners": ["Jürgen"]})
        self.assertIn('"data": {"name": "lab", "owners": ["Jürgen"]}}\n', out.getvalue())

    def test_a_lone_surrogate_from_a_vm_does_not_end_watch(self):
        # a strict UTF-8 stdout, as a real UTF-8 locale gives it (no -I, which would ignore
        # PYTHONIOENCODING): the events are written, watch goes on
        child = (f"import sys; sys.path.insert(0, {ROOT!r}); from agentbox import watch\n"
                 "watch.emit('vm', {'agents': {'\\ud800': '1'}})\n"
                 "watch.emit('vm', {'agents': {'\\udcff': '1'}})\n"
                 "print(sys.stdout.errors, flush=True)\n")
        r = subprocess.run([sys.executable, "-c", child], capture_output=True, timeout=30, cwd=self.id_dir(),
                           env={"PYTHONIOENCODING": "utf-8:strict", "PATH": os.environ["PATH"]})
        self.assertEqual((r.returncode, r.stderr), (0, b""))
        first, second, errors = r.stdout.decode("utf-8").splitlines()
        self.assertEqual(errors, "strict")
        self.assertEqual([json.loads(e)["data"] for e in (first, second)],
                         [{"agents": {"\ud800": "1"}}, {"agents": {"\udcff": "1"}}])

    def id_dir(self):
        """An empty directory to run a child in, so nothing in the current one shadows a module."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        return d

    def test_a_failure_with_parameters_that_are_no_json(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cli.report(Fail("Grüße fehlen", error="action_failed", path=b"/x"), True)
        self.assertEqual(err.getvalue(),
                         '{"error": "action_failed", "message": "Grüße fehlen", "params": {"path": "b\'/x\'"}}\n')


if __name__ == "__main__":
    unittest.main()
