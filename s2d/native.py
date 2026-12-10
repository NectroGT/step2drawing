"""Native CAD part files (.prt) -> STEP, with the open-source cadmpeg converter.

cadmpeg (Apache-2.0, https://github.com/cadmpeg/cadmpeg) reads Siemens NX .prt files. It is a separate
program, too large to keep in git (about 260 MB), so it is downloaded into tools/cadmpeg/ on first use,
pinned to one release and checked against that release's SHA-256. Run `python tools/install_cadmpeg.py`
to fetch it ahead of time. Set CADMPEG to use a copy installed elsewhere.

Creo also saves .prt files; cadmpeg can't read Creo geometry, so those get an explanation instead.
"""
import os, re, shutil, subprocess, tempfile, threading

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(HERE, "tools", "cadmpeg")
EXE = "cadmpeg.exe" if os.name == "nt" else "cadmpeg"
NATIVE = (".prt",)
_INSTALL_LOCK = threading.Lock()     # two uploads at once mustn't download it twice


class NativeFileError(ValueError):
    """A native CAD file that can't be turned into STEP; the message is meant for the person who uploaded it."""


def kind(path):
    """'nx', 'creo' or None, from the first bytes of a .prt file."""
    with open(path, "rb") as fh:
        head = fh.read(4096)
    if head.startswith(b"SPLMSSTR") or b"UG_PART" in head or head.startswith(b"\xd0\xcf\x11\xe0"):
        return "nx"           # NX 10+ container, or the older OLE compound file
    if head.startswith(b"#UGC") or b"Pro/ENGINEER" in head or b"Creo" in head:
        return "creo"
    return None


def find_cadmpeg(install=True):
    """Path of the cadmpeg program: $CADMPEG, tools/cadmpeg/, PATH, or a fresh download if install."""
    env = os.environ.get("CADMPEG")
    if env and os.path.isfile(env):
        return env
    local = os.path.join(TOOLS, EXE)
    if os.path.isfile(local):
        return local
    found = shutil.which("cadmpeg")
    if found:
        return found
    if install:
        import importlib.util
        spec = importlib.util.spec_from_file_location("install_cadmpeg", os.path.join(HERE, "tools", "install_cadmpeg.py"))
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        with _INSTALL_LOCK:
            return mod.install(TOOLS)
    return None


def _set_name(step_path, name):
    """cadmpeg names every model 'cadmpeg_model'; use the part's file name instead."""
    name = re.sub(r"[^\x20-\x7e]", "_", name).replace("'", "''") or "part"
    with open(step_path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    with open(step_path, "w", encoding="utf-8") as fh:
        fh.write(text.replace("'cadmpeg_model'", f"'{name}'"))


def prt_to_step(path, out_dir=None):
    """Convert a .prt to STEP. Returns (step_path, warnings). Raises NativeFileError when it can't."""
    base = os.path.splitext(os.path.basename(path))[0]
    k = kind(path)
    if k == "creo":
        raise NativeFileError(
            "This is a PTC Creo part file. The app can read Siemens NX .prt files but not Creo ones. "
            "In Creo choose File → Save As → Save a Copy, set the type to STEP (*.stp), then upload that file here.")
    if k is None:
        raise NativeFileError("This .prt file isn't a CAD part this app recognises. "
                              "Export the part from your CAD program as STEP (.stp / .step) and upload that.")
    try:
        exe = find_cadmpeg()
    except Exception as e:
        raise NativeFileError(f"Reading NX .prt files needs the cadmpeg converter, which couldn't be set up "
                              f"({e}). Export STEP from NX instead (File → Export → STEP).")
    out_dir = out_dir or tempfile.mkdtemp(prefix="prt2step_")
    out = os.path.join(out_dir, base + ".step")
    try:
        res = subprocess.run([exe, "convert", path, "-o", out], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=600)
    except subprocess.TimeoutExpired:
        raise NativeFileError("Converting this NX part took more than 10 minutes, so it was stopped. "
                              "Export STEP from NX instead (File → Export → STEP).")
    report = (res.stdout or "") + "\n" + (res.stderr or "")
    if res.returncode != 0 or not os.path.isfile(out):
        last = [l.strip() for l in report.splitlines() if l.strip()][-3:]
        raise NativeFileError("The NX part couldn't be converted"
                              + (f" ({' / '.join(last)})" if last else "")
                              + ". Export STEP from NX instead (File → Export → STEP).")
    _set_name(out, base)
    warnings = []
    if re.search(r"^\s*\[(blocking|error)/", report, re.M):
        warnings.append("The NX file was converted, but the converter reported parts of the model it couldn't "
                        "rebuild, so faces may be missing. Compare with the part in NX, or upload a STEP export.")
    return out, warnings
