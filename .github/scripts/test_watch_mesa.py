"""Tests for watch_mesa.py, against the repository's real PKGBUILD."""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import watch_mesa

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def read():
    return watch_mesa.read_pkgbuild(ROOT)


def current(key):
    return watch_mesa.value(read(), key)


def newer_llvm():
    """A release of the PKGBUILD's LLVM major, newer than its own."""
    return f"{current('_llvmver').split('.')[0]}.99.0"


def spirv_now():
    return {package: current(variable) for variable, package in watch_mesa.SPIRV_TOOLS.items()}


class TestUpstream(unittest.TestCase):
    def test_token_sent_to_github_only(self):
        sent = {}

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(request, timeout):
            sent[request.full_url] = request.get_header("Authorization")
            return Response(b"[]")

        real = watch_mesa.urllib.request.urlopen
        watch_mesa.urllib.request.urlopen = urlopen
        try:
            os.environ["GITHUB_TOKEN"] = "job-token"
            watch_mesa.fetch(watch_mesa.LLVM_RELEASES)
            watch_mesa.fetch("https://mesa.freedesktop.org/archive/")
            del os.environ["GITHUB_TOKEN"]
            watch_mesa.fetch("https://api.github.com/repos/x/y")
        finally:
            watch_mesa.urllib.request.urlopen = real
            os.environ.pop("GITHUB_TOKEN", None)
        self.assertEqual(sent[watch_mesa.LLVM_RELEASES], "Bearer job-token")
        # The token goes to GitHub only, never to a download server.
        self.assertIsNone(sent["https://mesa.freedesktop.org/archive/"])
        self.assertIsNone(sent["https://api.github.com/repos/x/y"])

    def test_mesa_release_candidates_are_ignored(self):
        listing = "".join(
            f'<a href="mesa-{v}.tar.xz">' for v in ("26.2.10", "26.2.9", "26.3.0-rc2", "26.2.9.sig")
        ) + '<a href="mesa-26.2.9.tar.xz.sig">'
        self.assertEqual(watch_mesa.mesa_releases(listing), ["26.2.9", "26.2.10"])

    def test_llvm_drafts_and_candidates_ignored(self):
        releases = [
            {"tag_name": "llvmorg-24.1.0-rc1", "prerelease": True},
            {"tag_name": "llvmorg-23.1.5", "draft": True},
            {"tag_name": "llvmorg-23.1.4"},
            {"tag_name": "llvmorg-22.1.8"},
        ]
        self.assertEqual(watch_mesa.llvm_releases(releases), ["22.1.8", "23.1.4"])

    def test_new_llvm_major_only_reported(self):
        same, later = watch_mesa.newest_llvm("23.1.4", ["23.1.4", "23.1.5", "24.1.0"])
        self.assertEqual((same, later), ("23.1.5", "24.1.0"))


class TestPlan(unittest.TestCase):
    def plan(self, mesa=(), llvm=(), spirv=None):
        return watch_mesa.plan_follow(read(), list(mesa), list(llvm), spirv or spirv_now())

    def test_nothing_new(self):
        plan = self.plan([current("pkgver")], [current("_llvmver")])
        self.assertIsNone(plan["mesa"])
        self.assertIsNone(plan["llvm"])
        self.assertEqual(plan["rebuild"], [])

    def test_series_dot_zero_followed(self):
        plan = self.plan([current("pkgver"), "99.0.0"])
        self.assertEqual(plan["mesa"], "99.0.0")

    def test_either_spirv_tools_moving_rebuilds(self):
        for package in watch_mesa.SPIRV_TOOLS.values():
            spirv = dict(spirv_now(), **{package: "1:9.9.9-1"})
            with self.subTest(package=package):
                self.assertEqual(self.plan(spirv=spirv)["rebuild"], [package])


