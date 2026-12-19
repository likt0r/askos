#!/bin/bash
# The hardware test of #303 on a real Mac (Apple silicon or Intel), by hand: every question
# of the issue is a check that records its commands and their output, so each answer can be
# pasted into an issue comment. The results decide the tickets of #302; the recommendation of
# a runner is a human's, from the facts this prints.
#
#   mac/hardware-test.sh [options]
#   mac/hardware-test.sh --resume [--state DIR]
#   mac/hardware-test.sh --cleanup [--state DIR]
#
# It is written for macOS's /bin/bash 3.2 and BSD tools. It runs as a normal admin user; sudo
# is used where it must be (mac/README.md lists them: pfctl, pmset, launchctl of system jobs,
# a test user, listeners on ports below 1024, and QEMU when macOS's vmnet needs root). The
# sudo password is asked for once per part; a background `sudo -n -v` keeps it valid.
#
# It is a test that answers questions, not a feature: a failed check is recorded and the next
# independent one runs; only a missing prerequisite stops a group, whose later checks are then
# named as skipped and why. The summary at the end lists every question with PASS, FAIL,
# ANSWERED or MANUAL and the log file that holds its evidence.
#
# Everything it makes stays in the state directory ($HOME/agentbox-mac-hardware-test, the log
# directory among it); it installs Homebrew packages and leaves the Mac as it found it apart
# from those and that directory. See mac/README.md.
#
# Sourced (tests/test_mac_hardware_test.py) it only defines its functions.

set -u

# --- the fixed facts ------------------------------------------------------------------------

FEDORA_RELEASE=${AGENTBOX_HW_FEDORA_RELEASE:-44}
FEDORA_KEY=36F612DCF27F7D1A48A835E4DBFCF71C6D9F90A6   # Fedora (44) primary, signs the CHECKSUM
MIRROR=https://download.fedoraproject.org/pub/fedora/linux/releases
FEDORA_GPG=https://fedoraproject.org/fedora.gpg
STATE=${HOME}/agentbox-mac-hardware-test
SELF=$(cd "$(dirname "$0")" 2>/dev/null && pwd -P)/$(basename "$0")    # printed in the resume command
RESUME=0
CLEANUP=0
NO_REBOOT=0
NO_SLEEP=0
MEMORY_MIB=4096
VM1_PORT=22022
VM2_PORT=22023
PF_ANCHOR=agentbox-hwtest
PF_APPLE_ANCHOR=com.apple/agentbox-hwtest   # under Apple's anchor "com.apple/*" (C4, another pf change)
PF_CONF=/etc/pf.conf
LAUNCHD_DIR=/Library/LaunchDaemons
PF_IN_PORTS="2443 2222 7443"         # stand-ins for a VM's Orca port, its SSH port and the Control Room
SLEEP_SECONDS=150                    # how long the Mac sleeps in the sleep/wake check
DOWNLOAD_BYTES=104857600             # 100 MiB of the Fedora image, for the throughput
PROXY_PORT=18443                    # the forwarding proxy on the Host
PROXY2_PORT=18444                   # the forwarding proxy in the second Linux VM
TLS_ADDR=1.1.1.1                    # a public address for a TLS handshake (C2, D3)
TLS_NAME=one.one.one.one
SPECIAL_RANGES="0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4, 240.0.0.0/4"

# Every question of #303, in its order. The summary lists all of them, also those no check
# reached (a prerequisite stopped that group).
QUESTIONS="A1 A2 A3 A4 A5 A6 A7 A8 B1 B2 B3 C1 C2 C3 C4 C5 D1 D2 D3 E1 E2 F1"

LOG_DIR=
LOG_FILE=
QID=
PHASE=
HAVE_VM1=0
HAVE_VM2=0
HAVE_VMNET=0
HAVE_QEMU=1
HAVE_IMAGE=0
VIF=                       # the Host's interface of the VMs' vmnet network
HADDR=                     # the Host's IPv4 address on it
VNET=                      # e.g. 192.168.105.0/24
VMADDR=                    # VM1's address on it
VM2ADDR=                   # VM2's address on it
VMIF=                      # VM1's interface on it, inside VM1
VMNET_KIND=vmnet-host      # the netdev of the next VM started (C2 tries vmnet-shared)
VMNET_OPTS=                # extra options of that netdev (B3 tries isolated=on and net-uuid)
B3_SEPARATES=
B3_SUDO=
QMP_ANSWER=
SHARED_OUT=
CLOCK_BEFORE=
CLOCK_AFTER=
LAN_IF=
LAN_ADDR=
LAN_NET=
LAN_GATEWAY=
PF_SAVED=0
PF_ENABLED_TOKEN=
PF_LOADED=0
FWD_SAVED=
DONE=0
LAUNCHD_KEEP=0              # 1 across the reboot handoff: the LaunchDaemons stay loaded
LAUNCHD_USER=agentbox-hwtest
LISTENER_PIDS=
LISTENER_SUDO_PIDS=         # listeners started with sudo (ports below 1024): stopped with sudo
IMAGE=
IMAGE_NAME=
DNSMASQ_PID=                # sudo's pid: dnsmasq binds port 53 as root
PROXY_PIDS=
TDUMP_PID=                  # sudo's pid
SUDO_KEEPALIVE_PID=
AWAKE_PID=

# --- text, arguments and the console ---------------------------------------------------------

ts() { date '+%Y-%m-%dT%H:%M:%S%z'; }

quote() {
    local out= w
    for w in "$@"; do
        out="$out '$(printf '%s' "$w" | sed "s/'/'\\\\''/g")'"
    done
    printf '%s' "${out# }"
}

say() { printf '%s\n' "$*"; }

usage() {
    cat <<'USAGE'
Usage: mac/hardware-test.sh [options]

Answers the questions of #303 on this Mac (Apple silicon or Intel) and records every
command and its output in one log directory, one file per question. It installs what it
needs with Homebrew (qemu, dnsmasq, gnupg, vfkit), downloads a stock Fedora Cloud image and
checks it against Fedora's signed CHECKSUM, runs VMs with QEMU/HVF, tests pf rules in an
anchor of its own (saving and restoring the Mac's pf state), launchd socket activation and
timers, and measures throughput. It leaves the Mac as it found it apart from installed
packages and its state directory.

It runs as a normal admin user; sudo is used for pfctl, pmset, launchctl of system jobs,
the test user, listeners on ports below 1024, and QEMU when macOS's vmnet needs root. It
asks for the sudo password at the start of each part and keeps it valid in the background.
Run it under screen: the first part ends by rebooting the Mac itself.

Options:
  --state DIR        where the record and the VMs go (default ~/agentbox-mac-hardware-test)
  --resume           continue after the reboot (run the command the run printed)
  --cleanup          remove what an unfinished run left: the test LaunchDaemons, the test
                     user, the pf anchors, the VMs (the record stays)
  --no-reboot        leave out the reboot, the sleep and the checks after them
  --no-sleep         leave out the sleep/wake check
  --memory-mib N     memory of each test VM (default 4096)
  -h, --help         this text

It stops only for a missing prerequisite; a failed check is recorded and the run goes on.
Exit: 0 when no check failed; 1 when one did (the summary says which); 3 when checks were
left out; 2 for a missing prerequisite or bad options.
USAGE
}

parse_args() {
    while [ $# -gt 0 ]; do
        case $1 in
            --state) [ $# -ge 2 ] || { say "--state needs a directory"; return 2; }; STATE=$2; shift ;;
            --resume) RESUME=1 ;;
            --cleanup) CLEANUP=1 ;;
            --no-reboot) NO_REBOOT=1; NO_SLEEP=1 ;;
            --no-sleep) NO_SLEEP=1 ;;
            --memory-mib) [ $# -ge 2 ] || { say "--memory-mib needs a number"; return 2; }; MEMORY_MIB=$2; shift ;;
            -h|--help) usage; exit 0 ;;
            *) say "unknown option: $1"; usage; return 2 ;;
        esac
        shift
    done
}

# --- the record ------------------------------------------------------------------------------

record() {    # record <id> <status> <note>: the summary takes the worst status of an id
    printf '%s\t%s\t%s\n' "$1" "$2" "$3" >> "$LOG_DIR/answers.tsv"
    printf '  %-4s %-8s %s\n' "$1" "$2" "$3"
}

ok() { record "$QID" PASS "$*"; }
bad() { record "$QID" FAIL "$*"; }
answered() { record "$QID" ANSWERED "$*"; }
manual() { record "$QID" MANUAL "$*"; }
skipped() { record "$QID" SKIPPED "$*"; }

question() {    # question <id> <the question, short>
    QID=$1
    LOG_FILE=$LOG_DIR/$1.log
    if [ -f "$LOG_FILE" ]; then
        printf '\n== %s, again: %s\n== %s\n\n' "$1" "$2" "$(ts)" >> "$LOG_FILE"
    else
        printf '== %s: %s\n== %s on %s\n\n' "$1" "$2" "$(ts)" "$(hostname)" > "$LOG_FILE"
    fi
    printf '\n== %s: %s\n' "$1" "$2"
}

note() { printf '%s\n' "$*" >> "$LOG_FILE"; }

logcmd() {    # the command line in the log, as run
    printf '%s $ %s\n' "$(ts)" "$(quote "$@")" >> "$LOG_FILE"
}

run() {    # run <command...>: recorded with its output; its exit code is returned, never exits
    local rc
    logcmd "$@"
    "$@" 2>&1 | tee -a "$LOG_FILE"
    rc=${PIPESTATUS[0]}
    printf '[exit %s]\n' "$rc" >> "$LOG_FILE"
    return $rc
}

run_quiet() {    # run_quiet <command...>: recorded, its output only in the log
    local rc
    logcmd "$@"
    "$@" >> "$LOG_FILE" 2>&1
    rc=$?
    printf '[exit %s]\n' "$rc" >> "$LOG_FILE"
    return $rc
}

capture() {    # capture <variable> <command...>: its output is logged and in <variable>
    local _var=$1 _out _rc
    shift
    logcmd "$@"
    _out=$("$@" 2>&1)
    _rc=$?
    printf '%s\n[exit %s]\n' "$_out" "$_rc" >> "$LOG_FILE"
    printf -v "$_var" '%s' "$_out"
    return $_rc
}

check() {    # check <what> <command...>: PASS when it exits 0, FAIL when not; the run goes on
    local what=$1 rc
    shift
    run "$@"
    rc=$?
    if [ $rc -eq 0 ]; then ok "$what"; else bad "$what (exit $rc)"; fi
    return 0
}

check_quiet() {    # check_quiet <what> <command...>: as check, the output only in the log
    local what=$1 rc
    shift
    run_quiet "$@"
    rc=$?
    if [ $rc -eq 0 ]; then ok "$what"; else bad "$what (exit $rc)"; fi
    return 0
}

expect_eq() {    # expect_eq <what> <expected> <actual>
    if [ "$2" = "$3" ]; then
        ok "$1: $3"
    else
        bad "$1: expected '$2', got '$3'"
    fi
}

expect_contains() {    # expect_contains <what> <text> <part>
    case $2 in
        *"$3"*) ok "$1" ;;
        *) bad "$1: '$3' not in: $(printf '%s' "$2" | tr '\n' ' ' | cut -c 1-300)" ;;
    esac
}

expect_not_contains() {    # expect_not_contains <what> <text> <part>
    case $2 in
        *"$3"*) bad "$1: '$3' found in: $(printf '%s' "$2" | tr '\n' ' ' | cut -c 1-300)" ;;
        *) ok "$1" ;;
    esac
}

expect_exit() {    # expect_exit <what> <exit codes, comma-separated> <command...>
    local what=$1 allowed=$2 rc
    shift 2
    run "$@"
    rc=$?
    case ",$allowed," in
        *",$rc,"*) ok "$what (exit $rc)" ;;
        *) bad "$what: exit $rc, expected $allowed" ;;
    esac
    return 0
}

wait_for() {    # wait_for <what> <seconds> <command...>: quiet until it exits 0
    local what=$1 limit=$2 waited=0
    shift 2
    until "$@" >/dev/null 2>&1; do
        if [ "$waited" -ge "$limit" ]; then
            note "not within ${limit}s: $what: $(quote "$@")"
            return 1
        fi
        sleep 5
        waited=$((waited + 5))
    done
    return 0
}

summary() {    # every question, and a setup row when the setup recorded something
    local id file
    [ -n "$LOG_DIR" ] || return 0
    {
        printf '== summary %s\n' "$(ts)"
        printf '%-4s %-9s %-14s %s\n' ID STATUS LOG NOTE
        for id in setup $QUESTIONS; do
            file=logs/$id.log
            if [ "$id" = setup ]; then
                awk -F '\t' '$1 == "setup"' "$LOG_DIR/answers.tsv" | grep -q . || continue
                file=logs/machine.log
            fi
            awk -F '\t' -v id="$id" -v file="$file" '
                BEGIN { p["MANUAL"] = 1; p["PASS"] = 2; p["ANSWERED"] = 3; p["SKIPPED"] = 4; p["FAIL"] = 5 }
                $1 == id {
                    seen = 1
                    if (p[$2] >= best) { best = p[$2]; s = $2; n = $3 }
                }
                END {
                    if (!seen) print id "\tNOT RUN\t" file "\tno check reached it"
                    else print id "\t" s "\t" file "\t" n
                }' "$LOG_DIR/answers.tsv"
        done
    } > "$LOG_DIR/summary.txt"
    cat "$LOG_DIR/summary.txt"
}

finish() {    # the run is complete: the summary, and the exit code
    local failed left verdict rc
    summary
    failed=$(awk '$2 == "FAIL" { n++ } END { print n+0 }' "$LOG_DIR/summary.txt")
    left=$(awk '$2 == "SKIPPED" { n++ } END { print n+0 }' "$LOG_DIR/summary.txt")
    rc=0
    if [ "$failed" -gt 0 ]; then
        verdict="FAILED: $failed check(s) failed"
        rc=1
    elif [ "$left" -gt 0 ]; then
        verdict="INCOMPLETE: $left check(s) were left out"
        rc=3
    else
        verdict="every check answered"
    fi
    DONE=1
    printf 'hardware-test: %s; the record is %s\n' "$verdict" "$LOG_DIR"
    exit $rc
}

# --- the state directory and the phases ------------------------------------------------------

