"""Easing math, preset storage, and keyframe editing operators."""

import json
import math
import os
import re

import bpy

from .config import ADDON_MODULE_KEY, PRESET_FILE, TLFC_COLORS, TLFC_UI_NUMBERS, _clamp01, _clamp_prop, _prop_default, _t
from .editor_area import (
    STAGGER_HANDLES, _constrain_handle, _normalize_elastic_ease_mode, _tag_redraw_dopesheet,
    animation_context, editor_settings,
)

_PRESET_CACHE = []
_PRESET_MTIME = -1.0
_PRESET_BROKEN = False


def bounce_direction(value):
    return value if value in {'EASE_IN', 'EASE_IN_OUT'} else 'EASE_OUT'


def _bounce_piece(t):
    if t < 1 / 2.75:
        return t, 0.0
    if t < 2 / 2.75:
        return t - 1.5 / 2.75, 0.75
    if t < 2.5 / 2.75:
        return t - 2.25 / 2.75, 0.9375
    return t - 2.625 / 2.75, 0.984375


def _bounce_out(t):
    time, base = _bounce_piece(t)
    return 7.5625 * time * time + base


def bounce_value(t, ease):
    if t <= 0 or t >= 1:
        return max(0.0, min(1.0, t))
    if ease == 'EASE_IN':
        return 1 - _bounce_out(1 - t)
    if ease == 'EASE_IN_OUT':
        if t < 0.5:
            return (1 - _bounce_out(1 - 2 * t)) / 2
        return (1 + _bounce_out(2 * t - 1)) / 2
    return _bounce_out(t)


def bounce_samples(count, ease):
    impacts = (1 / 2.75, 2 / 2.75, 2.5 / 2.75)
    if ease == 'EASE_IN':
        impacts = tuple(1 - t for t in impacts)
    elif ease == 'EASE_IN_OUT':
        impacts = tuple((1 - t) / 2 for t in impacts) + tuple((1 + t) / 2 for t in impacts)
    times = {i / (count - 1) for i in range(count)}
    for t in impacts:
        times.update((t - 0.00001, t, t + 0.00001))
    return [(t, bounce_value(t, ease)) for t in sorted(times)]


def _endpoint_slope(first, second):
    # Derivative of the quadratic through the endpoint and its two neighbors.
    # The first two secants are centered at distances dx/2 and dx + next_dx/2.
    dx, slope = first
    next_dx, next_slope = second
    return slope + dx * (slope - next_slope) / (dx + next_dx)


def bezier_endpoint_slope(points):
    """Limit of dy/dx, including flat or vertical degenerate end handles."""
    x0, y0 = points[0]
    x_term = next(((i, x - x0) for i, (x, _) in enumerate(points) if x != x0), None)
    y_term = next(((i, y - y0) for i, (_, y) in enumerate(points) if y != y0), None)
    if y_term is None or (x_term and y_term[0] > x_term[0]):
        return 0.0
    if x_term is None or y_term[0] < x_term[0]:
        return float('inf')
    return abs(y_term[1] / x_term[1])


def speed_points(points, endpoint_slopes=None):
    """Absolute slope in value/time, normalized to overlay under the value trace."""
    samples, secants = [], []
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        dx = x1 - x0
        if dx > 0:
            slope = (y1 - y0) / dx
            secants.append((dx, slope))
            samples.append(((x0 + x1) / 2, abs(slope)))
    if not samples:
        return []
    if endpoint_slopes is None:
        if len(secants) > 1:
            endpoint_slopes = (_endpoint_slope(secants[0], secants[1]),
                               _endpoint_slope(secants[-1], secants[-2]))
        else:
            endpoint_slopes = (secants[0][1], secants[0][1])
    start, end = map(abs, endpoint_slopes)
    # A vertical tangent has unbounded speed; cap it to the top of the overlay.
    peak = max(1e-8, *(y for _, y in samples), *(y for y in (start, end) if math.isfinite(y)))
    return [(points[0][0], min(1.0, start / peak)),
            *((x, y / peak) for x, y in samples),
            (points[-1][0], min(1.0, end / peak))]


def elastic_value(t, amplitude=1.0, period=0.3, ease_in=False):
    """Blender's elastic easing for a 0..1 segment whose value changes by 1."""
    if t <= 0.0:
        return 0.0
    if t >= 1.0:
        return 1.0
    per = max(0.001, float(period))
    amp = max(0.0, float(amplitude))
    time = t - 1.0 if ease_in else -t
    f = 1.0
    if amp < 1.0:
        # Blender's elastic_blend: scale the wave, fading to full size at the key.
        s = per / 4.0
        f = amp
        if abs(time) < s:
            l = abs(time) / s
            f = f * l + (1.0 - l)
        amp = 1.0
    else:
        s = per / (2.0 * math.pi) * math.asin(1.0 / amp)
    wave = f * amp * math.pow(2.0, 10.0 * time) * math.sin((time - s) * (2.0 * math.pi) / per)
    return -wave if ease_in else wave + 1.0


def _elastic_amp_handle_x(ease_mode):
    base_x = float(TLFC_UI_NUMBERS["elastic_handle_x"])
    return (1.0 - base_x) if ease_mode == 'EASE_IN' else base_x


def _elastic_per_handle_y(ease_mode):
    base_y = float(TLFC_UI_NUMBERS["elastic_handle_y"])
    return (1.0 - base_y) if ease_mode == 'EASE_IN' else base_y


def _apply_elastic_to_segment(k0, k1, amplitude, period, ease_mode='EASE_OUT'):
    """Apply elastic interpolation to the segment starting at k0."""
    df = k1.co[0] - k0.co[0]
    if abs(df) < 1e-8:
        return False
    k0.interpolation = 'ELASTIC'
    k0.easing = 'EASE_IN' if ease_mode == 'EASE_IN' else 'EASE_OUT'
    # Blender measures amplitude in value units and period in frames.
    k0.amplitude = amplitude * abs(k1.co[1] - k0.co[1])
    k0.period = period * df
    return True


def _bezier_point(t, p0, p1, p2, p3):
    u = 1.0 - t
    b0 = u * u * u
    b1 = 3.0 * u * u * t
    b2 = 3.0 * u * t * t
    b3 = t * t * t
    return (
        b0 * p0[0] + b1 * p1[0] + b2 * p2[0] + b3 * p3[0],
        b0 * p0[1] + b1 * p1[1] + b2 * p2[1] + b3 * p3[1],
    )


