"""Plot DXF drawings to PDF the way a CAD package does.

  * line weight by layer (part edges 0.5 mm, hidden 0.25 mm dashed, centre lines 0.18 mm chain, dimensions 0.18 mm)
  * dashed and chain lines carry a real PDF dash pattern (one path per edge, not thousands of short strokes)
  * text is real, selectable text in an embedded TrueType font, not outlines
  * a sheet is printed at a standard scale (1:1, 1:2, 2:1 ...) that is also the scale written in its title block

plot_scale() picks that scale when a drawing is made; the drawing stores the paper-mm-per-drawing-unit factor in
the DXF header ($USERR1) so the plot uses exactly the scale the title block states.
"""
import math
import os

LOGO = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "logo.png")


def add_logo(doc, x0, y0, x1, y1, pad=0.1):
    """The company logo as a DXF IMAGE, fitted (square, centred) in the box x0..x1, y0..y1 of the title block."""
    if not os.path.exists(LOGO):
        return
    from PIL import Image
    with Image.open(LOGO) as im:
        px = im.size
    w, h = (x1 - x0) * (1 - 2 * pad), (y1 - y0) * (1 - 2 * pad)
    s = min(w / px[0], h / px[1])
    w, h = px[0] * s, px[1] * s
    if "LOGO" not in doc.layers:
        doc.layers.add("LOGO", color=7)
    idef = doc.add_image_def(filename=LOGO, size_in_pixel=px)
    doc.modelspace().add_image(idef, insert=((x0 + x1 - w) / 2, (y0 + y1 - h) / 2), size_in_units=(w, h),
                               dxfattribs={"layer": "LOGO"})

PAGE = (420.0, 297.0)                    # A3 landscape, mm
PAGES = [PAGE, (594.0, 420.0), (841.0, 594.0)]   # A3, A2, A1: bigger pages for enlarged sheets
MARGIN = 5.0
PT = 72.0 / 25.4                         # points per mm
CAP = 0.72                               # cap height / font size of the PDF font: DXF text height is cap height
# layer -> (line width mm, dash pattern mm or None)
PEN = {"VISIBLE": (0.50, None), "BORDER": (0.50, None), "HIDDEN": (0.25, (3.0, 1.5)),
       "CENTER": (0.18, (8.0, 1.5, 1.5, 1.5)), "DIM": (0.18, None), "TEXT": (0.25, None),
       "BALLOON": (0.25, None), "FRAME": (0.18, None)}
DEFAULT_PEN = (0.25, None)
STD = [20, 10, 5, 2, 1, 1 / 2, 1 / 5, 1 / 10, 1 / 20, 1 / 50, 1 / 100, 1 / 200]


def scale_text(s):
    return f"{s:g}:1" if s >= 1 else f"1:{1 / s:g}"


def plot_scale(w, h, unit_mm, model_scale=1.0, text_h=None, page=PAGE):
    """Largest standard scale at which a sheet of w x h drawing units (geometry at model_scale x true size, in
    the file's unit) fits the page. Returns (scale, paper mm per drawing unit)."""
    lim = min((page[0] - 2 * MARGIN) / w, (page[1] - 2 * MARGIN) / h)     # paper mm per drawing unit that fits
    if text_h:                                                           # never print text taller than 6 mm
        lim = min(lim, 6.0 / text_h)
    per_real = lambda s: s * unit_mm / model_scale                        # drawing unit -> paper mm at scale s
    s = next((s for s in STD if per_real(s) <= lim * (1 + 1e-9)), STD[-1])
    return s, per_real(s)


def _text(e):
    t = e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text
    for a, b in (("%%c", "Ø"), ("%%C", "Ø"), ("%%d", "°"), ("%%D", "°"), ("%%p", "±"), ("%%P", "±")):
        t = t.replace(a, b)
    return t.replace("\n", " ")


_VA = {"TOP": "top", "MIDDLE": "center", "BOTTOM": "bottom"}