state_new() {
    local marker=.agentbox-mac-hardware-test
    case $STATE in
        /*) ;;
        *) say "--state: an absolute path, not '$STATE'"; exit 2 ;;
    esac
    if [ -e "$STATE" ]; then
        if [ -f "$STATE/$marker" ]; then
            say "there is a record from an earlier run in $STATE: use --resume to continue it,"
            say "or move it away for a new run"
            exit 2
        fi
        say "--state $STATE exists and is no record of this script: give a path that does not exist yet"
        exit 2
    fi
    mkdir -p "$STATE" || { say "cannot make $STATE"; exit 2; }
    : > "$STATE/$marker"
    LOG_DIR=$STATE/logs
    mkdir -p "$LOG_DIR" "$STATE/bin" "$STATE/images" "$STATE/ssh" "$STATE/pf" "$STATE/launchd" "$STATE/seed" "$STATE/vms" "$STATE/share"
    printf 'agentbox hardware test: a file the VM reads over its 9p share\n' > "$STATE/share/marker"
    : > "$LOG_DIR/answers.tsv"
    : > "$STATE/running.tsv"
    : > "$STATE/runner-facts.tsv"
    phase_set fresh
}

state_resume() {
    local marker=.agentbox-mac-hardware-test
    if [ ! -f "$STATE/$marker" ]; then
        say "--resume: no record in $STATE (no $marker)"
        exit 2
    fi
    LOG_DIR=$STATE/logs
    PHASE=$(cat "$STATE/phase" 2>/dev/null || :)
    if [ -f "$STATE/no-sleep" ]; then NO_SLEEP=1; fi
}

phase_set() {
    printf '%s\n' "$1" > "$STATE/phase"
    PHASE=$1
}

# --- cleanup, also on interrupt ---------------------------------------------------------------

on_signal() {
    trap - INT TERM HUP EXIT
    if [ "$LAUNCHD_KEEP" = 1 ] && [ ! -f "$STATE/reboot-requested" ]; then
        # stopped before the reboot: no second part will clean up after it
        LAUNCHD_KEEP=0
        phase_set interrupted
    fi
    say ""
    say "stopping on signal $1: the pf state is put back, the VMs and listeners are stopped"
    cleanup
    summary
    exit "$1"
}

on_exit() {
    local rc=$?
    trap - EXIT
    cleanup
    if [ "$DONE" = 0 ] && [ -n "$LOG_DIR" ]; then
        summary
    fi
    exit $rc
}

set_traps() {
    trap on_exit EXIT
    trap 'on_signal 130' INT
    trap 'on_signal 143' TERM
    trap 'on_signal 129' HUP     # a dropped SSH session outside screen
}

cleanup() {
    local line name port pid dir use_sudo
    pf_restore
    if [ -f "$STATE/running.tsv" ]; then
        while IFS='	' read -r name port pid dir use_sudo; do
            [ -n "$name" ] || continue
            stop_vm_by "$name" "$pid" "$use_sudo"
        done < "$STATE/running.tsv"
        : > "$STATE/running.tsv"
    fi
    stop_listeners
    if [ -n "$DNSMASQ_PID" ]; then sudo -n kill "$DNSMASQ_PID" 2>/dev/null || :; DNSMASQ_PID=; fi
    if [ -n "$TDUMP_PID" ]; then sudo -n kill "$TDUMP_PID" 2>/dev/null || :; TDUMP_PID=; fi
    if [ -n "$PROXY_PIDS" ]; then kill $PROXY_PIDS 2>/dev/null || :; PROXY_PIDS=; fi
    keep_awake_stop
    wake_cancel
    forwarding_restore
    launchd_cleanup
    sudo_keepalive_stop
}

alive() { ps -p "$1" >/dev/null 2>&1; }

forwarding_off() {    # no routing for the VMs' private addresses outside C2 (which NATs them)
    local cur
    cur=$(sysctl -n net.inet.ip.forwarding 2>/dev/null || :)
    [ -f "$STATE/fwd.original" ] || printf '%s\n' "$cur" > "$STATE/fwd.original"
    if [ "$cur" = 1 ]; then
        note "this Mac forwards IPv4 (net.inet.ip.forwarding=1): off while the VMs are probed, set back at the end"
        sudo -n sysctl -w net.inet.ip.forwarding=0 >/dev/null 2>&1 || :
    fi
}

forwarding_restore() {
    local orig
    [ -f "$STATE/fwd.original" ] || return 0
    orig=$(cat "$STATE/fwd.original")
    if [ -n "$orig" ] && [ "$(sysctl -n net.inet.ip.forwarding 2>/dev/null || :)" != "$orig" ]; then
        sudo -n sysctl -w "net.inet.ip.forwarding=$orig" >/dev/null 2>&1 || :
    fi
    rm -f "$STATE/fwd.original"
}

wake_cancel() {    # the wake the sleep check scheduled, cancelled (also on interrupt and by --cleanup)
    [ -f "$STATE/wake-scheduled" ] || return 0
    sudo -n pmset schedule cancel wake "$(cat "$STATE/wake-scheduled")" >/dev/null 2>&1 || :
    rm -f "$STATE/wake-scheduled"
}    # also a root process, which kill -0 cannot see as a user

# --- sudo for two hours, and the Mac awake -----------------------------------------------------

sudo_ready() {    # the password once; then sudo -n must work for the rest of the part
    if ! sudo -v; then
        say "sudo is needed (pfctl, pmset, launchctl of system jobs, the test user, ports below 1024, QEMU for vmnet)"
        return 1
    fi
    if ! sudo -n true 2>/dev/null; then
        say "sudo -n does not work after sudo -v (timestamp_timeout=0 in sudoers?): the run needs sudo for"
        say "about two hours without asking again; allow a cached sudo for this user, then run it again"
        return 1
    fi
    return 0
}

sudo_keepalive_start() {    # the sudo timestamp refreshed every 50 s while the run lives
    local parent=$$
    ( while kill -0 "$parent" 2>/dev/null; do sudo -n -v 2>/dev/null || exit 0; sleep 50; done ) &
    SUDO_KEEPALIVE_PID=$!
}

sudo_keepalive_stop() {
    if [ -n "$SUDO_KEEPALIVE_PID" ]; then kill "$SUDO_KEEPALIVE_PID" 2>/dev/null || :; SUDO_KEEPALIVE_PID=; fi
}

keep_awake_start() {    # no idle sleep during the checks; the sleep check stops it first
    [ -z "$AWAKE_PID" ] || return 0
    have caffeinate || return 0
    caffeinate -i -w $$ &
    AWAKE_PID=$!
}

keep_awake_stop() {
    if [ -n "$AWAKE_PID" ]; then kill "$AWAKE_PID" 2>/dev/null || :; AWAKE_PID=; fi
}

# --- machine facts ---------------------------------------------------------------------------

facts() {
    LOG_FILE=$LOG_DIR/machine.log
    printf '== machine facts\n== %s\n\n' "$(ts)" > "$LOG_FILE"
    run sw_vers
    run uname -a
    run arch
    run sysctl -n hw.model
    run sysctl -n hw.memsize
    run sysctl -n hw.ncpu
    run sysctl -n kern.hv_support
    run sysctl -n machdep.cpu.brand_string
    run system_profiler SPHardwareDataType
    run system_profiler SPSoftwareDataType
    run ifconfig -a
    run netstat -rn
    run scutil --dns
    run pmset -g
    run brew --version
    run id
    run df -k "$HOME"
}

facts_after_boot() {
    LOG_FILE=$LOG_DIR/C4.log
    note ""
    note "== after the reboot: $(ts)"
    run uptime
    run sysctl -n kern.boottime
    run pmset -g sched
    run sudo pmset -g sched
    run sudo pfctl -s info
    run sudo pfctl -a "$PF_ANCHOR" -sr
    run launchctl list
    if [ -f "$STATE/calendar-reboot-due" ]; then
        note "the launchd calendar job scheduled before the reboot was due at $(cat "$STATE/calendar-reboot-due")"
    fi
}

# --- prerequisites and the programs it installs ----------------------------------------------

have() { command -v "$1" >/dev/null 2>&1; }

prereqs() {
    local missing=0 p
    if [ "$(uname -s)" != Darwin ]; then
        say "this script runs on macOS only (uname -s says '$(uname -s)')"
        return 1
    fi
    case $(uname -m) in
        arm64|x86_64) ;;
        *) say "this script runs on an Apple silicon (arm64) or Intel (x86_64) Mac, not $(uname -m)"; return 1 ;;
    esac
    if [ "$(sysctl -n kern.hv_support 2>/dev/null || echo 0)" != 1 ]; then
        say "this Mac has no Hypervisor.framework support (kern.hv_support is not 1): QEMU with HVF cannot run"
        missing=1
    fi
    if ! have brew; then
        say "Homebrew is missing, and the test installs qemu, dnsmasq, gnupg and vfkit with it:"
        say '  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
        missing=1
    fi
    for p in python3 ssh ssh-keygen curl hdiutil; do
        have "$p" || { say "$p is missing (python3 and ssh come with the Xcode command line tools: xcode-select --install)"; missing=1; }
    done
    if filevault_blocks_reboot; then
        say "FileVault is on: after the run's own reboot the Mac waits for its password at the console,"
        say "and SSH does not come back. Run with --no-reboot (the reboot and sleep checks are left out)."
        missing=1
    fi
    sudo_ready || missing=1
    [ "$missing" = 0 ]
}

filevault_blocks_reboot() {    # 0 when the run would reboot a Mac whose FileVault is on
    [ "$NO_REBOOT" = 0 ] || return 1
    fdesetup status 2>/dev/null | grep -q 'FileVault is On'
}

brew_have() { brew list --versions "$1" >/dev/null 2>&1; }

brew_ensure() {    # brew_ensure <formula>: installed once, recorded; its exit code
    local f=$1 rc
    if brew_have "$f"; then
        note "$f is installed already: $(brew list --versions "$f")"
        return 0
    fi
    run brew install "$f"
    rc=$?
    if [ $rc != 0 ]; then bad "brew install $f failed (exit $rc)"; fi
    return $rc
}

installs() {
    QID=setup
    LOG_FILE=$LOG_DIR/machine.log
    printf '\n== the programs the test needs\n== %s\n\n' "$(ts)" >> "$LOG_FILE"
    if ! brew_ensure qemu; then HAVE_QEMU=0; fi
    brew_ensure dnsmasq || :
    brew_ensure gnupg || :
    brew_ensure vfkit || note "vfkit is not installed: the Virtualization.framework candidate is checked from what is known without it"
    run brew list --versions
}

# --- the Fedora Cloud image ------------------------------------------------------------------

arch_name() {    # the arch as Fedora names it
    case $(uname -m) in
        arm64) printf 'aarch64\n' ;;
        *) printf 'x86_64\n' ;;
    esac
}

qemu_bin() {
    case $(uname -m) in
        arm64) printf 'qemu-system-aarch64\n' ;;
        *) printf 'qemu-system-x86_64\n' ;;
    esac
}

qemu_machine() {
    case $(uname -m) in
        arm64) printf 'virt,accel=hvf,highmem=on\n' ;;
        *) printf 'q35,accel=hvf\n' ;;
    esac
}

qemu_share() { printf '%s/share/qemu\n' "$(brew --prefix qemu 2>/dev/null || printf /usr/local)"; }

validsig_ok() {    # validsig_ok <gpgv --status-fd output> <fingerprint>: a VALIDSIG by that key (or its primary)
    awk -v f="$2" '$1 == "[GNUPG:]" && $2 == "VALIDSIG" { for (i = 3; i <= NF; i++) if ($i == f) ok = 1 } END { exit !ok }' "$1"
}

image_setup() {
    local arch base image checksum rc sha want
    LOG_FILE=$LOG_DIR/setup.log
    printf '== the Fedora Cloud image\n== %s\n\n' "$(ts)" > "$LOG_FILE"
    arch=$(arch_name)
    base=$MIRROR/$FEDORA_RELEASE/Cloud/$arch/images/
    if [ -f "$STATE/images/image-name" ] && [ -f "$STATE/images/$(cat "$STATE/images/image-name")" ]; then
        IMAGE_NAME=$(cat "$STATE/images/image-name")
    else
        run curl -fsSL -o "$STATE/images/listing.html" "$base" || { bad "the Fedora image directory is not reachable: $base"; return 1; }
        image=$(awk -v arch="$arch" -v rel="$FEDORA_RELEASE" '
            match($0, "Fedora-Cloud-Base-Generic-" rel "-[0-9.]+\\." arch "\\.qcow2") {
                print substr($0, RSTART, RLENGTH); exit
            }' "$STATE/images/listing.html")
        if [ -z "$image" ]; then
            bad "no Fedora Cloud Base Generic qcow2 for $arch in $base (the listing is in the log)"
            return 1
        fi
        checksum=$(printf '%s' "$image" | sed -E "s/^Fedora-Cloud-Base-Generic-$FEDORA_RELEASE-([0-9.]+)\.$arch\.qcow2$/Fedora-Cloud-$FEDORA_RELEASE-\1-$arch-CHECKSUM/")
        IMAGE_NAME=$image
        run curl -fsSL -o "$STATE/images/$checksum" "$base$checksum" || { bad "the CHECKSUM download failed"; return 1; }
        run curl -fsSL -o "$STATE/images/$image" "$base$image" || { bad "the image download failed"; return 1; }
        run curl -fsSL -o "$STATE/images/fedora.gpg" "$FEDORA_GPG" || { bad "Fedora's key could not be fetched from $FEDORA_GPG"; return 1; }
        mkdir -p "$STATE/gnupg"
        chmod 700 "$STATE/gnupg"
        run env GNUPGHOME="$STATE/gnupg" gpg --import "$STATE/images/fedora.gpg" || { bad "Fedora's key does not import"; return 1; }
        env GNUPGHOME="$STATE/gnupg" gpg --export > "$STATE/images/fedora-keyring.gpg" 2>> "$LOG_FILE"
        logcmd gpgv --status-fd 1 --keyring "$STATE/images/fedora-keyring.gpg" --output "$STATE/images/verified.txt" "$STATE/images/$checksum"
        gpgv --status-fd 1 --keyring "$STATE/images/fedora-keyring.gpg" --output "$STATE/images/verified.txt" \
            "$STATE/images/$checksum" > "$STATE/images/gpgv.status" 2>> "$LOG_FILE"
        rc=$?
        cat "$STATE/images/gpgv.status" >> "$LOG_FILE"
        if [ $rc != 0 ]; then
            bad "the CHECKSUM's signature is not good (gpgv exit $rc)"
            return 1
        fi
        if validsig_ok "$STATE/images/gpgv.status" "$FEDORA_KEY"; then
            ok "the CHECKSUM's good signature is by the key pinned here ($FEDORA_KEY)"
        else
            bad "the CHECKSUM's signature is not by the key pinned here ($FEDORA_KEY): not booted"
            return 1
        fi
        want=$(awk -v name="$image" '$1 == "SHA256" && index($0, "(" name ")") { sub(/.*= /, ""); print; exit }' "$STATE/images/verified.txt")
        sha=$(shasum -a 256 "$STATE/images/$image" | awk '{print $1}')
        expect_eq "the image's sha256 is the signed one" "$want" "$sha"
        [ -n "$want" ] && [ "$want" = "$sha" ] || { bad "the image is not the signed one: not booted"; return 1; }
        printf '%s\n' "$image" > "$STATE/images/image-name"
    fi
    IMAGE=$STATE/images/$IMAGE_NAME
    run qemu-img info "$IMAGE"
    run qemu-img info --output=json "$IMAGE"
    HAVE_IMAGE=1
    ok "the image is $IMAGE_NAME"
}

# --- VMs -------------------------------------------------------------------------------------

vm_dir() { printf '%s/vms/%s\n' "$STATE" "$1"; }

qmp() {    # qmp <socket> <json command>: one command, its answer in QMP_ANSWER
    local sock=$1 cmd=$2
    QMP_ANSWER=$(python3 - "$sock" "$cmd" <<'PY'
import json, socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(20)
s.connect(sys.argv[1])
f = s.makefile("rwb")
def one(obj=None):
    if obj is not None:
        f.write((json.dumps(obj) + "\n").encode())
        f.flush()
    return f.readline().decode(errors="replace").strip()
one()
one({"execute": "qmp_capabilities"})
print(one(json.loads(sys.argv[2])))
s.close()
PY
)
    printf '%s\n' "$QMP_ANSWER" >> "$LOG_FILE"
}

hmp() {    # hmp <socket> <monitor command>
    local cmd_json
    cmd_json=$(printf '%s' "$2" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))')
    qmp "$1" "{\"execute\":\"human-monitor-command\",\"arguments\":{\"command-line\":$cmd_json}}"
}

SSH_OPTS=()
ssh_opts() {
    SSH_OPTS=(-i "$STATE/ssh/id_ed25519" -o IdentitiesOnly=yes -o BatchMode=yes
              -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null
              -o LogLevel=ERROR -o ConnectTimeout=10)
}

vm_ssh() {    # vm_ssh <port> <command string>
    ssh "${SSH_OPTS[@]}" -p "$1" agent@127.0.0.1 "$2"
}

vm_exec() {    # vm_exec <port> <shell command>: a login shell in the VM
    vm_ssh "$1" "bash -lc $(printf '%q' "$2")"
}

vm_run() {    # vm_run <port> <command string>: recorded with its output, exit code returned
    local rc
    printf '%s $ in VM: %s\n' "$(ts)" "$2" >> "$LOG_FILE"
    vm_exec "$1" "$2" 2>&1 | tee -a "$LOG_FILE"
    rc=${PIPESTATUS[0]}
    printf '[exit %s]\n' "$rc" >> "$LOG_FILE"
    return $rc
}

vm_check() {    # vm_check <port> <what> <command string>
    local rc
    vm_run "$1" "$3"
    rc=$?
    if [ $rc = 0 ]; then ok "$2"; else bad "$2 (exit $rc)"; fi
    return 0
}

vm_put() {    # vm_put <port> <local file> <remote path>
    local rc
    logcmd scp -P "$1" "$2" "agent@127.0.0.1:$3"
    scp -q "${SSH_OPTS[@]}" -P "$1" "$2" "agent@127.0.0.1:$3" >> "$LOG_FILE" 2>&1
    rc=$?
    printf '[exit %s]\n' "$rc" >> "$LOG_FILE"
    return $rc
}

vm_ready() { vm_ssh "$1" true >/dev/null 2>&1; }

make_seed() {    # make_seed <name>: the NoCloud seed of one VM
    local name=$1 dir=$STATE/seed/$1 key
    key=$(cat "$STATE/ssh/id_ed25519.pub")
    mkdir -p "$dir"
    printf 'instance-id: agentbox-hwtest-%s\nlocal-hostname: %s\n' "$name" "$name" > "$dir/meta-data"
    cat > "$dir/user-data" <<EOF
#cloud-config
users:
  - name: agent
    groups: wheel
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    ssh_authorized_keys:
      - $key
ssh_pwauth: false
disable_root: true
runcmd:
  - systemctl enable --now qemu-guest-agent
EOF
    rm -f "$dir/seed.iso"
    run hdiutil makehybrid -o "$dir/seed.iso" -iso -joliet -default-volume-name cidata "$dir"
}

qemu_starts() {    # qemu_starts <log> <command...>: 0 when it still runs after 3 s (then it is stopped)
    local log=$1 pid
    shift
    logcmd "$@"
    "$@" > "$log" 2>&1 &
    pid=$!
    sleep 3
    if kill -0 "$pid" 2>/dev/null; then
        kill "$pid" 2>/dev/null
        wait "$pid" 2>/dev/null
        cat "$log" >> "$LOG_FILE"
        printf '[still running after 3 s: it starts]\n' >> "$LOG_FILE"
        return 0
    fi
    wait "$pid" 2>/dev/null
    cat "$log" >> "$LOG_FILE"
    printf '[ended within 3 s: it does not start]\n' >> "$LOG_FILE"
    return 1
}

vmnet_works_as_user() {    # 0 when QEMU can use vmnet without root on this Mac
    local probe=$STATE/vmnet-as-user.log
    # -cpu host as the VMs have it: on Apple silicon HVF refuses the default CPU model
    if qemu_starts "$probe" "$(qemu_bin)" -nodefaults -display none -machine "$(qemu_machine)" -cpu host \
            -S -monitor none -netdev vmnet-host,id=n0 -device virtio-net-pci,netdev=n0; then
        note "QEMU used vmnet as the user $(id -un)"
        return 0
    fi
    note "QEMU could not use vmnet as the user $(id -un); it is tried as root"
    return 1
}

vm_mac() {    # vm_mac <name> <nic number>: a MAC of its own per VM and NIC (QEMU's default is the same in every VM)
    local id=09
    case $1 in vm1) id=01 ;; vm2) id=02 ;; esac
    printf '52:54:00:ab:%s:%02d\n' "$id" "$2"
}

vm_args() {    # vm_args <name> <port> <vmnet>: ARGS, the QEMU arguments before the extras
    local name=$1 port=$2 vmnet=$3 dir
    dir=$(vm_dir "$name")
    ARGS=(-name "agentbox-hw-$name" -machine "$(qemu_machine)" -cpu host -smp 2 -m "$MEMORY_MIB")
    if [ "$(uname -m)" = arm64 ]; then
        [ -f "$dir/vars.fd" ] || cp "$(qemu_share)/edk2-arm-vars.fd" "$dir/vars.fd"
        ARGS+=(-drive "if=pflash,format=raw,readonly=on,file=$(qemu_share)/edk2-aarch64-code.fd")
        ARGS+=(-drive "if=pflash,format=raw,file=$dir/vars.fd")
    fi
    ARGS+=(-drive "if=none,id=sys,file=$dir/system.qcow2,format=qcow2")
    ARGS+=(-device virtio-blk-pci,drive=sys,bootindex=1)
    ARGS+=(-drive "if=none,id=seed,file=$dir/seed.iso,format=raw,readonly=on")
    ARGS+=(-device virtio-blk-pci,drive=seed)
    # a PCIe root port for A5's hot-plug: the root bus pcie.0 of q35 and virt takes none
    ARGS+=(-device pcie-root-port,id=hotplug0,chassis=1)
    ARGS+=(-netdev "user,id=user0,hostfwd=tcp:127.0.0.1:$port-:22" -device "virtio-net-pci,netdev=user0,mac=$(vm_mac "$name" 1)")
    if [ "$vmnet" = 1 ]; then
        ARGS+=(-netdev "$VMNET_KIND,id=vmnet0$VMNET_OPTS" -device "virtio-net-pci,netdev=vmnet0,mac=$(vm_mac "$name" 2)")
    fi
    ARGS+=(-chardev "socket,id=ga,path=$dir/guest-agent.sock,server=on,wait=off")
    ARGS+=(-device virtio-serial-pci -device virtserialport,chardev=ga,name=org.qemu.guest_agent.0)
    ARGS+=(-fw_cfg "name=opt/agentbox/env,file=$dir/fwcfg.env")
    ARGS+=(-display none -serial "file:$dir/serial.log")
    ARGS+=(-monitor "unix:$dir/monitor.sock,server,nowait" -qmp "unix:$dir/qmp.sock,server,nowait")
    if "$(qemu_bin)" -device help 2>/dev/null | grep -q virtio-9p; then
        ARGS+=(-virtfs "local,path=$STATE/share,mount_tag=agentboxhwt,security_model=none")
    fi
}

vm_launch() {    # vm_launch <name> <port> <sudo or empty> [extra QEMU arguments...]
    local name=$1 port=$2 use_sudo=$3 dir pid rc
    shift 3
    dir=$(vm_dir "$name")
    if [ $# -gt 0 ]; then ARGS+=("$@"); fi
    ARGS+=(-pidfile "$dir/qemu.pid" -daemonize)
    $use_sudo rm -f "$dir/qmp.sock" "$dir/monitor.sock" "$dir/guest-agent.sock" 2>/dev/null || :
    logcmd $use_sudo "$(qemu_bin)" "${ARGS[@]}"
    $use_sudo "$(qemu_bin)" "${ARGS[@]}" >> "$LOG_FILE" 2>&1
    rc=$?
    printf '[exit %s]\n' "$rc" >> "$LOG_FILE"
    if [ $rc != 0 ]; then
        bad "QEMU did not start $name (exit $rc; its output is in the log)"
        return 1
    fi
    pid=$(cat "$dir/qemu.pid" 2>/dev/null || :)
    if [ -n "$use_sudo" ]; then
        sudo chmod 0666 "$dir/qmp.sock" "$dir/monitor.sock" "$dir/guest-agent.sock" 2>/dev/null || :
    fi
    awk -F '\t' -v n="$name" '$1 != n' "$STATE/running.tsv" > "$STATE/running.tsv.new"
    mv "$STATE/running.tsv.new" "$STATE/running.tsv"
    printf '%s\t%s\t%s\t%s\t%s\n' "$name" "$port" "$pid" "$dir" "$use_sudo" >> "$STATE/running.tsv"
    note "QEMU of $name: pid $pid${use_sudo:+ (as root, for vmnet)}"
    return 0
}

vm_sudo_of() {
    awk -F '\t' -v n="$1" '$1 == n { print $5 }' "$STATE/running.tsv"
}

vm_vmnet_of() {    # 1 when the VM was started with the vmnet network
    cat "$(vm_dir "$1")/vmnet" 2>/dev/null || echo 0
}

start_vm() {    # start_vm <name> <port> <vmnet 0/1>: the VM in the background, SSH waits for boot
    local name=$1 port=$2 vmnet=$3 dir use_sudo=
    dir=$(vm_dir "$name")
    mkdir -p "$dir"
    if [ ! -f "$STATE/ssh/id_ed25519" ]; then
        run ssh-keygen -q -t ed25519 -N '' -C "Agent Box Mac hardware test" -f "$STATE/ssh/id_ed25519" || return 1
    fi
    ssh_opts
    [ -f "$dir/system.qcow2" ] || run qemu-img create -f qcow2 -F qcow2 -b "$IMAGE" "$dir/system.qcow2" 20G || return 1
    [ -f "$dir/seed.iso" ] || make_seed "$name"
    printf 'agentbox hardware test\n' > "$dir/fwcfg.env"
    if [ "$vmnet" = 1 ]; then
        if [ "$HAVE_VMNET" = 0 ] && [ ! -f "$STATE/ifconfig.before" ]; then
            ifconfig -a | grep -E '^[a-z]' | awk '{print $1}' | tr -d ':' | sort > "$STATE/ifconfig.before"
        fi
        if ! vmnet_works_as_user; then use_sudo=sudo; fi
    fi
    vm_args "$name" "$port" "$vmnet"
    if ! vm_launch "$name" "$port" "$use_sudo"; then
        if [ "$vmnet" = 1 ]; then
            note "the VM did not start with the vmnet network: trying once without it"
            vmnet=0
            vm_args "$name" "$port" 0
            vm_launch "$name" "$port" "" || return 1
        else
            return 1
        fi
    fi
    printf '%s\n' "$vmnet" > "$dir/vmnet"
    if wait_for "SSH into $name on port $port" 600 vm_ready "$port"; then
        ok "the VM boots and SSH answers on port $port"
    else
        bad "no SSH into $name in 10 minutes (its serial console: $dir/serial.log)"
        return 1
    fi
    vm_put "$port" "$STATE/bin/probe.py" /home/agent/probe.py || :
    vm_put "$port" "$STATE/bin/forward.py" /home/agent/forward.py || :
    if [ "$vmnet" = 1 ]; then
        vmnet_interface
        vmnet_address "$name" "$port"
    fi
    return 0
}

net_of() {    # net_of <address> <mask, 0xffffff00 as ifconfig prints it, or 255.255.255.0>: e.g. 192.168.64.0/24
    python3 - "$1" "$2" <<'PY'
import ipaddress, sys
a, m = sys.argv[1], sys.argv[2]
if m.lower().startswith("0x"):
    m = str(ipaddress.IPv4Address(int(m, 16)))
print(ipaddress.IPv4Network("%s/%s" % (a, m), strict=False))
PY
}

vmnet_interface() {    # after the first vmnet VM started: the new interface with an address
    local line addr mask
    ifconfig -a > "$STATE/ifconfig.after"
    if [ -n "$VIF" ]; then
        note "the vmnet network is there already: $VIF, the Host $HADDR, $VNET"
        return 0
    fi
    for line in $(ifconfig -a | grep -E '^[a-z]' | awk '{print $1}' | tr -d ':'); do
        grep -qx "$line" "$STATE/ifconfig.before" && continue
        addr=$(ifconfig "$line" | awk '/inet / {print $2; exit}')
        [ -n "$addr" ] || continue
        mask=$(ifconfig "$line" | awk '/inet / {print $4; exit}')
        VIF=$line
        HADDR=$addr
        VNET=$(net_of "$addr" "$mask")
        break
    done
    if [ -n "$VIF" ]; then
        HAVE_VMNET=1
        note "the vmnet network: interface $VIF, the Host $HADDR, $VNET"
    else
        note "no new vmnet interface was found (ifconfig is in the log)"
    fi
}

vmnet_address() {    # vmnet_address <name> <port>: the VM's address and interface on the vmnet network
    local name=$1 port=$2 prefix addr nic static
    [ -n "$HADDR" ] || return 0
    prefix=$(printf '%s' "$HADDR" | cut -d. -f1-3).
    addr=$(vm_ssh "$port" "ip -4 -o addr show | awk -v p=$prefix '\$4 ~ (\"^\" p) { split(\$4, a, \"/\"); print a[1]; exit }'" 2>/dev/null || :)
    if [ -z "$addr" ]; then
        nic=$(vm_ssh "$port" "ip -o link show | awk -F': ' -v s=\$(ip -4 -o addr show | awk '\$4 ~ /^10\\.0\\.2\\./ { print \$2; exit }') '\$2 != \"lo\" && \$2 != s { print \$2; exit }'" 2>/dev/null || :)
        # a static address of its own per VM
        case $name in vm1) static=201 ;; vm2) static=202 ;; *) static=209 ;; esac
        note "the VM got no address on $VNET from macOS's DHCP: trying the static ${prefix}$static on $nic"
        vm_exec "$port" "sudo ip link set $nic up; sudo ip addr add ${prefix}$static/24 dev $nic" >> "$LOG_FILE" 2>&1 || :
        addr=$(vm_ssh "$port" "ip -4 -o addr show | awk -v p=$prefix '\$4 ~ (\"^\" p) { split(\$4, a, \"/\"); print a[1]; exit }'" 2>/dev/null || :)
    fi
    case $name in
        vm1)
            VMADDR=$addr
            VMIF=$(vm_ssh "$port" "ip -4 -o addr show | awk -v p=$prefix '\$4 ~ (\"^\" p) { print \$2; exit }'" 2>/dev/null || :)
            ;;
        vm2) VM2ADDR=$addr ;;
    esac
    note "$name's address on the vmnet network: ${addr:-none}"
    if [ "$name" = vm1 ]; then note "VM1's interface on it: ${VMIF:-none}"; fi
}

stop_vm_by() {    # stop_vm_by <name> <pid> <sudo or empty>
    local name=$1 pid=$2 use_sudo=$3
    [ -n "$pid" ] || return 0
    # after a reboot the pid may be another process's: only a QEMU is stopped
    if ! ps -p "$pid" -o command= 2>/dev/null | grep -q qemu-system; then
        note "$name (pid $pid) is not running"
        return 0
    fi
    if alive "$pid"; then
        $use_sudo kill "$pid" 2>/dev/null || :
        sleep 2
        if alive "$pid"; then $use_sudo kill -9 "$pid" 2>/dev/null || :; fi
    fi
    note "stopped $name (pid $pid)"
}

stop_vm() {    # stop_vm <name>
    local name=$1 line pid use_sudo
    [ -f "$STATE/running.tsv" ] || return 0
    line=$(awk -F '\t' -v n="$name" '$1 == n' "$STATE/running.tsv")
    if [ -n "$line" ]; then
        pid=$(printf '%s\n' "$line" | cut -f 3)
        use_sudo=$(printf '%s\n' "$line" | cut -f 5)
        stop_vm_by "$name" "$pid" "$use_sudo"
        awk -F '\t' -v n="$name" '$1 != n' "$STATE/running.tsv" > "$STATE/running.tsv.new"
        mv "$STATE/running.tsv.new" "$STATE/running.tsv"
    fi
}

vmnet_recheck() {    # after VM1 started again: the Host's vmnet interface may have been made anew
    local cur
    [ "$HAVE_VMNET" = 1 ] || return 0
    cur=$(ifconfig -a | awk -v a="$HADDR" '/^[a-z]/ { i = $1; sub(":", "", i) } $1 == "inet" && $2 == a { print i; exit }')
    [ "$cur" != "$VIF" ] || return 0
    note "the vmnet interface changed: it was $VIF with $HADDR, now '${cur:-none}' has that address"
    if [ -n "$cur" ]; then
        VIF=$cur
        return 0
    fi
    VIF=; HADDR=; VNET=; HAVE_VMNET=0
    vmnet_interface
    vmnet_address vm1 "$VM1_PORT"
}

vm1_cold_boot() {    # vm1_cold_boot <why>: VM1 started again from its disk; HAVE_VM1=0 if it does not come back
    local use_sudo vmnet
    use_sudo=$(vm_sudo_of vm1)
    vmnet=$(vm_vmnet_of vm1)
    note "VM1 is started again from its disk ($1)"
    stop_vm vm1
    vm_args vm1 "$VM1_PORT" "$vmnet"
    if vm_launch vm1 "$VM1_PORT" "$use_sudo" && wait_for "SSH into vm1 after a cold boot" 600 vm_ready "$VM1_PORT"; then
        note "VM1 is back after a cold boot"
        vmnet_recheck
        return 0
    fi
    HAVE_VM1=0
    bad "VM1 does not come back after a cold boot ($1): the later checks that need it are skipped"
    return 1
}

# --- the helper files it writes into its state directory --------------------------------------

helpers_write() {
    cat > "$STATE/bin/probe.py" <<'PY'
#!/usr/bin/env python3
"""Small probes for the Mac hardware test: what a VM or the Mac sees.

  probe.py tcp <host> <port> [seconds]      connect; connected/refused/no answer, with seconds
  probe.py udp <host> <port> [seconds]      send; reply/refused/no answer
  probe.py tls <host> <port> <server name>   a TLS handshake; the certificate checked
  probe.py dns <server> <name> [A|AAAA]      one UDP DNS query; the rcode and answers
  probe.py download <url> <bytes> [address]  the first <bytes> of a URL; MiB/s
  probe.py disk <dir> <mib>                  write with fsync (F_FULLFSYNC on macOS), read back; MiB/s each

Exit: 0 when the probe got what it asked for, 1 when refused or failed, 2 on no answer.
"""
import fcntl, os, socket, ssl, struct, sys, time, urllib.parse


def tcp(host, port, seconds=5):
    start = time.time()
    try:
        s = socket.create_connection((host, int(port)), float(seconds))
    except ConnectionRefusedError:
        print("refused after %.2fs" % (time.time() - start))
        return 1
    except socket.timeout:
        print("no answer after %.2fs" % (time.time() - start))
        return 2
    except OSError as e:
        print("error after %.2fs: %s" % (time.time() - start, e))
        return 1
    try:
        s.settimeout(1.0)
        data = s.recv(200)
    except OSError:
        data = b""
    print("connected after %.2fs, %d bytes back: %r" % (time.time() - start, len(data), data[:80]))
    s.close()
    return 0


def udp(host, port, seconds=5):
    start = time.time()
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    s = socket.socket(family, socket.SOCK_DGRAM)
    s.settimeout(float(seconds))
    try:
        # connected: an ICMP port unreachable comes back as ECONNREFUSED
        s.connect((host, int(port)))
        s.send(b"agentbox hardware test\n")
        data = s.recv(200)
        print("reply after %.2fs from %s: %r" % (time.time() - start, host, data[:80]))
        return 0
    except ConnectionRefusedError:
        print("refused after %.2fs" % (time.time() - start))
        return 1
    except socket.timeout:
        print("no answer after %.2fs" % (time.time() - start))
        return 2
    except OSError as e:
        print("error after %.2fs: %s" % (time.time() - start, e))
        return 1


def tls(host, port, name, seconds=10):
    start = time.time()
    try:
        raw = socket.create_connection((host, int(port)), float(seconds))
        conn = ssl.create_default_context().wrap_socket(raw, server_hostname=name)
    except socket.timeout:
        print("no answer after %.2fs" % (time.time() - start))
        return 2
    except ConnectionRefusedError:
        print("refused after %.2fs" % (time.time() - start))
        return 1
    except (OSError, ssl.SSLError) as e:
        print("error after %.2fs: %s" % (time.time() - start, e))
        return 1
    print("TLS handshake with %s (%s) after %.2fs: %s" % (name, host, time.time() - start, conn.version()))
    conn.close()
    return 0


def query(server, name, qtype):
    kind = {"A": 1, "AAAA": 28}[qtype]
    header = struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
    qname = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\x00"
    packet = header + qname + struct.pack(">HH", kind, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    s.sendto(packet, (server, 53))
    data, _ = s.recvfrom(4096)
    _, flags, _, ancount = struct.unpack(">HHHH", data[:8])
    rcode = flags & 0xF
    answers = []
    pos = 12 + len(qname) + 4
    for _ in range(ancount):
        while data[pos] & 0xC0 != 0xC0 and data[pos] != 0:
            pos += data[pos] + 1
        pos += 2 if data[pos] & 0xC0 == 0xC0 else 1
        rtype, _, _, rdlen = struct.unpack(">HHIH", data[pos:pos + 10])
        pos += 10
        if rtype == 1 and rdlen == 4:
            answers.append(socket.inet_ntoa(data[pos:pos + 4]))
        elif rtype == 28 and rdlen == 16:
            answers.append(socket.inet_ntop(socket.AF_INET6, data[pos:pos + 16]))
        pos += rdlen
    print("rcode=%d answers=%s" % (rcode, ",".join(answers) or "none"))
    return 0


def download(url, limit, address=None):
    u = urllib.parse.urlsplit(url)
    host = u.hostname
    port = u.port or (443 if u.scheme == "https" else 80)
    limit = int(limit)
    raw = socket.create_connection((address or host, port), 15)
    if u.scheme == "https":
        raw = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    path = u.path or "/"
    if u.query:
        path += "?" + u.query
    request = ("GET %s HTTP/1.1\r\nHost: %s\r\nRange: bytes=0-%d\r\n"
               "User-Agent: agentbox-hwtest\r\nConnection: close\r\n\r\n" % (path, host, limit - 1))
    start = time.time()
    raw.sendall(request.encode())
    f = raw.makefile("rb")
    status = f.readline().decode(errors="replace").strip()
    while True:
        line = f.readline()
        if line in (b"\r\n", b"\n", b""):
            break
    got = 0
    while got < limit:
        chunk = f.read(min(65536, limit - got))
        if not chunk:
            break
        got += len(chunk)
    seconds = time.time() - start
    raw.close()
    print("status=%r bytes=%d seconds=%.2f MiB/s=%.2f" % (status, got, seconds, got / seconds / 1048576 if seconds else 0))
    return 0 if got >= limit else 1


def disk(directory, mib):
    mib = int(mib)
    path = os.path.join(directory, "agentbox-hwtest-disk")
    block = os.urandom(1048576)
    start = time.time()
    with open(path, "wb") as f:
        for _ in range(mib):
            f.write(block)
        f.flush()
        os.fsync(f.fileno())
        if hasattr(fcntl, "F_FULLFSYNC"):
            # macOS: fsync leaves the drive's cache; F_FULLFSYNC flushes it, as a Linux fsync does
            fcntl.fcntl(f.fileno(), fcntl.F_FULLFSYNC)
    written = time.time() - start
    start = time.time()
    total = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1048576)
            if not chunk:
                break
            total += len(chunk)
    read = time.time() - start
    os.unlink(path)
    how = "fsync+F_FULLFSYNC" if hasattr(fcntl, "F_FULLFSYNC") else "fsync"
    print("write MiB/s=%.2f (%d MiB, %s) read MiB/s=%.2f (%d MiB)"
          % (mib / written if written else 0, mib, how, total / 1048576 / read if read else 0, total // 1048576))
    return 0


def main(argv):
    what = argv[1]
    if what == "tcp":
        return tcp(argv[2], argv[3], *argv[4:5])
    if what == "udp":
        return udp(argv[2], argv[3], *argv[4:5])
    if what == "tls":
        return tls(argv[2], argv[3], argv[4])
    if what == "dns":
        return query(argv[2], argv[3], argv[4] if len(argv) > 4 else "A")
    if what == "download":
        return download(argv[2], argv[3], argv[4] if len(argv) > 4 else None)
    if what == "disk":
        return disk(argv[2], argv[3])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
PY
    cat > "$STATE/bin/forward.py" <<'PY'
#!/usr/bin/env python3
"""A TCP forwarder standing in for the Host's proxy in the numbers of the hardware test.

Agent Box's proxy accepts a VM's connection on the Host, reads the TLS server name and opens
the connection to the real destination; this one forwards every byte to one fixed destination,
the same TCP path through one process on the Host without the policy. It stands in for the
proxy only; it is not part of Agent Box.

  forward.py <listen address> <port> <connect host> <connect port>
"""
import socket, sys, threading


def pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def one(client, host, port):
    try:
        upstream = socket.create_connection((host, port), 15)
    except OSError:
        client.close()
        return
    threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
    pipe(upstream, client)
    client.close()
    upstream.close()


def main(argv):
    listen, port, host, to_port = argv[1], int(argv[2]), argv[3], int(argv[4])
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((listen, port))
    s.listen(16)
    print("forwarding %s:%d to %s:%d" % (listen, port, host, to_port), flush=True)
    while True:
        c, _ = s.accept()
        threading.Thread(target=one, args=(c, host, to_port), daemon=True).start()


if __name__ == "__main__":
    main(sys.argv)
PY
    cat > "$STATE/bin/socket_handler.py" <<'PY'
#!/usr/bin/env python3
"""What launchd starts for the hardware test's sockets.

  socket_handler.py <record file>            a listening socket (launchd Sockets, KeepAlive)
  socket_handler.py <record file> connection an inetd-style connection (stdin/stdout)

It records its pid and uid, and the peer, so the test can see that launchd handed the
socket over and as which user it ran.
"""
import ctypes, os, socket, sys


def listening():
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    fds = ctypes.POINTER(ctypes.c_int)()
    count = ctypes.c_size_t()
    if lib.launch_activate_socket(b"Listeners", ctypes.byref(fds), ctypes.byref(count)) == 0 and count.value:
        return socket.fromfd(fds[0], socket.AF_INET, socket.SOCK_STREAM)
    return socket.fromfd(3, socket.AF_INET, socket.SOCK_STREAM)


def main(argv):
    out = argv[1]
    mode = argv[2] if len(argv) > 2 else "listen"
    line = "pid=%d uid=%d euid=%d mode=%s" % (os.getpid(), os.getuid(), os.geteuid(), mode)
    if mode == "connection":
        conn = socket.fromfd(0, socket.AF_INET, socket.SOCK_STREAM)
        peer = conn.getpeername()
        line += " peer=%s:%s" % (peer[0], peer[1])
        with open(out, "a") as f:
            f.write(line + "\n")
        conn.sendall(b"hello from launchd pid=%d\n" % os.getpid())
        conn.close()
        return 0
    s = listening()
    conn, peer = s.accept()
    line += " peer=%s:%s" % (peer[0], peer[1])
    with open(out, "a") as f:
        f.write(line + "\n")
    conn.sendall(b"hello from launchd\n")
    conn.close()
    s.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
PY
    cat > "$STATE/bin/calendar_job.py" <<'PY'
#!/usr/bin/env python3
"""A launchd StartCalendarInterval job: record when it ran, so a run missed while the Mac
was off or asleep can be seen afterwards.

  calendar_job.py <output file>
"""
import sys, time

with open(sys.argv[1], "a") as f:
    f.write("ran %s epoch=%d\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), int(time.time())))
PY
    # everything allowed but the network: without (allow default) a profile denies all,
    # and the check would pass because python3 cannot even start
    cat > "$STATE/bin/deny-network.sb" <<'SB'
(version 1)
(allow default)
(deny network*)
SB
    chmod 755 "$STATE/bin/probe.py" "$STATE/bin/forward.py" "$STATE/bin/socket_handler.py" "$STATE/bin/calendar_job.py"
}

# --- question A: a VM ------------------------------------------------------------------------

need_vm1() {
    [ "$HAVE_VM1" = 1 ] && return 0
    skipped "needs VM1, which did not boot"
    return 1
}

check_vm_boot() {
    local dir base_before base_after
    question A1 "QEMU with HVF boots a Fedora disk (aarch64 UEFI on Apple silicon, x86_64 on Intel) from a qcow2 with a backing file"
    if [ "$HAVE_QEMU" = 0 ]; then
        skipped "QEMU is not installed"
        return
    fi
    note "the Fedora image's download and check: logs/setup.log"
    image_setup || { skipped "no checked Fedora image, so no VM check runs"; return; }
    dir=$(vm_dir vm1)
    base_before=$(stat -f '%z %m' "$IMAGE")
    if start_vm vm1 "$VM1_PORT" 1; then
        HAVE_VM1=1
        base_after=$(stat -f '%z %m' "$IMAGE")
        expect_eq "the base image is unchanged by the VM (size and mtime)" "$base_before" "$base_after"
        capture backing qemu-img info -U "$dir/system.qcow2"
        expect_contains "the System disk has the Fedora image as its backing file" "$backing" "backing file: $IMAGE"
        vm_run "$VM1_PORT" "cat /etc/os-release | head -3"
        vm_check "$VM1_PORT" "the guest is Fedora" "grep -q '^ID=fedora' /etc/os-release"
        runner_fact qemu-hvf boot "yes: Fedora booted from a qcow2 with a backing file"
    else
        runner_fact qemu-hvf boot "no"
        bad "no VM boots, so nothing of the VM checks can run (the serial console is in the log)"
    fi
}

check_fw_cfg() {
    local want got
    question A2 "the VM reads an fw_cfg file (ADR 0016)"
    need_vm1 || { runner_fact qemu-hvf fw-cfg "not checked"; return; }
    want=$(cat "$(vm_dir vm1)/fwcfg.env")
    vm_capture got "$VM1_PORT" "sudo modprobe qemu_fw_cfg 2>/dev/null; sudo cat /sys/firmware/qemu_fw_cfg/by_name/opt/agentbox/env/raw"
    expect_eq "the VM reads opt/agentbox/env as the Host wrote it" "$want" "$got"
    case $got in
        "$want") runner_fact qemu-hvf fw-cfg "yes: opt/agentbox/env" ;;
        *) runner_fact qemu-hvf fw-cfg "no" ;;
    esac
}

check_guest_agent() {
    local sock out
    question A3 "the guest agent answers over a socket on the Host"
    need_vm1 || { runner_fact qemu-hvf guest-agent "not checked"; return; }
    sock=$(vm_dir vm1)/guest-agent.sock
    out=$(python3 - "$sock" <<'PY'
import socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(10)
s.connect(sys.argv[1])
f = s.makefile("rwb")
f.write(b'{"execute":"guest-ping"}\n')
f.flush()
print(f.readline().decode(errors="replace").strip())
PY
)
    printf 'guest-ping answer: %s\n' "$out" >> "$LOG_FILE"
    expect_contains "guest-ping is answered over the Host's socket" "$out" '"return"'
    vm_check "$VM1_PORT" "qemu-guest-agent runs in the VM" "systemctl is-active qemu-guest-agent"
    case $out in
        *'"return"'*) runner_fact qemu-hvf guest-agent "yes: unix socket on the Host" ;;
        *) runner_fact qemu-hvf guest-agent "no" ;;
    esac
}

check_pause() {
    local sock dir waited status use_sudo vmnet pid boot_id after
    question A4 "Pause (libvirt's managed save) and waking from it"
    need_vm1 || { runner_fact qemu-hvf pause "not checked"; return; }
    sock=$(vm_dir vm1)/qmp.sock
    dir=$(vm_dir vm1)
    # what only the RAM keeps: the kernel's boot id and a file in /dev/shm (tmpfs); a cold
    # boot in place of the wake changes the one and loses the other
    vm_capture boot_id "$VM1_PORT" "echo alive > /dev/shm/agentbox-before-pause && cat /proc/sys/kernel/random/boot_id"
    qmp "$sock" '{"execute":"query-status"}'
    expect_contains "the VM runs" "$QMP_ANSWER" running
    qmp "$sock" '{"execute":"stop"}'
    qmp "$sock" '{"execute":"query-status"}'
    expect_contains "QMP stop pauses it (a freeze)" "$QMP_ANSWER" paused
    qmp "$sock" '{"execute":"cont"}'
    qmp "$sock" '{"execute":"query-status"}'
    expect_contains "QMP cont resumes it" "$QMP_ANSWER" running
    # the managed save: the RAM to a file, quit, start again from it. VM1 is quit only once
    # the save completed; a refused or failed save leaves it running.
    use_sudo=$(vm_sudo_of vm1)
    vmnet=$(vm_vmnet_of vm1)
    $use_sudo rm -f "$dir/ram.save" 2>/dev/null || :
    qmp "$sock" "{\"execute\":\"migrate\",\"arguments\":{\"uri\":\"exec:cat > $dir/ram.save\"}}"
    case $QMP_ANSWER in
        *'"error"'*|'')
            bad "QEMU refuses the migration to a file (the managed save): ${QMP_ANSWER:-no answer}"
            runner_fact qemu-hvf pause "partial: QMP stop/cont; the save to a file is refused"
            return
            ;;
    esac
    status=
    waited=0
    while [ $waited -lt 300 ]; do
        qmp "$sock" '{"execute":"query-migrate"}'
        case $QMP_ANSWER in
            *'"completed"'*) status=completed; break ;;
            *'"failed"'*|*'"cancelled"'*|*'"error"'*) status=failed; break ;;
            *'"status"'*) ;;
            *) status="not started (query-migrate shows no migration)"; break ;;
        esac
        sleep 2
        waited=$((waited + 2))
    done
    if [ "$status" != completed ]; then
        bad "the RAM is not saved (${status:-still running after 300 s}): $QMP_ANSWER"
        runner_fact qemu-hvf pause "partial: QMP stop/cont; the save to a file does not complete"
        qmp "$sock" '{"execute":"migrate_cancel"}'
        qmp "$sock" '{"execute":"cont"}'
        if vm_ready "$VM1_PORT"; then
            note "VM1 runs on after the failed save"
        else
            vm1_cold_boot "it does not answer after the failed save"
        fi
        return
    fi
    ok "the RAM is saved to disk ($(ls -l "$dir/ram.save" 2>/dev/null | awk '{print $5}') bytes)"
    pid=$(awk -F '\t' '$1 == "vm1" { print $3 }' "$STATE/running.tsv")
    qmp "$sock" '{"execute":"quit"}'
    waited=0
    while [ -n "$pid" ] && alive "$pid" && [ $waited -lt 30 ]; do sleep 1; waited=$((waited + 1)); done
    vm_args vm1 "$VM1_PORT" "$vmnet"
    if vm_launch vm1 "$VM1_PORT" "$use_sudo" -incoming "exec:cat $dir/ram.save" \
            && wait_for "SSH after waking from the save" 300 vm_ready "$VM1_PORT"; then
        vm_capture after "$VM1_PORT" "printf 'marker=%s boot=%s\\n' \"\$(cat /dev/shm/agentbox-before-pause 2>/dev/null)\" \"\$(cat /proc/sys/kernel/random/boot_id)\""
        if [ -n "$boot_id" ] && [ "$after" = "marker=alive boot=$boot_id" ]; then
            ok "the VM woke from its RAM: the same boot id ($boot_id) and the marker in /dev/shm"
        else
            bad "the VM was booted anew, not woken from its RAM (before: boot=$boot_id; after: $after)"
        fi
        vm_run "$VM1_PORT" "uptime"
        runner_fact qemu-hvf pause "yes: QMP stop/cont, and migration to a file and back"
        vmnet_recheck
    else
        bad "the VM does not wake from the saved RAM"
        runner_fact qemu-hvf pause "partial: the save, not the wake"
        vm1_cold_boot "the wake from the saved RAM failed"
    fi
    $use_sudo rm -f "$dir/ram.save" 2>/dev/null || :
}

hmp_failed() {    # 0 when the last HMP command's answer is an error
    case $QMP_ANSWER in
        *'"error"'*|*Error*|*error:*|*"does not support"*|*"not found"*) return 0 ;;
    esac
    return 1
}

check_readonly_disk() {
    local dir sock rc want got out attached=0 detached=0
    question A5 "a read-only disk is attached to and detached from a running VM (ADR 0015)"
    need_vm1 || { runner_fact qemu-hvf ro-disk "not checked"; return; }
    dir=$(vm_dir vm1)
    sock=$(vm_dir vm1)/qmp.sock
    dd if=/dev/urandom of="$dir/inbox.tar" bs=1048576 count=4 2>> "$LOG_FILE"
    want=$(openssl dgst -sha256 "$dir/inbox.tar" | awk '{print $NF}')
    hmp "$sock" "drive_add 0 if=none,id=inbox,file=$dir/inbox.tar,format=raw,readonly=on"
    if hmp_failed; then bad "drive_add of the read-only file fails: $QMP_ANSWER"; fi
    # onto the PCIe root port: the root bus takes no hot-plug
    hmp "$sock" "device_add virtio-blk-pci,id=inboxdev,drive=inbox,serial=agentbox-inbox,bus=hotplug0"
    if hmp_failed; then bad "device_add onto the root port hotplug0 fails: $QMP_ANSWER"; fi
    vm_run "$VM1_PORT" "for i in \$(seq 1 20); do [ -e /dev/disk/by-id/virtio-agentbox-inbox ] && break; sleep 1; done; ls -l /dev/disk/by-id/virtio-agentbox-inbox"
    if [ $? = 0 ]; then
        attached=1
        ok "the disk appears in the running VM"
    else
        bad "the hot-plugged disk does not appear in the VM"
    fi
    vm_capture got "$VM1_PORT" "sudo openssl dgst -sha256 /dev/disk/by-id/virtio-agentbox-inbox | awk '{print \$NF}'"
    expect_eq "the VM reads exactly the Host's file" "$want" "$got"
    if [ "$attached" = 1 ]; then
        vm_capture out "$VM1_PORT" "sudo dd if=/dev/zero of=/dev/disk/by-id/virtio-agentbox-inbox bs=512 count=1 conv=notrunc oflag=direct 2>&1"
        rc=$?
        case $rc:$out in
            0:*) bad "a write to the read-only disk succeeded" ;;
            *[Rr]ead-only*|*EROFS*|*"Operation not permitted"*) ok "a write to it fails as read-only: $(printf '%s' "$out" | head -1)" ;;
            *) bad "a write to it fails, but not as read-only (exit $rc): $out" ;;
        esac
    fi
    hmp "$sock" "device_del inboxdev"
    if hmp_failed; then bad "device_del fails: $QMP_ANSWER"; fi
    vm_run "$VM1_PORT" "for i in \$(seq 1 15); do [ -e /dev/disk/by-id/virtio-agentbox-inbox ] || break; sleep 1; done; ls /dev/disk/by-id/virtio-agentbox-inbox 2>&1"
    rc=$?
    if [ $rc != 0 ] && [ "$attached" = 1 ]; then
        detached=1
        ok "the device is gone after the detach"
    elif [ "$attached" = 1 ]; then
        bad "the device is still there after the detach"
    fi
    hmp "$sock" "drive_del inbox"
    hmp "$sock" "info block"
    if [ "$attached" = 1 ] && [ "$detached" = 1 ]; then
        runner_fact qemu-hvf ro-disk "yes: drive_add/device_add on a pcie-root-port, device_del/drive_del"
    elif [ "$attached" = 1 ]; then
        runner_fact qemu-hvf ro-disk "partial: attach yes, detach no"
    else
        runner_fact qemu-hvf ro-disk "no: the hot-plug fails (see A5.log)"
    fi
}

test_user_ensure() {    # the test user (A6, D1); deleted at the end, also by --cleanup
    id "$LAUNCHD_USER" >/dev/null 2>&1 && return 0
    # marked first, so an interrupted run's cleanup knows the user is the script's
    : > "$STATE/launchd/user-created"
    # a random password nobody knows (none would leave a login without one), kept out of the log
    logcmd sudo sysadminctl -addUser "$LAUNCHD_USER" -fullName "Agent Box hardware test" -password '(random)' -shell /usr/bin/false -home /var/empty
    sudo sysadminctl -addUser "$LAUNCHD_USER" -fullName "Agent Box hardware test" -password "$(openssl rand -hex 24)" \
        -shell /usr/bin/false -home /var/empty >> "$LOG_FILE" 2>&1
    printf '[exit %s]\n' "$?" >> "$LOG_FILE"
    id "$LAUNCHD_USER" >/dev/null 2>&1
}

check_confinement() {
    local pid user qemu qimg dir other own disk1 prof out rc same other_user sb_read sb_qemu sb_own
    question A6 "what confines each VM's QEMU process; what keeps one VM's QEMU from another VM's disks and the Host's files"
    qemu=$(command -v "$(qemu_bin)")
    qimg=$(command -v qemu-img)
    run codesign -dv --entitlements - "$qemu"
    run ps -Ao pid,user,command | grep -E '[q]emu-system' || :
    if [ "$HAVE_VM1" = 1 ]; then
        pid=$(awk -F '\t' '$1 == "vm1" { print $3 }' "$STATE/running.tsv")
        user=$(ps -o user= -p "$pid" 2>/dev/null | tr -d ' ')
        answered "VM1's QEMU (pid $pid) runs as '$user', with no per-VM profile or label (the ps and codesign output above)"
    fi
    if [ "$HAVE_QEMU" = 0 ] || [ -z "$qimg" ]; then
        skipped "QEMU is not installed, so no confinement is tried"
        runner_fact qemu-hvf confinement "not checked"
        return
    fi
    # another VM's disk: a stand-in, mode 600, and a disk of the reading QEMU's own
    dir=$STATE/vms/a6
    mkdir -p "$dir"
    dir=$(cd "$dir" && pwd -P)    # sandbox profiles match the real path (/private/var, not /var)
    other=$dir/other-vm.qcow2
    own=$dir/own.qcow2
    run "$qimg" create -f qcow2 "$other" 64M
    run "$qimg" create -f qcow2 "$own" 64M
    chmod 600 "$other"
    disk1=$(vm_dir vm1)/system.qcow2
    run ls -ld "$HOME" "$STATE" "$STATE/vms" "$dir"
    run ls -l "$other" "$own" "$disk1"

    # 1. one user for all VMs: a second QEMU process of that user reads VM1's running disk
    if [ -f "$disk1" ]; then
        run "$qimg" info -U "$disk1"
        rc=$?
        if [ $rc = 0 ]; then same="yes"; else same="no (exit $rc)"; fi
        answered "a second QEMU process of the same user reads VM1's disk while VM1 runs: $same"
    fi

    # 2. a user per VM: another user reading this user's mode-600 disk, and VM1's disk as made
    if test_user_ensure; then
        capture out sudo -n -u "$LAUNCHD_USER" "$qimg" info -U "$other"
        rc=$?
        if [ $rc = 0 ]; then other_user="allowed"; else other_user="denied"; fi
        answered "a QEMU run as another user (a user per VM) reading a mode-600 disk of this user: $other_user ($(printf '%s' "$out" | tail -1))"
        if [ -f "$disk1" ]; then
            capture out sudo -n -u "$LAUNCHD_USER" "$qimg" info -U "$disk1"
            rc=$?
            if [ $rc = 0 ]; then
                answered "another user reads VM1's disk as qemu-img made it ($(ls -l "$disk1" | awk '{print $1}')): a user per VM needs its disks at mode 600"
            else
                answered "another user cannot read VM1's disk as qemu-img made it ($(ls -l "$disk1" | awk '{print $1}'))"
            fi
        fi
    else
        bad "the test user $LAUNCHD_USER could not be made, so a user per VM is not tried"
    fi

    # 3. a sandbox profile per VM: everything allowed but the other VM's disk
    if have sandbox-exec; then
        prof=$dir/deny-other-disk.sb
        printf '(version 1)\n(allow default)\n(deny file-read* file-write* (literal "%s"))\n' "$other" > "$prof"
        run cat "$prof"
        run sandbox-exec -f "$prof" "$qimg" info "$own"
        rc=$?
        if [ $rc = 0 ]; then sb_own="yes"; else sb_own="no (exit $rc)"; fi
        capture out sandbox-exec -f "$prof" "$qimg" info "$other"
        rc=$?
        if [ $rc != 0 ]; then sb_read="denied"; else sb_read="allowed"; fi
        answered "under a sandbox profile denying the other VM's disk: qemu-img reads its own disk: $sb_own; the other VM's disk: $sb_read"
        # QEMU itself with HVF under the profile: with its own disk, then with the other one
        if qemu_starts "$dir/sb-own.log" sandbox-exec -f "$prof" "$qemu" -nodefaults -display none \
                -machine "$(qemu_machine)" -cpu host -S -monitor none \
                -drive "if=none,id=d0,file=$own,format=qcow2"; then
            sb_qemu="QEMU with HVF runs under the profile"
            if qemu_starts "$dir/sb-other.log" sandbox-exec -f "$prof" "$qemu" -nodefaults -display none \
                    -machine "$(qemu_machine)" -cpu host -S -monitor none \
                    -drive "if=none,id=d0,file=$other,format=qcow2"; then
                sb_qemu="$sb_qemu, and it opens the denied disk all the same"
            else
                sb_qemu="$sb_qemu, and cannot open the denied disk: $(tail -1 "$dir/sb-other.log")"
            fi
        else
            sb_qemu="QEMU with HVF does not start under the profile: $(tail -1 "$dir/sb-own.log")"
        fi
        answered "$sb_qemu"
        runner_fact qemu-hvf confinement "same user: ${same:-?}; user per VM: ${other_user:-?}; sandbox: ${sb_read:-?}"
    else
        answered "sandbox-exec is not on this macOS: no sandbox profile can be tried"
        runner_fact qemu-hvf confinement "same user: ${same:-?}; user per VM: ${other_user:-?}; no sandbox-exec"
    fi
    manual "decide what confines QEMU per VM (a user per VM, a sandbox profile, or Virtualization.framework's per-VM process) from the answers above"
}

check_virtiofs() {
    local out
    question A7 "what takes virtiofsd's place for a build VM's output directory (ADR 0025)"
    run command -v virtiofsd
    if have virtiofsd; then
        answered "virtiofsd is on the Mac: $(virtiofsd --version 2>&1 | head -1)"
    else
        answered "virtiofsd is not on the Mac (it is a Linux program)"
    fi
    run "$(qemu_bin)" -device help
    out=$("$(qemu_bin)" -device help 2>&1 | grep -E 'virtio-9p|virtiofs' || :)
    expect_contains "QEMU offers virtio-9p (a shared folder) as the replacement" "$out" virtio-9p
    if need_vm1; then
        vm_run "$VM1_PORT" "sudo mkdir -p /mnt/agentboxhwt; sudo mount -t 9p -o trans=virtio,version=9p2000.L agentboxhwt /mnt/agentboxhwt && cat /mnt/agentboxhwt/marker; rc=\$?; sudo umount /mnt/agentboxhwt; exit \$rc"
        if [ $? = 0 ]; then
            ok "the VM mounts the Host's 9p share and reads a file of it"
            runner_fact qemu-hvf virtiofs "9p shared folder (not virtiofs); VZ/vfkit offer virtio-fs"
        else
            bad "the VM does not mount the 9p share"
            runner_fact qemu-hvf virtiofs "no 9p in the guest"
        fi
    fi
}

# --- question B: the network of a VM ---------------------------------------------------------

check_network_mode() {
    local out
    question B1 "which network mode gives each VM an isolated network of its own, with an address of the Host on it and no route anywhere else"
    run "$(qemu_bin)" -netdev help
    need_vm1 || return
    forwarding_off
    vm_capture out "$VM1_PORT" "ip -4 addr show; ip -4 route show"
    answered "QEMU user mode (slirp): the Host is 10.0.2.2, DHCP and DNS come from slirp, and egress goes out through the Mac's own sockets, so it reaches whatever the Mac reaches (not an isolated network; not probed toward the LAN)"
    if [ "$HAVE_VMNET" = 0 ]; then
        bad "no vmnet interface: the isolated network mode cannot be checked"
        return
    fi
    note "the vmnet network: $VIF, the Host $HADDR, $VNET; VM1 $VMADDR"
    vm_run "$VM1_PORT" "ping -c 2 -W 2 -I $VMADDR $HADDR"
    if [ $? = 0 ]; then ok "the VM reaches the Host on the vmnet network"; else bad "the VM does not reach the Host on the vmnet network"; fi
    if [ -n "$LAN_GATEWAY" ]; then
        vm_ping_via "$LAN_GATEWAY"
        case $? in
            0) bad "the VM reaches the LAN's gateway $LAN_GATEWAY over the vmnet network" ;;
            3) bad "the VM has no route to $LAN_GATEWAY via the Host: not tried" ;;
            *) ok "the VM does not reach the LAN's gateway $LAN_GATEWAY over the vmnet network" ;;
        esac
    else
        note "no LAN gateway was found, so it is not pinged"
    fi
    vm_ping_via "$TLS_ADDR"
    case $? in
        0) bad "the VM reaches the internet ($TLS_ADDR) over the vmnet network" ;;
        3) bad "the VM has no route to $TLS_ADDR via the Host: not tried" ;;
        *) ok "the VM reaches no internet address ($TLS_ADDR) over the vmnet network" ;;
    esac
    answered "vmnet-host: a network with the Host's address and no route anywhere else (the tests above); whether isolated=on or a net-uuid per VM separates VMs is tried in B3 and answered here then"
}

check_resolver() {
    local log=$STATE/dnsmasq.log out name
    question B2 "a resolver Agent Box runs answers every name with the Host's address, without macOS's DHCP or DNS getting in the way (ADR 0014)"
    need_vm1 || return
    if [ "$HAVE_VMNET" = 0 ]; then
        bad "no vmnet interface to run a resolver on"
        return
    fi
    have dnsmasq || { bad "dnsmasq is not installed"; return; }
    run sh -c "lsof -nP -iUDP:53 -iTCP:53 2>&1; sudo -n lsof -nP -iUDP:53 -iTCP:53 2>&1" || :
    # port 53 on one address: root (macOS lets a user bind ports below 1024 on the wildcard only)
    logcmd sudo -n "$(command -v dnsmasq)" --no-daemon --port=53 --listen-address="$HADDR" --bind-interfaces \
        --no-resolv --no-hosts --address="/#/$HADDR" --local="/#/" --pid-file="$STATE/dnsmasq.pid"
    sudo -n "$(command -v dnsmasq)" --no-daemon --port=53 --listen-address="$HADDR" --bind-interfaces \
        --no-resolv --no-hosts --address="/#/$HADDR" --local="/#/" \
        --pid-file="$STATE/dnsmasq.pid" > "$log" 2>&1 &
    DNSMASQ_PID=$!
    sleep 2
    cat "$log" >> "$LOG_FILE"
    if ! alive "$DNSMASQ_PID"; then
        case $(bind_error_kind "$log") in
            "address in use")
                bad "dnsmasq cannot bind $HADDR:53: the address is in use (by macOS's own DNS or DHCP?): $(tr '\n' ' ' < "$log")"
                answered "something of macOS holds $HADDR:53, so a resolver of Agent Box's has no port there (lsof above)" ;;
            "permission denied")
                bad "dnsmasq cannot bind $HADDR:53 even as root: permission denied: $(tr '\n' ' ' < "$log")" ;;
            *)
                bad "dnsmasq does not run: $(tr '\n' ' ' < "$log")" ;;
        esac
        DNSMASQ_PID=
        return
    fi
    ok "dnsmasq binds $HADDR:53 (as root)"
    name=hwtest-$(openssl rand -hex 6).example
    vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py dns $HADDR $name A"
    expect_contains "every A name answers with the Host's address" "$out" "$HADDR"
    vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py dns $HADDR $name AAAA"
    expect_contains "an AAAA query gets an empty answer (rcode 0)" "$out" "rcode=0 answers=none"
    vm_capture out "$VM1_PORT" "cat /etc/resolv.conf 2>/dev/null; resolvectl status 2>/dev/null || :"
    note "the VM's own resolver (from macOS's DHCP), for the record:"
    note "$out"
    answered "the VM's DHCP/DNS from macOS is in resolv.conf above; Agent Box's resolver on the Host answers every name with the Host and nothing else"
}

vm_reach() {    # vm_reach <port> <from address> <to address>: 0 when a ping gets through
    vm_run "$1" "ping -c 2 -W 2 -I $2 $3"
}

b3_try() {    # b3_try <label> <vmnet options>: VM2 started again with them; whether VM1 and VM2 reach each other
    local label=$1 opts=$2 use_sudo=$B3_SUDO rc1 rc2 rch
    stop_vm vm2
    VMNET_OPTS=$opts
    vm_args vm2 "$VM2_PORT" 1
    VMNET_OPTS=
    VM2ADDR=
    if ! vm_launch vm2 "$VM2_PORT" "$use_sudo"; then
        answered "$label: this QEMU does not start vmnet-host with '$opts' (its error is in the log: an unknown option means this QEMU lacks it)"
        return 1
    fi
    if ! wait_for "SSH into vm2 ($label)" 600 vm_ready "$VM2_PORT"; then
        answered "$label: VM2 does not boot with it"
        return 1
    fi
    vmnet_address vm2 "$VM2_PORT"
    if [ -z "$VM2ADDR" ]; then
        answered "$label: VM2 gets no address on $VNET, not even a static one"
        return 1
    fi
    vm_reach "$VM1_PORT" "$VMADDR" "$VM2ADDR"; rc1=$?
    vm_reach "$VM2_PORT" "$VM2ADDR" "$VMADDR"; rc2=$?
    vm_reach "$VM2_PORT" "$VM2ADDR" "$HADDR"; rch=$?
    if [ $rc1 = 0 ] || [ $rc2 = 0 ]; then
        answered "$label: the VMs still reach each other ($VMADDR, $VM2ADDR); VM2 reaches the Host: $([ $rch = 0 ] && echo yes || echo no)"
        return 1
    fi
    if [ $rch = 0 ]; then
        answered "$label: the VMs are separated, and VM2 still reaches the Host at $HADDR"
        B3_SEPARATES="$B3_SEPARATES; $label"
        return 0
    fi
    answered "$label: the VMs are separated, but VM2 does not reach the Host at $HADDR either"
    return 1
}

check_two_vms() {
    local rc1 rc2 uuid
    B3_SEPARATES=
    question B3 "are two VMs' networks separated from each other"
    if [ "$HAVE_VM1" = 0 ]; then
        skipped "needs VM1, which did not boot"
        return
    fi
    if [ "$HAVE_VMNET" = 0 ]; then
        skipped "no vmnet interface"
        return
    fi
    if ! start_vm vm2 "$VM2_PORT" 1; then
        HAVE_VM2=0
        bad "VM2 did not start, so the separation of two VMs is not checked"
        return
    fi
    HAVE_VM2=1
    B3_SUDO=$(vm_sudo_of vm2)    # kept: a trial whose launch fails leaves no entry to read it from
    if [ -z "$VM2ADDR" ]; then
        bad "VM2 has no address on the vmnet network, so the separation is not checked"
        return
    fi
    vm_reach "$VM1_PORT" "$VMADDR" "$VM2ADDR"; rc1=$?
    vm_reach "$VM2_PORT" "$VM2ADDR" "$VMADDR"; rc2=$?
    if [ $rc1 = 0 ] || [ $rc2 = 0 ]; then
        answered "plain vmnet-host: the two VMs reach each other ($VMADDR and $VM2ADDR): one network for both"
    else
        answered "plain vmnet-host: the two VMs do not reach each other"
    fi
    # the options that may separate them; QEMU names them isolated and net-uuid (7.1 and later)
    b3_try "isolated=on on VM2" ",isolated=on"
    uuid=$(uuidgen 2>/dev/null || python3 -c 'import uuid; print(uuid.uuid4())')
    b3_try "a net-uuid of VM2's own" ",net-uuid=$uuid"
    if [ -n "$B3_SEPARATES" ]; then
        ok "an option separates two VMs and keeps the Host reachable:${B3_SEPARATES#;}"
    else
        bad "no option tried separates two VMs while keeping the Host reachable (plain, isolated=on, net-uuid)"
    fi
    # back to the plain network: C1, C5 and E1 need VM2 reachable from VM1
    if ! b3_try "plain again, for the later checks" ""; then
        note "VM2 is on the plain network again"
    fi
    if [ -z "$VM2ADDR" ] || ! vm_ready "$VM2_PORT"; then
        HAVE_VM2=0
        note "VM2 did not come back on the plain network: the later checks run without it"
    fi
    question B1 "which network mode gives each VM an isolated network of its own, with an address of the Host on it and no route anywhere else"
    if [ -n "$B3_SEPARATES" ]; then
        answered "vmnet-host separates each VM with:${B3_SEPARATES#;} (B3.log)"
    else
        answered "vmnet-host separated no two VMs with the options tried (B3.log): one network for all VMs"
    fi
    question B3 "are two VMs' networks separated from each other"
}

# --- pf --------------------------------------------------------------------------------------

pf_save() {
    mkdir -p "$STATE/pf"
    logcmd sudo pfctl -s info
    sudo pfctl -s info > "$STATE/pf/info.before" 2>&1 || :
    sudo pfctl -sr > "$STATE/pf/rules.before" 2>&1 || :
    sudo pfctl -sn > "$STATE/pf/nat.before" 2>&1 || :
    sudo pfctl -s anchors > "$STATE/pf/anchors.before" 2>&1 || :
    sudo pfctl -s References > "$STATE/pf/references.before" 2>&1 || :
    # the state before the run's first change, for --cleanup
    [ -f "$STATE/pf/info.original" ] || cp "$STATE/pf/info.before" "$STATE/pf/info.original"
    cp "$PF_CONF" "$STATE/pf/pf.conf.before" 2>/dev/null || :
    FWD_SAVED=$(sysctl -n net.inet.ip.forwarding 2>/dev/null || :)
    PF_SAVED=1
}

pf_enable() {
    if sudo pfctl -s info | grep -q 'Status: Enabled'; then
        note "pf is enabled already (the Mac's own state)"
        return 0
    fi
    PF_ENABLED_TOKEN=$(sudo pfctl -E 2>&1 | awk '/Token :/ {print $3}')
    # on disk as well: --cleanup gives it back if the run ends without pf_restore
    [ -z "$PF_ENABLED_TOKEN" ] || printf '%s\n' "$PF_ENABLED_TOKEN" > "$STATE/pf/token"
    note "pf was disabled: enabled for the test, token ${PF_ENABLED_TOKEN:-?}"
}

pf_conf_with_anchor() {    # pf_conf_with_anchor <pf.conf> <anchor>: that pf.conf, referencing the anchor
    # pfctl wants options, scrub, translation (nat, rdr), then filter rules: the nat-anchor goes
    # before the first rule after the nat section, the anchor before the first filter rule
    # (on macOS before Apple's anchor "com.apple/*", so the test rules come first).
    awk -v a="$2" '
        function nat() { if (!n) { printf "nat-anchor \"%s\"\n", a; n = 1 } }
        function filt() { nat(); if (!f) { printf "anchor \"%s\"\n", a; f = 1 } }
        /^[ \t]*(rdr-anchor|rdr[ \t]|no[ \t]+rdr|binat|dummynet-anchor|dummynet[ \t])/ { nat() }
        /^[ \t]*(anchor[ \t]|load[ \t]+anchor|pass|block|antispoof)/ { filt() }
        { print }
        END { filt() }
    ' "$1"
}

pf_check() {    # pf_check <rules file> [anchor]: pfctl -n, so a syntax error is reported as one
    local out rc
    if [ -n "${2:-}" ]; then
        capture out sudo pfctl -a "$2" -n -f "$1"
    else
        capture out sudo pfctl -n -f "$1"
    fi
    rc=$?
    [ $rc != 0 ] || return 0
    bad "pf finds a syntax error in $1 (pfctl -n, exit $rc): $(printf '%s' "$out" | tr '\n' ' ' | cut -c 1-300)"
    return 1
}

pf_load() {    # pf_load <rules file>: a test pf.conf referencing the anchor, then the anchor's rules
    local rules=$1
    pf_conf_with_anchor "$PF_CONF" "$PF_ANCHOR" > "$STATE/pf/pf.conf.test"
    pf_check "$STATE/pf/pf.conf.test" || return 1
    pf_check "$rules" "$PF_ANCHOR" || return 1
    # the main ruleset first: loading it flushes every anchor, this one included
    if ! run_quiet sudo pfctl -f "$STATE/pf/pf.conf.test"; then
        bad "pf does not load the test pf.conf (pfctl's answer is in the log)"
        return 1
    fi
    PF_LOADED=1
    if ! run_quiet sudo pfctl -a "$PF_ANCHOR" -f "$rules"; then
        bad "pf does not load $rules (pfctl's answer is in the log)"
        return 1
    fi
    run_quiet sudo pfctl -a "$PF_ANCHOR" -sn
    run_quiet sudo pfctl -a "$PF_ANCHOR" -sr
    ok "the rules are in the anchor $PF_ANCHOR and it is referenced"
}

pf_restore() {
    [ "$PF_SAVED" = 1 ] || return 0
    PF_SAVED=0
    if [ "$PF_LOADED" = 1 ]; then
        sudo pfctl -a "$PF_ANCHOR" -F all 2>/dev/null || :
        sudo pfctl -a "$PF_APPLE_ANCHOR" -F all 2>/dev/null || :
        sudo pfctl -f "$PF_CONF" 2>/dev/null || :
        PF_LOADED=0
        printf '%s pf: the anchors flushed and %s loaded again\n' "$(ts)" "$PF_CONF" >> "${LOG_FILE:-/dev/null}"
    fi
    if [ -n "$FWD_SAVED" ]; then
        sudo sysctl -w "net.inet.ip.forwarding=$FWD_SAVED" >/dev/null 2>&1 || :
        FWD_SAVED=
    fi
    if [ -n "$PF_ENABLED_TOKEN" ]; then
        sudo pfctl -X "$PF_ENABLED_TOKEN" 2>/dev/null || :
        PF_ENABLED_TOKEN=
        rm -f "$STATE/pf/token"
    fi
}

# pfctl -vvsr prints a rule's line, then its counters on the lines after it:
#   @2 pass in quick on bridge100 ... label "abox-hwtest-services"
#     [ Evaluations: 50        Packets: 7         Bytes: 500         States: 1     ]
# A rule with a list (port { 443, 9100 }) is one rule per item, each with the label.

pf_parse_rule_packets() {    # stdin pfctl -vvsr; the Packets of the rules labelled $1, added; or unknown
    awk -v want="$1" '
        /^@[0-9]+ / {
            cur = 0
            if (match($0, /label "[^"]*"/) && substr($0, RSTART + 7, RLENGTH - 8) == want) { cur = 1; seen = 1 }
            next
        }
        cur && /Packets:/ {
            if (match($0, /Packets: *[0-9]+/)) { v = substr($0, RSTART, RLENGTH); sub(/Packets: */, "", v); n += v }
            cur = 0
        }
        END { if (seen) print n + 0; else print "unknown" }'
}

