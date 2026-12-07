"""Turn turned parts upright (axis vertical) and extruded (prismatic) parts so their profile is the front view.

A part is prismatic along axis a when most of its side area runs parallel to a (planes whose normal is
perpendicular to a, cylinders whose axis is a) and it has several arcs around a. The front view looks
along y, so such a part is rotated to bring a onto y, keeping the profile upright.
"""
import math

import cadquery as cq
from OCP.BRepAdaptor import BRepAdaptor_Surface

AX = "xyz"


def _axis(v, tol=1e-6):
    for i, a in enumerate(AX):
        if abs(abs(v[i]) - 1) < tol:
            return a
    return None


def prismatic_axis(solid):
    side = {a: 0.0 for a in AX}
    arcs = {a: 0 for a in AX}
    total = 0.0
    for f in solid.Faces():
        A = f.Area(); total += A
        gt = f.geomType()
        if gt == "PLANE":
            n = f.normalAt(f.Center()); n = (n.x, n.y, n.z)
            for i, a in enumerate(AX):
                if abs(n[i]) < 1e-6:
                    side[a] += A
        elif gt == "CYLINDER":
            d = BRepAdaptor_Surface(f.wrapped).Cylinder().Axis().Direction()
            a = _axis((d.X(), d.Y(), d.Z()))
            if a:
                side[a] += A; arcs[a] += 1
    if not total:
        return None
    best = max(AX, key=lambda a: (arcs[a] >= 3) * side[a])
    if arcs[best] >= 3 and side[best] / total >= 0.6:
        return best
    return None


def turned_axis(solid, tol=1e-4):
    """the axis (x, y or z) of a turned part: every curved face is a cylinder, cone or torus on one common
    centre line along that axis, and every flat face is square to it. None for anything else."""
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Cone, GeomAbs_Torus, GeomAbs_Plane
    line, axis = None, None
    for f in solid.Faces():
        s = BRepAdaptor_Surface(f.wrapped)
        t = s.GetType()
        if t == GeomAbs_Plane:
            continue
        if t == GeomAbs_Cylinder:
            ax1 = s.Cylinder().Axis()
        elif t == GeomAbs_Cone:
            ax1 = s.Cone().Axis()
        elif t == GeomAbs_Torus:
            ax1 = s.Torus().Axis()
        else:
            return None
        d, p = ax1.Direction(), ax1.Location()
        a = _axis((d.X(), d.Y(), d.Z()))
        if a is None:
            return None
        o = [(p.X(), p.Y(), p.Z())[i] for i in range(3) if AX[i] != a]
        if line is None:
            line, axis = o, a
        elif a != axis or abs(o[0] - line[0]) > tol or abs(o[1] - line[1]) > tol:
            return None
    if axis is None:
        return None
    for f in solid.Faces():
        if f.geomType() == "PLANE":
            n = f.normalAt(f.Center())
            if _axis((n.x, n.y, n.z)) != axis:
                return None
    return axis


def shaft_axis(solid):
    """the axis of a long round part (a shaft, maybe with a keyway or flats): most of its area is cylinders
    along one axis and it is more than twice as long that way as across. None otherwise."""
    cyl = {a: 0.0 for a in AX}
    total = 0.0
    for f in solid.Faces():
        A = f.Area(); total += A
        if f.geomType() == "CYLINDER":
            d = BRepAdaptor_Surface(f.wrapped).Cylinder().Axis().Direction()
            a = _axis((d.X(), d.Y(), d.Z()))
            if a:
                cyl[a] += A
    a = max(AX, key=lambda k: cyl[k])
    bb = solid.BoundingBox()
    ext = {"x": bb.xlen, "y": bb.ylen, "z": bb.zlen}
    if total and cyl[a] / total >= 0.5 and ext[a] > 2 * max(v for k, v in ext.items() if k != a):
        return a
    return None


def _lay_shaft(solid, a):
    """the shaft lying along x (as shafts are drawn), turned about its axis so that its flat faces (keyway
    floor, flats) face the front view"""
    to_x = {"x": [], "y": [((0, 0, 1), -90)], "z": [((0, 1, 0), -90)]}[a]
    best = None
    for spin in (0, 90, 180, 270):
        r = solid
        for ax_, deg in to_x + ([((1, 0, 0), spin)] if spin else []):
            r = r.rotate(cq.Vector(0, 0, 0), cq.Vector(*ax_), deg)
        front = 0.0
        for f in r.Faces():
            if f.geomType() == "PLANE":
                n = f.normalAt(f.Center())
                if n.y < -1 + 1e-6:
                    front += f.Area()
        if best is None or front > best[0] + 1e-6:
            best = (front, r)
    return best[1]


