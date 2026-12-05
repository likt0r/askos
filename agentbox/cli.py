"""Command dispatch. Each handler module contributes declarations (name -> command facts).

The dispatcher takes the global option --actor before or right after the command
and records every command in Activity (activity.py), except commands declared
read-only or as recording their own entries. Called through sudo by the Control
Room (agentbox-web), it runs only declared Control Room commands and never --force.
"""
import json
import os
import sys

from . import activity, alert_watch, allowlist, container_images, credentials, describe, detection, forbids, generate
from . import github, guest, host_units
from . import images, lifecycle, lists, maintenance, network, options, pairings, paths, recipes, settings, setup, transfer
from . import sign_in_links, ssh_access, ssh_config, version, versions, vms, watch
from .commands import Result
from .errors import Fail

# the Builds' template without its suffix, as systemctl and journalctl take it
_BUILD = host_units.stem(host_units.BUILD)

USAGE = f"""\
Controls the agent VMs on this Host.
  agentbox [--actor TEXT] <command> ...              who causes the command (Activity); else the user;
                                                     also right after <command>
  agentbox status [--json]
  agentbox version [--json]                          the version of this Release (also: agentbox --version)
  agentbox describe [<vm>] [--json]                  VMs for the Control Room: state, agents, System disk,
                                                     Image and Build, connected devices
  agentbox setup [--mode local|network] [--bind A --home-network N] [--web-port P] [--cert-name N] [--owner-user U] [--password-file F|--password-stdin] [--new-password] [--force] [--json]
                                                     set up the Host: Host setup, Control Room password,
                                                     certificate, Host steps (groups, lists, firewall,
                                                     units), service; local: this machine only,
                                                     network: also home network N; without options on a
                                                     Host that is set up, only the Host steps
  agentbox watch                                     (Control Room) events as JSON lines until stdin ends
  agentbox sign-in-link [--json]                     a link that signs a browser in to the Control Room once,
                                                     within 2 minutes, without the password (root and the
                                                     members of libvirt)
  agentbox create <vm> [--image I] [--memory-mib N] [--data-disk-gib N] [--owner O]... [--container-image-cleanup on|off] [--container-image-cleanup-days N] [--copy-allowlist-from VM] [--copy-ssh-keys-from VM] [--json]
                new VM; network and Orca port are picked automatically
  agentbox delete <vm> --confirm <vm> [--delete-data-disk] [--json]
                delete a VM; its Data disk is archived, or deleted with --delete-data-disk
  agentbox set-memory <vm> <mib> [--json]            memory limit (1024 MiB up to the Host's memory); applies
                                                     from the next start, for a running VM after a Restart
  agentbox set-container-image-cleanup <vm> [on|off] [--days N] [--json]
                                                     the VM's Container image cleanup: on or off, and after
                                                     how many days an unused Container image goes (1 to 365);
                                                     whatever state the VM is in
  agentbox env <vm> [--json]                         the VM's VM variables (environment variables for orca
                                                     serve, agents, terminals and shells) and the names of
                                                     its secrets
  agentbox set-env <vm> NAME=VALUE [NAME=VALUE ...] [--replace] [--json]
                add or change VM variables (--replace: these are all of them); names a Safeguard or
                Agent Box reads are refused; applies from the next start, for a running VM after a Restart
  agentbox unset-env <vm> NAME [NAME ...] [--json]   remove VM variables; applies like set-env
  agentbox set-secret <vm> NAME [--no-prompt] [--json]
                add a secret or replace its value, read from stdin (typed without echo on a terminal):
                the VM gets it like a VM variable, the Host never shows or logs it; applies like set-env
  agentbox unset-secret <vm> NAME [--json]           remove a secret; applies like set-env
  agentbox ssh <vm> [--json]                         the VM's SSH access: on or off, its SSH port, the host key's
                                                     fingerprint with a known_hosts line, its SSH keys
  agentbox set-ssh <vm> on|off [--json]              SSH access through the SSH port (2200 + network number, on
                                                     127.0.0.1); off ends every SSH session, the keys stay
  agentbox add-ssh-key <vm> [--name N] [FILE] | --from <vm> | --mine [--yes] [--json]
                add an SSH key (a line of a .pub file) from FILE or stdin; its comment is its name; a
                running VM takes it at once, a paused one when it resumes. --from: a one-time copy of
                another VM's keys; --mine: your own ~/.ssh/*.pub, read with your rights, after you
                confirm (--yes: without asking); keys refused or entered already are named and left out
  agentbox remove-ssh-key <vm> <fingerprint> [--json]
                remove an SSH key (its SHA256 fingerprint, agentbox ssh lists them); it stops working at
                once and every SSH session of the VM ends
  agentbox ssh-config [<vm>...] [--known-hosts] [--json]
                a ~/.ssh/config block per VM with SSH access (ssh <vm>.agentbox), host keys under the
                HostKeyAlias <vm>.agentbox; --known-hosts: their known_hosts lines; for root and libvirt
  agentbox start <vm> [--json]
  agentbox wake <vm> [--json]
  agentbox pause <vm> [--json]
  agentbox restart <vm> [--json]
  agentbox reset <vm> [--no-start] [--json]          fresh System disk from the VM's Image
  agentbox focus <vm|off> [--json]                   pause every other VM
  agentbox pair <vm> [--json]                        show the current Orca Pairing code (starts the VM if needed)
  agentbox pairings <vm> [--json]                    Paired devices (the Observer marked, not removable)
  agentbox unpair <vm> <device> [--json]             remove a single device: Orca does not support it
  agentbox revoke-pairings <vm> --confirm <vm> [--json]
                revoke all pairings (new Orca identity); the Host pairs again as Observer
  agentbox import <vm> <folder> [<target>] [--json]
                copy a folder of the Host into the VM, unpacked, to ~/code/<target> (default: the folder's
                name); of a Git repository .git and the files Git does not ignore; starts the VM if needed
  agentbox logs <vm> [--unit U] [--priority P] [--since T] [--until T] [--boot current|all] [--grep TEXT] [--lines N] [--after-cursor C] [--json]
                the VM's journal
  agentbox set-claude-token <vm> [--no-prompt] [--json]   token from `claude setup-token` (stdin); used from
                                                         the next request on, it never enters the VM
  agentbox remove-claude-token <vm> [--json]              the next request of the VM is refused
  agentbox blocked <vm> [--json]
  agentbox alerts <vm> [--json]
  agentbox allowlist [<vm>|all] [--json]             Allowlist entries (all, a VM's, those for all VMs)
                                                     with time left and use in the last 24 hours
  agentbox allow <vm|all> <domain>|--regex PATTERN [--confirm-pattern] [--for D|--temporary] [--note TEXT] [--force] [--json]
                Allowlist entry for one VM or all, permanent or temporary; strong Signals block a
                destination whatever allows it, so none for one with them, also with --force
                (lift the Signal instead); while they cannot be checked only with --force
                Regex entry: without --confirm-pattern it only shows which hosts of the proxy
                log of the last 7 days it would allow
  agentbox check-regex <list> --regex PATTERN [<host>...] [--scope vm|all] [--json]
                whether the pattern can be an entry of that list,
                                                     which hosts it matches, for the Allowlist the preview
                Every command of the four lists takes --regex PATTERN in place of <domain>: a Regex
                entry, matched with re.fullmatch against the whole host name (ADR 0013)
  agentbox disallow <vm|all> <domain> [--regex PATTERN] [--json]
                remove an Allowlist entry, close open tunnels to it
  agentbox extend <vm|all> <domain> --for D [--regex PATTERN] [--force] [--json]
                extend a temporary one
  agentbox make-permanent <vm|all> <domain> [--regex PATTERN] [--force] [--json]
  agentbox set-note <vm|all> <domain> --note TEXT [--regex PATTERN] [--json]
  agentbox expire-allowlist [--json]                 (timer, every minute) remove expired Allowlist entries
                                                     and expired Forbids
  agentbox forbids [<vm>] [--json]                   Forbids (all, a VM's) with time left and connections
                                                     refused in the last 24 hours
  agentbox forbid <vm> <domain> [--for D|--temporary] [--note TEXT] [--json]
                Forbid for one VM, permanent or temporary: the proxy refuses the domain and its
                subdomains at once (no hold, also in Open web); of a Forbid and an Allowlist entry
                the more specific wins (a longer domain, then one VM's over all VMs', a domain over
                a pattern); takes the place of the VM's own entry of the domain
  agentbox unforbid <vm> <domain> [--json]           remove a Forbid: the domain is held and notified again
  agentbox forbid-extend <vm> <domain> --for D [--json]
                extend a temporary one
  agentbox forbid-make-permanent <vm> <domain> [--json]
  agentbox forbid-set-note <vm> <domain> --note TEXT [--json]
  agentbox open-web <vm> <minutes> [--json]          allow every public domain for a while (Open web)
  agentbox close-web <vm> [--json]
  agentbox mark-seen <vm> [<domain>] [--json]        mark Alerts (all, or one domain's) as seen
  agentbox alert-watch                               (service) pause a VM whose proxy raised an Alert with a
                                                     strong Signal, while alert_action is pause
  agentbox check-domain <domain> [--json]            a domain's Signals with their reasons
  agentbox watchlist [--json]                        the Watchlist kept by hand, state of the HaGeZi lists
  agentbox watch-add <domain>|--regex PATTERN --category C [--source S] [--note TEXT] [--force] [--json]
                Watchlist entry (with subdomains), category exfil, c2, tunnel, paste, phishing,
                blockchain or payload; downgrading a strong one only with --force
  agentbox watch-remove <domain>|--regex PATTERN [--force] [--json]
                remove an entry (strong ones only with --force)
  agentbox watch-set-note <domain>|--regex PATTERN --note TEXT [--json]
  agentbox legitimate [--json]                       Legitimate domains (added and built-in)
  agentbox legitimate-add <domain>|--regex PATTERN [--note TEXT] [--force] [--json]
                no more pattern Signals (except blockchain) and HaGeZi hits for it and its
                subdomains (HaGeZi hits below github.io, githubusercontent.com and
                claudeusercontent.com still count); lifting strong Signals only with --force
  agentbox legitimate-remove <domain>|--regex PATTERN [--json]
                remove an added one (built-in ones stay)
  agentbox legitimate-set-note <domain>|--regex PATTERN --note TEXT [--json]
  agentbox harmless [--json]                         domains with a Harmless mark (no Alerts)
  agentbox mark-harmless <domain> [--regex PATTERN] [--json]
                no more Alerts (blocks stay)
  agentbox unmark-harmless <domain> [--regex PATTERN] [--json]
  agentbox owners <vm> [--json]                      GitHub owners for App tokens
  agentbox set-owners <vm> <owner>... [--json]
  agentbox set-github-app <app-id> [--no-prompt] [--json]   add a GitHub App or replace its private key
                                                     (stdin), checked with GitHub first
  agentbox remove-github-app <app-id> [--json]       the token service no longer uses this App
  agentbox github-app [--json]                       where each App is installed, which VMs need that,
                                                     GitHub owners without an Installation, install links
  agentbox github-tokens <vm> [--since T] [--until T] [--lines N] [--json]
                                                     repositories the VM got tokens for, and refusals
  agentbox observe <vm> [--json]                     pair the Host with Orca in the VM (for agent status)
  agentbox regenerate [--json]                       networks, units, disks and VM definitions from the registry,
                                                     the VMs' ports in the firewalld zone libvirt and, in
                                                     network mode, the firewall rules of the SSH ports
  agentbox maintenance [--json]                      (timer, daily at maintenance_time) the Maintenance window:
                                                     fetch the Feeds, check versions (with auto_update the
                                                     Builds of each Image with an update), the weekly rebuild
                                                     on rebuild_day, then the Reset check, each step after the
                                                     one before and its Builds have finished
  agentbox reset-check [--json]                      the Reset check of the Maintenance window on its own: Reset
                                                     old VMs when idle; with auto_update also VMs whose Image
                                                     has a newer Build
  agentbox cleanup-container-images [--json]         (timer, hourly) in each running VM with the Container
                                                     image cleanup on, remove the Container images no
                                                     container uses that were not used for its days
  agentbox images [--json]                           Images and their Builds, which VM uses which, the versions
                                                     of Orca, Claude Code, codex, opencode, Playwright and
                                                     Fedora in them and what a new Build would bring
  agentbox containerfile <image> [--json]            the Image's Containerfile in the installed Release (what
                                                     its next Build takes), as text
  agentbox build <image>|--all [--reset <vm>]... [--json]
                Build from the installed Release (unit {_BUILD}<image>)
                Update: a Build and, if it succeeds, a Reset of these VMs onto it (sessions in them
                end, the Data disk stays; a failed Build resets nothing)
  agentbox update-now [--reset <vm>]... [--json]    Update now (unit {_BUILD}update): check versions,
                                                     build every Image with an update, then Reset these VMs
  agentbox build-log <image> [<build>] [--after-cursor C] [--lines N] [--json]
                                                     log of a Build (the running or newest one)
  agentbox recipe-pack <directory>                     pack a Recipe as a reproducible tar on stdout (binary)
  agentbox recipe-set <name> [--json]                  create or replace the Recipe from the tar on stdin
  agentbox recipes [--json]                            every Recipe, its versions, use and current Build
  agentbox recipe-show <name> [--version V] [--file PATH] [--json]
                                                     list a Recipe's members, or show one UTF-8 text file
  agentbox recipe-versions <name> [--json]             kept Recipe versions, newest first, with their file diffs
  agentbox recipe-restore <name> <version> [--json]    save a kept version as the current Recipe
  agentbox recipe-remove <name> [--json]               remove a Recipe and its versions; its Builds stay
  agentbox set-image <vm> <image> [--build B] [--json]
                a VM's Image, pinned to an earlier Build or not; applies from the next Reset
  agentbox build-run <image>|all                     (unit {_BUILD}) run a Build
  agentbox fetch-versions [--json]                   (Maintenance window, as agentbox-feeds) ask npm, GitHub,
                                                     quay.io and fedoraproject.org for the versions and digests
                                                     available, and download a new build VM image
  agentbox check-versions [--json]                   (Maintenance window, then as root) check and take over the answers,
                                                     pull and pin the digests of fedora-bootc and
                                                     bootc-image-builder, check and keep the build VM image,
                                                     package updates of the current Builds; with auto_update
                                                     then an Update of the Images with an update; everything
                                                     again: systemctl start {host_units.VERSIONS}
  agentbox settings [--json]                         Settings (defaults, what applies only later)
  agentbox set-settings KEY=VALUE... [--json]        change Settings (VALUE default: the default); all or
                                                     nothing, dependent timers and units are generated
  agentbox activity [--kind K[,K]] [--vm VM] [--since T] [--until T] [--search TEXT] [--lines N] [--json]
                Activity: sign-ins, actions, Allowlist changes, Alerts,
                                                     GitHub tokens, pairing, Builds, automatic Resets, Settings

With --json, a failure also goes to stderr as one JSON object:
  {{"error": "<code>", "message": "<text>", "params": {{...}}}}"""

