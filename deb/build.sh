#!/usr/bin/env bash
# Builds the .deb of the checked-out commit (#317, ADR 0031) from a staged tree with
# dpkg-deb, the same files and the same package logic as the RPM (rpm/agentbox.spec).
# Runs as root in a throwaway Ubuntu 26.04 container, since it installs packages; CI runs it
# on every push to main and every pull request that changes more than documentation
# (.github/workflows/deb.yml).
#
#   deb/build.sh <out-dir> [<ui-build>]
#
# <ui-build> is the Control Room UI as `npm run generate` writes it (default web/ui/dist);
# CI builds it once from the lockfile (ADR 0011) and both packages take the same tarball.
# The sources are those of HEAD (git archive), the version is the file VERSION.
# <out-dir> receives agentbox_<version>_amd64.deb.
#
# Locally, with podman instead of docker:
#   podman run --rm --security-opt label=disable -v "$PWD:/src:ro" -v "$OUT:/out" \
#     ubuntu:26.04 /src/deb/build.sh /out [/src/web/ui/dist]
set -euo pipefail

[ -e /run/.containerenv ] || [ -e /.dockerenv ] || {
  echo "deb/build.sh installs packages as root: only in a throwaway container." >&2
  exit 1
}
[ $# -ge 1 ] || { echo "Usage: deb/build.sh <out-dir> [<ui-build>]" >&2; exit 2; }

src=$(cd "$(dirname "$0")/.." && pwd)
. "$src/deb/apt.sh"
out=$1
ui=${2:-$src/web/ui/dist}
[ -f "$ui/index.html" ] || {
  echo "No Control Room UI in $ui: build it first (cd web/ui && npm ci && npm run generate)." >&2
  exit 1
}

apt_run update
apt_run install --no-install-recommends git python3 findutils

release=$(tr -d '[:space:]' < "$src/VERSION")
# Debian versions: as for rpm, a pre-release 1.2.0-rc.1 becomes 1.2.0~rc.1, which sorts
# before 1.2.0 as it should
version=${release//-/\~}

top=$(mktemp -d)
tree=$top/agentbox
mkdir -p "$tree/DEBIAN" "$top/src"
git() { command git -c safe.directory='*' -C "$src" "$@"; }
git archive HEAD | tar -x -C "$top/src"
source=$top/src

# The layout of agentbox/paths.py under the prefix /usr (ARCHITECTURE.md, "Where the files
# live"), the same files as the RPM's %install (rpm/agentbox.spec).
install -d -m 0755 "$tree/usr/bin"
install -m 0755 "$source/bin/agentbox" "$tree/usr/bin/agentbox"
install -d -m 0755 "$tree/usr/lib/agentbox/agentbox"
install -m 0644 "$source"/agentbox/*.py "$tree/usr/lib/agentbox/agentbox/"
install -m 0644 "$source/VERSION" "$tree/usr/lib/agentbox/VERSION"
# compiled here, so root running agentbox leaves no files of its own in /usr
python3 -m compileall -q "$tree/usr/lib/agentbox/agentbox"

install -d -m 0755 "$tree/usr/libexec"
install -m 0755 "$source"/proxy/agentbox-proxy "$source"/proxy/agentbox-suspicious \
    "$source"/proxy/agentbox-feeds "$source"/github-app/agentbox-gh-tokend \
    "$source"/github-app/agentbox-claude-route "$source"/web/agentbox-web \
    "$source"/web/agentbox-command "$tree/usr/libexec/"
# loaded by agentbox-web from next to it, not run
install -m 0644 "$source/web/agentbox-readings" "$tree/usr/libexec/"
# run by the maintainer scripts; the same script as the RPM's
install -m 0755 "$source/rpm/agentbox-package" "$tree/usr/libexec/"

# the Control Room UI
install -d -m 0755 "$tree/usr/share/agentbox/web/ui"
cp -R "$ui"/. "$tree/usr/share/agentbox/web/ui/"

# the Base image's build context (ADR 0010): what vm/Containerfile copies, at the same paths
install -d -m 0755 "$tree/usr/share/agentbox/vm/vm" "$tree/usr/share/agentbox/vm/github-app"
cp -R "$source/vm/." "$tree/usr/share/agentbox/vm/vm/"
install -m 0755 "$source"/github-app/agentbox-gh-token "$source"/github-app/git-credential-agentbox \
    "$source"/github-app/gh "$tree/usr/share/agentbox/vm/github-app/"

# the records of the Allowlist, Watchlist and Legitimate domains a new Host starts with
install -d -m 0755 "$tree/usr/share/agentbox/lists"
install -m 0644 "$source"/proxy/allowlist.json "$source"/proxy/watchlist.json \
    "$source"/proxy/legitimate.json "$tree/usr/share/agentbox/lists/"

# Fedora's release keys, which only the .deb carries (#317, ADR 0031): a Release that moves
# fedora-bootc to a newer Fedora release does not wait for Ubuntu's frozen
# distribution-gpg-keys. paths.RPM_GPG names them on Ubuntu.
install -d -m 0755 "$tree/usr/share/agentbox/fedora-keys"
install -m 0644 "$source"/deb/fedora-keys/RPM-GPG-KEY-fedora-*-primary "$tree/usr/share/agentbox/fedora-keys/"

# only directories and files, root's, readable by all, executable where git says so: links
# in the UI build could point anywhere
find "$tree/usr/share/agentbox" ! -type d ! -type f -delete
find "$tree/usr/share/agentbox" -type d -exec chmod 0755 {} +
find "$tree/usr/share/agentbox" -type f -perm /111 -exec chmod 0755 {} +
find "$tree/usr/share/agentbox" -type f ! -perm /111 -exec chmod 0644 {} +

# the units both packages ship, from rpm/units
install -d -m 0755 "$tree/usr/lib/systemd/system/systemd-journald@agentbox.socket.d"
install -m 0644 "$source"/rpm/units/agentbox-*.service "$source"/rpm/units/agentbox-*.timer \
    "$source"/rpm/units/agentbox-*.socket "$tree/usr/lib/systemd/system/"
install -m 0644 "$source/rpm/units/agentbox-journal.conf" \
    "$tree/usr/lib/systemd/system/systemd-journald@agentbox.socket.d/"
# the drop-in that restores the Own tables after nftables.service (#316), only the Ubuntu package
install -d -m 0755 "$tree/usr/lib/systemd/system/nftables.service.d"
install -m 0644 "$source/rpm/nftables.service.d/agentbox.conf" \
    "$tree/usr/lib/systemd/system/nftables.service.d/"

# the shared sysusers and tmpfiles files, and the .deb-only sysusers file (#313)
install -D -m 0644 "$source/rpm/agentbox.sysusers" "$tree/usr/lib/sysusers.d/agentbox.conf"
install -D -m 0644 "$source/deb/agentbox-qemu.sysusers" "$tree/usr/lib/sysusers.d/agentbox-qemu.conf"
install -D -m 0644 "$source/rpm/agentbox.tmpfiles" "$tree/usr/lib/tmpfiles.d/agentbox.conf"

# the AppArmor rule of #314, a conffile (deb/conffiles): apt remove keeps it, apt purge goes
install -D -m 0644 "$source/apparmor/libvirt-qemu.d/agentbox" \
    "$tree/etc/apparmor.d/abstractions/libvirt-qemu.d/agentbox"

# the Host's directories; what goes into them comes from agentbox setup and the CLI. Their
# service groups are set by postinst: dpkg stores numeric ids, which need not be the Host's.
install -d -m 0755 "$tree/etc/agentbox"
install -d -m 0750 "$tree/etc/agentbox/web" "$tree/etc/agentbox/github" "$tree/etc/agentbox/claude"
install -d -m 0755 "$tree/var/lib/agentbox"
install -d -m 0711 "$tree/var/lib/agentbox/images" "$tree/var/lib/agentbox/vms"
install -d -m 0700 "$tree/var/lib/agentbox/command-tmp" "$tree/var/lib/agentbox/command-output"

# the license where Debian expects it (dpkg's path-exclude keeps copyright but drops other
# doc files), the README beside the package's other shared files
install -d -m 0755 "$tree/usr/share/doc/agentbox"
install -m 0644 "$source/LICENSE" "$tree/usr/share/doc/agentbox/copyright"
install -m 0644 "$source/README.md" "$tree/usr/share/agentbox/README.md"

# the package's own files: control, conffiles and the maintainer scripts (#317)
sed -e "s/@VERSION@/$version/" -e "s/@INSTALLED_SIZE@/$(du -sk "$tree" | cut -f1)/" \
    "$source/deb/control" > "$tree/DEBIAN/control"
install -m 0644 "$source/deb/conffiles" "$tree/DEBIAN/conffiles"
for script in preinst postinst prerm postrm; do
    install -m 0755 "$source/deb/scripts/$script" "$tree/DEBIAN/$script"
done
# dpkg's record of the files' checksums, the conffile left out as Debian packages do (the
# owner may edit it). Written by Python: `md5sum` escapes a file name with a backslash in it
# (the guest's var-lib-agentbox\x2ddata.mount), which dpkg cannot read.
python3 - "$tree" <<'MD5SUMS'
import hashlib, os, sys
tree = sys.argv[1]
with open(os.path.join(tree, "DEBIAN", "conffiles"), encoding="utf-8") as f:
    conffiles = {line for line in f.read().splitlines() if line}
lines = []
for top, dirs, names in os.walk(tree):
    dirs.sort()
    for name in sorted(names):
        path = os.path.join(top, name)
        installed = "/" + os.path.relpath(path, tree)
        if installed in conffiles or installed.startswith("/DEBIAN/"):
            continue
        with open(path, "rb") as f:
            lines.append(f"{hashlib.file_digest(f, 'md5').hexdigest()}  {installed[1:]}")
with open(os.path.join(tree, "DEBIAN", "md5sums"), "w", encoding="utf-8") as f:
    f.write("".join(line + "\n" for line in sorted(lines, key=lambda line: line.split("  ", 1)[1])))
MD5SUMS

mkdir -p "$out"
dpkg-deb --build --root-owner-group "$tree" "$out/agentbox_${version}_amd64.deb"
ls -l "$out"
