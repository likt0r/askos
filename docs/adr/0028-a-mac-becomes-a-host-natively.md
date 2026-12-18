# A Mac becomes a Host natively: macOS's own services, no Linux service VM

Status: Accepted (#302), by the owner on 2026-12-17: the native way, which must also run on M1 and Intel Macs. Nothing is implemented. The hardware test (#303) can reopen it; the steps are tracked in #302.

## Context

Agent Box runs on a Fedora x86_64 Host only, and rests on Linux there: libvirt and KVM start the VMs, nftables and firewalld keep a VM's network to the Host's resolver, proxy and token service ([ADR 0014](0014-the-proxy-is-transparent.md)), systemd starts and hardens the services (the proxy and the token service socket-activated for each VM, as users of their own) and runs their timers, and journald keeps Activity in a namespace of its own ([ADR 0007](0007-activity-in-its-own-journald-namespace.md)). #192 collected the Fedora, x86_64 and libvirt assumptions in single places (`agentbox/hostfacts.py`, `agentbox/domain_args.py`, `agentbox/virsh.py`, `rpm/agentbox-package`). It left out anything for macOS and any abstraction of systemd or journald, which on a Mac were to run in a Linux VM.

The owner wants a Mac to be a Host. Three ways were put to the owner:

1. **Nested**: macOS starts one Linux VM; Agent Box runs unchanged in it and starts its VMs there with KVM.
2. **Siblings with a Linux service VM**: macOS starts every VM itself; the proxy, nftables, systemd and journald stay in one Linux VM that all VM traffic passes.
3. **Native**: macOS's own services do on a Mac what the Linux ones do on Fedora; no Linux service VM.

## Decision

The owner decided for the native way: macOS's own services instead of systemd, journald, nftables and firewalld, and libvirt. What the owner said, in substance: it must also run on M1 and Intel Macs; they want the native way; they expect that the seams built for it also give a better switch for Ubuntu Hosts later; and they asked what native gains in performance over the service VM.

On a Mac Host that means: launchd in place of systemd; pf in place of nftables and firewalld, if the hardware test (#303) shows that it can hold the rules; a log (open) in place of journald; a runner (open) in place of libvirt and KVM. No Linux VM runs all the time.

What follows from the decision is the plan the owner agreed to on the same day (the steps of #302); the hardware test can change its details:

- **The VMs stay Linux**, from the same Images: x86_64 on an Intel Mac, aarch64 on Apple silicon. **Builds stay in Linux build VMs** ([ADR 0025](0025-builds-run-in-a-throwaway-build-vm.md)): podman, bootc-image-builder and virtiofsd need Linux.
- **Four seams in the code**: starting and running a VM, the firewall, services with their timers and socket activation, Activity and logs. The Linux side of each stays as it is. This reverses #192, which left any abstraction of systemd or journald out.
- **Every promise a Mac Host keeps** (ARCHITECTURE.md, [docs/claims.md](../claims.md)) is defended there by tests of its own.

Open, to be answered by the hardware test (#303) before any code for a Mac Host:

- **The runner**: QEMU with Apple's hypervisor (HVF) driven directly, libvirt on macOS, or Apple's Virtualization.framework, which as far as known has no fw_cfg ([ADR 0016](0016-vm-variables-are-checked-on-the-host-and-passed-as-an-fw-cfg-file.md)) and no qcow2.
- **pf**: whether it filters the traffic of macOS's VM networks (vmnet) as reliably as nftables filters libvirt's bridges, across a reboot, sleep and macOS changing its own pf rules.
- **Hardening and confinement**: the generated units' `NoNewPrivileges`, `ProtectSystem`, `RestrictAddressFamilies` and the rest have no known equivalent in launchd. On Fedora libvirt confines each VM's QEMU process with SELinux (sVirt); a Mac has no SELinux, so what confines each VM's QEMU there, and what keeps one VM's QEMU from reading another VM's disks, is open.

Open beyond the hardware test, the owner's to decide or decided with the seam for it (#302):

- **Intel's end date**: as far as known, Intel Macs get no macOS after macOS 26; how long they are supported.
- **The oldest macOS version** a Mac Host supports.
- **The format of Activity and the logs** on a Mac.

## Considered Options

- **Nested**: not possible on M1, M2 and Intel Macs, which the owner wants supported. Apple allows nested virtualization only on an M3 or later chip with macOS 15 ([isNestedVirtualizationSupported](https://developer.apple.com/documentation/virtualization/vzgenericplatformconfiguration/isnestedvirtualizationsupported)).
- **Siblings with a Linux service VM**: not chosen by the owner. It would run on M1 and Intel Macs and keep one implementation of every security-relevant piece; the start of a VM, and the plumbing that sends every VM's traffic through the service VM, would be macOS's own.

The trade-offs put to the owner before they confirmed; considered, not the owner's reasons:

- **Performance**: native is expected to differ little from the service VM, because the VMs run directly under macOS's hypervisor in both; native saves one hop on the network path, the memory of a Linux VM that always runs, and the wait for it after boot. Nothing was measured; #303 measures it.
- **Two implementations** of every security-relevant piece, which must stay equal. The rule of a VM's network (from a VM only UDP 67, and on the Host's address on its network UDP and TCP 53 and TCP 443, 9100 and 9101; ADR 0014, [ADR 0023](0023-the-claude-token-stays-on-the-host.md)) exists once as nftables rules (`nft_rules` in `agentbox/generate.py`) and would exist again as pf rules with tests of their own. Every promise needs a defence per kind of Host. `systemd` or `systemctl` appear in 23 of the 75 modules of `agentbox/`, `journald` or `journalctl` in 18, `nft` or firewalld in 5.
- **Builds stay Linux**, and part of them still runs on the Host: with `build_vm` on, a Fedora Host still runs the pulls by digest, the version check's os-release check of a new fedora-bootc digest, the import of a build VM's image (skopeo) and the Safeguard check through `podman image mount` itself; on a Mac these would move into a VM or be replaced. The Setting `build_vm` could not be off on a Mac Host, since off runs `podman build` and bootc-image-builder on the Host (`agentbox/build_ways.py`). The Host's rewrite of a build VM's disk with `qemu-img` is confined with Linux's `unshare --net` and `setpriv` (`agentbox/disk_take.py`), as skopeo's import is with `unshare --net` (`agentbox/archive_import.py`); what would confine them on a Mac is unchecked.
- **A second architecture**: an Intel Mac is x86_64, as today's Images are; Apple silicon needs aarch64 Images, which nothing builds yet (`agentbox/hostfacts.py` names `x86_64`, `q35` and `acpi=on,apic=on` only). The plan (step 2 of #302) builds and tests them first on a Linux ARM Host, apart from macOS.
- **Test hardware**: GitHub's arm64 macOS runners are VMs and cannot start a hardware-accelerated VM ([GitHub-hosted runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners); Colima fails there with `HV_UNSUPPORTED`, [colima#970](https://github.com/abiosoft/colima/issues/970)), so CI can run the suite with the fake programs there, but no VM. Scaleway rents M1, M2 and M4 Mac minis by the hour with a 24-hour minimum, and no Intel Macs. Whether GitHub's Intel macOS runner can start a VM is reported, not verified.

## Consequences

- Nothing is built for a Mac Host until the hardware test says go; a no-go reopens this record.
- The security-relevant pieces would exist twice and drift apart unless tests hold both to the same promises.
- Intel Macs are a target whose end date is open, and they need test hardware of their own.
- Debian and Ubuntu Hosts are not part of this. The firewall seam, the Host's facts and the package logic of #200 would also serve them; they keep systemd, journald, nftables and libvirt.

  _Amended by [ADR 0031](0031-ubuntu-26-04-becomes-a-host-before-the-mac.md) (2026-12-18, #311):_ an Ubuntu 26.04 LTS Host is decided, and comes before the Mac Host. It uses the command helper of ADR 0029 and the firewall Adapter of ADR 0030, and keeps the Linux side of every seam. Debian stays out. Not built; the steps are tracked in #311.
