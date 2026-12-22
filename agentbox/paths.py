"""Where agentbox finds its files and programs: the one place that names them.

Host paths: AGENTBOX_ROOT moves every Host path under a test directory, so the CLI can
run as a normal user against fake state (the test seam of ADR 0006). External programs
(virsh, qemu-img, journalctl, ss, curl) are looked up on PATH.

The distribution comes from /etc/os-release, read once through host(): DISTRIBUTION is its
ID (Ubuntu's facts for ID=ubuntu, Fedora's for anything else, hostfacts.of). Paths that
differ between the two are chosen here from it.

Files of Agent Box (ARCHITECTURE.md, "Where the files live"): what a Release installs
lies under the prefix /usr, where the RPM puts it (ADR 0009):

  bin/agentbox                    CLI starter (python3 -I)      CLI
  lib/agentbox/agentbox/          this package
  lib/agentbox/VERSION            the Release                   VERSION
  libexec/agentbox-proxy          services and helpers          PROXY
  libexec/agentbox-suspicious                                   SUSPICIOUS
  libexec/agentbox-feeds                                        FEEDS_PROGRAM
  libexec/agentbox-gh-tokend                                    TOKEND
  libexec/agentbox-claude-route                                 CLAUDE_ROUTE
  libexec/agentbox-web                                          WEB_BACKEND
  libexec/agentbox-command        the command helper            COMMAND_HELPER
  libexec/agentbox-readings       (loaded by agentbox-web)
  libexec/agentbox-package        run by the RPM's scriptlets   PACKAGE_SCRIPT
  share/agentbox/web/ui/          the Control Room UI           WEB_UI
  share/agentbox/vm/              Containerfile and guest files  VM_SOURCE
                                  (vm/..., github-app/..., the Base image's build context)
  share/agentbox/lists/           lists a new Host starts with   SEED_LISTS

A checkout names the same files, not its own, and, outside tests, changes nothing on a
Host (cli.py). Paths named for others (units, the command helper's socket and the CLI it
runs) are the Host's even in tests; files agentbox opens or runs itself are under
AGENTBOX_ROOT in tests, like the Host paths. The programs in libexec that load one
another look next to themselves and need nothing from here; only the starters
(bin/agentbox, agentbox-web) find this package on their own.
"""
import os

ROOT = os.environ.get("AGENTBOX_ROOT", "")


def host(path):
    return ROOT + path if ROOT else path


def _os_release(path):
    """The KEY=VALUE lines of an os-release file, values unquoted; {} when it cannot be read."""
    values = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, _, value = line.partition("=")
                values[name.strip()] = value.strip().strip("'\"")
    except OSError:
        pass
    return values


_OS_RELEASE = _os_release(host("/etc/os-release"))
# the distribution this Host runs (os-release ID) and its version: Ubuntu's facts for
# ID=ubuntu, Fedora's for anything else (hostfacts.of)
DISTRIBUTION = _OS_RELEASE.get("ID") or "fedora"
VERSION_ID = _OS_RELEASE.get("VERSION_ID", "")


CODE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))    # the directory this package is in
VERSION = os.path.join(CODE, "VERSION")      # the Release (agentbox version, the Control Room)
PREFIX = "/usr"
# A checkout is not installed: the files it names (in units, for the command helper) need not exist on
# this Host, so its CLI changes nothing there (cli.py), except under AGENTBOX_ROOT.
INSTALLED = os.path.realpath(CODE) == os.path.realpath(host(PREFIX + "/lib/agentbox"))
CLI = PREFIX + "/bin/agentbox"
LIBEXEC = PREFIX + "/libexec"
SHARE = PREFIX + "/share/agentbox"
# named in units (agentbox regenerate)
PROXY = LIBEXEC + "/agentbox-proxy"
TOKEND = LIBEXEC + "/agentbox-gh-tokend"
CLAUDE_ROUTE = LIBEXEC + "/agentbox-claude-route"
FEEDS_PROGRAM = LIBEXEC + "/agentbox-feeds"
# the Host's virtiofsd (not on PATH), which systemd-run starts for a build VM (build_vm_run.py):
# /usr/libexec/virtiofsd is where both Fedora and Ubuntu's virtiofsd package put it
VIRTIOFSD = LIBEXEC + "/virtiofsd"
# run or read by agentbox and the Control Room
SUSPICIOUS = host(LIBEXEC + "/agentbox-suspicious")
WEB_BACKEND = host(LIBEXEC + "/agentbox-web")
# the command helper (command_helper.py), its unit's program
COMMAND_HELPER = LIBEXEC + "/agentbox-command"
# what the RPM's scriptlets do beyond rpm's macros (rpm/agentbox-package); agentbox never runs it
PACKAGE_SCRIPT = LIBEXEC + "/agentbox-package"
WEB_UI = host(SHARE + "/web/ui")
VM_SOURCE = host(SHARE + "/vm")              # Builds from the installed Release (ADR 0010, #96)
SEED_LISTS = host(SHARE + "/lists")

