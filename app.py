"""Web app: upload a STEP file, get dimensioned engineering drawings back.

Runs on Hugging Face Spaces (Gradio SDK) or locally:  python app.py
"""
import base64, collections, glob, hashlib, html, json, math, os, shutil, tempfile, uuid, zipfile

import gradio as gr
import joblib

from convert import convert, redraw_part, rebuild_pdfs, finish_parts, HERE
from s2d.compose import render
from s2d.feedback import save_correction, list_corrections
from s2d.native import NATIVE, NativeFileError

# S2D_MODEL: try another model (e.g. models/selector_feedback.joblib) without installing it
MODEL_PATH = os.environ.get("S2D_MODEL") or os.path.join(HERE, "models", "selector_combined.joblib")
MODEL = joblib.load(MODEL_PATH)
MAX_MB = 50
UNIT_CHOICES = ["From file", "mm", "inch", "cm", "m"]
UNIT_MM = {"inch": 25.4, "mm": 1.0, "cm": 10.0, "m": 1000.0}
_CACHE = collections.OrderedDict()     # (file hash, units, model) -> finished result; same upload again is instant
_CACHE_MAX = 20
_MODEL_ID = (MODEL_PATH, os.path.getmtime(MODEL_PATH))
with open(os.path.join(HERE, "assets", "logo.png"), "rb") as _f:
    LOGO = "data:image/png;base64," + base64.b64encode(_f.read()).decode()


def _zip_dir(folder, zip_path):
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _, files in os.walk(folder):
            for f in files:
                if f.endswith(".step"):          # don't hand the uploaded geometry back
                    continue
                full = os.path.join(root, f)
                z.write(full, os.path.relpath(full, folder))


def _summary_html(r):
    e = lambda v: html.escape(str(v))
    stats = [("Units", r["units"]), ("Solids", r["solids"]), ("Unique parts", r["unique_parts"]),
             ("Time", f"{r['seconds']} s")]
    tiles = "".join(f'<div class="s2d-stat"><span>{e(k)}</span><b>{e(v)}</b></div>' for k, v in stats)
    rows = "".join(
        f"<tr><td class='num'>{e(p['item'])}</td><td class='name'>{e(p['name'])}</td><td class='num'>×{e(p['qty'])}</td>"
        f"<td>{e(p['description'])}</td><td class='num'>{e(p['selected'])}</td></tr>" for p in r["parts"])
    notes = ""      # skipped parts and warnings stay in report.json; the page doesn't show them
    return (f'<div class="s2d-summary"><div class="s2d-stats">{tiles}</div>'
            f'<div class="s2d-table-wrap"><table class="s2d-table"><thead><tr><th>Item</th><th>Part</th><th>Qty</th>'
            f'<th>Description</th><th>Dims</th></tr></thead><tbody>{rows}</tbody></table></div>{notes}'
            '<div class="s2d-note">Dimensions are chosen automatically by a trained model. '
            'Check them before using a drawing for manufacturing.</div></div>')


EMPTY = ('<div class="s2d-empty"><div class="s2d-empty-icon">⌗</div>'
         '<p><b>No drawings yet</b></p><p>Upload a STEP file and press <i>Make drawings</i>. '
         'The parts list appears here and the sheet previews on the right.</p></div>')


def run(step_file, units):
    if step_file is None:
        raise gr.Error("Upload a .stp / .step, .igs / .iges or NX .prt file first.")
    path = step_file if isinstance(step_file, str) else step_file.name
    if not path.lower().endswith((".stp", ".step") + NATIVE):
        raise gr.Error("That isn't a STEP file (.stp / .step), an IGES file (.igs / .iges) or an NX part (.prt).")
    if os.path.getsize(path) > MAX_MB * 1024 * 1024:
        raise gr.Error(f"File is larger than {MAX_MB} MB.")

    with open(path, "rb") as fh:
        key = (hashlib.sha256(fh.read()).hexdigest(), units, _MODEL_ID)
    hit = _CACHE.get(key)
    if hit and all(os.path.exists(f) for f in hit[0]):
        _CACHE.move_to_end(key)
        files, previews, summary, out = hit
        return _results(files, previews, summary, out, json.load(open(os.path.join(out, "report.json"), encoding="utf-8")))

    work = os.path.join(tempfile.gettempdir(), "s2d_" + uuid.uuid4().hex[:10])
    os.makedirs(work)
    force = (units, UNIT_MM[units]) if units in UNIT_MM else None
    try:
        out, r = convert(path, work, MODEL, force)
    except NativeFileError as e:
        shutil.rmtree(work, ignore_errors=True)
        raise gr.Error(str(e), duration=None)
    except Exception as e:
        shutil.rmtree(work, ignore_errors=True)
        raise gr.Error(f"Conversion failed: {type(e).__name__}: {e}")

    files, previews = _outputs(out, r, render_assembly=True)
    for w in r["warnings"]:
        if w.startswith(("The NX file", "The IGES file")) or "IGES file have" in w:
            gr.Warning(w, duration=None)
    summary = _summary_html(r)
    _CACHE[key] = (files, previews, summary, out)
    while len(_CACHE) > _CACHE_MAX:
        _, (old_files, _, _, _) = _CACHE.popitem(last=False)
        shutil.rmtree(os.path.dirname(old_files[-1]), ignore_errors=True)     # the zip sits in the work folder
    return _results(files, previews, summary, out, r)


