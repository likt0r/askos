"""Command dispatch. Each handler module contributes declarations (name -> command facts).

The dispatcher takes the global option --actor before or right after the command
and records every command in Activity (activity.py), except commands declared
read-only or as recording their own entries. Run by the command helper for the Control
Room (agentbox-web), it runs only declared Control Room commands and never --force.
"""
import os
import sys

from . import activity, alert_watch, allowlist, container_images, credentials, describe, detection, forbids, generate
from . import github, guest
from . import images, lifecycle, lists, maintenance, network, options, pairings, paths, recipes, settings, setup, transfer
from . import sign_in_links, ssh_access, ssh_config, version, versions, vms, watch, workflow_grant
from .commands import Result, json_line
from .errors import Fail

# `agentbox help`: what a call without a known command prints. Each command's part is its
# declaration's (Declaration.help_lines); the header, the order of the commands and the footer are here.
HEADER = """\
Controls the agent VMs on this Host.
  agentbox [--actor TEXT] <command> ...              who causes the command (Activity); else the user;
                                                     also right after <command>"""
ORDER = (
    "status", "version", "describe", "setup", "watch", "sign-in-link", "create", "delete", "set-memory",
    "set-container-image-cleanup", "set-hold-time", "unset-hold-time", "env", "set-env", "unset-env", "set-secret", "unset-secret", "ssh",
    "set-ssh", "add-ssh-key", "remove-ssh-key", "ssh-config", "start", "wake", "pause", "restart", "reset",
    "focus", "pair", "pairings", "unpair", "revoke-pairings", "import", "logs", "set-claude-token",
    "remove-claude-token", "blocked", "alerts", "allowlist", "allow", "check-regex", "disallow", "extend",
    "make-permanent", "set-note", "expire-allowlist", "forbids", "forbid", "unforbid", "forbid-extend",
    "forbid-make-permanent", "forbid-set-note", "open-web", "close-web", "mark-seen", "alert-watch",
    "check-domain", "watchlist", "watch-add", "watch-remove", "watch-set-note", "legitimate",
    "legitimate-add", "legitimate-remove", "legitimate-set-note", "harmless", "mark-harmless",
    "unmark-harmless", "owners", "set-owners", "set-github-app", "remove-github-app", "github-app",
    "github-tokens", "allow-workflows", "end-workflows", "observe", "regenerate", "maintenance", "reset-check",
    "cleanup-container-images", "images", "containerfile", "build", "update-now", "build-log", "recipe-pack", "recipe-set", "recipes",
    "recipe-show", "recipe-versions", "recipe-restore", "recipe-remove", "set-image", "build-run",
    "fetch-versions", "check-versions", "settings", "set-settings", "activity",
)
FOOTER = """\
With --json, a failure also goes to stderr as one JSON object:
  {"error": "<code>", "message": "<text>", "params": {...}}"""

MODULES = (lifecycle, version, describe, setup, watch, alert_watch, vms, pairings, transfer, guest, credentials, network,
           allowlist, forbids, detection, lists, generate, settings, github, images, recipes, versions, activity, maintenance,
           container_images, ssh_access, ssh_config, sign_in_links, workflow_grant)
DECLARATIONS = {name: declaration for module in MODULES for name, declaration in module.DECLARATIONS.items()}
USAGE = "\n".join([HEADER, *(line for name in ORDER for line in DECLARATIONS[name].help_lines()), "", FOOTER])


# The Control Room's backend (web/agentbox-web) runs as this user and runs agentbox through the
# command helper (command_helper.py, ADR 0029), which names it in SUDO_USER. The helper lets the
# first argument be only one of these commands, from a list of its own; agentbox itself limits what
# it runs, which holds also should the helper's check be got around.
CONTROL_ROOM_USER = "agentbox-web"
GLOBAL_OPTIONS = {"actor": True}
# The commands the backend runs, and no others (tests/test_control_room_commands.py checks that it
# calls exactly these, and that the helper's list holds them). Never --force: what lifts strong
# Signals, stores an Allowlist entry while the Watchlist cannot be read or replaces a Host setup is
# the CLI's at the Host (ADR 0009).
def control_room_commands():
    """The commands declared for the Control Room."""
    return frozenset(name for name, declaration in DECLARATIONS.items() if declaration.control_room)


