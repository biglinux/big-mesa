#!/usr/bin/env python3
"""Keep mesa-big on the latest Mesa and LLVM releases.

One PKGBUILD, mesa-big/PKGBUILD, builds the 64- and 32-bit packages. Three
jobs, the first two as the big-kernel watchers do:

follow    Runs in the build image. Moves the PKGBUILD to the newest stable
          Mesa release at archive.mesa3d.org (the .0 of a new series
          included), and with it to the newest LLVM release of the same
          major; checks both tarballs' signatures with the keys in
          mesa-big/keys/pgp, regenerates the NVK crate list from the new Mesa
          and the checksums (makepkg -g). A new LLVM major is left to a
          person: Mesa may not support it yet.

dispatch  Sends the PKGBUILD to be built for testing while it is ahead of
          what biglinux-testing has, up to three attempts per version, as
          the big-kernel module watcher does.

baseline  Moves shaderdb-baseline.txt to the release testing has, with the
          numbers in its build log, unless they show worse code than the
          baseline: that is left to a person, or it would become the new
          normal.

A version that does not build, or fails check(), is never published: the
build in testing is the gate, and the third failed attempt is reported.
"""

import argparse
import calendar
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

REPOSITORY_URL = "https://github.com/biglinux/mesa-big"
USER_AGENT = f"mesa-big-watch/1 (+{REPOSITORY_URL})"
ISSUES = "https://api.github.com/repos/biglinux/mesa-big/issues"
WORKFLOW_REPOSITORY = "biglinux/build-package"

DIRECTORY = "mesa-big"
# The packages testing must have at the PKGBUILD's version, one per architecture.
PUBLISHED = ("mesa-big", "lib32-mesa-big")
KEYS = "mesa-big/keys/pgp"
BASELINE = "mesa-big/shaderdb-baseline.txt"

MESA_ARCHIVE = "https://archive.mesa3d.org/"
MESA_TARBALL = "https://archive.mesa3d.org/mesa-{version}.tar.xz"
LLVM_RELEASES = "https://api.github.com/repos/llvm/llvm-project/releases?per_page=100"
LLVM_TARBALL = (
    "https://github.com/llvm/llvm-project/releases/download/"
    "llvmorg-{version}/llvm-project-{version}.src.tar.xz"
)
BIGLINUX_DB = "https://packages.biglinux.com.br/biglinux-{branch}/x86_64/biglinux-{branch}.db"
# What a testing user sees: stable, with testing's copy taking precedence.
TESTING_VIEW = [BIGLINUX_DB.format(branch="stable"), BIGLINUX_DB.format(branch="testing")]


class PkgbuildError(Exception):
    """A PKGBUILD, or what it is checked against, without a value the watcher needs."""


def log(message):
    print(message, flush=True)


def fetch(url):
    # Package servers may refuse urllib's default User-Agent.
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    # Without a token the GitHub API allows 60 requests an hour per address,
    # which every job on the runner's address shares. With the job's own token
    # the limit is the repository's. Build logs redirect to a storage server,
    # which must not get the token and refuses a request that carries it.
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=300) as response:
        return response.read()


def value(text, key):
    match = re.search(rf"^{key}=(\S+)\s*$", text, re.MULTILINE)
    if not match:
        raise PkgbuildError(f"PKGBUILD: no literal {key}=")
    return match.group(1).strip("'\"")


def set_value(text, key, new):
    # bash runs the PKGBUILD, and the versions come from downloaded files.
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.:_+~-]*", new):
        raise PkgbuildError(f"{key}: not a version: {new!r}")
    updated, count = re.subn(rf"^{key}=\S+[ \t]*$", f"{key}={new}", text, count=1, flags=re.MULTILINE)
    if count != 1:
        raise PkgbuildError(f"no literal {key}= to set")
    return updated


def replace_array(text, name, block):
    """Replace the bash array `name=(...)`, which ends at the first ')'."""
    start = re.search(rf"^{re.escape(name)}=\(", text, re.MULTILINE)
    if not start:
        raise PkgbuildError(f"no {name}=( in the PKGBUILD")
    end = text.index(")", start.end())
    return text[:start.start()] + block + text[end + 1:]


def version_key(version):
    """Sortable key for 26.2.5 / 23.1.4."""
    return tuple(int(part) for part in version.split("."))


