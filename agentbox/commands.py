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
    line, else `text`. text: a str, lines (any iterable of str), a function of `data` that
    gives either, or None for nothing. A handler that returns None printed itself (a stream)."""
    data: object
    text: object = None


def arity(arguments):
    """(least, most) positional arguments of a declaration's `arguments`, written as in its
    usage: "<vm>" one, "[<target>]" one or none, "<owner>..." one or more, "[<vm>...]" any
    number; most is None for no limit. Optional ones follow the required ones, and only the
    last one repeats; anything else is a mistake in the declaration (ValueError)."""
    least, most, optional = 0, 0, False
    for i, name in enumerate(arguments):
        inner = name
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
    allow_unknown: bool = False
    option_offset: int = 0
    # no message repeats an unknown option or a value (a secret's commands)
    hide_arguments: bool = False
    # the positional arguments as the usage writes them (arity), counting those before
    # option_offset; the dispatcher refuses another number with "usage: <usage>". None: the
    # handler checks them itself
    arguments: tuple = None
    # the handler reports progress: it is called as handler(parsed, say) (cli.Say)
    says: bool = False
    # what the command does, for `agentbox help` (help_lines)
    help: str = ""
    help_column: int = None

    @property
    def arity(self):
        """(least, most) positional arguments, most None for no limit; None when undeclared."""
        return None if self.arguments is None else arity(self.arguments)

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
            option_exit=2, prefix="", positional=True, allow_unknown=False, option_offset=0,
            hide_arguments=False, arguments=None, says=False, help="", help_column=None):
    """Keep all command facts beside its handler; usage and help are its part of `agentbox help`."""
    if arguments is not None:
        arguments = tuple(arguments)
        arity(arguments)             # a mistake in them fails here, when the module is imported
    return Declaration(handler, usage, options or {}, needs_root, control_room, control_room_options,
                       control_room_positional, read_only, own_entries, kind, describe, option_exit, prefix,
                       positional, allow_unknown, option_offset, hide_arguments, arguments, says, help,
                       help_column)
