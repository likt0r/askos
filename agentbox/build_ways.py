"""The two ways the steps of a Build that run Image code go (#258, ADR 0025): on the Host
(HostWay, the Setting build_vm off) or in throwaway build VMs (BuildVmWay, on, its default).
of() chooses one from the Setting, once per Build run (images._run, which hands it to every
Build of the run in images.RunInputs) and once per version check (versions._check); no other
code branches on the Setting for these steps. On Ubuntu Builds run only in build VMs
(ADR 0031), so of() refuses the Setting off there (build_vm_required). A way never falls back
to the other: with build_vm on, a build VM that cannot run fails the Build with its reason.

Each way has:

  setting          the Setting's value it stands for, which a Build's record keeps (`build_vm`)
  lacks()          what a Build run still lacks before its Builds can go this way, as a line for
                   its log (no checked build VM image yet), else None: the run runs the version
                   check first (images._pins), as for a missing pin
  require()        fails the run when it still lacks it (build_vm_no_image)
  build_container  the step build: podman build of the Build's container image into the Host's
                   storage as `tag`, its STEP lines the Build's progress; in build VMs the step
                   import as well (archive_import.import_image)
  make_disk        the step disk: bootc-image-builder makes the Build's disk from its checked
                   container image; in build VMs the Host takes its disk only as a new file of
                   its own (disk_take.take)
  count            the version check's count of Fedora package updates of an Image's current
                   Build: (number, error)

A build VM's failure (build_vm_run.Failed) becomes the Build's in BuildVmWay: with its stable
code when the Host lacks what a build VM needs (no KVM, no checked image, not enough memory),
else its reason as text (build_record.Failed).
"""
import os
import subprocess

from . import archive_import, build_podman, build_record, build_vm, build_vm_run, digests, disk_take, host_units, paths
from . import programs
from .build_record import Failed
from .errors import Fail, die
from .sanitize import clean

def disk_config(system_disk_gib):
    """bootc-image-builder's config.toml: the root filesystem at least the Setting
    system_disk_gib. The System disk holds the OS, the agent's home until the next Reset and
    /var; repositories, Container images, build caches and the agent's Podman storage are on
    the Data disk (ADR 0017)."""
    return f"""\
[[customizations.filesystem]]
mountpoint = "/"
minsize = "{system_disk_gib} GiB"
"""


STORAGE = archive_import.STORAGE
CHECK_UPDATE_SECONDS = paths.tunable("AGENTBOX_CHECK_UPDATE_SECONDS", 5 * 60)
# the version check as systemctl and journalctl take it
VERSION_CHECK = host_units.stem(host_units.VERSIONS)
# what dnf may write in the read-only container
CHECK_TMPFS = ("/var/cache", "/var/lib/dnf", "/var/log")


def of(setting, distribution):
    """The way of the Setting build_vm's value on this distribution (paths.DISTRIBUTION): in
    build VMs when it is on, else on the Host. On Ubuntu Builds run only in build VMs
    (ADR 0031), so the Setting off is refused there with build_vm_required, before anything of
    a Build or a count runs."""
    if not setting and distribution == "ubuntu":
        die("on Ubuntu Builds run only in build VMs", error="build_vm_required")
    return BuildVmWay() if setting else HostWay()


def updates_listed(text):
    """How many packages dnf check-update's output lists: one per line (name.arch, version,
    repository) up to its obsoletes."""
    names = set()
    for line in text.splitlines():
        if line.lower().startswith("obsolet"):
            break
        f = line.split()
        if len(f) == 3 and "." in f[0]:
            names.add(f[0])
    return len(names)


