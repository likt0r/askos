#!/usr/bin/env bash
# The whole Host on Ubuntu 26.04, by hand (#318, ADR 0031): installs the .deb from a file and
# checks every step a container cannot: agentbox setup with ufw inactive and active, a Base
# Build in real build VMs (recording the AppArmor evidence around their virtiofsd and log
# sockets), a VM that boots with its resolver, proxy, VM secrets, Activity, the Control Room
# and import, the nftables.service drop-in, a Host reboot, a Host poweroff with libvirt-guests,
# and Network mode's rules from a home network and from outside it. Every command and its
# output go to the log.
#
#   deb/host-test.sh --throwaway-vm [options] <agentbox_*.deb>
#
# It changes the machine it runs on (it is the Host under test), so it refuses anything but
# a root shell on a Ubuntu 26.04 VM with /dev/kvm: run it on a throwaway VM with nested KVM,
# never on a real Host or laptop. It stops at the first failed check. Two steps reboot or
# power off the VM and continue by themselves after it is up again: an enabled one-shot
# systemd unit runs the script from the state directory with --resume (so a poweroff needs
# the VM started again by hand). Everything it makes stays in the state directory, the
# log among it: /var/lib/agentbox-host-test/host-test.log.
#
# Before it enables ufw it allows the TCP ports the VM's SSH server listens on, so an SSH
# session into the VM keeps working, also after the reboot.
#
# The .deb is the one built from this commit with deb/build.sh (docs/releasing.md says when
# to run this before a Release). Sourced (tests/test_host_test.py) it only defines its
# functions.

set -Eeuo pipefail

VM=abox-host-test
HOME_NETWORK=192.0.2.0/24
BIND=
OWNER=
STATE=/var/lib/agentbox-host-test
DIRECT_IP=1.1.1.1
RESUME=0
NO_REBOOT=0
THROWAWAY=0
DEB=
RUNID=

LOG=
TEEING=0            # 1 once standard output and error go through tee into the log
DONE=0              # 1 once the run ended with its result
STOPPING_FOR=       # reboot or poweroff while the Host goes down for it
PROBE_PID=          # the Network-mode probe listener, while it runs
UFW_OFF_BY_US=0     # 1 while ufw is off for a check (the drop-in's, Network mode's Own table alone)
FLUSHED=0           # 1 once nftables.service flushed ufw's and libvirt's rules (a boot restores them)
NETWORK_MODE_ON=0   # 1 while the Host is in Network mode for step 10
MARKER=.agentbox-host-test      # in every state directory this script made
POLL=10             # seconds between looks at a running Base Build
BUILD_LIMIT=$((6 * 3600 + 300)) # agentbox-build@.service's RuntimeMaxSec, and a little
UNIT=agentbox-build@base.service
RESUME_UNIT=agentbox-host-test-resume.service
UNIT_DIR=/etc/systemd/system    # where the resume unit goes (the tests point it elsewhere)
PROC=/proc                      # the tests point it at a tree of their own
OS_RELEASE=/etc/os-release      # the guards' facts, also pointed elsewhere by the tests
KVM_DEV=/dev/kvm
SYSTEMD_RUN=/run/systemd/system
HOST_JSON=/etc/agentbox/host.json

usage() {
    cat <<'USAGE'
Usage: deb/host-test.sh --throwaway-vm [options] <agentbox_*.deb>

Checks a whole Ubuntu 26.04 Host by hand: installs the .deb and runs every step a
container cannot (setup with ufw inactive and active, a Base Build in build VMs, a VM
with its resolver, proxy, VM secrets, Activity, Control Room and import, the
nftables.service drop-in, a Host reboot, a Host poweroff with libvirt-guests, and Network
mode from a home network and from outside). It must run as root on a throwaway Ubuntu
26.04 VM with nested KVM, and it changes that machine. Every command and its output go to
the log, /var/lib/agentbox-host-test/host-test.log. Run it inside tmux: the Base Build
alone takes about 30 minutes.

Options:
  --throwaway-vm        required for a new run: confirms this VM is a throwaway one, since
                        the run enables ufw, flushes the firewall, reboots and powers it off
  --resume              continue a run that rebooted or powered off (the unit passes this)
  --state DIR           where the run's state and log go (default /var/lib/agentbox-host-test);
                        an absolute path that does not exist yet, or a state directory of an
                        earlier run of this script
  --vm NAME             the VM it creates (default abox-host-test)
  --owner-user USER     the person who uses the Host (default: $SUDO_USER, else uid 1000)
  --home-network CIDR   the home network of the Network-mode check (default 192.0.2.0/24)
  --bind ADDRESS        the Host's address in it (default: the network's .10)
  --direct-ip ADDRESS   the address a VM must not reach directly, while the Host
                        reaches it on 443 (default 1.1.1.1)
  --no-reboot           leave out the reboot and the poweroff: the result is INCOMPLETE,
                        never PASSED
  -h, --help            this text

Results: exit 0 and "host-test: PASSED" when every step passed; exit 3 and
"host-test: INCOMPLETE" when steps were left out; exit 1 and "host-test: FAIL:" at the
first failed check.
USAGE
}

parse_args() {
    while [ $# -gt 0 ]; do
        case $1 in
            --resume) RESUME=1 ;;
            --state) [ $# -ge 2 ] || { echo "--state needs a directory" >&2; exit 2; }; STATE=$2; shift ;;
            --vm) [ $# -ge 2 ] || { echo "--vm needs a name" >&2; exit 2; }; VM=$2; shift ;;
            --owner-user) [ $# -ge 2 ] || { echo "--owner-user needs a user" >&2; exit 2; }; OWNER=$2; shift ;;
            --home-network) [ $# -ge 2 ] || { echo "--home-network needs a network" >&2; exit 2; }; HOME_NETWORK=$2; shift ;;
            --bind) [ $# -ge 2 ] || { echo "--bind needs an address" >&2; exit 2; }; BIND=$2; shift ;;
            --direct-ip) [ $# -ge 2 ] || { echo "--direct-ip needs an address" >&2; exit 2; }; DIRECT_IP=$2; shift ;;
            --no-reboot) NO_REBOOT=1 ;;
            --throwaway-vm) THROWAWAY=1 ;;
            -h|--help) usage; exit 0 ;;
            -*) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
            *) [ -z "$DEB" ] || { echo "give one .deb, not $DEB and $1" >&2; exit 2; }; DEB=$1 ;;
        esac
        shift
    done
}

# --- logging and results --------------------------------------------------------------------

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

log() {
    printf '%s %s\n' "$(now)" "$*"
}

fail() {
    printf '%s host-test: FAIL: %s\n' "$(now)" "$*" >&2
    if [ "$TEEING" = 0 ] && [ -n "$LOG" ]; then
        printf '%s host-test: FAIL: %s\n' "$(now)" "$*" >> "$LOG" 2>/dev/null || :
    fi
    if [ -n "$LOG" ]; then
        printf 'failed: %s\n' "$*" > "$STATE/result" 2>/dev/null || :
    fi
    exit 1
}

on_err() {    # the ERR trap: which command failed where, for a failure no check names
    log "error: exit $1 at line $2: $3"
}

on_exit() {
    local rc=$1
    if [ -n "$PROBE_PID" ]; then kill "$PROBE_PID" 2>/dev/null || :; fi
    if [ "$UFW_OFF_BY_US" = 1 ]; then
        log "turning ufw on again, which Network mode had off"
        ufw --force enable || :
    fi
    [ "$DONE" = 0 ] || return 0
    if [ -n "$STOPPING_FOR" ]; then
        log "the run stops here for the $STOPPING_FOR; $RESUME_UNIT goes on with it after the boot"
        return 0
    fi
    if [ "$rc" -ne 0 ]; then
        log "host-test: FAILED (exit $rc); the log is $LOG"
        if [ -n "$LOG" ] && ! grep -q '^failed' "$STATE/result" 2>/dev/null; then
            printf 'failed: exit %s\n' "$rc" > "$STATE/result" 2>/dev/null || :
        fi
        if [ -f "$STATE/phase" ] || [ -f "$UNIT_DIR/$RESUME_UNIT" ]; then
            log "the run ends here: $RESUME_UNIT and the phase go, so no boot continues it"
            forget_resume_unit
            rm -f "$STATE/phase"
        fi
        netns_cleanup
        if [ "$NETWORK_MODE_ON" = 1 ]; then
            log "the Host is left in Network mode: sudo agentbox setup --mode local --owner-user $OWNER --force puts it back"
        fi
        if [ "$FLUSHED" = 1 ]; then
            log "nftables.service flushed ufw's and libvirt's rules in this boot: reboot the VM to have them back"
        fi
    fi
}

step_begin() {    # step_begin <id> <what it checks>
    log "== $1. $2"
}

step_end() {    # step_end <id> <what it checked>
    printf '%s ok: %s\n' "$1" "$2" >> "$STATE/steps"
    log "== $1 passed"
}

step_skipped() {    # step_skipped <id> <why>
    printf '%s SKIPPED: %s\n' "$1" "$2" >> "$STATE/steps"
    log "== $1 SKIPPED: $2"
}

finish() {    # the result: PASSED only when no step was left out
    rm -f "$STATE/phase"
    log "== summary of the steps"
    cat "$STATE/steps"
    apparmor_summary
    DONE=1
    if grep -q ' SKIPPED: ' "$STATE/steps"; then
        printf 'incomplete\n' > "$STATE/result"
        log "host-test: INCOMPLETE: steps were left out (above), so this run is no full record; the log is $LOG"
        exit 3
    fi
    printf 'passed\n' > "$STATE/result"
    log "host-test: PASSED; the log is $LOG"
    exit 0
}

# --- checks ---------------------------------------------------------------------------------

run() {    # run <command...>: recorded, and a failure stops the run with it
    log "+ $(printf '%q ' "$@")"
    local rc=0
    "$@" || rc=$?
    [ "$rc" = 0 ] || fail "the command failed (exit $rc): $*"
}

