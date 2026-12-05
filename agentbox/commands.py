"""A command's declaration: its handler, arguments, access and Activity behavior, and the
result a handler returns for the dispatcher (cli.main) to print."""
import json
import re
from dataclasses import dataclass, field

# kept as \\u escapes: what UTF-8 cannot encode (a lone surrogate, which a VM's answer may carry
# and would end the command on writing), and what can steer a terminal or hide text (C1
# controls, the line and paragraph separators, bidirectional and directional marks). They only
# occur inside JSON strings, so the line stays valid JSON with the same values.
_ESCAPED = re.compile("[\ud800-\udfff\x80-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]")


def json_line(value, **kw):
    """value as the one line of JSON a command prints (its --json result, a watch event, a
    failure on stderr): every command encodes it this way, non-ASCII text as UTF-8, not as
    \\u escapes, but for what _ESCAPED names. kw as json.dumps takes them (default=str). Files
    keep their own encoding."""
    return _ESCAPED.sub(lambda m: f"\\u{ord(m.group()):04x}", json.dumps(value, ensure_ascii=False, **kw))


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

    @property
    def arity(self):
        """(least, most) positional arguments, most None for no limit; None when undeclared."""
        return None if self.arguments is None else arity(self.arguments)


def declare(handler, usage, *, options=None, needs_root=True, control_room=False, control_room_options=None,
            control_room_positional=None, read_only=False, own_entries=False, kind="action", describe=None,
            option_exit=2, prefix="", positional=True, allow_unknown=False, option_offset=0,
            hide_arguments=False, arguments=None, says=False):
    """Keep all command facts beside its handler; usage is also the operator reference."""
    if arguments is not None:
        arguments = tuple(arguments)
        arity(arguments)             # a mistake in them fails here, when the module is imported
    return Declaration(handler, usage, options or {}, needs_root, control_room, control_room_options,
                       control_room_positional, read_only, own_entries, kind, describe, option_exit, prefix,
                       positional, allow_unknown, option_offset, hide_arguments, arguments, says)