def package_version(text):
    return f"{value(text, 'pkgver')}-{value(text, 'pkgrel')}"


def published_key(version):
    """Sortable key for a published pkgver-pkgrel, with or without an epoch."""
    version = version.split(":", 1)[-1]
    pkgver, _, pkgrel = version.rpartition("-")
    return version_key(pkgver), int(pkgrel or 0)


def mesa_releases(listing):
    """Stable Mesa versions in the archive's index page (no release candidates)."""
    found = set(re.findall(r'href="mesa-(\d+\.\d+\.\d+)\.tar\.xz"', listing))
    return sorted(found, key=version_key)


def llvm_releases(releases):
    """Published, final LLVM versions from GitHub's release list."""
    versions = []
    for release in releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        match = re.fullmatch(r"llvmorg-(\d+\.\d+\.\d+)", release.get("tag_name", ""))
        if match:
            versions.append(match.group(1))
    return sorted(set(versions), key=version_key)


def newest_llvm(current, versions):
    """(newest release of current's major, newest release of a later major)."""
    major = version_key(current)[0]
    same = [v for v in versions if version_key(v)[0] == major and version_key(v) > version_key(current)]
    later = [v for v in versions if version_key(v)[0] > major]
    return (same[-1] if same else None), (later[-1] if later else None)


def crates_from_tarball(path):
    """NVK's Rust crates, {name: version}, from Mesa's subprojects/*-rs.wrap."""
    crates = {}
    with tarfile.open(path, mode="r:*") as archive:
        for member in archive:
            if not re.fullmatch(r"[^/]+/subprojects/[^/]+-rs\.wrap", member.name):
                continue
            wrap = archive.extractfile(member).read().decode()
            match = re.search(r"^\s*source_url\s*=.*/crates/([\w-]+)/([0-9][\w.+-]*)/download\s*$",
                              wrap, re.MULTILINE | re.ASCII)
            if not match:
                raise PkgbuildError(f"{path}: no crate in {member.name}")
            crates[match.group(1)] = match.group(2)
    if not crates:
        raise PkgbuildError(f"{path}: no subprojects/*-rs.wrap with a crate")
    return crates


VENUS_URL = "https://gitlab.freedesktop.org/virgl/venus-protocol.git"


def venus_from_tarball(path):
    """The venus-protocol version a Mesa release builds venus against.

    From subprojects/venus-protocol.wrap (Mesa 26.3 on). The PKGBUILD fetches
    that tag as a git source and puts it where the wrap would have cloned it,
    so a release that moves it elsewhere, or under another name, stops the
    bump instead of building against the wrong protocol.
    """
    with tarfile.open(path, mode="r:*") as archive:
        for member in archive:
            if not re.fullmatch(r"[^/]+/subprojects/venus-protocol\.wrap", member.name):
                continue
            wrap = dict(
                (key.strip(), val.strip())
                for key, sep, val in (line.partition("=") for line in
                                      archive.extractfile(member).read().decode().splitlines())
                if sep
            )
            match = re.fullmatch(r"v([0-9]+(?:\.[0-9]+)+)", wrap.get("revision", ""))
            if not match or wrap.get("url") != VENUS_URL \
                    or wrap.get("directory") != f"venus-protocol-{match.group(1)}":
                raise PkgbuildError(f"{path}: subprojects/venus-protocol.wrap is not what the PKGBUILD expects: {wrap}")
            return match.group(1)
    raise PkgbuildError(f"{path}: no subprojects/venus-protocol.wrap")


def render_crates(crates):
    lines = [f"  {name:<16} {version}" for name, version in sorted(crates.items())]
    return "declare -A _crates=(\n" + "\n".join(lines) + "\n)"


def database_versions(data):
    """{pkgname: version} from a pacman repository database."""
    versions = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
        for member in archive:
            if not member.name.endswith("/desc"):
                continue
            fields, key = {}, None
            for line in archive.extractfile(member).read().decode().splitlines():
                if line.startswith("%") and line.endswith("%"):
                    key = line.strip("%")
                elif line and key and key not in fields:
                    fields[key] = line
            if "NAME" in fields and "VERSION" in fields:
                versions[fields["NAME"]] = fields["VERSION"]
    return versions


def testing_versions():
    """{pkgname: version} as a testing user sees it."""
    versions = {}
    for url in TESTING_VIEW:
        versions.update(database_versions(fetch(url)))
    return versions