run_stdin() {    # run_stdin <file> <command...>: its standard input from file, never logged
    local input=$1 rc=0
    shift
    log "+ $(printf '%q ' "$@") < $input"
    "$@" < "$input" || rc=$?
    [ "$rc" = 0 ] || fail "the command failed (exit $rc): $*"
}

capture() {    # capture <variable> <command...>: its output is logged and in <variable>
    local _var=$1 _out _rc=0
    shift
    log "+ $(printf '%q ' "$@")"
    _out=$("$@") || _rc=$?
    printf '%s\n' "$_out"
    [ "$_rc" = 0 ] || fail "the command failed (exit $_rc): $*"
    printf -v "$_var" '%s' "$_out"
}

capture_quiet() {    # capture_quiet <variable> <command...>: like capture, the output not logged
    local _var=$1 _out _rc=0
    shift
    log "+ $(printf '%q ' "$@") (output not logged)"
    _out=$("$@") || _rc=$?
    [ "$_rc" = 0 ] || fail "the command failed (exit $_rc): $*"
    printf -v "$_var" '%s' "$_out"
}

assert() {    # assert <what> <command...>
    local what=$1
    shift
    log "assert: $what ($(printf '%q ' "$@"))"
    "$@" || fail "assertion failed: $what"
    log "ok: $what"
}

expect_exit() {    # expect_exit <what> <exit codes, comma-separated> <command...>
    # A refusal is told by its exit code, never by any failure: curl exits 7 when the
    # connection is refused (a TCP reset or ICMP port unreachable), 28 on a timeout (a drop),
    # 35 when the TLS handshake ends with an alert.
    local what=$1 allowed=$2 rc=0
    shift 2
    log "check (expecting exit $allowed): $what: $(printf '%q ' "$@")"
    "$@" || rc=$?
    case ",$allowed," in
        *",$rc,"*) log "ok: $what (exit $rc)" ;;
        *) fail "check failed: $what: exit $rc, expected $allowed" ;;
    esac
}

assert_eq() {    # assert_eq <what> <expected> <actual>
    [ "$2" = "$3" ] || fail "$1: expected '$2', got '$3'"
    log "ok: $1 ($3)"
}

assert_contains() {    # assert_contains <what> <text> <part>
    case $2 in
        *"$3"*) log "ok: $1" ;;
        *) fail "$1: '$3' not in: $(printf '%s' "$2" | head -c 2000)" ;;
    esac
}

assert_not_contains() {    # assert_not_contains <what> <text> <part>
    case $2 in
        *"$3"*) fail "$1: '$3' found in: $(printf '%s' "$2" | head -c 2000)" ;;
        *) log "ok: $1" ;;
    esac
}

json_field() {    # json_field <python expression of d> <json>
    python3 -c "import json,sys; d=json.loads(sys.argv[2]); print($1)" "$1" "$2" || {
        printf '%s host-test: cannot read %s from: %s\n' "$(now)" "$1" "$(printf '%s' "$2" | head -c 1000)" >&2
        return 1
    }
}

wait_until() {    # wait_until <what> <seconds> <command...>
    local what=$1 limit=$2 waited=0
    shift 2
    log "waiting (up to ${limit}s): $what: $(printf '%q ' "$@")"
    until "$@" >/dev/null 2>&1; do
        [ "$waited" -lt "$limit" ] || fail "$what: not within ${limit}s ($(printf '%q ' "$@"))"
        sleep 3
        waited=$((waited + 3))
    done
    log "ok: $what"
}

wait_unit() {    # wait_unit <unit> <seconds>
    local unit=$1 limit=$2 waited=0
    until systemctl is-active --quiet "$unit"; do
        if [ "$waited" -ge "$limit" ]; then
            systemctl status --no-pager "$unit" || :
            fail "$unit did not become active in ${limit}s (its status is above)"
        fi
        sleep 5
        waited=$((waited + 5))
    done
    log "ok: $unit is active"
}

# --- the state directory --------------------------------------------------------------------

