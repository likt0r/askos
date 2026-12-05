"""The hand-maintained Watchlist and the Legitimate domains: records on the Host
(ADR 0009).

Storage. Two root-owned files that the classifier (agentbox-suspicious, which the
proxy loads) reads directly and re-reads whenever they change; for the Signals a
broken file leaves its last good state in effect there. A Watchlist that cannot be
read (the record broken, also in a single entry, or missing) makes the proxy let nothing
through, Allowlist entries included, whatever state it holds (ADR 0021); the commands here and `open-web` refuse then with UNREADABLE and the reason
(`watchlist` shows it in place of the entries), except that watch-add --force creates a
missing record (which lets the proxy pass connections again, so the Control Room cannot):

    <CONF>/watchlist.json   {"entries": [{"domain": "webhook.site", "category": "exfil",
                              "source": "Shai-Hulud 1 (09/2025)", "note": "",
                              "added": 1793700000, "added_by": "bewr"}]}
    <CONF>/legitimate.json  {"entries": [{"domain": "pnpm.io", "note": "",
                              "added": 1793700000, "added_by": "bewr"}]}

An entry covers its domain and every subdomain; there is at most one per domain.
category is one of the classifier's CATEGORIES and becomes the Signal of a hit;
source names the incident or report behind an entry. Only agentbox writes these
files.

A Regex entry (ADR 0013, patterns.py) has a pattern, "regex", in place of the domain,
given with --regex PATTERN; a domain and a pattern of the same text are two entries.
Watchlist patterns skip the breadth check (a broad one only raises false Alerts). A
regex Legitimate domain lifts only weak Signals: which strong ones a pattern would
lift cannot be checked, so it needs no --force and takes none. The Release's records
(proxy/watchlist.json and proxy/legitimate.json in the repository, added_by "release") only fill
a new Host (agentbox setup, hoststeps.seed_lists); later changes to them do not reach it. A
missing record of the Legitimate domains reads as empty, which only adds Signals; the first
legitimate-add creates it.

Built in. The classifier's GENUINE domains (registries and vendors) are
Legitimate domains in code: they are listed as built in, cannot be removed, and
adding one changes nothing.

Strong Signals. A destination with strong Signals is blocked whatever allows it, an
Allowlist entry or Open web (ADR 0021); lifting the Signal is the only way to let it
through. So removing a Watchlist entry of a strong category, lowering an entry to a weak
one, and adding a Legitimate domain that would lift strong Signals (its own, or Feed
entries at or below it) need --force, which the Control Room never passes. The Feeds are
stored as fetched (Legitimate domains lift their hits only when
the classifier classifies), so the check sees every entry, also those a Legitimate
domain of the Host lifts now and the new one would keep lifted once that one goes. So
does an addition that cannot be checked: any without the threat-intelligence list. A
Legitimate domain never lifts the blockchain pattern, so that pattern needs no such
check.
"""
import os
import time

from . import activity, classifier, entry_store, list_records, options, paths, patterns, proxy_log, settings
from .commands import declare, json_line
from .allowlist import MAX_NOTE
from .detection import domain_arg, feed_line
from .errors import Fail, die
from .network import done
from .sanitize import clean

MAX_SOURCE = list_records.MAX_TEXT
# the files, the fields of an entry besides domain or regex, and its checks (list_records.py)
WATCHLIST = {"title": "Watchlist", "file": list_records.WATCHLIST,
             "fields": list_records.WATCH_FIELDS, "problem": list_records.watch_problem}
LEGITIMATE = {"title": "Legitimate domains", "file": list_records.LEGITIMATE,
              "fields": list_records.LEGITIMATE_FIELDS, "problem": list_records.legitimate_problem}
