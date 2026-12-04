"""Retrain the dimension selector from corrections people saved in the web app.

python training/learn_from_feedback.py [--feedback feedback] [--work training_runs/feedback]
                                       [--per-part 60] [--extra-table OLD_TABLE.csv ...] [--install]

1. Reads every correction in the feedback folder (see s2d/feedback.py) and matches its kept dimensions to the
   part's candidate dimensions.
2. Makes rotated / mirrored / scaled variants of each corrected part with augment_real.py + relabel_real.py.
3. Scores fairly, leaving one corrected part out at a time (eval_lofo.py): the current model against the
   updated one on parts the updated one was not trained on.
4. Trains the update on all corrections (+ any --extra-table, e.g. earlier reviewed-part tables) and saves
   models/selector_feedback.joblib: the original model blended 50/50 with the model learnt from corrections.
   --install also makes it the model the app and converter use (the old one is kept as a backup).
"""
import argparse, datetime, json, os, shutil, subprocess, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
MODEL = os.path.join(ROOT, "models", "selector_combined.joblib")


def snap_labels(fb_dir, ids):
    """Kept keys as exactly the candidate keys found when the saved STEP is read back."""
    import cadquery as cq
    from s2d.features import extract, candidates
    out, lost = {}, 0
    for fid in ids:
        lab = json.load(open(os.path.join(fb_dir, fid, "labels.json")))
        C = [tuple(c["key"]) for c in candidates(extract(cq.importers.importStep(os.path.join(fb_dir, fid, "model.step"))))]
        keep = []
        for k in lab["keep"]:
            same = [c for c in C if c[0] == k[0] and (k[0] not in ("lin", "cham") or c[1] == k[1])]   # axis matters for both
            best = min(same, key=lambda c: abs(c[-1] - k[-1]), default=None)
            if best is not None and abs(best[-1] - k[-1]) <= 0.002 and list(best) not in keep:
                keep.append(list(best))
            else:
                lost += 1
        out[fid] = dict(keep=keep)
        print(f"  {fid}: {len(keep)} dimensions kept ({len(lab.get('added', []))} added, "
              f"{len(lab.get('removed', []))} removed by the reviewer)")
    if lost:
        print(f"  ! {lost} kept dimension(s) not found when the part was read back; left out")
    return out


def run(*args):
    print("  $", " ".join(os.path.basename(a) if os.path.isabs(a) else a for a in args[1:4]), "...", flush=True)
    subprocess.run([sys.executable, *args], check=True, cwd=ROOT)


