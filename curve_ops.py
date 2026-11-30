"""Easing math, preset storage, and keyframe editing operators."""

import json
import math
import os

import bpy

from .config import ADDON_MODULE_KEY, PRESET_FILE, TLFC_COLORS, TLFC_UI_NUMBERS, _clamp01, _clamp_prop, _prop_default, _t
from .editor_area import (
    _constrain_handle, _normalize_elastic_ease_mode, _tag_redraw_dopesheet,
    animation_context, editor_settings,
)

_PRESET_CACHE = []
_PRESET_MTIME = -1.0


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


def _elastic_ease_out_normalized(t, amplitude=1.0, period=0.3):
    if t <= 0.0:
        return 0.0
    if t >= 1.0:
        return 1.0
    per = max(0.001, float(period))
    amp_in = max(0.0, float(amplitude))

    time = -float(t)
    f = 1.0

    if amp_in < 1.0:
        s = per / 4.0
        blend_t = abs(s)
        if amp_in > 0.0:
            f *= amp_in
        else:
            f = 0.0
        if blend_t > 1e-8 and abs(time) < blend_t:
            l = abs(time) / blend_t
            f = (f * l) + (1.0 - l)
        amp = 1.0
    else:
        amp = amp_in
        asin_arg = max(-1.0, min(1.0, 1.0 / amp))
        s = per / (2.0 * math.pi) * math.asin(asin_arg)

    return (f * (amp * math.pow(2.0, 10.0 * time) * math.sin((time - s) * (2.0 * math.pi) / per))) + 1.0


def _elastic_ease_in_normalized(t, amplitude=1.0, period=0.3):
    if t <= 0.0:
        return 0.0
    if t >= 1.0:
        return 1.0
    per = max(0.001, float(period))
    amp_in = max(0.0, float(amplitude))

    time = float(t) - 1.0
    f = 1.0

    if amp_in < 1.0:
        s = per / 4.0
        blend_t = abs(s)
        if amp_in > 0.0:
            f *= amp_in
        else:
            f = 0.0
        if blend_t > 1e-8 and abs(time) < blend_t:
            l = abs(time) / blend_t
            f = (f * l) + (1.0 - l)
        amp = 1.0
    else:
        amp = amp_in
        asin_arg = max(-1.0, min(1.0, 1.0 / amp))
        s = per / (2.0 * math.pi) * math.asin(asin_arg)

    return -(f * (amp * math.pow(2.0, 10.0 * time) * math.sin((time - s) * (2.0 * math.pi) / per)))


def _elastic_amp_handle_x(ease_mode):
    base_x = float(TLFC_UI_NUMBERS["elastic_handle_x"])
    return (1.0 - base_x) if ease_mode == 'EASE_IN' else base_x


def _elastic_per_handle_y(ease_mode):
    base_y = float(TLFC_UI_NUMBERS["elastic_handle_y"])
    return (1.0 - base_y) if ease_mode == 'EASE_IN' else base_y


def _apply_elastic_to_segment(k0, k1, amplitude, period, ease_mode='EASE_OUT'):
    """Apply elastic interpolation to the segment starting at k0."""
    f0 = k0.co[0]
    f1 = k1.co[0]
    df = f1 - f0
    if abs(df) < 1e-8:
        return False

    try:
        k0.interpolation = 'ELASTIC'
        k0.easing = 'EASE_IN' if ease_mode == 'EASE_IN' else 'EASE_OUT'
        k0.amplitude = amplitude
        k0.period = period * df
    except Exception:
        return False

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
    pairs = list(_selected_segment_pairs(all_keys, selected_keys))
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
    }


def _iter_selected_segments(context):
    for fc, selected_keys, all_keys in _selected_fcurves_with_selected_keys(context):
        for k0, k1 in _selected_segment_pairs(all_keys, selected_keys):
            yield fc, k0, k1


