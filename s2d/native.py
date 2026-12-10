"""CAD files other than STEP -> STEP, so the rest of the app reads only STEP.

IGES (.igs / .iges) is read by OpenCascade itself (iges_to_step). IGES often carries only the surfaces of a
part, not a solid: those are stitched into closed solids, and a file whose surfaces leave gaps is refused
with an explanation. The file's own length unit (inch, mm, ...) is kept.

Native CAD part files (.prt) -> STEP, with the open-source cadmpeg converter.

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
IGES = (".igs", ".iges")
NATIVE = (".prt",) + IGES          # everything converted to STEP before drawing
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


def to_step(path, out_dir=None):
    """Any file in NATIVE -> (step_path, warnings). Raises NativeFileError when it can't be read."""
    if path.lower().endswith(IGES):
        return iges_to_step(path, out_dir)
    return prt_to_step(path, out_dir)


# IGES global section unit flag -> STEP unit name (flags 3 and 5..11 other than these are rare)
_WRITE_LOCK = threading.Lock()         # STEP writer settings are process-wide
_IGES_UNITS = {1: "INCH", 2: "MM", 4: "FT", 6: "M", 10: "CM"}


def iges_to_step(path, out_dir=None):
    """Read an IGES file with OpenCascade; write its solids (stitching surfaces into solids where the file has
    only surfaces) to STEP in the file's own unit. Returns (step_path, warnings)."""
    from OCP.IGESControl import IGESControl_Reader
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_SOLID, TopAbs_SHELL, TopAbs_FACE
    from OCP.TopoDS import TopoDS
    from OCP.BRep import BRep_Builder, BRep_Tool
    from OCP.TopoDS import TopoDS_Compound
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Sewing, BRepBuilderAPI_MakeSolid
    from OCP.ShapeFix import ShapeFix_Solid
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib
    import cadquery as cq

    base = os.path.splitext(os.path.basename(path))[0]
    r = IGESControl_Reader()
    if r.ReadFile(path) != IFSelect_RetDone:
        raise NativeFileError("This IGES file couldn't be read. It may be damaged, or not an IGES file. "
                              "Export the part from your CAD program again, as IGES or STEP.")
    try:
        unit = _IGES_UNITS.get(r.IGESModel().GlobalSection().UnitFlag(), "MM")
    except Exception:
        unit = "MM"
    r.TransferRoots()
    shape = r.OneShape()
    if shape is None or shape.IsNull():
        raise NativeFileError("This IGES file has no 3D geometry the app can use (it may hold only a drawing or "
                              "curves). Export the part as a solid, as IGES or STEP.")

    def explore(s, what):
        ex = TopExp_Explorer(s, what); out = []
        while ex.More():
            out.append(ex.Current()); ex.Next()
        return out

    warnings = []
    solids = [TopoDS.Solid_s(s) for s in explore(shape, TopAbs_SOLID)]
    if not solids:                          # surfaces only: stitch them into closed shells, then solids
        faces = explore(shape, TopAbs_FACE)
        if not faces:
            raise NativeFileError("This IGES file has no surfaces or solids, only curves or points. Export the "
                                  "part as a solid, as IGES or STEP.")
        bb = Bnd_Box(); BRepBndLib.Add_s(shape, bb)
        x0, y0, z0, x1, y1, z1 = bb.Get()
        diag = ((x1 - x0) ** 2 + (y1 - y0) ** 2 + (z1 - z0) ** 2) ** 0.5
        def stitch(tol):
            sew = BRepBuilderAPI_Sewing(tol)
            for f in faces:
                sew.Add(f)
            sew.Perform()
            got, n_open = [], 0
            for sh in explore(sew.SewedShape(), TopAbs_SHELL):
                sh = TopoDS.Shell_s(sh)
                mk = BRepBuilderAPI_MakeSolid(sh) if BRep_Tool.IsClosed_s(sh) else None
                if mk is None or not mk.IsDone():
                    n_open += 1
                    continue
                fix = ShapeFix_Solid(mk.Solid()); fix.Perform()      # outward normals, positive volume
                for so in explore(fix.Solid(), TopAbs_SOLID):
                    so = TopoDS.Solid_s(so)
                    if cq.Solid(so).Volume() < 0:
                        so = TopoDS.Solid_s(so.Reversed())
                    got.append(so)
            return got, n_open

        # CAD programs write IGES surfaces with small gaps between them: loosen the stitching tolerance step by
        # step (in mm, as OpenCascade reads the file), but never past 0.2% of the part's size
        best = ([], 1 << 30)
        for tol in [t for t in (1e-3, 1e-2, 0.05, 0.1) if t <= max(1e-3, 2e-3 * diag)]:
            got, n_open = stitch(tol)
            if got and (n_open < best[1] or not best[0]):
                best = (got, n_open)
            if got and not n_open:
                break
        solids, open_shells = best
        if not solids:
            raise NativeFileError("This IGES file holds only surfaces, and they don't close up into a solid "
                                  "(there are gaps between them), so the app can't tell what is inside the part. "
                                  "Export it as a solid: in most CAD programs choose IGES with solids "
                                  "(\"BRep\" / \"MSBO\"), or better, STEP.")
        if open_shells:
            warnings.append(f"The IGES file had surfaces only. They were stitched into {len(solids)} solid(s); "
                            f"{open_shells} group(s) of surfaces had gaps and were left out. Check the drawing "
                            "against the part, or upload a STEP export.")
    solids = [_canonical(s) for s in solids]
    bad = sum(1 for s in solids if not BRepCheck_Analyzer(s).IsValid())
    if bad:
        warnings.append(f"{bad} solid(s) in the IGES file have small geometry errors; the drawing may show them. "
                        "A STEP export from the CAD program is more reliable.")
    comp = TopoDS_Compound(); b = BRep_Builder(); b.MakeCompound(comp)
    for s in solids:
        b.Add(comp, s)
    out_dir = out_dir or tempfile.mkdtemp(prefix="iges2step_")
    out = os.path.join(out_dir, base + ".step")
    # the writer's settings are global: set them for this file only, so later part.step exports are unchanged
    with _WRITE_LOCK:
        ok = _write_step(comp, out, unit, _ascii(base))
    if not ok:
        raise NativeFileError("The IGES file was read, but converting it failed. Upload a STEP export instead.")
    return out, warnings


