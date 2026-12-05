"""Credentials the Host uses for a VM: its GitHub owners and its Claude token.

owners / set-owners manage the GitHub owners in the VM's registry record, which
the GitHub token service reads. set-claude-token checks a token from `claude
setup-token` and stores it in <CONF>/claude/token-<vm>, which only root and the
Anthropic route's user (agentbox-claude) read; remove-claude-token writes `none`
there. The route reads the file at each request (ADR 0023), so either takes effect
from the VM's next request on, without a restart; the token never enters the VM.

Checking a token: its form (sk-ant-..., only the characters such tokens have),
then one minimal request to Anthropic's Messages API with it. Anthropic
documents no endpoint for checking such OAuth tokens, so the error type of the
answer decides (https://platform.claude.com/docs/en/api/errors): an
authentication, permission or billing error means the token does not work; an
answer, or an error that only comes once the token was accepted (invalid
request, not found, rate limit), means it does; anything else (no answer,
overloaded, an HTML page) proves nothing, and nothing is stored. Only then is
the old token replaced, with one rename that keeps the file's mode and group.
The token never goes onto a command line (curl reads the header from stdin),
into output or into Activity.
"""
import json
import os
import re
import subprocess
import sys

from . import activity, registry, state_files, vm_change
from .commands import declare, json_line
from .errors import die
from .registry import check
from .sanitize import clean
from .footprint import claude_token_file

ROUTE_USER = activity.CLAUDE_USER
OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")     # GitHub's: no leading hyphen
ANTHROPIC = "https://api.anthropic.com/v1/messages"
CHECK_BODY = '{"model":"claude-haiku-5-5","max_tokens":5,"messages":[{"role":"user","content":"hi"}]}'
# what `tr -d '[:space:]'` removes; NUL because a shell variable cannot hold it
WHITESPACE = b" \t\n\r\v\f\0"
# sk-ant-oat01-... from `claude setup-token`: nothing that could end a header line
CLAUDE_TOKEN = re.compile(rb"sk-ant-[A-Za-z0-9_-]{1,500}")
# Anthropic's error types: the token does not work ...
TOKEN_REFUSED = {"authentication_error", "permission_error", "billing_error"}
# ... or it was accepted, and only the request itself or its rate was not
TOKEN_ACCEPTED = {"invalid_request_error", "not_found_error", "rate_limit_error", "request_too_large"}


def owners(args):
    """agentbox owners <vm> [--json]"""
    names = registry.load(args[0] if args else "")["github_owners"]
    if "--json" in args[1:]:
        print(json_line(names))
    else:
        print("".join(o + "\n" for o in names), end="")


def set_owners(args):
    """agentbox set-owners <vm> <owner>... [--json]"""
    ctx = check(args[0] if args else "")
    names = [a for a in args[1:] if a != "--json"]
    for o in names:
        if not OWNER.fullmatch(o):
            die(f"invalid GitHub name: {o}", error="invalid_github_owner", owner=o)
    with vm_change.changing(ctx) as change:
        change.save({**change.before, "github_owners": names})
    if "--json" in args[1:]:
        print(json_line({"vm": ctx, "owners": names}))
    else:
        print(f"{ctx}: GitHub owners set: {' '.join(names)}")