def main():
    from s2d.feedback import FEEDBACK_DIR, list_corrections, Blend, NEW_FEATURES
    ap = argparse.ArgumentParser()
    ap.add_argument("--feedback", default=FEEDBACK_DIR)
    ap.add_argument("--work", default=os.path.join(ROOT, "training_runs", "feedback"))
    ap.add_argument("--per-part", type=int, default=60, help="variants per corrected part (max 384)")
    ap.add_argument("--extra-table", nargs="*", default=[], help="earlier augment_real tables to train on as well")
    ap.add_argument("--install", action="store_true", help="replace models/selector_combined.joblib")
    ap.add_argument("--w-new", type=float, default=0.5, help="weight of the corrections model in the blend")
    ap.add_argument("--no-new-features", action="store_true", help="train only on the shipped model's features")
    ap.add_argument("--threshold", type=float, help="selection threshold of the saved model (default: keep)")
    ap.add_argument("--workers", type=int, help="parallel processes for the variants (default: one per CPU; "
                    "fewer if memory is short)")
    a = ap.parse_args()

    ids = list_corrections(a.feedback)
    if not ids:
        sys.exit(f"No corrections in {a.feedback}. Save some from the web app first.")
    print(f"{len(ids)} corrected part(s) in {a.feedback}")
    os.makedirs(a.work, exist_ok=True)
    labels = os.path.join(a.work, "labels.json")
    json.dump(snap_labels(a.feedback, ids), open(labels, "w"), indent=1)

    aug = os.path.join(a.work, "aug")
    shutil.rmtree(aug, ignore_errors=True)
    run(os.path.join(ROOT, "training", "augment_real.py"), labels, a.feedback, aug,
        str(min(384, a.per_part) * len(ids)), "--no-step", "--cache", os.path.join(a.work, "cache"),
        *(["--workers", str(a.workers)] if a.workers else []))
    run(os.path.join(ROOT, "training", "relabel_real.py"), labels, a.feedback, aug)
    tables = [os.path.join(aug, "table.csv")] + a.extra_table

    # corrections made before a candidate kind existed could not tick it: don't count it as "not wanted" there
    import pandas as pd
    from s2d.feedback import CANDS_VERSION
    ver = {i: json.load(open(os.path.join(a.feedback, i, "labels.json"), encoding="utf-8")).get("cands_version", 1)
           for i in ids}
    old = {i for i, v in ver.items() if v < CANDS_VERSION}
    t0 = pd.read_csv(tables[0])
    if old and "new_kind" in t0.columns:
        drop = t0.new_kind.astype(int) > t0.family.map(ver).fillna(CANDS_VERSION)
        t0[~drop].to_csv(tables[0], index=False)
        print(f"  {drop.sum()} rows of newer candidate kinds left out for {len(old)} corrections made before them")

    import joblib, numpy as np, pandas as pd
    B = joblib.load(MODEL)
    base = B["model"].base if isinstance(B["model"], Blend) else B["model"]   # always blend onto the original

    # score against the original model: an installed update has already seen these parts, so it would look too good
    base_path = MODEL
    if isinstance(B["model"], Blend):
        base_path = os.path.join(a.work, "original_model.joblib")
        nb = getattr(B["model"], "n_base", None) or len(B["features"])
        joblib.dump(dict(B, model=base, features=list(B["features"])[:nb], threshold=0.5,
                         trained_on="original model (before corrections)"), base_path)

    families = pd.concat([pd.read_csv(t, usecols=["family"]) for t in tables]).family.nunique()
    if families >= 2:
        metrics = os.path.join(a.work, "eval.json")
        run(os.path.join(ROOT, "training", "eval_lofo.py"), metrics, *tables, "--base", base_path,
            "--new-features", "" if a.no_new_features else ",".join(NEW_FEATURES), "--w-new", str(a.w_new),
            "--test-families", ",".join(ids))
        res = json.load(open(metrics))["overall"]
        print("\nOn corrected parts, each scored by a model that did not train on it:")
        for r in ("base", "blend"):
            s = res[r]
            print(f"  {'original model' if r == 'base' else 'updated model':14s} precision {s['precision']:.1%}  "
                  f"recall {s['recall']:.1%}  F1 {s['f1']:.1%}  sheets exactly right {s['exact']:.1%}")
        if res["blend"]["f1"] < res["base"]["f1"]:
            print("  ! the update scores lower than the current model; collect more corrections before installing")
    else:
        print("\n(only one corrected part: no fair before/after score yet; save corrections for more parts)")

    from sklearn.ensemble import HistGradientBoostingClassifier
    df = pd.concat([pd.read_csv(t) for t in tables], ignore_index=True)
    base_feats = list(B["features"])[:getattr(B["model"], "n_base", None) or len(B["features"])]
    feats = base_feats + ([] if a.no_new_features else NEW_FEATURES)
    for c in feats:
        if c not in df.columns:
            df[c] = 0
    new = HistGradientBoostingClassifier(max_iter=300, learning_rate=0.08, max_leaf_nodes=31, l2_regularization=1.0,
                                         random_state=0).fit(df[feats].astype(float).values, df.label.values)
    out = os.path.join(ROOT, "models", "selector_feedback.joblib")
    thr = a.threshold if a.threshold is not None else B["threshold"]
    known = max(ver.values()) if ver else 1          # kinds of dimension at least one correction could tick
    joblib.dump(dict(model=Blend(base, new, w_new=a.w_new, n_base=len(base_feats)), features=feats, threshold=thr,
                     cands_version=known,
                     trained_on=f"{B.get('trained_on', 'original model')}; blended with {df.part.nunique()} variants "
                                f"of {df.family.nunique()} corrected parts ({datetime.date.today()})"), out)
    print(f"\nsaved {out}")
    if a.install:
        bak = MODEL.replace(".joblib", f".backup-{datetime.datetime.now():%Y%m%d-%H%M%S}.joblib")
        shutil.copyfile(MODEL, bak); shutil.copyfile(out, MODEL)
        print(f"installed as {MODEL} (previous model kept as {os.path.basename(bak)}); restart the app to use it")
    else:
        print("try it with:  python convert.py part.stp --model models/selector_feedback.joblib   "
              "(add --install to make it the default)")


if __name__ == "__main__":
    main()