# what an unreadable Watchlist means (the Control Room answers watchlist_unreadable): the proxy's
# reason for what it then blocks, and that this is everything
UNREADABLE = f"{proxy_log.WATCHLIST_UNREADABLE}, the proxy lets nothing through"
# and an unreadable record of the Legitimate domains (legitimate_unreadable); the classifier
# then counts only the built-in ones, which only adds Signals
LEGITIMATE_UNREADABLE = "Legitimate domains unreadable"


class Unreadable(Fail):
    """The Watchlist cannot be read; ends a command with UNREADABLE and why. error: the code,
    watchlist_unreadable, or watchlist_recreate_force_required where --force would create it
    again (which lets the proxy pass connections again)."""

    def __init__(self, why, error="watchlist_unreadable"):
        super().__init__(f"{UNREADABLE}: {why}", error=error)
        self.why = why


def record_file(kind):
    return os.path.join(paths.CONF, kind["file"])


def categories():
    return classifier.constants()["categories"]


def genuine():
    return set(classifier.constants()["genuine"])


# --- arguments -------------------------------------------------------------------

def _target(positional, opts):
    """The entry asked for (entry_store.target): a domain name, not an address, or --regex."""
    return entry_store.target(positional, opts, domain_arg)


def _category(value):
    if value not in categories():
        die(f"--category must be one of {', '.join(categories())}", error="invalid_category",
            category=clean(str(value), False)[:20])
    return value


# --- storage ---------------------------------------------------------------------

def _valid(kind, entries, path):
    """The entries; ends the command at a broken or duplicate one. Such a record is
    unreadable for the classifier as well: for the Watchlist the proxy lets nothing
    through, for the Legitimate domains it counts only the built-in ones."""
    def broken(why):
        if kind is WATCHLIST:
            raise Unreadable(f"{path}: {why}")
        die(f"{LEGITIMATE_UNREADABLE}: {path}: {why}", error="legitimate_unreadable")

    return entry_store.valid(entries, kind["problem"], broken, list_records.printable)


def _entry(kind, domain, now, added_by, category="", source="", note="", ref=None):
    """A new entry of the domain, or of ref, ("domain", domain) or ("regex", pattern)."""
    ref = ref or ("domain", domain)
    e = {"category": category, "source": source, "note": note, "added": now, "added_by": added_by}
    return {ref[0]: ref[1], **{k: e[k] for k in kind["fields"]}}


def _sorted(entries):
    """Domains first, then Regex entries, each by their value."""
    return sorted(entries, key=patterns.key)


def _load(kind, create=False):
    """The record's entries as stored, [] while there is none. Ends the command when the
    record cannot be read. For the Watchlist that, and a missing record, is what the
    classifier calls unreadable (watchlist_unreadable): the proxy lets nothing through then,
    and the message says so. Only a command that creates the record (create, watch-add) goes
    on without one. The reasons are the classifier's (list_records)."""
    path = record_file(kind)
    try:
        with open(path, encoding="utf-8") as f:
            return list_records.entries(f.read())
    except FileNotFoundError:
        if kind is WATCHLIST and not create:
            raise Unreadable(f"{path} missing")
        return []
    except OSError as e:
        why = f"{path}: {e.strerror}"
    except ValueError as e:
        why = f"{path}: {'not valid JSON' if isinstance(e, UnicodeDecodeError) else e}"
    if kind is WATCHLIST:
        raise Unreadable(why)
    die(f"{LEGITIMATE_UNREADABLE}: {why}", error="legitimate_unreadable")


def read(kind, create=False):
    """The entries of the record (none while a record of the Legitimate domains, or with
    create the Watchlist, does not exist)."""
    return _valid(kind, _load(kind, create), record_file(kind))


def _refused(kind, e):
    """Why the rules refuse a stored Regex entry, else None (patterns.refused; the Watchlist
    does without the breadth check)."""
    return patterns.refused(e, broad=kind is not WATCHLIST)


