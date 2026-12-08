"""Turn a part (shape + dimension specs) into a dimensioned third-angle drawing (DXF + PNG)."""
import json, math, os, time
_DEBUG = bool(os.environ.get('S2D_DEBUG'))
import cadquery as cq
import ezdxf
import ezdxf.render.dim_curved as _dc

_fit0 = _dc._CurvedDimensionLine.setup_text_and_arrow_fitting


def _fit(self):
    # our angle text sits horizontally beside the arc, so only the arrows need room on it
    _fit0(self)
    self.arrows_outside = not _dc.fits_into_arc_span(2.2 * self.arrows.arrow_size, self.dim_line_radius,
                                                      self.arc_angle_span_rad)


_dc._CurvedDimensionLine.setup_text_and_arrow_fitting = _fit


def _patch_mpl_backend():
    """ezdxf calls ax.scatter for every batch of lines even when there are no zero-length dots; skip those calls."""
    from ezdxf.addons.drawing import matplotlib as _m
    if getattr(_m.MatplotlibBackend, "_s2d_fast", False):
        return

    def draw_solid_lines(self, lines, properties):
        color = properties.color
        lineweight = self.get_lineweight(properties)
        _lines, px, py = [], [], []
        z = self._get_z()
        for s_, e_ in lines:
            if s_.isclose(e_):
                px.append(s_.x); py.append(s_.y)
            else:
                _lines.append(((s_.x, s_.y), (e_.x, e_.y)))
        if px:
            self.ax.scatter(px, py, s=_m.SCATTER_POINT_SIZE, c=color, zorder=z)
        if _lines:
            self.ax.add_collection(_m.LineCollection(_lines, linewidths=lineweight, color=color, zorder=z, capstyle="butt"))

    _m.MatplotlibBackend.draw_solid_lines = draw_solid_lines
    _m.MatplotlibBackend._s2d_fast = True


try:
    _patch_mpl_backend()
except Exception:                       # never let a speed-up break drawing
    pass

DOCS = {}                               # dxf path -> document just written (saves re-reading it for the PDF)
QUALITY = {}                            # part id -> clashes left on its last drawing (text on text, lines, edges)
from ezdxf.enums import TextEntityAlignment
from OCP.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
from OCP.HLRAlgo import HLRAlgo_Projector
from OCP.gp import gp_Ax2, gp_Pnt, gp_Dir
from OCP.BRepLib import BRepLib

VIEW_NAMES = {"front": "FRONT VIEW", "top": "TOP VIEW", "right": "RIGHT VIEW", "iso": "ISOMETRIC VIEW"}
LABEL_ROOM = 2.4                 # text heights left under each view for its name

# view direction (towards viewer) and x direction of the 2D view
VIEWS = {
    "front": ((0, -1, 0), (1, 0, 0)),   # 2D = (x, z)
    "top":   ((0, 0, 1), (1, 0, 0)),    # 2D = (x, y)
    "right": ((1, 0, 0), (0, 1, 0)),    # 2D = (y, z)
    "iso":   ((1, -1, 1), (1, 1, 0)),
}


def _edges(comp):
    if comp is None or comp.IsNull():
        return []
    BRepLib.BuildCurves3d_s(comp)
    return cq.Shape.cast(comp).Edges()


def project_fast(shape, view):
    """Mesh-based hidden-line removal: much faster for big assemblies, visually the same at drawing scale."""
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.HLRBRep import HLRBRep_PolyAlgo, HLRBRep_PolyHLRToShape
    d, x = VIEWS[view]
    bb = shape.BoundingBox()
    BRepMesh_IncrementalMesh(shape.wrapped, max(bb.xlen, bb.ylen, bb.zlen) / 800, False, 0.3, True)
    algo = HLRBRep_PolyAlgo(shape.wrapped)
    algo.Projector(HLRAlgo_Projector(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(*d), gp_Dir(*x))))
    algo.Update()
    h = HLRBRep_PolyHLRToShape(); h.Update(algo)
    vis = _edges(h.VCompound()) + _edges(h.OutLineVCompound())
    hid = _edges(h.HCompound()) + _edges(h.OutLineHCompound())
    return vis, hid


