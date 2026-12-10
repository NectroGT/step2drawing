"""Download the cadmpeg converter (reads Siemens NX .prt files) into tools/cadmpeg/.

    python tools/install_cadmpeg.py

cadmpeg is open source (Apache-2.0, https://github.com/cadmpeg/cadmpeg). Its program is about 260 MB,
too large for git, so it is fetched from the project's GitHub release instead. The version is pinned and
every download is checked against the SHA-256 published with that release before it is used.
The app runs this by itself the first time someone uploads a .prt file.
"""
import hashlib, os, platform, shutil, stat, sys, tarfile, tempfile, urllib.request, zipfile

VERSION = "0.7.2"
URL = f"https://github.com/cadmpeg/cadmpeg/releases/download/v{VERSION}/"
ASSETS = {   # (system, machine) -> (release file, its SHA-256 from the release's .sha256 file)
    ("Windows", "x86_64"): ("cadmpeg-x86_64-pc-windows-msvc.zip",
                            "c2d44481eff2fea5afdcb1d94b8c3369e619a97adf140f086a2fbf0056326e5f"),
    ("Linux", "x86_64"): ("cadmpeg-x86_64-unknown-linux-gnu.tar.xz",
                          "508aaa1c25a73c3c9675d768571bb6f5a2a8b1abbf466b68ad44df1888affeb4"),
    ("Darwin", "x86_64"): ("cadmpeg-x86_64-apple-darwin.tar.xz",
                           "baa8a24f471db39c25698b99260628eca3c9d604449f1cd77400135bc41472d0"),
    ("Darwin", "arm64"): ("cadmpeg-aarch64-apple-darwin.tar.xz",
                          "3c171d38803e76edc8ed49aaac317a92634b1c3b155800a94a2fd911f48c44a6"),
}
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DIR = os.path.join(HERE, "tools", "cadmpeg")


def _machine():
    m = platform.machine().lower()
    return "x86_64" if m in ("amd64", "x86_64", "x64") else "arm64" if m in ("arm64", "aarch64") else m


def install(target=DEFAULT_DIR):
    """Fetch, verify and unpack cadmpeg into target; return the program's path."""
    key = (platform.system(), _machine())
    if key not in ASSETS:
        raise RuntimeError(f"no cadmpeg {VERSION} build for {key[0]} {key[1]}")
    asset, sha = ASSETS[key]
    exe_name = "cadmpeg.exe" if key[0] == "Windows" else "cadmpeg"
    exe = os.path.join(target, exe_name)
    if os.path.isfile(exe):
        return exe
    os.makedirs(target, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, asset)
        print(f"Downloading cadmpeg {VERSION} ({asset}) ...", flush=True)
        urllib.request.urlretrieve(URL + asset, archive)
        h = hashlib.sha256()
        with open(archive, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                h.update(block)
        if h.hexdigest() != sha:
            raise RuntimeError(f"{asset} failed its checksum check (got {h.hexdigest()}); not installed")
        if asset.endswith(".zip"):
            with zipfile.ZipFile(archive) as z:
                member = next(n for n in z.namelist() if os.path.basename(n) == exe_name)
                with z.open(member) as src, open(exe + ".part", "wb") as dst:
                    shutil.copyfileobj(src, dst)
        else:
            with tarfile.open(archive) as t:
                member = next(m for m in t.getmembers() if m.isfile() and os.path.basename(m.name) == exe_name)
                with t.extractfile(member) as src, open(exe + ".part", "wb") as dst:
                    shutil.copyfileobj(src, dst)
    os.replace(exe + ".part", exe)
    os.chmod(exe, os.stat(exe).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"cadmpeg {VERSION} installed: {exe}", flush=True)
    return exe


if __name__ == "__main__":
    try:
        install(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_DIR)
    except Exception as e:
        sys.exit(f"cadmpeg install failed: {e}")