def _canonical(solid, tol=1e-3):
    """IGES stores cylinders, cones and spheres as surfaces of revolution or B-splines, which hide holes and
    bosses from the feature finder. Turn faces that are such shapes (within tol mm) back into the exact
    surface. The solid is kept as it was if the result isn't valid or its volume moves."""
    import cadquery as cq
    from OCP.GeomConvert import GeomConvert_SurfToAnaSurf
    from OCP.GeomAdaptor import GeomAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane, GeomAbs_Cylinder, GeomAbs_Cone, GeomAbs_Sphere, GeomAbs_Torus
    from OCP.BRep import BRep_Tool
    from OCP.BRepTools import BRepTools_ReShape
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.ShapeFix import ShapeFix_Face, ShapeFix_Shape
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_FACE, TopAbs_WIRE, TopAbs_FORWARD, TopAbs_SOLID
    from OCP.TopoDS import TopoDS
    exact = (GeomAbs_Plane, GeomAbs_Cylinder, GeomAbs_Cone, GeomAbs_Sphere, GeomAbs_Torus)
    try:
        rs = BRepTools_ReShape(); n = 0
        ex = TopExp_Explorer(solid, TopAbs_FACE)
        while ex.More():
            f = TopoDS.Face_s(ex.Current()); ex.Next()
            s = BRep_Tool.Surface_s(f)
            if GeomAdaptor_Surface(s).GetType() in exact:
                continue
            a = GeomConvert_SurfToAnaSurf(s).ConvertToAnalytical(tol)
            if a is None:
                continue
            wx = TopExp_Explorer(f.Oriented(TopAbs_FORWARD), TopAbs_WIRE); wires = []
            while wx.More():
                wires.append(TopoDS.Wire_s(wx.Current())); wx.Next()
            if not wires:
                continue
            mk = BRepBuilderAPI_MakeFace(a, wires[0], True)
            for w in wires[1:]:
                mk.Add(w)
            if not mk.IsDone():
                continue
            fx = ShapeFix_Face(mk.Face()); fx.Perform(); nf = fx.Face()     # edges' curves on the new surface
            rs.Replace(f, nf if nf.Orientation() == f.Orientation() else nf.Reversed()); n += 1
        if not n:
            return solid
        fix = ShapeFix_Shape(rs.Apply(solid)); fix.Perform()
        ex = TopExp_Explorer(fix.Shape(), TopAbs_SOLID)
        new = TopoDS.Solid_s(ex.Current()) if ex.More() else None
        v0, v1 = cq.Solid(solid).Volume(), (cq.Solid(new).Volume() if new is not None else 0)
        if new is None or not BRepCheck_Analyzer(new).IsValid() or abs(v1 - v0) > 1e-4 * abs(v0):
            return solid
        return new
    except Exception:
        return solid


def _write_step(comp, out, unit, name):
    from OCP.Interface import Interface_Static
    from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs, STEPControl_Controller
    from OCP.IFSelect import IFSelect_RetDone
    STEPControl_Controller.Init_s()             # the first writer of a process resets the settings: do it now
    keep = Interface_Static.CVal_s("write.step.unit"), Interface_Static.IVal_s("write.step.assembly")
    try:
        Interface_Static.SetCVal_s("write.step.unit", unit)    # keep the file's unit (geometry is read in mm)
        Interface_Static.SetIVal_s("write.step.assembly", 0)   # one product holding the solids, like a multi-body part
        w = STEPControl_Writer()
        w.Transfer(comp, STEPControl_AsIs)
        ok = w.Write(out) == IFSelect_RetDone and os.path.isfile(out)
    finally:
        Interface_Static.SetCVal_s("write.step.unit", keep[0])
        Interface_Static.SetIVal_s("write.step.assembly", keep[1])
    if ok:                                      # name the product after the file, not the translator
        with open(out, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        text = re.sub(r"PRODUCT\(\s*'[^']*'\s*,\s*'[^']*'", f"PRODUCT('{name}','{name}'", text)
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(text)
    return ok


def _ascii(name):
    return re.sub(r"[^\x20-\x7e]", "_", name).replace("'", "_") or "part"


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
