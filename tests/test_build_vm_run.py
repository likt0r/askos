"""The build VMs of a Build (#144, ADR 0025, agentbox/build_vm_run.py), while the Setting build_vm
is on, its default: `podman build` in a throwaway VM, its image archive in an output directory
and imported by the Host under the Build's name, the Safeguard check, then the disk made by
bootc-image-builder in a second, offline VM, whose disk.qcow2 the Host checks and rewrites; their
logs in the Build's journal. The version check's package count in a build VM of its own
(CountTest), and no fallback to the Host when a build VM cannot run (HostTest). What a Build's
steps leave the same on both ways is tested once for both in test_build_ways.py.

The real CLI runs build-run as test_images.py does, with fakes on PATH as well for what a
build VM needs: systemd-run (virtiofsd's unit, fake_systemd_run.py), xorrisofs
(fake_xorrisofs.py), nft (the kernel's ruleset, fake_nft.py: by default KERNEL, a real nft's
listing of the rules agentbox regenerate writes), mkfs.ext4, mount and umount of the output
filesystem (fake_mount.py: the output directory stays a plain directory) and virsh's `create`,
which starts
fake_build_vm.py as the VM: it runs the real driver from the seed (vm/build-vm/build-vm-run of the Release) in a root of its own, with
the fake podman as the VM's podman, and its log reaches the Host through the log channel's
socket as QEMU's would. No test boots a VM.

Run from the repo root: python3 -m unittest discover -s tests
"""
import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_images import BUILDER_DIGEST, BUILDER_REF, FEDORA_REF, IMAGES, OLD, ImagesTest  # noqa: E402
from test_recipes import RecipeTest, archive, file  # noqa: E402
from real_cli import AGENTBOX, REPO, fake  # noqa: E402

sys.path.insert(0, REPO)
from agentbox import archive_import, build_vm, build_vm_run, build_ways, disk_take, generate, images, virsh  # noqa: E402

BUILD_VM = "var/lib/agentbox/build-vm"
IMAGE_44 = "Fedora-Cloud-Base-Generic-44-1.7.x86_64.qcow2"
RUN = "run/agentbox/build-vm"
# where fake_restorecon.py writes a label and agentbox reads it in tests: not security.selinux,
# which only the kernel's SELinux keeps
SELINUX_XATTR = "user.agentbox-test-selinux"
# `nft list chain inet agentbox_vm <chain>` of a real nft 1.1 with generate.nft_rules([]) loaded
# (in a user and network namespace of its own): its priority words, its merged ranges
KERNEL = {
    "input": "table inet agentbox_vm {\n\tchain input {\n"
             "\t\ttype filter hook input priority filter - 5; policy accept;\n"
             '\t\tiifname "abox-*" jump from_vm\n\t\tiifname "aboxbuild" jump from_build\n\t}\n}\n',
    "from_build": "table inet agentbox_vm {\n\tchain from_build {\n\t\tmeta nfproto ipv6 drop\n"
                  "\t\tip daddr { 10.77.0.1, 255.255.255.255 } udp dport 67 accept\n"
                  "\t\tip daddr 10.77.0.1 udp dport 53 accept\n"
                  "\t\tip daddr 10.77.0.1 tcp dport 53 accept\n\t\tdrop\n\t}\n}\n",
    "forward": "table inet agentbox_vm {\n\tchain forward {\n"
               "\t\ttype filter hook forward priority filter - 5; policy accept;\n"
               '\t\tiifname "aboxbuild" meta nfproto ipv6 drop\n'
               '\t\tiifname "aboxbuild" ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, '
               '169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.0.2.0/24, 192.168.0.0/16, 198.18.0.0/15, '
               '198.51.100.0/24, 203.0.113.0/24, 224.0.0.0/3 } drop\n'
               '\t\toifname "aboxbuild" ct state established,related accept\n\t\toifname "aboxbuild" drop\n'
               "\t}\n}\n",
}