# ---------- Curve points: extra Bezier nodes between the two ends ----------
# A point is (px, py, lx, ly, rx, ry): its position, and its left/right handles relative to it.

def curve_points(state):
    try:
        raw = json.loads(state.tlfc_points or "[]")
        points = [tuple(float(v) for v in p[:6]) for p in raw if isinstance(p, list) and len(p) >= 6]
    except (ValueError, TypeError):
        return []
    return [p for p in points if all(math.isfinite(v) for v in p)]


def set_curve_points(state, points):
    state.tlfc_points = json.dumps([[round(v, 6) for v in p] for p in sorted(points)]) if points else ""


def curve_pieces(handles, points):
    """Cubic pieces [(A, A's out handle, B's in handle, B)] from (0, 0) to (1, 1), in editor space."""
    h1x, h1y, h2x, h2y = handles
    nodes = [((0.0, 0.0), None, (h1x, h1y))]
    nodes += [((px, py), (px + lx, py + ly), (px + rx, py + ry)) for px, py, lx, ly, rx, ry in points]
    nodes.append(((1.0, 1.0), (h2x, h2y), None))
    return [(a[0], a[2], b[1], b[0]) for a, b in zip(nodes, nodes[1:])]


def curve_samples(handles, points, count):
    """[(x, y, piece, t)] along the whole curve."""
    pieces = curve_pieces(handles, points)
    per = max(8, count // len(pieces))
    out = []
    for k, piece in enumerate(pieces):
        for i in range(per + (k == len(pieces) - 1)):
            t = i / per
            out.append((*_bezier_point(t, *piece), k, t))
    return out


def clamp_curve(handles, points):
    """Keep time moving forward: points in order inside (0, 1), handles inside their neighbors."""
    h1x, h1y, h2x, h2y = handles
    points = sorted(points)
    out, prev = [], 0.0
    for i, (px, py, lx, ly, rx, ry) in enumerate(points):
        nxt = points[i + 1][0] if i + 1 < len(points) else 1.0
        px = min(max(px, prev + 1e-3), max(prev + 1e-3, nxt - 1e-3))
        out.append((px, py, min(0.0, max(lx, prev - px)), ly, max(0.0, min(rx, nxt - px)), ry))
        prev = px
    first = out[0][0] if out else 1.0
    last = out[-1][0] if out else 0.0
    return (min(max(h1x, 0.0), first), h1y, max(min(h2x, 1.0), last), h2y), out


def add_curve_point(handles, points, piece, t):
    """Split piece at t (de Casteljau): the curve keeps its exact shape, with a new point there."""
    def lerp(a, b):
        return a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t

    a, out_a, in_b, b = curve_pieces(handles, points)[piece]
    ab, bc, cd = lerp(a, out_a), lerp(out_a, in_b), lerp(in_b, b)
    abc, bcd = lerp(ab, bc), lerp(bc, cd)
    p = lerp(abc, bcd)
    h1x, h1y, h2x, h2y = handles
    points = [list(q) for q in points]
    if piece == 0:
        h1x, h1y = ab
    else:
        q = points[piece - 1]
        q[4], q[5] = ab[0] - q[0], ab[1] - q[1]
    if piece == len(points):
        h2x, h2y = cd
    else:
        q = points[piece]
        q[2], q[3] = cd[0] - q[0], cd[1] - q[1]
    points.insert(piece, [p[0], p[1], abc[0] - p[0], abc[1] - p[1], bcd[0] - p[0], bcd[1] - p[1]])
    return (h1x, h1y, h2x, h2y), [tuple(q) for q in points]


def mirror_curve_points(handles, points):
    h1x, h1y, h2x, h2y = handles
    mirrored = [(1 - px, 1 - py, -rx, -ry, -lx, -ly) for px, py, lx, ly, rx, ry in reversed(points)]
    return (1 - h2x, 1 - h2y, 1 - h1x, 1 - h1y), mirrored


# Frames of the keys Apply put inside segments, kept on the Action so they are saved with the
# file and undone with the keys: re-applying replaces those keys instead of treating them as
# the user's own.
INSERTED_KEYS_PROP = "tlfc_inserted_keys"


def _inserted_key(fc):
    # shortcut: slots of one layered Action share F-curve paths; add the slot handle if that matters.
    return f"{fc.data_path}[{fc.array_index}]"


def _inserted_frames(fc):
    store = fc.id_data.get(INSERTED_KEYS_PROP) if fc.id_data else None
    return list(store.get(_inserted_key(fc), ())) if store else []


def _set_inserted_frames(fc, frames):
    action = fc.id_data
    if action is None or action.library:
        return
    store = action.get(INSERTED_KEYS_PROP)
    if store is None:
        action[INSERTED_KEYS_PROP] = {}
        store = action[INSERTED_KEYS_PROP]
    if frames:
        store[_inserted_key(fc)] = sorted(frames)
    elif _inserted_key(fc) in store:
        del store[_inserted_key(fc)]


def _is_inserted(frames, frame):
    # Keys store frames as 32-bit floats; compare with a tolerance, not exact values.
    return any(abs(frame - f) < 1e-3 for f in frames)


def _segment_keys(fc, all_keys):
    """The keys that bound segments: everything except unselected keys a previous Apply inserted."""
    frames = _inserted_frames(fc)
    if not frames:
        return all_keys
    return [k for k in all_keys if not _is_filler(frames, k)]


def _is_filler(frames, key):
    """A key a previous Apply inserted and the user hasn't adopted. Apply gives these FREE
    handles on both sides; a key the user made or retyped there since is theirs."""
    return (_is_inserted(frames, key.co.x)
            and key.handle_left_type == 'FREE' and key.handle_right_type == 'FREE')


def _selected_fcurves_with_selected_keys(context):
    with animation_context(context) as source:
        if source is None:
            return []
        # Unlike selected_editable_fcurves, this includes deselected channels.
        curves = getattr(source, 'editable_fcurves', None)
        if curves is None:
            curves = getattr(source, 'visible_fcurves', ())
        selected = []
        for curve in curves:
            if curve.lock or (curve.group and curve.group.lock):
                continue
            keys = list(curve.keyframe_points)
            chosen = [key for key in keys if key.select_control_point
                      or key.select_left_handle or key.select_right_handle]
            if chosen:
                selected.append((curve, chosen, keys))
        return selected


def _focused_curve_item(context, selected_items):
    keyed_items = [item for item in selected_items if item[1]]
    if not keyed_items:
        return None
    with animation_context(context) as source:
        active_fc = getattr(source, "active_editable_fcurve", None)
    if active_fc is not None:
        for item in keyed_items:
            if item[0] == active_fc:
                return item
    return keyed_items[0]


def _selected_segment_pairs(all_keys, selected_keys):
    """Return target segments for one F-curve using grouped key selection."""
    key_sorted = sorted(all_keys, key=lambda kp: kp.co[0])
    selected_ids = {id(kp) for kp in selected_keys}
    selected_indices = [i for i, kp in enumerate(key_sorted) if id(kp) in selected_ids]

    group_start = 0
    while group_start < len(selected_indices):
        group_end = group_start
        while (
            group_end + 1 < len(selected_indices)
            and selected_indices[group_end + 1] == selected_indices[group_end] + 1
        ):
            group_end += 1

        first = selected_indices[group_start]
        last = selected_indices[group_end]
        if first == last:
            segment_indices = (first,) if first + 1 < len(key_sorted) else ()
        else:
            segment_indices = range(first, last)

        for i in segment_indices:
            k0, k1 = key_sorted[i], key_sorted[i + 1]
            if k1.co[0] > k0.co[0]:
                yield k0, k1

        group_start = group_end + 1


def _selected_segment_info(context, selected_items):
    item = _focused_curve_item(context, selected_items)
    if item is None:
        return None

    fc, selected_keys, all_keys = item
    pairs = list(_selected_segment_pairs(_segment_keys(fc, all_keys), selected_keys))
    if not pairs:
        return None

    frame_now = context.scene.frame_current

    def distance_to_segment(pair):
        f0, f1 = pair[0].co[0], pair[1].co[0]
        if f0 <= frame_now <= f1:
            return (0.0, abs((f0 + f1) * 0.5 - frame_now))
        return (min(abs(frame_now - f0), abs(frame_now - f1)), 0.0)

    k0, k1 = min(pairs, key=distance_to_segment)
    f0, v0 = k0.co[0], k0.co[1]
    f1, v1 = k1.co[0], k1.co[1]
    df = f1 - f0
    dv = v1 - v0
    if abs(df) < 1e-8:
        return None
    if abs(dv) < 1e-8:
        dv = 1.0

    def to_norm(pt):
        return ((pt[0] - f0) / df, (pt[1] - v0) / dv)

    return {
        "fc": fc,
        "k0": k0,
        "k1": k1,
        "f0": f0,
        "v0": v0,
        "df": df,
        "dv": dv,
        "c1": to_norm(k0.handle_right),
        "c2": to_norm(k1.handle_left),
        # Keys an earlier Apply inserted read back as the curve's points.
        "points": [(*to_norm(k.co), *(a - b for a, b in zip(to_norm(k.handle_left), to_norm(k.co))),
                    *(a - b for a, b in zip(to_norm(k.handle_right), to_norm(k.co))))
                   for k in sorted(all_keys, key=lambda k: k.co[0]) if f0 + 1e-4 < k.co[0] < f1 - 1e-4],
    }


def _iter_selected_segments(context):
    for fc, selected_keys, all_keys in _selected_fcurves_with_selected_keys(context):
        for k0, k1 in _selected_segment_pairs(_segment_keys(fc, all_keys), selected_keys):
            yield fc, k0, k1


def selected_segment_refs(context):
    """(fcurve, first frame, last frame) per selected segment.

    Keyframe objects go stale when keys are added or fc.update() reallocates the key
    array; the frames of a segment's two end keys stay fixed while its curve is edited.
    """
    return [(fc, k0.co.x, k1.co.x) for fc, k0, k1 in _iter_selected_segments(context)]


def _apply_editor_curve_to_segment(k0, k1, h1x, h1y, h2x, h2y, handles='BOTH'):
    f0, v0 = k0.co[0], k0.co[1]
    f1, v1 = k1.co[0], k1.co[1]
    df = f1 - f0
    dv = v1 - v0
    if abs(df) < 1e-8:
        return False

    k0.interpolation = 'BEZIER'
    if handles != 'SECOND':
        h1x, h1y = _constrain_handle("h1", h1x, h1y)
        k0.handle_right_type = 'FREE'
        k0.handle_right = (f0 + h1x * df, v0 + h1y * dv)
    if handles != 'FIRST':
        h2x, h2y = _constrain_handle("h2", h2x, h2y)
        k1.handle_left_type = 'FREE'
        k1.handle_left = (f0 + h2x * df, v0 + h2y * dv)
    return True


def _key_index(points, frame):
    """Index of the first key at or after frame; keys are kept sorted by frame."""
    lo, hi = 0, len(points)
    while lo < hi:
        mid = (lo + hi) // 2
        if points[mid].co.x < frame - 1e-4:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _key_at(fc, frame):
    points = fc.keyframe_points
    i = _key_index(points, frame)
    return points[i] if i < len(points) and abs(points[i].co.x - frame) < 1e-4 else None


def _remove_inserted_between(fc, f0, f1):
    frames = _inserted_frames(fc)
    if not frames:
        return
    points = fc.keyframe_points
    start = _key_index(points, f0 + 2e-4)
    end = _key_index(points, f1 - 2e-4)
    doomed = [i for i in range(start, end) if _is_filler(frames, points[i])]
    for i in reversed(doomed):  # Removing reallocates keys; go from the end, re-fetching.
        points.remove(points[i])
    # Anything recorded inside the span is gone now or was stale; forget it either way.
    kept = [f for f in frames if not f0 + 2e-4 < f < f1 - 2e-4]
    if len(kept) != len(frames):
        _set_inserted_frames(fc, kept)


def _apply_points_to_segment(fc, f0, f1, handles, points):
    """Insert one key per curve point inside the segment and shape every piece."""
    k0, k1 = _key_at(fc, f0), _key_at(fc, f1)
    v0, df, dv = k0.co.y, f1 - f0, k1.co.y - k0.co.y
    # Blender merges keys closer than 0.01 frames, so skip points that would land on a key.
    kept, last = [], f0
    for point in clamp_curve(handles, points)[1]:
        frame = f0 + point[0] * df
        if frame - last >= 0.02 and f1 - frame >= 0.02:
            kept.append(point)
            last = frame
    handles, points = clamp_curve(handles, kept)
    frames = [f0 + px * df for px, *_ in points]
    for frame, (_px, py, *_rest) in zip(frames, points):
        key = fc.keyframe_points.insert(frame, v0 + py * dv, options={'FAST'})
        key.select_control_point = key.select_left_handle = key.select_right_handle = False
    _set_inserted_frames(fc, _inserted_frames(fc) + frames)
    fc.update()  # Inserting reallocates keys; fetch them again by frame.
    keys = [_key_at(fc, f) for f in [f0, *frames, f1]]
    for (_a, out_a, in_b, _b), ka, kb in zip(curve_pieces(handles, points), keys, keys[1:]):
        ka.interpolation = 'BEZIER'
        ka.handle_right_type = kb.handle_left_type = 'FREE'
        ka.handle_right = (f0 + out_a[0] * df, v0 + out_a[1] * dv)
        kb.handle_left = (f0 + in_b[0] * df, v0 + in_b[1] * dv)
    return True


def apply_editor_curve(wm, segments, handles='BOTH'):
    """Apply the editor curve to (fcurve, start, end) segments; start and end are keys or
    their frames. Return (pairs, curve count)."""
    mode = wm.tlfc_sidebar_mode
    points = curve_points(wm) if mode not in {'ELASTIC', 'BOUNCE'} else []
    spans = [(fc, getattr(a, "co", (a,))[0], getattr(b, "co", (b,))[0]) for fc, a, b in segments]
    pairs, curves = 0, {}
    for fc, f0, f1 in spans:
        if handles == 'BOTH':
            # Keys an earlier Apply put here are replaced, so tweaking and re-applying never piles them up.
            _remove_inserted_between(fc, f0, f1)
        k0, k1 = _key_at(fc, f0), _key_at(fc, f1)
        if k0 is None or k1 is None or f1 - f0 < 1e-8:
            continue
        if handles != 'BOTH':
            # One handle shapes only the piece next to it, up to any key Apply inserted.
            keys = fc.keyframe_points
            if handles == 'FIRST':
                k1 = keys[_key_index(keys, f0 + 2e-4)]
            else:
                k0 = keys[_key_index(keys, f1) - 1]
        if mode == 'ELASTIC':
            applied = _apply_elastic_to_segment(k0, k1, wm.tlfc_elastic_amplitude, wm.tlfc_elastic_period,
                                                wm.tlfc_elastic_ease_mode)
        elif mode == 'BOUNCE':
            k0.interpolation = 'BOUNCE'
            k0.easing = wm.tlfc_bounce_ease_mode
            applied = True
        elif points and handles == 'BOTH':
            applied = _apply_points_to_segment(fc, f0, f1, (wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y), points)
        else:
            applied = _apply_editor_curve_to_segment(k0, k1, wm.tlfc_h1x, wm.tlfc_h1y,
                                                     wm.tlfc_h2x, wm.tlfc_h2y, handles)
        if applied:
            pairs += 1
            curves[id(fc)] = fc
    for fc in curves.values():
        fc.update()
    return pairs, len(curves)


def _auto_apply(context, wm):
    if wm.tlfc_auto_apply and wm.tlfc_sidebar_mode != 'STAGGER':
        apply_editor_curve(wm, list(_iter_selected_segments(context)))


# Cubic-bezier stand-ins (from easings.net) for Blender's easing types: (ease in, ease in-out).
# shortcut: BACK assumes Blender's default back of 1.70158; other values read as that shape.
_EASING_BEZIER = {
    'SINE': ((0.12, 0.0, 0.39, 0.0), (0.37, 0.0, 0.63, 1.0)),
    'QUAD': ((0.11, 0.0, 0.5, 0.0), (0.45, 0.0, 0.55, 1.0)),
    'CUBIC': ((0.32, 0.0, 0.67, 0.0), (0.65, 0.0, 0.35, 1.0)),
    'QUART': ((0.5, 0.0, 0.75, 0.0), (0.76, 0.0, 0.24, 1.0)),
    'QUINT': ((0.64, 0.0, 0.78, 0.0), (0.83, 0.0, 0.17, 1.0)),
    'EXPO': ((0.7, 0.0, 0.84, 0.0), (0.87, 0.0, 0.13, 1.0)),
    'CIRC': ((0.55, 0.0, 1.0, 0.45), (0.85, 0.0, 0.15, 1.0)),
    'BACK': ((0.36, 0.0, 0.66, -0.56), (0.68, -0.6, 0.32, 1.6)),
}


def easing_bezier(interpolation, easing):
    """Bezier handles (h1x, h1y, h2x, h2y) that approximate a Blender easing type."""
    ease_in, in_out = _EASING_BEZIER[interpolation]
    if easing == 'AUTO':
        # Blender's AUTO is ease in, except BACK which eases out.
        easing = 'EASE_OUT' if interpolation == 'BACK' else 'EASE_IN'
    if easing == 'EASE_IN_OUT':
        return in_out
    if easing == 'EASE_OUT':
        x1, y1, x2, y2 = ease_in
        return 1.0 - x2, 1.0 - y2, 1.0 - x1, 1.0 - y1
    return ease_in


def _bezier_preset(name, handles):
    return dict(name=name, type="BEZIER", **dict(zip(("h1x", "h1y", "h2x", "h2y"), handles)))


STARTER_PRESETS = [
    _bezier_preset("In", easing_bezier('CUBIC', 'EASE_IN')),
    _bezier_preset("Out", easing_bezier('CUBIC', 'EASE_OUT')),
    _bezier_preset("In Out", easing_bezier('CUBIC', 'EASE_IN_OUT')),
    _bezier_preset("Strong", easing_bezier('QUINT', 'EASE_OUT')),
    _bezier_preset("Expo", easing_bezier('EXPO', 'EASE_IN_OUT')),
    _bezier_preset("Back", easing_bezier('BACK', 'EASE_OUT')),
    {"name": "Elastic", "type": "ELASTIC", "amplitude": 1.0, "period": 0.3, "ease_mode": "EASE_OUT"},
    {"name": "Bounce", "type": "BOUNCE", "ease_mode": "EASE_OUT"},
]


def _preset_path():
    return os.path.join(bpy.utils.extension_path_user(ADDON_MODULE_KEY, create=True), PRESET_FILE)


def _parse_preset(p):
    preset = {
        "name": str(p.get("name", "Preset")),
        "type": p.get("type") if p.get("type") in {"ELASTIC", "BOUNCE"} else "BEZIER",
    }
    color = p.get("color")
    if isinstance(color, (list, tuple)) and len(color) >= 3:
        preset["color"] = [_clamp01(float(c)) for c in color[:3]]
    if preset["type"] == "ELASTIC":
        preset["amplitude"] = float(p.get("amplitude", _prop_default("tlfc_elastic_amplitude")))
        preset["period"] = float(p.get("period", _prop_default("tlfc_elastic_period")))
        preset["ease_mode"] = _normalize_elastic_ease_mode(p.get("ease_mode", _prop_default("tlfc_elastic_ease_mode")))
    elif preset["type"] == "BOUNCE":
        preset["ease_mode"] = bounce_direction(p.get("ease_mode"))
    else:
        for name in ("h1x", "h1y", "h2x", "h2y"):
            preset[name] = float(p.get(name, _prop_default(f"tlfc_{name}")))
        if p.get("points"):
            points = [[float(v) for v in q] for q in p["points"]]
            if not all(len(q) == 6 and all(math.isfinite(v) for v in q) for q in points):
                raise ValueError("points must be six finite numbers each")
            preset["points"] = points
    # JSON allows NaN and 1e999; either would end up in keyframes and break the animation.
    if not all(math.isfinite(v) for v in preset.values() if isinstance(v, float)):
        raise ValueError("numbers must be finite")
    return preset


def _write_presets(path, presets):
    # Write a sibling file first so a crash never leaves a half-written preset file.
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(presets, f, indent=2)
    os.replace(tmp, path)


def _load_presets(force=False):
    global _PRESET_CACHE, _PRESET_MTIME, _PRESET_BROKEN
    path = _preset_path()
    try:
        if not os.path.exists(path):
            _write_presets(path, STARTER_PRESETS)
        mtime = os.path.getmtime(path)
    except OSError:
        _PRESET_CACHE, _PRESET_MTIME, _PRESET_BROKEN = [], -1.0, False
        return []

    if not force and mtime == _PRESET_MTIME:
        return _PRESET_CACHE
    _PRESET_MTIME = mtime

    presets, broken = [], False
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError("the file must hold a JSON list")
    except (OSError, ValueError) as error:
        print(f"[Bezier Curve Editor] Preset file not loaded: {error}")
        data, broken = [], True
    for p in data:
        try:
            presets.append(_parse_preset(p))
        except (AttributeError, TypeError, ValueError) as error:
            print(f"[Bezier Curve Editor] Skipped preset {p!r}: {error}")
            broken = True
    # A file with errors is shown but never rewritten, so a typo can't erase other presets.
    _PRESET_CACHE, _PRESET_BROKEN = presets, broken
    return presets


def _save_presets(presets):
    if _PRESET_BROKEN:
        return False
    try:
        _write_presets(_preset_path(), presets)
    except OSError:
        return False
    _load_presets(force=True)
    return True


def _add_current_preset(wm):
    presets = list(_load_presets())
    _mode_val = getattr(wm, 'tlfc_sidebar_mode', _prop_default("tlfc_sidebar_mode"))
    preset = {
        "name": "Curve",
        "type": _mode_val,
    }
    if _mode_val == 'ELASTIC':
        preset["amplitude"] = float(getattr(wm, 'tlfc_elastic_amplitude', _prop_default("tlfc_elastic_amplitude")))
        preset["period"] = float(getattr(wm, 'tlfc_elastic_period', _prop_default("tlfc_elastic_period")))
        preset["ease_mode"] = _normalize_elastic_ease_mode(getattr(wm, 'tlfc_elastic_ease_mode', _prop_default("tlfc_elastic_ease_mode")))
    elif _mode_val == "BOUNCE":
        preset["ease_mode"] = wm.tlfc_bounce_ease_mode
    else:
        preset["h1x"] = float(wm.tlfc_h1x)
        preset["h1y"] = float(wm.tlfc_h1y)
        preset["h2x"] = float(wm.tlfc_h2x)
        preset["h2y"] = float(wm.tlfc_h2y)
        if curve_points(wm):
            preset["points"] = [list(p) for p in curve_points(wm)]
    presets.append(preset)
    return _save_presets(presets)


def _apply_preset_index(wm, idx):
    presets = _load_presets()
    if idx < 0 or idx >= len(presets):
        return False
    p = presets[idx]

    preset_type = p.get("type", _prop_default("tlfc_sidebar_mode"))
    if wm.tlfc_sidebar_mode == 'STAGGER' and preset_type == 'BEZIER':
        # An ease preset spaces the stagger: the item order is its time, the spread its value.
        h1x, h1y = p.get("h1x", _prop_default("tlfc_h1x")), p.get("h1y", _prop_default("tlfc_h1y"))
        h2x, h2y = p.get("h2x", _prop_default("tlfc_h2x")), p.get("h2y", _prop_default("tlfc_h2y"))
        wm.tlfc_stagger_h1x, wm.tlfc_stagger_h1y = h1y, 1.0 - _clamp01(h1x)
        wm.tlfc_stagger_h2x, wm.tlfc_stagger_h2y = h2y, 1.0 - _clamp01(h2x)
        return True

    # Switch to appropriate mode
    wm.tlfc_sidebar_mode = preset_type

    if preset_type == "ELASTIC":
        wm.tlfc_elastic_amplitude = p.get("amplitude", _prop_default("tlfc_elastic_amplitude"))
        wm.tlfc_elastic_period = p.get("period", _prop_default("tlfc_elastic_period"))
        wm.tlfc_elastic_ease_mode = _normalize_elastic_ease_mode(p.get("ease_mode", _prop_default("tlfc_elastic_ease_mode")))
    elif preset_type == "BOUNCE":
        wm.tlfc_bounce_ease_mode = bounce_direction(p.get("ease_mode"))
    else:
        wm.tlfc_h1x = p.get("h1x", _prop_default("tlfc_h1x"))
        wm.tlfc_h1y = p.get("h1y", _prop_default("tlfc_h1y"))
        wm.tlfc_h2x = p.get("h2x", _prop_default("tlfc_h2x"))
        wm.tlfc_h2y = p.get("h2y", _prop_default("tlfc_h2y"))
        set_curve_points(wm, [tuple(q) for q in p.get("points", ())])
    return True


def _delete_preset_index(idx):
    presets = list(_load_presets())
    if idx < 0 or idx >= len(presets):
        return False
    presets.pop(idx)
    return _save_presets(presets)


class TLFC_OT_apply_curve(bpy.types.Operator):
    bl_idname = "tlfc.apply_curve"
    bl_label = "Apply Curve"
    bl_description = ("Apply the current editor curve to selected keyframe segments.\n"
                      "Alt: first handle only. Ctrl: second handle only")
    bl_options = {'REGISTER', 'UNDO'}

    handles: bpy.props.EnumProperty(
        items=[('BOTH', 'Both', ''), ('FIRST', 'First Handle', ''), ('SECOND', 'Second Handle', '')],
        options={'HIDDEN', 'SKIP_SAVE'},
    ) # type: ignore

    def execute(self, context):
        wm = editor_settings(context)
        pairs, curves = apply_editor_curve(wm, list(_iter_selected_segments(context)), self.handles)
        if pairs == 0:
            self.report({'WARNING'}, _t("No selected keyframe pairs found to apply"))
            return {'CANCELLED'}
        if wm.tlfc_sidebar_mode == 'ELASTIC':
            message = _t("Baked elastic curve to {pairs} segment(s) on {curves} F-curve(s)")
        else:
            message = _t("Applied curve to {pairs} segment(s) on {curves} F-curve(s)")
        self.report({'INFO'}, message.format(pairs=pairs, curves=curves))
        return {'FINISHED'}


class TLFC_OT_set_interpolation(bpy.types.Operator):
    bl_idname = "tlfc.set_interpolation"
    bl_label = "Set Interpolation"
    bl_description = "Set interpolation mode for selected keyframes"
    bl_options = {'REGISTER', 'UNDO'}
    mode: bpy.props.EnumProperty(
        items=[
            ('LINEAR', 'Linear', ''),
            ('CONSTANT', 'Constant', ''),
        ]
    ) # type: ignore

    def execute(self, context):
        changed = 0
        for fc, sel_keys, _all_keys in _selected_fcurves_with_selected_keys(context):
            for kp in sel_keys:
                kp.interpolation = self.mode
                changed += 1
            fc.update()
        if changed == 0:
            self.report({'WARNING'}, _t("No selected keyframes"))
            return {'CANCELLED'}
        self.report({'INFO'}, _t("Set {count} keyframe(s) to {mode}").format(count=changed, mode=self.mode.title()))
        return {'FINISHED'}


class TLFC_OT_mirror_curve(bpy.types.Operator):
    bl_idname = "tlfc.mirror_curve"
    bl_label = "Mirror Handle"
    bl_description = "Mirror Bezier handles or reverse the easing direction"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        wm = editor_settings(context)
        if wm.tlfc_sidebar_mode == 'ELASTIC':
            wm.tlfc_elastic_ease_mode = 'EASE_OUT' if wm.tlfc_elastic_ease_mode == 'EASE_IN' else 'EASE_IN'
        elif wm.tlfc_sidebar_mode == 'BOUNCE':
            # Ease In-Out is its own mirror image.
            flip = {'EASE_IN': 'EASE_OUT', 'EASE_OUT': 'EASE_IN'}
            wm.tlfc_bounce_ease_mode = flip.get(wm.tlfc_bounce_ease_mode, wm.tlfc_bounce_ease_mode)
        elif wm.tlfc_sidebar_mode == 'STAGGER':
            h1x, h1y, h2x, h2y = stagger_handles(wm)
            wm.tlfc_stagger_h1x, wm.tlfc_stagger_h1y = 1.0 - h2x, 1.0 - h2y
            wm.tlfc_stagger_h2x, wm.tlfc_stagger_h2y = 1.0 - h1x, 1.0 - h1y
        else:
            handles, points = mirror_curve_points((wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y),
                                                  curve_points(wm))
            (wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y), points = clamp_curve(handles, points)
            set_curve_points(wm, points)
        _auto_apply(context, wm)
        return {'FINISHED'}

class TLFC_OT_reset_curve(bpy.types.Operator):
    bl_idname = "tlfc.reset_curve"
    bl_label = "Reset Curve"
    bl_description = "Reset the current curve to default values"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        wm = editor_settings(context)
        names = {'ELASTIC': ("tlfc_elastic_amplitude", "tlfc_elastic_period"),
                 'BOUNCE': ("tlfc_bounce_ease_mode",), 'STAGGER': STAGGER_HANDLES}.get(
            wm.tlfc_sidebar_mode, ("tlfc_h1x", "tlfc_h1y", "tlfc_h2x", "tlfc_h2y", "tlfc_points"))
        for name in names:
            wm.property_unset(name)
        _auto_apply(context, wm)
        return {'FINISHED'}


class TLFC_OT_read_curve(bpy.types.Operator):
    bl_idname = "tlfc.read_curve"
    bl_label = "Read Curve from Keyframe"
    bl_description = "Read curve settings from the selected keyframe segment"

    def execute(self, context):
        seg = _selected_segment_info(context, _selected_fcurves_with_selected_keys(context))
        if seg is None:
            self.report({'WARNING'}, _t("Need a selected key with a next keyframe"))
            return {'CANCELLED'}
        wm = editor_settings(context)
        set_curve_points(wm, [])
        k0, k1 = seg["k0"], seg["k1"]
        interp = k0.interpolation
        if interp == 'BOUNCE':
            wm.tlfc_sidebar_mode = 'BOUNCE'
            wm.tlfc_bounce_ease_mode = bounce_direction(k0.easing)
            return {'FINISHED'}
        if interp == 'ELASTIC':
            wm.tlfc_sidebar_mode = 'ELASTIC'
            dv = abs(k1.co[1] - k0.co[1])
            # Undo the value/frame scaling done by _apply_elastic_to_segment.
            wm.tlfc_elastic_amplitude = _clamp_prop("tlfc_elastic_amplitude", k0.amplitude / dv if dv > 1e-8 else k0.amplitude)
            wm.tlfc_elastic_period = _clamp_prop("tlfc_elastic_period", k0.period / seg["df"])
            wm.tlfc_elastic_ease_mode = 'EASE_IN' if k0.easing == 'EASE_IN' else 'EASE_OUT'
            self.report({'INFO'}, _t("Elastic curve loaded from selected key segment"))
            return {'FINISHED'}

        wm.tlfc_sidebar_mode = 'BEZIER'
        if interp == 'LINEAR':
            handles = (1 / 3, 1 / 3, 2 / 3, 2 / 3)
            message = "Linear curve loaded from selected key segment"
        elif interp == 'CONSTANT':
            handles = (1 / 3, 0.0, 2 / 3, 0.0)
            message = "Constant curve loaded from selected key segment"
        elif interp in _EASING_BEZIER:
            handles = easing_bezier(interp, k0.easing)
            message = "Bezier curve loaded from selected key segment"
        else:
            # Blender stores computed AUTO/VECTOR handle positions too, so they are the real shape.
            handles = (*seg["c1"], *seg["c2"])
            set_curve_points(wm, seg["points"])
            message = "Bezier curve loaded from selected key segment"
        wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y = handles
        self.report({'INFO'}, _t(message))
        return {'FINISHED'}


class TLFC_OT_save_preset(bpy.types.Operator):
    bl_idname = "tlfc.save_preset"
    bl_label = "Save Preset"
    bl_description = "Save the current curve as a preset"

    def execute(self, context):
        ok = _add_current_preset(editor_settings(context))
        if not ok:
            self.report({'WARNING'}, _t("Failed to save preset file"))
            return {'CANCELLED'}
        self.report({'INFO'}, _t("Preset saved"))
        return {'FINISHED'}


class TLFC_OT_edit_preset_at_index(bpy.types.Operator):
    bl_idname = "tlfc.edit_preset_at_index"
    bl_label = "Edit Preset"
    bl_description = "Rename a preset and change its tile background color"

    idx: bpy.props.IntProperty(default=-1, options={'HIDDEN'})
    preset_name: bpy.props.StringProperty(name="Name", default="Preset")
    preset_use_color: bpy.props.BoolProperty(name="Use Color", default=True)
    preset_color: bpy.props.FloatVectorProperty(
        name="Background Color",
        size=3,
        min=0.0,
        max=1.0,
        subtype='COLOR',
        default=(0.25, 0.35, 0.55),
    )

    def invoke(self, context, event):
        presets = list(_load_presets())
        if self.idx < 0 or self.idx >= len(presets):
            self.report({'WARNING'}, _t("Invalid preset index"))
            return {'CANCELLED'}

        p = presets[self.idx]
        self.preset_name = str(p.get("name", "Preset"))
        col = p.get("color")
        # _parse_preset already validated and clamped the color.
        self.preset_use_color = col is not None
        self.preset_color = col or TLFC_COLORS["preset_tile_bg"][:3]

        return context.window_manager.invoke_props_dialog(self, width=340)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "preset_name")
        color_row = layout.row(align=True)
        color_row.prop(self, "preset_use_color", text="")
        color_input = color_row.row(align=True)
        color_input.enabled = bool(self.preset_use_color)
        color_input.prop(self, "preset_color")
        layout.separator()
        layout.label(text=_t("Tip: Shift+Click a preset tile to delete it."))

    def execute(self, context):
        presets = list(_load_presets())
        if self.idx < 0 or self.idx >= len(presets):
            self.report({'WARNING'}, _t("Invalid preset index"))
            return {'CANCELLED'}

        name = str(self.preset_name).strip()
        if not name:
            name = "Preset"
        p = dict(presets[self.idx])
        p["name"] = name
        if self.preset_use_color:
            p["color"] = list(self.preset_color)
        else:
            p.pop("color", None)
        presets[self.idx] = p
        if not _save_presets(presets):
            self.report({'WARNING'}, _t("Failed to save preset file"))
            return {'CANCELLED'}

        _tag_redraw_dopesheet()
        self.report({'INFO'}, _t("Preset updated"))
        return {'FINISHED'}