def _outputs(out, r, render_assembly=False):
    """Download list (PDFs + rebuilt ZIP) and sheet previews of a finished conversion folder."""
    stem = os.path.basename(out)
    files = [os.path.join(out, f"{stem}_drawings.pdf")]
    one = os.path.join(out, f"{stem}_one_sheet.pdf")
    if os.path.exists(one):
        files.insert(0, one)
    zip_path = os.path.join(os.path.dirname(out), f"{stem}_all.zip")
    _zip_dir(out, zip_path)
    files.append(zip_path)
    previews = []
    asm_png = os.path.join(out, "assembly.png")
    if os.path.exists(os.path.join(out, "assembly.dxf")):
        try:
            if render_assembly or not os.path.exists(asm_png):
                render(os.path.join(out, "assembly.dxf"), png_path=asm_png, sheet=None, dpi=150)
            previews.append((asm_png, "Assembly"))
        except Exception:
            pass
    for p in r["parts"]:
        png = os.path.join(out, p["folder"], "drawing.png")
        if os.path.exists(png):
            previews.append((png, f"{p['item']}. {p['name']} ×{p['qty']}" + ("  (edited)" if p.get("edited") else "")))
    return files, previews


def _results(files, previews, summary, out, r):
    choices = [(f"{p['item']}. {p['name']}", p["item"]) for p in r["parts"]]
    first = choices[0][1] if choices else None
    return (gr.File(value=files, visible=True), gr.Gallery(value=previews, visible=True), summary, out,
            gr.Accordion(visible=True), gr.Dropdown(choices=choices, value=first), *_load_part(out, first))


# ---------- correction editor ----------
def _load_part(out, item):
    """Checklist of every candidate dimension (ticked = drawn now) and the part's sheet preview."""
    if not out or item is None:
        return gr.CheckboxGroup(choices=[], value=[]), None, ""
    r = json.load(open(os.path.join(out, "report.json"), encoding="utf-8"))
    p = next(p for p in r["parts"] if p["item"] == item)
    folder = os.path.join(out, p["folder"])
    try:
        cands = json.load(open(os.path.join(folder, "candidates.json"), encoding="utf-8"))
    except FileNotFoundError:
        return gr.CheckboxGroup(choices=[], value=[]), None, "This part has no dimension list."
    cands.sort(key=lambda c: (not c["drawn"], -c["prob"]))
    choices = [(c["label"], json.dumps(c["key"])) for c in cands]
    value = [json.dumps(c["key"]) for c in cands if c["drawn"]]
    n_model = sum(c["model"] for c in cands)
    note = (f'<div class="s2d-tip"><b>{len(value)}</b> of {len(cands)} possible dimensions are drawn '
            f'(the model picked {n_model}). Tick the ones the drawing should show and untick the ones it should not: '
            'the sheet updates as you click.</div>')
    return gr.CheckboxGroup(choices=choices, value=value), os.path.join(folder, "drawing.png"), note


def pick_part(out, item):
    return _load_part(out, item)


def redraw(out, item, chosen):
    """On every tick: a quick redraw of this part's sheet only (its analysis is reused). The PDFs and ZIP follow
    in rebuild(): on Update, on switching part, or on sending the correction."""
    if not out or item is None:
        raise gr.Error("Make drawings first.")
    if not chosen:
        raise gr.Error("Keep at least one dimension ticked.")
    try:
        redraw_part(out, item, [json.loads(k) for k in chosen], MODEL, rebuild=False, preview=True)
    except Exception as e:
        raise gr.Error(f"Redraw failed: {type(e).__name__}: {e}")
    for k in [k for k, v in _CACHE.items() if v[3] == out]:      # this result is no longer the model's own
        _CACHE.pop(k)
    _, png, _ = _load_part(out, item)
    return png, (f'<div class="s2d-note">Drawn with {len(chosen)} dimensions. The PDFs and ZIP update when you '
                 'press <b>Update PDFs and ZIP</b>, switch part or send the correction.</div>'), True