def plan_follow(text, mesa_versions, llvm_versions):
    """What to change, from the PKGBUILD and what upstream has.

    Returns a dict: mesa / llvm (new versions or None), llvm_major (a later
    LLVM major left to a person, or None).

    A new LLVM waits for the next Mesa: every rebuild discards the users'
    shader caches, and only the software drivers run LLVM.
    """
    current_mesa = value(text, "pkgver")
    current_llvm = value(text, "_llvmver")
    newer_mesa = [v for v in mesa_versions if version_key(v) > version_key(current_mesa)]
    llvm, llvm_major = newest_llvm(current_llvm, llvm_versions)
    return {
        "from_mesa": current_mesa,
        "from_llvm": current_llvm,
        "mesa": newer_mesa[-1] if newer_mesa else None,
        "llvm": llvm if newer_mesa else None,
        "llvm_major": llvm_major,
    }


def apply_follow(text, plan, crates, venus):
    """The PKGBUILD text moved to plan's Mesa (checksums still to be regenerated)."""
    text = set_value(text, "pkgver", plan["mesa"])
    text = set_value(text, "pkgrel", "1")
    if plan["llvm"]:
        text = set_value(text, "_llvmver", plan["llvm"])
    text = replace_array(text, "declare -A _crates", render_crates(crates))
    return set_value(text, "_venusver", venus)


def verify_signature(path, signature, keys):
    """Check a detached signature against the release managers' keys only."""
    with tempfile.TemporaryDirectory() as home:
        env = dict(os.environ, GNUPGHOME=home)
        key_files = sorted(os.path.join(keys, k) for k in os.listdir(keys) if k.endswith(".asc"))
        subprocess.run(["gpg", "--batch", "--quiet", "--import", *key_files], env=env, check=True,
                       capture_output=True)
        result = subprocess.run(["gpg", "--batch", "--status-fd", "1", "--verify", signature, path],
                                check=False, env=env, capture_output=True, text=True)
    # Not VALIDSIG, which a revoked or expired key's signature gets too, with status 0.
    if result.returncode != 0 or not re.search(r"^\[GNUPG:\] GOODSIG ", result.stdout, re.MULTILINE):
        raise PkgbuildError(f"{os.path.basename(path)}: bad signature, or its key is unknown, revoked or "
                            f"expired\n{result.stderr.strip()}")


def download(url, directory):
    path = os.path.join(directory, url.rsplit("/", 1)[1])
    if not os.path.exists(path):
        log(f"downloading {url}")
        data = fetch(url)
        with open(path + ".part", "wb") as out:
            out.write(data)
        os.replace(path + ".part", path)
    return path


def regenerate_sums(root, srcdest):
    """makepkg -g in the package directory, the downloads kept in srcdest."""
    pkgdir = os.path.join(root, DIRECTORY)
    result = subprocess.run(["makepkg", "-g"], check=False, cwd=pkgdir, capture_output=True, text=True,
                            env=dict(os.environ, SRCDEST=os.path.abspath(srcdest)))
    if result.returncode != 0 or "sha256sums=(" not in result.stdout:
        raise PkgbuildError(f"{DIRECTORY}: makepkg -g failed\n{result.stderr[-2000:]}")
    path = os.path.join(pkgdir, "PKGBUILD")
    with open(path, encoding="utf-8") as source:
        text = source.read()
    block = result.stdout[result.stdout.index("sha256sums=("):].strip()
    with open(path, "w", encoding="utf-8") as out:
        out.write(replace_array(text, "sha256sums", block))


def read_pkgbuild(root):
    with open(os.path.join(root, DIRECTORY, "PKGBUILD"), encoding="utf-8") as source:
        return source.read()


