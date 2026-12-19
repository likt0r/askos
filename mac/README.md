# The hardware test on a Mac

`hardware-test.sh` answers the questions of
[#303](https://github.com/likt0r/askos/issues/303) on a real Mac, Apple silicon or
Intel, and records every command with its output. It is the first deliverable of the Mac Host
work: it runs before any code for a Mac Host exists, and its results decide the tickets of
#302. It changes nothing in the Agent Box package and installs nothing of Agent Box.

It lives in `mac/` because that is the Mac Host's place in the repository, next to where
its packaging will live, as `deb/` holds Ubuntu's packaging and its whole-Host test
(`deb/host-test.sh`); `hardware-test.sh` is the name of what it is, the issue's own example.

## Running it

On the rented Mac, over SSH, under `screen` (it comes with macOS; tmux does not), so a
dropped session does not end the run:

```
git clone https://github.com/likt0r/askos ~/askos
screen -S hwtest ~/askos/mac/hardware-test.sh
```

If the SSH session drops, log in again and `screen -r hwtest`. Without screen a dropped
session ends the run (it puts pf back and stops its VMs on the hang-up, but the remaining
checks are lost).

It runs as a normal admin user and asks for the sudo password at the start of each part; a
background `sudo -n -v` keeps it valid through the part, so a sudoers setting with
`timestamp_timeout=0` is refused at the start. While it runs, `caffeinate -i` keeps the Mac
from idle sleep (stopped for the sleep check).

The first part ends by rebooting the Mac itself, about a minute after it says so: the
calendar job of D2 is due within that reboot, and a LaunchDaemon it installed loads the test
pf anchors at boot, as Agent Box would (pf forgets its rules at a reboot). It prints the
resume command with the script's absolute path; when the Mac is back, log in and run it:

```
screen -S hwtest ~/askos/mac/hardware-test.sh --resume --state ~/agentbox-mac-hardware-test
```

With FileVault on, a Mac waits for its password at the console after a reboot and SSH does
not come back, so the script refuses to start then unless given `--no-reboot` (which leaves
out the reboot, the sleep and their checks).

The second part puts the Mac to sleep for about three minutes, with a wake it schedules
itself; `pmset sleepnow` returns at once, so the run watches the wall clock for the jump of
the sleep and only then checks what ran. A whole run is roughly 1.5 to 2 hours (several
Fedora boots, the downloads and the checks).

If the first part ended and `--resume` is never run (the Mac did not come back, or the rent
ran out), the test LaunchDaemons (`/Library/LaunchDaemons/com.agentbox.hwtest.*.plist`) and
the test user `agentbox-hwtest` are still there. `~/askos/mac/hardware-test.sh --cleanup
--state ~/agentbox-mac-hardware-test` removes them, flushes the test's pf anchors, gives
back the pf enable token it left (or disables pf if it was off before the run), cancels a
wake it scheduled, sets IPv4 forwarding back and stops what is left of its VMs; by hand it
is `sudo launchctl bootout system/<label>` and `sudo rm` for each plist, and `sudo
sysadminctl -deleteUser agentbox-hwtest -keepHome` (its home is `/var/empty`, which
`sysadminctl` would delete without `-keepHome`).

Options: `--state DIR` (default `~/agentbox-mac-hardware-test`), `--resume`, `--cleanup`,
`--no-reboot`, `--no-sleep`, `--memory-mib N`, `--help`.

## What it needs

- macOS on Apple silicon (M1 or later) or Intel, with Hypervisor.framework
  (`sysctl kern.hv_support` is 1).
- An admin user with sudo, a terminal over SSH.
- [Homebrew](https://brew.sh), and the Xcode command line tools (`xcode-select --install`,
  for `python3`, `ssh`, `scp`, `ssh-keygen`).
- About 25 GiB free, and an internet connection (the Fedora Cloud image is 0.6 GB, each VM
  disk 20 GiB sparse, and the throughput check downloads 100 MiB six times, all from the one
  mirror Fedora's redirect names).
- Nothing else: the script installs `qemu`, `dnsmasq`, `gnupg` and `vfkit` with Homebrew
  itself, downloads the stock Fedora Cloud image of its architecture (aarch64 on Apple
  silicon, x86_64 on Intel) and checks it against Fedora's signed `CHECKSUM` file, with
  Fedora's primary key pinned by fingerprint in the script.

## The record

Everything is in `~/agentbox-mac-hardware-test` (or `--state`), and the logs are in its
`logs/` directory: one file per question (`A1.log` through `F1.log`, named as the issue's
sections), plus `machine.log` for the machine facts, `setup.log` for the image, and
`summary.txt`, which lists every question with `PASS`, `FAIL`, `ANSWERED`, `MANUAL` or
`SKIPPED` and its log file. Copy the directory off the Mac (`scp -r`) and paste each
question's file into a comment of #303; the summary says which ones are answers rather than
pass/fail.

The script stops only for a missing prerequisite (no Homebrew, no HVF, no cached sudo). A
failed check is recorded and the next independent one runs; later checks that a failed
prerequisite blocks are listed as `SKIPPED` with the reason. A failure of the setup (a
Homebrew install) is a `setup` row of the summary. Its exit code is 1 when a check failed, 3
when checks were left out, 0 otherwise.

## Where it uses sudo

Only these, and each is put back (see below):

- `pfctl`: to save the Mac's pf state, load the test rules into the anchor
  `agentbox-hwtest` (and, for one check, `com.apple/agentbox-hwtest`), and restore the state
  (`/etc/pf.conf` is never edited: a temporary copy with the anchor references is loaded
  instead).
- `pmset`: to schedule the wake, to sleep, and to read and cancel the wake it scheduled.
- `launchctl` (with `sysadminctl`): the test LaunchDaemons (two socket jobs, two calendar
  jobs, and a boot job that loads the pf anchors) and the test user `agentbox-hwtest` (with
  a random password), removed afterwards.
- `shutdown -r now`: the reboot at the end of the first part.
- `qemu`: only when macOS's vmnet needs root (it is tried as the user first; Homebrew's
  QEMU lacks Apple's `com.apple.vm.networking` entitlement).
- `dnsmasq`, and test listeners on port 443: a port below 1024 on one address needs root on
  macOS (a listener is tried as the user first, and the log says which error it met).
- `sysctl` (during the build-VM firewall check): `net.inet.ip.forwarding`, saved and set back.
- `chmod` of the QMP sockets of a root QEMU, so the user's client can talk to it.
- `tcpdump` for the "traffic pf does not see" check.
- `sudo -u agentbox-hwtest`: to try whether another user reads a VM's disk (A6).

## What it changes and what it puts back

- **pf**: the state is saved first (`pfctl -s info`, rules, NAT, anchors), the test rules go
  only into the anchor `agentbox-hwtest`, and at the end (also on interrupt, `trap`) the
  anchor is flushed and `/etc/pf.conf` loaded again; if the script had to enable pf, it
  gives its enable token back (kept in the state directory, so `--cleanup` can too). Before
  the first VM is probed it turns IPv4 forwarding off if the Mac had it on, and sets it back
  at the end.
- **pmset**: the one wake the sleep check schedules is cancelled after it (and on interrupt).
- **launchd**: the test daemons are unloaded and their plists deleted, and the test user is
  deleted with `-keepHome` (its home is `/var/empty`), at the end (and on interrupt or
  hang-up, also before the reboot). Across the reboot they stay, for the
  second part; `--cleanup` removes them if it never runs.
- **VMs**: all test QEMU processes are stopped.
- **Kept**: the Homebrew packages it installed and the state directory. Delete them yourself
  if you want (`brew uninstall qemu dnsmasq gnupg vfkit`, `rm -rf ~/agentbox-mac-hardware-test`).

It touches only the Mac it runs on and changes no other machine. Its traffic beyond the Mac
is downloads from Fedora's mirrors and TLS handshakes with one public address (1.1.1.1);
a build VM's internet goes through pf's NAT (or vmnet-shared's), and a pf rule drops
anything with the VMs' private source address before it could reach the provider's LAN.
Its test listeners are bound to the VMs' network or loopback, or opened only while pf
rules guard them; the one on the Mac's LAN address (C1) has a pf rule refusing it on the LAN
interface. Every generated pf rules file is checked with `pfctl -n` before it is loaded.
