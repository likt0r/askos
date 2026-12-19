#!/usr/bin/env bash
# The installation test of the .deb: installs it as root in a fresh Ubuntu 26.04 container
# and checks the result with tests/test_deb.py (installed paths, owners and modes, the
# `python3 -I` starters, the version, the membership of libvirt-qemu in agentbox-qemu, and
# that installing wrote no Host setup and enabled, started or opened nothing). Then it runs
# `agentbox setup` there twice and checks the Host steps a container can show
# (InstalledSetupTest). CI runs it on every push to main and every pull request that changes
# more than documentation (.github/workflows/deb.yml).
#
#   deb/install-test.sh <agentbox_*.deb> [<tag>]
#
# <tag> (vMAJOR.MINOR.PATCH), when given, is the Release the installed CLI has to report.
#
# Locally, with podman instead of docker:
#   podman run --rm --security-opt label=disable -v "$PWD:/src:ro" -v "$OUT:/out:ro" \
#     ubuntu:26.04 /src/deb/install-test.sh /out/agentbox_<version>_amd64.deb
set -euo pipefail

[ -e /run/.containerenv ] || [ -e /.dockerenv ] || {
  echo "deb/install-test.sh installs packages as root: only in a throwaway container." >&2
  exit 1
}
[ $# -ge 1 ] || { echo "Usage: deb/install-test.sh <agentbox_*.deb> [<tag>]" >&2; exit 2; }

src=$(cd "$(dirname "$0")/.." && pwd)
. "$src/deb/apt.sh"
package=$1
state=$(mktemp -d)

# No package may start a service here: a policy-rc.d that refuses every start.
printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d
chmod 0755 /usr/sbin/policy-rc.d

# First what the package requires, so that the two snapshots around its own installation
# differ only by what installing it did. The users and groups it creates itself.
apt_run update
depends=$(dpkg-deb -f "$package" Depends | tr ',' '\n' | sed 's/^ *//; s/ *(.*//' | grep -v '^$' | sort -u)
# shellcheck disable=SC2086
apt_run install --no-install-recommends $depends findutils

# every path of the root file system with its type, mode, owner, size, time and link target;
# the package databases, caches, logs and this test's own files left out
snapshot() {
  find / -xdev \( -path /proc -o -path /sys -o -path /dev -o -path /run -o -path /tmp \
                 -o -path /var/tmp -o -path /var/cache -o -path /var/log -o -path /var/lib/dpkg \
                 -o -path /var/lib/apt -o -path /var/lib/systemd -o -path /src -o -path "$state" \) -prune \
         -o -printf '%p\t%y\t%m\t%u\t%g\t%s\t%T@\t%l\n' | LC_ALL=C sort > "$1"
}
snapshot "$state/before"
dpkg -i "$package"
snapshot "$state/after"
for script in preinst postinst prerm postrm; do
    cat "/var/lib/dpkg/info/agentbox.$script" > "$state/$script"
done

AGENTBOX_DEB_STATE=$state AGENTBOX_DEB_TAG=${2:-} \
  python3 -I -B -m unittest discover -s "$src/tests" -t "$src/tests" -p test_deb.py -v
# only now: setup changes /etc, which the tests above check as installing left it
AGENTBOX_DEB_STATE=$state AGENTBOX_DEB_SETUP=1 \
  python3 -I -B -m unittest discover -s "$src/tests" -t "$src/tests" -p test_deb.py -k InstalledSetupTest -v