check_state_dir() {
    # It goes into a systemd unit unquoted and is made 0711: an absolute path of plain
    # characters, and either new or made by an earlier run of this script, so --state never
    # changes the mode of a directory it did not make.
    [[ $STATE =~ ^/[A-Za-z0-9._/-]+$ ]] || \
        fail "--state: an absolute path of letters, digits, '.', '_', '-' and '/' only, not '$STATE'"
    case "$STATE/" in
        */./*|*/../*|*//*) fail "--state: no '.', '..' or empty parts in '$STATE'" ;;
    esac
    case $STATE in
        /etc/agentbox|/etc/agentbox/*|/var/lib/agentbox|/var/lib/agentbox/*)
            fail "--state: not inside Agent Box's own directories: $STATE" ;;
    esac
    local parent
    parent=$(dirname -- "$STATE")
    if [ ! -d "$parent" ] || [ "$(readlink -f -- "$parent")" != "$parent" ]; then
        fail "--state: its parent directory $parent must exist and its path hold no symlink"
    fi
    if [ -e "$STATE" ] || [ -L "$STATE" ]; then
        if [ -L "$STATE" ] || [ ! -d "$STATE" ] || [ ! -f "$STATE/$MARKER" ]; then
            fail "--state $STATE exists and is no state directory of this script (no $MARKER in it): give a path that does not exist yet; nothing was changed"
        fi
    elif [ "$RESUME" = 1 ]; then
        fail "--resume: there is no $STATE to continue from"
    else
        # 0711: the owner reaches sshkey.pub and import-src by name, as agentbox reads a FILE
        # given through sudo with the rights of the user who ran sudo; the secrets in it are 0600
        mkdir -m 0711 -- "$STATE"
        : > "$STATE/$MARKER"
    fi
}

# --- the Host -------------------------------------------------------------------------------

guards() {    # root, Ubuntu 26.04, a VM with KVM; before anything is changed
    [ "$(id -u)" -eq 0 ] || fail "run it as root: it installs packages and changes the Host (sudo $0 ...)"
    [ -r "$OS_RELEASE" ] || fail "no $OS_RELEASE: this script is for Ubuntu 26.04 LTS only"
    local ID VERSION_ID PRETTY_NAME
    # shellcheck disable=SC1090
    . "$OS_RELEASE"
    [ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = 26.04 ] || \
        fail "Ubuntu 26.04 LTS only, not ${PRETTY_NAME:-this system}"
    [ -d "$SYSTEMD_RUN" ] || fail "systemd is not running"
    systemd-detect-virt --vm --quiet || \
        fail "not a VM (systemd-detect-virt says '$(systemd-detect-virt || true)'): this script changes the machine it runs on, so run it only on a throwaway Ubuntu 26.04 VM"
    [ -e "$KVM_DEV" ] || fail "no $KVM_DEV: the VM needs nested KVM"
}

check_inputs() {    # --home-network, --bind and --direct-ip, before anything is changed
    local problem
    problem=$(python3 - "$HOME_NETWORK" "$BIND" "$DIRECT_IP" "$(ip -4 -o route show 2>/dev/null || :)" <<'PY'
import ipaddress, sys
try:
    net = ipaddress.IPv4Network(sys.argv[1], strict=True)
    bind = ipaddress.IPv4Address(sys.argv[2])
    direct = ipaddress.IPv4Address(sys.argv[3])
except ValueError as e:
    sys.exit(f"--home-network, --bind or --direct-ip: {e}")
if net.prefixlen > 27:
    sys.exit(f"--home-network {net}: at most a /27, it needs the addresses .10 and .20")
if bind not in net or bind in (net.network_address, net.broadcast_address, net.network_address + 20):
    sys.exit(f"--bind {bind}: a host address in {net}, not its .20 (the home client's)")
if not direct.is_global:
    sys.exit(f"--direct-ip {direct}: a public address, which the Host itself reaches on 443")
for other, what in (("198.51.100.0/24", "the outside namespace's network"),
                    ("10.77.0.0/16", "Agent Box's VM and build networks")):
    if net.overlaps(ipaddress.IPv4Network(other)):
        sys.exit(f"--home-network {net} overlaps {other}, {what}")
for line in sys.argv[4].splitlines():
    dest = line.split()[0] if line.split() else "default"
    if dest == "default":
        continue
    try:
        route = ipaddress.IPv4Network(dest, strict=False)
    except ValueError:
        continue
    if net.overlaps(route):
        sys.exit(f"--home-network {net} overlaps this VM's route {line.strip()}: choose a network it does not use")
PY
) || fail "${problem:-the options could not be checked}"
    [ -z "$problem" ] || fail "$problem"
}

resolve_owner() {    # --owner-user, else the sudo user, else uid 1000; kept in the config
    local user=$OWNER
    [ -n "$user" ] || user=${SUDO_USER:-}
    [ "$user" != root ] || user=
    if [ -z "$user" ] && getent passwd 1000 >/dev/null; then
        user=$(getent passwd 1000 | cut -d: -f1)
    fi
    [ -n "$user" ] || fail "no --owner-user and no user of uid 1000: who uses the Host?"
    getent passwd "$user" >/dev/null || fail "no such user: $user"
    OWNER=$user
}

web_port() {
    python3 -c 'import json; print(json.load(open("/etc/agentbox/host.json"))["web_port"])'
}

host_warnings_into() {    # host_warnings_into <variable>: the codes of agentbox status's Host warnings
    local _var=$1 _json _codes _rc=0
    log "+ agentbox status --json (its host_warnings)"
    _json=$(agentbox status --json) || _rc=$?
    [ "$_rc" = 0 ] || fail "agentbox status --json failed (exit $_rc), so the Host warnings cannot be read"
    _codes=$(printf '%s' "$_json" | python3 -c '
import json, sys
d = json.load(sys.stdin)
for w in d.get("host_warnings", []):
    print(w["code"] + ": " + w.get("message", ""))
') || fail "agentbox status --json did not give the expected JSON: $(printf '%s' "$_json" | head -c 1000)"
    log "host warnings: ${_codes:-none}"
    printf -v "$_var" '%s' "$_codes"
}

host_ssh_ports() {    # the TCP ports this VM's SSH server listens on, one per line
    {
        systemctl show -p Listen --value ssh.socket 2>/dev/null | grep -oE ':[0-9]+ \(Stream\)' | grep -oE '[0-9]+' || :
        if systemctl is-active --quiet ssh.service 2>/dev/null || systemctl is-active --quiet ssh.socket 2>/dev/null; then
            sshd -T 2>/dev/null | awk '$1 == "port" {print $2}' || :
        fi
        ss -ltnpH 2>/dev/null | awk '/"sshd/ {n = split($4, a, ":"); print a[n]}' || :
        if [ -n "${SSH_CONNECTION:-}" ]; then awk '{print $4}' <<< "$SSH_CONNECTION"; fi
    } | { grep -E '^[0-9]+$' || :; } | sort -un
}

keep_ssh_open() {    # before ufw is enabled: allow what SSH into this VM needs
    local ports port
    ports=$(host_ssh_ports)
    if [ -z "$ports" ]; then
        log "no SSH server listens on this VM: nothing to keep open in ufw (the VM's console stays the way in)"
        return 0
    fi
    for port in $ports; do
        run ufw allow "$port/tcp" comment "agentbox host-test: SSH into this VM"
    done
    log "ok: ufw allows SSH on TCP $(echo "$ports" | tr '\n' ' ')before it is enabled"
}

log_versions() {
    log "--- versions (recorded only)"
    agentbox version || :
    sed -n 's/^PRETTY_NAME=//p' /etc/os-release | tr -d '"' || :
    uname -r || :
    dpkg-query -W -f='${Package} ${Version}\n' agentbox libvirt-daemon-system qemu-system-x86 \
        apparmor nftables ufw systemd openssh-server 2>/dev/null || :
}

# --- 1. install -----------------------------------------------------------------------------

step_install() {
    step_begin 1 "install the .deb from $DEB_FILE with apt"
    log "the .deb: $(sha256sum "$DEB_FILE")"
    run env DEBIAN_FRONTEND=noninteractive apt-get -y -q update
    run env DEBIAN_FRONTEND=noninteractive apt-get -y -q install "$DEB_FILE"
    local status release shown
    status=$(dpkg-query -W -f='${Status}' agentbox) || fail "agentbox is not installed"
    assert_eq "the package is installed" "install ok installed" "$status"
    release=$(tr -d '[:space:]' < /usr/lib/agentbox/VERSION)
    capture shown agentbox version
    assert_eq "agentbox version is the Release's" "agentbox $release" "$shown"
    log_versions
    step_end 1 "the .deb installs with apt"
}

# --- 2. setup -------------------------------------------------------------------------------

step_setup_ufw_inactive() {
    step_begin 2a "agentbox setup in Local-only, with ufw inactive"
    run env DEBIAN_FRONTEND=noninteractive apt-get -y -q install ufw
    local status
    status=$(ufw status | head -1)
    if [ "$status" != "Status: inactive" ]; then
        log "ufw is active before the run ($status): turning it off for the inactive half"
        run ufw --force disable
    fi
    assert_eq "ufw is inactive" "Status: inactive" "$(ufw status | head -1)"
    if [ ! -f "$STATE/password" ]; then
        (umask 077; printf '%s\n' "$(openssl rand -base64 24 | tr -d '/+=')" > "$STATE/password")
    fi
    log "owner user: $OWNER"
    run agentbox setup --owner-user "$OWNER" --password-file "$STATE/password"
    run test -f /etc/agentbox/host.json
    run test -f /etc/agentbox/web/cert.pem
    wait_unit agentbox-web.service 60
    wait_unit agentbox-command.socket 60
    wait_unit agentbox-ports.service 60
    wait_unit agentbox-vmnet.service 60
    local warnings
    host_warnings_into warnings
    assert_not_contains "ufw inactive: the Adapter has nothing to warn about" "$warnings" "host_firewall"
    assert_not_contains "AppArmor confines QEMU" "$warnings" "apparmor_not_confining"
    assert_not_contains "builds run in build VMs, as Ubuntu needs" "$warnings" "build_vm_required"
    step_end 2a "setup with ufw inactive"
}

step_setup_ufw_active() {
    step_begin 2b "agentbox setup again, with ufw active"
    keep_ssh_open
    run ufw --force enable
    assert_eq "ufw is active" "Status: active" "$(ufw status | head -1)"
    run agentbox setup
    local status warnings
    capture status ufw status verbose
    assert_contains "ufw has the build network's openings" "$status" "aboxbuild"
    assert_contains "ufw has the VM networks' openings" "$status" "Agent Box VM ports"
    host_warnings_into warnings
    assert_not_contains "the Adapter told ufw every opening" "$warnings" "host_firewall"
    step_end 2b "setup with ufw active"
}

# --- AppArmor evidence (PR #328) --------------------------------------------------------------

RULE='/run/agentbox/build-vm/*/virtiofs.sock rw,'
RULE_RE='^[[:space:]]*/run/agentbox/build-vm/\*/virtiofs\.sock rw,[[:space:]]*$'

kernel_profile_dir() {    # kernel_profile_dir <profile name>: its directory in securityfs
    local d
    for d in /sys/kernel/security/apparmor/policy/profiles/*/; do
        [ "$(cat "$d/name" 2>/dev/null)" = "$1" ] && { printf '%s\n' "${d%/}"; return 0; }
    done
    return 1
}

collect_apparmor_evidence() {    # collect_apparmor_evidence <domain>: 1 while its QEMU or profile is not there yet
    local domain=$1 uuid pid attr profile files pre kdir confined rule
    uuid=$(virsh domuuid "$domain" 2>/dev/null) || return 1
    uuid=${uuid//[[:space:]]/}
    [ -n "$uuid" ] || return 1
    pid=$(cat "/run/libvirt/qemu/$domain.pid" 2>/dev/null) || return 1
    [ -n "$pid" ] && [ -r "/proc/$pid/attr/current" ] || return 1
    profile=/etc/apparmor.d/libvirt/libvirt-$uuid
    files=$profile.files
    [ -f "$profile" ] || return 1
    attr=$(tr -d '\0' < "/proc/$pid/attr/current")
    confined=no
    [ "$attr" = "libvirt-$uuid (enforce)" ] && confined=yes
    pre=$(apparmor_parser -p "$profile" 2>&1) || pre="(apparmor_parser -p failed) $pre"
    rule=no
    printf '%s\n' "$pre" | grep -E "$RULE_RE" >/dev/null && rule=yes
    {
        echo
        echo "== AppArmor evidence for $domain at $(now)"
        echo "domain-uuid: $uuid"
        echo "qemu-pid: $pid"
        echo "qemu-attr-current: $attr"
        echo "qemu-confined-by-its-own-profile: $confined"
        echo "--- virt-aa-helper's own listing, $files (complete):"
        cat "$files" 2>&1 || echo "  (no such file)"
        if grep -q 'virtiofs\.sock' "$files" 2>/dev/null; then echo "virt-aa-helper-lists-virtiofs-sock: yes"; else echo "virt-aa-helper-lists-virtiofs-sock: no"; fi
        if grep -q 'log\.sock' "$files" 2>/dev/null; then echo "virt-aa-helper-lists-log-sock: yes"; else echo "virt-aa-helper-lists-log-sock: no"; fi
        echo "--- $profile (complete):"
        cat "$profile"
        echo "--- the profile compiled with its includes (apparmor_parser -p), lines naming /run/agentbox, virtiofs or log.sock:"
        printf '%s\n' "$pre" | grep -nE '/run/agentbox|virtiofs|log\.sock' || echo "  (none)"
        echo "the-314-rule-in-the-compiled-profile: $rule (exactly '$RULE')"
        if kdir=$(kernel_profile_dir "libvirt-$uuid"); then
            echo "--- the kernel's loaded profile: $kdir"
            echo "kernel-profile-mode: $(cat "$kdir/mode" 2>/dev/null || echo unreadable)"
            if [ -r "$kdir/raw_data" ] && apparmor_parser -S "$profile" 2>/dev/null | cmp -s - "$kdir/raw_data"; then
                echo "kernel-policy-is-the-profile-file: yes (raw_data is what apparmor_parser compiles from $profile)"
            else
                echo "kernel-policy-is-the-profile-file: unknown (raw_data differs from apparmor_parser -S, or is unreadable; the parser's ABI may differ)"
            fi
        else
            echo "--- the kernel's loaded profile: libvirt-$uuid not found in /sys/kernel/security/apparmor/policy/profiles"
        fi
        case $domain in
            agentbox-buildvm-*)
                echo "--- the run directory /run/agentbox/build-vm/${domain#agentbox-buildvm-}:"
                ls -l "/run/agentbox/build-vm/${domain#agentbox-buildvm-}" 2>&1 || :
                ;;
        esac
        echo "--- aa-status, lines naming libvirt or qemu:"
        aa-status 2>&1 | grep -E 'libvirt|qemu' || echo "  (none)"
        echo "summary: $domain confined=$confined rule=$rule"
    } | tee -a "$STATE/apparmor-evidence.txt"
}

record_apparmor_setup() {    # what ADR 0031's choice 3 rests on, before the Build
    log "--- AppArmor on this Host (PR #328's choice 3)"
    local enabled abstraction=/etc/apparmor.d/abstractions/libvirt-qemu own=/etc/apparmor.d/abstractions/libvirt-qemu.d/agentbox
    local local_file=/etc/apparmor.d/local/abstractions/libvirt-qemu rules
    enabled=$(cat /sys/module/apparmor/parameters/enabled 2>/dev/null) || enabled=
    assert_eq "AppArmor is enabled" Y "$enabled"
    virsh capabilities | grep -A2 '<secmodel>' || :
    assert "libvirt's security driver is AppArmor" bash -c "virsh capabilities | grep -q '<model>apparmor</model>'"
    log "--- $abstraction, its include lines:"
    grep -n 'include' "$abstraction" || :
    assert "26.04's libvirt-qemu abstraction includes libvirt-qemu.d" \
        grep -qE '^[[:space:]]*include if exists <abstractions/libvirt-qemu\.d>' "$abstraction"
    log "--- $own:"
    cat "$own" || fail "$own is missing: the .deb did not install Agent Box's AppArmor rule"
    rules=$(grep -vE '^[[:space:]]*(#|$)' "$own")
    assert_eq "$own holds exactly the #314 rule" "$RULE" "$rules"
    log "--- $local_file (the owner's, which must not carry the rule):"
    cat "$local_file" 2>/dev/null || echo "  (no such file)"
    rules=$(grep -vE '^[[:space:]]*(#|$)' "$local_file" 2>/dev/null || :)
    assert_eq "the owner's local libvirt-qemu abstraction has no rules" "" "$rules"
}

kernel_denials_into() {    # kernel_denials_into <variable> <since epoch>: AppArmor DENIED lines since then
    local _out
    _out=$(journalctl -k --since "@$2" --no-pager -o short-iso 2>/dev/null | grep 'apparmor="DENIED"' || :)
    if [ -r /var/log/audit/audit.log ]; then
        _out+=$'\n'$(grep 'apparmor="DENIED"' /var/log/audit/audit.log || :)
    fi
    printf -v "$1" '%s' "$_out"
}

apparmor_summary() {    # the answers PR #328 asks for, from the evidence
    [ -f "$STATE/apparmor-evidence.txt" ] || return 0
    log "--- AppArmor answers for PR #328 (details in $STATE/apparmor-evidence.txt):"
    grep -E '^(== AppArmor evidence|summary:|virt-aa-helper-lists-|the-314-rule|kernel-policy-is|log-sock-)' \
        "$STATE/apparmor-evidence.txt" || :
}

# --- 3. the Base Build ----------------------------------------------------------------------

base_build_state_into() {    # base_build_state_into <variable>: "<running> <newest> <status> <current>", none for nothing
    local _var=$1 _json _line _rc=0
    _json=$(agentbox images --json) || _rc=$?
    [ "$_rc" = 0 ] || fail "agentbox images --json failed (exit $_rc)"
    _line=$(printf '%s' "$_json" | python3 -c '
import json, sys
d = json.load(sys.stdin)
img = next(i for i in d["images"] if i["name"] == "base")
running = img.get("running")
newest = img["builds"][0] if img.get("builds") else {}
print(running["build"] if running else "none", newest.get("build") or "none",
      newest.get("status") or "none", img.get("current") or "none")
') || fail "agentbox images --json has no Image base, or not the expected JSON: $(printf '%s' "$_json" | head -c 1000)"
    printf -v "$_var" '%s' "$_line"
}

look_for_build_vms() {    # the evidence of each running build VM, once its QEMU is there
    local domains domain
    domains=$(virsh list --name --state-running 2>&1) || { log "virsh list failed, looking again: $domains"; return 0; }
    while read -r domain; do
        case $domain in agentbox-buildvm-*) ;; *) continue ;; esac
        grep -qxF "$domain" "$STATE/seen-build-vms" && continue
        if collect_apparmor_evidence "$domain"; then
            echo "$domain" >> "$STATE/seen-build-vms"
        else
            log "build VM $domain runs; its QEMU or profile is not there yet, looking again"
        fi
    done <<< "$domains"
}

unit_running() {    # unit_running <unit>: active, or on its way there
    case $(systemctl is-active "$1" 2>/dev/null || :) in
        active|activating|reloading|refreshing) return 0 ;;
        *) return 1 ;;
    esac
}

wait_for_base_build() {    # wait_for_base_build <newest Build before>: until a new one is current
    local before=$1 started line running newest status current idle=0
    started=$(date +%s)
    while :; do
        if systemctl is-failed --quiet "$UNIT"; then
            journalctl -u "$UNIT" --no-pager -n 200 || :
            fail "$UNIT failed (its journal is above)"
        fi
        base_build_state_into line
        read -r running newest status current <<< "$line"
        log "poll: running=$running newest=$newest status=$status current=$current"
        if [ "$running" != none ]; then
            look_for_build_vms
            if unit_running "$UNIT"; then
                idle=0
            else
                idle=$((idle + 1))
                [ "$idle" -lt 6 ] || fail "the Build $running is still recorded as running, but $UNIT is not active"
            fi
        elif [ "$newest" != none ] && [ "$newest" != "$before" ]; then
            case $status in
                ok|migrated)
                    assert_eq "the new Base Build is current" "$newest" "$current"
                    return 0
                    ;;
                failed|rejected|missing)
                    journalctl -u "$UNIT" --no-pager -n 200 || :
                    fail "the Base Build $newest is $status (its journal is above)"
                    ;;
                *) log "the Base Build $newest has status '$status', looking again" ;;
            esac
        elif [ $(($(date +%s) - started)) -gt 90 ] && ! unit_running "$UNIT"; then
            journalctl -u "$UNIT" --no-pager -n 200 || :
            fail "$UNIT ended without a new Build record (its journal is above)"
        fi
        [ $(($(date +%s) - started)) -lt "$BUILD_LIMIT" ] || fail "the Base Build did not finish in $((BUILD_LIMIT / 60)) minutes"
        sleep "$POLL"
    done
}

step_build_base() {
    step_begin 3 "a Base Build in build VMs (about 30 minutes)"
    record_apparmor_setup
    local free_kib mem_kib line before started
    free_kib=$(df -Pk /var/lib/agentbox | awk 'NR==2 {print $4}')
    mem_kib=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
    log "free on /var/lib/agentbox: $((free_kib / 1024 / 1024)) GiB; memory: $((mem_kib / 1024 / 1024)) GiB"
    # ADR 0025's free-space rule for the second build VM at the default system_disk_gib of 30:
    # its disk cap (30 + 4 GiB), 2 GiB more for its output filesystem, and 10 GiB besides
    if [ "$free_kib" -lt $((46 * 1024 * 1024)) ]; then
        log "WARNING: less than 46 GiB free: ADR 0025's free-space rule may stop the Build"
    fi
    base_build_state_into line
    read -r _ before _ _ <<< "$line"
    log "newest Base Build before: $before"
    : > "$STATE/seen-build-vms"
    started=$(date +%s)
    printf '%s\n' "$started" > "$STATE/build-started"
    run agentbox build base
    wait_for_base_build "$before"
    journalctl -u "$UNIT" --no-pager > "$STATE/build-base.log" || :
    log "the Build's journal is in $STATE/build-base.log"
    local json in_vm
    capture_quiet json agentbox images --json
    in_vm=$(json_field 'next(i for i in d["images"] if i["name"] == "base")["builds"][0]["build_vm"]' "$json")
    assert_eq "the Base Build record says it ran in build VMs (its build_vm Setting)" True "$in_vm"
    local domains
    capture domains virsh list --all --name
    if grep -q '^agentbox-buildvm-' <<< "$domains"; then
        fail "a build VM is still defined after the Build: $(grep '^agentbox-buildvm-' <<< "$domains" | tr '\n' ' ')"
    fi
    log "ok: no build VM is left"
    local seen denials
    seen=$(cat "$STATE/seen-build-vms")
    log "build VMs seen while they ran: ${seen:-none}"
    assert "the build pass's VM was seen while it ran" grep -qE '^agentbox-buildvm-base-.*-build$' "$STATE/seen-build-vms"
    grep -qE '^agentbox-buildvm-base-.*-disk$' "$STATE/seen-build-vms" || \
        log "NOTE: the disk pass's build VM was not seen running (it may have been shorter than ${POLL}s between looks)"
    local domain
    while read -r domain; do
        assert "$domain's QEMU was confined by its own libvirt profile" \
            grep -qxF "summary: $domain confined=yes rule=yes" "$STATE/apparmor-evidence.txt"
    done < "$STATE/seen-build-vms"
    kernel_denials_into denials "$started"
    assert "the kernel log since the Build started can be read (so no denial in it means something)" \
        bash -c 'journalctl -k -q --no-pager --since "@$1" | grep -q .' _ "$started"
    {
        echo
        echo "== AppArmor DENIED lines in the kernel log since the Build started:"
        printf '%s\n' "${denials:-  (none)}"
        if grep -q 'log\.sock' <<< "$denials"; then echo "log-sock-denied: yes"; else echo "log-sock-denied: no"; fi
    } | tee -a "$STATE/apparmor-evidence.txt"
    assert_not_contains "AppArmor denied no build VM its virtiofsd socket" "$denials" "virtiofs.sock"
    step_end 3 "a Base Build in build VMs, AppArmor evidence recorded"
}

# --- 4. a VM --------------------------------------------------------------------------------

SSH_OPTS=()
ssh_port=

ssh_ready() {
    ssh "${SSH_OPTS[@]}" -p "$ssh_port" agent@127.0.0.1 true 2>/dev/null
}

load_ssh() {
    local json
    [ -f "$STATE/sshkey" ] || fail "no SSH key in $STATE: not a run continued from its state directory"
    capture json agentbox ssh "$VM" --json
    ssh_port=$(json_field 'd["port"]' "$json")
    SSH_OPTS=(-i "$STATE/sshkey" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=no
              -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10)
}

wait_ssh() {
    local waited=0
    until ssh_ready; do
        [ "$waited" -lt 900 ] || fail "SSH into $VM on port $ssh_port did not answer in 15 minutes (agentbox logs $VM)"
        sleep 10
        waited=$((waited + 10))
    done
    log "ok: SSH into $VM answers"
}

vm_exec() {    # vm_exec <shell script>: in a login shell in the VM, so the VM variables are set
    ssh "${SSH_OPTS[@]}" -p "$ssh_port" agent@127.0.0.1 "bash -lc $(printf %q "$1")"
}

vm_capture() {    # vm_capture <variable> <shell script>: what the script prints, logged
    # Only what the script prints comes back, between markers: a login shell may print its own
    # lines (motd, profile scripts) first.
    local _var=$1 _out _rc=0
    log "+ in $VM: $2"
    _out=$(vm_exec "printf '<<<begin>>>\\n'; $2
_r=\$?; printf '<<<end>>>\\n'; exit \$_r") || _rc=$?
    if [ "$_rc" != 0 ]; then
        printf '%s\n' "$_out"
        fail "the command in $VM failed (exit $_rc): $2"
    fi
    _out=$(printf '%s\n' "$_out" | sed -n '/^<<<begin>>>$/,/^<<<end>>>$/p' | sed '1d;$d')
    printf '%s\n' "$_out"
    printf -v "$_var" '%s' "$_out"
}

vm_expect_exit() {    # vm_expect_exit <what> <exit codes> <shell script>
    local what=$1 allowed=$2 rc=0
    log "check in $VM (expecting exit $allowed): $what: $3"
    vm_exec "$3" || rc=$?
    case ",$allowed," in
        *",$rc,"*) log "ok: $what (exit $rc)" ;;
        *) fail "check in $VM failed: $what: exit $rc, expected $allowed" ;;
    esac
}

vm_bridge_into() {    # vm_bridge_into <bridge variable> <address variable>: the VM network's bridge and the Host's address on it
    local _xml _br _addr
    _xml=$(virsh net-dumpxml "agentbox-$VM") || fail "virsh net-dumpxml agentbox-$VM failed"
    _br=$(printf '%s' "$_xml" | python3 -c 'import sys, xml.etree.ElementTree as E; print(E.fromstring(sys.stdin.read()).find("bridge").get("name"))') \
        || fail "the network agentbox-$VM names no bridge"
    _addr=$(ip -4 -o addr show dev "$_br" | awk '{split($4, a, "/"); print a[1]; exit}')
    [ -n "$_addr" ] || fail "the bridge $_br has no IPv4 address"
    printf -v "$1" '%s' "$_br"
    printf -v "$2" '%s' "$_addr"
}

vm_check_apparmor() {    # the VM's QEMU confined, and virt-aa-helper listing its disks and fw_cfg files
    local domain=agentbox-$VM uuid paths path tries=0
    until collect_apparmor_evidence "$domain"; do
        tries=$((tries + 1))
        [ "$tries" -lt 10 ] || fail "no QEMU process or AppArmor profile for $domain"
        sleep 3
    done
    assert "$domain's QEMU is confined by its own libvirt profile" \
        bash -c "tail -n 1 \"\$1\" | grep -qE '^summary: $domain confined=yes '" _ "$STATE/apparmor-evidence.txt"
    uuid=$(virsh domuuid "$domain" | tr -d '[:space:]')
    paths=$(virsh dumpxml "$domain" | python3 -c '
import sys, xml.etree.ElementTree as E
d = E.fromstring(sys.stdin.read())
for e in d.iter("entry"):
    if e.get("file"):
        print(e.get("file"))
for s in d.iter("source"):
    if s.get("file"):
        print(s.get("file"))
') || fail "virsh dumpxml $domain failed"
    {
        echo "--- the files $domain names (fw_cfg files and disks), and whether virt-aa-helper lists them:"
        while read -r path; do
            [ -n "$path" ] || continue
            if grep -qF "\"$path\"" "/etc/apparmor.d/libvirt/libvirt-$uuid.files"; then
                echo "virt-aa-helper-lists: yes $path"
            else
                echo "virt-aa-helper-lists: no $path"
            fi
        done <<< "$paths"
    } | tee -a "$STATE/apparmor-evidence.txt"
    assert_contains "the domain names fw_cfg files under /var/lib/agentbox" "$paths" "/var/lib/agentbox/vm-"
}

step_create_vm() {
    step_begin 4 "create and start a VM"
    run agentbox create "$VM" --memory-mib 4096 --data-disk-gib 20
    [ -f "$STATE/sshkey" ] || run ssh-keygen -q -t ed25519 -N '' -C "Agent Box host test" -f "$STATE/sshkey"
    run agentbox add-ssh-key "$VM" "$STATE/sshkey.pub"
    run agentbox set-ssh "$VM" on
    run agentbox start "$VM"
    load_ssh
    wait_ssh
    vm_check_apparmor
    step_end 4 "a VM starts, confined, and SSH answers"
}

# --- 5.-7. from inside the VM, Activity, Control Room, import -------------------------------

vm_network_checks() {    # the resolver, the proxy and the direct-IP refusal
    local gw nameserver resolved name blocked br hostaddr via table
    vm_bridge_into br hostaddr
    log "the VM network: bridge $br, the Host's address $hostaddr"
    vm_capture gw 'ip route show default | awk "{print \$3; exit}"'
    assert_eq "the VM's default gateway is the Host on its bridge" "$hostaddr" "$gw"
    vm_capture nameserver 'awk "/^nameserver/ {print \$2; exit}" /etc/resolv.conf'
    assert_eq "the VM's resolver is the Host" "$hostaddr" "$nameserver"
    name=host-test-$(openssl rand -hex 6).com
    vm_capture resolved "getent hosts $name | awk '{print \$1; exit}'"
    assert_eq "DNS answers every name with the Host ($name)" "$hostaddr" "$resolved"
    vm_expect_exit "the proxy lets github.com through" 0 'curl -sS --max-time 60 -o /dev/null https://github.com'
    # the proxy refuses with a TLS alert (exit 35) or holds the name past the timeout (28)
    vm_expect_exit "the proxy does not let example.net through" 28,35 'curl -sS --max-time 15 -o /dev/null https://example.net'
    capture blocked agentbox blocked "$VM" --json
    assert "agentbox blocked lists example.net (held or refused by the proxy)" \
        python3 -c 'import json, sys; sys.exit(0 if any(r.get("domain") == "example.net" for r in json.loads(sys.argv[1])) else 1)' "$blocked"
    # a direct IP: the Host itself reaches it, the VM's packets to it are dropped
    expect_exit "the Host reaches $DIRECT_IP on 443 (else the VM's refusal proves nothing)" 0 \
        curl -ksS --max-time 15 -o /dev/null "https://$DIRECT_IP/"
    vm_capture via "ip route get $DIRECT_IP | sed -n 's/.* via \\([^ ]*\\) .*/\\1/p'"
    assert_eq "a direct IP leaves the VM through the Host" "$hostaddr" "$via"
    capture_quiet table nft list table inet agentbox_vm
    assert_contains "the kernel's agentbox_vm drops what $br sends to other addresses than the Host" \
        "$table" "iifname \"$br\" ip daddr != $hostaddr drop"
    vm_expect_exit "a direct IP is dropped (a timeout, not a refusal from elsewhere)" 28 \
        "curl -ksS --connect-timeout 10 --max-time 15 -o /dev/null https://$DIRECT_IP/"
}

control_room_answers() {    # control_room_answers [ip netns exec NS] <url>: agentbox-web answers there
    local headers
    headers=$("$@" 2>/dev/null) || return 1
    grep -qiE '^server: agentbox-web' <<< "$headers"
}

check_listeners() {    # check_listeners <port> <address>: only agentbox-web listens on the port, only there
    local port=$1 addr=$2 out line local_addr pid
    capture out ss -ltnpH "sport = :$port"
    [ -n "$out" ] || fail "nothing listens on TCP $port"
    while read -r line; do
        local_addr=$(awk '{print $4}' <<< "$line")
        [ "$local_addr" = "$addr:$port" ] || fail "TCP $port listens on $local_addr; only $addr:$port is expected"
        pid=$(grep -oE 'pid=[0-9]+' <<< "$line" | head -1 | cut -d= -f2 || :)
        [ -n "$pid" ] || fail "ss names no process for $local_addr"
        grep -q 'agentbox-web\.service' "$PROC/$pid/cgroup" || \
            fail "the listener on $local_addr (pid $pid) is not agentbox-web.service: $(cat "$PROC/$pid/cgroup" 2>&1)"
    done <<< "$out"
    log "ok: only agentbox-web.service listens on TCP $port, only on $addr"
}

host_addresses() {    # this VM's global IPv4 addresses
    ip -4 -o addr show scope global | awk '{split($4, a, "/"); print a[1]}'
}

check_vm_secret() {    # a VM secret arrives in a login shell; its value never reaches the log
    log "--- a VM secret"
    local secret got envout want
    secret=$(openssl rand -hex 16)
    (umask 077; printf '%s\n' "$secret" > "$STATE/secret")
    run_stdin "$STATE/secret" agentbox set-secret "$VM" HOST_TEST_SECRET
    rm -f "$STATE/secret"
    run agentbox restart "$VM"
    wait_ssh
    # only its hash comes back, so the value never reaches the log
    vm_capture got 'printf %s "$HOST_TEST_SECRET" | sha256sum | cut -d" " -f1'
    want=$(printf %s "$secret" | sha256sum | cut -d' ' -f1)
    assert_eq "the VM secret arrives in a login shell (its sha256)" "$want" "$got"
    capture_quiet envout agentbox env "$VM"
    case $envout in
        *"$secret"*) fail "agentbox env shows the secret's value (its output is not logged for that reason)" ;;
    esac
    log "ok: agentbox env never shows the secret's value"
    printf '%s\n' "$envout"
    assert_contains "agentbox env names the secret" "$envout" "HOST_TEST_SECRET"
}

