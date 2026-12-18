"""agentbox setup: set a Host up (ADR 0009).

Writes the Host setup, sets the Control Room password, creates the certificate if there
is none, does the Host steps (hoststeps.py) and starts the Control Room.

  agentbox setup [--mode local] [--web-port N] [--cert-name NAME] [--owner-user USER]
                 [--password-file FILE | --password-stdin] [--new-password] [--force] [--json]
  agentbox setup --mode network --bind ADDRESS --home-network CIDR [...]
  agentbox setup [--json]            on a Host set up already: the Host steps only

Local-only (the default): the Control Room, the Orca ports and the SSH ports are reachable
only from the Host itself, and the Own table has no rule for any other network. Network
mode: they are also reachable from the named home network, and only from it: the Own table
accepts that network on each recorded or noted setup's Control Room port, the Orca and the
SSH ports, and rejects everything else on them (generate.py). The Host firewall is told to
match, and about the VM bridges' ports, by the Adapter (host_firewall.py).

The owner user (--owner-user, else the user who ran sudo) is stored in the Host setup: they
go into the group libvirt. It has to be a person's account, and setup refuses to run through
sudo for a service or system user, should another sudo rule let one run it. Builds need
nothing of theirs: Orca comes from its GitHub release (#113), and an /etc/agentbox/build.conf
an earlier setup wrote is no longer read.

The password never goes onto a command line: it comes from a file, from stdin, or is asked
for at a terminal (twice); one that is there already stays, also with --force, which replaces
the Host setup only: a new one is set with --new-password, with the source or the prompt as
on a first run, and a password source without it is refused on a Host that has one. Without
--force an existing Host setup is left alone, so running
setup twice cannot change how the Host is exposed: without options setup then does the Host
steps for the Host setup there is (after an update, or to finish a run that stopped; with
--new-password it sets a new password besides), and with any other option it refuses.
Activity records a new password, never its value. The VM registry, an existing certificate and
the GitHub App are never touched, nor are the Settings but for build_vm on a Host without KVM or
16 GiB of memory, and only while none is stored (hoststeps.build_vms); with --force the Orca and
SSH ports of existing VMs and the firewall rules follow the new mode.

The steps run in a fixed order (ARCHITECTURE.md, "Setting a Host up"); each changes
only what differs, so a second run changes nothing. One that fails stops setup with a message
naming it; every file is replaced whole, and the Host setup is written only after the steps
before it succeeded.
"""
import os
import re
import subprocess
import sys
import tempfile
from getpass import getpass

from . import footprint, generate, host_firewall, host_units, hoststeps, hostsetup, paths, programs, state_files
from .commands import Result, declare
from .errors import Fail, die

MIN_PASSWORD = 16
WEB_GROUP = "agentbox-web"
CONTROL_ROOM_PENDING = "control-room"      # a new Host setup the Control Room has not restarted onto

NETWORK_OPTIONS = {"--bind": "bind", "--home-network": "home_network"}


def _usage(message, **params):
    die(message, 2, error="invalid_argument", **params)


def _parse(args):
    values = args.values
    opts = {"mode": values.get("mode", hostsetup.LOCAL), "web_port": values.get("web-port"),
            "cert_name": values.get("cert-name"), "owner_user": values.get("owner-user"),
            "password": ("file", values["password-file"]) if "password-file" in values else
                        ("stdin", None) if "password-stdin" in values else None,
            "new_password": values.get("new-password", False),
            "force": values.get("force", False),
            "bind": values.get("bind"), "home_network": values.get("home-network"),
            "given": ["--" + name for name in values if name != "json"]}
    if opts["web_port"] is not None:
        if not opts["web_port"].isdigit():
            _usage(f"--web-port: not a port number: {opts['web_port']!r}", option="--web-port")
        opts["web_port"] = int(opts["web_port"])
    if opts["mode"] not in (hostsetup.LOCAL, hostsetup.NETWORK):
        _usage("--mode: local or network", option="--mode")
    given = [o for o, k in NETWORK_OPTIONS.items() if opts[k] is not None]
    if opts["mode"] == hostsetup.LOCAL and given:
        _usage(f"{', '.join(given)} exist only in Network mode (--mode network)", options=given)
    missing = [o for o, k in NETWORK_OPTIONS.items() if opts[k] is None]
    if opts["mode"] == hostsetup.NETWORK and missing:
        _usage(f"Network mode needs: {', '.join(missing)}", options=missing)
    return opts