pf_parse_block_packets() {    # stdin pfctl -vvsr; the Packets of every block rule, added
    awk '
        /^@[0-9]+ / { cur = ($2 == "block"); next }
        cur && /Packets:/ {
            if (match($0, /Packets: *[0-9]+/)) { v = substr($0, RSTART, RLENGTH); sub(/Packets: */, "", v); n += v }
            cur = 0
        }
        END { print n + 0 }'
}

pf_parse_iface_packets() {    # pf_parse_iface_packets <Pass|Block>; stdin pfctl -vvs Interfaces: In4/Out4/In6/Out6 added
    awk -v kind="$1" '
        $1 ~ ("^(In|Out)[46]/" kind ":$") {
            if (match($0, /Packets: *[0-9]+/)) { v = substr($0, RSTART, RLENGTH); sub(/Packets: */, "", v); n += v }
        }
        END { print n + 0 }'
}

pf_rule_packets() {    # the Packets of the anchor's rules with label $1
    sudo pfctl -a "$PF_ANCHOR" -vvsr 2>/dev/null | pf_parse_rule_packets "$1"
}

pf_blocked() {    # the packets the anchor's block rules matched
    sudo pfctl -a "$PF_ANCHOR" -vvsr 2>/dev/null | pf_parse_block_packets
}