step_vm_checks() {
    step_begin 5 "from inside the VM: DNS, the proxy, a direct IP, a VM secret; Activity"
    vm_network_checks

    check_vm_secret

    log "--- Activity in its journald namespace"
    log "+ journalctl --namespace=agentbox > $STATE/activity.txt"
    journalctl --namespace=agentbox --no-pager -o cat > "$STATE/activity.txt" || fail "no Activity journal (journalctl --namespace=agentbox failed)"
    tail -n 20 "$STATE/activity.txt"
    assert "Activity has entries" test -s "$STATE/activity.txt"
    assert "Activity records the VM" grep -qF "$VM" "$STATE/activity.txt"
    assert "Activity records the secret by name" grep -qF "HOST_TEST_SECRET" "$STATE/activity.txt"
    step_end 5 "the VM's resolver, proxy, direct-IP drop and secret; Activity"

    step_begin 6 "the Control Room on loopback, and on loopback only"
    local port addr
    port=$(web_port)
    wait_until "agentbox-web answers on https://127.0.0.1:$port/" 60 \
        control_room_answers curl -ksS --max-time 10 -o /dev/null -D - "https://127.0.0.1:$port/"
    check_listeners "$port" 127.0.0.1
    for addr in $(host_addresses); do
        expect_exit "the Control Room is refused on this VM's address $addr" 7 \
            curl -ksS --max-time 10 -o /dev/null "https://$addr:$port/"
    done
    step_end 6 "the Control Room on loopback only"

    step_begin 7 "agentbox import"
    mkdir -p "$STATE/import-src"
    printf 'hello from the Host test\n' > "$STATE/import-src/hello.txt"
    run agentbox import "$VM" "$STATE/import-src"
    local read_back denials
    vm_capture read_back 'cat ~/code/import-src/hello.txt'
    assert_eq "the imported file is in the VM" "hello from the Host test" "$read_back"
    vm_check_apparmor
    kernel_denials_into denials "$(cat "$STATE/build-started")"
    {
        echo
        echo "== AppArmor DENIED lines since the Build until after the import:"
        printf '%s\n' "${denials:-  (none)}"
    } | tee -a "$STATE/apparmor-evidence.txt"
    assert_not_contains "AppArmor denied nothing under /var/lib/agentbox, under any profile (QEMU's, virt-aa-helper's)" "$denials" "/var/lib/agentbox/"
    step_end 7 "agentbox import, and no AppArmor denial under /var/lib/agentbox"
}

