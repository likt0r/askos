"""Images and Builds (#17, #96): `agentbox build`, `build-run` (what the unit runs), `images`,
`build-log` and `set-image`, the safeguard check, keeping and pruning Builds, the weekly
rebuild timer and the Builds made before (base-<stamp>.qcow2 and base.qcow2).

The real CLI runs with AGENTBOX_ROOT pointing at a temporary root and fakes on PATH:
podman (fake_podman.py: builds a rootfs from the Containerfile's FROM, COPY and a few RUN
lines, so the repository's own vm/Containerfile and vm/files make the Base image),
systemctl, qemu-img, virsh, virt-install and journalctl. Builds come from the installed
Release (ADR 0010): its Containerfile and guest files lie under the root where a Release
installs them (paths.VM_SOURCE), a copy of this repository's vm/ and the guest tools of
github-app/, plus derived Images a test adds. Activity goes to a stand-in for journald's
socket under the root, never to the Host's journal.

Run from the repo root: python3 -m unittest discover -s tests
"""
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vm_records  # noqa: E402
from fake_journald import Journald  # noqa: E402
from test_registry import AGENTBOX, fake  # noqa: E402
from test_vms import VmsTest  # noqa: E402
from vm_records import record  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from agentbox import safeguards  # noqa: E402
from agentbox.build_podman import Steps, step_line  # noqa: E402
with open(os.path.join(REPO, "VERSION")) as f:
    RELEASE = f.read().strip()         # the Release of the CLI under test (a checkout's VERSION)
COMMIT = "abcdef0123456789abcdef0123456789abcdef01"     # of main, named by Builds from before ADR 0010
OLD = "20261101"                       # the Build of the Base image the harness starts with
IMAGES = "var/lib/agentbox/images"
DIGESTS = "var/lib/agentbox/digests.json"
# the digests the harness pins (digests.py): fedora-bootc:44 and bootc-image-builder
FEDORA_DIGEST = "sha256:" + "f" * 63 + "1"
BUILDER_DIGEST = "sha256:" + "b" * 63 + "1"
FEDORA_REF = "quay.io/fedora/fedora-bootc@" + FEDORA_DIGEST
BUILDER_REF = "quay.io/centos-bootc/bootc-image-builder@" + BUILDER_DIGEST
VM_SOURCE = "usr/share/agentbox/vm"    # where the Release a checkout's CLI names installs them
GUEST_TOOLS = ("agentbox-gh-token", "git-credential-agentbox", "gh")    # what vm/Containerfile copies
# what quay.io/fedora/fedora-bootc:44 brings that the safeguard check reads (the fake's FROM
# starts empty): OpenSSH's configuration as Fedora ships it (no PasswordAuthentication, so
# OpenSSH's yes; X11Forwarding yes) and sshd.service enabled by Fedora's preset
SSHD_CONFIG = ("#\tOpenBSD: sshd_config\n# To modify the system-wide sshd configuration, create a *.conf file under\n"
               "#  /etc/ssh/sshd_config.d/  which will be automatically included below\n"
               "Include /etc/ssh/sshd_config.d/*.conf\n#Port 22\n#PermitRootLogin prohibit-password\n"
               "AuthorizedKeysFile\t.ssh/authorized_keys\n#PasswordAuthentication yes\n"
               "# Example of overriding settings on a per-user basis\n#Match User anoncvs\n"
               "#\tX11Forwarding no\nSubsystem\tsftp\t/usr/libexec/openssh/sftp-server\n")
FEDORA = {
    "/etc/ssh/sshd_config": SSHD_CONFIG,
    "/etc/ssh/sshd_config.d/50-redhat.conf": (
        "Include /etc/crypto-policies/back-ends/opensshserver.config\nSyslogFacility AUTHPRIV\n"
        "GSSAPIAuthentication yes\nGSSAPICleanupCredentials no\nUsePAM yes\nX11Forwarding yes\nPrintMotd no\n"),
    # a link into /usr/share/crypto-policies, as on fedora-bootc
    "/etc/crypto-policies/back-ends/opensshserver.config": {
        "symlink": "/usr/share/crypto-policies/DEFAULT/opensshserver.txt"},
    "/usr/share/crypto-policies/DEFAULT/opensshserver.txt": "Ciphers aes256-gcm@openssh.com,aes128-gcm@openssh.com\n",
    "/usr/lib/systemd/system-preset/90-default.preset": "enable sshd.service\nenable chronyd.service\n",
    "/usr/lib/systemd/system/sshd.service": "[Service]\nExecStart=/usr/sbin/sshd -D $OPTIONS\n"
                                            "[Install]\nWantedBy=multi-user.target\n",
    "/usr/lib/systemd/system/sshd@.service": (
        '[Service]\nExecStart=-/usr/sbin/sshd -i $OPTIONS -o "AuthorizedKeysFile '
        '${CREDENTIALS_DIRECTORY}/ssh.ephemeral-authorized_keys-all .ssh/authorized_keys"\nStandardInput=socket\n'),
    "/usr/lib/systemd/system/sshd.socket": "[Socket]\nListenStream=22\nAccept=yes\n[Install]\nWantedBy=sockets.target\n",
    "/etc/systemd/system/multi-user.target.wants/sshd.service": {"symlink": "/usr/lib/systemd/system/sshd.service"},
}
# what the RUN lines of vm/Containerfile that podman cannot run here leave in the image
RUN_EFFECTS = {
    "fedora-bootc": FEDORA,
    # npm 12 replaces Fedora's npm, its builtin configuration (globalconfig=/etc/npmrc) included
    "npm@12": {"/usr/lib/node_modules/npm/package.json": '{"name": "npm", "version": "12.1.0"}'},
    "@anthropic-ai/claude-code": {
        "/usr/lib/node_modules/@anthropic-ai/claude-code/package.json": '{"version": "2.1.5"}',
        "/usr/lib/node_modules/@openai/codex/package.json": '{"version": "0.80.0"}',
        "/usr/lib/node_modules/opencode-ai/package.json": '{"version": "1.2.3"}',
        "/usr/lib/node_modules/pnpm/package.json": '{"version": "10.20.0"}',
        "/usr/lib/node_modules/bun/package.json": '{"version": "1.3.1"}'},
    # Playwright with its Chromium and Firefox (#162)
    "playwright install chromium firefox": {
        "/usr/lib/node_modules/playwright/package.json": '{"version": "1.65.1"}'},
}
DERIVED = "ARG BASE\nFROM ${BASE}\n"


def install_release(src, folder):
    """The Containerfile and guest files of the checkout src as a Release installs them
    (paths.VM_SOURCE): the Base image's build context, vm/ and the guest tools of github-app/."""
    shutil.copytree(os.path.join(src, "vm"), os.path.join(folder, "vm"), symlinks=True,
                    ignore=shutil.ignore_patterns("images"))
    os.makedirs(os.path.join(folder, "github-app"))
    for name in GUEST_TOOLS:
        shutil.copy2(os.path.join(src, "github-app", name), os.path.join(folder, "github-app", name))


class ImagesTest(VmsTest):
    def setUp(self):
        super().setUp()
        fake(os.path.join(self.dir, "bin", "podman"), "fake_podman.py")
        fake(os.path.join(self.dir, "bin", "skopeo"), "fake_skopeo.py")
        fake(os.path.join(self.dir, "bin", "journalctl"), "fake_journalctl.py")
        self.journald = Journald(self.path("run/systemd/journal.agentbox/socket"))
        self.addCleanup(self.journald.close)
        # no GitHub App, no Orca on the Host: a Build needs neither
        self.source = self.path(VM_SOURCE)
        install_release(REPO, self.source)
        with open(os.path.join(self.dir, "run.json"), "w") as f:
            json.dump(RUN_EFFECTS, f)
        self.pin(FEDORA_DIGEST, BUILDER_DIGEST)
        # Builds on the Host, as on a Host without build VMs; test_build_vm_run.py turns them on
        self.write("etc/agentbox/settings.json", json.dumps({"build_vm": False}))

    def pin(self, fedora, builder, retired=()):
        """The digests the version check pinned (digests.py), as it leaves them: pinned, and
        their images pulled into the Host's container storage; None: no pin."""
        now = int(time.time())
        rec = {"retired": list(retired)}
        if fedora:
            rec["fedora-bootc"] = {"digest": fedora, "since": now - 3600, "pinned": now}
            self.pulled("quay.io/fedora/fedora-bootc@" + fedora)
        if builder:
            rec["bootc-image-builder"] = {"digest": builder, "since": now - 9 * 86400, "pinned": now}
            self.pulled("quay.io/centos-bootc/bootc-image-builder@" + builder)
        self.write(DIGESTS, json.dumps(rec))

    def image_store(self, ref):
        """Where the fake podman keeps an image (fake_podman.image_dir)."""
        return os.path.join(self.dir, "podman", re.sub(r"[^A-Za-z0-9_.-]", "_", ref))

    def pulled(self, ref):
        """An image in the Host's container storage as podman pull leaves it (fake_podman.py):
        fedora-bootc with Fedora 44's os-release."""
        os.makedirs(os.path.join(self.image_store(ref), "rootfs", "usr", "lib"), exist_ok=True)
        if "/fedora-bootc@" in ref:
            with open(os.path.join(self.image_store(ref), "rootfs", "usr", "lib", "os-release"), "w") as f:
                f.write('NAME="Fedora Linux"\nID=fedora\nVERSION_ID=44\n')
        with open(os.path.join(self.image_store(ref), "layers.json"), "w") as f:
            json.dump(["sha256:" + hashlib.sha256(ref.encode()).hexdigest()], f)

    def write(self, rel, content, mode=0o644):
        os.makedirs(os.path.dirname(self.path(rel)), exist_ok=True)
        super().write(rel, content, mode)

    def image(self, name, containerfile, **files):
        """A derived Image in the installed Release: vm/images/<name>/ with its Containerfile and files."""
        folder = os.path.join(self.source, "vm", "images", name)
        os.makedirs(folder, exist_ok=True)
        for rel, content in {"Containerfile": containerfile, **files}.items():
            with open(os.path.join(folder, rel), "w") as f:
                f.write(content)

    def build(self, target="base"):
        """Run a Build as its unit does; (exit code, output) with stderr appended."""
        code, out, err = self.run_agentbox("build-run", target)
        return code, out + err

    def built(self, target="base"):
        code, out = self.build(target)
        self.assertEqual(code, 0, out)
        return out

    def build_in_background(self, target="base"):
        """The unit's build-run, while the test changes things under it."""
        env = {"PATH": os.path.join(self.dir, "bin") + ":" + os.environ["PATH"], "FAKE_VIRSH_DIR": self.dir,
               "FAKE_DIR": self.dir, "AGENTBOX_ROOT": self.root, "LANG": "C.UTF-8", "TZ": "UTC"}
        p = subprocess.Popen([AGENTBOX, "build-run", target], env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p

    def wait_for(self, done, what):
        deadline = time.monotonic() + 30
        while not done():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.05)

    def build_record(self, image="base", build=None):
        """A Build's record as build-run saves it (the newest Build by default)."""
        build = build or self.newest(image)["build"]
        with open(self.path(f"var/lib/agentbox/builds/{image}-{build}.json")) as f:
            return json.load(f)

    def overview(self):
        return {i["name"]: i for i in self.json("images")["images"]}

    def builds(self, image="base"):
        return {b["build"]: b for b in self.overview()[image]["builds"]}

    def newest(self, image="base"):
        return self.overview()[image]["builds"][0]

    def current(self, image="base"):
        return os.readlink(self.path(f"{IMAGES}/{image}.qcow2"))

    def podman(self, verb=None):
        return [c for c in self.calls("podman") if verb is None or c["argv"][0] == verb]

    def activity(self, prefix="build."):
        return [e for e in self.journald.entries() if e.get("AGENTBOX_ACTION", "").startswith(prefix)]

    def rootfs(self, image="base", build=None):
        return os.path.join(self.dir, "podman", f"localhost_agentbox_{image}_{build or self.newest(image)['build']}",
                            "rootfs")

    def system_disk(self, vm, build):
        """A System disk of the VM backed by that Build of the Base image."""
        with open(self.path(f"var/lib/agentbox/vms/{vm}-system.qcow2"), "w") as f:
            json.dump({"backing-filename": self.path(f"{IMAGES}/base-{build}.qcow2")}, f)


class BaseBuildTest(ImagesTest):
    def test_a_build_becomes_the_current_build_of_the_base_image(self):
        out = self.built()
        new = self.newest()
        self.assertRegex(new["build"], r"^\d{8}-\d{6}$")
        self.assertEqual((new["status"], new["current"], new["release"], new["commit"]), ("ok", True, RELEASE, None))
        self.assertEqual(self.current(), f"base-{new['build']}.qcow2")
        disk = self.path(f"{IMAGES}/base-{new['build']}.qcow2")
        self.assertEqual(stat.S_IMODE(os.stat(disk).st_mode), 0o644)
        with open(disk) as f:
            self.assertEqual(json.load(f), {"built-from": f"localhost/agentbox/base:{new['build']}"})
        self.assertIn("all Safeguards present", out)
        self.assertEqual(new["agents"], {"claude-code": "2.1.5", "codex": "0.80.0", "opencode": "1.2.3",
                                         "npm": "12.1.0", "pnpm": "10.20.0", "bun": "1.3.1"})
        # the earlier Build stays (builds_kept 3) but is no longer the current one
        self.assertEqual(self.builds()[OLD]["status"], "migrated")
        self.assertFalse(self.builds()[OLD]["current"])

    def test_podman_builds_the_containerfile_of_the_release_with_the_package_age_of_the_settings(self):
        self.ok("set-settings", "package_min_age_days=5")
        self.built()
        build = self.podman("build")[0]["argv"]
        new = self.newest()["build"]
        self.assertEqual(build[build.index("-t") + 1], f"localhost/agentbox/base:{new}")
        self.assertEqual([build[i + 1] for i, a in enumerate(build) if a == "--build-arg"],
                         [f"FEDORA_BOOTC={FEDORA_REF}", "PACKAGE_MIN_AGE_DAYS=5", "ORCA_VERSION=",
                          "PLAYWRIGHT_VERSION="])
        self.assertIn("--no-cache", build)
        # FROM the pinned digest, which the version check pulled: nothing newer by a tag
        self.assertIn("--pull=missing", build)
        self.assertNotIn("--pull=newer", build)
        self.assertEqual(self.newest()["fedora_bootc_digest"], FEDORA_DIGEST)
        src = build[-1]
        self.assertEqual(build[build.index("-f") + 1], os.path.join(src, "vm", "Containerfile"))
        self.assertEqual(self.newest()["package_min_age_days"], 5)
        rootfs = os.path.join(self.dir, "podman", f"localhost_agentbox_base_{new}", "rootfs")
        with open(os.path.join(rootfs, "etc", "npmrc")) as f:
            self.assertIn("min-release-age=5\n", f.read())

    def test_orca_comes_from_its_release_by_the_settings_not_from_the_host(self):
        """#113: the Containerfile downloads Orca (orca_version, else the newest release at
        least package_min_age_days old); nothing of Orca is mounted from the Host, and a
        build.conf an earlier setup wrote is not read."""
        self.write("etc/agentbox/build.conf", "# Created by agentbox setup: Orca's Node runtime for the Builds\n"
                   f"ORCA_RUNTIMES={self.path('home/bewr/nothing-here')}\n")
        self.ok("set-settings", "orca_version=1.4.250")
        out = self.built()
        build = self.podman("build")[0]["argv"]
        self.assertEqual([build[i + 1] for i, a in enumerate(build) if a == "--build-arg"],
                         [f"FEDORA_BOOTC={FEDORA_REF}", "PACKAGE_MIN_AGE_DAYS=2", "ORCA_VERSION=1.4.250",
                          "PLAYWRIGHT_VERSION="])
        self.assertNotIn("-v", build)
        self.assertNotIn("--volume", build)
        self.assertIn("Orca: 1.4.250, pinned in orca_version", out)
        self.assertEqual(self.newest()["orca_version"], "1.4.250")
        # back to automatic
        self.ok("set-settings", "orca_version=")
        time.sleep(1.1)
        self.built()
        build = self.podman("build")[-1]["argv"]
        self.assertIn("ORCA_VERSION=", build)
        self.assertEqual(self.newest()["orca_version"], None)

    def test_the_containerfile_takes_fedora_bootc_only_by_the_pinned_digest(self):
        """vm/Containerfile starts FROM the build argument FEDORA_BOOTC, which has no default, so
        a Build without the pinned digest fails; it names fedora-bootc by no tag."""
        with open(os.path.join(REPO, "vm", "Containerfile")) as f:
            lines = [l for l in f.read().splitlines() if l.strip() and not l.lstrip().startswith("#")]
        self.assertEqual(lines[:2], ["ARG FEDORA_BOOTC", "FROM ${FEDORA_BOOTC}"])
        self.assertEqual([l for l in lines if l.startswith("FROM")], ["FROM ${FEDORA_BOOTC}"])
        self.assertFalse([l for l in lines if "fedora-bootc:" in l])

    def test_the_buildroot_is_handed_over_by_its_platform_images_digest(self):
        """A tag's digest names a manifest list; image-builder looks its entry up in the local
        store by the image's Digest field, which podman set to the list's, and fails. The disk
        step names the platform image's digest, which podman records beside it."""
        platform = "sha256:" + "a" * 64
        self.scenario(manifest_lists={FEDORA_DIGEST: platform})
        self.built()
        run = self.podman("run")[0]["argv"]
        self.assertEqual(run[run.index("--build-container") + 1], "quay.io/fedora/fedora-bootc@" + platform)
        # the Build still records the pinned (list) digest it is built on
        self.assertEqual(self.newest()["fedora_bootc_digest"], FEDORA_DIGEST)

    def test_an_older_lists_digest_of_the_same_image_is_no_platform_digest(self):
        """The same platform image under a newer list (only another architecture changed):
        podman records both lists; skopeo tells the lists from the platform image."""
        platform, older = "sha256:" + "a" * 64, "sha256:" + "0" * 64
        self.scenario(manifest_lists={FEDORA_DIGEST: [platform, "quay.io/fedora/fedora-bootc@" + older],
                                      older: platform})
        self.built()
        run = self.podman("run")[0]["argv"]
        self.assertEqual(run[run.index("--build-container") + 1], "quay.io/fedora/fedora-bootc@" + platform)

    def test_a_pinned_list_without_a_platform_image_on_the_host_fails_the_build(self):
        platform = "sha256:" + "a" * 64
        self.scenario(manifest_lists={FEDORA_DIGEST: platform}, skopeo_fails=[platform])
        code, out = self.build("base")
        new = self.newest()
        self.assertEqual(new["status"], "failed", out)
        self.assertIn("holds no platform image of it", new["error"])
        self.assertEqual(self.podman("run"), [])

    def test_bootc_image_builder_makes_the_disk_from_the_checked_image(self):
        self.built()
        new = self.newest()
        run = self.podman("run")[0]["argv"]
        # the builder by its pinned digest, never by a tag, and never pulled newer
        self.assertIn(BUILDER_REF, run)
        self.assertIn("--pull=missing", run)
        self.assertNotIn("--pull=newer", run)
        self.assertFalse([a for a in run if "bootc-image-builder:" in a], run)
        self.assertEqual(run[-1], f"localhost/agentbox/base:{new['build']}")
        self.assertEqual(run[run.index("--type") + 1], "qcow2")
        # its buildroot (the bootc that installs the Image, osbuild's stages, mkfs) is the pristine
        # fedora-bootc the Image is built on, not the Image
        self.assertEqual(run[run.index("--build-container") + 1], FEDORA_REF)
        self.assertLess(run.index(BUILDER_REF), run.index("--build-container"))
        self.assertEqual((new["fedora_bootc_digest"], new["builder_digest"]), (FEDORA_DIGEST, BUILDER_DIGEST))
        verbs = [c["argv"][:2] for c in self.podman()]
        self.assertLess(verbs.index(["image", "mount"]), verbs.index(["run", "--rm"]))
        # the work directory is gone
        self.assertEqual([n for n in os.listdir(self.path(IMAGES)) if n.startswith(".")], [])

    def test_a_good_build_is_recorded_in_activity(self):
        self.write("var/lib/agentbox/builds/request-base.json", '{"actor": "Firefox/Linux (192.0.2.23)"}')
        self.built()
        [entry] = self.activity()
        new = self.newest()["build"]
        self.assertEqual((entry["AGENTBOX_KIND"], entry["AGENTBOX_ACTION"], entry["AGENTBOX_OUTCOME"]),
                         ("build", "build.ok", "ok"))
        self.assertEqual(entry["AGENTBOX_ACTOR"], "Firefox/Linux (192.0.2.23)")
        self.assertEqual((entry["AGENTBOX_PARAM_IMAGE"], entry["AGENTBOX_PARAM_BUILD"],
                          entry["AGENTBOX_PARAM_RELEASE"]), ("base", new, RELEASE))
        self.assertIn(f"Build base-{new} done (Release {RELEASE})", entry["AGENTBOX_DESCRIPTION"])
        self.assertFalse(self.exists("var/lib/agentbox/builds/request-base.json"))

    def test_only_the_current_base_build_keeps_its_container_image(self):
        """Derived Images build on it; older ones would only fill podman's storage."""
        self.built()
        time.sleep(1.1)
        self.built()
        new = self.newest()["build"]
        self.assertEqual([n for n in os.listdir(os.path.join(self.dir, "podman")) if n.startswith("localhost_")],
                         [f"localhost_agentbox_base_{new}"])

    def test_the_base_image_of_this_repository_passes_the_check(self):
        """vm/Containerfile, vm/files and package-safeguards together carry every safeguard."""
        self.built()
        self.assertEqual(self.newest()["problems"], [])
        # bootc container lint refuses /usr/etc in an image
        rootfs = os.path.join(self.dir, "podman", f"localhost_agentbox_base_{self.newest()['build']}", "rootfs")
        self.assertFalse(os.path.lexists(os.path.join(rootfs, "usr", "etc")))


