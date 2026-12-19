#!/bin/bash
# The hardware test of #303 on a real Mac (Apple silicon or Intel), by hand: every question
# of the issue is a check that records its commands and their output, so each answer can be
# pasted into an issue comment. The results decide the tickets of #302; the recommendation of
# a runner is a human's, from the facts this prints.
#
#   mac/hardware-test.sh [options]
#   mac/hardware-test.sh --resume [--state DIR]
#
# It is written for macOS's /bin/bash 3.2 and BSD tools. It runs as a normal admin user; sudo
# is used where it must be (mac/README.md lists them: pfctl, pmset, launchctl of system jobs,
# a test user, and QEMU when macOS's vmnet needs root).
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
RESUME=0
NO_REBOOT=0
NO_SLEEP=0
MEMORY_MIB=4096
VM1_PORT=22022
VM2_PORT=22023
PF_ANCHOR=agentbox-hwtest
PF_IN_PORTS="2443 2222 7443"         # stand-ins for a VM's Orca port, its SSH port and the Control Room
SLEEP_SECONDS=150                    # how long the Mac sleeps in the sleep/wake check
DOWNLOAD_BYTES=104857600             # 100 MiB of the Fedora image, for the throughput
PROXY_PORT=18443                    # the forwarding proxy on the Host
PROXY2_PORT=18444                   # the forwarding proxy in the second Linux VM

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
IMAGE=
IMAGE_NAME=
DNSMASQ_PID=
PROXY_PID=
PROXY2_PID=
HOOK_PID=
TDUMP_PID=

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
the test user, and QEMU when macOS's vmnet needs root.

Options:
  --state DIR        where the record and the VMs go (default ~/agentbox-mac-hardware-test)
  --resume           continue after the reboot (run the command the run printed)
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