CONF = host("/etc/agentbox")
REGISTRY = host("/etc/agentbox/vms")
WEB_CONF = host("/etc/agentbox/web")        # Control Room: certificate, key, password hash
# Sign-in links of the Control Room, each a file named by its token's hash (sign_in_links.py);
# the package's tmpfiles entry makes it at every boot (agentbox-web:libvirt, mode 1730)
SIGN_IN_LINKS = host("/run/agentbox-sign-in-links")
# The command helper's socket, through which the Control Room runs agentbox (ADR 0029), in a
# directory of root's that the package's tmpfiles entry makes; tests name their own (the
# helper's and the backend's seams)
COMMAND_SOCKET = "/run/agentbox-command/socket"
SYSTEMD = host("/etc/systemd/system")
STATE = host("/var/lib/agentbox")
VMS = host("/var/lib/agentbox/vms")
IMAGES = host("/var/lib/agentbox/images")    # Builds: <image>-<build>.qcow2, <image>.qcow2 the current one
BUILDS = host("/var/lib/agentbox/builds")    # a record per Build
ARCHIVE = host("/var/lib/agentbox/archive")      # Data disks of deleted VMs
FEEDS = host("/var/lib/agentbox/feeds")         # HaGeZi lists, written by agentbox-feeds
# root's only, on the state disk: the command helper's children's TMPDIR, and the files their
# output goes into while they change the Host (command_helper.py); neither goes with a restart
COMMAND_TMP = host("/var/lib/agentbox/command-tmp")
COMMAND_OUTPUT = host("/var/lib/agentbox/command-output")
TRANSFERS = host("/var/lib/agentbox/transfers")  # tar files of `agentbox import` while attached to a VM
BUILD_VM = host("/var/lib/agentbox/build-vm")    # the build VMs' image and disks (build_vm*.py)
# the Host's Fedora keys: fedora-gpg-keys on Fedora, and on Ubuntu the keys the .deb carries
# itself (ADR 0031), under the same file names
RPM_GPG = host("/usr/share/agentbox/fedora-keys" if DISTRIBUTION == "ubuntu" else "/etc/pki/rpm-gpg")
ORCA = host("/opt/Orca/resources/bin/orca-ide")  # installed by the owner, not part of a Release
# UID_MIN: the lowest uid of a person (agentbox setup, the owner user)
LOGIN_DEFS = host("/etc/login.defs")
# libvirt-guests.service: the VMs when the Host shuts down (agentbox setup writes it on Fedora)
LIBVIRT_GUESTS = host("/etc/sysconfig/libvirt-guests")
# on Ubuntu that settings file is this one, a dpkg conffile of the libvirt package, which Agent Box never edits
LIBVIRT_GUESTS_UBUNTU = host("/etc/default/libvirt-guests")
# whether the kernel's AppArmor module is enabled ("Y" or "N"): on Ubuntu libvirt confines each VM's QEMU with it
APPARMOR_ENABLED = host("/sys/module/apparmor/parameters/enabled")
# exists while SELinux is enabled (enforcing or permissive): on Fedora sVirt confines each VM's QEMU with it
SELINUX_ENFORCE = host("/sys/fs/selinux/enforce")
# selinuxfs's context file: the kernel refuses (EINVAL) a context written to it whose type the
# loaded policy lacks, as libselinux's security_check_context asks (open to every user)
SELINUX_CONTEXT = host("/sys/fs/selinux/context")
# SELINUXTYPE: the Host's policy type; the package installs its module into targeted only
SELINUX_CONFIG = host("/etc/selinux/config")
# Ubuntu's reboot check: this file exists while a reboot is needed, and its .pkgs names the packages
REBOOT_REQUIRED = host("/var/run/reboot-required")


# the extended attribute that holds a file's SELinux label; tests name one a fake restorecon
# can write without root (only read when AGENTBOX_ROOT is set, as tunable)
SELINUX_XATTR = (os.environ.get("AGENTBOX_SELINUX_XATTR") if ROOT else None) or "security.selinux"


def tunable(name, default):
    """A time limit or count that tests shorten through the environment. Only read
    when AGENTBOX_ROOT is set, so a stray variable cannot change a real run;
    malformed values fall back to the default."""
    if not ROOT:
        return default
    try:
        return max(0, int(os.environ.get(name, "")))
    except ValueError:
        return default


# how long agentbox waits for agentbox-suspicious to classify a domain
CLASSIFIER_SECONDS = tunable("AGENTBOX_CLASSIFIER_SECONDS", 30)


def test_address(name):
    """host:port from the environment, only in tests (see tunable), else None."""
    if not ROOT:
        return None
    host, _, port = os.environ.get(name, "").rpartition(":")
    return (host, int(port)) if host and port.isdigit() else None


def classifier_env():
    """Environment for agentbox-suspicious: where the lists of this Host (or of the
    test root) are."""
    env = dict(os.environ, AGENTBOX_CONF_DIR=CONF, AGENTBOX_FEEDS_DIR=FEEDS)
    env.pop("AGENTBOX_SUSPICIOUS", None)
    return env