def refused_watchlist(entries):
    """Why the Watchlist counts as unreadable for a Regex entry the rules refuse, as the
    classifier says it (its _watchlist_record), else None: it raises no Signal, so the proxy
    lets nothing through until it is removed."""
    why = next((w for w in (_refused(WATCHLIST, e) for e in entries) if w), None)
    return why and f"{record_file(WATCHLIST)}: {why}; the proxy lets nothing through until it is removed " \
                   f"(agentbox watch-remove --regex)"


def readable_watchlist():
    """Ends the command while the proxy lets nothing through for an unreadable Watchlist
    (agentbox open-web), also for a broken entry or a Regex entry the rules refuse."""
    why = refused_watchlist(read(WATCHLIST))
    if why:
        raise Unreadable(why)


def changing(kind, create=False):
    """Read-modify-write of a record under its lock (entry_store.changing). The list may be
    changed in place; it is written (readable by the proxy's and the Feeds' users) when it
    changed. With create a missing Watchlist starts empty (watch-add)."""
    return entry_store.changing(record_file(kind), lambda: read(kind, create),
                                lambda entries: entry_store.write(record_file(kind), entries, _sorted), _sorted)


def find(entries, ref):
    """The entry of ref, ("domain", domain) or ("regex", pattern), else None."""
    return entry_store.find(entries, ref)


# --- the Watchlist ------------------------------------------------------------------

def _shown(e):
    """A Watchlist entry as the commands show it: domain and regex (one of them null), strong,
    and refused (why the rules refuse a stored pattern, else null)."""
    return {**patterns.both(e), "strong": categories()[e["category"]], "refused": _refused(WATCHLIST, e)}


def watchlist(args):
    """agentbox watchlist [--json]: the hand-maintained Watchlist and the state of the
    Feeds (when each was last fetched, entries, the last error). While the Watchlist
    cannot be read, why (unreadable) in place of its entries; the Feeds still show. A Regex
    entry the rules refuse is listed (refused) and makes it unreadable, as for the proxy,
    until it is removed."""
    _, opts = options.parse(args)
    try:
        stored = read(WATCHLIST)
        entries, unreadable = [_shown(e) for e in _sorted(stored)], refused_watchlist(stored)
    except Unreadable as e:
        entries, unreadable = [], e.why
    feeds = classifier.feeds()
    conf = settings.load()
    result = {"entries": entries, "unreadable": unreadable, "feeds": feeds,
              "feed_interval_hours": conf["feed_interval_hours"], "young_domain_days": conf["young_domain_days"]}
    if "json" in opts:
        print(json_line(result))
        return
    if unreadable:
        print(f"{UNREADABLE}: {unreadable}")
    for e in entries:
        what = e["domain"] or "regex " + clean(e["regex"], False)
        print(f"{what:<32} {e['category']:<11} {'[refused] ' if e['refused'] else ''}{e['source']}".rstrip())
    print(feed_line(result["feeds"]))


