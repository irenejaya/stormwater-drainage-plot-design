# -*- coding: utf-8 -*-
"""Reads pit (point) layers into plain :class:`PitRecord` objects.

Every pit feature is kept. A pit whose Type is NULL, blank or "node" is a
*junction* pit - sealed, part of the pipe system - and is drawn up to ground
level. Any other Type (Q, C, R, ...) is an *open* pit that can surcharge.
"""

from dataclasses import dataclass

from .plot_builder import pipe_rise

JUNCTION_TYPES = ("", "none", "null", "node")


def is_junction_type(pit_type):
    """True for a NULL / blank / "node" pit Type (any capitalisation)."""
    return str(pit_type or "").strip().casefold() in JUNCTION_TYPES


@dataclass
class PitRecord:
    fid: int
    id_label: str
    layer: object  # source QgsVectorLayer - fid is only unique WITHIN a layer
    point: object  # QgsPointXY
    pit_type: "str | None"
    us_invert: "float | None"
    ds_invert: "float | None"
    inlet_type: "str | None" = None
    number_of: "float | None" = None
    conn_1d_2d: "str | None" = None


def _to_float(value):
    if value is None or value == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    import math

    if math.isnan(result):
        return None
    return result


def build_pit_records(layer_specs):
    """Return ``(records, issues)`` for one or more pit layers.

    ``layer_specs`` mirrors ``network_graph.build_pipe_graph``'s: a list of
    dicts with ``{"layer", "id_field", "type_field", "us_field", "ds_field",
    "inlet_field", "number_field", "conn_field"}``. Every pit is kept; whether it
    is a junction or an open pit is decided later by :func:`is_junction_type`.
    """
    issues = []
    records = []

    for spec in layer_specs:
        layer = spec["layer"]
        fields = layer.fields()
        id_idx = fields.indexOf(spec.get("id_field")) if spec.get("id_field") else -1
        type_idx = fields.indexOf(spec.get("type_field")) if spec.get("type_field") else -1
        us_idx = fields.indexOf(spec.get("us_field")) if spec.get("us_field") else -1
        ds_idx = fields.indexOf(spec.get("ds_field")) if spec.get("ds_field") else -1
        inlet_idx = fields.indexOf(spec.get("inlet_field")) if spec.get("inlet_field") else -1
        number_idx = fields.indexOf(spec.get("number_field")) if spec.get("number_field") else -1
        conn_idx = fields.indexOf(spec.get("conn_field")) if spec.get("conn_field") else -1

        for feature in layer.getFeatures():
            geometry = feature.geometry()
            if geometry is None or geometry.isEmpty():
                issues.append(f"{layer.name()} fid {feature.id()} has no geometry - skipped.")
                continue

            pit_type = feature.attribute(type_idx) if type_idx >= 0 else None

            point = geometry.asPoint() if not geometry.isMultipart() else None
            if point is None:
                multi = geometry.asMultiPoint()
                point = multi[0] if multi else None
            if point is None:
                issues.append(f"{layer.name()} fid {feature.id()} has invalid geometry - skipped.")
                continue

            id_value = feature.attribute(id_idx) if id_idx >= 0 else feature.id()
            id_label = str(id_value) if id_value not in (None, "") else str(feature.id())

            records.append(
                PitRecord(
                    fid=feature.id(),
                    id_label=id_label,
                    layer=layer,
                    point=point,
                    pit_type=pit_type,
                    us_invert=_to_float(feature.attribute(us_idx)) if us_idx >= 0 else None,
                    ds_invert=_to_float(feature.attribute(ds_idx)) if ds_idx >= 0 else None,
                    inlet_type=feature.attribute(inlet_idx) if inlet_idx >= 0 else None,
                    number_of=_to_float(feature.attribute(number_idx)) if number_idx >= 0 else None,
                    conn_1d_2d=feature.attribute(conn_idx) if conn_idx >= 0 else None,
                )
            )

    return records, issues


DS_INVERT_FOLLOW_PIPE = -99999  # sentinel meaning "use the connected pipe's invert"
US_INVERT_GROUND = -99999  # sentinel meaning "the pit top is at ground (the 2D cell's ZC)"


@dataclass
class PlottedPit:
    """A pit resolved onto a specific path: real chainage + drawable elevations."""

    id_label: str
    chainage: float
    bottom: float
    top: float
    pit_type: "str | None"
    inlet_type: "str | None"
    number_of: "float | None"
    # Source feature, so the plot can highlight and zoom to it on the map.
    layer: object = None
    fid: "int | None" = None
    point: object = None
    is_junction: bool = False  # NULL / blank / "node" Type: drawn as a junction pit
    # US_Invert / DS_Invert exactly as in the pit layer (-99999 included), shown
    # when the pit is clicked. ``top`` and ``bottom`` are what is drawn.
    us_invert: "float | None" = None
    ds_invert: "float | None" = None


def _junction_top(ground_xy, chainage, upstream_pipe, downstream_pipe):
    """Top of a junction pit: always ground level. Without a DEM it falls back
    to the highest obvert of the pipes meeting there."""
    from .chainage import elevation_at_chainage

    ground_elev = elevation_at_chainage(ground_xy, chainage)
    if ground_elev is not None:
        return ground_elev
    obverts = []
    if upstream_pipe is not None and upstream_pipe.ds_invert is not None:
        obverts.append(upstream_pipe.ds_invert + pipe_rise(upstream_pipe))
    if downstream_pipe is not None and downstream_pipe.us_invert is not None:
        obverts.append(downstream_pipe.us_invert + pipe_rise(downstream_pipe))
    return max(obverts) if obverts else None


