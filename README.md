---
title: ConnectIQ 3D to Engineering Drawing
colorFrom: blue
colorTo: gray
sdk: gradio
sdk_version: 6.32.0
python_version: "3.12"
app_file: app.py
pinned: false
short_description: Upload a STEP file, get dimensioned drawings (PDF/DXF)
---

# ConnectIQ 3D to Engineering Drawing

Give it a 3D model (`.stp` / `.step`) and you get a 2D dimensioned drawing set back (PDF + DXF). Dimensions are picked by a trained model (gradient-boosted classifier over candidate dimensions), trained on 3,500 variants of 35 hand-reviewed real parts (weighted ×3) and 2,999 synthetic parts, then refined with corrections people made in the web app. It also handles angled walls, countersinks, chamfers and arc-edge dimensions, straightens parts that sit at an angle in the file, and turns extruded parts so their profile is the front view.

> **⚠️ Experimental.** This tool is still being developed and its drawings are a starting point, not a finished drawing. **Check every sheet before using it for manufacturing.**

### How accurate is it?

Every part has many possible dimensions (sizes, positions, holes, radii, angles...). The model chooses which ones go on the drawing. Measured on parts it was *not* trained on:

| | Score |
|---|---|
| Dimensions it draws that a drafter would keep (precision) | about **84%** |
| Dimensions a drafter wants that it draws (recall) | about **74.5%** |
| Overall (F1, the balance of the two) | about **79%** |
| Sheets that need no changes at all | about **1 in 50** |

In practice: expect to **add a few missing dimensions** to most sheets (it is more likely to leave a dimension out than to add a wrong one), and occasionally remove one. Weakest areas: large plates with many holes and pockets (about 50–60% F1), deep enclosure halves with many cut-outs, very complex parts, and chamfers (it finds nearly all the chamfers a drafter wants, but about 1 in 5 of the chamfers it adds is unnecessary).

These scores come from 65 parts corrected in the web app, each scored by a model that did not see it during training (the model before those corrections scored about 68% F1 on the same parts). The corrections include several hard plates and enclosures, which lower the average but teach the model the most. On the original 35 hand-reviewed parts the first model scored about 83% F1.

### How it gets better

Accuracy improves with corrections:
1. Make drawings in the web app and open **Correct dimensions and teach the model**.
2. Tick the dimensions the drawing should show and untick the wrong ones. The sheet updates as you click.
3. Send the correction (with consent). It is saved as a training example. Sending the same part again replaces the earlier correction.
4. Retrain with `python training/learn_from_feedback.py`. It reports the old and new scores side by side before anything is installed.

