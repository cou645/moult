#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright © 2026 Marcos M Contant
"""moult — build an operating system as a stack of content-addressed layers.

Every image is a small TOML file naming layers. Each layer is the *difference*
it makes on top of its parent: a bubblewrap sandbox overlays the parent layers
read-only and catches every write in an "upper" folder, which becomes the
layer. Layers are keyed by a hash of everything that went into them, so
unchanged layers are never rebuilt, siblings build in parallel, and the same
layer files are what the system boots (aufs stack), or one flattened base.

Design and measurements: DESIGN.md. Commands: `moult.py -h`.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VERSION = "0.3"   # 0.3: no host hostname/resolv.conf, empty machine-id (0.2: apt caches)
HERE = Path(__file__).resolve().parent
STORE = Path(os.environ.get("MOULT_STORE", "/var/cache/moult"))
UA = "moult/" + VERSION
_print_lock = threading.Lock()
# One package-manager run per distro cache at a time (apt/pacman lock the shared
# lists and package dirs). Everything else — squashing, app installs, copies —
# still runs in parallel; with a prefetched cache the queued installs are short.
_pkg_locks: dict[str, threading.Lock] = {}


class _PkgLock:
    """Threads of this process *and* other processes (a skin install while an
    image builds) take turns on one distro's shared package cache."""
    def __init__(self, name: str):
        self.t = _pkg_locks.setdefault(name, threading.Lock())
        self.path = STORE / "cache" / name / ".moult-pkg.lock"
    def __enter__(self):
        import fcntl
        self.t.acquire()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log(f"  waiting for another moult/skin process using the {self.path.parent.name} package cache")
            fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self
    def __exit__(self, *exc):
        self.fh.close()
        self.t.release()


def pkg_lock(name: str) -> _PkgLock:
    with _print_lock:
        return _PkgLock(name)


def log(msg: str) -> None:
    with _print_lock:
        print(time.strftime("%H:%M:%S ") + msg, flush=True)


def sh(cmd, logf=None, check=True, **kw) -> subprocess.CompletedProcess:
    """Run a command; output to the layer log (if given)."""
    if logf is not None:
        with open(logf, "a") as fh:
            fh.write("\n$ " + (cmd if isinstance(cmd, str) else shlex.join(map(str, cmd))) + "\n")
            fh.flush()
            r = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, **kw)
    else:
        r = subprocess.run(cmd, **kw)
    if check and r.returncode:
        raise RuntimeError(f"command failed ({r.returncode}): {cmd if isinstance(cmd, str) else shlex.join(map(str, cmd))}"
                           + (f" — see {logf}" if logf else ""))
    return r


def mem_available_mb() -> int:
    for l in Path("/proc/meminfo").read_text().splitlines():
        if l.startswith("MemAvailable:"):
            return int(l.split()[1]) // 1024
    return 0


def wait_for_room(what: str, need_mb: int = 1500) -> None:
    """Admission control: don't start a heavy step while the machine is short
    of memory or already saturated (a kernel build, another squash). Learned the
    hard way: a layer build beside an 8-job kernel compile locked up a 7.6 GB
    machine (2026-11-10). MOULT_NO_WAIT=1 skips the check."""
    if os.environ.get("MOULT_NO_WAIT"):
        return
    ncpu = os.cpu_count() or 4
    said = False
    while True:
        load1 = os.getloadavg()[0]
        mem = mem_available_mb()
        if mem >= need_mb and load1 < ncpu * 1.25:
            if said:
                log(f"  {what}: going ahead (load {load1:.1f}, {mem} MB free)")
            return
        if not said:
            log(f"  {what}: waiting — load {load1:.1f} on {ncpu} CPUs, {mem} MB available (need {need_mb})")
            said = True
        time.sleep(15)


def du_mb(p: Path) -> float:
    r = subprocess.run(["du", "-sb", str(p)], capture_output=True, text=True)
    return int(r.stdout.split()[0]) / 1048576 if r.returncode == 0 and r.stdout else 0.0


# --------------------------------------------------------------------------- distros
# Each distro adapter knows: how to install packages, where its caches live (bound
# in from the shared store so they never end up inside a layer), and how to ask
# its solver what a package set resolves to (for the lock file).

META_NS = "default"   # set per image: package *lists* are per image (apt deletes lists it
                      # doesn't recognise), downloaded *packages* are shared by all.


class Distro:
    name = "generic"
    cache_binds: dict[str, str] = {}        # store subdir -> path inside the root
    meta_subs: tuple = ()                    # subdirs holding repo metadata (per image)
    def env(self) -> dict: return {}
    def install(self, pkgs: list[str], img: dict) -> str: raise NotImplementedError
    def resolve(self, pkgs: list[str], img: dict) -> str | None: return None
    def parse_resolve(self, out: str) -> dict[str, str]: return {}
    def uris(self, pinned: list[str], img: dict) -> str | None: return None
    def parse_uris(self, out: str) -> list[tuple[str, str]]: return []
    def pin(self, name: str, ver: str) -> str: return name
    def clean(self) -> str: return ""


class Debian(Distro):
    name = "debian"
    cache_binds = {"lists": "/var/lib/apt/lists", "debs": "/var/cache/apt/archives"}
    meta_subs = ("lists",)

    def __init__(self, name="debian"):
        self.name = name
    APT = ("apt-get -o APT::Sandbox::User=root -o Dpkg::Use-Pty=0 -o Acquire::Languages=none "
           "-o Dir::Cache::pkgcache= -o Dir::Cache::srcpkgcache= "
           "-o Acquire::Retries=3 -o APT::Keep-Downloaded-Packages=true -o Dpkg::Options::=--force-confold")

    def env(self):
        return {"DEBIAN_FRONTEND": "noninteractive", "DEBCONF_NONINTERACTIVE_SEEN": "true",
                "LC_ALL": "C.UTF-8", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}

    def _prep(self, img):
        a = ""
        stale = "[ -n \"$MOULT_FORCE_UPDATE\" ]"
        for fa in img.get("foreign_arch", []):
            a += f"dpkg --add-architecture {fa}; "
            # lists fetched before this architecture was added don't cover it
            stale += f" || ! ls /var/lib/apt/lists/ | grep -q 'binary-{fa}_Packages'"
        # update only when the shared lists are older than an hour
        return (a + "mkdir -p /var/lib/apt/lists/partial /var/cache/apt/archives/partial; "
                "if [ -z \"$(find /var/lib/apt/lists -maxdepth 1 -name '*Packages*' -mmin -60 | head -1)\" ] "
                f"|| {stale}; then {self.APT} -q update; fi; ")

    def install(self, pkgs, img):
        rec = "" if img.get("recommends") else "--no-install-recommends"
        return self._prep(img) + f"{self.APT} -y -q {rec} --allow-downgrades install " + " ".join(map(shlex.quote, pkgs))

    def resolve(self, pkgs, img):
        rec = "" if img.get("recommends") else "--no-install-recommends"
        return self._prep(img) + f"{self.APT} -s -q {rec} install " + " ".join(map(shlex.quote, pkgs))

    def parse_resolve(self, out):
        got = {}
        for m in re.finditer(r"^Inst (\S+) (?:\[[^\]]*\] )?\((\S+) ", out, re.M):
            got[m.group(1)] = m.group(2)
        return got

    def uris(self, pinned, img):
        rec = "" if img.get("recommends") else "--no-install-recommends"
        return self._prep(img) + f"{self.APT} -qq --print-uris -y {rec} --allow-downgrades install " + " ".join(map(shlex.quote, pinned))

    def parse_uris(self, out):
        res = []
        for m in re.finditer(r"^'([^']+)' (\S+) (\d+) (?:SHA256:)?(\S*)", out, re.M):
            res.append((m.group(1), m.group(2)))
        return res

    def pin(self, name, ver):
        return f"{name}={ver}"

    def clean(self):
        # apt's 2×45 MB index caches (pkgcache.bin, srcpkgcache.bin) leaked into every
        # package layer before 0.2 (~90 MB per layer); maintainer scripts may still
        # call apt without our options, so delete them too.
        # machine-id: installing systemd generates one; an image must ship it empty
        # so every machine makes its own on first boot (one shared ID breaks
        # D-Bus, journald and DHCP identities)
        return ("[ -s /etc/machine-id ] && : > /etc/machine-id; "
                "rm -f /var/cache/apt/*.bin /var/cache/debconf/*-old /var/lib/dpkg/*-old; "
                "rm -rf /var/log/apt/* /var/log/dpkg.log /var/log/alternatives.log")


