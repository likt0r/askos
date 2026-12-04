"""#114: no module of agentbox/ imports or calls an underscore helper of another module.

A helper with a leading underscore belongs to its module: whoever owns it may change it
without looking elsewhere. A helper another module needs gets a public name in the module
that owns it. The check reads the source with ast, so it catches `from .x import _y` as
well as `x._y` after `from . import x`.

#258: the tests reach no underscore name of the modules of a Build either, called, read or
patched, but the import's child (archive_import._in_child), a mechanism with no interface.

Run from the repo root: python3 -m unittest discover -s tests
"""
import ast
import os
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = os.path.join(REPO, "agentbox")
TESTS = os.path.join(REPO, "tests")
# the modules of a Build (#258) and what of them a test may reach all the same
BUILD = {"images", "build_record", "archive_import", "disk_take", "build_ways", "build_podman", "build_vm_run",
         "build_vm", "versions"}
# archive_import._in_child, which a test may reach (the import child with PDEATHSIG, #258), is
# reached only in code a child runs from a string, which the check does not read


def private(name):
    return name.startswith("_") and not name.startswith("__")


def uses(source, own, modules):
    """(line, text) of every private name of another module of `modules` in `source`,
    the code of module `own`."""
    tree = ast.parse(source)
    alias = {}           # local name -> module of the package
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                parts = a.name.split(".")
                if parts[0] == "agentbox" and len(parts) == 2 and parts[1] in modules:
                    alias[a.asname or a.name] = parts[1]
                if parts[0] == "agentbox":
                    # `import agentbox[.x] [as ab]`: ab.y names module y as well
                    package = a.asname if a.asname and len(parts) == 1 else "agentbox"
                    alias.update({f"{package}.{m}": m for m in modules})
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 1 or module.split(".")[0] == "agentbox":
                source_module = module.split(".")[-1] if module and module != "agentbox" else None
                for a in node.names:
                    if source_module is None and a.name in modules:
                        alias[a.asname or a.name] = a.name
                    elif private(a.name) and source_module != own:
                        found.append((node.lineno, f"from {'.' * node.level}{module} import {a.name}"))
    for node in ast.walk(tree):
        # x._y, or agentbox.x._y after `import agentbox.x`
        if isinstance(node, ast.Attribute) and isinstance(node.value, (ast.Name, ast.Attribute)) and private(node.attr):
            base = ast.unparse(node.value)
            if alias.get(base, own) != own:
                found.append((node.lineno, f"{base}.{node.attr}"))
    return sorted(found)