def follow(root, cache, result_path):
    text = read_pkgbuild(root)
    mesa_versions = mesa_releases(fetch(MESA_ARCHIVE).decode())
    llvm_versions = llvm_releases(json.loads(fetch(LLVM_RELEASES)))
    # A page that changed its format would read as "nothing new" on every run.
    for name, versions in (("Mesa", mesa_versions), ("LLVM", llvm_versions)):
        if not versions:
            raise PkgbuildError(f"no {name} release found upstream")

    plan = plan_follow(text, mesa_versions, llvm_versions)
    status = "none"
    if plan["mesa"]:
        os.makedirs(cache, exist_ok=True)
        mesa = plan["mesa"]
        llvm = plan["llvm"] or plan["from_llvm"]
        keys = os.path.join(root, KEYS)
        for url in (MESA_TARBALL.format(version=mesa), LLVM_TARBALL.format(version=llvm)):
            tarball = download(url, cache)
            verify_signature(tarball, download(url + ".sig", cache), keys)
            log(f"{os.path.basename(tarball)}: good signature")
        crates = crates_from_tarball(os.path.join(cache, f"mesa-{mesa}.tar.xz"))
        venus = venus_from_tarball(os.path.join(cache, f"mesa-{mesa}.tar.xz"))
        text = apply_follow(text, plan, crates, venus)
        with open(os.path.join(root, DIRECTORY, "PKGBUILD"), "w", encoding="utf-8") as out:
            out.write(text)
        regenerate_sums(root, cache)
        status = "bumped"

    result = dict(plan, status=status, version=package_version(text))
    with open(result_path, "w", encoding="utf-8") as out:
        json.dump(result, out, indent=2)
    log(json.dumps(result, indent=2))


BUILD_JOB = "package / Build without secrets"


def build_log(version):
    """(run page, log lines) of the build-package run that built this mesa-big."""
    runs_url = f"https://api.github.com/repos/{WORKFLOW_REPOSITORY}/actions/runs"
    making = f"==> Making package: {DIRECTORY} {version} "
    # GitHub lists at most 1000 runs, the newest first. Only a dispatch builds
    # for publication: a pull request's run is titled by whoever opened it.
    for page in range(1, 11):
        runs = json.loads(fetch(f"{runs_url}?event=repository_dispatch&status=success&per_page=100&page={page}"))["workflow_runs"]
        for run in runs:
            if run["display_title"] != DIRECTORY:
                continue
            for job in json.loads(fetch(f"{runs_url}/{run['id']}/jobs"))["jobs"]:
                if job["name"] != BUILD_JOB:
                    continue
                data = fetch(f"https://api.github.com/repos/{WORKFLOW_REPOSITORY}/actions/jobs/{job['id']}/logs")
                text = re.sub(r"\x1b\[[0-9;]*m", "", data.decode(errors="replace"))
                # Each line starts with its time.
                lines = [line.partition(" ")[2] for line in text.splitlines()]
                if any(line.startswith(making) for line in lines):
                    return run["html_url"], lines
        if len(runs) < 100:
            break
    raise PkgbuildError(f"no {WORKFLOW_REPOSITORY} log of {DIRECTORY} {version} found")


def metrics(lines):
    """{(gpu, metric)} named by shader-db summary lines."""
    return {(line.split()[0], field.partition("=")[0]) for line in lines for field in line.split()[1:]}


def worse_code(root, summary):
    """What check()'s own comparison finds worse in summary than the baseline."""
    # makepkg defines warning and msg2.
    script = """warning() { :; }; msg2() { :; }
        source "$startdir/PKGBUILD"
        _shaderdb_compare "$srcdir/summary"
        # Only written when something is worse.
        touch "$srcdir/shaderdb-warnings.txt" """
    with tempfile.TemporaryDirectory() as srcdir:
        with open(os.path.join(srcdir, "summary"), "w", encoding="utf-8") as out:
            out.write("\n".join(summary) + "\n")
        subprocess.run(["bash", "-euc", script], check=True, stdout=subprocess.DEVNULL,
                       env=dict(os.environ, srcdir=srcdir, startdir=os.path.abspath(os.path.join(root, DIRECTORY))))
        with open(os.path.join(srcdir, "shaderdb-warnings.txt"), encoding="utf-8") as warnings:
            return warnings.read().splitlines()