class Arch(Distro):
    name = "arch"
    cache_binds = {"sync": "/var/lib/pacman/sync", "pkgs": "/var/cache/pacman/pkg"}
    meta_subs = ("sync",)

    def env(self):
        return {"LC_ALL": "C.UTF-8", "PATH": "/usr/sbin:/usr/bin"}

    def _prep(self, img):
        # pacman's own download sandbox and free-space check need things a build
        # sandbox doesn't have; the mirror comes from the image file.
        mirror = img.get("mirror", "https://geo.mirror.pkgbuild.com/$repo/os/$arch")
        repos = img.get("repos", ["core", "extra"]) + (["multilib"] if img.get("multilib") else [])
        conf = "[options]\\nArchitecture = auto\\nSigLevel = Required DatabaseOptional\\nDisableSandbox\\nParallelDownloads = 8\\n"
        for r in repos:
            conf += f"[{r}]\\nServer = {mirror}\\n"
        return (f"printf '{conf}' > /etc/pacman.conf; "
                "[ -d /etc/pacman.d/gnupg ] || { pacman-key --init && pacman-key --populate archlinux; } >/dev/null; "
                "if [ -z \"$(find /var/lib/pacman/sync -name '*.db' -mmin -60 | head -1)\" ]; then pacman -Sy --noconfirm; fi; ")

    def install(self, pkgs, img):
        # Arch has no partial upgrades: installing always means -Syu
        return self._prep(img) + "pacman -Syu --noconfirm --needed " + " ".join(map(shlex.quote, pkgs))

    def resolve(self, pkgs, img):
        return self._prep(img) + "pacman -Sp --print-format '%n %v' --noconfirm " + " ".join(map(shlex.quote, pkgs))

    def parse_resolve(self, out):
        return {a: b for a, b in (l.split() for l in out.splitlines() if re.match(r"^\S+ \S+$", l))}

    def clean(self):
        return "rm -f /var/log/pacman.log"


class Fedora(Distro):
    name = "fedora"
    cache_binds = {"dnf": "/var/cache/libdnf5"}

    def env(self):
        return {"LC_ALL": "C.UTF-8", "PATH": "/usr/sbin:/usr/bin"}

    def install(self, pkgs, img):
        return ("dnf -y -q --setopt=install_weak_deps=False --setopt=keepcache=True install "
                + " ".join(map(shlex.quote, pkgs)))

    def resolve(self, pkgs, img):
        return ("dnf -y -q --setopt=install_weak_deps=False --assumeno install "
                + " ".join(map(shlex.quote, pkgs)) + " || true")

    def parse_resolve(self, out):
        # dnf5 transaction table: " name  arch  version-release  repo  size"
        got = {}
        for m in re.finditer(r"^ (\S+)\s+(x86_64|noarch|i686|aarch64)\s+(\S+)\s+\S+\s+[\d.]+ [KMG]?i?B\s*$", out, re.M):
            got[m.group(1)] = m.group(3)
        return got

    def pin(self, name, ver):
        return f"{name}-{ver}"

    def clean(self):
        return "rm -rf /var/log/dnf5.log* /var/lib/dnf/history*"


DISTROS = {"debian": Debian(), "ubuntu": Debian("ubuntu"), "arch": Arch(), "cachyos": Arch(), "fedora": Fedora()}


# --------------------------------------------------------------------------- sandbox
def sandbox_cmd(lowers: list[Path], upper: Path | None, work: Path | None, script: str,
                distro: Distro, binds: list[tuple[str, str, bool]] = (), env: dict | None = None,
                tmp_overlay: bool = False) -> list[str]:
    """bwrap command running `script` as root in the layered root.

    lowers: bottom first (bwrap: the last --overlay-src is the top layer).
    upper:  where this layer's writes go (None + tmp_overlay -> writes vanish).
    The distro's caches are bound in from the store, so downloads are shared by
    every layer/image and never land in a layer.
    """
    c = ["bwrap", "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
         "--hostname", "moult"]
    for lo in lowers:
        c += ["--overlay-src", str(lo)]
    if tmp_overlay or upper is None:
        c += ["--tmp-overlay", "/"]
    else:
        c += ["--overlay", str(upper), str(work), "/"]
    c += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run",
          "--ro-bind", "/etc/resolv.conf", "/run/moult-resolv.conf"]
    for sub, inside in distro.cache_binds.items():
        d = STORE / "cache" / distro.name / (f"{sub}-{META_NS}" if sub in distro.meta_subs else sub)
        d.mkdir(parents=True, exist_ok=True)
        c += ["--bind", str(d), inside]
    # language caches live under the sandbox's private /tmp (pointed to by env),
    # so they need no mount point in the root (on this machine /root/.cache is a
    # symlink into another mount) and can never end up in a layer
    for sub in ("pip", "npm"):
        d = STORE / "cache" / sub
        d.mkdir(parents=True, exist_ok=True)
        c += ["--bind", str(d), f"/tmp/.moult-cache/{sub}"]
    for src, dst, rw in binds:
        c += ["--bind" if rw else "--ro-bind", src, dst]
    c += ["--clearenv"]
    lang = {"PIP_CACHE_DIR": "/tmp/.moult-cache/pip", "npm_config_cache": "/tmp/.moult-cache/npm"}
    for k, v in {**distro.env(), "HOME": "/root", "TERM": "dumb", **lang, **(env or {})}.items():
        c += ["--setenv", k, v]
    # resolv.conf: point the root at the host's copy without leaving a file behind
    pre = ("cp /etc/resolv.conf /run/moult-resolv.saved 2>/dev/null; had=$?; "
           "if [ -L /etc/resolv.conf ] || [ ! -e /etc/resolv.conf ] || [ -w /etc/resolv.conf ]; then "
           "cp -P /etc/resolv.conf /run/moult-resolv.orig 2>/dev/null; rm -f /etc/resolv.conf; "
           "cat /run/moult-resolv.conf > /etc/resolv.conf; fi; "
           "printf '#!/bin/sh\\nexit 101\\n' > /run/policy-rc.d; chmod +x /run/policy-rc.d; "
           "[ -d /usr/sbin ] && [ ! -e /usr/sbin/policy-rc.d ] && cp /run/policy-rc.d /usr/sbin/policy-rc.d && rmpol=1; ")
    post = ("rc=$?; [ -n \"$rmpol\" ] && rm -f /usr/sbin/policy-rc.d; rm -f /etc/resolv.conf; "
            "if [ -e /run/moult-resolv.orig ] || [ -L /run/moult-resolv.orig ]; then cp -P /run/moult-resolv.orig /etc/resolv.conf; fi; exit $rc")
    c += ["/bin/sh", "-c", pre + "( " + script + " ); " + post]
    return c