The most useful corrections are parts unlike the ones already corrected, and parts where the drawing was clearly wrong. Leaving a wrong option unticked teaches the model as much as ticking a right one. See [section 5](#5-improving-the-model) for details.


## What it does

**Input**
- Reads STEP files, from a single part up to a full assembly.
- Reads Siemens NX `.prt` parts too, by converting them to STEP with the open-source [cadmpeg](https://github.com/cadmpeg/cadmpeg) converter. Its NX support is new, so compare an important part with NX; if the converter reports geometry it couldn't rebuild, the app warns you. Creo `.prt` files can't be read: export STEP from Creo.
- Reads IGES (`.igs` / `.iges`) too. Solids are used as they are; a file that holds only surfaces has them stitched into a closed solid, and cylinders and cones that IGES stores as general surfaces are turned back into true ones so holes are still found. The file's unit (inch or mm) is kept. If the surfaces leave gaps the app says so: export a solid, or STEP.
- Splits an assembly into parts and groups identical parts with a count.
- Takes units from the file; you can override them.

**For each part**
- Turns the part to its natural orientation, including parts turned in their own plane.
- Draws four views (front, top, right and isometric) in third-angle projection, with hidden lines.
- Adds centre marks and centre lines on holes and round features.

**Choosing dimensions**
- Finds every dimension it could give the part: overall sizes, steps, hole sizes and positions, spacings, bolt circles, radii, pockets, angles, chamfers and hole depths.
- A trained model picks which ones to draw.
- Recognises threaded holes from their tap-drill size (M5, M8, M10) and through holes (THRU).
- Shows counts on repeated features, such as 4X Ø6 THRU, 16X R2 and 8X 10 X 45°.
- Recognises countersinks and thread-entry chamfers.
- Notes angled walls and holes in slanted faces.

**Layout**
- Places dimensions so lines and arrows don't cross the numbers.
- Spaces the views apart to make room for their dimensions.
- Dimensions busy plates with ordinates from a datum at the middle. Leader lines run to the feature, and hole sizes move to the side view.
- Draws a crowded view larger and uses a bigger page (A3 to A2 to A1) so text stays readable.
- Adds a border and title block with part name, scale, units, tolerance and material.

**Output**
- A DXF and PNG preview for each part.
- An assembly drawing with a parts list.
- A BOM as a CSV file.
- One combined PDF of all sheets.
- A ZIP containing everything.

**Web app**
- Upload a file, make the drawings, preview the sheets and download the results.
- **Correct:** tick or untick dimensions per part, and the sheet redraws straight away.
- **Move labels:** click a label, then click empty space.
- **Change text:** for example "M8 THREAD 20 DEEP".
- **Add measurements:** two clicks that snap to geometry, horizontal, vertical or straight.
- **Send a correction:** with your consent, the part and your ticks are saved as training data.

**Training**
- Retrains the model from saved corrections.
- Can be trialled without installing it, with the result compared against the current model.

## Use it in the browser

Open the web app, upload a `.stp` / `.step` file, and download the PDF drawings plus a ZIP with the DXF files and BOM. Nothing to install. To run the same app on your own machine: `pip install -r requirements.txt gradio` then `python app.py`, and open http://127.0.0.1:7860.

The first time an NX `.prt` file is opened, the app downloads cadmpeg 0.7.2 (about 90 MB) into `tools/cadmpeg/` and checks it against the release's published SHA-256. It is too large to keep in git. To fetch it ahead of time, run `python tools/install_cadmpeg.py`, or set `CADMPEG` to a copy installed elsewhere.

To host it on a company server for everyone, with HTTPS and a public page on GitHub Pages that shows the app, see [deploy/README.md](deploy/README.md). It runs in Docker.

## 1. Install (once)

1. **Install Python 3.10–3.13.** On Windows, get it from python.org and tick **"Add python.exe to PATH"** during setup.
2. **Unzip this folder** somewhere permanent, for example `C:\tools\step2drawing`.
3. **Open a terminal in that folder** (Windows: Shift + right-click → "Open in Terminal") and run:
   ```
   pip install -r requirements.txt
   ```
   This takes a few minutes the first time (CadQuery / OpenCascade is about 200 MB).

> If `pip install cadquery` fails on your machine, use conda instead:
> `conda create -n s2d -c conda-forge python=3.12 cadquery` then `conda activate s2d` and `pip install -r requirements.txt`.

## 2. Use it

**Windows (easiest):** drag one or more `.stp` files onto **`convert.bat`**. The drawings appear in a `drawings` folder next to your STEP file.

**macOS:** double-click **`convert.command`**, drag the STEP file into the window, and press Enter.

**Command line (any OS):**
```
python convert.py mypart.stp
python convert.py a.stp b.step -o C:\out
python convert.py old_export.stp --units mm      # override wrong units in the file
```

## 3. What you get

For each STEP file, in `<output>/<file name>/`:

| file | what it is |
|---|---|
| `<name>_drawings.pdf` | A3 drawing set: an assembly sheet (for assemblies) plus one sheet per unique part |
| `<name>_one_sheet.pdf` / `.dxf` | Everything on one A3 sheet (assemblies with 2–8 unique parts) |
| `assembly.dxf` | Assembly drawing (assembled views, numbered balloons, parts list), editable in CAD |
| `parts/NN_<name>/drawing.dxf` | Each part's drawing, editable in AutoCAD, DraftSight, NX, SolidWorks and so on |
| `bom.csv` | Parts list: item, quantity, name, size, holes and threads |
| `report.json` | Units, parts found, glue layers skipped, warnings |

**What it does automatically:**
- **Units:** reads the units the file declares (mm or inch) and labels the drawings with them.
- **Part names:** taken from the STEP file (for example PLATE, BOLT). Single-body files that contain several parts are numbered PART 01, PART 02…
- **Assemblies:** split into unique parts, with quantities counted. Layers thinner than 0.2 mm (glue, foil) are skipped.
- **Threads:** tapped holes are recognised and called out as M-sizes (M3–M12).

## 4. Limits: always review before release

- **Dimensions are chosen by the model** (about 79% F1 on parts it never saw, see [How accurate is it?](#how-accurate-is-it)). Check every sheet, then add or delete dimensions in the web app's correction list or in the DXF.
- **Complex parts** (more than 120 candidate dimensions, flagged in `report.json`) need manual cleanup.
- **Tolerances, material and GD&T** in the title block are placeholders.
- **Parts at an odd angle** in the file (5° or more) are straightened before drawing. Features at compound angles (not along X, Y or Z once straightened) are not dimensioned.
- **Chamfers** are found on flat corner cuts (25–65°) and on the ends of round parts. The model picks most of them; check for extra chamfer callouts and untick them in the correction list.
- **Scale:** each sheet of the drawing set is printed on A3 at a standard scale (1:1, 1:2, 2:1, 1:5 ...), the one its title block states, with CAD line weights (0.5 mm edges, 0.25 mm dashed hidden lines, 0.18 mm dimensions) and real, searchable text. The one-sheet PDF fits each part into its cell, so it says "NTS". Read values from the dimensions anyway.

Speed: a small assembly takes about 10 s; a 130-solid machine base about 3 minutes.

## 5. Improving the model

**From corrections in the web app (easiest):**
1. After making drawings, open **Correct dimensions and teach the model**.
2. Pick a part, tick the dimensions its drawing should show and untick the rest. The sheet redraws as you click; the PDFs and ZIP update when you press **Update PDFs and ZIP**, switch part or send.
3. Tick the consent box and press **Send correction**. The part's geometry and your choice are saved in `feedback/` (or `$S2D_FEEDBACK_DIR`). This folder is git-ignored, so don't send confidential parts.
4. Once some corrections are saved, run `python training/learn_from_feedback.py`.
   - It makes variants of each corrected part, scores the current and updated models fairly (each corrected part is scored by a model that didn't train on it), and saves `models/selector_feedback.joblib`.
   - Add `--install` to make it the default model (the old one is kept as a backup), then restart the app.
   - Add `--extra-table` with earlier training tables to train on those too.

On a hosted Hugging Face Space the `feedback/` folder is lost on restart unless the Space has persistent storage. Run the app locally to collect corrections.

**From the Dimension Review page:** the `training/` folder has the scripts used to build the current model:
1. Review parts on the Dimension Review page.
2. Save the labels.
3. Run `augment_real.py` → `relabel_real.py` → `eval_real.py` → `train_combined.py`.
4. Replace `models/selector_combined.joblib` with the new model.

You can also point the tool at a different model with `--model`.
