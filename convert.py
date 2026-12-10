#!/usr/bin/env python3
"""STEP -> engineering drawings.

    python convert.py part.stp [more.stp ...] [-o output_folder] [--units inch|mm] [--model models/x.joblib]
    python convert.py part.prt          # Siemens NX part, converted to STEP with cadmpeg first
    python convert.py part.igs          # IGES, converted to STEP first (surface-only files are stitched into solids)

For each STEP file this writes, in <output>/<file name>/:
    <name>_drawings.pdf     A3 drawing package: assembly sheet (if any) + one sheet per unique part
    <name>_one_sheet.pdf    everything on one A3 sheet (assemblies with 2-8 unique parts)
    <name>_one_sheet.dxf    the same sheet, editable in CAD
    assembly.dxf            assembly drawing (assembled views, balloons, parts list)
    parts/<item>_<name>/    drawing.dxf, drawing.png, part.step, selected.json for each unique part
    bom.csv                 parts list
    report.json             what was found, chosen and skipped
"""
import argparse, collections, csv, json, math, os, re, shutil, sys, tempfile, time, warnings
warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import numpy as np, joblib
import cadquery as cq
from s2d.stepread import read_parts
from s2d.native import NATIVE, to_step
from s2d.features import extract, candidates, feature_rows, thread_of
from s2d.orient import orient, turned_axis
from s2d.select import to_specs, hole_centers, drop_redundant
from s2d.drawing import make_drawing
from s2d.assembly import make_assembly_drawing
from s2d.compose import compose, render

A3 = (420, 297)


def nice(v):
    return f"{v:.2f}".rstrip("0").rstrip(".")


def safe(s):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", s).strip("_")[:40] or "part"


class _Shape:
    """Rotation-invariant fingerprint of a solid, plus what's needed to test two solids for congruence."""

    def __init__(self, s):
        from OCP.GProp import GProp_GProps
        from OCP.BRepGProp import BRepGProp
        p = GProp_GProps(); BRepGProp.VolumeProperties_s(s.wrapped, p)
        c = p.CentreOfMass(); m = p.MatrixOfInertia()
        self.s = s
        self.c = np.array([c.X(), c.Y(), c.Z()])
        I = np.array([[m.Value(i, j) for j in (1, 2, 3)] for i in (1, 2, 3)])
        self.eig, self.E = np.linalg.eigh(I)
        self.v = np.array([v.toTuple() for v in s.Vertices()]).reshape(-1, 3) - self.c
        bb = s.BoundingBox()
        self.size = max(bb.DiagonalLength, 1e-9)
        self.vol, self.area, self.nf = s.Volume(), s.Area(), len(s.Faces())
        self._faces = None

    def faces(self):
        """Face areas and centres of mass (about the solid's centre). Unlike vertices, a face's centre does not
        move when the CAD program puts a curved face's seam somewhere else."""
        if self._faces is None:
            from OCP.GProp import GProp_GProps
            from OCP.BRepGProp import BRepGProp
            A, C = [], []
            for f in self.s.Faces():
                p = GProp_GProps(); BRepGProp.SurfaceProperties_s(f.wrapped, p)
                c = p.CentreOfMass(); A.append(p.Mass()); C.append((c.X(), c.Y(), c.Z()))
            self._faces = (np.array(A), np.array(C).reshape(-1, 3) - self.c)
        return self._faces

    def _overlaps(self, o, R):
        """Moved onto o by rotation R (about the centres of mass), does this solid fill o completely?"""
        from OCP.gp import gp_Trsf
        from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
        t = o.c - R @ self.c
        tr = gp_Trsf()
        tr.SetValues(*R[0], t[0], *R[1], t[1], *R[2], t[2])
        try:
            moved = cq.Shape.cast(BRepBuilderAPI_Transform(self.s.wrapped, tr, True).Shape())
            return abs(moved.intersect(o.s).Volume() - o.vol) <= 1e-4 * o.vol
        except Exception:
            return False

    def same(self, o):
        tol = 1e-4 * self.size
        rel = lambda a, b: abs(a - b) <= 1e-4 * max(abs(a), abs(b), 1e-12)
        if self.nf != o.nf or not rel(self.vol, o.vol) or not rel(self.area, o.area):
            return False
        if not all(rel(a, b) for a, b in zip(self.eig, o.eig)):
            return False
        e = self.eig / max(self.eig.max(), 1e-12)
        if min(e[1] - e[0], e[2] - e[1]) < 1e-3:
            return True                       # axisymmetric / cubic inertia: principal axes are ambiguous, invariants match
        rots = []
        for sg in ((1, 1, 1), (1, 1, -1), (1, -1, 1), (1, -1, -1), (-1, 1, 1), (-1, 1, -1), (-1, -1, 1), (-1, -1, -1)):
            R = o.E @ np.diag(sg) @ self.E.T
            if np.linalg.det(R) > 0:              # proper rotations only: a mirror image is a different part
                rots.append(R)
        if len(self.v) and len(self.v) == len(o.v):   # fast path: vertices line up
            for R in rots:
                if np.linalg.norm((self.v @ R.T)[:, None, :] - o.v[None, :, :], axis=2).min(axis=1).max() <= tol:
                    return True
        # vertices can sit differently on curved faces (seams). Faces split the same way (same areas, one for one):
        # the same part has a rotation putting every face centre on one of the other's, a mirror image has none
        (a1, c1), (a2, c2) = self.faces(), o.faces()
        if len(a1) == len(a2) and np.allclose(np.sort(a1), np.sort(a2), rtol=1e-4, atol=1e-9 * self.size ** 2):
            return any(np.linalg.norm((c1 @ R.T)[:, None, :] - c2[None, :, :], axis=2).min(axis=1).max() <= tol
                       for R in rots)
        # otherwise settle it with the solids themselves (slow), best-aligned rotation first
        if len(self.v) and len(o.v):
            rots.sort(key=lambda R: np.linalg.norm((self.v @ R.T)[:, None, :] - o.v[None, :, :], axis=2).min(axis=1).mean())
        return any(self._overlaps(o, R) for R in rots)


