"""Draw the graph, controls, and preset tiles in the editor's canvas."""

import math
import time
from pathlib import Path

import blf
import bpy
import gpu
from gpu_extras.batch import batch_for_shader

from .config import (
    EDITOR_UI_KEY, TLFC_COLORS, TLFC_UI_NUMBERS, _clamp01, _clamp_prop, _pref_bool,
    _prop_default, _prop_to_unit, _t,
)
from .curve_ops import (
    _bezier_point, _elastic_amp_handle_x, _elastic_ease_in_normalized, _elastic_ease_out_normalized,
    _elastic_per_handle_y, _load_presets, bezier_endpoint_slope, bounce_direction, bounce_samples, speed_points,
)
from .editor_area import (
    _editor_to_screen, _normalize_elastic_ease_mode, _point_in_rect, _screen_to_editor, active_dock,
    canvas_metrics, compact_canvas, compact_controls_width, editor_settings, preset_metrics, square_divider,
)


# The order matches assets/blender-button-icons.png.
ICONS = {
    'zoom': 0,           # PIVOT_CURSOR
    'mirror': 1,         # MOD_MIRROR
    'read': 2,           # DUPLICATE
    'reset': 3,          # LOOP_BACK
    'LINEAR': 4,         # IPO_LINEAR
    'CONSTANT': 5,       # IPO_CONSTANT
    'auto_off': 6,       # RECORD_OFF
    'preset_save': 7,    # FILE_TICK
    'apply': 8,          # CHECKMARK
    'auto_on': 9,        # RECORD_ON
}

_atlas = None
_shader = None


def _load_atlas():
    path = Path(__file__).parent / 'assets' / 'blender-button-icons.png'
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        pixels = image.pixels[:]
        buffer = gpu.types.Buffer('FLOAT', len(pixels), pixels)
        return gpu.types.GPUTexture(tuple(image.size), format='RGBA8', data=buffer)
    finally:
        bpy.data.images.remove(image)


def draw_icon(icon, x, y, size, color):
    global _atlas, _shader
    if _atlas is None:
        _atlas = _load_atlas()
        _shader = gpu.shader.from_builtin('IMAGE_COLOR')
    # Half-texel inset avoids filtering the adjacent atlas cell.
    width = 32 * len(ICONS)
    u0, u1 = (32 * icon + 0.5) / width, (32 * (icon + 1) - 0.5) / width
    batch = batch_for_shader(_shader, 'TRI_STRIP', {
        'pos': ((x, y), (x + size, y), (x, y + size), (x + size, y + size)),
        'texCoord': ((u0, 0), (u1, 0), (u0, 1), (u1, 1)),
    })
    _shader.bind()
    _shader.uniform_sampler('image', _atlas)
    _shader.uniform_float('color', color)
    blend = gpu.state.blend_get()
    try:
        gpu.state.blend_set('ALPHA')
        batch.draw(_shader)
    finally:
        gpu.state.blend_set(blend)


def clear_icons():
    global _atlas, _shader
    _atlas = _shader = None


def draw_circle_marker(x, y, radius, fill, outline, steps=40):
    # Use one mesh for fill, outline, and the transparent edge, with no
    # overlapping fill/line passes. Keep the original 2 px outline.
    rings = ((0, fill), (max(0, radius - 1.3), fill), (max(0, radius - 0.7), outline),
             (radius + 0.35, outline), (radius + 1.15, (*outline[:3], 0)))
    vertices, colors, faces = [], [], []
    for ring, (distance, color) in enumerate(rings):
        for step in range(steps):
            angle = math.tau * step / steps
            vertices.append((x + distance * math.cos(angle), y + distance * math.sin(angle)))
            colors.append(color)
            if ring:
                a = (ring - 1) * steps + step
                b = (ring - 1) * steps + (step + 1) % steps
                faces.extend(((a, a + steps, b + steps), (a, b + steps, b)))
    shader = gpu.shader.from_builtin('SMOOTH_COLOR')
    batch = batch_for_shader(shader, 'TRIS', {'pos': vertices, 'color': colors}, indices=faces)
    blend = gpu.state.blend_get()
    depth = gpu.state.depth_test_get()
    gpu.state.blend_set('ALPHA')
    gpu.state.depth_test_set('NONE')
    try:
        shader.bind()
        batch.draw(shader)
    finally:
        gpu.state.depth_test_set(depth)
        gpu.state.blend_set(blend)


def _truncate_text_to_width(text, max_width, size=10):
    if max_width <= 1.0:
        return ""
    font_id = 0
    blf.size(font_id, size)
    if blf.dimensions(font_id, text)[0] <= max_width:
        return text

    ellipsis = "..."
    ell_w = blf.dimensions(font_id, ellipsis)[0]
    if ell_w >= max_width:
        return ""

    lo = 0
    hi = len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = text[:mid] + ellipsis
        if blf.dimensions(font_id, candidate)[0] <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + ellipsis


def _draw_text_centered(x0, y0, x1, y1, text, size=10, color=TLFC_COLORS["white"], truncate=False, pad=4):
    font_id = 0
    if truncate:
        text = _truncate_text_to_width(str(text), max(1.0, (x1 - x0) - (pad * 2.0)), size=size)
        if not text:
            return
    blf.size(font_id, size)
    tw, th = blf.dimensions(font_id, text)
    tx = x0 + ((x1 - x0) - tw) * 0.5
    ty = y0 + ((y1 - y0) - th) * 0.5 + 1.0
    _draw_text(tx, ty, text, size=size, color=color)


