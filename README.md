# Stormwater Drainage Plot and Design

A QGIS plugin for stormwater drainage engineering. It plots TUFLOW pipe and pit
layers as a long section, and lets you design new pipe runs directly on that
profile.

Two halves, one dock:

- **Plot** an existing network — trace upstream from a selected pipe and see
  the ground, conduit band, invert line and pits on a long section.
- **Design** a new one — draw pipes with QGIS's normal digitising tools and get
  inverts graded automatically from minimum cover, diameter and slope.

---

## Features

**Plotting**

- Reads TUFLOW-style `1d_nwk` pipe and pit attributes.
- Traces upstream from the selected downstream pipe, branching into one **Path**
  per tributary.
- Or plots just the pipes you select. One connected line gives one path;
  separate lines and branches each get their own path.
- Multiple pipe layers and multiple pit layers at once, with connectivity
  snapped **across** layers. Each input shows how many layers are added
  (e.g. "3 layers") beside its Field configurations row. A layer removed from
  the project drops out of its list by itself, and closing the project or
  opening another one empties both lists.
- Ground line sampled from a DEM at the raster cell size, along the real
  digitised alignment (not just endpoints).
- Paths are right-aligned on a shared outlet chainage, so the outlet stays put
  when you switch between paths.

**Interaction**

- Hover a pipe or pit for its full attribute popup, and see it highlighted on the
  map. Hover the ground line to track that position on the map with a marker.
- Click a pipe or pit in the chart to **pin** it: it stays highlighted on the map
  (and zoomed to) and outlined in the chart, with its tooltip kept open, while
  you hover and move around. Only one is pinned at a time (click another to move
  the pin). Right-click the chart and choose **Clear highlight** to release it;
  Deselect, running a new plot or switching path also clear it.
- Optional crosshair with a live chainage/elevation readout that follows the
  cursor freely.
- **Refresh** (top-right toolbar, left of Zoom full) redraws the plot from the
  layers' current values after you edit them (an invert in the attribute table,
  a pipe size, a pit level, a vertex), keeping the selected path and your zoom.
  It does not re-trace, so it works even though the plugin changes the map
  selection to highlight the path.
- Left-drag to pan, mouse wheel to zoom (Shift = elevation only, Ctrl = chainage
  only), double-click or `Home` to zoom to everything (or use the **Zoom full**
  button in the top-right toolbar). Your zoom is kept when
  you toggle labels or edit a design.
- Right-click the chart to save it as PNG, JPEG or SVG, or copy it to the
  clipboard.
- Toggles for network labels, legend and highlight scope.

**Design**

- **Start pipe layer** creates a temporary layer carrying the design schema,
  pre-styled with flow-direction arrows and `Pipe_ID (Width)` labels.
- **Draw pipes** turns on snapping and starts QGIS's Add Line tool — every line
  you draw is one pipe. No custom map tool, so you keep tracing, vertex editing
  and undo.
- Inverts are graded automatically: the first pipe starts at minimum cover, each
  following pipe starts at its predecessor's outlet or deeper if cover demands
  it, so the line only ever drops.
- A live table stays in sync with the layer — add, move, edit or delete a
  feature anywhere and the table and profile follow.
- Edit `Pipe_ID`, `Pipe_Type`, `Width`, `Height`, `No_of_Pipe`, `Slope_pct`,
  `US_Invert` or `DS_Invert` in the table and the layer updates through QGIS's
  edit buffer (undo works).
- **Recalculate inverts** re-grades the whole chain after you move the alignment
  or change the design settings. A per-feature `Slope_pct` overrides the dialog
  default, so one pipe can run at a steeper grade.

**Export**

- Export the plotted profile (traced *or* designed) to two CSVs:
  - `*_profile.csv` — paired X/Y columns (ground, invert, obvert, pits), ready
    to chart directly in Excel.
  - `*_pipes.csv` — per-pipe band data for long-section drafting: chainage,
    length, surface and invert levels, obverts, fall, grade as % and 1-in-X,
    cover and depth to invert.

**3D view (optional)**

- The **3D** button (top-right toolbar, after Zoom full) opens the plotted
  network in 3D in your web browser. The long section stays exactly as it is;
  3D only runs when you ask for it.
- The 3D drawing happens in the browser, outside QGIS, so it can't slow QGIS
  down or crash it.
- Pipes are drawn round (box culverts as boxes) along their digitised
  alignment, with pits and a shaded DEM ground surface you can make
  see-through. They stay round at any vertical exaggeration.
- Tick **Map** to lay your QGIS map (a street map, aerial photo, cadastre,
  whatever is showing) on the 3D ground.
- Click a pipe or pit in 3D and QGIS highlights and zooms to it on the map, the
  same as clicking it in the long section.

---

