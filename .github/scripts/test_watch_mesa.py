"""Tests for watch_mesa.py, against the repository's real PKGBUILD."""

import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import watch_mesa  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def read():
    return watch_mesa.read_pkgbuild(ROOT)


def current(key):
    return watch_mesa.value(read(), key)


def spirv_now():
    return {package: current(variable) for variable, package in watch_mesa.SPIRV_TOOLS.items()}


class TestUpstream(unittest.TestCase):
    def test_the_github_api_is_asked_with_the_jobs_token(self):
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

    def test_llvm_drafts_and_release_candidates_are_ignored(self):
        releases = [
            {"tag_name": "llvmorg-24.1.0-rc1", "prerelease": True},
            {"tag_name": "llvmorg-23.1.5", "draft": True},
            {"tag_name": "llvmorg-23.1.4"},
            {"tag_name": "llvmorg-22.1.8"},
        ]
        self.assertEqual(watch_mesa.llvm_releases(releases), ["22.1.8", "23.1.4"])

    def test_a_new_llvm_major_is_reported_not_followed(self):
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

    def test_a_new_series_dot_zero_is_followed(self):
        plan = self.plan([current("pkgver"), "99.0.0"])
        self.assertEqual(plan["mesa"], "99.0.0")

    def test_either_spirv_tools_moving_rebuilds(self):
        for package in watch_mesa.SPIRV_TOOLS.values():
            spirv = dict(spirv_now(), **{package: "1:9.9.9-1"})
            with self.subTest(package=package):
                self.assertEqual(self.plan(spirv=spirv)["rebuild"], [package])


class TestApply(unittest.TestCase):
    def test_bump_sets_every_version(self):
        plan = watch_mesa.plan_follow(read(), ["99.0.0"], ["23.9.9"], spirv_now())
        crates = {"bitflags": "9.9.9", "syn": "3.0.0"}
        text = watch_mesa.apply_follow(read(), plan, spirv_now(), crates, "1.2.0")
        self.assertEqual(watch_mesa.value(text, "pkgver"), "99.0.0")
        self.assertEqual(watch_mesa.value(text, "_llvmver"), "23.9.9")
        self.assertEqual(watch_mesa.value(text, "pkgrel"), "1")
        self.assertIn("declare -A _crates=(\n  bitflags         9.9.9\n  syn              3.0.0\n)", text)
        self.assertEqual(watch_mesa.value(text, "_venusver"), "1.2.0")
        self.assertEqual(self.bash_check(text), "ok")

    def test_a_new_llvm_alone_raises_pkgrel(self):
        # Mesa 26.2.6 with LLVM 23.1.5 went out as 26.2.6-1 again, the version
        # already published, and was never built.
        before = read()
        plan = watch_mesa.plan_follow(before, [current("pkgver")], ["23.9.9"], spirv_now())
        self.assertIsNone(plan["mesa"])
        text = watch_mesa.apply_follow(before, plan, spirv_now())
        self.assertEqual(watch_mesa.value(text, "pkgver"), current("pkgver"))
        self.assertEqual(watch_mesa.value(text, "_llvmver"), "23.9.9")
        self.assertEqual(watch_mesa.value(text, "pkgrel"), str(int(current("pkgrel")) + 1))

    def test_rebuild_raises_pkgrel_and_records_spirv_tools(self):
        spirv = dict(spirv_now(), **{"lib32-spirv-tools": "1:9.9.9-1"})
        before = read()
        plan = watch_mesa.plan_follow(before, [], [], spirv)
        text = watch_mesa.apply_follow(before, plan, spirv)
        self.assertEqual(watch_mesa.value(text, "pkgrel"), str(int(current("pkgrel")) + 1))
        self.assertEqual(watch_mesa.value(text, "_lib32_spirvtools"), "1:9.9.9-1")
        self.assertEqual(watch_mesa.value(text, "_spirvtools"), current("_spirvtools"))

    def test_crate_list_renders_as_written_in_the_pkgbuild(self):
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
            result = subprocess.run(["bash", "-n", script.name], capture_output=True, text=True)
        return "ok" if result.returncode == 0 else result.stderr


