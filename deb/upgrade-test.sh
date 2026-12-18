#!/usr/bin/env bash
# The update and removal test of the .deb (#317): in a fresh Ubuntu 26.04 container, installs
# an older Release, gives it what a Host in use has (tests/deb_host.py), updates it to the
# .deb given, reinstalls that and removes and purges it, and checks each step with
# tests/test_deb_upgrade.py: the Host's records and state stay byte for byte, nothing is
# enabled or started that was not before, no VM is touched, the proxies restart only when
# their code changed, removal takes the package and the units agentbox regenerate wrote but
# nothing of the Host's, and purge takes the AppArmor conffile.
#
#   deb/upgrade-test.sh <agentbox_*.deb> [<ui-build>]
#
# The older Release is built here with deb/build.sh from this commit: VERSION with "~older"
# (which sorts before the Release), a classifier with one comment line more, so its proxy
# code differs, and a Control Room unit with one comment line more, so the update changes a
# unit that systemd must read again. <ui-build> as for deb/build.sh.
#
# The container has no systemd, so systemctl only enables and disables there.
# deb-systemd-invoke starts nothing there either. Every program that could change a unit, a
# VM, the firewall or the loaded AppArmor policy is replaced by a wrapper that records its
# arguments and then runs it, and the tests check what the scripts asked for. What needs a
# running systemd (try-restart and daemon-reload) or would load policy into the machine's
# kernel (apparmor_parser) the wrapper answers itself: it succeeds, except that the restart of
# the proxies fails once in the update, so that the reinstall after it has to do it.
set -euo pipefail

[ -e /run/.containerenv ] || [ -e /.dockerenv ] || {
  echo "deb/upgrade-test.sh installs packages as root: only in a throwaway container." >&2
  exit 1
}
[ $# -ge 1 ] || { echo "Usage: deb/upgrade-test.sh <agentbox_*.deb> [<ui-build>]" >&2; exit 2; }

src=$(cd "$(dirname "$0")/.." && pwd)
. "$src/deb/apt.sh"
current=$1
ui=${2:-$src/web/ui/dist}
state=$(mktemp -d)

apt_run update
apt_run install --no-install-recommends git findutils

# the older Release, from this commit's files
older=$state/older
mkdir -p "$older/tree"
git -c safe.directory='*' -C "$src" archive HEAD | tar -x -C "$older/tree"
(
  cd "$older/tree"
  printf '%s~older\n' "$(tr -d '[:space:]' < VERSION)" > VERSION
  printf '# the older Release of deb/upgrade-test.sh\n' >> proxy/agentbox-suspicious
  printf '# the older Release of deb/upgrade-test.sh\n' >> rpm/units/agentbox-web.service
  git init -q
  git add -A
  git -c user.name=upgrade-test -c user.email=upgrade-test@localhost commit -q -m "older Release"
)
"$older/tree/deb/build.sh" "$older/deb" "$ui" >/dev/null
older_deb=$(echo "$older"/deb/agentbox_*_amd64.deb)

# what the package requires, then the older Release
depends=$(dpkg-deb -f "$current" Depends | tr ',' '\n' | sed 's/^ *//; s/ *(.*//' | grep -v '^$' | sort -u)
# shellcheck disable=SC2086
apt_run install --no-install-recommends $depends
dpkg -i "$older_deb"
dpkg-query -L agentbox > "$state/files-older"
cp /usr/lib/systemd/system/agentbox-web.service "$state/unit-older"
python3 -I -B "$src/tests/deb_host.py" prepare "$state"

# from here on every call of these is recorded in $state/calls, one line per call, tab-separated
for program in /usr/bin/systemctl /usr/bin/deb-systemd-invoke /usr/bin/deb-systemd-helper \
               /usr/bin/virsh /usr/bin/virt-install /usr/bin/qemu-img /usr/bin/podman \
               /usr/sbin/nft /usr/sbin/ufw /usr/sbin/firewall-cmd /usr/sbin/apparmor_parser; do
  [ -e "$program" ] || continue
  mv "$program" "$program.recorded"
  cat > "$program" <<WRAPPER
#!/bin/sh
{ printf '%s' "\${0##*/}"; printf '\t%s' "\$@"; printf '\n'; } >> $state/calls
case "\${0##*/}:\$1" in
  systemctl:try-restart) if rm "$state/fail-try-restart" 2>/dev/null; then exit 1; fi; exit 0 ;;
  systemctl:daemon-reload) exit 0 ;;
  deb-systemd-invoke:*) exit 0 ;;
  apparmor_parser:*) exit 0 ;;
esac
exec $program.recorded "\$@"
WRAPPER
  chmod 0755 "$program"
done

step() {    # step <name> <command...>: one call, its calls and the file system after it
  local name=$1
  shift
  : > "$state/calls"
  "$@"
  mv "$state/calls" "$state/calls-$name"
  python3 -I -B "$src/tests/deb_host.py" snapshot "$state/$name"
  AGENTBOX_DEB_UPGRADE_STATE=$state AGENTBOX_DEB_STEP=$name \
    python3 -I -B -m unittest discover -s "$src/tests" -t "$src/tests" -p test_deb_upgrade.py -v
}

# whether the maintainer scripts' AppArmor steps run here: the tests expect the profile
# replaced only when the kernel has AppArmor on
echo "AppArmor enabled in this kernel: $(cat /sys/module/apparmor/parameters/enabled 2>/dev/null || echo no module)" >&2
python3 -I -B "$src/tests/deb_host.py" snapshot "$state/before"
touch "$state/fail-try-restart"
step upgraded dpkg -i "$current"            # the proxy code changes; restarting fails once
step retried dpkg -i "$current"             # the same code, but the restart is still pending
step reinstalled dpkg -i "$current"         # the same code: the proxies keep running
dpkg-query -L agentbox > "$state/files-current"
step removed dpkg -r agentbox               # the conffile stays
step purged dpkg -P agentbox                # and goes with the purge