def _directions(solid):
    """area-weighted directions of the part's flat-face normals and cylinder axes (sign ignored)"""
    acc = []
    for f in solid.Faces():
        gt = f.geomType()
        if gt == "PLANE":
            n = f.normalAt(f.Center()); v = (n.x, n.y, n.z)
        elif gt == "CYLINDER":
            d = BRepAdaptor_Surface(f.wrapped).Cylinder().Axis().Direction(); v = (d.X(), d.Y(), d.Z())
        else:
            continue
        k = max(range(3), key=lambda i: abs(v[i]))
        if v[k] < 0:
            v = tuple(-c for c in v)
        for e in acc:
            if sum(a * b for a, b in zip(e[0], v)) > 1 - 1e-6:
                e[1] += f.Area(); break
        else:
            acc.append([v, f.Area()])
    return sorted(acc, key=lambda e: -e[1])


MIN_TILT = 5.0      # degrees


def _square_share(solid):
    """share of the flat-face area that already faces x, y or z"""
    tot = sq = 0.0
    for f in solid.Faces():
        if f.geomType() == "PLANE":
            n = f.normalAt(f.Center()); A = f.Area(); tot += A
            if _axis((n.x, n.y, n.z)):
                sq += A
    return sq / tot if tot else 0.0


def _square_in_plane(solid, d1):
    """A part whose main faces are already square can still be turned about them: a plate lying flat but at
    33 deg in plan. Its walls (faces standing at right angles to the main faces) then mostly share one off-square
    angle. Turn it about the main axis when that angle carries more wall area than the square walls do; walls at
    many angles (a hexagon, an octagon) or mostly square walls with a few slanted ones are left as they are."""
    k = max(range(3), key=lambda i: abs(d1[i]))
    i, j = (k + 1) % 3, (k + 2) % 3          # right-handed: turning about +k takes i towards j
    bins, curved = [], 0.0                    # [angle folded into [-45, 45), wall area]; curved wall area
    for f in solid.Faces():
        if f.geomType() == "CYLINDER":        # a curved wall has no angle, but counts against a slanted one
            d = BRepAdaptor_Surface(f.wrapped).Cylinder().Axis().Direction()
            if abs((d.X(), d.Y(), d.Z())[k]) > 1 - 1e-4:
                curved += f.Area()
        if f.geomType() != "PLANE":
            continue
        n = f.normalAt(f.Center()); v = (n.x, n.y, n.z)
        if abs(v[k]) > 1e-4:
            continue
        a = (math.degrees(math.atan2(v[j], v[i])) + 45.0) % 90.0 - 45.0
        for b in bins:
            if abs(b[0] - a) < 0.5 or abs(abs(b[0] - a) - 90.0) < 0.5:
                b[1] += f.Area(); break
        else:
            bins.append([a, f.Area()])
    if not bins:
        return solid, 0.0
    square = sum(w for a, w in bins if abs(a) < 0.5)
    a, w = max(bins, key=lambda b: b[1])
    if abs(a) < MIN_TILT or w <= square or w <= 0.5 * (sum(b[1] for b in bins) + curved):
        return solid, 0.0
    c = solid.Center()
    return solid.rotate(c, c + cq.Vector(*(float(m == k) for m in range(3))), -a), abs(a)


