"""Dimension corrections from users, saved as training examples.

Each correction is a folder in the feedback directory (default: <repo>/feedback, or $S2D_FEEDBACK_DIR):

    feedback/<id>/model.step     the part, in the orientation it was drawn in
    feedback/<id>/labels.json    {"keep": [candidate keys the person wants], "model_keep": [...], "added": [...],
                                  "removed": [...], "part": name, "units": ..., "saved": time}
    feedback/<id>/layout.json    where the labels went: each label's position, the positions the layout tried for it
                                 and which won, the labels the person moved (from where to where), rewritten
                                 callout text and hand-added measurements. For learning label placement.

That is the same layout as the reviewed real parts, so training/learn_from_feedback.py can feed it straight into
augment_real.py / relabel_real.py and retrain the selector.
"""
import hashlib, json, os, re, shutil, time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FEEDBACK_DIR = os.environ.get("S2D_FEEDBACK_DIR") or os.path.join(HERE, "feedback")


def shape_signature(step_path):
    """Fingerprint of a part's shape that survives re-exporting: volume, surface area, face count and size
    (in the orientation it was drawn in)."""
    import cadquery as cq
    sh = cq.importers.importStep(step_path)
    solids = [s for v in sh.vals() for s in v.Solids()]
    bb = cq.Compound.makeCompound(solids).BoundingBox()
    return dict(volume=sum(s.Volume() for s in solids), area=sum(s.Area() for s in solids),
                faces=sum(len(s.Faces()) for s in solids), size=[bb.xlen, bb.ylen, bb.zlen])


def _same_shape(a, b, tol=1e-4):
    rel = lambda x, y: abs(x - y) <= tol * max(abs(x), abs(y), 1e-9)
    return (a["faces"] == b["faces"] and rel(a["volume"], b["volume"]) and rel(a["area"], b["area"])
            and all(abs(x - y) <= tol * max(a["size"]) + 1e-6 for x, y in zip(a["size"], b["size"])))


def _earlier_corrections_of(sig, name, feedback_dir, skip):
    """Corrections of the same part saved before (same name and shape), whatever their folder is called."""
    out = []
    for d in list_corrections(feedback_dir):
        if d == skip:
            continue
        lp = os.path.join(feedback_dir, d, "labels.json")
        try:
            lab = json.load(open(lp, encoding="utf-8"))
            if lab.get("part") != name:
                continue
            old = lab.get("shape")
            if old is None:                          # saved before shapes were recorded: work it out once
                old = lab["shape"] = shape_signature(os.path.join(feedback_dir, d, "model.step"))
                json.dump(lab, open(lp, "w", encoding="utf-8"), indent=1)
            if _same_shape(sig, old):
                out.append(d)
        except Exception:
            continue
    return out


