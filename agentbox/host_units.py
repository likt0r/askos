"""The names of the Host's own systemd units: those the RPM ships (rpm/units, listed in
rpm/agentbox.spec) and those `agentbox regenerate` writes to /etc/systemd/system (generate.py,
listed in rpm/agentbox-package). A VM's units are named in footprint.py.

Every other module, message and check takes a unit's name from here; tests/test_rpm.py holds the
spec's and the package script's lists equal to SHIPPED and GENERATED. Only the standard library,
so that any program of the package may import it.
"""
import re

# shipped in the RPM
WEB = "agentbox-web.service"                                      # the Control Room
COMMAND_HELPER_SOCKET = "agentbox-command.socket"                 # command_helper.py, which it starts
COMMAND_HELPER = "agentbox-command.service"
ALERT_WATCH = "agentbox-alert-watch.service"                      # alert_watch.py
VMNET = "agentbox-vmnet.service"                                  # loads the VM networks' rules
PORTS = "agentbox-ports.service"                                  # loads the Own table before port sockets
EXPIRY = "agentbox-allowlist-expire.service"
EXPIRY_TIMER = "agentbox-allowlist-expire.timer"                  # Temporary allowlist entries
CONTAINER_IMAGE_CLEANUP = "agentbox-container-image-cleanup.service"
CONTAINER_IMAGE_CLEANUP_TIMER = "agentbox-container-image-cleanup.timer"

# written by agentbox regenerate
FEEDS = "agentbox-feeds.service"
FEEDS_TIMER = "agentbox-feeds.timer"
BUILD = "agentbox-build@.service"                                 # a template: one instance per target
VERSIONS = "agentbox-versions.service"                            # the version check
VERSIONS_FETCH = "agentbox-versions-fetch.service"                # its fetch, as agentbox-feeds
MAINTENANCE = "agentbox-maintenance.service"
MAINTENANCE_TIMER = "agentbox-maintenance.timer"                  # the Maintenance window

SHIPPED = (WEB, COMMAND_HELPER_SOCKET, COMMAND_HELPER, ALERT_WATCH, VMNET, PORTS, EXPIRY, EXPIRY_TIMER,
           CONTAINER_IMAGE_CLEANUP, CONTAINER_IMAGE_CLEANUP_TIMER)
GENERATED = (FEEDS, FEEDS_TIMER, BUILD, VERSIONS, VERSIONS_FETCH, MAINTENANCE, MAINTENANCE_TIMER)


def stem(unit):
    """The name without its suffix, as systemctl and journalctl take it too: agentbox-versions
    for agentbox-versions.service, agentbox-build@ for agentbox-build@.service."""
    return unit.rsplit(".", 1)[0]


def instance(template, name):
    """The instance `name` of a template unit: agentbox-build@all.service; with the name "*" the
    pattern of every instance, as systemctl and journalctl take it."""
    return template.replace("@.", f"@{name}.", 1)


def instance_pattern(template, name):
    """A regular expression of the template's instances, `name` the expression of their names."""
    head, tail = template.split("@.", 1)
    return re.escape(head + "@") + name + re.escape("." + tail)