def reaches(source, modules):
    """(line, text) of every private name of `modules` a test's `source` reaches: through an
    import (uses), through `self.<module>` or another module (images.build_ways._y), by name beside
    its module (mock.patch.object(<module>, "_y"), with keywords or a patcher's arguments) or by its
    dotted path ("agentbox.<module>._y"). Code a test runs in a child of its own, as a string, is
    not read."""
    found = uses(source, "tests", modules)
    tree = ast.parse(source)
    # names a test takes from a module of `modules`: from agentbox.build_ways import BuildVmWay
    taken = {a.asname or a.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
             and (node.module or "").split(".")[-1] in modules for a in node.names}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and private(node.attr) and isinstance(node.value, (ast.Name, ast.Attribute)):
            # self.<module>._y, a module reached through another (images.build_ways._y), a class of
            # one (build_ways.BuildVmWay._y) or one taken from it (BuildVmWay._y)
            parts = ast.unparse(node.value).split(".")
            if any(p in modules for p in parts) or parts[0] in taken:
                found.append((node.lineno, f"{ast.unparse(node.value)}.{node.attr}"))
        if isinstance(node, ast.Call):
            # mock.patch.object(target=<module>, attribute="_y")
            kw = {k.arg: k.value for k in node.keywords}
            target, attribute = kw.get("target"), kw.get("attribute")
            if target is not None and isinstance(attribute, ast.Constant) and isinstance(attribute.value, str) \
                    and private(attribute.value) and ast.unparse(target).split(".")[-1] in modules:
                found.append((node.lineno, f"{ast.unparse(target)}.{attribute.value}"))
        if isinstance(node, (ast.Call, ast.Tuple, ast.List)):
            # a module and a private name of it side by side: mock.patch.object(m, "_y"), getattr(m, "_y"),
            # (m, "_y", value) for a patcher
            items = node.args if isinstance(node, ast.Call) else node.elts
            for module, name in zip(items, items[1:]):
                if isinstance(name, ast.Constant) and isinstance(name.value, str) and private(name.value) \
                        and ast.unparse(module).split(".")[-1] in modules:
                    found.append((node.lineno, f"{ast.unparse(module)}.{name.value}"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            m = re.fullmatch(r"agentbox\.(\w+)\.(_\w+).*", node.value)
            if m and m.group(1) in modules and private(m.group(2)):
                found.append((node.lineno, node.value))
    return sorted(set(found))


class PrivateHelperTest(unittest.TestCase):
    def modules(self):
        return {n[:-3] for n in os.listdir(PACKAGE) if n.endswith(".py")}

    def test_no_module_uses_a_private_helper_of_another(self):
        modules = self.modules()
        found = []
        for name in sorted(modules):
            with open(os.path.join(PACKAGE, name + ".py")) as f:
                found += [f"agentbox/{name}.py:{line}: {text}" for line, text in uses(f.read(), name, modules)]
        self.assertEqual(found, [])

    def test_the_check_sees_every_form(self):
        modules = {"images", "generate", "own"}
        source = ("from . import images\nfrom .generate import _mark, public\nimport agentbox.images as im\n"
                  "from agentbox import generate as g\nfrom .own import _fine\n"
                  "images._records()\nim._backing(1)\ng._pending('x')\nimages.public()\nos._exit(0)\n"
                  "images.__name__\nimport agentbox.generate\nagentbox.generate._virsh()\n"
                  "import agentbox as ab\nab.images._records()\nagentbox.own._fine()\n")
        self.assertEqual(uses(source, "own", modules),
                         [(2, "from .generate import _mark"), (6, "images._records"), (7, "im._backing"),
                          (8, "g._pending"), (13, "agentbox.generate._virsh"), (15, "ab.images._records")])

    def test_a_module_may_use_its_own_private_helpers(self):
        self.assertEqual(uses("from . import own\nown._helper()\n", "own", {"own"}), [])

    def test_no_test_reaches_a_private_name_of_a_build_module(self):
        found = []
        for name in sorted(os.listdir(TESTS)):
            if name.endswith(".py") and name != os.path.basename(__file__):     # its own examples
                with open(os.path.join(TESTS, name)) as f:
                    found += [f"tests/{name}:{line}: {text}" for line, text in reaches(f.read(), BUILD)]
        self.assertEqual(found, [])

    def test_the_check_of_the_tests_sees_every_form(self):
        source = ("from agentbox import images, versions\nimages._run()\nself.images._take_back()\n"
                  "mock.patch.object(images, '_request_file')\nmock.patch.object(self.versions, '_get')\n"
                  "mock.patch('agentbox.images._pins')\nimages.STEPS\nmock.patch.object(images, 'RUN_LOCK')\n"
                  "mock.patch.object(os, '_exit')\npatchers = [(images, '_request_file', None)]\n"
                  "mock.patch.object(target=images, attribute='_pins')\nimages.versions._get()\n"
                  "mock.patch.object(images.versions, '_orca')\nimages.Steps._seen\n"
                  "from agentbox.versions import Rules\nRules._load()\n")
        self.assertEqual(reaches(source, {"images", "versions"}),
                         [(2, "images._run"), (3, "self.images._take_back"), (4, "images._request_file"),
                          (5, "self.versions._get"), (6, "agentbox.images._pins"), (10, "images._request_file"),
                          (11, "images._pins"), (12, "images.versions._get"), (13, "images.versions._orca"),
                          (14, "images.Steps._seen"), (16, "Rules._load")])


if __name__ == "__main__":
    unittest.main()
