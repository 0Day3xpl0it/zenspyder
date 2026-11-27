#!/usr/bin/env python3
"""Build the jsluice binary (used by zenspyder's -jsl flag) on Windows or Linux.

    zenspyder-install-jsluice            # asks before downloading or installing anything
    zenspyder-install-jsluice --yes      # no questions (for scripts)
    zenspyder-install-jsluice --check    # only report what is installed / missing
(From a source checkout without installing: python zenspyder_jsluice.py ...)

jsluice (https://github.com/BishopFox/jsluice, MIT) is distributed as source only: it is written in Go and links the
tree-sitter C library, so building it needs a Go toolchain AND a C compiler.

  Windows  Missing tools are downloaded into %LOCALAPPDATA%\\zenspyder\\toolchain (nothing is installed system-wide):
           Go from go.dev and the w64devkit gcc from github.com/skeeto/w64devkit. Every download is checked against
           the SHA-256 that the publisher lists (go.dev's JSON feed / GitHub's release digest) before it is used.
  Linux    Toolchains are never downloaded. If Go or gcc is missing the script prints (or, with --install-deps, runs
           via sudo) the package-manager command for your distribution: apt (Debian, Ubuntu, Kali, ...) or pacman (Arch).

jsluice itself is built with `go install github.com/BishopFox/jsluice/cmd/jsluice@<pinned commit>`; the Go module
proxy and checksum database verify the source and its dependencies. The binary goes to
  Windows  %LOCALAPPDATA%\\zenspyder\\bin\\jsluice.exe        Linux  ~/.local/bin/jsluice
and zenspyder -jsl finds it there even when that folder is not on PATH.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

JSLUICE_REPO = "github.com/BishopFox/jsluice"
JSLUICE_COMMIT = "0ddfab153e060a9eeaded4d8669233f7c071e7e4"  # main as reviewed 2026-11 (signed commit, 2024-01-10)
IS_WIN = os.name == "nt"
HOME = os.path.expanduser("~")
DATA = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(HOME, "AppData", "Local"), "zenspyder") if IS_WIN \
    else os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local", "share"), "zenspyder")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # source checkout: zenspyder.py sits beside this file
from zenspyder import jsluice_path, random_user_agent  # noqa: E402  (jsluice_path: the one place that knows where the binary lives)
BIN_DIR = os.path.dirname(jsluice_path())
TOOLS = os.path.join(DATA, "toolchain")
EXE = "jsluice.exe" if IS_WIN else "jsluice"


def say(msg: str) -> None:
    print(msg, flush=True)


def die(msg: str, code: int = 1):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def confirm(question: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        die("this step needs a confirmation but there is no terminal; re-run with --yes to accept")
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


# --- tool discovery ---------------------------------------------------------------------------------------------
def local_toolchain_paths() -> list[str]:
    return [p for p in (os.path.join(TOOLS, "go", "bin"), os.path.join(TOOLS, "w64devkit", "bin")) if os.path.isdir(p)]


def find(tool: str) -> str | None:
    return shutil.which(tool, path=os.pathsep.join(local_toolchain_paths() + [os.environ.get("PATH", "")]))


def find_compiler() -> str | None:
    return find("gcc") or find("cc") or find("clang")


def linux_distro() -> tuple[str, str]:
    """(id, id_like) from /etc/os-release, lower-cased."""
    info: dict[str, str] = {}
    try:
        with open("/etc/os-release", encoding="utf-8") as fh:
            for line in fh:
                if "=" in line:
                    k, v = line.rstrip().split("=", 1)
                    info[k] = v.strip('"').lower()
    except OSError:
        pass
    return info.get("ID", ""), info.get("ID_LIKE", "")


def deps_command() -> list[str] | None:
    """Package-manager command that installs Go and a C compiler on this Linux distribution."""
    ident, like = linux_distro()
    family = {ident, *like.split()}
    if family & {"debian", "ubuntu", "kali"}:
        return ["apt", "install", "-y", "golang-go", "build-essential"]
    if family & {"arch", "manjaro", "endeavouros"}:
        return ["pacman", "-S", "--needed", "go", "gcc"]
    return None


# --- downloads (Windows) ----------------------------------------------------------------------------------------
def http_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": random_user_agent(), "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def download(url: str, dest: str, size: int, sha256: str) -> None:
    """Download with resume (some networks cut long downloads), then verify the SHA-256."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    for attempt in range(1, 9):
        have = os.path.getsize(dest) if os.path.exists(dest) else 0
        if have >= size:
            break
        req = urllib.request.Request(url, headers={"User-Agent": random_user_agent(), "Range": f"bytes={have}-"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r, open(dest, "ab" if have and r.status == 206 else "wb") as fh:
                while chunk := r.read(1 << 16):
                    fh.write(chunk)
        except Exception as e:  # dropped connection: resume on the next loop
            say(f"  download interrupted ({e!r}); retrying ({attempt}/8)")
            time.sleep(2)
    digest = hashlib.sha256()
    with open(dest, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    if digest.hexdigest() != sha256.lower():
        os.remove(dest)
        die(f"SHA-256 mismatch for {url}\n  expected {sha256}\n  got      {digest.hexdigest()}\n  (the file was deleted)")
    say(f"  verified SHA-256 {sha256[:16]}...")


def windows_install_go(assume_yes: bool) -> None:
    arch = {"AMD64": "amd64", "ARM64": "arm64", "x86": "386"}.get(platform.machine(), "amd64")
    rel = next(r for r in http_json("https://go.dev/dl/?mode=json") if r.get("stable"))
    f = next(x for x in rel["files"] if x["os"] == "windows" and x["arch"] == arch and x["kind"] == "archive")
    mb = f["size"] / 1e6
    if not confirm(f"Download Go {rel['version']} ({f['filename']}, {mb:.0f} MB) from go.dev into {TOOLS}?", assume_yes):
        die("Go is required; cancelled", 2)
    dest = os.path.join(TOOLS, "downloads", f["filename"])
    download("https://go.dev/dl/" + f["filename"], dest, f["size"], f["sha256"])
    with zipfile.ZipFile(dest) as z:
        z.extractall(TOOLS)  # archive root is "go/"
    say(f"  Go {rel['version']} extracted to {os.path.join(TOOLS, 'go')}")


def windows_install_gcc(assume_yes: bool) -> None:
    if platform.machine() not in ("AMD64", "x86_64"):
        die("automatic C compiler download supports 64-bit x86 Windows only; install a MinGW-w64 gcc and re-run")
    rel = http_json("https://api.github.com/repos/skeeto/w64devkit/releases/latest")
    asset = next((a for a in rel["assets"] if a["name"].startswith("w64devkit-x64-") and a["name"].endswith(".7z.exe")), None)
    if not asset or not str(asset.get("digest", "")).startswith("sha256:"):
        die("could not find the w64devkit x64 release asset with a published SHA-256 digest")
    mb = asset["size"] / 1e6
    if not confirm(f"Download w64devkit {rel['tag_name']} ({asset['name']}, {mb:.0f} MB, gcc for Windows) from "
                   f"github.com/skeeto/w64devkit into {TOOLS}?", assume_yes):
        die("a C compiler is required; cancelled", 2)
    dest = os.path.join(TOOLS, "downloads", asset["name"])
    download(asset["browser_download_url"], dest, asset["size"], asset["digest"].split(":", 1)[1])
    # The release is a 7-Zip self-extractor; run it only after the hash check, extracting into our own folder.
    subprocess.run([dest, "-y", f"-o{TOOLS}"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    say(f"  w64devkit extracted to {os.path.join(TOOLS, 'w64devkit')}")


# --- main -------------------------------------------------------------------------------------------------------
def ensure_toolchain(assume_yes: bool, install_deps: bool) -> None:
    need_go, need_cc = not find("go"), not find_compiler()
    if not (need_go or need_cc):
        return
    missing = " and ".join(n for n, m in (("Go", need_go), ("a C compiler (gcc)", need_cc)) if m)
    say(f"Missing: {missing}.")
    if IS_WIN:
        if need_go:
            windows_install_go(assume_yes)
        if need_cc:
            windows_install_gcc(assume_yes)
        return
    cmd = deps_command()
    if not cmd:
        die(f"{missing} not found and this distribution is not recognised. Install Go (https://go.dev/doc/install) and "
            f"gcc with your package manager, then re-run.")
    full = (["sudo"] if os.geteuid() != 0 else []) + cmd
    if not install_deps:
        die("install them with:\n    " + " ".join(full) + "\nthen re-run this script (or add --install-deps to run that "
            "command for you).")
    if not confirm("Run `" + " ".join(full) + "` now?", assume_yes):
        die("cancelled", 2)
    subprocess.run(full, check=True)


def build(assume_yes: bool) -> str:
    if not confirm(f"Download jsluice {JSLUICE_COMMIT[:12]} and its Go modules (via proxy.golang.org, checked against "
                   f"sum.golang.org) and build it into {BIN_DIR}?", assume_yes):
        die("cancelled", 2)
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join(local_toolchain_paths() + [env.get("PATH", "")])
    env.update(CGO_ENABLED="1", GOBIN=BIN_DIR, GOTOOLCHAIN="local", GOSUMDB="sum.golang.org")
    if find("gcc") is None and find("cc") is None and find("clang"):
        env["CC"] = "clang"
    os.makedirs(BIN_DIR, exist_ok=True)
    spec = f"{JSLUICE_REPO}/cmd/jsluice@{JSLUICE_COMMIT}"
    say(f"Building jsluice ({spec[:60]}...) - this takes a few minutes the first time")
    r = subprocess.run([find("go"), "install", spec], env=env)
    if r.returncode:
        die("go install failed (see the output above)")
    return os.path.join(BIN_DIR, EXE)


def self_test(exe: str) -> None:
    with tempfile.TemporaryDirectory() as d:
        js = os.path.join(d, "t.js")
        with open(js, "w") as fh:
            fh.write('fetch("/api/selftest"); $.ajax({url:"/api/post", method:"POST"});')
        out = subprocess.run([exe, "urls", js], capture_output=True, text=True, timeout=60).stdout
    if "/api/selftest" not in out or "/api/post" not in out:
        die("the built jsluice did not produce the expected output in its self-test")
    say("  self-test passed")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--yes", "-y", action="store_true", help="do not ask before downloading/installing")
    ap.add_argument("--install-deps", action="store_true", help="Linux: run the package-manager command for Go and gcc")
    ap.add_argument("--check", action="store_true", help="only report what is installed, change nothing")
    a = ap.parse_args()
    say(f"System: {platform.system()} {platform.release()} ({platform.machine()})"
        + ("" if IS_WIN else f", distro {linux_distro()[0] or 'unknown'}"))
    if not (IS_WIN or sys.platform.startswith("linux")):
        die("this script supports Windows and Linux only (on macOS: install Go, then `go install` jsluice by hand)")
    have = os.path.join(BIN_DIR, EXE)
    say(f"Go: {find('go') or 'missing'}\nC compiler: {find_compiler() or 'missing'}\n"
        f"jsluice: {have if os.path.exists(have) else (shutil.which('jsluice') or 'not built')}")
    if a.check:
        return 0
    ensure_toolchain(a.yes, a.install_deps)
    exe = build(a.yes)
    self_test(exe)
    sha = hashlib.sha256(open(exe, "rb").read()).hexdigest()
    say(f"\nDone: {exe}\n  SHA-256 {sha}\nzenspyder -jsl will use it automatically.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
