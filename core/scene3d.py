# -*- coding: utf-8 -*-
"""Builds the 3D scene (pipes, pits and ground) that the browser viewer draws.

Qt-free apart from the DEM provider handed in, so it can run inside a QgsTask
and be tested without QGIS. Every coordinate sent to the viewer is relative to
a local origin: WebGL works in float32, which at a northing of 6,250,000 m only
resolves to 0.5 m, so raw map coordinates would make the pipes jitter.
"""

import math
import sys
from array import array
from dataclasses import dataclass, field

from .chainage import build_chainage
from .invert_interp import resolve_continuous_inverts
from .pit_model import DS_INVERT_FOLLOW_PIPE, PlottedPit, is_junction_type, pit_levels
from .plot_builder import is_box, pipe_rise

PIT_DIAMETER = 1.0           # TUFLOW pits carry no plan size, so a pit is drawn at least this wide
MISSING_SIZE = 0.15          # drawn width/height of a pipe with no Width or Height
PIT_TOLERANCE = 0.5          # snap distance from a pit to a pipe node (same as the long section)
GROUND_MAX_POINTS = 300_000  # caps the ground mesh so laptop graphics stay smooth
GROUND_BUFFER = 25.0         # metres of ground shown beyond the network
MAX_WALK = 500               # pipes walked either way when interpolating a -99999 run
MAP_MAX_PIXELS = 4096        # longest side of the QGIS map image laid on the ground; every laptop GPU takes it
MAP_MIN_PIXEL = 0.1          # metres per map pixel at the finest, so a small network fetches no more tiles than it needs


@dataclass
class DemSource:
    """What the scene needs from the Ground (DEM) layer, gathered on the main thread."""

    provider: object   # QgsRasterDataProvider - a clone when used off the main thread
    extent: tuple      # (xmin, ymin, xmax, ymax) of the raster
    cell: float        # native cell size
    make_rect: object  # QgsRectangle (or any callable(xmin, ymin, xmax, ymax))


@dataclass
class Scene3D:
    pipes: list        # drawn pipes, inverts resolved; a viewer pick index points in here
    pits: list         # PlottedPit; a viewer pick index points in here
    payload: dict      # JSON-ready scene for the viewer
    ground: bytes = b""  # float32 little-endian heights, row by row from the north edge
    skipped: list = field(default_factory=list)  # ids of pipes not drawn (no invert)
    issues: list = field(default_factory=list)
    map_extent: tuple = None  # (xmin, ymin, xmax, ymax) to draw the QGIS map over; None without ground
    map_size: tuple = None    # (width, height) of that map image in pixels


def _is_continuous(value):
    return value is not None and abs(value - DS_INVERT_FOLLOW_PIPE) < 0.5


def _is_real(value):
    return value is not None and not _is_continuous(value)


# ----------------------------------------------------------- -99999 inverts
def resolve_network_inverts(pipes, graph):
    """Return ``(pipes, unresolved_ids)`` with -99999 inverts interpolated.

    The long section interpolates along whichever path is plotted. In 3D each
    pipe is drawn once, so each -99999 run is interpolated along one chain:
    downstream it follows the pipe leaving each node; upstream it prefers an
    incoming pipe with a real invert, else the first one. Without a graph (a
    design run) inverts are taken as they are.
    """
    resolved, unresolved = [], []
    for pipe in pipes:
        if graph is not None and (_is_continuous(pipe.us_invert) or _is_continuous(pipe.ds_invert)):
            pipe = _resolve_one(pipe, graph)
        if not (_is_real(pipe.us_invert) and _is_real(pipe.ds_invert)):
            unresolved.append(pipe.id_label)
        resolved.append(pipe)
    return resolved, unresolved


def _resolve_one(pipe, graph):
    chain = [pipe]
    seen = {id(pipe)}
    position = 0  # where ``pipe`` sits in ``chain``

    first = pipe
    while _is_continuous(first.us_invert) and len(chain) < MAX_WALK:
        options = [p for p in graph.incoming.get(first.start_node, []) if id(p) not in seen]
        if not options:
            break
        first = next((p for p in options if _is_real(p.ds_invert)), options[0])
        chain.insert(0, first)
        seen.add(id(first))
        position += 1
        if _is_real(first.ds_invert):
            break

    last = pipe
    while _is_continuous(last.ds_invert) and len(chain) < MAX_WALK:
        options = [p for p in graph.outgoing.get(last.end_node, []) if id(p) not in seen]
        if not options:
            break
        last = next((p for p in options if _is_real(p.us_invert)), options[0])
        chain.append(last)
        seen.add(id(last))
        if _is_real(last.us_invert):
            break

    us_stations, ds_stations = build_chainage(chain)
    fixed, _unresolved = resolve_continuous_inverts(chain, us_stations, ds_stations)
    return fixed[position]