class TestPkgbuildText(unittest.TestCase):
    def test_missing_assignment_refused(self):
        for edit in (
            lambda: watch_mesa.value("pkgver=1\n", "pkgrel"),
            lambda: watch_mesa.set_value("pkgver=1\n", "pkgrel", "2"),
            lambda: watch_mesa.replace_array("pkgver=1\n", "sha256sums", "sha256sums=('x')"),
        ):
            with self.assertRaises(watch_mesa.PkgbuildError):
                edit()

    def test_only_versions_are_written(self):
        for version in ("26.3.3", "1:1.4.363.0-1", "2026.4rc1+7+gab12~x_y-1.1"):
            with self.subTest(version=version):
                self.assertEqual(watch_mesa.set_value("a=1\n\nb=2\n", "a", version), f"a={version}\n\nb=2\n")
        for version in ("$(id)", "1.0`id`", "1.0;id", "1.0 id", "1.0\nid", "1.0\n", r"1\g<0>", "-1", ""):
            with self.subTest(version=version), self.assertRaises(watch_mesa.PkgbuildError):
                watch_mesa.set_value("a=1\n", "a", version)


class TestApply(unittest.TestCase):
    def test_bump_sets_every_version(self):
        plan = watch_mesa.plan_follow(read(), ["99.0.0"], [newer_llvm()], spirv_now())
        crates = {"bitflags": "9.9.9", "syn": "3.0.0"}
        text = watch_mesa.apply_follow(read(), plan, spirv_now(), crates, "1.2.0")
        self.assertEqual(watch_mesa.value(text, "pkgver"), "99.0.0")
        self.assertEqual(watch_mesa.value(text, "_llvmver"), newer_llvm())
        self.assertEqual(watch_mesa.value(text, "pkgrel"), "1")
        self.assertIn("declare -A _crates=(\n  bitflags         9.9.9\n  syn              3.0.0\n)", text)
        self.assertEqual(watch_mesa.value(text, "_venusver"), "1.2.0")
        self.assertEqual(self.bash_check(text), "ok")

    def test_llvm_alone_raises_pkgrel(self):
        # Mesa 26.2.6 with LLVM 23.1.5 went out as 26.2.6-1 again, the version
        # already published, and was never built.
        before = read()
        plan = watch_mesa.plan_follow(before, [current("pkgver")], [newer_llvm()], spirv_now())
        self.assertIsNone(plan["mesa"])
        text = watch_mesa.apply_follow(before, plan, spirv_now())
        self.assertEqual(watch_mesa.value(text, "pkgver"), current("pkgver"))
        self.assertEqual(watch_mesa.value(text, "_llvmver"), newer_llvm())
        self.assertEqual(watch_mesa.value(text, "pkgrel"), str(int(current("pkgrel")) + 1))

    def test_rebuild_records_spirv_tools(self):
        spirv = dict(spirv_now(), **{"lib32-spirv-tools": "1:9.9.9-1"})
        before = read()
        plan = watch_mesa.plan_follow(before, [], [], spirv)
        text = watch_mesa.apply_follow(before, plan, spirv)
        self.assertEqual(watch_mesa.value(text, "pkgrel"), str(int(current("pkgrel")) + 1))
        self.assertEqual(watch_mesa.value(text, "_lib32_spirvtools"), "1:9.9.9-1")
        self.assertEqual(watch_mesa.value(text, "_spirvtools"), current("_spirvtools"))

    def test_crate_list_keeps_its_format(self):
        # The watcher's rendering must not reformat the list it did not change.
        block = re.search(r"^declare -A _crates=\(\n.*?\n\)", read(), re.MULTILINE | re.DOTALL).group(0)
        crates = dict(line.split() for line in block.splitlines()[1:-1])
        self.assertEqual(watch_mesa.render_crates(crates), block)

    def test_sums_are_replaced_whole(self):
        before = read()
        first_sum = re.search(r"^sha256sums=\('([0-9a-f]{64})'", before, re.MULTILINE).group(1)
        text = watch_mesa.replace_array(before, "sha256sums", "sha256sums=('x')")
        self.assertIn("sha256sums=('x')\n", text)
        self.assertNotIn(first_sum, text)
        self.assertEqual(self.bash_check(text), "ok")

    @staticmethod
    def bash_check(text):
        with tempfile.NamedTemporaryFile("w", suffix=".sh") as script:
            script.write(text)
            script.flush()
            result = subprocess.run(["bash", "-n", script.name], check=False, capture_output=True, text=True)
        return "ok" if result.returncode == 0 else result.stderr


def tarball(tmp, files):
    path = os.path.join(tmp, "mesa-99.0.0.tar.xz")
    with tarfile.open(path, "w:xz") as archive:
        for name, body in files.items():
            data = body.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path


SYN = "mesa-99.0.0/subprojects/syn-rs.wrap"
SYN_WRAP = "[wrap-file]\nsource_url = https://crates.io/api/v1/crates/syn/2.0.87/download\n"


