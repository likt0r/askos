"""One JSON encoding for every command (issue #277): a command's --json result on stdout, its
failure on stderr and the events of `agentbox watch` are encoded by commands.json_line, so
non-ASCII text is written as UTF-8, not as \\u escapes. Files keep their own encoding.

The source scan holds every command to it: no JSON is encoded in agentbox/ but through
json_line, apart from the uses listed here that print nothing. The CLI tests show the bytes
for a command that prints itself, its failure and the watch stream.

Run from the repo root: python3 -m unittest discover -s tests
"""
import ast
import collections
import contextlib
import glob
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_lists  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agentbox import cli, commands, watch  # noqa: E402
from agentbox.errors import Fail  # noqa: E402

# json.dumps and json.dump in agentbox/ that encode no output of a command, by module: the
# encoding of a file, a pipe, a request or a comparison stays its own
NOT_OUTPUT = {
    "archive_import": 2,     # the reading child's answer on a pipe; index.json of the layout
    "build_vm_run": 1,       # job.json in the build VM's tar
    "commands": 1,           # json_line itself
    "disk_take": 1,          # qemu-img's json: source
    "entry_store": 2,        # a comparison of the entries before and after
    "github": 2,             # the JWT's header and claims
    "guest": 2,              # the guest agent's command; a comparison of scopes
    "images": 1,             # a Build's request file
    "safeguards": 1,         # the content a Safeguard check reads
    "sign_in_links": 1,      # a sign-in link's file
    "ssh_access": 1,         # the child's answer on a pipe
    "state_files": 1,        # every JSON file (write_json)
    "transfer": 1,           # the child's answer on a pipe
}


def json_encodings(path):
    """The json.dumps and json.dump calls in a module, as line numbers."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    return [node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("dumps", "dump")
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "json"]


class SourceTest(unittest.TestCase):
    def test_commands_encode_json_only_through_json_line(self):
        found = collections.defaultdict(list)
        for path in sorted(glob.glob(os.path.join(ROOT, "agentbox", "*.py"))):
            lines = json_encodings(path)
            if lines:
                found[os.path.basename(path)[:-3]] = lines
        self.assertEqual({m: len(lines) for m, lines in found.items()}, NOT_OUTPUT,
                         "JSON a command prints is encoded with commands.json_line; "
                         f"any other use of json.dumps belongs in NOT_OUTPUT: {dict(found)}")

    def test_json_line_writes_non_ascii_as_it_is(self):
        self.assertEqual(commands.json_line({"note": "Grüße ✓", "n": None}), '{"note": "Grüße ✓", "n": null}')


class CliTest(test_lists.CliTest):
    """Through the real CLI with LANG=C.UTF-8, as the Control Room calls it through sudo."""

    def setUp(self):
        super().setUp()
        test_lists.write(os.path.join(self.conf, "watchlist.json"), test_lists.record())
        test_lists.write(os.path.join(self.conf, "legitimate.json"), test_lists.record())

    def test_a_result_a_handler_prints_itself(self):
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

    def test_a_failure_with_parameters_that_are_no_json(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cli.report(Fail("Grüße fehlen", error="action_failed", path=b"/x"), True)
        self.assertEqual(err.getvalue(),
                         '{"error": "action_failed", "message": "Grüße fehlen", "params": {"path": "b\'/x\'"}}\n')


if __name__ == "__main__":
    unittest.main()
