#!/usr/bin/env bash
# The whole Host on Ubuntu 26.04, by hand (#318, ADR 0031): installs the .deb from a file and
# checks every step a container cannot: agentbox setup with ufw inactive and active, a Base
# Build in real build VMs (recording the AppArmor evidence around their virtiofsd and log
# sockets), a VM that boots with its resolver, proxy, VM secrets, Activity, the Control Room
# and import, a Host reboot, a Host shutdown with libvirt-guests, and Network mode's rules
# from a home network and from outside it. Every command and its output go to the log.
#
#   deb/host-test.sh [options] <agentbox_*.deb>
#
# It changes the machine it runs on (it is the Host under test), so it refuses anything but
# a root shell on a Ubuntu 26.04 VM with /dev/kvm: run it on a throwaway VM with nested KVM,
# never on a real Host or laptop. It stops at the first failed check. Two steps reboot or
# power off the VM and continue by themselves after it is up again: an enabled one-shot
# systemd unit runs the script from the state directory with --resume (so a poweroff needs
# the VM started again by hand). Everything it makes stays in the state directory, the
# log among it: /var/lib/agentbox-host-test/host-test.log.
#
# Options:
#   --resume              continue a run that rebooted or powered off (the unit passes this)
#   --state DIR           where the run's state and log go (default /var/lib/agentbox-host-test)
#   --vm NAME             the VM it creates (default abox-host-test)
#   --owner-user USER     the person who uses the Host (default: $SUDO_USER, else uid 1000)
#   --home-network CIDR   the home network of the Network-mode check (default 192.0.2.0/24)
#   --bind ADDRESS        the Host's address in it (default: the network's .10)
#   --no-reboot           stop after the VM checks, without the reboot and shutdown ones
#   -h, --help            this text
#
# The .deb is the one built from this commit with deb/build.sh (docs/releasing.md says when
# to run this before a Release).

set -euo pipefail

VM=abox-host-test
HOME_NETWORK=192.0.2.0/24
BIND=
OWNER=
STATE=/var/lib/agentbox-host-test
RESUME=0
NO_REBOOT=0
DEB=

usage() {
    cat <<'USAGE'
Usage: deb/host-test.sh [options] <agentbox_*.deb>

Checks a whole Ubuntu 26.04 Host by hand: installs the .deb and runs every step a
container cannot (setup with ufw inactive and active, a Base Build in build VMs, a VM
with its resolver, proxy, VM secrets, Activity, Control Room and import, a Host reboot,
a Host shutdown with libvirt-guests, and Network mode from a home network and from
outside). It must run as root on a throwaway Ubuntu 26.04 VM with nested KVM, and it
changes that machine. Every command and its output go to the log,
/var/lib/agentbox-host-test/host-test.log.

Options:
  --resume              continue a run that rebooted or powered off (the unit passes this)
  --state DIR           where the run's state and log go (default /var/lib/agentbox-host-test)
  --vm NAME             the VM it creates (default abox-host-test)
  --owner-user USER     the person who uses the Host (default: $SUDO_USER, else uid 1000)
  --home-network CIDR   the home network of the Network-mode check (default 192.0.2.0/24)
  --bind ADDRESS        the Host's address in it (default: the network's .10)
  --no-reboot           stop after the VM checks, without the reboot and shutdown ones
  -h, --help            this text
USAGE
}

while [ $# -gt 0 ]; do
    case $1 in
        --resume) RESUME=1 ;;
        --state) [ $# -ge 2 ] || { echo "--state needs a directory" >&2; exit 2; }; STATE=$2; shift ;;
        --vm) [ $# -ge 2 ] || { echo "--vm needs a name" >&2; exit 2; }; VM=$2; shift ;;
        --owner-user) [ $# -ge 2 ] || { echo "--owner-user needs a user" >&2; exit 2; }; OWNER=$2; shift ;;
        --home-network) [ $# -ge 2 ] || { echo "--home-network needs a network" >&2; exit 2; }; HOME_NETWORK=$2; shift ;;
        --bind) [ $# -ge 2 ] || { echo "--bind needs an address" >&2; exit 2; }; BIND=$2; shift ;;
        --no-reboot) NO_REBOOT=1 ;;
        -h|--help) usage; exit 0 ;;
        -*) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
        *) [ -z "$DEB" ] || { echo "give one .deb, not $DEB and $1" >&2; exit 2; }; DEB=$1 ;;
    esac
    shift
done

LOG=

fail() {
    printf 'host-test: FAIL: %s\n' "$*" >&2
    if [ -n "$LOG" ]; then
        printf '%s host-test: FAIL: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$LOG" 2>/dev/null || :
    fi
    exit 1
}