## Requirements

- QGIS 3.40+ (Qt5 or Qt6).
- Nothing else to install. The chart is drawn natively with Qt, so there is no
  web view, no extra Python package and no internet access needed.
- The optional 3D view opens in your default web browser and needs a current
  Chrome, Edge or Firefox. Its 3D library (three.js) is bundled with the plugin,
  so it works offline too. Its **Map** option uses your QGIS layers, so online
  ones such as OpenStreetMap need internet, as they do in QGIS.

## Installation

1. Copy the `pipe_plotter` folder into your QGIS plugins directory:

   - Windows — `%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\`
   - Linux — `~/.local/share/QGIS/QGIS3/profiles/default/python/plugins/`
   - macOS — `~/Library/Application Support/QGIS/QGIS3/profiles/default/python/plugins/`

2. Restart QGIS, then enable **Stormwater Drainage Plot and Design** in
   *Plugins → Manage and Install Plugins*.
3. Open it from its toolbar button or *Plugins → Stormwater Drainage Plot and
   Design*.

---

## Usage

### Plotting an existing network

1. **Settings tab** — add your pipe layer(s) with the `+` button and map the
   fields. Do the same for pit layers if you have them. Pick a **Ground (DEM)**
   raster.
2. Choose a **Mode**:
   - *Trace upstream from selected pipe* — select the downstream-most pipe.
   - *Plot selected pipes only* — select every pipe you want plotted, on one
     layer or several. One connected line gives one path. Separate lines, and
     branches within a connected selection, each get their own path in the
     **Paths** list (*Selected 1*, *Selected 2*, ...). Branches of one connected
     selection share its outlet chainage, like a trace; each separate line
     starts at chainage 0.
3. Select the pipe(s) on the map with QGIS's normal selection tool.
4. Click the green **Run Plot** button (top right of the panel).
5. Pick a **Path** from the list to plot it, or step through them with the ▲ / ▼
   buttons beside the **Paths** label.
6. To trace another pipe, click **Deselect** (next to Export, left of Run) to clear
   the selection on every layer, then select the next downstream pipe and Run again.

#### Expected pipe fields

| Field | Purpose |
| --- | --- |
| `ID` | Label shown on the plot and in hover popups |
| `Type` | `C` circular, `R`/`B` box — decides which dimension is the rise |
| `US_Invert` / `DS_Invert` | Upstream and downstream invert levels |
| `Width` | Diameter (circular) or width (box), in metres |
| `Height` | Box height, in metres |
| `Number_of` | Barrel count — shown in the tooltip only |

#### Interpolated inverts (`-99999`)

Following the TUFLOW convention, a `US_Invert` or `DS_Invert` of `-99999` means
"interpolate this level". On each traced path, a run of `-99999` values is filled
by chainage between the nearest real inverts either side of it, so the grade
continues through the run and the pipes plot, hover and export with the
interpolated levels. The layer is not modified.

| Pipe | US_Invert | DS_Invert | Plotted US → DS |
| --- | ---: | ---: | --- |
| Pipe 1 | 94.66 | -99999 | 94.66 → interpolated |
| Pipe 2 | -99999 | -99999 | interpolated → interpolated |
| Pipe 3 | -99999 | 94.08 | interpolated → 94.08 |

If a run has no real invert at one end on the traced path (e.g. the path starts
or ends on a `-99999`), it can't be interpolated: those pipes are not drawn and a
warning is shown.

#### Expected pit fields

| Field | Purpose |
| --- | --- |
| `ID` | Label |
| `Type` | `NULL`, blank or `node` (any capitalisation) = **junction pit**; any other value (`Q`, `C`, `R`, ...) = **open pit** |
| `US_Invert` | Top of an open pit, read by `Conn_1D_2D` as TUFLOW does: an absolute level for `SX`, the depth the 2D cell is lowered for `SXL` (top = ground minus it), otherwise an offset from ground. `-99999` puts the top at ground. Ignored for junction pits (always at ground) |
| `DS_Invert` | Bottom of pit; `-99999` means "follow the downstream pipe's US invert" |
| `Conn_1D_2D` | `SX` makes `US_Invert` an absolute level; `SXL` makes it a lowering below ground |
| `Inlet_Type`, `Number_of` | Tooltip only |

How pits are drawn:

- **Open pits** (can surcharge) are a solid near-black vertical line.
- **Junction pits** (sealed, part of the pipe system) are a solid vertical line in the pipe band's colour, one step darker so they stay visible, always running up to ground level. With no DEM selected, the top falls back to the highest obvert of the pipes meeting there.
- **Open pit tops** come from `US_Invert`, following the TUFLOW manual:
  - `Conn_1D_2D` = `SX`: `US_Invert` is the top level.
  - `Conn_1D_2D` = `SXL`: `US_Invert` is how far the 2D cell is lowered, so the top is ground minus `US_Invert` (`0.1` puts it 0.1 m below ground).
  - Anything else: the top is ground plus `US_Invert`, so it only reaches the ground when that offset is 0.
  - `US_Invert` = `-99999` (or blank) puts the top at ground, which TUFLOW takes from the 2D cell's ZC and the plot takes from the DEM.
- Hovering or clicking a pit (in the chart or in 3D) shows its `US_Invert` and `DS_Invert` exactly as they are in the pit layer, `-99999` included, not the levels drawn. Pipes are different: a pipe shows its interpolated inverts.
- Pits are only drawn where they sit on a pipe node of the plotted path.

### Designing a new pipe run

1. **Settings tab** — pick a **Ground (DEM)**. No pipe layers are needed.
2. **Design tab** — set **Cover (m)**, **Diameter (mm)** and **Slope (%)**.
3. Click **Start pipe layer**. A styled, empty design layer is created and
   digitising begins.
4. Draw one line per pipe. Snapping is on, so start each pipe on the end of the
   previous one. Each finished pipe is graded and plotted immediately.
5. Adjust anything in the table, or edit the layer in QGIS directly.
6. Click **Recalculate inverts** to re-grade the whole chain, and **Save edits**
   when you're done.

Use the **Design layer** combo to switch between several designs in one project.

#### Design layer schema

| Field | Editable | Notes |
| --- | --- | --- |
| `Seq` | – | Position along the chain |
| `Pipe_ID` | yes | Auto-filled `P1`, `P2`, … when blank |
| `Pipe_Type` | yes | `C` circular, `R` box |
| `Width` | yes | Diameter or box width, in metres |
| `Height` | yes | Box height; `0` for circular pipes |
| `No_of_Pipe` | yes | Barrel count |
| `Slope_pct` | yes | Per-pipe grade; overrides the dialog default |
| `Ch_US`, `Ch_DS`, `Length` | – | Derived from the geometry |
| `US_Invert`, `DS_Invert` | yes | Graded automatically, overridable |
| `Cover_US`, `Cover_DS` | – | Ground level minus obvert |

The plugin table shows exactly these fields, in this order, so it never
disagrees with QGIS's attribute table.

### Exporting

Click the export button beside **Run Plot**, choose a filename, and both CSVs
are written side by side. In Excel, select a chainage/level column pair and
insert a scatter chart with straight lines.

### 3D view

1. Run a plot as usual (or have a design showing in the Plot tab).
2. Click the **3D** button in the top-right toolbar, after **Zoom full**.
3. QGIS builds the scene in the background. Its progress shows in the task bar
   at the bottom of the QGIS window, and you can keep working meanwhile. When
   it's ready, the 3D view opens in a new tab of your default web browser.
4. Move around with the mouse:
   - Left-drag to pan.
   - Right-drag to rotate.
   - Scroll to zoom in or out towards the cursor.
   - The **zoom to full extent** button (bottom right, above the north arrow),
     the `Home` key, or a double-click on empty space fits the whole network
     on screen without changing the viewing angle.
   - **Reset view** goes back to the starting view, looking north from the
     south.
   - Panning stops about one network width away from the network, so the
     view can't drift off into empty space.
5. Click a pipe or pit. It turns orange, its attributes show in a panel on the
   right, and QGIS highlights and zooms to it on the map. Place the browser and
   QGIS side by side (or on two monitors) to see both at once. Click empty space
   or press `Esc` to clear it.
6. Use the panel on the left to change the **Vertical exaggeration**, the
   **Pipe size**, the **Pit size** (each 1× to 10×), the **Ground opacity**,
   to hide the ground or the pits, or to tick **Map** (see
   [Map on the ground](#map-on-the-ground)).

How the three size sliders work together:

- **Vertical exaggeration** (opens at 8×) stretches every level: inverts,
  obverts, pit tops and bottoms, and the ground. It doesn't squash or stretch
  the pipes themselves.
- **Pipe size** (opens at 8×) grows each pipe by the same amount in every
  direction, so a round pipe always stays round. The pipe's bottom stays on
  its stretched invert, where the pit floor is. When Pipe size equals
  Vertical exaggeration, the pipe's top also lands exactly on its stretched
  obvert, so the cover to the ground is true to scale. Lower it for thinner
  pipes, which then sit on their inverts with more cover above them. At 8×, a
  0.9 m pipe is drawn 7.2 m across.
- **Pit size** (opens at 4×) grows pits in plan only; their height always
  runs from their stretched bottom to their stretched top level. A pit is
  never drawn narrower than the pipes going into it, so a pit on a large pipe
  stays a little wider than that pipe whatever this slider says.

At 1× on all three, everything is drawn at its real size.

What it shows:

- The network the plot traced: the whole upstream network in *Trace upstream*
  mode, or the selected pipes in *Plot selected pipes only* mode. In design mode
  it shows the design alignment.
- **Pipes** at their real width and height (times the Pipe size slider),
  following the digitised alignment, graded from US to DS invert. Box culverts (`R`/`B`) are boxes; everything
  else is round. Bends inside a pipe get a rounded joint so there is no notch
  at the corner. A pipe with no size is taken as 0.15 m and drawn in light
  grey. Multi-barrel pipes are drawn as one barrel; the barrel count is in the
  info panel.
- **Pits** from their bottom to their top level, by the same rules as the long
  section. TUFLOW pits have no plan size, so a pit is taken as 1.0 m wide
  (times the Pit size slider), but drawn at least 10% wider than the widest
  pipe meeting it as that pipe is drawn, so the pipe fits inside. An open pit
  over a gap in the DEM stands up to the highest pipe obvert there.
  Open pits (`Q`, `C`, `R` and any other type) are purple squares, turned to
  line up with their pipe. Junction pits (Type `NULL`, blank or `node`) are
  yellow and round.
- **Ground** from the Ground (DEM) layer, covering the network plus 25 m. The
  DEM is read once and resampled so the ground mesh stays under about 300,000
  points (never finer than the DEM itself), which keeps it smooth on laptop
  graphics. DEM nodata is left as a hole.

#### Map on the ground

Tick **Map** in the 3D panel and QGIS draws the layers showing on its map
canvas over the ground's area, for example an OpenStreetMap or other XYZ
layer, aerial photos, cadastre or roads. The viewer lays that image on the DEM
surface in place of the height colours. Hills still show through the shading.

- The pipe, pit, design and Ground (DEM) layers are left out, because the 3D
  view draws those itself.
- The image is drawn north up in the pipe layer's CRS, at up to 4096 pixels
  across and never finer than 0.1 m per pixel. That's about 0.25 m per pixel
  for a 1 km wide network and 2.5 m for 10 km, so a large network's map is
  coarser. Labels and line widths come out the size they are on the QGIS map
  zoomed to the network.
- Drawing takes a second or a few, longer the first time an online layer
  fetches its tiles. The panel says *QGIS is drawing the map…* meanwhile.
- The map is a snapshot. Every tick of **Map** has QGIS draw it again, so
  after you turn layers on or off in QGIS, untick and tick **Map** to update
  it. The previous map stays up while the new one is drawn.
- **Ground opacity** applies to the map too. Raise it to read the map, or
  lower it to see the pipes underneath.
- **Map** needs a Ground (DEM) layer and is greyed out without one. If no
  layer is left to draw, it unticks and says so.

`-99999` inverts in 3D: each pipe is drawn once, so a `-99999` run is
interpolated along one chain. Downstream it follows the pipe leaving each node.
Upstream it takes an incoming pipe with a real invert, or the first one if none
has. Pipes that still have no invert are not drawn, and a warning lists them.

Running a new plot and clicking **3D** again opens a fresh tab. Clicking in an
older tab then tells you it's out of date; reload that tab to see the new scene.

How it connects: the plugin runs a small web server inside QGIS that only your
own computer can reach (127.0.0.1, a random port, and a random key in the
address). It hands the scene, and the map image when you tick **Map**, to the
browser and receives your clicks. Nothing leaves your computer, apart from the
tiles QGIS fetches for online map layers as it does for its own map. The
server stops when you close the plugin panel, so an open 3D tab can no longer
reach QGIS after that.

---

## Notes and limitations

- Layers are assumed to share the project CRS; no reprojection is applied.
- The upstream trace expects pipes digitised in the flow direction — first
  vertex upstream, last vertex downstream. *Plot selected pipes only* follows
  the same direction to split a selection into paths, and warns when connected
  selected pipes end in more than one place downstream, which usually means
  one of them is digitised against the flow.
- The design chain is a single unbranched run. Branches and gaps are detected
  and the unreachable pipes are listed last rather than scrambling the chainage.
- Extending a design **upstream** shifts every chainage, so newly added pipes
  are graded in isolation until you press **Recalculate inverts**.
- Hydraulic grade line, pipe capacity and velocity are not calculated yet.
- The design layer is a memory layer. Export it or save it to a real format
  before closing the project.
- The 3D view does not yet follow clicks the other way: clicking a pipe in the
  long section or on the map doesn't highlight it in 3D.

## Licence

GPL-2.0-or-later, matching QGIS.

The 3D view bundles [three.js](https://threejs.org) 0.186.1 (MIT licence) in
`viewer/lib/three`, unmodified from its npm package; its licence is in
`viewer/lib/three/LICENSE`.