def _draw_button_label(rect, label, icon, font, color):
    x0, y0, x1, y1 = rect
    icon = ICONS.get(icon)
    if icon is None or x1 - x0 < 22:
        _draw_text_centered(*rect, label, size=font, color=color, truncate=True, pad=6)
        return
    icon_size = min(font + 1, 16, y1 - y0 - 3)
    gap = 5
    label = _truncate_text_to_width(label, x1 - x0 - icon_size - gap - 8, font)
    width = blf.dimensions(0, label)[0] if label else 0
    left = (x0 + x1 - icon_size - (width + gap if label else 0)) * 0.5
    bottom = (y0 + y1 - icon_size) * 0.5
    draw_icon(icon, round(left), round(bottom), icon_size, color)
    if label:
        left += icon_size + gap
        _draw_text_centered(left, y0, left + width, y1, label, size=font, color=color)


def _draw_preset_tile(x0, y0, x1, y1, preset, size_scale, colors=None):
    C = colors if colors is not None else TLFC_COLORS
    tile_bg = C["preset_tile_bg"]
    title_color = C["preset_title_text"]
    preset_color = preset.get("color") if isinstance(preset, dict) else None
    if isinstance(preset_color, (list, tuple)) and len(preset_color) >= 3:
        try:
            r = _clamp01(float(preset_color[0]))
            g = _clamp01(float(preset_color[1]))
            b = _clamp01(float(preset_color[2]))
            tile_bg = (r, g, b, 1.0)
            # Keep readable title text on arbitrary user colors.
            luma = (0.2126 * r) + (0.7152 * g) + (0.0722 * b)
            title_color = (0.0, 0.0, 0.0, 1.0) if luma >= 0.58 else (1.0, 1.0, 1.0, 1.0)
        except Exception:
            tile_bg = C["preset_tile_bg"]
            title_color = C["preset_title_text"]
    _draw_rect(x0, y0, x1, y1, tile_bg)
    _draw_aa_line_strip([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], C["preset_tile_border"], width=2.0)
    pad = max(4, int(5 * size_scale))
    ix0 = x0 + pad
    iy0 = y0 + pad + 10
    ix1 = x1 - pad
    iy1 = y1 - pad
    _draw_rect(ix0, iy0, ix1, iy1, C["preset_preview_bg"])
    _draw_aa_line_strip([(ix0, iy0), (ix1, iy0), (ix1, iy1), (ix0, iy1), (ix0, iy0)], C["preset_preview_border"], width=2.0)

    preset_type = preset.get("type", "BEZIER")
    pts = []
    preview_steps = 32

    if preset_type == "ELASTIC":
        amplitude = preset.get("amplitude", _prop_default("tlfc_elastic_amplitude"))
        period = preset.get("period", _prop_default("tlfc_elastic_period"))
        ease_mode = preset.get("ease_mode", _prop_default("tlfc_elastic_ease_mode"))
        for i in range(preview_steps):
            t = i / (preview_steps - 1.0)
            bx = t
            if ease_mode == 'EASE_IN':
                by = _elastic_ease_in_normalized(t, amplitude, period)
                by_clamped = max(0.0, min(1.0, 0.5 + (by * 0.5)))
            else:
                by = _elastic_ease_out_normalized(t, amplitude, period)
                by_clamped = max(0.0, min(1.0, by * 0.5))
            pts.append((ix0 + bx * (ix1 - ix0), iy0 + by_clamped * (iy1 - iy0)))
    elif preset_type == 'BOUNCE':
        pts = [(ix0 + x * (ix1 - ix0), iy0 + y * (iy1 - iy0))
               for x, y in bounce_samples(preview_steps, bounce_direction(preset.get('ease_mode')))]
    else:
        h1x = max(0.0, float(preset.get("h1x", _prop_default("tlfc_h1x"))))
        h1y = float(preset.get("h1y", _prop_default("tlfc_h1y")))
        h2x = min(1.0, float(preset.get("h2x", _prop_default("tlfc_h2x"))))
        h2y = float(preset.get("h2y", _prop_default("tlfc_h2y")))
        p0 = (0.0, 0.0)
        p1 = (h1x, h1y)
        p2 = (h2x, h2y)
        p3 = (1.0, 1.0)
        for i in range(preview_steps):
            t = i / (preview_steps - 1.0)
            bx, by = _bezier_point(t, p0, p1, p2, p3)
            pts.append((ix0 + bx * (ix1 - ix0), iy0 + by * (iy1 - iy0)))

    _draw_aa_line_strip(pts, C["curve_orange"], width=2.0)
    _draw_text_centered(x0, y0, x1, y0 + 12, preset.get("name", "P"), size=max(8, int(9 * size_scale)), color=title_color, truncate=True, pad=4)

# ---------- Drawing helpers ----------
def _draw_rect(x0, y0, x1, y1, color):
    shader = gpu.shader.from_builtin('UNIFORM_COLOR')
    verts = [(x0, y0), (x1, y0), (x0, y1), (x1, y1)]
    batch = batch_for_shader(shader, 'TRI_STRIP', {"pos": verts})
    shader.bind()
    shader.uniform_float("color", color)
    gpu.state.blend_set('ALPHA')
    batch.draw(shader)
    gpu.state.blend_set('NONE')


def _draw_aa_line_strip(points, color, width=1.0, *, primitive="LINE_STRIP"):
    if len(points) < 2:
        return
    try:
        vp = gpu.state.viewport_get()
        if len(vp) >= 4:
            viewport_size = (float(vp[2]), float(vp[3]))
        else:
            viewport_size = (1920.0, 1080.0)
    except Exception:
        viewport_size = (1920.0, 1080.0)

    shader = gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
    batch = batch_for_shader(shader, primitive, {"pos": points})
    shader.bind()
    shader.uniform_float("viewportSize", viewport_size)
    shader.uniform_float("lineWidth", max(1.0, float(width)))
    shader.uniform_float("color", color)
    gpu.state.blend_set('ALPHA')
    batch.draw(shader)
    gpu.state.blend_set('NONE')


_draw_aa_circle = draw_circle_marker


def _adjust_rgba(color, delta):
    return (
        _clamp01(color[0] + delta),
        _clamp01(color[1] + delta),
        _clamp01(color[2] + delta),
        color[3],
    )


