"""Dimension corrections from users, saved as training examples.

Each correction is a folder in the feedback directory (default: <repo>/feedback, or $S2D_FEEDBACK_DIR):

    feedback/<id>/model.step     the part, in the orientation it was drawn in
    feedback/<id>/labels.json    {"keep": [candidate keys the person wants], "model_keep": [...], "added": [...],
                                  "removed": [...], "part": name, "units": ..., "saved": time}

That is the same layout as the reviewed real parts, so training/learn_from_feedback.py can feed it straight into
augment_real.py / relabel_real.py and retrain the selector.
"""
import hashlib, json, os, re, shutil, time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FEEDBACK_DIR = os.environ.get("S2D_FEEDBACK_DIR") or os.path.join(HERE, "feedback")


def save_correction(out, item, keep_keys, feedback_dir=None):
    """Store one corrected part. Returns (feedback id, n added, n removed)."""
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
    added = [k for k in keep if json.dumps(k) not in ms]
    removed = [k for k in model if json.dumps(k) not in ks]
    json.dump(dict(keep=keep, model_keep=model, added=added, removed=removed, part=p["name"], units=report["units"],
                   cands_version=CANDS_VERSION, saved=time.strftime("%Y-%m-%d %H:%M:%S")),
              open(os.path.join(d, "labels.json"), "w"), indent=1)
    return fid, len(added), len(removed)


def list_corrections(feedback_dir=None):
    feedback_dir = feedback_dir or FEEDBACK_DIR
    if not os.path.isdir(feedback_dir):
        return []
    return sorted(f for f in os.listdir(feedback_dir)
                  if os.path.exists(os.path.join(feedback_dir, f, "labels.json"))
                  and os.path.exists(os.path.join(feedback_dir, f, "model.step")))


# measurements added after the shipped model was trained: only the corrections model uses them
NEW_FEATURES = ["pos_near", "pos_sym", "feat_area", "feat_depth", "feat_size", "feat_concave", "from_far",
                "src_hole_depth", "src_arc_ctr"]
# version of the candidate list a correction was made with. Version 2 added hole positions from the far edge
# and blind-hole / counterbore depths, version 3 arc and slot centre positions. A correction could only tick the kinds
# its list offered, so training skips newer kinds there.
CANDS_VERSION = 3


class Blend:
    """Weighted probability of the shipped model and a model trained on corrections (scikit-learn style).
    n_base: the shipped model reads only the first n_base feature columns (newer measurements come after)."""

    def __init__(self, base, new, w_new=0.5, n_base=None):
        self.base, self.new, self.w_new, self.n_base = base, new, w_new, n_base

    def predict_proba(self, X):
        n = getattr(self, "n_base", None)
        Xb = X[:, :n] if n else X
        return (1 - self.w_new) * self.base.predict_proba(Xb) + self.w_new * self.new.predict_proba(X)
