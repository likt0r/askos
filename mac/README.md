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

On the rented Mac, over SSH (use `tmux`, so a dropped session does not end it):

```
git clone https://github.com/likt0r/askos && cd askos
mac/hardware-test.sh
```

It runs as a normal admin user and asks for the sudo password once. After the first part
it prints when to reboot and how to continue:

```
sudo shutdown -r now
mac/hardware-test.sh --resume --state ~/agentbox-mac-hardware-test
```

The sleep/wake check puts the Mac to sleep for about two minutes; it schedules its own wake.
A whole run is roughly 1.5 to 2 hours (two Fedora boots, the downloads and the checks).

Options: `--state DIR` (default `~/agentbox-mac-hardware-test`), `--resume`,
`--no-reboot`, `--no-sleep`, `--memory-mib N`, `--help`.

## What it needs

- macOS on Apple silicon (M1 or later) or Intel, with Hypervisor.framework
  (`sysctl kern.hv_support` is 1).
- An admin user with sudo, a terminal over SSH.
- [Homebrew](https://brew.sh), and the Xcode command line tools (`xcode-select --install`,
  for `python3`, `ssh`, `scp`, `ssh-keygen`).
- About 25 GiB free, and an internet connection (the Fedora Cloud image is 0.6 GB, each VM
  disk 20 GiB sparse, and the throughput check downloads 100 MiB five times).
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

The script stops only for a missing prerequisite (no Homebrew, no HVF, no sudo). A failed
check is recorded and the next independent one runs; later checks that a failed prerequisite
blocks are listed as `SKIPPED` with the reason. Its exit code is 1 when a check failed, 3
when checks were left out, 0 otherwise.

## Where it uses sudo

Only these, and each is put back (see below):

- `pfctl`: to save the Mac's pf state, load the test rules into the anchor
  `agentbox-hwtest`, and restore the state (`/etc/pf.conf` is never edited: a temporary
  copy with the anchor reference is loaded instead).
- `pmset`: to schedule the wake, to sleep, and to read and cancel the scheduled events.
- `launchctl` (with `sysadminctl`): two test LaunchDaemons (a socket and a calendar job) and
  the test user `agentbox-hwtest`, removed afterwards.
- `qemu`: only when macOS's vmnet needs root (it is tried as the user first; Homebrew's
  QEMU lacks Apple's `com.apple.vm.networking` entitlement).
- `sysctl` (during the build-VM firewall check): `net.inet.ip.forwarding`, saved and set back.
- `chmod` of the QMP sockets of a root QEMU, so the user's client can talk to it.
- `tcpdump` for the "traffic pf does not see" check.

## What it changes and what it puts back

- **pf**: the state is saved first (`pfctl -s info`, rules, NAT, anchors), the test rules go
  only into the anchor `agentbox-hwtest`, and at the end (also on interrupt, `trap`) the
  anchor is flushed and `/etc/pf.conf` loaded again; if the script had to enable pf, it
  disables it again.
- **launchd**: the test daemons are unloaded and their plists deleted, and the test user is
  deleted, at the end (and on interrupt).
- **VMs**: all test QEMU processes are stopped.
- **Kept**: the Homebrew packages it installed and the state directory. Delete them yourself
  if you want (`brew uninstall qemu dnsmasq gnupg vfkit`, `rm -rf ~/agentbox-mac-hardware-test`).

It touches only the Mac it runs on: it starts no traffic elsewhere and changes no other
machine.
