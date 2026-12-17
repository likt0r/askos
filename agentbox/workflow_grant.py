"""The Workflow grant: for a few minutes, the GitHub tokens one VM gets for one repository may
change its GitHub Actions workflows (ADR 0027).

Only the owner sets it, on the Host (allow-workflows, here or through the Control Room);
nothing in the VM can. It is one file per VM, <CONF>/github/workflows-<vm>.conf (owner root,
group agentbox-gh, mode 0640), written with one rename:

  UNTIL=<epoch seconds>
  REPO=<owner>/<repo>

The token service (github-app/agentbox-gh-tokend) reads it at each request, like app.conf, and
asks GitHub for `workflows: write` beside the usual permissions only while UNTIL lies ahead,
at most MAX_MINUTES from now, and only for exactly that repository. A grant that ran out stays
until the next allow-workflows or end-workflows replaces or removes it; nobody reads it any
more. A broken or missing file is no grant.

A token GitHub issued during the grant is valid for its full hour: ending the grant early or
its running out only stops new tokens with workflows.
"""
import os
import re
import time

from . import activity, registry, state_files, times
from .commands import declare, outcome
from .errors import die
from .footprint import workflow_grant_file

DEFAULT_MINUTES, MAX_MINUTES = 5, 60
SERVICE_GROUP = "agentbox-gh"       # the token service; it reads the file (rpm/agentbox.sysusers)
# what the token service accepts as a request (agentbox-gh-tokend's REPO_RE), with an owner as GitHub
# names one (credentials.OWNER: no leading hyphen, so the argument never looks like an option)
REPOSITORY = re.compile(r"([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})")
LINE = re.compile(rb"(UNTIL|REPO)=(.*)")


def parse(data, now=None):
    """{"repository", "until"} of a grant file's content while it lasts (until in epoch seconds,
    ahead of now and at most MAX_MINUTES away), else None. The token service reads the file
    with the same rules."""
    now = time.time() if now is None else now
    fields = {}
    for line in state_files.lines(data):
        m = LINE.fullmatch(line.strip())
        if m:
            fields.setdefault(m.group(1).decode(), m.group(2).strip().decode("ascii", "replace"))
    until, repo = fields.get("UNTIL", ""), fields.get("REPO", "")
    if not re.fullmatch(r"[0-9]{1,12}", until) or not REPOSITORY.fullmatch(repo):
        return None
    if not now < int(until) <= now + MAX_MINUTES * 60:
        return None
    return {"repository": repo, "until": int(until)}


def current(name, now=None):
    """The VM's Workflow grant while it lasts ({"repository", "until"}), else None."""
    try:
        with open(workflow_grant_file(name), "rb") as f:
            data = f.read(4096)
    except OSError:
        return None
    return parse(data, now)


def described(name, now=None):
    """The grant for describe and the Control Room: repository and until (UTC, ISO 8601), or None."""
    grant = current(name, now)
    return grant and {"repository": grant["repository"], "until": times.iso(grant["until"])}


def _minutes(given):
    arg = given[2] if len(given) > 2 else str(DEFAULT_MINUTES)
    minutes = int(arg) if re.fullmatch(r"[0-9]{1,9}", arg) else 0
    if not 1 <= minutes <= MAX_MINUTES:
        die(f"minutes must be from 1 to {MAX_MINUTES}", error="invalid_workflow_minutes", value=arg, longest=MAX_MINUTES)
    return minutes


def allow_workflows(parsed):
    """agentbox allow-workflows <vm> <owner>/<repo> [<minutes>] [--json]: for that many minutes
    (default 5, at most 60) the VM's tokens for this repository may change its workflows."""
    given = parsed.positional
    rec = registry.load(registry.check(given[0]))
    name = rec["name"]
    m = REPOSITORY.fullmatch(given[1])
    if not m:
        die("the repository must be <owner>/<repo>", error="invalid_repository", value=given[1])
    if m.group(1).lower() not in {o.lower() for o in rec["github_owners"]}:
        die(f"{m.group(1)} is not a GitHub owner of the VM {name} (agentbox set-owners)",
            error="owner_not_allowed", vm=name, owner=m.group(1))
    minutes = _minutes(given)
    gid = state_files.group_id(SERVICE_GROUP, "the package creates it")
    until = int(time.time()) + minutes * 60
    path = workflow_grant_file(name)
    if not os.path.isdir(os.path.dirname(path)):
        die(f"{os.path.dirname(path)} is missing (the package creates it)", error="action_failed",
            path=os.path.dirname(path))
    state_files.write_atomic(path, b"UNTIL=%d\nREPO=%s\n" % (until, given[1].encode()), 0o640, gid)
    return outcome(f"{name}: tokens for {given[1]} may change workflows until "
                   f"{time.strftime('%H:%M', time.localtime(until))} (agentbox end-workflows {name} ends it now)",
                   vm=name, repository=given[1], minutes=minutes, until=times.iso(until))


def end_workflows(parsed):
    """agentbox end-workflows <vm> [--json]: new tokens no longer get workflows."""
    name = registry.check(parsed.positional[0])
    path = workflow_grant_file(name)
    was = current(name) is not None
    state_files.remove(path, path=path)
    return outcome(f"{name}: Workflow grant ended" if was else f"{name}: no Workflow grant was running",
                   vm=name, ended=was)


def _describe_allow(a):
    given = a.positional
    repo = given[1] if len(given) > 1 and REPOSITORY.fullmatch(given[1]) else None
    minutes = given[2] if len(given) > 2 else str(DEFAULT_MINUTES)
    minutes = minutes if re.fullmatch(r"[0-9]{1,6}", minutes) else None
    return activity.said(f"Allow workflow changes in {repo or '?'} for {minutes or '?'} minutes",
                         repository=repo, minutes=minutes)


DECLARATIONS = {
    "allow-workflows": declare(allow_workflows, "agentbox allow-workflows <vm> <owner>/<repo> [<minutes>] [--json]",
                               options={"json": False}, control_room=True, kind="credentials",
                               describe=_describe_allow,
                               help=("\n"
                                     "for some minutes (default 5, at most 60) the VM's GitHub\n"
                                     "tokens for this repository may change its workflows"),
                               arguments=("<vm>", "<owner>/<repo>", "[<minutes>]")),
    "end-workflows": declare(end_workflows, "agentbox end-workflows <vm> [--json]", options={"json": False},
                             control_room=True, kind="credentials",
                             describe=lambda a: activity.said("End the Workflow grant"),
                             help="end the Workflow grant now",
                             arguments=("<vm>",)),
}