log() {
    printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

# --- guards: root, Ubuntu 26.04, a VM with KVM -----------------------------------------------
[ "$(id -u)" -eq 0 ] || fail "run it as root: it installs packages and changes the Host (sudo $0 ...)"
[ -r /etc/os-release ] || fail "no /etc/os-release: this script is for Ubuntu 26.04 LTS only"
# shellcheck disable=SC1091
. /etc/os-release
[ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = 26.04 ] || \
    fail "Ubuntu 26.04 LTS only, not ${PRETTY_NAME:-this system}"
[ -d /run/systemd/system ] || fail "systemd is not running"
systemd-detect-virt --vm --quiet || \
    fail "not a VM (systemd-detect-virt says '$(systemd-detect-virt || true)'): this script changes the machine it runs on, so run it only on a throwaway Ubuntu 26.04 VM"
[ -e /dev/kvm ] || fail "no /dev/kvm: the VM needs nested KVM"

mkdir -p "$STATE"
chmod 0700 "$STATE"
if [ "$RESUME" = 0 ]; then
    [ -n "$DEB" ] || { usage >&2; fail "no .deb given"; }
    [ -f "$DEB" ] || fail "no such file: $DEB"
    [ -f /etc/agentbox/host.json ] && \
        fail "this is no fresh Host (/etc/agentbox/host.json exists): run it on a fresh Ubuntu 26.04 VM, or a snapshot of one"
fi

if [ "$RESUME" = 1 ] && [ -f "$STATE/config" ]; then
    # shellcheck disable=SC1091
    . "$STATE/config"
fi
if [ -z "$BIND" ]; then
    BIND=$(python3 -c 'import ipaddress, sys; print(ipaddress.ip_network(sys.argv[1]).network_address + 10)' "$HOME_NETWORK") \
        || fail "--home-network: not a network: $HOME_NETWORK"
fi
[ "$RESUME" = 1 ] || : > "$STATE/host-test.log"
LOG=$STATE/host-test.log
cat > "$STATE/config" <<CONFIG
VM=$(printf %q "$VM")
HOME_NETWORK=$(printf %q "$HOME_NETWORK")
BIND=$(printf %q "$BIND")
OWNER=$(printf %q "$OWNER")
CONFIG

# Everything below goes to the log as well as to the terminal.
exec > >(tee -a "$LOG") 2>&1
trap 'rc=$?; if [ $rc -ne 0 ] && [ ! -f "$STATE/phase" ]; then log "FAILED (exit $rc); the log is $LOG"; fi' EXIT

log "host-test: $(grep -h '^PRETTY_NAME=' /etc/os-release) on $(uname -m), $(systemd-detect-virt) with KVM"
log "state and log: $STATE"

if [ "$RESUME" = 0 ]; then
    install -m 0755 "$(readlink -f "$0")" "$STATE/host-test.sh"
    install -m 0644 "$DEB" "$STATE/$(basename "$DEB")"
    printf '%s\n' "$(basename "$DEB")" > "$STATE/deb-name"
fi
SELF=$STATE/host-test.sh
DEB_FILE=$STATE/$(cat "$STATE/deb-name")

# --- helpers --------------------------------------------------------------------------------

run() {    # run <command...>: recorded, and a failure stops the run with it
    log "+ $(printf '%q ' "$@")"
    if ! "$@"; then
        fail "the command failed: $*"
    fi
}

run_stdin() {    # run_stdin <file> <command...>: its standard input from file, never logged
    local input=$1
    shift
    log "+ $(printf '%q ' "$@") < $input"
    if ! "$@" < "$input"; then
        fail "the command failed: $*"
    fi
}

capture() {    # capture <variable> <command...>: its output is logged and in <variable>
    local var=$1 out
    shift
    log "+ $(printf '%q ' "$@")"
    if ! out=$("$@"); then
        printf '%s\n' "$out"
        fail "the command failed: $*"
    fi
    printf '%s\n' "$out"
    printf -v "$var" '%s' "$out"
}

check() {    # check <what the check asserts> <command...>
    local what=$1
    shift
    log "check: $what"
    if ! "$@"; then
        fail "check failed: $what"
    fi
    log "ok: $what"
}

refused() {    # refused <what must fail> <command...>
    local what=$1
    shift
    log "check (expecting a refusal): $what"
    if "$@"; then
        fail "check failed: $what succeeded, a refusal was expected"
    fi
    log "ok: $what was refused"
}

assert() {    # assert <what> <shell command...>
    local what=$1
    shift
    log "assert: $what ($(printf '%q ' "$@"))"
    if ! "$@"; then
        fail "assertion failed: $what"
    fi
    log "ok: $what"
}

assert_eq() {    # assert_eq <what> <expected> <actual>
    if [ "$2" != "$3" ]; then
        fail "$1: expected '$2', got '$3'"
    fi
    log "ok: $1"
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

json_field() {    # json_field <python expression of d> [<json>]: from stdin or the argument
    local expr=$1
    if [ $# -ge 2 ]; then
        python3 -c "import json,sys; d=json.loads(sys.argv[2]); print($expr)" "$expr" "$2"
    else
        python3 -c "import json,sys; d=json.load(sys.stdin); print($expr)" "$expr"
    fi
}

wait_url() {    # wait_url <what> <curl command...>
    local what=$1 waited=0
    shift
    while ! "$@" >/dev/null 2>&1; do
        [ "$waited" -lt 60 ] || fail "$what: no answer in 60 s"
        sleep 3
        waited=$((waited + 3))
    done
    log "ok: $what"
}

wait_unit() {    # wait_unit <unit> <seconds>
    local unit=$1 limit=$2 waited=0
    while ! systemctl is-active --quiet "$unit"; do
        [ "$waited" -lt "$limit" ] || fail "$unit did not become active in ${limit}s (systemctl status $unit)"
        sleep 5
        waited=$((waited + 5))
    done
    log "ok: $unit is active"
}

# --- phases across reboots ------------------------------------------------------------------

PHASE_FILE=$STATE/phase
phase=""
[ -f "$PHASE_FILE" ] && phase=$(cat "$PHASE_FILE")

if [ "$RESUME" = 1 ]; then
    [ -n "$phase" ] || fail "--resume, but $STATE holds no run to continue"
    systemctl disable agentbox-host-test-resume.service >/dev/null 2>&1 || :
    log "resuming the run at phase: $phase"
else
    [ -z "$phase" ] || fail "$STATE holds a run at phase '$phase': continue it with --resume, or remove $STATE for a new run"
fi

write_resume_unit() {    # the one-shot unit that runs this script again at the next boot
    # % is a specifier to systemd; the paths are quoted for its command line
    local state_unit=${STATE//%/%%} self_unit=${SELF//%/%%}
    cat > /etc/systemd/system/agentbox-host-test-resume.service <<UNIT
[Unit]
Description=Agent Box host test: continue after the reboot
After=multi-user.target network-online.target
Wants=network-online.target
ConditionPathExists="$state_unit/phase"

[Service]
Type=oneshot
ExecStart="$self_unit" --resume --state "$state_unit"
TimeoutStartSec=infinity

[Install]
WantedBy=multi-user.target
UNIT
    run systemctl daemon-reload
    run systemctl enable agentbox-host-test-resume.service
}

forget_resume_unit() {
    systemctl disable agentbox-host-test-resume.service >/dev/null 2>&1 || :
    rm -f /etc/systemd/system/agentbox-host-test-resume.service
    systemctl daemon-reload >/dev/null 2>&1 || :
}

set_phase() {
    printf '%s\n' "$1" > "$PHASE_FILE"
    log "phase: $1"
}

# --- the steps ------------------------------------------------------------------------------

step_install() {
    log "== 1. install the .deb from $DEB_FILE with apt"
    run env DEBIAN_FRONTEND=noninteractive apt-get -y -q update
    run env DEBIAN_FRONTEND=noninteractive apt-get -y -q install "$DEB_FILE"
    local status release shown
    status=$(dpkg-query -W -f='${Status}' agentbox) || fail "agentbox is not installed"
    assert_eq "the package is installed" "install ok installed" "$status"
    release=$(tr -d '[:space:]' < /usr/lib/agentbox/VERSION)
    capture shown agentbox version
    assert_eq "agentbox version is the Release's" "agentbox $release" "$shown"
}

owner_user() {
    local user=$OWNER
    if [ -z "$user" ]; then
        user=${SUDO_USER:-}
    fi
    if [ -z "$user" ] && getent passwd 1000 >/dev/null; then
        user=$(getent passwd 1000 | cut -d: -f1)
    fi
    [ -n "$user" ] || fail "no --owner-user and no user of uid 1000: who uses the Host?"
    getent passwd "$user" >/dev/null || fail "no such user: $user"
    printf '%s\n' "$user"
}

host_warning_codes() {
    agentbox status --json 2>/dev/null | json_field '"\n".join(w["code"] for w in d.get("host_warnings", []))' || true
}

step_setup_ufw_inactive() {
    log "== 2a. agentbox setup in Local-only, with ufw inactive"
    run env DEBIAN_FRONTEND=noninteractive apt-get -y -q install ufw
    local status
    status=$(ufw status | head -1)
    if [ "$status" != "Status: inactive" ]; then
        log "ufw is active before the run ($status): turning it off for the inactive half"
        run ufw --force disable
    fi
    assert_eq "ufw is inactive" "Status: inactive" "$(ufw status | head -1)"
    [ -f "$STATE/password" ] || {
        umask 077
        printf '%s\n' "$(openssl rand -base64 24 | tr -d '/+=')" > "$STATE/password"
    }
    local owner
    owner=$(owner_user)
    log "owner user: $owner"
    run agentbox setup --owner-user "$owner" --password-file "$STATE/password"
    run test -f /etc/agentbox/host.json
    run test -f /etc/agentbox/web/cert.pem
    wait_unit agentbox-web.service 60
    wait_unit agentbox-command.socket 60
    wait_unit agentbox-ports.service 60
    wait_unit agentbox-vmnet.service 60
    local warnings
    warnings=$(host_warning_codes)
    log "host warnings: ${warnings:-none}"
    assert_not_contains "ufw inactive: the Adapter has nothing to warn about" "$warnings" "host_firewall"
    assert_not_contains "AppArmor confines QEMU" "$warnings" "apparmor_not_confining"
}

step_setup_ufw_active() {
    log "== 2b. agentbox setup again, with ufw active"
    if [ -n "${SSH_CONNECTION:-}" ]; then
        local sshport
        sshport=$(awk '{print $4}' <<< "$SSH_CONNECTION")
        run ufw allow "$sshport/tcp"
    fi
    run ufw --force enable
    assert_eq "ufw is active" "Status: active" "$(ufw status | head -1)"
    run agentbox setup
    local status warnings
    capture status ufw status verbose
    assert_contains "ufw has the build network's openings" "$status" "aboxbuild"
    warnings=$(host_warning_codes)
    log "host warnings: ${warnings:-none}"
    assert_not_contains "the Adapter told ufw every opening" "$warnings" "host_firewall"
}

base_build_state() {    # "<running build or -> <newest build> <status> <current>"
    local json
    json=$(agentbox images --json) || fail "agentbox images --json failed"
    printf '%s' "$json" | python3 -c '
import json, sys
d = json.load(sys.stdin)
img = next(i for i in d["images"] if i["name"] == "base")
running = img["running"]
newest = img["builds"][0] if img["builds"] else {"build": "", "status": ""}
print(running["build"] if running else "-", newest["build"], newest["status"], img["current"] or "-")
'
}

collect_apparmor_evidence() {    # collect_apparmor_evidence <domain>
    local domain=$1 uuid profile files pid attr pre run_dir
    run_dir=/run/agentbox/build-vm/${domain#agentbox-buildvm-}
    uuid=$(virsh domuuid "$domain" 2>/dev/null) || uuid=
    profile=/etc/apparmor.d/libvirt/libvirt-${uuid:-none}
    files=$profile.files
    pid=$(cat "/run/libvirt/qemu/$domain.pid" 2>/dev/null) || pid=
    if [ -z "$pid" ]; then
        pid=$(pgrep -f -- "guest=$domain" | head -1) || pid=
    fi
    attr=
    if [ -n "$pid" ]; then
        attr=$(cat "/proc/$pid/attr/current" 2>/dev/null) || attr=unreadable
    fi
    pre=
    if [ -f "$profile" ]; then
        pre=$(apparmor_parser -p "$profile" 2>/dev/null) || pre=
    fi
    {
        echo
        echo "== AppArmor evidence for $domain at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
        echo "domain-uuid: ${uuid:-not found}"
        echo "profile: $profile (exists: $([ -f "$profile" ] && echo yes || echo no))"
        echo "files-include: $files (exists: $([ -f "$files" ] && echo yes || echo no))"
        echo "qemu-pid: ${pid:-not found}"
        echo "qemu-attr-current: ${attr:-not found}"
        if [ -f "$files" ]; then
            if grep -q 'virtiofs\.sock' "$files"; then echo "files-lists-virtiofs: yes"; else echo "files-lists-virtiofs: no"; fi
            if grep -q 'log\.sock' "$files"; then echo "files-lists-log: yes"; else echo "files-lists-log: no"; fi
            echo "--- .files lines naming the run directory or sockets:"
            grep -nE '/run/agentbox|virtiofs\.sock|log\.sock' "$files" || echo "  (none)"
            echo "--- .files lines naming the fw_cfg files (VM variables, secrets, Claude, SSH):"
            grep -nE 'agentbox/(vm-env|vm-secrets|vm-claude|vm-ssh)' "$files" || echo "  (none)"
            echo "--- .files lines naming the disks:"
            grep -nE '\.qcow2|\.img|/vms/' "$files" || echo "  (none)"
        fi
        if [ -f "$profile" ]; then
            echo "--- includes in the profile:"
            grep -n '#include' "$profile" || echo "  (none)"
            if printf '%s\n' "$pre" | grep -q '/run/agentbox/build-vm/'; then
                echo "loaded-profile-has-the-rule: yes"
            else
                echo "loaded-profile-has-the-rule: no"
            fi
            echo "--- the loaded profile (apparmor_parser -p), lines naming /run/agentbox or log.sock:"
            printf '%s\n' "$pre" | grep -nE '/run/agentbox|log\.sock' || echo "  (none)"
        fi
        echo "--- the run directory $run_dir:"
        ls -l "$run_dir" 2>&1 || echo "  (not readable)"
        if [ -S "$run_dir/log.sock" ] && ! printf '%s\n' "$pre" | grep -q 'log\.sock'; then
            echo "log-socket-works-without-its-own-rule: yes (it exists, the loaded profile names it nowhere)"
        fi
        echo "--- aa-status, lines naming libvirt or qemu:"
        aa-status 2>&1 | grep -E 'libvirt|qemu' || echo "  (none)"
    } | tee -a "$STATE/apparmor-evidence.txt"
}

step_build_base() {
    log "== 3. a Base Build in build VMs (about 30 minutes)"
    local free_kib mem_kib
    free_kib=$(df -Pk /var/lib/agentbox | awk 'NR==2 {print $4}')
    mem_kib=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
    log "free on /var/lib/agentbox: $((free_kib / 1024 / 1024)) GiB; memory: $((mem_kib / 1024 / 1024)) GiB"
    if [ "$free_kib" -lt $((172 * 1024 * 1024)) ]; then
        log "WARNING: less than 172 GiB free: ADR 0025's free-space rule may stop the Build"
    fi
    local line
    line=$(base_build_state)
    read -r _ before _ _ <<< "$line"
    log "newest Base Build before: ${before:-none}"
    run agentbox build base
    : > "$STATE/seen-build-vms"
    local started now running newest status current
    started=$(date +%s)
    while :; do
        if systemctl is-failed --quiet agentbox-build@base.service; then
            journalctl -u agentbox-build@base.service --no-pager -n 200 || :
            fail "agentbox-build@base.service failed"
        fi
        line=$(base_build_state)
        read -r running newest status current <<< "$line"
        log "poll: running=${running} newest=${newest} status=${status} current=${current}"
        if [ -n "$running" ]; then
            local domain
            while read -r domain; do
                [ -n "$domain" ] || continue
                if ! grep -qx "$domain" "$STATE/seen-build-vms"; then
                    echo "$domain" >> "$STATE/seen-build-vms"
                    collect_apparmor_evidence "$domain"
                fi
            done < <(virsh list --all --name | grep '^agentbox-buildvm-' || :)
        elif [ -n "$newest" ] && [ "$newest" != "$before" ]; then
            case $status in
                ok|migrated)
                    assert_eq "the new Base Build is current" "$newest" "$current"
                    break
                    ;;
                failed|rejected)
                    journalctl -u agentbox-build@base.service --no-pager -n 200 || :
                    fail "the Base Build $newest is $status"
                    ;;
            esac
        else
            now=$(date +%s)
            if [ $((now - started)) -gt 90 ] && ! systemctl is-active --quiet agentbox-build@base.service; then
                journalctl -u agentbox-build@base.service --no-pager -n 200 || :
                fail "agentbox-build@base.service ended without a Build record"
            fi
        fi
        [ $(($(date +%s) - started)) -lt 7200 ] || fail "the Base Build did not finish in 2 hours"
        sleep 15
    done
    journalctl -u agentbox-build@base.service --no-pager > "$STATE/build-base.log" || :
    local build_vm_id
    build_vm_id=$(agentbox images --json | python3 -c '
import json, sys
d = json.load(sys.stdin)
img = next(i for i in d["images"] if i["name"] == "base")
print(img["builds"][0]["build_vm"] or "")
') || fail "agentbox images --json failed"
    [ -n "$build_vm_id" ] || fail "the Base Build record names no build VM: the Build did not run in one"
    log "ok: the Build ran in build VM $build_vm_id"
    refused "a build VM still runs" bash -c 'virsh list --all --name | grep -q "^agentbox-buildvm-"'
    local evidence=""
    [ -f "$STATE/apparmor-evidence.txt" ] && evidence=$(cat "$STATE/apparmor-evidence.txt")
    assert_contains "a build VM was seen while it ran" "$evidence" "== AppArmor evidence for agentbox-buildvm-"
    assert_contains "the build VM's QEMU was confined by a libvirt AppArmor profile" "$evidence" " (enforce)"
    assert_contains "the loaded profile holds the #314 rule for /run/agentbox/build-vm" "$evidence" "loaded-profile-has-the-rule: yes"
    log "the AppArmor .files entries and the log.sock question are recorded in $STATE/apparmor-evidence.txt"
}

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
    while ! ssh_ready; do
        [ "$waited" -lt 900 ] || fail "SSH into $VM did not answer in 15 minutes (agentbox logs $VM)"
        sleep 10
        waited=$((waited + 10))
    done
    log "ok: SSH into $VM answers"
}

vm_run() {    # vm_run <what> <shell script>: in a login shell, so the VM variables are set
    local what=$1
    log "check (in $VM): $what"
    if ! ssh "${SSH_OPTS[@]}" -p "$ssh_port" agent@127.0.0.1 "bash -lc $(printf %q "$2")"; then
        fail "check in $VM failed: $what"
    fi
    log "ok: $what"
}

vm_capture() {    # vm_capture <variable> <shell script>, in a login shell
    # Only what the script prints comes back, between markers: a login shell may print its own
    # lines (motd, profile scripts) first.
    local var=$1 out script
    log "+ in $VM: $2"
    script="printf '<<<begin>>>\\n'; $2; printf '<<<end>>>\\n'"
    if ! out=$(ssh "${SSH_OPTS[@]}" -p "$ssh_port" agent@127.0.0.1 "bash -lc $(printf %q "$script")"); then
        printf '%s\n' "$out"
        fail "the command in $VM failed: $2"
    fi
    out=$(printf '%s\n' "$out" | sed -n '/^<<<begin>>>$/,/^<<<end>>>$/p' | sed '1d;$d')
    printf '%s\n' "$out"
    printf -v "$var" '%s' "$out"
}

step_create_vm() {
    log "== 4. create and start a VM"
    run agentbox create "$VM" --memory-mib 4096 --data-disk-gib 20
    [ -f "$STATE/sshkey" ] || run ssh-keygen -q -t ed25519 -N '' -C "Agent Box host test" -f "$STATE/sshkey"
    run agentbox add-ssh-key "$VM" "$STATE/sshkey.pub"
    run agentbox set-ssh "$VM" on
    run agentbox start "$VM"
    load_ssh
    wait_ssh
    local domain uuid
    domain=agentbox-$VM
    capture uuid virsh domuuid "$domain"
    collect_apparmor_evidence "$domain"
    local evidence
    evidence=$(cat "$STATE/apparmor-evidence.txt")
    assert_contains "the VM's QEMU is confined by its libvirt profile" "$evidence" "libvirt-$uuid (enforce)"
    assert_contains "the VM's profile names its fw_cfg files under /var/lib/agentbox" "$evidence" "agentbox/vm-"
}

step_vm_checks() {
    log "== 5. the VM's network, secrets, Activity, Control Room and import"
    local gw nameserver resolved
    vm_capture gw 'ip route show default | awk "{print \$3; exit}"'
    [ -n "$gw" ] || fail "the VM has no default gateway"
    vm_capture nameserver 'awk "/^nameserver/ {print \$2; exit}" /etc/resolv.conf'
    assert_eq "the VM's resolver is the Host" "$gw" "$nameserver"
    vm_capture resolved 'getent hosts a-name-that-does-not-exist.invalid | awk "{print \$1; exit}"'
    assert_eq "DNS answers every name with the Host" "$gw" "$resolved"
    vm_run "the proxy lets github.com through" 'curl -fsS --max-time 60 -o /dev/null https://github.com'
    vm_run "another name is not let through" '! curl -fsS --max-time 10 -o /dev/null https://example.net'
    local blocked
    capture blocked agentbox blocked "$VM"
    assert_contains "the proxy holds or refused example.net" "$blocked" "example.net"
    vm_capture resolved 'ip route get 1.1.1.1 | sed -n "s/.* via \([^ ]*\) .*/\1/p"'
    assert_eq "a direct IP leaves the VM through the Host" "$gw" "$resolved"
    vm_run "a direct IP is refused" '! curl -fsS --max-time 10 -k -o /dev/null https://1.1.1.1'

    log "--- a VM secret"
    local secret got envout
    secret=$(openssl rand -hex 16)
    umask 077
    printf '%s\n' "$secret" > "$STATE/secret"
    run_stdin "$STATE/secret" agentbox set-secret "$VM" HOST_TEST_SECRET
    run agentbox restart "$VM"
    wait_ssh
    vm_capture got 'printf %s "$HOST_TEST_SECRET"'
    if [ "$got" != "$secret" ]; then
        fail "the VM secret did not arrive in the VM (read ${#got} characters, expected ${#secret})"
    fi
    log "ok: the VM secret arrives in a login shell"
    capture envout agentbox env "$VM"
    assert_contains "agentbox env names the secret" "$envout" "HOST_TEST_SECRET"
    assert_not_contains "agentbox env never shows its value" "$envout" "$secret"

    log "--- Activity in its journald namespace"
    log "+ journalctl --namespace=agentbox > $STATE/activity.txt"
    journalctl --namespace=agentbox --no-pager -o cat > "$STATE/activity.txt" || fail "no Activity journal"
    assert "Activity has entries" test -s "$STATE/activity.txt"
    assert "Activity records the VM" grep -qF "$VM" "$STATE/activity.txt"
    assert "Activity records the secret by name" grep -qF "HOST_TEST_SECRET" "$STATE/activity.txt"

    log "--- the Control Room on loopback"
    local port
    port=$(python3 -c 'import json,sys; print(json.load(open("/etc/agentbox/host.json"))["web_port"])')
    run curl -kfsS --max-time 20 -o /dev/null "https://127.0.0.1:$port/"
    assert "the Control Room listens on loopback only" bash -c "ss -ltnH 'sport = :$port' | grep -q '127.0.0.1:$port'"

    log "--- agentbox import"
    mkdir -p "$STATE/import-src"
    printf 'hello from the Host test\n' > "$STATE/import-src/hello.txt"
    run agentbox import "$VM" "$STATE/import-src"
    local read_back
    vm_capture read_back 'cat ~/code/import-src/hello.txt'
    assert_eq "the imported file is in the VM" "hello from the Host test" "$read_back"
}

step_qemu_files_group() {
    log "== QEMU's files group"
    local members
    members=$(getent group agentbox-qemu | cut -d: -f4) || fail "no group agentbox-qemu: the .deb's sysusers file did not run"
    assert_eq "agentbox-qemu has no member but libvirt-qemu" "libvirt-qemu" "${members:-}"
    local primary
    primary=$(id -gn libvirt-qemu) || fail "no user libvirt-qemu: the libvirt package makes it"
    assert_eq "libvirt-qemu's primary group is kvm" "kvm" "$primary"
    local file=/var/lib/agentbox/host-test-readable
    install -m 0640 -o root -g agentbox-qemu /dev/null "$file"
    printf 'readable by agentbox-qemu\n' > "$file"
    assert_eq "QEMU's user reads a 0640 file of agentbox-qemu" "readable by agentbox-qemu" \
        "$(runuser -u libvirt-qemu -- cat "$file")"
    chmod 0600 "$file"
    refused "QEMU's user reads a 0600 file" runuser -u libvirt-qemu -- cat "$file"
    rm -f "$file"
}

step_units_ordering() {
    log "== libvirt-guests, nftables.service and sockets.target"
    local enabled
    enabled=$(systemctl is-enabled libvirt-guests.service 2>&1) || :
    log "libvirt-guests.service is: ${enabled:-unknown}"
    assert_eq "libvirt-guests.service is enabled" "enabled" "$enabled"
    local guests_default
    guests_default=$(cat /etc/default/libvirt-guests 2>/dev/null) || guests_default=
    log "--- /etc/default/libvirt-guests (the libvirt package's, which setup leaves alone)"
    printf '%s\n' "$guests_default"
    assert "the Ubuntu package ships the nftables.service drop-in" \
        test -f /usr/lib/systemd/system/nftables.service.d/agentbox.conf
    log "--- systemd-analyze critical-chain nftables.service"
    systemd-analyze critical-chain nftables.service || :
    log "--- systemctl show nftables.service"
    systemctl show nftables.service -p After -p Before -p WantedBy -p RequiredBy -p DropInPaths || :
    log "--- systemctl show sockets.target"
    systemctl show sockets.target -p After -p Before || :
    log "--- systemctl show agentbox-ports.service"
    systemctl show agentbox-ports.service -p After -p Before || :
    assert "agentbox-ports.service is ordered before sockets.target" \
        bash -c "systemctl show agentbox-ports.service -p Before | grep -q sockets.target"
    log "--- this boot's start times (monotonic)"
    journalctl -b --no-pager -o short-monotonic -u nftables.service -u sockets.target \
        -u agentbox-ports.service -u agentbox-vmnet.service || :
}

step_reboot() {
    log "== 8. reboot the Host"
    run agentbox status
    set_phase after-reboot
    write_resume_unit
    run systemctl reboot --no-block
    sleep 600
    fail "the Host did not reboot (systemctl reboot --no-block returned, it is still up)"
}

run_after_reboot() {
    log "== 8. after the reboot: the VM network rules and agentbox status"
    forget_resume_unit
    local state
    state=$(systemctl is-system-running 2>/dev/null) || :
    log "system state: ${state:-unknown}"
    wait_unit agentbox-ports.service 120
    wait_unit agentbox-vmnet.service 120
    run nft list table inet agentbox_vm
    run agentbox status
    local json vmstate
    capture json agentbox status --json
    vmstate=$(json_field 'd.get("'"$VM"'", {}).get("state", "missing")' "$json")
    log "state of $VM after the reboot: $vmstate"
    case $vmstate in
        "shut off"|paused) log "ok: libvirt-guests stopped $VM for the reboot ($vmstate)" ;;
        *) fail "$VM is '$vmstate' after the reboot: libvirt-guests did not shut it down" ;;
    esac
    run qemu-img check "/var/lib/agentbox/vms/$VM-data.qcow2"
    run agentbox start "$VM"
    load_ssh
    wait_ssh
}

step_shutdown() {
    log "== 9. power off the Host"
    run agentbox start "$VM"
    load_ssh
    wait_ssh
    set_phase after-shutdown
    write_resume_unit
    run systemctl poweroff --no-block
    sleep 600
    fail "the Host did not power off (systemctl poweroff --no-block returned, it is still up)"
}

run_after_shutdown() {
    log "== 9. after the poweroff: libvirt-guests shut the VM down cleanly"
    forget_resume_unit
    local state json vmstate bootlog
    state=$(systemctl is-system-running 2>/dev/null) || :
    log "system state: ${state:-unknown}"
    capture json agentbox status --json
    vmstate=$(json_field 'd.get("'"$VM"'", {}).get("state", "missing")' "$json")
    log "state of $VM after the poweroff: $vmstate"
    case $vmstate in
        "shut off"|paused) log "ok: $VM is $vmstate" ;;
        *) fail "$VM is '$vmstate' after the poweroff" ;;
    esac
    run qemu-img check "/var/lib/agentbox/vms/$VM-data.qcow2"
    assert "the journal kept the previous boot" bash -c 'journalctl --list-boots | grep -qE "^-1( |$)"'
    bootlog=$(journalctl -b -1 -u libvirt-guests.service --no-pager -o cat) || bootlog=
    printf '%s\n' "$bootlog"
    assert "libvirt-guests logged its shutdown of the guests" test -n "$bootlog"
    if printf '%s\n' "$bootlog" | grep -qiE "timed out|timeout|failed|force"; then
        fail "libvirt-guests reported a timeout, a failure or a forced shutdown (above)"
    fi
    log "ok: libvirt-guests shut the VM down without a timeout or failure"
}