summary() {
    local id
    [ -n "$LOG_DIR" ] || return 0
    {
        printf '== summary %s\n' "$(ts)"
        printf '%-4s %-9s %-14s %s\n' ID STATUS LOG NOTE
        for id in $QUESTIONS; do
            awk -F '\t' -v id="$id" -v file="logs/$id.log" '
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
}

phase_set() {
    printf '%s\n' "$1" > "$STATE/phase"
    PHASE=$1
}

# --- cleanup, also on interrupt ---------------------------------------------------------------

on_signal() {
    trap - INT TERM EXIT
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
    if [ -n "$LISTENER_PIDS" ]; then
        kill $LISTENER_PIDS 2>/dev/null || :
        LISTENER_PIDS=
    fi
    if [ -n "$DNSMASQ_PID" ]; then kill "$DNSMASQ_PID" 2>/dev/null || :; DNSMASQ_PID=; fi
    if [ -n "$PROXY_PID" ]; then kill "$PROXY_PID" 2>/dev/null || :; PROXY_PID=; fi
    if [ -n "$PROXY2_PID" ]; then kill "$PROXY2_PID" 2>/dev/null || :; PROXY2_PID=; fi
    if [ -n "$HOOK_PID" ]; then kill "$HOOK_PID" 2>/dev/null || :; HOOK_PID=; fi
    launchd_cleanup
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
    if ! sudo -v; then
        say "sudo is needed (pfctl, pmset, launchctl of system jobs, the test user, QEMU for vmnet)"
        missing=1
    fi
    [ "$missing" = 0 ]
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

image_setup() {
    local arch base image checksum rc verified fingerprints sha want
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
        capture verified gpgv --keyring "$STATE/images/fedora-keyring.gpg" --output "$STATE/images/verified.txt" "$STATE/images/$checksum"
        rc=$?
        if [ $rc != 0 ]; then
            bad "the CHECKSUM's signature is not good (gpgv exit $rc)"
            return 1
        fi
        ok "the CHECKSUM is signed by a key in Fedora's keyring"
        capture fingerprints env GNUPGHOME="$STATE/gnupg" gpg --with-colons --fingerprint
        expect_contains "Fedora's key is the one pinned here ($FEDORA_KEY)" "$fingerprints" "fpr:::::::::$FEDORA_KEY:"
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

vmnet_works_as_user() {    # 0 when QEMU can use vmnet without root on this Mac
    local bin probe=$STATE/vmnet-as-user.log pid
    bin=$(qemu_bin)
    "$bin" -nodefaults -display none -machine "$(qemu_machine)" -S -monitor none \
        -netdev vmnet-host,id=n0 -device virtio-net-pci,netdev=n0 > "$probe" 2>&1 &
    pid=$!
    sleep 3
    if kill -0 "$pid" 2>/dev/null; then
        kill "$pid" 2>/dev/null
        wait "$pid" 2>/dev/null
        printf 'QEMU used vmnet as the user %s\n' "$(id -un)" >> "$probe"
        return 0
    fi
    printf 'QEMU could not use vmnet as the user %s; it is tried as root\n' "$(id -un)" >> "$probe"
    return 1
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
    ARGS+=(-netdev "user,id=user0,hostfwd=tcp:127.0.0.1:$port-:22" -device virtio-net-pci,netdev=user0)
    if [ "$vmnet" = 1 ]; then
        ARGS+=(-netdev vmnet-host,id=vmnet0 -device virtio-net-pci,netdev=vmnet0)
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
            vm_args "$name" "$port" 0
            vm_launch "$name" "$port" "" || return 1
        else
            return 1
        fi
    fi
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
        VNET=$(python3 - "$addr" "$mask" <<'PY'
import ipaddress, sys
a, m = sys.argv[1], sys.argv[2]
m = int(m, 16) if m.startswith("0x") else int(ipaddress.IPv4Address(m))
print(ipaddress.IPv4Network((int(ipaddress.IPv4Address(a)), m), strict=False))
PY
)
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
    local name=$1 port=$2 prefix addr nic
    [ -n "$HADDR" ] || return 0
    prefix=$(printf '%s' "$HADDR" | cut -d. -f1-3).
    addr=$(vm_ssh "$port" "ip -4 -o addr show | awk -v p=$prefix '\$4 ~ (\"^\" p) { split(\$4, a, \"/\"); print a[1]; exit }'" 2>/dev/null || :)
    if [ -z "$addr" ]; then
        nic=$(vm_ssh "$port" "ip -o link show | awk -F': ' -v s=\$(ip -4 -o addr show | awk '\$4 ~ /^10\\.0\\.2\\./ { print \$2; exit }') '\$2 != \"lo\" && \$2 != s { print \$2; exit }'" 2>/dev/null || :)
        note "the VM got no address on $VNET from macOS's DHCP: trying a static one on $nic"
        vm_exec "$port" "sudo ip addr add ${prefix}10/24 dev $nic" >> "$LOG_FILE" 2>&1 || :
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
    if kill -0 "$pid" 2>/dev/null; then
        $use_sudo kill "$pid" 2>/dev/null || :
        sleep 2
        if kill -0 "$pid" 2>/dev/null; then $use_sudo kill -9 "$pid" 2>/dev/null || :; fi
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

# --- the helper files it writes into its state directory --------------------------------------

helpers_write() {
    cat > "$STATE/bin/probe.py" <<'PY'
#!/usr/bin/env python3
"""Small probes for the Mac hardware test: what a VM or the Mac sees.

  probe.py tcp <host> <port> [seconds]      connect; connected/refused/no answer, with seconds
  probe.py udp <host> <port> [seconds]      send; reply/refused/no answer
  probe.py dns <server> <name> [A|AAAA]      one UDP DNS query; the rcode and answers
  probe.py download <url> <bytes> [address]  the first <bytes> of a URL; MiB/s
  probe.py disk <dir> <mib>                  write with fsync, read back; MiB/s each

Exit: 0 when the probe got what it asked for, 1 when refused or failed, 2 on no answer.
"""
import os, socket, ssl, struct, sys, time, urllib.parse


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
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(float(seconds))
    try:
        s.sendto(b"agentbox hardware test\n", (host, int(port)))
        data, peer = s.recvfrom(200)
        print("reply after %.2fs from %s: %r" % (time.time() - start, peer[0], data[:80]))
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
    print("write MiB/s=%.2f (%d MiB, fsync) read MiB/s=%.2f (%d MiB)"
          % (mib / written if written else 0, mib, total / 1048576 / read if read else 0, total // 1048576))
    return 0


def main(argv):
    what = argv[1]
    if what == "tcp":
        return tcp(argv[2], argv[3], *argv[4:5])
    if what == "udp":
        return udp(argv[2], argv[3], *argv[4:5])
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
    cat > "$STATE/bin/deny-network.sb" <<'SB'
(version 1)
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
        capture backing qemu-img info "$dir/system.qcow2"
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
    local sock dir waited
    question A4 "Pause (libvirt's managed save) and waking from it"
    need_vm1 || { runner_fact qemu-hvf pause "not checked"; return; }
    sock=$(vm_dir vm1)/qmp.sock
    dir=$(vm_dir vm1)
    vm_check "$VM1_PORT" "the VM has its marker before the Pause" "sync; echo alive > /home/agent/before-pause"
    qmp "$sock" '{"execute":"query-status"}'
    expect_contains "the VM runs" "$QMP_ANSWER" running
    qmp "$sock" '{"execute":"stop"}'
    qmp "$sock" '{"execute":"query-status"}'
    expect_contains "QMP stop pauses it (a freeze)" "$QMP_ANSWER" paused
    qmp "$sock" '{"execute":"cont"}'
    qmp "$sock" '{"execute":"query-status"}'
    expect_contains "QMP cont resumes it" "$QMP_ANSWER" running
    # the managed save: the RAM to a file, quit, start again from it
    qmp "$sock" "{\"execute\":\"migrate\",\"arguments\":{\"uri\":\"exec:cat > $dir/ram.save\"}}"
    waited=0
    while :; do
        qmp "$sock" '{"execute":"query-migrate"}'
        case $QMP_ANSWER in
            *'"completed"'*|*'"failed"'*) break ;;
        esac
        sleep 2
        waited=$((waited + 2))
        [ $waited -lt 300 ] || break
    done
    expect_contains "the RAM is saved to disk" "$QMP_ANSWER" '"completed"'
    qmp "$sock" '{"execute":"quit"}'
    sleep 3
    vm_args vm1 "$VM1_PORT" 1
    if vm_launch vm1 "$VM1_PORT" "$(vm_sudo_of vm1)" -incoming "exec:cat $dir/ram.save"; then
        if wait_for "SSH after waking from the save" 300 vm_ready "$VM1_PORT"; then
            vm_check "$VM1_PORT" "the marker from the RAM survived the Pause and wake" "test -f /home/agent/before-pause"
            runner_fact qemu-hvf pause "yes: QMP stop/cont, and migration to a file and back"
        else
            bad "the VM does not wake from the saved RAM"
            runner_fact qemu-hvf pause "partial: the save, not the wake"
        fi
    else
        runner_fact qemu-hvf pause "partial: the save, not the restart"
    fi
    sudo rm -f "$dir/ram.save" 2>/dev/null || :
}

check_readonly_disk() {
    local dir sock rc want got
    question A5 "a read-only disk is attached to and detached from a running VM (ADR 0015)"
    need_vm1 || { runner_fact qemu-hvf ro-disk "not checked"; return; }
    dir=$(vm_dir vm1)
    sock=$(vm_dir vm1)/qmp.sock
    dd if=/dev/urandom of="$dir/inbox.tar" bs=1048576 count=4 2>> "$LOG_FILE"
    want=$(openssl dgst -sha256 "$dir/inbox.tar" | awk '{print $NF}')
    hmp "$sock" "drive_add 0 if=none,id=inbox,file=$dir/inbox.tar,format=raw,readonly=on"
    hmp "$sock" "device_add virtio-blk-pci,id=inboxdev,drive=inbox,serial=agentbox-inbox"
    vm_run "$VM1_PORT" "for i in \$(seq 1 20); do [ -e /dev/disk/by-id/virtio-agentbox-inbox ] && break; sleep 1; done; ls -l /dev/disk/by-id/virtio-agentbox-inbox"
    vm_capture got "$VM1_PORT" "sudo openssl dgst -sha256 /dev/disk/by-id/virtio-agentbox-inbox | awk '{print \$NF}'"
    expect_eq "the VM reads exactly the Host's file" "$want" "$got"
    vm_run "$VM1_PORT" "sudo dd if=/dev/zero of=/dev/disk/by-id/virtio-agentbox-inbox bs=512 count=1 conv=notrunc 2>&1"
    rc=$?
    if [ $rc != 0 ]; then ok "a write to it fails (read-only)"; else bad "a write to the read-only disk succeeded"; fi
    hmp "$sock" "device_del inboxdev"
    sleep 2
    hmp "$sock" "drive_del inbox"
    vm_run "$VM1_PORT" "for i in \$(seq 1 10); do [ -e /dev/disk/by-id/virtio-agentbox-inbox ] || break; sleep 1; done; ls /dev/disk/by-id/virtio-agentbox-inbox 2>&1"
    rc=$?
    if [ $rc != 0 ]; then ok "the device is gone after the detach"; else bad "the device is still there after the detach"; fi
    runner_fact qemu-hvf ro-disk "yes: HMP drive_add/device_add and device_del/drive_del"
}

check_confinement() {
    local pid user qemu
    question A6 "what confines each VM's QEMU process; what keeps one VM's QEMU from another VM's disks and the Host's files"
    qemu=$(command -v "$(qemu_bin)")
    run codesign -dv --entitlements - "$qemu"
    run ps -Ao pid,user,command | grep -E '[q]emu-system' || :
    if [ "$HAVE_VM1" = 1 ]; then
        pid=$(awk -F '\t' '$1 == "vm1" { print $3 }' "$STATE/running.tsv")
        user=$(ps -o user= -p "$pid" 2>/dev/null | tr -d ' ')
        answered "VM1's QEMU (pid $pid) runs as '$user', with no per-VM profile or label"
    fi
    run ls -l "$(vm_dir vm1)/system.qcow2"
    answered "a Mac has no SELinux/sVirt: QEMU runs as one user and every VM's QEMU of that user can read every VM's disk (and the Host's files that user can); TCC and file permissions are all that is in the way"
    manual "decide what confines QEMU per VM (a user per VM, a sandbox profile, or Virtualization.framework's per-VM process): read the ps and codesign output above and man sandbox-exec"
    runner_fact qemu-hvf confinement "no per-VM confinement: one user, no SELinux analogue"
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
    need_vm1 || return
    vm_capture out "$VM1_PORT" "ip -4 addr show; ip -4 route show"
    answered "QEMU user mode (slirp): the Host is 10.0.2.2, DHCP and DNS come from slirp, egress is NATed to the internet, the LAN is not reachable"
    if [ "$HAVE_VMNET" = 0 ]; then
        bad "no vmnet interface: the isolated network mode cannot be checked"
        return
    fi
    note "the vmnet network: $VIF, the Host $HADDR, $VNET; VM1 $VMADDR"
    vm_run "$VM1_PORT" "ping -c 2 -W 2 -I $VMADDR $HADDR"
    if [ $? = 0 ]; then ok "the VM reaches the Host on the vmnet network"; else bad "the VM does not reach the Host on the vmnet network"; fi
    if [ -n "$LAN_GATEWAY" ]; then
        vm_ping_via "$LAN_GATEWAY"
        if [ $? != 0 ]; then ok "the VM does not reach the LAN's gateway $LAN_GATEWAY over the vmnet network"; else bad "the VM reaches the LAN's gateway $LAN_GATEWAY over the vmnet network"; fi
    else
        note "no LAN gateway was found, so it is not pinged"
    fi
    vm_ping_via 1.1.1.1
    if [ $? != 0 ]; then ok "the VM reaches no internet address over the vmnet network"; else bad "the VM reaches the internet over the vmnet network"; fi
    answered "vmnet-host: a network with the Host's address and no route anywhere else (the tests above); one network for all VMs on it unless the netdev's net-uuid separates them"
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
    dnsmasq --no-daemon --port=53 --listen-address="$HADDR" --bind-interfaces \
        --no-resolv --no-hosts --address="/#/$HADDR" --local="/#/" \
        --pid-file="$STATE/dnsmasq.pid" > "$log" 2>&1 &
    DNSMASQ_PID=$!
    sleep 2
    if ! kill -0 "$DNSMASQ_PID" 2>/dev/null; then
        bad "dnsmasq cannot bind $HADDR:53 (macOS's own DNS or DHCP may hold it): $(cat "$log" | tr '\n' ' ')"
        answered "macOS's vmnet DNS holds the Host's address, so a resolver of Agent Box's has no port there"
        DNSMASQ_PID=
        return
    fi
    ok "dnsmasq binds $HADDR:53"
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

check_two_vms() {
    local rc1 rc2
    question B3 "are two VMs' networks separated from each other"
    if [ "$HAVE_VM1" = 0 ]; then
        skipped "needs VM1, which did not boot"
        return
    fi
    if [ "$HAVE_VMNET" = 0 ]; then
        skipped "no vmnet interface"
        return
    fi
    if start_vm vm2 "$VM2_PORT" 1; then
        HAVE_VM2=1
        if [ -z "$VM2ADDR" ]; then
            bad "VM2 has no address on the vmnet network, so the separation is not checked"
            return
        fi
        vm_run "$VM1_PORT" "ping -c 2 -W 2 -I $VMADDR $VM2ADDR"
        rc1=$?
        vm_run "$VM2_PORT" "ping -c 2 -W 2 -I $VM2ADDR $VMADDR"
        rc2=$?
        if [ $rc1 = 0 ] || [ $rc2 = 0 ]; then
            bad "the two VMs reach each other on vmnet-host ($VMADDR and $VM2ADDR): their networks are not separated"
        else
            ok "the two VMs do not reach each other"
        fi
        answered "one vmnet-host network serves both VMs; the QEMU netdev's net-uuid (if this QEMU has it) or separate networks per VM would be needed"
    else
        HAVE_VM2=0
        bad "VM2 did not start, so the separation of two VMs is not checked"
    fi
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
    cp /etc/pf.conf "$STATE/pf/pf.conf.before" 2>/dev/null || :
    FWD_SAVED=$(sysctl -n net.inet.ip.forwarding 2>/dev/null || :)
    PF_SAVED=1
}

pf_enable() {
    if sudo pfctl -s info | grep -q 'Status: Enabled'; then
        note "pf is enabled already (the Mac's own state)"
        return 0
    fi
    PF_ENABLED_TOKEN=$(sudo pfctl -E 2>&1 | awk '/Token :/ {print $3}')
    note "pf was disabled: enabled for the test, token ${PF_ENABLED_TOKEN:-?}"
}

pf_load() {    # pf_load <rules file>: the anchor referenced in a test pf.conf, then its rules
    local rules=$1
    { printf 'anchor "%s"\n' "$PF_ANCHOR"; cat /etc/pf.conf; } > "$STATE/pf/pf.conf.test"
    # the main ruleset first: loading it flushes every anchor, this one included
    if ! sudo pfctl -f "$STATE/pf/pf.conf.test"; then
        bad "pf does not load the test pf.conf"
        return 1
    fi
    if ! sudo pfctl -a "$PF_ANCHOR" -f "$rules"; then
        bad "pf does not load $rules"
        return 1
    fi
    PF_LOADED=1
    sudo pfctl -a "$PF_ANCHOR" -sr
    ok "the rules are in the anchor $PF_ANCHOR and it is referenced"
}

pf_restore() {
    [ "$PF_SAVED" = 1 ] || return 0
    PF_SAVED=0
    if [ "$PF_LOADED" = 1 ]; then
        sudo pfctl -a "$PF_ANCHOR" -F rules 2>/dev/null || :
        sudo pfctl -f /etc/pf.conf 2>/dev/null || :
        PF_LOADED=0
        printf '%s pf: the anchor flushed and /etc/pf.conf loaded again\n' "$(ts)" >> "${LOG_FILE:-/dev/null}"
    fi
    if [ -n "$FWD_SAVED" ]; then
        sudo sysctl -w "net.inet.ip.forwarding=$FWD_SAVED" >/dev/null 2>&1 || :
        FWD_SAVED=
    fi
    if [ -n "$PF_ENABLED_TOKEN" ]; then
        sudo pfctl -X "$PF_ENABLED_TOKEN" 2>/dev/null || :
        PF_ENABLED_TOKEN=
    fi
}

pf_blocked() {
    sudo pfctl -si 2>/dev/null | awk '/^[ ]*Blocked/ { for (i = 1; i <= NF; i++) if ($i ~ /^[0-9]+$/) n += $i } END { print n + 0 }'
}

pf_rule_packets() {    # the Packets counter of the anchor's rule with label $1
    sudo pfctl -a "$PF_ANCHOR" -vvsr 2>/dev/null | awk -v want="$1" '
        /^\[ Evaluations:/ { ev = $0 }
        /label "/ {
            if (match($0, /label "[^"]+"/)) {
                l = substr($0, RSTART + 7, RLENGTH - 8)
                if (l == want) {
                    if (match(ev, /Packets: [0-9]+/)) print substr(ev, RSTART + 9, RLENGTH - 9)
                    else print "unknown"
                    exit
                }
            }
        }'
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
block drop in log quick inet6 on $VIF label "abox-hwtest-v6"

# DHCP before the address check
pass in quick on $VIF proto udp from any to any port 67 label "abox-hwtest-dhcp"

# the Host's address on the VM's network: resolver, proxy, token service
pass in quick on $VIF proto tcp from any to $HADDR port 53 label "abox-hwtest-dns-tcp"
pass in quick on $VIF proto udp from any to $HADDR port 53 label "abox-hwtest-dns-udp"
pass in quick on $VIF proto tcp from any to $HADDR port { 443, 9100, 9101 } label "abox-hwtest-services"

# any other port there: refused at once
block return-rst in log quick on $VIF proto tcp from any to $HADDR label "abox-hwtest-reject-tcp"
block return-icmp(port-unreach) in log quick on $VIF proto udp from any to $HADDR label "abox-hwtest-reject-udp"

# other addresses: dropped, no answer
block drop in log quick on $VIF label "abox-hwtest-drop"

pass out quick on $VIF
EOF
}

pf_rules_build() {
    cat > "$STATE/pf/rules-build" <<EOF
# C2: a build VM's network, as rule_lines holds it on Fedora

block drop in log quick inet6 on $VIF label "abox-hwtest-v6"
block drop out log quick inet6 on $VIF label "abox-hwtest-v6-out"

# to the Host only DHCP (the Host's address or broadcast) and DNS
pass in quick on $VIF proto udp from any to $HADDR port 67 label "abox-hwtest-dhcp"
pass in quick on $VIF proto udp from any to 255.255.255.255 port 67 label "abox-hwtest-dhcp-bcast"
pass in quick on $VIF proto tcp from any to $HADDR port 53 label "abox-hwtest-dns-tcp"
pass in quick on $VIF proto udp from any to $HADDR port 53 label "abox-hwtest-dns-udp"
block drop in log quick on $VIF from any to $HADDR label "abox-hwtest-host-other"

# forwarding: the internet yes, the special ranges no
block drop out log quick on $LAN_IF from $VNET to { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4, 240.0.0.0/4 } label "abox-hwtest-special"
pass out quick on $LAN_IF from $VNET to any label "abox-hwtest-egress"

# nothing coming in that the build VM did not ask for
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

pf_rules_in_network() {
    cat > "$STATE/pf/rules-in" <<EOF
# C3: the same, Network mode: the home network only

pass in quick on lo0 label "abox-hwtest-local"
pass in quick inet from $LAN_NET to any port { $PF_IN_PORTS } label "abox-hwtest-in-home"
block return-rst in log quick proto tcp from any to any port { $PF_IN_PORTS } label "abox-hwtest-in-reject"
EOF
}

listen_start() {    # listen_start <address> <port> <tcp|udp>
    local addr=$1 port=$2 proto=$3 log=$STATE/listen-$2-$3.log
    if [ "$proto" = tcp ]; then
        python3 - "$addr" "$port" > "$log" 2>&1 <<'PY' &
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
        python3 - "$addr" "$port" > "$log" 2>&1 <<'PY' &
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind((sys.argv[1], int(sys.argv[2])))
print("listening", flush=True)
while True:
    data, peer = s.recvfrom(4096)
    s.sendto(b"agentbox hardware test\n", peer)
PY
    fi
    LISTENER_PIDS="$LISTENER_PIDS $!"
    wait_for "the listener on $addr:$port/$proto" 10 grep -q listening "$log"
}

probe_via() {    # probe_via <what> <pass|refused|timeout> <address> <port>: routed via the Host
    local what=$1 want=$2 addr=$3 port=$4
    vm_exec "$VM1_PORT" "sudo ip route add $addr/32 via $HADDR 2>/dev/null; true" >> "$LOG_FILE" 2>&1
    probe_vm "$what" "$want" "python3 /home/agent/probe.py tcp $addr $port"
    vm_exec "$VM1_PORT" "sudo ip route del $addr/32 2>/dev/null; true" >> "$LOG_FILE" 2>&1
}

vm_ping_via() {    # vm_ping_via <address>: pinged through the Host on the vmnet network
    local addr=$1 rc
    vm_exec "$VM1_PORT" "sudo ip route add $addr via $HADDR 2>/dev/null; true" >> "$LOG_FILE" 2>&1
    vm_run "$VM1_PORT" "ping -c 2 -W 2 $addr"
    rc=$?
    vm_exec "$VM1_PORT" "sudo ip route del $addr 2>/dev/null; true" >> "$LOG_FILE" 2>&1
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
    local before after delta probes=0
    question C1 "pf holds what nft_rules holds for a VM network: only UDP 67, and on the Host's address 53 (UDP, TCP), 443, 9100, 9101; other ports refused at once; nothing to the LAN, the internet or another VM; IPv4 and IPv6; from inside the VM"
    if ! need_vm1; then return; fi
    if [ "$HAVE_VMNET" = 0 ]; then
        bad "no vmnet interface: pf sees none of a VM's traffic"
        return
    fi
    pf_save
    pf_enable
    listen_start "$HADDR" 443 tcp
    listen_start "$HADDR" 9100 tcp
    listen_start "$HADDR" 9101 tcp
    listen_start "$HADDR" 9999 tcp
    listen_start "$HADDR" 9999 udp
    listen_start 0.0.0.0 9998 tcp
    pf_rules_vm
    pf_load "$STATE/pf/rules-vm" || { pf_restore; return; }
    before=$(pf_blocked)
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
    probe_via "the Host's LAN address $LAN_ADDR (a listener)" timeout "$LAN_ADDR" 9998; probes=$((probes + 1))
    if [ -n "$LAN_GATEWAY" ]; then
        probe_via "the LAN's gateway $LAN_GATEWAY" timeout "$LAN_GATEWAY" 443; probes=$((probes + 1))
    fi
    probe_via "an internet address (1.1.1.1:443)" timeout 1.1.1.1 443; probes=$((probes + 1))
    if [ "$HAVE_VM2" = 1 ] && [ -n "$VM2ADDR" ]; then
        probe_vm "another VM ($VM2ADDR:22)" timeout "python3 /home/agent/probe.py tcp $VM2ADDR 22"; probes=$((probes + 1))
    fi
    expect_pf_packets abox-hwtest-reject-tcp "an unallowed TCP port on the Host was rejected"
    expect_pf_packets abox-hwtest-reject-udp "an unallowed UDP port on the Host was rejected"
    expect_pf_packets abox-hwtest-drop "the LAN and the internet were dropped"
    vm_run "$VM1_PORT" "ping -6 -c 3 -W 2 ff02::1%$VMIF 2>&1 || ping6 -c 3 ff02::1 2>&1"
    expect_pf_packets abox-hwtest-v6 "IPv6 from the VM is dropped"
    after=$(pf_blocked)
    delta=$((after - before))
    if [ "$delta" -ge "$probes" ]; then
        ok "pf dropped the $probes probe(s) it should ($delta packets blocked)"
    else
        bad "pf blocked $delta packets, fewer than the $probes probes: some VM traffic does not cross pf"
    fi
    pf_restore
}

check_firewall_build() {
    local out rc
    question C2 "a build VM's network: the internet, but on the Host only DHCP and DNS; nothing over IPv6, to the special ranges, or coming in that it did not ask for"
    if ! need_vm1; then return; fi
    if [ "$HAVE_VMNET" = 0 ]; then
        bad "no vmnet interface"
        return
    fi
    pf_save
    pf_enable
    pf_rules_build
    pf_load "$STATE/pf/rules-build" || { pf_restore; return; }
    sudo sysctl -w net.inet.ip.forwarding=1 >/dev/null 2>&1 || :
    probe_vm "DNS to the Host" pass "python3 /home/agent/probe.py dns $HADDR hwtest.example A"
    expect_pf_packets abox-hwtest-dns-udp "DNS to the Host is let through"
    probe_vm "another port on the Host (9999, a listener)" timeout "python3 /home/agent/probe.py tcp $HADDR 9999"
    vm_run "$VM1_PORT" "sudo ip route add 1.1.1.1/32 via $HADDR dev $VMIF 2>/dev/null || sudo ip route add 1.1.1.1 via $HADDR 2>/dev/null; python3 /home/agent/probe.py tcp 1.1.1.1 443; sudo ip route del 1.1.1.1 2>/dev/null; true"
    expect_pf_packets abox-hwtest-egress "the internet is forwarded from the build VM"
    vm_run "$VM1_PORT" "sudo ip route add 10.99.0.0/16 via $HADDR 2>/dev/null; python3 /home/agent/probe.py tcp 10.99.0.1 443; sudo ip route del 10.99.0.0/16 2>/dev/null; true"
    expect_pf_packets abox-hwtest-special "a special-purpose range is dropped on the way out"
    probe_host "an unsolicited connection to the build VM (from the Host)" timeout "$VMADDR" 22
    expect_pf_packets abox-hwtest-inbound "the unsolicited connection to the VM met the inbound block"
    vm_run "$VM1_PORT" "ping -6 -c 3 -W 2 ff02::1%$VMIF 2>&1 || ping6 -c 3 ff02::1 2>&1"
    expect_pf_packets abox-hwtest-v6 "IPv6 from the build VM is dropped"
    pf_restore
}

check_firewall_inbound() {
    local p addr6 out
    question C3 "the inbound ports (Orca, SSH, Control Room) are reachable only where the Host setup allows: the Mac itself in Local-only, the home network in Network mode, everything else rejected, IPv4 and IPv6"
    if [ "$HAVE_VMNET" = 0 ]; then
        bad "no vmnet interface"
        return
    fi
    pf_save
    pf_enable
    for p in $PF_IN_PORTS; do listen_start 0.0.0.0 "$p" tcp; done
    pf_rules_in_local
    pf_load "$STATE/pf/rules-in" || { pf_restore; return; }
    probe_host "Local-only, from the Mac on loopback" pass 127.0.0.1 2443
    note "a connection from the Mac to its own LAN address may go over lo0, as on Fedora: it is recorded, not asserted"
    capture out python3 "$STATE/bin/probe.py" tcp "$LAN_ADDR" 2443
    note "from the Mac to $LAN_ADDR:2443 in Local-only: $out"
    if [ "$HAVE_VM1" = 1 ]; then
        probe_vm "Local-only, from the VM to the Host" refused "python3 /home/agent/probe.py tcp $HADDR 2443"
    fi
    pf_rules_in_network
    pf_load "$STATE/pf/rules-in" || { pf_restore; return; }
    capture out python3 "$STATE/bin/probe.py" tcp "$LAN_ADDR" 2443
    note "from the Mac to $LAN_ADDR:2443 in Network mode (source in the home network): $out"
    if [ "$HAVE_VM1" = 1 ]; then
        probe_vm "Network mode, from the VM (not the home network)" refused "python3 /home/agent/probe.py tcp $HADDR 2443"
    fi
    manual "reach 2443 from another machine on the home network (nc -v $LAN_ADDR 2443): it must connect in Network mode only"
    addr6=$(ifconfig "$LAN_IF" 2>/dev/null | awk '/inet6 [0-9a-f]/ && $2 !~ /^fe80/ {print $2; exit}')
    listen_start ::1 2443 tcp
    if [ -n "$addr6" ]; then
        listen_start "$addr6" 2443 tcp
        probe_host "Network mode, over IPv6 to $addr6" refused "$addr6" 2443
    else
        note "no IPv6 address on $LAN_IF: the IPv6 part is checked only on loopback"
    fi
    probe_host "loopback over IPv6" pass ::1 2443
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
    local before after pings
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
    sudo tcpdump -n -i "$VIF" -c 20 icmp -w "$STATE/pf/vm2vm.pcap" > "$STATE/pf/tcpdump.log" 2>&1 &
    TDUMP_PID=$!
    sleep 2
    vm_run "$VM1_PORT" "ping -c 4 -W 2 -I $VMADDR $VM2ADDR" || :
    sleep 2
    kill -TERM "$TDUMP_PID" 2>/dev/null || :
    sleep 1
    after=$(pf_blocked)
    pings=$(tcpdump -nr "$STATE/pf/vm2vm.pcap" 2>/dev/null | wc -l | tr -d ' ')
    if [ "$pings" -gt 0 ] && [ $((after - before)) -eq 0 ]; then
        answered "VM-to-VM traffic ($pings packets on $VIF) passes pf without a counter: vmnet switches it itself, pf does not see it"
    elif [ $((after - before)) -gt 0 ]; then
        answered "pf saw and dropped the VM-to-VM traffic ($((after - before)) packets blocked)"
    else
        answered "no ICMP crossed $VIF between the VMs ($pings packets): inconclusive"
    fi
    pf_restore
}

stop_listeners() {
    [ -n "$LISTENER_PIDS" ] || return 0
    kill $LISTENER_PIDS 2>/dev/null || :
    LISTENER_PIDS=
}

# --- question D: services --------------------------------------------------------------------

launchd_write() {    # launchd_write <label> <the plist's text on stdin>
    local label=$1 file=/Library/LaunchDaemons/$1.plist
    sudo tee "$file" > /dev/null
    sudo chown root:wheel "$file"
    sudo chmod 644 "$file"
    if sudo launchctl bootstrap system "$file" 2>> "$LOG_FILE"; then
        # the labels outlive the process across the reboot: a file, not a variable
        printf '%s\n' "$label" >> "$STATE/launchd/labels"
        note "loaded $label"
        return 0
    fi
    bad "launchd did not load $label"
    return 1
}

launchd_cleanup() {
    local label labels=$STATE/launchd/labels
    [ "$LAUNCHD_KEEP" = 0 ] || return 0
    [ -f "$labels" ] || return 0
    while read -r label; do
        [ -n "$label" ] || continue
        sudo launchctl bootout "system/$label" 2>/dev/null || :
        sudo rm -f "/Library/LaunchDaemons/$label.plist"
    done < "$labels"
    : > "$labels"
    if id "$LAUNCHD_USER" >/dev/null 2>&1; then
        sudo sysadminctl -deleteUser "$LAUNCHD_USER" 2>/dev/null || :
    fi
}

check_launchd() {
    local record=$STATE/launchd/socket.record out rc
    question D1 "launchd hands a listening socket on one address and port 443 to a Python program as a user of its own (one instance per VM), and starts one process per connection (9100, 9101, Accept=yes)"
    if [ "$HAVE_VMNET" = 0 ]; then
        bad "no vmnet interface to listen on"
        return
    fi
    if ! id "$LAUNCHD_USER" >/dev/null 2>&1; then
        run sudo sysadminctl -addUser "$LAUNCHD_USER" -fullName "Agent Box hardware test" -shell /usr/bin/false -home /var/empty
    fi
    : > "$record"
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
    out=$(cat "$record")
    rc=$(printf '%s\n' "$out" | grep -c 'pid=')
    if [ "$rc" -ge 2 ] && [ "$(printf '%s\n' "$out" | awk '{print $1}' | sort -u | wc -l | tr -d ' ')" -ge 2 ]; then
        ok "two connections started two processes with different pids (Accept=yes)"
    else
        bad "two connections did not start two processes: $out"
    fi
    answered "launchd does this with Sockets + KeepAlive and inetdCompatibility Wait=false, one plist per VM address and port"
}

calendar_schedule() {    # calendar_schedule <label> <due epoch> <output file>
    local label=$1 due=$2 outfile=$3 hour minute
    hour=$(date -r "$due" +%H)
    minute=$(date -r "$due" +%M)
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

check_sleep() {
    local due wake file=$STATE/launchd/calendar-sleep.out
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
    expect_pf_packets abox-hwtest-local "the local connection met the pass rule"
    question D2 "a launchd calendar job that was due while the Mac was asleep runs once after the wake"
    due=$(( $(date +%s) + 60 ))
    calendar_schedule com.agentbox.hwtest.sleep "$due" "$file"
    wake=$(date -v+${SLEEP_SECONDS}S '+%m/%d/%y %H:%M:%S')
    sudo pmset schedule wake "$wake" >> "$LOG_FILE" 2>&1 || bad "pmset cannot schedule the wake"
    say ""
    say "the Mac sleeps for about $((SLEEP_SECONDS / 60)) minutes now; it wakes by itself at $wake"
    say "the SSH session waits through it"
    sudo pmset sleepnow >> "$LOG_FILE" 2>&1 || bad "pmset sleepnow failed"
    note "== woke at $(ts)"
    if [ -f "$file" ]; then
        ok "the launchd calendar job due during the sleep ran after the wake: $(cat "$file")"
    else
        bad "the launchd calendar job due during the sleep did not run after the wake"
    fi
    question C4 "do the rules survive a reboot, sleep and wake, and macOS changing its own pf rules"
    run sudo pfctl -s info
    run sudo pfctl -a "$PF_ANCHOR" -sr
    if sudo pfctl -a "$PF_ANCHOR" -sr 2>/dev/null | grep -q .; then
        answered "the anchor's rules are still loaded after the sleep and wake"
    else
        answered "the anchor's rules are gone after the sleep and wake"
    fi
    sudo pmset schedule cancel wake "$wake" >/dev/null 2>&1 || :
    pf_restore
}

check_hardening() {
    local out rc
    question D3 "what replaces NoNewPrivileges, ProtectSystem, RestrictAddressFamilies and the other hardening of the generated units"
    if ! have sandbox-exec; then
        answered "sandbox-exec is gone on this macOS: a Sandbox profile cannot be demonstrated"
        return
    fi
    logcmd sandbox-exec -f "$STATE/bin/deny-network.sb" python3 "$STATE/bin/probe.py" tcp 1.1.1.1 443
    out=$(sandbox-exec -f "$STATE/bin/deny-network.sb" python3 "$STATE/bin/probe.py" tcp 1.1.1.1 443 2>&1)
    rc=$?
    note "under the sandbox profile (deny network*): $out (exit $rc)"
    if [ $rc != 0 ]; then
        ok "a Sandbox profile can deny the network (the demonstration above)"
    else
        bad "the sandbox profile did not deny the network"
    fi
    answered "launchd has no direct equivalents: the Sandbox key (a seatbelt profile) can deny file writes and network families, as shown; UserName/GroupName, Umask, HardResourceLimits and Nice exist; there is no NoNewPrivileges (a hardened runtime binary gets it), no ProtectSystem or PrivateTmp (the Sandbox profile), no RestrictAddressFamilies (the Sandbox profile)"
    manual "the owner decides the hardening per unit; man launchd.plist lists the keys, and man sandbox-exec the profile language"
}

# --- question E: the numbers -----------------------------------------------------------------

start_proxy() {    # start_proxy <address> <port> <variable of the pid>
    python3 "$STATE/bin/forward.py" "$1" "$2" download.fedoraproject.org 443 > "$STATE/forward-$2.log" 2>&1 &
    printf -v "$3" '%s' "$!"
    wait_for "the forwarder on $1:$2" 10 grep -q forwarding "$STATE/forward-$2.log"
}

check_numbers() {
    local url path arch out
    question E1 "the throughput of a download in the VM through the Host's proxy, and the same with one Linux VM in between"
    if ! need_vm1; then return; fi
    [ "$HAVE_IMAGE" = 1 ] || { skipped "no checked Fedora image to download from"; return; }
    arch=$(arch_name)
    path=/pub/fedora/linux/releases/$FEDORA_RELEASE/Cloud/$arch/images/$IMAGE_NAME
    url=https://download.fedoraproject.org$path
    start_proxy 127.0.0.1 "$PROXY_PORT" PROXY_PID
    note "the forwarder on the Host stands in for Agent Box's proxy: the same TCP path through one process on the Host, without the SNI policy"
    note "download of $DOWNLOAD_BYTES bytes from $url"
    capture out python3 "$STATE/bin/probe.py" download "$url" "$DOWNLOAD_BYTES"
    note "the Mac, direct: $out"
    capture out python3 "$STATE/bin/probe.py" download "https://download.fedoraproject.org:$PROXY_PORT$path" "$DOWNLOAD_BYTES" 127.0.0.1
    note "the Mac, through the Host's forwarder: $out"
    vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py download $url $DOWNLOAD_BYTES"
    note "the VM, direct: $out"
    vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py download https://download.fedoraproject.org:$PROXY_PORT$path $DOWNLOAD_BYTES 10.0.2.2"
    note "the VM, through the Host's forwarder: $out"
    if [ "$HAVE_VM2" = 1 ] && [ -n "$VM2ADDR" ]; then
        vm_run "$VM2_PORT" "nohup python3 /home/agent/forward.py $VM2ADDR $PROXY2_PORT download.fedoraproject.org 443 > /home/agent/forward.log 2>&1 & sleep 2; cat /home/agent/forward.log"
        vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py download https://download.fedoraproject.org:$PROXY2_PORT$path $DOWNLOAD_BYTES $VM2ADDR"
        note "the VM, through one Linux VM in between (the forwarder in VM2): $out"
    else
        note "no VM2: the download with one Linux VM in between was not measured"
    fi
    answered "the numbers are above, one line each: the Mac direct, the Mac through the Host's forwarder, the VM direct, the VM through the Host's forwarder, and the VM through one Linux VM (see logs/E1.log)"
}

check_disk() {
    local out
    question E2 "disk throughput in the VM"
    if ! need_vm1; then return; fi
    capture out python3 "$STATE/bin/probe.py" disk "$STATE" 512
    note "the Mac's disk: $out"
    vm_capture out "$VM1_PORT" "python3 /home/agent/probe.py disk /home/agent 512"
    note "the VM's System disk: $out"
    answered "the numbers are above (write with fsync, then read, 512 MiB)"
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

prepare_reboot() {
    local due
    question C4 "do the rules survive a reboot, sleep and wake, and macOS changing its own pf rules"
    if [ "$NO_REBOOT" = 1 ]; then
        skipped "the reboot and the checks after it (--no-reboot)"
        phase_set done
        finish
    fi
    # another pf change: reloading /etc/pf.conf as another tool does
    pf_save
    pf_enable
    pf_rules_in_local
    if pf_load "$STATE/pf/rules-in"; then
        sudo pfctl -f /etc/pf.conf >/dev/null 2>&1 || :
        if sudo pfctl -a "$PF_ANCHOR" -sr 2>/dev/null | grep -q .; then
            answered "the anchor survives another tool loading /etc/pf.conf"
        else
            answered "another tool loading /etc/pf.conf flushes the anchor: Agent Box's anchor must be referenced in pf.conf"
        fi
    else
        note "the anchor could not be loaded, so the other-pf-change check did not run"
    fi
    if sudo launchctl list 2>/dev/null | grep -q com.apple.InternetSharing; then
        answered "Internet Sharing is running, with its own pf anchor: $(sudo pfctl -a com.apple.internet-sharing -sr 2>&1 | head -3 | tr '\n' ' ')"
    else
        answered "Internet Sharing does not run (so its pf anchor is not a factor on this Mac)"
    fi
    pf_restore
    due=$(( $(date +%s) + 360 ))
    calendar_schedule com.agentbox.hwtest.reboot "$due" "$STATE/launchd/calendar-reboot.out"
    printf '%s\n' "$due" > "$STATE/calendar-reboot-due"
    LAUNCHD_KEEP=1
    phase_set after-reboot
    say ""
    say "== the first part is done; the record is $LOG_DIR"
    say "== reboot the Mac now:   sudo shutdown -r now"
    say "== then continue with:   $0 --resume --state $STATE"
    exit 0
}

run_after_reboot() {
    local due p
    trap on_exit EXIT
    trap 'on_signal 130' INT
    trap 'on_signal 143' TERM
    facts_after_boot
    question C4 "do the rules survive a reboot, sleep and wake, and macOS changing its own pf rules"
    if sudo pfctl -a "$PF_ANCHOR" -sr 2>/dev/null | grep -q .; then
        answered "the anchor is still loaded after the reboot"
    else
        answered "the anchor is gone after the reboot: pf rules do not survive a reboot"
    fi
    if [ -f "$STATE/calendar-reboot-due" ]; then
        question D2 "a launchd calendar job that was due while the Mac was off runs once after the boot"
        due=$(cat "$STATE/calendar-reboot-due")
        if [ -f "$STATE/launchd/calendar-reboot.out" ]; then
            ok "the launchd calendar job due during the reboot ran after it: $(cat "$STATE/launchd/calendar-reboot.out")"
        else
            bad "the launchd calendar job due at $due did not run after the reboot (no output file)"
        fi
        rm -f "$STATE/calendar-reboot-due"
        question C4 "do the rules survive a reboot, sleep and wake, and macOS changing its own pf rules"
    fi
    # that the rules still work when loaded again
    pf_save
    pf_enable
    pf_rules_in_local
    pf_load "$STATE/pf/rules-in" || { pf_restore; }
    for p in $PF_IN_PORTS; do listen_start 0.0.0.0 "$p" tcp; done
    probe_host "a local connection after the reboot, the rules loaded again" pass 127.0.0.1 2443
    pf_restore
    check_sleep
    launchd_cleanup
    phase_set done
    finish
}

# --- main ------------------------------------------------------------------------------------

fresh_run() {
    if ! prereqs; then
        say "hardware-test: a prerequisite is missing (above): nothing was changed"
        exit 2
    fi
    state_new
    trap on_exit EXIT
    trap 'on_signal 130' INT
    trap 'on_signal 143' TERM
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
            LAN_NET=$(python3 - "$LAN_ADDR" "$(ifconfig "$LAN_IF" | awk '/inet /{print $4; exit}')" <<'PY'
import ipaddress, sys
a, m = sys.argv[1], sys.argv[2]
m = int(m, 16) if m.startswith("0x") else int(ipaddress.IPv4Address(m))
print(ipaddress.IPv4Network((int(ipaddress.IPv4Address(a)), m), strict=False))
PY
)
        fi
    fi
    if [ "$RESUME" = 1 ]; then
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