class TLFC_OT_open_preset_file(bpy.types.Operator):
    bl_idname = "tlfc.open_preset_file"
    bl_label = "Open Preset File"
    bl_description = "Open the preset file location on disk"

    def execute(self, context):
        path = _preset_path()
        _load_presets()  # Creates the starter file on first use.

        try:
            bpy.ops.wm.path_open(filepath=path)
            self.report({'INFO'}, _t("Opened preset file"))
            return {'FINISHED'}
        except Exception:
            self.report({'WARNING'}, _t("Preset file: {path}").format(path=path))
            return {'CANCELLED'}


class TLFC_OT_use_preset(bpy.types.Operator):
    bl_idname = 'tlfc.use_preset'
    bl_label = 'Use Curve Preset'
    bl_options = {'INTERNAL', 'UNDO'}

    idx: bpy.props.IntProperty(min=0)
    delete: bpy.props.BoolProperty(default=False)

    def invoke(self, context, event):
        presets = _load_presets()
        if not self.delete or self.idx >= len(presets):
            return self.execute(context)
        # The preset file is outside Blender's undo, so a deletion can't be taken back.
        return context.window_manager.invoke_confirm(
            self, event, title=_t("Delete Preset"), confirm_text=_t("Delete"), icon='WARNING',
            message=_t('Delete the preset "{name}"? This cannot be undone.').format(name=presets[self.idx]["name"]),
        )

    def execute(self, context):
        if self.delete:
            return {'FINISHED'} if _delete_preset_index(self.idx) else {'CANCELLED'}
        state = editor_settings(context)
        if not _apply_preset_index(state, self.idx):
            return {'CANCELLED'}
        _auto_apply(context, state)
        return {'FINISHED'}