def _button_state_colors(kind, state, colors=None):
    C = colors if colors is not None else TLFC_COLORS
    if kind == "apply":
        base = C["button_apply_base"]
        border = C["button_apply_border"]
    elif kind == "auto_on":
        base = C["button_auto_on_base"]
        border = C["button_auto_on_border"]
    elif kind == "auto_off":
        base = C["button_auto_off_base"]
        border = C["button_auto_off_border"]
    elif kind == "preset":
        base = C["button_preset_base"]
        border = C["button_preset_border"]
    else:
        base = C["button_default_base"]
        border = C["button_default_border"]

    if state == "hover":
        return _adjust_rgba(base, 0.08), _adjust_rgba(border, 0.07), C["white"]
    if state == "pressed":
        return _adjust_rgba(base, -0.08), _adjust_rgba(border, -0.05), C["text_pressed"]
    return base, border, C["text_default"]


def _button_token(op, kwargs):
    if op == "zoom":
        return f"zoom:{kwargs.get('mode', 'CENTER')}"
    if op == "interp":
        return f"interp:{kwargs.get('mode', 'LINEAR')}"
    if op == "preset_apply":
        return f"preset:{int(kwargs.get('idx', -1))}"
    if op == "set_mode":
        return f"set_mode:{kwargs.get('mode', 'BEZIER')}"
    return op


def _theme_colors():
    """Read colors from the active Blender theme, returning a dict with the same
    keys as TLFC_COLORS. Falls back to TLFC_COLORS values for any slot that
    cannot be read from the theme."""
    colors = dict(TLFC_COLORS)

    try:
        theme = bpy.context.preferences.themes[0]
    except Exception as e:
        print(f"[TLFC] Failed to access theme: {e}")
        return colors

    def _rgba(value, alpha=1.0):
        if value is None:
            return None
        try:
            seq = tuple(float(v) for v in value)
        except Exception:
            try:
                seq = (float(value.r), float(value.g), float(value.b))
            except Exception:
                return None
        if len(seq) < 3:
            return None
        a = float(seq[3]) if len(seq) > 3 else float(alpha)
        return (seq[0], seq[1], seq[2], a)

    def _alpha(c, a):
        return (c[0], c[1], c[2], float(a)) if c else None

    def _shade(c, f):
        return (c[0] * f, c[1] * f, c[2] * f, c[3]) if c else None

    def _pick(path, alpha=1.0):
        obj = theme
        for part in path.split("."):
            obj = getattr(obj, part, None)
            if obj is None:
                return None
        return _rgba(obj, alpha)

    reg_inner = _pick("user_interface.wcol_regular.inner")
    reg_inner_sel = _pick("user_interface.wcol_regular.inner_sel")
    reg_text = _pick("user_interface.wcol_regular.text")
    reg_text_sel = _pick("user_interface.wcol_regular.text_sel")
    reg_outline = _pick("user_interface.wcol_regular.outline")
    reg_outline_sel = _pick("user_interface.wcol_regular.outline_sel")

    tab_inner = _pick("user_interface.wcol_tab.inner")
    tab_inner_sel = _pick("user_interface.wcol_tab.inner_sel")
    tab_text = _pick("user_interface.wcol_tab.text")
    tab_text_sel = _pick("user_interface.wcol_tab.text_sel")
    tab_outline = _pick("user_interface.wcol_tab.outline")

    state_overridden = _pick("user_interface.wcol_state.inner_overridden")
    state_changed = _pick("user_interface.wcol_state.inner_changed")

    menubg_inner = _pick("user_interface.wcol_menu_back.inner")
    menu_inner = _pick("user_interface.wcol_menu.inner")
    menu_outline = _pick("user_interface.wcol_menu.outline")

    speed_accent = state_overridden or _pick("user_interface.wcol_toggle.inner_sel")
    curve_selected = _pick("common.anim.keyframe_selected") or _pick("graph_editor.vertex_select")

    palette = {
        "white": _alpha(reg_text_sel, 1.0),
        "text_default": _alpha(reg_text, 1.0),
        "text_pressed": _alpha(reg_text_sel, 0.9),
        "preset_tile_bg": _alpha(reg_inner, 0.92),
        "preset_tile_border": _alpha(reg_outline, 0.95),
        "preset_preview_bg": _alpha(tab_inner, 0.8),
        "preset_preview_border": _alpha(tab_outline, 0.8),
        "curve_orange": _alpha(curve_selected, 1.0),
        "preset_title_text": _alpha(reg_text, 0.95),
        "button_apply_base": _alpha(reg_inner_sel, 0.95),
        "button_apply_border": _alpha(reg_outline_sel, 0.98),
        "button_auto_on_base": _alpha(reg_inner_sel, 0.95),
        "button_auto_on_border": _alpha(reg_outline_sel, 0.98),
        "button_auto_off_base": _alpha(reg_inner, 0.92),
        "button_auto_off_border": _alpha(reg_outline, 0.95),
        "button_preset_base": _alpha(tab_inner or reg_inner, 0.9),
        "button_preset_border": _alpha(tab_outline or reg_outline, 0.95),
        "button_default_base": _alpha(reg_inner, 0.88),
        "button_default_border": _alpha(reg_outline, 0.95),
        "graph_bg": _alpha(menubg_inner, 0.85),
        "tab_active_bg": _alpha(tab_inner_sel, 0.95),
        "tab_inactive_bg": _alpha(tab_inner, 0.88),
        "tab_active_text": _alpha(tab_text_sel, 1.0),
        "tab_inactive_text": _alpha(tab_text, 1.0),
        "tab_inactive_hover_text": _alpha(tab_text_sel, 1.0),
        "tab_active_outline": _alpha(tab_outline, 0.9),
        "grid_axis": _alpha(menu_outline, 1.0),
        "grid_boundary": _alpha(menu_outline, 0.9),
        "grid_regular": _alpha(menu_outline, 0.65),
        "elastic_curve": _alpha(curve_selected, 1.0),
        "speed_curve": _alpha(speed_accent, 0.36),
        "endpoint_fill": _alpha(reg_inner, 1.0),
        "endpoint_outline": _alpha(reg_text, 0.6),
        "elastic_amp_guide": _alpha(state_overridden, 0.18),
        "elastic_per_guide": _alpha(state_changed, 0.18),
        "handle_amp_fill": _alpha(state_overridden, 1.0),
        "handle_per_fill": _alpha(state_changed, 1.0),
        "handle_outline": _alpha(reg_text, 1.0),
        "elastic_amp_label": _alpha(state_overridden, 0.9),
        "elastic_per_label": _alpha(state_changed, 0.9),
        "handle_line": _alpha(reg_text, 0.85),
        "bezier_h1_label": _alpha(state_overridden, 0.75),
        "bezier_h2_label": _alpha(state_changed, 0.75),
        "panel_bg": _alpha(menu_inner, 1.0),
        "panel_border": _alpha(reg_outline or menu_outline, 0.82),
        "panel_border_hover": _alpha(reg_text, 0.85),
    }

    for key in TLFC_COLORS.keys():
        val = palette.get(key)
        if val is not None:
            colors[key] = val
    return colors