def update_baseline(root, result_path):
    path = os.path.join(root, BASELINE)
    with open(path, encoding="utf-8") as source:
        text = source.read()
    recorded = re.search(r"^# mesa-big ([^\s,]+)", text, re.MULTILINE)
    if not recorded:
        raise PkgbuildError(f"{BASELINE}: does not name its release")
    published = testing_versions()
    if DIRECTORY not in published:
        raise PkgbuildError(f"{DIRECTORY} not found in testing")
    version = published[DIRECTORY]
    title = f"mesa-big {version}: worse shader code than {recorded.group(1)}"

    result = {"status": "none", "from": recorded.group(1), "version": version}
    if published_key(version) > published_key(recorded.group(1)):
        # Closed ones too: the numbers may have been refused.
        issues = json.loads(fetch(f"{ISSUES}?state=all&per_page=100"))
        if any(issue["title"] == title for issue in issues):
            result["status"] = "reported"
        else:
            run, lines = build_log(version)
            summary = [line for line in lines if re.fullmatch(r"[a-z0-9-]+ shaders=\d+( [a-z_]+=\d+)+", line)]
            missing = metrics(line for line in text.splitlines() if not line.startswith("#")) - metrics(summary)
            if missing:
                raise PkgbuildError(f"the log of {DIRECTORY} {version} lacks {sorted(missing)}: {run}")
            worse = worse_code(root, summary)
            result.update(status="worse" if worse else "updated", run=run, title=title, worse=worse, summary=summary)
            if not worse:
                header = [text.splitlines()[0], f"# mesa-big {version}, simulated GPUs."]
                with open(path, "w", encoding="utf-8") as out:
                    out.write("\n".join(header + summary) + "\n")
    with open(result_path, "w", encoding="utf-8") as out:
        json.dump(result, out, indent=2)
    log(json.dumps(result, indent=2))


# As in big-kernel: most failed builds are the network, so a version that
# does not publish is sent again RETRY_AFTER after the last attempt, up to
# MAX_ATTEMPTS. A build still queued or running is never sent again.
MAX_ATTEMPTS = 3
RETRY_AFTER = 30 * 60
# Where build-mesa.yml takes DISPATCH_TOKEN from, the first one set.
TOKEN_SECRETS = "the organization's secret WEBHOOK_TOKEN, or without it the repository's DISPATCH_TOKEN"


def behind(text, published):
    """[(directory, version)] when a package in PUBLISHED is behind the PKGBUILD."""
    expected = package_version(text)
    if any(name not in published or published_key(expected) > published_key(published[name])
           for name in PUBLISHED):
        return [(DIRECTORY, expected)]
    return []


def attempt(state, key):
    """(attempts, last dispatch as epoch seconds, gave_up) recorded for key."""
    entry = state.get(key)
    if entry is None:
        return 0, None, False
    at = calendar.timegm(time.strptime(entry["at"], "%Y-%m-%dT%H:%M:%SZ"))
    return entry.get("attempts", 1), at, entry.get("gave_up", False)


def state_key(directory, version):
    return f"testing/{directory}/{version}"


def pending(builds, state, force=False, now=None):
    """Split the builds behind into (to dispatch, given up)."""
    now = time.time() if now is None else now
    todo, given_up = [], []
    for build in builds:
        attempts, at, _gave_up = attempt(state, state_key(*build))
        if force or attempts == 0:
            todo.append(build)
        elif now - at < RETRY_AFTER:
            continue
        elif attempts < MAX_ATTEMPTS:
            todo.append(build)
        else:
            given_up.append(build)
    return todo, given_up


def payload(directory):
    """The dispatch gitrepo sends for a package, pointed at one directory."""
    return {
        "event_type": directory,
        "client_payload": {
            "branch": "main",
            "branch_type": "testing",
            "build_env": "normal",
            "url": REPOSITORY_URL,
            "tmate": False,
            "pkgbuild_dir": directory,
            "manjaro_branch": "stable",
            "new_branch": "main",
        },
    }


def github(url, token, body=None):
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if body is not None else "GET")
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.status, response.read()


def check_token(token, request=None):
    """Fail clearly when the dispatch token was revoked or has expired.

    Checked on every run, not only when something is to be built: a
    fine-grained token expires, and a new Mesa release is no time to find out.
    """
    request = request or github
    try:
        request(f"https://api.github.com/repos/{WORKFLOW_REPOSITORY}", token)
    except urllib.error.HTTPError as error:
        if error.code == 401:
            raise SystemExit(f"the dispatch token was revoked or has expired: renew {TOKEN_SECRETS}") from error
        raise
    log(f"dispatch token: accepted by GitHub, reaches {WORKFLOW_REPOSITORY}")


def building(token):
    """Packages build-package is building or has queued right now."""
    names = set()
    for status in ("queued", "in_progress", "waiting", "pending"):
        _code, data = github(
            f"https://api.github.com/repos/{WORKFLOW_REPOSITORY}/actions/runs?status={status}&per_page=100",
            token)
        names.update(run.get("display_title", "") for run in json.loads(data).get("workflow_runs", []))
    return names