# --------------------------------------------------------------------------- OCI seed
class _NoAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Drop the registry token when a blob redirects to a CDN."""
    def redirect_request(self, req, fp, code, msg, hdrs, newurl):
        new = super().redirect_request(req, fp, code, msg, hdrs, newurl)
        if new is not None and urllib.parse.urlparse(newurl).netloc != urllib.parse.urlparse(req.full_url).netloc:
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


_opener = urllib.request.build_opener(_NoAuthRedirect)


def _reg_get(url: str, accept: str, token: list) -> urllib.request.addinfourl:
    for _ in range(2):
        h = {"User-Agent": UA, "Accept": accept}
        if token:
            h["Authorization"] = "Bearer " + token[0]
        try:
            return _opener.open(urllib.request.Request(url, headers=h), timeout=60)
        except urllib.error.HTTPError as e:
            if e.code != 401 or token:
                raise
            auth = e.headers.get("WWW-Authenticate", "")
            p = dict(re.findall(r'(\w+)="([^"]*)"', auth))
            q = urllib.parse.urlencode({k: v for k, v in p.items() if k in ("service", "scope")})
            with _opener.open(urllib.request.Request(p["realm"] + "?" + q, headers={"User-Agent": UA}), timeout=60) as r:
                j = json.load(r)
            token.append(j.get("token") or j.get("access_token"))
    raise RuntimeError("registry auth failed")


def oci_pull(ref: str, dest: Path, logf: Path) -> str:
    """Unpack an official distro image (Docker Hub / quay / any v2 registry) into dest.

    Layers are extracted by GNU tar inside a bubblewrap sandbox whose only
    writable path is dest (downloaded archives are untrusted). Returns the
    image digest so the seed's hash pins exactly what was pulled.
    """
    first, slash, rest = ref.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        reg = first                                  # quay.io/fedora/fedora:43 …
    else:                                            # Docker Hub: archlinux:base, user/repo:tag
        reg, rest = "registry-1.docker.io", ref if slash else "library/" + ref
    repo, _, tag = rest.partition(":")
    tag = tag or "latest"
    base = f"https://{reg}/v2/{repo}"
    token: list = []
    acc = ("application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json,"
           "application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json")
    with _reg_get(f"{base}/manifests/{tag}", acc, token) as r:
        man = json.load(r)
        digest = r.headers.get("Docker-Content-Digest", "")
    if "manifests" in man:
        m = next(x for x in man["manifests"] if x.get("platform", {}).get("architecture") == "amd64"
                 and x.get("platform", {}).get("os") == "linux")
        digest = m["digest"]
        with _reg_get(f"{base}/manifests/{digest}", acc, token) as r:
            man = json.load(r)
    blobs = STORE / "cache" / "oci"
    blobs.mkdir(parents=True, exist_ok=True)
    dest.mkdir(parents=True, exist_ok=True)
    for layer in man["layers"]:
        mt, dg = layer["mediaType"], layer["digest"]
        if "zstd" in mt and not shutil.which("zstd"):
            raise RuntimeError(f"{ref}: layer is zstd-compressed and no zstd tool is installed")
        bf = blobs / dg.replace(":", "-")
        if not bf.exists():
            log(f"  pull {ref} {dg[:19]} ({layer.get('size', 0) // 1048576} MB)")
            tmpf = bf.with_suffix(".part")
            with _reg_get(f"{base}/blobs/{dg}", "*/*", token) as r, open(tmpf, "wb") as fh:
                h = hashlib.sha256()
                while chunk := r.read(1 << 20):
                    h.update(chunk)
                    fh.write(chunk)
            if "sha256:" + h.hexdigest() != dg:
                tmpf.unlink()
                raise RuntimeError(f"{ref}: blob {dg} failed its checksum")
            tmpf.rename(bf)
        # whiteouts in this layer: delete what they hide before unpacking it
        names = subprocess.run(["tar", "-tf", str(bf)], capture_output=True, text=True, check=True).stdout.splitlines()
        for n in names:
            n = n.lstrip("./")
            d, b = os.path.split(n)
            if b == ".wh..wh..opq":
                target = dest / d
                if target.is_dir() and not target.is_symlink():
                    for ch in target.iterdir():
                        shutil.rmtree(ch) if ch.is_dir() and not ch.is_symlink() else ch.unlink()
            elif b.startswith(".wh."):
                target = dest / d / b[4:]
                if target.is_symlink() or target.is_file():
                    target.unlink()
                elif target.is_dir():
                    shutil.rmtree(target)
        comp = ["--zstd"] if "zstd" in mt else (["-z"] if "gzip" in mt else [])
        sh(["bwrap", "--ro-bind", "/", "/", "--tmpfs", "/run", "--bind", str(dest), "/run/target",
            "--ro-bind", str(bf), "/run/blob", "--dev", "/dev", "--proc", "/proc", "--die-with-parent",
            "tar", "-x", *comp, "-p", "--numeric-owner", "--same-owner", "-C", "/run/target", "-f", "/run/blob", "--exclude=.wh.*", "--exclude=*/.wh.*"], logf)
    return digest


# --------------------------------------------------------------------------- images
class Image:
    def __init__(self, path: Path):
        self.path = path.resolve()
        with open(self.path, "rb") as fh:
            raw = tomllib.load(fh)
        self.raw = raw
        self.img = raw.get("image", {})
        self.name = self.img.get("name", self.path.stem)
        self.distro = DISTROS[self.img.get("distro", "debian")]
        self.layers: dict[str, dict] = raw.get("layer", {})
        for n, L in self.layers.items():
            p = L.get("parent")
            if p and p not in self.layers:
                raise SystemExit(f"{self.path.name}: layer {n}: unknown parent {p}")
            if not p and "seed" not in L:
                raise SystemExit(f"{self.path.name}: layer {n} needs a parent or a seed")
        self.lock_path = self.path.with_suffix(".lock.json")
        self.lock = json.loads(self.lock_path.read_text()) if self.lock_path.exists() else {}

    def chain(self, n: str) -> list[str]:
        """Ancestors of layer n, bottom first, n last."""
        out = []
        while n:
            out.append(n)
            n = self.layers[n].get("parent")
        return out[::-1]

    def order(self) -> list[str]:
        done, out = set(), []
        def visit(n):
            if n in done:
                return
            p = self.layers[n].get("parent")
            if p:
                visit(p)
            done.add(n)
            out.append(n)
        for n in self.layers:
            visit(n)
        return out


def tree_fingerprint(p: Path) -> str:
    """Fast fingerprint of a source folder (paths, sizes, mtimes; git HEAD if any)."""
    h = hashlib.sha256()
    skip = {".git", "__pycache__", "build", "dist", ".dart_tool", "node_modules"}
    for root, dirs, files in os.walk(p):
        dirs[:] = sorted(d for d in dirs if d not in skip)
        for f in sorted(files):
            fp = Path(root) / f
            try:
                st = fp.lstat()
            except OSError:
                continue
            h.update(f"{fp.relative_to(p)}\0{st.st_size}\0{int(st.st_mtime)}\n".encode())
    return h.hexdigest()


def layer_packages(im: Image, n: str) -> list[str]:
    """`packages` plus the names in `packages_file` (relative to the image file):
    one package per line, first word only (so a "name<tab>version" list works
    too), # starts a comment."""
    L = im.layers[n]
    pk = list(L.get("packages", []))
    f = L.get("packages_file")
    if f:
        for line in (im.path.parent / f).read_text().splitlines():
            w = line.split("#", 1)[0].split()
            if w and w[0] not in pk:
                pk.append(w[0])
    return pk


def layer_hash(im: Image, n: str, memo: dict) -> str:
    if n in memo:
        return memo[n]
    L = im.layers[n]
    parent = L.get("parent")
    files = {}
    for dst, src in L.get("files", {}).items():
        sp = (im.path.parent / src).resolve()
        files[dst] = tree_fingerprint(sp) if sp.is_dir() else hashlib.sha256(sp.read_bytes()).hexdigest()
    apps = {a: tree_fingerprint(Path(a)) for a in L.get("apps", [])}
    builds = {b["name"]: build_hash(im, b, memo) for b in layer_builds(L)}
    key = {
        "moult": VERSION,
        "distro": im.distro.name,
        "image": {k: im.img.get(k) for k in ("suite", "mirror", "components", "arch", "foreign_arch",
                                              "recommends", "repos", "multilib")},
        "layer": {k: v for k, v in L.items() if k not in ("compress", "comment")},
        "parent": layer_hash(im, parent, memo) if parent else None,
        "lock": im.lock.get(n),
        "files": files,
        "apps": apps,
    }
    if builds:                     # only present on build layers: other hashes unchanged
        key["builds"] = builds
    if "seed" in L and im.img.get("hostname"):   # written into the seed; only when set,
        key["hostname"] = im.img["hostname"]      # so images without it keep their hashes
    if L.get("packages_file"):     # the list's contents, not just its name
        key["packages_list"] = layer_packages(im, n)
    memo[n] = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
    return memo[n]


# --------------------------------------------------------------------------- source builds
# Our own programs (OBTT, mango, yay, xournalpp, ffmpeg 9, CMC's cmc-cast…) are
# compiled in a throw-away sandbox stacked on a build-environment layer (devx) plus
# their -dev packages; only what `make install DESTDIR=$DESTDIR` writes is kept.
# That output is cached under its own hash (source, script, build env), so a layer
# that only changes runtime packages never recompiles, and an unchanged program is
# never compiled twice. The compiler, headers and sources never reach the image.
#
#   [[layer.NAME.build]]
#   name = "yay"                       # cache key / log name
#   on = "devx"                        # layer whose chain is the build environment
#   packages = ["libgtk-3-dev", …]     # extra build deps (throw-away, from the shared cache)
#   source = "/aufs/devbase/yay-master"  # folder (copied to /build) or archive (bound at /src)
#   exclude = ["target"]               # extra names left out of the copy
#   script = "./configure --prefix=/usr/local && make -j$JOBS && make install DESTDIR=$DESTDIR"