# --- QEMU's files group, units, the nftables.service drop-in ------------------------------------

check_qemu_group_members() {    # libvirt-qemu alone, as a member and by primary group
    local line members gid others
    line=$(getent group agentbox-qemu) || fail "no group agentbox-qemu: the .deb's sysusers file did not run"
    log "group: $line"
    members=$(cut -d: -f4 <<< "$line")
    gid=$(cut -d: -f3 <<< "$line")
    assert_eq "agentbox-qemu has no member but libvirt-qemu" "libvirt-qemu" "$members"
    others=$(getent passwd | awk -F: -v g="$gid" '$4 == g {print $1}' | tr '\n' ' ')
    others=${others% }
    assert_eq "no user has agentbox-qemu as primary group (getent group does not list those)" "" "$others"
}

step_qemu_files_group() {
    step_begin qemu-group "QEMU's files group agentbox-qemu"
    local owner warnings
    check_qemu_group_members
    # libvirt's dynamic ownership gives a running VM's disks QEMU's user and qemu.conf's group,
    # kvm (the user's primary group is libvirt-qemu); hostfacts' qemu_group must be that group
    owner=$(stat -c %U:%G "/var/lib/agentbox/vms/$VM-system.qcow2") || fail "no System disk of $VM"
    assert_eq "libvirt gives $VM's System disk libvirt-qemu:kvm, hostfacts' qemu_user and qemu_group" \
        "libvirt-qemu:kvm" "$owner"
    host_warnings_into warnings
    assert_not_contains "agentbox status sees the group unshared" "$warnings" "qemu_files_group_shared"
    local file=/var/lib/agentbox/host-test-readable
    install -m 0640 -o root -g agentbox-qemu /dev/null "$file"
    printf 'readable by agentbox-qemu\n' > "$file"
    assert_eq "QEMU's user reads a 0640 file of agentbox-qemu" "readable by agentbox-qemu" \
        "$(runuser -u libvirt-qemu -- cat "$file")"
    chmod 0600 "$file"
    expect_exit "QEMU's user is refused a 0600 file (cat exits 1)" 1 runuser -u libvirt-qemu -- cat "$file"
    rm -f "$file"
    step_end qemu-group "agentbox-qemu holds libvirt-qemu only"
}

