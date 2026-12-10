"""Geometry features and candidate dimensions from any (axis-aligned) STEP file.

extract(shape) -> dict with bbox, cylinder groups, hole groups, plane levels
candidates(feat) -> list of deduplicated candidate dimensions. Each has
    key     : ("lin", axis, value) | ("dia", value) | ("rad", value)   (what appears on a drawing)
    srcs    : set of source tags explaining where it came from
    anchor  : geometry needed to draw it (world coordinates)
    + numeric attributes used as model features
"""
import math, collections
import cadquery as cq
from OCP.BRepTools import BRepTools
try:
    from .inclined import analyze as _inclined
except ImportError:                       # flat import (training scripts)
    from inclined import analyze as _inclined

AX = "xyz"
# ISO metric threads as they appear in STEP files: tap drill or minor (core) diameter
THREADS = [("M2", 1.6, 1.567), ("M2.5", 2.05, 2.013), ("M3", 2.5, 2.459), ("M4", 3.3, 3.242),
           ("M5", 4.2, 4.134), ("M6", 5.0, 4.917), ("M8", 6.8, 6.647), ("M10", 8.5, 8.376), ("M12", 10.2, 10.106)]


def thread_of(dia, tol=0.03):
    for name, drill, minor in THREADS:
        if abs(dia - drill) <= tol or abs(dia - minor) <= tol:
            return name
    return None
TOL = 1e-3


def rv(x, n=3):
    return round(float(x) + 0.0, n)


def axis_of(d):
    """Return 'x'/'y'/'z' if direction is axis-aligned, else None."""
    a = [abs(d[0]), abs(d[1]), abs(d[2])]
    i = max(range(3), key=lambda k: a[k])
    return AX[i] if a[i] > 1 - 1e-6 else None