_BUILD_SKIP = {".git", "build", "builddir", "target", "node_modules", "__pycache__", ".cache"}


def layer_builds(L: dict) -> list[dict]:
    b = L.get("build", [])
    return [b] if isinstance(b, dict) else b


def build_hash(im: Image, b: dict, memo: dict) -> str:
    src = Path(b["source"])
    skip = (_BUILD_SKIP - set(b.get("keep", []))) | set(b.get("exclude", []))
    if src.is_dir():
        h = hashlib.sha256()
        for root, dirs, files in os.walk(src):
            dirs[:] = sorted(d for d in dirs if d not in skip)
            for f in sorted(files):
                if f in skip:
                    continue
                fp = Path(root) / f
                try:
                    st = fp.lstat()
                except OSError:
                    continue
                h.update(f"{fp.relative_to(src)}\0{st.st_size}\0{int(st.st_mtime)}\n".encode())
        fpr = h.hexdigest()
    else:
        fpr = hashlib.sha256(src.read_bytes()).hexdigest()
    key = {"moult": VERSION, "build": b, "src": fpr, "env": layer_hash(im, b.get("on", "devx"), memo)}
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()


def run_build(im: Image, b: dict, memo: dict) -> Path:
    """Compile one program; returns the folder holding its installed files."""
    bh = build_hash(im, b, memo)
    bd = STORE / "builds" / f"{b['name']}-{bh[:16]}"
    dest, logf = bd / "dest", bd / "build.log"
    if (bd / "ok").exists():
        log(f"  build {b['name']}: cached ({bh[:12]})")
        return dest
    if bd.exists():
        shutil.rmtree(bd)
    work = _mk(bd / "work")
    dest.mkdir(parents=True)
    on = b.get("on", "devx")
    lowers = [ldir(layer_hash(im, a, memo)) / "tree" for a in im.chain(on)]
    src = Path(b["source"])
    wd = b.get("workdir", "/build")      # some trees have their own absolute path baked in
    binds = [(str(work), wd, True), (str(dest), "/dest", True)]
    if src.is_dir():
        skip = (_BUILD_SKIP - set(b.get("keep", []))) | set(b.get("exclude", []))
        shutil.copytree(src, work, symlinks=True, dirs_exist_ok=True,
                        ignore=lambda d, names: [x for x in names if x in skip])
    else:
        binds.append((str(src), "/src/" + src.name, False))
    deps = ""
    if b.get("packages"):
        # download under the shared package lock (short), then install inside the
        # long compile run without taking the cache lock (it only reads the cache)
        inst = im.distro.install(b["packages"], layer_cfg(im, on))
        with pkg_lock(im.distro.name):
            sh(sandbox_cmd(lowers, None, None, inst.replace(" install ", " --download-only install ", 1),
                           im.distro, tmp_overlay=True), logf if logf.parent.exists() else None)
        deps = inst.replace("apt-get ", "apt-get -o Debug::NoLocking=true ", 1) + " && "
    wait_for_room(f"build {b['name']}", 1400)
    # 7.6 GB machine: at most -j6, and ~700 MB of free memory per compile job
    # (C++ units like xournalpp's take 500-900 MB each; a desktop is running beside us)
    jobs = str(max(1, min(6, (os.cpu_count() or 4) - 2, mem_available_mb() // 700)))
    env = {"DESTDIR": "/dest", "JOBS": jobs, "CARGO_HOME": "/tmp/.moult-cache/cargo",
           "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", **b.get("env", {})}
    cdir = _mk(STORE / "cache" / "cargo")
    binds.append((str(cdir), "/tmp/.moult-cache/cargo", True))
    script = deps + f"cd {shlex.quote(wd)} && " + b["script"]
    log(f"  build {b['name']}: compiling with -j{jobs} ({bh[:12]}) — log {logf}")
    t0 = time.time()
    cmd = sandbox_cmd(lowers, None, None, script, im.distro, binds, env, tmp_overlay=True)
    sh(cmd, logf)
    shutil.rmtree(work, ignore_errors=True)
    n_files = sum(len(f) for _, _, f in os.walk(dest))
    if not n_files:
        raise RuntimeError(f"build {b['name']}: installed nothing into $DESTDIR")
    (bd / "ok").write_text(json.dumps({"hash": bh, "seconds": round(time.time() - t0, 1),
                                        "files": n_files, "mb": round(du_mb(dest), 1)}))
    log(f"  build {b['name']}: done in {time.time() - t0:.0f}s, {n_files} files")
    return dest


def layer_cfg(im: Image, n: str) -> dict:
    """Image settings with per-layer overrides; foreign architectures add up
    along the chain (a multilib layer's children stay multilib)."""
    cfg = dict(im.img)
    fa = list(cfg.get("foreign_arch", []))
    for a in im.chain(n):
        L = im.layers[a]
        fa += [x for x in L.get("foreign_arch", []) if x not in fa]
        if "recommends" in L and a == n:
            cfg["recommends"] = L["recommends"]
    cfg["foreign_arch"] = fa
    return cfg


def ldir(h: str) -> Path:
    return STORE / "layers" / h


# --------------------------------------------------------------------------- building
def build_seed(im: Image, n: str, tree: Path, logf: Path) -> dict:
    L = im.layers[n]
    kind, _, arg = L["seed"].partition(":")
    meta = {}
    if kind == "debootstrap":
        variant = arg or "minbase"
        comps = ",".join(im.img.get("components", ["main"]))
        inc = ",".join(L.get("include", []))
        cmd = ["debootstrap", f"--variant={variant}", f"--components={comps}", "--cache-dir="
               + str(_mk(STORE / "cache" / im.distro.name / "debootstrap"))]
        if inc:
            cmd.append(f"--include={inc}")
        if L.get("exclude"):
            cmd.append("--exclude=" + ",".join(L["exclude"]))
        cmd += [im.img.get("suite", "trixie"), str(tree), im.img.get("mirror", "http://deb.debian.org/debian")]
        # debootstrap mounts /proc etc. inside the target: give it a private mount
        # namespace so nothing can leak onto the host if it dies half-way.
        sh(["unshare", "-m", "--propagation", "private", *cmd], logf)
        _write_apt_sources(im, tree)
        # debootstrap copies the *build host's* hostname and resolver into the
        # target (seen 10 Nov: images said "legitimate" and used this laptop's DNS)
        host = im.img.get("hostname", "chameleon")
        (tree / "etc/hostname").write_text(host + "\n")
        (tree / "etc/hosts").write_text(f"127.0.0.1\tlocalhost\n127.0.1.1\t{host}\n"
                                        "::1\tlocalhost ip6-localhost ip6-loopback\n"
                                        "ff02::1\tip6-allnodes\nff02::2\tip6-allrouters\n")
        rc = tree / "etc/resolv.conf"
        if rc.exists() or rc.is_symlink():
            rc.unlink()
    elif kind == "oci":
        meta["digest"] = oci_pull(arg, tree, logf)
    else:
        raise RuntimeError(f"unknown seed {L['seed']}")
    # caches never belong to a layer: the store binds them in at build time
    for sub, inside in im.distro.cache_binds.items():
        p = tree / inside.lstrip("/")
        if p.is_dir():
            for ch in p.iterdir():
                if ch.name in ("lock", "partial"):
                    continue
                shutil.rmtree(ch) if ch.is_dir() and not ch.is_symlink() else ch.unlink()
    return meta


def _scratch(prefix: str) -> Path:
    """A temp folder under STORE/tmp that is removed when moult exits."""
    import atexit, tempfile
    d = Path(tempfile.mkdtemp(prefix=prefix, dir=_mk(STORE / "tmp")))
    atexit.register(shutil.rmtree, d, True)
    return d


def _mk(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    return p


def _write_apt_sources(im: Image, tree: Path) -> None:
    suite = im.img.get("suite", "trixie")
    mirror = im.img.get("mirror", "http://deb.debian.org/debian")
    comps = " ".join(im.img.get("components", ["main"]))
    lines = [f"deb {mirror} {suite} {comps}"]
    if im.img.get("distro", "debian") == "debian" and suite not in ("sid", "unstable"):
        lines += [f"deb {mirror} {suite}-updates {comps}",
                  f"deb http://security.debian.org/debian-security {suite}-security {comps}"]
    elif im.img.get("distro") == "ubuntu":
        lines += [f"deb {mirror} {suite}-updates {comps}", f"deb {mirror} {suite}-security {comps}"]
    (tree / "etc/apt/sources.list").write_text("\n".join(lines) + "\n")


def build_layer(im: Image, n: str, memo: dict, jobs_squash: int, force: bool = False) -> dict:
    h = layer_hash(im, n, memo)
    d = ldir(h)
    meta_f = d / "meta.json"
    if meta_f.exists() and not force:
        m = json.loads(meta_f.read_text())
        m["status"] = "cached"
        return m
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    tree, work, logf = d / "tree", d / "work", d / "build.log"
    t0 = time.time()
    L = im.layers[n]
    meta = {"layer": n, "image": im.name, "hash": h, "parent": None, "built": time.strftime("%F %T")}
    wait_for_room(f"[{n}]")
    log(f"[{n}] building ({h[:12]})")
    try:
        if "seed" in L:
            tree.mkdir()
            meta.update(build_seed(im, n, tree, logf))
            # a seed may also carry packages/run on top: do it in the same tree
            lowers, upper = [], None
        else:
            meta["parent"] = layer_hash(im, L["parent"], memo)
            lowers = [ldir(layer_hash(im, a, memo)) / "tree" for a in im.chain(n)[:-1]]
            tree.mkdir()
            work.mkdir()
        steps = []
        cfg = layer_cfg(im, n)
        pk = layer_packages(im, n)
        if pk:
            locked = im.lock.get(n, {}).get("pkgs")
            want = [im.distro.pin(p, v) for p, v in sorted(locked.items())] if locked else pk
            steps.append(im.distro.install(want, cfg))
        if L.get("files"):
            pass  # copied below (host side), before apps/run
        for cmd in ([L["run"]] if isinstance(L.get("run"), str) else L.get("run", [])):
            steps.append(cmd)
        c = im.distro.clean()

        def run(script: str, binds=()):
            if "seed" in L:   # seed: write straight into the tree (no overlay)
                cmd = sandbox_cmd([], None, None, script, im.distro, binds)
                i = cmd.index("--tmp-overlay")
                cmd[i:i + 2] = ["--bind", str(tree), "/"]
            else:
                cmd = sandbox_cmd(lowers, tree, work, script, im.distro, binds)
            sh(cmd, logf)
            # mount points bubblewrap had to create for the shared caches
            (tree / "src/constraints.txt").unlink(missing_ok=True)
            for rel in ("root/.cache/pip", "root/.npm", "root/.cache", "src/app", "src/installer", "src"):
                try:
                    (tree / rel).rmdir()
                except OSError:
                    pass

        if L.get("files"):           # first: repos, keys, config the packages should see
            _copy_files(im, L["files"], tree)
        if pk:
            with pkg_lock(im.distro.name):
                run(steps.pop(0))
        for b in layer_builds(L):    # compiled programs: their installed files only
            out = run_build(im, b, memo)
            shutil.copytree(out, tree, symlinks=True, dirs_exist_ok=True)
            meta.setdefault("builds", {})[b["name"]] = json.loads(
                (out.parent / "ok").read_text())
        if L.get("apps"):
            cons = app_constraints([Path(a) for a in L["apps"]], d / "stage")
            meta["pins"] = cons[1]
        for app in L.get("apps", []):
            staged = stage_app(Path(app), d / "stage", logf)
            run(_app_install_script(app), [(str(staged), "/src/app", False),
                                            (str(Path("/aufs/devbase/chameleon-installer")), "/src/installer", False),
                                            (str(cons[0]), "/src/constraints.txt", False)])
            shutil.rmtree(staged, ignore_errors=True)
        for s in steps:
            run(s)
        if c:
            run(c)
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)
        tests = [L["test"]] if isinstance(L.get("test"), str) else L.get("test", [])
        if tests:                    # smoke tests on the finished stack; writes vanish
            for t in tests:
                sh(sandbox_cmd(lowers + [tree], None, None, t, im.distro, tmp_overlay=True,
                               env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}), logf)
            meta["tests"] = len(tests)
            log(f"[{n}] {len(tests)} smoke test(s) passed")
        split = L.get("split")
        if split:
            meta["split"] = _split(tree, d / "split-tree", split)
        meta["tree_mb"] = round(du_mb(tree), 1)
        meta["sfs"] = squash(tree, d / "layer.sfs", L.get("compress", im.img.get("compress", "zstd")),
                             im.img.get("output", "aufs"), logf, jobs_squash)
        if split:
            meta["split_sfs"] = squash(d / "split-tree", d / "split.sfs", "xz", im.img.get("output", "aufs"),
                                       logf, jobs_squash)
        meta["seconds"] = round(time.time() - t0, 1)
        meta["status"] = "built"
        meta_f.write_text(json.dumps(meta, indent=1))
        log(f"[{n}] done in {meta['seconds']}s: tree {meta['tree_mb']} MB → sfs {meta['sfs']['mb']} MB")
        return meta
    except Exception:
        log(f"[{n}] FAILED — log: {logf}")
        raise


def _copy_files(im: Image, files: dict, tree: Path) -> None:
    for dst, src in files.items():
        sp = (im.path.parent / src).resolve()
        tp = tree / dst.lstrip("/")
        tp.parent.mkdir(parents=True, exist_ok=True)
        if sp.is_dir():
            shutil.copytree(sp, tp, symlinks=True, dirs_exist_ok=True)
        else:
            shutil.copy2(sp, tp)


import fnmatch

# Never let an app layer carry secrets, personal data or junk into an image,
# whatever its manifest says (names only are checked; contents are never read).
_JUNK = {".git", "__pycache__", "build", "dist", ".dart_tool", "node_modules", ".venv", "venv",
         ".mypy_cache", ".pytest_cache", ".ruff_cache", "graphify-out", ".idea", ".vscode"}
_JUNK_GLOBS = ["*.bak", "*.bak-*", "*.bak.*", "*-bakup", "*.orig", "*.rej", "*.log", "*.pyc", "*.sfs",
               "*.appimage", "*.apk", "*.aab", "*.tar.gz", "*.tar.xz", "*.pre-*"]
_SECRET_GLOBS = ["*.env", ".env", ".env.*", "api_keys*", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks",
                 "*.keystore", "keystore.json", "id_rsa*", "id_ed25519*", "id_ecdsa*", ".netrc", "*.kdbx",
                 "*.db", "*.sqlite", "*.sqlite3", "*.db-journal", "*.db-wal", "*.db-shm"]
_SECRET_WORDS = ["secret", "token", "credential", "password", "passwd"]
_CODE_EXT = {".py", ".dart", ".js", ".ts", ".md", ".html", ".css", ".sh", ".qml", ".ui", ".svg", ".png"}


def stage_app(src: Path, stage_root: Path, logf: Path) -> Path:
    """Copy an app folder through the filter above (+ its manifest's "exclude")
    into a staging folder that the sandbox sees read-only."""
    man = json.loads((src / "chameleon-app.json").read_text())
    excluded = {(src / x).resolve() for x in man.get("exclude", [])}
    dropped: list[str] = []
    def ignore(d, names):
        out = []
        for n in names:
            p = Path(d) / n
            low = n.lower()
            secretish = (any(fnmatch.fnmatch(low, g) for g in _SECRET_GLOBS)
                         or (p.suffix.lower() not in _CODE_EXT and any(w in low for w in _SECRET_WORDS)))
            rust_build = n == "target" and (Path(d) / "Cargo.toml").exists()
            if (n in _JUNK or rust_build or p.resolve() in excluded or secretish
                    or any(fnmatch.fnmatch(low, g) for g in _JUNK_GLOBS)):
                out.append(n)
                if secretish:
                    dropped.append(str(p.relative_to(src)))
        return out
    dst = stage_root / man["id"]
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst, symlinks=False, ignore=ignore, ignore_dangling_symlinks=True)
    with open(logf, "a") as fh:
        fh.write(f"\nstaged {src} → {dst}: left out as possible secrets/data: {', '.join(sorted(dropped)) or 'none'}\n")
    return dst


def app_constraints(apps: list[Path], stage_root: Path) -> tuple[Path, int]:
    """Exact pins (name==version) from every app's requirement files, as one pip
    constraints file. Apps share one venv: without this, one app's
    `pip install --upgrade` (e.g. numpy>=1.24) silently replaces another app's
    tested pin (numpy==2.5.2) — seen on the first chameleon-trixie build.
    Two different pins for one package is an error, not a coin toss."""
    pins: dict[str, tuple[str, str]] = {}
    for a in apps:
        man = json.loads((a / "chameleon-app.json").read_text())
        files = man.get("python", {}).get("requirements", [])
        lines = [l for f in files if (a / f).is_file() for l in (a / f).read_text().splitlines()]
        lines += [p for e in man.get("entries", []) for p in e.get("pip", [])]
        for l in lines:
            m = re.match(r"^\s*([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?\s*==\s*([^\s;#]+)", l)
            if not m:
                continue
            name = re.sub(r"[-_.]+", "-", m.group(1)).lower()
            if name in pins and pins[name][0] != m.group(2):
                raise RuntimeError(f"pin conflict: {name}=={pins[name][0]} ({pins[name][1]}) vs "
                                   f"=={m.group(2)} ({a.name}) — the apps share one venv; align them")
            pins[name] = (m.group(2), a.name)
    stage_root.mkdir(parents=True, exist_ok=True)
    f = stage_root / "constraints.txt"
    f.write_text("".join(f"{n}=={v}\n" for n, (v, _) in sorted(pins.items())))
    return f, len(pins)


def _app_install_script(app: str) -> str:
    # The app's own manifest (chameleon-app.json) drives the install, through the
    # one installer every Chameleon app already uses. System-wide prefix, shared venv.
    return ("cp -a /src/app /tmp/app; export PIP_CONSTRAINT=/src/constraints.txt; "
            "V=; [ -x /opt/chameleon/venv/bin/python ] && V='--venv /opt/chameleon/venv'; "
            "python3 /src/installer/chameleon-install install /tmp/app -y --prefix /opt/chameleon $V "
            "--bin-dir /usr/local/bin --apps-dir /usr/share/applications --system-units-dir /etc/systemd/system")


DEFAULT_SPLIT = ["usr/share/doc", "usr/share/man", "usr/share/info", "usr/share/gtk-doc", "usr/share/help",
                 "usr/share/lintian", "usr/share/locale"]


def _split(tree: Path, out: Path, spec) -> dict:
    """Move rarely needed files (docs, man pages, translations) into a companion layer.

    Nothing is deleted: the companion is a normal layer that can be stacked on
    top (or loaded on demand). Locale: keeps en* in the main layer.
    """
    paths = DEFAULT_SPLIT if spec is True else spec
    moved = 0
    for p in paths:
        src = tree / p
        if not src.is_dir():
            continue
        for ch in list(src.iterdir()):
            if p == "usr/share/locale" and (ch.name.startswith("en") or ch.name == "locale.alias"):
                continue
            dst = out / p / ch.name
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(ch, dst)
            moved += 1
    # copyright files stay with their package (licence requirement)
    doc = out / "usr/share/doc"
    if doc.is_dir():
        for cp in doc.glob("*/copyright"):
            keep = tree / "usr/share/doc" / cp.parent.name / "copyright"
            keep.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cp, keep)
    out.mkdir(parents=True, exist_ok=True)
    return {"entries": moved, "mb": round(du_mb(out), 1)}