def _apply_editor_curve_to_segment(k0, k1, h1x, h1y, h2x, h2y):
    f0, v0 = k0.co[0], k0.co[1]
    f1, v1 = k1.co[0], k1.co[1]
    df = f1 - f0
    dv = v1 - v0
    if abs(df) < 1e-8:
        return False

    k0.interpolation = 'BEZIER'
    k0.handle_right_type = 'FREE'
    k1.handle_left_type = 'FREE'
    h1x, h1y = _constrain_handle("h1", h1x, h1y)
    h2x, h2y = _constrain_handle("h2", h2x, h2y)
    k0.handle_right = (f0 + h1x * df, v0 + h1y * dv)
    k1.handle_left = (f0 + h2x * df, v0 + h2y * dv)
    return True


def _load_presets(force=False):
    global _PRESET_CACHE, _PRESET_MTIME
    path = os.path.join(bpy.utils.extension_path_user(ADDON_MODULE_KEY, create=True), PRESET_FILE)
    try:
        mtime = os.path.getmtime(path)
    except Exception:
        _PRESET_CACHE = []
        _PRESET_MTIME = -1.0
        return []

    if not force and mtime == _PRESET_MTIME:
        return _PRESET_CACHE

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        presets = []
        for p in data if isinstance(data, list) else []:
            preset = {
                "name": str(p.get("name", "Preset")),
                "type": p.get("type") if p.get("type") in {"ELASTIC", "BOUNCE"} else "BEZIER",
            }
            raw_color = p.get("color")
            if isinstance(raw_color, (list, tuple)) and len(raw_color) >= 3:
                try:
                    preset["color"] = [
                        _clamp01(float(raw_color[0])),
                        _clamp01(float(raw_color[1])),
                        _clamp01(float(raw_color[2])),
                    ]
                except Exception:
                    pass
            # Load type-specific parameters
            if preset["type"] == "ELASTIC":
                preset["amplitude"] = float(p.get("amplitude", _prop_default("tlfc_elastic_amplitude")))
                preset["period"] = float(p.get("period", _prop_default("tlfc_elastic_period")))
                preset["ease_mode"] = _normalize_elastic_ease_mode(p.get("ease_mode", _prop_default("tlfc_elastic_ease_mode")))
            elif preset["type"] == "BOUNCE":
                preset["ease_mode"] = bounce_direction(p.get("ease_mode"))
            else:
                # BEZIER or fallback
                preset["h1x"] = float(p.get("h1x", _prop_default("tlfc_h1x")))
                preset["h1y"] = float(p.get("h1y", _prop_default("tlfc_h1y")))
                preset["h2x"] = float(p.get("h2x", _prop_default("tlfc_h2x")))
                preset["h2y"] = float(p.get("h2y", _prop_default("tlfc_h2y")))
            presets.append(preset)
        _PRESET_CACHE = presets
        _PRESET_MTIME = mtime
        return presets
    except Exception:
        _PRESET_CACHE = []
        _PRESET_MTIME = mtime
        return []


def _save_presets(presets):
    path = os.path.join(bpy.utils.extension_path_user(ADDON_MODULE_KEY, create=True), PRESET_FILE)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(presets, f, indent=2)
    except Exception:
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
    presets.append(preset)
    return _save_presets(presets)