def surf_point_normal(f, u, v):
    """Point and outward normal (respecting face orientation) at (u, v)."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.gp import gp_Pnt, gp_Vec
    from OCP.TopAbs import TopAbs_REVERSED
    sa = BRepAdaptor_Surface(f.wrapped)
    p, du, dv = gp_Pnt(), gp_Vec(), gp_Vec()
    sa.D1(u, v, p, du, dv)
    n = du.Crossed(dv)
    if f.wrapped.Orientation() == TopAbs_REVERSED:
        n.Reverse()
    return {"x": p.X(), "y": p.Y(), "z": p.Z()}, {"x": n.X(), "y": n.Y(), "z": n.Z()}


def extract(shape):
    if hasattr(shape, "vals"):
        solids = [s for v in shape.vals() for s in v.Solids()]
    else:
        solids = list(shape.Solids())
    comp = cq.Compound.makeCompound(solids)
    bb = comp.BoundingBox()
    bmin = {"x": bb.xmin, "y": bb.ymin, "z": bb.zmin}
    bmax = {"x": bb.xmax, "y": bb.ymax, "z": bb.zmax}

    cyl = {}            # (axis, c1, c2, dia) -> info
    tilted_raw = []     # round holes up to 30 deg off an axis: only a size callout, at the open end
    levels = {a: set() for a in AX}
    floors = []
    for f in comp.Faces():
        gt = f.geomType()
        if gt == "PLANE":
            n = f.normalAt(f.Center()); a = axis_of((n.x, n.y, n.z))
            if a:
                levels[a].add(rv(getattr(f.Center(), a)))
                lv = getattr(f.Center(), a)
                if bmin[a] + 1e-3 < lv < bmax[a] - 1e-3:           # recessed or raised flat: pocket floor, step
                    fb = f.BoundingBox()
                    nrm = getattr(f.normalAt(f.Center()), a)          # outward normal: points into the pocket
                    floors.append(dict(axis=a, level=lv, area=f.Area(), up=1 if nrm > 0 else -1, face=f,
                                       lo={"x": fb.xmin, "y": fb.ymin, "z": fb.zmin},
                                       hi={"x": fb.xmax, "y": fb.ymax, "z": fb.zmax}))
        elif gt == "CYLINDER":
            from OCP.BRepAdaptor import BRepAdaptor_Surface
            c = BRepAdaptor_Surface(f.wrapped).Cylinder()   # handles trimmed surfaces too
            d = c.Axis().Direction(); a = axis_of((d.X(), d.Y(), d.Z()))
            if not a:
                dv = (d.X(), d.Y(), d.Z()); i = max(range(3), key=lambda k: abs(dv[k]))
                umin, umax, vmin, vmax = BRepTools.UVBounds_s(f.wrapped)
                if abs(dv[i]) > math.cos(math.radians(30)) and umax - umin > 2 * math.pi - 1e-3:
                    loc = c.Axis().Location()           # a round hole a little off the axes (in a slanted face)
                    ends = [tuple((loc.X(), loc.Y(), loc.Z())[k] + v * dv[k] for k in range(3)) for v in (vmin, vmax)]
                    tilted_raw.append(dict(f=f, axis=AX[i], dia=rv(2 * c.Radius()), ends=ends, length=vmax - vmin,
                                           uv=((umin + umax) / 2, (vmin + vmax) / 2)))
                continue
            loc = c.Axis().Location(); L = {"x": loc.X(), "y": loc.Y(), "z": loc.Z()}
            o = [k for k in AX if k != a]
            key = (a, rv(L[o[0]]), rv(L[o[1]]), rv(2 * c.Radius()))
            umin, umax, vmin, vmax = BRepTools.UVBounds_s(f.wrapped)
            P, nn = surf_point_normal(f, (umin + umax) / 2, (vmin + vmax) / 2)
            rad = [P[o[0]] - L[o[0]], P[o[1]] - L[o[1]]]
            internal = (rad[0] * nn[o[0]] + rad[1] * nn[o[1]]) < 0
            fb = f.BoundingBox(); lo = {"x": fb.xmin, "y": fb.ymin, "z": fb.zmin}[a]; hi = {"x": fb.xmax, "y": fb.ymax, "z": fb.zmax}[a]
            g = cyl.setdefault(key, dict(axis=a, other=o, c=(key[1], key[2]), dia=key[3], span=0.0,
                                         internal=internal, lo=lo, hi=hi, nfaces=0))
            g["span"] += (umax - umin); g["lo"] = min(g["lo"], lo); g["hi"] = max(g["hi"], hi); g["nfaces"] += 1
            pos = c.Position(); X_ = pos.XDirection(); Y_ = pos.YDirection()
            g.setdefault("arcs", []).append(dict(umin=umin, umax=umax, X=(X_.X(), X_.Y(), X_.Z()),
                                                 Y=(Y_.X(), Y_.Y(), Y_.Z()), mid=(lo + hi) / 2, area=f.Area()))
    for g in cyl.values():
        g["full"] = g["span"] > 2 * math.pi - 1e-3
        # partial arcs: tangent extremes (quadrant points) that lie on the arc, and the arc's mid direction
        g["quads"] = []
        if not g["full"]:
            a, o = g["axis"], g["other"]; r = g["dia"] / 2
            for arc in g["arcs"]:
                for t in o:
                    for sgn in (1, -1):
                        e = [0.0, 0.0, 0.0]; e[AX.index(t)] = sgn
                        u = math.atan2(sum(e[i] * arc["Y"][i] for i in range(3)), sum(e[i] * arc["X"][i] for i in range(3)))
                        while u < arc["umin"] - 1e-6:
                            u += 2 * math.pi
                        if u <= arc["umax"] + 1e-6:
                            P = {a: arc["mid"], o[0]: g["c"][0], o[1]: g["c"][1]}
                            P[t] += sgn * r
                            g["quads"].append((t, rv(P[t]), P))
            big_arc = max(g["arcs"], key=lambda q: q["area"])
            um = (big_arc["umin"] + big_arc["umax"]) / 2
            g["mid_dir"] = tuple(math.cos(um) * big_arc["X"][i] + math.sin(um) * big_arc["Y"][i] for i in range(3))
        g["through"] = abs(g["lo"] - bmin[g["axis"]]) < 1e-2 and abs(g["hi"] - bmax[g["axis"]]) < 1e-2
        g["length"] = g["hi"] - g["lo"]
    # a hole is through when the space just past both its ends is outside the part (a hole through one
    # flange of a bracket goes through the material, though not through the whole part's size)
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.TopAbs import TopAbs_OUT
    from OCP.gp import gp_Pnt
    for g in cyl.values():
        if not (g["full"] and g["internal"]):
            continue
        a, o = g["axis"], g["other"]
        ends = []
        for v in (g["lo"] - 0.05, g["hi"] + 0.05):
            P = {a: v, o[0]: g["c"][0], o[1]: g["c"][1]}
            cls = BRepClass3d_SolidClassifier(comp.wrapped, gp_Pnt(P["x"], P["y"], P["z"]), 1e-6)
            ends.append(cls.State() == TopAbs_OUT)
        g["open_through"] = all(ends)
    # hole groups: full internal cylinders with same axis direction and diameter
    hg = collections.defaultdict(list)
    for g in cyl.values():
        if g["full"] and g["internal"]:
            hg[(g["axis"], g["dia"])].append(g)
    # pocket depth of each floor: how far the faces sharing an edge with it rise on its open side
    if floors:
        from OCP.TopExp import TopExp
        from OCP.TopTools import TopTools_IndexedDataMapOfShapeListOfShape
        from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE
        emap = TopTools_IndexedDataMapOfShapeListOfShape()
        TopExp.MapShapesAndAncestors_s(comp.wrapped, TopAbs_EDGE, TopAbs_FACE, emap)
        for fl in floors:
            a = fl["axis"]; far = 0.0
            for e in fl["face"].Edges():
                i = emap.FindIndex(e.wrapped)
                if not i:
                    continue
                for nf in emap.FindFromIndex(i):
                    if nf.IsSame(fl["face"].wrapped):
                        continue
                    nb = cq.Face(nf).BoundingBox()
                    lo_, hi_ = {"x": (nb.xmin, nb.xmax), "y": (nb.ymin, nb.ymax), "z": (nb.zmin, nb.zmax)}[a]
                    far = max(far, (hi_ - fl["level"]) if fl["up"] > 0 else (fl["level"] - lo_))
            fl["depth"] = far
    for fl in floors:
        fl.pop("face", None)
    tilted = []
    for t in tilted_raw:
        f = t.pop("f")
        P, nn = surf_point_normal(f, *t.pop("uv"))
        mouth = None
        for e, other in ((t["ends"][0], t["ends"][1]), (t["ends"][1], t["ends"][0])):
            u = [e[k] - other[k] for k in range(3)]; L_ = math.sqrt(sum(x * x for x in u)) or 1.0
            q = gp_Pnt(*(e[k] + 0.05 * u[k] / L_ for k in range(3)))
            if BRepClass3d_SolidClassifier(comp.wrapped, q, 1e-6).State() == TopAbs_OUT:
                mouth = e; break
        if mouth is None:
            continue
        r = t["dia"] / 2                       # inside if the surface normal points towards the axis
        ax_u = [t["ends"][1][k] - t["ends"][0][k] for k in range(3)]; L_ = math.sqrt(sum(x * x for x in ax_u)) or 1.0
        ax_u = [x / L_ for x in ax_u]
        w = [P[AX[k]] - t["ends"][0][k] for k in range(3)]; s_ = sum(w[k] * ax_u[k] for k in range(3))
        radial = [w[k] - s_ * ax_u[k] for k in range(3)]
        if sum(radial[k] * nn[AX[k]] for k in range(3)) >= 0:
            continue                           # a tilted boss, not a hole
        tilted.append(dict(axis=t["axis"], dia=t["dia"], length=t["length"], mouth=dict(zip(AX, mouth)), r=r))
    F = dict(solids=len(solids), bmin=bmin, bmax=bmax, floors=floors, tilted=tilted,
             ext={a: bmax[a] - bmin[a] for a in AX}, cyl=list(cyl.values()),
             holes={k: v for k, v in hg.items()}, levels={a: sorted(v) for a, v in levels.items()})
    try:                                   # angled walls + countersinks
        F["incl"] = _inclined(comp, F)
    except Exception:
        F["incl"] = dict(angles=[], corners=[], csk={})
    try:
        F["chamfers"] = _chamfers(comp, F)
    except Exception:
        F["chamfers"] = []
    return F


def _chamfers(comp, F):
    """Edge chamfers: small flat faces cutting a corner at 25-65 deg, seen edge-on in one view (normal in a principal
    plane, off the axes). Rounded edges are cylinders, not flat faces, so they never count. One entry per distinct
    chamfer size and view: legs along the view's two axes, count, and the 3D ends of one example face."""
    big = max(F["ext"].values())
    VIEW_OF = {"z": ("x", "y"), "y": ("x", "z"), "x": ("y", "z")}     # zero axis -> the view's (h, v) axes
    from OCP.TopTools import TopTools_IndexedDataMapOfShapeListOfShape
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.TopExp import TopExp
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE
    emap = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapesAndAncestors_s(comp.wrapped, TopAbs_EDGE, TopAbs_FACE, emap)

    def neighbours(f):
        """normals of the flat faces sharing an edge with f, and the axes of neighbouring cylinders"""
        flat, cyl_ax = [], []
        for e in f.Edges():
            i = emap.FindIndex(e.wrapped)
            if not i:
                continue
            for g in emap.FindFromIndex(i):
                g = cq.Face(g)
                if g.wrapped.IsSame(f.wrapped):
                    continue
                if g.geomType() == "PLANE":
                    nn = g.normalAt(g.Center()); flat.append({"x": nn.x, "y": nn.y, "z": nn.z})
                elif g.geomType() == "CYLINDER":
                    dd = BRepAdaptor_Surface(g.wrapped).Cylinder().Axis().Direction()
                    cyl_ax.append(axis_of((dd.X(), dd.Y(), dd.Z())))
        return flat, cyl_ax

    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.TopAbs import TopAbs_IN
    from OCP.gp import gp_Pnt
    solids = comp.Solids() if hasattr(comp, "Solids") else [comp]
    boxes = [so.BoundingBox() for so in solids]
    classifiers = [None] * len(solids)                  # built on first use: setting one up is the slow part

    def faces_open_air(f, n, size):
        """a line out of the face's middle along its outward normal stays clear of the part (a real chamfer).
        Steps start small (a tenth of the face) and double, out to the part's size."""
        c = f.Center()
        d = 0.1 * size
        while d <= big:
            q = c + n * d; d *= 1.6
            p = gp_Pnt(q.x, q.y, q.z)
            near = False
            for i, (so, bb) in enumerate(zip(solids, boxes)):
                if not (bb.xmin - 1e-6 <= q.x <= bb.xmax + 1e-6 and bb.ymin - 1e-6 <= q.y <= bb.ymax + 1e-6
                        and bb.zmin - 1e-6 <= q.z <= bb.zmax + 1e-6):
                    continue                            # outside the solid's box: cannot be inside it
                near = True
                if classifiers[i] is None:
                    classifiers[i] = BRepClass3d_SolidClassifier(so.wrapped)
                classifiers[i].Perform(p, 1e-6)
                if classifiers[i].State() == TopAbs_IN:
                    return False
            if not near:                                # a ray that has left every (convex) box never comes back
                return True
        return True

    groups = {}
    for f in comp.Faces():
        if f.geomType() != "PLANE":
            continue
        nv = f.normalAt(f.Center()); n = {"x": nv.x, "y": nv.y, "z": nv.z}
        zero = [a for a in AX if abs(n[a]) < 1e-6]
        if len(zero) != 1:
            continue
        h, v = VIEW_OF[zero[0]]
        P = [{"x": p.x, "y": p.y, "z": p.z} for p in (vx.Center() for vx in f.Vertices())]
        dh = max(p[h] for p in P) - min(p[h] for p in P); dv = max(p[v] for p in P) - min(p[v] for p in P)
        if min(dh, dv) < 0.05 or math.hypot(dh, dv) >= 0.12 * big:      # not a small corner cut
            continue
        if not 25 <= math.degrees(math.atan2(dv, dh)) <= 65:            # drafts and tapers are not chamfers
            continue
        # a chamfer cuts a corner: a neighbour is a face square to h or v, or a round face seen end-on in this
        # view (a lead-in off a curve). A hex socket's walls only meet each other and the socket floor.
        flat, cyl_ax = neighbours(f)
        if not (any(abs(abs(q[h]) - 1) < 1e-6 or abs(abs(q[v]) - 1) < 1e-6 for q in flat) or zero[0] in cyl_ax):
            continue
        if not faces_open_air(f, nv, math.hypot(dh, dv)):   # inside a socket or slot: the opposite wall is in the way
            continue
        k = (zero[0], h, v, rv(dh), rv(dv))
        if k not in groups:
            a = min(P, key=lambda p: (p[h], p[v])); b = max(P, key=lambda p: (p[h], p[v]))
            groups[k] = dict(view_axis=zero[0], h=h, v=v, dh=dh, dv=dv, n=0, p1=a, p2=b,
                             mid={t: (a[t] + b[t]) / 2 for t in AX})     # where a callout's leader points
        groups[k]["n"] += 1
    # round parts: a chamfer on an outside edge (e.g. the end of a pin) is a short cone on the part's axis
    from OCP.GeomAbs import GeomAbs_Cone
    full_out = [g for g in F["cyl"] if g["full"] and not g["internal"]]
    for f in comp.Faces():
        s = BRepAdaptor_Surface(f.wrapped)
        if s.GetType() != GeomAbs_Cone:
            continue
        cone = s.Cone(); d = cone.Axis().Direction(); a = axis_of((d.X(), d.Y(), d.Z()))
        if not a:
            continue
        semi = abs(math.degrees(cone.SemiAngle()))
        if not 25 <= semi <= 65:
            continue
        bb = f.BoundingBox()
        lo, hi = {"x": (bb.xmin, bb.xmax), "y": (bb.ymin, bb.ymax), "z": (bb.zmin, bb.zmax)}[a]
        o = [t for t in AX if t != a]
        loc = cone.Axis().Location(); pc = {"x": loc.X(), "y": loc.Y(), "z": loc.Z()}
        r_out = max((bb.xmax - bb.xmin), (bb.ymax - bb.ymin), (bb.zmax - bb.zmin)) / 2
        # only outside edges: the cone continues a coaxial outside cylinder of about its largest radius
        if not any(g["axis"] == a and abs(g["c"][0] - pc[o[0]]) < 1e-3 and abs(g["c"][1] - pc[o[1]]) < 1e-3
                   and abs(g["dia"] / 2 - r_out) < 0.02 * big for g in full_out):
            continue
        axial = hi - lo
        if axial < 0.05 or axial >= 0.12 * big:
            continue
        p1 = {a: lo, o[0]: pc[o[0]] + r_out, o[1]: pc[o[1]]}; p2 = dict(p1); p2[a] = hi
        k = ("cone", a, rv(axial), rv(semi, 1))
        if k not in groups:
            dv = axial * math.tan(math.radians(semi))
            # the middle of the cone's slant edge as the side view shows it (that view: top for a y axis, else front)
            r_ax = next(t for t in (("x", "y") if a == "y" else ("x", "z")) if t != a)
            mid = dict(pc); mid[a] = (lo + hi) / 2; mid[r_ax] = pc[r_ax] + r_out - dv / 2
            groups[k] = dict(view_axis=None, h=a, v=o[0], dh=axial, dv=dv, n=0, p1=p1, p2=p2, axial=a, mid=mid)
        groups[k]["n"] += 1
    return list(groups.values())



