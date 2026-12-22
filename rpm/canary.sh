#!/usr/bin/env bash
# Builds an installable canary RPM of the checked-out commit on a maintainer's machine, to
# try an unmerged change on a Host before a Release (docs/releasing.md, "A canary from a
# branch"). A maintainer tool like `npm run release` run locally, never run on a Host: it
# builds the Control Room UI, which a Host never does (ADR 0003). Needs podman, no root.
#
#   rpm/canary.sh [--fedora N]... <out-dir>
#   rpm/canary.sh --print-version
#
# Builds the committed state of HEAD only (git archive); uncommitted changes are not in it.
# The version is the next PATCH of VERSION at HEAD (a pre-release VERSION is refused) with a pre-release suffix,
# <MAJOR>.<MINOR>.<PATCH+1>-canary.<UTC yyyymmddHHMM>.g<short sha>, in the RPM with "~"
# for "-" (as rpm/build.sh does): it sorts above the installed Release and below every
# later Release, and a later canary sorts above an earlier one.
set -euo pipefail

usage() { echo "Usage: rpm/canary.sh [--fedora N]... <out-dir>   |   rpm/canary.sh --print-version" >&2; exit 2; }

src=$(cd "$(dirname "$0")/.." && pwd)

canary_version() { # <release> <stamp> <sha>
  local release=$1
  [[ $release != *-* ]] || {
    echo "rpm/canary.sh: VERSION '$release' is a pre-release: no canary between pre-releases." >&2
    return 1
  }
  [[ $release =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || {
    echo "rpm/canary.sh: VERSION '$release' is not MAJOR.MINOR.PATCH." >&2
    return 1
  }
  echo "${BASH_REMATCH[1]}.${BASH_REMATCH[2]}.$((BASH_REMATCH[3] + 1))-canary.$2.g$3"
}

current_version() {
  canary_version "$(git -C "$src" show HEAD:VERSION | tr -d '[:space:]')" "$(date -u +%Y%m%d%H%M)" \
    "$(git -C "$src" rev-parse --short HEAD)"
}

fedoras=()
out=
while [ $# -gt 0 ]; do
  case $1 in
    --print-version) current_version; exit ;;
    --fedora) [ $# -ge 2 ] || usage; fedoras+=("$2"); shift 2 ;;
    -*) usage ;;
    *) [ -z "$out" ] || usage; out=$1; shift ;;
  esac
done
[ -n "$out" ] || usage
[[ $out != *:* ]] || { echo "rpm/canary.sh: the out-dir may not contain ':' (podman's -v syntax)." >&2; exit 2; }

if [ ${#fedoras[@]} -eq 0 ]; then
  here=$(rpm -E %fedora 2>/dev/null || true)
  [[ $here =~ ^[0-9]+$ ]] || {
    echo "rpm/canary.sh: this machine is not Fedora: give --fedora N." >&2
    exit 2
  }
  fedoras=("$here")
fi
for n in "${fedoras[@]}"; do
  [[ $n =~ ^[0-9]+$ ]] || { echo "rpm/canary.sh: --fedora wants a number, not '$n'." >&2; exit 2; }
done
command -v podman >/dev/null || { echo "rpm/canary.sh: podman is required." >&2; exit 1; }

if [ -n "$(git -C "$src" status --porcelain)" ]; then
  echo "rpm/canary.sh: warning: uncommitted changes; only HEAD is built." >&2
fi

version=$(current_version)
rpmversion=${version//-/\~}
mkdir -p "$out"
out=$(cd "$out" && pwd)

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
git -C "$src" archive HEAD | tar -x -C "$work"

# the Control Room UI in a throwaway container, as CI builds it (ADR 0011)
podman run --rm --security-opt label=disable -v "$work/web/ui:/ui" -w /ui \
  docker.io/library/node:22 sh -c 'npm ci --no-audit --no-fund && npm run generate'

# rpm/build.sh takes its sources from `git archive HEAD` of /src: the canary version is the
# one commit of a fresh repository, without what the build made (dist stays on disk for the UI)
echo "$version" > "$work/VERSION"
git -C "$work" init -q
printf 'node_modules/\ndist/\n.nuxt/\n.output/\n' >> "$work/.git/info/exclude"
git -C "$work" add -A
git -C "$work" -c user.name=canary -c user.email=canary@localhost commit -q -m "canary $version"

for n in "${fedoras[@]}"; do
  podman run --rm --security-opt label=disable -v "$work:/src:ro" -v "$out:/out" \
    "quay.io/fedora/fedora:$n" /src/rpm/build.sh /out /src/web/ui/dist
done

echo
echo "Canary $version"
for n in "${fedoras[@]}"; do
  rpm="$out/agentbox-$rpmversion-1.fc$n.noarch.rpm"
  [ -f "$rpm" ] || { echo "rpm/canary.sh: $rpm was not built." >&2; exit 1; }
  echo "$rpm"
  sha256sum "$rpm"
done
echo
echo "Install it on a Host with the same Fedora release:"
echo "  sudo dnf upgrade ./agentbox-$rpmversion-1.fc\$(rpm -E %fedora).noarch.rpm"