def _apply_preset_index(wm, idx):
    presets = _load_presets()
    if idx < 0 or idx >= len(presets):
        return False
    p = presets[idx]

    # Switch to appropriate mode
    preset_type = p.get("type", _prop_default("tlfc_sidebar_mode"))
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
    bl_description = "Apply the current editor curve to selected keyframe segments"

    def execute(self, context):
        wm = editor_settings(context)
        mode = getattr(wm, 'tlfc_sidebar_mode', _prop_default("tlfc_sidebar_mode"))
        if mode == 'ELASTIC':
            amplitude = _clamp_prop("tlfc_elastic_amplitude", getattr(wm, 'tlfc_elastic_amplitude', _prop_default("tlfc_elastic_amplitude")))
            period = _clamp_prop("tlfc_elastic_period", getattr(wm, 'tlfc_elastic_period', _prop_default("tlfc_elastic_period")))
            ease_mode = _normalize_elastic_ease_mode(getattr(wm, 'tlfc_elastic_ease_mode', _prop_default("tlfc_elastic_ease_mode")))
        elif mode == 'BEZIER':
            h1x, h1y = wm.tlfc_h1x, wm.tlfc_h1y
            h2x, h2y = wm.tlfc_h2x, wm.tlfc_h2y

        pairs = 0
        curves = {}
        for fc, k0, k1 in _iter_selected_segments(context):
            if mode == 'ELASTIC':
                applied = _apply_elastic_to_segment(k0, k1, amplitude, period, ease_mode=ease_mode)
            elif mode == 'BOUNCE':
                k0.interpolation = 'BOUNCE'
                k0.easing = wm.tlfc_bounce_ease_mode
                applied = True
            else:
                applied = _apply_editor_curve_to_segment(k0, k1, h1x, h1y, h2x, h2y)
            if applied:
                pairs += 1
                curves[id(fc)] = fc

        if pairs == 0:
            self.report({'WARNING'}, _t(wm, "report.no_selected_pairs", "No selected keyframe pairs found to apply"))
            return {'CANCELLED'}

        for fc in curves.values():
            fc.update()

        if mode == 'ELASTIC':
            message = _t(wm, "report.baked_elastic", "Baked elastic curve to {pairs} segment(s) on {curves} F-curve(s)")
        else:
            message = _t(wm, "report.applied_curve", "Applied curve to {pairs} segment(s) on {curves} F-curve(s)")
        self.report({'INFO'}, message.format(pairs=pairs, curves=len(curves)))
        return {'FINISHED'}


class TLFC_OT_set_interpolation(bpy.types.Operator):
    bl_idname = "tlfc.set_interpolation"
    bl_label = "Set Interpolation"
    bl_description = "Set interpolation mode for selected keyframes"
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
            self.report({'WARNING'}, _t(context.window_manager, "report.no_selected_keyframes", "No selected keyframes"))
            return {'CANCELLED'}
        self.report({'INFO'}, _t(context.window_manager, "report.set_interpolation", "Set {count} keyframe(s) to {mode}").format(count=changed, mode=self.mode.title()))
        return {'FINISHED'}


class TLFC_OT_mirror_curve(bpy.types.Operator):
    bl_idname = "tlfc.mirror_curve"
    bl_label = "Mirror Handle"
    bl_description = "Mirror Bezier handles or reverse the easing direction"

    def execute(self, context):
        wm = editor_settings(context)
        if wm.tlfc_sidebar_mode == 'ELASTIC':
            wm.tlfc_elastic_ease_mode = 'EASE_OUT' if wm.tlfc_elastic_ease_mode == 'EASE_IN' else 'EASE_IN'
        elif wm.tlfc_sidebar_mode == 'BOUNCE':
            wm.tlfc_bounce_ease_mode = 'EASE_OUT' if wm.tlfc_bounce_ease_mode == 'EASE_IN' else 'EASE_IN'
        else:
            h1x, h1y, h2x, h2y = wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y
            wm.tlfc_h1x, wm.tlfc_h1y = _constrain_handle("h1", 1.0 - h2x, 1.0 - h2y)
            wm.tlfc_h2x, wm.tlfc_h2y = _constrain_handle("h2", 1.0 - h1x, 1.0 - h1y)
        if wm.tlfc_auto_apply:
            bpy.ops.tlfc.apply_curve()
        return {'FINISHED'}

class TLFC_OT_reset_curve(bpy.types.Operator):
    bl_idname = "tlfc.reset_curve"
    bl_label = "Reset Curve"
    bl_description = "Reset Bezier handles to default values"

    def execute(self, context):
        wm = editor_settings(context)
        wm.tlfc_h1x, wm.tlfc_h1y = _prop_default("tlfc_h1x"), _prop_default("tlfc_h1y")
        wm.tlfc_h2x, wm.tlfc_h2y = _prop_default("tlfc_h2x"), _prop_default("tlfc_h2y")
        return {'FINISHED'}