class BuildVmTest(ImagesTest):
    """A Host that can run a build VM: KVM, the checked image, 16 GiB available, the VM network
    rules loaded; the switch on."""

    def setUp(self):
        self.env = {"AGENTBOX_BUILD_VM_MIN_FREE_BYTES": "0",
                    "AGENTBOX_BUILD_VM_OUT_BYTES": str(1 << 30), "AGENTBOX_BUILD_VM_DISK_OUT_BYTES": str(2 << 30),
                    "AGENTBOX_BUILD_IMPORT_RESERVE_BYTES": "0", "AGENTBOX_BUILD_DISK_RESERVE_BYTES": "0",
                    "AGENTBOX_BUILD_VM_WATCH_SECONDS": "1", "AGENTBOX_BUILD_VM_END_SECONDS": "10",
                    "AGENTBOX_BUILD_VM_DESTROY_SECONDS": "10"}
        super().setUp()
        fake(os.path.join(self.dir, "bin", "systemd-run"), "fake_systemd_run.py")
        fake(os.path.join(self.dir, "bin", "xorrisofs"), "fake_xorrisofs.py")
        fake(os.path.join(self.dir, "bin", "nft"), "fake_nft.py")
        fake(os.path.join(self.dir, "bin", "unshare"), "fake_unshare.py")
        fake(os.path.join(self.dir, "bin", "setpriv"), "fake_setpriv.py")
        for program in ("mkfs.ext4", "mount", "umount"):
            with open(os.path.join(self.dir, "bin", program), "w") as f:
                f.write(f'#!/bin/sh\nexec python3 "{os.path.join(REPO, "tests", "fake_mount.py")}" {program} "$@"\n')
            os.chmod(os.path.join(self.dir, "bin", program), 0o755)
        self.write(f"{BUILD_VM}/image.json", json.dumps({"name": IMAGE_44, "release": "44", "sha256": "0" * 64,
                                                         "checked": 1}))
        self.write(f"{BUILD_VM}/images/{IMAGE_44}", "{}")
        self.write("dev/kvm", "")
        self.write("proc/meminfo", "MemTotal:       33554432 kB\nMemAvailable:   16777216 kB\n")
        self.write("etc/agentbox/vm-input.nft", generate.nft_rules([]))
        # the Setting build_vm at its built-in default, on (ImagesTest stored it off)
        os.remove(self.path("etc/agentbox/settings.json"))

    def scenario(self, **s):
        s.setdefault("systemctl_active", ["agentbox-vmnet.service"])
        s.setdefault("nft_chains", KERNEL)
        super().scenario(**s)

    def environment(self):
        return {"PATH": os.path.join(self.dir, "bin") + ":" + os.environ["PATH"], "FAKE_VIRSH_DIR": self.dir,
                "AGENTBOX_SELINUX_XATTR": SELINUX_XATTR,
                "FAKE_DIR": self.dir, "AGENTBOX_ROOT": self.root, "LANG": "C.UTF-8", "TZ": "UTC", **self.env}

    def run_agentbox(self, *args):
        r = subprocess.run([AGENTBOX, *args], capture_output=True, text=True, env=self.environment(), timeout=120)
        return r.returncode, r.stdout, r.stderr

    def build_in_background(self, target="base"):
        p = subprocess.Popen([AGENTBOX, "build-run", target], env=self.environment(), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p

    def in_vm(self, target="base"):
        """A Build that ran in build VMs, however it ended: (its record, the output)."""
        code, out = self.build(target)
        new = self.newest(target)
        self.assertEqual(code, 0 if new["status"] == "ok" else 1, out)
        return new, out

    def ok_in_vm(self, target="base"):
        new, out = self.in_vm(target)
        self.assertEqual((new["status"], new["step"]), ("ok", "done"), out)
        return new, out

    def ident(self, image="base", build=None, step="build"):
        return f"{image}-{build or self.newest(image)['build']}-{step}"

    def guest(self, image="base", build=None, step="build"):
        """The fake VM's own root (fake_build_vm.py)."""
        return os.path.join(self.dir, "guest-buildvm-" + self.ident(image, build, step))

    def guest_podman(self, image="base", build=None, verb=None, step="build"):
        try:
            with open(os.path.join(self.guest(image, build, step), "calls.jsonl")) as f:
                calls = [json.loads(line) for line in f]
        except FileNotFoundError:
            return []
        return [c["argv"] for c in calls if c["cmd"] == "podman" and (verb is None or c["argv"][0] == verb)]

    def input_disk(self, image="base", build=None, step="build"):
        """{member: bytes} of the input disk the VM got."""
        with tarfile.open(os.path.join(self.guest(image, build, step), "input.raw")) as tar:
            return {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}

    def vm_args(self, step="build"):
        calls = [c["argv"] for c in self.calls("virt-install")
                 if c["argv"][c["argv"].index("--name") + 1].startswith("agentbox-buildvm-")
                 and c["argv"][c["argv"].index("--name") + 1].endswith(f"-{step}")]
        self.assertEqual(len(calls), 1)
        return calls[0]

    def hand_ins(self, ident):
        """skopeo copy of the images the build VM `ident` got, from the Host's storage."""
        return [c["argv"] for c in self.calls("skopeo") if c["argv"][0] == "copy"
                and c["argv"][2].startswith("containers-storage:") and f"/{ident}/" in c["argv"][3]]

    def imports(self):
        """skopeo copy of an image archive into the Host's storage: (argv, what it found of --tmpdir)."""
        return [(c["argv"], c.get("tmpdir")) for c in self.calls("skopeo") if c["argv"][:1] == ["--tmpdir"]]

    def creates(self):
        return [c["dom"] for c in self.calls("create")]

    def options(self, args, flag):
        return [args[i + 1] for i, a in enumerate(args) if a == flag]

    def leftover(self, ident):
        """What of the build VM `ident` is still on the Host."""
        return [p for p in (f"{BUILD_VM}/{ident}", f"{BUILD_VM}/out-{ident}", f"{BUILD_VM}/out-{ident}.img",
                            f"{RUN}/{ident}") if os.path.lexists(self.path(p))]

    def out(self, ident):
        return self.path(f"{BUILD_VM}/out-{ident}")

    def running_step(self):
        """The step of the newest Build's progress while it runs, else None."""
        if not os.path.isdir(self.path("var/lib/agentbox/builds")) or not any(
                n.startswith("base-") for n in os.listdir(self.path("var/lib/agentbox/builds"))):
            return None
        rec = self.build_record()
        return (rec.get("progress") or {}).get("step") if rec["status"] == "running" else None


class SettingTest(BuildVmTest):
    def test_by_default_builds_run_in_build_vms(self):
        new, _ = self.ok_in_vm()
        self.assertIs(new["build_vm"], True)
        self.assertEqual(self.podman("build"), [])
        self.assertEqual(len(self.guest_podman(verb="build")), 1)
        self.assertEqual(len(self.calls("create")), 2)        # the build VM, then the disk VM

    def test_with_build_vm_off_builds_run_on_the_host(self):
        self.ok("set-settings", "build_vm=false")
        self.built()
        new = self.newest()
        self.assertEqual((new["status"], new["build_vm"]), ("ok", False))
        self.assertEqual(len(self.podman("build")), 1)
        self.assertEqual([c for c in self.calls() if c["cmd"] in ("create", "systemd-run", "xorrisofs")], [])
        self.assertEqual([c for c in self.calls("skopeo") if c["argv"][0] == "copy"], [])

    def test_the_setting_is_read_at_the_start_of_each_run(self):
        self.ok("set-settings", "build_vm=false")
        self.built()
        self.ok("set-settings", "build_vm=true")
        new, _ = self.ok_in_vm()
        self.assertIs(new["build_vm"], True)
        self.assertEqual(len(self.podman("build")), 1)        # only the first, on the Host

    def test_on_ubuntu_a_stored_off_fails_the_build_and_never_runs_it_on_the_host(self):
        """ADR 0031: a stored off (written by hand or copied from another Host) is no way to
        build on the Host on Ubuntu, where Builds run only in build VMs."""
        self.write("etc/os-release", 'ID=ubuntu\nVERSION_ID="26.04"\n')
        self.write("etc/agentbox/settings.json", json.dumps({"build_vm": False}))
        code, out = self.build()
        self.assertEqual(code, 1, out)
        new = self.newest()
        self.assertEqual((new["status"], new["step"]), ("failed", "source"))
        self.assertEqual(new["error"], "on Ubuntu Builds run only in build VMs")
        self.assertIs(new["build_vm"], False)      # the Setting was read: it is off, not unknown
        self.assertIn("== No way to build: on Ubuntu Builds run only in build VMs", out)
        entry = self.activity()[-1]
        self.assertEqual((entry["AGENTBOX_ACTION"], entry["AGENTBOX_ERROR"]), ("build.failed", "build_vm_required"))
        # no podman build, no bootc-image-builder on the Host, no build VM either
        self.assertEqual(self.podman("build"), [])
        self.assertEqual([c for c in self.podman("run") if BUILDER_REF in c["argv"]], [])
        self.assertEqual([c for c in self.calls() if c["cmd"] in ("create", "systemd-run", "xorrisofs")], [])


    def test_a_run_keeps_the_way_it_chose_when_the_setting_changes_meanwhile(self):
        # chosen once at the run's start (build_ways.of): its later steps, the disk among them, go that way
        self.ok("set-settings", "build_vm=false")
        self.scenario(build_waits={"step": 1, "file": "go"})
        p = self.build_in_background()
        self.wait_for(lambda: ((self.overview()["base"]["running"] or {}).get("progress") or {}).get("step") == 1,
                      "no progress")
        self.ok("set-settings", "build_vm=true")
        open(os.path.join(self.dir, "go"), "w").close()
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        new = self.newest()
        self.assertEqual((new["status"], new["build_vm"]), ("ok", False))
        self.assertEqual(len(self.podman("build")), 1)
        self.assertEqual([c for c in self.calls() if c["cmd"] in ("create", "systemd-run", "xorrisofs")], [])

class BuildInVmTest(BuildVmTest):
    def test_the_podman_build_runs_in_the_build_vm_with_the_hosts_arguments(self):
        self.ok("set-settings", "package_min_age_days=5", "orca_version=1.4.250")
        new, out = self.in_vm()
        # nothing of the Build runs on the Host: no podman build there
        self.assertEqual(self.podman("build"), [])
        builds = self.guest_podman(verb="build")
        self.assertEqual(len(builds), 1)
        argv = builds[0]
        local = f"localhost/agentbox-input/fedora-bootc:{new['build']}"
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "--build-arg"],
                         [f"FEDORA_BOOTC={local}", "PACKAGE_MIN_AGE_DAYS=5", "ORCA_VERSION=1.4.250",
                          "PLAYWRIGHT_VERSION="])
        self.assertIn("--no-cache", argv)
        self.assertIn("--pull=never", argv)
        self.assertEqual(argv[argv.index("-t") + 1], f"localhost/agentbox/base:{new['build']}")
        self.assertEqual(argv[argv.index("-f") + 1], os.path.join(argv[-1], "vm", "Containerfile"))
        # the pinned fedora-bootc went in from the Host's storage, loaded under its local name
        self.assertEqual([argv[:3] for argv in self.hand_ins(self.ident())],
                         [["copy", "--quiet", f"containers-storage:{FEDORA_REF}"]])
        self.assertEqual(self.guest_podman(verb="load")[0][:2], ["load", "-i"])
        self.assertEqual(self.guest_podman(verb="pull"), [])
        # the record keeps the Host's values, not what the VM used
        self.assertEqual((new["package_min_age_days"], new["orca_version"]), (5, "1.4.250"))
        rec = self.build_record()
        self.assertEqual(rec["fedora_bootc_digest"], FEDORA_REF.split("@")[1])

    def test_the_host_imports_the_image_archive_under_the_builds_name_and_deletes_it(self):
        new, out = self.ok_in_vm()
        ident, tag = self.ident(), f"localhost/agentbox/base:{new['build']}"
        archive_path = os.path.join(self.out(ident), "image.oci.tar")
        self.assertEqual(self.guest_podman(verb="save")[0][:4], ["save", "--format", "oci-archive", "-o"])
        self.assertIn(f"== base: the build VM handed out its image archive ({archive_path})", out)
        # skopeo copy into the Host's storage under the name the Host chose; never podman load
        work = self.path(f"{BUILD_VM}/import-base-{new['build']}")
        self.assertEqual(self.imports(), [(["--tmpdir", f"{work}/tmp", "copy", "--quiet", f"oci:{work}/layout",
                                            f"containers-storage:{tag}"], {"exists": True, "mode": 0o700})])
        # skopeo read no tar: only the files root took out of the archive and checked, and the
        # index root wrote itself, naming the one manifest; all on the build VMs' filesystem, gone
        [call] = [c for c in self.calls("skopeo") if c["argv"][:1] == ["--tmpdir"]]
        [entry] = call["index"]["manifests"]
        self.assertEqual(sorted(entry), ["digest", "mediaType", "size"])
        blobs = sorted(f"blobs/sha256/{d}" for d in (entry["digest"].split(":")[1],))
        self.assertEqual(len(call["layout"]), 5)                  # manifest, config, layer
        self.assertEqual([f for f in call["layout"] if not f.startswith("blobs/sha256/")], ["index.json", "oci-layout"])
        self.assertIn(blobs[0], call["layout"])
        self.assertFalse(os.path.lexists(work))
        # in a network namespace of its own: nothing an archive names reaches anything
        self.assertEqual([c["argv"][:4] for c in self.calls("unshare") if "skopeo" in c["argv"]],
                         [["--net", "--", "skopeo", "--tmpdir"]])
        self.assertEqual([c["net"] for c in self.calls("skopeo") if c["argv"][:1] == ["--tmpdir"]], [False])
        self.assertEqual(self.podman("load"), [])
        self.assertTrue(os.path.isdir(self.image_store(tag)))
        # imported once the VM was gone and its output read-only, then the archive and its
        # output filesystem deleted
        calls = self.calls()
        remount = next(i for i, c in enumerate(calls) if c["cmd"] == "mount" and "remount" in c["argv"][1])
        skopeo = next(i for i, c in enumerate(calls) if c["cmd"] == "skopeo" and c["argv"][0] == "--tmpdir")
        umount = next(i for i, c in enumerate(calls) if c["cmd"] == "umount" and c["argv"] == [self.out(ident)])
        self.assertLess(remount, skopeo)
        self.assertLess(skopeo, umount)
        self.assertEqual(self.leftover(ident), [])
        self.assertEqual(self.leftover(self.ident(step="disk")), [])

    def test_an_archive_naming_another_image_is_imported_under_the_builds_name_only(self):
        """podman load would take the name from the archive: here the pinned fedora-bootc, which
        the next Builds start from and build their disks on."""
        with open(os.path.join(self.image_store(FEDORA_REF), "layers.json")) as f:
            pinned = f.read()
        self.scenario(build_vm={"names": FEDORA_REF})
        new, _ = self.ok_in_vm()
        self.assertEqual(self.imports()[0][0][5], f"containers-storage:localhost/agentbox/base:{new['build']}")
        with open(os.path.join(self.image_store(FEDORA_REF), "layers.json")) as f:
            self.assertEqual(f.read(), pinned)
        with open(os.path.join(self.image_store(f"localhost/agentbox/base:{new['build']}"), "layers.json")) as f:
            self.assertNotEqual(f.read(), pinned)

    def test_an_archive_is_refused_before_skopeo_gets_it(self):
        """The Host reads the archive's index and manifest first: an archive naming a URL for a
        layer would have root's skopeo fetch it (skopeo 1.22 does, from the Host), one of two
        images could be the wrong one, and what is no regular file or directory has no place
        in it."""
        for tamper, said in (("second_image", "it holds 2 images, not one"),
                             ("layer_urls", "its layer 1 names URLs to fetch it from"),
                             ("many_layers", "it has 129 layers, more than 128"),
                             ("media_type", "its layer 1 has the media type "
                                            "'application/vnd.oci.image.layer.nondistributable.v1.tar+gzip'"),
                             ("link_member", "it holds 'blobs/sha256/passwd', which is no regular file or directory"),
                             ("sparse_member", "it holds 'blobs/sha256/sparse', which is sparse"),
                             ("pax_sparse", "it holds 'blobs/sha256/pax-sparse', which is sparse"),
                             # Python's tarfile ends at the bad header, Go's reads on: nothing may follow
                             ("hidden_index", "it holds more after the end of its tar")):
            with self.subTest(tamper=tamper):
                self.forget_calls()
                self.scenario(build_vm={"tamper": tamper})
                new, _ = self.in_vm()
                self.assertEqual((new["status"], new["step"]), ("failed", "import"))
                self.assertEqual(new["error"], f"the build VM's image archive is refused: {said}")
                self.assertEqual(self.imports(), [])
                self.assertEqual(self.calls("skopeo-fetch"), [])          # nothing fetched, from anywhere
                self.assertEqual(self.creates(), [f"agentbox-buildvm-{self.ident()}"])
                self.assertEqual(self.current(), f"base-{OLD}.qcow2")
                self.assertEqual(self.leftover(self.ident()), [])
                time.sleep(1.1)

    def test_skopeo_gets_only_the_files_root_checked(self):
        """What else an archive holds never reaches skopeo."""
        self.scenario(build_vm={"tamper": "extra_member"})
        self.ok_in_vm()
        [call] = [c for c in self.calls("skopeo") if c["argv"][:1] == ["--tmpdir"]]
        self.assertNotIn("evil.txt", call["layout"])
        self.assertEqual(len(call["layout"]), 5)

    def test_an_import_that_fills_the_storage_is_stopped(self):
        """A layer can unpack to far more than its size: the free space is read while skopeo
        runs, and below the reserve skopeo is killed and what it left goes."""
        os.makedirs(self.path(BUILD_VM), exist_ok=True)
        st = os.statvfs(self.path(BUILD_VM))
        reserve = st.f_bavail * st.f_frsize - (100 << 20)
        self.env["AGENTBOX_BUILD_IMPORT_RESERVE_BYTES"] = str(reserve)
        self.scenario(import_fills=256 << 20)
        started = time.monotonic()
        new, _ = self.in_vm()
        self.assertLess(time.monotonic() - started, 50)            # not the fake's 60 s
        self.assertEqual((new["status"], new["step"]), ("failed", "import"))
        self.assertEqual(new["error"], f"the import of the build VM's image archive was stopped: less than {reserve} "
                                       f"bytes free under {self.path('var/lib/containers/storage')}")
        self.assertFalse(os.path.exists(self.image_store(f"localhost/agentbox/base:{new['build']}")))
        self.assertEqual(self.creates(), [f"agentbox-buildvm-{self.ident()}"])
        self.assertFalse(os.path.lexists(self.path(f"{BUILD_VM}/import-base-{new['build']}")))
        self.assertEqual(archive_import.IMPORT_FACTOR, 3)

    def test_without_room_to_import_the_archive_the_build_fails_before_skopeo(self):
        """skopeo unpacks the archive on the build VMs' filesystem and its layers into the Host's
        storage: room for the archive's size there, three times it in the storage, and the
        reserve on each (in a test both lie on one filesystem: the sum)."""
        self.env["AGENTBOX_BUILD_IMPORT_RESERVE_BYTES"] = str(1 << 60)
        new, _ = self.in_vm()
        self.assertEqual((new["status"], new["step"]), ("failed", "import"))
        m = re.fullmatch(r"not enough free space to import the build VM's image archive \((\d+) bytes, (\d+) of "
                         rf"them layers\): {re.escape(self.path(BUILD_VM))} needs (\d+) bytes free, has \d+",
                         new["error"])
        self.assertIsNotNone(m, new["error"])
        total, layers = int(m.group(1)), int(m.group(2))
        # the blobs' own sizes as root takes them out, not the archive's
        self.assertGreater(layers, 0)
        self.assertGreater(total, layers)
        self.assertEqual(int(m.group(3)), total + 3 * layers + (1 << 60))
        self.assertEqual(self.imports(), [])
        self.assertEqual(self.creates(), [f"agentbox-buildvm-{self.ident()}"])
        self.assertEqual(self.leftover(self.ident()), [])
        self.assertFalse(os.path.lexists(self.path(f"{BUILD_VM}/import-base-{new['build']}")))

    def test_a_failed_import_fails_the_build_and_deletes_the_archive(self):
        self.scenario(skopeo_import_fails=True)
        new, _ = self.in_vm()
        self.assertEqual((new["status"], new["step"]), ("failed", "import"))
        self.assertFalse(os.path.lexists(self.path(f"{BUILD_VM}/import-base-{new['build']}")))
        self.assertTrue(new["error"].startswith("the build VM's image archive cannot be imported"), new["error"])
        self.assertEqual(self.creates(), [f"agentbox-buildvm-{self.ident()}"])
        self.assertIn(["rmi", "--force", "--ignore", f"localhost/agentbox/base:{new['build']}"],
                      [c["argv"] for c in self.podman("rmi")])
        self.assertEqual(self.leftover(self.ident()), [])

    def test_the_output_directory_is_a_filesystem_of_its_own_mounted_read_only_once_the_vm_ended(self):
        """virtiofs has no quota: a filesystem of a fixed size bounds what the VM writes there,
        however fast; nothing changes it once the VM ended, and it goes after each build VM."""
        self.ok_in_vm()
        uid, gid = os.getuid(), os.getgid()
        mkfs = self.calls("mkfs.ext4")
        self.assertEqual(len(mkfs), 2)
        for call, step, size in zip(mkfs, ("build", "disk"), (1 << 30, 2 << 30)):
            ident = self.ident(step=step)
            image, out = self.out(ident) + ".img", self.out(ident)
            # one inode per MiB and a 64 MiB journal leave almost 2 GiB of the cap's 2 GiB extra
            # free, so the archive and the disk fit up to their caps
            self.assertEqual(call["argv"], ["-q", "-F", "-m", "0", "-i", "1048576", "-J", "size=64",
                                            "-E", f"root_owner={uid}:{gid}", image])
            self.assertEqual((call["file"]["size"], call["file"]["mode"]), (size, 0o600))
            self.assertLess(call["file"]["allocated"], 1 << 20)            # sparse
            mounts = [c["argv"] for c in self.calls("mount") if c["argv"][-1] == out]
            self.assertEqual(mounts, [["-t", "ext4", "-o", "loop,nosuid,nodev,noexec", image, out],
                                      ["-o", "remount,ro,nosuid,nodev,noexec", out]])
            self.assertIn([out], [c["argv"] for c in self.calls("umount")])
            self.assertEqual(self.leftover(ident), [])
        # the one inode per MiB and 64 MiB journal leave most of each extra 2 GiB free
        self.assertEqual(build_vm_run.limits("build", 30)["out_bytes"], 32 << 30)
        self.assertEqual(build_vm_run.limits("disk", 30)["out_bytes"], 36 << 30)
        # the read-only mount comes once virtiofsd's units were stopped and found inactive
        calls = self.calls()
        stop = next(i for i, c in enumerate(calls) if c["cmd"] == "systemctl" and c["argv"][0] == "stop")
        checked = next(i for i, c in enumerate(calls) if c["cmd"] == "systemctl" and c["argv"][0] == "is-active"
                       and c["argv"][-1].endswith("-build.socket"))
        remount = next(i for i, c in enumerate(calls) if c["cmd"] == "mount" and "remount" in c["argv"][1])
        self.assertLess(stop, checked)
        self.assertLess(checked, remount)

    def test_the_caps_and_the_room_a_build_vm_needs_follow_the_system_disk_setting(self):
        """#320: the archive cap is system_disk_gib, the disk cap that plus 4 GiB, each output
        filesystem 2 GiB more, and a build VM starts only with MIN_FREE besides: 42 GiB for the
        first and 46 GiB for the second at the default 30."""
        self.assertEqual(build_vm_run.MIN_FREE, 10 << 30)
        for gib in (10, 30, 500):
            with self.subTest(system_disk_gib=gib):
                self.assertEqual(build_vm_run.caps(gib), (gib << 30, (gib + 4) << 30))
                self.assertEqual(build_vm_run.limits("build", gib)["out_bytes"] + build_vm_run.MIN_FREE,
                                 (gib + 2 + 10) << 30)
                self.assertEqual(build_vm_run.limits("disk", gib)["out_bytes"] + build_vm_run.MIN_FREE,
                                 (gib + 4 + 2 + 10) << 30)
        self.assertEqual(build_vm_run.limits("build", 30)["out_bytes"] + build_vm_run.MIN_FREE, 42 << 30)
        self.assertEqual(build_vm_run.limits("disk", 30)["out_bytes"] + build_vm_run.MIN_FREE, 46 << 30)

    def test_without_room_for_the_output_filesystem_no_build_vm_starts(self):
        self.env["AGENTBOX_BUILD_VM_OUT_BYTES"] = str(1 << 60)
        new, _ = self.in_vm()
        self.assertEqual(new["error"], f"not enough free space under {self.path(BUILD_VM)} for a build VM and its "
                                       f"output: it needs {(1 << 60) >> 30} GiB more")
        # checked before anything is written, so nothing is handed in either
        self.assertEqual([c for c in self.calls("skopeo") if c["argv"][0] == "copy"], [])
        self.assertEqual(self.calls("qemu-img"), [])
        self.assertEqual(self.calls("create") + self.calls("mkfs.ext4"), [])
        self.assertEqual(self.leftover(self.ident()), [])

    def test_the_vm_is_a_transient_domain_of_fixed_size_that_nobody_logs_into(self):
        self.in_vm()
        ident = self.ident()
        args = self.vm_args("build")
        self.assertEqual(args[args.index("--name") + 1], f"agentbox-buildvm-{ident}")
        self.assertEqual(args[args.index("--memory") + 1], "8192")
        self.assertEqual(args[args.index("--vcpus") + 1], str(build_vm_run.vcpus()))
        self.assertEqual(self.options(args, "--cpu"), ["host-passthrough"])
        self.assertEqual(self.options(args, "--machine"), ["q35"])
        self.assertEqual(self.options(args, "--features"), ["acpi=on,apic=on"])
        self.assertEqual(self.options(args, "--events"), ["on_poweroff=destroy,on_reboot=destroy,on_crash=destroy"])
        self.assertEqual(self.options(args, "--memorybacking"), ["source.type=memfd,access.mode=shared"])
        self.assertEqual(self.options(args, "--memballoon"), ["none"])
        self.assertEqual(self.options(args, "--console"), ["none"])
        # no guest agent channel, no serial console, no fw_cfg, no graphics: only the log channel
        run = self.path(f"{RUN}/{ident}")
        self.assertEqual(self.options(args, "--channel"),
                         [f"unix,mode=bind,path={run}/log.sock,target.type=virtio,target.name=org.agentbox.build-log"])
        self.assertEqual(self.options(args, "--serial"), [])
        self.assertEqual(self.options(args, "--sysinfo"), [])
        self.assertEqual(self.options(args, "--graphics"), ["none"])
        self.assertEqual(self.options(args, "--network"), ["network=agentbox-build,mac=52:54:00:77:00:02,model=virtio"])
        self.assertEqual(self.options(args, "--filesystem"),
                         [f"type=mount,driver.type=virtiofs,source.socket={run}/virtiofs.sock,target.dir=agentbox-out"])
        work = self.path(f"{BUILD_VM}/{ident}")
        self.assertEqual(self.options(args, "--disk"), [
            f"path={work}/system.qcow2,format=qcow2,bus=virtio,target.dev=vda,cache=none,io=native,discard=unmap",
            f"path={work}/scratch.qcow2,format=qcow2,bus=virtio,target.dev=vdb,cache=none,io=native,discard=unmap,"
            "serial=agentbox-scratch",
            f"path={work}/input.raw,format=raw,bus=virtio,target.dev=vdc,readonly=on,serial=agentbox-build-input",
            f"path={work}/seed.iso,format=raw,bus=virtio,target.dev=vdd,readonly=on"])
        # started transient (create), never defined, and gone once it ended; then the second
        self.assertEqual(self.creates(), [f"agentbox-buildvm-{ident}", f"agentbox-buildvm-{self.ident(step='disk')}"])
        self.assertEqual([c for c in self.calls("define") if "buildvm" in c["dom"]], [])
        self.assertEqual(self.run_virsh("domstate", f"agentbox-buildvm-{ident}")[0], 1)

    def run_virsh(self, *args):
        r = subprocess.run(["python3", os.path.join(REPO, "tests", "fake_virsh.py"), *args], capture_output=True,
                           text=True, env=self.environment())
        return r.returncode, r.stdout, r.stderr

    def test_its_disks_are_new_a_copy_of_the_checked_image_and_an_empty_scratch_disk(self):
        self.in_vm()
        ident = self.ident()
        work = self.path(f"{BUILD_VM}/{ident}")
        # the system disk is the VM's own copy, grown, with no backing file: libvirt never hands the
        # checked image to QEMU's user
        self.assertEqual([c["argv"] for c in self.calls("qemu-img") if c["argv"][0] in ("create", "resize")
                          and f"/{ident}/" in c["argv"][4]], [
            ["resize", "-q", "-f", "qcow2", f"{work}/system.qcow2", "20G"],
            ["create", "-q", "-f", "qcow2", f"{work}/scratch.qcow2", "40G"]])
        self.assertFalse([c for c in self.calls("qemu-img") if "-b" in c["argv"]])
        self.assertEqual(self.mode(f"{BUILD_VM}/images/{IMAGE_44}"), 0o644)
        with open(self.path(f"{BUILD_VM}/images/{IMAGE_44}")) as f:
            self.assertEqual(f.read(), "{}")
        # the driver formats the scratch disk and makes it the VM's container storage
        with open(os.path.join(self.guest(), "calls.log")) as f:
            said = f.read().splitlines()
        scratch = os.path.join(self.guest(), "dev/disk/by-id/virtio-agentbox-scratch")
        storage = os.path.join(self.guest(), "var/lib/containers")
        # the new filesystem gets the SELinux labels of /var/lib/containers before podman uses it
        self.assertEqual(said[:3], [f"mkfs.btrfs -q -f {scratch}", f"mount {scratch} {storage}",
                                    f"restorecon -R {storage}"])
        self.assertIn(f"mount -t virtiofs agentbox-out {os.path.join(self.guest(), 'run/agentbox-out')}", said)
        self.assertFalse(os.path.exists(work))
        # root's alone while they were there (the input disk holds a Recipe); libvirt hands them to QEMU
        with open(os.path.join(self.guest(), "disk-modes.json")) as f:
            self.assertEqual(json.load(f), {"vda": 0o600, "vdb": 0o600, "vdc": 0o600, "vdd": 0o600})

    def test_the_seed_masks_sshd_creates_no_user_and_runs_the_releases_driver(self):
        self.in_vm()
        seed = os.path.join(self.guest(), "seed")
        call = self.calls("xorrisofs")[0]["argv"]
        self.assertEqual(call[call.index("-V") + 1], "cidata")
        with open(os.path.join(seed, "volume")) as f:
            self.assertEqual(f.read(), "cidata")
        for name in ("user-data", "build-vm-run"):
            with open(os.path.join(self.source, "vm", "build-vm", name)) as release, \
                    open(os.path.join(seed, name)) as got:
                self.assertEqual(got.read(), release.read())
        with open(os.path.join(seed, "meta-data")) as f:
            self.assertEqual(f.read(),
                             f"instance-id: agentbox-buildvm-{self.ident()}\nlocal-hostname: agentbox-build\n")
        with open(os.path.join(REPO, "vm", "build-vm", "user-data")) as f:
            lines = [l for l in f.read().splitlines() if l and not l.startswith("#")]
        self.assertEqual(lines[0], "users: []")
        self.assertIn("ssh_pwauth: false", lines)
        self.assertIn("package_upgrade: false", lines)
        self.assertIn("  - [systemctl, mask, --now, sshd.service, sshd.socket, qemu-guest-agent.service]", lines)
        self.assertIn("python3 -I /run/agentbox-seed/build-vm-run", "\n".join(lines))
        self.assertEqual(lines[lines.index("power_state:") + 1:], ["  mode: poweroff", "  delay: now",
                                                                    "  condition: true", "  timeout: 60"])
        # the driver ran from the seed, as root would
        with open(os.path.join(self.guest(), "driver.exit")) as f:
            self.assertEqual(f.read(), "0")

    def test_the_input_disk_holds_the_job_the_context_and_the_images_from_the_hosts_storage(self):
        new, _ = self.in_vm()
        disk = self.input_disk()
        self.assertEqual(sorted(disk), ["context.tar", "images/0.oci.tar", "job.json"])
        local = f"localhost/agentbox-input/fedora-bootc:{new['build']}"
        self.assertEqual(json.loads(disk["job.json"]), {
            "job": "build", "image": "base", "build": new["build"], "tag": f"localhost/agentbox/base:{new['build']}",
            "build_args": [["FEDORA_BOOTC", local], ["PACKAGE_MIN_AGE_DAYS", "2"], ["ORCA_VERSION", ""],
                           ["PLAYWRIGHT_VERSION", ""]],
            "containerfile": "vm/Containerfile", "images": [{"archive": "images/0.oci.tar", "name": local}]})
        with tarfile.open(fileobj=io.BytesIO(disk["context.tar"])) as tar:
            names = tar.getnames()
            with open(os.path.join(self.source, "vm", "Containerfile"), "rb") as f:
                self.assertEqual(tar.extractfile("vm/Containerfile").read(), f.read())
        self.assertIn("github-app/gh", names)
        with tarfile.open(fileobj=io.BytesIO(disk["images/0.oci.tar"])) as tar:
            index = json.loads(tar.extractfile("index.json").read())
        self.assertEqual(index["manifests"][0]["annotations"]["org.opencontainers.image.ref.name"], local)
        copy = self.hand_ins(self.ident())
        self.assertEqual(len(copy), 1)
        self.assertEqual(copy[0][3].rsplit(":", 2)[1:], [local.rsplit(":", 1)[0], new["build"]])
        # the VM loaded it under that name, no other, and built FROM it
        self.assertEqual([a[:2] for a in self.guest_podman()][:1], [["load", "-i"]])
        self.assertEqual(self.guest_podman(verb="tag"), [])
        self.assertTrue(os.path.isdir(os.path.join(self.guest(), "podman", re.sub(r"[^A-Za-z0-9_.-]", "_", local))))

    def test_virtiofsd_runs_as_its_own_user_with_every_guest_id_squashed(self):
        self.in_vm()
        ident = self.ident()
        argv = self.calls("systemd-run")[0]["argv"]
        run, out = self.path(f"{RUN}/{ident}"), self.out(ident)
        self.assertIn(f"--unit=agentbox-buildvm-{ident}", argv)
        self.assertIn("--property=User=agentbox-buildvm", argv)
        self.assertIn("--property=Group=agentbox-buildvm", argv)
        self.assertIn("--property=NoNewPrivileges=yes", argv)
        # systemd (root) makes the socket QEMU connects to; virtiofsd gets it as fd 3
        self.assertIn(f"--socket-property=ListenStream={run}/virtiofs.sock", argv)
        self.assertIn("--socket-property=SocketGroup=qemu", argv)
        self.assertIn("--socket-property=SocketMode=0660", argv)
        uid, gid = os.getuid(), os.getgid()    # agentbox-buildvm's, as a test can give no other
        # root of a user namespace that maps only agentbox-buildvm, every guest id squashed onto it
        self.assertEqual(argv[argv.index("--") + 1:], [
            "/usr/libexec/virtiofsd", "--fd=3", f"--shared-dir={out}", "--sandbox=namespace",
            f"--uid-map=:0:{uid}:1:", f"--gid-map=:0:{gid}:1:",
            "--translate-uid=squash-guest:0:0:4294967295", "--translate-gid=squash-guest:0:0:4294967295"])
        # its units stopped once the VM ended
        stops = [c["argv"] for c in self.calls("systemctl") if c["argv"][0] == "stop"]
        self.assertIn(["stop", f"agentbox-buildvm-{ident}.socket", f"agentbox-buildvm-{ident}.service"], stops)

    def test_ubuntu_gives_virtiofsds_socket_the_group_that_reads_qemus_files(self):
        self.write("etc/os-release", 'ID=ubuntu\nVERSION_ID="26.04"\n')
        self.selinux()
        self.in_vm()
        argv = self.calls("systemd-run")[0]["argv"]
        self.assertIn("--socket-property=SocketGroup=agentbox-qemu", argv)
        # AppArmor's Host: no SELinux context, no label, even with selinuxfs
        self.assertEqual([a for a in argv if "SELinux" in a], [])
        self.assertEqual(self.calls("restorecon"), [])

    def selinux(self, enforcing=True, loaded=True):
        """SELinux enabled on this Fedora Host (selinuxfs's enforce file), and its context file:
        a plain file takes any context, as the kernel takes one the loaded policy knows; without
        the module, a file the kernel refuses a context with, as selinuxfs does (EINVAL), which
        /proc/self/oom_score_adj does for anything but a number."""
        fake(os.path.join(self.dir, "bin", "restorecon"), "fake_restorecon.py")
        self.write("sys/fs/selinux/enforce", "1" if enforcing else "0")
        context = self.path("sys/fs/selinux/context")
        if os.path.lexists(context):
            os.remove(context)
        if loaded:
            self.write("sys/fs/selinux/context", "")
        else:
            os.symlink("/proc/self/oom_score_adj", context)

    def test_with_selinux_virtiofsd_runs_in_the_domain_a_build_vms_qemu_may_connect_to(self):
        """selinux/agentbox.te: svirt_t may connect to agentbox_virtiofsd_t, which systemd gives
        the socket too. No "-" in front: a transient unit would keep it as part of the context
        (UserProbeTest)."""
        self.selinux()
        self.ok_in_vm()
        argv = self.calls("systemd-run")[0]["argv"]
        self.assertEqual([a for a in argv if "SELinux" in a],
                         ["--property=SELinuxContext=system_u:system_r:agentbox_virtiofsd_t:s0"])
        self.assertLess(argv.index("--property=SELinuxContext=system_u:system_r:agentbox_virtiofsd_t:s0"),
                        argv.index("--"))

    def test_with_selinux_each_run_directory_is_labelled_before_virtiofsd_starts(self):
        """restorecon gives RUN/<id> the module's file context (qemu_var_run_t), where QEMU may
        make and use sockets; once per build VM, before systemd-run makes the socket in it."""
        self.selinux()
        self.ok_in_vm()
        new = self.newest("base")
        order = [c["cmd"] for c in self.calls() if c["cmd"] in ("restorecon", "systemd-run")]
        self.assertEqual(order, ["restorecon", "systemd-run"] * 2)
        self.assertEqual([c["argv"] for c in self.calls("restorecon")],
                         [[self.path(f"{RUN}/{self.ident(build=new['build'], step=step)}")] for step in ("build", "disk")])

    def test_without_selinux_nothing_is_labelled_and_the_unit_has_no_context(self):
        """SELinux disabled (no selinuxfs): no restorecon, no SELinuxContext=."""
        fake(os.path.join(self.dir, "bin", "restorecon"), "fake_restorecon.py")
        self.ok_in_vm()
        self.assertEqual(self.calls("restorecon"), [])
        self.assertEqual([a for c in self.calls("systemd-run") for a in c["argv"] if "SELinux" in a], [])

    def test_without_the_policy_module_loaded_no_build_vm_starts(self):
        """Enforcing or permissive: the unit's context would be no context the kernel takes, so
        the Build fails before anything is made, with its code in Activity."""
        for enforcing in (True, False):
            with self.subTest(enforcing=enforcing):
                self.forget_calls()
                self.selinux(enforcing=enforcing, loaded=False)
                new, out = self.in_vm()
                self.assertEqual((new["status"], new["step"]), ("failed", "build"))
                self.assertTrue(new["error"].startswith(
                    "the SELinux policy module agentbox is not in the loaded policy, so no build VM's QEMU may "
                    "connect to its virtiofsd: sudo dnf reinstall agentbox installs it"), new["error"])
                entry = self.activity()[-1]
                self.assertEqual((entry["AGENTBOX_ACTION"], entry["AGENTBOX_ERROR"]),
                                 ("build.failed", "selinux_module_missing"))
                self.assertEqual(self.calls("create") + self.calls("systemd-run") + self.calls("restorecon"), [])
                time.sleep(1.1)        # the next Build gets another id

    def test_a_restorecon_that_fails_stops_the_build_vm_only_where_selinux_enforces(self):
        self.scenario(restorecon_fails=True)
        self.selinux(enforcing=True)
        new, out = self.in_vm()
        self.assertEqual(new["status"], "failed")
        self.assertIn("restorecon of the build VM's run directory", new["error"])
        self.assertEqual(self.calls("systemd-run"), [])
        time.sleep(1.1)
        self.selinux(enforcing=False)
        new, out = self.ok_in_vm()
        self.assertIn("SELinux is permissive, so the build VM starts anyway", out)
        self.assertEqual(len(self.calls("systemd-run")), 2)

    def test_a_run_directory_restorecon_left_without_the_modules_label_counts_as_its_failure(self):
        """restorecon succeeds but changes nothing where the loaded policy has no such file
        context: the label read back decides, as for a restorecon that fails."""
        self.scenario(restorecon_unchanged=True)
        self.selinux(enforcing=True)
        new, out = self.in_vm()
        self.assertEqual(new["status"], "failed")
        self.assertIn("is not labelled qemu_var_run_t after restorecon (unlabelled)", new["error"])
        self.assertEqual(self.calls("systemd-run"), [])
        time.sleep(1.1)
        self.selinux(enforcing=False)
        new, out = self.ok_in_vm()
        self.assertIn("not labelled qemu_var_run_t after restorecon (unlabelled): the loaded policy lacks the file "
                      "context of the policy module agentbox; SELinux is permissive, so the build VM starts anyway", out)

    def test_the_label_is_read_from_the_kernels_selinux_attribute(self):
        """security.selinux as the machine running the test keeps it, read back from a run
        directory restorecon left as it was; skips where SELinux labels nothing."""
        try:
            label = os.getxattr(self.dir, "security.selinux")
        except OSError:
            self.skipTest("no SELinux label here")
        kind = label.rstrip(b"\0").decode().split(":")[2]
        self.env["AGENTBOX_SELINUX_XATTR"] = "security.selinux"
        self.scenario(restorecon_unchanged=True)
        self.selinux(enforcing=True)
        new, out = self.in_vm()
        self.assertEqual(new["status"], "failed")
        self.assertIn(f"is not labelled qemu_var_run_t after restorecon ({kind})", new["error"])

    def test_a_policy_type_other_than_targeted_is_named_instead_of_a_reinstall(self):
        """The package installs the module into the targeted policy only."""
        self.selinux(loaded=False)
        self.write("etc/selinux/config", "SELINUX=enforcing\nSELINUXTYPE=mls\n")
        new, out = self.in_vm()
        self.assertTrue(new["error"].startswith(
            "the SELinux policy module agentbox is not in the loaded policy, so no build VM's QEMU may connect to "
            "its virtiofsd: the Host's SELinux policy type is mls (SELINUXTYPE in /etc/selinux/config), and the "
            "package installs the module for targeted only"), new["error"])

    def test_the_log_reaches_the_builds_journal_cleaned_with_vm_in_front(self):
        self.scenario(build_vm={"lines": ["boot \x1b[31mred\x07 done\r\n", "x" * 5000 + "\n"]})
        new, out = self.in_vm()
        lines = out.splitlines()
        self.assertIn("vm: boot [31mred done", lines)
        self.assertIn("vm: " + "x" * 4096, lines)
        self.assertIn("vm: " + "x" * (5000 - 4096), lines)
        self.assertIn("vm: build-vm: running podman build", lines)
        self.assertIn("vm: STEP 1/", out)
        self.assertIn("vm: build-vm: done", lines)

    def test_a_failure_in_the_vm_fails_the_build_with_its_reason(self):
        self.scenario(build_vm={"podman": {"podman_fails": {"build": ["localhost/agentbox/base:"]}}})
        new, out = self.in_vm()
        self.assertEqual(new["status"], "failed")
        self.assertEqual(new["error"], "in the build VM: podman build failed (exit 1)")
        self.assertIn("vm: build-vm: failed: podman build failed (exit 1)", out)
        self.assertEqual(self.leftover(self.ident()), [])
        entry = self.activity()[-1]
        self.assertEqual(entry["AGENTBOX_ACTION"], "build.failed")

    def test_a_vm_without_a_result_fails_the_build(self):
        self.scenario(build_vm={"driver": False, "lines": ["kernel panic\n"]})
        new, out = self.in_vm()
        self.assertEqual(new["error"], "the build VM ended without a result (result.json; see its lines in this log)")
        self.assertIn("vm: kernel panic", out)
        self.assertEqual(self.leftover(self.ident()), [])

    def test_a_link_or_a_second_link_instead_of_the_archive_is_refused(self):
        for tamper in ("symlink", "hardlink"):
            with self.subTest(tamper=tamper):
                self.scenario(build_vm={"tamper": tamper})
                new, _ = self.in_vm()
                self.assertTrue(new["error"].startswith("the build VM handed out no image archive"), new["error"])
                self.assertEqual(self.leftover(self.ident()), [])
                time.sleep(1.1)        # the next Build gets another id