def watch_add(args):
    """agentbox watch-add <domain>|--regex PATTERN --category C [--source S] [--note N] [--force]
    [--json]: a new Watchlist entry, or an existing one changed (lowering a strong category to a
    weak one only with --force). On a Host without a Watchlist it creates the record, which lets the proxy pass connections again: only with
    --force, so the Control Room can never recreate a deleted Watchlist. A pattern needs
    no breadth check here."""
    positional, opts = options.parse(args)
    ref = _target(positional, opts)
    if ref[0] == "regex":
        patterns.checked(ref[1], broad=False)
    if "category" not in opts:
        die("watch-add needs --category", error="invalid_argument", option="--category")
    category = _category(opts["category"])
    source = entry_store.text(opts.get("source"), "source", MAX_SOURCE)
    note = entry_store.text(opts.get("note"), "note", MAX_NOTE)
    strong = categories()
    with changing(WATCHLIST, create=True) as entries:
        path = record_file(WATCHLIST)
        if "force" not in opts and not os.path.exists(path):
            raise Unreadable(f"{path} is missing; agentbox watch-add with --force on the Host creates it again "
                             f"and so lets the proxy pass connections again. Creating it again only with --force",
                             error="watchlist_recreate_force_required")
        e = find(entries, ref)
        if e is None:
            e = _entry(WATCHLIST, None, int(time.time()), activity.actor(), category=category,
                       source=source or "", note=note or "", ref=ref)
            entries.append(e)
            message = f"{entry_store.label(ref)} on the Watchlist ({category})"
        else:
            if strong[e["category"]] and not strong[category] and "force" not in opts:
                die(f"{entry_store.label(ref)} is on the Watchlist as {e['category']}, a strong Signal. "
                    f"Downgrading to {category} only with --force", error="force_required", **entry_store.param(ref),
                    category=e["category"])
            before = dict(e)
            e["category"] = category
            if source is not None:
                e["source"] = source
            if note is not None:
                e["note"] = note
            if e == before:
                activity.unchanged()
                message = f"{entry_store.label(ref)} is on the Watchlist like this already ({category})"
            else:
                message = f"{entry_store.label(ref)} changed on the Watchlist ({category})"
    done("json" in opts, message, **_shown(e))


def watch_remove(args):
    """agentbox watch-remove <domain>|--regex PATTERN [--force] [--json]: the Watchlist entry
    goes; one of a strong category only with --force"""
    positional, opts = options.parse(args)
    ref = _target(positional, opts)
    with changing(WATCHLIST) as entries:
        e = find(entries, ref)
        if e is not None:
            if categories()[e["category"]] and "force" not in opts:
                die(f"{entry_store.label(ref)} is on the Watchlist as {e['category']}, a strong Signal. "
                    f"Removing it only with --force", error="force_required", **entry_store.param(ref),
                    category=e["category"])
            entries.remove(e)
    if e is None:
        activity.unchanged()
        done("json" in opts, f"{entry_store.label(ref)} is not on the Watchlist", **entry_store.given(ref), removed=False)
        return
    done("json" in opts, f"{entry_store.label(ref)} removed from the Watchlist", **entry_store.given(ref), removed=True)


def watch_set_note(args):
    """agentbox watch-set-note <domain>|--regex PATTERN --note TEXT [--json]: the entry's note
    (empty to clear it)"""
    positional, opts = options.parse(args)
    ref = _target(positional, opts)
    if "note" not in opts:
        die("watch-set-note needs --note TEXT", error="invalid_argument", option="--note")
    note = entry_store.text(opts["note"], "note", MAX_NOTE)
    with changing(WATCHLIST) as entries:
        e = find(entries, ref)
        if e is None:
            die(f"{entry_store.label(ref)} is not on the Watchlist", error="watchlist_entry_not_found", **entry_store.param(ref))
        e["note"] = note
    done("json" in opts, f"Note on {entry_store.label(ref)} saved", **_shown(e))


# --- the Legitimate domains ---------------------------------------------------------

def legitimate(args):
    """agentbox legitimate [--json]: the Legitimate domains, the Host's and the built-in ones"""
    _, opts = options.parse(args)
    own = read(LEGITIMATE)
    builtin = genuine()
    rows = [{**patterns.both(e), "builtin": False, "refused": _refused(LEGITIMATE, e)} for e in own
            if e.get("domain") not in builtin]
    rows += [{"domain": d, "regex": None, "note": "", "added": None, "added_by": None, "builtin": True,
              "refused": None} for d in builtin]
    rows.sort(key=lambda e: (e["domain"] is None, e["domain"] or e["regex"]))
    if "json" in opts:
        print(json_line(rows))
        return
    for r in rows:
        what = r["domain"] or "regex " + clean(r["regex"], False)
        said = "built-in" if r["builtin"] else (f"[{r['refused']}; it lifts nothing] " if r["refused"] else "") + r["note"]
        print(f"{what:<32} {said}".rstrip())