class HostWay:
    """The Setting build_vm off: podman as root on the Host runs every step."""
    setting = False

    def lacks(self):
        return None

    def require(self):
        pass

    def build_container(self, image, rec, tag, base_tag, build_args, containerfile, context, src, say):
        """podman build of `tag` with the build arguments `build_args` ([(name, value)]) after the
        one naming what it builds on: `base_tag`, the Base Build's container image (BASE), or
        for None the pinned fedora-bootc of the record (FEDORA_BOOTC, by its digest); from
        `containerfile` in the directory `context`, or, without one, from the Recipe's tar
        `context` on its standard input."""
        base = ("BASE", base_tag) if base_tag is not None else \
            ("FEDORA_BOOTC", digests.reference("fedora-bootc", rec["fedora_bootc_digest"]))
        # the version check pulled the pinned digest; never anything by its tag
        args = ["--pull=missing", "--no-cache"]
        for name, value in [base, *build_args]:
            args += ["--build-arg", f"{name}={value}"]
        args += ["-t", tag]
        if containerfile is None:
            build_podman.build(*args, "-", input=context, rec=rec)
        else:
            build_podman.build(*args, "-f", os.path.join(context, containerfile), context, rec=rec)

    def make_disk(self, image, build, tag, out, rec, src, say):
        """Create the Image's System disk from its checked container image: bootc-image-builder by
        its pinned digest, with the pristine fedora-bootc the Image is built on as the buildroot
        (--build-container), so the bootc that installs the Image, osbuild's stages and the tools
        that make the filesystems do not come from the Image."""
        builder = digests.reference("bootc-image-builder", rec["builder_digest"])
        buildroot, why = digests.instance("fedora-bootc", rec["fedora_bootc_digest"])
        if why:
            raise Failed(why)
        say(f"== {image}: all Safeguards present. Creating the disk ({builder}, buildroot {buildroot})")
        with open(os.path.join(out, "config.toml"), "w") as f:
            f.write(disk_config(rec["system_disk_gib"]))
        build_podman.run("run", "--rm", "--privileged", "--pull=missing", "--security-opt", "label=type:unconfined_t",
                         "-v", f"{out}:/output", "-v", f"{os.path.join(out, 'config.toml')}:/config.toml:ro",
                         "-v", f"{STORAGE}:{STORAGE}", builder, "--type", "qcow2", "--rootfs", "xfs",
                         "--build-container", buildroot, "--config", "/config.toml", tag,
                         timeout=2 * 3600, what="bootc-image-builder")
        disk = os.path.join(out, "qcow2", "disk.qcow2")
        if not os.path.isfile(disk):
            raise Failed("bootc-image-builder created no disk")
        os.chmod(disk, 0o644)
        os.replace(disk, build_record.build_file(image, build))

    def count(self, image, build, tag, say):
        """(number of Fedora package updates, error) for the container image `tag` of the
        Image: `dnf check-update` in a container from it on the Host, which exits 100 and lists
        one package per line (name.arch, version, repository) when there are updates."""
        name = f"agentbox-check-{image}"
        # left over from a check that was killed
        programs.quietly(["podman", "rm", "--force", "--ignore", name], 120)
        argv = ["podman", "run", "--rm", f"--name={name}", "--pull=never", "--cap-drop=all",
                "--security-opt=no-new-privileges", "--read-only", *(f"--tmpfs={d}" for d in CHECK_TMPFS),
                tag, "dnf", "-q", "check-update"]
        try:
            r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                               timeout=CHECK_UPDATE_SECONDS)
        except FileNotFoundError:
            return None, "podman is missing"
        except (OSError, subprocess.TimeoutExpired):
            programs.quietly(["podman", "rm", "--force", "--ignore", name], 120)
            return None, "dnf check-update: time limit exceeded"
        if r.returncode == 0:
            return 0, None
        if r.returncode != 100:
            tail = clean((r.stderr or "")[-300:], multiline=False).strip()
            return None, f"dnf check-update failed (exit {r.returncode})" + (f": {tail}" if tail else "")
        return updates_listed(r.stdout), None


