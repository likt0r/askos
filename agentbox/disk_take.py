"""The disk a second build VM hands out, taken as a Build's disk (ADR 0025, #144): the part of the
step disk of a Build in build VMs (build_ways.BuildVmWay.make_disk) that runs on the Host once
the build VM ended (build_vm_run.make_disk hands its disk.qcow2 to take()).

Root reads the qcow2's header with the format named (build_vm.qcow2_check) and refuses a backing
file, an external data file, encryption or a disk too large; then qemu-img, as
build_vm_run.USER, without network and under limits, rewrites it into a new qcow2 (rewrite),
whose header root checks again before it becomes paths.IMAGES/<image>-<build>.qcow2 in one
rename. What fails is a build_record.Failed: the Build fails at its step disk.
"""
import json
import os
import resource
import subprocess

from . import build_record, build_vm, build_vm_run, paths
from .archive_import import free_at, room_for
from .build_record import Failed
from .sanitize import clean

CONVERT_SECONDS = 3600           # qemu-img convert of a build VM's disk
DISK_RESERVE = paths.tunable("AGENTBOX_BUILD_DISK_RESERVE_BYTES", 10 << 30)       # left free by the rewrite
# qemu-img convert as root on a disk a VM wrote: at most 4 GiB of address space (it aborts below
# 2 GiB once its thread pool grows, qemu-img 10.2) and a file no larger than the disk's virtual
# size and its metadata, nor than the room under images/ less DISK_RESERVE
CONVERT_AS = 4 << 30
CONVERT_MARGIN = 1 << 30         # qcow2 metadata beyond the guest's blocks: some MiB at a disk's cap


def _refusal(problem, system_disk_gib):
    """The reason a disk is refused, naming the Setting when its size is the problem."""
    if problem.startswith("the qcow2's virtual size"):
        return (f"{problem} (system_disk_gib is {system_disk_gib}: the disk may be at most "
                f"{system_disk_gib + build_vm_run.BOOT_GIB} GiB)")
    return problem


def take(image, build, disk, out, say, system_disk_gib):
    """A build VM's disk.qcow2 as the Build's disk: its header read with the format named, never
    guessed (build_vm.qcow2_check: a qcow2 naming no backing file and no external data file,
    not encrypted, of at most the disk cap of the Build's system_disk_gib,
    build_vm_run.caps), then rewritten into a new qcow2 in `out` (rewrite), which moves into
    place in one rename. Only with room under images/ for as much as the VM's file and
    DISK_RESERVE besides; the new file may grow to the disk's virtual size (and
    CONVERT_MARGIN), never beyond the room there less DISK_RESERVE."""
    cap = build_vm_run.caps(system_disk_gib)[1]
    problem, virtual = build_vm.qcow2_check(disk, cap)
    if problem:
        raise Failed(f"the build VM's disk is refused: {_refusal(problem, system_disk_gib)}")
    room_for("to write the Build's disk", [(paths.IMAGES, os.stat(disk).st_size)], DISK_RESERVE)
    say(f"== {image}: the disk's header is checked; writing the Build's disk from it")
    part = os.path.join(out, "disk.qcow2.part")
    problem = rewrite(disk, part, min(virtual + CONVERT_MARGIN, free_at(paths.IMAGES)[1] - DISK_RESERVE))
    if problem:
        raise Failed(f"the build VM's disk cannot be rewritten: {problem}")
    # root's alone before it is read: the unprivileged qemu-img that wrote it can change it no more
    if os.geteuid() == 0:
        os.chown(part, 0, 0)
    os.chmod(part, 0o600)
    # what that qemu-img wrote is checked as the VM's disk was before it becomes the Build's
    problem = build_vm.qcow2_problem(part, cap)
    if problem:
        raise Failed(f"the rewritten disk is refused: {_refusal(problem, system_disk_gib)}")
    os.chmod(part, 0o644)
    os.replace(part, build_record.build_file(image, build))


def rewrite(disk, part, max_size):
    """qemu-img convert of the qcow2 `disk` into a new qcow2 `part`: None, or what went wrong.

    qemu-img parses bytes a VM chose, so it runs as build_vm_run.USER (setpriv), in a network
    namespace of its own (root's unshare --net before that), with at most CONVERT_AS of address
    space and files of at most max_size bytes. Root opens both files and hands them over as
    file descriptors (/dev/fd/N): the VM's disk read-only, never through a link, and `part`,
    which root makes (0600) and gives USER; USER needs no access to the directories they lie
    in. The json: filename opens the disk with "backing": null, so no backing file is opened
    even if one were named (an external data file it would still open: the caller's check
    refuses one, and nothing changes the read-only output in between); the new file has
    neither, and holds the guest's blocks and no header field the VM chose."""
    uid, gid = build_vm_run.ids()
    try:
        src = os.open(disk, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        return f"{disk} cannot be opened: {e.strerror or e}"
    try:
        dst = os.open(part, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        os.close(src)
        return f"{part} cannot be made: {e.strerror or e}"
    try:
        if os.geteuid() == 0:
            os.fchown(dst, uid, gid)
        source = "json:" + json.dumps({"driver": "qcow2", "file": {"driver": "file", "filename": f"/dev/fd/{src}"},
                                       "backing": None})
        argv = ["unshare", "--net", "--", "setpriv", f"--reuid={build_vm_run.USER}", f"--regid={build_vm_run.USER}",
                "--clear-groups", "--no-new-privs", "--", "qemu-img", "convert", "-q", "-f", "qcow2", "-O", "qcow2",
                source, f"/dev/fd/{dst}"]

        def limits():
            build_vm.lower({resource.RLIMIT_AS: CONVERT_AS, resource.RLIMIT_FSIZE: max(0, max_size)})
        try:
            r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                               timeout=CONVERT_SECONDS, preexec_fn=limits, pass_fds=(src, dst), cwd="/",
                               env=dict(os.environ, LC_ALL="C"))
        except FileNotFoundError:
            return "unshare is missing"
        except subprocess.TimeoutExpired:
            return f"qemu-img convert does not end within {CONVERT_SECONDS} s"
        except (OSError, subprocess.SubprocessError) as e:
            return f"qemu-img convert cannot be started: {e}"
        written = os.fstat(dst).st_size
    finally:
        os.close(src)
        os.close(dst)
    # at its file size limit qemu-img's write fails with EFBIG ("File too large"): it ignores SIGXFSZ
    if r.returncode != 0 and ("File too large" in r.stderr or written >= max_size):
        return f"it would be larger than {max_size} bytes"
    if r.returncode != 0:
        return f"qemu-img convert failed (exit {r.returncode}): " + clean(" ".join(r.stderr.split())[-200:], False)
    return None