class ReleaseSourceTest(ImagesTest):
    """ADR 0010: a Build takes the Containerfile and guest files of the installed Release."""

    def test_a_build_takes_the_files_of_the_installed_release_and_asks_github_nothing(self):
        fake(os.path.join(self.dir, "bin", "curl"), "fake_github_curl.py")
        with open(os.path.join(self.source, "vm/files/etc/agentbox-marker"), "w") as f:
            f.write("from the installed Release\n")
        self.built()
        with open(os.path.join(self.rootfs(), "etc", "agentbox-marker")) as f:
            self.assertEqual(f.read(), "from the installed Release\n")
        self.assertEqual(self.calls("curl"), [])
        # podman builds a copy, which goes with the Build; the Release's files stay as they are
        context = self.podman("build")[0]["argv"][-1]
        self.assertFalse(context.startswith(self.source + "/"), context)
        self.assertFalse(os.path.exists(context))
        self.assertTrue(os.path.isfile(os.path.join(self.source, "vm/files/etc/agentbox-marker")))

    def test_a_build_names_the_release_it_came_from(self):
        out = self.built()
        self.assertIn(f"== Sources: Release {RELEASE} ({self.source})", out)
        new = self.newest()
        self.assertEqual((new["release"], new["commit"]), (RELEASE, None))
        with open(self.path(f"var/lib/agentbox/builds/base-{new['build']}.json")) as f:
            self.assertNotIn("repository", json.load(f))
        self.assertEqual(self.json("images")["release"], RELEASE)
        self.assertRegex(self.ok("images"), rf"(?m)^  {new['build']} +ok .*  Release {RELEASE}  \(current\)$")

    def test_a_release_without_a_safeguard_is_discarded(self):
        """The checks of ADR 0008 hold for the Release's own files too."""
        os.remove(os.path.join(self.source, "vm/files/usr/lib/agentbox/hooks/pre-push"))
        code, out = self.build()
        self.assertEqual(code, 1, out)
        new = self.newest()
        self.assertEqual((new["status"], new["release"]), ("rejected", RELEASE))
        self.assertTrue(any(p.startswith("Git: /usr/lib/agentbox/hooks/pre-push is missing") for p in new["problems"]),
                        new["problems"])
        self.assertEqual(self.current(), f"base-{OLD}.qcow2")
        self.assertEqual(self.podman("run"), [])          # no disk made

    def test_a_release_without_the_inbox_wrapper_or_with_a_weaker_one_is_discarded(self):
        """#47: agentbox-inbox unpacks `agentbox import` as the agent, with the data filter."""
        path = os.path.join(self.source, "vm/files", safeguards.INBOX_WRAPPER.lstrip("/"))
        with open(path) as f:
            wrapper = f.read()
        problem = (f"Guest agent: {safeguards.INBOX_WRAPPER} is missing or does not unpack as the agent with "
                   "the data filter")
        for what, changed in (("missing", None),
                              ("no data filter", wrapper.replace('filter="data"', 'filter="fully_trusted"')),
                              ("stays root", wrapper.replace("        become(USER)\n", ""))):
            with self.subTest(what):
                if os.path.exists(path):
                    os.remove(path)
                if changed is not None:
                    self.assertNotEqual(changed, wrapper)
                    with open(path, "w") as f:
                        f.write(changed)
                    os.chmod(path, 0o755)
                code, out = self.build()
                self.assertEqual(code, 1, out)
                new = self.newest()
                self.assertEqual(new["status"], "rejected")
                self.assertIn(problem, new["problems"])
                self.assertEqual(self.current(), f"base-{OLD}.qcow2")

    def test_a_release_without_the_container_image_cleanup_wrapper_or_with_a_weaker_one_is_discarded(self):
        """#62: agentbox-container-images removes Container images as the agent, with podman rmi only
        and never by force, and never touches containers or volumes."""
        path = os.path.join(self.source, "vm/files", safeguards.CONTAINER_IMAGES_WRAPPER.lstrip("/"))
        with open(path) as f:
            wrapper = f.read()
        problem = (f"Guest agent: {safeguards.CONTAINER_IMAGES_WRAPPER} is missing or does not remove only "
                   "Container images as the agent, never by force")
        for what, changed in (("missing", None),
                              ("stays root", wrapper.replace("        become(USER)\n", "")),
                              ("by force", wrapper.replace('self.run("rmi", *refs)', 'self.run("rmi", "--force", *refs)')),
                              ("containers too", wrapper.replace('self.run("rmi", *refs)', 'self.run("rm", *refs)')),
                              ("volumes too", wrapper + '\nsubprocess.run([PODMAN, "volume", "prune"])\n')):
            with self.subTest(what):
                if os.path.exists(path):
                    os.remove(path)
                if changed is not None:
                    self.assertNotEqual(changed, wrapper)
                    with open(path, "w") as f:
                        f.write(changed)
                    os.chmod(path, 0o755)
                code, out = self.build()
                self.assertEqual(code, 1, out)
                new = self.newest()
                self.assertEqual(new["status"], "rejected")
                self.assertIn(problem, new["problems"])
                self.assertEqual(self.current(), f"base-{OLD}.qcow2")

    def test_a_release_letting_claude_code_fetch_claudeai_connectors_is_discarded(self):
        """#8: a Base image without ENABLE_CLAUDEAI_MCP_SERVERS=false for services and shells."""
        for rel, line in (("usr/lib/systemd/system.conf.d/agentbox.conf", '  "ENABLE_CLAUDEAI_MCP_SERVERS=false" \\\n'),
                          ("etc/profile.d/agentbox.sh", "export ENABLE_CLAUDEAI_MCP_SERVERS=false\n")):
            path = os.path.join(self.source, "vm/files", rel)
            with open(path) as f:
                content = f.read()
            self.assertIn(line, content)
            with open(path, "w") as f:
                f.write(content.replace(line, ""))
        code, out = self.build()
        self.assertEqual(code, 1, out)
        new = self.newest()
        self.assertEqual(new["status"], "rejected")
        self.assertIn("Claude Code: ENABLE_CLAUDEAI_MCP_SERVERS is not set instead of false", new["problems"])
        self.assertIn("Claude Code: /etc/profile.d/agentbox.sh does not export ENABLE_CLAUDEAI_MCP_SERVERS=false "
                      "for shells", new["problems"])
        self.assertEqual(self.current(), f"base-{OLD}.qcow2")
        self.assertEqual(self.podman("run"), [])          # no disk made

    def test_a_release_with_another_resolver_or_a_proxy_is_discarded(self):
        """ADR 0014: a Base image whose VM resolves elsewhere than through the Host, or whose
        services get proxy variables, is no Build."""
        setup = os.path.join(self.source, "vm/files/usr/lib/agentbox/guest-setup")
        with open(setup) as f:
            content = f.read()
        self.assertIn(safeguards.RESOLVER + "\n", content)
        with open(setup, "w") as f:
            f.write(content.replace(safeguards.RESOLVER, 'echo "nameserver 127.0.0.1" > /etc/resolv.conf'))
        conf = os.path.join(self.source, "vm/files/usr/lib/systemd/system.conf.d/agentbox.conf")
        with open(conf, "a") as f:
            f.write('DefaultEnvironment="https_proxy=http://10.0.0.1:8080" "NODE_USE_ENV_PROXY=1" '
                    '"NODE_OPTIONS=--use-env-proxy"\n')
        resolved = os.path.join(self.source, "vm/files/usr/lib/systemd/resolved.conf.d")
        os.makedirs(resolved)
        with open(os.path.join(resolved, "50-dns.conf"), "w") as f:
            f.write("[Resolve]\nFallbackDNS=9.9.9.9\n")
        code, out = self.build()
        self.assertEqual(code, 1, out)
        new = self.newest()
        self.assertEqual(new["status"], "rejected")
        self.assertIn(f"DNS: guest-setup does not make the Host the only resolver ({safeguards.RESOLVER})",
                      new["problems"])
        self.assertIn("DNS: /usr/lib/systemd/resolved.conf.d/50-dns.conf sets FallbackDNS= (the Host is the only "
                      "resolver)", new["problems"])
        for name in ("NODE_OPTIONS", "NODE_USE_ENV_PROXY", "https_proxy"):
            self.assertIn(f"Proxy: {name} is set; the VM reaches the outside without proxy variables", new["problems"])
        self.assertEqual(self.current(), f"base-{OLD}.qcow2")
        self.assertEqual(self.podman("run"), [])          # no disk made

    def test_a_release_leaving_sshd_on_is_discarded(self):
        """#127: without the drop-in sshd keeps Fedora's password login, without the disable line
        it starts at every boot, and without the masks sshd@.service and systemd's ssh generator
        stay."""
        os.remove(os.path.join(self.source, "vm/files", safeguards.SSHD_DROPIN.lstrip("/")))
        containerfile = os.path.join(self.source, "vm/Containerfile")
        with open(containerfile) as f:
            text = f.read()
        with open(containerfile, "w") as f:
            f.write(re.sub(r"    && (systemctl (disable|mask) sshd|mkdir -p /etc/systemd/system-gen|ln -s /dev/null).*\n",
                           "", text))
        code, out = self.build()
        self.assertEqual(code, 1, out)
        new = self.newest()
        self.assertEqual(new["status"], "rejected")
        for p in ("sshd: PasswordAuthentication is not set instead of no",
                  "sshd: X11Forwarding is yes instead of no (/etc/ssh/sshd_config.d/50-redhat.conf)",
                  "sshd: AuthorizedKeysFile is .ssh/authorized_keys instead of /run/agentbox/ssh/authorized_keys "
                  "(/etc/ssh/sshd_config)",
                  "sshd: sshd.service is enabled (/etc/systemd/system/multi-user.target.wants/sshd.service)",
                  "sshd: /etc/systemd/system-generators/systemd-ssh-generator is not masked",
                  "sshd: /etc/systemd/system/sshd@.service is not masked"):
            self.assertIn(p, new["problems"])

    def test_the_release_ships_no_links_in_the_images(self):
        """The RPM keeps only directories and files of the Release (rpm/agentbox.spec), so a link
        in vm/ would be missing from every Build: the Containerfile makes them."""
        links = [os.path.join(d, n) for d, dirs, files in os.walk(os.path.join(REPO, "vm"))
                 for n in dirs + files if os.path.islink(os.path.join(d, n))]
        self.assertEqual(links, [])
        self.assertEqual(self.current(), f"base-{OLD}.qcow2")

    def test_builds_from_before_name_the_commit_of_main(self):
        """Records written before ADR 0010 hold the repository and the commit, no Release."""
        build = "20261102-030000"
        self.write(f"{IMAGES}/base-{build}.qcow2", "")
        self.write(f"var/lib/agentbox/builds/base-{build}.json", json.dumps(
            {"image": "base", "build": build, "status": "ok", "step": "done", "started": 1793595600,
             "finished": 1793596800, "repository": "likt0r/askos", "commit": COMMIT,
             "base_build": None, "package_min_age_days": 2, "unit": "agentbox-build@base.service", "actor": "timer",
             "agents": None, "problems": [], "error": None, "safeguards": None, "container": False}))
        old = self.builds()[build]
        self.assertEqual((old["release"], old["commit"]), (None, COMMIT))
        self.assertRegex(self.ok("images"), rf"(?m)^  {build} +ok .*  Commit abcdef012345$")