COMP = {
    "zstd": ["-comp", "zstd", "-Xcompression-level", "19"],
    "xz": ["-comp", "xz", "-Xbcj", "x86"],
    "lz4": ["-comp", "lz4", "-Xhc"],
    "gzip": ["-comp", "gzip"],
}


def squash(tree: Path, out: Path, comp: str, fmt: str, logf: Path, procs: int) -> dict:
    """Pack a layer. fmt=aufs turns overlay whiteouts into aufs .wh. files on the
    fly (pseudo files + excludes), so the tree itself stays usable as an overlay
    lower for child layers."""
    # mksquashfs is capped at -mem 512M (+ cgroup limits); 2000 MB never came free
    # beside a normal desktop (22 Nov: 1.4-1.8 GB available), so builds stalled forever
    wait_for_room(f"squash {out.parent.name[:12]}", 1500)
    t0 = time.time()
    extra: list[str] = []
    if fmt == "aufs":
        pseudo, excl = [], []
        for root, dirs, files in os.walk(tree):
            rp = Path(root)
            for name in files + dirs:
                p = rp / name
                try:
                    st = p.lstat()
                except OSError:
                    continue
                rel = p.relative_to(tree)
                if (st.st_mode & 0o170000) == 0o020000 and st.st_rdev == 0:      # overlay whiteout
                    excl.append(str(rel))
                    wh = rel.parent / (".wh." + name)
                    pseudo.append(f'"{wh}" f 444 0 0 true')
            try:
                if os.getxattr(root, "trusted.overlay.opaque") == b"y":
                    rel = rp.relative_to(tree)
                    pseudo.append(f'"{rel / ".wh..wh..opq"}" f 444 0 0 true')
            except OSError:
                pass
        if excl:
            ef = out.with_suffix(".exclude")
            ef.write_text("\n".join(excl) + "\n")
            extra += ["-ef", str(ef)]
        if pseudo:
            pf = out.with_suffix(".pseudo")
            pf.write_text("\n".join(pseudo) + "\n")
            extra += ["-pf", str(pf)]
    extra += ["-xattrs-exclude", r"^trusted\.overlay\."]
    sh(["mksquashfs", str(tree), str(out), *COMP[comp], "-b", "1M", "-noappend", "-quiet", "-no-progress",
        "-processors", str(procs), "-mem", "512M", *extra], logf)
    return {"path": str(out), "mb": round(out.stat().st_size / 1048576, 1), "comp": comp,
            "seconds": round(time.time() - t0, 1)}