def _password(source):
    """The password from its source; asked for twice at a terminal, never echoed."""
    kind, where = source or (None, None)
    if kind == "file":
        try:
            with open(where, encoding="utf-8") as f:
                pw = f.readline()
        except (OSError, UnicodeDecodeError) as e:
            die(f"{where}: {getattr(e, 'strerror', None) or e}", error="action_failed", path=where)
    elif kind == "stdin":
        pw = sys.stdin.readline()
    else:
        if not sys.stdin.isatty():
            die("no terminal: give the password with --password-file or --password-stdin", error="invalid_argument")
        pw = getpass(f"Password for the Control Room (at least {MIN_PASSWORD} characters): ")
        if getpass("Repeat: ") != pw:
            die("the passwords do not match", error="invalid_argument")
        return _check_password(pw)
    return _check_password(pw.rstrip("\n"))


def _check_password(pw):
    if len(pw) < MIN_PASSWORD:
        die(f"the password needs at least {MIN_PASSWORD} characters", error="invalid_argument", minimum=MIN_PASSWORD)
    return pw


def _hash(pw):
    """The scrypt hash the Control Room checks; computed by the backend itself so both agree."""
    try:
        r = subprocess.run([sys.executable, "-I", paths.WEB_BACKEND, "--hash-password"], input=pw + "\n",
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        die(f"{paths.WEB_BACKEND}: {e}", error="action_failed")
    if r.returncode != 0 or not r.stdout.strip():
        die("the password could not be hashed: " + (r.stderr.strip()[-200:] or f"exit {r.returncode}"),
            error="action_failed")
    return r.stdout.strip()


def _web_gid():
    """Group of the Control Room's files (root only; tests run as a normal user)."""
    return state_files.group_id(WEB_GROUP, "the package creates it")


def _certificate(setup, gid):
    """Create the certificate unless one exists; True if created. An existing one is never replaced."""
    cert, key = os.path.join(paths.WEB_CONF, "cert.pem"), os.path.join(paths.WEB_CONF, "key.pem")
    if os.path.exists(cert) and os.path.exists(key):
        return False
    name = setup["cert_name"]
    names = ["DNS:localhost", "IP:127.0.0.1"]
    if setup["mode"] == hostsetup.NETWORK:
        names.append(f"IP:{setup['bind']}")
    if name:
        names.append(f"DNS:{name}")
    subject = name or (setup["bind"] if setup["mode"] == hostsetup.NETWORK else "localhost")
    with tempfile.TemporaryDirectory(dir=paths.WEB_CONF, prefix=".cert.") as tmp:
        t_cert, t_key = os.path.join(tmp, "cert.pem"), os.path.join(tmp, "key.pem")
        try:
            r = subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                                "-nodes", "-days", "3650", "-subj", f"/CN={subject}",
                                "-addext", "subjectAltName=" + ",".join(names), "-keyout", t_key, "-out", t_cert],
                               capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            die(f"openssl: {e}", error="action_failed")
        if r.returncode != 0:
            die("the certificate could not be created: " + (r.stderr.strip()[-200:] or f"exit {r.returncode}"),
                error="action_failed")
        for src, dst, mode in ((t_key, key, 0o640), (t_cert, cert, 0o644)):
            os.chmod(src, mode)
            if gid != -1:
                os.chown(src, -1, gid)
            os.replace(src, dst)
    return True