def _stacked_rings(shape, n=40):
    """True if at least n cylinder faces share one axis: a thread modelled as rings. Exact hidden-line removal
    takes minutes on these (every ring hides behind every other); the mesh method takes seconds."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    axes = {}
    for f in shape.Faces():
        if f.geomType() != "CYLINDER":
            continue
        ax = BRepAdaptor_Surface(f.wrapped).Cylinder().Axis()
        d, p = ax.Direction(), ax.Location()
        d = (d.X(), d.Y(), d.Z())
        if max(d, key=abs) < 0:
            d = tuple(-c for c in d)
        t = p.X() * d[0] + p.Y() * d[1] + p.Z() * d[2]             # the axis line's point nearest the origin
        q = (p.X() - t * d[0], p.Y() - t * d[1], p.Z() - t * d[2])
        k = tuple(round(c, 3) for c in d) + tuple(round(c, 2) for c in q)
        axes[k] = axes.get(k, 0) + 1
        if axes[k] >= n:
            return True
    return False


def project(shape, view, fast=None):
    if fast is None:
        fast = len(shape.Faces()) > 1500 or _stacked_rings(shape)
    if fast:
        return project_fast(shape, view)
    d, x = VIEWS[view]
    algo = HLRBRep_Algo()
    algo.Add(shape.wrapped)
    algo.Projector(HLRAlgo_Projector(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(*d), gp_Dir(*x))))
    algo.Update(); algo.Hide()
    h = HLRBRep_HLRToShape(algo)
    vis = _edges(h.VCompound()) + _edges(h.OutLineVCompound())
    hid = _edges(h.HCompound()) + _edges(h.OutLineHCompound())
    return vis, hid


def edge_geom(e):
    """Return ('circle', c, r) / ('line', p1, p2) / ('poly', pts) in 2D."""
    gt = e.geomType()
    if gt == "LINE":
        a, b = e.startPoint(), e.endPoint()
        return ("line", (a.x, a.y), (b.x, b.y))
    if gt == "CIRCLE" and e.IsClosed():
        c = e.arcCenter(); return ("circle", (c.x, c.y), e.radius())
    n = 48 if gt in ("CIRCLE", "ELLIPSE") else 64
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    c = BRepAdaptor_Curve(e.wrapped)
    u0, u1 = c.FirstParameter(), c.LastParameter()
    pts = [c.Value(u0 + (u1 - u0) * i / n) for i in range(n + 1)]
    return ("poly", [(p.X(), p.Y()) for p in pts])


def _chain(geoms):
    """Join short lines meeting end to end into polylines. The mesh method returns a hidden curve as many tiny
    lines, each shorter than one dash, so drawn one by one a hidden line looks solid."""
    rk = lambda p: (round(p[0], 6), round(p[1], 6))
    lines = [g for g in geoms if g[0] == "line"]
    out = [g for g in geoms if g[0] != "line"]
    ends = {}
    for i, g in enumerate(lines):
        for p in (g[1], g[2]):
            ends.setdefault(rk(p), []).append(i)
    used = [False] * len(lines)

    def walk(pts, i):                         # extend pts from its last point while exactly two lines meet there
        while True:
            nxt = [j for j in ends[rk(pts[-1])] if not used[j]]
            if len(ends[rk(pts[-1])]) != 2 or not nxt:
                return
            j = nxt[0]; used[j] = True
            a, b = lines[j][1], lines[j][2]
            pts.append(b if rk(a) == rk(pts[-1]) else a)

    for i, g in enumerate(lines):
        if used[i]:
            continue
        used[i] = True
        pts = [g[1], g[2]]
        walk(pts, i)
        pts.reverse(); walk(pts, i)
        out.append(("line", pts[0], pts[1]) if len(pts) == 2 else ("poly", pts))
    return out


_PROJ = {}
SLOW_VIEW_SEC = 4.0     # an exact view slower than this: draw the part's other views the fast way


def _projected(shape):
    """2D edge geometry of the four views, computed once per shape (re-layout passes reuse it)."""
    key = id(shape)
    hit = _PROJ.get(key)
    if hit and hit[0] is shape:
        return hit[1]
    proj = {}
    fast = len(shape.Faces()) > 1500 or _stacked_rings(shape)
    for v in VIEWS:
        t0 = time.time()
        vis, hid = project(shape, v, fast=fast)
        slow = not fast and time.time() - t0 > SLOW_VIEW_SEC
        vg, seen = [], set()
        for g in map(edge_geom, vis):
            gk = gkey(g)
            if gk not in seen:
                seen.add(gk); vg.append(g)
        hg = []
        for g in map(edge_geom, hid):   # drop hidden edges duplicated or covered by visible ones
            gk = gkey(g)
            if gk not in seen:
                seen.add(gk); hg.append(g)
        proj[v] = (vg, _chain(hg) if fast else hg)
        if slow:            # shapes no rule predicts (e.g. a true helix thread): the mesh method for the rest
            fast = True
    if len(_PROJ) > 32:
        _PROJ.clear()
    _PROJ[key] = (shape, proj)
    return proj


def _scale_geom(g, k):
    if g[0] == "line":
        return ("line", (g[1][0] * k, g[1][1] * k), (g[2][0] * k, g[2][1] * k))
    if g[0] == "circle":
        return ("circle", (g[1][0] * k, g[1][1] * k), g[2] * k)
    return ("poly", [(x * k, y * k) for x, y in g[1]])


def gkey(g, nd=3):
    """Direction-independent key so coincident edges are drawn once."""
    if g[0] == "line":
        return ("line",) + tuple(sorted([tuple(round(c, nd) for c in g[1]), tuple(round(c, nd) for c in g[2])]))
    if g[0] == "circle":
        return ("circle", round(g[1][0], nd), round(g[1][1], nd), round(g[2], nd))
    pts = [tuple(round(c, nd) for c in p) for p in g[1]]
    return ("poly",) + tuple(min(pts, pts[::-1]))


def bbox2d(geoms):
    xs, ys = [], []
    for g in geoms:
        if g[0] == "line":
            xs += [g[1][0], g[2][0]]; ys += [g[1][1], g[2][1]]
        elif g[0] == "circle":
            xs += [g[1][0] - g[2], g[1][0] + g[2]]; ys += [g[1][1] - g[2], g[1][1] + g[2]]
        else:
            xs += [p[0] for p in g[1]]; ys += [p[1] for p in g[1]]
    return min(xs), min(ys), max(xs), max(ys)


def _scaled(part, k):
    """Copy of the part with geometry and dimension anchors scaled by k (drawing scale k:1)."""
    S = lambda p: (p[0] * k, p[1] * k)
    dims = []
    for d in part["dims"]:
        d = dict(d)
        for f in ("p1", "p2", "c", "vertex", "p_line", "p_ref"):
            if f in d:
                d[f] = S(d[f])
        for f in ("r", "at"):
            if d.get(f) is not None:
                d[f] = d[f] * k
        dims.append(d)
    centers = [dict(c, c=S(c["c"]), r=c["r"] * k) for c in part.get("centers", [])]
    axes = []
    for a in part.get("axes", []):
        a = dict(a)
        for f in ("p1", "p2", "center"):
            if f in a:
                a[f] = S(a[f])
        if "circle" in a:
            a["circle"] *= k
        axes.append(a)
    shape = part["shape"].val() if hasattr(part["shape"], "val") else part["shape"]
    return dict(part, shape=shape, dims=dims, centers=centers, axes=axes)     # views are scaled in 2D


def drawing_scale(size, units):
    mm = size * {"inch": 25.4, "cm": 10.0, "m": 1000.0, "foot": 304.8}.get(units, 1.0)
    return 5 if mm < 20 else 2 if mm < 50 else 1


def make_drawing(part, part_id, dxf_path, png_path=None, frame=True, _shift=None, _depth=0, png_dpi=150, _cache=None):
    part_in = part
    shift = _shift or {}
    # what a re-spaced pass can reuse: the projected views, and each dimension position's rendered geometry
    cache = _cache if _cache is not None else {}
    shape = part["shape"].val() if hasattr(part["shape"], "val") else part["shape"]
    bb0 = shape.BoundingBox()
    size = max(bb0.xlen, bb0.ylen, bb0.zlen)
    SCL = part.get("scale") or drawing_scale(size, part.get("units", "mm"))
    shape0 = shape
    if SCL != 1:
        part = _scaled(part, SCL); shape = part["shape"]; size *= SCL
    th = max(2.5, round(size / 28, 1))         # text height
    gap = 9 * th                               # spacing between views (room for dims)
    sp = 2.6 * th                              # spacing between dimension tiers
    # all text reads horizontally, so a stack of vertical dimensions needs room for the widest value
    def _w(d):
        t = (d.get("text") or "<>").replace("<>", f'{d["value"]:g}')
        return len(t) * 0.68 * th
    vdims = [d for d in part["dims"] if d["kind"] == "v"]
    spv = max(sp, max((_w(d) for d in vdims), default=0) + 1.2 * th)
    vt = max((d.get("tier", 1) for d in vdims if d.get("at") is None), default=0)
    gapx = gap + vt * (spv - sp)

    proj = cache.get("proj")
    if proj is None:
        proj = _projected(shape0)
        if SCL != 1:
            proj = {v: ([_scale_geom(g, SCL) for g in vg], [_scale_geom(g, SCL) for g in hg]) for v, (vg, hg) in proj.items()}
        cache["proj"] = proj
    # views left out (a turned part's side view repeats its front view)
    views = [v for v in VIEWS if v not in part.get("skip_views", ())]
    bb = {v: bbox2d(proj[v][0] + proj[v][1]) for v in views}

    # third-angle layout: top above front, right to the right of front, iso top-right
    off = {"front": (0.0, 0.0)}
    off["top"] = (0.0, bb["front"][3] - bb["top"][1] + gap)
    if "right" in bb:
        off["right"] = (bb["front"][2] - bb["right"][0] + gapx, 0.0)
    off["iso"] = (bb["front"][2] - bb["iso"][0] + gapx, bb["front"][3] - bb["iso"][1] + gap)
    for v_, (dx_, dy_) in shift.items():          # extra room found necessary on an earlier pass
        if v_ in off:
            off[v_] = (off[v_][0] + dx_, off[v_][1] + dy_)
    # align top view x-extents with front, right view z with front (same projection => automatic)

    doc = ezdxf.new("R2010", setup=True)
    doc.header["$LTSCALE"] = max(0.4, size / 90)
    doc.header["$INSUNITS"] = 4  # set from the part's units with the title block
    for name, color, lt, lw in [("VISIBLE", 7, "CONTINUOUS", 50), ("HIDDEN", 8, "DASHED2", 25),
                                ("CENTER", 1, "CENTER2", 18), ("DIM", 5, "CONTINUOUS", 18),
                                ("TEXT", 7, "CONTINUOUS", 25), ("BORDER", 7, "CONTINUOUS", 50)]:
        doc.layers.add(name, color=color, linetype=lt, lineweight=lw)
    msp = doc.modelspace()
    # closed filled arrowheads (dimblk "" with no tick size), as on most mechanical drawings
    ds = dict(dimblk="", dimblk1="", dimblk2="", dimldrblk="", dimtsz=0, dimtxt=th, dimasz=th * 0.9, dimexo=th * 0.4, dimexe=th * 0.5, dimgap=th * 0.35,
              dimdec=2, dimzin=8, dimdsep=ord('.'), dimlfac=1.0 / SCL, dimtih=1, dimtoh=1, dimclrd=5, dimclre=5, dimclrt=7)

    def _drop(dr):
        name = dr.dimension.dxf.geometry
        msp.delete_entity(dr.dimension)
        if name in doc.blocks:
            doc.blocks.delete_block(name, safe=False)

    def T(view, p):
        o = off[view]; return (p[0] + o[0], p[1] + o[1])

    for v in views:
        # the 3D view shows the part's shape at a glance: without hidden lines, as on most drawings
        for layer, geoms in (("VISIBLE", proj[v][0]), ("HIDDEN", proj[v][1] if v != "iso" else [])):
            for g in geoms:
                a = {"layer": layer}
                if g[0] == "line":
                    msp.add_line(T(v, g[1]), T(v, g[2]), dxfattribs=a)
                elif g[0] == "circle":
                    msp.add_circle(T(v, g[1]), g[2], dxfattribs=a)
                else:
                    msp.add_lwpolyline([T(v, p) for p in g[1]], dxfattribs=dict(a, flags=128))  # dashes run on

    # centre marks and centre lines
    for c in part.get("centers", []):
        (x, y), r = T(c["view"], c["c"]), c["r"]; e = r + th * 0.8
        msp.add_line((x - e, y), (x + e, y), dxfattribs={"layer": "CENTER"})
        msp.add_line((x, y - e), (x, y + e), dxfattribs={"layer": "CENTER"})
    for a in part.get("axes", []):
        if "circle" in a:
            msp.add_circle(T(a["view"], a.get("center", (0, 0))), a["circle"], dxfattribs={"layer": "CENTER"})
        else:
            msp.add_line(T(a["view"], a["p1"]), T(a["view"], a["p2"]), dxfattribs={"layer": "CENTER"})

    # dimensions: each one is tried in a few positions; the first whose text collides with nothing wins
    def build(dm):
        v = dm["view"]; x0, y0, x1, y1 = bb[v]
        if dm["kind"] in ("h", "v"):
            p1, p2 = T(v, dm["p1"]), T(v, dm["p2"])
            if dm["kind"] == "h":
                if dm.get("at") is not None:
                    yb = dm["at"] + off[v][1]
                else:
                    yb = (y0 - dm["tier"] * sp if dm["side"] == "below" else y1 + dm["tier"] * sp) + off[v][1]
                base, angle = ((p1[0] + p2[0]) / 2, yb), 0
                meas = abs(p2[0] - p1[0])
            else:
                if dm.get("at") is not None:
                    xb = dm["at"] + off[v][0]
                else:
                    xb = (x0 - dm["tier"] * spv if dm["side"] == "left" else x1 + dm["tier"] * spv) + off[v][0]
                base, angle = (xb, (p1[1] + p2[1]) / 2), 90
                meas = abs(p2[1] - p1[1])
            assert abs(meas / SCL - dm["value"]) < 1e-3, (part_id, dm["name"], meas / SCL, dm["value"])
            kw = {}
            vt_ = {"dimtad": 0} if dm["kind"] == "v" else {}      # horizontal text centred in a vertical dim line
            tm = 0
            if dm["kind"] == "v" and meas < 1.8 * th:      # value taller than the gap: text beside the dim line
                o_ = (_w(dm) / 2 + 0.6 * th) * (-1 if dm["side"] == "left" else 1)
                kw["location"] = (base[0] + o_, base[1] + dm.get("shift", 0)); tm = 2
            elif dm.get("shift"):
                kw["location"] = (base[0] + dm["shift"], base[1]) if angle == 0 else (base[0], base[1] + dm["shift"])
            d = msp.add_linear_dim(base=base, p1=p1, p2=p2, angle=angle, text=dm.get("text") or "<>",
                                   override=dict(ds, dimtmove=tm, **vt_) if kw else dict(ds, **vt_), dxfattribs={"layer": "DIM"}, **kw)
        elif dm["kind"] == "dia":
            assert abs(2 * dm["r"] / SCL - dm["value"]) < 1e-3
            txt = (dm.get("text") or "<>").replace("Ø<>", "<>")
            if len(txt) > 8:                 # long callout: leader out of the view, horizontal text
                left = dm.get("dir", "left") == "left"
                a_ = dm["angle"] if (math.cos(math.radians(dm["angle"])) < 0) == left else 180 - dm["angle"]
                if dm.get("down"):
                    a_ = -a_ if math.sin(math.radians(a_)) > 0 else a_
                elif dm.get("up"):
                    a_ = -a_ if math.sin(math.radians(a_)) < 0 else a_
                cx, cy = T(v, dm["c"]); ux, uy = math.cos(math.radians(a_)), math.sin(math.radians(a_))
                bx0, by0, bx1, by1 = x0 + off[v][0], y0 + off[v][1], x1 + off[v][0], y1 + off[v][1]
                tx = ((bx1 if ux > 0 else bx0) - cx) / ux if abs(ux) > 1e-6 else 1e9
                ty = ((by1 if uy > 0 else by0) - cy) / uy if abs(uy) > 1e-6 else 1e9
                t = min(tx, ty) + 2.5 * th
                loc = dm["loc"] if dm.get("loc") else (cx + t * ux, cy + t * uy)
                k = dm.get("stack", 0)
                if k:                                # stack further callouts above/below the first one
                    loc = (loc[0], loc[1] + (k if (uy >= 0 or dm.get("loc")) else -k) * 2.6 * th)
                d = msp.add_diameter_dim(center=(cx, cy), radius=dm["r"], location=loc, text=txt,
                                         override=dict(ds, dimtoh=1, dimtix=0), dxfattribs={"layer": "DIM"})
            else:                            # short callout: leader out of the circle, horizontal text
                cx, cy = T(v, dm["c"]); ux, uy = math.cos(math.radians(dm["angle"])), math.sin(math.radians(dm["angle"]))
                t = dm["r"] + (2.0 + dm.get("push", 0)) * th
                d = msp.add_diameter_dim(center=(cx, cy), radius=dm["r"], location=(cx + t * ux, cy + t * uy),
                                         text=txt, override=dict(ds, dimtoh=1, dimtix=0), dxfattribs={"layer": "DIM"})
        elif dm["kind"] == "ang":
            c = T(v, dm["vertex"]); pa = T(v, dm["p_line"]); pb = T(v, dm["p_ref"])
            if (pa[0] - c[0]) * (pb[1] - c[1]) - (pa[1] - c[1]) * (pb[0] - c[0]) < 0:
                pa, pb = pb, pa                      # ezdxf measures counter-clockwise p1 -> p2
            ua = math.atan2(pa[1] - c[1], pa[0] - c[0]); ub = math.atan2(pb[1] - c[1], pb[0] - c[0])
            if ub < ua:
                ub += 2 * math.pi
            mid = (ua + ub) / 2
            base = (c[0] + dm["r"] * math.cos(mid), c[1] + dm["r"] * math.sin(mid))
            val = f'{dm["value"]:.1f}'.rstrip("0").rstrip(".") + "°"
            txt = (dm.get("text") or "<>").replace("<>", val)
            if dm.get("loc"):                        # busy corner: the value outside, on a leader from the arc
                d = msp.add_angular_dim_3p(base=base, center=c, p1=pa, p2=pb, text=txt, location=dm["loc"],
                                           override=dict(ds, dimtmove=1), dxfattribs={"layer": "DIM"})
            else:
                d = msp.add_angular_dim_3p(base=base, center=c, p1=pa, p2=pb, text=txt,
                                           override=ds, dxfattribs={"layer": "DIM"})
        elif dm.get("outside"):              # convex arc: text outside the part, leader onto the arc
            cx, cy = T(v, dm["c"]); ux, uy = math.cos(math.radians(dm["angle"])), math.sin(math.radians(dm["angle"]))
            bx0, by0, bx1, by1 = x0 + off[v][0], y0 + off[v][1], x1 + off[v][0], y1 + off[v][1]
            tx = ((bx1 if ux > 0 else bx0) - cx) / ux if abs(ux) > 1e-6 else 1e9
            ty = ((by1 if uy > 0 else by0) - cy) / uy if abs(uy) > 1e-6 else 1e9
            t = max(min(tx, ty), dm["r"]) + (1.5 + dm.get("push", 0)) * th
            d = msp.add_radius_dim(center=(cx, cy), radius=dm["r"], location=(cx + t * ux, cy + t * uy),
                                   text=(dm.get("text") or "<>").replace("R<>", "<>"),
                                   override=dict(ds, dimtoh=1, dimtix=0), dxfattribs={"layer": "DIM"})
        elif dm.get("inside") and dm["r"] > 2.2 * th:   # concave arc with room: text in the hollow, just off the arc
            cx, cy = T(v, dm["c"]); ux, uy = math.cos(math.radians(dm["angle"])), math.sin(math.radians(dm["angle"]))
            # the text must sit between the centre and the arc (on the arc's side), or the arrow lands on the far
            # side of the circle where there is no arc; big arcs keep it close to the arc, not out at the centre
            s_ = max(0.35 * dm["r"], dm["r"] - (3.5 + 2.5 * dm.get("push", 0)) * th)
            d = msp.add_radius_dim(center=(cx, cy), radius=dm["r"], location=(cx + s_ * ux, cy + s_ * uy),
                                   text=(dm.get("text") or "<>").replace("R<>", "<>"),
                                   override=dict(ds, dimtih=1, dimtix=1), dxfattribs={"layer": "DIM"})
        else:                                  # leader from outside the arc, horizontal text
            cx, cy = T(v, dm["c"]); ux, uy = math.cos(math.radians(dm["angle"])), math.sin(math.radians(dm["angle"]))
            t = dm["r"] + (2.0 + dm.get("push", 0)) * th
            d = msp.add_radius_dim(center=(cx, cy), radius=dm["r"], location=(cx + t * ux, cy + t * uy),
                                   text=(dm.get("text") or "<>").replace("R<>", "<>"),
                                   override=dict(ds, dimtoh=1, dimtix=0), dxfattribs={"layer": "DIM"})
        return d


    def tw(dm):                                       # rough text width
        return max(2, len(str(dm.get("text") or "")) + len(f'{dm["value"]:g}')) * 0.62 * th

    def variants(dm):
        k = dm["kind"]
        if k in ("h", "v"):
            w = tw(dm)
            if k == "v":            # the value reads across a vertical line: slide it by its height, within the span
                half = abs(dm["p2"][1] - dm["p1"][1]) / 2 - 2.1 * th     # clear of the arrowheads
                steps = [f * th for f in (1.3, -1.3, 2.6, -2.6, 3.9, -3.9, 5.2, -5.2) if abs(f) * th <= half]
                end = abs(dm["p2"][1] - dm["p1"][1]) / 2 + 1.8 * th          # or just past an arrow, outside
                steps += [end, -end]
            else:
                out_ = abs(dm["p2"][0] - dm["p1"][0]) / 2 + w / 2 + 1.6 * th    # past an arrow, for a narrow span
                steps = [0.9 * w, -0.9 * w, 1.8 * w, -1.8 * w, out_, -out_]
            out = [dm] + [dict(dm, shift=s_) for s_ in steps]
            if dm.get("at") is None:
                out += [dict(dm, tier=dm["tier"] + 1)] + [dict(dm, tier=dm["tier"] + 1, shift=s_) for s_ in steps[:2]]
            return out
        if k == "ang":
            out = [dict(dm, r=dm["r"] * f) for f in (1.0, 0.7, 1.35, 1.7, 0.5, 2.2, 2.8, 0.35)]
            # or the value outside the view, on a leader: away from the corner, past the view's edge
            v = dm["view"]; c = T(v, dm["vertex"]); pa = T(v, dm["p_line"]); pb = T(v, dm["p_ref"])
            ua = math.atan2(pa[1] - c[1], pa[0] - c[0]); ub = math.atan2(pb[1] - c[1], pb[0] - c[0])
            bis = math.atan2(math.sin(ua) + math.sin(ub), math.cos(ua) + math.cos(ub))
            X0, Y0 = bb[v][0] + off[v][0], bb[v][1] + off[v][1]; X1, Y1 = bb[v][2] + off[v][0], bb[v][3] + off[v][1]
            for gap_ in (2.5, 5.0):
                for da in (0, 25, -25, 50, -50, 75, -75, 100, -100):
                    a_ = bis + math.pi + math.radians(da); ux, uy = math.cos(a_), math.sin(a_)
                    tx = ((X1 if ux > 0 else X0) - c[0]) / ux if abs(ux) > 1e-6 else 1e9
                    ty = ((Y1 if uy > 0 else Y0) - c[1]) / uy if abs(uy) > 1e-6 else 1e9
                    t = max(min(tx, ty), 0) + gap_ * th
                    out.append(dict(dm, loc=(c[0] + t * ux, c[1] + t * uy)))
            return out
        if k == "dia" and len((dm.get("text") or "<>").replace("Ø<>", "<>")) > 8:
            x0_, _, x1_, _ = bb[dm["view"]]               # nearer side of the view first: shorter leader
            dirs = ("left", "right") if dm["c"][0] < (x0_ + x1_) / 2 else ("right", "left")
            col = column(dm["view"]).get(dm["name"])      # its slot in the view's callout column
            first = [dict(dm, loc=col[0], c=col[1], stack=j) for j in (0, 1, -1)] if col else []
            return first + [dict(dm, stack=j, dir=s, **o) for s in dirs for o in ({}, {"down": 1}, {"up": 1})
                            for j in (0, 1, -1, 2, -2)]
        if dm.get("outside") or (dm.get("inside") and dm["r"] > 2.2 * th):
            return [dict(dm, angle=dm["angle"] + da, push=p) for p in (0, 1.5) for da in (0, 6, -6, 12, -12, 20, -20, 30, -30)]
        if k == "rad":                                  # aim at where the arc is actually drawn
            a0 = arc_angle(dm)
            if a0 is not None:
                return [dict(dm, angle=a0 + da, push=p) for p in (0, 2.0) for da in (0, 10, -10, 20, -20, 35, -35)]
        return [dict(dm, angle=dm["angle"] + da, push=p) for p in (0, 2.0) for da in (0, 30, -30, 60, -60, 90, -90, 135, -135, 180)]

    def on_geo(p, tol):                                 # is sheet point p on a drawn part edge?
        if not len(_AA):
            return True
        m = (_ALO[:, 0] <= p[0] + tol) & (_AHI[:, 0] >= p[0] - tol) & (_ALO[:, 1] <= p[1] + tol) & (_AHI[:, 1] >= p[1] - tol)
        if not m.any():
            return False
        A_, B_ = _AA[m], _AB[m]
        d_ = B_ - A_; w = np.array(p, float) - A_
        t_ = np.clip((w * d_).sum(1) / np.maximum((d_ * d_).sum(1), 1e-12), 0, 1)
        return bool((np.hypot(*(w - t_[:, None] * d_).T) < tol).any())

    def arc_angle(dm):
        """Direction from the centre to the middle of the drawn arc of this radius (None if none is drawn)."""
        v = dm["view"]; c = np.array(T(v, dm["c"])); r = dm["r"]
        X0, Y0 = bb[v][0] + off[v][0], bb[v][1] + off[v][1]; X1, Y1 = bb[v][2] + off[v][0], bb[v][3] + off[v][1]
        P = np.vstack([_AA, _AB]) if len(_AA) else np.zeros((0, 2))
        m = (P[:, 0] >= X0 - 1e-6) & (P[:, 0] <= X1 + 1e-6) & (P[:, 1] >= Y0 - 1e-6) & (P[:, 1] <= Y1 + 1e-6)
        P = P[m]; dist = np.hypot(*(P - c).T)
        P = P[np.abs(dist - r) < 2e-3 * r + 1e-3]
        if not len(P):
            return None
        u = (P - c) / r; mv = u.mean(0)
        if np.hypot(*mv) < 1e-6:
            return None
        a = math.atan2(mv[1], mv[0])
        # the mean of a wide arc may not be on it: snap to the nearest drawn point's direction
        ang = np.arctan2(u[:, 1], u[:, 0]); j = int(np.argmin(np.abs((ang - a + np.pi) % (2 * np.pi) - np.pi)))
        return math.degrees(ang[j])

    def parts_of(d):
        blk = doc.blocks.get(d.dimension.dxf.geometry)
        boxes, segs = [], []
        for e in blk:
            t = e.dxftype()
            if t in ("MTEXT", "TEXT"):
                ext = ezdxf.bbox.extents([e])
                if ext.has_data:
                    g = 0.2 * th
                    x0_, y0_, x1_, y1_ = ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y
                    try:
                        n = len(e.plain_text() if t == "MTEXT" else e.dxf.text)
                    except Exception:
                        n = 0
                    rot = abs((e.dxf.get("rotation", 0) or 0) % 180 - 90) < 45       # vertical text
                    want = n * 0.68 * th                     # rendered width runs wider than ezdxf's estimate
                    # ezdxf's estimate also wraps longer one-line values onto several lines: a value is one line
                    # (middle-attached, so centred where the estimate is centred)
                    if rot:
                        cy_ = (y0_ + y1_) / 2; y0_, y1_ = cy_ - want / 2, cy_ + want / 2
                        if (x1_ - x0_) > 1.3 * th:
                            cx_ = (x0_ + x1_) / 2; x0_, x1_ = cx_ - 0.6 * th, cx_ + 0.6 * th
                    else:
                        cx_ = (x0_ + x1_) / 2; x0_, x1_ = cx_ - want / 2, cx_ + want / 2
                        if (y1_ - y0_) > 1.3 * th:
                            cy_ = (y0_ + y1_) / 2; y0_, y1_ = cy_ - 0.6 * th, cy_ + 0.6 * th
                    boxes.append((x0_ - g, y0_ - g, x1_ + g, y1_ + g))
            elif t == "LINE":
                segs.append(((e.dxf.start.x, e.dxf.start.y), (e.dxf.end.x, e.dxf.end.y)))
        return boxes, segs

    def seg_hits_box(a, b, bx):
        x0_, y0_, x1_, y1_ = bx
        if max(a[0], b[0]) < x0_ or min(a[0], b[0]) > x1_ or max(a[1], b[1]) < y0_ or min(a[1], b[1]) > y1_:
            return False
        for t in (0.0, 0.2, 0.4, 0.5, 0.6, 0.8, 1.0):      # sampled test is plenty at drawing scale
            px, py = a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])
            if x0_ <= px <= x1_ and y0_ <= py <= y1_:
                return True
        return False

    def ovl(p, q):
        return max(0.0, min(p[2], q[2]) - max(p[0], q[0])) * max(0.0, min(p[3], q[3]) - max(p[1], q[1]))

    def _segs(which):                                   # part edges as segments (sheet coordinates)
        out_ = []
        for gv in views:
            for g in proj[gv][which]:
                pts = [g[1], g[2]] if g[0] == "line" else (
                    [(g[1][0] + g[2] * math.cos(t_ * math.pi / 8), g[1][1] + g[2] * math.sin(t_ * math.pi / 8)) for t_ in range(17)]
                    if g[0] == "circle" else g[1])
                pts = [T(gv, p_) for p_ in pts]
                out_ += list(zip(pts[:-1], pts[1:]))
        return out_

    import numpy as np
    geo = _segs(0)                                      # visible edges: what text and leaders must keep clear of
    _arr = lambda s, i: np.array([p[i] for p in s] or [(0.0, 0.0)][:0], dtype=float).reshape(-1, 2)
    _GA, _GB = _arr(geo, 0), _arr(geo, 1)
    _all = geo + _segs(1)                               # visible + hidden: where a radius arrow may land
    _AA, _AB = _arr(_all, 0), _arr(_all, 1)
    _ALO, _AHI = np.minimum(_AA, _AB), np.maximum(_AA, _AB)
    _GLO, _GHI = np.minimum(_GA, _GB), np.maximum(_GA, _GB)
    _TS = np.array([0.0, 0.2, 0.4, 0.5, 0.6, 0.8, 1.0])

    def geo_hits(bx):                                   # vectorised seg_hits_box over all part edges
        x0_, y0_, x1_, y1_ = bx
        m = (_GHI[:, 0] >= x0_) & (_GLO[:, 0] <= x1_) & (_GHI[:, 1] >= y0_) & (_GLO[:, 1] <= y1_)
        if not m.any():
            return 0
        a, b = _GA[m], _GB[m]
        px = a[:, :1] + _TS * (b[:, :1] - a[:, :1]); py = a[:, 1:] + _TS * (b[:, 1:] - a[:, 1:])
        return int(((px >= x0_) & (px <= x1_) & (py >= y0_) & (py <= y1_)).any(axis=1).sum())

    def _orient(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    def seg_cross(a, b, c, d):                          # proper crossing (touching ends do not count)
        return (_orient(a, b, c) * _orient(a, b, d) < 0) and (_orient(c, d, a) * _orient(c, d, b) < 0)

    def geo_cross(a, b):                                # how many part edges the segment a-b crosses
        if not len(_GA):
            return 0
        lo = np.minimum(a, b); hi = np.maximum(a, b)
        m = (_GHI[:, 0] >= lo[0]) & (_GLO[:, 0] <= hi[0]) & (_GHI[:, 1] >= lo[1]) & (_GLO[:, 1] <= hi[1])
        if not m.any():
            return 0
        c, d = _GA[m], _GB[m]
        o = lambda p, q, r: (q[..., 0] - p[..., 0]) * (r[..., 1] - p[..., 1]) - (q[..., 1] - p[..., 1]) * (r[..., 0] - p[..., 0])
        A, B = np.array(a, float), np.array(b, float)
        return int(((o(A, B, c) * o(A, B, d) < 0) & (o(c, d, A) * o(c, d, B) < 0)).sum())

    _cols = {}

    def column(v):
        """Callout positions for the view's long hole callouts: a column each side of the view (beyond the
        dimensions already placed there), holes left of the middle to the left, ordered by height so the
        leaders do not cross, spaced one text line apart and centred on the holes they point at."""
        if v in _cols:
            return _cols[v]
        x0_, y0_, x1_, y1_ = bb[v][0] + off[v][0], bb[v][1] + off[v][1], bb[v][2] + off[v][0], bb[v][3] + off[v][1]
        for q in by_view.get(v, []):
            x0_, x1_ = min(x0_, q[0]), max(x1_, q[2])
        out, s_ = {}, 2.8 * th
        longs = [d for d in part["dims"] if d["view"] == v and d["kind"] == "dia"
                 and len((d.get("text") or "<>").replace("Ø<>", "<>")) > 8]
        # a callout for a pattern ("4X ...") may point at any of its holes: take the one nearest a view edge
        pick = {}
        for d in longs:
            inst = [c["c"] for c in part.get("centers", []) if c["view"] == v and abs(c["r"] - d["r"]) < 1e-3 * d["r"] + 1e-6]
            inst = inst or [d["c"]]
            lx = min(inst, key=lambda p: (p[0], p[1])); rx = max(inst, key=lambda p: (p[0], -p[1]))
            pick[d["name"]] = (True, lx) if lx[0] - bb[v][0] <= bb[v][2] - rx[0] else (False, rx)
        for left in (True, False):
            g = sorted((d for d in longs if pick[d["name"]][0] == left), key=lambda d: pick[d["name"]][1][1])
            if not g:
                continue
            want = [T(v, pick[d["name"]][1])[1] for d in g]
            ys = []
            for w in want:
                ys.append(max(w, ys[-1] + s_) if ys else w)
            sh = sum(want) / len(want) - sum(ys) / len(ys)
            x = x0_ - 2.0 * th if left else x1_ + 2.0 * th
            for d, y in zip(g, ys):
                out[d["name"]] = ((x, y + sh), pick[d["name"]][1])
        _cols[v] = out
        return out

    by_view = {}
    # fixed-position dimensions first (their extension lines cannot move), movable callouts last
    order = {"h": 0, "v": 0, "ang": 1, "rad": 2, "dia": 2}
    view_boxes = [(bb[gv][0] + off[gv][0], bb[gv][1] + off[gv][1], bb[gv][2] + off[gv][0], bb[gv][3] + off[gv][1])
                  for gv in views]

    def is_free(dm):                                     # text that is meant to sit outside the views
        return dm.get("outside") or (dm["kind"] == "dia" and len((dm.get("text") or "<>").replace("Ø<>", "<>")) > 8)

    def gather(others):
        return ([q for it in others for q in it["boxes"]], [s for it in others for s in it["segs"]],
                [s for it in others if it["dm"]["kind"] in ("dia", "rad") or it["cand"].get("loc") for s in it["segs"]],
                [q for it in others for q in it.get("arrows", ())])

    def score_of(dm, cand, boxes, segs, others, tally=None, arrows=(), ctx=None):
        """How badly a dimension clashes with the part and with the other dimensions already drawn."""
        o_boxes, o_segs, o_lead, o_arr = ctx or gather(others)
        o_arrows = o_arr + list(arrows)
        t = tally if tally is not None else {}
        score = 0.0
        for bx in boxes:
            n = sum(1 for q in o_boxes if ovl(bx, q) > 0)
            score += sum(100.0 * (1 + ovl(bx, q)) for q in o_boxes if ovl(bx, q) > 0)
            m = sum(1 for a, b in o_segs if seg_hits_box(a, b, bx))   # another dimension's line through this text
            g = geo_hits(bx)                                           # a part edge through this text
            score += 6.0 * m + 4.0 * g
            t["text_on_text"] = t.get("text_on_text", 0) + n
            t["line_through_text"] = t.get("line_through_text", 0) + m
            t["edge_through_text"] = t.get("edge_through_text", 0) + g
            k = sum(1 for q in o_arrows if ovl(bx, q) > 0)              # an arrowhead touching this text
            score += 6.0 * k
            t["arrow_on_text"] = t.get("arrow_on_text", 0) + k
            if is_free(dm):
                score += sum(20.0 for q in view_boxes if ovl(bx, q) > 0)
        for a, b in segs:                                # this dimension's lines through the other text
            m = sum(1 for q in o_boxes if seg_hits_box(a, b, q))
            score += 6.0 * m
            t["line_through_text"] = t.get("line_through_text", 0) + m
        for q in arrows:                                 # this dimension's arrowheads on the other text
            k = sum(1 for bx in o_boxes if ovl(bx, q) > 0)
            score += 6.0 * k
            t["arrow_on_text"] = t.get("arrow_on_text", 0) + k
        if dm["kind"] == "rad":                          # the arrow must land on the drawn arc
            tip = T(cand["view"], (cand["c"][0] + cand["r"] * math.cos(math.radians(cand["angle"])),
                                   cand["c"][1] + cand["r"] * math.sin(math.radians(cand["angle"]))))
            if not on_geo(tip, 0.3 * th):
                score += 500.0
        if dm["kind"] in ("dia", "rad") or cand.get("loc"):   # leaders: no crossing other leaders, short across the part
            for a, b in segs:
                k = sum(1 for c_, e_ in o_segs if seg_cross(a, b, c_, e_))
                kl = sum(1 for c_, e_ in o_lead if seg_cross(a, b, c_, e_))   # leader over leader reads worst
                score += 4.0 * k + 8.0 * kl + 0.5 * geo_cross(a, b)
                t["leaders_crossing"] = t.get("leaders_crossing", 0) + kl
        return score

    def clip(a, b, bx):
        """Part of segment a-b inside box bx as (t0, t1), or None (Liang-Barsky)."""
        t0, t1 = 0.0, 1.0
        dx, dy = b[0] - a[0], b[1] - a[1]
        for p_, q_ in ((-dx, a[0] - bx[0]), (dx, bx[2] - a[0]), (-dy, a[1] - bx[1]), (dy, bx[3] - a[1])):
            if abs(p_) < 1e-12:
                if q_ < 0:
                    return None
                continue
            r_ = q_ / p_
            if p_ < 0:
                t0 = max(t0, r_)
            else:
                t1 = min(t1, r_)
            if t0 > t1:
                return None
        return t0, t1

    def open_text(d, boxes):
        """A dimension's own lines stop short of its value (ezdxf leaves no gap once the value is moved)."""
        blk = doc.blocks.get(d.dimension.dxf.geometry)
        for e in [e for e in blk if e.dxftype() == "LINE"]:
            a, b = (e.dxf.start.x, e.dxf.start.y), (e.dxf.end.x, e.dxf.end.y)
            pieces = [(0.0, 1.0)]
            for bx in boxes:
                c_ = clip(a, b, bx)
                if c_ is None or c_[1] - c_[0] < 1e-9:
                    continue
                pieces = [q for p0, p1 in pieces for q in ((p0, min(p1, c_[0])), (max(p0, c_[1]), p1)) if q[1] - q[0] > 1e-6]
            if pieces == [(0.0, 1.0)]:
                continue
            at = lambda t: (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
            attrs = e.dxfattribs(drop={"handle", "owner", "start", "end"})
            for p0, p1 in pieces:
                if math.dist(at(p0), at(p1)) > 0.3 * th:            # drop slivers left beside the value
                    blk.add_line(at(p0), at(p1), dxfattribs=attrs)
            blk.delete_entity(e)

    def arrows_of(d):
        """Where a dimension's arrowheads sit, as small boxes around their tips."""
        h_ = 0.55 * th
        return [(e.dxf.insert.x - h_, e.dxf.insert.y - h_, e.dxf.insert.x + h_, e.dxf.insert.y + h_)
                for e in doc.blocks.get(d.dimension.dxf.geometry) if e.dxftype() == "INSERT"]

    def render(cand):
        d = build(cand); d.render()
        for e in doc.blocks.get(d.dimension.dxf.geometry):     # every value reads horizontally
            if e.dxftype() in ("MTEXT", "TEXT") and abs(e.dxf.get("rotation", 0) or 0) > 1e-6:
                e.dxf.rotation = 0
        boxes, segs = parts_of(d)
        if cand["kind"] in ("h", "v") and cand.get("shift"):   # leader shelves under callouts stay
            open_text(d, boxes)
            boxes, segs = parts_of(d)
        return d, boxes, segs, arrows_of(d)

    # A position's geometry depends only on the position and its view's offset (a re-spaced pass moves views):
    # stored with the offset it was drawn at, and moved with the view if that has changed since.
    geo_cache = cache.setdefault("geo", {})

    def gkey(cand):
        return json.dumps(cand, sort_keys=True, default=str)

    def moved(g, o):
        o0, boxes, segs, arrows = g
        dx, dy = o[0] - o0[0], o[1] - o0[1]
        if dx == 0 and dy == 0:
            return boxes, segs, arrows
        mb = lambda q: (q[0] + dx, q[1] + dy, q[2] + dx, q[3] + dy)
        return ([mb(q) for q in boxes], [((a[0] + dx, a[1] + dy), (b[0] + dx, b[1] + dy)) for a, b in segs],
                [mb(q) for q in arrows])

    def materialize(it):
        """Draw the chosen position for real (positions are scored from cached geometry)."""
        if it["d"] is None:
            it["d"], it["boxes"], it["segs"], it["arrows"] = render(it["cand"])
        return it

    def place(dm, others):
        """Try the dimension's positions against what is drawn already; keep the one that clashes least."""
        best = None
        ctx = gather(others)
        for cand in variants(dm):
            o = off[cand["view"]]
            k = gkey(cand) + (repr(o) if cand.get("loc") else "")     # a set location is in sheet coordinates
            g = geo_cache.get(k)
            if g is None:
                d, boxes, segs, arrows = render(cand)
                geo_cache[k] = (o, boxes, segs, arrows)
            else:
                d = None
                boxes, segs, arrows = moved(g, o)
            score = score_of(dm, cand, boxes, segs, others, arrows=arrows, ctx=ctx)
            if _DEBUG:
                print("  ", cand["name"], {k: cand.get(k) for k in ("loc", "dir", "stack", "down", "up", "shift", "tier", "angle", "push") if cand.get(k) is not None}, round(score, 1))
            if best is None or score < best["score"]:
                if best is not None and best["d"] is not None:
                    _drop(best["d"])
                best = dict(score=score, d=d, boxes=boxes, segs=segs, cand=cand, dm=dm, arrows=arrows)
            elif d is not None:
                _drop(d)
            if score == 0:
                break
        return best

    items = []
    for dm in sorted(part["dims"], key=lambda d: order.get(d["kind"], 3)):
        it = materialize(place(dm, items))
        items.append(it)
        boxes, segs = it["boxes"], it["segs"]
        pts_ = [(b_[0], b_[1]) for b_ in boxes] + [(b_[2], b_[3]) for b_ in boxes] + [p_ for s_ in segs for p_ in s_]
        if pts_:                                         # what this dimension covers (callout columns go beyond it)
            by_view.setdefault(it["cand"]["view"], []).append((min(p_[0] for p_ in pts_), min(p_[1] for p_ in pts_),
                                                               max(p_[0] for p_ in pts_), max(p_[1] for p_ in pts_)))

    # a dimension placed early cannot see the lines of those placed after it (a far tier's extension line through
    # a near tier's value): place each one that still clashes again, now against all the others
    for _ in range(3):
        changed = False
        for i, it in enumerate(items):
            others = items[:i] + items[i + 1:]
            now = score_of(it["dm"], it["cand"], it["boxes"], it["segs"], others, arrows=it["arrows"])
            if now <= 0:
                continue
            new = place(it["dm"], others)
            if new["score"] < now - 1e-9:
                _drop(it["d"]); items[i] = materialize(new); changed = True
            elif new["d"] is not None:
                _drop(new["d"])
        if not changed:
            break

    placed, by_view = [it["cand"] for it in items], {}
    tally = {}
    for i, it in enumerate(items):
        score_of(it["dm"], it["cand"], it["boxes"], it["segs"], items[:i], tally, arrows=it["arrows"])   # each clash once
        boxes, segs = it["boxes"], it["segs"]
        pts_ = [(b_[0], b_[1]) for b_ in boxes] + [(b_[2], b_[3]) for b_ in boxes] + [p_ for s_ in segs for p_ in s_]
        if pts_:                                         # what this dimension covers (text as actually drawn)
            by_view.setdefault(it["cand"]["view"], []).append((min(p_[0] for p_ in pts_), min(p_[1] for p_ in pts_),
                                                               max(p_[0] for p_ in pts_), max(p_[1] for p_ in pts_)))
    QUALITY[part_id] = tally

    # keep every view's dimensions clear of the other views: grow the gaps and lay the sheet out again
    g_ = 1.5 * th
    grp = {}
    for gv in views:
        X = [bb[gv][0] + off[gv][0], bb[gv][1] + off[gv][1], bb[gv][2] + off[gv][0], bb[gv][3] + off[gv][1]]
        for q in by_view.get(gv, []):
            X = [min(X[0], q[0]), min(X[1], q[1]), max(X[2], q[2]), max(X[3], q[3])]
        X[1] -= LABEL_ROOM * th                  # the view's name goes underneath
        grp[gv] = X
    need = {}
    def hit(a, b):
        if a not in grp or b not in grp:
            return False
        return grp[a][0] < grp[b][2] + g_ and grp[b][0] < grp[a][2] + g_ and grp[a][1] < grp[b][3] + g_ and grp[b][1] < grp[a][3] + g_
    def add_shift(v_, dx_, dy_):
        ox, oy = need.get(v_, (0.0, 0.0)); need[v_] = (max(ox, dx_), max(oy, dy_))
    if hit("front", "top"):
        add_shift("top", 0.0, grp["front"][3] + g_ - grp["top"][1])
    if hit("front", "right"):
        add_shift("right", grp["front"][2] + g_ - grp["right"][0], 0.0)
    if hit("top", "right"):
        add_shift("right", grp["top"][2] + g_ - grp["right"][0], 0.0)
    for a in ("front", "top", "right"):
        if hit(a, "iso"):
            dx_ = grp[a][2] + g_ - grp["iso"][0]; dy_ = grp[a][3] + g_ - grp["iso"][1]
            add_shift("iso", dx_, 0.0) if dx_ <= dy_ else add_shift("iso", 0.0, dy_)
    if need and _depth < 4:
        tot = dict(shift)
        for v_, (dx_, dy_) in need.items():
            ox, oy = tot.get(v_, (0.0, 0.0)); tot[v_] = (ox + max(dx_, 0.0), oy + max(dy_, 0.0))
        for v_ in ("top", "right"):              # the 3D view sits beyond both: keep it beyond them
            if v_ in need:
                ox, oy = tot.get("iso", (0.0, 0.0))
                tot["iso"] = (ox + max(need[v_][0], 0.0), oy + max(need[v_][1], 0.0))
        return make_drawing(part_in, part_id, dxf_path, png_path, frame, _shift=tot, _depth=_depth + 1, png_dpi=png_dpi,
                            _cache=cache)

    # view names, centred under each view and its dimensions
    for gv in views:
        x0_, y0_, x1_, _ = grp[gv]
        cx_ = (bb[gv][0] + bb[gv][2]) / 2 + off[gv][0]
        msp.add_text(VIEW_NAMES[gv], height=th, dxfattribs={"layer": "TEXT"}).set_placement(
            (cx_, y0_ + 0.6 * th), align=TextEntityAlignment.BOTTOM_CENTER)

    # notes
    for n in part.get("notes", []):
        v = n["view"]; x0, y0, x1, y1 = bb[v]
        y = (y1 + 2.4 * sp) if n["at"] == "above" else (y0 - 3.2 * sp)
        msp.add_text(n["text"], height=th, dxfattribs={"layer": "TEXT"}).set_placement(
            T(v, (x0, y)), align=TextEntityAlignment.BOTTOM_LEFT)

    if not frame:                      # bare views + dimensions, for placing on a combined sheet
        doc.saveas(dxf_path)
        return placed
    # border + title block
    # sized from what is drawn: ezdxf's extents of a dimension also count its suppressed lines (a big radius
    # reaches its far-off centre) and over-estimate text, which left large empty bands on the sheet
    ext = ezdxf.bbox.extents(e for e in msp if e.dxftype() != "DIMENSION")
    ex0, ey0, ex1, ey1 = ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y
    for q in (q for qs in by_view.values() for q in qs):
        ex0, ey0, ex1, ey1 = min(ex0, q[0]), min(ey0, q[1]), max(ex1, q[2]), max(ey1, q[3])
    m = 4 * th
    X0, Y0, X1, Y1 = ex0 - m, ey0 - m - 7 * th, ex1 + m, ey1 + m
    from s2d.pdfout import plot_scale, scale_text
    units = part.get("units", "mm")
    unit_mm = {"inch": 25.4, "cm": 10.0, "m": 1000.0, "foot": 304.8}.get(units, 1.0)
    lines = lambda sc: [f"PART: {part_id}   FAMILY: {part['family'].upper()}",
                        f"UNITS: {units.upper()}   SCALE: {sc}   THIRD ANGLE PROJECTION",
                        "UNLESS NOTED: TOL ±0.1   MATERIAL: AL 6061-T6"]
    tbw = max(42 * th, max(len(t) for t in lines("1:100")) * 0.72 * th + 2 * th)   # wide enough for its text
    X0 = min(X0, X1 - tbw - 2 * th)          # keep the title block inside the border
    # the scale the sheet is printed at on A3, stated in the title block and kept in the DXF for the PDF plot
    PS, k_paper = plot_scale(X1 - X0, Y1 - Y0, unit_mm, SCL, text_h=th)
    doc.header["$USERR1"] = k_paper
    doc.header["$INSUNITS"] = {"inch": 1, "foot": 2, "cm": 5, "m": 6}.get(units, 4)
    msp.add_lwpolyline([(X0, Y0), (X1, Y0), (X1, Y1), (X0, Y1)], close=True, dxfattribs={"layer": "BORDER"})
    tx = X1 - tbw
    msp.add_lwpolyline([(tx, Y0), (X1, Y0), (X1, Y0 + 6 * th), (tx, Y0 + 6 * th)], close=True,
                       dxfattribs={"layer": "BORDER"})
    for i, s in enumerate(lines(scale_text(PS))):
        msp.add_text(s, height=th * 0.9, dxfattribs={"layer": "TEXT"}).set_placement(
            (tx + th, Y0 + 6 * th - (i + 1) * 1.8 * th), align=TextEntityAlignment.BOTTOM_LEFT)
    doc.saveas(dxf_path)
    DOCS[os.path.abspath(dxf_path)] = doc

    if png_path:                       # preview: same plot as the PDF (line weights, dashes, text), fitted
        from s2d.pdfout import sheet_figure
        import matplotlib.pyplot as plt
        kp = 355.6 / (X1 - X0)
        fig = sheet_figure(doc, k=kp, page=((X1 - X0) * kp, (Y1 - Y0) * kp), extents=(X0, Y0, X1, Y1))
        fig.savefig(png_path, dpi=png_dpi, facecolor="white"); plt.close(fig)
    return placed
