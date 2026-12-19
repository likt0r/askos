# Sourced by deb/build.sh, deb/install-test.sh and deb/upgrade-test.sh: the one way they run
# apt. apt stays quiet; each call logs to stderr a UTC time and what it does, at its start and
# its end, so a slow mirror shows in the log as a gap between the two lines.

apt_time() { date -u +%Y-%m-%dT%H:%M:%SZ; }

apt_run() {
  echo "$(apt_time) apt-get $*: start" >&2
  DEBIAN_FRONTEND=noninteractive apt-get -y -q "$@" >/dev/null
  echo "$(apt_time) apt-get $*: done" >&2
}