# --------------------------------------------------------------------- pits
def _node_heading(arriving, leaving):
    """Plan direction (radians from east) of the pipe leaving a node, else of
    the pipe arriving there, so a square pit can be lined up with its pipe."""
    if leaving:
        a, b = leaving[0].vertices[0], leaving[0].vertices[1]
    elif arriving:
        a, b = arriving[0].vertices[-2], arriving[0].vertices[-1]
    else:
        return 0.0
    return math.atan2(b.y() - a.y(), b.x() - a.x())


def match_network_pits(pipes, pit_records, ground_at=None, tolerance=PIT_TOLERANCE):
    """Return ``(pits, headings, pipe_widths, issues)``: a :class:`PlottedPit`
    for every pit sitting on a node of ``pipes``, with its levels worked out
    by the long-section rules, the plan direction of its pipe (radians from
    east), and the width of the widest pipe meeting it, so the viewer can
    draw the pit wide enough for it.

    ``ground_at(point)`` returns the ground level at a pit, or ``None``.
    """
    nodes = {}  # node id -> [point, pipes arriving, pipes leaving]
    for pipe in pipes:
        nodes.setdefault(pipe.start_node, [pipe.start_point, [], []])[2].append(pipe)
        nodes.setdefault(pipe.end_node, [pipe.end_point, [], []])[1].append(pipe)

    # Grid buckets one tolerance wide, so each pit only checks nearby nodes.
    tolerance = max(tolerance, 1e-6)
    buckets = {}
    for node in nodes.values():
        point = node[0]
        cell = (math.floor(point.x() / tolerance), math.floor(point.y() / tolerance))
        buckets.setdefault(cell, []).append(node)

    tolerance_sq = tolerance * tolerance
    pits, headings, pipe_widths, issues = [], [], [], []
    for pit in pit_records:
        px, py = pit.point.x(), pit.point.y()
        cx, cy = math.floor(px / tolerance), math.floor(py / tolerance)
        best, best_dist_sq = None, tolerance_sq
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for node in buckets.get((cx + dx, cy + dy), ()):
                    dist_sq = (px - node[0].x()) ** 2 + (py - node[0].y()) ** 2
                    if dist_sq <= best_dist_sq:
                        best, best_dist_sq = node, dist_sq
        if best is None:
            continue  # not on this network

        _point, arriving, leaving = best
        upstream = next((p for p in arriving if _is_real(p.ds_invert)), None)
        downstream = next((p for p in leaving if _is_real(p.us_invert)), None)
        ground = ground_at(pit.point) if ground_at is not None else None
        bottom, top = pit_levels(pit, ground, upstream, downstream)
        if bottom is not None and top is not None and top < bottom:
            # No ground under the pit (a DEM gap), so its top fell back to its
            # US_Invert, an offset above ground rather than a level. Stand it
            # up to the highest pipe obvert there instead.
            top = bottom
            if upstream is not None:
                top = max(top, upstream.ds_invert + pipe_rise(upstream))
            if downstream is not None:
                top = max(top, downstream.us_invert + pipe_rise(downstream))
        if bottom is None or top is None:
            issues.append(f"Pit {pit.id_label}: no level for its top or bottom - not drawn.")
            continue
        pits.append(
            PlottedPit(
                id_label=pit.id_label,
                chainage=0.0,
                bottom=bottom,
                top=top,
                pit_type=pit.pit_type,
                inlet_type=pit.inlet_type,
                number_of=pit.number_of,
                layer=pit.layer,
                fid=pit.fid,
                point=pit.point,
                is_junction=is_junction_type(pit.pit_type),
                us_invert=pit.us_invert,
                ds_invert=pit.ds_invert,
            )
        )
        headings.append(_node_heading(arriving, leaving))
        pipe_widths.append(max((pipe_section(p)[0] for p in arriving + leaving), default=0.0))
    return pits, headings, pipe_widths, issues


# -------------------------------------------------------------------- pipes
def pipe_section(pipe):
    """``(width, height, is_box, has_size)`` of the drawn cross-section."""
    box = is_box(pipe.pipe_type)
    if box:
        width = pipe.width_or_diameter or pipe.height
        height = pipe.height or pipe.width_or_diameter
    else:
        width = height = pipe_rise(pipe)
    if not width or not height or width <= 0 or height <= 0:
        return MISSING_SIZE, MISSING_SIZE, box, False
    return width, height, box, True