pf_iface() {    # pf_iface <Pass|Block>: pf's counters of the vmnet interface (all of pf, not only the anchor)
    sudo pfctl -vvs Interfaces -i "$VIF" 2>/dev/null | pf_parse_iface_packets "$1"
}

expect_pf_packets() {    # expect_pf_packets <label> <what>: the rule matched at least one packet
    local n
    n=$(pf_rule_packets "$1")
    if [ -n "$n" ] && [ "$n" != unknown ] && [ "$n" -gt 0 ]; then
        ok "$2 (the rule $1 matched $n packets)"
    else
        bad "$2 (the rule $1 matched $n packets)"
    fi
}

pf_rules_vm() {
    cat > "$STATE/pf/rules-vm" <<EOF
# C1: a VM network, as nft_rules holds it on Fedora

# IPv6 from the VM: no answer at all
block drop in log quick on $VIF inet6 label "abox-hwtest-v6"

# DHCP before the address check
pass in quick on $VIF proto udp from any to any port 67 keep state label "abox-hwtest-dhcp"

# the Host's address on the VM's network: resolver, proxy, token service
pass in quick on $VIF proto tcp from any to $HADDR port 53 keep state label "abox-hwtest-dns-tcp"
pass in quick on $VIF proto udp from any to $HADDR port 53 keep state label "abox-hwtest-dns-udp"
pass in quick on $VIF proto tcp from any to $HADDR port { 443, 9100, 9101 } keep state label "abox-hwtest-services"

# any other port there: refused at once
block return-rst in log quick on $VIF proto tcp from any to $HADDR label "abox-hwtest-reject-tcp"
block return-icmp(port-unr) in log quick on $VIF proto udp from any to $HADDR label "abox-hwtest-reject-udp"

# other addresses: dropped, no answer
block drop in log quick on $VIF label "abox-hwtest-drop"

# C1's stand-in listener on the Host's LAN address: closed to the provider's LAN
block return-rst in log quick on $LAN_IF proto tcp from any to any port 9998 label "abox-hwtest-lan-guard"

pass out quick on $VIF
EOF
}