def _merged_name(names):
    names = list(dict.fromkeys(n for n in names if n))
    if len(names) <= 1:
        return names[0] if names else ""
    pre = os.path.commonprefix(names)
    suf = os.path.commonprefix([n[len(pre):][::-1] for n in names])[::-1]      # e.g. "_(placeholder)" shared by L/R copies
    while suf and not all(n[:len(n) - len(suf)][-1:] in " _-" for n in names):
        suf = suf[1:]                                                          # start the shared ending at a separator
    pre = re.sub(r"[\s_\-+.(]+$", "", pre)
    suf = re.sub(r"^[\s_\-+.)]+", "", suf)
    if len(pre) >= 3:
        if len(suf) >= 3:
            return f"{pre} {'(' if suf.endswith(')') and not suf.startswith('(') else ''}{suf}"
        return pre
    return " / ".join(names)[:60]


def group_parts(named, unit_mm):
    """Unique parts by geometry: congruent solids (same shape in any position or rotation) are one part,
    whatever their instance names; mirror-image (handed) parts stay separate.
    Returns list of dict(name, solids, skipped_reason)."""
    reps, members = [], []                        # one _Shape per group, and its (name, solid) list
    for name, s in named:
        sh = _Shape(s)
        for k, r in enumerate(reps):
            if r.same(sh):
                members[k].append((name, s)); break
        else:
            reps.append(sh); members.append([(name, s)])
    groups = collections.OrderedDict()
    for mem in members:
        s0 = mem[0][1]; bb = s0.BoundingBox()
        dims = tuple(sorted(round(d, 2) for d in (bb.xlen, bb.ylen, bb.zlen)))
        groups[(_merged_name([n for n, _ in mem]), id(mem), dims, len(s0.Faces()))] = [s for _, s in mem]
    out = []
    for (name, _, dims, nf), sols in groups.items():
        vol = sum(x.Volume() for x in sols) / len(sols)
        thin = dims[0] < 0.2 / unit_mm                       # glue layers, foils, coatings (<0.2 mm)
        out.append(dict(name=name, solids=sols, volume=vol, dims=dims, faces=nf,
                        skipped="thinner than 0.2 mm (glue layer / foil)" if thin else None))
    out.sort(key=lambda g: -g["volume"])
    # names: if one name covers several different parts (multi-body file), number them
    by_name = collections.Counter(g["name"] for g in out if not g["skipped"])
    single_file_name = len(by_name) == 1 and next(iter(by_name.values())) > 1
    k = 0
    seen = collections.Counter()
    for g in out:
        if g["skipped"]:
            continue
        k += 1
        if not g["name"] or single_file_name:
            g["name"] = f"PART {k:02d}"
        elif by_name[g["name"]] > 1:
            seen[g["name"]] += 1
            g["name"] = f"{g['name']}-{seen[g['name']]}"
    return out