def _collect(doc):
    """Flatten modelspace (dimensions and arrow blocks included) into drawable items per layer."""
    from ezdxf import path as ezpath
    items = dict(poly=[], arc=[], fill=[], text=[], image=[])

    def walk(e, parent=None):
        t = e.dxftype(); L = e.dxf.layer
        if parent and L in ("0", ""):                # block content on layer 0 takes the owner's layer
            L = parent
        if t in ("DIMENSION", "INSERT"):
            for s in e.virtual_entities():
                walk(s, L)
        elif t == "LINE":
            items["poly"].append((L, [(e.dxf.start.x, e.dxf.start.y), (e.dxf.end.x, e.dxf.end.y)], False, 0))
        elif t == "LWPOLYLINE":
            pts = [(p[0], p[1]) for p in e.get_points("xy")]
            w = e.dxf.get("const_width", 0) or 0
            if w > 0 and len(pts) == 2:              # tick-mark arrow
                items["poly"].append((L, pts, False, w))
            else:
                items["poly"].append((L, pts, bool(e.closed), 0))
        elif t == "CIRCLE":
            items["arc"].append((L, (e.dxf.center.x, e.dxf.center.y), e.dxf.radius, 0.0, 360.0))
        elif t == "ARC":
            items["arc"].append((L, (e.dxf.center.x, e.dxf.center.y), e.dxf.radius, e.dxf.start_angle, e.dxf.end_angle))
        elif t == "SOLID":
            v = [e.dxf.vtx0, e.dxf.vtx1, e.dxf.vtx3, e.dxf.vtx2]
            items["fill"].append((L, [(p.x, p.y) for p in v]))
        elif t == "HATCH":
            for p in ezpath.from_hatch(e):
                items["fill"].append((L, [(q.x, q.y) for q in p.flattening(0.01)]))
        elif t == "TEXT":
            al, p1, p2 = e.get_placement()
            n = al.name
            if n in ("ALIGNED", "FIT"):
                n = "LEFT"
            if n == "MIDDLE":
                ha, va = "center", "center"
            else:
                parts = n.split("_")
                va = _VA.get(parts[0], "baseline") if len(parts) == 2 else "baseline"
                ha = parts[-1].lower()
            p = p2 if (n not in ("LEFT", "BOTTOM_LEFT", "MIDDLE_LEFT", "TOP_LEFT") and p2 is not None) else p1
            items["text"].append((L, _text(e), (p.x, p.y), e.dxf.height, e.dxf.get("rotation", 0) or 0, ha, va))
        elif t == "MTEXT":
            ap = e.dxf.get("attachment_point", 1)
            va = ("top", "center", "bottom")[(ap - 1) // 3]; ha = ("left", "center", "right")[(ap - 1) % 3]
            ins = e.dxf.insert
            items["text"].append((L, _text(e), (ins.x, ins.y), e.dxf.char_height, e.get_rotation(), ha, va))
        elif t == "IMAGE":
            idef = e.image_def
            ins, u, v, sz = e.dxf.insert, e.dxf.u_pixel, e.dxf.v_pixel, e.dxf.image_size
            if idef is not None and os.path.exists(idef.dxf.filename):
                items["image"].append((idef.dxf.filename, (ins.x, ins.y, ins.x + u.x * sz.x, ins.y + v.y * sz.y)))
        # POINT (definition points) and anything else: not plotted

    for e in doc.modelspace():
        walk(e)
    return items


def draw(ax, doc, k):
    """Draw doc on ax, k = paper mm per drawing unit (sets text size; line widths and dashes are paper sizes)."""
    from matplotlib.collections import LineCollection, PolyCollection
    from matplotlib.patches import Arc
    it = _collect(doc)
    pen = lambda L: PEN.get(L.upper(), DEFAULT_PEN)

    def style(L):
        w, dash = pen(L)
        return dict(linewidths=w * PT, linestyles=[(0, tuple(d * PT for d in dash))] if dash else "solid")

    by = {}
    for L, pts, closed, w in it["poly"]:
        if closed:
            pts = pts + pts[:1]
        by.setdefault((L, w), []).append(pts)
    for (L, w), polys in by.items():
        st = style(L)
        if w:                                    # wide tick: its own width on paper
            st["linewidths"] = max(w * k, pen(L)[0] * 2) * PT
        ax.add_collection(LineCollection(polys, colors="black", capstyle="butt", joinstyle="round", **st))
    for L, c, r, a0, a1 in it["arc"]:
        w, dash = pen(L)
        if a1 < a0:
            a1 += 360.0
        ax.add_patch(Arc(c, 2 * r, 2 * r, theta1=a0, theta2=a1, color="black", lw=w * PT,
                         linestyle=(0, tuple(d * PT for d in dash)) if dash else "solid"))
    if it["fill"]:
        ax.add_collection(PolyCollection([p for _, p in it["fill"]], facecolors="black", edgecolors="none"))
    for fn, (a0, b0, a1, b1) in it["image"]:
        import matplotlib.image as mpimg
        ax.imshow(mpimg.imread(fn), extent=(a0, a1, b0, b1), origin="upper", interpolation="antialiased", zorder=0)
    ax.set_aspect("auto")
    for L, s, p, h, rot, ha, va in it["text"]:
        if not s.strip():
            continue
        ax.text(p[0], p[1], s, fontsize=h * k / CAP * PT, rotation=rot, ha=ha, va=va, rotation_mode="anchor",
                family="DejaVu Sans", color="black")


def _setup():
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import rcParams
    rcParams["pdf.fonttype"] = 42                # embed TrueType: real, searchable text
    rcParams["lines.scale_dashes"] = False       # dash lengths are paper lengths, not multiples of line width
    rcParams["path.simplify"] = False
    import matplotlib.pyplot as plt
    return plt


def sheet_figure(doc, k=None, page=PAGE, extents=None):
    """A3 figure of the drawing at k paper mm per unit, centred (k None: fit the page, e.g. a no-scale sheet)."""
    plt = _setup()
    from ezdxf import bbox
    if extents is None:
        ext = bbox.extents(e for e in doc.modelspace() if e.dxftype() != "DIMENSION")
        extents = (ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y)
    x0, y0, x1, y1 = extents
    if not k:
        k = doc.header.get("$USERR1", 0) or 0
        pw, ph = doc.header.get("$USERR2", 0) or 0, doc.header.get("$USERR3", 0) or 0
        if pw > 0 and ph > 0:                                  # the sheet's own page (A2 / A1 when enlarged)
            page = (pw, ph)
    if not k:
        k = min((page[0] - 2 * MARGIN) / (x1 - x0), (page[1] - 2 * MARGIN) / (y1 - y0))
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    fig = plt.figure(figsize=(page[0] / 25.4, page[1] / 25.4))
    ax = fig.add_axes([0, 0, 1, 1]); ax.set_axis_off()
    ax.set_xlim(cx - page[0] / 2 / k, cx + page[0] / 2 / k); ax.set_ylim(cy - page[1] / 2 / k, cy + page[1] / 2 / k)
    draw(ax, doc, k)
    return fig


def write_pdf(docs, pdf_path, title=None):
    """One A3 page per DXF document, each at the scale its title block states."""
    plt = _setup()
    from matplotlib.backends.backend_pdf import PdfPages
    with PdfPages(pdf_path) as pdf:
        for doc in docs:
            fig = sheet_figure(doc)
            pdf.savefig(fig); plt.close(fig)
        if title:
            pdf.infodict()["Title"] = title