pf_rules_build() {
    cat > "$STATE/pf/rules-build" <<EOF
# C2: a build VM's network, as rule_lines holds it on Fedora; the internet through NAT, so
# no packet with the VMs' private source address leaves the Mac
nat on $LAN_IF inet from $VNET to any -> ($LAN_IF)

block drop in log quick on $VIF inet6 label "abox-hwtest-v6"
block drop out log quick on $VIF inet6 label "abox-hwtest-v6-out"

# to the Host only DHCP (the Host's address or broadcast) and DNS
pass in quick on $VIF proto udp from any to $HADDR port 67 keep state label "abox-hwtest-dhcp"
pass in quick on $VIF proto udp from any to 255.255.255.255 port 67 keep state label "abox-hwtest-dhcp-bcast"
pass in quick on $VIF proto tcp from any to $HADDR port 53 keep state label "abox-hwtest-dns-tcp"
pass in quick on $VIF proto udp from any to $HADDR port 53 keep state label "abox-hwtest-dns-udp"
block drop in log quick on $VIF from any to $HADDR label "abox-hwtest-host-other"
block drop in log quick on $VIF from any to self label "abox-hwtest-host-self"

# forwarding, filtered where it comes in (the filter sees the address before NAT there):
# the special ranges no, the internet yes
block drop in log quick on $VIF from any to { $SPECIAL_RANGES } label "abox-hwtest-special"
pass in quick on $VIF inet from $VNET to any keep state label "abox-hwtest-egress"

# a safety net: nothing from the VMs' network leaves untranslated (after NAT the source is the Mac's)
block drop out log quick on $LAN_IF from $VNET to any label "abox-hwtest-no-nat"

# nothing coming in that the build VM did not ask for (its own connections' replies match their state)
pass out quick on $VIF proto udp from $HADDR port 67 to any label "abox-hwtest-dhcp-reply"
pass out quick on $VIF proto { tcp, udp } from $HADDR port 53 to any label "abox-hwtest-dns-reply"
block drop out log quick on $VIF from any to $VMADDR label "abox-hwtest-inbound"
pass out quick on $VIF
EOF
}

pf_rules_in_local() {
    cat > "$STATE/pf/rules-in" <<EOF
# C3: the ports the Host forwards to a VM and the Control Room, Local-only

pass in quick on lo0 label "abox-hwtest-local"
block return-rst in log quick proto tcp from any to any port { $PF_IN_PORTS } label "abox-hwtest-in-reject"
EOF
}

pf_rules_in_network() {    # pf_rules_in_network <the home network>
    cat > "$STATE/pf/rules-in" <<EOF
# C3: the same, Network mode: the home network ($1) only

pass in quick on lo0 label "abox-hwtest-local"
pass in quick inet proto tcp from $1 to any port { $PF_IN_PORTS } label "abox-hwtest-in-home"
block return-rst in log quick proto tcp from any to any port { $PF_IN_PORTS } label "abox-hwtest-in-reject"
EOF
}

pf_rules_boot() {    # C4 after the reboot: loaded at boot, a listening port each must refuse
    cat > "$STATE/pf/rules-boot" <<EOF
# C4: loaded at boot by a LaunchDaemon into the anchor $PF_ANCHOR, as Agent Box would load its rules
block return-rst in log quick on lo0 proto tcp from any to any port 2999 label "abox-hwtest-boot"
EOF
    cat > "$STATE/pf/rules-boot-apple" <<EOF
# C4: the same into $PF_APPLE_ANCHOR, which Apple's own pf.conf references ("com.apple/*")
block return-rst in log quick on lo0 proto tcp from any to any port 2998 label "abox-hwtest-boot-apple"
EOF
}

pf_boot_write() {    # the script the boot LaunchDaemon runs as root: pf on, the anchors loaded, a record
    local pfctl q
    pfctl=$(quote "${PFCTL:-/sbin/pfctl}")
    q=$(quote "$STATE")
    cat > "$STATE/bin/pf-boot.sh" <<EOF
#!/bin/sh
# C4 of the Mac hardware test: run by launchd at boot (RunAtLoad), as root. It loads the test
# anchors as Agent Box would load its rules at boot, and records when.
state=$q
tok=\$($pfctl -E 2>&1 | awk '/Token :/ {print \$3}')
printf '%s\n' "\$tok" > "\$state/pf/token-boot"
$pfctl -f "\$state/pf/pf.conf.test" >> "\$state/pf/boot.record" 2>&1
$pfctl -a $PF_ANCHOR -f "\$state/pf/rules-boot" >> "\$state/pf/boot.record" 2>&1
$pfctl -a $PF_APPLE_ANCHOR -f "\$state/pf/rules-boot-apple" >> "\$state/pf/boot.record" 2>&1
printf 'loaded epoch=%s token=%s\n' "\$(date +%s)" "\$tok" >> "\$state/pf/boot.record"
EOF
    chmod 755 "$STATE/bin/pf-boot.sh"
}

bind_error_kind() {    # bind_error_kind <log>: why a listener did not bind
    if grep -qi 'permission denied\|errno 13\|EACCES' "$1" 2>/dev/null; then
        echo "permission denied"
    elif grep -qi 'address already in use\|errno 48\|errno 98\|EADDRINUSE' "$1" 2>/dev/null; then
        echo "address in use"
    else
        echo "other"
    fi
}

listen_spawn() {    # listen_spawn <sudo or empty> <address> <port> <tcp|udp> <log>: the listener's pid in $!
    if [ "$4" = tcp ]; then
        $1 python3 - "$2" "$3" > "$5" 2>&1 <<'PY' &
import socket, sys
addr = sys.argv[1]
family = socket.AF_INET6 if ":" in addr else socket.AF_INET
s = socket.socket(family)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
if family == socket.AF_INET6:
    s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
s.bind((addr, int(sys.argv[2])))
s.listen(8)
print("listening", flush=True)
while True:
    c, _ = s.accept()
    c.sendall(b"agentbox hardware test\n")
    c.close()
PY
    else
        $1 python3 - "$2" "$3" > "$5" 2>&1 <<'PY' &
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind((sys.argv[1], int(sys.argv[2])))
print("listening", flush=True)
while True:
    data, peer = s.recvfrom(4096)
    s.sendto(b"agentbox hardware test\n", peer)
PY
    fi
}

listen_wait() {    # listen_wait <pid> <log>: 0 once it listens, 1 when it ended or 10 s passed
    local i=0
    while [ $i -lt 50 ]; do
        grep -q listening "$2" 2>/dev/null && return 0
        alive "$1" || { grep -q listening "$2" 2>/dev/null; return $?; }
        sleep 0.2
        i=$((i + 1))
    done
    return 1
}

listen_start() {    # listen_start <address> <port> <tcp|udp>: 0 when it listens
    local addr=$1 port=$2 proto=$3 log=$STATE/listen-$2-$3.log kind
    listen_spawn "" "$addr" "$port" "$proto" "$log"
    LISTENER_PIDS="$LISTENER_PIDS $!"
    if listen_wait "$!" "$log"; then
        return 0
    fi
    kind=$(bind_error_kind "$log")
    note "the listener on $addr:$port/$proto as $(id -un): $kind: $(tail -1 "$log")"
    if [ "$kind" = "permission denied" ] && [ "$port" -lt 1024 ]; then
        # macOS lets a user bind a port below 1024 on the wildcard address only
        note "a port below 1024 on one address needs root on this Mac: it is started with sudo"
        listen_spawn "sudo -n" "$addr" "$port" "$proto" "$log"
        LISTENER_SUDO_PIDS="$LISTENER_SUDO_PIDS $!"
        if listen_wait "$!" "$log"; then
            return 0
        fi
        kind=$(bind_error_kind "$log")
    fi
    case $kind in
        "address in use") bad "no listener on $addr:$port/$proto: the address is in use: $(tail -1 "$log")" ;;
        "permission denied") bad "no listener on $addr:$port/$proto: permission denied, also as root: $(tail -1 "$log")" ;;
        *) bad "no listener on $addr:$port/$proto: $(tail -1 "$log")" ;;
    esac
    return 1
}

