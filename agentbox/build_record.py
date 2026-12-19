"""The record of a Build (#17, #258): a JSON object in paths.BUILDS/<image>-<build>.json (0700
directory), which images.py writes as the Build goes through its steps (with the progress of its
podman build, build_podman.py, and the step import, build_ways.py) and the overview, watch.py and
recipes.py read. It stays a plain dict; new() makes the only first form it has:

  image, build            the Image and the Build's id (stamp(): its start, in local time)
  status, step            "running" in its step, then "ok" at "done", or "failed" or
                          "rejected" at the step it ended in (images.STEPS)
  started, finished       epoch seconds; `ended` is added once its log has ended
  release, recipe_sha256  the Release its files came from, the SHA-256 of its Recipe's tar
  base_build              a derived Image's Base Build
  package_min_age_days, orca_version, playwright_version, fedora_bootc_digest, builder_digest
                          what it was built with (a derived Image takes its Base Build's)
  system_disk_gib        the Setting system_disk_gib of its run: the size of its root
                          filesystem, and what its build VMs' caps follow
  unit, actor             the unit agentbox-build@<target> that ran it, and who asked
  agents, tools           the versions read from its image (versions.py)
  problems, error         what rejected or failed it
  safeguards              the Base image's safeguard manifest, against which its derived
                          Images are checked
  container               whether its container image is still in the Host's storage
  build_vm                the Setting build_vm of its run (None: the Settings could not be read)
  progress                where its podman build is while it runs (images.progress)

Its disk is paths.IMAGES/<image>-<build>.qcow2 (build_file): a new Build's id names neither
file yet (new_id).

Failed is the failure of a Build's own steps, which records it as "failed" or "rejected"
(images.py), raised by the steps' modules as well (build_podman.py, build_ways.py,
archive_import.py, disk_take.py).
"""
import os
import re
import time

from . import paths, settings, state_files

RECORD = re.compile(rf"({settings.IMAGE.pattern})-({settings.BUILD_ID.pattern})\.json")


class Failed(Exception):
    """A Build that does not become a Build: status "failed" or "rejected"."""

    def __init__(self, message, status="failed", problems=()):
        super().__init__(message)
        self.message, self.status, self.problems = message, status, list(problems)


def build_file(image, build):
    return os.path.join(paths.IMAGES, f"{image}-{build}.qcow2")


def record_file(image, build):
    return os.path.join(paths.BUILDS, f"{image}-{build}.json")


def stamp():
    """A Build id of this second."""
    return time.strftime("%Y%m%d-%H%M%S")


def new_id(image):
    """A Build id of the Image that names no record and no disk yet."""
    build = stamp()
    while os.path.exists(record_file(image, build)) or os.path.exists(build_file(image, build)):
        time.sleep(1)
        build = stamp()
    return build


def new(image, build, *, status, step, started, finished, unit, actor, build_vm, release=None, recipe_sha256=None,
        package_min_age_days=None, orca_version=None, playwright_version=None, system_disk_gib=None,
        fedora_bootc_digest=None, builder_digest=None, error=None):
    """A Build's first record, not saved yet: a running Build's, or the failed Build a run records
    when it fails before any Build (`step` pins or source). What it finds later (base_build,
    agents, tools, problems, safeguards, container) starts empty."""
    return {"image": image, "build": build, "status": status, "step": step, "started": started,
            "finished": finished, "release": release, "base_build": None, "recipe_sha256": recipe_sha256,
            "package_min_age_days": package_min_age_days, "orca_version": orca_version,
            "playwright_version": playwright_version, "system_disk_gib": system_disk_gib,
            "fedora_bootc_digest": fedora_bootc_digest,
            "builder_digest": builder_digest, "unit": unit, "actor": actor, "agents": None, "tools": None,
            "problems": [], "error": error, "safeguards": None, "container": False, "build_vm": build_vm}


def save(rec):
    state_files.directory(paths.BUILDS, 0o700, only_new=True)
    state_files.write_json(record_file(rec["image"], rec["build"]), rec, ensure_ascii=False)


def records():
    """Every Build record on the Host whose file name matches the Image and Build it names."""
    out = []
    for n in state_files.listdir(paths.BUILDS, fail=False):
        m = RECORD.fullmatch(n)
        if not m:
            continue
        rec = state_files.json_object(os.path.join(paths.BUILDS, n))
        if rec is not None and rec.get("image") == m.group(1) and rec.get("build") == m.group(2):
            out.append(rec)
    return out
