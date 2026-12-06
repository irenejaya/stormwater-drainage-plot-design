# -*- coding: utf-8 -*-
"""Qt-free plot helpers: series colours, conduit geometry and tooltip text.

The native chart in ``ui/plot_view.py`` draws these. Keeping them here lets
them be tested without QGIS.
"""

GROUND_COLOR = "#ff7f0e"   # orange
INVERT_COLOR = "#1f77b4"   # blue
PIPE_FILL = (150, 150, 150, 90)   # RGBA, translucent grey
PIPE_LINE = "#666666"
PIT_COLOR = "#2b2b2b"      # open pit (Q/C/R...): near-black, solid vertical line
# Junction pits take the pipe band's own colour: PIPE_FILL blended over the chart
# background (see ProfilePlotView._junction_color).
COVER_COLOR = "#9467bd"    # purple - deepest allowable invert (min cover)


def is_box(pipe_type):
    text = str(pipe_type or "").strip().upper()
    return text.startswith("R") or text.startswith("B")


def pipe_rise(pipe):
    """Obvert-above-invert rise used to draw the conduit band."""
    if is_box(pipe.pipe_type) and pipe.height:
        return pipe.height
    if pipe.width_or_diameter:
        return pipe.width_or_diameter
    return pipe.height or 0.0


def pipe_tooltip(pipe):
    """``(title, [(label, value), ...])`` for a pipe whose inverts are resolved."""
    rise = pipe_rise(pipe)
    n_of = int(pipe.number_of) if pipe.number_of else 1
    type_txt = pipe.pipe_type if pipe.pipe_type not in (None, "") else (
        "R" if is_box(pipe.pipe_type) else "C"
    )
    if is_box(pipe.pipe_type) and pipe.height and pipe.width_or_diameter:
        size = ("Size", f"{pipe.width_or_diameter:.2f} x {pipe.height:.2f}")
    else:
        size = ("Dia", f"{rise:.3f}")
    return pipe.id_label, [
        ("Type", str(type_txt)),
        ("No. of", str(n_of)),
        size,
        ("US Invert", f"{pipe.us_invert:.2f}"),
        ("DS Invert", f"{pipe.ds_invert:.2f}"),
    ]


def _attribute_level(value):
    """A pit's US_Invert / DS_Invert as stored in its layer, -99999 included."""
    return "NULL" if value is None else f"{value:.2f}"


def pit_tooltip(pit):
    # Pits show their attribute values as they are, not the levels drawn.
    inverts = [
        ("US Invert", _attribute_level(getattr(pit, "us_invert", None))),
        ("DS Invert", _attribute_level(getattr(pit, "ds_invert", None))),
    ]
    if getattr(pit, "is_junction", False):
        return pit.id_label, [("Type", "Junction")] + inverts
    n_of = int(pit.number_of) if pit.number_of else 1
    return pit.id_label, [
        ("Type", str(pit.pit_type)),
        ("Inlet", str(pit.inlet_type)),
        ("No. of", str(n_of)),
    ] + inverts


def data_extent(profile, design=None):
    """``(xmin, xmax, ymin, ymax)`` covering everything drawn, or ``None``."""
    xs, ys = [], []
    for index, pipe in enumerate(profile.pipes):
        if pipe.us_invert is None or pipe.ds_invert is None:
            continue
        rise = pipe_rise(pipe)
        xs += [profile.us_stations[index], profile.ds_stations[index]]
        ys += [pipe.us_invert, pipe.ds_invert,
               pipe.us_invert + rise, pipe.ds_invert + rise]
    for station, elevation in profile.ground_xy:
        xs.append(station)
        ys.append(elevation)
    for pit in profile.pits:
        xs.append(pit.chainage)
        ys += [pit.bottom, pit.top]
    if design is not None:
        cover = design.get("cover", 0.0) + design.get("rise", 0.0)
        ys += [elevation - cover for _s, elevation in profile.ground_xy]
    if not xs or not ys:
        return None
    return min(xs), max(xs), min(ys), max(ys)