_BONE_PATH = re.compile(r'pose\.bones\["(.+?)"\]')


def _cubic(t, a, b, c, d):
    mt = 1.0 - t
    return mt * mt * mt * a + 3.0 * mt * mt * t * b + 3.0 * mt * t * t * c + t * t * t * d


def stagger_handles(state):
    return tuple(getattr(state, name) for name in STAGGER_HANDLES)


def stagger_share(order, handles):
    """Share of the spread (0..1) for an item at order 0 (first) .. 1 (last) on the stagger curve.

    The curve runs from (0, 1) for the first item to (1, 0) for the last one."""
    h1x, h1y, h2x, h2y = handles
    lo, hi = 0.0, 1.0
    for _ in range(40):  # Bisect on height; the curve falls from 1 to 0.
        mid = (lo + hi) * 0.5
        if _cubic(mid, 1.0, h1y, h2y, 0.0) > 1.0 - order:
            lo = mid
        else:
            hi = mid
    return _cubic((lo + hi) * 0.5, 0.0, h1x, h2x, 1.0)


def stagger_groups(context):
    """Selected keys per object or bone, in channel list order: [(curves, first frame, last frame)]."""
    groups = {}
    for fc, _chosen, keys in _selected_fcurves_with_selected_keys(context):
        bone = _BONE_PATH.match(fc.data_path)
        # shortcut: objects sharing one action stagger as one; split by action slot if that matters.
        owner = (fc.id_data.as_pointer(), bone and bone.group(1))
        frames = [key.co.x for key in keys if key.select_control_point]
        if frames:
            curves, lo, hi = groups.get(owner, ([], math.inf, -math.inf))
            curves.append(fc)
            groups[owner] = curves, min(lo, *frames), max(hi, *frames)
    return list(groups.values())


