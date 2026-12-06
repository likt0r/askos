"""A command's declaration: its handler, arguments, access and Activity behavior, and the
result a handler returns for the dispatcher (cli.main) to print."""
import json
import re
import unicodedata
from dataclasses import dataclass, field

# kept as \\u escapes, by the categories sanitize.clean drops: what UTF-8 cannot encode (Cs,
# a lone surrogate a VM's answer may carry, which would end the command on writing), controls
# (Cc, C1 among them), format characters that hide or reorder text (Cf: bidi and directional
# marks, zero-width characters, tag characters), and the line and paragraph separators (Zl,
# Zp). They only occur inside JSON strings, so the line stays valid JSON with the same values.
_ESCAPED_CATEGORIES = ("Cc", "Cs", "Cf", "Zl", "Zp")
_NON_ASCII = re.compile("[^\x00-\x7f]")


def _escaped(match):
    c = match.group()
    if unicodedata.category(c) not in _ESCAPED_CATEGORIES:
        return c
    n = ord(c)
    if n > 0xFFFF:                       # beyond the BMP: JSON writes it as a surrogate pair
        n -= 0x10000
        return f"\\u{0xD800 + (n >> 10):04x}\\u{0xDC00 + (n & 0x3FF):04x}"
    return f"\\u{n:04x}"


def json_line(value, **kw):
    """value as the one line of JSON a command prints (its --json result, a watch event, a
    failure on stderr): every command encodes it this way, non-ASCII text as UTF-8, not as
    \\u escapes, but for the characters above. kw as json.dumps takes them (default=str). Files
    keep their own encoding."""
    return _NON_ASCII.sub(_escaped, json.dumps(value, ensure_ascii=False, **kw))


@dataclass(frozen=True)
class Result:
    """What a command's handler returns; cli.main prints it, with --json `data` as one JSON
    line, else `text`. data: the value, or a function of no arguments that gives it, called
    only with --json (what only the JSON shows is read only for it: a VM's state after a
    start). text: a str, lines (any iterable of str), a function of `data` (as given) that
    gives either, or None for nothing. A text function runs only in text mode, to its end: a
    warning it prints on stderr after its lines belongs to the text (images, build-log).
    failure: a Fail for a command that prints its result and still fails (revoke-pairings,
    reset-check): after the result, cli.main reports it as any failure (stderr, its exit and
    error code) and Activity records the command as failed (reset-check records its own
    entries instead). warning: a line cli.main prints on stderr after the result, in text and
    with --json (logs: its output truncated). Only a stream (Declaration.stream) returns None
    instead: it printed itself."""
    data: object
    text: object = None
    failure: object = None
    warning: str = None


def outcome(message, **fields):
    """The Result of a command that says what it did (or found already done) in one message:
    with --json an object of these fields with the message last, else the message."""
    return Result({**fields, "message": message}, message)


def arity(arguments):
    """(least, most) positional arguments of a declaration's `arguments`, written as in its
    usage: "<vm>" one, "[<target>]" one or none, "<owner>..." one or more, "[<vm>...]" (or
    "[NAME ...]") any number; most is None for no limit. Optional ones follow the required ones,
    and only the last one repeats; anything else is a mistake in the declaration (ValueError)."""
    least, most, optional = 0, 0, False
    for i, name in enumerate(arguments):
        inner = name.replace(" ...", "...")
        many = inner.endswith("...")
        inner = inner.removesuffix("...")
        bracketed = inner.startswith("[") and inner.endswith("]")
        if bracketed:
            inner = inner[1:-1]
            many = many or inner.endswith("...")
            inner = inner.removesuffix("...")
        if not inner or any(c in inner for c in "[] ") or inner.endswith("...") or inner.lstrip("<").startswith("-"):
            raise ValueError(f"not an argument: {name!r}")
        if many and i != len(arguments) - 1:
            raise ValueError(f"only the last argument repeats: {name!r}")
        if bracketed:
            optional = True
        elif optional:
            raise ValueError(f"a required argument after an optional one: {name!r}")
        else:
            least += 1
        most = None if many or most is None else most + 1
    return least, most


def variants(arguments):
    """A declaration's `arguments` as {option: arguments}: the arguments with that option
    ("--regex"), and under None those without any of them; plain arguments are the one variant."""
    return arguments if isinstance(arguments, dict) else {None: arguments}