class UserProbeTest(unittest.TestCase):
    """The SELinuxContext= of virtiofsd's transient unit as a real systemd keeps it: a transient
    unit takes the value as it is (systemd's dbus-execute.c), "-" included, which only a unit
    file's parser strips. Asks the user's own systemd manager (systemd-run --user) for a unit
    of /bin/true with that property, and reads it back over D-Bus, where systemctl show would
    print a "-" either way. Skips where there is no user manager to ask (CI)."""

    def test_a_transient_unit_keeps_the_context_without_a_dash(self):
        if not (shutil.which("systemd-run") and shutil.which("busctl") and shutil.which("systemctl")):
            self.skipTest("no systemd-run, busctl or systemctl")
        env = {**os.environ, "LC_ALL": "C"}
        if subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, env=env,
                          timeout=30).returncode != 0:
            self.skipTest("no systemd user manager")
        vm = build_vm_run.names("base", "20260101-1530", system_disk_gib=30)
        with mock.patch.object(build_vm_run, "selinux", lambda: True):
            argv = build_vm_run.virtiofsd_argv(vm, (os.getuid(), os.getgid()))
        given = [a.removeprefix("--property=") for a in argv if a.startswith("--property=SELinuxContext=")]
        self.assertEqual(len(given), 1)
        unit = f"agentbox-selinux-probe-{os.getpid()}-{time.monotonic_ns()}.service"
        self.addCleanup(lambda: [subprocess.run(["systemctl", "--user", verb, unit], capture_output=True, timeout=30)
                                 for verb in ("stop", "reset-failed")])
        # whether /bin/true starts depends on the machine's SELinux; the property is kept either way
        subprocess.run(["systemd-run", "--user", "--quiet", f"--unit={unit}", "--remain-after-exit",
                        f"--property={given[0]}", "/bin/true"], capture_output=True, env=env, timeout=30)
        r = subprocess.run(["busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                            "org.freedesktop.systemd1.Manager", "GetUnit", "s", unit],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        path = r.stdout.split('"')[1]
        r = subprocess.run(["busctl", "--user", "get-property", "org.freedesktop.systemd1", path,
                            "org.freedesktop.systemd1.Service", "SELinuxContext"],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), f'(bs) false "{build_vm_run.SELINUX_CONTEXT}"')


class NetworkTest(BuildVmTest):
    def test_the_build_network_is_nat_ipv4_with_one_dhcp_host_started_but_not_autostarted(self):
        self.in_vm()
        xml = [c["xml"] for c in self.calls("net-define") if c["net"] == "agentbox-build"][0]
        self.assertIn("<forward mode='nat'/>", xml)
        self.assertIn("<bridge name='aboxbuild' stp='on' delay='0'/>", xml)
        self.assertIn("<ip address='10.77.0.1' netmask='255.255.255.0'>", xml)
        self.assertIn("<host mac='52:54:00:77:00:02' ip='10.77.0.2'/>", xml)
        self.assertNotIn("ipv6", xml)
        self.assertNotIn("dnsmasq:option", xml)      # no address=/#/: names resolve as on the Host
        self.assertEqual([c["net"] for c in self.calls("net-start")], ["agentbox-build"])
        self.assertEqual([c for c in self.calls("net-autostart") if c["net"] == "agentbox-build"], [])
        # the next build VM finds it running and leaves it
        self.forget_calls()
        time.sleep(1.1)
        self.in_vm()
        self.assertEqual(self.calls("net-define") + self.calls("net-start"), [])

    def test_the_build_network_exists_only_while_build_vm_is_on(self):
        self.in_vm()
        self.forget_calls()
        out = self.ok("set-settings", "build_vm=false")
        self.assertIn("network agentbox-build of the build VMs removed (build_vm is off)", out)
        self.assertEqual([(c["cmd"], c["net"]) for c in self.calls() if c["cmd"] in ("net-destroy", "net-undefine")],
                         [("net-destroy", "agentbox-build"), ("net-undefine", "agentbox-build")])
        # every later apply of the Settings (as regenerate) finds it gone
        self.forget_calls()
        self.assertNotIn("removed", self.ok("set-settings", "builds_kept=4"))
        self.assertEqual(self.calls("net-undefine"), [])
        # a network of that name that is not the build network stays
        self.scenario(networks={"agentbox-build": {"active": True, "autostart": True,
                                                   "xml": "<network><name>agentbox-build</name>"
                                                          "<bridge name='virbr9'/></network>"}})
        self.assertNotIn("removed", self.ok("set-settings", "builds_kept=5"))
        self.assertEqual(self.calls("net-undefine"), [])

    def test_the_build_network_stays_while_a_build_vm_may_use_it(self):
        """Turned off while a Build or a count holds the run lock (it read build_vm on): the
        network stays until the next apply."""
        self.in_vm()
        self.forget_calls()
        import fcntl
        os.makedirs(self.path("var/lib/agentbox/locks/var/lib/agentbox"), exist_ok=True)
        lock = os.open(self.path("var/lib/agentbox/locks/var/lib/agentbox/build-run.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertNotIn("removed", self.ok("set-settings", "build_vm=false"))
            self.assertEqual(self.calls("net-destroy") + self.calls("net-undefine"), [])
        finally:
            os.close(lock)
        self.assertIn("network agentbox-build of the build VMs removed", self.ok("set-settings", "builds_kept=4"))
        self.assertEqual([c["net"] for c in self.calls("net-undefine")], ["agentbox-build"])

    def test_removing_the_build_network_is_best_effort(self):
        """libvirt failing while build_vm is off fails no set-settings and no regenerate: the
        Settings are saved, a warning says so, the next apply tries again."""
        self.in_vm()
        self.scenario(net_info_fails=True)
        code, out, err = self.run_agentbox("set-settings", "build_vm=false")
        self.assertEqual(code, 0, err)
        self.assertIn("build_vm: true -> false", out)
        self.assertIn("agentbox: the network agentbox-build of the build VMs was not removed: ", err)
        self.assertIn("the next regenerate tries again", err)
        self.assertEqual(json.loads(self.read("etc/agentbox/settings.json"))["build_vm"], False)
        self.scenario(net_info_fails=False)
        self.assertIn("network agentbox-build of the build VMs removed", self.ok("set-settings", "builds_kept=4"))

    def test_an_existing_build_network_that_is_not_running_is_started(self):
        self.scenario(networks={"agentbox-build": {"active": False, "autostart": False,
                                                   "xml": build_vm_run.network_xml()}})
        self.in_vm()
        self.assertEqual(self.calls("net-define"), [])
        self.assertEqual([c["net"] for c in self.calls("net-start")], ["agentbox-build"])
        self.assertEqual(self.creates()[0], f"agentbox-buildvm-{self.ident()}")

    def test_an_existing_network_of_that_name_must_be_the_build_network(self):
        ours = build_vm_run.network_xml()
        for what, xml in (
                ("another network", "<network>\n  <name>agentbox-build</name>\n  <bridge name='virbr9'/>\n"
                                    "  <ip address='192.168.9.1' netmask='255.255.255.0'/>\n</network>"),
                ("a wider netmask", ours.replace("255.255.255.0", "255.255.0.0")),
                ("a second address", ours.replace("</network>", "  <ip address='192.168.9.1' prefix='24'/>\n"
                                                                "</network>")),
                ("IPv6", ours.replace("</network>", "  <ip family='ipv6' address='fd00::1' prefix='64'/>\n"
                                                    "</network>")),
                ("routed", ours.replace("mode='nat'", "mode='route'"))):
            with self.subTest(what=what):
                self.forget_calls()
                self.scenario(networks={"agentbox-build": {"active": True, "autostart": True, "xml": xml}})
                new, _ = self.in_vm()
                self.assertTrue(new["error"].startswith("the network agentbox-build is not the build network"),
                                new["error"])
                self.assertEqual(self.calls("create"), [])
                time.sleep(1.1)

    def test_the_rules_let_the_build_network_reach_only_dhcp_and_dns_of_the_host(self):
        rules = generate.nft_rules([]).splitlines()
        self.assertIn('    iifname "aboxbuild" jump from_build', rules[rules.index("  chain input {"):])
        start = rules.index("  chain from_build {") + 1
        chain = rules[start:rules.index("  }", start)]
        self.assertEqual(chain, ["    meta nfproto ipv6 drop",
                                 "    ip daddr { 10.77.0.1, 255.255.255.255 } udp dport 67 accept",
                                 "    ip daddr 10.77.0.1 udp dport 53 accept",
                                 "    ip daddr 10.77.0.1 tcp dport 53 accept", "    drop"])
        start = rules.index("  chain forward {") + 1
        chain = rules[start:rules.index("  }", start)]
        self.assertEqual(chain[0], "    type filter hook forward priority -5; policy accept")
        self.assertIn('    iifname "aboxbuild" meta nfproto ipv6 drop', chain)
        blocked = next(l for l in chain if "ip daddr {" in l)
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16",
                    "127.0.0.0/8", "224.0.0.0/4", "240.0.0.0/4", "0.0.0.0/8"):
            self.assertIn(net, blocked)
        self.assertTrue(blocked.startswith('    iifname "aboxbuild" ') and blocked.endswith(" drop"))
        # nothing reaches a build VM that it did not ask for
        self.assertEqual(chain[-2:], ['    oifname "aboxbuild" ct state established,related accept',
                                      '    oifname "aboxbuild" drop'])
        # the VM networks' own rules do not match the build network's bridge
        self.assertIn('    iifname "abox-*" jump from_vm', rules)
        self.assertNotRegex("aboxbuild", r"^abox-")

    def test_the_build_networks_drops_cover_every_special_purpose_range_that_is_not_global(self):
        """IANA's IPv4 Special-Purpose Address Registry, the blocks it marks not globally
        reachable, and multicast: no build VM reaches them, whatever the Host's LAN is."""
        blocked = [ipaddress.IPv4Network(n) for n in build_vm_run.BLOCKED]
        for block in ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
                      "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.168.0.0/16", "198.18.0.0/15",
                      "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32"):
            with self.subTest(block=block):
                self.assertTrue(any(ipaddress.IPv4Network(block).subnet_of(n) for n in blocked))
        # and nothing the internet routes, where public registries are
        for network in blocked:
            self.assertFalse(network.is_global and not network.is_multicast, network)

    def test_the_check_reads_a_set_of_one_element_nft_lists_without_braces(self):
        forward = KERNEL["forward"]
        start, end = forward.index("ip daddr {"), forward.index(" drop\n", forward.index("ip daddr {"))
        listings = {**KERNEL, "forward": forward[:start] + "ip daddr 0.0.0.0/0" + forward[end:]}
        self.assertIsNone(build_vm_run.rules_problem(listings, home_network="0.0.0.0/0"))
        self.assertIsNotNone(build_vm_run.rules_problem(listings))

    def test_the_build_networks_drops_cover_the_home_network_of_the_host_setup(self):
        def blocked(home):
            rules = generate.nft_rules([], home_network=home).splitlines()
            line = next(l for l in rules if 'iifname "aboxbuild" ip daddr {' in l)
            return line.split("{", 1)[1].split("}", 1)[0].replace(",", " ").split()
        self.assertEqual(blocked(None), list(build_vm_run.BLOCKED))
        # a home network the internet routes too (ADR 0025: nothing of the home network)
        self.assertEqual(blocked("81.2.3.0/24"), [*build_vm_run.BLOCKED, "81.2.3.0/24"])
        # one inside a blocked range adds nothing; one around blocked ranges replaces them, so
        # nft never sees overlapping intervals
        self.assertEqual(blocked("192.168.1.0/24"), list(build_vm_run.BLOCKED))
        wide = blocked("192.0.0.0/16")
        self.assertIn("192.0.0.0/16", wide)
        self.assertNotIn("192.0.0.0/24", wide)
        self.assertNotIn("192.0.2.0/24", wide)

    def network_mode(self, home="81.2.3.0/24", bind="81.2.3.8"):
        self.write("etc/agentbox/host.json", json.dumps({"mode": "network", "bind": bind, "web_port": 8800,
                                                         "home_network": home}))

    def test_regenerate_writes_the_home_network_into_the_build_networks_drops(self):
        self.network_mode()
        self.ok("regenerate")
        with open(self.path("etc/agentbox/vm-input.nft")) as f:
            written = f.read()
        line = next(l for l in written.splitlines() if 'iifname "aboxbuild" ip daddr {' in l)
        self.assertEqual(line, next(l for l in generate.nft_rules([], home_network="81.2.3.0/24").splitlines()
                                    if 'iifname "aboxbuild" ip daddr {' in l))
        self.assertIn(", 81.2.3.0/24 } drop", line)

    def test_no_build_vm_starts_while_the_kernel_lets_it_reach_the_home_network(self):
        self.network_mode()
        self.scenario(nft_chains=KERNEL)
        new, _ = self.in_vm()
        self.assertEqual(new["error"], "the build network's rules are not loaded in the kernel: the chain forward "
                                       "is not the build network's (sudo agentbox regenerate; systemctl restart "
                                       "agentbox-vmnet)")
        self.assertEqual(self.calls("create"), [])
        time.sleep(1.1)
        self.forget_calls()
        self.scenario(nft_chains={**KERNEL, "forward": KERNEL["forward"].replace(
            " } drop\n", ", 81.2.3.0/24 } drop\n")})
        self.ok_in_vm()

    def test_without_the_rules_loaded_in_the_kernel_no_build_vm_starts(self):
        """Written is not loaded: the check asks nft for the chains in the kernel."""
        forward = KERNEL["forward"]
        for broken, chains, said in (
                ("no chains", {}, "the chain input is not loaded"),
                ("no jump",
                 {**KERNEL, "input": KERNEL["input"].replace('\t\tiifname "aboxbuild" jump from_build\n', "")},
                 "the input chain does not send the build network to from_build"),
                ("a rule missing", {**KERNEL, "from_build": KERNEL["from_build"].replace("\t\tdrop\n", "")},
                 "the chain from_build is not the build network's"),
                ("a range missing", {**KERNEL, "forward": forward.replace(" 192.168.0.0/16,", "")},
                 "the chain forward is not the build network's"),
                ("a wider accept", {**KERNEL, "from_build": KERNEL["from_build"].replace(
                    "10.77.0.1, 255.255.255.255", "10.77.0.0/24, 255.255.255.255")},
                 "the chain from_build is not the build network's"),
                ("not hooked", {**KERNEL, "forward": forward.replace("hook forward", "hook output")},
                 "the chain forward is not hooked into forward")):
            with self.subTest(broken=broken):
                self.forget_calls()
                self.scenario(nft_chains=chains)
                new, _ = self.in_vm()
                self.assertEqual(new["error"], f"the build network's rules are not loaded in the kernel: {said} "
                                               "(sudo agentbox regenerate; systemctl restart agentbox-vmnet)")
                self.assertEqual(self.calls("create"), [])
                time.sleep(1.1)
        self.assertEqual(self.calls("nft")[0]["argv"], ["list", "chain", "inet", "agentbox_vm", "input"])

    @unittest.skipUnless(shutil.which("nft") and shutil.which("unshare") and subprocess.run(
        ["unshare", "-rn", "true"], capture_output=True).returncode == 0, "needs nft and user namespaces")
    def test_the_rules_regenerate_writes_pass_the_check_as_a_real_nft_lists_them(self):
        """Not in the claims: it skips itself where unprivileged namespaces are not allowed."""
        rules = os.path.join(self.dir, "rules.nft")
        with open(rules, "w") as f:
            f.write(generate.nft_rules([]))
        script = f"nft -f {rules} && " + " && ".join(
            f"nft list chain inet agentbox_vm {c} > {os.path.join(self.dir, c)}.txt" for c in KERNEL)
        self.assertEqual(subprocess.run(["unshare", "-rn", "sh", "-c", script]).returncode, 0)
        listings = {}
        for chain in KERNEL:
            with open(os.path.join(self.dir, f"{chain}.txt")) as f:
                listings[chain] = f.read()
        self.assertIsNone(build_vm_run.rules_problem(listings))
        self.assertIsNotNone(build_vm_run.rules_problem({**listings, "forward": listings["forward"].replace(
            "10.0.0.0/8, ", "")}))


    @unittest.skipUnless(shutil.which("nft") and shutil.which("unshare") and subprocess.run(
        ["unshare", "-rn", "true"], capture_output=True).returncode == 0, "needs nft and user namespaces")
    def test_the_home_network_in_the_drops_passes_the_check_as_a_real_nft_lists_them(self):
        """A home network the internet routes, one inside a blocked range and one around
        blocked ranges: a real nft loads each, and the check finds exactly the build network's
        drops, the home network among them. Not in the claims: it skips itself where
        unprivileged namespaces are not allowed."""
        # 0.0.0.0/0, a set of one element, nft lists without braces
        for home in ("81.2.3.0/24", "192.168.1.0/24", "192.0.0.0/16", "0.0.0.0/0"):
            with self.subTest(home=home):
                rules = os.path.join(self.dir, "rules.nft")
                with open(rules, "w") as f:
                    f.write(generate.nft_rules([], home_network=home))
                script = f"nft -f {rules} && " + " && ".join(
                    f"nft list chain inet agentbox_vm {c} > {os.path.join(self.dir, c)}.txt" for c in KERNEL)
                self.assertEqual(subprocess.run(["unshare", "-rn", "sh", "-c", script]).returncode, 0)
                listings = {}
                for chain in KERNEL:
                    with open(os.path.join(self.dir, f"{chain}.txt")) as f:
                        listings[chain] = f.read()
                self.assertIsNone(build_vm_run.rules_problem(listings, home_network=home))
                if home == "81.2.3.0/24":
                    # the check tells a forward chain without the home network
                    self.assertIsNotNone(build_vm_run.rules_problem(listings))
                    self.assertIsNotNone(build_vm_run.rules_problem(
                        {**listings, "forward": listings["forward"].replace("81.2.3.0/24", "81.2.3.0/25")},
                        home_network=home))

    @unittest.skipUnless(all(shutil.which(p) for p in ("nft", "unshare", "nsenter", "ip", "ping")) and subprocess.run(
        ["unshare", "-rn", "true"], capture_output=True).returncode == 0, "needs nft, iproute2, ping and user namespaces")
    def test_a_ufw_route_opening_does_not_widen_the_build_networks_chains(self):
        """With real packets: a ufw-like forward base chain that accepts everything from
        aboxbuild (what `ufw route allow in on aboxbuild` makes) and the build network's chains
        in one namespace, a build VM's side and a LAN's side in two more. Without the build
        network's chains a ping from the build VM's side reaches a private address; with them it
        no longer does, nor the Host setup's home network when that is a network the internet
        routes, while another public address still answers: their drop comes first (priority
        -5, before ufw's 0) and is final. Not in the claims: it skips itself where unprivileged
        namespaces are not allowed."""
        ufw_like = ("table inet ufw_like {\n  chain forward {\n"
                    "    type filter hook forward priority filter; policy drop;\n"
                    '    iifname "aboxbuild" accept\n    oifname "aboxbuild" ct state established,related accept\n'
                    "  }\n}\n")
        script = os.path.join(self.dir, "packets.sh")
        with open(script, "w") as f:
            f.write("""set -e
probe() { if nsenter -t "$A" -n ping -n -c1 -W1 "$1" >/dev/null 2>&1; then echo "$1 answers"; else echo "$1 dropped"; fi; }
ip link add aboxbuild type veth peer name vm0
ip link add lan0 type veth peer name lan1
unshare -n sleep 60 & A=$!
unshare -n sleep 60 & B=$!
trap 'kill $A $B' EXIT
for p in $A $B; do
  until [ "$(readlink /proc/$p/ns/net)" != "$(readlink /proc/self/ns/net)" ]; do :; done
done
ip link set vm0 netns $A
ip link set lan1 netns $B
ip addr add 10.77.0.1/24 dev aboxbuild; ip link set aboxbuild up
ip addr add 192.168.1.1/24 dev lan0; ip addr add 81.2.3.1/24 dev lan0; ip addr add 9.9.9.1/24 dev lan0
ip link set lan0 up
nsenter -t $A -n sh -c 'ip addr add 10.77.0.2/24 dev vm0; ip link set vm0 up; ip route add default via 10.77.0.1'
nsenter -t $B -n sh -c 'ip addr add 192.168.1.2/24 dev lan1; ip addr add 81.2.3.2/24 dev lan1; ip addr add 9.9.9.2/24 dev lan1; ip link set lan1 up; ip route add default via 192.168.1.1'
echo 1 > /proc/sys/net/ipv4/ip_forward
nft -f "$1"
echo ufw-only; probe 192.168.1.2
nft -f "$2"
echo with-build; probe 192.168.1.2; probe 81.2.3.2; probe 9.9.9.2
nft list chain inet agentbox_vm forward
""")
        for home, public_home in ((None, "answers"), ("81.2.3.0/24", "dropped")):
            with self.subTest(home=home):
                ufw, build = os.path.join(self.dir, "ufw.nft"), os.path.join(self.dir, "build.nft")
                with open(ufw, "w") as f:
                    f.write(ufw_like)
                with open(build, "w") as f:
                    f.write(generate.nft_rules([], home_network=home))
                r = subprocess.run(["unshare", "-rn", "sh", script, ufw, build], capture_output=True, text=True,
                                   timeout=120)
                self.assertEqual(r.returncode, 0, r.stderr)
                said, _, listing = r.stdout.partition("table inet agentbox_vm")
                self.assertEqual(said.split(), ["ufw-only", "192.168.1.2", "answers",
                                                "with-build", "192.168.1.2", "dropped", "81.2.3.2", public_home,
                                                "9.9.9.2", "answers"])
                # the build network's chain hooks in before ufw's
                self.assertIn("type filter hook forward priority filter - 5; policy accept;", listing)


class HostTest(BuildVmTest):
    def test_without_kvm_a_checked_image_or_enough_memory_no_build_vm_starts(self):
        """With build_vm on, a Build never falls back to the Host: it fails with what the Host
        lacks, in Activity by its stable code."""
        for missing, said, code, step in (
                ("kvm", "the Host has no KVM (/dev/kvm): no build VM can run", "build_vm_no_kvm", "build"),
                ("image", "there is no checked build VM image: the version check could not fetch and check one",
                 "build_vm_no_image", "pins"),
                ("memory", "not enough free memory for a build VM: it needs 8 GiB, the Host has 8191 MiB available",
                 "build_vm_memory", "build")):
            with self.subTest(missing=missing):
                if missing == "kvm":
                    os.remove(self.path("dev/kvm"))
                elif missing == "image":
                    self.write("dev/kvm", "")
                    os.remove(self.path(f"{BUILD_VM}/image.json"))
                else:
                    self.write(f"{BUILD_VM}/image.json", json.dumps({"name": IMAGE_44, "release": "44",
                                                                     "sha256": "0" * 64, "checked": 1}))
                    self.write("proc/meminfo", "MemTotal:       33554432 kB\nMemAvailable:    8387584 kB\n")
                new, out = self.in_vm()
                self.assertTrue(new["error"].startswith(said), new["error"])
                self.assertEqual((new["status"], new["step"]), ("failed", step))
                entry = self.activity()[-1]
                self.assertEqual((entry["AGENTBOX_ACTION"], entry["AGENTBOX_ERROR"]), ("build.failed", code))
                self.assertEqual(self.calls("create") + self.calls("systemd-run") + self.calls("net-define"), [])
                self.assertEqual(self.podman("build"), [])      # no fallback to the Host
                if missing == "memory":
                    self.assertEqual((entry["AGENTBOX_ERROR_PARAM_NEEDED_MIB"],
                                      entry["AGENTBOX_ERROR_PARAM_AVAILABLE_MIB"]), ("8192", "8191"))
                if missing == "image":
                    # without a checked image, the run first runs the version check, as for a missing pin
                    self.assertIn("== No checked build VM image yet: running the version check first", out)
                    self.assertIn(["start", "agentbox-versions-fetch.service"],
                                  [c["argv"] for c in self.calls("systemctl")])
                time.sleep(1.1)

    def test_on_ubuntu_without_kvm_or_enough_memory_a_build_fails_without_falling_back(self):
        """ADR 0031 amends ADR 0025 but not this: with build_vm on, Ubuntu fails as Fedora does."""
        self.write("etc/os-release", 'ID=ubuntu\nVERSION_ID="26.04"\n')
        for missing, said, code in (
                ("kvm", "the Host has no KVM (/dev/kvm): no build VM can run", "build_vm_no_kvm"),
                ("memory", "not enough free memory for a build VM: it needs 8 GiB, the Host has 8191 MiB available",
                 "build_vm_memory")):
            with self.subTest(missing=missing):
                self.scenario()
                if missing == "kvm":
                    os.remove(self.path("dev/kvm"))
                else:
                    self.write("dev/kvm", "")
                    self.write(f"{BUILD_VM}/image.json", json.dumps({"name": IMAGE_44, "release": "44",
                                                                     "sha256": "0" * 64, "checked": 1}))
                    self.write("proc/meminfo", "MemTotal:       33554432 kB\nMemAvailable:    8387584 kB\n")
                new, out = self.in_vm()
                self.assertTrue(new["error"].startswith(said), new["error"])
                self.assertEqual((new["status"], new["step"]), ("failed", "build"))
                entry = self.activity()[-1]
                self.assertEqual((entry["AGENTBOX_ACTION"], entry["AGENTBOX_ERROR"]), ("build.failed", code))
                self.assertEqual(self.podman("build"), [])      # no fallback to the Host
                time.sleep(1.1)


class LimitTest(BuildVmTest):
    def test_a_vm_that_says_nothing_is_destroyed_after_the_boot_limit(self):
        self.env["AGENTBOX_BUILD_VM_BOOT_SECONDS"] = "2"
        self.scenario(build_vm={"boots": False})
        new, _ = self.in_vm()
        ident = self.ident()
        self.assertEqual(new["error"], "the build VM did not boot: no line on its log channel within 2 s")
        self.assertEqual([c["dom"] for c in self.calls("destroy")], [f"agentbox-buildvm-{ident}"])
        self.assertEqual(self.leftover(ident), [])

    def test_a_vm_beyond_its_time_limit_is_destroyed(self):
        self.env["AGENTBOX_BUILD_VM_SECONDS"] = "3"
        self.scenario(build_vm={"podman": {"build_waits": {"step": 1, "file": "never"}}})
        new, out = self.in_vm()
        self.assertEqual(new["error"], "the build VM's time limit of 3 s is exceeded")
        self.assertIn("vm: STEP 1/", out)
        self.assertEqual([c["dom"] for c in self.calls("destroy")], [f"agentbox-buildvm-{self.ident()}"])
        self.assertEqual(self.leftover(self.ident()), [])

    def test_a_vm_that_fills_its_output_directory_is_destroyed(self):
        self.env["AGENTBOX_BUILD_VM_OUT_BYTES"] = str(64 << 10)
        self.scenario(build_vm={"out_files": {"big": 1 << 20}, "podman": {"build_waits": {"step": 1, "file": "never"}}})
        new, _ = self.in_vm()
        self.assertEqual(new["error"], f"the build VM wrote more than {64 << 10} bytes into its output directory")
        self.assertEqual(len(self.calls("destroy")), 1)
        self.assertEqual(self.leftover(self.ident()), [])

    def test_what_lies_deep_in_the_output_directory_counts(self):
        self.env["AGENTBOX_BUILD_VM_OUT_BYTES"] = str(64 << 10)
        self.scenario(build_vm={"out_deep": {"depth": 20, "bytes": 1 << 20},
                                "podman": {"build_waits": {"step": 1, "file": "never"}}})
        new, _ = self.in_vm()
        self.assertEqual(new["error"], f"the build VM wrote more than {64 << 10} bytes into its output directory")
        self.assertEqual(self.leftover(self.ident()), [])

    def test_directories_nested_too_deep_end_the_vm(self):
        """3000 deep: deeper than a path can name, which a walk by paths would skip."""
        self.scenario(build_vm={"out_deep": {"depth": 3000, "bytes": 100 << 10},
                                "podman": {"build_waits": {"step": 1, "file": "never"}}})
        new, _ = self.in_vm()
        self.assertEqual(new["error"], "the build VM nested directories deeper than 32 in its output directory")
        self.assertEqual(len(self.calls("destroy")), 1)
        self.assertEqual(self.leftover(self.ident()), [])

    def test_too_many_files_in_the_output_directory_end_the_vm(self):
        self.env["AGENTBOX_BUILD_VM_OUT_ENTRIES"] = "50"
        self.scenario(build_vm={"out_many": 51, "podman": {"build_waits": {"step": 1, "file": "never"}}})
        new, _ = self.in_vm()
        self.assertEqual(new["error"], "the build VM made more than 50 files and directories in its output directory")

    def test_empty_lines_count_toward_the_log_cap(self):
        self.env["AGENTBOX_BUILD_VM_LOG_BYTES"] = "2000"
        self.scenario(build_vm={"lines": ["\n"] * 100})
        new, out = self.in_vm()
        self.assertEqual(out.count("the build VM wrote more than 2000 bytes to its log; its further lines are "
                                   "not kept"), 1)
        self.assertEqual(out.splitlines().count("vm: "), 2000 // 64)

    def test_a_log_beyond_its_cap_is_cut_with_one_note(self):
        self.env["AGENTBOX_BUILD_VM_LOG_BYTES"] = "2000"
        self.scenario(build_vm={"lines": [f"line {n:03} " + "y" * 40 + "\n" for n in range(100)]})
        new, out = self.in_vm()
        lines = out.splitlines()
        self.assertIn("vm: line 000 " + "y" * 40, lines)
        self.assertNotIn("vm: line 099 " + "y" * 40, lines)
        # the cap is the first build VM's: only the second's "done" is kept
        self.assertEqual(lines.count("vm: build-vm: done"), 1)
        self.assertLess(lines.index("agentbox: the build VM wrote more than 2000 bytes to its log; its further lines "
                                    "are not kept"), lines.index("vm: build-vm: done"))
        self.assertIn("vm: build-vm: running bootc-image-builder", lines)
        self.assertEqual(out.count("the build VM wrote more than 2000 bytes to its log; its further lines are "
                                   "not kept"), 1)
        # the Build itself goes on, its progress too
        self.assertEqual(new["status"], "ok")
        rec = self.build_record()
        self.assertEqual(rec["progress"]["step"], rec["progress"]["steps"])

    def test_too_little_free_space_on_the_host_ends_the_vm(self):
        """Room at the start (for the output filesystem and the rest), then the VM takes it."""
        os.makedirs(self.path(BUILD_VM), exist_ok=True)
        st = os.statvfs(self.path(BUILD_VM))
        free = st.f_bavail * st.f_frsize
        self.env["AGENTBOX_BUILD_VM_MIN_FREE_BYTES"] = str(free - (100 << 20))
        self.env["AGENTBOX_BUILD_VM_OUT_BYTES"] = str(1 << 20)
        self.scenario(build_vm={"out_space": 256 << 20, "podman": {"build_waits": {"step": 1, "file": "never"}}})
        new, _ = self.in_vm()
        self.assertEqual(new["error"], f"less than {free - (100 << 20)} bytes free under {self.path(BUILD_VM)}")
        self.assertEqual(len(self.calls("destroy")), 1)
        self.assertEqual(self.leftover(self.ident()), [])


class InterruptionTest(BuildVmTest):
    def test_stopping_the_build_destroys_the_vm_and_stops_virtiofsd(self):
        self.scenario(build_vm={"podman": {"build_waits": {"step": 1, "file": "never"}}})
        p = self.build_in_background()
        self.wait_for(lambda: self.running_step() == 1, "the VM's first step")
        rec = self.build_record()
        ident = self.ident(build=rec["build"])
        p.send_signal(signal.SIGTERM)          # systemctl stop of the Build's unit
        p.wait(timeout=60)
        self.assertNotEqual(p.returncode, 0)
        rec = self.build_record(build=rec["build"])
        self.assertEqual((rec["status"], rec["error"]), ("failed", "interrupted"))
        self.assertEqual([c["dom"] for c in self.calls("destroy")], [f"agentbox-buildvm-{ident}"])
        stops = [c["argv"] for c in self.calls("systemctl") if c["argv"][0] == "stop"]
        self.assertIn(["stop", f"agentbox-buildvm-{ident}.socket", f"agentbox-buildvm-{ident}.service"], stops)
        self.assertEqual(self.leftover(ident), [])

    def test_a_virtiofsd_that_still_runs_after_the_teardown_fails_the_build(self):
        self.scenario(systemctl_active=["agentbox-vmnet.service", "agentbox-buildvm-*.service"])
        new, out = self.in_vm()
        unit = f"agentbox-buildvm-{self.ident()}.service"
        self.assertEqual(new["error"], f"{unit} still runs after the build VM's teardown; its output is not taken")
        self.assertIn(f"Still running after the build VM's teardown: {unit}", out)
        self.assertEqual(self.leftover(self.ident()), [])          # no archive handed on

    def test_a_domain_that_survives_the_teardown_fails_the_build(self):
        self.env["AGENTBOX_BUILD_VM_END_SECONDS"] = "2"
        self.env["AGENTBOX_BUILD_VM_DESTROY_SECONDS"] = "2"
        self.scenario(build_vm={"stays": True}, build_vm_survives_destroy=True)
        new, _ = self.in_vm()
        domain = f"agentbox-buildvm-{self.ident()}"
        self.assertEqual(new["error"], f"the domain {domain} still runs after the build VM's teardown; its output is "
                                       "not taken")
        self.assertEqual([c["dom"] for c in self.calls("destroy")], [domain])
        self.assertEqual(self.leftover(self.ident()), [])

    def test_an_image_named_out_dash_leaves_nothing_behind_either(self):
        """out-x-<build>-build is the work directory of the Image out-x and reads as the output
        directory of the Image x as well: both are cleaned up, nothing of either is left."""
        ident = "out-x-20260101-000000-build"
        self.write(f"{BUILD_VM}/{ident}/system.qcow2", "")         # killed after its run directory went
        self.scenario(vms={f"buildvm-{ident}": {"defined": True, "state": "running"}})
        self.ok("set-settings", "build_vm=false")
        out = self.built()
        self.assertEqual(self.leftover(ident), [])
        self.assertEqual([c["dom"] for c in self.calls("destroy")], [f"agentbox-buildvm-{ident}"])
        self.assertIn(f"Removed what the build VM agentbox-buildvm-{ident} left", out)
        # what x would have left, had it left anything, says nothing
        self.assertNotIn("agentbox-buildvm-x-20260101-000000-build left", out)

    def test_an_output_filesystem_that_cannot_be_unmounted_is_said(self):
        self.scenario(mount_fails=["umount"], build_vm={"podman": {"podman_fails": {"build": ["localhost/"]}}})
        new, out = self.in_vm()
        self.assertIn(f"umount of {self.out(self.ident())} failed: umount: failed (fake)", out)
        self.assertEqual(new["error"], "in the build VM: podman build failed (exit 1)")

    def test_the_build_units_stop_timeout_covers_the_teardown(self):
        """systemctl stop sends SIGTERM; the run then destroys the VM, stops virtiofsd and unmounts
        the output before it marks the Build failed. systemd's SIGKILL after TimeoutStopSec would
        leave the transient domain running, so the timeout covers every wait of the teardown."""
        worst = (4 * virsh.TIMEOUT              # virsh: state, destroy, state after the wait, state again
                 + build_vm_run.DESTROY_WAIT + build_vm_run.STOP_SECONDS + 2 * build_vm_run.CHECK_SECONDS
                 + build_vm_run.UMOUNT_SECONDS)
        self.assertEqual(build_vm_run.TEARDOWN_SECONDS, worst)
        stop = re.search(r"^TimeoutStopSec=(\d+)s$", generate.BUILD_SERVICE_TEXT, re.MULTILINE)
        self.assertGreaterEqual(int(stop.group(1)), worst + 60)

    def test_the_next_run_removes_what_a_killed_run_left(self):
        ident = "base-20260101-000000-build"
        for rel in (f"{BUILD_VM}/{ident}/system.qcow2", f"{BUILD_VM}/out-{ident}/image.oci.tar",
                    f"{RUN}/{ident}/log.sock", f"{BUILD_VM}/import-base-20260101-000000/oci/index.json"):
            self.write(rel, "")
        self.scenario(vms={f"buildvm-{ident}": {"defined": True, "state": "running"}})
        self.ok("set-settings", "build_vm=false")       # whatever the next run does
        out = self.built()
        self.assertEqual(self.leftover(ident), [])
        self.assertIn(f"Removed what the build VM agentbox-buildvm-{ident} left", out)
        self.assertFalse(os.path.lexists(self.path(f"{BUILD_VM}/import-base-20260101-000000")))
        self.assertIn("Removed what the import import-base-20260101-000000 left", out)
        self.assertEqual([c["dom"] for c in self.calls("destroy")], [f"agentbox-buildvm-{ident}"])
        stops = [c["argv"] for c in self.calls("systemctl") if c["argv"][0] == "stop"]
        self.assertIn(["stop", f"agentbox-buildvm-{ident}.socket", f"agentbox-buildvm-{ident}.service"], stops)
        # the checked image stays
        self.assertTrue(os.path.isfile(self.path(f"{BUILD_VM}/images/{IMAGE_44}")))
        self.assertTrue(os.path.isfile(self.path(f"{BUILD_VM}/image.json")))


def convert_argv(argv):
    """qemu-img's argv as setpriv gets it."""
    return ["qemu-img", *argv]


class DiskVmTest(BuildVmTest):
    def test_a_build_in_build_vms_ends_with_its_disk_as_the_current_build(self):
        new, out = self.ok_in_vm()
        build = new["build"]
        tag = f"localhost/agentbox/base:{build}"
        self.assertEqual(self.current(), f"base-{build}.qcow2")
        self.assertEqual(self.mode(f"{IMAGES}/base-{build}.qcow2"), 0o644)
        with open(self.path(f"{IMAGES}/base-{build}.qcow2")) as f:
            disk = json.load(f)
        self.assertEqual(disk["built-from"], tag)
        # the two build VMs, one after the other; nothing of the Build ran on the Host
        self.assertEqual(self.creates(), [f"agentbox-buildvm-{self.ident()}", f"agentbox-buildvm-{self.ident(step='disk')}"])
        self.assertEqual(self.podman("build") + self.podman("run"), [])
        # the record, the Safeguards and Activity of an ok Build: test_build_ways, on both ways
        self.assertIn("== base: the disk is made in the offline build VM", out)
        for step in ("build", "disk"):
            self.assertEqual(self.leftover(self.ident(step=step)), [])
        self.assertEqual(os.listdir(self.path(RUN)), [])
        self.assertEqual(images.STEPS, ("pins", "source", "build", "import", "check", "disk", "done"))

    def test_the_disk_vm_has_no_network_device(self):
        _, out = self.ok_in_vm()
        args = self.vm_args("disk")
        self.assertEqual(self.options(args, "--network"), ["none"])
        self.assertEqual(self.options(args, "--channel"), [
            f"unix,mode=bind,path={self.path(RUN)}/{self.ident(step='disk')}/log.sock,target.type=virtio,"
            "target.name=org.agentbox.build-log"])
        self.assertIn(f"== Build VM agentbox-buildvm-{self.ident(step='disk')} started (8 GiB, {build_vm_run.vcpus()} "
                      "vCPUs, no network device)", out)
        # the build network is neither checked nor started for it: nft and net-start ran for the
        # first build VM only
        calls = self.calls()
        second = next(i for i, c in enumerate(calls) if c["cmd"] == "create" and c["dom"].endswith("-disk"))
        prepared = max(i for i, c in enumerate(calls[:second]) if c["cmd"] == "create")
        self.assertEqual([c["cmd"] for c in calls[prepared + 1:] if c["cmd"] in ("nft", "net-start", "net-define")], [])
        self.assertEqual(build_vm_run.DISK_SECONDS, 2 * 3600)

    def test_the_disk_vm_runs_bootc_image_builder_on_the_checked_image_from_the_hosts_storage(self):
        new, _ = self.ok_in_vm()
        build, ident = new["build"], self.ident(step="disk")
        tag = f"localhost/agentbox/base:{build}"
        builder, root = f"localhost/agentbox-input/bootc-image-builder:{build}", f"localhost/agentbox-input/fedora-bootc:{build}"
        disk = self.input_disk(step="disk")
        self.assertEqual(sorted(disk), ["images/0.oci.tar", "images/1.oci.tar", "images/2.oci.tar", "job.json"])
        self.assertEqual(json.loads(disk["job.json"]), {
            "job": "disk", "image": "base", "build": build, "tag": tag, "builder": builder, "buildroot": root,
            "config": build_ways.disk_config(30),
            "images": [{"archive": f"images/{n}.oci.tar", "name": name} for n, name in enumerate((tag, builder, root))]})
        # the image the Host imported and checked, not the first VM's archive; the pinned images
        # by their platform images, from the Host's storage
        work = self.path(f"{BUILD_VM}/{ident}")
        self.assertEqual([a[2:] for a in self.hand_ins(ident)], [
            [f"containers-storage:{tag}", f"oci-archive:{work}/image-0.oci.tar:{tag}"],
            [f"containers-storage:{BUILDER_REF}", f"oci-archive:{work}/image-1.oci.tar:{builder}"],
            [f"containers-storage:{FEDORA_REF}", f"oci-archive:{work}/image-2.oci.tar:{root}"]])
        [run] = self.guest_podman(verb="run", step="disk")
        storage = os.path.join(self.guest(step="disk"), "var/lib/containers/storage")
        out = os.path.join(self.guest(step="disk"), "var/lib/containers/agentbox-build/output")
        config = os.path.join(self.guest(step="disk"), "var/lib/containers/agentbox-build/config.toml")
        self.assertEqual(run, ["run", "--rm", "--privileged", "--pull=never", "--security-opt", "label=type:unconfined_t",
                               "-v", f"{out}:/output", "-v", f"{config}:/config.toml:ro",
                               "-v", f"{storage}:/var/lib/containers/storage", builder, "--type", "qcow2",
                               "--rootfs", "xfs", "--build-container", root, "--config", "/config.toml", tag])
        self.assertEqual(self.guest_podman(verb="pull", step="disk"), [])
        with open(os.path.join(self.guest(step="disk"), "driver.exit")) as f:
            self.assertEqual(f.read(), "0")

    def test_a_build_uses_the_system_disk_setting_and_records_it(self):
        """#320: read once at the run's start; the root filesystem's minsize and the caps follow
        it, and the record keeps it."""
        self.ok("set-settings", "system_disk_gib=20")
        del self.env["AGENTBOX_BUILD_VM_OUT_BYTES"]
        del self.env["AGENTBOX_BUILD_VM_DISK_OUT_BYTES"]
        self.env["AGENTBOX_BUILD_VM_MIN_FREE_BYTES"] = "0"
        new, _ = self.ok_in_vm()
        self.assertEqual((new["system_disk_gib"], self.build_record()["system_disk_gib"]), (20, 20))
        # the archive's cap is 20 GiB, the disk's 24, each output filesystem 2 GiB more
        self.assertEqual([c["file"]["size"] for c in self.calls("mkfs.ext4")], [22 << 30, 26 << 30])
        job = json.loads(self.input_disk(step="disk")["job.json"])
        self.assertEqual(job["config"], build_ways.disk_config(20))
        self.assertIn('minsize = "20 GiB"', job["config"])

    def test_a_rejected_build_stops_before_the_disk_vm(self):
        os.remove(os.path.join(self.source, "vm/files/usr/lib/agentbox/hooks/pre-push"))
        new, out = self.in_vm()
        self.assertEqual(new["status"], "rejected")
        self.assertTrue(any(p.startswith("Git: /usr/lib/agentbox/hooks/pre-push is missing") for p in new["problems"]))
        # the check read the imported image; no disk VM, no disk
        self.assertEqual(len(self.imports()), 1)
        self.assertEqual(self.creates(), [f"agentbox-buildvm-{self.ident()}"])
        self.assertNotIn("the disk is made", out)
        self.assertEqual(self.current(), f"base-{OLD}.qcow2")
        self.assertFalse(self.exists(f"{IMAGES}/base-{new['build']}.qcow2"))
        self.assertIn(["rmi", "--force", "--ignore", f"localhost/agentbox/base:{new['build']}"],
                      [c["argv"] for c in self.podman("rmi")])
        self.assertEqual(self.leftover(self.ident()), [])

    def test_a_disk_that_names_another_file_or_is_encrypted_is_refused(self):
        for meta, said in (({"backing-filename": "/etc/shadow"}, "the qcow2 names a backing file"),
                           ({"data-file": "/dev/sda"}, "the qcow2 names an external data file"),
                           ({"encrypted": True}, "the qcow2 is encrypted"),
                           ({"virtual-size": (34 << 30) + 1}, "the qcow2's virtual size is not between"),
                           ({"virtual-size": 160 << 30}, "the qcow2's virtual size is not between")):
            with self.subTest(meta=meta):
                self.forget_calls()
                self.scenario(disk_vm={"disk_meta": meta})
                new, _ = self.in_vm()
                self.assertEqual((new["status"], new["step"]), ("failed", "disk"))
                self.assertTrue(new["error"].startswith(f"the build VM's disk is refused: {said}"), new["error"])
                if "virtual-size" in meta:
                    # the cap follows the Setting, and the reason names it
                    self.assertIn("(the Setting system_disk_gib is 30, plus 4 GiB)", new["error"])
                # read with the format named, bounded; never converted
                info = [c for c in self.calls("qemu-img") if c["argv"][0] == "info"]
                self.assertEqual(info[0]["argv"][:4], ["info", "-f", "qcow2", "--output=json"])
                self.assertEqual(info[0]["limits"], {"as": 1 << 30, "cpu": 30})
                self.assertEqual([c for c in self.calls("qemu-img") if c["argv"][0] == "convert"], [])
                self.assertEqual(self.current(), f"base-{OLD}.qcow2")
                self.assertFalse(self.exists(f"{IMAGES}/base-{new['build']}.qcow2"))
                self.assertEqual(self.leftover(self.ident(step="disk")), [])
                time.sleep(1.1)

    def test_a_disk_file_larger_than_the_cap_of_the_setting_is_refused(self):
        """The disk cap as a file: system_disk_gib 20 lets a disk.qcow2 of 24 GiB through, not a
        byte more, and the reason names the Setting."""
        self.ok("set-settings", "system_disk_gib=20")
        self.scenario(disk_vm={"pad_to": (24 << 30) + 1})
        new, _ = self.in_vm()
        self.assertEqual((new["status"], new["step"]), ("failed", "disk"))
        self.assertIn("at most 24 GiB (the Setting system_disk_gib plus 4 GiB)", new["error"])
        self.assertEqual([c for c in self.calls("qemu-img") if c["argv"][0] == "convert"], [])
        self.assertEqual(self.current(), f"base-{OLD}.qcow2")

    def test_the_builds_disk_is_a_new_qcow2_the_host_writes_without_backing_or_data_file(self):
        new, _ = self.ok_in_vm()
        build = new["build"]
        handed = os.path.join(self.out(self.ident(step="disk")), "disk.qcow2")
        [convert] = [c["argv"] for c in self.calls("qemu-img") if c["argv"][0] == "convert"]
        self.assertEqual(convert[:6], ["convert", "-q", "-f", "qcow2", "-O", "qcow2"])
        self.assertTrue(convert[6].startswith("json:"))
        source = json.loads(convert[6][5:])
        self.assertEqual((source["driver"], source["file"]["driver"], source["backing"]), ("qcow2", "file", None))
        self.assertRegex(source["file"]["filename"], r"^/dev/fd/\d+$")
        self.assertRegex(convert[7], r"^/dev/fd/\d+$")
        # qemu-img parses what the VM wrote as agentbox-buildvm, without network, reading and
        # writing only the files root opened for it
        [run] = self.calls("qemu-img-convert")
        self.assertEqual((run["user"], run["unshare"], run["source"], run["target"]),
                         ("agentbox-buildvm", "net", handed, self.path(f"{IMAGES}/.build-base-{build}/disk.qcow2.part")))
        setpriv = [c["argv"] for c in self.calls("setpriv") if "qemu-img" in c["argv"]]
        self.assertEqual(setpriv, [["--reuid=agentbox-buildvm", "--regid=agentbox-buildvm", "--clear-groups",
                                    "--no-new-privs", "--", *convert_argv(convert)]])
        # as root on a file a VM wrote: bounded address space, and a file no larger than the
        # disk's virtual size (5 GiB, the fake's) and the metadata's margin
        [call] = [c for c in self.calls("qemu-img") if c["argv"][0] == "convert"]
        self.assertEqual(call["limits"]["as"], 4 << 30)
        self.assertEqual(call["fsize"], min((5 << 30) + (1 << 30), call["fsize"]))
        self.assertGreater(call["fsize"], 0)
        # checked first, then written: the Build's disk is the new file, not the VM's
        calls = self.calls("qemu-img")
        info = next(i for i, c in enumerate(calls) if c["argv"][:2] == ["info", "-f"] and c["argv"][-1] == handed)
        self.assertLess(info, next(i for i, c in enumerate(calls) if c["argv"][0] == "convert"))
        with open(self.path(f"{IMAGES}/base-{build}.qcow2")) as f:
            disk = json.load(f)
        self.assertEqual(disk["converted-from"], handed)
        self.assertNotIn("backing-filename", disk)
        self.assertNotIn("data-file", disk)
        self.assertFalse(self.exists(f"{IMAGES}/.build-base-{build}"))

    def test_a_rewritten_disk_that_names_another_file_is_refused(self):
        """What the unprivileged qemu-img wrote is checked again before it becomes the Build's."""
        self.scenario(convert_adds={"backing-filename": "/etc/shadow"})
        new, _ = self.in_vm()
        self.assertEqual((new["status"], new["step"]), ("failed", "disk"))
        self.assertEqual(new["error"], "the rewritten disk is refused: the qcow2 names a backing file")
        self.assertEqual(self.current(), f"base-{OLD}.qcow2")
        self.assertFalse(self.exists(f"{IMAGES}/base-{new['build']}.qcow2"))

    def test_the_new_disk_may_grow_to_the_virtual_size_and_no_further(self):
        self.scenario(disk_vm={"disk_meta": {"virtual-size": 1 << 20}})
        self.ok_in_vm()
        [call] = [c for c in self.calls("qemu-img") if c["argv"][0] == "convert"]
        self.assertEqual(call["fsize"], (1 << 20) + (1 << 30))
        self.assertEqual(disk_take.CONVERT_MARGIN, 1 << 30)

    def test_without_room_for_the_new_disk_the_build_fails_before_the_rewrite(self):
        self.env["AGENTBOX_BUILD_DISK_RESERVE_BYTES"] = str(1 << 60)
        new, _ = self.in_vm()
        self.assertEqual((new["status"], new["step"]), ("failed", "disk"))
        self.assertTrue(new["error"].startswith(f"not enough free space to write the Build's disk: "
                                                f"{self.path(IMAGES)} needs "), new["error"])
        self.assertEqual([c for c in self.calls("qemu-img") if c["argv"][0] == "convert"], [])
        self.assertEqual(self.current(), f"base-{OLD}.qcow2")
        self.assertEqual(self.leftover(self.ident(step="disk")), [])

    def test_the_builder_goes_in_by_its_pin_or_by_its_lists_platform_image(self):
        """A pin of one platform's image is handed in as it is; a pin of a manifest list by the
        platform image podman recorded beside it, as the Host's disk step names the buildroot."""
        platform = "sha256:" + "c" * 64
        for pinned_list in (False, True):
            with self.subTest(pinned_list=pinned_list):
                self.forget_calls()
                if pinned_list:
                    self.scenario(manifest_lists={BUILDER_DIGEST: platform})
                    self.pulled(f"quay.io/centos-bootc/bootc-image-builder@{platform}")
                new, _ = self.ok_in_vm()
                handed = [a[2] for a in self.hand_ins(self.ident(step="disk"))]
                self.assertEqual(handed[1], "containers-storage:quay.io/centos-bootc/bootc-image-builder@"
                                 + (platform if pinned_list else BUILDER_DIGEST))
                # the record keeps the pin
                self.assertEqual(self.build_record()["builder_digest"], BUILDER_DIGEST)
                time.sleep(1.1)

    def test_a_failure_in_the_disk_vm_fails_the_build_and_leaves_nothing(self):
        self.scenario(disk_vm={"podman": {"podman_fails": {"run": ["localhost/agentbox/base:"]}}})
        new, out = self.in_vm()
        self.assertEqual((new["status"], new["step"]), ("failed", "disk"))
        self.assertEqual(new["error"], "in the build VM: bootc-image-builder failed (exit 1)")
        self.assertIn("vm: build-vm: failed: bootc-image-builder failed (exit 1)", out)
        self.assertEqual(self.current(), f"base-{OLD}.qcow2")
        self.assertIn(["rmi", "--force", "--ignore", f"localhost/agentbox/base:{new['build']}"],
                      [c["argv"] for c in self.podman("rmi")])
        for step in ("build", "disk"):
            self.assertEqual(self.leftover(self.ident(step=step)), [])

    def test_a_disk_vm_that_does_not_boot_is_destroyed(self):
        self.env["AGENTBOX_BUILD_VM_BOOT_SECONDS"] = "2"
        self.scenario(disk_vm={"boots": False})
        new, _ = self.in_vm()
        domain = f"agentbox-buildvm-{self.ident(step='disk')}"
        self.assertEqual(new["error"], "the build VM did not boot: no line on its log channel within 2 s")
        self.assertEqual([c["dom"] for c in self.calls("destroy")], [domain])
        stops = [c["argv"] for c in self.calls("systemctl") if c["argv"][0] == "stop"]
        self.assertIn(["stop", f"{domain}.socket", f"{domain}.service"], stops)
        self.assertEqual(self.leftover(self.ident(step="disk")), [])

    def test_a_link_instead_of_the_disk_is_refused(self):
        self.scenario(disk_vm={"tamper": "symlink"})
        new, _ = self.in_vm()
        self.assertTrue(new["error"].startswith("the build VM handed out no disk (disk.qcow2: a regular file of "
                                                "agentbox-buildvm with one link, at most 34 GiB (the Setting "
                                                "system_disk_gib plus 4 GiB))"), new["error"])
        self.assertEqual([c for c in self.calls("qemu-img") if c["argv"][0] in ("info", "convert")
                          and "disk.qcow2" in c["argv"][-1]], [])


class DerivedTest(RecipeTest, BuildVmTest):
    def setUp(self):
        super().setUp()
        self.ok("set-settings", "build_vm=false")
        self.built()
        self.base = self.newest()["build"]
        self.ok("set-settings", "build_vm=true")
        self.forget_calls()

    def test_a_recipe_goes_in_as_its_tar_unchanged_and_builds_on_the_base_build(self):
        data = archive([file("Containerfile", b"ARG BASE\nFROM ${BASE}\nCOPY tool /usr/bin/tool\n"),
                        file("tool", "#!/bin/sh\necho from-recipe\n")])
        self.set_recipe(data=data)
        new, out = self.in_vm("dms")
        disk = self.input_disk("dms")
        self.assertEqual(disk["context.tar"], data)
        base = f"localhost/agentbox/base:{self.base}"
        job = json.loads(disk["job.json"])
        self.assertEqual((job["containerfile"], job["build_args"], job["images"]),
                         (None, [["BASE", base]], [{"archive": "images/0.oci.tar", "name": base}]))
        copy = self.hand_ins(f"dms-{new['build']}-build")
        work = self.path(f"{BUILD_VM}/dms-{new['build']}-build")
        self.assertEqual(copy[0][2:], [f"containers-storage:{base}", f"oci-archive:{work}/image-0.oci.tar:{base}"])
        argv = self.guest_podman("dms", verb="build")[0]
        self.assertEqual(argv[-1], "-")
        self.assertNotIn("-f", argv)
        self.assertEqual(self.guest_podman("dms", verb="tag"), [])     # loaded under its own name
        self.assertIn("vm: STEP 2/2: COPY tool /usr/bin/tool", out)
        self.assertEqual(self.build_record("dms")["progress"],
                         {"step": 2, "steps": 2, "command": "COPY tool /usr/bin/tool"})
        self.assertEqual(new["recipe_sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(self.podman("build"), [])
        self.assertEqual((new["status"], self.current("dms")), ("ok", f"dms-{new['build']}.qcow2"))

    def test_a_derived_release_image_builds_on_the_base_build_handed_in(self):
        self.image("tools", "ARG BASE\nFROM ${BASE}\nCOPY extra /usr/share/extra\n", extra="x\n")
        new, _ = self.in_vm("tools")
        job = json.loads(self.input_disk("tools")["job.json"])
        self.assertEqual((job["containerfile"], job["build_args"]),
                         ("Containerfile", [["BASE", f"localhost/agentbox/base:{self.base}"]]))
        with tarfile.open(fileobj=io.BytesIO(self.input_disk("tools")["context.tar"])) as tar:
            self.assertEqual(sorted(tar.getnames()), ["Containerfile", "extra"])
        argv = self.guest_podman("tools", verb="build")[0]
        self.assertEqual(argv[argv.index("-f") + 1], os.path.join(argv[-1], "Containerfile"))
        # imported, compared with the Base Build (its layers are the Base Build's) and checked;
        # the disk's buildroot is the Base Build's fedora-bootc
        self.assertEqual((new["status"], new["base_build"]), ("ok", self.base))
        self.assertEqual([a[2] for a in self.hand_ins(self.ident("tools", step="disk"))][2],
                         f"containers-storage:{FEDORA_REF}")
        self.assertEqual(self.current("tools"), f"tools-{new['build']}.qcow2")


PARENT = """import os, sys, time
sys.path.insert(0, sys.argv[1])
from agentbox import archive_import


def work(pidfile):
    with open(pidfile + ".part", "w") as f:
        f.write(str(os.getpid()))
    os.rename(pidfile + ".part", pidfile)
    time.sleep(60)


archive_import._in_child(work, sys.argv[2])
"""


class ArchiveChildTest(unittest.TestCase):
    """The child that reads and copies a build VM's archive (archive_import._in_child, as root, up to
    30 minutes of CPU) never outlives the Build run that forked it."""

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp(prefix="archive-child-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.script = os.path.join(self.dir, "parent.py")
        with open(self.script, "w") as f:
            f.write(PARENT)

    def child_of(self, how):
        """The pid of the child, once its parent ended `how`; the child is waited for."""
        pidfile = os.path.join(self.dir, f"child-{how}")
        parent = subprocess.Popen([sys.executable, "-I", self.script, REPO, pidfile],
                                  env={"PATH": os.environ["PATH"], "AGENTBOX_ROOT": self.dir, "LANG": "C.UTF-8"},
                                  stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: parent.poll() is None and parent.kill())
        deadline = time.monotonic() + 30
        while not os.path.exists(pidfile):
            self.assertLess(time.monotonic(), deadline, "the child did not start")
            time.sleep(0.05)
        with open(pidfile) as f:
            child = int(f.read())
        self.addCleanup(self.kill, child)
        parent.send_signal(how)
        parent.wait(timeout=30)
        return child

    def kill(self, pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def gone(self, pid):
        """Whether pid ended (no such process, or a zombie its new parent has yet to reap)."""
        try:
            with open(f"/proc/{pid}/stat") as f:
                return f.read().rsplit(")", 1)[1].split()[0] in ("Z", "X")
        except FileNotFoundError:
            return True

    def test_a_killed_run_takes_the_child_with_it(self):
        """SIGKILL of the run: nothing of the run runs, the kernel ends the child
        (PR_SET_PDEATHSIG)."""
        child = self.child_of(signal.SIGKILL)
        deadline = time.monotonic() + 10
        while not self.gone(child):
            self.assertLess(time.monotonic(), deadline, "the child outlived its killed parent")
            time.sleep(0.05)

    def test_an_interrupted_run_kills_the_child_before_it_goes_on(self):
        """SIGINT (the run's SIGTERM handler raises the same way): the run kills and reaps the
        child before it goes on to its teardown."""
        child = self.child_of(signal.SIGINT)
        self.assertTrue(self.gone(child))


@unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is not installed")
class RealQemuImgTest(unittest.TestCase):
    """The disk's check and rewrite (disk_take.take) with the Host's own qemu-img, on qcow2
    files that name a backing file or an external data file, as a build VM could hand out."""

    def setUp(self):
        """rewrite runs qemu-img through unshare --net and setpriv, which need root: their fakes
        run it as the test's own user."""
        import tempfile
        from unittest import mock
        self.dir = tempfile.mkdtemp(prefix="qemu-img-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        bin_dir = os.path.join(self.dir, "bin")
        os.makedirs(bin_dir)
        fake(os.path.join(bin_dir, "unshare"), "fake_unshare.py")
        fake(os.path.join(bin_dir, "setpriv"), "fake_setpriv.py")
        env = mock.patch.dict(os.environ, {"PATH": bin_dir + ":" + os.environ["PATH"], "FAKE_DIR": self.dir})
        env.start()
        self.addCleanup(env.stop)

    def qemu_img(self, *args):
        subprocess.run(["qemu-img", *args], check=True, capture_output=True)

    def qcow2_of(self, name, chunks):
        """A qcow2 of 4 MiB with the bytes chunks[n] (1 MiB each) at MiB n, zeros elsewhere."""
        raw = os.path.join(self.dir, name + ".raw")
        with open(raw, "wb") as f:
            for n in range(4):
                f.write(chunks.get(n, b"\0") * (1 << 20))
        path = os.path.join(self.dir, name + ".qcow2")
        self.qemu_img("convert", "-q", "-f", "raw", "-O", "qcow2", raw, path)
        return path

    def raw_of(self, path):
        raw = path + ".out.raw"
        self.qemu_img("convert", "-q", "-f", "qcow2", "-O", "raw", path, raw)
        with open(raw, "rb") as f:
            return f.read()

    def test_a_backing_file_is_refused_and_the_rewrite_never_reads_it(self):
        base = self.qcow2_of("base", {0: b"\xaa"})
        top = self.qcow2_of("top", {2: b"\xbb"})
        self.qemu_img("rebase", "-u", "-f", "qcow2", "-b", base, "-F", "qcow2", top)
        self.assertEqual(build_vm.qcow2_problem(top, 1 << 30), "the qcow2 names a backing file")
        # a plain convert would copy the backing file's blocks into the new disk
        self.assertEqual(self.raw_of(top)[:1 << 20], b"\xaa" * (1 << 20))
        out = os.path.join(self.dir, "new.qcow2")
        self.assertIsNone(disk_take.rewrite(top, out, 1 << 30))
        self.assertIsNone(build_vm.qcow2_problem(out, 1 << 30))       # no backing file, no data file
        data = self.raw_of(out)
        self.assertEqual(data[:1 << 20], b"\0" * (1 << 20))
        self.assertEqual(data[2 << 20:3 << 20], b"\xbb" * (1 << 20))

    def test_an_external_data_file_is_refused(self):
        path = os.path.join(self.dir, "df.qcow2")
        self.qemu_img("create", "-q", "-f", "qcow2", "-o", f"data_file={os.path.join(self.dir, 'shadow')}", path, "4M")
        self.assertEqual(build_vm.qcow2_problem(path, 1 << 30), "the qcow2 names an external data file")

    def test_the_rewrite_stops_at_its_size_limit(self):
        top = self.qcow2_of("big", {0: b"\x11", 1: b"\x22", 2: b"\x33"})
        out = os.path.join(self.dir, "small.qcow2")
        problem = disk_take.rewrite(top, out, 1 << 20)
        # qemu-img ignores SIGXFSZ: its write fails with EFBIG, "File too large"
        self.assertEqual(problem, f"it would be larger than {1 << 20} bytes")
        self.assertLessEqual(os.path.getsize(out) if os.path.exists(out) else 0, 1 << 20)


class CountTest(BuildVmTest):
    """The version check's package count in a build VM of its own while build_vm is on (ADR 0025,
    owner decision 3), never as a container on the Host; it takes the run lock without waiting
    and gives way to a Build."""
    LIST = ("kernel.x86_64   6.18.1-200.fc44   updates\nbash.x86_64   5.3.1-1.fc44   updates\n"
            "Obsoleting packages\nold.x86_64   1-1.fc44   updates\n")

    def setUp(self):
        super().setUp()
        self.base = self.ok_in_vm()[0]["build"]      # the current Base Build keeps its container image
        self.ok("set-settings", "auto_update=false")
        self.count_id = f"base-{self.base}-count"
        self.forget_calls()

    def counted(self, answer):
        self.scenario(count_vm={"podman": {"check_update": {"localhost/agentbox/base:": answer}}})

    def check(self):
        code, out, err = self.run_agentbox("check-versions")
        self.assertEqual(code, 0, err)
        return json.loads(self.read("var/lib/agentbox/versions.json"))["packages"]["base"], out + err

    def check_in_background(self):
        p = subprocess.Popen([AGENTBOX, "check-versions"], env=self.environment(), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p

    def test_the_count_runs_in_a_build_vm_never_on_the_host(self):
        self.counted({"exit": 100, "stdout": self.LIST})
        packages, out = self.check()
        self.assertEqual(packages, {"build": self.base, "updates": 2, "error": None})
        self.assertEqual([c for c in self.podman("run") if "dnf" in c["argv"]], [])
        self.assertEqual(self.creates(), [f"agentbox-buildvm-{self.count_id}"])
        # online, on the build network, with the Base Build handed in under its own name
        self.assertEqual(self.options(self.vm_args("count"), "--network"),
                         ["network=agentbox-build,mac=52:54:00:77:00:02,model=virtio"])
        self.assertEqual([c["argv"][2:4] for c in self.calls("skopeo") if c["argv"][0] == "copy"][0][0],
                         f"containers-storage:localhost/agentbox/base:{self.base}")
        argv = self.guest_podman(build=self.base, verb="run", step="count")[0]
        self.assertEqual(argv[-4:], [f"localhost/agentbox/base:{self.base}", "dnf", "-q", "check-update"])
        for flag in ("--pull=never", "--cap-drop=all", "--security-opt=no-new-privileges", "--read-only"):
            self.assertIn(flag, argv)
        self.assertIn(f"Package updates for base-{self.base}: 2", out)
        self.assertEqual(self.leftover(self.count_id), [])

    def test_no_updates_and_a_failing_dnf(self):
        for answer, updates, error in (({"exit": 0}, 0, None),
                                       ({"exit": 1, "stderr": "Error: Failed to download metadata\n"}, None,
                                        "in the build VM: dnf check-update failed (exit 1): Error: Failed to "
                                        "download metadata")):
            with self.subTest(answer=answer):
                self.counted(answer)
                # the fake VM's own root of the count before (a real one starts from new disks)
                shutil.rmtree(self.guest(build=self.base, step="count"), ignore_errors=True)
                packages, _ = self.check()
                self.assertEqual((packages["updates"], packages["error"]), (updates, error))
                self.assertEqual(self.leftover(self.count_id), [])

    def test_while_a_build_runs_the_count_is_unknown_and_never_waits(self):
        self.counted({"exit": 100, "stdout": self.LIST})
        os.makedirs(self.path("var/lib/agentbox/locks/var/lib/agentbox"), exist_ok=True)
        lock = os.open(self.path("var/lib/agentbox/locks/var/lib/agentbox/build-run.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = time.monotonic()
        packages, _ = self.check()
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(packages, {"build": self.base, "updates": None,
                                    "error": "a Build runs: no count in a build VM until the next check"})
        self.assertEqual(self.creates(), [])

    def test_a_build_that_starts_meanwhile_ends_the_count(self):
        """A count holds the run lock while its VM runs (one build VM at a time); a Build run that
        finds it held makes the count give way instead of waiting up to its 15 minutes."""
        self.counted({"exit": 100, "stdout": self.LIST, "sleep": 60})
        check = self.check_in_background()
        deadline = time.monotonic() + 60
        while f"agentbox-buildvm-{self.count_id}" not in self.creates():
            self.assertLess(time.monotonic(), deadline, "the count's build VM did not start")
            time.sleep(0.2)
        started = time.monotonic()
        build = self.build_in_background()
        out = build.communicate(timeout=120)[0]
        self.assertEqual(build.returncode, 0, out)
        self.assertLess(time.monotonic() - started, 50)
        check.communicate(timeout=60)
        packages = json.loads(self.read("var/lib/agentbox/versions.json"))["packages"]["base"]
        self.assertEqual(packages["error"], "a Build wants to run: the count gives way to it")
        self.assertEqual(self.leftover(self.count_id), [])
        self.assertEqual(self.waiters(), 0)          # the Build let its claim go once it held the lock

    def lock(self, name, kind):
        """agentbox's lock of var/lib/agentbox/`name` (state_files.lock_file:
        var/lib/agentbox/locks/var/lib/agentbox/<name>.lock) taken by the test as another process
        would: the open file, to close."""
        import fcntl
        os.makedirs(self.path("var/lib/agentbox/locks/var/lib/agentbox"), exist_ok=True)
        fd = os.open(self.path(f"var/lib/agentbox/locks/var/lib/agentbox/{name}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, kind)
        return fd

    def waiters(self):
        """How many hold the want lock shared (/proc/locks): Build runs waiting for the run lock."""
        try:
            inode = os.stat(self.path("var/lib/agentbox/locks/var/lib/agentbox/build-wanted.lock")).st_ino
        except FileNotFoundError:
            return 0
        with open("/proc/locks") as f:
            return sum(1 for line in f if line.split()[1:4] == ["FLOCK", "ADVISORY", "READ"]
                       and line.split()[5].rsplit(":", 1)[-1] == str(inode))

    def wait_for_waiters(self, n):
        deadline = time.monotonic() + 60
        while self.waiters() != n:
            self.assertLess(time.monotonic(), deadline, f"not {n} Build runs waiting for the run lock")
            time.sleep(0.1)

    def test_while_any_build_waits_no_count_starts_and_a_killed_waiter_leaves_no_claim(self):
        """Every Build run waiting for the run lock holds the want lock shared; the kernel drops
        it when the run ends, however it ends. While any waits, no count starts."""
        import fcntl
        self.counted({"exit": 100, "stdout": self.LIST})
        run = self.lock("build-run", fcntl.LOCK_EX)          # a Build that runs long
        try:
            first, second = self.build_in_background(), self.build_in_background()
            self.wait_for_waiters(2)
            gave_way = {"build": self.base, "updates": None, "error": "a Build wants to run: the count gives way to it"}
            self.assertEqual(self.check()[0], gave_way)
            # stopped (systemctl stop: SIGTERM) while it waits: the other still claims the lock
            first.send_signal(signal.SIGTERM)
            first.wait(timeout=30)
            self.wait_for_waiters(1)
            self.assertEqual(self.check()[0], gave_way)
            # killed: nothing of its claim is left, only the lock's holder keeps the count away
            second.kill()
            second.wait(timeout=30)
            self.wait_for_waiters(0)
            self.assertEqual(self.check()[0]["error"], "a Build runs: no count in a build VM until the next check")
        finally:
            os.close(run)
        self.assertEqual(self.creates(), [])
        self.assertEqual(self.check()[0]["updates"], 2)

    def test_a_build_run_claims_the_lock_before_it_blocks_on_it(self):
        """Even when the lock looks free: a count could take it between a look and the wait. A Build
        run waits for the run lock by build_vm_run.run_lock, its claim seen from outside above."""
        import contextlib
        from unittest import mock
        from agentbox import paths, state_files
        seen = []

        class Blocked(Exception):
            pass

        @contextlib.contextmanager
        def locked(path):
            seen.append((path, state_files.held(build_vm_run.WANT)))
            raise Blocked
            yield
        with mock.patch.object(paths, "STATE", self.dir), mock.patch.object(state_files, "locked", locked):
            with self.assertRaises(Blocked), build_vm_run.run_lock():
                pass
            self.assertFalse(state_files.held(build_vm_run.WANT))     # let go when the wait ended
        self.assertEqual(seen, [(build_vm_run.RUN_LOCK, True)])

    def test_a_count_gives_way_while_it_still_hands_in_the_image(self):
        """Handing in the Base Build (skopeo) can take long: a waiting Build ends it at once."""
        import fcntl
        self.scenario(skopeo_copy_waits=60, count_vm={"podman": {"check_update": {
            "localhost/agentbox/base:": {"exit": 100, "stdout": self.LIST}}}})
        check = self.check_in_background()
        deadline = time.monotonic() + 60
        while not [c for c in self.calls("skopeo") if c["argv"][0] == "copy"]:
            self.assertLess(time.monotonic(), deadline, "the count's skopeo did not start")
            time.sleep(0.1)
        want = self.lock("build-wanted", fcntl.LOCK_SH)      # a Build run waits
        try:
            started = time.monotonic()
            check.communicate(timeout=60)
            self.assertLess(time.monotonic() - started, 20)
        finally:
            os.close(want)
        packages = json.loads(self.read("var/lib/agentbox/versions.json"))["packages"]["base"]
        self.assertEqual(packages["error"], "a Build wants to run: the count gives way to it")
        self.assertEqual(self.creates(), [])
        self.assertEqual(self.leftover(self.count_id), [])

    def test_a_count_holding_the_run_lock_is_no_build(self):
        """images.building() (the Maintenance window, Recipe removal) means a Build run, not the
        count, which holds the run lock and the lock build-count."""
        import fcntl
        from unittest import mock
        from agentbox import paths
        run = self.lock("build-run", fcntl.LOCK_EX)
        try:
            with mock.patch.object(paths, "STATE", self.path("var/lib/agentbox")), \
                    mock.patch.object(paths, "BUILDS", self.path("var/lib/agentbox/builds")), \
                    mock.patch.object(images.states, "build_running", return_value=False), \
                    mock.patch.object(images, "available", return_value=[]), \
                    mock.patch.object(images, "builds", return_value={}), \
                    mock.patch.object(images, "release_defined", return_value=[]):
                with mock.patch("agentbox.recipes.names", return_value=[]):
                    self.assertTrue(images.building())          # a Build run holds it
                    counting = self.lock("build-count", fcntl.LOCK_EX)
                    try:
                        self.assertFalse(images.building())     # the count holds it
                    finally:
                        os.close(counting)
        finally:
            os.close(run)

    def test_the_check_a_build_runs_itself_keeps_the_counts_before(self):
        """A Build run without a checked build VM image runs the version check holding the run
        lock: it counts nothing and leaves the counts of the check before as they were."""
        self.counted({"exit": 100, "stdout": self.LIST})
        before, _ = self.check()
        self.assertEqual(before["updates"], 2)
        os.remove(self.path(f"{BUILD_VM}/image.json"))
        self.forget_calls()
        new, out = self.in_vm()
        self.assertEqual((new["status"], new["step"], new["build_vm"]), ("failed", "pins", True))
        self.assertIn("Package updates: not counted while a Build runs; the counts of the check before stay", out)
        self.assertEqual(json.loads(self.read("var/lib/agentbox/versions.json"))["packages"]["base"], before)
        self.assertEqual(self.creates(), [])

    def test_with_build_vm_off_the_count_runs_on_the_host(self):
        self.ok("set-settings", "build_vm=false")
        self.scenario(check_update={"localhost/agentbox/base:": {"exit": 100, "stdout": self.LIST}})
        packages, _ = self.check()
        self.assertEqual(packages["updates"], 2)
        self.assertEqual(len([c for c in self.podman("run") if "dnf" in c["argv"]]), 1)
        self.assertEqual(self.creates(), [])


if __name__ == "__main__":
    unittest.main()