stop_listeners() {
    if [ -n "$LISTENER_PIDS" ]; then kill $LISTENER_PIDS 2>/dev/null || :; LISTENER_PIDS=; fi
    if [ -n "$LISTENER_SUDO_PIDS" ]; then sudo -n kill $LISTENER_SUDO_PIDS 2>/dev/null || :; LISTENER_SUDO_PIDS=; fi
}

probe_via() {    # probe_via <what> <pass|refused|timeout> <address> <port>: routed via the Host
    local what=$1 want=$2 addr=$3 port=$4
    if ! vm_run "$VM1_PORT" "sudo ip route replace $addr/32 via $HADDR && ip route get $addr" > /dev/null; then
        bad "$what: the VM has no route to $addr via the Host, so it is not probed"
        return
    fi
    probe_vm "$what" "$want" "python3 /home/agent/probe.py tcp $addr $port"
    vm_exec "$VM1_PORT" "sudo ip route del $addr/32 2>/dev/null; true" >> "$LOG_FILE" 2>&1
}

vm_ping_via() {    # vm_ping_via <address>: pinged through the Host on the vmnet network; 3 when no route
    local addr=$1 rc
    vm_run "$VM1_PORT" "sudo ip route replace $addr/32 via $HADDR && ip route get $addr" > /dev/null || return 3
    vm_run "$VM1_PORT" "ping -c 2 -W 2 $addr"
    rc=$?
    vm_exec "$VM1_PORT" "sudo ip route del $addr/32 2>/dev/null; true" >> "$LOG_FILE" 2>&1
    return $rc
}

probe_vm() {    # probe_vm <what> <pass|refused|timeout> <command string in the VM>
    local what=$1 want=$2 out rc
    vm_capture out "$VM1_PORT" "$3"
    rc=$?
    case $want in
        pass)
            if [ $rc = 0 ]; then ok "$what: connected"; else bad "$what: expected a connection, got: $out"; fi ;;
        refused)
            case $out in
                *refused*) ok "$what: refused at once" ;;
                *) bad "$what: expected refused, got: $out" ;;
            esac ;;
        timeout)
            if [ $rc = 2 ]; then ok "$what: no answer (dropped)"; else bad "$what: expected no answer, got: $out"; fi ;;
    esac
}

vm_capture() {    # vm_capture <variable> <port> <command string>
    local _var=$1 _out _rc
    printf '%s $ in VM: %s\n' "$(ts)" "$3" >> "$LOG_FILE"
    _out=$(vm_exec "$2" "$3" 2>&1)
    _rc=$?
    printf '%s\n[exit %s]\n' "$_out" "$_rc" >> "$LOG_FILE"
    printf -v "$_var" '%s' "$_out"
    return $_rc
}

check_firewall_vm() {
    local before after delta ibefore iafter probes=0 out
    question C1 "pf holds what nft_rules holds for a VM network: only UDP 67, and on the Host's address 53 (UDP, TCP), 443, 9100, 9101; other ports refused at once; nothing to the LAN, the internet or another VM; IPv4 and IPv6; from inside the VM"
    if ! need_vm1; then return; fi
    if [ "$HAVE_VMNET" = 0 ]; then
        bad "no vmnet interface: pf sees none of a VM's traffic"
        return
    fi
    pf_save
    pf_enable
    pf_rules_vm
    pf_load "$STATE/pf/rules-vm" || { pf_restore; return; }
    # the listeners after the rules: none is open before pf holds the network
    listen_start "$HADDR" 443 tcp
    listen_start "$HADDR" 9100 tcp
    listen_start "$HADDR" 9101 tcp
    listen_start "$HADDR" 9999 tcp
    listen_start "$HADDR" 9999 udp
    [ -z "$LAN_ADDR" ] || listen_start "$LAN_ADDR" 9998 tcp
    before=$(pf_blocked)
    ibefore=$(pf_iface Block)
    probe_vm "TCP 53 on the Host (resolver)" pass "python3 /home/agent/probe.py tcp $HADDR 53"
    probe_vm "UDP 53 on the Host (resolver)" pass "python3 /home/agent/probe.py dns $HADDR hwtest.example A"
    probe_vm "TCP 443 on the Host (proxy)" pass "python3 /home/agent/probe.py tcp $HADDR 443"
    probe_vm "TCP 9100 on the Host (token service)" pass "python3 /home/agent/probe.py tcp $HADDR 9100"
    probe_vm "TCP 9101 on the Host (Anthropic route)" pass "python3 /home/agent/probe.py tcp $HADDR 9101"
    vm_run "$VM1_PORT" "python3 /home/agent/probe.py udp $HADDR 67; true"
    expect_pf_packets abox-hwtest-dhcp "DHCP is let through"
    expect_pf_packets abox-hwtest-dns-udp "UDP DNS is let through"
    expect_pf_packets abox-hwtest-services "443, 9100 and 9101 are let through"
    probe_vm "TCP 9999 on the Host (a listener, not allowed)" refused "python3 /home/agent/probe.py tcp $HADDR 9999"; probes=$((probes + 1))
    probe_vm "UDP 9999 on the Host (a listener, not allowed)" refused "python3 /home/agent/probe.py udp $HADDR 9999"; probes=$((probes + 1))
    if [ -n "$LAN_ADDR" ]; then
        probe_via "the Host's LAN address $LAN_ADDR (a listener)" timeout "$LAN_ADDR" 9998; probes=$((probes + 1))
    fi
    if [ -n "$LAN_GATEWAY" ]; then
        probe_via "the LAN's gateway $LAN_GATEWAY" timeout "$LAN_GATEWAY" 443; probes=$((probes + 1))
    fi
    probe_via "an internet address ($TLS_ADDR:443)" timeout "$TLS_ADDR" 443; probes=$((probes + 1))
    if [ "$HAVE_VM2" = 1 ] && [ -n "$VM2ADDR" ]; then
        vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py tcp $VM2ADDR 22"
        note "VM1 to VM2:22 under the C1 rules (it crosses no router; recorded here, C5 answers whether pf sees it): $out"
    fi
    expect_pf_packets abox-hwtest-reject-tcp "an unallowed TCP port on the Host was rejected"
    expect_pf_packets abox-hwtest-reject-udp "an unallowed UDP port on the Host was rejected"
    expect_pf_packets abox-hwtest-drop "the LAN and the internet were dropped"
    vm_run "$VM1_PORT" "ping -6 -c 3 -W 2 ff02::1%$VMIF 2>&1 || ping6 -c 3 ff02::1 2>&1"
    expect_pf_packets abox-hwtest-v6 "IPv6 from the VM is dropped"
    after=$(pf_blocked)
    iafter=$(pf_iface Block)
    delta=$((after - before))
    # recorded, not asserted: the labelled checks above are the real ones
    note "the anchor's block rules matched $delta packets for $probes probes that must not pass; pf's Block counters of $VIF went from $ibefore to $iafter"
    stop_listeners
    pf_restore
}

check_firewall_build() {
    local out rc nat
    question C2 "a build VM's network: the internet, but on the Host only DHCP and DNS; nothing over IPv6, to the special ranges, or coming in that it did not ask for"
    if ! need_vm1; then return; fi
    if [ "$HAVE_VMNET" = 0 ]; then
        bad "no vmnet interface"
        return
    fi
    if [ -z "$LAN_IF" ] || [ -z "$LAN_ADDR" ]; then
        bad "no LAN interface with an address to NAT to: the build VM's internet is not tried"
        return
    fi
    pf_save
    pf_enable
    pf_rules_build
    pf_load "$STATE/pf/rules-build" || { pf_restore; return; }
    listen_start "$HADDR" 9999 tcp
    run_quiet sudo sysctl -w net.inet.ip.forwarding=1
    probe_vm "DNS to the Host" pass "python3 /home/agent/probe.py dns $HADDR hwtest.example A"
    expect_pf_packets abox-hwtest-dns-udp "DNS to the Host is let through"
    probe_vm "another port on the Host (9999, a listener)" timeout "python3 /home/agent/probe.py tcp $HADDR 9999"
    probe_via "the Host's LAN address $LAN_ADDR" timeout "$LAN_ADDR" 22
    # the internet: a real TLS handshake through pf's NAT, routed via the Host on the vmnet network
    # (no route there, no handshake: it must not slip out through QEMU's user-mode NAT instead)
    vm_capture out "$VM1_PORT" "sudo ip route replace $TLS_ADDR/32 via $HADDR${VMIF:+ dev $VMIF} || { echo 'no route via the Host'; exit 9; }; ip route get $TLS_ADDR; python3 /home/agent/probe.py tls $TLS_ADDR 443 $TLS_NAME; rc=\$?; sudo ip route del $TLS_ADDR/32; exit \$rc"
    rc=$?
    run_quiet sudo pfctl -s state
    nat=$(sudo pfctl -s state 2>/dev/null | grep -c "$TLS_ADDR" || :)
    if [ $rc = 0 ]; then
        ok "the build VM reaches the internet through pf's NAT: $out"
    else
        bad "the build VM does not reach the internet through pf's NAT: $out"
    fi
    expect_pf_packets abox-hwtest-egress "the internet is forwarded from the build VM"
    note "pf states with $TLS_ADDR: $nat; packets the no-NAT safety net dropped: $(pf_rule_packets abox-hwtest-no-nat)"
    probe_via "a special-purpose range (10.99.0.1:443)" timeout 10.99.0.1 443
    expect_pf_packets abox-hwtest-special "a special-purpose range is dropped where it comes in"
    probe_host "an unsolicited connection to the build VM (from the Host)" timeout "$VMADDR" 22
    expect_pf_packets abox-hwtest-inbound "the unsolicited connection to the VM met the inbound block"
    vm_run "$VM1_PORT" "ping -6 -c 3 -W 2 ff02::1%$VMIF 2>&1 || ping6 -c 3 ff02::1 2>&1"
    expect_pf_packets abox-hwtest-v6 "IPv6 from the build VM is dropped"
    stop_listeners
    pf_restore
    note "vmnet-shared (macOS's own NAT) is tried after the numbers, with VM2: further down this log"
}

host_if_for() {    # host_if_for <a.b.c. prefix>: "<interface> <address>" of the Host on that /24
    ifconfig -a | awk -v p="$1" '/^[a-z]/ { i = $1; sub(":", "", i) } $1 == "inet" && index($2, p) == 1 { print i, $2; exit }'
}

shared_tls() {    # shared_tls <nic> <gateway>: VM2's TLS handshake routed through vmnet-shared
    vm_capture SHARED_OUT "$VM2_PORT" "sudo ip route replace $TLS_ADDR/32 via $2 dev $1 || { echo 'no route via vmnet-shared'; exit 9; }; ip route get $TLS_ADDR; python3 /home/agent/probe.py tls $TLS_ADDR 443 $TLS_NAME; rc=\$?; sudo ip route del $TLS_ADDR/32; exit \$rc"
}

check_vmnet_shared() {    # C2, second part: vmnet-shared's own NAT, and whether pf holds it
    local use_sudo addr nic gw sif out rc prefix n
    question C2 "a build VM's network: the internet, but on the Host only DHCP and DNS; nothing over IPv6, to the special ranges, or coming in that it did not ask for"
    note ""
    note "== vmnet-shared: macOS's own NAT for a build VM's internet, and whether pf holds it"
    if [ "$HAVE_VM2" = 0 ] || [ "$HAVE_VMNET" = 0 ]; then
        note "needs VM2 and the vmnet network: vmnet-shared is not tried"
        return
    fi
    use_sudo=$(vm_sudo_of vm2)
    stop_vm vm2
    HAVE_VM2=0
    VMNET_KIND=vmnet-shared
    vm_args vm2 "$VM2_PORT" 1
    VMNET_KIND=vmnet-host
    if ! vm_launch vm2 "$VM2_PORT" "$use_sudo" || ! wait_for "SSH into vm2 on vmnet-shared" 600 vm_ready "$VM2_PORT"; then
        answered "vmnet-shared: VM2 does not start or boot on it"
        return
    fi
    vm_capture out "$VM2_PORT" "ip -4 addr show; ip -4 route show"
    nic=$(vm_ssh "$VM2_PORT" "ip -4 -o addr show | awk '\$2 != \"lo\" && \$4 !~ /^10\\.0\\.2\\./ { print \$2; exit }'" 2>/dev/null || :)
    [ -z "$nic" ] || addr=$(vm_ssh "$VM2_PORT" "ip -4 -o addr show dev $nic | awk '{ split(\$4, a, \"/\"); print a[1]; exit }'" 2>/dev/null || :)
    if [ -z "${addr:-}" ]; then
        answered "vmnet-shared: VM2 got no address from its DHCP"
        stop_vm vm2
        return
    fi
    prefix=$(printf '%s' "$addr" | cut -d. -f1-3).
    out=$(host_if_for "$prefix")
    sif=${out%% *}
    gw=${out#* }
    run ifconfig -a
    run_quiet sudo pfctl -s nat
    run_quiet sudo pfctl -a com.apple -s Anchors
    if [ -z "$out" ]; then
        answered "vmnet-shared gave VM2 $addr on $nic, but no Host interface has an address on $prefix*"
        stop_vm vm2
        return
    fi
    note "vmnet-shared: VM2 $addr on $nic; the Host $gw on $sif"
    shared_tls "$nic" "$gw"
    rc=$?
    if [ $rc = 0 ]; then
        answered "vmnet-shared: the VM reaches the internet through macOS's own NAT ($SHARED_OUT)"
    else
        answered "vmnet-shared: the VM does not reach the internet through it: $SHARED_OUT"
        stop_vm vm2
        return
    fi
    pf_save
    pf_enable
    cat > "$STATE/pf/rules-shared" <<EOF
# C2: does pf hold vmnet-shared's traffic? Everything from the VM on it is dropped.
block drop in log quick on $sif label "abox-hwtest-shared"
EOF
    if pf_load "$STATE/pf/rules-shared"; then
        shared_tls "$nic" "$gw"
        rc=$?
        n=$(pf_rule_packets abox-hwtest-shared)
        if [ $rc != 0 ] && [ "$n" != unknown ] && [ "$n" -gt 0 ]; then
            answered "vmnet-shared: pf holds it: a block on $sif stops the VM's internet ($n packets dropped)"
        elif [ $rc = 0 ]; then
            answered "vmnet-shared: pf does NOT hold it: with a block on $sif the VM still reaches the internet ($n packets matched)"
        else
            answered "vmnet-shared: with a block on $sif the VM's internet stops, but the rule counted $n packets: inconclusive"
        fi
    fi
    pf_restore
    stop_vm vm2
}

check_firewall_inbound() {
    local p addr6 hll out
    question C3 "the inbound ports (Orca, SSH, Control Room) are reachable only where the Host setup allows: the Mac itself in Local-only, the home network in Network mode, everything else rejected, IPv4 and IPv6"
    if [ "$HAVE_VMNET" = 0 ]; then
        bad "no vmnet interface"
        return
    fi
    pf_save
    pf_enable
    pf_rules_in_local
    pf_load "$STATE/pf/rules-in" || { pf_restore; return; }
    # the listeners after the rules, and stopped at the end of C3
    for p in $PF_IN_PORTS; do listen_start 0.0.0.0 "$p" tcp; done
    listen_start :: 2443 tcp
    probe_host "Local-only, from the Mac on loopback" pass 127.0.0.1 2443
    probe_host "Local-only, from the Mac on loopback over IPv6" pass ::1 2443
    note "a connection from the Mac to its own address goes over lo0, as on Fedora: it is recorded, not asserted"
    if [ -n "$LAN_ADDR" ]; then
        capture out python3 "$STATE/bin/probe.py" tcp "$LAN_ADDR" 2443
        note "from the Mac to $LAN_ADDR:2443 in Local-only: $out"
    fi
    addr6=$(ifconfig "$LAN_IF" 2>/dev/null | awk '/inet6 [0-9a-f]/ && $2 !~ /^fe80/ {print $2; exit}')
    if [ -n "$addr6" ]; then
        capture out python3 "$STATE/bin/probe.py" tcp "$addr6" 2443
        note "from the Mac to its IPv6 address $addr6:2443 in Local-only (lo0, recorded): $out"
    else
        note "no global IPv6 address on $LAN_IF"
    fi
    hll=$(ifconfig "$VIF" 2>/dev/null | awk '/inet6 fe80/ { a = $2; sub(/%.*/, "", a); print a; exit }')
    if [ "$HAVE_VM1" = 1 ]; then
        probe_vm "Local-only, from the VM to the Host" refused "python3 /home/agent/probe.py tcp $HADDR 2443"
        if [ -n "$hll" ] && [ -n "$VMIF" ]; then
            probe_vm "Local-only, from the VM to the Host over IPv6 ($hll)" refused "python3 /home/agent/probe.py tcp $hll%$VMIF 2443"
        else
            note "no IPv6 link-local address of the Host on $VIF: the IPv6 part from the VM is not tried"
        fi
    fi
    # Network mode with the VMs' network as the home network: the one source other than the
    # Mac that can be tested from without touching the provider's LAN
    pf_rules_in_network "$VNET"
    pf_load "$STATE/pf/rules-in" || { stop_listeners; pf_restore; return; }
    if [ "$HAVE_VM1" = 1 ]; then
        probe_vm "Network mode, home network $VNET: from the VM on it" pass "python3 /home/agent/probe.py tcp $HADDR 2443"
        expect_pf_packets abox-hwtest-in-home "the home network's allow rule let the VM in"
        if [ -n "$hll" ] && [ -n "$VMIF" ]; then
            probe_vm "Network mode, home network $VNET (IPv4): from the VM over IPv6" refused "python3 /home/agent/probe.py tcp $hll%$VMIF 2443"
        fi
    else
        manual "Network mode's allow rule needs VM1 as a source on the home network: not tried"
    fi
    # Network mode with the LAN as the home network: the VM is not on it
    if [ -n "$LAN_NET" ]; then
        pf_rules_in_network "$LAN_NET"
        pf_load "$STATE/pf/rules-in" || { stop_listeners; pf_restore; return; }
        if [ "$HAVE_VM1" = 1 ]; then
            probe_vm "Network mode, home network $LAN_NET: from the VM (not on it)" refused "python3 /home/agent/probe.py tcp $HADDR 2443"
        fi
        capture out python3 "$STATE/bin/probe.py" tcp "$LAN_ADDR" 2443
        note "from the Mac to $LAN_ADDR:2443 in Network mode (lo0, recorded): $out"
    fi
    manual "from another machine on the real home network (nc -v $LAN_ADDR 2443) it must connect in Network mode only; the script makes no connection from outside the Mac"
    stop_listeners
    pf_restore
}

probe_host() {    # probe_host <what> <pass|refused|timeout> <address> <port>
    local what=$1 want=$2 out rc
    capture out python3 "$STATE/bin/probe.py" tcp "$3" "$4"
    rc=$?
    case $want in
        pass) if [ $rc = 0 ]; then ok "$what: connected"; else bad "$what: expected a connection, got: $out"; fi ;;
        refused) case $out in
                     *refused*) ok "$what: refused" ;;
                     *) bad "$what: expected refused, got: $out" ;;
                 esac ;;
        timeout) if [ $rc = 2 ]; then ok "$what: no answer"; else bad "$what: expected no answer, got: $out"; fi ;;
    esac
}

check_pf_unseen() {
    local before after ibefore iafter pbefore pafter pings rc
    question C5 "is there traffic of a VM that pf does not see"
    if [ "$HAVE_VM1" = 0 ] || [ "$HAVE_VM2" = 0 ] || [ "$HAVE_VMNET" = 0 ]; then
        skipped "needs VM1, VM2 and the vmnet network"
        return
    fi
    pf_save
    pf_enable
    pf_rules_vm
    pf_load "$STATE/pf/rules-vm" || { pf_restore; return; }
    before=$(pf_blocked)
    ibefore=$(pf_iface Block)
    pbefore=$(pf_iface Pass)
    logcmd sudo tcpdump -n -i "$VIF" -c 20 icmp -w "$STATE/pf/vm2vm.pcap"
    sudo -n tcpdump -n -i "$VIF" -c 20 icmp -w "$STATE/pf/vm2vm.pcap" > "$STATE/pf/tcpdump.log" 2>&1 &
    TDUMP_PID=$!
    sleep 2
    # the C1 rules drop everything from the VM that is not for the Host: a ping to VM2 that
    # gets through was not held by pf
    vm_run "$VM1_PORT" "ping -c 4 -W 2 -I $VMADDR $VM2ADDR"
    rc=$?
    sleep 2
    sudo -n kill -TERM "$TDUMP_PID" 2>/dev/null || :
    TDUMP_PID=
    sleep 1
    after=$(pf_blocked)
    iafter=$(pf_iface Block)
    pafter=$(pf_iface Pass)
    pings=$(tcpdump -nr "$STATE/pf/vm2vm.pcap" 2>/dev/null | wc -l | tr -d ' ')
    note "VM1 to VM2: ping exit $rc; $pings ICMP packets on $VIF; the anchor's block rules +$((after - before)); $VIF's Block +$((iafter - ibefore)), Pass +$((pafter - pbefore))"
    if [ $rc = 0 ] && [ $((after - before)) -eq 0 ]; then
        answered "VM-to-VM traffic passes although the rules drop it: vmnet switches it itself and pf does not hold it ($pings packets on $VIF, the anchor's block rules +0)"
    elif [ $rc != 0 ] && [ $((after - before)) -gt 0 ]; then
        answered "pf saw and dropped the VM-to-VM traffic ($((after - before)) packets on the block rules)"
    else
        answered "inconclusive: ping exit $rc, the block rules +$((after - before)), $pings packets on $VIF (the counters are in the log)"
    fi
    pf_restore
}