# --------------------------------------------------------------------------- lock + prefetch
def cmd_lock(im: Image, args) -> None:
    """Resolve every layer's packages to exact versions, all layers in parallel.

    A layer's own set = solve(ancestors' packages + its own) minus
    solve(ancestors' packages), all simulated on top of the seed only — so no
    intermediate layer has to be built before the whole image is locked.
    """
    memo: dict = {}
    seeds = [n for n in im.order() if "seed" in im.layers[n]]
    for s in seeds:
        build_layer(im, s, memo, os.cpu_count() or 4)
    import tempfile
    def files_overlay(names: list[str]) -> Path | None:
        """The copied files (repos, keys) of these layers, as one extra lower."""
        fl = [im.layers[a]["files"] for a in names if im.layers[a].get("files")]
        if not fl:
            return None
        d = _scratch("lockfiles-")
        for f in fl:
            _copy_files(im, f, d)
        return d
    def solve(n_seed: str, pkgs: list[str], cfg: dict, chain: list[str] = ()) -> dict:
        if not pkgs:
            return {}
        tree = ldir(layer_hash(im, n_seed, memo)) / "tree"
        lowers = [tree]
        extra = files_overlay(list(chain))
        if extra:
            lowers.append(extra)
        out = subprocess.run(sandbox_cmd(lowers, None, None, im.distro.resolve(pkgs, cfg), im.distro,
                                         tmp_overlay=True), capture_output=True, text=True)
        if out.returncode:
            raise RuntimeError(f"solver failed for {pkgs[:5]}…:\n{out.stdout[-2000:]}{out.stderr[-2000:]}")
        return im.distro.parse_resolve(out.stdout)
    # refresh repo metadata once (with every layer's repo files), so the
    # parallel solves below only read it
    all_files = [a for a in im.order() if im.layers[a].get("files")]
    first = next((n for n in im.order() if layer_packages(im, n) and "seed" not in im.layers[n]), None)
    if first:
        # every foreign architecture of the image, or the parallel solves of a
        # multilib layer each find i386 missing and race to update the lists
        cfg0 = layer_cfg(im, first)
        cfg0["foreign_arch"] = sorted({x for n in im.layers for x in layer_cfg(im, n).get("foreign_arch", [])})
        solve(seeds[0], ["base-files"] if isinstance(im.distro, Debian) else [], cfg0, all_files)
    # named layers: re-solve only those and keep every other layer's pins, so
    # adding one package doesn't drag the whole image onto newer versions
    only = set(getattr(args, "layers", None) or [])
    bad = only - set(im.layers)
    if bad:
        raise SystemExit(f"no such layer(s): {', '.join(sorted(bad))}")
    jobs = {}
    with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        for n in im.order():
            if "seed" in im.layers[n] or not layer_packages(im, n):
                continue
            if only and n not in only:
                continue
            ch = im.chain(n)
            seed = ch[0]
            below = [p for a in ch[1:-1] for p in layer_packages(im, a)]
            own = layer_packages(im, n)
            cfg = layer_cfg(im, n)
            jobs[n] = (ex.submit(solve, seed, below, cfg, ch[1:-1]), ex.submit(solve, seed, below + own, cfg, ch[1:]))
    lock = {k: v for k, v in im.lock.items() if k in im.layers} if only else {}
    for n, (fb, fa) in jobs.items():
        b, a = fb.result(), fa.result()
        lock[n] = {"pkgs": {p: v for p, v in sorted(a.items()) if b.get(p) != v}}
        log(f"[{n}] {len(lock[n]['pkgs'])} packages")
    im.lock_path.write_text(json.dumps(lock, indent=1, sort_keys=True) + "\n")
    log(f"wrote {im.lock_path}")