step_units_ordering() {
    step_begin units "libvirt-guests, nftables.service and sockets.target"
    local enabled
    enabled=$(systemctl is-enabled libvirt-guests.service 2>&1) || :
    assert_eq "libvirt-guests.service is enabled" "enabled" "$enabled"
    log "--- /etc/default/libvirt-guests (the libvirt package's, which setup leaves alone)"
    cat /etc/default/libvirt-guests 2>/dev/null || echo "  (no such file)"
    log "--- systemd-analyze critical-chain nftables.service"
    systemd-analyze critical-chain nftables.service || :
    log "--- systemctl show nftables.service, sockets.target, agentbox-ports.service"
    systemctl show nftables.service -p After -p Before -p WantedBy -p RequiredBy -p DropInPaths || :
    systemctl show sockets.target -p After -p Before || :
    systemctl show agentbox-ports.service -p After -p Before || :
    assert "nftables.service has the .deb's drop-in" \
        bash -c 'systemctl show -p DropInPaths --value nftables.service | grep -q /usr/lib/systemd/system/nftables.service.d/agentbox.conf'
    assert "agentbox-ports.service is ordered before sockets.target" \
        bash -c 'systemctl show -p Before --value agentbox-ports.service | grep -qw sockets.target'
    log "--- this boot's start times (monotonic)"
    journalctl -b --no-pager -o short-monotonic -u nftables.service -u sockets.target \
        -u agentbox-ports.service -u agentbox-vmnet.service || :
    step_end units "libvirt-guests enabled, the drop-in and the ordering in place"
}

nft_table_matches_file() {    # nft_table_matches_file <what> <table> <file>: the kernel has exactly what the file loads
    # The file is loaded into an empty network namespace of its own, with the same nft and
    # kernel, and the two listings must be the same text.
    local what=$1 table=$2 file=$3 ns=hostcmp-$RUNID kernel expected rc=0
    [ -f "$file" ] || fail "$what: $file is missing"
    log "check: $what (inet $table in the kernel against $file)"
    kernel=$(nft list table inet "$table" 2>&1) || fail "$what: inet $table is not loaded in the kernel: $kernel"
    if ip netns list | awk '{print $1}' | grep -xF "$ns" >/dev/null; then ip netns del "$ns"; fi
    ip netns add "$ns" || fail "$what: cannot make the network namespace $ns to compare in"
    expected=$(ip netns exec "$ns" sh -c 'nft -f "$1" && nft list table inet "$2"' sh "$file" "$table" 2>&1) || rc=$?
    ip netns del "$ns" || :
    [ "$rc" = 0 ] || fail "$what: $file does not load in an empty network namespace: $expected"
    if [ "$kernel" != "$expected" ]; then
        log "--- inet $table as $file loads it (in an empty network namespace):"
        printf '%s\n' "$expected"
        log "--- inet $table in the kernel:"
        printf '%s\n' "$kernel"
        log "--- the difference (file, then kernel):"
        diff <(printf '%s\n' "$expected") <(printf '%s\n' "$kernel") || :
        fail "$what: the kernel's inet $table is not what $file loads"
    fi
    log "ok: $what"
}

own_tables_loaded() {    # own_tables_loaded <when>
    nft_table_matches_file "inet agentbox_vm is loaded as the file says $1" agentbox_vm /etc/agentbox/vm-input.nft
    nft_table_matches_file "inet agentbox_ports is loaded as the file says $1" agentbox_ports /etc/agentbox/ports.nft
}

step_nftables_dropin() {
    step_begin nftables "the nftables.service drop-in brings both own tables back after a flush"
    local mark=hosttest_$RUNID op flushed
    log "nftables.service is $(systemctl is-enabled nftables.service 2>&1 || :) and $(systemctl is-active nftables.service 2>&1 || :)"
    log "--- /etc/nftables.conf, its first lines:"
    head -n 5 /etc/nftables.conf || :
    own_tables_loaded "before nftables.service is touched"
    # A table of this run's own shows whether the operation flushed the ruleset; the second
    # restart and the stop flush it whatever the configuration (nftables.service's ExecStop),
    # so the check cannot pass with nothing flushed.
    FLUSHED=1
    for op in restart restart reload stop; do
        run nft add table inet "$mark"
        run systemctl "$op" nftables.service
        if nft list table inet "$mark" >/dev/null 2>&1; then flushed=no; else flushed=yes; fi
        log "systemctl $op nftables.service flushed the ruleset: $flushed"
        own_tables_loaded "after systemctl $op nftables.service"
        nft delete table inet "$mark" 2>/dev/null || :
        case $op in
            stop) assert_eq "the stop flushed the ruleset (so the drop-in was needed)" yes "$flushed" ;;
        esac
    done
    log "the flush took ufw's and libvirt's own rules too; ufw is enabled again to make its rules again"
    if ufw status | head -1 | grep 'Status: active' >/dev/null; then
        UFW_OFF_BY_US=1
        run ufw --force disable
        run ufw --force enable
        UFW_OFF_BY_US=0
        assert "ufw's rules are in the kernel again" bash -c 'iptables -S ufw-user-input >/dev/null'
    fi
    log "libvirt's network rules come back with the next boot (nothing before it needs them)"
    step_end nftables "both own tables back after restart, reload and stop of nftables.service"
}

# --- 8./9. reboot and poweroff ------------------------------------------------------------------

write_resume_unit() {    # the one-shot unit that runs this script again at the next boot
    # STATE holds only plain characters (check_state_dir), so nothing needs quoting. It runs
    # after the services the checks need, and is not ordered after multi-user.target, which
    # it is wanted by (that would be an ordering cycle); Type=exec, so the boot does not wait
    # for the whole continued run.
    cat > "$UNIT_DIR/$RESUME_UNIT" <<UNIT
[Unit]
Description=Agent Box host test: continue after the reboot or poweroff
Wants=network-online.target
After=network-online.target libvirtd.service libvirt-guests.service agentbox-vmnet.service agentbox-ports.service agentbox-web.service
ConditionPathExists=$STATE/phase

[Service]
Type=exec
ExecStart=$SELF --resume --state $STATE
StandardOutput=journal+console
StandardError=journal+console

[Install]
WantedBy=multi-user.target
UNIT
    log "--- $UNIT_DIR/$RESUME_UNIT"
    cat "$UNIT_DIR/$RESUME_UNIT"
    run systemctl daemon-reload
    run systemctl enable "$RESUME_UNIT"
}