def stagger_plan(groups, state):
    """(spread in frames, whole-frame offset per group) for the editor's stagger settings."""
    if state.tlfc_stagger_range == 'FRAMES':
        spread = state.tlfc_stagger_frames
    else:
        spread = max((last - first for _curves, first, last in groups), default=0.0)
    last = state.tlfc_stagger_align == 'LAST'
    anchor = groups[0][2 if last else 1] if groups else 0.0
    handles, count = stagger_handles(state), max(1, len(groups) - 1)
    offsets = [round(anchor + spread * stagger_share(i / count, handles)) - (end if last else start)
               for i, (_curves, start, end) in enumerate(groups)]
    return spread, offsets


def _moving_keys(fc):
    """Per key: does it move? Selected keys do, and so do keys Apply inserted between two of them."""
    points = fc.keyframe_points
    inserted = _inserted_frames(fc)
    selected = [k.select_control_point for k in points]
    filler = [not sel and _is_filler(inserted, k) for sel, k in zip(selected, points)]
    moving = list(selected)
    for i in range(len(points)):
        if filler[i]:
            a, b = i - 1, i + 1
            while a >= 0 and filler[a]:
                a -= 1
            while b < len(points) and filler[b]:
                b += 1
            moving[i] = a >= 0 and b < len(points) and selected[a] and selected[b]
    return moving