def describe(F, dims):
    """Short parts-list description: size + main holes."""
    d = " x ".join(nice(v) for v in sorted(dims, reverse=True))
    by_dia = collections.Counter()
    for (ax, dia), gs in F["holes"].items():           # same size holes in any direction count together
        by_dia[dia] += len({g["c"] for g in gs})
    holes = []
    for dia, n in sorted(by_dia.items(), key=lambda kv: -kv[1]):
        th = thread_of(dia)
        holes.append(f"{n}x {th}" if th else (f"{n} HOLES Ø{nice(dia)}" if n > 1 else f"HOLE Ø{nice(dia)}"))
    return d + (", " + ", ".join(holes[:2]) if holes else "")


AXIS_NAME = {"x": "X", "y": "Y", "z": "Z"}
SRC_NAME = {"overall": "overall size", "level_gap": "step", "level_pos": "step position", "hole_dia": "hole",
            "ext_dia": "outside diameter", "radius_concave": "inside radius", "radius_convex": "outside radius",
            "hole_pos": "hole position", "hole_pitch": "hole spacing", "hole_span": "hole span",
            "bolt_circle": "bolt circle", "angle": "angle", "angle_incl": "angled wall", "incl_corner": "angled-wall corner",
            "arc_gap": "arc step", "arc_pos": "arc position", "arc_pitch": "arc spacing", "pocket_size": "pocket size",
            "pocket_pos": "pocket position", "hole_depth": "hole depth",
            "arc_ctr": "arc centre position", "chamfer": "chamfer", "tilted_hole": "hole in slanted face"}


def cand_label(c):
    """Short human description of a candidate dimension, for the correction list."""
    try:
        spec = to_specs([c])[0][0]
    except Exception:
        spec = {}
    v = nice(c["value"])
    if c["kind"] == "lin":
        text = (spec.get("text") or "<>").replace("<>", v)
        what = f"{text} along {AXIS_NAME[c['axis']]}"
    elif c["kind"] == "ang":
        what = f"{v}°"
    elif c["kind"] == "rad":
        what = (f"{c['n_same']}X " if c.get("n_same", 1) > 1 else "") + f"R{v}"
    else:
        what = (spec.get("text") or "Ø<>").replace("<>", v)
    kinds = [SRC_NAME.get(s, s) + (" from far edge" if s == "hole_pos" and c.get("from_far") and len(c["srcs"]) == 1 else "")
             for s in sorted(c["srcs"])]
    view = spec.get("view")
    return f"{what}  ·  {', '.join(kinds[:2])}" + (f"  ·  {view} view" if view else "")


# Analysed parts (geometry, candidates, model scores) by drawing folder and model, so redrawing a part with a
# different dimension choice (each tick in the web app's correction list) skips reading and analysing it again.
_ANALYSIS = collections.OrderedDict()
_ANALYSIS_MAX = 64


def _analysis_key(folder, M):
    return (os.path.abspath(folder), id(M))


