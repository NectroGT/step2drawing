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


def orient(solid):
    """Return (solid, note). Turned parts stand on their axis (z up: the round view is the top view and the
    profile the front view, as turned parts are usually drawn); prismatic parts along x or z are turned so
    their profile is the front view."""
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