def read_state(path):
    try:
        with open(path, encoding="utf-8") as source:
            return json.load(source)
    except FileNotFoundError:
        return {}
    except ValueError as error:
        # Only the attempts are lost: refusing would stop every later run too.
        log(f"{path}: damaged, attempts counted from zero ({error})")
        return {}


def save_state(path, state):
    with open(path, "w", encoding="utf-8") as out:
        json.dump(state, out, indent=2, sort_keys=True)


def dispatch_behind(root, state_path, dry_run=False, force=False):
    token = os.environ.get("DISPATCH_TOKEN", "")
    if token:
        check_token(token)
    elif not dry_run:
        raise SystemExit(f"no dispatch token: set {TOKEN_SECRETS}")
    # A build takes hours, longer than RETRY_AFTER: while it runs, it has
    # neither failed nor is it sent again. Asked before the databases, or a build
    # published in between would look neither running nor published.
    active = building(token) if token else set()

    text = read_pkgbuild(root)
    published = testing_versions()
    builds = behind(text, published)
    for name in PUBLISHED:
        log(f"{name}: PKGBUILD {package_version(text)}, testing has {published.get(name, 'nothing')}")

    state = read_state(state_path)
    todo, given_up = pending(builds, state, force)
    newly_given_up = []
    for build in given_up:
        if build[0] in active:
            log(f"{build[0]} {build[1]}: attempt {MAX_ATTEMPTS} of {MAX_ATTEMPTS} is still running")
            continue
        key = state_key(*build)
        log(f"{build[0]} {build[1]}: still not published after {MAX_ATTEMPTS} attempts, given up")
        if not attempt(state, key)[2]:
            newly_given_up.append(build)
            if not dry_run:
                state[key] = dict(state[key], gave_up=True)

    dispatched = 0
    for directory, expected in todo:
        if directory in active:
            log(f"{directory}: a build of it is already queued or running, not dispatched again")
            continue
        body = payload(directory)
        if dry_run:
            log(f"would dispatch {directory} {expected}: {json.dumps(body['client_payload'])}")
            continue
        key = state_key(directory, expected)
        attempts = 1 if force else attempt(state, key)[0] + 1
        status, _data = github(f"https://api.github.com/repos/{WORKFLOW_REPOSITORY}/dispatches", token, body)
        log(f"dispatched {directory} {expected}, attempt {attempts} of {MAX_ATTEMPTS} (HTTP {status})")
        state[key] = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "attempts": attempts}
        dispatched += 1
        save_state(state_path, state)

    if not dry_run:
        save_state(state_path, state)
    log(f"{len(builds)} PKGBUILD behind testing, {dispatched} dispatched")
    if newly_given_up:
        # Fails this run once, so GitHub mails it; later runs only log it.
        names = ", ".join(f"{d} {v}" for d, v in newly_given_up)
        print(f"::error::not published after {MAX_ATTEMPTS} attempts: {names}", flush=True)
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".", help="the mesa-big repository")
    sub = parser.add_subparsers(dest="command", required=True)
    follow_cmd = sub.add_parser("follow", help="move the PKGBUILD to new releases")
    follow_cmd.add_argument("--cache", default="mesa-cache", help="downloaded tarballs")
    follow_cmd.add_argument("--result", default="follow.json", help="what was done, as JSON")
    dispatch_cmd = sub.add_parser("dispatch", help="send what testing lacks to be built")
    dispatch_cmd.add_argument("--state", default="watch-state.json", help="builds already dispatched")
    dispatch_cmd.add_argument("--dry-run", action="store_true", help="report, dispatch nothing")
    dispatch_cmd.add_argument("--force", action="store_true", help="dispatch even what was dispatched before")
    baseline_cmd = sub.add_parser("baseline", help="compare the next release with the one in testing")
    baseline_cmd.add_argument("--result", default="baseline.json", help="what was done, as JSON")
    args = parser.parse_args()

    if args.command == "follow":
        follow(args.root, args.cache, args.result)
        return 0
    if args.command == "baseline":
        update_baseline(args.root, args.result)
        return 0
    return dispatch_behind(args.root, args.state, args.dry_run, args.force)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PkgbuildError as error:
        sys.exit(f"error: {error}")