def candidates(F):
    C = {}
    ext, bmin = F["ext"], F["bmin"]
    big = max(ext.values())

    def add(key, src, anchor, **attr):
        if key[-1] < 0.05:      # ignore degenerate / tiny values
            return
        c = C.get(key)
        new_kind = int(attr.pop("new_kind", 0))     # list version that added this kind (0: always offered)
        if c is None:
            c = C[key] = dict(key=key, kind=key[0], axis=key[1] if key[0] == "lin" else None, value=key[-1],
                              srcs=set(), anchor=anchor, count=1, through=False, internal=False,
                              thread=thread_of(key[-1]) if key[0] == "dia" else None, new_kind=new_kind)
        else:
            c["new_kind"] = min(c.get("new_kind", 0), new_kind)     # an older generator may offer it too
        c["srcs"].add(src)
        for k, v in attr.items():
            if k == "count":
                c["count"] = max(c["count"], v)
            elif k in ("through", "internal", "pos_near", "pos_sym", "feat_concave", "from_far"):
                c[k] = c.get(k, False) or v
            elif k in ("feat_area", "feat_depth", "feat_size"):
                c[k] = max(c.get(k, 0.0), v)
            else:
                c[k] = v

    # overall extents
    for a in AX:
        p1 = dict(F["bmin"]); p2 = dict(F["bmin"]); p2[a] = F["bmax"][a]
        add(("lin", a, rv(ext[a])), "overall", dict(type="lin", axis=a, p1=p1, p2=p2))
    # plane levels: consecutive gaps and positions from min
    for a in AX:
        lv = sorted(set([rv(F["bmin"][a])] + F["levels"][a] + [rv(F["bmax"][a])]))
        for i in range(len(lv) - 1):
            p1 = dict(F["bmin"]); p2 = dict(F["bmin"]); p1[a] = lv[i]; p2[a] = lv[i + 1]
            add(("lin", a, rv(lv[i + 1] - lv[i])), "level_gap", dict(type="lin", axis=a, p1=p1, p2=p2))
        for v in lv[1:-1]:
            p1 = dict(F["bmin"]); p2 = dict(F["bmin"]); p2[a] = v
            add(("lin", a, rv(v - lv[0])), "level_pos", dict(type="lin", axis=a, p1=p1, p2=p2))
    # cylinders
    for g in F["cyl"]:
        a, o = g["axis"], g["other"]
        ctr = {a: (g["lo"] + g["hi"]) / 2, o[0]: g["c"][0], o[1]: g["c"][1]}
        anc = dict(type="dia", axis=a, center=ctr, r=g["dia"] / 2, lo=g["lo"], hi=g["hi"])
        if g["full"]:
            src = "hole_dia" if g["internal"] else "ext_dia"
            add(("dia", g["dia"]), src, anc, internal=g["internal"], through=g["through"], cyl_len=g["length"])
        else:
            anc_r = dict(type="rad", axis=a, center=ctr, r=g["dia"] / 2)
            if g.get("mid_dir"):
                view = {"z": ("x", "y"), "x": ("y", "z"), "y": ("x", "z")}[a]
                md = dict(zip(AX, g["mid_dir"]))
                anc_r["ang"] = math.degrees(math.atan2(md[view[1]], md[view[0]]))
            add(("rad", rv(g["dia"] / 2)), "radius_concave" if g["internal"] else "radius_convex", anc_r)
    # round holes in slanted faces: size only (the model never saw these: shown when ticked)
    tg = collections.defaultdict(list)
    for t in F.get("tilted", []):
        tg[(t["axis"], t["dia"])].append(t)
    for (a, d), ts in tg.items():
        ts.sort(key=lambda t: tuple(t["mouth"][k] for k in AX))
        add(("dia", d), "tilted_hole", dict(type="dia", axis=a, center=ts[0]["mouth"], r=d / 2),
            count=len(ts), internal=True, cyl_len=ts[0]["length"])
    # how many arcs of the same kind share each radius ("4X R20"); not a model feature. Arcs are grouped by
    # direction, concave or convex, relief (more than a half circle) or plain corner, and depth, so the small
    # blends where a relief meets a slot wall are not counted with the reliefs. The callout points at the
    # main group: concave before convex, then the largest.
    for c in C.values():
        if c["kind"] != "rad":
            continue
        grp = collections.defaultdict(list)
        for g in F["cyl"]:
            if not g["full"] and rv(g["dia"] / 2) == c["value"]:
                grp[(g["axis"], g["internal"], g["span"] > math.pi, rv(g["lo"], 1), rv(g["hi"], 1))].append(g)
        if not grp:
            c["n_same"] = 1
            continue
        k_, gs = max(grp.items(), key=lambda kv: (kv[0][1], len(kv[1]), kv[0][0] == c["anchor"]["axis"]))
        c["n_same"] = len(gs)
        g = gs[0]; a, o = g["axis"], g["other"]
        anc_r = dict(type="rad", axis=a, center={a: (g["lo"] + g["hi"]) / 2, o[0]: g["c"][0], o[1]: g["c"][1]},
                     r=g["dia"] / 2)
        if g.get("mid_dir"):
            view = {"z": ("x", "y"), "x": ("y", "z"), "y": ("x", "z")}[a]
            md = dict(zip(AX, g["mid_dir"]))
            anc_r["ang"] = math.degrees(math.atan2(md[view[1]], md[view[0]]))
        c["anchor"] = anc_r
    # depth of blind holes and counterbores: round holes that stop inside the part
    for g in F["cyl"]:
        a, o = g["axis"], g["other"]
        if g["full"] and g["internal"] and g["length"] < F["ext"][a] - 0.05:
            ctr = {o[0]: g["c"][0], o[1]: g["c"][1]}
            p1 = dict(ctr); p1[a] = g["lo"]; p2 = dict(ctr); p2[a] = g["hi"]
            add(("lin", a, rv(g["length"])), "hole_depth", dict(type="lin", axis=a, p1=p1, p2=p2),   # side view: along the hole
                feat_size=g["dia"] / F["ext"][a] if F["ext"][a] else 0, new_kind=2)
    # centres of arcs and slot ends, located from the nearer outside edge (small edge fillets left out)
    seen_c = set()
    for g in F["cyl"]:
        if g["full"] or g["dia"] / 2 < 0.02 * big:
            continue
        a, o = g["axis"], g["other"]
        sig = (a, rv(g["c"][0]), rv(g["c"][1]), rv(g["dia"]))
        if sig in seen_c:
            continue
        seen_c.add(sig)
        zc = (g["lo"] + g["hi"]) / 2
        ctr = {a: zc, o[0]: g["c"][0], o[1]: g["c"][1]}
        for j, ax in enumerate(o):
            v = g["c"][j]
            d_lo, d_hi = v - F["bmin"][ax], F["bmax"][ax] - v
            if min(d_lo, d_hi) < 0.05:
                continue
            edge = F["bmin"][ax] if d_lo <= d_hi else F["bmax"][ax]
            p1 = dict(ctr); p1[ax] = edge
            add(("lin", ax, rv(min(d_lo, d_hi))), "arc_ctr", dict(type="lin", axis=ax, p1=p1, p2=dict(ctr), hole_axis=a),
                pos_near=True, pos_sym=abs(d_lo - d_hi) < 1e-2, feat_size=g["dia"] / 2 / F["ext"][ax] if F["ext"][ax] else 0,
                feat_concave=bool(g["internal"]), new_kind=3)
    # hole groups: count, positions, pitches, spans, bolt circles
    for (a, d), gs in F["holes"].items():
        centers = sorted({g["c"] for g in gs})
        o = [k for k in AX if k != a]
        n = len(centers)
        g0 = gs[0]
        anc_hole = dict(type="dia", axis=a, center={a: (g0["lo"] + g0["hi"]) / 2, o[0]: centers[0][0], o[1]: centers[0][1]},
                        r=d / 2, lo=g0["lo"], hi=g0["hi"])
        cones = ((F.get("incl") or {}).get("cones") or {}).get((a, d), [])
        def thru_at(cc):  # union of all coaxial internal cylinders (and countersink / chamfer cones) spans the part
            segs = sorted([(g["lo"], g["hi"]) for g in F["cyl"] if g["axis"] == a and g["internal"] and g["c"] == cc]
                          + [(lo, hi) for c_, lo, hi in cones if c_ == cc])
            cur = F["bmin"][a]
            for lo, hi in segs:
                if lo > cur + 1e-2: return False
                cur = max(cur, hi)
            return cur >= F["bmax"][a] - 1e-2
        opened = lambda cc: all(g.get("open_through") for g in gs if g["c"] == cc)
        add(("dia", d), "hole_dia", anc_hole, count=n, internal=True,
            through=all(thru_at(c) or opened(c) for c in centers))
        hz = (g0["lo"] + g0["hi"]) / 2
        for j, ax in enumerate(o):
            coords = sorted({c[j] for c in centers})
            other = o[1 - j]
            oc = min(c[1 - j] for c in centers)
            def pt(v):
                p = {a: hz, ax: v, other: oc}; return p
            for v in coords[:4]:
                p1 = pt(bmin[ax]); p2 = pt(v)
                add(("lin", ax, rv(v - bmin[ax])), "hole_pos", dict(type="lin", axis=ax, p1=p1, p2=p2, hole_axis=a),
                    count=n)
            bmax = F["bmax"]
            for v in coords[-4:]:            # the same holes located from the opposite edge
                add(("lin", ax, rv(bmax[ax] - v)), "hole_pos", dict(type="lin", axis=ax, p1=pt(bmax[ax]), p2=pt(v), hole_axis=a),
                    count=n, from_far=True, new_kind=2)
            for i in range(len(coords) - 1):
                add(("lin", ax, rv(coords[i + 1] - coords[i])), "hole_pitch",
                    dict(type="lin", axis=ax, p1=pt(coords[i]), p2=pt(coords[i + 1]), hole_axis=a), count=n)
            if len(coords) > 2:
                add(("lin", ax, rv(coords[-1] - coords[0])), "hole_span",
                    dict(type="lin", axis=ax, p1=pt(coords[0]), p2=pt(coords[-1]), hole_axis=a), count=n)
        if n >= 3:
            cx = sum(c[0] for c in centers) / n; cy = sum(c[1] for c in centers) / n
            rs = [math.hypot(c[0] - cx, c[1] - cy) for c in centers]
            ang = sorted(math.atan2(c[1] - cy, c[0] - cx) for c in centers)
            gaps = [(ang[(i + 1) % n] - ang[i]) % (2 * math.pi) for i in range(n)]
            regular = max(abs(gp - 2 * math.pi / n) for gp in gaps) < 1e-3
            if max(rs) - min(rs) < 1e-3 and rs[0] > 1e-3 and regular:
                ctr = {a: hz, o[0]: cx, o[1]: cy}
                add(("dia", rv(2 * rs[0])), "bolt_circle", dict(type="dia", axis=a, center=ctr, r=rs[0], bc=True), count=n)
    # arc edges: tangent lines of partial arcs, combined with flat-face levels (e.g. hook gap to an arc top)
    for t in AX:
        planes = {rv(v) for v in [F["bmin"][t], F["bmax"][t]] + F["levels"][t]}
        tang = {}
        for g in F["cyl"]:
            for (tt, v, P) in g.get("quads", []):
                if tt == t and not any(abs(v - p) < 2e-3 for p in planes) and v not in tang:
                    tang[v] = (P, g["axis"], g)
        if not tang:
            continue
        pts = sorted([(v, None, None) for v in planes] + [(v, P, ga) for v, (P, ga, _) in tang.items()])
        def anchor_pt(v, P):
            if P is not None:
                return dict(P)
            q = dict(F["bmin"]); q[t] = v; return q
        for i in range(len(pts) - 1):
            (v1, P1, a1), (v2, P2, a2) = pts[i], pts[i + 1]
            if P1 is None and P2 is None:
                continue
            ha = a1 or a2
            add(("lin", t, rv(v2 - v1)), "arc_gap", dict(type="lin", axis=t, p1=anchor_pt(v1, P1), p2=anchor_pt(v2, P2), hole_axis=ha))
        lo = rv(F["bmin"][t]); hi = rv(F["bmax"][t])
        for v, (P, ga, g) in tang.items():
            d_lo, d_hi = abs(v - lo), abs(hi - v)
            for ref, dd, other in ((lo, d_lo, d_hi), (hi, d_hi, d_lo)):
                add(("lin", t, rv(dd)), "arc_pos", dict(type="lin", axis=t, p1=anchor_pt(ref, None), p2=dict(P), hole_axis=ga),
                    pos_near=dd <= other + 1e-6, pos_sym=abs(d_lo - d_hi) < 1e-2,
                    feat_size=g["dia"] / 2 / F["ext"][t] if F["ext"][t] else 0, feat_concave=bool(g["internal"]))
    # pockets and steps: size of each recessed/raised flat floor, and its position from the part edges
    big = max(F["ext"].values())
    seen_fl = set()
    for fl in F.get("floors", []):
        if fl["area"] < 0.01 * big * big:
            continue
        a = fl["axis"]; o = [t for t in AX if t != a]
        sig = (a, rv(fl["level"]), tuple(rv(fl["hi"][t] - fl["lo"][t]) for t in o))
        dup = sig in seen_fl; seen_fl.add(sig)
        for t in o:
            ext_t = fl["hi"][t] - fl["lo"][t]
            if not (0.05 < ext_t < F["ext"][t] - 0.05):
                continue
            u = [q for q in o if q != t][0]
            P1 = {a: fl["level"], u: fl["lo"][u], t: fl["lo"][t]}; P2 = dict(P1); P2[t] = fl["hi"][t]
            area = fl["area"] / (big * big)
            depth = min(abs(fl["level"] - F["bmin"][a]), abs(F["bmax"][a] - fl["level"])) / F["ext"][a] if F["ext"][a] else 0
            size = ext_t / F["ext"][t]
            add(("lin", t, rv(ext_t)), "pocket_size", dict(type="lin", axis=t, p1=P1, p2=P2, hole_axis=a),
                count=2 if dup else 1, feat_area=area, feat_depth=depth, feat_size=size)
            d_lo, d_hi = fl["lo"][t] - F["bmin"][t], F["bmax"][t] - fl["hi"][t]
            for edge, ref, dd, other in ((fl["lo"][t], F["bmin"][t], d_lo, d_hi), (fl["hi"][t], F["bmax"][t], d_hi, d_lo)):
                if abs(edge - ref) > 0.05:
                    Q1 = dict(P1); Q1[t] = ref; Q2 = dict(P1); Q2[t] = edge
                    add(("lin", t, rv(abs(edge - ref))), "pocket_pos", dict(type="lin", axis=t, p1=Q1, p2=Q2, hole_axis=a),
                        pos_near=dd <= other + 1e-6, pos_sym=abs(d_lo - d_hi) < 1e-2,
                        feat_area=area, feat_depth=depth, feat_size=size)
    # spacing between centres of equal, aligned partial arcs (e.g. the flat between two fillets)
    parts_ = [g for g in F["cyl"] if not g["full"]]
    for i, g1 in enumerate(parts_):
        for g2 in parts_[i + 1:]:
            if g1["axis"] != g2["axis"] or abs(g1["dia"] - g2["dia"]) > 1e-3:
                continue
            a, o = g1["axis"], g1["other"]
            for k in (0, 1):
                if abs(g1["c"][1 - k] - g2["c"][1 - k]) < 1e-3 and abs(g1["c"][k] - g2["c"][k]) > 0.05:
                    zc = (g1["lo"] + g1["hi"]) / 2
                    P1 = {a: zc, o[0]: g1["c"][0], o[1]: g1["c"][1]}; P2 = {a: zc, o[0]: g2["c"][0], o[1]: g2["c"][1]}
                    add(("lin", o[k], rv(abs(g1["c"][k] - g2["c"][k]))), "arc_pitch",
                        dict(type="lin", axis=o[k], p1=P1, p2=P2, hole_axis=a, pitch_r=g1["dia"] / 2,
                             convex=not g1["internal"], dir=(P1[o[1 - k]] - g1["c"][1 - k])))
    # angled walls: angles (single or included V angle) and corner positions in the top view
    inc = F.get("incl") or dict(angles=[], corners=[], csk={})
    for dm in inc["angles"]:
        add(("ang", rv(dm["value"], 1)), "angle_incl" if dm.get("included") else "angle",
            dict(type="ang", view=dm["view"], vertex=dm["vertex"], p_line=dm["p_line"], p_ref=dm["p_ref"], r=dm["r"],
                 text=dm.get("text")))
    VAX = {"top": ("x", "y", "z"), "front": ("x", "z", "y"), "right": ("y", "z", "x")}
    for dm in inc["corners"]:
        h, v, n = VAX[dm["view"]]
        P1 = {h: dm["p1"][0], v: dm["p1"][1], n: F["bmax"][n]}; P2 = {h: dm["p2"][0], v: dm["p2"][1], n: F["bmax"][n]}
        add(("lin", dm["ax"], rv(dm["value"])), "incl_corner", dict(type="lin", axis=dm["ax"], p1=P1, p2=P2, hole_axis=n))
    # edge chamfers, called out as "C X 45°" (or "C X A°") across the chamfer in the view that sees it edge-on
    for ch in F.get("chamfers", []):
        leg, other, ax = (ch["dh"], ch["dv"], ch["h"]) if ch["dh"] >= ch["dv"] else (ch["dv"], ch["dh"], ch["v"])
        a45 = abs(ch["dh"] - ch["dv"]) < 1e-3
        ang = 45 if a45 else round(math.degrees(math.atan2(other, leg)), 1)
        text = (f"{ch['n']}X " if ch["n"] > 1 else "") + ("<> X 45°" if a45 else f"<> X {ang:g}°")
        if ch.get("axial"):                       # cone on a round part: axial length X angle from the axis
            ax, leg = ch["axial"], ch["dh"]
            a45 = abs(ch["dh"] - ch["dv"]) < 1e-3 * max(1, ch["dh"])
            ang = round(math.degrees(math.atan2(ch["dv"], ch["dh"])), 1)
            text = (f"{ch['n']}X " if ch["n"] > 1 else "") + ("<> X 45°" if a45 else f"<> X {ang:g}°")
            anchor = dict(type="lin", axis=ax, p1=dict(ch["p1"]), p2=dict(ch["p2"]), text=text)
        else:
            p1 = dict(ch["p1"]); p2 = dict(p1); p2[ax] = ch["p2"][ax]
            anchor = dict(type="lin", axis=ax, p1=p1, p2=p2, hole_axis=ch["view_axis"], text=text)
        # named by the view axis (flat chamfers) or the round part's axis (cones): stable, unlike the leg axis,
        # which for equal 45 deg legs comes down to rounding
        key_ax = ch.get("axial") or ch["view_axis"]
        if ch.get("mid"):
            anchor["mid"] = dict(ch["mid"])       # drawn as a callout on a leader pointing at the chamfer
        add(("cham", key_ax, rv(leg)), "chamfer", anchor, count=ch["n"], feat_size=leg / big, new_kind=5)
    # countersinks on hole diameters (thread-entry chamfers excluded)
    for (ax, dia), v in inc["csk"].items():
        c = C.get(("dia", dia))
        if c and "hole_dia" in c["srcs"]:
            nom = float(c["thread"][1:]) if c.get("thread") else 0
            if not (nom and v[0] <= 1.15 * nom):
                c["csk"] = v
    # numeric attributes
    out = []
    for c in C.values():
        c["rel_big"] = c["value"] / big if big else 0
        c["rel_axis"] = c["value"] / ext[c["axis"]] if c["axis"] and ext[c["axis"]] else 0
        out.append(c)
    return out