def prefetch(im: Image, memo: dict, jobs: int = 8) -> None:
    """Download every locked package of every layer at once, in parallel, into
    the shared cache — before any layer starts installing."""
    if not im.lock:
        return
    seeds = [n for n in im.order() if "seed" in im.layers[n]]
    if not seeds or not isinstance(im.distro, Debian):
        return
    tree = ldir(layer_hash(im, seeds[0], memo)) / "tree"
    if not tree.exists():
        return
    import tempfile
    lowers = [tree]
    fl = [im.layers[a]["files"] for a in im.order() if im.layers[a].get("files")]
    if fl:
        extra = _scratch("prefetch-")
        for f in fl:
            _copy_files(im, f, extra)
        lowers.append(extra)
    cfg = dict(im.img)
    cfg["foreign_arch"] = sorted({x for n in im.layers for x in layer_cfg(im, n).get("foreign_arch", [])})
    allp = sorted({im.distro.pin(p, v) for L in im.lock.values() for p, v in L["pkgs"].items()})
    # --print-uris for everything at once would ask apt to co-install every layer
    # (siblings may conflict), so ask per layer and merge.
    todo, failed = [], []
    for n, L in im.lock.items():
        pins = [im.distro.pin(p, v) for p, v in sorted(L["pkgs"].items())]
        out = subprocess.run(sandbox_cmd(lowers, None, None, im.distro.uris(pins, cfg), im.distro, tmp_overlay=True),
                             capture_output=True, text=True)
        got = im.distro.parse_uris(out.stdout)
        if out.returncode:                # empty output = everything already cached
            failed.append(n)
        todo += got
    if failed:
        log(f"prefetch: apt could not list downloads for {', '.join(failed)} — those layers download as they install")
    cache = STORE / "cache" / im.distro.name / "debs"
    todo = [(u, f) for u, f in dict.fromkeys(todo) if not (cache / f).exists()]
    if not todo:
        return
    log(f"prefetch: {len(todo)} packages, {jobs} at a time")
    def get(uf):
        u, f = uf
        tmp = cache / (f + ".part")
        for attempt in range(3):
            try:
                with _opener.open(urllib.request.Request(u, headers={"User-Agent": UA}), timeout=120) as r, open(tmp, "wb") as fh:
                    shutil.copyfileobj(r, fh, 1 << 20)
                tmp.rename(cache / f)
                return
            except Exception:
                time.sleep(1 + attempt)
        tmp.unlink(missing_ok=True)       # apt will fetch it itself
    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=jobs) as ex:
        list(ex.map(get, todo))
    log(f"prefetch done in {time.time() - t0:.0f}s")


# --------------------------------------------------------------------------- commands
def cmd_plan(im: Image, args) -> None:
    memo: dict = {}
    print(f"image {im.name}  distro {im.distro.name}  store {STORE}")
    depth = {}
    for n in im.order():
        p = im.layers[n].get("parent")
        depth[n] = depth[p] + 1 if p else 0
    for n in im.order():
        h = layer_hash(im, n, memo)
        st = "cached" if (ldir(h) / "meta.json").exists() else "to build"
        L = im.layers[n]
        what = L.get("seed") or f"{len(layer_packages(im, n))} pkgs" + (f", {len(L['apps'])} apps" if L.get("apps") else "")
        print(f"  {'  ' * depth[n]}{n:<{max(1, 22 - 2 * depth[n])}} {h[:12]}  {st:<8}  {what}")
    waves: dict[int, list] = {}
    for n, dpt in depth.items():
        waves.setdefault(dpt, []).append(n)
    print("parallel waves: " + "  →  ".join("[" + ", ".join(w) + "]" for _, w in sorted(waves.items())))
    if not im.lock:
        print("no lock file yet: `moult.py lock` pins exact versions (reproducible, and enables prefetch)")


