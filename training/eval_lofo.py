"""Leave-one-part-out comparison of selector training recipes on reviewed real parts.

python training/eval_lofo.py OUT_METRICS.json TABLE.csv [TABLE.csv ...] [--base models/selector_combined.joblib]
                             [--test-families a,b,c]

Each TABLE.csv is an augment_real.py + relabel_real.py output (one row per candidate dimension of a part variant,
'family' = the reviewed part it came from). For every held-out family, each recipe is trained on the other families
only and scored on the held-out family's variants:

  base           the shipped model as is (with --base). Only a fair test on families it was NOT trained on:
                 restrict scoring to new parts with --test-families.
  base+finetune  the shipped model with extra boosting rounds fitted on the training families (warm start)
  retrain        a fresh model on the training families only
  blend          mean probability of base and retrain

Scores: candidate-level precision / recall / F1 (micro over all variants) and the share of variants whose kept set is
exactly right.
"""
import argparse, json, copy, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # repo root: models may use s2d classes
import numpy as np, pandas as pd, joblib
from sklearn.ensemble import HistGradientBoostingClassifier

NON = {"part", "family", "key", "label"}


def fresh(**kw):
    p = dict(max_iter=300, learning_rate=0.08, max_leaf_nodes=31, l2_regularization=1.0, random_state=0)
    p.update(kw)
    return HistGradientBoostingClassifier(**p)


def finetune(base_model, X, y, extra=60, lr=0.04):
    m = copy.deepcopy(base_model)
    m.set_params(warm_start=True, max_iter=m.n_iter_ + extra, learning_rate=lr, early_stopping=False)
    return m.fit(X, y)


def scores(y, p, parts):
    y = y.astype(bool); p = p.astype(bool); tp = (y & p).sum()
    P = tp / max(1, p.sum()); R = tp / max(1, y.sum()); F = 2 * P * R / max(1e-9, P + R)
    exact = pd.DataFrame(dict(part=parts, ok=(y == p))).groupby("part")["ok"].all().mean()
    return dict(precision=round(float(P), 3), recall=round(float(R), 3), f1=round(float(F), 3), exact=round(float(exact), 3),
                tp=int(tp), pred=int(p.sum()), true=int(y.sum()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out"); ap.add_argument("tables", nargs="+")
    ap.add_argument("--base"); ap.add_argument("--test-families", default="")
    ap.add_argument("--new-features", default="", help="extra columns only the retrained model may use")
    ap.add_argument("--w-new", default="0.5", help="weight(s) of the retrained model in the blend, e.g. 0.5,0.7")
    a = ap.parse_args()
    df = pd.concat([pd.read_csv(t) for t in a.tables], ignore_index=True)
    B = joblib.load(a.base) if a.base else None
    FEATS = B["features"] if B else [c for c in df.columns if c not in NON]
    for c in FEATS:
        if c not in df.columns:
            df[c] = 0
    NEWF = [c for c in a.new_features.split(",") if c]
    for c in NEWF:
        if c not in df.columns:
            df[c] = 0
    X = df[FEATS].astype(float).values; y = df.label.values.astype(int)
    XN = df[FEATS + NEWF].astype(float).values           # what the retrained model sees
    W = [float(w) for w in a.w_new.split(",")]
    bl = ["blend"] + [f"blend@{w}" for w in W[1:]]
    fams = sorted(df.family.unique())
    test = [f for f in a.test_families.split(",") if f] or fams
    recipes = ["retrain"] + ((["base", "base+finetune"] if hasattr(B["model"], "set_params") else ["base"]) + bl if B else [])
    prob = {r: np.zeros(len(df)) for r in recipes}
    tested = np.zeros(len(df), bool)
    pb = B["model"].predict_proba(X)[:, 1] if B else None
    for f in test:
        te = (df.family == f).values; tr = ~te
        tested |= te
        m = fresh().fit(XN[tr], y[tr]); pr = m.predict_proba(XN[te])[:, 1]
        prob["retrain"][te] = pr
        if B:
            prob["base"][te] = pb[te]
            if "base+finetune" in prob:
                prob["base+finetune"][te] = finetune(B["model"], X[tr], y[tr]).predict_proba(X[te])[:, 1]
            for name, w in zip(bl, W):
                prob[name][te] = w * pr + (1 - w) * pb[te]
        print(f, " ".join(f"{r}={scores(y[te], prob[r][te] > 0.5, df.part.values[te])['f1']}" for r in recipes), flush=True)
    pred = {r: prob[r] > 0.5 for r in recipes}
    res = {"overall": {r: scores(y[tested], pred[r][tested], df.part.values[tested]) for r in recipes},
           "per_part": {f: {r: scores(y[(df.family == f).values], pred[r][(df.family == f).values],
                                      df.part.values[(df.family == f).values]) for r in recipes} for f in test},
           "families": test}
    res["threshold_sweep"] = {r: {str(t): scores(y[tested], prob[r][tested] > t, df.part.values[tested])
                                  for t in (0.2, 0.3, 0.4, 0.5)} for r in recipes}
    json.dump(res, open(a.out, "w"), indent=1)
    print("\nF1 by threshold")
    for r, d in res["threshold_sweep"].items():
        print(f"  {r:14s}", "  ".join(f"{t}: {v['f1']} (P {v['precision']} R {v['recall']})" for t, v in d.items()))
    print("\nOVERALL"); [print(f"  {r:14s}", v) for r, v in res["overall"].items()]


if __name__ == "__main__":
    main()