class TLFC_OT_read_curve(bpy.types.Operator):
    bl_idname = "tlfc.read_curve"
    bl_label = "Read Curve from Keyframe"
    bl_description = "Read curve settings from the selected keyframe segment"

    def execute(self, context):
        seg = _selected_segment_info(context, _selected_fcurves_with_selected_keys(context))
        if seg is None:
            self.report({'WARNING'}, _t(context.window_manager, "report.need_selected_key_with_next", "Need a selected key with a next keyframe"))
            return {'CANCELLED'}
        wm = editor_settings(context)
        k0 = seg.get("k0")
        k1 = seg.get("k1")
        if k0.interpolation == 'BOUNCE':
            wm.tlfc_sidebar_mode = 'BOUNCE'
            wm.tlfc_bounce_ease_mode = bounce_direction(k0.easing)
            return {'FINISHED'}
        is_elastic = False
        try:
            is_elastic = bool(k0 and getattr(k0, "interpolation", "") == 'ELASTIC')
        except Exception:
            is_elastic = False

        if is_elastic and k0 is not None:
            wm.tlfc_sidebar_mode = 'ELASTIC'
            amp = float(getattr(k0, "amplitude", _prop_default("tlfc_elastic_amplitude")))
            per = float(getattr(k0, "period", _prop_default("tlfc_elastic_period")))
            easing = str(getattr(k0, "easing", "EASE_OUT"))
            df = float(seg.get("df", 1.0))
            if abs(df) > 1e-8:
                per = per / df
            wm.tlfc_elastic_amplitude = _clamp_prop("tlfc_elastic_amplitude", amp)
            wm.tlfc_elastic_period = _clamp_prop("tlfc_elastic_period", per)
            wm.tlfc_elastic_ease_mode = 'EASE_IN' if easing == 'EASE_IN' else 'EASE_OUT'
            self.report({'INFO'}, _t(wm, "report.elastic_loaded", "Elastic curve loaded from selected key segment"))
        else:
            wm.tlfc_sidebar_mode = 'BEZIER'
            interp = getattr(k0, "interpolation", "BEZIER") if k0 else "BEZIER"

            if interp == 'LINEAR':
                # Linear is a straight diagonal — handles at 1/3 and 2/3 along the diagonal.
                wm.tlfc_h1x, wm.tlfc_h1y = 1/3, 1/3
                wm.tlfc_h2x, wm.tlfc_h2y = 2/3, 2/3
                self.report({'INFO'}, _t(wm, "report.linear_loaded", "Linear curve loaded from selected key segment"))
            elif interp == 'CONSTANT':
                # Constant holds value then steps — flat handles at the bottom.
                wm.tlfc_h1x, wm.tlfc_h1y = 1/3, 0.0
                wm.tlfc_h2x, wm.tlfc_h2y = 2/3, 0.0
                self.report({'INFO'}, _t(wm, "report.constant_loaded", "Constant curve loaded from selected key segment"))
            else:
                # BEZIER: only trust stored handle positions when handle types are
                # FREE or ALIGNED — those actually define the curve shape.
                # AUTO/VECTOR handles are auto-computed; raw positions don't match
                # what the curve looks like, so fall back to the linear shape.
                trusted_types = {'FREE', 'ALIGNED'}
                h0_type = getattr(k0, "handle_right_type", "FREE") if k0 else "FREE"
                h1_type = getattr(k1, "handle_left_type", "FREE") if k1 else "FREE"
                if h0_type in trusted_types and h1_type in trusted_types:
                    wm.tlfc_h1x, wm.tlfc_h1y = seg["c1"]
                    wm.tlfc_h2x, wm.tlfc_h2y = seg["c2"]
                else:
                    wm.tlfc_h1x, wm.tlfc_h1y = 1/3, 1/3
                    wm.tlfc_h2x, wm.tlfc_h2y = 2/3, 2/3
                self.report({'INFO'}, _t(wm, "report.bezier_loaded", "Bezier curve loaded from selected key segment"))
        return {'FINISHED'}