forget_resume_unit() {
    systemctl disable "$RESUME_UNIT" >/dev/null 2>&1 || :
    rm -f "$UNIT_DIR/$RESUME_UNIT"
    systemctl daemon-reload >/dev/null 2>&1 || :
}

set_phase() {
    printf '%s\n' "$1" > "$STATE/phase"
    log "phase: $1"
}

vm_runs_unsaved() {    # before the Host goes down: the VM runs and has no managed save
    local json state info
    capture_quiet json agentbox status --json
    state=$(json_field "d.get('$VM', {}).get('state', 'missing')" "$json")
    assert_eq "$VM runs before the Host goes down" running "$state"
    capture info virsh dominfo "agentbox-$VM"
    assert "$VM has no managed save before the Host goes down" grep -qE '^Managed save:[[:space:]]+no' <<< "$info"
    log "libvirt-guests' settings that decide what happens to it:"
    grep -E '^[[:space:]]*(ON_BOOT|ON_SHUTDOWN|SHUTDOWN_TIMEOUT|PARALLEL_SHUTDOWN|URIS)=' /etc/default/libvirt-guests 2>/dev/null \
        || log "  (none set in /etc/default/libvirt-guests: libvirt-guests' defaults apply)"
    # libvirt-guests.sh's own default is shutdown; only another value set here is worth a word
    local on_shutdown
    on_shutdown=$(sed -nE 's/^[[:space:]]*ON_SHUTDOWN="?([^"[:space:]]*)"?.*/\1/p' /etc/default/libvirt-guests 2>/dev/null | tail -n 1) || on_shutdown=
    if [ -n "$on_shutdown" ] && [ "$on_shutdown" != shutdown ]; then
        log "WARNING: ON_SHUTDOWN=$on_shutdown: if libvirt-guests suspends the VM instead of shutting it down, the next check fails"
    fi
}

