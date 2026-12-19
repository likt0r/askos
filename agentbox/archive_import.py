"""The import of a build VM's image archive into the Host's storage (ADR 0025, #144): the
step import of a Build in build VMs (build_ways.BuildVmWay.build_container), between the first
build VM, which hands out the archive (build_vm_run.build_image), and the Safeguard check of the
image it leaves.

Root reads the archive in a child process under ARCHIVE_LIMITS (_in_child, _unpack), which the
kernel kills when the run ends, writes the files of its one image into an OCI layout of its own,
and `skopeo copy` takes them from there, without network (unshare --net), into the Host's
storage under the name the Host chose for the Build (import_image); the room it needs is
checked first and watched while skopeo runs (free_at, room_for, which the disk take uses
too). What fails is a build_record.Failed: the Build fails at its step import.
"""
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import time

from . import build_vm, build_vm_run, paths
from .build_record import Failed
from .sanitize import clean

STORAGE = "/var/lib/containers/storage"         # the Host's container storage
IMPORT_SECONDS = 3600            # skopeo copy of a build VM's image archive into the Host's storage
# the room an import must find before it starts: in the Host's storage IMPORT_FACTOR times the
# size of the image's layers (a filesystem compresses to about a third), and IMPORT_RESERVE on
# each filesystem it writes to, below which the import is stopped while it runs
IMPORT_FACTOR = 3
IMPORT_RESERVE = paths.tunable("AGENTBOX_BUILD_IMPORT_RESERVE_BYTES", 10 << 30)
# a build VM's image archive, which root checks and takes the image's files out of (_unpack):
# its tar's entries, the NUL bytes after its end, the size of index.json, its manifest and its
# config, its layers; in a child process under these limits (copying an archive at its cap,
# system_disk_gib, costs CPU time)
ARCHIVE_ENTRIES = 10000
ARCHIVE_TRAIL = 1 << 20
ARCHIVE_JSON = 4 << 20
ARCHIVE_LAYERS = 128
ARCHIVE_LIMITS = {resource.RLIMIT_AS: 1 << 30, resource.RLIMIT_CPU: 1800}
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
OCI_LAYERS = ("application/vnd.oci.image.layer.v1.tar", "application/vnd.oci.image.layer.v1.tar+gzip",
              "application/vnd.oci.image.layer.v1.tar+zstd")
SHA256 = re.compile(r"sha256:([0-9a-f]{64})")


