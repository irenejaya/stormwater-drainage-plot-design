# -*- coding: utf-8 -*-
"""Fills TUFLOW's -99999 "continuous" inverts along a traced path.

A -99999 US/DS invert means "continue the grade": the level is interpolated by
chainage between the nearest real inverts either side of it on the path.
"""

from dataclasses import replace

from .pit_model import DS_INVERT_FOLLOW_PIPE


def _is_continuous(value):
    return value is not None and abs(value - DS_INVERT_FOLLOW_PIPE) < 0.5


def resolve_continuous_inverts(pipes, us_stations, ds_stations):
    """Return ``(pipes, unresolved_ids)`` with -99999 inverts interpolated.

    Pipes are copied (a pipe can sit on several paths, each with its own
    neighbours) and only when they change. A -99999 run with no real invert at
    one or both ends on this path is left as ``None`` and its pipe ids are
    returned in ``unresolved_ids``.
    """
    stations, values, unknown = [], [], []
    for pipe, us, ds in zip(pipes, us_stations, ds_stations):
        for station, value in ((us, pipe.us_invert), (ds, pipe.ds_invert)):
            stations.append(station)
            unknown.append(_is_continuous(value))
            values.append(None if _is_continuous(value) else value)

    count = len(values)
    i = 0
    while i < count:
        if not unknown[i]:
            i += 1
            continue
        j = i
        while j < count and unknown[j]:
            j += 1
        before = i - 1 if i > 0 and values[i - 1] is not None else None
        after = j if j < count and values[j] is not None else None
        if before is not None and after is not None:
            span = stations[after] - stations[before]
            for k in range(i, j):
                t = (stations[k] - stations[before]) / span if span > 0 else 0.0
                values[k] = values[before] + (values[after] - values[before]) * t
        i = j

    resolved, unresolved = [], []
    for index, pipe in enumerate(pipes):
        us, ds = values[2 * index], values[2 * index + 1]
        if us == pipe.us_invert and ds == pipe.ds_invert:
            resolved.append(pipe)
            continue
        if us is None or ds is None:
            unresolved.append(pipe.id_label)
        resolved.append(replace(pipe, us_invert=us, ds_invert=ds))
    return resolved, unresolved