def draw_part(solid, name, unit, M, folder, keep_keys=None, oriented=False, preview=False):
    """Draw one part. keep_keys: list of candidate keys chosen by a person (overrides the model's choice).
    solid may be None when the part was drawn before in this process (its analysis is reused).
    preview: only the sheet (DXF + a lighter preview image); the frameless copy for the one-sheet PDF is
    left for later (see finish_part)."""
    hit = _ANALYSIS.get(_analysis_key(folder, M))
    if hit is not None and (solid is None or oriented):
        solid, turned, shape, F, C, prob, comp = hit
        _ANALYSIS.move_to_end(_analysis_key(folder, M))
    else:
        if solid is None:
            raise ValueError("part not analysed yet")
        if oriented:
            turned = False
        else:
            solid, turned = orient(solid)
        shape = cq.Workplane().add(solid)
        F = extract(shape); C = candidates(F)
        if not C:
            raise ValueError("no measurable features found")
        rows = feature_rows(F, C)
        X = np.array([[float(r.get(f, 0)) for f in M["features"]] for r in rows])
        prob = M["model"].predict_proba(X)[:, 1]
        comp = cq.Compound.makeCompound([solid])       # one object per part: its 2D views are projected once
        _ANALYSIS[_analysis_key(folder, M)] = (solid, turned, shape, F, C, prob, comp)
        while len(_ANALYSIS) > _ANALYSIS_MAX:
            _ANALYSIS.popitem(last=False)
    # a model only picks kinds of dimension it was trained with; newer kinds stay in the list for a person to tick
    known = M.get("cands_version", 1)
    model_keep = [bool(p > M["threshold"]) and c.get("new_kind", 0) <= known for c, p in zip(C, prob)]
    keep = list(model_keep)
    # Drafting rule: every hole size must carry a diameter callout, whatever the model scored it.
    forced = []
    for i, c in enumerate(C):
        if "hole_dia" in c["srcs"] and not keep[i]:
            keep[i] = True; forced.append(c["key"])
    if "src_angle" not in M["features"]:
        keep = [k and c["kind"] != "ang" and "incl_corner" not in c["srcs"] for c, k in zip(C, keep)]
    auto_keep = list(keep)
    if keep_keys is not None:                     # a person's choice wins, rules included
        want = {json.dumps(list(k)) for k in keep_keys}
        keep = [json.dumps(list(c["key"])) in want for c in C]
        forced = []
    sel = [c for c, k in zip(C, keep) if k]
    if keep_keys is None:
        sel = drop_redundant(sel)
    uniq = []                                        # same callout twice from rounding noise (75 vs 75.001)
    for c in sel:
        if c["kind"] in ("dia", "rad") and any(u["kind"] == c["kind"] and abs(u["value"] - c["value"]) < 0.01 and
                                               (u["srcs"] & c["srcs"]) for u in uniq):
            continue
        uniq.append(c)
    sel = uniq
    dims, _, axes = to_specs(sel)
    base_dims = list(dims)
    if "src_angle" not in M["features"] and keep_keys is None:     # older model: add angled-wall dims by rule
        extra = F.get("incl") or dict(angles=[], corners=[])
        dims += extra["angles"]
        used = {(d["view"], d["kind"], round(d["value"], 2)) for d in dims if d["kind"] in ("h", "v")}
        tiers = {}
        for d in dims:
            if d["kind"] in ("h", "v") and d.get("at") is None:
                tiers[(d["view"], d["side"])] = max(tiers.get((d["view"], d["side"]), 0), d.get("tier", 0))
        for d in sorted(extra["corners"], key=lambda d: d["value"]):
            k = (d["view"], d["kind"], round(d["value"], 2))
            if k in used:
                continue
            used.add(k)
            tiers[(d["view"], d["side"])] = tiers.get((d["view"], d["side"]), 0) + 1
            dims.append(dict(d, tier=tiers[(d["view"], d["side"])]))
    n_rule = len(dims) - len(base_dims)
    part = dict(shape=comp, family=name, dims=dims, units=unit,
                centers=hole_centers(F), axes=axes, notes=[])
    try:                                              # labels moved by hand in the web app (see app.py)
        part["moves"] = json.load(open(os.path.join(folder, "moves.json"), encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        pass
    try:                                              # measurements added by hand in the web app (see app.py)
        added = json.load(open(os.path.join(folder, "added.json"), encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        added = []
    for ad in added:
        p1, p2 = tuple(ad["p1"]), tuple(ad["p2"])
        k = ad["kind"]
        val = abs(p2[0] - p1[0]) if k == "h" else abs(p2[1] - p1[1]) if k == "v" else math.dist(p1, p2)
        if val < 1e-6:
            continue
        d = dict(view=ad["view"], kind=k, p1=p1, p2=p2, value=val, name=ad["id"], added=True)
        if k in ("h", "v"):
            d["side"] = "below" if k == "h" else "right"
            d["tier"] = 1 + max([x.get("tier", 0) for x in dims if x.get("view") == d["view"] and x.get("side") == d["side"]
                                 and x["kind"] in ("h", "v")] or [0])
        dims.append(d)
    try:                                              # callout text typed in the web app: "M8 THREAD 20 DEEP"
        texts = json.load(open(os.path.join(folder, "texts.json"), encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        texts = {}
    for d in dims:
        t = texts.get(d.get("name"))
        if t:
            d["text"] = t.replace("<>", "")
            if d.get("side_alt"):
                d["side_alt"] = dict(d["side_alt"], text=d["text"])
    # an upright turned part's side view is its front view again: leave it out (as turned parts are drawn)
    on_right = any(x.get("view") == "right" for x in dims + part["centers"] + axes)
    if turned_axis(solid) == "z" and not on_right:
        part["skip_views"] = ("right",)
    os.makedirs(folder, exist_ok=True)
    dpi = 150                                         # sharp enough to read small values when zoomed in
    try:
        make_drawing(part, name, os.path.join(folder, "drawing.dxf"), os.path.join(folder, "drawing.png"), png_dpi=dpi)
    except Exception:                                # never lose a drawing to the rule-based extras
        part["dims"] = base_dims; n_rule = 0
        make_drawing(part, name, os.path.join(folder, "drawing.dxf"), os.path.join(folder, "drawing.png"), png_dpi=dpi)
    stale = os.path.join(folder, "bare_stale")
    if preview:                                       # the one-sheet copy catches up in finish_part
        open(stale, "w").close()
    else:
        make_drawing(dict(part), name, os.path.join(folder, "drawing_bare.dxf"), None, frame=False)
        if os.path.exists(stale):
            os.remove(stale)
    if not oriented:
        cq.exporters.export(shape, os.path.join(folder, "part.step"))
    info = dict(n_candidates=len(C), n_selected=len(sel), n_rule_dims=n_rule,
                selected=[dict(key=c["key"], prob=round(float(p), 3)) for c, p in zip(C, prob) if c in sel],
                forced_hole_dia=forced, turned=turned, complex=len(C) > 120, edited=keep_keys is not None)
    bb = solid.BoundingBox()
    info["dims"] = sorted(round(d, 2) for d in (bb.xlen, bb.ylen, bb.zlen))   # size as drawn (after squaring up)
    json.dump(info, open(os.path.join(folder, "selected.json"), "w"), indent=1)
    # every candidate, for the correction editor: what the model picked and what is drawn now
    cl = [dict(key=list(c["key"]), label=cand_label(c), prob=round(float(p), 3), model=bool(a), drawn=bool(k))
          for c, p, a, k in zip(C, prob, auto_keep, keep)]
    json.dump(cl, open(os.path.join(folder, "candidates.json"), "w", encoding="utf-8"), ensure_ascii=False)
    return F, info


def _part_solid(folder, M):
    """None when the part's analysis is still in memory (no need to read its STEP again)."""
    if _analysis_key(folder, M) in _ANALYSIS:
        return None
    shape = cq.importers.importStep(os.path.join(folder, "part.step"))
    return [s for v in shape.vals() for s in v.Solids()][0]


def redraw_part(out, item, keep_keys, M, rebuild=True, preview=False):
    """Redraw one part of a finished conversion with a person's dimension choice, then rebuild the PDFs.
    preview: quick redraw of the sheet only (for each tick in the correction list)."""
    report = json.load(open(os.path.join(out, "report.json"), encoding="utf-8"))
    p = next(p for p in report["parts"] if p["item"] == item)
    folder = os.path.join(out, p["folder"])
    _, info = draw_part(_part_solid(folder, M), p["name"], report["units"], M, folder, keep_keys=keep_keys,
                        oriented=True, preview=preview)
    p["selected"] = info["n_selected"]; p["edited"] = True
    json.dump(report, open(os.path.join(out, "report.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    if rebuild:
        rebuild_pdfs(out, report)
    return report


def finish_parts(out, report, M):
    """Parts redrawn as quick previews get their full-quality preview and one-sheet copy before the PDFs."""
    for p in report["parts"]:
        folder = os.path.join(out, p["folder"])
        if os.path.exists(os.path.join(folder, "bare_stale")):
            cands = json.load(open(os.path.join(folder, "candidates.json"), encoding="utf-8"))
            draw_part(_part_solid(folder, M), p["name"], report["units"], M, folder,
                      keep_keys=[c["key"] for c in cands if c["drawn"]], oriented=True)


def rebuild_pdfs(out, report):
    stem = os.path.basename(out); title = report.get("title") or stem.upper(); unit = report["units"]
    sheets = []
    if os.path.exists(os.path.join(out, "assembly.dxf")):
        sheets.append((os.path.join(out, "assembly.dxf"), f"Assembly — {title}"))
    for p in report["parts"]:
        sheets.append((os.path.join(out, p["folder"], "drawing.dxf"), f"Item {p['item']} — {p['name']} (qty {p['qty']})"))
    package_pdf(sheets, os.path.join(out, f"{stem}_drawings.pdf"), title, unit)
    bare = os.path.join(out, "assembly_bare.dxf")
    if os.path.exists(os.path.join(out, f"{stem}_one_sheet.pdf")) and os.path.exists(bare):
        items = [dict(item=p["item"], name=p["name"], desc=p["description"], solids=[None] * p["qty"])
                 for p in report["parts"]]
        one_sheet(items, [os.path.join(out, p["folder"]) for p in report["parts"]], bare,
                  os.path.join(out, f"{stem}_one_sheet.dxf"), os.path.join(out, f"{stem}_one_sheet.pdf"), title, unit)


def package_pdf(sheets, pdf_path, title, unit):
    """A3 drawing package, plotted like a CAD export: each sheet at the scale in its title block, line weights
    by layer, real dash patterns and real text (s2d.pdfout)."""
    from ezdxf import recover
    from matplotlib.backends.backend_pdf import PdfPages
    from s2d.drawing import DOCS
    from s2d.pdfout import sheet_figure, _setup
    plt = _setup()
    with PdfPages(pdf_path) as pdf:
        for n, (path, label) in enumerate(sheets, 1):
            doc = DOCS.pop(os.path.abspath(path), None) or recover.readfile(path)[0]
            fig = sheet_figure(doc)
            fig.text(0.012, 0.006, label, fontsize=7, color="#444", family="DejaVu Sans")
            fig.text(0.988, 0.006, f"{title}  ·  Sheet {n} of {len(sheets)}", ha="right", fontsize=7, color="#444",
                     family="DejaVu Sans")
            pdf.savefig(fig); plt.close(fig)
        pdf.infodict()["Title"] = f"{title} drawings"


def one_sheet(items, part_dirs, asm_bare, out_dxf, out_pdf, title, unit):
    n = len(items)
    rows_tbl = n + 1
    tbl_h = rows_tbl * 6 + 18
    cells = [dict(dxf=asm_bare, box=(10, 10, 210, 287), label=f"ASSEMBLY  {title}")]
    x0, x1, y_top, y_bot = 212, 410, 287, 12 + tbl_h
    cols = 2; nrows = math.ceil(n / cols); h = (y_top - y_bot) / nrows
    for i, it in enumerate(items):
        r, c = divmod(i, cols)
        last_alone = (i == n - 1 and n % 2 == 1)
        cx0 = x0 if (c == 0 or last_alone) else (x0 + x1) / 2 + 1
        cx1 = x1 if (c == 1 or last_alone) else (x0 + x1) / 2 - 1
        cy1 = y_top - r * h; cy0 = cy1 - h + 2
        cells.append(dict(dxf=os.path.join(part_dirs[i], "drawing_bare.dxf"), box=(cx0, cy0, cx1, cy1),
                          label=f"ITEM {it['item']}  {it['name']}  (QTY {len(it['solids'])})"))
    bom = [(it["item"], len(it["solids"]), it["name"], it["desc"]) for it in items]
    compose(cells, out_dxf, parts=bom, table_box=(x0, 10, x1, 10 + tbl_h),
            title_lines=[f"{title}  ASSEMBLY & PART DRAWINGS",
                         f"UNITS: {unit.upper()}   SCALE: NTS   THIRD ANGLE PROJECTION",
                         "DIMENSIONS AUTO-SELECTED: REVIEW BEFORE RELEASE"])
    render(out_dxf, out_pdf)


def convert(path, out_root, M, units=None):
    t0 = time.time()
    stem = safe(os.path.splitext(os.path.basename(path))[0])
    out = os.path.join(out_root, stem); os.makedirs(os.path.join(out, "parts"), exist_ok=True)
    notes = []
    if path.lower().endswith(NATIVE):      # NX .prt, IGES: turn it into STEP first
        tmp = tempfile.mkdtemp(prefix="prt2step_")
        try:
            step, notes = to_step(path, tmp)
            named, unit = read_parts(step, units)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    else:
        named, unit = read_parts(path, units)
    unit_mm = {"inch": 25.4, "foot": 304.8, "mm": 1.0, "cm": 10.0, "m": 1000.0}[unit]
    groups = group_parts(named, unit_mm)
    report = dict(file=os.path.basename(path), units=unit, solids=len(named), unique_parts=0, parts=[], skipped=[], warnings=list(notes))
    items, part_dirs, sheets = [], [], []
    for g in groups:
        if g["skipped"]:
            report["skipped"].append(dict(name=g["name"], qty=len(g["solids"]), size=[nice(v) for v in g["dims"]], reason=g["skipped"]))
            continue
        item = len(items) + 1
        folder = os.path.join(out, "parts", f"{item:02d}_{safe(g['name'])}")
        try:
            F, info = draw_part(g["solids"][0], g["name"], unit, M, folder)
        except Exception as e:
            report["warnings"].append(f"{g['name']}: could not draw ({type(e).__name__}: {e})")
            continue
        it = dict(item=item, name=g["name"], desc=describe(F, info.get("dims") or g["dims"]), solids=g["solids"])
        if info.get("turned") and str(info["turned"]).startswith("squared up"):
            report["warnings"].append(f"{g['name']}: {str(info['turned']).split(';')[0]}, so it is drawn straight")
        items.append(it); part_dirs.append(folder)
        sheets.append((os.path.join(folder, "drawing.dxf"), f"Item {item} — {g['name']} (qty {len(g['solids'])})"))
        report["parts"].append(dict(item=item, name=g["name"], qty=len(g["solids"]), description=it["desc"],
                                    candidates=info["n_candidates"], selected=info["n_selected"],
                                    review_needed=info["complex"], folder=os.path.relpath(folder, out)))
        if info["complex"]:
            report["warnings"].append(f"{g['name']}: complex part ({info['n_candidates']} candidate dimensions) - drawing needs manual cleanup")
    report["unique_parts"] = len(items)
    if not items:
        raise RuntimeError("no drawable parts found")
    is_assembly = len(items) > 1 or len(items[0]["solids"]) > 1
    title = safe(os.path.splitext(os.path.basename(path))[0]).upper()
    report["title"] = title
    if is_assembly:
        make_assembly_drawing(items, os.path.join(out, "assembly.dxf"), None, title=title, units=unit,
                              sheet=f"1 OF {len(items) + 1}")
        sheets.insert(0, (os.path.join(out, "assembly.dxf"), f"Assembly — {title}"))
    package_pdf(sheets, os.path.join(out, f"{stem}_drawings.pdf"), title, unit)
    if is_assembly and 2 <= len(items) <= 8:
        bare = os.path.join(out, "assembly_bare.dxf")
        make_assembly_drawing(items, bare, None, title=title, units=unit, frame=False, iso_pos="above")
        one_sheet(items, part_dirs, bare, os.path.join(out, f"{stem}_one_sheet.dxf"), os.path.join(out, f"{stem}_one_sheet.pdf"), title, unit)
    elif is_assembly and len(items) > 8:
        report["warnings"].append(f"{len(items)} unique parts: too many for one sheet, see the multi-page PDF")
    with open(os.path.join(out, "bom.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(["item", "qty", "name", "description", f"units"])
        for it in items: w.writerow([it["item"], len(it["solids"]), it["name"], it["desc"], unit])
    report["seconds"] = round(time.time() - t0, 1)
    json.dump(report, open(os.path.join(out, "report.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    return out, report


def main():
    ap = argparse.ArgumentParser(description="STEP file -> engineering drawings (DXF + PDF)")
    ap.add_argument("files", nargs="+", help=".stp / .step files, IGES .igs / .iges files, or Siemens NX .prt files")
    ap.add_argument("-o", "--out", default="drawings_out", help="output folder (default: drawings_out)")
    ap.add_argument("--units", choices=["mm", "inch", "cm", "m"], help="override the units declared in the file")
    ap.add_argument("--model", default=os.path.join(HERE, "models", "selector_combined.joblib"))
    a = ap.parse_args()
    M = joblib.load(a.model)
    force = (a.units, {"inch": 25.4, "mm": 1.0, "cm": 10.0, "m": 1000.0}[a.units]) if a.units else None
    for f in a.files:
        print(f"\n▶ {f}")
        try:
            out, r = convert(f, a.out, M, force)
        except Exception as e:
            print(f"  ✗ failed: {type(e).__name__}: {e}"); continue
        print(f"  units {r['units']} · {r['solids']} solids · {r['unique_parts']} unique parts · {r['seconds']} s")
        for p in r["parts"]:
            print(f"    {p['item']:>2}. {p['name']}  x{p['qty']}  — {p['description']}  ({p['selected']} dims)")
        for s in r["skipped"]:
            print(f"    skipped: {s['name']} x{s['qty']} ({s['reason']})")
        for w in r["warnings"]:
            print(f"    ! {w}")
        print(f"  → {out}")


if __name__ == "__main__":
    main()