netns_cleanup() {
    ip netns del aboxhome 2>/dev/null || :
    ip netns del aboxoutside 2>/dev/null || :
    ip link del aboxhome0 2>/dev/null || :
    ip link del aboxout0 2>/dev/null || :
}

step_network_mode() {
    log "== 10. Network mode: a port reachable from the home network and refused from elsewhere"
    log "The home network and the outside are two network namespaces on this same VM (aboxhome, aboxoutside), not two machines."
    netns_cleanup
    local home_client outside_client outside_host port prefix
    prefix=$(python3 -c 'import ipaddress, sys; print(ipaddress.ip_network(sys.argv[1]).prefixlen)' "$HOME_NETWORK")
    home_client=$(python3 -c 'import ipaddress, sys; print(ipaddress.ip_network(sys.argv[1]).network_address + 20)' "$HOME_NETWORK")
    outside_host=198.51.100.1
    outside_client=198.51.100.20
    run ip netns add aboxhome
    run ip netns add aboxoutside
    run ip link add aboxhome0 type veth peer name aboxhome1
    run ip link set aboxhome1 netns aboxhome
    run ip addr add "$BIND/$prefix" dev aboxhome0
    run ip link set aboxhome0 up
    run ip -n aboxhome addr add "$home_client/$prefix" dev aboxhome1
    run ip -n aboxhome link set aboxhome1 up
    run ip -n aboxhome link set lo up
    run ip link add aboxout0 type veth peer name aboxout1
    run ip link set aboxout1 netns aboxoutside
    run ip addr add "$outside_host/24" dev aboxout0
    run ip link set aboxout0 up
    run ip -n aboxoutside addr add "$outside_client/24" dev aboxout1
    run ip -n aboxoutside link set aboxout1 up
    run ip -n aboxoutside link set lo up
    run ip -n aboxoutside route add "$BIND" via "$outside_host"
    port=$(python3 -c 'import json; print(json.load(open("/etc/agentbox/host.json"))["web_port"])')
    run agentbox setup --owner-user "$(owner_user)" --mode network --bind "$BIND" \
        --home-network "$HOME_NETWORK" --force
    wait_url "the Control Room on $BIND" curl -kfsS --max-time 5 -o /dev/null "https://$BIND:$port/"
    wait_url "the home network reaches the Control Room" \
        ip netns exec aboxhome curl -kfsS --max-time 5 -o /dev/null "https://$BIND:$port/"
    refused "another network reaches the Control Room" \
        ip netns exec aboxoutside curl -kfsS --max-time 10 -o /dev/null "https://$BIND:$port/"
    log "--- the Own table in Network mode"
    nft list table inet agentbox_ports || :
    log "--- ufw in Network mode"
    ufw status verbose || :
    log "--- back to Local-only"
    run agentbox setup --owner-user "$(owner_user)" --force
    wait_url "the Control Room on loopback again" curl -kfsS --max-time 5 -o /dev/null "https://127.0.0.1:$port/"
    netns_cleanup
}

# --- the run --------------------------------------------------------------------------------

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
        if [ "$NO_REBOOT" = 1 ]; then
            log "--no-reboot: the reboot and shutdown checks are left out"
        else
            step_reboot
        fi
        ;;
    after-reboot)
        run_after_reboot
        step_shutdown
        ;;
    after-shutdown)
        run_after_shutdown
        step_network_mode
        ;;
    *)
        fail "unknown phase: $phase"
        ;;
esac

rm -f "$PHASE_FILE"
printf 'passed\n' > "$STATE/result"
log "host-test: PASSED; the log is $LOG"