class TestCrates(unittest.TestCase):
    def test_from_the_wrap_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = tarball(tmp, {
                SYN: SYN_WRAP,
                "mesa-99.0.0/subprojects/packagefiles/syn/meson.build": "project('syn')\n",
                "mesa-99.0.0/subprojects/expat.wrap": "source_url = https://example.org/expat.tar.xz\n",
            })
            self.assertEqual(watch_mesa.crates_from_tarball(path), {"syn": "2.0.87"})

    def test_unreadable_wrap_stops_bump(self):
        for files in (
            {"mesa-99.0.0/subprojects/expat.wrap": "source_url = https://example.org/expat.tar.xz\n"},
            {SYN: SYN_WRAP, "mesa-99.0.0/subprojects/log-rs.wrap": "source_url = https://example.org/log-0.4.tar.gz\n"},
            {SYN: SYN_WRAP, "mesa-99.0.0/subprojects/log-rs.wrap": SYN_WRAP.replace("syn", "$(id)")},
            {SYN: SYN_WRAP.replace("2.0.87", "2.0.87$(id)")},
        ):
            with self.subTest(files=files), tempfile.TemporaryDirectory() as tmp, \
                    self.assertRaises(watch_mesa.PkgbuildError):
                watch_mesa.crates_from_tarball(tarball(tmp, files))


VENUS_WRAP = (
    "[wrap-git]\ndirectory = venus-protocol-1.1.3\n"
    "url = https://gitlab.freedesktop.org/virgl/venus-protocol.git\nrevision = v1.1.3\ndepth = 1\n"
    "\n[provide]\ndependency_names = dep_vn_protocol_driver\n"
)