SOURCES = ["overall", "level_gap", "level_pos", "hole_dia", "ext_dia", "radius_concave", "radius_convex",
           "hole_pos", "hole_pitch", "hole_span", "bolt_circle", "angle", "angle_incl", "incl_corner", "arc_gap", "arc_pos", "arc_pitch", "pocket_size", "pocket_pos",
           "hole_depth", "arc_ctr", "chamfer"]     # added later: only models trained after them know these


def part_context(F, cands):
    ext = sorted(F["ext"].values())
    nh = sum(len({g["c"] for g in gs}) for gs in F["holes"].values())
    return dict(p_n_solids=F["solids"], p_n_holes=nh, p_n_hole_groups=len(F["holes"]),
                p_n_ext_cyl=sum(1 for g in F["cyl"] if g["full"] and not g["internal"]),
                p_n_rad=sum(1 for g in F["cyl"] if not g["full"]),
                p_aspect1=ext[0] / ext[2] if ext[2] else 0, p_aspect2=ext[1] / ext[2] if ext[2] else 0,
                p_n_levels=sum(len(v) for v in F["levels"].values()), p_n_cands=len(cands))


def feature_rows(F, cands):
    ctx = part_context(F, cands)
    rows = []
    by_kind = collections.defaultdict(list)
    for c in cands:
        by_kind[(c["kind"], c["axis"])].append(c["value"])
    for c in cands:
        vals = sorted(by_kind[(c["kind"], c["axis"])])
        r = dict(kind_lin=c["kind"] == "lin", kind_dia=c["kind"] == "dia", kind_rad=c["kind"] == "rad", kind_ang=c["kind"] == "ang", has_csk=bool(c.get("csk")),
                 ax_x=c["axis"] == "x", ax_y=c["axis"] == "y", ax_z=c["axis"] == "z",
                 value=c["value"], rel_big=c["rel_big"], rel_axis=c["rel_axis"],
                 rank_in_kind=vals.index(c["value"]) / max(1, len(vals) - 1), n_in_kind=len(vals),
                 count=c["count"], through=c["through"], internal=c["internal"], n_srcs=len(c["srcs"]),
                 is_thread=bool(c.get("thread")) and c["internal"],
                 is_round=abs(c["value"] - round(c["value"])) < 1e-6,
                 is_half=abs(c["value"] * 2 - round(c["value"] * 2)) < 1e-6,
                 # where a pocket / arc position is measured from, and what it locates
                 pos_near=bool(c.get("pos_near")), pos_sym=bool(c.get("pos_sym")),
                 feat_area=c.get("feat_area", 0.0), feat_depth=c.get("feat_depth", 0.0),
                 feat_size=c.get("feat_size", 0.0), feat_concave=bool(c.get("feat_concave")),
                 from_far=bool(c.get("from_far")),
                 new_kind=int(c.get("new_kind", 0)))   # bookkeeping, not a model feature (see s2d.feedback)
        for s in SOURCES:
            r["src_" + s] = s in c["srcs"]
        r.update(ctx)
        rows.append(r)
    return rows


def label_keys(labels):
    """Map generator labels.json dimensions to candidate keys."""
    VA = {("front", "h"): "x", ("front", "v"): "z", ("top", "h"): "x", ("top", "v"): "y",
          ("right", "h"): "y", ("right", "v"): "z"}
    keys = set()
    for d in labels["dimensions"]:
        if d["kind"] == "dia" or (d["kind"] in ("h", "v") and (d.get("text") or "").startswith("Ø")):
            keys.add(("dia", rv(d["value"])))
        elif d["kind"] == "rad":
            keys.add(("rad", rv(d["value"])))
        else:
            keys.add(("lin", VA[(d["view"], d["kind"])], rv(d["value"])))
    return keys