# --- question D: services --------------------------------------------------------------------

launchd_write() {    # launchd_write <label> <the plist's text on stdin>
    local label=$1 file=$LAUNCHD_DIR/$1.plist
    # the label first: a plist whose bootstrap fails is still removed by the cleanup, and
    # the labels outlive the process across the reboot (a file, not a variable)
    printf '%s\n' "$label" >> "$STATE/launchd/labels"
    sudo tee "$file" > /dev/null
    sudo chown root:wheel "$file"
    sudo chmod 644 "$file"
    if sudo launchctl bootstrap system "$file" 2>> "$LOG_FILE"; then
        note "loaded $label"
        return 0
    fi
    bad "launchd did not load $label"
    return 1
}

launchd_install() {    # launchd_install <label> <plist on stdin>: loaded by launchd at the next boot, not now
    local label=$1 file=$LAUNCHD_DIR/$1.plist
    printf '%s\n' "$label" >> "$STATE/launchd/labels"
    sudo tee "$file" > /dev/null
    sudo chown root:wheel "$file"
    sudo chmod 644 "$file"
    note "installed $label for the next boot"
}

launchd_remove() {    # launchd_remove <label>: unloaded and its plist deleted (its label stays for the cleanup)
    sudo -n launchctl bootout "system/$1" 2>/dev/null || :
    sudo -n rm -f "$LAUNCHD_DIR/$1.plist"
}

launchd_cleanup() {
    local label labels=$STATE/launchd/labels
    [ "$LAUNCHD_KEEP" = 0 ] || return 0
    if [ -f "$labels" ]; then
        while read -r label; do
            [ -n "$label" ] || continue
            launchd_remove "$label"
        done < "$labels"
        : > "$labels"
    fi
    if [ -f "$STATE/launchd/user-created" ] && id "$LAUNCHD_USER" >/dev/null 2>&1; then
        # -keepHome: its home is /var/empty, which sysadminctl would delete otherwise
        sudo -n sysadminctl -deleteUser "$LAUNCHD_USER" -keepHome 2>/dev/null || :
    fi
    id "$LAUNCHD_USER" >/dev/null 2>&1 || rm -f "$STATE/launchd/user-created"
}

check_launchd() {
    local record=$STATE/launchd/socket.record out rc f
    question D1 "launchd hands a listening socket on one address and port 443 to a Python program as a user of its own (one instance per VM), and starts one process per connection (9100, 9101, Accept=yes)"
    if [ "$HAVE_VMNET" = 0 ]; then
        bad "no vmnet interface to listen on"
        return
    fi
    test_user_ensure || { bad "the test user $LAUNCHD_USER could not be made"; return; }
    # the handler runs as the test user: its record and output files must be writable for it
    for f in "$record" "$STATE/launchd/socket.out" "$STATE/launchd/socket.err" "$STATE/launchd/accept.out" "$STATE/launchd/accept.err"; do
        : > "$f"
        chmod 666 "$f"
    done
    run ls -ld "$HOME" "$STATE" "$STATE/bin" "$STATE/launchd"
    if sudo -n -u "$LAUNCHD_USER" test -r "$STATE/bin/socket_handler.py" && sudo -n -u "$LAUNCHD_USER" test -w "$record"; then
        note "the test user reads the handler and writes its record"
    else
        bad "the test user cannot read $STATE/bin/socket_handler.py or write $record (the modes above): the handler cannot run as it"
    fi
    launchd_write com.agentbox.hwtest.socket <<EOF || return
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.agentbox.hwtest.socket</string>
  <key>ProgramArguments</key>
  <array><string>/usr/bin/python3</string><string>$STATE/bin/socket_handler.py</string><string>$record</string></array>
  <key>UserName</key><string>$LAUNCHD_USER</string>
  <key>Sockets</key>
  <dict>
    <key>Listeners</key>
    <dict>
      <key>SockNodeName</key><string>$HADDR</string>
      <key>SockServiceName</key><string>443</string>
      <key>SockProtocol</key><string>TCP</string>
    </dict>
  </dict>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$STATE/launchd/socket.out</string>
  <key>StandardErrorPath</key><string>$STATE/launchd/socket.err</string>
</dict>
</plist>
EOF
    probe_host "the listening socket on $HADDR:443" pass "$HADDR" 443
    sleep 1
    run cat "$record" "$STATE/launchd/socket.err"
    expect_contains "the handler ran as $LAUNCHD_USER (uid $(id -u "$LAUNCHD_USER" 2>/dev/null || echo ?))" "$(cat "$record")" "uid=$(id -u "$LAUNCHD_USER" 2>/dev/null || echo ?)"
    # per connection
    : > "$record"
    launchd_write com.agentbox.hwtest.accept <<EOF || return
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.agentbox.hwtest.accept</string>
  <key>ProgramArguments</key>
  <array><string>/usr/bin/python3</string><string>$STATE/bin/socket_handler.py</string><string>$record</string><string>connection</string></array>
  <key>UserName</key><string>$LAUNCHD_USER</string>
  <key>inetdCompatibility</key><dict><key>Wait</key><false/></dict>
  <key>Sockets</key>
  <dict>
    <key>Listeners</key>
    <dict>
      <key>SockNodeName</key><string>$HADDR</string>
      <key>SockServiceName</key><string>9100</string>
      <key>SockProtocol</key><string>TCP</string>
    </dict>
  </dict>
  <key>StandardOutPath</key><string>$STATE/launchd/accept.out</string>
  <key>StandardErrorPath</key><string>$STATE/launchd/accept.err</string>
</dict>
</plist>
EOF
    probe_host "a connection to 9100 (1)" pass "$HADDR" 9100
    probe_host "a connection to 9100 (2)" pass "$HADDR" 9100
    sleep 1
    run cat "$record" "$STATE/launchd/accept.err"
    out=$(cat "$record")
    rc=$(printf '%s\n' "$out" | grep -c 'pid=')
    if [ "$rc" -ge 2 ] && [ "$(printf '%s\n' "$out" | awk '{print $1}' | sort -u | wc -l | tr -d ' ')" -ge 2 ]; then
        ok "two connections started two processes with different pids (Accept=yes)"
    else
        bad "two connections did not start two processes: $out"
    fi
    answered "launchd does this with Sockets + KeepAlive and inetdCompatibility Wait=false, one plist per VM address and port (the results above)"
    # not across the reboot: their address is gone with the VMs' network
    launchd_remove com.agentbox.hwtest.socket
    launchd_remove com.agentbox.hwtest.accept
}

next_minute() {    # next_minute <epoch> <seconds>: the first whole minute at least that far ahead
    echo $(( ($1 + $2 + 59) / 60 * 60 ))
}

calendar_schedule() {    # calendar_schedule <label> <due epoch, a whole minute> <output file>
    local label=$1 due=$2 outfile=$3 hour minute
    hour=$(date -r "$due" +%H)
    minute=$(date -r "$due" +%M)
    note "the calendar job $label is due at $(date -r "$due" '+%H:%M:%S') (epoch $due)"
    launchd_write "$label" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array><string>/usr/bin/python3</string><string>$STATE/bin/calendar_job.py</string><string>$outfile</string></array>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>$((10#$hour))</integer><key>Minute</key><integer>$((10#$minute))</integer></dict>
  <key>StandardOutPath</key><string>$STATE/launchd/$label.out</string>
  <key>StandardErrorPath</key><string>$STATE/launchd/$label.err</string>
</dict>
</plist>
EOF
}

job_epochs() {    # job_epochs <calendar job output>: the epoch of each run, one per line
    [ -f "$1" ] || return 0
    sed -n 's/.*epoch=\([0-9][0-9]*\).*/\1/p' "$1"
}

boottime_sec() {    # stdin sysctl -n kern.boottime ("{ sec = 1766138400, usec = 0 } Fri Dec 19 ..."): the seconds
    sed -n 's/.*sec = \([0-9][0-9]*\),.*/\1/p'
}

wait_for_clock_jump() {    # wait_for_clock_jump <limit s> <gap s>: until the wall clock jumps (the Mac slept)
    # pmset sleepnow returns at once; the sleep shows as a gap between two looks at the clock.
    # The last look before it is CLOCK_BEFORE, the first after it CLOCK_AFTER.
    local limit=$1 gap=$2 start prev now
    start=$(date +%s)
    prev=$start
    while :; do
        sleep 5
        now=$(date +%s)
        if [ $((now - prev)) -ge "$gap" ]; then
            CLOCK_BEFORE=$prev
            CLOCK_AFTER=$now
            return 0
        fi
        prev=$now
        [ $((now - start)) -lt "$limit" ] || return 1
    done
}

check_sleep() {
    local due wake file=$STATE/launchd/calendar-sleep.out epochs n first before_n after_n
    question C4 "do the rules survive a reboot, sleep and wake, and macOS changing its own pf rules"
    if [ "$NO_SLEEP" = 1 ]; then
        skipped "the sleep/wake check (--no-sleep or --no-reboot)"
        return
    fi
    pf_save
    pf_enable
    pf_rules_in_local
    pf_load "$STATE/pf/rules-in" || { pf_restore; return; }
    probe_host "a local connection before the sleep" pass 127.0.0.1 2443
    before_n=$(pf_rule_packets abox-hwtest-local)
    expect_pf_packets abox-hwtest-local "the local connection met the pass rule"
    question D2 "a launchd calendar job that was due while the Mac was asleep runs once after the wake"
    rm -f "$file"
    # due at a whole minute (StartCalendarInterval has no seconds), after the sleep began and
    # before the scheduled wake
    due=$(next_minute "$(date +%s)" 45)
    calendar_schedule com.agentbox.hwtest.sleep "$due" "$file"
    wake=$(date -r $((due + SLEEP_SECONDS - 60)) '+%m/%d/%y %H:%M:%S')
    printf '%s\n' "$wake" > "$STATE/wake-scheduled"
    run sudo pmset schedule wake "$wake" || bad "pmset cannot schedule the wake"
    run pmset -g assertions
    say ""
    say "the Mac sleeps now; it wakes by itself at $wake. The run waits through it (under screen,"
    say "a dropped SSH session does not end it)."
    keep_awake_stop
    run sudo pmset sleepnow || bad "pmset sleepnow failed"
    if wait_for_clock_jump $((SLEEP_SECONDS + 300)) 30; then
        note "== the Mac slept from about $(date -r "$CLOCK_BEFORE" '+%H:%M:%S') and woke by $(date -r "$CLOCK_AFTER" '+%H:%M:%S')"
    else
        CLOCK_BEFORE=; CLOCK_AFTER=
        note "== the wall clock did not jump within $((SLEEP_SECONDS + 300)) s: the Mac did not sleep"
        run pmset -g log
    fi
    keep_awake_start
    # past the due time, and time for launchd to run what it owes
    while [ "$(date +%s)" -lt $((due + 20)) ]; do sleep 5; done
    sleep 20
    run cat "$file"
    epochs=$(job_epochs "$file")
    n=$(printf '%s' "$epochs" | grep -c . || :)
    first=$(printf '%s\n' "$epochs" | head -1)
    if [ -z "$CLOCK_BEFORE" ]; then
        bad "the Mac did not sleep (pmset sleepnow was refused or ignored; pmset -g log is in the log): the job's catch-up is not tested (it ran $n time(s))"
    elif [ "$CLOCK_BEFORE" -ge "$due" ] || [ "$CLOCK_AFTER" -le "$due" ]; then
        bad "the Mac was not asleep at the due time (slept $CLOCK_BEFORE..$CLOCK_AFTER, due $due): inconclusive, it ran $n time(s)"
    elif [ "$n" = 0 ]; then
        answered "launchd did not run the calendar job missed during the sleep (due $due, slept $CLOCK_BEFORE..$CLOCK_AFTER)"
        bad "the calendar job due during the sleep did not run after the wake"
    elif [ "$first" -ge "$due" ]; then
        if [ "$n" = 1 ]; then
            ok "the calendar job due during the sleep ran once after the wake (at epoch $first, due $due, awake by $CLOCK_AFTER)"
        else
            bad "the calendar job due during the sleep ran $n times after the wake: $(printf '%s' "$epochs" | tr '\n' ' ')"
        fi
    else
        bad "the calendar job ran at $first, before its due time $due: inconclusive"
    fi
    question C4 "do the rules survive a reboot, sleep and wake, and macOS changing its own pf rules"
    run sudo pfctl -s info
    run sudo pfctl -a "$PF_ANCHOR" -sr
    probe_host "a local connection after the wake" pass 127.0.0.1 2443
    after_n=$(pf_rule_packets abox-hwtest-local)
    if [ "$after_n" != unknown ] && [ "$before_n" != unknown ] && [ "$after_n" -gt "$before_n" ]; then
        answered "the anchor's rules still apply after the sleep and wake (the pass rule counted $before_n, then $after_n)"
    elif sudo pfctl -a "$PF_ANCHOR" -sr 2>/dev/null | grep -q .; then
        answered "the anchor's rules are listed after the sleep and wake, but its pass rule counted no new packet ($before_n, then $after_n)"
    else
        answered "the anchor's rules are gone after the sleep and wake"
    fi
    wake_cancel
    pf_restore
}

check_hardening() {
    local out rc ctl
    question D3 "what replaces NoNewPrivileges, ProtectSystem, RestrictAddressFamilies and the other hardening of the generated units"
    if ! have sandbox-exec; then
        answered "sandbox-exec is gone on this macOS: a Sandbox profile cannot be demonstrated"
        return
    fi
    run cat "$STATE/bin/deny-network.sb"
    # the control: the same connection without the profile must work, or the check proves nothing
    capture out python3 "$STATE/bin/probe.py" tcp "$TLS_ADDR" 443
    ctl=$?
    logcmd sandbox-exec -f "$STATE/bin/deny-network.sb" python3 "$STATE/bin/probe.py" tcp "$TLS_ADDR" 443
    out=$(sandbox-exec -f "$STATE/bin/deny-network.sb" python3 "$STATE/bin/probe.py" tcp "$TLS_ADDR" 443 2>&1)
    rc=$?
    printf '%s\n[exit %s]\n' "$out" "$rc" >> "$LOG_FILE"
    note "under the sandbox profile (allow default, deny network*): $out (exit $rc)"
    if [ $ctl != 0 ]; then
        bad "the control connection without the profile fails too (exit $ctl): the profile's effect is not shown"
    else
        case $out in
            *sandbox-exec:*) bad "sandbox-exec itself failed: $out" ;;
            *"Operation not permitted"*|*"Errno 1]"*)
               ok "a Sandbox profile denies the network to a program that otherwise connects (exit $rc)" ;;
            *) if [ $rc = 0 ]; then
                   bad "the sandbox profile did not deny the network"
               else
                   bad "under the profile the connection fails, but not as denied (exit $rc): $out"
               fi ;;
        esac
    fi
    answered "launchd has no direct equivalents: a Sandbox profile (sandbox-exec, as shown) can deny the network and file access; UserName/GroupName, Umask, HardResourceLimits and Nice exist; there is no NoNewPrivileges (a hardened-runtime binary gets part of it), no ProtectSystem or PrivateTmp, no RestrictAddressFamilies (the profile's network rules)"
    manual "the owner decides the hardening per unit; man launchd.plist lists the keys, and man sandbox-exec the profile language"
}

# --- question E: the numbers -----------------------------------------------------------------

final_url() {    # final_url <url>: where its redirects end (download.fedoraproject.org is MirrorManager)
    curl -sIL -o /dev/null -w '%{url_effective}' --max-time 60 "$1"
}

url_parts() {    # url_parts <url>: "<scheme> <host> <port> <path and query>"
    python3 -c '
import sys, urllib.parse
u = urllib.parse.urlsplit(sys.argv[1])
path = (u.path or "/") + ("?" + u.query if u.query else "")
print(u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80), path)' "$1"
}

start_proxy() {    # start_proxy <address> <port> <host> <host port>: a forwarder on the Host
    python3 "$STATE/bin/forward.py" "$1" "$2" "$3" "$4" > "$STATE/forward-$1-$2.log" 2>&1 &
    PROXY_PIDS="$PROXY_PIDS $!"
    wait_for "the forwarder on $1:$2" 10 grep -q forwarding "$STATE/forward-$1-$2.log"
}

e1_result() {    # e1_result <what> <exit> <probe output>: a download short of DOWNLOAD_BYTES fails
    note "$1: $3"
    case $3 in
        *"bytes=$DOWNLOAD_BYTES "*) [ "$2" = 0 ] && { ok "$1: $(printf '%s' "$3" | sed -n 's/.*\(MiB\/s=[0-9.]*\).*/\1/p')"; return; } ;;
    esac
    bad "$1: not the $DOWNLOAD_BYTES bytes asked for (exit $2): $3"
}

check_numbers() {
    local url final scheme host port path via out rc
    question E1 "the throughput of a download in the VM through the Host's proxy, and the same with one Linux VM in between"
    if ! need_vm1; then return; fi
    [ "$HAVE_IMAGE" = 1 ] || { skipped "no checked Fedora image to download from"; return; }
    url=$MIRROR/$FEDORA_RELEASE/Cloud/$(arch_name)/images/$IMAGE_NAME
    # one mirror for every measurement: the redirect resolved once, so no line measures a 302
    capture final final_url "$url"
    case $final in
        http://*|https://*) ;;
        *) bad "the mirror's final URL cannot be found from $url: $final"; return ;;
    esac
    set -- $(url_parts "$final") "" "" "" ""
    scheme=$1 host=$2 port=$3 path=$4
    [ -n "$path" ] || { bad "the mirror's final URL does not parse: $final"; return; }
    note "the redirects of $url end at $final: every measurement downloads $DOWNLOAD_BYTES bytes from $host:$port"
    note "the forwarder on the Host stands in for Agent Box's proxy: the same TCP path through one process on the Host, without the SNI policy"
    start_proxy 127.0.0.1 "$PROXY_PORT" "$host" "$port"
    via=$scheme://$host:$PROXY_PORT$path
    capture out python3 "$STATE/bin/probe.py" download "$final" "$DOWNLOAD_BYTES"
    e1_result "the Mac, direct" $? "$out"
    capture out python3 "$STATE/bin/probe.py" download "$via" "$DOWNLOAD_BYTES" 127.0.0.1
    e1_result "the Mac, through the Host's forwarder" $? "$out"
    vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py download $final $DOWNLOAD_BYTES"
    e1_result "the VM, direct (QEMU user-mode NAT)" $? "$out"
    if [ "$HAVE_VMNET" = 1 ] && [ -n "$VMADDR" ]; then
        # the path Agent Box's VMs take: the vmnet network to the Host's proxy
        start_proxy "$HADDR" "$PROXY_PORT" "$host" "$port"
        vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py download $via $DOWNLOAD_BYTES $HADDR"
        e1_result "the VM, through the Host's forwarder on the vmnet network ($HADDR)" $? "$out"
    else
        note "no vmnet network: the Host's forwarder is reached through QEMU's user mode (10.0.2.2) only"
    fi
    vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py download $via $DOWNLOAD_BYTES 10.0.2.2"
    e1_result "the VM, through the Host's forwarder over QEMU's user mode (10.0.2.2)" $? "$out"
    if [ "$HAVE_VM2" = 1 ] && [ -n "$VM2ADDR" ]; then
        vm_run "$VM2_PORT" "nohup python3 /home/agent/forward.py $VM2ADDR $PROXY2_PORT $host $port > /home/agent/forward.log 2>&1 & sleep 2; cat /home/agent/forward.log"
        vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py download $scheme://$host:$PROXY2_PORT$path $DOWNLOAD_BYTES $VM2ADDR"
        e1_result "the VM, through one Linux VM in between (the forwarder in VM2, on the vmnet network)" $? "$out"
    else
        note "no VM2: the download with one Linux VM in between was not measured"
    fi
    if [ -n "$PROXY_PIDS" ]; then kill $PROXY_PIDS 2>/dev/null || :; PROXY_PIDS=; fi
    answered "the numbers are above, one line each (logs/E1.log): the Mac direct and through the Host's forwarder; the VM direct, through the Host's forwarder (vmnet and user mode), and through one Linux VM"
}

check_disk() {
    local out
    question E2 "disk throughput in the VM"
    if ! need_vm1; then return; fi
    capture out python3 "$STATE/bin/probe.py" disk "$STATE" 512
    note "the Mac's disk: $out"
    vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py disk /home/agent 512"
    note "the VM's System disk: $out"
    answered "the numbers are above (512 MiB written and flushed, then read; on the Mac fsync plus F_FULLFSYNC, as a Linux fsync reaches the drive; in the VM fsync, which QEMU passes to the Mac)"
}