def _checked_arguments(arguments, options):
    """arguments as declared (a tuple, or variants: a dict), checked when the module is imported."""
    if not isinstance(arguments, dict):
        arguments = tuple(arguments)
        arity(arguments)
        return arguments
    checked = {}
    for option, names in arguments.items():
        if option is not None and not (option.startswith("--") and option[2:] in options):
            raise ValueError(f"arguments are chosen by a declared option, not {option!r}")
        checked[option] = tuple(names)
        arity(checked[option])
    if len(checked) < 2:
        raise ValueError("variants are two or more")
    return checked


# where a command's help text starts in `agentbox help` (cli.USAGE): beside the usage line, or on
# the lines below it
BESIDE, BELOW = 53, 16


@dataclass(frozen=True)
class Declaration:
    handler: object
    usage: str
    options: dict = field(default_factory=dict)
    needs_root: bool = True
    control_room: bool = False
    # what the Control Room may pass beyond the command's VM or other words: the options it may
    # give (None: every declared one) and how many positional arguments at most (None: any)
    control_room_options: tuple = None
    control_room_positional: int = None
    read_only: bool = False
    own_entries: bool = False
    kind: str = "action"
    describe: object = None
    option_exit: int = 2
    prefix: object = ""
    positional: bool = True
    option_offset: int = 0
    # no message repeats an unknown option or a value (a secret's commands)
    hide_arguments: bool = False
    # the positional arguments as the usage writes them (arity), counting those before
    # option_offset; the dispatcher refuses another number with "usage: <usage>". Where an
    # option changes them, variants: {"--regex": ("<vm|all>",), None: ("<vm|all>", "<domain>")},
    # the arguments with that option and (None) without any of the options named; the options
    # exclude each other
    arguments: object = ()
    # the handler reports progress: it is called as handler(parsed, say) (cli.Say)
    says: bool = False
    # with says, the said lines are the "message" of the JSON result; False: the JSON result is
    # the data alone, and the said lines go out with --json only before a failure (the version
    # check's record, which has no message)
    said_in_json: bool = True
    # a true stream: the handler prints its output itself as it goes and returns None (watch and
    # alert-watch until a signal, build-run into its unit's journal, recipe-pack a binary tar);
    # every other handler returns its Result. cli.main refuses either the other way (TypeError)
    stream: bool = False
    # what the command does, for `agentbox help` (help_lines)
    help: str = ""
    help_column: int = None

    def arity(self, values):
        """(least, most) positional arguments (most None for no limit) with the options given
        (values as parsed); None when they choose more than one variant, or none declared."""
        found = variants(self.arguments)
        chosen = [option for option in found if option is not None and option[2:] in values]
        if len(chosen) > 1 or (chosen[0] if chosen else None) not in found:
            return None
        return arity(found[chosen[0] if chosen else None])

    def help_lines(self):
        """The command in `agentbox help`: its usage, then its help. The help's first line goes
        beside the usage at help_column (default BESIDE; at least three spaces after it), the
        others below at help_column; a help that starts with a newline starts below the usage,
        by default at BELOW. Spaces at the start of a line indent it further."""
        head = "  " + self.usage
        if not self.help:
            return [head]
        first, *rest = self.help.split("\n")
        column = self.help_column or (BESIDE if first else BELOW)
        if first:
            head += " " * max(column - len(head), 3) + first
        return [head, *(" " * column + line for line in rest)]


def declare(handler, usage, *, options=None, needs_root=True, control_room=False, control_room_options=None,
            control_room_positional=None, read_only=False, own_entries=False, kind="action", describe=None,
            option_exit=2, prefix="", positional=True, option_offset=0,
            hide_arguments=False, arguments=(), says=False, said_in_json=True, stream=False, help="",
            help_column=None):
    """Keep all command facts beside its handler; usage and help are its part of `agentbox help`."""
    options = options or {}
    arguments = _checked_arguments(arguments, options)     # a mistake fails when the module is imported
    if not said_in_json and not says:
        raise ValueError("said_in_json is about what a command says: it needs says=True")
    if stream and says:
        raise ValueError("a stream prints itself: it has no say")
    if control_room_positional is not None:
        most = [arity(names)[1] for names in variants(arguments).values()]
        if None not in most and control_room_positional >= max(most):
            raise ValueError("control_room_positional limits nothing the arguments do not")
    return Declaration(handler, usage, options, needs_root, control_room, control_room_options,
                       control_room_positional, read_only, own_entries, kind, describe, option_exit, prefix,
                       positional, option_offset, hide_arguments, arguments, says, said_in_json, stream,
                       help, help_column)