def pipe_centreline(pipe, height):
    """``[(x, y, z), ...]`` at each vertex, with z on the pipe's centre line
    (invert graded by length from US to DS, plus half the drawn height)."""
    vertices = pipe.vertices
    distances = [0.0]
    for a, b in zip(vertices, vertices[1:]):
        distances.append(distances[-1] + math.hypot(b.x() - a.x(), b.y() - a.y()))
    total = distances[-1]
    us, ds = pipe.us_invert, pipe.ds_invert
    half = height / 2.0
    return [
        (v.x(), v.y(), us + (ds - us) * (d / total if total > 0 else 0.0) + half)
        for v, d in zip(vertices, distances)
    ]


# ------------------------------------------------------------------- ground
def _ground_sampler(dem):
    provider = dem.provider

    def ground_at(point):
        value, ok = provider.sample(point, 1)
        if not ok or value is None or math.isnan(value):
            return None
        return value

    return ground_at


def read_ground_grid(dem, bbox, buffer=GROUND_BUFFER, max_points=GROUND_MAX_POINTS,
                     is_canceled=None):
    """Return ``(grid, heights)`` for the ground around ``bbox``, or ``(None, None)``.

    The DEM is read once, resampled to a cell size that keeps the grid under
    ``max_points`` (never finer than the DEM itself). ``heights`` is a float32
    array, row by row from the north edge, NaN where the DEM has no data.
    ``grid`` holds ``nx, ny, dx, dy`` and the map position of the north-west
    sample's centre (``x0, y0``).
    """
    xmin = max(bbox[0] - buffer, dem.extent[0])
    ymin = max(bbox[1] - buffer, dem.extent[1])
    xmax = min(bbox[2] + buffer, dem.extent[2])
    ymax = min(bbox[3] + buffer, dem.extent[3])
    width, height = xmax - xmin, ymax - ymin
    if width <= 0 or height <= 0:
        return None, None

    cell = max(dem.cell or 0.0, math.sqrt(width * height / max_points))
    nx = max(2, int(math.ceil(width / cell)))
    ny = max(2, int(math.ceil(height / cell)))
    block = dem.provider.block(1, dem.make_rect(xmin, ymin, xmax, ymax), nx, ny)
    if block is None or not block.isValid():
        return None, None

    nan = float("nan")
    heights = array("f")
    for row in range(ny):
        if is_canceled is not None and is_canceled():
            return None, None
        for col in range(nx):
            heights.append(nan if block.isNoData(row, col) else block.value(row, col))
    if sys.byteorder != "little":
        heights.byteswap()

    dx, dy = width / nx, height / ny
    grid = {"nx": nx, "ny": ny, "dx": dx, "dy": dy,
            "x0": xmin + dx / 2.0, "y0": ymax - dy / 2.0}
    return grid, heights


def map_image_layout(grid, max_pixels=MAP_MAX_PIXELS, min_pixel=MAP_MIN_PIXEL):
    """Return ``(extent, width, height)`` for the QGIS map image laid on the ground.

    ``grid`` is :func:`read_ground_grid`'s layout. The ground mesh runs from the
    first sample centre to the last, so the image covers that, with square
    pixels: the extent is widened by under a pixel to fit whole pixels.
    ``extent`` is ``(xmin, ymin, xmax, ymax)`` in map units.
    """
    west, north = grid["x0"], grid["y0"]
    east = west + (grid["nx"] - 1) * grid["dx"]
    south = north - (grid["ny"] - 1) * grid["dy"]
    span_x, span_y = east - west, north - south
    pixel = max(max(span_x, span_y) / max_pixels, min_pixel)
    width = max(1, min(max_pixels, math.ceil(span_x / pixel - 1e-9)))
    height = max(1, min(max_pixels, math.ceil(span_y / pixel - 1e-9)))
    cx, cy = (west + east) / 2.0, (south + north) / 2.0
    half_x, half_y = width * pixel / 2.0, height * pixel / 2.0
    return (cx - half_x, cy - half_y, cx + half_x, cy + half_y), width, height