MODULES = (lifecycle, version, describe, setup, watch, alert_watch, vms, pairings, transfer, guest, credentials, network,
           allowlist, forbids, detection, lists, generate, settings, github, images, recipes, versions, activity, maintenance,
           container_images, ssh_access, ssh_config, sign_in_links)
DECLARATIONS = {name: declaration for module in MODULES for name, declaration in module.DECLARATIONS.items()}


# The Control Room's backend (web/agentbox-web) runs agentbox through sudo as this user. Its
# sudoers rule (rpm/agentbox-web.sudoers) lets the first argument be only one of these commands;
# agentbox itself limits what it runs, which holds also should sudo's matching be got around.
CONTROL_ROOM_USER = "agentbox-web"
GLOBAL_OPTIONS = {"actor": True}
# The commands the backend runs, and no others (tests/test_control_room_sudo.py checks that it
# calls exactly these). Never --force: what lifts strong Signals, stores an Allowlist entry while the
# Watchlist cannot be read or replaces a Host setup is the CLI's at the Host (ADR 0009).
def control_room_commands():
    """The commands declared for the Control Room."""
    return frozenset(name for name, declaration in DECLARATIONS.items() if declaration.control_room)


def check_control_room(cmd, args):
    """Called through sudo by the Control Room (SUDO_USER, which sudo sets itself, not its
    caller): only its commands, never --force, and of a command that limits them only the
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
    positional, values = options.parse(args[declaration.option_offset:], {**declaration.options, "json": False},
                                       exit=declaration.option_exit, positional=declaration.positional,
                                       allow_unknown=declaration.allow_unknown, hide=declaration.hide_arguments)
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
    command's result, or for stderr before its failure (cli.main)."""

    def __init__(self, as_json):
        self.as_json = as_json
        self.lines = []

    def __call__(self, line):
        self.lines.append(line)
        if not self.as_json:
            print(line, flush=True)

    def message(self):
        """The lines as one text, None without any (as the commands' "message" has it)."""
        return "\n".join(self.lines) if self.lines else None

    def unsaid(self):
        """With --json, what text mode would have printed, on stderr: a failure after progress
        still shows how far the command got (before the failure's line, which the Control
        Room reads as the last JSON line of stderr)."""
        if self.as_json and self.lines:
            print("\n".join(self.lines), file=sys.stderr, flush=True)