def _fingerprint():
    try:
        r = subprocess.run(["openssl", "x509", "-in", os.path.join(paths.WEB_CONF, "cert.pem"), "-noout",
                            "-fingerprint", "-sha256"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip().partition("=")[2] or None


def _noted_setup(setup):
    if setup is None:
        return None
    return {key: setup.get(key) for key in ("mode", "web_port", "home_network")}


def _host_firewall():
    """Report the Adapter's detection and open the VM services on their bridges."""
    found = host_firewall.detect()
    return [host_firewall.describe_detection(found)] + host_firewall.vm_ports(found=found)


def _firewall(new, old):
    """Note both Host setups and the Adapter openings, load the Own table, then open.

    A new or replaced setup survives an interrupted run in NOTED, so regenerate and reboot
    keep both layers until _take_back. An opening that already existed and was neither noted
    nor part of the replaced setup is not claimed as Agent Box's own.
    """
    found = host_firewall.detect()
    add = host_firewall.plan_home_network(new, found=found)
    drop = host_firewall.plan_home_network(old, found=found) if old else []
    previous = host_firewall.read_noted()
    candidates = [item for item in add if item not in drop] + [item for item in drop if item not in add]
    noted = host_firewall.note(
        setups=[s for s in (_noted_setup(new), _noted_setup(old)) if s and s["mode"] == hostsetup.NETWORK],
        openings=candidates)
    generate.load_port_rules(new)
    added = host_firewall.apply(add, found=found)
    kept = [item for item in noted["openings"]
            if item in previous["openings"] or item in drop or item in added]
    if kept != noted["openings"]:
        host_firewall.write_noted({"setups": noted["setups"], "openings": kept})
    said = [host_firewall.describe_detection(found)]
    if added:
        said.append(f"{len(added)} Host firewall openings added")
    return said


def _still_listening():
    """The VMs being deleted whose Orca or SSH port unit is still there: their sockets may
    listen on every address, and regenerate rebinds only the VMs in the registry."""
    return [m["record"]["name"] for m in footprint.being_deleted()
            if any(os.path.exists(footprint.unit_file(footprint.unit_name(m["record"]["name"], kind)))
                   for kind in ("gui.socket", "ssh.socket"))]


def _take_back():
    """Take back the old Adapter openings, then contract the Own table, then clear NOTED.

    This is deliberately last, after every listener moved. In Local-only the existing guard
    keeps Network mode's rules while a half-deleted VM may still have a wildcard listener.
    Each opening is removed from the firewall and zone named by its noted item. A Host firewall
    that cannot be read keeps its noted openings for a later run (which of them the recorded
    Host setup needs is not known), but the Own table still goes back to the recorded Host setup.
    """
    recorded = hostsetup.load()
    noted = host_firewall.read_noted()
    found = host_firewall.detect()
    readable = not found["problems"]
    needed = host_firewall.plan_home_network(recorded, found=found) if readable else []
    # the build network's openings are not part of the Host setup's transaction: they stay
    # noted while build_vm is on, and remove_network() takes them back when it goes off
    build = [item for item in noted["openings"] if host_firewall.is_build_opening(item)]
    stale = [item for item in noted["openings"] if item not in needed and item not in build]
    old_network = any(s.get("mode") == hostsetup.NETWORK for s in noted["setups"])
    if recorded["mode"] == hostsetup.LOCAL and (stale or old_network):
        with state_files.locked(paths.REGISTRY):
            names = _still_listening()
        if names:
            finish = " and ".join(f"agentbox delete {n} --confirm {n}" for n in names)
            one = len(names) == 1
            die(f"the rules of Network mode stay while {', '.join(names)} {'is' if one else 'are'} being deleted: "
                f"{'its' if one else 'their'} Orca and SSH ports may still listen on every address. Finish the "
                f"delete with {finish}", error="action_failed", vms=names)
    if readable:
        changed, kept = host_firewall.take_back(stale), build
    else:
        changed, kept = [host_firewall.describe_detection(found) + "; its noted openings stay"], noted["openings"]
    own = generate.load_port_rules(recorded, noted=())
    host_firewall.write_noted({"setups": [], "openings": kept})
    if own:
        changed.append("Own table taken back to the recorded Host setup")
    return changed


def _sudo_user():
    """Who ran `sudo agentbox setup`; None for root itself."""
    user = os.environ.get("SUDO_USER", "")
    return user if user != "root" and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", user) else None


class _Steps:
    """The steps of one run: each said as it is done (say: printed in text mode) and collected
    for the result; one that fails stops setup with its name and how to go on."""

    def __init__(self, say):
        self.say = say
        self.done, self.warnings = [], []
        self.written = False        # the Host setup setup goes on from is on disk

    def warn(self, text):
        self.warnings.append(text)
        print(text, file=sys.stderr)

    def run(self, name, step, *args):
        try:
            changes = step(*args) or []
        except Fail as f:
            again = ("run agentbox setup again without options, it goes on from there" if self.written
                     else "run setup again, what is done already stays")
            raise Fail(f"setup stopped at {name}: {f.message} (once that is fixed, {again})", f.exit,
                       error=f.error, **f.params) from None
        self.done.append({"step": name, "changes": changes})
        self.say(f"{name}: {'; '.join(changes) or 'up to date'}")
        return changes


def setup(parsed, say):
    """agentbox setup [options] [--json]: says each step as it is done (text mode); its result
    is the Host setup with the steps, for people where the Control Room is."""
    opts = _parse(parsed)
    hoststeps.check_caller()        # not the Control Room or another service through sudo
    for field, value in (("--cert-name", opts["cert_name"]), ("--owner-user", opts["owner_user"])):
        if value is not None and not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value):
            _usage(f"{field}: not a valid name: {value!r}", option=field)
    existing = os.path.exists(hostsetup.PATH)
    # set up already and no --force: only the Host steps, for the Host setup there is
    again = existing and not opts["force"]
    # a password there stays, also with --force: a password source sets a new one only
    # together with --new-password
    password_there = os.path.exists(os.path.join(paths.WEB_CONF, "password"))
    if opts["password"] is not None and not opts["new_password"] and password_there:
        # with options that a Host set up already takes only with --force, that one is named too
        needs_force = existing and not opts["force"] and any(
            o not in ("--password-file", "--password-stdin") for o in opts["given"])
        die("the Control Room has a password already: a new one is set with "
            + ("--force --new-password" if needs_force else "--new-password")
            + " (with --password-file, --password-stdin or the prompt)", error="invalid_argument",
            option="--new-password")
    if again:
        new, record = hostsetup.load(), None     # a record that makes no sense stops here
        old = new           # the recorded Host setup stays (owner_user aside, which no rule names)
        # a Host setup without owner_user (written by setup before it kept one) gets it once,
        # from --owner-user or the sudo user; a recorded one changes only with --force.
        # --new-password (with --password-file/--password-stdin or the prompt) sets a new
        # Control Room password besides the Host steps; every other option needs --force
        allowed = {"--owner-user"} if not new["owner_user"] else set()
        if opts["new_password"]:
            allowed |= {"--new-password", "--password-file", "--password-stdin"}
        if [o for o in opts["given"] if o not in allowed]:
            die(f"{hostsetup.PATH} exists already: the Host is set up. Without options agentbox setup brings it "
                "up to date and leaves the Host setup as it is; replace it with --force (Settings, VMs and the "
                "certificate stay)", error="invalid_argument")
        user = new["owner_user"]
        if not user:
            user = opts["owner_user"] or _sudo_user()
            if user:
                record = {**{k: v for k, v in new.items() if v is not None}, "owner_user": user}
                new = hostsetup.parse(record)
    else:
        record = {"mode": opts["mode"], "bind": hostsetup.LOOPBACK,
                  "web_port": opts["web_port"] or hostsetup.DEFAULT_WEB_PORT}
        record.update({k: opts[k] for k in ("bind", "home_network", "cert_name") if opts[k]})
        user = opts["owner_user"] or _sudo_user()
        if user:
            record["owner_user"] = user
        new = hostsetup.parse(record)       # refuses addresses and networks that make no sense
        old = None
        if existing:
            try:
                old = hostsetup.load()      # to take back its firewall rules; a broken record just has none
            except Fail:
                old = None
    if not user:
        _usage("--owner-user is missing: who uses the Host (goes into the group libvirt); without the option "
               "the user who ran sudo", option="--owner-user")
    owner = hoststeps.owner(user)
    gid = _web_gid()

    steps = _Steps(say)
    steps.written = again
    # before anything changes: the detection of this Release with the lists that will apply
    steps.run("Self-test of the detection", hoststeps.self_test)
    generate.ports_free()           # a service on the VMs' resolver or proxy ports stops setup here
    # a password there stays, also with --force; a new one only with --new-password. On a
    # Host set up already without one (a run that stopped) a plain run asks for none and
    # leaves the Host without a password: only --new-password sets one.
    keep_password = not opts["new_password"] and (again or password_there)
    password_hash = None if keep_password else _hash(_password(opts["password"]))

    steps.run("Directories", hoststeps.directories)
    steps.run("Groups", hoststeps.groups, owner)
    steps.run("Host facts", hoststeps.host_facts, steps.warn)
    steps.run("Lists", hoststeps.seed_lists, steps.warn)
    # the Host firewall told, and both own rule files loaded, before regenerate can open a port
    steps.run("Host firewall", _host_firewall)
    steps.run("Network and port rules", hoststeps.vm_rules)
    steps.run("libvirt-guests", hoststeps.libvirt_guests)
    steps.run("Expiry of Temporary allowlist entries", hoststeps.expiry_timer)
    steps.run("Container image cleanup", hoststeps.container_image_cleanup_timer)
    steps.run("Pause on Alerts", hoststeps.alert_watch)
    # before regenerate, which removes the build VMs' network while build_vm is off
    steps.run("Build VMs", hoststeps.build_vms, steps.warn)

    created = False

    def certificate_and_password():
        nonlocal created
        try:
            state_files.directory(paths.WEB_CONF, 0o750, gid)
        except OSError as e:
            die(f"{paths.WEB_CONF}: {e.strerror}", error="action_failed", path=paths.WEB_CONF)
        created = _certificate(new, gid)
        said = ["certificate created"] if created else []
        if password_hash:
            state_files.write_atomic(os.path.join(paths.WEB_CONF, "password"), (password_hash + "\n").encode(),
                                     0o640, gid)
            said.append("password set")
        elif password_there and not again:
            said.append("the existing password stays (a new one with --new-password)")
        elif not password_there:
            said.append("no password is set (set one with --new-password)")
        return said

    def host_setup_and_regenerate():
        with state_files.locked(paths.REGISTRY):
            if record is not None:
                if not again:       # the Control Room restarts onto it, also in a run that goes on
                    generate.mark_pending(CONTROL_ROOM_PENDING)
                state_files.write_json(hostsetup.PATH, record)
                steps.written = True
            # the Orca ports of existing VMs follow the mode
            result = generate.apply()
        said = [] if record is None else [f"owner_user {record['owner_user']} added to the Host setup" if again
                                         else "Host setup written"]
        return said + generate.report(result)

    def control_room():
        # the command helper's socket first: the Control Room runs agentbox through it
        said = hoststeps.enable(host_units.COMMAND_HELPER_SOCKET)
        if not generate.is_pending(CONTROL_ROOM_PENDING):
            return said + hoststeps.enable(host_units.WEB)
        programs.systemctl("enable", host_units.WEB)
        generate.apply_pending(CONTROL_ROOM_PENDING, "restart", host_units.WEB)
        return said + [f"{host_units.WEB} enabled and restarted"]

    steps.run("Certificate and password", certificate_and_password)
    steps.run("Firewall for the home network", _firewall, new, old)
    steps.run("regenerate", host_setup_and_regenerate)
    steps.run("Activity journal", hoststeps.journal_sockets)
    steps.run("Feeds", hoststeps.first_feeds)
    steps.run("Control Room", control_room)
    # only now no port listens on every address any more: the rules a switch replaced go
    steps.run("Firewall rules taken back", _take_back)

    url = f"https://{new['bind']}:{new['web_port']}"
    fingerprint = _fingerprint()
    kept = "owner_user_added" if record is not None else "kept"

    def text(_):
        reach = (f"Network mode, reachable from {new['home_network']}." if new["mode"] == hostsetup.NETWORK
                 else "Local-only, reachable from this machine only.")
        if again:
            yield (f"Host setup completed with the owner {new['owner_user']}: {reach}" if record is not None
                   else f"Host setup unchanged: {reach}")
        else:
            yield f"Host set up: {reach}"
        yield f"Control Room: {url}"
        if new["mode"] == hostsetup.NETWORK and not created and not again:
            yield ("The existing certificate stays. If it does not fit this address, delete cert.pem and key.pem "
                   f"in {paths.WEB_CONF} and run setup --force again.")
        if fingerprint:
            yield f"Certificate fingerprint (compare it in the browser on the first visit): {fingerprint}"
    return Result({"mode": new["mode"], "url": url, "host_setup": kept if again else "written",
                   "certificate_created": created, "fingerprint": fingerprint, "steps": steps.done,
                   "warnings": steps.warnings}, text)


DECLARATIONS = {
    "setup": declare(setup, "agentbox setup [--mode local|network] [--bind A --home-network N] [--web-port P] [--cert-name N] [--owner-user U] [--password-file F|--password-stdin] [--new-password] [--force] [--json]",
                     options={"mode": True, "bind": True, "home-network": True, "web-port": True,
                              "cert-name": True, "owner-user": True, "password-file": True,
                              "password-stdin": False, "new-password": False, "force": False, "json": False},
                     positional=False, says=True, said_in_json=False,
                     describe=lambda a: ("Set up the Host with a new Control Room password"
                                         if "new-password" in a.values else "Set up the Host", {}),
                     help=("\n"
                           "set up the Host: Host setup, Control Room password,\n"
                           "certificate, Host steps (groups, lists, firewall,\n"
                           "units), service; local: this machine only,\n"
                           "network: also home network N; without options on a\n"
                           "Host that is set up, only the Host steps"),
                     help_column=53),
}