judge_guests_journal() {    # judge_guests_journal <domain> <what libvirt-guests itself logged> <its machine scope's lines>
    # Only the lines of its own processes (_SYSTEMD_UNIT): systemd's own lines about the unit
    # carry its description, "Suspend/Resume Running libvirt Guests" on Ubuntu. On Ubuntu 26.04
    # libvirt-guests is ordered after libvirtd.socket only, so libvirtd.service stops beside it
    # and its last lookup of the guest's name fails: no "complete" line. Then the domain's
    # machine scope in the boot that ended decides: QEMU ended by itself (Deactivated
    # successfully) after the shutdown began, and systemd logged no kill of it. That shows QEMU
    # exited on its own (the domain destroys itself on the guest's poweroff), not that the
    # guest's filesystems were clean; qemu-img check after it sees only the qcow2 structure.
    local domain=$1 text=$2 scope=${3:-}
    log "--- what libvirt-guests.service's processes logged in the boot that ended:"
    printf '%s\n' "${text:-  (nothing)}"
    [ -n "$text" ] || fail "libvirt-guests logged nothing in the boot that ended: it did not shut $domain down"
    local words=${text//"$domain"/}    # the words only: a domain's name may hold "kill" or "save"
    if grep -qiE 'suspend|managed ?save|saving' <<< "$words"; then
        fail "libvirt-guests saved $domain instead of shutting it down (ON_SHUTDOWN=suspend?): the journal is above"
    fi
    if grep -qiE 'timed out|timeout|fail|forc|destroy|kill' <<< "$words"; then
        fail "libvirt-guests reported a timeout, a failure or a forced stop: the journal is above"
    fi
    if grep -F "$domain" <<< "$text" | grep -iE 'complete' >/dev/null; then
        log "ok: libvirt-guests shut $domain down, without a save, a timeout or a forced stop"
        return 0
    fi
    log "--- $domain's machine scope in the boot that ended:"
    printf '%s\n' "${scope:-  (nothing)}"
    if grep -F "$domain" <<< "$text" | grep -iE 'starting shutdown' >/dev/null \
            && grep -F 'Deactivated successfully' <<< "$scope" >/dev/null \
            && ! grep -E 'Killing process|SIGKILL|SIGTERM|Failed with result' <<< "$scope" >/dev/null; then
        log "ok: libvirt-guests began $domain's shutdown and QEMU ended by itself, without a save, a timeout or a kill (no 'complete' line: libvirtd stopped beside libvirt-guests)"
        return 0
    fi
    fail "libvirt-guests logged no completed shutdown of $domain (a line naming it and 'complete', or its start and a machine scope that ended by itself): the journal is above"
}

vm_shut_down_cleanly() {    # after the boot: the VM is off, not saved, its disks clean
    local when=$1 json state info bootlog scope last
    capture_quiet json agentbox status --json
    state=$(json_field "d.get('$VM', {}).get('state', 'missing')" "$json")
    assert_eq "$VM is shut off after the $when (agentbox status)" "shut off" "$state"
    capture info virsh dominfo "agentbox-$VM"
    assert "$VM has no managed save after the $when" grep -qE '^Managed save:[[:space:]]+no' <<< "$info"
    virsh domstate --reason "agentbox-$VM" || :
    assert "the journal kept the boot that ended" bash -c 'journalctl --list-boots --no-pager | grep -qE "^[[:space:]]*-1[[:space:]]"'
    log "--- libvirt-guests.service in the boot that ended, systemd's lines included:"
    journalctl -b -1 -u libvirt-guests.service --no-pager -o short-iso || :
    bootlog=$(journalctl -b -1 _SYSTEMD_UNIT=libvirt-guests.service --no-pager -o cat) || bootlog=
    # the domain's last machine scope in that boot (machine-qemu\x2d<id>\x2d<domain>.scope, one per start)
    scope=$(journalctl -b -1 -u 'machine-qemu*' --no-pager -o cat | grep -F "$(systemd-escape "agentbox-$VM").scope") || scope=
    last=$(grep -oE 'machine-qemu\\x2d[0-9]+\\x2d' <<< "$scope" | tail -n 1) || last=
    [ -z "$last" ] || scope=$(grep -F "$last" <<< "$scope")
    judge_guests_journal "agentbox-$VM" "$bootlog" "$scope"
    run qemu-img check "/var/lib/agentbox/vms/$VM-system.qcow2"
    run qemu-img check "/var/lib/agentbox/vms/$VM-data.qcow2"
}

step_reboot() {
    step_begin 8 "reboot the Host"
    run agentbox status
    vm_runs_unsaved
    set_phase after-reboot
    write_resume_unit
    STOPPING_FOR=reboot
    log "+ systemctl reboot --no-block"
    systemctl reboot --no-block || { STOPPING_FOR=; fail "systemctl reboot --no-block failed"; }
    sleep 600
    STOPPING_FOR=
    fail "the Host did not reboot (systemctl reboot --no-block returned, it is still up)"
}

after_boot_common() {
    forget_resume_unit
    log "system state: $(systemctl is-system-running 2>/dev/null || :)"
    wait_unit agentbox-ports.service 120
    wait_unit agentbox-vmnet.service 120
    wait_unit agentbox-web.service 120
}

run_after_reboot() {
    step_begin 8 "after the reboot: libvirt-guests, the VM network rules and agentbox status"
    after_boot_common
    own_tables_loaded "after the reboot"
    run agentbox status
    local warnings
    host_warnings_into warnings
    assert_not_contains "no Host-firewall warning after the reboot" "$warnings" "host_firewall"
    vm_shut_down_cleanly reboot
    run agentbox start "$VM"
    load_ssh
    wait_ssh
    vm_network_checks
    step_end 8 "a reboot: VM shut down by libvirt-guests, rules back, the VM's network refuses again"
}

step_shutdown() {
    step_begin 9 "power off the Host"
    vm_runs_unsaved
    set_phase after-shutdown
    write_resume_unit
    STOPPING_FOR=poweroff
    log "+ systemctl poweroff --no-block"
    systemctl poweroff --no-block || { STOPPING_FOR=; fail "systemctl poweroff --no-block failed"; }
    sleep 600
    STOPPING_FOR=
    fail "the Host did not power off (systemctl poweroff --no-block returned, it is still up)"
}

run_after_shutdown() {
    step_begin 9 "after the poweroff: libvirt-guests shut the VM down cleanly"
    after_boot_common
    own_tables_loaded "after the poweroff"
    vm_shut_down_cleanly poweroff
    step_end 9 "a poweroff: VM shut down by libvirt-guests, disks clean"
}

# --- 10. Network mode ---------------------------------------------------------------------------

# Names of this run's own, so nothing that was there before is touched: never "abox-*", which
# Agent Box's rules treat as a VM bridge.
netns_names() {
    NS_HOME=hthome-$RUNID
    NS_OUT=htout-$RUNID
    LINK_HOME=hth$RUNID
    LINK_OUT=hto$RUNID
}

make_netns() {    # make_netns <name>: refuses one that exists
    if ip netns list | awk '{print $1}' | grep -xF "$1" >/dev/null; then
        fail "a network namespace $1 exists already: not this run's, so it is left alone"
    fi
    run ip netns add "$1"
    echo "$1" >> "$STATE/netns-made"
}

make_veth() {    # make_veth <host side> <namespace>: the peer is <host side>p in the namespace
    if ip link show "$1" >/dev/null 2>&1; then
        fail "a link $1 exists already: not this run's, so it is left alone"
    fi
    run ip link add "$1" type veth peer name "${1}p"
    run ip link set "${1}p" netns "$2"
}

netns_cleanup() {    # only the namespaces this run made; their veth pairs go with them
    local ns
    [ -f "$STATE/netns-made" ] || return 0
    while read -r ns; do
        [ -n "$ns" ] || continue
        log "+ ip netns del $ns"
        ip netns del "$ns" 2>/dev/null || :
    done < "$STATE/netns-made"
    rm -f "$STATE/netns-made"
}

start_probe() {    # start_probe <address> <port>: a plain HTTP listener, the outside's positive control
    mkdir -p "$STATE/probe"
    python3 -m http.server --bind "$1" --directory "$STATE/probe" "$2" >/dev/null 2>&1 &
    PROBE_PID=$!
    wait_until "the probe listener on $1:$2" 30 curl -sS --max-time 3 -o /dev/null "http://$1:$2/"
}

stop_probe() {
    [ -z "$PROBE_PID" ] || kill "$PROBE_PID" 2>/dev/null || :
    PROBE_PID=
}

step_network_mode() {
    step_begin 10 "Network mode: the Control Room reachable from the home network and refused from elsewhere"
    netns_names
    log "The home network and the outside are two network namespaces on this same VM ($NS_HOME, $NS_OUT), not two machines."
    local prefix home_client port outside_host=198.51.100.1 outside_client=198.51.100.20 probe=18081 table warnings
    prefix=$(python3 -c 'import ipaddress, sys; print(ipaddress.ip_network(sys.argv[1]).prefixlen)' "$HOME_NETWORK")
    home_client=$(python3 -c 'import ipaddress, sys; print(ipaddress.ip_network(sys.argv[1]).network_address + 20)' "$HOME_NETWORK")
    port=$(web_port)
    make_netns "$NS_HOME"
    make_netns "$NS_OUT"
    make_veth "$LINK_HOME" "$NS_HOME"
    make_veth "$LINK_OUT" "$NS_OUT"
    run ip addr add "$BIND/$prefix" dev "$LINK_HOME"
    run ip link set "$LINK_HOME" up
    run ip -n "$NS_HOME" addr add "$home_client/$prefix" dev "${LINK_HOME}p"
    run ip -n "$NS_HOME" link set "${LINK_HOME}p" up
    run ip -n "$NS_HOME" link set lo up
    run ip addr add "$outside_host/24" dev "$LINK_OUT"
    run ip link set "$LINK_OUT" up
    run ip -n "$NS_OUT" addr add "$outside_client/24" dev "${LINK_OUT}p"
    run ip -n "$NS_OUT" link set "${LINK_OUT}p" up
    run ip -n "$NS_OUT" link set lo up
    run ip -n "$NS_OUT" route add "$BIND" via "$outside_host"
    local curl_home=(ip netns exec "$NS_HOME" curl -ksS --connect-timeout 10 --max-time 15 -o /dev/null)
    local curl_out=(ip netns exec "$NS_OUT" curl -ksS --connect-timeout 10 --max-time 15 -o /dev/null)

    NETWORK_MODE_ON=1
    run agentbox setup --mode network --bind "$BIND" --home-network "$HOME_NETWORK" \
        --web-port "$port" --owner-user "$OWNER" --force
    wait_until "agentbox-web answers on https://$BIND:$port/" 60 \
        control_room_answers curl -ksS --max-time 5 -o /dev/null -D - "https://$BIND:$port/"
    check_listeners "$port" "$BIND"
    nft_table_matches_file "the Own table is loaded as ports.nft says, in Network mode" agentbox_ports /etc/agentbox/ports.nft
    capture table nft list table inet agentbox_ports
    assert_contains "the Own table lets the home network in" "$table" "ip saddr $HOME_NETWORK"
    host_warnings_into warnings
    assert_not_contains "agentbox status finds the Own table loaded" "$warnings" "port_rules_not_loaded"
    assert_not_contains "the Adapter told ufw the home network's openings" "$warnings" "host_firewall"
    log "--- ufw in Network mode"
    ufw status verbose || :

    log "--- the Own table alone: ufw off for a moment"
    UFW_OFF_BY_US=1
    run ufw --force disable
    start_probe "$BIND" "$probe"
    expect_exit "positive control: the outside reaches $BIND at all (the probe listener on $probe)" 0 \
        ip netns exec "$NS_OUT" curl -sS --connect-timeout 10 --max-time 15 -o /dev/null "http://$BIND:$probe/"
    stop_probe
    expect_exit "the home network reaches the Control Room (Own table alone)" 0 "${curl_home[@]}" "https://$BIND:$port/"
    expect_exit "the Own table alone refuses the outside (exit 7: its reject)" 7 "${curl_out[@]}" "https://$BIND:$port/"
    run ufw --force enable
    UFW_OFF_BY_US=0
    assert_eq "ufw is active again" "Status: active" "$(ufw status | head -1)"

    log "--- with ufw active, as a Host runs (the probe above showed the outside reaches $BIND)"
    wait_until "the home network reaches the Control Room (ufw active)" 30 \
        control_room_answers ip netns exec "$NS_HOME" curl -ksS --max-time 5 -o /dev/null -D - "https://$BIND:$port/"
    expect_exit "the outside does not reach the Control Room (ufw active: refused or dropped)" 7,28 \
        "${curl_out[@]}" "https://$BIND:$port/"

    log "--- back to Local-only"
    run agentbox setup --mode local --web-port "$port" --owner-user "$OWNER" --force
    NETWORK_MODE_ON=0
    wait_until "agentbox-web answers on https://127.0.0.1:$port/ again" 60 \
        control_room_answers curl -ksS --max-time 5 -o /dev/null -D - "https://127.0.0.1:$port/"
    check_listeners "$port" 127.0.0.1
    expect_exit "the home network no longer reaches the Control Room" 7,28 "${curl_home[@]}" "https://$BIND:$port/"
    nft_table_matches_file "the Own table is loaded as ports.nft says, in Local-only" agentbox_ports /etc/agentbox/ports.nft
    netns_cleanup
    step_end 10 "Network mode: home network in, outside refused, with ufw and by the Own table alone"
}

# --- the run --------------------------------------------------------------------------------

main() {
    parse_args "$@"
    guards
    if [ "$RESUME" = 0 ]; then
        [ "$THROWAWAY" = 1 ] || \
            fail "give --throwaway-vm to confirm this VM is a throwaway one: the run enables ufw, flushes the firewall, reboots and powers it off; nothing was changed"
        [ -n "$DEB" ] || { usage >&2; fail "no .deb given"; }
        [ -f "$DEB" ] || fail "no such file: $DEB"
        [ ! -f "$HOST_JSON" ] || \
            fail "this is no fresh Host ($HOST_JSON exists): run it on a fresh Ubuntu 26.04 VM, or a snapshot of one"
        if [ -z "$BIND" ]; then
            BIND=$(python3 -c 'import ipaddress, sys; print(ipaddress.ip_network(sys.argv[1]).network_address + 10)' "$HOME_NETWORK" 2>/dev/null) \
                || fail "--home-network: not a network: $HOME_NETWORK"
        fi
        check_inputs
        resolve_owner
    fi
    check_state_dir
    local phase=
    [ -f "$STATE/phase" ] && phase=$(cat "$STATE/phase")
    if [ "$RESUME" = 1 ]; then
        [ -n "$phase" ] || fail "--resume, but $STATE holds no run to continue"
        [ -f "$STATE/config" ] || fail "--resume, but $STATE has no config"
        # shellcheck disable=SC1091
        . "$STATE/config"
    else
        [ -z "$phase" ] || fail "$STATE holds a run at phase '$phase': continue it with --resume, or give a new --state"
        RUNID=$(od -An -N3 -tx1 /dev/urandom | tr -d ' \n')
        {
            printf 'VM=%q\nHOME_NETWORK=%q\nBIND=%q\nOWNER=%q\n' "$VM" "$HOME_NETWORK" "$BIND" "$OWNER"
            printf 'DIRECT_IP=%q\nNO_REBOOT=%q\nRUNID=%q\n' "$DIRECT_IP" "$NO_REBOOT" "$RUNID"
        } > "$STATE/config"
        : > "$STATE/host-test.log"
        : > "$STATE/steps"
        rm -f "$STATE/result" "$STATE/apparmor-evidence.txt"
    fi
    LOG=$STATE/host-test.log

    # Everything below goes to the log as well as to the terminal.
    exec > >(tee -a "$LOG") 2>&1
    TEEING=1
    trap 'on_err $? $LINENO "$BASH_COMMAND"' ERR
    trap 'on_exit $?' EXIT

    log "host-test: $(grep -h '^PRETTY_NAME=' /etc/os-release) on $(uname -m), $(systemd-detect-virt) with KVM"
    log "state and log: $STATE; run $RUNID; VM $VM; owner $OWNER; home network $HOME_NETWORK, bind $BIND; direct IP $DIRECT_IP; no-reboot $NO_REBOOT"

    if [ "$RESUME" = 0 ]; then
        install -m 0755 "$(readlink -f "$0")" "$STATE/host-test.sh"
        install -m 0644 "$DEB" "$STATE/$(basename "$DEB")"
        printf '%s\n' "$(basename "$DEB")" > "$STATE/deb-name"
    else
        systemctl disable "$RESUME_UNIT" >/dev/null 2>&1 || :
        log "resuming the run at phase: $phase"
    fi
    SELF=$STATE/host-test.sh
    DEB_FILE=$STATE/$(cat "$STATE/deb-name")

    case $phase in
        "")
            step_install
            step_setup_ufw_inactive
            step_setup_ufw_active
            step_build_base
            step_create_vm
            step_vm_checks
            step_qemu_files_group
            step_units_ordering
            step_nftables_dropin
            if [ "$NO_REBOOT" = 1 ]; then
                step_skipped 8 "the Host reboot (--no-reboot)"
                step_skipped 9 "the Host poweroff and libvirt-guests (--no-reboot)"
                step_network_mode
                finish
            fi
            step_reboot
            ;;
        after-reboot)
            run_after_reboot
            step_shutdown
            ;;
        after-shutdown)
            run_after_shutdown
            step_network_mode
            finish
            ;;
        *)
            fail "unknown phase: $phase"
            ;;
    esac
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