def _refuse_lifts(domain):
    """Ends the command when making the domain legitimate would lift strong Signals (the
    classifier's --lifts), or when that cannot be checked without the threat-intelligence list."""
    rep = classifier.lifts(domain)
    why = []
    if rep["signals"]:
        why.append(", ".join(rep["signals"]))
    if rep["feed_entries"]:
        why.append("threat-intelligence list: " + ", ".join(rep["feed_entries"]))
    if why:
        die(f"{domain} has strong Signals ({'; '.join(why)}). Legitimate only with --force",
            error="force_required", domain=domain)
    if not rep["feed_present"]:
        die(f"{domain}: cannot be checked without the threat-intelligence list (not fetched yet). "
            f"Legitimate only with --force", error="force_required", domain=domain)


def legitimate_add(args):
    """agentbox legitimate-add <domain>|--regex PATTERN [--note N] [--force] [--json]: a new
    Legitimate domain (with its subdomains); one that would lift strong Signals only with
    --force. A pattern lifts only weak Signals, so it needs no --force and takes none."""
    positional, opts = options.parse(args)
    ref = _target(positional, opts)
    note = entry_store.text(opts.get("note"), "note", MAX_NOTE)
    if ref[0] == "regex":
        if "force" in opts:
            die("--force does not apply to a regex Legitimate domain: it lifts no strong Signals",
                error="invalid_argument", option="--force")
        patterns.checked(ref[1])
    elif ref[1] in genuine():
        activity.unchanged()
        done("json" in opts, f"{ref[1]} is built in and legitimate already", **entry_store.given(ref), builtin=True)
        return
    with changing(LEGITIMATE) as entries:
        e = find(entries, ref)
        if e is None:
            # under the lock: an entry removed in the meantime is checked like a new one
            if "force" not in opts and ref[0] == "domain":
                _refuse_lifts(ref[1])
            e = _entry(LEGITIMATE, None, int(time.time()), activity.actor(), note=note or "", ref=ref)
            entries.append(e)
            message = f"{entry_store.label(ref)} added as a Legitimate domain"
        else:
            if note is None or note == e["note"]:
                activity.unchanged()
            else:
                e["note"] = note
            message = f"{entry_store.label(ref)} is legitimate already"
    done("json" in opts, message, **patterns.both(e), builtin=False)


def legitimate_remove(args):
    """agentbox legitimate-remove <domain>|--regex PATTERN [--json]: the Host's entry goes;
    built-in domains stay (a Host's leftover entry for one goes)"""
    positional, opts = options.parse(args)
    ref = _target(positional, opts)
    builtin = ref[0] == "domain" and ref[1] in genuine()
    with changing(LEGITIMATE) as entries:
        e = find(entries, ref)
        if e is not None:
            entries.remove(e)
    if builtin:
        # a record of the Host for a built-in domain (the list a new Host started with brought
        # claudeusercontent.com) can go; the domain stays built in
        if e is None:
            die(f"{ref[1]} is built in and stays legitimate", error="builtin_entry", domain=ref[1])
        done("json" in opts, f"{ref[1]}: the Host's entry is removed, the domain stays built in and legitimate",
             **entry_store.given(ref), removed=True)
        return
    if e is None:
        activity.unchanged()
        done("json" in opts, f"{entry_store.label(ref)} is not an added Legitimate domain", **entry_store.given(ref), removed=False)
        return
    done("json" in opts, f"{entry_store.label(ref)} no longer legitimate", **entry_store.given(ref), removed=True)