def check_control_room(cmd, args):
    """Run by the command helper for the Control Room (SUDO_USER, which the helper sets itself,
    not its caller): only its commands, never --force, and of a command that limits them only the
    options and positional arguments it declares for the Control Room (add-ssh-key: the key
    on stdin, never a file or the Host user's ~/.ssh). Before anything runs, nothing recorded."""
    if os.environ.get("SUDO_USER") != CONTROL_ROOM_USER:
        return
    if cmd not in control_room_commands():
        raise Fail(f"{cmd} is not for the Control Room: only the CLI at the Host runs it",
                   error="control_room_refused", command=cmd)
    if any(a == "--force" or a.startswith("--force=") for a in args):
        raise Fail("--force is not for the Control Room: only the CLI at the Host passes it",
                   error="control_room_refused", command=cmd, option="--force")
    declaration = DECLARATIONS[cmd]
    allowed, most = declaration.control_room_options, declaration.control_room_positional
    if allowed is None and most is None:
        return
    # the arguments as the command reads them; arguments it refuses fail here as they would there
    positional, values = options.parse(args[declaration.option_offset:], declaration.options,
                                       exit=declaration.option_exit, positional=declaration.positional,
                                       hide=declaration.hide_arguments)
    for name in values:
        if allowed is not None and name != "json" and name not in allowed:
            raise Fail(f"{cmd} --{name} is not for the Control Room: only the CLI at the Host passes it",
                       error="control_room_refused", command=cmd, option=f"--{name}")
    if most is not None and len(positional) > most:
        raise Fail(f"{cmd} takes at most {most} argument{'s' if most != 1 else ''} from the Control Room: what "
                   "else it would read on the Host is only for the CLI at the Host", error="control_room_refused",
                   command=cmd)


def wants_json(args, known=None):
    """--json is among the arguments, and not as the value of a declared valued option."""
    known = known or {}
    value = False
    for a in args:
        if value:
            value = False
        elif a == "--json":
            return True
        elif a.startswith("--") and a[2:].partition("=")[0] in known \
                and known[a[2:].partition("=")[0]] is not False and "=" not in a:
            value = True
    return False


class Say:
    """say(line) for a command that reports progress (Declaration.says): in text mode each
    line is printed at once; with --json the lines are collected, for the "message" of the
    command's result (unless declared said_in_json=False), or for stderr before its failure
    (cli.main). say.warn(line): a line text mode prints at once on stderr (a failure the
    command goes on after, reset-check); with --json it is kept for stderr before a failure
    only, no part of the message: a command whose JSON should carry it puts it there itself
    (reset-check, in each VM's message)."""

    def __init__(self, as_json):
        self.as_json = as_json
        self.lines = []
        self.printed = []           # what text mode prints, warnings among it, in order

    def __call__(self, line):
        self.lines.append(line)
        self.printed.append(line)
        if not self.as_json:
            print(line, flush=True)

    def warn(self, line):
        self.printed.append(line)
        if not self.as_json:
            print(line, file=sys.stderr, flush=True)

    def message(self):
        """The said lines as one text, None without any (as the commands' "message" has it)."""
        return "\n".join(self.lines) if self.lines else None

    def unsaid(self):
        """With --json, what text mode would have printed, on stderr: a failure after progress
        still shows how far the command got (before the failure's line, which the Control
        Room reads as the last JSON line of stderr)."""
        if self.as_json and self.printed:
            print("\n".join(self.printed), file=sys.stderr, flush=True)


def show(result, as_json, say=None):
    """Print a handler's Result: with --json its data as one line of JSON (with say, a dict
    that gets the said lines as "message"), else its text; then its warning on stderr. Its
    failure is cli.main's."""
    if not isinstance(result, Result):
        raise TypeError(f"a handler returns a Result, not {type(result).__name__}")
    if result.failure is not None and not isinstance(result.failure, Fail):
        raise TypeError(f"a Result's failure is a Fail, not {type(result.failure).__name__}")
    if as_json:
        data = result.data() if callable(result.data) else result.data
        if say is not None:
            if not isinstance(data, dict) or "message" in data:
                raise TypeError("the result of a command that says its progress is a dict without \"message\"")
            data = {**data, "message": say.message()}
        print(json_line(data))
    else:
        text = result.text(result.data) if callable(result.text) else result.text
        for line in [] if text is None else [text] if isinstance(text, str) else text:
            print(line)
    if result.warning is not None:
        print(result.warning, file=sys.stderr)