def _move_selected_keys(fc, offset):
    points = fc.keyframe_points
    moving = _moving_keys(fc)
    targets = [key.co.x + offset for key, move in zip(points, moving) if move]
    # Like Blender's own move (G), a moved key replaces a key already on its new frame;
    # otherwise fc.update() merges the two and keeps the old one.
    covered = [i for i, (key, move) in enumerate(zip(points, moving))
               if not move and any(abs(key.co.x - frame) < 0.01 for frame in targets)]
    for i in reversed(covered):  # Removing reallocates keys; go from the end, re-fetching.
        points.remove(points[i])
    inserted = _inserted_frames(fc)
    carried = []
    for key, move in zip(points, _moving_keys(fc)):
        if move:
            if _is_inserted(inserted, key.co.x):
                carried.append(key.co.x)
            key.co.x += offset
            key.handle_left.x += offset
            key.handle_right.x += offset
    if carried:  # The record follows the keys it describes.
        _set_inserted_frames(fc, [f for f in inserted if not _is_inserted(carried, f)]
                             + [f + offset for f in carried])
    fc.update()  # Re-sorts keys; key objects fetched above are stale after this.
    return len(targets)


class TLFC_OT_stagger_keys(bpy.types.Operator):
    bl_idname = "tlfc.stagger_keys"
    bl_label = "Stagger Keys"
    bl_description = ("Move the selected keys of each object or bone along the stagger curve, "
                      "in channel list order")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        state = editor_settings(context)
        groups = stagger_groups(context)
        if len(groups) < 2:
            self.report({'WARNING'}, _t("Select keys on at least two objects or bones to stagger"))
            return {'CANCELLED'}
        spread, offsets = stagger_plan(groups, state)
        if not spread and state.tlfc_stagger_range == 'SELECTION':
            self.report({'WARNING'}, _t("The selected keys have no length; use Frames to set the spread"))
            return {'CANCELLED'}
        moved = sum(_move_selected_keys(fc, offset)
                    for (curves, _first, _last), offset in zip(groups, offsets) if offset
                    for fc in curves)
        _tag_redraw_dopesheet()
        self.report({'INFO'}, _t("Staggered {count} key(s) across {groups} objects or bones")
                    .format(count=moved, groups=len(groups)))
        return {'FINISHED'}


class TLFC_OT_stagger_frames(bpy.types.Operator):
    bl_idname = "tlfc.stagger_frames"
    bl_label = "Stagger Frames"
    bl_description = "Type the number of frames between the first and the last item"
    bl_options = {'INTERNAL'}

    frames: bpy.props.FloatProperty(name="Frames", min=0.0, soft_max=500.0, step=100) # type: ignore

    def invoke(self, context, event):
        self.frames = editor_settings(context).tlfc_stagger_frames
        return context.window_manager.invoke_props_dialog(self, width=180)

    def execute(self, context):
        state = editor_settings(context)
        state.tlfc_stagger_frames = self.frames
        state.tlfc_stagger_range = 'FRAMES'
        _tag_redraw_dopesheet()
        return {'FINISHED'}


CURVE_CLASSES = (
    TLFC_OT_apply_curve,
    TLFC_OT_set_interpolation,
    TLFC_OT_mirror_curve,
    TLFC_OT_reset_curve,
    TLFC_OT_read_curve,
    TLFC_OT_save_preset,
    TLFC_OT_edit_preset_at_index,
    TLFC_OT_open_preset_file,
    TLFC_OT_use_preset,
    TLFC_OT_stagger_keys,
    TLFC_OT_stagger_frames,
)