def anthropic_answer(token):
    """Body of Anthropic's answer to a minimal request with this token; empty when
    curl fails, so a broken connection never counts as a valid token."""
    argv = ["curl", "-s", "-m", "20", ANTHROPIC,
            "-H", "@-",                  # the Authorization header, from stdin
            "-H", "anthropic-version: 2023-06-01",
            "-H", "anthropic-beta: oauth-2025-04-20",
            "-H", "content-type: application/json",
            "-d", CHECK_BODY]
    header = b"Authorization: Bearer " + token + b"\n"
    try:
        r = subprocess.run(argv, input=header, stdout=subprocess.PIPE, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return b""
    return r.stdout if r.returncode == 0 else b""


def token_verdict(answer):
    """"valid", "refused" or "unknown" for Anthropic's answer (see the module notes)."""
    try:
        obj = json.loads(answer, strict=False)
    except ValueError:
        return "unknown"
    if not isinstance(obj, dict):
        return "unknown"
    if obj.get("type") == "message":
        return "valid"
    error = obj.get("error")
    kind = error.get("type") if isinstance(error, dict) else None
    if kind in TOKEN_REFUSED:
        return "refused"
    return "valid" if kind in TOKEN_ACCEPTED else "unknown"


def claude_route_ids():
    """(uid, gid) of the Anthropic route's user as root, else (-1, -1): its token and placeholder
    files are owned by it."""
    return state_files.user_ids(ROUTE_USER, "the package creates it")


def _token_file(ctx):
    """The VM's token file, which `agentbox regenerate` creates; dies when it is missing."""
    f = claude_token_file(ctx)
    try:
        os.stat(f)
    except FileNotFoundError:
        die(f"{f} is missing, run agentbox setup first", error="not_set_up", vm=ctx)
    except OSError as e:
        die(f"{f}: {e.strerror}", error="action_failed")
    return f


def _store(f, data):
    """One rename, owner and group the route's user, mode 0400: the route reads the old or the
    new content, never half of it."""
    uid, gid = claude_route_ids()
    with state_files.locked(f):
        state_files.write_atomic(f, data, 0o400, gid, uid)


def set_claude_token(args):
    """agentbox set-claude-token <vm> [--no-prompt] [--json]  (token on stdin)"""
    ctx = check(args[0] if args else "")
    as_json = "--json" in args[1:]
    f = _token_file(ctx)
    if "--no-prompt" not in args[1:]:
        # with --json stdout carries only the result
        print(f"Paste the token from 'claude setup-token' for {ctx}, then Enter and Ctrl+D:",
              file=sys.stderr if as_json else sys.stdout, flush=True)
    # read every line: long tokens often arrive wrapped after copying
    token = sys.stdin.buffer.read().translate(None, WHITESPACE)
    if not token.startswith(b"sk-ant-"):
        die("this does not look like a Claude token (sk-ant-...)", error="invalid_claude_token")
    if token.startswith(b"sk-ant-api"):
        die("this is an API key; the VM needs a token from 'claude setup-token' (sk-ant-oat...)",
            error="invalid_claude_token")
    if not CLAUDE_TOKEN.fullmatch(token):
        die("the token holds unexpected characters or is too long", error="invalid_claude_token")
    # check with Anthropic before storing: the old token stays unless the new one works
    answer = anthropic_answer(token).replace(b"\0", b"").rstrip(b"\n")
    verdict = token_verdict(answer) if answer else "refused"
    if verdict != "valid":
        shown = answer.replace(token, b"[token]")[:200] if answer else b"no answer"
        shown = clean(shown.decode("utf-8", "replace"), False)
        if verdict == "refused":
            die("Anthropic rejects the token: " + shown, error="claude_token_rejected", vm=ctx)
        die("Anthropic answered unexpectedly, token not stored (try again later): " + shown,
            error="anthropic_unavailable", vm=ctx)
    _store(f, token + b"\n")
    length = len(token.decode("utf-8", "surrogateescape"))
    if as_json:
        print(json_line({"vm": ctx, "stored": True, "length": length}))
    else:
        print(f"Token valid and stored ({length} characters). {ctx} uses it from its next request on.")


def remove_claude_token(args):
    """agentbox remove-claude-token <vm> [--json]: the VM's Claude token replaced with `none`, so
    the route refuses its next request; a request already running finishes. Anthropic is not
    asked: the token stays valid there until it expires or is revoked."""
    ctx = check(args[0] if args else "")
    f = _token_file(ctx)
    had = state_files.claude_token_since(ctx) != 0
    if had:
        _store(f, b"none\n")
    if "--json" in args[1:]:
        print(json_line({"vm": ctx, "removed": had}))
    elif had:
        print(f"{ctx}: Claude token removed; the VM's next request is refused. Revoke it with Anthropic "
              "if it should stop working everywhere.")
    else:
        print(f"{ctx}: no Claude token stored")


DECLARATIONS = {
    "owners": declare(owners, "agentbox owners <vm> [--json]", options={"json": False}, read_only=True,
                      help="GitHub owners for App tokens",
                      arguments=("<vm>",)),
    "set-owners": declare(set_owners, "agentbox set-owners <vm> <owner>... [--json]",
                          options={"json": False}, control_room=True, kind="credentials",
                          describe=activity.describe_owners,
                          arguments=("<vm>", "<owner>...")),
    "set-claude-token": declare(set_claude_token, "agentbox set-claude-token <vm> [--no-prompt] [--json]",
                                 options={"no-prompt": False, "json": False}, control_room=True,
                                  kind="credentials", describe=lambda a: activity.said("Set the Claude token"),
                                help=("token from `claude setup-token` (stdin); used from\n"
                                      "the next request on, it never enters the VM"),
                                help_column=57,
                                arguments=("<vm>",)),
    "remove-claude-token": declare(remove_claude_token, "agentbox remove-claude-token <vm> [--json]",
                                   options={"json": False}, control_room=True, kind="credentials",
                                   describe=lambda a: activity.said("Remove the Claude token"),
                                   help="the next request of the VM is refused",
                                   help_column=58,
                                   arguments=("<vm>",)),
}
