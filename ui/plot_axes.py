# -*- coding: utf-8 -*-
"""Axis tick maths for the native profile chart (no Qt)."""

import math


def nice_step(span, target):
    if span <= 0 or not math.isfinite(span):
        return 1.0
    raw = span / max(target, 1)
    mag = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def ticks(lo, hi, target):
    """Return ``(tick_values, step)`` for roughly ``target`` ticks in [lo, hi]."""
    step = nice_step(hi - lo, target)
    value = math.ceil(lo / step - 1e-9) * step
    out = []
    while value <= hi + step * 1e-9 and len(out) < 200:
        out.append(0.0 if abs(value) < step * 1e-9 else value)
        value += step
    return out, step


def minor_step(major, px_per_unit, min_px=7.0):
    """Spacing of the light minor grid, or ``None`` when too dense to read."""
    if major <= 0 or px_per_unit <= 0:
        return None
    for divisor in (10, 5, 4, 2):
        if major / divisor * px_per_unit >= min_px:
            return major / divisor
    return None


def minor_ticks(lo, hi, major, minor):
    """Minor tick positions in [lo, hi] that do not coincide with a major tick."""
    if minor is None:
        return []
    out = []
    k = math.ceil(lo / minor - 1e-9)
    while len(out) < 2000:
        value = k * minor
        if value > hi + minor * 1e-9:
            break
        ratio = value / major
        if abs(ratio - round(ratio)) > 1e-6:
            out.append(value)
        k += 1
    return out


def tick_decimals(step):
    text = "{:.10f}".format(step).rstrip("0")
    return len(text.split(".")[1]) if "." in text else 0