class TestCrates(unittest.TestCase):
    def test_from_the_wrap_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "mesa-99.0.0.tar.xz")
            with tarfile.open(path, "w:xz") as archive:
                for name, body in {
                    "mesa-99.0.0/subprojects/syn-rs.wrap":
                        "[wrap-file]\nsource_url = https://crates.io/api/v1/crates/syn/2.0.87/download\n",
                    "mesa-99.0.0/subprojects/packagefiles/syn/meson.build": "project('syn')\n",
                    "mesa-99.0.0/subprojects/expat.wrap": "source_url = https://example.org/expat.tar.xz\n",
                }.items():
                    data = body.encode()
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            self.assertEqual(watch_mesa.crates_from_tarball(path), {"syn": "2.0.87"})


def tarball(tmp, files):
    path = os.path.join(tmp, "mesa-99.0.0.tar.xz")
    with tarfile.open(path, "w:xz") as archive:
        for name, body in files.items():
            data = body.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path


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

    def test_an_unexpected_wrap_stops_the_bump(self):
        for wrap in (
            VENUS_WRAP.replace("revision = v1.1.3", "revision = main"),
            VENUS_WRAP.replace("venus-protocol.git", "venus-protocol-fork.git"),
            VENUS_WRAP.replace("directory = venus-protocol-1.1.3", "directory = venus-protocol"),
        ):
            with self.subTest(wrap=wrap), tempfile.TemporaryDirectory() as tmp:
                path = tarball(tmp, {"mesa-99.0.0/subprojects/venus-protocol.wrap": wrap})
                with self.assertRaises(watch_mesa.PkgbuildError):
                    watch_mesa.venus_from_tarball(path)

    def test_a_release_without_it_stops_the_bump(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = tarball(tmp, {"mesa-99.0.0/subprojects/expat.wrap": "source_url = x\n"})
            with self.assertRaises(watch_mesa.PkgbuildError):
                watch_mesa.venus_from_tarball(path)

    def test_the_pkgbuild_fetches_and_places_it(self):
        text = read()
        self.assertIn('"venus-protocol::git+https://gitlab.freedesktop.org/virgl/venus-protocol.git'
                      '#tag=v$_venusver"', text)
        self.assertIn("cp -a ../venus-protocol subprojects/venus-protocol-$_venusver", text)


@unittest.skipUnless(shutil.which("gpg"), "gpg not installed")
class TestSignature(unittest.TestCase):
    def test_only_the_release_managers_keys_are_trusted(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "gnupg")
            os.mkdir(home, 0o700)
            env = dict(os.environ, GNUPGHOME=home)
            subprocess.run(["gpg", "--batch", "--passphrase", "", "--quick-gen-key",
                            "Someone <someone@example.org>", "ed25519", "sign", "never"],
                           env=env, check=True, capture_output=True)
            tarball = os.path.join(tmp, "mesa.tar.xz")
            with open(tarball, "wb") as out:
                out.write(b"not really mesa")
            subprocess.run(["gpg", "--batch", "--detach-sign", "-o", tarball + ".sig", tarball],
                           env=env, check=True, capture_output=True)

            # Signed, but not by a key in keys/pgp.
            with self.assertRaises(watch_mesa.PkgbuildError):
                watch_mesa.verify_signature(tarball, tarball + ".sig", os.path.join(ROOT, watch_mesa.KEYS))

            keys = os.path.join(tmp, "keys")
            os.mkdir(keys)
            exported = subprocess.run(["gpg", "--armor", "--export"], env=env, check=True,
                                      capture_output=True).stdout
            with open(os.path.join(keys, "someone.asc"), "wb") as out:
                out.write(exported)
            watch_mesa.verify_signature(tarball, tarball + ".sig", keys)

            with open(tarball, "ab") as out:
                out.write(b"tampered")
            with self.assertRaises(watch_mesa.PkgbuildError):
                watch_mesa.verify_signature(tarball, tarball + ".sig", keys)

    def test_the_keys_directory_holds_the_pkgbuilds_keys(self):
        names = sorted(os.listdir(os.path.join(ROOT, watch_mesa.KEYS)))
        self.assertTrue(names)
        self.assertTrue(all(re.fullmatch(r"[0-9A-F]{40}\.asc", n) for n in names), names)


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

    def test_an_expired_token_is_reported_clearly(self):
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