def save_correction(out, item, keep_keys, feedback_dir=None):
    """Store one corrected part; a correction of the same part saved earlier is replaced.
    Returns (feedback id, n added, n removed)."""
    feedback_dir = feedback_dir or FEEDBACK_DIR
    report = json.load(open(os.path.join(out, "report.json"), encoding="utf-8"))
    p = next(p for p in report["parts"] if p["item"] == item)
    folder = os.path.join(out, p["folder"])
    step = os.path.join(folder, "part.step")
    cands = json.load(open(os.path.join(folder, "candidates.json"), encoding="utf-8"))
    with open(step, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()[:10]
    keep = [list(k) for k in keep_keys]
    ks = {json.dumps(k) for k in keep}
    model = [c["key"] for c in cands if c["model"]]
    ms = {json.dumps(k) for k in model}
    name = re.sub(r"[^A-Za-z0-9]+", "_", p["name"]).strip("_").lower()[:30] or "part"
    fid = f"fb_{digest}_{name}"                    # same part saved again replaces its earlier correction
    d = os.path.join(feedback_dir, fid)
    os.makedirs(d, exist_ok=True)
    shutil.copyfile(step, os.path.join(d, "model.step"))
    sig = shape_signature(step)
    for old in _earlier_corrections_of(sig, p["name"], feedback_dir, skip=fid):
        shutil.rmtree(os.path.join(feedback_dir, old), ignore_errors=True)
    added = [k for k in keep if json.dumps(k) not in ms]
    removed = [k for k in model if json.dumps(k) not in ks]
    json.dump(dict(keep=keep, model_keep=model, added=added, removed=removed, part=p["name"], units=report["units"],
                   cands_version=CANDS_VERSION, shape=sig, saved=time.strftime("%Y-%m-%d %H:%M:%S")),
              open(os.path.join(d, "labels.json"), "w"), indent=1)
    layout = layout_record(folder, report["units"])
    lp = os.path.join(d, "layout.json")
    if layout:
        json.dump(layout, open(lp, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    elif os.path.exists(lp):                       # a re-sent correction drawn before positions were recorded
        os.remove(lp)
    return fid, len(added), len(removed)


def _load(folder, name, empty):
    try:
        return json.load(open(os.path.join(folder, name), encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return empty


def layout_record(folder, units):
    """How the sheet's labels were laid out and what the person changed, for learning label placement.
    Positions are true size in the file's units, from the origin of the view the label belongs to, so they
    don't depend on the drawing scale or where the views sit on the sheet. None if the sheet has no record."""
    L = _load(folder, "label_pos.json", None)
    if not L or "tried" not in L:
        return None
    sc = L["scale"]
    rel = lambda v, x, y: [(x - L["off"][v][0]) / sc, (y - L["off"][v][1]) / sc] if v in L["off"] else None
    moves = _load(folder, "move_log.json", {})
    final = {l["id"]: l for l in L["labels"]}
    for lid, m in moves.items():              # where it ended up (the latest move), as drawn
        if lid in final:
            m["final_at"] = rel(final[lid]["view"], final[lid]["x"], final[lid]["y"])
    views = {v: [(b[0] - L["off"][v][0]) / sc, (b[1] - L["off"][v][1]) / sc,
                 (b[2] - L["off"][v][0]) / sc, (b[3] - L["off"][v][1]) / sc] for v, b in (L.get("views") or {}).items()}
    return dict(
        version=1, units=units, drawing_scale=sc,
        text_h=(L["text_h"] / sc) if L.get("text_h") else None,
        views=views,                                   # each view's box, from its origin
        labels=[dict(id=l["id"], text=l["text"], view=l["view"], at=rel(l["view"], l["x"], l["y"]),
                     moved=l["id"] in moves) for l in L["labels"]],
        moved=moves,                                   # label id -> layout_at, tried, moved_to, final_at, moves
        kept=[dict(id=k, **v) for k, v in L["tried"].items() if k not in moves],   # left where the layout put them
        texts=_load(folder, "texts.json", {}),         # callout text the person rewrote
        added=_load(folder, "added.json", []),         # measurements the person added by hand
    )


def list_corrections(feedback_dir=None):
    feedback_dir = feedback_dir or FEEDBACK_DIR
    if not os.path.isdir(feedback_dir):
        return []
    return sorted(f for f in os.listdir(feedback_dir)
                  if os.path.exists(os.path.join(feedback_dir, f, "labels.json"))
                  and os.path.exists(os.path.join(feedback_dir, f, "model.step")))


# measurements added after the shipped model was trained: only the corrections model uses them
NEW_FEATURES = ["pos_near", "pos_sym", "feat_area", "feat_depth", "feat_size", "feat_concave", "from_far",
                "src_hole_depth", "src_arc_ctr", "src_chamfer"]
# version of the candidate list a correction was made with. Version 2 added hole positions from the far edge
# and blind-hole / counterbore depths, version 3 arc and slot centre positions, version 5 edge chamfers (version 4
# offered none). A correction could only tick the kinds its list offered, so training skips newer kinds there.
CANDS_VERSION = 5


class Blend:
    """Weighted probability of the shipped model and a model trained on corrections (scikit-learn style).
    n_base: the shipped model reads only the first n_base feature columns (newer measurements come after)."""

    def __init__(self, base, new, w_new=0.5, n_base=None):
        self.base, self.new, self.w_new, self.n_base = base, new, w_new, n_base

    def predict_proba(self, X):
        n = getattr(self, "n_base", None)
        Xb = X[:, :n] if n else X
        return (1 - self.w_new) * self.base.predict_proba(Xb) + self.w_new * self.new.predict_proba(X)