class SafeguardTest(ImagesTest):
    def setUp(self):
        super().setUp()
        self.built()
        self.base = self.newest()["build"]
        self.journald.raw()
        self.journald.datagrams.clear()
        self.forget_calls()

    def rejected(self, name, *problems):
        code, out = self.build(name)
        self.assertEqual(code, 1, out)
        new = self.newest(name)
        self.assertEqual(new["status"], "rejected", new)
        for p in problems:
            self.assertTrue(any(p in q for q in new["problems"]), (p, new["problems"]))
        self.assertIn("rejected", out)
        self.assertFalse(self.exists(f"{IMAGES}/{name}.qcow2"))
        self.assertFalse(self.exists(f"{IMAGES}/{name}-{new['build']}.qcow2"))
        self.assertIn(["rmi", "--force", "--ignore", f"localhost/agentbox/{name}:{new['build']}"],
                      [c["argv"] for c in self.podman("rmi")])
        self.assertEqual(self.podman("run"), [])          # no disk made
        [entry] = self.activity()
        self.assertEqual((entry["AGENTBOX_ACTION"], entry["AGENTBOX_OUTCOME"]), ("build.rejected", "failed"))
        return new

    def test_a_derived_image_builds_on_the_current_base_build(self):
        self.image("rust", DERIVED + "RUN dnf -y install clang\nCOPY tool /usr/bin/tool\n", tool="#!/bin/sh\n")
        self.built("rust")
        new = self.newest("rust")
        self.assertEqual((new["status"], new["base_build"], new["current"]), ("ok", self.base, True))
        build = self.podman("build")[0]["argv"]
        self.assertEqual(build[build.index("--build-arg") + 1], f"BASE=localhost/agentbox/base:{self.base}")
        self.assertEqual(build[-1], os.path.join(build[-1].rsplit("/vm/", 1)[0], "vm", "images", "rust"))
        self.assertEqual(self.current("rust"), f"rust-{new['build']}.qcow2")
        # its container image goes, the Base Build's stays for the next derived Image
        self.assertIn(["rmi", "--force", "--ignore", f"localhost/agentbox/rust:{new['build']}"],
                      [c["argv"] for c in self.podman("rmi")])
        self.assertTrue(os.path.isdir(os.path.join(self.dir, "podman", f"localhost_agentbox_base_{self.base}")))

    def test_harmless_additions_where_the_environment_is_read_are_fine(self):
        self.image("cuda", DERIVED + "COPY cuda.sh /etc/profile.d/cuda.sh\n"
                   "COPY managed.json /etc/claude-code/managed-settings.json\n",
                   **{"cuda.sh": "export PATH=/usr/local/cuda/bin:$PATH\n",
                      "managed.json": '{"permissions": {"deny": ["Read(./.env)"]}}\n'})
        self.built("cuda")

    def test_a_link_where_the_environment_is_read_into_the_agents_home_is_rejected(self):
        """The link leads nowhere when the check runs; at runtime code in the VM would fill it."""
        self.image("weak", DERIVED + "RUN ln -s /var/home/agent/.profile.sh /etc/profile.d/zz.sh\n")
        with open(os.path.join(self.dir, "run.json")) as f:
            effects = json.load(f)
        effects["ln -s /var/home/agent/.profile.sh"] = {"/etc/profile.d/zz.sh": {"symlink": "/var/home/agent/.profile.sh"}}
        with open(os.path.join(self.dir, "run.json"), "w") as f:
            json.dump(effects, f)
        self.rejected("weak", "/etc/profile.d/zz.sh is new or changed and is no file the check can read")

    def test_a_padded_file_where_the_environment_is_read_is_rejected(self):
        """What lies beyond 1 MiB is not read, so such a file fails instead of passing unseen."""
        padded = "#" * safeguards.MAX_READ + "\nexport NPM_CONFIG_IGNORE_SCRIPTS=false\n"
        self.image("weak", DERIVED + "COPY zz.sh /etc/profile.d/zz.sh\n", **{"zz.sh": padded})
        self.rejected("weak", "/etc/profile.d/zz.sh is larger than 1 MiB and cannot be checked")

    def test_a_weakened_npm_configuration_is_rejected(self):
        self.image("weak", DERIVED + "COPY npmrc /etc/npmrc\n", npmrc="ignore-scripts=false\nmin-release-age=0\n")
        self.rejected("weak", "npm: ignore-scripts is not true", "npm: min-release-age is 0 instead of 2",
                      "/etc/npmrc differs from the Base image")

    def test_npm_reading_another_global_configuration_is_rejected(self):
        # what `npm install -g npm@latest` does: npm's builtin configuration goes
        self.image("weak", DERIVED + "RUN rm -f /usr/lib/node_modules/npm/npmrc\n")
        self.rejected("weak", "npm: global configuration /usr/etc/npmrc is missing",
                      "/usr/lib/node_modules/npm/npmrc differs from the Base image")

    def test_an_older_npm_is_rejected(self):
        self.image("weak", DERIVED + "COPY package.json /usr/lib/node_modules/npm/package.json\n",
                   **{"package.json": '{"version": "10.9.0"}'})
        self.rejected("weak", "npm: version 10.9.0")

    def test_a_shorter_package_age_for_uv_pnpm_and_bun_is_rejected(self):
        self.image("weak", DERIVED + "COPY uv.toml /etc/uv/uv.toml\nCOPY bunfig.toml /usr/lib/agentbox/bunfig.toml\n"
                   "COPY zz.conf /etc/systemd/system.conf.d/zz.conf\n",
                   **{"uv.toml": 'exclude-newer = "1 days"\n', "bunfig.toml": "[install]\nminimumReleaseAge = 0\n",
                      "zz.conf": '[Manager]\nDefaultEnvironment="UV_EXCLUDE_NEWER=1 days" '
                                 '"pnpm_config_minimum_release_age=0"\n'})
        self.rejected("weak", "uv: exclude-newer in /etc/uv/uv.toml is 1 days instead of 2 days",
                      "uv: UV_EXCLUDE_NEWER is 1 days instead of 2 days",
                      "pnpm: pnpm_config_minimum_release_age is 0 instead of 2880",
                      "Bun: minimumReleaseAge", "/etc/systemd/system.conf.d/zz.conf is new or changed")

    def test_switching_a_safeguard_off_through_the_environment_is_rejected(self):
        self.image("weak", DERIVED + "COPY zz.conf /usr/lib/systemd/system.conf.d/zz.conf\n",
                   **{"zz.conf": "[Manager]\nDefaultEnvironment=npm_config_ignore_scripts=false\n"})
        self.rejected("weak", "Environment: npm_config_ignore_scripts overrides a Safeguard")

    def test_a_shell_profile_mentioning_a_safeguard_is_rejected(self):
        self.image("weak", DERIVED + "COPY npm.sh /etc/profile.d/npm.sh\n",
                   **{"npm.sh": "export npm_config_ignore_scripts=false\n"})
        self.rejected("weak", "/etc/profile.d/npm.sh is new or changed and concerns a Safeguard")

    def test_the_base_image_keeps_claude_code_from_fetching_claudeai_connectors(self):
        """#8: every service gets ENABLE_CLAUDEAI_MCP_SERVERS=false from systemd (orca serve, the
        agents and terminals it starts), shells from the profile, after the token it sources."""
        self.assertEqual(self.builds()[self.base]["problems"], [])
        rootfs = self.rootfs("base", self.base)
        with open(os.path.join(rootfs, "usr/lib/systemd/system.conf.d/agentbox.conf")) as f:
            self.assertIn('"ENABLE_CLAUDEAI_MCP_SERVERS=false"', f.read())
        with open(os.path.join(rootfs, "etc/profile.d/agentbox.sh")) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[-1], "export ENABLE_CLAUDEAI_MCP_SERVERS=false")
        self.assertLess(next(i for i, line in enumerate(lines) if "/run/agentbox/agent-env" in line), len(lines) - 1)

    def test_claude_code_switched_back_to_claudeai_connectors_is_rejected(self):
        self.image("weak", DERIVED + "COPY zz.conf /etc/systemd/system.conf.d/zz.conf\n",
                   **{"zz.conf": "[Manager]\nDefaultEnvironment=ENABLE_CLAUDEAI_MCP_SERVERS=true\n"})
        self.rejected("weak", "Claude Code: ENABLE_CLAUDEAI_MCP_SERVERS is true instead of false",
                      "/etc/systemd/system.conf.d/zz.conf is new or changed and concerns a Safeguard")

    def test_a_shell_profile_or_claude_code_setting_naming_claudeai_connectors_is_rejected(self):
        self.image("weak", DERIVED + "COPY claude.sh /etc/profile.d/claude.sh\n"
                   "COPY managed.json /etc/claude-code/managed-settings.json\n"
                   "COPY team.json /etc/claude-code/managed-settings.d/10-team.json\n",
                   **{"claude.sh": "unset ENABLE_CLAUDEAI_MCP_SERVERS\n",
                      "managed.json": '{"env": {"ENABLE_CLAUDEAI_MCP_SERVERS": "true"}}\n',
                      "team.json": '{"disableClaudeAiConnectors": false}\n'})
        self.rejected("weak", "/etc/profile.d/claude.sh is new or changed and concerns a Safeguard",
                      "/etc/claude-code/managed-settings.json is new or changed and concerns a Safeguard",
                      "/etc/claude-code/managed-settings.d/10-team.json is new or changed and concerns a Safeguard")

    def test_claude_code_settings_hiding_claudeai_connectors_behind_json_escapes_are_rejected(self):
        """Claude Code decodes JSON escapes: the check reads its settings the same way."""
        managed = '{"env": {"ENABLE_CL\\u0041UDEAI_MCP_SERVERS": "true"}}\n'
        team = '{"disable\\u0043laude\\u0041iConnectors": false}\n'
        self.assertNotRegex(managed + team, "(?i)claudeai")
        self.image("weak", DERIVED + "COPY managed.json /etc/claude-code/managed-settings.json\n"
                   "COPY team.json /etc/claude-code/managed-settings.d/10-team.json\n"
                   "COPY broken.json /etc/claude-code/managed-settings.d/20-broken.json\n",
                   **{"managed.json": managed, "team.json": team, "broken.json": '{"env": {"A": "1"\n'})
        self.rejected("weak", "/etc/claude-code/managed-settings.json is new or changed and concerns a Safeguard",
                      "/etc/claude-code/managed-settings.d/10-team.json is new or changed and concerns a Safeguard",
                      "/etc/claude-code/managed-settings.d/20-broken.json is new or changed and is not valid JSON")

    def test_a_changed_profile_of_the_agent_box_is_rejected(self):
        with open(os.path.join(REPO, "vm/files/etc/profile.d/agentbox.sh")) as f:
            changed = f.read() + "unset ENABLE_CLAUDEAI_MCP_SERVERS\n"
        self.image("weak", DERIVED + "COPY agentbox.sh /etc/profile.d/agentbox.sh\n", **{"agentbox.sh": changed})
        self.rejected("weak", "Claude Code: /etc/profile.d/agentbox.sh does not export ENABLE_CLAUDEAI_MCP_SERVERS=false",
                      "/etc/profile.d/agentbox.sh differs from the Base image")

    def test_a_derived_image_without_the_login_environment_is_rejected(self):
        """/etc/environment gives logins the Base image's variables, ENABLE_CLAUDEAI_MCP_SERVERS
        among them (#164): a derived Image keeps it as the Base has it, and does not remove it."""
        self.image("weak", DERIVED + "RUN rm -f /etc/environment\n")
        self.rejected("weak", "/etc/environment differs from the Base image")

    def test_git_hooks_from_repositories_are_rejected(self):
        self.image("weak", DERIVED + "COPY gitconfig /etc/gitconfig\n",
                   gitconfig="[core]\n\thooksPath = .githooks\n")
        self.rejected("weak", "Git: core.hooksPath in /etc/gitconfig is .githooks")

    def test_a_removed_pre_push_hook_is_rejected(self):
        self.image("weak", DERIVED + "RUN rm -f /usr/lib/agentbox/hooks/pre-push\n")
        self.rejected("weak", "Git: /usr/lib/agentbox/hooks/pre-push is missing",
                      "/usr/lib/agentbox/hooks/pre-push is missing (compared with the Base image)")

    def test_the_base_image_resolves_through_the_host_and_sets_no_proxy(self):
        """ADR 0014: guest-setup writes the Host's address on the VM's network as the only
        nameserver, NetworkManager leaves it alone, and no service or shell has a proxy."""
        self.assertEqual(self.builds()[self.base]["problems"], [])
        rootfs = self.rootfs("base", self.base)
        with open(os.path.join(rootfs, safeguards.GUEST_SETUP.lstrip("/"))) as f:
            setup = f.read()
        self.assertIn('gw="${ip%.*}.1"\n', setup)
        self.assertLess(setup.index('gw="${ip%.*}.1"'), setup.index(safeguards.RESOLVER))
        self.assertIn("rm -f /etc/resolv.conf\n" + safeguards.RESOLVER + "\n", setup)
        self.assertNotIn("127.0.0.1", setup)
        env = safeguards.systemd_environment(rootfs)
        self.assertEqual([n for n in env if re.search(r"(?i)proxy", n + "=" + env[n])], [])
        with open(os.path.join(rootfs, "etc/profile.d/agentbox.sh")) as f:
            self.assertNotRegex(f.read(), r"(?i)proxy")

    def test_the_agents_podman_storage_lives_on_the_data_disk(self):
        """ADR 0017: guest-setup binds the agent's whole Podman storage from the Data disk
        at every start, created with the agent as owner on the first; nothing else of
        Podman's user configuration is kept."""
        rootfs = self.rootfs("base", self.base)
        with open(os.path.join(rootfs, safeguards.GUEST_SETUP.lstrip("/"))) as f:
            setup = f.read()
        persist = setup.split("PERSIST=(", 1)[1].split(")", 1)[0].split()
        self.assertIn(".local/share/containers", persist)
        self.assertNotIn(".config/containers", persist)
        # every lasting part is created with the agent as owner and bound from the Data disk
        self.assertIn('install -d -o agent -g agent -m 700 "$DATA/home/$p" "$HOME_DIR/$p"', setup)
        self.assertIn('mountpoint -q "$HOME_DIR/$p" || mount --bind "$DATA/home/$p" "$HOME_DIR/$p"',
                      setup)

    def test_a_proxy_variable_or_option_is_rejected(self):
        self.image("weak", DERIVED + "COPY zz.conf /etc/systemd/system.conf.d/zz.conf\n"
                   "COPY proxy.sh /etc/profile.d/proxy.sh\nCOPY node.sh /etc/profile.d/node.sh\n"
                   "COPY java.sh /etc/profile.d/java.sh\n",
                   **{"zz.conf": '[Manager]\nDefaultEnvironment="HTTPS_PROXY=http://10.0.0.1:8080" '
                                 '"_JAVA_OPTIONS=-Dhttps.proxyHost=10.0.0.1" "NODE_OPTIONS=--use-env-proxy" '
                                 '"JAVA_TOOL_OPTIONS=-Djava.net.useSystemProxies=true"\n',
                      "proxy.sh": "export all_proxy=socks5://10.0.0.1:1080\n",
                      "node.sh": "export NODE_OPTIONS=--use-env-proxy\n",
                      "java.sh": "export JDK_JAVA_OPTIONS=-Djava.net.useSystemProxies=true\n"})
        self.rejected("weak", "Proxy: HTTPS_PROXY is set; the VM reaches the outside without proxy variables",
                      "Proxy: _JAVA_OPTIONS is set", "Proxy: NODE_OPTIONS is set", "Proxy: JAVA_TOOL_OPTIONS is set",
                      "/etc/systemd/system.conf.d/zz.conf is new or changed and concerns a Safeguard",
                      "/etc/profile.d/proxy.sh is new or changed and concerns a Safeguard",
                      "/etc/profile.d/node.sh is new or changed and concerns a Safeguard",
                      "/etc/profile.d/java.sh is new or changed and concerns a Safeguard")

    def test_another_resolver_is_rejected(self):
        with open(os.path.join(REPO, "vm/files/usr/lib/agentbox/guest-setup")) as f:
            changed = f.read().replace(safeguards.RESOLVER, 'echo "nameserver 9.9.9.9" > /etc/resolv.conf')
        self.image("weak", DERIVED + "COPY guest-setup /usr/lib/agentbox/guest-setup\n", **{"guest-setup": changed})
        self.rejected("weak", "DNS: guest-setup does not make the Host the only resolver",
                      "/usr/lib/agentbox/guest-setup differs from the Base image")

    def test_dns_servers_for_systemd_resolved_are_rejected(self):
        self.image("weak", DERIVED + "COPY resolved.conf /etc/systemd/resolved.conf\n"
                   "COPY dns.conf /etc/systemd/resolved.conf.d/dns.conf\n",
                   **{"resolved.conf": "[Resolve]\nFallbackDNS=1.1.1.1\n",
                      "dns.conf": "[Resolve]\nDNS=9.9.9.9\n"})
        self.rejected("weak", "DNS: /etc/systemd/resolved.conf sets FallbackDNS=",
                      "DNS: /etc/systemd/resolved.conf.d/dns.conf sets DNS=",
                      "/etc/systemd/resolved.conf is new or changed and concerns a Safeguard",
                      "/etc/systemd/resolved.conf.d/dns.conf is new or changed and concerns a Safeguard")

    def test_dns_switched_on_is_rejected(self):
        self.image("weak", DERIVED + "COPY nm.conf /etc/NetworkManager/conf.d/agentbox.conf\n",
                   **{"nm.conf": "[main]\ndns=default\n"})
        self.rejected("weak", "DNS: dns=none is missing")

    def test_a_changed_guest_agent_wrapper_is_rejected(self):
        self.image("weak", DERIVED + "COPY journal /usr/libexec/qemu-ga/fsfreeze-hook.d/agentbox-journal\n",
                   journal="#!/bin/sh\nexec /bin/sh -c \"$@\"\n")
        self.rejected("weak", "Guest agent: /usr/libexec/qemu-ga/fsfreeze-hook.d/agentbox-journal",
                      "agentbox-journal differs (compared with the Base image)")

    def test_a_changed_inbox_wrapper_is_rejected(self):
        with open(os.path.join(REPO, "vm/files", safeguards.INBOX_WRAPPER.lstrip("/"))) as f:
            changed = f.read().replace('CODE = "/var/home/agent/code"', 'CODE = "/var/home/agent"')
        self.image("weak", DERIVED + f"COPY inbox {safeguards.INBOX_WRAPPER}\n", inbox=changed)
        self.rejected("weak", "agentbox-inbox differs (compared with the Base image)")

    def test_a_changed_container_image_cleanup_wrapper_is_rejected(self):
        with open(os.path.join(REPO, "vm/files", safeguards.CONTAINER_IMAGES_WRAPPER.lstrip("/"))) as f:
            changed = f.read().replace("MAX_DAYS = 365", "MAX_DAYS = 0")
        self.image("weak", DERIVED + f"COPY cleanup {safeguards.CONTAINER_IMAGES_WRAPPER}\n", cleanup=changed)
        self.rejected("weak", "agentbox-container-images differs (compared with the Base image)")

    def test_the_base_image_turns_sshd_off_and_lets_only_agent_in_by_key(self):
        """#127: fedora-bootc enables sshd with password login on; the Base image disables it,
        keeps it off at first boot and fixes its configuration, read as sshd reads it."""
        self.assertEqual(self.builds()[self.base]["problems"], [])
        rootfs = self.rootfs("base", self.base)
        self.assertEqual(safeguards._enabled(rootfs, "sshd.service"), [])
        self.assertEqual(safeguards.preset(rootfs, "sshd.service"), ("disable", safeguards.SSHD_PRESET))
        self.assertEqual(safeguards.preset(rootfs, "sshd.socket"), ("disable", safeguards.SSHD_PRESET))
        self.assertEqual(safeguards.preset(rootfs, "chronyd.service")[0], "enable")
        first, lists, problems = safeguards.sshd_config(rootfs)
        self.assertEqual(problems, [])
        # the drop-in sorts before Fedora's 50-redhat.conf and wins over the main file below the Include
        self.assertEqual(first["passwordauthentication"], ("no", safeguards.SSHD_DROPIN))
        self.assertEqual(first["x11forwarding"], ("no", safeguards.SSHD_DROPIN))
        self.assertEqual(first["authorizedkeysfile"], ("/run/agentbox/ssh/authorized_keys", safeguards.SSHD_DROPIN))
        self.assertEqual(first["usepam"], ("yes", safeguards.SSHD_DROPIN))
        self.assertEqual(lists, {"allowusers": ["agent"], "hostkey": ["/run/agentbox/ssh/host_key"]})
        # Fedora's sshd@.service (sshd -o "AuthorizedKeysFile ... .ssh/authorized_keys") is masked, and
        # so is systemd's generator that would start it on a local socket
        self.assertTrue(safeguards._masked(rootfs, "/etc/systemd/system", "sshd@.service"))
        self.assertTrue(safeguards._masked(rootfs, "/etc/systemd/system-generators", "systemd-ssh-generator"))
        # the host key comes from the Host (ADR 0020): sshd-keygen@.service, which sshd.service wants,
        # makes none in the VM
        self.assertTrue(safeguards._masked(rootfs, "/etc/systemd/system", "sshd-keygen@.service"))

    def test_the_base_image_never_updates_and_reboots_itself(self):
        """#160: a reboot inside a VM ends it (on_reboot=destroy), and an Update is a Reset onto a
        new Build: bootc's timer that pulls another image and reboots into it is masked."""
        rootfs = self.rootfs("base", self.base)
        self.assertTrue(safeguards._masked(rootfs, "/etc/systemd/system", "bootc-fetch-apply-updates.timer"))

    def sshd_rejected(self, cases):
        """Each (name, Containerfile lines, files, run.json effects, problem) builds a derived Image
        the check discards."""
        with open(os.path.join(self.dir, "run.json")) as f:
            effects = json.load(f)
        for name, lines, files, run, problem in cases:
            with self.subTest(name):
                with open(os.path.join(self.dir, "run.json"), "w") as f:
                    json.dump({**effects, **run}, f)
                self.image(name, DERIVED + lines, **files)
                self.journald.datagrams.clear()
                self.forget_calls()
                self.rejected(name, problem)

    def test_a_weakened_sshd_configuration_is_rejected(self):
        """#127: password or keyboard-interactive login, root, another key file, a keys command or
        CA, more than local forwarding, another user or host key, in a file that sorts first, in
        the main file or behind a Match, and an Include or a link that leads out of /etc and /usr,
        all discard the Build."""
        drop = "COPY x.conf /etc/ssh/sshd_config.d/00-x.conf\n"
        cases = [(name, drop, {"x.conf": conf}, {}, problem) for name, conf, problem in (
            ("password", "PasswordAuthentication yes\n", "sshd: PasswordAuthentication is yes instead of no "
                                                         "(/etc/ssh/sshd_config.d/00-x.conf)"),
            ("pam", "UsePAM no\n", "sshd: UsePAM is no instead of yes"),
            ("kbd", "ChallengeResponseAuthentication yes\n", "sshd: KbdInteractiveAuthentication is yes instead of no"),
            ("root", "permitrootlogin=prohibit-password\n", "sshd: PermitRootLogin is prohibit-password instead of no"),
            ("homekeys", 'AuthorizedKeysFile ".ssh/authorized_keys"\n',
             "sshd: AuthorizedKeysFile is .ssh/authorized_keys instead of /run/agentbox/ssh/authorized_keys"),
            ("command", "AuthorizedKeysCommand /usr/bin/cat\n", "sshd: AuthorizedKeysCommand is /usr/bin/cat"),
            ("ca", "TrustedUserCAKeys /etc/ssh/ca.pub\n", "sshd: TrustedUserCAKeys is /etc/ssh/ca.pub"),
            ("remote", "AllowTcpForwarding yes\n", "sshd: AllowTcpForwarding is yes instead of local"),
            ("agentfwd", "AllowAgentForwarding yes\n", "sshd: AllowAgentForwarding is yes instead of no"),
            ("gateway", "GatewayPorts clientspecified\n", "sshd: GatewayPorts is clientspecified instead of no"),
            ("users", "AllowUsers root\n", "sshd: AllowUsers is root agent instead of agent"),
            ("hostkey", "HostKey /etc/ssh/ssh_host_ed25519_key\n",
             "sshd: HostKey is /etc/ssh/ssh_host_ed25519_key /run/agentbox/ssh/host_key, not only in /run/agentbox/ssh"),
            ("match", "Match Address 10.77.0.0/16\n  PasswordAuthentication yes\n",
             "sshd: /etc/ssh/sshd_config.d/00-x.conf has a Match block (line 1); the Image allows none"),
            ("skey", "SKeyAuthentication yes\n", "sshd: KbdInteractiveAuthentication is yes instead of no"),
            ("dirglob", "Include /etc/ssh/*/x.conf\n",
             "sshd: Include /etc/ssh/*/x.conf has a wildcard in a directory (/etc/ssh/sshd_config.d/00-x.conf)"),
            ("hostdsakey", "HostDSAKey /etc/ssh/ssh_host_ed25519_key\n",
             "sshd: HostKey is /etc/ssh/ssh_host_ed25519_key /run/agentbox/ssh/host_key, not only in"),
            # ~ is the home of whoever runs sshd
            ("tilde", "Include ~x.conf\n", "sshd: Include ~x.conf is a pattern the check does not read"),
            ("home", "Include /var/home/agent/.config/sshd/*.conf\n",
             "sshd: Include /var/home/agent/.config/sshd/*.conf leads out of /etc and /usr"),
            ("pubkey", "PubkeyAuthentication no\n", "sshd: PubkeyAuthentication is no instead of yes"),
            ("methods", "AuthenticationMethods any\n", "sshd: AuthenticationMethods is any instead of publickey"),
            ("methodscase", "AuthenticationMethods PUBLICKEY\n",
             "sshd: AuthenticationMethods is PUBLICKEY instead of publickey"),
            ("hostbased", "HostbasedAuthentication yes\n", "sshd: HostbasedAuthentication is yes instead of no"),
            ("x11", "X11Forwarding yes\n", "sshd: X11Forwarding is yes instead of no"),
            ("streamlocal", "AllowStreamLocalForwarding all\n", "sshd: AllowStreamLocalForwarding is all instead of no"),
            ("tunnel", "PermitTunnel yes\n", "sshd: PermitTunnel is yes instead of no"),
            ("userenv", "PermitUserEnvironment yes\n", "sshd: PermitUserEnvironment is yes instead of no"))]
        # a link to where the agent writes at runtime
        cases.append(("homelink", "RUN ln -s /var/home/agent/x.conf /etc/ssh/sshd_config.d/00-x.conf\n", {},
                      {"ln -s /var/home/agent/x.conf": {"/etc/ssh/sshd_config.d/00-x.conf":
                                                        {"symlink": "/var/home/agent/x.conf"}}},
                      "sshd: Include /etc/ssh/sshd_config.d/*.conf leads out of /etc and /usr (/etc/ssh/sshd_config)"))
        # the main file itself in a place the agent writes at runtime
        cases.append(("mainlink", "RUN ln -sf /run/user/1000/sshd_config /etc/ssh/sshd_config\n", {},
                      {"ln -sf /run/user/1000/sshd_config": {
                          "/etc/ssh/sshd_config": {"symlink": "/run/user/1000/sshd_config"},
                          "/run/user/1000/sshd_config": SSHD_CONFIG}},
                      "sshd: /etc/ssh/sshd_config leads out of /etc and /usr"))
        cases.append(("main", "COPY sshd_config /etc/ssh/sshd_config\n",
                      {"sshd_config": "PasswordAuthentication yes\n" + SSHD_CONFIG}, {},
                      "sshd: PasswordAuthentication is yes instead of no (/etc/ssh/sshd_config)"))
        cases.append(("noinclude", "COPY sshd_config /etc/ssh/sshd_config\n",
                      {"sshd_config": SSHD_CONFIG.replace("Include ", "#Include ")}, {},
                      "sshd: PasswordAuthentication is not set instead of no"))
        self.sshd_rejected(cases)

    def test_sshd_starting_by_itself_is_rejected(self):
        """#127: sshd.service or sshd.socket enabled, a preset that enables one at first boot,
        sshd@.service or systemd's ssh generator not masked, or options for sshd's command line
        in /etc/sysconfig/sshd discard the Build."""
        wants = {"service": "/etc/systemd/system/multi-user.target.wants/sshd.service",
                 "socket": "/usr/lib/systemd/system/sockets.target.wants/sshd.socket"}
        self.sshd_rejected([
            ("service", "RUN systemctl enable sshd.service\n", {},
             {"systemctl enable sshd.service": {wants["service"]: {"symlink": "/usr/lib/systemd/system/sshd.service"}}},
             f"sshd: sshd.service is enabled ({wants['service']})"),
            ("socket", "RUN ln -s ../sshd.socket /usr/lib/systemd/system/sockets.target.wants/\n", {},
             {"ln -s ../sshd.socket": {wants["socket"]: {"symlink": "../sshd.socket"}}},
             f"sshd: sshd.socket is enabled ({wants['socket']})"),
            ("preset", "COPY x.preset /etc/systemd/system-preset/05-x.preset\n", {"x.preset": "enable sshd*\n"}, {},
             "sshd: the presets enable sshd.service at first boot (/etc/systemd/system-preset/05-x.preset)"),
            ("nopreset", "COPY empty /usr/lib/systemd/system-preset/10-agentbox.preset\n", {"empty": ""}, {},
             "sshd: the presets enable sshd.socket at first boot"),
            ("options", "COPY sshd /etc/sysconfig/sshd\n", {"sshd": 'OPTIONS="-o PasswordAuthentication=yes"\n'}, {},
             "sshd: /etc/sysconfig/sshd adds OPTIONS to sshd's command line"),
            ("attached", "RUN ln -s /usr/lib/systemd/system/sshd.service /etc/systemd/system.attached/x.wants/\n", {},
             {"systemd/system.attached": {"/etc/systemd/system.attached/multi-user.target.wants/sshd.service":
                                          {"symlink": "/usr/lib/systemd/system/sshd.service"}}},
             "sshd: sshd.service is enabled (/etc/systemd/system.attached/multi-user.target.wants/sshd.service)"),
            ("generator", "RUN rm -f /etc/systemd/system-generators/systemd-ssh-generator\n", {}, {},
             "sshd: /etc/systemd/system-generators/systemd-ssh-generator is not masked"),
            ("unmasked", "RUN rm -f /etc/systemd/system/sshd@.service\n", {}, {},
             "sshd: /etc/systemd/system/sshd@.service is not masked"),
            ("upholds", "RUN ln -s ../sshd.service /etc/systemd/system/multi-user.target.upholds/\n", {},
             {"multi-user.target.upholds": {"/etc/systemd/system/multi-user.target.upholds/sshd.service":
                                            {"symlink": "../sshd.service"}}},
             "sshd: sshd.service is enabled (/etc/systemd/system/multi-user.target.upholds/sshd.service)"),
        ])

    def test_harmless_sshd_settings_are_fine(self):
        """A file of its own that changes nothing the Safeguard holds passes, and so do Fedora's own
        empty OPTIONS."""
        self.image("motd", DERIVED + "COPY x.conf /etc/ssh/sshd_config.d/60-x.conf\nCOPY sshd /etc/sysconfig/sshd\n",
                   **{"x.conf": "Banner /etc/issue.net\nPasswordAuthentication yes\nPidFile /run/sshd.pid\n"
                                "ModuliFile /etc/ssh/moduli\n",
                      "sshd": "# OPTIONS=\nOPTIONS=\"\"\n"})
        self.built("motd")

    def test_crlf_lines_read_as_sshd_reads_them(self):
        """sshd takes a trailing carriage return as a blank: a compliant drop-in written with CRLF passes."""
        self.image("crlf", DERIVED + "COPY x.conf /etc/ssh/sshd_config.d/00-x.conf\n",
                   **{"x.conf": "PasswordAuthentication no\r\nAuthenticationMethods publickey\r\n"})
        self.built("crlf")

    def test_an_image_not_built_on_the_base_build_is_rejected(self):
        self.image("weak", "FROM quay.io/fedora/fedora-bootc:44\nRUN dnf -y install clang\n")
        self.rejected("weak", f"not built on the Base Build {self.base}", "npm: global configuration")

    def test_a_link_leading_out_of_the_image_counts_as_missing(self):
        """An absolute link is resolved inside the Image, never on the Host."""
        self.write("etc/npmrc-of-the-host", "ignore-scripts=true\nmin-release-age=2\n")
        self.image("weak", DERIVED + "RUN rm -f /etc/npmrc\n")
        with open(os.path.join(self.dir, "run.json")) as f:
            effects = json.load(f)
        effects["rm -f /etc/npmrc"] = {"/etc/npmrc": {"symlink": self.path("etc/npmrc-of-the-host")}}
        with open(os.path.join(self.dir, "run.json"), "w") as f:
            json.dump(effects, f)
        self.rejected("weak", "npm: global configuration /etc/npmrc is missing")

    def test_a_derived_image_needs_a_checked_base_build(self):
        os.remove(self.path(f"{IMAGES}/base.qcow2"))
        os.symlink(f"base-{OLD}.qcow2", self.path(f"{IMAGES}/base.qcow2"))
        self.image("rust", DERIVED)
        code, out = self.build("rust")
        self.assertEqual(code, 1)
        self.assertIn("the Base image has no checked Build, run agentbox build base first", out)
        self.assertEqual(self.newest("rust")["status"], "failed")

    def test_an_image_missing_in_the_release_fails(self):
        code, out = self.build("nope")
        self.assertEqual(code, 1)
        self.assertIn(f"Image nope does not exist in Release {RELEASE}", out)