def import_image(image, build, archive, tag, say):
    """The image archive of a first build VM into the Host's storage under the name the Host
    chose for the Build (`tag`), never one the archive names: not podman load, which takes the
    name from the archive and so could retag the current Base Build or any other image there.

    skopeo never reads the archive. Root reads it (_unpack, in a child process under
    ARCHIVE_LIMITS) and writes the image's files itself into a new directory, the OCI layout
    `layout` in build_vm_run.import_dir: its own oci-layout and index.json, which names the one
    manifest it checked and nothing else, and the manifest, the config and the layers copied out
    of the archive. Then `skopeo copy oci:<layout> containers-storage:<tag>`: skopeo reads only
    files root wrote and checked, so no difference between how Python and Go read a tar
    reaches it. skopeo and containers/storage check every blob against the manifest's digest;
    nothing from the image runs. skopeo runs in a network namespace of its own (unshare --net),
    so nothing an archive names makes root on the Host send a request anywhere.

    The import starts only with room for the blobs on the filesystem of the build VMs (as
    root extracts them), IMPORT_FACTOR times the layers' size in the Host's storage, and
    IMPORT_RESERVE left on each; while skopeo runs, the free space of both is read every
    build_vm_run.WATCH_SECONDS, and skopeo is killed and the import fails when either falls
    below IMPORT_RESERVE (a layer that unpacks to far more than its size). What a killed skopeo
    left of the image goes with the failed Build (podman rmi of tag); containers/storage deletes
    a layer it left incomplete when it next opens the store. The directory goes afterwards,
    whatever happened, and with leftovers() after a killed run."""
    work = build_vm_run.import_dir(image, build)
    layout, tmp = os.path.join(work, "layout"), os.path.join(work, "tmp")
    storage = paths.host(STORAGE)
    shutil.rmtree(work, ignore_errors=True)
    os.mkdir(work, 0o700)
    try:
        say(f"== {image}: checking the build VM's image archive and taking its image's files out of it")
        answer = _in_child(_unpack, archive, layout, storage)
        if answer:
            raise Failed(answer["failed"] if "failed" in answer
                         else f"the build VM's image archive is refused: {answer['refused']}")
        os.mkdir(tmp, 0o700)
        say(f"== {image}: importing the image as {tag}")
        _watched(["unshare", "--net", "--", "skopeo", "--tmpdir", tmp, "copy", "--quiet", f"oci:{layout}",
                  f"containers-storage:{tag}"], (storage, paths.BUILD_VM))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _watched(argv, places):
    """The import's skopeo to its end, within IMPORT_SECONDS and while every filesystem of
    `places` keeps IMPORT_RESERVE free; Failed otherwise, skopeo killed."""
    import tempfile
    with tempfile.TemporaryFile() as err:
        try:
            p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                 env=dict(os.environ, LC_ALL="C"))
        except OSError as e:
            raise Failed(f"the build VM's image archive cannot be imported: {argv[0]}: {e.strerror or e}")
        deadline = time.monotonic() + IMPORT_SECONDS
        try:
            while True:
                try:
                    code = p.wait(timeout=build_vm_run.WATCH_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    pass
                short = [path for path in places if free_at(path)[1] < IMPORT_RESERVE]
                if short:
                    raise Failed(f"the import of the build VM's image archive was stopped: less than "
                                 f"{IMPORT_RESERVE} bytes free under {short[0]}")
                if time.monotonic() > deadline:
                    raise Failed(f"the import of the build VM's image archive does not end within {IMPORT_SECONDS} s")
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        if code != 0:
            err.seek(0)
            said = clean(" ".join(err.read(1 << 16).decode("utf-8", "replace").split())[-200:], False)
            raise Failed(f"the build VM's image archive cannot be imported: skopeo copy failed (exit {code})"
                         + (f": {said}" if said else ""))


def _in_child(fn, *args):
    """fn(*args) in a child process under ARCHIVE_LIMITS: its answer (JSON), which a Failed
    there turns into {"failed": its message}; {"refused": ...} when the child dies or answers
    nothing (Python's tarfile holds a member's extended header in memory, whatever its size).
    The child never outlives the run: the kernel kills it when the run ends (_die_with), and
    the run kills it when it is interrupted while it waits."""
    sys.stdout.flush()
    sys.stderr.flush()
    parent = os.getpid()
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:                         # the child: its answer as JSON on the pipe, then gone
        _die_with(parent)
        try:
            os.close(r)
            build_vm.lower(ARCHIVE_LIMITS)
            answer = fn(*args)
        except Failed as f:
            answer = {"failed": f.message}
        except BaseException as e:       # MemoryError among them: whatever it is, the archive is refused
            answer = {"refused": f"it cannot be read within its limits ({type(e).__name__})"}
        try:
            os.write(w, json.dumps(answer).encode()[:1 << 12])
        finally:
            os._exit(0)
    os.close(w)
    answered = False
    try:
        with os.fdopen(r, "rb") as f:
            data = f.read(1 << 12)
        answered = True
    finally:
        if not answered:                 # interrupted (the run's SIGTERM handler): no child copies on
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        os.waitpid(pid, 0)
    try:
        answer = json.loads(data)
    except ValueError:                   # no answer: the child was ended (its CPU time, say)
        answer = {"refused": "it cannot be read within its limits"}
    return answer if answer is None or isinstance(answer, dict) else {"refused": "it cannot be read"}


PR_SET_PDEATHSIG = 1                 # prctl(2), linux/prctl.h


def _die_with(parent):
    """In a child just forked: SIGKILL from the kernel when the process that forked it ends
    (prctl PR_SET_PDEATHSIG), so a run killed mid-import leaves no root process copying an
    archive; gone at once when that process ended before this was set, or when it cannot be
    set."""
    import ctypes
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        failed = libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0
    except (OSError, AttributeError):
        failed = True
    if failed or os.getppid() != parent:
        os._exit(1)


def _unpack(path, layout, storage):
    """In the child of _in_child: the OCI archive at `path` checked, then the files of its one
    image written into the new directory `layout` (root's, 0700; files 0600, never through a
    link): None, or {"refused": why}. Failed without room for them.

    The tar: at most ARCHIVE_ENTRIES entries, each a regular file or a directory (no link,
    device, FIFO, sparse member or continuation) under a name with no empty, . or .. part,
    none twice, and nothing but NUL bytes after its end, at most ARCHIVE_TRAIL of them, so that
    no reader of the tar finds entries this one did not see. Its image: index.json names exactly
    one manifest; the manifest (at most ARCHIVE_JSON, matching its digest) an OCI config (at
    most ARCHIVE_JSON, matching its digest) and 1 to ARCHIVE_LAYERS OCI layers; every
    descriptor names its blob by a sha256 digest and its size, no URL to fetch it from, and the
    blob is in the archive with that size. Root writes oci-layout and index.json itself (the
    one manifest, its media type, digest and size) and copies the manifest, config and layer
    blobs out of the archive; nothing else."""
    import hashlib
    import tarfile
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        return {"refused": f"it cannot be opened: {e.strerror or e}"}
    with os.fdopen(fd, "rb") as raw:
        try:
            tar = tarfile.open(fileobj=raw, mode="r:")
            files = {}
            for count, m in enumerate(iter(tar.next, None), 1):
                if count > ARCHIVE_ENTRIES:
                    return {"refused": f"it holds more than {ARCHIVE_ENTRIES} entries"}
                name = m.name[2:] if m.name.startswith("./") else m.name
                name = name.rstrip("/") if m.isdir() else name
                shown = repr(clean(name[:100], False))
                if name.startswith("/") or any(p in ("", ".", "..") for p in name.split("/")):
                    return {"refused": f"it holds an entry named {shown}"}
                if m.sparse is not None or any(k.startswith("GNU.sparse.") for k in m.pax_headers):
                    return {"refused": f"it holds {shown}, which is sparse"}
                if m.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
                    return {"refused": f"it holds {shown}, which is no regular file or directory"}
                if name in files:
                    return {"refused": f"it holds {shown} twice"}
                if not m.isdir():
                    files[name] = m
            end = tar.offset
        except tarfile.TarError:
            return {"refused": "it is no tar"}
        raw.seek(end)
        trail = raw.read(ARCHIVE_TRAIL + 1)
        if len(trail) > ARCHIVE_TRAIL or trail.strip(b"\0"):
            return {"refused": "it holds more after the end of its tar"}

        def read(name):
            m = files.get(name)
            return tar.extractfile(m).read(ARCHIVE_JSON + 1) if m is not None and m.size <= ARCHIVE_JSON else None

        def blob(d, types, what):
            """The blob's name in the archive of the descriptor d; _Refused otherwise."""
            if not isinstance(d, dict):
                raise _Refused(f"its {what} is no descriptor")
            if "urls" in d:
                raise _Refused(f"its {what} names URLs to fetch it from")
            if d.get("mediaType") not in types:
                raise _Refused(f"its {what} has the media type {clean(str(d.get('mediaType'))[:100], False)!r}")
            m = SHA256.fullmatch(d["digest"]) if isinstance(d.get("digest"), str) else None
            size = d.get("size")
            if not m or not isinstance(size, int) or isinstance(size, bool):
                raise _Refused(f"its {what} names no sha256 digest and size")
            name = f"blobs/sha256/{m.group(1)}"
            if name not in files or files[name].size != size:
                raise _Refused(f"its {what} is not in the archive")
            return name

        def checked_json(name, digest, what):
            data = read(name)
            if data is None or "sha256:" + hashlib.sha256(data).hexdigest() != digest:
                raise _Refused(f"its {what} does not match its digest, or is larger than {ARCHIVE_JSON} bytes")
            try:
                found = json.loads(data.decode("utf-8"))
            except (ValueError, RecursionError):
                found = None
            if not isinstance(found, dict):
                raise _Refused(f"its {what} is no JSON object")
            return found

        try:
            index = read("index.json")
            try:
                index = json.loads(index.decode("utf-8")) if index is not None else None
            except (ValueError, RecursionError):
                index = None
            if not isinstance(index, dict):
                raise _Refused(f"its index.json is missing, larger than {ARCHIVE_JSON} bytes or no JSON object")
            manifests = index.get("manifests")
            if not isinstance(manifests, list) or len(manifests) != 1:
                raise _Refused(f"it holds {len(manifests) if isinstance(manifests, list) else 'no list of'} "
                               "images, not one")
            entry = manifests[0]
            name = blob(entry, (OCI_MANIFEST,), "image's manifest")
            manifest = checked_json(name, entry["digest"], "manifest")
            if manifest.get("schemaVersion") != 2 or manifest.get("mediaType") not in (None, OCI_MANIFEST):
                raise _Refused("its manifest is no OCI image manifest")
            config = blob(manifest.get("config"), (OCI_CONFIG,), "config")
            checked_json(config, manifest["config"]["digest"], "config")
            layers = manifest.get("layers")
            if not isinstance(layers, list) or not layers:
                raise _Refused("its manifest names no layers")
            if len(layers) > ARCHIVE_LAYERS:
                raise _Refused(f"it has {len(layers)} layers, more than {ARCHIVE_LAYERS}")
            layer_blobs = [blob(layer, OCI_LAYERS, f"layer {n + 1}") for n, layer in enumerate(layers)]
        except _Refused as r:
            return {"refused": r.why}
        wanted = list(dict.fromkeys([name, config, *layer_blobs]))
        total = sum(files[n].size for n in wanted)
        layer_bytes = sum(files[n].size for n in dict.fromkeys(layer_blobs))
        room_for(f"to import the build VM's image archive ({total} bytes, {layer_bytes} of them layers)",
                 [(paths.BUILD_VM, total), (storage, IMPORT_FACTOR * layer_bytes)], IMPORT_RESERVE)
        for folder in (layout, os.path.join(layout, "blobs"), os.path.join(layout, "blobs", "sha256")):
            os.mkdir(folder, 0o700)
        _write_new(os.path.join(layout, "oci-layout"), b'{"imageLayoutVersion": "1.0.0"}')
        _write_new(os.path.join(layout, "index.json"), json.dumps(
            {"schemaVersion": 2, "manifests": [{"mediaType": OCI_MANIFEST, "digest": entry["digest"],
                                                "size": entry["size"]}]}).encode())
        for n in wanted:
            out = os.open(os.path.join(layout, n), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                _copy_range(raw.fileno(), out, files[n].offset_data, files[n].size)
            finally:
                os.close(out)
    return None


class _Refused(Exception):
    def __init__(self, why):
        super().__init__(why)
        self.why = why


def _write_new(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _copy_range(src, dst, offset, size):
    """size bytes of the file src from offset to the file dst, in the kernel where it can."""
    done = 0
    while done < size:
        try:
            n = os.copy_file_range(src, dst, min(size - done, 1 << 30), offset + done)
        except OSError:                  # an older kernel across filesystems
            data = os.pread(src, min(size - done, 1 << 20), offset + done)
            n = os.write(dst, data) if data else 0
        if n <= 0:
            raise OSError(f"the archive ended {size - done} bytes early")
        done += n


def free_at(path):
    """(device, bytes free) of the filesystem of path, or of its nearest parent that exists."""
    while not os.path.exists(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    st = os.statvfs(path)
    return os.stat(path).st_dev, st.f_bavail * st.f_frsize


def room_for(what, needs, reserve):
    """Failed unless each filesystem has room for what it is to take ([(path, bytes)], summed
    where two paths share one) and `reserve` besides."""
    wanted, free, where = {}, {}, {}
    for path, need in needs:
        dev, free[dev] = free_at(path)
        wanted[dev] = wanted.get(dev, 0) + need
        where.setdefault(dev, path)
    short = [f"{where[dev]} needs {wanted[dev] + reserve} bytes free, has {free[dev]}"
             for dev in wanted if free[dev] < wanted[dev] + reserve]
    if short:
        raise Failed(f"not enough free space {what}: " + "; ".join(short))