# --- question F: Intel -----------------------------------------------------------------------

check_intel() {
    local version model
    version=$(sw_vers -productVersion)
    model=$(sysctl -n hw.model)
    question F1 "the same checks on an Intel Mac, with an x86_64 Fedora disk, and which macOS it can still run"
    case $(uname -m) in
        x86_64)
            answered "this is the Intel run: $model, macOS $version; the whole script is the same checks with the x86_64 image ($IMAGE_NAME)"
            manual "which macOS this Intel Mac can still run: Apple's list of supported models is no command's answer; record $model and macOS $version, and check Apple's macOS compatibility page"
            ;;
        *)
            answered "this is an Apple silicon Mac ($model, macOS $version): the Intel run is this same script on an Intel Mac, which picks the x86_64 image"
            manual "on an Intel Mac: run this script there, and record which macOS it runs (Apple's compatibility list; #302 notes that Intel Macs get no macOS after macOS 26, unverified here)"
            ;;
    esac
}

# --- A8: the runner candidates ---------------------------------------------------------------

runner_fact() {
    printf '%s\t%s\t%s\n' "$1" "$2" "$3" >> "$STATE/runner-facts.tsv"
}

runner_table() {
    local point candidate value
    printf '\n%-22s %-34s %-34s %s\n' "point" "qemu-hvf" "libvirt-macos" "virtualization-framework"
    for point in boot fw-cfg guest-agent pause ro-disk confinement virtiofs qcow2 virsh-py installable; do
        printf '%-22s' "$point"
        for candidate in qemu-hvf libvirt-macos virtualization-framework; do
            value=$(awk -F '\t' -v c="$candidate" -v p="$point" '$1 == c && $2 == p { v = $3 } END { print (v == "" ? "(not checked)" : v) }' "$STATE/runner-facts.tsv")
            printf ' %-34s' "$(printf '%s' "$value" | cut -c 1-34)"
        done
        printf '\n'
    done
}

check_runners() {
    local out rc
    question A8 "the runner candidates compared: QEMU driven directly, libvirt on macOS, Apple's Virtualization.framework; recommend one (a human decides)"
    runner_fact qemu-hvf qcow2 "yes"
    runner_fact qemu-hvf virsh-py "no: virsh.py calls libvirt"
    runner_fact qemu-hvf installable "yes: Homebrew qemu"
    capture out brew info libvirt
    rc=$?
    if [ $rc = 0 ]; then
        runner_fact libvirt-macos installable "installable: $(printf '%s' "$out" | head -1)"
    else
        runner_fact libvirt-macos installable "not in Homebrew: brew info libvirt fails"
    fi
    runner_fact libvirt-macos virsh-py "yes, if libvirt runs"
    runner_fact libvirt-macos qcow2 "yes (QEMU below it)"
    if have vfkit; then
        capture out vfkit --help
        case $out in
            *virtio-fs*|*"virtio-fs"*) runner_fact virtualization-framework virtiofs "yes: virtio-fs" ;;
            *) runner_fact virtualization-framework virtiofs "not in vfkit --help" ;;
        esac
        case $out in
            *fw_cfg*|*fw-cfg*) runner_fact virtualization-framework fw-cfg "yes" ;;
            *) runner_fact virtualization-framework fw-cfg "no: no fw_cfg in vfkit --help (VZ has none)" ;;
        esac
        runner_fact virtualization-framework qcow2 "no: VZ takes raw disk images"
        runner_fact virtualization-framework guest-agent "no: no QEMU guest agent (VZ has its own agent APIs)"
        runner_fact virtualization-framework installable "yes: Homebrew vfkit"
    else
        runner_fact virtualization-framework installable "vfkit is not installed"
        runner_fact virtualization-framework fw-cfg "no: VZ has no fw_cfg"
        runner_fact virtualization-framework qcow2 "no: VZ takes raw disk images"
    fi
    runner_fact libvirt-macos boot "not tested here"
    runner_fact virtualization-framework boot "not tested here"
    runner_table | tee -a "$LOG_FILE"
    answered "the table above: a recommendation is the owner's, from these facts (QEMU/HVF is the one this run drove)"
    manual "the owner recommends one runner from the table, and records why in #303"
}

# --- the reboot, the resume and the sleep -----------------------------------------------------

pf_change_probe() {    # pf_change_probe <what>: VM1 to the Host's 2443 must still be refused by the anchor's rule
    probe_vm "$1" refused "python3 /home/agent/probe.py tcp $HADDR 2443"
}

check_other_pf_change() {    # C4: another tool loading /etc/pf.conf, as Internet Sharing and others do
    local out
    question C4 "do the rules survive a reboot, sleep and wake, and macOS changing its own pf rules"
    if [ "$HAVE_VM1" = 0 ] || [ "$HAVE_VMNET" = 0 ]; then
        # without a VM as a source only the listing can be looked at, which says less
        pf_save
        pf_enable
        pf_rules_in_local
        if pf_load "$STATE/pf/rules-in"; then
            run_quiet sudo pfctl -f "$PF_CONF"
            if sudo pfctl -a "$PF_ANCHOR" -sr 2>/dev/null | grep -q .; then
                answered "after another load of $PF_CONF the anchor still lists its rules (no VM to probe whether they still apply)"
            else
                answered "another load of $PF_CONF flushes the anchor"
            fi
        fi
        pf_restore
        return
    fi
    pf_save
    pf_enable
    pf_rules_in_local
    listen_start "$HADDR" 2443 tcp
    # (a) Agent Box's own anchor, referenced from a pf.conf of its own
    if pf_load "$STATE/pf/rules-in"; then
        pf_change_probe "the anchor $PF_ANCHOR refuses VM1 before another pf change"
        run_quiet sudo pfctl -f "$PF_CONF"
        run_quiet sudo pfctl -sr
        vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py tcp $HADDR 2443"
        case $out in
            *refused*) answered "the anchor $PF_ANCHOR still applies after another tool loads $PF_CONF" ;;
            *connected*) answered "another tool loading $PF_CONF unhooks the anchor $PF_ANCHOR (VM1 connects again): Agent Box's anchor must be referenced by $PF_CONF itself, or live under com.apple/" ;;
            *) answered "after another load of $PF_CONF: inconclusive ($out)" ;;
        esac
    fi
    # (b) the same rules under Apple's anchor point "com.apple/*", which /etc/pf.conf references itself
    run_quiet sudo pfctl -f "$PF_CONF"
    PF_LOADED=1
    if run_quiet sudo pfctl -a "$PF_APPLE_ANCHOR" -f "$STATE/pf/rules-in"; then
        vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py tcp $HADDR 2443"
        case $out in
            *refused*) answered "rules in $PF_APPLE_ANCHOR apply with the Mac's own $PF_CONF loaded (no pf.conf of Agent Box's)" ;;
            *) answered "rules in $PF_APPLE_ANCHOR do not apply with the Mac's own $PF_CONF ($out)" ;;
        esac
        run_quiet sudo pfctl -f "$PF_CONF"
        vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py tcp $HADDR 2443"
        case $out in
            *refused*) answered "rules in $PF_APPLE_ANCHOR still apply after another load of $PF_CONF" ;;
            *) answered "another load of $PF_CONF unhooks $PF_APPLE_ANCHOR too ($out)" ;;
        esac
    else
        answered "pf does not take rules into $PF_APPLE_ANCHOR"
    fi
    stop_listeners
    if sudo launchctl list 2>/dev/null | grep -q com.apple.InternetSharing; then
        answered "Internet Sharing is running, with its own pf anchor: $(sudo pfctl -a com.apple.internet-sharing -sr 2>&1 | head -3 | tr '\n' ' ')"
    else
        answered "Internet Sharing does not run (so its pf anchor is not a factor on this Mac)"
    fi
    pf_restore
}

prepare_reboot() {
    local due now
    question C4 "do the rules survive a reboot, sleep and wake, and macOS changing its own pf rules"
    if [ "$NO_REBOOT" = 1 ]; then
        skipped "the reboot and the checks after it (--no-reboot)"
        question D2 "a launchd calendar job that was due while the Mac was off or asleep runs once after the boot or wake"
        skipped "the reboot and the sleep (--no-reboot)"
        phase_set done
        finish
    fi
    if [ "$NO_SLEEP" = 1 ]; then : > "$STATE/no-sleep"; fi
    check_other_pf_change
    question D2 "a launchd calendar job that was due while the Mac was off runs once after the boot"
    # The job is due at a whole minute the Mac spends shutting down or booting: the script
    # reboots it itself 45 s before, so the due time falls into the reboot whoever runs it
    # (the boot time recorded after it says whether it did).
    now=$(date +%s)
    due=$(next_minute "$now" 90)
    calendar_schedule com.agentbox.hwtest.reboot "$due" "$STATE/launchd/calendar-reboot.out" || :
    printf '%s\n' "$due" > "$STATE/calendar-reboot-due"
    question C4 "do the rules survive a reboot, sleep and wake, and macOS changing its own pf rules"
    # pf forgets every rule at a reboot: Agent Box would load its anchor at boot from a
    # LaunchDaemon, so the test does the same and looks after the boot whether it holds
    pf_rules_boot
    pf_conf_with_anchor "$PF_CONF" "$PF_ANCHOR" > "$STATE/pf/pf.conf.test"
    pf_boot_write
    if pf_check "$STATE/pf/pf.conf.test" && pf_check "$STATE/pf/rules-boot" "$PF_ANCHOR" \
            && pf_check "$STATE/pf/rules-boot-apple" "$PF_APPLE_ANCHOR"; then
        rm -f "$STATE/pf/boot.record"
        launchd_install com.agentbox.hwtest.pfboot <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.agentbox.hwtest.pfboot</string>
  <key>ProgramArguments</key>
  <array><string>/bin/sh</string><string>$STATE/bin/pf-boot.sh</string></array>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$STATE/pf/boot.out</string>
  <key>StandardErrorPath</key><string>$STATE/pf/boot.err</string>
</dict>
</plist>
EOF
    fi
    LAUNCHD_KEEP=1
    phase_set after-reboot
    cleanup
    sudo_keepalive_start    # the reboot below needs sudo still
    summary > /dev/null
    say ""
    say "== the first part is done; the record is $LOG_DIR"
    say "== the Mac reboots itself at $(date -r $((due - 45)) '+%H:%M:%S'); when it is back, log in again and run:"
    say "==     screen -S hwtest $SELF --resume --state $STATE"
    say "== (if it does not come back, $SELF --cleanup --state $STATE removes what is left)"
    while [ "$(date +%s)" -lt $((due - 45)) ]; do sleep 1; done
    printf '%s\n' "$(date +%s)" > "$STATE/reboot-requested"
    # from here the shutdown's own signals must not undo the handoff
    trap - INT TERM HUP EXIT
    sudo -n shutdown -r now || say "the reboot failed: reboot the Mac by hand (sudo shutdown -r now), then resume"
    DONE=1
    exit 0
}

check_reboot_job() {    # D2 after the boot: did the job missed while the Mac was off run, and when
    local due boot epochs n first
    question D2 "a launchd calendar job that was due while the Mac was off runs once after the boot"
    due=$(cat "$STATE/calendar-reboot-due")
    boot=$(sysctl -n kern.boottime 2>/dev/null | boottime_sec)
    run cat "$STATE/launchd/calendar-reboot.out"
    epochs=$(job_epochs "$STATE/launchd/calendar-reboot.out")
    n=$(printf '%s' "$epochs" | grep -c . || :)
    first=$(printf '%s\n' "$epochs" | head -1)
    note "due $due; the reboot was asked for at $(cat "$STATE/reboot-requested" 2>/dev/null || echo ?); booted at ${boot:-?}; the job ran $n time(s): $(printf '%s' "$epochs" | tr '\n' ' ')"
    if [ -z "$boot" ]; then
        bad "kern.boottime cannot be read: the job's runs cannot be placed"
    elif [ "$boot" -lt "$due" ]; then
        bad "the Mac was up again before the due time (booted $boot, due $due): the job ran as on any day, inconclusive"
    elif [ "$n" = 0 ]; then
        answered "launchd did not run the calendar job missed while the Mac was off (due $due, booted $boot): Agent Box must catch up itself (e.g. a RunAtLoad job that checks the last run)"
    elif [ "$first" -lt "$boot" ]; then
        bad "the job ran at $first, before the boot at $boot (before the Mac went down): inconclusive"
    elif [ "$n" = 1 ]; then
        answered "launchd ran the calendar job missed while the Mac was off once after the boot (at $first, booted $boot, due $due)"
    else
        answered "launchd ran the calendar job missed while the Mac was off $n times after the boot: $(printf '%s' "$epochs" | tr '\n' ' ')"
    fi
    rm -f "$STATE/calendar-reboot-due"
}

check_boot_rules() {    # C4 after the boot: did the boot LaunchDaemon load the anchors, and do they hold
    local boot loaded out own apple
    question C4 "do the rules survive a reboot, sleep and wake, and macOS changing its own pf rules"
    note "pf forgets its rules at a reboot; the first part installed a LaunchDaemon that loads the anchors at boot"
    boot=$(sysctl -n kern.boottime 2>/dev/null | boottime_sec)
    run cat "$STATE/pf/boot.record" "$STATE/pf/boot.err"
    loaded=$(sed -n 's/^loaded epoch=\([0-9][0-9]*\).*/\1/p' "$STATE/pf/boot.record" 2>/dev/null | tail -1)
    run sudo pfctl -s info
    run sudo pfctl -sr
    run sudo pfctl -a "$PF_ANCHOR" -sr
    run sudo pfctl -a "$PF_APPLE_ANCHOR" -sr
    if [ -z "$loaded" ] || [ -z "$boot" ] || [ "$loaded" -lt "$boot" ]; then
        bad "the boot LaunchDaemon left no record after the boot (booted ${boot:-?}, record ${loaded:-none})"
    else
        ok "the boot LaunchDaemon loaded the anchors $((loaded - boot)) s after the boot"
        listen_start 127.0.0.1 2999 tcp
        listen_start 127.0.0.1 2998 tcp
        capture out python3 "$STATE/bin/probe.py" tcp 127.0.0.1 2999
        case $out in
            *refused*) own=1; answered "the anchor $PF_ANCHOR, loaded at boot, holds after the boot (a listening port is refused)" ;;
            *) own=0; answered "the anchor $PF_ANCHOR, loaded at boot, does not hold after the boot (macOS's own pf load at boot may have replaced the main ruleset): $out" ;;
        esac
        capture out python3 "$STATE/bin/probe.py" tcp 127.0.0.1 2998
        case $out in
            *refused*) apple=1; answered "the anchor $PF_APPLE_ANCHOR, loaded at boot, holds after the boot" ;;
            *) apple=0; answered "the anchor $PF_APPLE_ANCHOR, loaded at boot, does not hold after the boot: $out" ;;
        esac
        [ "$own$apple" != 00 ] || bad "no anchor loaded at boot holds after it"
        stop_listeners
    fi
    # what the boot script changed, given back: its token, the anchors, the Mac's own pf.conf
    if [ -f "$STATE/pf/token-boot" ]; then
        PF_ENABLED_TOKEN=$(cat "$STATE/pf/token-boot")
        rm -f "$STATE/pf/token-boot"
    fi
    PF_SAVED=1
    PF_LOADED=1
    pf_restore
    launchd_remove com.agentbox.hwtest.pfboot
}

run_after_reboot() {
    local p
    if ! sudo_ready; then
        say "hardware-test: sudo is needed to continue. The first part left its LaunchDaemons and"
        say "test user for this one: with sudo working, resume again, or remove them with"
        say "  $SELF --cleanup --state $STATE"
        exit 2
    fi
    set_traps
    sudo_keepalive_start
    keep_awake_start
    facts_after_boot
    check_boot_rules
    [ ! -f "$STATE/calendar-reboot-due" ] || check_reboot_job
    LAUNCHD_KEEP=0
    question C4 "do the rules survive a reboot, sleep and wake, and macOS changing its own pf rules"
    # that the rules still work when loaded again
    pf_save
    pf_enable
    pf_rules_in_local
    pf_load "$STATE/pf/rules-in" || { pf_restore; }
    for p in $PF_IN_PORTS; do listen_start 127.0.0.1 "$p" tcp; done
    probe_host "a local connection after the reboot, the rules loaded again" pass 127.0.0.1 2443
    pf_restore
    check_sleep
    stop_listeners
    launchd_cleanup
    phase_set done
    finish
}

cleanup_mode() {    # --cleanup: what an unfinished run left behind, removed; the record stays
    local marker=.agentbox-mac-hardware-test label f tok
    if [ ! -f "$STATE/$marker" ]; then
        say "--cleanup: no record in $STATE (no $marker)"
        exit 2
    fi
    sudo_ready || exit 2
    LOG_DIR=$STATE/logs
    LOG_FILE=$LOG_DIR/cleanup.log
    printf '== cleanup %s\n' "$(ts)" >> "$LOG_FILE"
    # the test's LaunchDaemons, also any its labels file missed
    for label in $(ls "$LAUNCHD_DIR" 2>/dev/null | sed -n 's/^\(com\.agentbox\.hwtest\.[a-z]*\)\.plist$/\1/p'); do
        printf '%s\n' "$label" >> "$STATE/launchd/labels"
    done
    LAUNCHD_KEEP=0
    # pf: the anchors flushed; the Mac's pf.conf loaded again if the main ruleset is the test's
    if sudo pfctl -sr 2>/dev/null | grep -q "$PF_ANCHOR" || sudo pfctl -sn 2>/dev/null | grep -q "$PF_ANCHOR"; then
        PF_LOADED=1
    fi
    sudo pfctl -a "$PF_ANCHOR" -F all >> "$LOG_FILE" 2>&1 || :
    sudo pfctl -a "$PF_APPLE_ANCHOR" -F all >> "$LOG_FILE" 2>&1 || :
    for f in "$STATE/pf/token" "$STATE/pf/token-boot"; do
        [ -f "$f" ] || continue
        tok=$(cat "$f")
        [ -z "$tok" ] || sudo pfctl -X "$tok" >> "$LOG_FILE" 2>&1 || :
        rm -f "$f"
    done
    PF_SAVED=1
    cleanup
    if grep -q 'Status: Disabled' "$STATE/pf/info.original" 2>/dev/null \
            && sudo pfctl -s info 2>/dev/null | grep -q 'Status: Enabled'; then
        # pf was off before the run and a token of the run was lost: off again
        sudo pfctl -d >> "$LOG_FILE" 2>&1 || :
    fi
    phase_set cleaned
    say "hardware-test: cleaned up; what is left of the run is the record in $STATE"
    say "  LaunchDaemons:  $(ls "$LAUNCHD_DIR" 2>/dev/null | grep -c '^com\.agentbox\.hwtest\.' || :) left"
    say "  the test user:  $(id "$LAUNCHD_USER" >/dev/null 2>&1 && echo "still there (sudo sysadminctl -deleteUser $LAUNCHD_USER -keepHome)" || echo gone)"
    exit 0
}

# --- main ------------------------------------------------------------------------------------

fresh_run() {
    if ! prereqs; then
        say "hardware-test: a prerequisite is missing (above): nothing was changed"
        exit 2
    fi
    state_new
    set_traps
    sudo_keepalive_start
    keep_awake_start
    facts
    installs
    helpers_write
    check_vm_boot
    check_fw_cfg
    check_guest_agent
    check_pause
    check_readonly_disk
    check_confinement
    check_virtiofs
    check_network_mode
    check_resolver
    check_two_vms
    check_firewall_vm
    check_firewall_build
    check_firewall_inbound
    check_pf_unseen
    stop_listeners
    check_numbers
    check_disk
    check_vmnet_shared
    stop_vm vm2
    check_launchd
    check_hardening
    check_intel
    check_runners
    prepare_reboot
}

main() {
    local rc
    parse_args "$@" || return 2
    if [ "$(uname -s)" = Darwin ]; then
        LAN_IF=$(route -n get default 2>/dev/null | awk '/interface:/{print $2}')
        [ -n "$LAN_IF" ] || LAN_IF=en0
        LAN_ADDR=$(ipconfig getifaddr "$LAN_IF" 2>/dev/null || :)
        LAN_GATEWAY=$(route -n get default 2>/dev/null | awk '/gateway:/{print $2}')
        if [ -n "$LAN_ADDR" ]; then
            LAN_NET=$(net_of "$LAN_ADDR" "$(ifconfig "$LAN_IF" | awk '/inet /{print $4; exit}')")
        fi
    fi
    if [ "$CLEANUP" = 1 ]; then
        cleanup_mode
    elif [ "$RESUME" = 1 ]; then
        state_resume
        case $PHASE in
            after-reboot) run_after_reboot ;;
            done) say "this record is complete: $STATE"; summary; return 0 ;;
            *) say "--resume: nothing to continue in $STATE (phase '${PHASE:-none}')"; return 2 ;;
        esac
    else
        fresh_run
    fi
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