def _pit_top(pit, ground_xy, chainage):
    """Top-of-pit level for an open pit, from US_Invert as TUFLOW reads it.

    * Conn_1D_2D "SX": US_Invert is the top level.
    * "SXL": US_Invert is how far the 2D cell is lowered, so the top is
      ground minus US_Invert.
    * Anything else: US_Invert is an offset above ground.

    A US_Invert of -99999 (or none) puts the top at ground, which TUFLOW takes
    from the 2D cell's ZC. With no DEM sampled, the top is the US_Invert value
    itself.
    """
    conn = str(pit.conn_1d_2d or "").strip().upper()
    value = pit.us_invert
    if value is not None and abs(value - US_INVERT_GROUND) < 0.5:
        value = None  # -99999: at ground
    if conn == "SX" and value is not None:
        return value
    from .chainage import elevation_at_chainage

    ground_elev = elevation_at_chainage(ground_xy, chainage)
    if ground_elev is None:
        return pit.us_invert  # no DEM sampled - best we can do
    if value is None:
        return ground_elev
    return ground_elev - value if conn == "SXL" else ground_elev + value


def _pit_bottom(pit, upstream_pipe, downstream_pipe):
    """Bottom-of-pit level: the pit's own DS_Invert, unless it's the -99999
    "follow the pipe" sentinel (or missing), in which case use whichever
    pipe is actually connected - preferring the downstream pipe (the one
    leaving the pit) at a mid-chain junction."""
    if pit.ds_invert is not None and pit.ds_invert != DS_INVERT_FOLLOW_PIPE:
        return pit.ds_invert
    if downstream_pipe is not None and downstream_pipe.us_invert is not None:
        return downstream_pipe.us_invert
    if upstream_pipe is not None and upstream_pipe.ds_invert is not None:
        return upstream_pipe.ds_invert
    return None


def pit_levels(pit, ground_elev, upstream_pipe, downstream_pipe):
    """``(bottom, top)`` for a pit standing at one spot, by the same rules as the
    long section. ``ground_elev`` is the ground level there (``None`` without a
    DEM). Either level is ``None`` when it can't be worked out."""
    ground_xy = [(0.0, ground_elev)] if ground_elev is not None else []
    bottom = _pit_bottom(pit, upstream_pipe, downstream_pipe)
    if is_junction_type(pit.pit_type):
        top = _junction_top(ground_xy, 0.0, upstream_pipe, downstream_pipe)
    else:
        top = _pit_top(pit, ground_xy, 0.0)
    return bottom, top


def match_pits_to_path(pipes, us_stations, ds_stations, pit_records, ground_xy, tolerance=0.5):
    """Return ``(plotted_pits, issues)`` for every pit sitting on this path.

    A pit is matched to whichever of the path's node points (headwater,
    every inter-pipe junction, or the outlet) is within ``tolerance`` of it.
    """
    if not pipes or not pit_records:
        return [], []

    nodes = []  # (point, chainage, upstream_pipe, downstream_pipe)
    nodes.append((pipes[0].start_point, us_stations[0], None, pipes[0]))
    for i in range(1, len(pipes)):
        nodes.append((pipes[i].start_point, us_stations[i], pipes[i - 1], pipes[i]))
    nodes.append((pipes[-1].end_point, ds_stations[-1], pipes[-1], None))

    tolerance_sq = tolerance * tolerance
    issues = []
    plotted = []
    for pit in pit_records:
        best = None
        best_dist_sq = tolerance_sq
        for point, chainage, upstream_pipe, downstream_pipe in nodes:
            dist_sq = (pit.point.x() - point.x()) ** 2 + (pit.point.y() - point.y()) ** 2
            if dist_sq <= best_dist_sq:
                best_dist_sq = dist_sq
                best = (chainage, upstream_pipe, downstream_pipe)
        if best is None:
            continue  # not on this path

        chainage, upstream_pipe, downstream_pipe = best
        bottom = _pit_bottom(pit, upstream_pipe, downstream_pipe)
        if bottom is None:
            issues.append(f"Pit {pit.id_label}: no DS_Invert and no connected pipe invert - skipped.")
            continue
        junction = is_junction_type(pit.pit_type)
        if junction:
            top = _junction_top(ground_xy, chainage, upstream_pipe, downstream_pipe)
        else:
            top = _pit_top(pit, ground_xy, chainage)
        if top is None:
            reason = ("no ground sampled and no connected pipe" if junction
                      else "no US_Invert and no ground sampled")
            issues.append(f"Pit {pit.id_label}: {reason} - skipped.")
            continue

        plotted.append(
            PlottedPit(
                id_label=pit.id_label,
                chainage=chainage,
                bottom=bottom,
                top=top,
                pit_type=pit.pit_type,
                inlet_type=pit.inlet_type,
                number_of=pit.number_of,
                layer=pit.layer,
                fid=pit.fid,
                point=pit.point,
                is_junction=junction,
                us_invert=pit.us_invert,
                ds_invert=pit.ds_invert,
            )
        )
    return plotted, issues