def legitimate_set_note(args):
    """agentbox legitimate-set-note <domain>|--regex PATTERN --note TEXT [--json]"""
    positional, opts = options.parse(args)
    ref = _target(positional, opts)
    if "note" not in opts:
        die("legitimate-set-note needs --note TEXT", error="invalid_argument", option="--note")
    note = entry_store.text(opts["note"], "note", MAX_NOTE)
    if ref[0] == "domain" and ref[1] in genuine():
        die(f"{ref[1]} is built in and stays legitimate", error="builtin_entry", domain=ref[1])
    with changing(LEGITIMATE) as entries:
        e = find(entries, ref)
        if e is None:
            die(f"{entry_store.label(ref)} is not an added Legitimate domain", error="legitimate_domain_not_found",
                **entry_store.param(ref))
        e["note"] = note
    done("json" in opts, f"Note on {entry_store.label(ref)} saved", **patterns.both(e), builtin=False)


DECLARATIONS = {
    "watchlist": declare(watchlist, "agentbox watchlist [--json]", options={"json": False}, read_only=True,
                          control_room=True, option_exit=1,
                         help="the Watchlist kept by hand, state of the HaGeZi lists"),
    "watch-add": declare(watch_add, "agentbox watch-add <domain>|--regex PATTERN --category C [--source S] [--note TEXT] [--force] [--json]",
                         options={"regex": True, "category": True, "source": True, "note": True,
                                  "force": False, "json": False}, option_exit=1, control_room=True,
                         describe=activity.describe_watch_add,
                         help=("\n"
                               "Watchlist entry (with subdomains), category exfil, c2, tunnel, paste, phishing,\n"
                               "blockchain or payload; downgrading a strong one only with --force"),
                         arguments={"--regex": (), None: ("<domain>",)}),
    "watch-remove": declare(watch_remove, "agentbox watch-remove <domain>|--regex PATTERN [--force] [--json]",
                            options={"regex": True, "force": False, "json": False}, option_exit=1,
                            control_room=True, describe=activity.describe_domain("Watchlist: remove {}", force=True),
                            help=("\n"
                                  "remove an entry (strong ones only with --force)"),
                            arguments={"--regex": (), None: ("<domain>",)}),
    "watch-set-note": declare(watch_set_note, "agentbox watch-set-note <domain>|--regex PATTERN --note TEXT [--json]",
                              options={"regex": True, "note": True, "json": False}, option_exit=1,
                              control_room=True, describe=activity.describe_domain("Watchlist: note on {}"),
                              arguments={"--regex": (), None: ("<domain>",)}),
    "legitimate": declare(legitimate, "agentbox legitimate [--json]", options={"json": False}, read_only=True,
                          control_room=True, option_exit=1,
                          help="Legitimate domains (added and built-in)"),
    "legitimate-add": declare(legitimate_add, "agentbox legitimate-add <domain>|--regex PATTERN [--note TEXT] [--force] [--json]",
                              options={"regex": True, "note": True, "force": False, "json": False},
                              option_exit=1, control_room=True,
                              describe=activity.describe_domain("Add the Legitimate domain {}", force=True),
                              help=("\n"
                                    "no more pattern Signals (except blockchain) and HaGeZi hits for it and its\n"
                                    "subdomains (HaGeZi hits below github.io, githubusercontent.com and\n"
                                    "claudeusercontent.com still count); lifting strong Signals only with --force"),
                              arguments={"--regex": (), None: ("<domain>",)}),
    "legitimate-remove": declare(legitimate_remove, "agentbox legitimate-remove <domain>|--regex PATTERN [--json]",
                                 options={"regex": True, "json": False}, option_exit=1, control_room=True,
                                 describe=activity.describe_domain("Remove the Legitimate domain {}"),
                                 help=("\n"
                                       "remove an added one (built-in ones stay)"),
                                 arguments={"--regex": (), None: ("<domain>",)}),
    "legitimate-set-note": declare(legitimate_set_note, "agentbox legitimate-set-note <domain>|--regex PATTERN --note TEXT [--json]",
                                   options={"regex": True, "note": True, "json": False}, option_exit=1,
                                   control_room=True, describe=activity.describe_domain("Note on the Legitimate domain {}"),
                                   arguments={"--regex": (), None: ("<domain>",)}),
}