def square_up(solid):
    """A part placed at an odd angle (say tilted 33 deg in its assembly) is turned so its largest flat faces
    are square to x, y and z, keeping it as close to how it was placed as possible. (solid, angle turned)."""
    dirs = _directions(solid)
    if not dirs:
        return solid, 0.0
    d1 = dirs[0][0]
    perp = [v for v, _ in dirs[1:] if abs(sum(a * b for a, b in zip(d1, v))) < 1e-4]
    if _axis(d1):
        return _square_in_plane(solid, d1)     # main faces square: maybe turned about them (a plate at 33 deg)
    d2 = perp[0] if perp else None
    if d2 is None and dirs[0][1] < 0.5 * sum(a for _, a in dirs):
        return solid, 0.0          # no two faces at right angles (a wedge, a tetrahedron): no "straight" to go to
    cross = lambda a, b: (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])
    unit = lambda v: tuple(c / math.sqrt(sum(x * x for x in v)) for c in v)
    if d2 is None:                    # one main direction only: any perpendicular will do as the second
        k = min(range(3), key=lambda i: abs(d1[i]))
        d2 = unit(cross(d1, tuple(float(i == k) for i in range(3))))
    dot = sum(a * b for a, b in zip(d1, d2))
    d2 = unit(tuple(b - dot * a for a, b in zip(d1, d2)))
    d3 = cross(d1, d2)

    def nearest(v, taken):
        k = max((i for i in range(3) if i not in taken), key=lambda i: abs(v[i]))
        return k, tuple(float(i == k) * (1 if v[k] >= 0 else -1) for i in range(3))
    k1, e1 = nearest(d1, ())
    k2, e2 = nearest(d2, (k1,))
    e3 = cross(e1, e2)
    # rotation R = E D^T sends d1 -> e1, d2 -> e2, d3 -> e3
    D, E = (d1, d2, d3), (e1, e2, e3)
    R = [[sum(E[k][i] * D[k][j] for k in range(3)) for j in range(3)] for i in range(3)]
    import numpy as np
    R = np.array(R)
    th = math.acos(max(-1.0, min(1.0, (np.trace(R) - 1) / 2)))
    # Small angles are draft or taper on a square part, not tilt (e.g. a 1.1 deg drafted wall that happens to
    # be the largest face); a part that is mostly square already is left as it is.
    if math.degrees(th) < MIN_TILT or _square_share(solid) >= 0.5:
        return solid, 0.0
    w, V = np.linalg.eig(R)                       # rotation axis: the eigenvector with eigenvalue 1
    ax = np.real(V[:, int(np.argmin(abs(w - 1)))]); ax /= np.linalg.norm(ax)
    K = np.array([[0, -ax[2], ax[1]], [ax[2], 0, -ax[0]], [-ax[1], ax[0], 0]])
    rod = lambda t: np.eye(3) + math.sin(t) * K + (1 - math.cos(t)) * K @ K
    if np.abs(rod(th) - R).max() > np.abs(rod(-th) - R).max():
        th = -th
    c = solid.Center()
    return solid.rotate(c, c + cq.Vector(*ax), math.degrees(th)), abs(math.degrees(th))


def orient(solid):
    """Return (solid, note). Parts placed at an odd angle are first squared up to their own faces. Turned
    parts stand on their axis (z up: the round view is the top view and the profile the front view, as
    turned parts are usually drawn); prismatic parts along x or z are turned so their profile is the front
    view."""
    solid, tilt = square_up(solid)
    note_tilt = f"squared up: the part sat {tilt:.0f}° off square in the file" if tilt else None
    s, note = _orient_square(solid)
    return s, "; ".join(n for n in (note_tilt, note) if n) or None


def _orient_square(solid):
    t = turned_axis(solid)
    if t:                  # long shafts stay lying down (drawn side-on); short parts (bushings, flanges) stand up
        bb = solid.BoundingBox()
        ext = {"x": bb.xlen, "y": bb.ylen, "z": bb.zlen}
        if ext[t] > 2 * max(v for k, v in ext.items() if k != t):
            t = None
    if t == "z":
        return solid, None
    if t == "x":       # x -> z: rotate -90 deg about Y
        return (solid.rotate(cq.Vector(0, 0, 0), cq.Vector(0, 1, 0), -90),
                "turned part: stood on its axis, round view on top")
    if t == "y":       # y -> z: rotate +90 deg about X
        return (solid.rotate(cq.Vector(0, 0, 0), cq.Vector(1, 0, 0), 90),
                "turned part: stood on its axis, round view on top")
    sa = shaft_axis(solid)
    if sa:
        return _lay_shaft(solid, sa), "shaft: laid along its length, flats and keyways facing the front view"
    a = prismatic_axis(solid)
    if a in (None, "y"):
        return solid, None
    if a == "z":       # profile in XY -> rotate +90 deg about X: y -> z (up), z -> -y (towards viewer)
        rot = solid.rotate(cq.Vector(0, 0, 0), cq.Vector(1, 0, 0), 90)
    else:              # a == "x": profile in YZ -> rotate about Z: x -> y
        rot = solid.rotate(cq.Vector(0, 0, 0), cq.Vector(0, 0, 1), 90)
    return rot, f"profile view: part turned so its {a.upper()} extrusion faces the front view"
