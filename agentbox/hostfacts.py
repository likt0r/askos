"""The facts of the Host that are not file locations (those are in paths.py): its architecture,
the machine a VM gets, the user and group QEMU runs as, the Host's package manager and its
reboot check, per distribution. A leaf: it imports nothing from the package and reads no file;
the caller passes the distribution ID it read (paths.DISTRIBUTION), and of() gives that Host's
facts. Ubuntu's for ID=ubuntu, Fedora's for every other value.

A Build asks the system it runs on for the architecture itself (vm/Containerfile, rpm -E
%_arch; vm/build/orca-release, platform.machine()), which is the Host's: a build VM has the
Host's CPU.
"""

ARCH = "x86_64"             # the Host's architecture as libvirt, Fedora and rpm (%_arch) name it
MACHINE = "q35"             # virt-install --machine of a VM and a build VM
FEATURES = "acpi=on,apic=on"    # virt-install --features of a VM and a build VM

# qemu_user: the user libvirt runs QEMU as, which owns a VM's disks and reads its fw_cfg files.
# qemu_group: the group libvirt runs QEMU with (qemu.conf's `group`) and its dynamic ownership
# gives the disks: kvm on Ubuntu, where the user's primary group is libvirt-qemu and people join
# kvm for /dev/kvm, so not for the files below.
# qemu_files_group: the group that reads QEMU's files (fw_cfg files, the SSH host key, a build
# VM's run directory and virtiofsd's socket); it must have no member but QEMU's user.
# reboot_check: the command that compares installed packages with the boot, None where the Host
# keeps the marker file instead (paths.REBOOT_REQUIRED, read by watch).
FEDORA = {"qemu_user": "qemu", "qemu_group": "qemu", "qemu_files_group": "qemu",
          "install": "dnf install",
          "reboot_check": ("dnf", "-q", "--disablerepo=*", "needs-restarting")}
UBUNTU = {"qemu_user": "libvirt-qemu", "qemu_group": "kvm", "qemu_files_group": "agentbox-qemu",
          "install": "apt install",
          "reboot_check": None}


def of(distribution):
    """This distribution's facts: Ubuntu's for ID=ubuntu, Fedora's for anything else."""
    return UBUNTU if distribution == "ubuntu" else FEDORA