def _part_folder(out, item):
    r = json.load(open(os.path.join(out, "report.json"), encoding="utf-8"))
    return os.path.join(out, next(p for p in r["parts"] if p["item"] == item)["folder"])


def _redraw_with_moves(out, item, chosen):
    if not chosen:
        raise gr.Error("Keep at least one dimension ticked.")
    try:
        redraw_part(out, item, [json.loads(k) for k in chosen], MODEL, rebuild=False, preview=True)
    except Exception as e:
        raise gr.Error(f"Redraw failed: {type(e).__name__}: {e}")
    for k in [k for k, v in _CACHE.items() if v[3] == out]:      # this result is no longer the model's own
        _CACHE.pop(k)
    return os.path.join(_part_folder(out, item), "drawing.png")


DIRS = ["Auto", "Horizontal", "Vertical", "Straight between the points"]


def _add_click(out, item, chosen, adding, direction, L, x, y, W):
    """Add-measurement mode: snap the click to the nearest corner, end or centre in the view clicked."""
    folder = _part_folder(out, item)
    X0, _, X1, _ = L["extents"]
    views = L.get("views") or {}
    if not views:
        raise gr.Error("This sheet was drawn before measurements could be added: tick or untick a dimension once.")
    def gap(b):
        return math.hypot(max(b[0] - x, 0, x - b[2]), max(b[1] - y, 0, y - b[3]))
    v = min(views, key=lambda k: gap(views[k]))
    if gap(views[v]) > 0.06 * (X1 - X0):
        return None, '<div class="s2d-note">Click on a view (front, top or right), at a corner, edge end or hole centre.</div>'
    if adding[1] and adding[1][0] != v:
        return None, (f'<div class="s2d-note">The second point must be in the same view as the first '
                      f'({adding[1][0]} view). Click again.</div>')
    sc = L["scale"]; ox, oy = L["off"][v]
    lx, ly = (x - ox) / sc, (y - oy) / sc                          # true size, from the view's origin
    snaps = (L.get("snaps") or {}).get(v) or []
    if not snaps:
        raise gr.Error("No points to measure from in this view.")
    q = min(snaps, key=lambda p: math.hypot(p[0] - lx, p[1] - ly))
    if math.hypot(q[0] - lx, q[1] - ly) * sc > 0.04 * (X1 - X0):
        return None, '<div class="s2d-note">No corner, edge end or hole centre near there. Click closer to one.</div>'
    if not adding[1]:
        return [item, [v, q]], (f'<div class="s2d-note">First point set in the {v} view. Now click the second point.</div>')
    p1 = adding[1][1]; p2 = q
    dx, dy = abs(p2[0] - p1[0]), abs(p2[1] - p1[1])
    kind = {"Horizontal": "h", "Vertical": "v", "Straight between the points": "al"}.get(direction)
    if kind is None:                                              # auto: along the larger difference
        kind = "h" if dx >= dy else "v"
    val = dx if kind == "h" else dy if kind == "v" else math.hypot(dx, dy)
    if val < 1e-6:
        return [item, None], ('<div class="s2d-note">Those two points are the same distance along that direction '
                              '(nothing to measure). Pick the first point again.</div>')
    path = os.path.join(folder, "added.json")
    try:
        added = json.load(open(path, encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        added = []
    n = max([int(a["id"].split(":")[1]) for a in added] or [0]) + 1
    added.append(dict(id=f"add:{n}", view=v, kind=kind, p1=list(p1), p2=list(p2)))
    json.dump(added, open(path, "w", encoding="utf-8"))
    return "done", f"{val:.2f}".rstrip("0").rstrip(".")


def _log_move(folder, L, lid, lab, to):
    """For learning label placement: where the layout had put a label, what else it tried, and where the person
    moved it. The layout's own position is kept from the first move; later moves only update where it went."""
    path = os.path.join(folder, "move_log.json")
    try:
        log = json.load(open(path, encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        log = {}
    if lid not in log:
        frm = None
        if lab and lab["view"] in L["off"]:
            ox, oy = L["off"][lab["view"]]
            frm = [(lab["x"] - ox) / L["scale"], (lab["y"] - oy) / L["scale"]]
        log[lid] = dict(text=lab["text"] if lab else None, view=to[0], layout_at=frm,
                        tried=(L.get("tried") or {}).get(lid))
    log[lid]["moved_to"] = to[1:]
    log[lid]["moves"] = log[lid].get("moves", 0) + 1
    json.dump(log, open(path, "w", encoding="utf-8"), ensure_ascii=False)


def sheet_click(out, item, chosen, pick, adding, direction, evt: gr.SelectData):
    """Move a label by hand: the first click on the sheet picks the nearest value, the second puts it there.
    In add-measurement mode, two clicks pick the points a new measurement runs between."""
    if not out or item is None:
        raise gr.Error("Make drawings first.")
    folder = _part_folder(out, item)
    try:
        L = json.load(open(os.path.join(folder, "label_pos.json"), encoding="utf-8"))
    except FileNotFoundError:
        raise gr.Error("This sheet has no label positions yet: tick or untick a dimension once to redraw it.")
    from PIL import Image
    W, H = Image.open(os.path.join(folder, "drawing.png")).size
    X0, Y0, X1, Y1 = L["extents"]
    px, py = evt.index[0], evt.index[1]
    x, y = X0 + px / W * (X1 - X0), Y1 - py / H * (Y1 - Y0)          # sheet coordinates of the click
    if adding and adding[0] == item:
        st, msg = _add_click(out, item, chosen, adding, direction, L, x, y, W)
        if st == "done":
            png = _redraw_with_moves(out, item, chosen)
            return (png, f'<div class="s2d-note">Added a measurement of <b>{msg}</b>. Press <b>Add measurement</b> '
                         'for another; click it on the sheet to move it, change its text or remove it.</div>',
                    None, True, None)
        return gr.update(), msg, None, gr.update(), (st if st is not None else adding)
    near = min(L["labels"], key=lambda l: math.hypot(l["x"] - x, l["y"] - y), default=None)
    near_px = near and math.hypot((near["x"] - x) / (X1 - X0) * W, (near["y"] - y) / (Y1 - Y0) * H)
    if not pick or pick[0] != item:                   # first click: which label
        if near is None or near_px > 0.035 * W:
            return gr.update(), ('<div class="s2d-note">Click on a value or callout on the sheet to pick it, then '
                                 'click where it should go.</div>'), None, gr.update(), None
        return gr.update(), (f'<div class="s2d-note">Picked <b>{html.escape(near["text"])}</b>. Now click where it '
                             'should go (click it again to cancel), or type new text for it and press <b>Change '
                             'text</b>.</div>'), [item, near["id"], near["text"]], gr.update(), None
    _, lid, ltxt = pick
    if near is not None and near["id"] == lid and near_px <= 0.035 * W:
        return gr.update(), '<div class="s2d-note">Cancelled.</div>', None, gr.update(), None
    lab = next((l for l in L["labels"] if l["id"] == lid), None)
    v = lab["view"] if lab else "top"
    ox, oy = L["off"][v]
    path = os.path.join(folder, "moves.json")
    try:
        moves = json.load(open(path, encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        moves = {}
    moves[lid] = [v, (x - ox) / L["scale"], (y - oy) / L["scale"]]   # true size, from the view's origin
    json.dump(moves, open(path, "w", encoding="utf-8"))
    _log_move(folder, L, lid, lab, moves[lid])
    png = _redraw_with_moves(out, item, chosen)
    return png, (f'<div class="s2d-note">Moved <b>{html.escape(ltxt)}</b>. Pick another label to move, or press '
                 '<b>Update PDFs and ZIP</b>.</div>'), None, True, None


def set_text(out, item, chosen, pick, new):
    """Change the text of the picked callout ("M8 THREAD 20 DEEP"); empty puts the drawn text back."""
    if not out or item is None:
        raise gr.Error("Make drawings first.")
    if not pick or pick[0] != item:
        raise gr.Error("First click the label on the sheet whose text should change.")
    _, lid, ltxt = pick
    if lid.startswith("ord:"):
        raise gr.Error("Ordinate values are measured from the part: untick or tick dimensions to change them.")
    path = os.path.join(_part_folder(out, item), "texts.json")
    try:
        texts = json.load(open(path, encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        texts = {}
    new = (new or "").strip()
    if new:
        texts[lid] = new
    else:
        texts.pop(lid, None)
    json.dump(texts, open(path, "w", encoding="utf-8"), ensure_ascii=False)
    png = _redraw_with_moves(out, item, chosen)
    msg = (f"Changed <b>{html.escape(ltxt)}</b> to <b>{html.escape(new)}</b>." if new
           else f"<b>{html.escape(ltxt)}</b> is back to the text the drawing gives it.")
    return png, f'<div class="s2d-note">{msg}</div>', None, True, ""


def start_add(out, item):
    if not out or item is None:
        raise gr.Error("Make drawings first.")
    return [item, None], None, ('<div class="s2d-note">Adding a measurement: click its first point on the sheet (a '
                                'corner, edge end or hole centre).</div>')


def remove_added(out, item, chosen, pick):
    if not out or item is None:
        raise gr.Error("Make drawings first.")
    if not pick or pick[0] != item or not pick[1].startswith("add:"):
        raise gr.Error("First click, on the sheet, a measurement you added.")
    folder = _part_folder(out, item)
    for name, kind in (("added.json", list), ("texts.json", dict), ("moves.json", dict), ("move_log.json", dict)):
        path = os.path.join(folder, name)
        try:
            data = json.load(open(path, encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            continue
        data = [a for a in data if a["id"] != pick[1]] if kind is list else {k: v for k, v in data.items() if k != pick[1]}
        json.dump(data, open(path, "w", encoding="utf-8"), ensure_ascii=False)
    png = _redraw_with_moves(out, item, chosen)
    return png, f'<div class="s2d-note">Removed <b>{html.escape(pick[2])}</b>.</div>', None, True


def reset_moves(out, item, chosen):
    if not out or item is None:
        raise gr.Error("Make drawings first.")
    path = os.path.join(_part_folder(out, item), "moves.json")
    if not os.path.exists(path):
        return gr.update(), '<div class="s2d-note">No labels on this sheet have been moved.</div>', None, gr.update()
    os.remove(path)
    log = os.path.join(_part_folder(out, item), "move_log.json")
    if os.path.exists(log):
        os.remove(log)
    return (_redraw_with_moves(out, item, chosen),
            '<div class="s2d-note">Every label on this sheet is back where the layout puts it.</div>', None, True)


def rebuild(out, dirty):
    """Bring the PDFs, ZIP and sheet previews up to date after quick redraws (nothing to do if none)."""
    if not out or not dirty:
        return gr.update(), gr.update(), gr.update(), False
    r = json.load(open(os.path.join(out, "report.json"), encoding="utf-8"))
    finish_parts(out, r, MODEL)
    rebuild_pdfs(out, r)
    files, previews = _outputs(out, r)
    return (gr.File(value=files, visible=True), gr.Gallery(value=previews, visible=True),
            '<div class="s2d-note">The PDFs and ZIP are up to date. When the drawing looks right, send the '
            'correction so the model can learn from it.</div>', False)


def send(out, item, chosen, consent):
    if not out or item is None:
        raise gr.Error("Make drawings first.")
    if not consent:
        raise gr.Error("Tick the box agreeing to the part being stored for training first.")
    if not chosen:
        raise gr.Error("Tick at least one dimension.")
    fid, added, removed = save_correction(out, item, [json.loads(k) for k in chosen])
    n = len(list_corrections())
    try:
        moved = len(json.load(open(os.path.join(_part_folder(out, item), "move_log.json"), encoding="utf-8")))
    except (FileNotFoundError, ValueError):
        moved = 0
    pos = f", {moved} label{'s' if moved != 1 else ''} moved" if moved else ""
    return (f'<div class="s2d-note">Thanks. Correction saved ({added} added, {removed} removed compared with the '
            f'model{pos}). Label positions are saved too, for teaching the layout. '
            f'{n} corrected part{"s" if n != 1 else ""} waiting for the next training run.</div>')


THEME = gr.themes.Soft(
    primary_hue=gr.themes.colors.blue,
    neutral_hue=gr.themes.colors.slate,
    radius_size=gr.themes.sizes.radius_md,
    font=[gr.themes.GoogleFont("Inter"), "system-ui", "sans-serif"],
    font_mono=[gr.themes.GoogleFont("JetBrains Mono"), "ui-monospace", "monospace"],
).set(
    body_background_fill="#f4f6f9",
    body_background_fill_dark="#0f1419",
    block_border_width="1px",
    block_shadow="0 1px 2px rgba(15, 23, 42, 0.04)",
    button_primary_background_fill="#1d4ed8",
    button_primary_background_fill_hover="#1e40af",
    button_large_padding="14px 20px",
)

CSS = """
.gradio-container { max-width: 1840px !important; margin: 0 auto !important; }
footer { display: none !important; }

.s2d-hero-wrap .html-container { padding: 0 !important; }
.s2d-hero {
  position: relative; overflow: hidden; border-radius: 14px; padding: 30px 32px 26px; margin-bottom: 6px;
  color: #e6eefc; background-color: #0f2a5c;
  background-image:
    linear-gradient(rgba(255,255,255,.06) 1px, transparent 1px),
    linear-gradient(90deg, rgba(255,255,255,.06) 1px, transparent 1px),
    linear-gradient(rgba(255,255,255,.03) 1px, transparent 1px),
    linear-gradient(90deg, rgba(255,255,255,.03) 1px, transparent 1px);
  background-size: 80px 80px, 80px 80px, 16px 16px, 16px 16px;
}
.s2d-theme { position: absolute; top: 16px; right: 18px; z-index: 2; cursor: pointer; font: inherit; font-size: 13px;
  padding: 6px 12px; border-radius: 999px; color: #e6eefc !important; background: rgba(255,255,255,.10) !important;
  border: 1px solid rgba(255,255,255,.28) !important; }
.s2d-theme:hover { background: rgba(255,255,255,.18) !important; }
.s2d-theme span { color: inherit !important; }
.s2d-theme-light { display: inline; } .s2d-theme-dark { display: none; }
.dark .s2d-theme-light { display: none; } .dark .s2d-theme-dark { display: inline; }
.s2d-brand { display: flex; align-items: center; gap: 14px; margin: 0 0 6px; }
.s2d-brand img { width: 52px; height: 52px; flex: none; }
.s2d-hero h1 { margin: 0; font-size: 28px; font-weight: 700; letter-spacing: -0.01em; color: #fff; }
.s2d-hero h1 span { color: #93c5fd; font-weight: 500; }
.s2d-hero code { background: rgba(255,255,255,.12) !important; color: #fff !important; padding: 1px 6px; border-radius: 4px; font-size: 13px; }
.s2d-hero p { margin: 0; max-width: 760px; line-height: 1.55; color: #c7d6f2; font-size: 15px; }
.s2d-chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 16px; }
.s2d-chips span {
  font-size: 12.5px; padding: 4px 10px; border-radius: 999px;
  background: rgba(147,197,253,.12); border: 1px solid rgba(147,197,253,.28); color: #dbe7fb;
}

.s2d-panel-title { font-size: 12px; font-weight: 600; letter-spacing: .06em; text-transform: uppercase;
  color: var(--body-text-color-subdued); margin: 2px 0 2px; }
.s2d-tip { font-size: 13px; color: var(--body-text-color-subdued); line-height: 1.5; }
.s2d-tip b { color: var(--body-text-color); font-weight: 600; }

.s2d-stats { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin-bottom: 14px; }
.s2d-stat { border: 1px solid var(--border-color-primary); border-radius: 10px; padding: 10px 14px;
  background: var(--background-fill-primary); }
.s2d-stat span { display: block; font-size: 12px; color: var(--body-text-color-subdued); }
.s2d-stat b { display: block; font-size: 20px; font-weight: 650; margin-top: 2px; font-variant-numeric: tabular-nums; }

.s2d-table-wrap { overflow: auto; max-height: 52vh; border: 1px solid var(--border-color-primary); border-radius: 10px; }
.s2d-table { border: none !important; width: 100%; border-collapse: collapse; font-size: 14px; margin: 0 !important; }
.s2d-table th { position: sticky; top: 0; z-index: 1; text-align: left; font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: .04em;
  color: var(--body-text-color-subdued); background: var(--background-fill-secondary); padding: 9px 12px;
  border: none !important; border-bottom: 1px solid var(--border-color-primary) !important; }
.s2d-table td { padding: 9px 12px; border: none !important; border-bottom: 1px solid var(--border-color-primary) !important; }
.s2d-table tr:last-child td { border-bottom: none !important; }
.s2d-table td.num { font-variant-numeric: tabular-nums; white-space: nowrap; }
.s2d-table td.name { font-family: var(--font-mono); font-size: 13px; }

.s2d-note { font-size: 13px; color: var(--body-text-color-subdued); margin-top: 10px; line-height: 1.5; }
.s2d-note.warn { color: #92400e; background: #fef3c7; border: 1px solid #fcd34d; border-radius: 8px; padding: 8px 12px; }
.dark .s2d-note.warn { color: #fde68a; background: rgba(245,158,11,.12); border-color: rgba(245,158,11,.35); }

.s2d-empty { text-align: center; padding: 56px 24px; border: 1.5px dashed var(--border-color-primary);
  border-radius: 12px; color: var(--body-text-color-subdued); }
.s2d-empty p { margin: 4px 0; }
.s2d-empty b { color: var(--body-text-color); }
.s2d-empty-icon { font-size: 34px; opacity: .45; margin-bottom: 6px; }

.s2d-cands { max-height: 560px; overflow-y: auto; }
.s2d-cands .wrap { flex-direction: column !important; gap: 2px !important; }
.s2d-cands label { width: 100%; font-size: 13.5px !important; font-variant-numeric: tabular-nums; }

.s2d-footer { text-align: center; font-size: 12.5px; color: var(--body-text-color-subdued); padding: 8px 0 4px; }

@media (max-width: 720px) {
  .s2d-hero { padding: 56px 18px 22px; }
  .s2d-hero h1 { font-size: 22px; }
  .s2d-brand img { width: 40px; height: 40px; }
  .s2d-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
"""

# Dark mode by default; the hero's button switches and the choice is remembered in this browser.
# Gradio follows the system theme and re-applies it when that changes, so the chosen mode is held on <body>.
THEME_JS = """
<script>
(() => {
  const KEY = "s2d-theme";
  const want = () => localStorage.getItem(KEY) || "dark";
  const apply = () => {
    const dark = want() === "dark", b = document.body;
    if (b && b.classList.contains("dark") !== dark) b.classList.toggle("dark", dark);
  };
  const start = () => {
    apply();
    new MutationObserver(apply).observe(document.body, { attributes: true, attributeFilter: ["class"] });
    document.addEventListener("click", (e) => {
      if (!e.target.closest || !e.target.closest("#s2d-theme")) return;
      localStorage.setItem(KEY, want() === "dark" ? "light" : "dark");
      apply();
    });
  };
  if (document.body) start(); else document.addEventListener("DOMContentLoaded", start);
})();
</script>
"""

HERO = """
<div class="s2d-hero">
  <button id="s2d-theme" class="s2d-theme" type="button" title="Switch between dark and light mode">
    <span class="s2d-theme-dark">☀ Light mode</span><span class="s2d-theme-light">☾ Dark mode</span></button>
  <div class="s2d-brand"><img src="__LOGO__" alt="ConnectIQ logo"><h1>ConnectIQ 3D <span>→</span> Engineering Drawing</h1></div>
  <p>Upload a <code>.stp</code> / <code>.step</code> part or assembly, an IGES <code>.igs</code> file, or a Siemens NX <code>.prt</code> part,
  and get a dimensioned drawing set back,
  as PDF and editable DXF.</p>
  <div class="s2d-chips">
    <span>Orthographic views + hidden lines</span><span>Auto-selected dimensions</span>
    <span>Title block</span><span>Assembly sheet with balloons</span><span>Bill of materials</span>
  </div>
</div>
"""

# uploaded files are deleted after 6 hours (checked hourly), so a long-running server doesn't fill its disk
with gr.Blocks(title="ConnectIQ 3D to Engineering Drawing", delete_cache=(3600, 6 * 3600)) as demo:
    gr.HTML(HERO.replace("__LOGO__", LOGO), padding=False, elem_classes="s2d-hero-wrap")
    with gr.Row(equal_height=False):
        with gr.Column(scale=5, min_width=320):
            with gr.Group():
                inp = gr.File(label="STEP, IGES or NX part (.prt)", file_types=[".stp", ".step", ".igs", ".iges", ".prt"], height=170)
                units = gr.Dropdown(UNIT_CHOICES, value="From file", label="Units",
                                    info="Override only if the file declares the wrong units.")
            btn = gr.Button("Make drawings", variant="primary", size="lg")
            gr.HTML(f'<div class="s2d-tip">Up to <b>{MAX_MB} MB</b>. Large assemblies can take a few minutes. '
                    'Uploaded files are processed temporarily and not kept, unless you choose to send a '
                    'dimension correction.</div>')
            out_files = gr.File(label="Downloads: PDF, plus a ZIP with DXF and BOM", file_count="multiple",
                                interactive=False, visible=False)
            gr.HTML('<div class="s2d-panel-title">Results</div>')
            summary = gr.HTML(EMPTY)
        with gr.Column(scale=7, min_width=360):
            # tall enough to fill the window: the sheets scroll inside it, not the page
            gallery = gr.Gallery(label="Sheet previews", columns=2, height="calc(100vh - 24px)",
                                 object_fit="contain", visible=True, preview=False)
    out_state = gr.State(None)
    with gr.Accordion("Correct dimensions and teach the model", open=False, visible=False) as editor:
        gr.HTML('<div class="s2d-tip">Missing a dimension, or one too many? Pick a part, tick exactly the '
                'dimensions its drawing should show; the sheet redraws as you click. When it looks right, send the '
                'correction: the part and your choice are saved as a training example, and the next training run '
                '(<code>training/learn_from_feedback.py</code>) learns from it.</div>')
        part_dd = gr.Dropdown(label="Part", choices=[], interactive=True)
        with gr.Row(equal_height=False):
            with gr.Column(scale=5, min_width=300):
                cand_note = gr.HTML()
                cand_box = gr.CheckboxGroup(label="Dimensions (ticked = drawn)", choices=[],
                                            elem_classes="s2d-cands")
            with gr.Column(scale=7, min_width=320):
                part_png = gr.Image(label="This part's sheet", type="filepath", interactive=False, height=520)
                gr.HTML('<div class="s2d-tip">To move a label into empty space: click its value on the sheet, then '
                        'click where it should go. It stays there through later redraws. To change the text of a '
                        'callout (e.g. <b>M8 THREAD 20 DEEP</b>), click it once, type the new text below and press '
                        '<b>Change text</b>; leave the box empty to put the drawn text back.</div>')
                with gr.Row(equal_height=True):
                    text_box = gr.Textbox(show_label=False, placeholder="New text for the picked label", scale=4)
                    text_btn = gr.Button("Change text", variant="secondary", size="sm", scale=1)
                reset_btn = gr.Button("Put moved labels back", variant="secondary", size="sm")
                gr.HTML('<div class="s2d-tip">To add a measurement the list doesn\u2019t offer: press <b>Add '
                        'measurement</b>, then click its two points on the sheet (corners, edge ends or hole centres, '
                        'in one view). The value is measured from the part.</div>')
                with gr.Row(equal_height=True):
                    dir_radio = gr.Radio(DIRS, value="Auto", show_label=False, scale=4)
                with gr.Row(equal_height=True):
                    add_btn = gr.Button("Add measurement", variant="secondary", size="sm")
                    del_btn = gr.Button("Remove picked measurement", variant="secondary", size="sm")
        consent = gr.Checkbox(label="I agree to this part's 3D geometry and my dimension choice being stored and "
                                    "used to train the model. Don't tick this for confidential parts.", value=False)
        with gr.Row():
            update_btn = gr.Button("Update PDFs and ZIP", variant="secondary")
            send_btn = gr.Button("Send correction to improve the model", variant="primary")
        status = gr.HTML()
        dirty = gr.State(False)            # quick redraws not yet in the PDFs and ZIP
        pick = gr.State(None)              # [part, label id, text] picked to move, waiting for where it goes
        adding = gr.State(None)            # [part, None | [view, first point]] while adding a measurement
    gr.HTML(padding=False, value='<div class="s2d-footer">Dimensions are picked by a gradient-boosted model trained on reviewed '
            'real parts and synthetic parts. Always check a drawing before manufacturing.</div>')
    btn.click(run, [inp, units], [out_files, gallery, summary, out_state, editor, part_dd, cand_box, part_png, cand_note],
              concurrency_limit=2)
    pdf_outs = [out_files, gallery, status, dirty]
    part_dd.change(pick_part, [out_state, part_dd], [cand_box, part_png, cand_note]).then(
        rebuild, [out_state, dirty], pdf_outs, show_progress="hidden")
    # user clicks only (.input, not .change): a rapid run of clicks draws just the latest choice
    cand_box.input(redraw, [out_state, part_dd, cand_box], [part_png, status, dirty], trigger_mode="always_last",
                   show_progress="minimal", concurrency_limit=2)
    update_btn.click(rebuild, [out_state, dirty], pdf_outs)
    part_png.select(sheet_click, [out_state, part_dd, cand_box, pick, adding, dir_radio],
                    [part_png, status, pick, dirty, adding],
                    show_progress="minimal", concurrency_limit=2)
    text_btn.click(set_text, [out_state, part_dd, cand_box, pick, text_box], [part_png, status, pick, dirty, text_box])
    text_box.submit(set_text, [out_state, part_dd, cand_box, pick, text_box], [part_png, status, pick, dirty, text_box])
    add_btn.click(start_add, [out_state, part_dd], [adding, pick, status])
    del_btn.click(remove_added, [out_state, part_dd, cand_box, pick], [part_png, status, pick, dirty])
    reset_btn.click(reset_moves, [out_state, part_dd, cand_box], [part_png, status, pick, dirty])
    send_btn.click(send, [out_state, part_dd, cand_box, consent], [status]).success(
        rebuild, [out_state, dirty], [out_files, gallery, gr.State(), dirty], show_progress="hidden")

if __name__ == "__main__":
    demo.queue(max_size=20).launch(theme=THEME, css=CSS, head=THEME_JS, max_file_size=f"{MAX_MB}mb", favicon_path=os.path.join(HERE, "assets", "favicon.png"))