class BuildVmWay:
    """The Setting build_vm on: each step that runs Image code in a throwaway build VM
    (build_vm_run.py), never on the Host."""
    setting = True

    def lacks(self):
        return None if build_vm.current() else "No checked build VM image yet"

    def require(self):
        if not build_vm.current():
            die("there is no checked build VM image: the version check could not fetch and check one "
                f"(systemctl start {VERSION_CHECK}; journalctl -u {VERSION_CHECK})", error="build_vm_no_image")

    @staticmethod
    def _failed(f):
        """A build VM's failure as the Build's: with its stable code when the Host lacks what a build
        VM needs (no KVM, no checked image, not enough memory), recorded with that code; else its
        reason as text."""
        return Fail(f.message, error=f.error, **f.params) if f.error else Failed(f.message)

    def build_container(self, image, rec, tag, base_tag, build_args, containerfile, context, src, say):
        """The podman build of HostWay.build_container in the Build's first build VM: the same
        build arguments, the same context (a Recipe's tar as it is), the images it builds on
        handed in from the Host's storage (the pinned fedora-bootc by its platform image, under
        a local name); its log in the Build's journal, its STEP lines the Build's progress. Then
        the image archive it hands out goes into the Host's storage as `tag`
        (archive_import.import_image, the step import), and is deleted with its output."""
        if base_tag is None:
            # the VM gets the platform image of the pin from the Host's storage, under a local name
            platform, why = digests.instance("fedora-bootc", rec["fedora_bootc_digest"])
            if why:
                raise Failed(why)
            local = build_vm_run.FEDORA_BOOTC.format(rec["build"])
            base, hand_in = ("FEDORA_BOOTC", local), [(platform, local)]
        else:
            base, hand_in = ("BASE", base_tag), [(base_tag, base_tag)]
        steps = build_podman.Steps()

        def seen(line):
            found = steps.take(line)
            if found:
                rec["progress"] = found
                build_record.save(rec)

        def take(archive):
            rec.update(step="import")
            build_record.save(rec)
            archive_import.import_image(image, rec["build"], archive, tag, say)

        job = {"tag": tag, "build_args": [[k, str(v)] for k, v in [base, *build_args]],
               "containerfile": containerfile}
        try:
            build_vm_run.build_image(image, rec["build"], job, context, hand_in, src, say, seen, take,
                                     rec["system_disk_gib"])
        except build_vm_run.Failed as f:
            raise self._failed(f) from None

    def make_disk(self, image, build, tag, out, rec, src, say):
        """The disk step in the Build's second build VM, offline (build_vm_run.make_disk): the image
        the Host checked, bootc-image-builder and the buildroot go in from the Host's storage, each
        by its platform image as the Host's own disk step names the buildroot, under local names;
        the same arguments and config.toml as on the Host. Its disk.qcow2 becomes the Build's disk
        only as a new file the Host's qemu-img writes (disk_take.take)."""
        builder, why = digests.instance("bootc-image-builder", rec["builder_digest"])
        if why:
            raise Failed(why)
        buildroot, why = digests.instance("fedora-bootc", rec["fedora_bootc_digest"])
        if why:
            raise Failed(why)
        say(f"== {image}: all Safeguards present. Creating the disk in a build VM ({builder}, buildroot {buildroot})")
        local_builder, local_root = build_vm_run.BUILDER.format(build), build_vm_run.FEDORA_BOOTC.format(build)
        job = {"tag": tag, "builder": local_builder, "buildroot": local_root,
               "config": disk_config(rec["system_disk_gib"])}
        hand_in = [(tag, tag), (builder, local_builder), (buildroot, local_root)]
        try:
            build_vm_run.make_disk(image, build, job, hand_in, src, say,
                                   lambda disk: disk_take.take(image, build, disk, out, say, rec["system_disk_gib"]),
                                   rec["system_disk_gib"])
        except build_vm_run.Failed as f:
            raise self._failed(f) from None

    def count(self, image, build, tag, say):
        """(number of Fedora package updates, error) for the container image `tag` of the Image's
        Build `build`: `dnf check-update` in a build VM (build_vm_run.count), never on the Host.
        None starts once a Build run waits for the run lock (build_vm_run.gives_way); it takes
        that lock without waiting: while a Build runs, the count is unknown, and a Build that
        starts meanwhile makes it give way."""
        if build_vm_run.gives_way():
            # a Build waits for the run lock: no count (in a build VM) starts any more
            return None, "a Build wants to run: the count gives way to it"
        with build_vm_run.count_lock() as mine:
            if not mine:
                return None, "a Build runs: no count in a build VM until the next check"
            if build_vm_run.gives_way():
                return None, "a Build wants to run: the count gives way to it"
            build_vm_run.leftovers(say)
            try:
                text = build_vm_run.count(image, build, tag, say)
            except build_vm_run.Failed as f:
                return None, clean(f.message, False)[:300]
            except (Fail, OSError) as e:
                return None, clean(e.message if isinstance(e, Fail) else f"{e.strerror or e}", False)[:300]
        return updates_listed(text), None
