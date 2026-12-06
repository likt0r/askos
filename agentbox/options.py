"""A command's arguments: positional arguments and options, the same rules for every command.

`--name value` or `--name=value` for an option that takes a value, `--name` for a flag. A
value is taken as given, also one that starts with `--` (`--note --json` is the note
"--json"), and an option is never guessed from its start (`--forc` is no `--force`:
cli.check_control_room looks for `--force` as written). Every failure ends the command with
error invalid_argument (ADR 0012), the option's name without its value as `option`, and the
exit code the command chose.

The global options (`--actor`, and `--json` for the failure's form) are taken by cli.py.
"""
from .errors import Fail
from .sanitize import clean

MANY = "many"


class Parsed:
    """A command's arguments as parsed for it, what cli.main hands its handler (and a describe
    of its Activity entry): the positional arguments in order (a tuple) and the options given
    ({name: value} as parse returns them). Not the raw words: only cli.main and Activity read
    those (activity.command)."""

    __slots__ = ("positional", "values")

    def __init__(self, positional, values):
        self.positional = tuple(positional)
        self.values = dict(values)


def parse(args, known=None, *, exit=2, positional=True, prefix="", hide=False):
    """(positional arguments, options). known: option name (without --) -> False for a flag
    (True when given), True for one value, MANY for a value that may repeat (a list of them),
    or a function that checks the one value (true when it is valid). positional=False: a
    positional argument is an unknown option. prefix: put before every message. hide: no
    message repeats an unknown option or a value (a secret's command: one typed there by mistake
    goes nowhere). A failure carries what was parsed before it as `parsed` (a Parsed), for
    Activity."""
    known = known or {}
    found, opts, i = [], {}, 0

    def shown(text):
        return "?" if hide else clean(text, False)[:60]

    def fail(message, name):
        error = "--" + shown(name)
        failure = Fail(prefix + message, exit, error="invalid_argument", option=error)
        failure.parsed = Parsed(found, opts)
        raise failure

    def stray(a):
        error = shown(a)
        failure = Fail(prefix + "unknown option: " + error, exit, error="invalid_argument", option=error)
        failure.parsed = Parsed(found, opts)
        raise failure

    while i < len(args):
        a = args[i]
        i += 1
        if not a.startswith("--"):
            if not positional:
                stray(a)
            found.append(a)
            continue
        name, eq, value = a[2:].partition("=")
        if name not in known:
            fail("unknown option: " + shown(a), name)
        kind = known[name]
        if kind is False:
            if eq:
                fail(f"--{name} takes no value", name)
            opts[name] = True
            continue
        if not eq:
            if i >= len(args):
                fail(f"--{name} needs a value", name)
            value, i = args[i], i + 1
        if callable(kind) and not kind(value):
            fail(f"invalid value for --{name}: " + shown(value), name)
        if kind == MANY:
            opts.setdefault(name, []).append(value)
        elif name in opts:
            fail(f"--{name} given twice", name)
        else:
            opts[name] = value
    return found, opts