def cmd_build(im: Image, args) -> None:
    memo: dict = {}
    want = set(args.layers) if args.layers else set(im.layers)
    need = set()
    for n in want:
        need.update(im.chain(n))
    for n in list(need):
        for a in im.chain(n):
            for b in layer_builds(im.layers[a]):
                need.update(im.chain(b.get("on", "devx")))
    order = [n for n in im.order() if n in need]

    def deps(n):
        L = im.layers[n]
        return ([L["parent"]] if L.get("parent") else []) + [b.get("on", "devx") for b in layer_builds(L)]
    t0 = time.time()
    procs = max(2, (os.cpu_count() or 4) // max(1, args.jobs))
    results: dict[str, dict] = {}
    seeds = {n for n in order if "seed" in im.layers[n]}
    # Ready queue: a layer is handed to a worker only once its parent is done,
    # so no worker ever sits blocked waiting (that starved siblings before).
    with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        running: dict[cf.Future, str] = {}
        submitted: set[str] = set()
        prefetched = False
        while len(results) < len(order):
            for n in order:
                if n not in submitted and all(p in results for p in deps(n)):
                    running[ex.submit(build_layer, im, n, memo, procs, args.force and n in want)] = n
                    submitted.add(n)
            done, _ = cf.wait(running, return_when=cf.FIRST_COMPLETED)
            for f in done:
                n = running.pop(f)
                results[n] = f.result()           # re-raises a failed layer
                if n in seeds and im.lock and not prefetched:
                    prefetch(im, memo)            # every locked package, before children install
                    prefetched = True
    print(f"\n{'layer':<16}{'hash':<14}{'status':<8}{'secs':>7}{'tree MB':>9}{'sfs MB':>8}  extra")
    for n in order:
        m = results[n]
        ex_ = f"split → {m['split_sfs']['mb']} MB" if m.get("split_sfs") else ""
        print(f"{n:<16}{m['hash'][:12]:<14}{m['status']:<8}{m.get('seconds', 0):>7}{m.get('tree_mb', 0):>9}"
              f"{m['sfs']['mb']:>8}  {ex_}")
    print(f"total wall time {time.time() - t0:.0f}s")


def cmd_assemble(im: Image, args) -> None:
    """Put the image's layer files under friendly names in out/<image>/, plus the
    boot parameters. Never touches GRUB or the running system."""
    memo: dict = {}
    out = Path(args.out or STORE / "out" / im.name)
    out.mkdir(parents=True, exist_ok=True)
    top = args.top or im.order()[-1]
    chain = im.chain(top)
    lines = []
    for i, n in enumerate(chain):
        m = json.loads((ldir(layer_hash(im, n, memo)) / "meta.json").read_text())
        dst = out / f"{i:02d}-{im.name}-{n}.sfs"
        dst.unlink(missing_ok=True)
        os.link(m["sfs"]["path"], dst) if os.stat(m["sfs"]["path"]).st_dev == os.stat(out).st_dev \
            else shutil.copy2(m["sfs"]["path"], dst)
        lines.append(dst.name)
        if m.get("split_sfs"):
            sd = out / f"{i:02d}-{im.name}-{n}-docs.sfs"
            sd.unlink(missing_ok=True)
            os.link(m["split_sfs"]["path"], sd)
    (out / "layers.txt").write_text("\n".join(lines) + "\n")
    print(f"{out}:")
    for l in lines:
        print("  " + l)
    print("Boot: basesfs= the 00- layer; the others via /etc/load_sfs (bottom first), "
          "or `moult.py flatten` for a single base.sfs.")


def cmd_flatten(im: Image, args) -> None:
    """Merge a layer chain into one sfs (what a classic base.sfs is)."""
    memo: dict = {}
    top = args.top or im.order()[-1]
    trees = [ldir(layer_hash(im, n, memo)) / "tree" for n in im.chain(top)]
    out = Path(args.out or STORE / "out" / f"{im.name}-{top}-flat.sfs")
    out.parent.mkdir(parents=True, exist_ok=True)
    comp = COMP[args.comp]
    c = ["bwrap", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for t in trees:
        c += ["--overlay-src", str(t)]
    c += ["--ro-overlay", "/mnt", "--tmpfs", "/run", "--bind", str(out.parent), "/run/out",
          "mksquashfs", "/mnt", "/run/out/" + out.name, *comp, "-b", "1M", "-noappend", "-quiet",
          "-xattrs-exclude", r"^trusted\.overlay\."]
    t0 = time.time()
    sh(c)
    print(f"{out}  {out.stat().st_size / 1048576:.0f} MB  ({time.time() - t0:.0f}s)")


def cmd_shell(im: Image, args) -> None:
    """Open a throw-away shell on top of a layer (writes vanish)."""
    memo: dict = {}
    n = args.layer or im.order()[-1]
    trees = [ldir(layer_hash(im, a, memo)) / "tree" for a in im.chain(n)]
    c = sandbox_cmd(trees, None, None, args.cmd or "exec /bin/bash -l || exec /bin/sh", im.distro, tmp_overlay=True)
    os.execvp(c[0], c)


def cmd_gc(args) -> None:
    keep = set()
    for f in (HERE / "images").glob("*.toml"):
        im = Image(f)
        memo: dict = {}
        keep.update(layer_hash(im, n, memo) for n in im.layers)
    freed = 0.0
    for d in (STORE / "layers").glob("*"):
        if d.name not in keep:
            freed += du_mb(d)
            if args.yes:
                shutil.rmtree(d)
            else:
                print("would remove", d)
        elif args.trees and (d / "tree").exists() and not args.keep_trees:
            pass
    print(f"{'freed' if args.yes else 'would free'} {freed:.0f} MB")


# --------------------------------------------------------------------------- hardware
def cmd_hwneeds(args) -> None:
    """What this machine's hardware actually needs from a kernel-modules layer.

    Walks every device's modalias, resolves each to its modules (+ deps), and
    lists the firmware those modules may load. Compares with what the modules
    layer ships: the basis for per-hardware module/firmware layers.
    """
    rel = args.kernel or os.uname().release
    aliases = set()
    for root, dirs, files in os.walk("/sys/devices"):
        if "modalias" in files:
            try:
                aliases.add(Path(root, "modalias").read_text().strip())
            except OSError:
                pass
    mods = set(l.split()[0] for l in Path("/proc/modules").read_text().splitlines())
    for a in sorted(aliases):
        r = subprocess.run(["modprobe", "-S", rel, "-R", a], capture_output=True, text=True)
        mods.update(m.replace("-", "_") for m in r.stdout.split())
    allmods = set(mods)
    for m in list(mods):
        r = subprocess.run(["modprobe", "-S", rel, "--show-depends", m], capture_output=True, text=True)
        for l in r.stdout.splitlines():
            if l.startswith("insmod "):
                allmods.add(Path(l.split()[1]).name.split(".ko")[0].replace("-", "_"))
    mdir = Path(args.modules_root) / "usr/lib/modules" / rel
    if not mdir.exists():
        mdir = Path(args.modules_root) / "lib/modules" / rel
    fwdir = Path(args.modules_root) / "usr/lib/firmware"
    size_all = size_need = 0
    n_all = 0
    need_paths = []
    for p in mdir.rglob("*.ko*"):
        s = p.stat().st_size
        size_all += s
        n_all += 1
        if p.name.split(".ko")[0].replace("-", "_") in allmods:
            size_need += s
            need_paths.append(p)
    fw = set()
    for p in need_paths:
        r = subprocess.run(["modinfo", "-F", "firmware", str(p)], capture_output=True, text=True)
        fw.update(r.stdout.split())
    fw_need = 0
    present = []
    for f in sorted(fw):
        for cand in [fwdir / f, *fwdir.glob(f + ".*")]:
            if cand.exists():
                fw_need += cand.resolve().stat().st_size
                present.append(f)
                break
    fw_all = int(subprocess.run(["du", "-sbL", str(fwdir)], capture_output=True, text=True).stdout.split()[0]) if fwdir.exists() else 0
    MB = 1048576
    print(f"kernel {rel}: {len(aliases)} device aliases → {len(allmods)} modules needed (with deps)")
    print(f"  modules: need {len(need_paths)}/{n_all} files, {size_need / MB:.1f} of {size_all / MB:.1f} MB")
    print(f"  firmware: those modules can ask for {len(fw)} files; {len(present)} are shipped, "
          f"{fw_need / MB:.1f} of {fw_all / MB:.1f} MB")
    if args.list:
        Path(args.list).write_text("\n".join(sorted(str(p.relative_to(mdir)) for p in need_paths)) + "\n")
        print(f"  module list → {args.list}")


# --------------------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(prog="moult.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    def img_cmd(name, fn, help_):
        p = sub.add_parser(name, help=help_)
        p.add_argument("image", help="images/<name>.toml or a path")
        p.set_defaults(fn=fn)
        return p
    img_cmd("plan", cmd_plan, "show layers, their hashes, what is cached, parallel waves")
    p = img_cmd("lock", cmd_lock, "pin exact package versions for every layer (or only the named ones)")
    p.add_argument("layers", nargs="*")
    p.add_argument("-j", "--jobs", type=int, default=4)
    p = img_cmd("build", cmd_build, "build what is missing (parallel, cached)")
    p.add_argument("layers", nargs="*")
    p.add_argument("-j", "--jobs", type=int, default=2)
    p.add_argument("--force", action="store_true", help="rebuild the named layers even if cached")
    p = img_cmd("assemble", cmd_assemble, "collect the layer files for booting")
    p.add_argument("--top"); p.add_argument("--out")
    p = img_cmd("flatten", cmd_flatten, "merge a layer chain into a single sfs")
    p.add_argument("--top"); p.add_argument("--out"); p.add_argument("--comp", default="xz", choices=COMP)
    p = img_cmd("shell", cmd_shell, "throw-away shell on top of a layer")
    p.add_argument("--layer"); p.add_argument("-c", "--cmd")
    p = sub.add_parser("gc", help="remove layers no image refers to")
    p.add_argument("-y", "--yes", action="store_true"); p.add_argument("--trees", action="store_true")
    p.add_argument("--keep-trees", action="store_true")
    p.set_defaults(fn=None, gc=True)
    p = sub.add_parser("hwneeds", help="modules/firmware this machine's hardware needs")
    p.add_argument("--kernel"); p.add_argument("--modules-root", default="/")
    p.add_argument("--list")
    p.set_defaults(fn=None, hw=True)
    a = ap.parse_args()
    if getattr(a, "gc", False):
        return cmd_gc(a)
    if getattr(a, "hw", False):
        return cmd_hwneeds(a)
    ip = Path(a.image)
    if not ip.exists():
        ip = HERE / "images" / (a.image if a.image.endswith(".toml") else a.image + ".toml")
    if os.geteuid() != 0 and a.cmd in ("build", "lock", "flatten"):
        raise SystemExit("building needs root (bubblewrap overlays keep file owners)")
    if a.cmd in ("build", "lock", "flatten") and not os.environ.get("MOULT_SCOPED") and shutil.which("systemd-run") \
            and Path("/run/systemd/system").is_dir():
        # Run the whole build in its own cgroup: past MemoryHigh the kernel
        # throttles and reclaims *this* build; at MemoryMax only it gets killed.
        # The desktop keeps the rest. Low CPU and I/O priority on top.
        os.environ["MOULT_SCOPED"] = "1"
        os.execvp("systemd-run", ["systemd-run", "--scope", "--quiet", "--collect",
                                  "--unit", f"moult-{os.getpid()}", "-p", "MemoryHigh=55%", "-p", "MemoryMax=70%",
                                  "-p", "MemorySwapMax=2G", "-p", "CPUWeight=20", "-p", "IOWeight=20", "--nice=10",
                                  sys.executable, *sys.argv])
    im = Image(ip)
    global META_NS
    META_NS = im.name
    a.fn(im, a)


if __name__ == "__main__":
    main()
