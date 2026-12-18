# Sourced by rpm/build.sh, rpm/install-test.sh and rpm/upgrade-test.sh: the one way they run
# dnf. dnf stays quiet; each call logs to stderr a UTC time and what it does, at its start and
# its end, so a slow mirror shows in the log as a gap between the two lines.
#
# - A mirror that sends less than 1 MB/s for 30 seconds is dropped for the next one (dnf5's
#   minrate and timeout), where the default of 1000 bytes/s would sit out a crawling mirror.
# - keepcache keeps the downloaded metadata and packages in /var/cache/libdnf5. CI mounts a
#   directory there that all containers of a job share and actions/cache keeps between runs
#   (.github/workflows/rpm.yml); the system of each container stays fresh.

dnf_time() { date -u +%Y-%m-%dT%H:%M:%SZ; }

dnf_run() {
  echo "$(dnf_time) dnf $*: start" >&2
  dnf -y -q --setopt=keepcache=True --setopt=minrate=1M --setopt=timeout=30 "$@" >/dev/null
  echo "$(dnf_time) dnf $*: done" >&2
}