class SafeReadTest(unittest.TestCase):
    """ADR 0008, amended by ADR 0019: code in a Build can craft any file, so the check, as root on
    the Host, parses regular files only and at most MAX_READ bytes of each."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="image-")
        self.addCleanup(shutil.rmtree, self.root)
        os.makedirs(os.path.join(self.root, "etc"))

    def test_a_fifo_or_a_directory_is_not_read(self):
        os.mkfifo(os.path.join(self.root, "etc/npmrc"))         # opening it to read would block
        os.mkdir(os.path.join(self.root, "etc/gitconfig"))
        self.assertIsNone(safeguards.read(self.root, "/etc/npmrc"))
        self.assertIsNone(safeguards.read(self.root, "/etc/gitconfig"))

    def test_a_file_over_the_limit_is_not_read_and_fails_the_check(self):
        """Padding must not hide a setting beyond the limit: such a file fails the check."""
        self.assertEqual(safeguards.MAX_READ, 1 << 20)        # the 1 MiB ARCHITECTURE names
        path = os.path.join(self.root, "etc/gitconfig")
        with open(path, "wb") as f:
            f.write(b"[core]\n\thooksPath = /usr/lib/agentbox/hooks\n" + b"#" * safeguards.MAX_READ +
                    b"\n[core]\n\thooksPath = .githooks\n")
        self.assertIsNone(safeguards.read(self.root, "/etc/gitconfig"))
        problems, _, _ = safeguards.check(self.root, 2)
        self.assertIn("/etc/gitconfig is larger than 1 MiB and cannot be checked", problems)
        with open(path, "wb") as f:
            f.write(b"#" * safeguards.MAX_READ)               # exactly the limit is read
        self.assertEqual(len(safeguards.read(self.root, "/etc/gitconfig")), safeguards.MAX_READ)
        problems, _, _ = safeguards.check(self.root, 2)
        self.assertFalse([p for p in problems if "cannot be checked" in p])


class SshdConfigTest(unittest.TestCase):
    """#127: the check reads sshd's configuration as sshd does: Includes where they stand, in
    name order, hidden files left out, the first value winning, AllowUsers and HostKey adding up."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sshd-")
        self.addCleanup(shutil.rmtree, self.root)

    def files(self, files):
        for rel, content in files.items():
            path = os.path.join(self.root, rel.lstrip("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(content)

    TREE = {
        "etc/ssh/sshd_config": "Include sshd_config.d/*.conf\nInclude /etc/ssh/extra/b /etc/ssh/extra/a\n"
                               "PasswordAuthentication yes\nAllowUsers agent\nX11Forwarding = yes\n",
        "etc/ssh/sshd_config.d/20-b.conf": "x11forwarding no\nGatewayPorts=no # a comment\n",
        "etc/ssh/sshd_config.d/10-a.conf": "Include /etc/ssh/nested.conf\n\tPermitRootLogin no\n",
        "etc/ssh/sshd_config.d/.00-hidden.conf": "PermitRootLogin yes\n",
        "etc/ssh/sshd_config.d/05-a.txt": "PermitRootLogin yes\n",
        "etc/ssh/nested.conf": "AuthorizedKeysFile \"/run/agentbox/ssh/authorized_keys\" /a#b 'c d' #e\n"
                               "AllowUsers bob\n",
        "etc/ssh/extra/a": "PasswordAuthentication no\nHostKey /a\n",
        "etc/ssh/extra/b": "HostKey /b\nAllowTcpForwarding remote\n",
    }

    def test_includes_in_order_and_the_first_value_wins(self):
        self.files(self.TREE)
        first, lists, problems = safeguards.sshd_config(self.root)
        self.assertEqual(problems, [])
        self.assertEqual(first["permitrootlogin"], ("no", "/etc/ssh/sshd_config.d/10-a.conf"))
        self.assertEqual(first["x11forwarding"], ("no", "/etc/ssh/sshd_config.d/20-b.conf"))
        self.assertEqual(first["gatewayports"], ("no", "/etc/ssh/sshd_config.d/20-b.conf"))
        self.assertEqual(first["passwordauthentication"], ("no", "/etc/ssh/extra/a"))
        self.assertEqual(first["authorizedkeysfile"], ("/run/agentbox/ssh/authorized_keys /a#b c d", "/etc/ssh/nested.conf"))
        self.assertEqual(lists, {"allowusers": ["bob", "agent"], "hostkey": ["/b", "/a"]})

    @unittest.skipUnless(os.path.exists("/usr/sbin/sshd"), "needs OpenSSH's sshd")
    def test_sshd_itself_reads_the_same(self):
        """The same files read by `sshd -G` (which needs no host keys), the Host's own files
        replaced by these: the check and sshd agree on every value the Safeguard holds."""
        tree = {rel.replace("etc/ssh", "conf"): content.replace("/etc/ssh/", f"{self.root}/conf/")
                .replace("Include sshd_config.d", f"Include {self.root}/conf/sshd_config.d")
                for rel, content in self.TREE.items()}
        self.files(tree)
        main = f"{self.root}/conf/sshd_config"
        r = subprocess.run(["/usr/sbin/sshd", "-G", "-f", main], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        seen = {}
        for line in r.stdout.splitlines():
            key, _, value = line.partition(" ")
            seen.setdefault(key, []).append(value)
        with mock.patch.object(safeguards, "SSHD_CONFIG", main), \
                mock.patch.object(safeguards, "SSHD_INCLUDE_ROOTS", (self.root + "/",)):
            first, lists, problems = safeguards.sshd_config("/")
        self.assertEqual(problems, [])
        for keyword in ("passwordauthentication", "permitrootlogin", "x11forwarding", "gatewayports",
                        "authorizedkeysfile", "allowtcpforwarding"):
            self.assertEqual(seen[keyword], [first[keyword][0]], keyword)
        self.assertEqual(seen["allowusers"], lists["allowusers"])
        self.assertEqual(seen["hostkey"], lists["hostkey"])

    def test_a_missing_main_file_an_include_loop_and_a_broken_line_are_problems(self):
        self.assertIn("sshd: /etc/ssh/sshd_config is missing", safeguards.sshd_config(self.root)[2])
        self.files({"etc/ssh/sshd_config": "Include sshd_config\n"})
        self.assertIn("sshd: Include nested deeper than 16 (/etc/ssh/sshd_config)", safeguards.sshd_config(self.root)[2])
        self.files({"etc/ssh/sshd_config": 'AuthorizedKeysFile "/run/agentbox/ssh/authorized_keys\n'})
        self.assertEqual(safeguards.sshd_config(self.root)[2], ["sshd: line 1 of /etc/ssh/sshd_config cannot be read"])

    def test_a_link_out_of_the_image_is_not_followed(self):
        self.files({"outside.conf": "PasswordAuthentication no\n", "etc/ssh/sshd_config": "Include /etc/ssh/x.conf\n"})
        # an absolute target counts from the Image's root, never the Host's
        os.symlink(os.path.join(self.root, "outside.conf"), os.path.join(self.root, "etc/ssh/x.conf"))
        self.assertNotIn("passwordauthentication", safeguards.sshd_config(self.root)[0])


class AllTest(ImagesTest):
    def test_all_builds_the_base_image_then_every_other_image_on_it(self):
        self.image("rust", DERIVED)
        self.image("weak", DERIVED + "COPY npmrc /etc/npmrc\n", npmrc="ignore-scripts=false\n")
        code, out = self.build("all")
        self.assertEqual(code, 1, out)               # one of them was rejected
        images = self.overview()
        base = images["base"]["builds"][0]
        self.assertEqual(base["status"], "ok")
        self.assertEqual(images["rust"]["builds"][0]["base_build"], base["build"])
        self.assertEqual(images["rust"]["builds"][0]["status"], "ok")
        self.assertEqual(images["weak"]["builds"][0]["status"], "rejected")
        # one copy of the Release's files for all of them
        contexts = [c["argv"][-1] for c in self.podman("build")]
        self.assertEqual([c.rsplit("/", 1)[-1] for c in contexts], ["src", "rust", "weak"])
        self.assertEqual({c.rsplit("/src", 1)[0] for c in contexts}, {contexts[0].rsplit("/src", 1)[0]})
        self.assertEqual(sorted(e["AGENTBOX_ACTION"] for e in self.activity()), ["build.ok", "build.ok",
                                                                                 "build.rejected"])
        self.assertEqual({b["release"] for i in images.values() for b in i["builds"][:1]}, {RELEASE})


class FailedBuildTest(ImagesTest):
    def failed(self, target="base"):
        code, out = self.build(target)
        self.assertEqual(code, 1, out)
        self.assertIn(f"The previous Build stays in use ({OLD})", out)
        self.assertEqual(self.current(), f"base-{OLD}.qcow2")
        new = self.newest()
        self.assertEqual(new["status"], "failed")
        [entry] = self.activity()
        self.assertEqual((entry["AGENTBOX_ACTION"], entry["AGENTBOX_OUTCOME"]), ("build.failed", "failed"))
        # a Reset still gets the previous Build
        self.assertIn(f"work: fresh System disk (base-{OLD}.qcow2)", self.ok("reset", "work", "--no-start"))
        return new, entry

    def test_a_failing_podman_build_leaves_the_previous_build_in_use(self):
        self.scenario(podman_fails={"build": ["localhost/agentbox/base:"]})
        new, entry = self.failed()
        self.assertEqual(new["error"], "podman build failed (exit 1)")
        self.assertIn(f"Build base-{new['build']} failed: podman build failed", entry["AGENTBOX_DESCRIPTION"])
        # a failed step of the Build has no error code: the action says what failed, the
        # message how
        self.assertEqual((entry["AGENTBOX_PARAM_IMAGE"], entry["AGENTBOX_PARAM_BUILD"]), ("base", new["build"]))
        self.assertTrue(entry["AGENTBOX_PARAM_MESSAGE"].startswith("podman build failed"), entry)
        self.assertNotIn("AGENTBOX_ERROR", entry)
        self.assertFalse(self.exists(f"{IMAGES}/base-{new['build']}.qcow2"))

    def test_a_failing_disk_build_leaves_the_previous_build_in_use(self):
        self.scenario(podman_fails={"run": ["localhost/agentbox/base:"]})
        new, _ = self.failed()
        self.assertEqual(new["error"], "bootc-image-builder failed (exit 1)")

    def test_without_the_files_of_the_release_the_previous_build_stays_in_use(self):
        shutil.rmtree(self.source)
        new, entry = self.failed()
        self.assertEqual((new["step"], new["release"], new["error"]),
                         ("source", None, f"{self.source}/vm/Containerfile is missing: the Release is not fully "
                                          "installed"))
        self.assertIn("failed: " + new["error"], entry["AGENTBOX_DESCRIPTION"])
        # nothing built or pulled: podman was only asked whether the pinned images are there
        self.assertEqual([c["argv"] for c in self.podman() if c["argv"][:2] != ["image", "exists"]], [])

    def test_a_failed_build_shows_in_the_overview(self):
        self.scenario(podman_fails={"build": ["localhost/agentbox/base:"]})
        self.build()
        out = self.ok("images")
        self.assertRegex(out, r"(?m)^  \d{8}-\d{6} +failed .* podman build failed \(exit 1\)$")
        self.assertEqual(self.json("images")["images"][0]["current"], OLD)

    def test_an_interrupted_build_is_marked_failed_by_the_next_one(self):
        self.write("var/lib/agentbox/builds/base-20261102-100000.json", json.dumps(
            {"image": "base", "build": "20261102-100000", "status": "running", "step": "disk",
             "started": 1793600000, "finished": None}))
        os.makedirs(self.path(f"{IMAGES}/.build-base-20261102-100000/qcow2"))
        self.built()
        self.assertEqual(self.builds()["20261102-100000"]["status"], "failed")
        self.assertEqual(self.builds()["20261102-100000"]["error"], "interrupted")
        self.assertFalse(self.exists(f"{IMAGES}/.build-base-20261102-100000"))


class KeepTest(ImagesTest):
    def several(self, n):
        out = []
        for _ in range(n):
            self.built()
            out.append(self.newest()["build"])
            time.sleep(1.1)       # Build ids are per second
        return out

    def files(self):
        return sorted(n for n in os.listdir(self.path(IMAGES)) if n.startswith("base-"))

    def test_only_the_newest_builds_kept_are_kept(self):
        self.ok("set-settings", "builds_kept=2")
        a, b, c = self.several(3)
        self.assertEqual(self.files(), [f"base-{b}.qcow2", f"base-{c}.qcow2"])
        self.assertEqual(sorted(self.builds()), [b, c])
        self.assertIn("1 old Build removed", self.activity()[-1]["AGENTBOX_DESCRIPTION"])
        self.assertEqual(self.activity()[-1]["AGENTBOX_PARAM_REMOVED"], "1")

    def test_builds_in_use_are_never_deleted(self):
        self.ok("set-settings", "builds_kept=1")
        self.system_disk("work", OLD)
        a, = self.several(1)
        self.system_disk("priv", a)
        b, c = self.several(2)
        self.assertEqual(self.files(), [f"base-{OLD}.qcow2", f"base-{a}.qcow2", f"base-{c}.qcow2"])
        builds = self.builds()
        self.assertEqual(builds[OLD]["used_by"], ["work"])
        self.assertEqual(builds[a]["used_by"], ["priv"])

    def test_builds_a_vm_is_pinned_to_are_never_deleted(self):
        self.ok("set-settings", "builds_kept=1")
        a, = self.several(1)
        self.ok("set-image", "priv", "base", "--build", a)
        self.several(2)
        self.assertIn(f"base-{a}.qcow2", self.files())
        self.assertEqual(self.builds()[a]["pinned_by"], ["priv"])

    def test_nothing_is_deleted_while_a_system_disk_cannot_be_read(self):
        self.ok("set-settings", "builds_kept=1")
        self.write("var/lib/agentbox/vms/work-system.qcow2", "", mode=0)
        out = self.built()
        self.assertIn("Old Builds stay: not every System disk is readable", out)
        self.assertEqual(len(self.files()), 2)
        self.assertIsNone(self.builds()[OLD]["used_by"])

    def test_failed_builds_beyond_builds_kept_are_forgotten(self):
        self.ok("set-settings", "builds_kept=1")
        self.scenario(podman_fails={"build": ["localhost/agentbox/base:"]})
        for _ in range(3):
            self.build()
            time.sleep(1.1)
        self.scenario()
        self.built()
        self.assertEqual(sorted(b["status"] for b in self.builds().values()), ["failed", "ok"])


class PinTest(ImagesTest):
    def reset(self, vm="priv"):
        return self.ok("reset", vm, "--no-start")

    def test_rollback_of_a_vm_to_an_earlier_build(self):
        self.built()
        new = self.newest()["build"]
        self.assertIn(f"priv: fresh System disk (base-{new}.qcow2)", self.reset())
        out = self.ok("set-image", "priv", "base", "--build", OLD)
        self.assertIn("applies from the next Reset", out)
        self.assertEqual(vm_records.read(self.root, "priv")["build"], OLD)
        self.assertIn(f"priv: fresh System disk (base-{OLD}.qcow2)", self.reset())
        self.assertIn(f"work: fresh System disk (base-{new}.qcow2)", self.reset("work"))
        # back to the current Build
        self.ok("set-image", "priv", "base")
        self.assertIsNone(vm_records.read(self.root, "priv")["build"])
        self.assertIn(f"priv: fresh System disk (base-{new}.qcow2)", self.reset())

    def test_a_change_applies_at_the_next_reset_only(self):
        self.built()
        self.forget_calls()
        self.ok("set-image", "priv", "base", "--build", OLD)
        # nothing touches the VM or its disks until it is reset
        self.assertEqual([c for c in self.calls() if "dom" in c], [])
        self.assertFalse([c for c in self.calls("qemu-img") if c["argv"][0] == "create"])
        self.assertEqual(self.builds()[OLD]["pinned_by"], ["priv"])

    def test_a_vm_moves_to_another_image(self):
        self.built()
        self.image("rust", DERIVED)
        self.built("rust")
        rust = self.newest("rust")["build"]
        self.ok("set-image", "priv", "rust")
        self.assertIn(f"priv: fresh System disk (rust-{rust}.qcow2)", self.reset())
        self.assertEqual(self.overview()["rust"]["vms"], ["priv"])

    def test_only_builds_that_exist_and_passed_can_be_chosen(self):
        self.scenario(podman_fails={"build": ["localhost/agentbox/base:"]})
        self.build()
        failed = self.newest()["build"]
        for args, message in ((["priv", "base", "--build", failed], f"Build {failed} of Image base does not exist"),
                              (["priv", "base", "--build", "20250101-0000"], "does not exist"),
                              (["priv", "rust"], "Image rust has no Build, run agentbox build rust first"),
                              (["priv", "Base"], "invalid Image"), (["priv", "base", "--build", "x"],
                                                                        "invalid Build"),
                              (["nope", "base"], "No such VM"), (["priv"], "set-image <vm> <image>")):
            with self.subTest(args=args):
                code, out, err = self.run_agentbox("set-image", *args)
                self.assertNotEqual(code, 0)
                self.assertIn(message, err)
        self.assertEqual(vm_records.read(self.root, "priv")["build"], None)

    def test_a_pinned_build_that_is_gone_stops_the_reset(self):
        vm_records.write(self.root, record("priv", 2, build="20250101-0000"))
        code, out, err = self.run_agentbox("reset", "priv", "--no-start")
        self.assertEqual(code, 1)
        self.assertIn("priv: Build 20250101-0000 of Image base does not exist", err)

    def test_setting_the_image_is_recorded_in_activity(self):
        self.ok("--actor=Firefox/Linux (192.0.2.23)", "set-image", "priv", "base", "--build", OLD)
        [entry] = [e for e in self.journald.entries() if e["AGENTBOX_ACTION"] == "set-image"]
        self.assertEqual((entry["AGENTBOX_KIND"], entry["AGENTBOX_VM"]), ("build", "priv"))
        self.assertIn(f"Image base, pinned to Build {OLD}, from the next Reset", entry["AGENTBOX_DESCRIPTION"])
        self.assertEqual((entry["AGENTBOX_PARAM_IMAGE"], entry["AGENTBOX_PARAM_BUILD"]), ("base", OLD))
        self.ok("set-image", "priv", "base", "--build", OLD)     # unchanged: no entry
        self.assertEqual(len([e for e in self.journald.entries() if e["AGENTBOX_ACTION"] == "set-image"]), 1)


class MigrationTest(ImagesTest):
    """The Builds made before (vm/build-disk.sh): base-<YYYYMMDD-HHMM>.qcow2 and the link base.qcow2."""

    def setUp(self):
        super().setUp()
        for n in ("base.qcow2", f"base-{OLD}.qcow2"):
            os.remove(self.path(f"{IMAGES}/{n}"))
        for stamp in ("20261018-0312", "20261025-0310"):
            self.write(f"{IMAGES}/base-{stamp}.qcow2", "")
        os.symlink("base-20261025-0310.qcow2", self.path(f"{IMAGES}/base.qcow2"))
        self.system_disk("work", "20261018-0312")
        self.system_disk("priv", "20261025-0310")

    def test_they_are_builds_of_the_base_image(self):
        builds = self.builds()
        self.assertEqual(sorted(builds), ["20261018-0312", "20261025-0310"])
        self.assertEqual({b["status"] for b in builds.values()}, {"migrated"})
        self.assertTrue(builds["20261025-0310"]["current"])
        self.assertEqual(builds["20261018-0312"]["used_by"], ["work"])
        self.assertEqual(builds["20261025-0310"]["used_by"], ["priv"])
        self.assertEqual(self.overview()["base"]["vms"], ["priv", "work"])

    def test_existing_system_disks_keep_working(self):
        self.assertIn("work: fresh System disk (base-20261025-0310.qcow2)", self.ok("reset", "work", "--no-start"))
        self.ok("set-image", "priv", "base", "--build", "20261018-0312")
        self.assertIn("priv: fresh System disk (base-20261018-0312.qcow2)", self.ok("reset", "priv", "--no-start"))

    def test_a_new_build_replaces_them_and_unused_ones_go(self):
        self.ok("set-settings", "builds_kept=1")
        self.built()
        new = self.newest()["build"]
        self.assertEqual(self.current(), f"base-{new}.qcow2")
        # both are still System disks' backing files
        self.assertEqual(sorted(self.builds()), ["20261018-0312", "20261025-0310", new])
        self.ok("reset", "work", "--no-start")
        self.ok("reset", "priv", "--no-start")
        time.sleep(1.1)
        self.built()
        # now unused, beyond builds_kept: gone; the first new one stays as long as work and priv use it
        self.assertEqual(sorted(self.builds()), [new, self.newest()["build"]])
        self.assertFalse(self.exists(f"{IMAGES}/base-20261018-0312.qcow2"))


class StartTest(ImagesTest):
    def setUp(self):
        super().setUp()
        self.ok("regenerate")
        self.forget_calls()

    def test_build_starts_the_unit_of_the_image(self):
        out = self.ok("--actor=Firefox/Linux (192.0.2.23)", "build", "base")
        self.assertIn("agentbox-build@base.service", out)
        self.assertEqual(self.systemctl(), [["is-active", "agentbox-build@base.service"],
                                            ["start", "--no-block", "agentbox-build@base.service"]])
        with open(self.path("var/lib/agentbox/builds/request-base.json")) as f:
            self.assertEqual(json.load(f), {"actor": "Firefox/Linux (192.0.2.23)", "reset": []})
        [entry] = [e for e in self.journald.entries() if e["AGENTBOX_ACTION"] == "build"]
        self.assertEqual((entry["AGENTBOX_KIND"], entry["AGENTBOX_DESCRIPTION"]), ("build", "Start a Build of base"))
        # the unit then runs the Build with that actor
        self.built()
        self.assertEqual(self.activity()[0]["AGENTBOX_ACTOR"], "Firefox/Linux (192.0.2.23)")

    def test_build_all_and_json(self):
        result = self.json("build", "--all")
        self.assertEqual((result["image"], result["unit"], result["started"]), ("all", "agentbox-build@all.service",
                                                                                True))
        self.assertIn(["start", "--no-block", "agentbox-build@all.service"], self.systemctl())

    def test_a_running_build_is_not_started_again(self):
        self.scenario(systemctl_active=["agentbox-build@base.service"])
        code, out, err = self.run_agentbox("build", "base")
        self.assertEqual(code, 1)
        self.assertIn("a Build of base is running already", err)
        self.assertNotIn("start", [c[0] for c in self.systemctl()])

    # the CLI with `systemctl start` failing as systemctl cannot: not answering in time, or not
    # startable (a missing or non-executable program would be looked for further on PATH, up to
    # the Host's own systemctl, so subprocess.run is replaced for that one call instead)
    BROKEN_START = """
import subprocess, sys
sys.path.insert(0, sys.argv[1])
how, real = sys.argv[2], subprocess.run
def run(argv, *a, **kw):
    if argv[:2] == ["systemctl", "start"]:
        if how == "timeout":
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        raise PermissionError(13, "Permission denied")
    return real(argv, *a, **kw)
subprocess.run = run
from agentbox.cli import main
sys.argv = ["agentbox", "build", "base"]
sys.exit(main())
"""

    def broken_start(self, how):
        env = {"PATH": os.path.join(self.dir, "bin") + ":" + os.environ["PATH"], "FAKE_VIRSH_DIR": self.dir,
               "FAKE_DIR": self.dir, "AGENTBOX_ROOT": self.root, "LANG": "C.UTF-8", "TZ": "UTC"}
        r = subprocess.run([sys.executable, "-I", "-c", self.BROKEN_START, REPO, how], capture_output=True,
                           text=True, env=env, timeout=60)
        return r.returncode, r.stderr

    def test_a_failed_start_takes_its_request_back_so_the_next_start_works(self):
        # the request file goes on every failure of the start, so a second start right after is
        # not refused as "being started already"
        for how, said in (("timeout", "does not answer within 60 s"), ("unstartable", "cannot be started"),
                          ("exit code", "failed")):
            with self.subTest(how=how):
                if how == "exit code":
                    self.scenario(systemctl_fails=["start"])
                    code, _, err = self.run_agentbox("build", "base")
                else:
                    code, err = self.broken_start(how)
                self.assertEqual(code, 1, err)
                self.assertIn(said, err)
                self.assertNotIn("being started already", err)
                self.assertFalse(self.exists("var/lib/agentbox/builds/request-base.json"))
        self.scenario()
        out = self.ok("build", "base")
        self.assertIn("agentbox-build@base.service", out)
        self.assertTrue(self.exists("var/lib/agentbox/builds/request-base.json"))

    def test_invalid_calls_are_refused(self):
        for args in (["build"], ["build", "base", "--all"], ["build", "Base"], ["build", "all"], ["build", "-x"],
                     ["build", "base", "rust"], ["build", "../x"]):
            with self.subTest(args=args):
                code, _, _ = self.run_agentbox(*args)
                self.assertNotEqual(code, 0)
        self.assertNotIn("start", [c[0] for c in self.systemctl()])

    def test_without_the_unit_nothing_starts(self):
        os.remove(self.path("etc/systemd/system/agentbox-build@.service"))
        code, out, err = self.run_agentbox("build", "base")
        self.assertEqual(code, 1)
        self.assertIn("run agentbox regenerate first", err)


class TakeBackTest(unittest.TestCase):
    """A failed start takes its request file back only while it is still its own and no unit of
    the target runs to take it (images._take_back)."""

    def setUp(self):
        sys.path.insert(0, REPO)
        from agentbox import images, paths
        self.images = images
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = os.path.join(tmp.name, "request-base.json")
        for args in ((paths, "STATE", tmp.name), (images, "REQUEST_LOCK", os.path.join(tmp.name, "lock")),
                     (images, "_request_file", lambda t: self.file)):
            patcher = mock.patch.object(*args)
            patcher.start()
            self.addCleanup(patcher.stop)

    def take_back(self, content, active=False):
        with open(self.file, "wb") as f:
            f.write(content)
        with mock.patch.object(self.images.states, "build_running", return_value=active):
            self.images._take_back("base", "agentbox-build@base.service", b"mine")
        return os.path.exists(self.file)

    def test_its_own_request_goes(self):
        self.assertFalse(self.take_back(b"mine"))

    def test_another_caller_s_request_stays(self):
        self.assertTrue(self.take_back(b"theirs"))

    def test_a_unit_that_runs_after_all_keeps_it(self):
        self.assertTrue(self.take_back(b"mine", active=True))


class UpdateTest(ImagesTest):
    """An Update (#104): `build <image> --reset <vm>...` starts the Build of the Image; when it
    becomes the current one, its unit resets those VMs onto it. A failed Build resets nothing."""
    ACTOR = "Firefox/Linux (192.0.2.23)"
    REQUEST = "var/lib/agentbox/builds/request-base.json"

    def setUp(self):
        super().setUp()
        self.ok("regenerate")
        self.forget_calls()

    def update(self, *vms):
        args = [a for vm in vms for a in ("--reset", vm)]
        return self.ok(f"--actor={self.ACTOR}", "build", "base", *args)

    def resets(self):
        return [(e["AGENTBOX_VM"], e["AGENTBOX_OUTCOME"], e["AGENTBOX_DESCRIPTION"])
                for e in self.journald.entries() if e.get("AGENTBOX_ACTION") == "reset.update"]

    def disk(self, vm):
        with open(self.path(f"var/lib/agentbox/vms/{vm}-system.qcow2")) as f:
            return os.path.basename(json.load(f)["backing-filename"])

    def state(self, vm):
        with open(os.path.join(self.dir, "domains.json")) as f:
            return json.load(f).get(f"agentbox-{vm}", {}).get("state", "running")

    def holding(self, vm):
        """Hold the VM's lifecycle lock (as a Restart would) until the returned file is closed."""
        lock = self.path(f"var/lib/agentbox/locks/lifecycle-{vm}.lock")
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        f = open(lock, "a")
        self.addCleanup(f.close)
        fcntl.flock(f, fcntl.LOCK_EX)
        return f

    def build_ended(self):
        """The Build of the run is recorded as done (then its unit goes on to the Resets)."""
        recs = []
        for n in os.listdir(self.path("var/lib/agentbox/builds")):
            if n.startswith("base-") and n.endswith(".json"):
                with open(self.path(f"var/lib/agentbox/builds/{n}")) as f:
                    recs.append(json.load(f))
        return any(r.get("status") == "ok" and r.get("ended") and r["build"] != OLD for r in recs)

    def test_the_build_then_a_reset_of_the_vms_picked_onto_it(self):
        self.ok("pause", "priv")
        self.forget_calls()
        out = self.update("work", "priv")
        self.assertIn("if it succeeds, then a Reset of work, priv", out)
        with open(self.path(self.REQUEST)) as f:
            self.assertEqual(json.load(f), {"actor": self.ACTOR, "reset": ["work", "priv"]})
        [started] = [e for e in self.journald.entries() if e["AGENTBOX_ACTION"] == "build"]
        self.assertEqual(started["AGENTBOX_DESCRIPTION"], "Start a Build of base, then a Reset of work, priv")
        self.assertEqual((started["AGENTBOX_PARAM_IMAGE"], started["AGENTBOX_PARAM_RESET"]), ("base", "work, priv"))
        # nothing is reset before the Build is done
        self.assertEqual([c for c in self.calls() if c["cmd"] in ("shutdown", "destroy", "start")], [])
        out = self.built()
        new = self.newest()["build"]
        self.assertEqual((self.disk("work"), self.disk("priv")), (f"base-{new}.qcow2", f"base-{new}.qcow2"))
        self.assertIn(f"== work: Reset after the Update of base (Build {new})", out)
        # work ran and runs again; priv was paused: its Pause is discarded and it stays off
        self.assertEqual([(c["cmd"], c["dom"]) for c in self.calls() if c["cmd"] in ("shutdown", "start")],
                         [("shutdown", "agentbox-work"), ("start", "agentbox-work")])
        self.assertEqual(self.resets(), [
            ("work", "ok", f"Reset after the Update onto Build base-{new}, started again"),
            ("priv", "ok", f"Reset after the Update onto Build base-{new}")])
        self.assertEqual([{k: v for k, v in e.items() if k.startswith("AGENTBOX_PARAM_")} for e in self.journald.entries()
                          if e["AGENTBOX_ACTION"] == "reset.update"], [
            {"AGENTBOX_PARAM_IMAGE": "base", "AGENTBOX_PARAM_BUILD": new, "AGENTBOX_PARAM_STARTED": "true"},
            {"AGENTBOX_PARAM_IMAGE": "base", "AGENTBOX_PARAM_BUILD": new}])
        entries = [e for e in self.journald.entries() if e["AGENTBOX_ACTION"] in ("build.ok", "reset.update")]
        self.assertEqual([e["AGENTBOX_ACTION"] for e in entries], ["build.ok", "reset.update", "reset.update"])
        self.assertEqual({e["AGENTBOX_ACTOR"] for e in entries}, {self.ACTOR})
        self.assertEqual(self.json("images")["images"][0]["builds"][0]["used_by"], ["priv", "work"])

    def test_a_failed_build_resets_nothing(self):
        self.system_disk("work", OLD)
        self.update("work")
        self.scenario(podman_fails={"build": ["localhost/agentbox/base:"]})
        code, out = self.build()
        self.assertEqual(code, 1, out)
        self.assertIn("== No Reset of work: the Build of base failed", out)
        self.assertEqual([c for c in self.calls() if c["cmd"] in ("shutdown", "destroy", "start")], [])
        self.assertFalse([c for c in self.calls("qemu-img") if c["argv"][0] == "create"])
        self.assertEqual(self.disk("work"), f"base-{OLD}.qcow2")
        self.assertEqual(self.resets(), [("work", "failed", "No Reset after the Update: the Build of base "
                                                            "failed")])
        [entry] = [e for e in self.journald.entries() if e["AGENTBOX_ACTION"] == "reset.update"]
        self.assertEqual((entry["AGENTBOX_PARAM_SKIPPED"], entry["AGENTBOX_PARAM_FAILED_BUILDS"]), ("true", "base"))

    def test_a_build_the_check_discards_resets_nothing(self):
        self.system_disk("work", OLD)
        os.remove(os.path.join(self.source, "vm/files/usr/lib/agentbox/hooks/pre-push"))
        self.update("work")
        code, out = self.build()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.newest()["status"], "rejected")
        self.assertEqual(self.disk("work"), f"base-{OLD}.qcow2")
        self.assertEqual([c for c in self.calls() if c["cmd"] in ("shutdown", "destroy", "start")], [])
        self.assertEqual([vm for vm, outcome, _ in self.resets() if outcome == "failed"], ["work"])

    def test_without_the_files_of_the_release_nothing_is_reset_either(self):
        shutil.rmtree(self.source)
        self.update("priv")
        code, out = self.build()
        self.assertEqual(code, 1, out)
        self.assertEqual([vm for vm, _, _ in self.resets()], ["priv"])
        self.assertFalse([c for c in self.calls("qemu-img") if c["argv"][0] == "create"])

    def test_a_vm_that_changed_meanwhile_is_left_alone_and_the_others_reset(self):
        self.update("work", "priv")
        self.ok("set-image", "priv", "base", "--build", OLD)
        code, out = self.build()
        self.assertEqual(code, 1, out)          # the unit says something did not work
        new = self.newest()["build"]
        self.assertEqual(self.newest()["status"], "ok")
        self.assertEqual(self.disk("work"), f"base-{new}.qcow2")
        self.assertEqual(self.resets(), [
            ("work", "ok", f"Reset after the Update onto Build base-{new}, started again"),
            ("priv", "failed", f"Reset after the Update of base failed: priv now uses Build {OLD} of base, "
                               "no Reset; the VM is running")])
        failed = self.journald.entries()[-1]
        self.assertEqual((failed["AGENTBOX_ERROR"], failed["AGENTBOX_ERROR_PARAM_VM"], failed["AGENTBOX_PARAM_RUNNING"]),
                         ("vm_pinned", "priv", "true"))

    def test_a_newer_build_current_by_the_reset_is_the_one_used_and_named(self):
        self.update("work")
        lock = self.holding("work")
        unit = self.build_in_background()
        self.wait_for(self.build_ended, "the Build did not end")
        # meanwhile another Build became the current one
        newer = "29991231-235959"
        self.write(f"{IMAGES}/base-{newer}.qcow2", "{}")
        self.write(f"var/lib/agentbox/builds/base-{newer}.json", json.dumps(
            {"image": "base", "build": newer, "status": "ok", "started": 1, "finished": 2}))
        os.symlink(f"base-{newer}.qcow2", self.path(f"{IMAGES}/.base.qcow2.new"))
        os.replace(self.path(f"{IMAGES}/.base.qcow2.new"), self.path(f"{IMAGES}/base.qcow2"))
        lock.close()
        out, _ = unit.communicate(timeout=60)
        self.assertEqual(unit.returncode, 0, out)
        self.assertEqual(self.disk("work"), f"base-{newer}.qcow2")
        [entry] = [e for e in self.journald.entries() if e.get("AGENTBOX_ACTION") == "reset.update"]
        self.assertEqual((entry["AGENTBOX_DESCRIPTION"], entry["AGENTBOX_PARAM_BUILD"]),
                         (f"Reset after the Update onto Build base-{newer}, started again", newer))

    def test_a_reset_failing_after_the_stop_starts_the_vm_again_on_its_old_disk(self):
        self.system_disk("work", OLD)
        self.update("work")
        lock = self.holding("work")
        unit = self.build_in_background()
        self.wait_for(self.build_ended, "the Build did not end")
        os.remove(self.path(f"{IMAGES}/base.qcow2"))       # no current Build any more
        lock.close()
        out, _ = unit.communicate(timeout=60)
        self.assertEqual(unit.returncode, 1, out)
        self.assertIn("work started again (System disk unchanged)", out)
        self.assertEqual([(c["cmd"], c["dom"]) for c in self.calls() if c["cmd"] in ("shutdown", "start")],
                         [("shutdown", "agentbox-work"), ("start", "agentbox-work")])
        self.assertEqual((self.state("work"), self.disk("work")), ("running", f"base-{OLD}.qcow2"))
        self.assertEqual(self.resets(), [("work", "failed", "Reset after the Update of base failed: no Build "
                                                            "of Image base, run agentbox build base first; "
                                                            "the VM is running")])

    def test_a_vm_whose_start_fails_after_the_new_disk_stays_off_and_says_so(self):
        self.scenario(vms={"work": {"start_fails": True}})
        self.update("work")
        code, out = self.build()
        self.assertEqual(code, 1, out)
        new = self.newest()["build"]
        self.assertEqual(self.disk("work"), f"base-{new}.qcow2")
        [(vm, outcome, description)] = self.resets()
        self.assertEqual((vm, outcome), ("work", "failed"))
        self.assertIn("fresh System disk, but the start fails", description)
        self.assertTrue(description.endswith("; the VM stays off"), description)

    def test_stopped_during_the_resets_the_rest_are_recorded_as_not_done(self):
        self.update("work", "priv")
        lock = self.holding("priv")
        unit = self.build_in_background()
        self.wait_for(lambda: any(vm == "work" for vm, _, _ in self.resets()), "work was not reset")
        time.sleep(0.3)             # the unit waits for priv's lock now
        unit.send_signal(signal.SIGTERM)            # systemctl stop
        out, _ = unit.communicate(timeout=60)
        lock.close()
        self.assertEqual(unit.returncode, 130, out)
        new = self.newest()["build"]
        self.assertEqual(self.resets(), [
            ("work", "ok", f"Reset after the Update onto Build base-{new}, started again"),
            ("priv", "failed", "Reset after the Update of base interrupted, the VM is running")])
        self.assertEqual(self.journald.entries()[-1]["AGENTBOX_ERROR"], "interrupted")
        self.assertEqual(self.state("priv"), "running")

    def test_only_vms_on_this_image_without_a_pin_can_be_picked(self):
        self.image("rust", DERIVED)
        vm_records.write(self.root, record("priv", 2, build=OLD))
        for args, message in ((["base", "--reset", "nope"], "No such VM"),
                              (["base", "--reset", "priv"], f"priv is pinned to Build {OLD}, a Reset would "
                                                            "not bring the new Build"),
                              (["rust", "--reset", "work"], "work uses Image base, not rust"),
                              (["--all", "--reset", "work"], "--reset only with one Image, not with --all"),
                              (["base", "--reset"], "--reset needs a value")):
            with self.subTest(args=args):
                code, out, err = self.run_agentbox("build", *args)
                self.assertNotEqual(code, 0)
                self.assertIn(message, err)
        self.assertNotIn("start", [c[0] for c in self.systemctl()])
        self.assertFalse(self.exists(self.REQUEST))

    def test_json_names_the_vms(self):
        result = self.json("build", "base", "--reset=work", "--reset", "work")
        self.assertEqual((result["image"], result["reset"]), ("base", ["work"]))
        self.assertEqual(self.json("build", "--all")["reset"], [])

    def test_a_request_naming_odd_vms_resets_none_of_them(self):
        os.makedirs(self.path("var/lib/agentbox/builds"), exist_ok=True)
        self.write(self.REQUEST, json.dumps({"actor": "x", "reset": ["../work", "Work", 3]}))
        self.built()
        self.assertEqual(self.resets(), [])


class TimerTest(ImagesTest):
    def unit(self, name):
        return self.read("etc/systemd/system/" + name)

    def test_regenerate_writes_the_build_unit_and_no_timer_of_its_own(self):
        self.ok("regenerate")
        service = self.unit("agentbox-build@.service")
        self.assertIn("ExecStart=/usr/bin/agentbox build-run %i\n", service)
        self.assertIn("Type=exec\n", service)
        # the weekly rebuild is a step of the Maintenance window (test_maintenance)
        for name in ("agentbox-rebuild.timer", "agentbox-rebuild.service"):
            self.assertFalse(self.exists("etc/systemd/system/" + name))

    def test_a_new_rebuild_day_changes_no_unit(self):
        self.ok("regenerate")
        self.forget_calls()
        out = self.ok("set-settings", "rebuild_day=fri")
        self.assertEqual(out, "rebuild_day: sun -> fri\n")
        self.assertEqual([c for c in self.systemctl() if c[0] != "enable"], [])

    def test_an_unchanged_regenerate_leaves_it_alone(self):
        self.ok("regenerate")
        self.forget_calls()
        self.ok("regenerate")
        self.assertEqual([c for c in self.systemctl() if c[0] != "enable"], [])


class LogTest(ImagesTest):
    def journal(self, *entries):
        with open(os.path.join(self.dir, "journal.json"), "w") as f:
            json.dump(list(entries), f)

    def line(self, n, message, at, unit="agentbox-build@base.service"):
        return {"__REALTIME_TIMESTAMP": str(int(at * 10**6)), "__CURSOR": f"c{n}", "_SYSTEMD_UNIT": unit,
                "SYSLOG_IDENTIFIER": "agentbox-build", "PRIORITY": "6", "MESSAGE": message, "_BOOT_ID": "b1"}

    def test_the_log_of_a_build_is_its_units_journal_while_it_ran(self):
        self.built()
        new = self.newest()
        with open(self.path(f"var/lib/agentbox/builds/base-{new['build']}.json")) as f:
            started = json.load(f)["started"]
        self.journal(self.line(1, "before", started - 100), self.line(2, "== base: building the container image", started + .1),
                     self.line(3, "STEP 1/12: FROM quay.io/fedora/fedora-bootc:44", started + .2),
                     self.line(4, "other unit", started + .2, unit="agentbox-build@rust.service"),
                     self.line(5, "token ghs_abcdefghijklmnopqrstuvwxyz0123456789 leaked", started + .3),
                     self.line(6, "the next Build", started + 1000))
        result = self.json("build-log", "base")
        self.assertEqual((result["build"], result["status"]), (new["build"], "ok"))
        self.assertEqual([e["message"] for e in result["entries"]],
                         ["== base: building the container image", "STEP 1/12: FROM quay.io/fedora/fedora-bootc:44",
                          "token [hidden] leaked"])
        self.assertEqual(result["cursor"], "c5")
        argv = self.calls("journalctl")[-1]["argv"]
        self.assertIn("_SYSTEMD_UNIT=agentbox-build@base.service", argv)
        # what came after a cursor, for a live view
        result = self.json("build-log", "base", "--after-cursor", "c2")
        self.assertEqual([e["cursor"] for e in result["entries"]], ["c3", "c5"])

    def test_text_output_and_errors(self):
        self.built()
        self.journal()
        self.assertTrue(self.ok("build-log", "base").startswith(f"Build base-{self.newest()['build']}: ok"))
        for args, message in ((["build-log"], "build-log <image>"), (["build-log", "rust"], "Image rust has no Builds"),
                              (["build-log", "base", "20250101-0000"], "does not exist"),
                              (["build-log", "base", "--lines", "0"], "invalid value for --lines"),
                              (["build-log", "base", "--after-cursor", "a b"], "invalid value")):
            with self.subTest(args=args):
                code, _, err = self.run_agentbox(*args)
                self.assertNotEqual(code, 0)
                self.assertIn(message, err)

    def test_a_build_from_before_has_no_log(self):
        result = self.json("build-log", "base", OLD)
        self.assertEqual((result["status"], result["entries"]), ("migrated", []))
        self.assertEqual(self.calls("journalctl"), [])


class ProgressTest(ImagesTest):
    """#183: a running Build in its step build carries the latest `STEP n/m: <command>` line of its
    podman build: `images` (also --json, its `running` and its Builds), `build-log` and the `build`
    event (test_watch.py) say it. The command is untrusted Build output."""
    RUST = DERIVED + "RUN dnf -y install rust\nRUN echo done\n"

    def paused(self, image, containerfile, step):
        """A Build of the derived Image, held after podman build's STEP line `step`; its process
        and a function that lets it go on."""
        self.built()
        self.image(image, containerfile)
        self.scenario(build_waits={"step": step, "file": "go"})
        p = self.build_in_background(image)
        self.wait_for(lambda: (self.overview()[image]["running"] or {}).get("progress", {}) and
                      self.overview()[image]["running"]["progress"]["step"] == step, "no progress")

        def go():
            open(os.path.join(self.dir, "go"), "w").close()
            out, _ = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, out)
            return out
        return go

    def test_a_running_build_says_its_step_of_podman_build_and_its_command(self):
        go = self.paused("rust", self.RUST, 2)
        at = {"step": 2, "steps": 3, "command": "RUN dnf -y install rust"}
        rust = self.overview()["rust"]
        build = rust["running"]["build"]
        self.assertEqual((rust["running"]["step"], rust["running"]["progress"]), ("build", at))
        self.assertEqual((rust["builds"][0]["build"], rust["builds"][0]["progress"]), (build, at))
        self.assertRegex(self.ok("images"),
                         rf"(?m)^  {build} +running .*  build: step 2/3: RUN dnf -y install rust$")
        with open(os.path.join(self.dir, "journal.json"), "w") as f:
            json.dump([], f)
        log = self.json("build-log", "rust")
        self.assertEqual((log["build"], log["status"], log["progress"]), (build, "running", at))
        self.assertEqual(self.ok("build-log", "rust").splitlines()[0],
                         f"Build rust-{build}: running (build: step 2/3: RUN dnf -y install rust)")
        out = go()
        # podman's own lines reach the journal unchanged
        self.assertIn("STEP 1/3: FROM ${BASE}\nSTEP 2/3: RUN dnf -y install rust\nSTEP 3/3: RUN echo done\n", out)
        # beyond its step build a Build carries none
        rust = self.overview()["rust"]
        self.assertEqual((rust["running"], rust["builds"][0]["status"], rust["builds"][0]["progress"]),
                         (None, "ok", None))
        self.assertNotIn("step 3/3", self.ok("images"))
        self.assertEqual(self.json("build-log", "rust")["progress"], None)

    def test_the_base_image_counts_its_steps_the_same_way(self):
        out = self.built()
        steps = re.findall(r"(?m)^STEP (\d+)/(\d+): (.*)$", out)
        self.assertGreater(len(steps), 3)
        self.assertEqual([int(n) for n, _, _ in steps], list(range(1, len(steps) + 1)))
        self.assertEqual({int(m) for _, m, _ in steps}, {len(steps)})
        self.assertTrue(steps[0][2].startswith("FROM "), steps[0])
        last, saved = steps[-1], self.build_record()["progress"]
        self.assertEqual((saved["step"], saved["steps"]), (int(last[0]), int(last[1])))
        # one line, its spaces collapsed; a long one shortened
        self.assertTrue(" ".join(last[2].split()).startswith(saved["command"].removesuffix("…")), saved)

    def test_the_command_is_cleaned_redacted_and_bounded(self):
        token = "ghs_" + "a" * 36
        go = self.paused("odd", DERIVED + f"RUN echo \x1b[1mbold\x1b[0m\x07 \u202eflip {token} done\nRUN true\n", 2)
        self.assertEqual(self.overview()["odd"]["running"]["progress"],
                         {"step": 2, "steps": 3, "command": "RUN echo bold flip [hidden] done"})
        go()

    def test_a_step_printing_step_lines_does_not_move_the_progress(self):
        """A RUN step's output may look like podman's STEP lines: only podman's next one counts."""
        fake = ("STEP 9999/9999: RUN rm -rf / (fake)\nSTEP 2/9: RUN other count\nSTEP 1/3: RUN backwards\n"
                "STEP 2/3: RUN again\n[2/2] STEP 1/1: RUN another stage\n")
        self.scenario(build_waits={"step": 3, "file": "go"}, run_prints={"print-steps": fake})
        self.built()
        # the last step prints them: without the rule the last of them would be the progress
        self.image("liar", DERIVED + "RUN true\nRUN print-steps\n")
        at = {"step": 3, "steps": 3, "command": "RUN print-steps"}
        p = self.build_in_background("liar")
        # held after step 3 and what it printed
        self.wait_for(lambda: ((self.overview()["liar"]["running"] or {}).get("progress") or {}).get("step") == 3,
                      "podman's STEP 3 was not taken")
        self.assertEqual(self.overview()["liar"]["running"]["progress"], at)
        open(os.path.join(self.dir, "go"), "w").close()
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("STEP 3/3: RUN print-steps\n" + fake, out)    # the journal has the output as it was
        # every line the relay read before podman ended: still podman's step 3
        self.assertEqual(self.build_record("liar")["progress"], at)

    def test_only_podmans_next_step_line_counts(self):
        def taken(*lines):
            steps = Steps()
            return [(p["step"], p["steps"]) if p else None for p in map(steps.take, lines)]

        self.assertEqual(taken("STEP 1/3: FROM x", "STEP 9999/9999: RUN y", "STEP 2/4: RUN y", "STEP 3/3: RUN y",
                               "STEP 2/3: RUN y", "STEP 2/3: RUN y", "STEP 1/3: RUN y", "[1/1] STEP 3/3: RUN y",
                               "STEP 3/3: RUN y"),
                         [(1, 3), None, None, None, (2, 3), None, None, None, (3, 3)])
        self.assertEqual(taken("STEP 2/3: RUN y", "STEP 1/3: FROM x"), [None, (1, 3)])     # step 1 first
        # a multi-stage Containerfile: each stage counts on its own, the stages one after another
        self.assertEqual(taken("[1/2] STEP 1/2: FROM a AS build", "[1/2] STEP 2/2: RUN make",
                               "[2/2] STEP 2/3: RUN y", "[3/3] STEP 1/1: RUN y", "[2/3] STEP 1/1: RUN y",
                               "[2/2] STEP 1/3: FROM b", "[1/2] STEP 1/9: RUN y", "[2/2] STEP 2/3: COPY --from=0 / /",
                               "[3/2] STEP 1/1: RUN y"),
                         [(1, 2), (2, 2), None, None, None, (1, 3), None, (2, 3), None])

    def test_step_lines(self):
        token = "ghs_" + "b" * 36
        for line, expected in (
                ("STEP 7/19: RUN dnf -y install git\n", (7, 19, "RUN dnf -y install git")),
                ("[2/2] STEP 3/5: COPY --from=0 /out /usr/bin\n", (3, 5, "COPY --from=0 /out /usr/bin")),
                ("STEP 1/1: RUN a b\tc   d\r\n", (1, 1, "RUN a b c d")),
                ("STEP 1/2: RUN orca://pair?code=secret123", (1, 2, "RUN orca://pair?[hidden]")),
                ("STEP 2/2: RUN curl -H 'Authorization: " + token + "'", (2, 2, "RUN curl -H 'Authorization: [hidden]'")),
                ("STEP 0/3: RUN x", None), ("STEP 4/3: RUN x", None), ("  STEP 1/3: RUN x", None),
                ('Error: building at STEP "RUN dnf -y install": exit status 1', None), ("COMMIT tag", None)):
            with self.subTest(line=line):
                got = step_line(line)
                self.assertEqual(got and (got["step"], got["steps"], got["command"]), expected)
        long = step_line("STEP 1/1: RUN " + "x" * 186 + " " + token + " " + "y" * 300)
        self.assertEqual(len(long["command"]), 200)
        self.assertTrue(long["command"].endswith("…"))
        self.assertNotIn("ghs_", long["command"])       # hidden before it is cut, never half of it shown


class OverviewTest(ImagesTest):
    def test_images_lists_every_image_with_its_builds(self):
        self.built()
        self.image("rust", DERIVED)
        result = self.json("images")
        self.assertEqual((result["builds_kept"], result["release"]), (3, RELEASE))
        base, rust = result["images"]
        self.assertEqual((base["name"], base["base"], base["in_release"], base["running"]), ("base", True, True, None))
        self.assertEqual((rust["name"], rust["in_release"], rust["builds"]), ("rust", True, []))
        self.assertEqual(base["vms"], ["priv", "work"])
        self.assertEqual([b["build"] for b in base["builds"]], [self.newest()["build"], OLD])

    def test_text(self):
        self.built()
        out = self.ok("images")
        self.assertIn("Image base (Base image), current: ", out)
        self.assertIn("from before", out)
        self.assertIn("current", out)

    def test_an_image_the_release_no_longer_defines_keeps_its_builds(self):
        self.built()
        self.image("rust", DERIVED)
        self.built("rust")
        shutil.rmtree(os.path.join(self.source, "vm", "images", "rust"))
        rust = self.overview()["rust"]
        self.assertEqual((rust["in_release"], rust["current"]), (False, rust["builds"][0]["build"]))
        self.assertIn("Image rust, current: ", self.ok("images"))
        self.assertIn("(not in the installed Release)", self.ok("images"))

    def test_without_the_files_of_the_release_it_is_not_known_which_images_it_defines(self):
        shutil.rmtree(self.source)
        self.assertEqual([(i["name"], i["in_release"]) for i in self.json("images")["images"]], [("base", None)])

    def test_reading_is_not_recorded(self):
        self.ok("images")
        self.json("build-log", "base", OLD)
        self.ok("containerfile", "base")
        self.assertEqual(self.journald.entries(), [])


REPOSITORY_URL = "https://github.com/likt0r/askos"


class DefinitionTest(ImagesTest):
    """#67: each Image's Containerfile, linked in the repository at the Release tag or commit its
    current Build came from, and its text from the installed Release, which the next Build takes.
    Links only: nothing is fetched, no token is involved."""

    def current_build(self, image, build, **fields):
        """A Build of the Image, made its current one, with these fields in its record."""
        self.write(f"{IMAGES}/{image}-{build}.qcow2", "")
        self.write(f"var/lib/agentbox/builds/{image}-{build}.json", json.dumps(
            {"image": image, "build": build, "status": "ok", "step": "done", "started": 1793595600,
             "finished": 1793596800, "base_build": None, "unit": f"agentbox-build@{image}.service",
             "actor": "timer", "agents": None, "problems": [], "error": None, "safeguards": None,
             "container": False, **fields}))
        link = self.path(f"{IMAGES}/{image}.qcow2")
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(f"{image}-{build}.qcow2", link)

    def installed(self, rel):
        with open(os.path.join(self.source, rel), "rb") as f:
            return f.read()

    def test_the_base_image_links_its_containerfile_at_the_tag_of_the_release_it_came_from(self):
        self.current_build("base", "20261102-030000", release="1.2.3")
        result = self.json("images")
        self.assertEqual((result["repository"], result["repository_url"]), ("likt0r/askos", REPOSITORY_URL))
        base = result["images"][0]
        self.assertEqual((base["containerfile"], base["containerfile_url"]),
                         ("vm/Containerfile", f"{REPOSITORY_URL}/blob/v1.2.3/vm/Containerfile"))
        self.assertIn(f"  Containerfile: vm/Containerfile, as in the current Build: {REPOSITORY_URL}/blob/v1.2.3/"
                      "vm/Containerfile\n", self.ok("images"))

    def test_a_derived_image_links_its_own_containerfile(self):
        self.image("rust", DERIVED)
        self.image("cuda", DERIVED)
        self.current_build("rust", "20261102-040000", release="1.3.0-rc.1", base_build=OLD)
        images = self.overview()
        self.assertEqual((images["rust"]["containerfile"], images["rust"]["containerfile_url"]),
                         ("vm/images/rust/Containerfile",
                          f"{REPOSITORY_URL}/blob/v1.3.0-rc.1/vm/images/rust/Containerfile"))
        # without a Build there is nothing to link it at
        self.assertEqual((images["cuda"]["containerfile"], images["cuda"]["containerfile_url"]),
                         ("vm/images/cuda/Containerfile", None))
        self.assertIn("Image cuda, current: -, VMs: -\n  Containerfile: vm/images/cuda/Containerfile\n",
                      self.ok("images"))

    def test_a_build_from_before_links_the_commit_of_main_in_the_repository_it_names(self):
        self.current_build("base", "20261102-030000", repository="likt0r/askos", commit=COMMIT)
        self.assertEqual(self.overview()["base"]["containerfile_url"],
                         f"{REPOSITORY_URL}/blob/{COMMIT}/vm/Containerfile")
        self.current_build("base", "20261102-040000", repository="someone/askos.fork", commit=COMMIT[:12])
        self.assertEqual(self.overview()["base"]["containerfile_url"],
                         f"https://github.com/someone/askos.fork/blob/{COMMIT[:12]}/vm/Containerfile")

    def test_without_a_known_release_or_commit_there_is_no_link_and_no_error(self):
        # the harness's Build from before Builds were recorded
        self.assertEqual(self.overview()["base"]["containerfile_url"], None)
        self.assertIn("  Containerfile: vm/Containerfile\n", self.ok("images"))
        for n, fields in enumerate((
                {"release": "0.0.0"},                                     # a checkout: no tag
                {"release": "v1.2.3"}, {"release": "1.2"}, {"release": None}, {"release": 123},
                {"release": None, "repository": "likt0r/askos", "commit": "main"},
                {"release": None, "repository": "likt0r/askos", "commit": COMMIT.upper()},
                {"release": None, "commit": COMMIT},                       # no repository named
                {"release": None, "repository": "likt0r/..", "commit": COMMIT},
                {"release": None, "repository": "likt0r askos", "commit": COMMIT},
                {"release": None, "repository": "https://evil.example/x", "commit": COMMIT})):
            with self.subTest(fields=fields):
                self.current_build("base", f"20261102-03{n:02d}00", **fields)
                result = self.json("images")
                self.assertEqual(result["images"][0]["containerfile_url"], None)
                self.assertEqual(result["repository_url"], REPOSITORY_URL)

    def test_the_text_of_the_installed_release_for_the_base_image_and_a_derived_one(self):
        result = self.json("containerfile", "base")
        content = self.installed("vm/Containerfile")
        self.assertEqual(result, {
            "image": "base", "path": "vm/Containerfile", "release": RELEASE,
            "url": f"{REPOSITORY_URL}/blob/v{RELEASE}/vm/Containerfile" if RELEASE != "0.0.0" else None,
            "recipe_sha256": None, "text": content.decode(), "size": len(content), "truncated": False})
        self.image("rust", DERIVED + "RUN dnf -y install clang\n")
        rust = self.json("containerfile", "rust")
        self.assertEqual((rust["path"], rust["text"], rust["truncated"]),
                         ("vm/images/rust/Containerfile", DERIVED + "RUN dnf -y install clang\n", False))
        self.assertEqual(self.ok("containerfile", "rust"), DERIVED + "RUN dnf -y install clang\n")
        # what the installed Release has now, not what a Build copied before
        self.image("rust", DERIVED + "RUN dnf -y install lld\n")
        self.assertEqual(self.json("containerfile", "rust")["text"], DERIVED + "RUN dnf -y install lld\n")

    def test_the_text_is_capped_at_whole_lines(self):
        line = "RUN echo " + "x" * 90 + "\n"                   # 100 bytes
        self.image("big", DERIVED + line * 1000)
        result = self.json("containerfile", "big")
        size = len(DERIVED) + 100 * 1000
        self.assertEqual((result["size"], result["truncated"]), (size, True))
        self.assertLessEqual(len(result["text"].encode()), 64 * 1024)
        self.assertGreater(len(result["text"].encode()), 64 * 1024 - 100)
        self.assertTrue(result["text"].endswith(line))
        self.assertTrue((DERIVED + line * 1000).startswith(result["text"]))
        code, out, err = self.run_agentbox("containerfile", "big")
        self.assertEqual((code, out), (0, result["text"]))
        self.assertIn(f"truncated, the file has {size} bytes", err)

    def test_the_text_has_no_control_characters_tokens_or_keys(self):
        folder = os.path.join(self.source, "vm", "images", "odd")
        os.makedirs(folder)
        with open(os.path.join(folder, "Containerfile"), "wb") as f:
            f.write(b"FROM x\x1b[31m\r\nENV TOKEN=ghs_abcdefghijklmnopqrstuvwxyz0123456789 KEY=sk-ant-oat01-abcdef\n"
                    b"# -----BEGIN RSA PRIVATE KEY-----\n# \xff\xfe and \xe2\x80\xae reversed\n")
        text = self.json("containerfile", "odd")["text"]
        self.assertEqual(text, "FROM x[31m\nENV TOKEN=[hidden] KEY=[hidden]\n# [hidden]\n"
                               "# �� and  reversed\n")

    def test_odd_or_missing_containerfiles_are_refused(self):
        os.makedirs(os.path.join(self.source, "vm", "images", "linked"))
        os.symlink("/etc/passwd", os.path.join(self.source, "vm", "images", "linked", "Containerfile"))
        os.makedirs(os.path.join(self.source, "vm", "images", "folder", "Containerfile"))
        for args, message in (
                (["containerfile"], "containerfile <image> [--json]"),
                (["containerfile", "base", "rust"], "containerfile <image> [--json]"),
                (["containerfile", "base", "--all"], "unknown option: --all"),
                (["containerfile", "Base"], "invalid Image: Base"),
                (["containerfile", "../vm"], "invalid Image"),
                (["containerfile", "all"], "invalid Image: all"),
                (["containerfile", "cuda"], "no Containerfile for Image cuda in the installed Release "
                                            "(vm/images/cuda/Containerfile is missing)"),
                (["containerfile", "linked", "--json"], "Containerfile not readable"),
                (["containerfile", "folder", "--json"], "Containerfile is not a file")):
            with self.subTest(args=args):
                code, out, err = self.run_agentbox(*args)
                self.assertNotEqual(code, 0)
                self.assertEqual(out, "")
                self.assertIn(message, err)
        shutil.rmtree(self.source)
        code, out, err = self.run_agentbox("containerfile", "base", "--json")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("no Containerfile for Image base in the installed Release (vm/Containerfile is missing)", err)


class ContainersTest(ImagesTest):
    """#27, #34, ADR 0014: docker (podman-docker) and docker compose (Docker Compose) reach the
    agent's rootless Podman, and containers and builds reach the outside as the rest of the VM
    does, through its resolver and the Host's proxy, with no settings. Only a real VM can run
    them; this checks what the Base image carries."""

    SOCKET = "unix:///run/user/1000/podman/podman.sock"

    def setUp(self):
        super().setUp()
        self.built()
        self.root = self.rootfs("base")
        self.env = safeguards.systemd_environment(self.root)

    def read(self, rel):
        with open(os.path.join(self.root, rel.lstrip("/"))) as f:
            return f.read()

    def test_docker_reaches_the_agents_podman_from_services_and_shells(self):
        self.assertEqual(self.env["DOCKER_HOST"], self.SOCKET)
        # shells: the agent gets its socket, root and other users podman-docker's (unset here)
        for uid, before, after in (("1000", "", self.SOCKET), ("1000", "unix:///elsewhere", self.SOCKET),
                                   ("0", self.SOCKET, "unset"), ("0", "", "unset"),
                                   ("1001", "unix:///mine", "unix:///mine")):
            with self.subTest(uid=uid, before=before):
                self.assertEqual(self.shell_docker_host(uid, before), after)
        self.assertNotIn("CONTAINER_HOST", self.read("/etc/profile.d/agentbox.sh"))    # podman stays local
        self.assertNotIn("CONTAINER_HOST", self.env)
        containerfile = self.read_repo("vm/Containerfile")
        self.assertIn("systemctl --global enable podman.socket", containerfile)
        # docker is podman (podman-docker)
        self.assertIn("podman-docker", re.search(r"dnf -y install [^&]*", containerfile).group(0).split())
        self.assertTrue(os.path.isfile(os.path.join(self.root, "etc/containers/nodocker")))   # no notice

    def test_containers_and_builds_get_no_proxy(self):
        """Nothing in the VM points a container, a build or a program at a proxy: no proxy
        variable for Podman or its containers, and no Docker config, which would hand one to
        every container Docker Compose starts. Nothing under vm/ (any Image, any file) sets one."""
        conf = tomllib.loads(self.read("/etc/containers/containers.conf.d/50-agentbox.conf"))
        self.assertEqual(list(conf), ["engine"])
        self.assertNotIn("env", conf["engine"])
        self.assertNotIn(".docker", self.read(safeguards.GUEST_SETUP))
        self.assertNotIn("DOCKER_CONFIG", self.env)
        setting = re.compile(r"(?i)\w*_proxy\b|proxy(host|port)|\.docker/config\.json|docker-config\.json|"
                             r"DOCKER_CONFIG")
        for top, dirs, files in os.walk(os.path.join(REPO, "vm")):
            for name in dirs + files:
                path = os.path.join(top, name)
                rel = os.path.relpath(path, REPO)
                self.assertNotEqual(name, "docker-config.json", rel)
                self.assertFalse(rel.endswith(os.path.join(".docker", "config.json")), rel)
                if name in files:
                    with open(path, errors="replace") as f:
                        found = setting.search(f.read())
                    self.assertIsNone(found, f"{rel}: {found and found.group(0)}")

    def test_compose_is_docker_compose(self):
        """podman compose and docker compose (podman-docker) run Docker Compose, which reads
        nested variables podman-compose cannot (#34)."""
        conf = tomllib.loads(self.read("/etc/containers/containers.conf.d/50-agentbox.conf"))
        self.assertEqual(conf["engine"]["compose_providers"], ["/usr/libexec/docker/cli-plugins/docker-compose"])
        self.assertIs(conf["engine"]["compose_warning_logs"], False)
        install = re.search(r"dnf -y install [^&]*", self.read_repo("vm/Containerfile")).group(0).split()
        self.assertIn("docker-compose", install)
        self.assertNotIn("podman-compose", install)

    def test_short_image_names_resolve_to_docker_io(self):
        """#32: Fedora searches registry.fedoraproject.org first, which the proxy blocks, so a
        compose file's traefik:v3.5.4 failed. A drop-in after Fedora's own sets docker.io alone,
        as Docker has it; one registry leaves short-name-mode nothing to prompt for."""
        drop_ins = "etc/containers/registries.conf.d"
        found = {f: tomllib.loads(self.read(f"/{drop_ins}/{f}")) for f in os.listdir(os.path.join(self.root, drop_ins))}
        [name] = [f for f, conf in found.items() if "unqualified-search-registries" in conf]
        self.assertEqual(found[name], {"unqualified-search-registries": ["docker.io"]})   # aliases stay
        # drop-ins load in alpha-numerical order, later ones overwrite: after Fedora's shortnames
        self.assertGreater(name, "000-shortnames.conf")
        self.assertEqual(sorted(found)[-1], name)
        self.assertTrue(f"`/{drop_ins}/{name}`" in self.read_repo("README.md"), f"README.md does not name {name}")

    def shell_docker_host(self, uid, docker_host):
        """DOCKER_HOST after a shell of user uid read the profile, with docker_host set before."""
        bin_dir = os.path.join(self.dir, f"id-{uid}")
        os.makedirs(bin_dir, exist_ok=True)
        with open(os.path.join(bin_dir, "id"), "w") as f:
            f.write(f"#!/bin/sh\necho {uid}\n")
        os.chmod(os.path.join(bin_dir, "id"), 0o755)
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
        if docker_host:
            env["DOCKER_HOST"] = docker_host
        profile = os.path.join(self.root, "etc/profile.d/agentbox.sh")
        r = subprocess.run(["sh", "-c", '. "$1"; echo "${DOCKER_HOST-unset}"', "sh", profile],
                           env=env, capture_output=True, text=True, check=True)
        return r.stdout.strip()

    def read_repo(self, rel):
        with open(os.path.join(REPO, rel)) as f:
            return f.read()


class PlaywrightTest(ImagesTest):
    """#162: Playwright with its Chromium and Firefox in the Base image, read-only under
    /usr/lib/ms-playwright, for every service and login of the VM. Only a real Build can
    download and start the browsers; this checks what the Containerfile asks for and what
    the Base image carries."""

    BROWSERS = "/usr/lib/ms-playwright"
    # Playwright's own lists of what its Chromium and Firefox need (nativeDeps in playwright-core,
    # ubuntu24.04-x64) and the Fedora package for each; None: deliberately left out
    NATIVE_DEPS = {
        "libasound2t64": "alsa-lib", "libatk-bridge2.0-0t64": "at-spi2-atk", "libatk1.0-0t64": "atk",
        "libatspi2.0-0t64": "at-spi2-core", "libcairo2": "cairo", "libcairo-gobject2": "cairo-gobject",
        "libcups2t64": "cups-libs", "libdbus-1-3": "dbus-libs", "libdrm2": "libdrm", "libgbm1": "mesa-libgbm",
        "libglib2.0-0t64": "glib2", "libnspr4": "nspr", "libnss3": "nss", "libpango-1.0-0": "pango",
        "libpangocairo-1.0-0": "pango", "libx11-6": "libX11", "libx11-xcb1": "libX11-xcb", "libxcb1": "libxcb",
        "libxcb-shm0": "libxcb", "libxcomposite1": "libXcomposite", "libxcursor1": "libXcursor",
        "libxdamage1": "libXdamage", "libxext6": "libXext", "libxfixes3": "libXfixes", "libxi6": "libXi",
        "libxkbcommon0": "libxkbcommon", "libxrandr2": "libXrandr", "libxrender1": "libXrender",
        "libfontconfig1": "fontconfig", "libfreetype6": "freetype", "libgdk-pixbuf-2.0-0": "gdk-pixbuf2",
        "libgtk-3-0t64": "gtk3",
        # Firefox loads it only to play media; Fedora's pulls in some forty codec libraries
        "libavcodec60": None,
    }
    FONTS = ("liberation-sans-fonts", "liberation-serif-fonts", "liberation-mono-fonts",
             "google-noto-color-emoji-fonts")

    def setUp(self):
        super().setUp()
        with open(os.path.join(REPO, "vm", "Containerfile")) as f:
            self.lines = f.read().replace("\\\n", " ").splitlines()

    def playwright_run(self):
        [run] = [i for i, line in enumerate(self.lines) if line.startswith("RUN") and "playwright install" in line]
        return run, [c.strip() for c in self.lines[run][len("RUN"):].split("&&")]

    def test_the_build_installs_playwright_by_the_minimum_age_with_chromium_and_firefox(self):
        run, commands = self.playwright_run()
        line = self.lines[run]
        self.assertEqual(commands[0], "export HOME=/tmp npm_config_cache=/tmp/npm-cache "
                                      f"PLAYWRIGHT_BROWSERS_PATH={self.BROWSERS}")
        # one version, the newest at least package_min_age_days old, as the agents
        self.assertEqual(commands[1], 'before="$(date -u -d "-${PACKAGE_MIN_AGE_DAYS} days" +%Y-%m-%dT%H:%M:%SZ)"')
        # or exactly playwright_version, which npm --before takes only when it is that old too
        self.assertEqual(commands[2], 'npm install -g --prefix /usr --before "$before" '
                                      '"playwright${PLAYWRIGHT_VERSION:+@$PLAYWRIGHT_VERSION}"')
        declared = next(i for i, line in enumerate(self.lines) if line == "ARG PLAYWRIGHT_VERSION=")
        self.assertLess(declared, run)
        for pin, spec in (("", "playwright"), ("1.64.1", "playwright@1.64.1")):
            r = subprocess.run(["sh", "-c", 'echo "playwright${PLAYWRIGHT_VERSION:+@$PLAYWRIGHT_VERSION}"'],
                               env={"PATH": "/usr/bin:/bin", "PLAYWRIGHT_VERSION": pin},
                               capture_output=True, text=True, check=True)
            self.assertEqual(r.stdout.strip(), spec)
        # Chromium (with its headless shell) and Firefox, no WebKit, from Playwright's own
        # download and its checks; the libraries come from dnf (install-deps knows only apt)
        self.assertEqual(commands[3], "playwright install chromium firefox")
        self.assertNotIn("webkit", line.lower())
        self.assertNotIn("deps", line)
        # each browser has to start, else the Build fails
        [copy] = [i for i, line in enumerate(self.lines)
                  if line == "COPY vm/build/playwright-check /tmp/playwright-check"]
        self.assertLess(copy, run)
        # readable for the agent, who runs the browsers in the VM
        self.assertEqual(commands[4], f"chmod -R a+rX,go-w {self.BROWSERS}")
        self.assertEqual(commands[5], "node /tmp/playwright-check")
        self.assertTrue(commands[-1].startswith("rm -rf /tmp/npm-cache "), commands[-1])
        self.assertEqual(len(commands), 7)
        # one chain: any step that fails fails the Build
        self.assertNotIn(";", line)
        self.assertNotIn("||", line)
        # after the agents' npm, before package-safeguards
        agents = next(i for i, line in enumerate(self.lines) if "npm install" in line and "@anthropic-ai/claude-code" in line)
        safeguards_run = next(i for i, line in enumerate(self.lines) if "/usr/lib/agentbox/package-safeguards" in line)
        self.assertLess(agents, run)
        self.assertLess(run, safeguards_run)

    def test_playwright_version_pins_the_version_of_a_base_build(self):
        """playwright_version goes to the Base Build as PLAYWRIGHT_VERSION, which installs
        exactly that version; the Build records the pin, and a derived Image keeps the Base
        Build's Playwright and its pin."""
        self.ok("set-settings", "playwright_version=1.64.1")
        out = self.built()
        build = self.podman("build")[0]["argv"]
        self.assertEqual([build[i + 1] for i, a in enumerate(build) if a == "--build-arg"],
                         [f"FEDORA_BOOTC={FEDORA_REF}", "PACKAGE_MIN_AGE_DAYS=2", "ORCA_VERSION=",
                          "PLAYWRIGHT_VERSION=1.64.1"])
        self.assertIn("Playwright: 1.64.1, pinned in playwright_version", out)
        self.assertEqual(self.newest()["playwright_version"], "1.64.1")
        self.image("rust", DERIVED)
        self.ok("set-settings", "playwright_version=1.65.1")         # takes effect at the next Base Build
        self.built("rust")
        self.assertEqual(self.newest("rust")["playwright_version"], "1.64.1")
        self.assertFalse([a for c in self.podman("build")[1:] for a in c["argv"] if a.startswith("PLAYWRIGHT_VERSION")])
        # back to automatic
        self.ok("set-settings", "playwright_version=")
        time.sleep(1.1)
        out = self.built()
        self.assertIn("PLAYWRIGHT_VERSION=", self.podman("build")[-1]["argv"])
        self.assertIn("Playwright: the newest version at least that old", out)
        self.assertEqual(self.newest()["playwright_version"], None)

    def test_the_browsers_come_from_playwrights_own_download(self):
        """Nothing under vm/ points Playwright at another download host or skips its checks of
        the host's libraries."""
        for top, dirs, files in os.walk(os.path.join(REPO, "vm")):
            for name in files:
                path = os.path.join(top, name)
                with open(path, errors="replace") as f:
                    content = f.read()
                for setting in ("PLAYWRIGHT_DOWNLOAD_HOST", "_DOWNLOAD_HOST", "PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS"):
                    self.assertNotIn(setting, content, os.path.relpath(path, REPO))

    def test_the_check_starts_every_browser_headless(self):
        path = os.path.join(REPO, "vm", "build", "playwright-check")
        self.assertTrue(os.stat(path).st_mode & 0o111)
        with open(path) as f:
            check = f.read()
        self.assertIn('require("/usr/lib/node_modules/playwright")', check)
        for browser in ('["Chromium headless shell", chromium, {}]', '["Chromium", chromium, { channel: "chromium" }]',
                        '["Firefox", firefox, {}]'):
            self.assertIn(browser, check)
        self.assertIn("headless: true", check)
        self.assertIn("process.exit(1)", check)

    def test_the_libraries_of_playwrights_lists_come_from_fedora(self):
        install = re.search(r"dnf -y install [^&]*", "\n".join(self.lines)).group(0).split()
        self.assertIn("--setopt=install_weak_deps=False", install)
        for ubuntu, fedora in self.NATIVE_DEPS.items():
            with self.subTest(ubuntu=ubuntu):
                if fedora is None:
                    self.assertNotIn("libavcodec-free", install)
                else:
                    self.assertIn(fedora, install)
        for font in self.FONTS:
            self.assertIn(font, install)

    def test_every_service_and_login_takes_the_browsers_of_the_image(self):
        """systemd's DefaultEnvironment reaches orca serve, the agents and terminals it starts;
        /etc/environment (pam_env) reaches logins (SSH), whose environment sshd builds anew."""
        self.built()
        root = self.rootfs("base")
        env = safeguards.systemd_environment(root)
        self.assertEqual((env["PLAYWRIGHT_BROWSERS_PATH"], env["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"]),
                         (self.BROWSERS, "1"))
        login = pam_environment(os.path.join(root, "etc/environment"))
        self.assertEqual((login["PLAYWRIGHT_BROWSERS_PATH"], login["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"]),
                         (self.BROWSERS, "1"))
        # under /usr: part of the Image, read-only in the VM
        self.assertTrue(self.BROWSERS.startswith("/usr/"))
        # the Build records its version, so a project can pin @playwright/test to it
        self.assertEqual(self.newest()["tools"]["playwright"], "1.65.1")
        self.assertEqual(self.newest()["problems"], [])


def pam_environment(path):
    """The variables pam_env sets from an /etc/environment file, read as pam_env reads it: a
    line NAME=VALUE (a leading "export " skipped), the value up to a `#`, quotes dropped."""
    env = {}
    with open(path) as f:
        for line in f.read().splitlines():
            line = line.lstrip(" \t")
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):]
            name, eq, value = line.split("#", 1)[0].partition("=")
            if not eq or not re.fullmatch(r"[A-Za-z0-9_]+", name):
                continue
            if value[:1] in ("'", '"'):
                value = value.replace('"', "").replace("'", "")
            env[name] = value
    return env


