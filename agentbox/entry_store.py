"""The storage the Allowlist (allowlist.py), the Forbids (forbids.py), and the Watchlist and the
Legitimate domains (lists.py) share: records of entries that each name a domain or, as a Regex entry (ADR 0013,
patterns.py), a pattern, with fields of their own besides.

An entry asked for is a ref, ("domain", domain) or ("regex", pattern). A record is the file
{"entries": [...]}, written sorted and readable by the proxy's user; its format, the entry
checks and their texts are list_records.py's,
which the proxy and the classifier import as well. Each
list keeps its own commands, files and rules: what tells its entries apart, its own
checks, how a broken record is reported, its order.
"""
import contextlib
import json

from . import list_records, patterns, state_files
from .errors import die
from .sanitize import clean


# --- arguments ---------------------------------------------------------------------

def target(positional, opts, domain):
    """The entry asked for: ("domain", d) from the first positional argument, checked by
    domain (a function that ends the command at an invalid one), or ("regex", pattern) from
    --regex in its place, taken as given (a new one is checked by the caller with
    patterns.checked, so an entry the rules no longer accept can still be removed)."""
    if "regex" in opts:
        if positional:
            die("--regex takes the place of the domain; too many arguments: " + clean(positional[0], False)[:60],
                error="invalid_argument")
        return "regex", opts["regex"]
    d = domain(positional[0] if positional else "")
    if len(positional) > 1:
        die("too many arguments: " + clean(positional[1], False)[:60], error="invalid_argument")
    return "domain", d


def text(value, name, limit):
    """--note or --source: one line of at most limit printable characters, stripped (None when
    not given); else the command ends with invalid_<name>."""
    if value is None:
        return None
    t = value.strip()
    if len(t) > limit or not t.isprintable():
        die(f"--{name}: at most {limit} printable characters on one line", error=f"invalid_{name}",
            option=f"--{name}")
    return t


def label(ref):
    """An entry for people: the domain, or "pattern <regex>"."""
    return f"pattern {ref[1]}" if ref[0] == "regex" else ref[1]


param = list_records.param


def given(ref):
    """The entry asked for as a result's fields: domain and regex, the other null."""
    return patterns.both(param(ref))


# --- records -------------------------------------------------------------------------

def valid(entries, check, broken, shown, key=patterns.key, twice=None):
    """The entries; at the first broken one (check(e) says why) or one whose key(e) came
    before (twice(e) says so) broken(why) ends the command, why "broken entry (...)" or the
    text of twice (list_records.checked). Without twice that is "<domain or pattern> listed
    twice", the value shown by shown(text, limit) at most as long as a host name: a
    hand-edited pattern may hold control characters."""
    twice = twice or (lambda e: f"{shown(patterns.value(e), list_records.MAX_HOST)} listed twice")
    try:
        return list_records.checked(entries, check, key, twice)
    except ValueError as e:
        broken(str(e))


def write(path, entries, order):
    """The record at path with the entries in order(entries) (readable by the proxy's user)."""
    state_files.write_json(path, {"entries": order(entries)}, ensure_ascii=False)


@contextlib.contextmanager
def changing(path, read, write, order):
    """Read-modify-write of a record under its lock: read() gives the entries, they may be
    changed in place, and write(entries) writes them when they changed (compared in
    order(entries))."""
    with state_files.locked(path):
        entries = read()
        before = json.dumps(order(entries), sort_keys=True)
        yield entries
        if json.dumps(order(entries), sort_keys=True) != before:
            write(entries)


def find(entries, ref, **fields):
    """The entry of ref, ("domain", domain) or ("regex", pattern), with these values of
    fields (an Allowlist entry's scope), else None."""
    return next((e for e in entries if patterns.key(e) == tuple(ref)
                 and all(e[k] == v for k, v in fields.items())), None)