def _draw_text(x, y, text, size=12, color=TLFC_COLORS["white"]):
    font_id = 0
    blf.size(font_id, size)
    blf.color(font_id, *color)
    blf.position(font_id, x, y, 0)
    blf.draw(font_id, text)


def _clip_line_to_rect(p1, p2, x0, y0, x1, y1):
    """Cohen-Sutherland line clipping. Returns clipped [(x,y),(x,y)] or None."""
    lx1, ly1 = p1
    lx2, ly2 = p2
    # Trivial reject
    if lx1 < x0 and lx2 < x0:
        return None
    if lx1 > x1 and lx2 > x1:
        return None
    if ly1 < y0 and ly2 < y0:
        return None
    if ly1 > y1 and ly2 > y1:
        return None
    # Clip each endpoint
    dx = lx2 - lx1
    dy = ly2 - ly1
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, lx1 - x0), (dx, x1 - lx1), (-dy, ly1 - y0), (dy, y1 - ly1)):
        if p == 0:
            if q < 0:
                return None
        elif p < 0:
            r = q / p
            if r > t1:
                return None
            if r > t0:
                t0 = r
        else:
            r = q / p
            if r < t0:
                return None
            if r < t1:
                t1 = r
    return [(lx1 + t0 * dx, ly1 + t0 * dy), (lx1 + t1 * dx, ly1 + t1 * dy)]


# ---------- Data gathering ----------


def _overlay_buttons(_wm):
    auto_label = _t(_wm, "button.auto_on", "Auto: ON") if getattr(_wm, "tlfc_auto_apply", False) else _t(_wm, "button.auto_off", "Auto: OFF")
    return [
        [
            {"label": _t(_wm, "button.center", "Center"), "op": "zoom", "kwargs": {"mode": "CENTER"}},
        ],
        [
            {"label": _t(_wm, "button.mirror", "Mirror"), "op": "mirror", "kwargs": {}},
            {"label": _t(_wm, "button.copy_selected", "Copy Sel."), "op": "read", "kwargs": {}},
            {"label": _t(_wm, "button.reset", "Reset"), "op": "reset", "kwargs": {}},
        ],
        [
            {"label": _t(_wm, "button.linear", "Linear"), "op": "interp", "kwargs": {"mode": "LINEAR"}},
            {"label": _t(_wm, "button.constant", "Constant"), "op": "interp", "kwargs": {"mode": "CONSTANT"}},
            {"label": auto_label, "op": "toggle_auto", "kwargs": {}},
            {"label": _t(_wm, "button.save", "Save"), "op": "preset_save", "kwargs": {}},
        ],
    ]


def _draw_clipped_curve(points, rect, color, width, zoom, pan_x, pan_y):
    screen = [_editor_to_screen(x, y, *rect, zoom, pan_x, pan_y) for x, y in points]
    path = []
    for left, right in zip(screen, screen[1:]):
        clipped = _clip_line_to_rect(left, right, *rect)
        if not clipped or (path and path[-1] != clipped[0]):
            _draw_aa_line_strip(path, color, width=width)
            path = []
        if clipped:
            if not path:
                path.append(clipped[0])
            path.append(clipped[1])
    _draw_aa_line_strip(path, color, width=width)


def _draw_speed_overlay(wm, points, rect, color, zoom, pan_x, pan_y, endpoints=None):
    if wm.tlfc_show_speed:
        # Use the lower half of the same graph, underneath the value trace.
        points = [(x, y * 0.48) for x, y in speed_points(points, endpoints)]
        _draw_clipped_curve(points, rect, color, 2.0, zoom, pan_x, pan_y)