# -------------------------------------------------------------------- scene
def build_scene(pipes, graph, pit_records, dem=None, title="", progress=None, is_canceled=None):
    """Return a :class:`Scene3D` for ``pipes`` (or ``None`` if cancelled).

    ``graph`` is the network the pipes came from (``None`` for a design run),
    used to interpolate -99999 inverts. ``dem`` is an optional
    :class:`DemSource` for the ground surface and pit tops.
    """
    def report(percent):
        if progress is not None:
            progress(percent)

    def cancelled():
        return is_canceled is not None and is_canceled()

    resolved, _unresolved = resolve_network_inverts(pipes, graph)
    report(10)
    if cancelled():
        return None

    ground_at = _ground_sampler(dem) if dem is not None else None
    pits, pit_headings, pit_pipe_widths, issues = match_network_pits(resolved, pit_records or [], ground_at)
    report(40)
    if cancelled():
        return None

    drawn, skipped = [], []
    segments, seg_pipe, sizes, boxes, sized = [], [], [], [], []
    for pipe in resolved:
        if not (_is_real(pipe.us_invert) and _is_real(pipe.ds_invert)):
            skipped.append(pipe.id_label)
            continue
        width, height, box, has_size = pipe_section(pipe)
        line = pipe_centreline(pipe, height)
        index = len(drawn)
        for a, b in zip(line, line[1:]):
            if math.dist(a, b) < 1e-4:
                continue  # duplicate vertex
            segments.append((a, b))
            seg_pipe.append(index)
        drawn.append(pipe)
        sizes += [width, height]
        boxes.append(1 if box else 0)
        sized.append(1 if has_size else 0)
    report(50)

    xs, ys, zs = [], [], []
    for a, b in segments:
        xs += [a[0], b[0]]
        ys += [a[1], b[1]]
        zs += [a[2], b[2]]
    for pit in pits:
        xs.append(pit.point.x())
        ys.append(pit.point.y())
        zs += [pit.bottom, pit.top]
    if not xs:
        return Scene3D(pipes=drawn, pits=pits, payload={}, skipped=skipped, issues=issues)

    bbox = (min(xs), min(ys), max(xs), max(ys))
    ox = round((bbox[0] + bbox[2]) / 2.0)
    oy = round((bbox[1] + bbox[3]) / 2.0)
    oz = math.floor(min(zs))

    grid, heights = (None, None)
    if dem is not None:
        grid, heights = read_ground_grid(dem, bbox, is_canceled=is_canceled)
        if cancelled():
            return None
    report(90)

    def rel(value, origin):
        return round(value - origin, 3)

    seg_xyz = []
    for a, b in segments:
        seg_xyz += [rel(a[0], ox), rel(a[1], oy), rel(a[2], oz),
                    rel(b[0], ox), rel(b[1], oy), rel(b[2], oz)]
    pit_xyz = []
    for pit in pits:
        pit_xyz += [rel(pit.point.x(), ox), rel(pit.point.y(), oy),
                    rel(pit.bottom, oz), rel(pit.top, oz)]

    ground = None
    ground_bytes = b""
    map_extent = map_size = None
    if grid is not None:
        map_extent, map_width, map_height = map_image_layout(grid)
        map_size = (map_width, map_height)
        # Heights stay absolute in the binary; the viewer subtracts origin z.
        ground = {
            "nx": grid["nx"], "ny": grid["ny"],
            "dx": round(grid["dx"], 4), "dy": round(grid["dy"], 4),
            "x0": rel(grid["x0"], ox), "y0": rel(grid["y0"], oy),
            # Where the QGIS map image lies, if the viewer asks for it.
            "map": [rel(map_extent[0], ox), rel(map_extent[1], oy),
                    rel(map_extent[2], ox), rel(map_extent[3], oy)],
        }
        ground_bytes = heights.tobytes()

    payload = {
        "title": title,
        "origin": [ox, oy, oz],
        "pipes": {
            "id": [pipe.id_label for pipe in drawn],
            "size": [round(value, 4) for value in sizes],
            "box": boxes,
            "sized": sized,
        },
        "segments": {"xyz": seg_xyz, "pipe": seg_pipe},
        "pits": {
            "id": [pit.id_label for pit in pits],
            "xyz": pit_xyz,
            "junction": [1 if pit.is_junction else 0 for pit in pits],
            "heading": [round(angle, 3) for angle in pit_headings],
            "pipeWidth": [round(width, 3) for width in pit_pipe_widths],
        },
        "pitDiameter": PIT_DIAMETER,
        "ground": ground,
        "skipped": len(skipped),
    }
    report(100)
    return Scene3D(pipes=drawn, pits=pits, payload=payload, ground=ground_bytes,
                   skipped=skipped, issues=issues, map_extent=map_extent, map_size=map_size)