def show(result, as_json, say=None):
    """Print a handler's Result: with --json its data as one line of JSON (with say, a dict
    that gets the said lines as "message"), else its text."""
    if not isinstance(result, Result):
        raise TypeError(f"a handler returns a Result or None, not {type(result).__name__}")
    if as_json:
        data = result.data
        if say is not None:
            if not isinstance(data, dict) or "message" in data:
                raise TypeError("the result of a command that says its progress is a dict without \"message\"")
            data = {**data, "message": say.message()}
        print(json.dumps(data, ensure_ascii=False))
        return
    text = result.text(result.data) if callable(result.text) else result.text
    if text is None:
        return
    for line in [text] if isinstance(text, str) else text:
        print(line)


def check_arity(declaration, args, positional):
    """The number of positional arguments, those before option_offset included, against the
    declared arguments: another number is "usage: <usage>" with the command's option exit."""
    if declaration.arguments is None:
        return
    least, most = declaration.arity
    given = len(args[:declaration.option_offset]) + len(positional)
    if given < least or (most is not None and given > most):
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
        # which its sudoers rule pins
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
                                               {**declaration.options, "json": False},
                                               exit=declaration.option_exit, prefix=prefix,
                                               positional=declaration.positional,
                                               allow_unknown=declaration.allow_unknown,
                                               hide=declaration.hide_arguments)
            try:
                check_arity(declaration, args, positional)
            except Fail as failure:
                failure.parsed = options.Parsed(args, positional, values)
                raise
            return options.Parsed(args, positional, values)

        # A handler returns its Result, which is printed here, or None when it printed itself.
        # Text or JSON as the command's arguments say (--json, as parsed for it).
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
                if result is None:
                    raise TypeError(f"{cmd} reports progress, so it returns its result, not None")
            else:
                result = declaration.handler(parsed)
            if result is not None:
                show(result, result_json, say)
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
        print(json.dumps({"error": f.error, "message": message, "params": f.params}, default=str),
              file=sys.stderr)
    elif f.raw:
        if f.message:
            sys.stderr.write(f.message if f.message.endswith("\n") else f.message + "\n")
    else:
        print(f"agentbox: {f.message}", file=sys.stderr)