def draw_curve_editor():
    ctx = bpy.context
    region = ctx.region
    dock = active_dock(ctx)
    if dock is None or region is None or region.type != 'WINDOW':
        return
    wm = editor_settings(ctx)
    tween = dock.tween
    size_scale = wm.tlfc_display_size
    x0, y0, x1, y1 = 0, 0, region.width, region.height
    C = _theme_colors()
    ns = bpy.app.driver_namespace
    area_ptr = ctx.area.as_pointer()
    ui_map = ns.setdefault(EDITOR_UI_KEY, {})
    ui_map.pop(area_ptr, None)
    compact = compact_canvas(x1, y1, size_scale)
    if x1 < 48 or y1 < (42 if compact else 80):
        return
    _draw_rect(x0, y0, x1, y1, C["panel_bg"])

    sidebar_mode = wm.tlfc_sidebar_mode
    hover_token = wm.tlfc_hover_button
    pressed_token = wm.tlfc_pressed_button
    tab_font = max(9, int(10 * size_scale))
    if compact:
        tab_font = min(9 if y1 < 80 else 12, tab_font)
    controls_width = compact_controls_width(x1, y1, size_scale) if compact else 0
    pad, gap, apply_h, row_h, tab_h, layout_top, body_bottom, sy0, sy1 = canvas_metrics(x1, y1, size_scale)
    apply_top = pad + apply_h
    tile, min_left, min_right = preset_metrics(x1, size_scale, pad)
    if compact:
        min_left = max(min_left, controls_width + (32 if y1 < 64 else 72))
    max_split = x1 - min_right
    if dock.fit_on_draw and max_split >= min_left:
        fitted = square_divider(x1, y1, size_scale)
        dock.split = max(min_left, min(max_split, fitted)) / x1
    dock.fit_on_draw = False
    # The divider changes the fitted graph scale, not its aspect ratio or zoom.
    shows_presets = dock.split < 1 and max_split >= x0 + min_left
    divider_x = max(x0 + min_left, min(max_split, x0 + dock.split * (x1 - x0))) if shows_presets else x1 - 3
    sep_hit = TLFC_UI_NUMBERS["divider_hit_px"]
    controls = _overlay_buttons(wm)
    sx0, sx1 = x0 + pad, divider_x - pad
    controls_right = sx1
    if compact:
        sx1 = max(sx0 + 1, sx1 - controls_width - gap)
    controls_left = sx1 + gap if compact else sx0
    tab_right = controls_right if compact else sx1
    tab_y0, tab_y1 = sy1 + gap, sy1 + gap + tab_h
    # Very short areas keep the native header; don't overlap their canvas controls.
    if tab_y1 > y1:
        return
    _draw_rect(sx0, sy0, sx1, sy1, C["graph_bg"])
    _draw_aa_line_strip([(sx0, sy0), (sx1, sy0), (sx1, sy1), (sx0, sy1), (sx0, sy0)], C["preset_preview_border"], width=1.0)

    # Draw mode tabs and the independent Speed toggle.
    _pending_tab_buttons = []
    _tab_defs = [
        ("tab.bezier", "Bezier", "BEZIER"),
        ("tab.elastic", "Elastic", "ELASTIC"),
        ("tab.bounce", "Bounce", "BOUNCE"),
    ]
    _tab_defs.append(("panel.speed", "Speed", "SPEED"))
    speed_gap = min(10, (tab_right - sx0) * 0.09)
    _tab_w = (tab_right - sx0 - 2 - speed_gap) / len(_tab_defs)
    for _ti, (_tkey, _tdefault, _tmode) in enumerate(_tab_defs):
        speed = _tmode == "SPEED"
        _tx0 = tab_right - _tab_w if speed else sx0 + _ti * (_tab_w + 1)
        _tx1 = _tx0 + _tab_w
        _is_active = wm.tlfc_show_speed if speed else sidebar_mode == _tmode
        op, kwargs = ("toggle_speed", {}) if speed else ("set_mode", {"mode": _tmode})
        _token = _button_token(op, kwargs)
        _tstate = "pressed" if pressed_token == _token else ("hover" if hover_token == _token else "normal")
        if _is_active:
            _tab_bg = C["tab_active_bg"]
            _tab_tc = C["tab_active_text"]
        else:
            _tab_bg = C["tab_inactive_bg"]
            _tab_tc = C["tab_inactive_text"]
        if speed:
            accent = C["speed_curve"]
            weight = 0.45 if _is_active else 0.15
            _tab_bg = tuple(c + (a - c) * weight for c, a in zip(C["tab_inactive_bg"][:3], accent[:3])) + (1.0,)
        if _tstate == "hover":
            _tab_bg = _adjust_rgba(_tab_bg, 0.08)
            if not _is_active:
                _tab_tc = C["tab_inactive_hover_text"]
        elif _tstate == "pressed":
            _tab_bg = _adjust_rgba(_tab_bg, -0.06)
        _draw_rect(_tx0, tab_y0, _tx1, tab_y1, _tab_bg)
        if _is_active:
            _draw_aa_line_strip([(_tx0, tab_y0), (_tx1, tab_y0), (_tx1, tab_y1), (_tx0, tab_y1), (_tx0, tab_y0)], (*C["speed_curve"][:3], 0.85) if speed else C["tab_active_outline"], width=1.0)
        _draw_text_centered(_tx0, tab_y0, _tx1, tab_y1, _t(wm, _tkey, _tdefault), size=tab_font, color=_tab_tc, truncate=True, pad=4)
        _pending_tab_buttons.append({
            "rect_local": (_tx0, tab_y0, _tx1, tab_y1),
            "op": op,
            "kwargs": kwargs,
            "id": _token,
        })

    smooth = _pref_bool("tlfc_smooth_graph")
    now = time.perf_counter()
    move_view = smooth and dock.drag not in {'h1', 'h2', 'pan'}
    view = tween.sample(
        'view', (wm.tlfc_view_zoom, wm.tlfc_view_pan_x, wm.tlfc_view_pan_y), move_view, now,
    )
    zoom, pan_x, pan_y = view
    hover = wm.tlfc_hover_handle
    h1_radius, h2_radius = tween.sample(
        'radius', tuple(size_scale * (7.0 if hover == h else 5.4) for h in ('h1', 'h2')), smooth, now,
    )

    # Grid for readability in normalized space with pan/zoom.
    # Extended grid range to show lines outside (0,0)-(1,1) area
    subdiv = max(1, wm.tlfc_grid_subdiv)

    rect = sx0, sy0, sx1, sy1
    nx0, ny0 = _screen_to_editor(sx0, sy0, *rect, *view)
    nx1, ny1 = _screen_to_editor(sx1, sy1, *rect, *view)
    # Limit strokes at extreme ratios/zoom while keeping the origin and unit lines.
    def grid_coordinates(lo, hi):
        first, last = math.ceil(lo * subdiv), math.floor(hi * subdiv)
        step = max(1, (last - first) // 180)
        start = (first + step - 1) // step * step
        return sorted({i / subdiv for i in range(start, last + 1, step)} | {0.0, 1.0})

    # Determine line width based on zoom level
    base_width = 2.0
    grid_line_width = base_width * (0.8 + 0.2 * min(zoom, 3.0))
    axis_line_width = grid_line_width * 1.8

    grid_strokes = {}
    for vertical, coordinates in ((True, grid_coordinates(nx0, nx1)),
                                  (False, grid_coordinates(ny0, ny1))):
        for g in coordinates:
            px, py = _editor_to_screen(g, g, *rect, *view)
            if not (sx0 <= px <= sx1 if vertical else sy0 <= py <= sy1):
                continue
            if g == 0.0:
                color, width = C["grid_axis"], axis_line_width
            elif g == 1.0:
                color, width = C["grid_boundary"], grid_line_width
            else:
                color, width = C["grid_regular"], grid_line_width * 0.8
            points = [(px, sy0), (px, sy1)] if vertical else [(sx0, py), (sx1, py)]
            grid_strokes.setdefault((color, width), []).extend(points)
    for (color, width), points in grid_strokes.items():
        _draw_aa_line_strip(points, color, width=width, primitive='LINES')

    # Helper: clamp a screen-space point to inside the graph view rect.
    def _clamp_to_view(px, py):
        return (max(sx0, min(sx1, px)), max(sy0, min(sy1, py)))

    # Helper: compute smart text offset so a label near handle (hx,hy) stays inside view.
    def _label_pos(hx, hy, lbl_w, lbl_h, off_x, off_y):
        tx = hx + off_x
        ty = hy + off_y
        tx = max(sx0 + 2, min(sx1 - lbl_w - 2, tx))
        ty = max(sy0 + 2, min(sy1 - lbl_h - 2, ty))
        return tx, ty

    handle_values = None
    if sidebar_mode == 'ELASTIC':
        # --- Elastic mode ---
        # Editor ranges: amplitude 0.0–1.0, period 0.05–1.0
        _el_amp = _clamp_prop("tlfc_elastic_amplitude", getattr(wm, 'tlfc_elastic_amplitude', _prop_default("tlfc_elastic_amplitude")))
        _el_per = _clamp_prop("tlfc_elastic_period", getattr(wm, 'tlfc_elastic_period', _prop_default("tlfc_elastic_period")))
        _el_amp, _el_per = tween.sample('elastic', (_el_amp, _el_per), smooth, now)
        handle_values = (_el_amp, _el_per)
        _el_ease = _normalize_elastic_ease_mode(getattr(wm, 'tlfc_elastic_ease_mode', _prop_default("tlfc_elastic_ease_mode")))
        _el_amp_x = _elastic_amp_handle_x(_el_ease)
        _el_per_y = _elastic_per_handle_y(_el_ease)

        _el_n = max(96, wm.tlfc_samples * 3)
        ease = _elastic_ease_in_normalized if _el_ease == 'EASE_IN' else _elastic_ease_out_normalized
        points = [(t, ease(t, _el_amp, _el_per)) for t in (i / (_el_n - 1) for i in range(_el_n))]
        rect = sx0, sy0, sx1, sy1
        _draw_speed_overlay(wm, points, rect, C["speed_curve"], zoom, pan_x, pan_y)
        offset = 0.5 if _el_ease == 'EASE_IN' else 0.0
        _draw_clipped_curve([(x, y * 0.5 + offset) for x, y in points], rect,
                            C["elastic_curve"], 4.0, zoom, pan_x, pan_y)

        # Handle positions in normalized editor space mapped from configured ranges.
        _amp_norm = _prop_to_unit("tlfc_elastic_amplitude", _el_amp)
        _per_norm = _prop_to_unit("tlfc_elastic_period", _el_per)
        _per_x = (1.0 - _per_norm) if _el_ease == 'EASE_IN' else _per_norm
        p1s_raw = _editor_to_screen(_el_amp_x, _amp_norm, sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
        p2s_raw = _editor_to_screen(_per_x, _el_per_y, sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
        # Clamp handle positions to view rect for drawing and hit-testing.
        p1s = _clamp_to_view(*p1s_raw)
        p2s = _clamp_to_view(*p2s_raw)

        # --- Start / end point markers (only when inside view) ---
        if _el_ease == 'EASE_IN':
            _p_start = _editor_to_screen(0.0, 0.5, sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
            _p_end = _editor_to_screen(1.0, 1.0, sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
        else:
            _p_start = _editor_to_screen(0.0, 0.0, sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
            _p_end = _editor_to_screen(1.0, 0.5, sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
        _ep_r = 4.0 * size_scale
        if sx0 <= _p_start[0] <= sx1 and sy0 <= _p_start[1] <= sy1:
            _draw_aa_circle(_p_start[0], _p_start[1], _ep_r, C["endpoint_fill"], C["endpoint_outline"])
        if sx0 <= _p_end[0] <= sx1 and sy0 <= _p_end[1] <= sy1:
            _draw_aa_circle(_p_end[0], _p_end[1], _ep_r, C["endpoint_fill"], C["endpoint_outline"])

        # --- Axis guide lines (clipped to view) ---
        _g_amp_bot = _editor_to_screen(_el_amp_x, 0.0, sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
        _g_amp_top = _editor_to_screen(_el_amp_x, 1.0, sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
        _gc = _clip_line_to_rect(_g_amp_bot, _g_amp_top, sx0, sy0, sx1, sy1)
        if _gc:
            _draw_aa_line_strip(_gc, C["elastic_amp_guide"], width=4.0)
        _g_per_l = _editor_to_screen(0.0, _el_per_y, sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
        _g_per_r = _editor_to_screen(1.0, _el_per_y, sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
        _gp = _clip_line_to_rect(_g_per_l, _g_per_r, sx0, sy0, sx1, sy1)
        if _gp:
            _draw_aa_line_strip(_gp, C["elastic_per_guide"], width=4.0)


        # --- Handle circles (drawn at clamped positions, always inside view) ---
        hover_handle = getattr(wm, 'tlfc_hover_handle', '')
        h1_alpha  = 1.0 if hover_handle == 'h1' else 0.92
        h2_alpha  = 1.0 if hover_handle == 'h2' else 0.92
        _draw_aa_circle(p1s[0], p1s[1], h1_radius, C["handle_amp_fill"], (*C["handle_outline"][:3], h1_alpha))
        _draw_aa_circle(p2s[0], p2s[1], h2_radius, C["handle_per_fill"], (*C["handle_outline"][:3], h2_alpha))

        if wm.tlfc_show_handle_labels:
            # --- Labels next to handles, kept inside view ---
            _lbl_sz = min(tab_font, max(8, int(9 * size_scale)))
            _lbl_off = int(7 * size_scale)
            _lbl_h   = _lbl_sz + 2
            _a_text = "Amp: {:.2f}".format(_el_amp)
            _p_text = "Per: {:.3f}".format(_el_per)
            blf.size(0, _lbl_sz)
            _a_w = blf.dimensions(0, _a_text)[0]
            _p_w = blf.dimensions(0, _p_text)[0]
            _ax, _ay = _label_pos(p1s[0], p1s[1], _a_w, _lbl_h, _lbl_off, -4)
            _px, _py = _label_pos(p2s[0], p2s[1], _p_w, _lbl_h, -4, _lbl_off)
            _draw_text(_ax, _ay, _a_text, size=_lbl_sz, color=C["elastic_amp_label"])
            _draw_text(_px, _py, _p_text, size=_lbl_sz, color=C["elastic_per_label"])

    elif sidebar_mode == 'BOUNCE':
        rect = sx0, sy0, sx1, sy1
        points = bounce_samples(max(96, wm.tlfc_samples * 3), wm.tlfc_bounce_ease_mode)
        _draw_speed_overlay(wm, points, rect, C["speed_curve"], zoom, pan_x, pan_y)
        _draw_clipped_curve(points, rect, C["curve_orange"], 4.0, zoom, pan_x, pan_y)
        for point in (points[0], points[-1]):
            x, y = _editor_to_screen(*point, *rect, zoom, pan_x, pan_y)
            if _point_in_rect(x, y, rect):
                _draw_aa_circle(x, y, 4.0 * size_scale, C["endpoint_fill"], C["endpoint_outline"])
        p1s = p2s = None

    else:
        # --- Bezier mode ---
        p0 = (0.0, 0.0)
        h1x, h1y, h2x, h2y = tween.sample(
            'bezier', (wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y), smooth, now,
        )
        handle_values = (h1x, h1y, h2x, h2y)
        p1, p2 = (h1x, h1y), (h2x, h2y)
        p3 = (1.0, 1.0)
        p0s = _editor_to_screen(p0[0], p0[1], sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
        p3s = _editor_to_screen(p3[0], p3[1], sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
        p1s_raw = _editor_to_screen(p1[0], p1[1], sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
        p2s_raw = _editor_to_screen(p2[0], p2[1], sx0, sy0, sx1, sy1, zoom, pan_x, pan_y)
        # Clamp handle screen positions so they and their UI stay inside the view box.
        p1s = _clamp_to_view(*p1s_raw)
        p2s = _clamp_to_view(*p2s_raw)

        # Handle lines: clip from anchor circle to (clamped) handle – always stays inside.
        _hl1 = _clip_line_to_rect(p0s, p1s, sx0, sy0, sx1, sy1)
        if _hl1:
            _draw_aa_line_strip(_hl1, C["handle_line"], width=2.0)
        _hl2 = _clip_line_to_rect(p3s, p2s, sx0, sy0, sx1, sy1)
        if _hl2:
            _draw_aa_line_strip(_hl2, C["handle_line"], width=2.0)

        n = max(48, wm.tlfc_samples * 2)
        handles = p0, p1, p2, p3
        points = [_bezier_point(i / (n - 1), *handles) for i in range(n)]
        rect = sx0, sy0, sx1, sy1
        if wm.tlfc_show_speed:
            endpoints = bezier_endpoint_slope(handles), bezier_endpoint_slope(handles[::-1])
            _draw_speed_overlay(wm, points, rect, C["speed_curve"], zoom, pan_x, pan_y, endpoints)
        _draw_clipped_curve(points, rect, C["curve_orange"], 4.0, zoom, pan_x, pan_y)


        # --- Start / end point markers (only when anchor is inside view) ---
        _ep_r = 4.0 * size_scale
        if sx0 <= p0s[0] <= sx1 and sy0 <= p0s[1] <= sy1:
            _draw_aa_circle(p0s[0], p0s[1], _ep_r, C["endpoint_fill"], C["endpoint_outline"])
        if sx0 <= p3s[0] <= sx1 and sy0 <= p3s[1] <= sy1:
            _draw_aa_circle(p3s[0], p3s[1], _ep_r, C["endpoint_fill"], C["endpoint_outline"])

        # --- Handle circles (always drawn at clamped positions, always inside view) ---
        hover_handle = getattr(wm, 'tlfc_hover_handle', '')
        h1_alpha  = 1.0 if hover_handle == 'h1' else 0.92
        h2_alpha  = 1.0 if hover_handle == 'h2' else 0.92
        _draw_aa_circle(p1s[0], p1s[1], h1_radius, C["handle_amp_fill"], (*C["handle_outline"][:3], h1_alpha))
        _draw_aa_circle(p2s[0], p2s[1], h2_radius, C["handle_per_fill"], (*C["handle_outline"][:3], h2_alpha))

        if wm.tlfc_show_handle_labels:
            # --- Labels for handle values, kept inside view ---
            _lbl_sz  = min(tab_font, max(8, int(9 * size_scale)))
            _lbl_off = int(7 * size_scale)
            _lbl_h   = _lbl_sz + 2
            _h1_text = f"({h1x:.2f}, {h1y:.2f})"
            _h2_text = f"({h2x:.2f}, {h2y:.2f})"
            blf.size(0, _lbl_sz)
            _h1_w = blf.dimensions(0, _h1_text)[0]
            _h2_w = blf.dimensions(0, _h2_text)[0]
            _h1x, _h1y = _label_pos(p1s[0], p1s[1], _h1_w, _lbl_h, _lbl_off, -4)
            _h2x, _h2y = _label_pos(p2s[0], p2s[1], _h2_w, _lbl_h, -_h2_w - _lbl_off, _lbl_off)
            _draw_text(_h1x, _h1y, _h1_text, size=_lbl_sz, color=C["bezier_h1_label"])
            _draw_text(_h2x, _h2y, _h2_text, size=_lbl_sz, color=C["bezier_h2_label"])

    def absolute(rect):
        xa, ya, xb, yb = rect
        return region.x + xa, region.y + ya, region.x + xb, region.y + yb

    buttons = []

    def add_button(rect, op, kwargs):
        token = _button_token(op, kwargs)
        buttons.append({"rect": absolute(rect), "op": op, "kwargs": kwargs, "id": token})
        return "pressed" if pressed_token == token else "hover" if hover_token == token else "normal"

    for button in _pending_tab_buttons:
        add_button(button["rect_local"], button["op"], button["kwargs"])

    def draw_button(rect, op, kwargs, label, kind="default"):
        state = add_button(rect, op, kwargs)
        fill, border, text = _button_state_colors(kind, state, colors=C)
        _draw_rect(*rect, fill)
        if op == "apply":
            xa, ya, xb, yb = rect
            _draw_aa_line_strip([(xa, ya), (xb, ya), (xb, yb), (xa, yb), (xa, ya)], border, width=1.0)
        icon = kwargs['mode'] if op == 'interp' else kind if op == 'toggle_auto' else op
        _draw_button_label(rect, label, icon, tab_font, text)

    if compact:
        available_rows = (sy1 - body_bottom + gap) // (row_h + gap)
        if available_rows <= 1:
            controls = [[button for row in controls for button in row]]
        elif available_rows == 2:
            controls = [controls[0] + controls[1], controls[2]]
    by = sy1 if compact else sy0 - gap
    for row in controls:
        cell_w = (controls_right - controls_left - gap * (len(row) - 1)) / len(row)
        for i, button in enumerate(row):
            bx = controls_left + i * (cell_w + gap)
            kind = "default"
            if button["op"] == "toggle_auto":
                kind = "auto_on" if wm.tlfc_auto_apply else "auto_off"
            draw_button((bx, by - row_h, bx + cell_w, by), button["op"], button["kwargs"], button["label"], kind)
        by -= row_h + gap

    presets_rect = None
    max_row = 0
    if shows_presets:
        bx0, bx1 = divider_x + pad, x1 - pad
        presets_rect = absolute((bx0, body_bottom, bx1, layout_top))
        presets = _load_presets()
        cols = max(1, int((bx1 - bx0 + gap) // (tile + gap)))
        rows = max(0, int((layout_top - body_bottom + gap) // (tile + gap)))
        max_row = max(0, math.ceil(len(presets) / cols) - rows) if rows else 0
        dock.preset_row = min(dock.preset_row, max_row)
        start = dock.preset_row * cols
        for idx, preset in enumerate(presets[start:start + cols * rows], start):
            row, col = divmod(idx - start, cols)
            tx0 = bx0 + col * (tile + gap)
            ty1 = layout_top - row * (tile + gap)
            tx1, ty0 = tx0 + tile, ty1 - tile
            state = add_button((tx0, ty0, tx1, ty1), "preset_apply", {"idx": idx})
            _draw_preset_tile(tx0, ty0, tx1, ty1, preset, size_scale, colors=C)
            if state != "normal":
                outline = _button_state_colors("preset", state, colors=C)[1]
                _draw_aa_line_strip([(tx0, ty0), (tx1, ty0), (tx1, ty1), (tx0, ty1), (tx0, ty0)],
                                    outline, width=3.0 if state == "pressed" else 2.0)

    sep_hover = wm.tlfc_hover_divider
    _draw_aa_line_strip([(divider_x, body_bottom), (divider_x, layout_top)],
                        C["panel_border_hover" if sep_hover else "panel_border"], width=3.0 if sep_hover else 1.5)
    draw_button((x0 + pad, pad, x1 - pad, apply_top), "apply", {},
                _t(wm, "button.apply_curve", "APPLY CURVE"), "apply")
    ui_map[area_ptr] = {
        "panel_rect_abs": absolute((x0, y0, x1, y1)),
        "rect_abs": absolute((sx0, sy0, sx1, sy1)),
        "view": view,
        "mode": sidebar_mode,
        "handle_values": handle_values,
        "h1_abs": (region.x + p1s[0], region.y + p1s[1]) if p1s else None,
        "h2_abs": (region.x + p2s[0], region.y + p2s[1]) if p2s else None,
        "divider_abs": absolute((divider_x - sep_hit, body_bottom, min(x1, divider_x + sep_hit), layout_top)),
        "divider_x": region.x + divider_x,
        "split_limits": (min_left, min_right),
        "presets_rect_abs": presets_rect,
        "preset_last_row": max_row,
        "buttons_abs": buttons,
    }
    gpu.state.blend_set('NONE')


# ---------- Redraw timer ----------