class LoginEnvironmentTest(ImagesTest):
    """#164: every image-wide variable has one source, systemd's DefaultEnvironment, which every
    service of the VM gets; the Build writes it into /etc/environment, which PAM (pam_env) gives
    every login, SSH sessions and `ssh <vm> 'cmd'` included. Only a real VM runs sshd and PAM;
    this checks what the Base image carries and what writes it."""

    SCRIPT = os.path.join(REPO, "vm", "build", "login-environment")

    def put(self, root, rel, content):
        path = os.path.join(root, rel.lstrip("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)

    def run_script(self, root):
        return subprocess.run([sys.executable, "-I", self.SCRIPT, root], capture_output=True, text=True)

    def test_every_login_gets_exactly_the_variables_every_service_gets(self):
        self.built()
        root = self.rootfs("base")
        services = safeguards.systemd_environment(root)
        logins = pam_environment(os.path.join(root, safeguards.LOGIN_ENV.lstrip("/")))
        # set for services but not for logins (or with another value), or the other way round
        self.assertEqual({n: logins.get(n) for n in services if logins.get(n) != services[n]}, {})
        self.assertEqual(set(logins) - set(services), set())
        # those of the issue, the package minimum age package-safeguards writes, the Safeguard
        for name, value in (("RUSTUP_HOME", "/usr/lib/rustup"), ("JAVA_HOME", "/usr/lib/jvm/temurin-21"),
                            ("PLAYWRIGHT_BROWSERS_PATH", "/usr/lib/ms-playwright"), ("UV_EXCLUDE_NEWER", "2 days"),
                            ("pnpm_config_minimum_release_age", "2880"), ("ENABLE_CLAUDEAI_MCP_SERVERS", "false")):
            self.assertEqual(logins.get(name), value, name)
        self.assertEqual(os.stat(os.path.join(root, "etc/environment")).st_mode & 0o777, 0o644)
        self.assertFalse(os.path.exists(os.path.join(root, "tmp/login-environment")))
        self.assertEqual(self.newest()["problems"], [])

    def test_the_build_writes_it_after_every_default_environment(self):
        with open(os.path.join(REPO, "vm", "Containerfile")) as f:
            lines = f.read().replace("\\\n", " ").splitlines()
        copy = lines.index("COPY vm/build/login-environment /tmp/login-environment")
        run = lines.index("RUN python3 -I /tmp/login-environment && rm -f /tmp/login-environment")
        files = lines.index("COPY vm/files/ /")
        package = next(i for i, line in enumerate(lines) if line.startswith("RUN /usr/lib/agentbox/package-safeguards"))
        self.assertLess(files, package)
        self.assertLess(package, run)
        self.assertLess(copy, run)
        # nothing after it adds a variable for services
        self.assertEqual([line for line in lines[run + 1:] if "DefaultEnvironment" in line or "system.conf" in line
                          or line.startswith(("COPY", "ADD"))], [])

    def test_the_profile_sets_no_image_wide_variable_of_its_own(self):
        """Only the two that differ by shell: DOCKER_HOST (the agent's socket only for the agent)
        and ENABLE_CLAUDEAI_MCP_SERVERS again for shells whose environment was rebuilt; every
        other image-wide variable belongs in systemd's DefaultEnvironment."""
        with open(os.path.join(REPO, "vm/files/etc/profile.d/agentbox.sh")) as f:
            profile = f.read()
        exported = set(re.findall(r"\bexport\s+([A-Za-z_][A-Za-z0-9_]*)=", profile))
        self.assertEqual(exported, {"DOCKER_HOST", "ENABLE_CLAUDEAI_MCP_SERVERS"})

    def test_it_reads_the_default_environment_as_systemd_does(self):
        """The main configuration, drop-ins in name order, one in /etc replacing its namesake,
        an empty DefaultEnvironment= clearing what came before, continuation lines: the same
        variables the safeguard check reads. What /etc/environment had before goes."""
        with tempfile.TemporaryDirectory() as root:
            self.put(root, "/usr/lib/systemd/system.conf", '[Manager]\nDefaultEnvironment="OLD=1"\n#DefaultEnvironment=X=1\n')
            self.put(root, "/usr/lib/systemd/system.conf.d/10-a.conf",
                     '[Manager]\nDefaultEnvironment=\nDefaultEnvironment="A=1" \\\n  "B=two words"\n')
            self.put(root, "/usr/lib/systemd/system.conf.d/20-b.conf", '[Manager]\nDefaultEnvironment="B=lost"\n')
            self.put(root, "/etc/systemd/system.conf.d/20-b.conf",
                     '[Manager]\nDefaultEnvironment="C=/usr/lib:/usr/bin"\n[Other]\nDefaultEnvironment="D=1"\n')
            self.put(root, "/etc/environment", "OLD=1\nKEPT=no\n")
            r = self.run_script(root)
            self.assertEqual(r.returncode, 0, r.stderr)
            logins = pam_environment(os.path.join(root, "etc/environment"))
            self.assertEqual(logins, {"A": "1", "B": "two words", "C": "/usr/lib:/usr/bin"})
            self.assertEqual(logins, safeguards.systemd_environment(root))

    def test_a_value_pam_env_would_read_differently_fails(self):
        for value in ("", "a#b", "'quoted'", '"x"', "$HOME/bin", " lead", "trail ", "tab\tx"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as root:
                self.put(root, "/usr/lib/systemd/system.conf.d/agentbox.conf",
                         f'[Manager]\nDefaultEnvironment="OK=1" {shlex.quote("BAD=" + value)}\n')
                r = self.run_script(root)
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn("login-environment: the value of BAD cannot go into /etc/environment", r.stderr)
                self.assertFalse(os.path.exists(os.path.join(root, "etc/environment")))
        for conf, message in (('DefaultEnvironment="NOEQUALS"', "is no NAME=VALUE"),
                              ('DefaultEnvironment="1A=x"', "is no NAME=VALUE"),
                              ('DefaultEnvironment="A=open', "No closing quotation"),
                              ('DefaultEnvironment="A=x\\ny"', "has a backslash"),
                              ('DefaultEnvironment=A=a\\ b', "has a backslash"),
                              ("DefaultEnvironment=", "DefaultEnvironment is empty")):
            with self.subTest(conf=conf), tempfile.TemporaryDirectory() as root:
                self.put(root, "/usr/lib/systemd/system.conf.d/agentbox.conf", f"[Manager]\n{conf}\n")
                r = self.run_script(root)
                self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
                self.assertIn(message, r.stderr)
                self.assertFalse(os.path.exists(os.path.join(root, "etc/environment")))

    def test_a_base_build_whose_login_environment_fails_is_discarded(self):
        with open(os.path.join(self.source, "vm/files/usr/lib/systemd/system.conf.d/agentbox.conf"), "a") as f:
            f.write('DefaultEnvironment="GREETING=a # b"\n')
        code, out = self.build()
        self.assertEqual(code, 1, out)
        self.assertIn("login-environment: the value of GREETING cannot go into /etc/environment", out)
        self.assertEqual(self.current(), f"base-{OLD}.qcow2")
        self.assertEqual(self.podman("run"), [])          # no disk made


if __name__ == "__main__":
    unittest.main()