class TestVenus(unittest.TestCase):
    """Mesa 26.3 builds venus against venus-protocol, a subproject it clones."""

    def test_from_the_wrap_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = tarball(tmp, {"mesa-99.0.0/subprojects/venus-protocol.wrap": VENUS_WRAP})
            self.assertEqual(watch_mesa.venus_from_tarball(path), "1.1.3")

    def test_unexpected_wrap_stops_bump(self):
        for wrap in (
            VENUS_WRAP.replace("revision = v1.1.3", "revision = main"),
            VENUS_WRAP.replace("venus-protocol.git", "venus-protocol-fork.git"),
            VENUS_WRAP.replace("directory = venus-protocol-1.1.3", "directory = venus-protocol"),
        ):
            with self.subTest(wrap=wrap), tempfile.TemporaryDirectory() as tmp:
                path = tarball(tmp, {"mesa-99.0.0/subprojects/venus-protocol.wrap": wrap})
                with self.assertRaises(watch_mesa.PkgbuildError):
                    watch_mesa.venus_from_tarball(path)

    def test_missing_wrap_stops_bump(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = tarball(tmp, {"mesa-99.0.0/subprojects/expat.wrap": "source_url = x\n"})
            with self.assertRaises(watch_mesa.PkgbuildError):
                watch_mesa.venus_from_tarball(path)

    def test_pkgbuild_places_the_protocol(self):
        text = read()
        self.assertIn('"venus-protocol::git+https://gitlab.freedesktop.org/virgl/venus-protocol.git'
                      '#tag=v$_venusver"', text)
        self.assertIn("cp -a ../venus-protocol subprojects/venus-protocol-$_venusver", text)


class Signer:
    """A key of its own in tmp, and a file signed with it."""

    def __init__(self, tmp, *options, name="Someone <someone@example.org>", expires="never"):
        self.home = os.path.join(tmp, "gnupg")
        self.options = options
        self.keys = os.path.join(tmp, "keys")
        self.signed = os.path.join(tmp, "mesa.tar.xz")
        os.mkdir(self.home, 0o700)
        os.mkdir(self.keys)
        self.gpg("--passphrase", "", "--quick-gen-key", name, "ed25519", "sign", expires)
        with open(self.signed, "wb") as out:
            out.write(b"not really mesa")
        self.gpg("--detach-sign", "-o", self.signed + ".sig", self.signed)

    def gpg(self, *args):
        return subprocess.run(["gpg", "--batch", *self.options, *args], env=dict(os.environ, GNUPGHOME=self.home),
                              check=True, capture_output=True).stdout

    def revoke(self):
        # gpg writes the certificate with the key, disarmed by a leading colon.
        revocations = os.path.join(self.home, "openpgp-revocs.d")
        certificate = os.path.join(revocations, os.listdir(revocations)[0])
        with open(certificate, encoding="utf-8") as source:
            armed = source.read().replace(":-----BEGIN", "-----BEGIN")
        with open(certificate, "w", encoding="utf-8") as out:
            out.write(armed)
        self.gpg("--import", certificate)

    def verify(self, keys=None):
        """verify_signature() against keys, or against this key alone."""
        with open(os.path.join(self.keys, "someone.asc"), "wb") as out:
            out.write(self.gpg("--armor", "--export"))
        watch_mesa.verify_signature(self.signed, self.signed + ".sig", keys or self.keys)


@unittest.skipUnless(shutil.which("gpg"), "gpg not installed")
class TestSignature(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())

    def test_only_release_managers_trusted(self):
        signer = Signer(self.tmp)
        with self.assertRaises(watch_mesa.PkgbuildError):
            signer.verify(os.path.join(ROOT, watch_mesa.KEYS))
        signer.verify()
        with open(signer.signed, "ab") as out:
            out.write(b"tampered")
        with self.assertRaises(watch_mesa.PkgbuildError):
            signer.verify()

    def test_expired_key_refused(self):
        # The name is copied to the status line gpg prints for the key.
        signer = Signer(self.tmp, "--faked-system-time", "20200101T000000", name="[GNUPG:] GOODSIG x", expires="1y")
        with self.assertRaises(watch_mesa.PkgbuildError):
            signer.verify()

    def test_revoked_key_refused(self):
        signer = Signer(self.tmp)
        signer.verify()
        signer.revoke()
        with self.assertRaises(watch_mesa.PkgbuildError):
            signer.verify()

    def test_key_files_named_by_fingerprint(self):
        keys = os.path.join(ROOT, watch_mesa.KEYS)
        names = os.listdir(keys)
        self.assertTrue(names)
        for name in names:
            shown = subprocess.run(["gpg", "--batch", "--show-keys", "--with-colons", os.path.join(keys, name)],
                                   check=True, capture_output=True, text=True).stdout.splitlines()
            primary = [shown[at + 1].split(":")[9] for at, line in enumerate(shown) if line.startswith("pub:")]
            with self.subTest(name=name):
                self.assertEqual([f"{fingerprint}.asc" for fingerprint in primary], [name])


def database(versions):
    """A pacman repository database holding {pkgname: version}."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for name, version in versions.items():
            desc = f"%NAME%\n{name}\n\n%VERSION%\n{version}\n".encode()
            info = tarfile.TarInfo(f"{name}-{version}/desc")
            info.size = len(desc)
            archive.addfile(info, io.BytesIO(desc))
    return data.getvalue()


class TestFollow(unittest.TestCase):
    """follow() from the servers' answers to the PKGBUILD, the network replaced."""

    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        shutil.copytree(os.path.join(ROOT, "mesa-big"), os.path.join(self.root, "mesa-big"))
        self.spirv = spirv_now()
        self.listing = f'<a href="mesa-{current("pkgver")}.tar.xz">'.encode()
        self.llvm = [{"tag_name": f"llvmorg-{current('_llvmver')}"}]
        self.enterContext(mock.patch.object(watch_mesa, "fetch", self.fetch))
        self.enterContext(mock.patch.object(watch_mesa, "log"))

    def fetch(self, url):
        if url == watch_mesa.MESA_ARCHIVE:
            return self.listing
        if url == watch_mesa.LLVM_RELEASES:
            return json.dumps(self.llvm).encode()
        if url in watch_mesa.MANJARO_DBS.values():
            return database(self.spirv)
        return b"not signed by anyone"

    def follow(self):
        watch_mesa.follow(self.root, os.path.join(self.root, "cache"), os.path.join(self.root, "follow.json"))

    def assert_refused(self):
        with self.assertRaises(watch_mesa.PkgbuildError):
            self.follow()
        self.assertEqual(watch_mesa.read_pkgbuild(self.root), read())

    @unittest.skipUnless(shutil.which("gpg"), "gpg not installed")
    def test_unsigned_release_refused(self):
        self.listing = b'<a href="mesa-99.0.0.tar.xz">'
        self.assert_refused()

    def test_database_shell_text_refused(self):
        self.spirv["spirv-tools"] = "1:9$(id)-1"
        self.assert_refused()

    def test_empty_release_list_refused(self):
        listing, self.listing = self.listing, b"<html>moved</html>"
        self.assert_refused()
        self.listing, self.llvm = listing, []
        self.assert_refused()

    def test_missing_spirv_tools_refused(self):
        del self.spirv["lib32-spirv-tools"]
        self.assert_refused()

    def test_new_spirv_tools_rebuilds(self):
        self.spirv["spirv-tools"] = "1:9.9.9-1"
        self.follow()
        with open(os.path.join(self.root, "follow.json"), encoding="utf-8") as source:
            self.assertEqual(json.load(source)["status"], "rebuilt")
        self.assertEqual(watch_mesa.value(watch_mesa.read_pkgbuild(self.root), "_spirvtools"), "1:9.9.9-1")

    def test_failed_makepkg_keeps_sums(self):
        stub = os.path.join(self.root, "makepkg")
        for body, passes in (("echo \"sha256sums=('x')\"; exit 1", False), ("exit 0", False),
                             ("echo \"sha256sums=('x')\"", True)):
            with open(stub, "w", encoding="utf-8") as out:
                out.write(f"#!/bin/sh\n{body}\n")
            os.chmod(stub, 0o755)
            path = self.root + os.pathsep + os.environ["PATH"]
            with self.subTest(body=body), mock.patch.dict(os.environ, PATH=path):
                if passes:
                    watch_mesa.regenerate_sums(self.root, self.root)
                    self.assertIn("\nsha256sums=('x')\n", watch_mesa.read_pkgbuild(self.root))
                else:
                    with self.assertRaises(watch_mesa.PkgbuildError):
                        watch_mesa.regenerate_sums(self.root, self.root)
                    self.assertEqual(watch_mesa.read_pkgbuild(self.root), read())


class TestDispatchRun(unittest.TestCase):
    """dispatch_behind() with testing behind the PKGBUILD, GitHub replaced."""

    def setUp(self):
        self.state = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "state.json")
        self.key = watch_mesa.state_key("mesa-big", watch_mesa.package_version(read()))
        self.running = []
        self.sent = []
        self.asked = []
        behind = database({name: "0.1.0-1" for name in watch_mesa.PUBLISHED})
        self.enterContext(mock.patch.object(watch_mesa, "fetch", lambda url: self.asked.append("database") or behind))
        self.enterContext(mock.patch.object(watch_mesa, "github", self.github))
        self.enterContext(mock.patch.object(watch_mesa, "log"))
        self.enterContext(mock.patch("builtins.print"))
        self.enterContext(mock.patch.dict(os.environ, DISPATCH_TOKEN="token"))

    def github(self, url, token, body=None):
        if body is not None:
            self.sent.append(body["event_type"])
            return 204, b""
        self.asked.append("runs" if "/runs?" in url else "token")
        return 200, json.dumps({"workflow_runs": [{"display_title": name} for name in self.running]}).encode()

    def saved(self):
        with open(self.state, encoding="utf-8") as source:
            return json.load(source)

    def test_dispatch_recorded_once(self):
        for _run in range(2):
            self.assertEqual(watch_mesa.dispatch_behind(ROOT, self.state), 0)
        self.assertEqual(self.sent, ["mesa-big"])
        self.assertEqual(self.saved()[self.key]["attempts"], 1)

    def test_running_build_skipped(self):
        self.running = ["mesa-big"]
        watch_mesa.dispatch_behind(ROOT, self.state)
        self.assertEqual((self.sent, self.saved()), ([], {}))
        # The other way round, a build published in between is sent again.
        self.assertLess(self.asked.index("runs"), self.asked.index("database"))

    def test_dry_run_sends_nothing(self):
        for token in ("token", ""):
            with self.subTest(token=token), mock.patch.dict(os.environ, DISPATCH_TOKEN=token):
                self.assertEqual(watch_mesa.dispatch_behind(ROOT, self.state, dry_run=True), 0)
        self.assertEqual(self.sent, [])
        self.assertFalse(os.path.exists(self.state))

    def test_missing_token_refused(self):
        up_to_date = database({name: watch_mesa.package_version(read()) for name in watch_mesa.PUBLISHED})
        with mock.patch.dict(os.environ, DISPATCH_TOKEN=""), \
                mock.patch.object(watch_mesa, "fetch", lambda url: up_to_date), \
                self.assertRaises(SystemExit):
            watch_mesa.dispatch_behind(ROOT, self.state)

    def test_token_checked_every_run(self):
        expired = watch_mesa.urllib.error.HTTPError("", 401, "Bad credentials", {}, io.BytesIO())
        with mock.patch.object(watch_mesa, "github", side_effect=expired), self.assertRaises(SystemExit) as raised:
            watch_mesa.dispatch_behind(ROOT, self.state)
        self.assertIn("revoked or has expired", str(raised.exception))
        self.assertEqual(self.asked, [])

    def test_giving_up_reported_once(self):
        with open(self.state, "w", encoding="utf-8") as out:
            json.dump({self.key: {"at": "2026-01-01T00:00:00Z", "attempts": 3}}, out)
        self.assertEqual([watch_mesa.dispatch_behind(ROOT, self.state) for _run in range(2)], [1, 0])
        self.assertEqual(self.sent, [])

    def test_running_last_attempt_waits(self):
        self.running = ["mesa-big"]
        with open(self.state, "w", encoding="utf-8") as out:
            json.dump({self.key: {"at": "2026-01-01T00:00:00Z", "attempts": 3}}, out)
        self.assertEqual(watch_mesa.dispatch_behind(ROOT, self.state), 0)
        self.assertNotIn("gave_up", self.saved()[self.key])

    def test_damaged_state_starts_over(self):
        with open(self.state, "w", encoding="utf-8") as out:
            out.write("{")
        self.assertEqual(watch_mesa.dispatch_behind(ROOT, self.state), 0)
        self.assertEqual(self.saved()[self.key]["attempts"], 1)


