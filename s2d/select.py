"""Turn model-selected candidates into drawing specs."""
import json

CIRCLE_VIEW = {"z": "top", "x": "right", "y": "front"}
HV = {"front": {"x": "h", "z": "v"}, "top": {"x": "h", "y": "v"}, "right": {"y": "h", "z": "v"}}
ANGLES = [45, 135, 225, 315, 20, 160, 200, 340, 70, 110, 250, 290]


def _num(v, places=2):
    """A size as the dimensions show it: at most two decimals (one for angles), no trailing zeros."""
    s = f"{v:.{places}f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def p2(view, p):
    return {"front": (p["x"], p["z"]), "top": (p["x"], p["y"]), "right": (p["y"], p["z"])}[view]


def to_specs(sel):
    dims, centers, axes, ang = [], [], [], {}

    def next_angle(v):
        ang[v] = ang.get(v, -1) + 1; return ANGLES[ang[v] % len(ANGLES)]

    lin = []
    for c in sel:
        a = c["anchor"]
        if a["type"] == "lin":
            ax = a["axis"]
            if "hole_axis" in a:
                view = CIRCLE_VIEW[a["hole_axis"]]
            else:
                view = "top" if ax == "y" else "front"
            kind = HV[view][ax]
            side = ("below" if kind == "h" else "right") if "hole_axis" not in a else ("above" if kind == "h" else "left")
            d = dict(view=view, kind=kind, p1=p2(view, a["p1"]), p2=p2(view, a["p2"]), value=c["value"],
                     name=json.dumps(c["key"]), side=side)
            if a.get("text"):                    # a dimension with its own wording
                d["text"] = a["text"]
            if a.get("mid"):                     # a chamfer: callout on a leader pointing at it, beside the part
                dims.append(dict(view=view, kind="note", c=p2(view, a["mid"]), value=c["value"],
                                 name=json.dumps(c["key"]), text=a.get("text") or "<>", angle=45))
                continue
            if a.get("pitch_r"):                 # spacing of two fillets: dimension right next to them
                k2 = 1 if kind == "h" else 0
                d["at"] = min(d["p1"][k2], d["p2"][k2]) - 1.75 * a["pitch_r"]
                dims.append(d)
                continue
            lin.append(d)
        elif a["type"] == "dia":
            ax = a["axis"]
            if a.get("bc"):
                view = CIRCLE_VIEW[ax]
                dims.append(dict(view=view, kind="dia", c=p2(view, a["center"]), r=a["r"], value=c["value"],
                                 name=json.dumps(c["key"]), angle=next_angle(view), text="Ø<> BC"))
                axes.append(dict(view=view, circle=a["r"], center=p2(view, a["center"])))
            elif not c["internal"] and ax == "x":          # shaft convention: Ø as linear dim in the side view
                xm = (a["lo"] + a["hi"]) / 2
                ctr = a["center"]
                lo = dict(ctr, x=xm, z=ctr["z"] - a["r"]); hi = dict(ctr, x=xm, z=ctr["z"] + a["r"])
                dims.append(dict(view="front", kind="v", p1=p2("front", lo), p2=p2("front", hi), value=c["value"],
                                 name=json.dumps(c["key"]), at=xm, text="Ø<>", side="right", tier=1))
            else:
                view = CIRCLE_VIEW[ax]
                n = c["count"]
                body = c["thread"] if (c.get("thread") and c["internal"]) else "Ø<>"
                txt = (f"{n}X " if n > 1 else "") + body + (" THRU" if c["internal"] and c["through"] else "")
                if c.get("csk"):
                    cd, ca = c["csk"]
                    w = (cd - c["value"]) / 2
                    if cd <= 1.3 * c["value"] and abs(ca - 90) < 0.5:   # a small 45 deg cone is an edge chamfer
                        txt += f" {_num(w)} X 45° CHAM"
                    else:
                        txt += f" CSK Ø{_num(cd)} X {_num(ca, 1)}°"
                d = dict(view=view, kind="dia", c=p2(view, a["center"]), r=a["r"], value=c["value"],
                         name=json.dumps(c["key"]), angle=next_angle(view), text=txt)
                if ax == "z" and c["internal"] and "hi" in a:      # the same size across the hole in the side view
                    ctr = a["center"]          # (used instead when the plan view is dimensioned by ordinates)
                    e1 = dict(ctr, y=ctr["y"] - a["r"], z=a["hi"]); e2 = dict(ctr, y=ctr["y"] + a["r"], z=a["hi"])
                    b1 = dict(e1, z=a["lo"]); b2 = dict(e2, z=a["lo"])     # the same across the bottom face
                    d["side_alt"] = dict(view="right", kind="h", p1=p2("right", e1), p2=p2("right", e2), side="above",
                                         text=txt, lo_p1=p2("right", b1), lo_p2=p2("right", b2))
                dims.append(d)
        elif a["type"] == "ang":
            dims.append(dict(view=a["view"], kind="ang", vertex=a["vertex"], p_line=a["p_line"], p_ref=a["p_ref"],
                             r=a["r"], value=c["value"], name=json.dumps(c["key"]), text=a.get("text")))
        else:  # radius
            view = CIRCLE_VIEW[a["axis"]]
            n = c.get("n_same", 1)
            dims.append(dict(view=view, kind="rad", c=p2(view, a["center"]), r=a["r"], value=c["value"],
                             name=json.dumps(c["key"]), angle=a["ang"] if "ang" in a else next_angle(view),
                             text=(f"{n}X " if n > 1 else "") + "R<>",
                             outside="ang" in a and c["srcs"] <= {"radius_convex"},
                             inside="ang" in a and c["srcs"] <= {"radius_concave"}))
    # the same span measured twice (candidates whose values differ only by rounding) is drawn once
    uniq = []
    for d in lin:
        k = 0 if d["kind"] == "h" else 1
        lo, hi = sorted((d["p1"][k], d["p2"][k])); tol = max(0.02, 2e-4 * d["value"])
        dup = [i for i, u in enumerate(uniq) if u["view"] == d["view"] and u["kind"] == d["kind"]
               and abs(u["_lo"] - lo) < tol and abs(u["_hi"] - hi) < tol]
        if not dup:
            uniq.append(dict(d, _lo=lo, _hi=hi))
        elif d.get("text") and not uniq[dup[0]].get("text"):    # keep the worded one (e.g. "0.16 X 45°")
            uniq[dup[0]] = dict(d, _lo=lo, _hi=hi)
    lin = [{k_: v_ for k_, v_ in d.items() if k_ not in ("_lo", "_hi")} for d in uniq]
    # stack linear dims in tiers per (view, side): shortest closest to the part
    groups = {}
    for d in lin:
        groups.setdefault((d["view"], d["side"]), []).append(d)
    for g in groups.values():
        for i, d in enumerate(sorted(g, key=lambda d: d["value"])):
            d["tier"] = i + 1; dims.append(d)
    return dims, centers, axes


def hole_centers(F):
    out = []
    for (a, d), gs in F["holes"].items():
        view = CIRCLE_VIEW[a]
        for g in gs:
            o = g["other"]; p = {a: 0, o[0]: g["c"][0], o[1]: g["c"][1]}
            out.append(dict(view=view, c=p2(view, p), r=d / 2))
    return out



def drop_redundant(sel):
    """An overall size that equals the diameter of a round part is the same dimension twice."""
    ext = [c for c in sel if c["kind"] == "dia" and not c["internal"]]
    out = []
    for c in sel:
        if c["kind"] == "lin" and c["srcs"] <= {"overall", "level_gap", "level_pos"} and any(
                abs(c["value"] - e["value"]) < 1e-3 and e["anchor"]["axis"] != c["axis"] for e in ext):
            continue
        out.append(c)
    return out