class TLFC_OT_save_preset(bpy.types.Operator):
    bl_idname = "tlfc.save_preset"
    bl_label = "Save Preset"
    bl_description = "Save the current curve as a preset"

    def execute(self, context):
        ok = _add_current_preset(editor_settings(context))
        if not ok:
            self.report({'WARNING'}, _t(context.window_manager, "report.preset_save_failed", "Failed to save preset file"))
            return {'CANCELLED'}
        self.report({'INFO'}, _t(context.window_manager, "report.preset_saved", "Preset saved"))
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
            self.report({'WARNING'}, _t(context.window_manager, "report.invalid_preset_index", "Invalid preset index"))
            return {'CANCELLED'}

        p = presets[self.idx]
        self.preset_name = str(p.get("name", "Preset"))
        col = p.get("color")
        if isinstance(col, (list, tuple)) and len(col) >= 3:
            self.preset_use_color = True
            try:
                self.preset_color = (
                    _clamp01(float(col[0])),
                    _clamp01(float(col[1])),
                    _clamp01(float(col[2])),
                )
            except Exception:
                self.preset_color = tuple(TLFC_COLORS["preset_tile_bg"][0:3])
        else:
            self.preset_use_color = False
            self.preset_color = tuple(TLFC_COLORS["preset_tile_bg"][0:3])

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
        layout.label(text=_t(context.window_manager, "note.shift_click_delete_preset", "Tip: Shift+Click a preset tile to delete it."))

    def execute(self, context):
        presets = list(_load_presets())
        if self.idx < 0 or self.idx >= len(presets):
            self.report({'WARNING'}, _t(context.window_manager, "report.invalid_preset_index", "Invalid preset index"))
            return {'CANCELLED'}

        name = str(self.preset_name).strip()
        if not name:
            name = "Preset"
        p = dict(presets[self.idx])
        p["name"] = name
        if self.preset_use_color:
            p["color"] = [
                _clamp01(float(self.preset_color[0])),
                _clamp01(float(self.preset_color[1])),
                _clamp01(float(self.preset_color[2])),
            ]
        else:
            p.pop("color", None)
        presets[self.idx] = p
        if not _save_presets(presets):
            self.report({'WARNING'}, _t(context.window_manager, "report.preset_save_failed", "Failed to save preset file"))
            return {'CANCELLED'}

        _tag_redraw_dopesheet()
        self.report({'INFO'}, _t(context.window_manager, "report.preset_updated", "Preset updated"))
        return {'FINISHED'}


class TLFC_OT_open_preset_file(bpy.types.Operator):
    bl_idname = "tlfc.open_preset_file"
    bl_label = "Open Preset File"
    bl_description = "Open the preset file location on disk"

    def execute(self, context):
        path = os.path.join(bpy.utils.extension_path_user(ADDON_MODULE_KEY, create=True), PRESET_FILE)
        # Ensure file exists so opening does not fail on first use.
        if not os.path.exists(path):
            _save_presets(list(_load_presets()))

        try:
            bpy.ops.wm.path_open(filepath=path)
            self.report({'INFO'}, _t(context.window_manager, "report.preset_opened", "Opened preset file"))
            return {'FINISHED'}
        except Exception:
            self.report({'WARNING'}, _t(context.window_manager, "report.preset_path", "Preset file: {path}").format(path=path))
            return {'CANCELLED'}


class TLFC_OT_use_preset(bpy.types.Operator):
    bl_idname = 'tlfc.use_preset'
    bl_label = 'Use Curve Preset'
    bl_options = {'INTERNAL'}

    idx: bpy.props.IntProperty(min=0)
    delete: bpy.props.BoolProperty(default=False)

    def execute(self, context):
        if self.delete:
            return {'FINISHED'} if _delete_preset_index(self.idx) else {'CANCELLED'}
        state = editor_settings(context)
        if not _apply_preset_index(state, self.idx):
            return {'CANCELLED'}
        if state.tlfc_auto_apply:
            bpy.ops.tlfc.apply_curve()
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
)