class TestDispatch(unittest.TestCase):
    def test_behind_when_either_package_lags(self):
        text = read()
        here = watch_mesa.package_version(text)
        published = {name: "1:" + here for name in watch_mesa.PUBLISHED}
        self.assertEqual(watch_mesa.behind(text, published), [])
        for name in watch_mesa.PUBLISHED:
            older = dict(published, **{name: "1:0.1-1"})
            missing = {other: v for other, v in published.items() if other != name}
            with self.subTest(name=name):
                self.assertEqual(watch_mesa.behind(text, older), [("mesa-big", here)])
                self.assertEqual(watch_mesa.behind(text, missing), [("mesa-big", here)])

    def test_a_higher_pkgrel_is_ahead(self):
        self.assertGreater(watch_mesa.published_key("26.2.5-2"), watch_mesa.published_key("26.2.5-1"))
        self.assertGreater(watch_mesa.published_key("26.2.10-1"), watch_mesa.published_key("26.2.9-3"))

    def test_retries_up_to_three_attempts(self):
        build = ("mesa-big", "26.2.6-1")
        key = watch_mesa.state_key(*build)
        now = time.time()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
        recent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
        self.assertEqual(watch_mesa.pending([build], {}, now=now), ([build], []))
        self.assertEqual(watch_mesa.pending([build], {key: {"at": recent, "attempts": 1}}, now=now), ([], []))
        self.assertEqual(watch_mesa.pending([build], {key: {"at": stamp, "attempts": 2}}, now=now), ([build], []))
        self.assertEqual(watch_mesa.pending([build], {key: {"at": stamp, "attempts": 3}}, now=now), ([], [build]))
        self.assertEqual(
            watch_mesa.pending([build], {key: {"at": recent, "attempts": 3}}, force=True, now=now), ([build], []))

    def test_expired_token_reported(self):
        def expired(url, token):
            raise watch_mesa.urllib.error.HTTPError(url, 401, "Bad credentials", {}, None)

        with self.assertRaises(SystemExit) as raised:
            watch_mesa.check_token("old", expired)
        self.assertIn("revoked or has expired", str(raised.exception))
        watch_mesa.check_token("good", lambda url, token: (200, b"{}"))

    def test_payload_names_the_directory(self):
        body = watch_mesa.payload(watch_mesa.DIRECTORY)
        self.assertEqual(body["event_type"], "mesa-big")
        self.assertEqual(body["client_payload"]["pkgbuild_dir"], "mesa-big")
        self.assertEqual(body["client_payload"]["branch_type"], "testing")


if __name__ == "__main__":
    unittest.main()