def check_arity(declaration, positional, values):
    """The number of positional arguments, those before option_offset included, against the
    declared arguments (of the variant the options given choose): another number, or options
    that choose more than one variant, is "usage: <usage>" with the command's option exit."""
    found = declaration.arity(values)
    given = len(positional)
    if found is None or given < found[0] or (found[1] is not None and given > found[1]):
        raise Fail(f"usage: {declaration.usage}", declaration.option_exit, error="invalid_argument")


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = wants_json(args, GLOBAL_OPTIONS)
    say = None
    try:
        actor, args = activity.take_actor(args)
        as_json = wants_json(args, GLOBAL_OPTIONS)
        cmd = args.pop(0) if args else "status"
        if cmd == "--version":
            cmd = "version"
        if cmd not in DECLARATIONS:
            print(USAGE, file=sys.stderr)
            return 1
        declaration = DECLARATIONS[cmd]
        as_json = wants_json(args, {**declaration.options, **GLOBAL_OPTIONS})
        # --actor also right after the command: the Control Room passes the command first,
        # which the command helper's list pins
        after, args = activity.take_actor(args)
        if after is not None:
            if actor is not None:
                raise Fail("--actor given twice", 2, error="invalid_argument", option="--actor")
            actor, as_json = after, wants_json(args, {**declaration.options, **GLOBAL_OPTIONS})
        check_control_room(cmd, args)
        # Commands declared with needs_root require root; AGENTBOX_ROOT (tests) redirects
        # their paths under /etc/agentbox and /var/lib/agentbox.
        if os.geteuid() != 0 and declaration.needs_root and not paths.ROOT:
            raise Fail(f"{cmd} needs root: sudo agentbox {' '.join([cmd, *args])}", error="sudo_failed",
                       command=cmd)
        # the actor (--actor, else the user) of every Activity entry of this call
        activity.set_actor(actor)
        # A checkout's CLI would write units and the like naming the files under /usr,
        # which need not be there or be its own (paths.py)
        if not paths.INSTALLED and not paths.ROOT and not declaration.read_only:
            raise Fail(f"{cmd}: this agentbox is not installed ({paths.CODE}) and does not change the Host, "
                       "its units would name files that need not exist here; use the installed one: "
                       f"sudo agentbox {' '.join([cmd, *args])}", error="action_failed", command=cmd)
        def parse_command():
            prefix = declaration.prefix(args) if callable(declaration.prefix) else declaration.prefix
            positional, values = options.parse(args[declaration.option_offset:],
                                               declaration.options,
                                               exit=declaration.option_exit, prefix=prefix,
                                               positional=declaration.positional,
                                               hide=declaration.hide_arguments)
            # the arguments before option_offset are positional ones too (logs <vm> ...)
            positional = [*args[:declaration.option_offset], *positional]
            try:
                check_arity(declaration, positional, values)
            except Fail as failure:
                failure.parsed = options.Parsed(positional, values)
                raise
            return options.Parsed(positional, values)

        # A handler returns its Result, which is printed here, as text or JSON as the command's
        # arguments say (--json, as parsed for it); a stream prints itself and returns None.
        with activity.command(cmd, args, declaration, parse_command) as parsed:
            result_json = "json" in parsed.values
            if declaration.says:
                say = Say(result_json)
                try:
                    result = declaration.handler(parsed, say)
                except (Fail, KeyboardInterrupt):
                    raise
                except BaseException:
                    # an unexpected error after progress: what was said goes out before it
                    say.unsaid()
                    raise
            else:
                result = declaration.handler(parsed)
            if declaration.stream:
                if result is not None:
                    raise TypeError(f"{cmd} is a stream: it prints itself and returns None, "
                                    f"not {type(result).__name__}")
            elif result is None:
                if say is not None:
                    say.unsaid()                # what was said goes out before the error
                raise TypeError(f"{cmd} returns its result, not None: only a stream prints itself")
            else:
                try:
                    show(result, result_json, say if declaration.said_in_json else None)
                except (Fail, KeyboardInterrupt):
                    raise
                except BaseException:
                    # an unexpected error while the result is read or printed (its data read
                    # only for --json): what was said goes out before it
                    if say is not None:
                        say.unsaid()
                    raise
                if result.failure is not None:
                    # printed with the result: what was said is not shown again
                    say = None
                    raise result.failure
        return 0
    except Fail as f:
        sys.stdout.flush()
        if say is not None:
            say.unsaid()
        report(f, as_json)
        return f.exit
    except KeyboardInterrupt:
        if say is not None:
            say.unsaid()
        return 130
    finally:
        # journal entries left out because no known writer wrote them: how many, once
        warning = activity.untrusted_warning()
        if warning:
            print(f"agentbox: {warning}", file=sys.stderr)


def report(f, as_json):
    """A failure on stderr. Text: "agentbox: <message>", or another program's own error
    output unchanged (raw). With --json instead one line {"error": <code>, "message":
    <text>, "params": {...}}, which the Control Room reads (docs/control-room-api.md); a raw
    message there without the "agentbox: " of lines it passes on (create)."""
    if as_json:
        message = "\n".join(line.removeprefix("agentbox: ") for line in f.message.strip().splitlines()) \
            if f.raw else f.message
        print(json_line({"error": f.error, "message": message, "params": f.params}, default=str),
              file=sys.stderr)
    elif f.raw:
        if f.message:
            sys.stderr.write(f.message if f.message.endswith("\n") else f.message + "\n")
    else:
        print(f"agentbox: {f.message}", file=sys.stderr)
