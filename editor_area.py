"""Blender editor regions, area sessions, and canvas input routing."""

import json
import math
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

import bpy

from .config import (
    ADDON_MODULE_KEY, EDITOR_UI_KEY, HANDLE_HIT_RADIUS_PX, REDRAW_LAST_INTERVAL_KEY,
    REDRAW_LAST_TICK_KEY, REDRAW_LOAD_EWMA_KEY, TLFC_PROPERTY_DEFAULTS, TLFC_PROPERTY_RANGES,
    TLFC_UI_NUMBERS, _clamp01, _clamp_prop, _pref_bool, _pref_float, _prop_default,
    _prop_range, _t, _unit_to_prop,
)

_window_inputs = {}


DEFAULT_SPLIT = 0.65
STAGGER_HANDLES = ("tlfc_stagger_h1x", "tlfc_stagger_h1y", "tlfc_stagger_h2x", "tlfc_stagger_h2y")
TOOLTIP_DELAY = 0.5
CONTROL_ROWS = 3


def compact_canvas(width, height, scale):
    # Wide, short areas put the controls beside the graph instead of under it.
    return width >= 220 and height < max(190, 170 * scale)


def compact_controls_width(width, height, scale):
    if height < 64:
        return min(width * 0.72, max(155, 260 * scale))
    return min(width * 0.52, max(155, 210 * scale))


def canvas_metrics(width, height, scale):
    pad = min(12, width / 10)
    gap = max(3, int(4 * scale))
    apply_h = max(22, min(int(26 * scale), int(height * 0.09)))
    row_h = max(16, int(20 * scale))
    tab_h = max(14, int(16 * scale))
    compact = compact_canvas(width, height, scale)
    if compact:
        pad, gap = 6, 3
        apply_h, row_h, tab_h = 20, 16, 15
        if height < 80:
            pad, gap = 3, 2
            apply_h, row_h, tab_h = 13, 12, 11
    top = height - (4 if compact else max(6, int(8 * scale)))
    body_bottom = pad + apply_h + gap
    if not compact and top - body_bottom < (CONTROL_ROWS + 1) * (row_h + gap) + 64:
        row_h, gap = 16, 3
    graph_bottom = body_bottom if compact else body_bottom + CONTROL_ROWS * (row_h + gap) + gap
    graph_top = max(top - tab_h - gap, graph_bottom + 1)
    return pad, gap, apply_h, row_h, tab_h, top, body_bottom, graph_bottom, graph_top


def preset_metrics(width, scale, pad):
    tile = max(38, int(46 * scale))
    return tile, min(200, width * 0.60), tile + 2 * pad


def preset_grid(width, height, count, tile, gap):
    """(cols, tile_w, tile_h): the biggest tiles that show every preset, filling the width.

    Falls back to minimum-height rows that scroll when even the smallest tiles don't fit.
    """
    best = None
    for cols in range(1, max(1, count) + 1):
        tile_w = (width - gap * (cols - 1)) / cols
        if tile_w < tile:
            break
        rows = max(1, math.ceil(count / cols))
        tile_h = min(tile_w, (height - gap * (rows - 1)) / rows, 3 * tile)
        # Skip very wide strips; another column count gives a better preview.
        if tile_h >= tile and tile_w <= 2 * tile_h and (best is None or tile_h > best[2]):
            best = cols, tile_w, tile_h
    if best:
        return best
    cols = max(1, int((width + gap) // (tile + gap)))
    tile_w = (width - gap * (cols - 1)) / cols
    if height < tile:
        return cols, tile_w, tile
    # Whole rows that fill the height exactly, so no strip is left under the last row.
    rows = int((height + gap) // (tile + gap))
    return cols, tile_w, min(1.3 * tile_w, (height - gap * (rows - 1)) / rows)


def square_divider(width, height, scale):
    pad, *_, graph_bottom, graph_top = canvas_metrics(width, height, scale)
    controls = compact_controls_width(width, height, scale) + 4 if compact_canvas(width, height, scale) else 0
    return graph_top - graph_bottom + 2 * pad + controls


class GraphTween:
    duration = 0.15

    def __init__(self):
        self.reset()

    def reset(self):
        self._tracks = {}

    def _value(self, track, now):
        start, target, since = track
        t = min(1.0, max(0.0, (now - since) / self.duration))
        weight = t * t * (3.0 - 2.0 * t)
        return tuple(a + (b - a) * weight for a, b in zip(start, target))

    def snap(self, key, target, now):
        self._tracks[key] = (target, target, now)

    def sample(self, key, target, enabled, now):
        track = self._tracks.get(key)
        if not enabled or track is None:
            self.snap(key, target, now)
            return target
        if target != track[1]:
            track = self._tracks[key] = (self._value(track, now), target, now)
        return self._value(track, now)

    def active(self, now=None):
        now = time.perf_counter() if now is None else now
        return any(start != target and now - since < self.duration
                   for start, target, since in self._tracks.values())


SOURCE_TYPES = {'DOPESHEET_EDITOR', 'GRAPH_EDITOR'}
TREE_ID = 'TLFC_NT_curve_editor'


class TLFC_NT_curve_editor(bpy.types.NodeTree):
    # Blender exposes custom node subtypes, not registration of new top-level spaces.
    bl_idname = TREE_ID
    bl_label = 'Bezier Curve Editor'
    bl_icon = 'IPO_BEZIER'


@dataclass
class Dock:
    window: int
    screen: int
    area: int
    source: int
    previous_type: str
    drag: str | None = None
    split: float = DEFAULT_SPLIT
    fit_on_draw: bool = False
    preset_row: int = 0
    tween: GraphTween = field(default_factory=GraphTween)
    hover_id: str = ""
    hover_since: float = 0.0
    # Stagger tab preview: (first, last) frame of each selected object or bone, in channel order.
    stagger_spans: list = field(default_factory=list)
    stagger_checked: float = 0.0
    # Window position on the Bezier curve under the pointer, where a double-click adds a point.
    curve_hover: tuple | None = None

    def animating(self, now):
        """A preset ball is moving, or a tooltip is about to appear."""
        return self.hover_id.startswith("preset:") or (
            bool(self.hover_id) and now - self.hover_since < TOOLTIP_DELAY + 0.1)


_docks = {}


def is_curve_editor(area):
    return area is not None and area.type == 'NODE_EDITOR' and area.ui_type == TREE_ID


def active_dock(context):
    if not is_curve_editor(context.area) or not context.window or not context.screen:
        return None
    dock = _docks.get(context.area.as_pointer())
    if dock and (dock.window, dock.screen) == (context.window.as_pointer(), context.screen.as_pointer()):
        return dock
    return None


def settings_for_dock(wm, dock):
    return wm.tlfc_editor_states.get(str(dock.area)) if dock else None


_last_area = None  # Area pointer of the curve editor the user last worked in.

# The curve itself, as opposed to view and display settings.
CURVE_STATE = ("tlfc_sidebar_mode", "tlfc_h1x", "tlfc_h1y", "tlfc_h2x", "tlfc_h2y",
               "tlfc_elastic_amplitude", "tlfc_elastic_period", "tlfc_elastic_ease_mode",
               "tlfc_bounce_ease_mode", "tlfc_points") + STAGGER_HANDLES + (
               "tlfc_stagger_align", "tlfc_stagger_range", "tlfc_stagger_frames")


def _set_curve(state, values):
    for name, value in values.items():
        if name in CURVE_STATE:
            try:
                setattr(state, name, value)
            except (TypeError, ValueError):
                pass  # A file from another version may hold a value this one doesn't know.


def _saved_curve(scene):
    try:
        values = json.loads(scene.tlfc_saved_curve or "{}")
    except ValueError:
        return {}
    return values if isinstance(values, dict) else {}


def _dock_for_source(context):
    """From a Dope Sheet or Graph Editor (Alt+E, F3): the editor docked to it, else the last one used."""
    area = context.area
    if area is not None:
        for dock in _docks.values():
            if dock.source == area.as_pointer():
                return dock
    return _docks.get(_last_area)


def editor_settings(context):
    wm = context.window_manager
    dock = active_dock(context) if is_curve_editor(context.area) else _dock_for_source(context)
    return settings_for_dock(wm, dock) or wm


def remember_curve(wm):
    """Store the last-used editor's curve on its scene, which is saved in the .blend.

    The WindowManager can't hold it: Blender keeps the running one when a file opens.
    """
    dock = _docks.get(_last_area)
    state = settings_for_dock(wm, dock)
    window = next((w for w in wm.windows if dock and w.as_pointer() == dock.window), None)
    if state and window:
        window.scene.tlfc_saved_curve = json.dumps({name: getattr(state, name) for name in CURVE_STATE})


def _header_height(area, ui_scale):
    return max((r.height for r in area.regions if r.type == 'HEADER' and r.height > 1),
               default=round(28 * ui_scale))


def _split_spec(area, ui_scale, size):
    """Leave enough room to keep using the host editor after splitting."""
    header = _header_height(area, ui_scale)
    viewport_height = area.height - header
    divider = square_divider(area.width, viewport_height, size)
    min_width = round(288 * min(ui_scale, 1.5))
    min_height = round(250 * min(ui_scale, 1.5))
    host_min = max(160 * ui_scale, 0.42 * area.width)
    available = area.width - host_min
    if area.height < min_height or available < min_width:
        return None
    width = round(min(available, max(min_width, divider / DEFAULT_SPLIT)))
    preset_min = max(38, int(46 * size)) + 24
    return width, max(0, divider + preset_min - width)


def _split_host(context):
    source = context.area
    if source.ui_type == 'TIMELINE':
        # Split the Timeline itself; never take space from the editor above it.
        return source, 'VERTICAL', 0.75
    ui_scale = context.preferences.system.ui_scale
    size = context.window_manager.tlfc_display_size
    choices = []
    for area in context.screen.areas:
        if is_curve_editor(area) or (area != source and area.type in {'PROPERTIES', 'OUTLINER'}):
            continue
        spec = _split_spec(area, ui_scale, size)
        if spec:
            width, loss = spec
            dx = abs(area.x + area.width - source.x - source.width)
            dy = max(area.y - source.y - source.height, source.y - area.y - area.height, 0)
            choices.append(((loss > width * 0.25, area != source, dx + dy, loss), area, width))
    best = min(choices, key=lambda item: item[0], default=None)
    if best and not best[0][0]:
        _, host, width = best
        return host, 'VERTICAL', 1.0 - width / host.width

    # After the right-hand column is full width, stack another editor there
    # instead of shrinking the rest of the workspace into narrow slivers.
    stacks = []
    for area in context.screen.areas:
        if not is_curve_editor(area) or area.height < 500 * ui_scale:
            continue
        height = area.height // 2 - _header_height(area, ui_scale)
        divider = square_divider(area.width, height, size)
        delta = max(0, divider + 75 * size - area.width, min(200, area.width * 0.6) - divider)
        stacks.append((delta, area))
    if stacks:
        loss, host = min(stacks, key=lambda item: (item[0], -item[1].height))
        if not best or loss < best[0][-1]:
            return host, 'HORIZONTAL', 0.5
    if best:
        _, host, width = best
        return host, 'VERTICAL', 1.0 - width / host.width
    return None, None, None


def open_dock(context):
    if context.screen.show_fullscreen:
        return None
    source = context.area
    host, direction, factor = _split_host(context)
    if host is None:
        return None
    host_dock = _docks.get(host.as_pointer())
    if direction == 'HORIZONTAL' and host_dock is None:
        sync_docks(context.window_manager, context.window)
        host_dock = _docks.get(host.as_pointer())
    host_type = host_dock.previous_type if host_dock else host.ui_type
    previous = {area.as_pointer() for area in context.screen.areas}
    with context.temp_override(area=host, region=None):
        result = bpy.ops.screen.area_split(direction=direction, factor=factor)
    if 'FINISHED' not in result:
        return None
    new = next((area for area in context.screen.areas if area.as_pointer() not in previous), None)
    if new is None:
        return None
    if direction == 'HORIZONTAL':
        right = new
        if host_dock:
            host_dock.fit_on_draw = True
    else:
        # RNA geometry is not refreshed until Blender lays out the new screen.
        # A vertical split allocates the smaller side as the new area.
        left, right = (host, new) if factor > 0.5 else (new, host)
        if source == host and right == host:
            for dock in _docks.values():
                if dock.source == source.as_pointer():
                    dock.source = left.as_pointer()
            source = left
    right.ui_type = TREE_ID
    _bind_dock(context.window, right, source, host_type, context.window_manager, fit=True)
    return right


def _bind_dock(window, area, source, previous_type, wm, *, fit=False):
    area.spaces.active.show_region_header = True
    hide_side_regions(area)
    dock = Dock(window.as_pointer(), window.screen.as_pointer(), area.as_pointer(),
                source.as_pointer() if source else 0, previous_type, fit_on_draw=fit)
    states = wm.tlfc_editor_states
    state = states.add()
    state.name = str(dock.area)
    state.tlfc_display_size = wm.tlfc_display_size
    # Start from the curve in use, else the one saved in the file, not the default.
    last = settings_for_dock(wm, _docks.get(_last_area))
    _set_curve(state, {name: getattr(last, name) for name in CURVE_STATE} if last else _saved_curve(window.scene))
    _docks[dock.area] = dock
    area.tag_redraw()
    return dock


def _nearest_source(screen, area):
    def distance(other):
        dx = max(other.x - area.x - area.width, area.x - other.x - other.width, 0)
        dy = max(other.y - area.y - area.height, area.y - other.y - other.height, 0)
        return dx * dx + dy * dy, other.type != 'GRAPH_EDITOR'

    return min((other for other in screen.areas if other.type in SOURCE_TYPES), key=distance, default=None)


def _forget(dock, wm):
    _docks.pop(dock.area, None)
    index = wm.tlfc_editor_states.find(str(dock.area))
    if index >= 0:
        wm.tlfc_editor_states.remove(index)


def sync_docks(wm, window):
    """Adopt areas switched from the native selector; forget closed/switched areas."""
    screen = window.screen
    window_id, screen_id = window.as_pointer(), screen.as_pointer()
    areas = {area.as_pointer(): area for area in screen.areas if is_curve_editor(area)}
    for dock in list(_docks.values()):
        if (dock.window, dock.screen) == (window_id, screen_id) and dock.area not in areas:
            _forget(dock, wm)
    for pointer, area in areas.items():
        dock = _docks.get(pointer)
        if not dock:
            previous = next((space.type for space in list(area.spaces)[1:]
                             if space.type not in {'NODE_EDITOR', 'EMPTY'}), 'VIEW_3D')
            _bind_dock(window, area, _nearest_source(screen, area), previous, wm)
        elif (dock.window, dock.screen) != (window_id, screen_id):
            # A workspace screen can be moved to another Blender window.
            dock.window, dock.screen, dock.drag = window_id, screen_id, None
        hide_side_regions(area)
    return areas


def prune_docks(wm, window_ids):
    for dock in list(_docks.values()):
        if dock.window not in window_ids:
            _forget(dock, wm)
    return set(_docks)


def hide_side_regions(area):
    space = area.spaces.active
    if space.show_region_toolbar:
        space.show_region_toolbar = False
    if space.show_region_ui:
        space.show_region_ui = False
    if space.overlay.show_overlays:
        space.overlay.show_overlays = False


def reset_docks(wm, *, restore=False):
    if restore:
        for screen in bpy.data.screens:
            for area in screen.areas:
                dock = _docks.get(area.as_pointer())
                if dock and is_curve_editor(area):
                    area.ui_type = dock.previous_type
    _docks.clear()
    if wm and hasattr(wm, 'tlfc_editor_states'):
        wm.tlfc_editor_states.clear()


@contextmanager
def animation_context(context):
    if not is_curve_editor(context.area):
        yield context
        return
    dock = active_dock(context)
    source = next((area for area in context.screen.areas
                   if dock and area.as_pointer() == dock.source and area.type in SOURCE_TYPES), None)
    if source is None:
        source = _nearest_source(context.screen, context.area)
        if source and dock:
            dock.source = source.as_pointer()
    if source is None:
        yield None
        return
    region = next((region for region in source.regions if region.type == 'WINDOW'), None)
    with context.temp_override(area=source, region=region):
        yield context


def _graph_frame(x0, y0, x1, y1):
    """Fit the unit square in a rectangular viewport without stretching either axis."""
    return (x0 + x1) * 0.5, (y0 + y1) * 0.5, max(1e-8, min(x1 - x0, y1 - y0))


def _editor_to_screen(nx, ny, sx0, sy0, sx1, sy1, zoom, pan_x, pan_y):
    cx, cy, scale = _graph_frame(sx0, sy0, sx1, sy1)
    return (cx + ((nx - 0.5) * zoom + pan_x) * scale,
            cy + ((ny - 0.5) * zoom + pan_y) * scale)


def _screen_to_editor(px, py, sx0, sy0, sx1, sy1, zoom, pan_x, pan_y):
    cx, cy, scale = _graph_frame(sx0, sy0, sx1, sy1)
    return (0.5 + ((px - cx) / scale - pan_x) / zoom,
            0.5 + ((py - cy) / scale - pan_y) / zoom)


def _constrain_handle(which, x, y):
    # Clamp time without limiting overshoot on the value axis.
    return _clamp01(x), y


def _snap_edge(x, y, threshold):
    sx, sy = x, y
    for edge in (0.0, 1.0):
        if abs(sx - edge) <= threshold:
            sx = edge
        if abs(sy - edge) <= threshold:
            sy = edge
    return sx, sy


def _snap_grid(x, y, subdiv):
    if subdiv <= 0:
        return x, y
    step = 1.0 / float(subdiv)
    return round(x / step) * step, round(y / step) * step


def _point_in_rect(px, py, rect):
    x0, y0, x1, y1 = rect
    return x0 <= px <= x1 and y0 <= py <= y1


def _normalize_elastic_ease_mode(value):
    return 'EASE_IN' if str(value) == 'EASE_IN' else 'EASE_OUT'


def _reset_ui_state(wm):
    wm.tlfc_hover_sidebar = False
    wm.tlfc_hover_divider = False
    wm.tlfc_hover_button = ""
    wm.tlfc_pressed_button = ""
    wm.tlfc_hover_handle = ""


def _tag_redraw_dopesheet():
    for manager in bpy.data.window_managers:
        for window in manager.windows:
            for area in window.screen.areas:
                if area.type in SOURCE_TYPES or is_curve_editor(area):
                    area.tag_redraw()


def _invoke_overlay_button(context, op, kwargs, event):
    wm = editor_settings(context)
    # Python calls skip the undo stack unless asked; keyframe edits must be undoable.
    undo = 'EXEC_DEFAULT', True
    if op == "zoom":
        bpy.ops.tlfc.editor_zoom(mode=kwargs.get("mode", "CENTER"))
    elif op == "preset_save":
        bpy.ops.tlfc.save_preset()
    elif op == "preset_apply":
        bpy.ops.tlfc.use_preset('INVOKE_DEFAULT', True, idx=int(kwargs['idx']), delete=event.shift)
    elif op == "toggle_auto":
        wm.tlfc_auto_apply = not wm.tlfc_auto_apply
    elif op == "apply":
        handles = 'FIRST' if event.alt else 'SECOND' if event.ctrl else 'BOTH'
        bpy.ops.tlfc.apply_curve(*undo, handles=handles)
    elif op == "interp":
        bpy.ops.tlfc.set_interpolation(*undo, mode=kwargs.get("mode", "LINEAR"))
    elif op == "mirror":
        bpy.ops.tlfc.mirror_curve(*undo)
    elif op == "reset":
        bpy.ops.tlfc.reset_curve(*undo)
    elif op == "read":
        bpy.ops.tlfc.read_curve()
    elif op == "stagger":
        bpy.ops.tlfc.stagger_keys(*undo)
    elif op == "stagger_align":
        wm.tlfc_stagger_align = kwargs["mode"]
    elif op == "stagger_range":
        if kwargs["mode"] == 'FRAMES' and wm.tlfc_stagger_range == 'FRAMES':
            bpy.ops.tlfc.stagger_frames('INVOKE_DEFAULT')  # Second click: type the frame count.
        wm.tlfc_stagger_range = kwargs["mode"]
    elif op == "toggle_speed":
        wm.tlfc_show_speed = not wm.tlfc_show_speed
    elif op == "set_mode":
        wm.tlfc_sidebar_mode = kwargs.get("mode", "BEZIER")


_BUTTON_HINTS = {
    "apply": "Apply the curve to the selected keyframe segments  ·  Alt: first handle only  ·  Ctrl: second handle only",
    "mirror": "Mirror the curve (Bezier) or swap Ease In and Ease Out (Elastic, Bounce)",
    "read": "Copy the curve from the selected keyframe segment",
    "reset": "Reset this tab's curve to its default",
    "interp:LINEAR": "Set the selected keys to Linear interpolation",
    "interp:CONSTANT": "Set the selected keys to Constant interpolation",
    "preset_save": "Save the current curve as a preset",
    "stagger": ("Move the selected keys of each object or bone along the stagger curve, "
                "in channel list order"),
    "set_mode:STAGGER": "Stagger: offset objects and bones in time along a curve",
    "stagger_align:FIRST": "Line up each item's first selected key on the curve",
    "stagger_align:LAST": "Line up each item's last selected key on the curve",
    "stagger_range:SELECTION": "Spread over the length of the selected keys",
    "stagger_range:FRAMES": "Spread over a set number of frames  ·  Click again to type the number",
    "zoom:CENTER": "Reset zoom and pan",
    "set_mode:BEZIER": "Bezier: shape the ease with two handles",
    "set_mode:ELASTIC": "Elastic: overshoot and settle like a spring",
    "set_mode:BOUNCE": "Bounce: drop and bounce to rest",
    "toggle_speed": "Show or hide the speed of the curve over time",
}
_HANDLE_HINTS = {
    'POINT': "Drag to move the point  ·  Double-click or X: remove it  ·  Ctrl: snap to grid",
    'POINT_HANDLE': "Drag to shape the curve through the point  ·  Alt: break the tangent  ·  Ctrl: snap to grid",
    'STAGGER': "Drag to shape the spacing between items  ·  Alt: mirror the other handle  ·  Ctrl: snap",
    'BEZIER': "Drag to shape the curve  ·  Alt: mirror the other handle  ·  Ctrl: snap to grid  ·  Shift: snap to edges",
    'h1': "Drag up or down to set the overshoot amplitude  ·  Ctrl: snap to grid",
    'h2': "Drag sideways to set the oscillation period  ·  Ctrl: snap to grid",
}


def canvas_hint(wm, button_id, handle, over_divider, in_graph, can_place, in_presets, on_curve=False):
    """Status-bar text for what is under the pointer, so hidden shortcuts are findable."""
    if button_id.startswith("preset:"):
        from .curve_ops import _load_presets
        presets, idx = _load_presets(), int(button_id[7:])
        name = presets[idx]["name"] if idx < len(presets) else ""
        return _t("{name}  ·  Click: use  ·  Shift+Click: delete  ·  Right-click: rename and color").format(name=name)
    if button_id == "toggle_auto":
        return _t("Auto Apply is ON: curve edits change the selected keys immediately" if wm.tlfc_auto_apply
                  else "Auto Apply is OFF: curve edits change the keys only when you press Apply Curve")
    if button_id:
        return _t(_BUTTON_HINTS.get(button_id, "")) or None
    if handle and wm.tlfc_sidebar_mode == 'BEZIER' and handle[0] in 'plr' and handle[1:].isdigit():
        return _t(_HANDLE_HINTS['POINT' if handle[0] == 'p' else 'POINT_HANDLE'])
    if handle:
        mode = wm.tlfc_sidebar_mode
        return _t(_HANDLE_HINTS[mode if mode in {'BEZIER', 'STAGGER'} else handle])
    if over_divider:
        return _t("Drag to resize the preset column; drag it fully right to hide it")
    if on_curve:
        return _t("Double-click: add a point here  ·  Middle-drag: pan  ·  Wheel: zoom")
    if in_graph:
        return _t("Click: move the nearest handle here  ·  Middle-drag: pan  ·  Wheel: zoom" if can_place
                  else "Middle-drag: pan  ·  Wheel: zoom")
    if in_presets:
        return _t("Wheel: scroll presets")
    return None


def redraw_timer():
    ns = bpy.app.driver_namespace
    now = time.perf_counter()
    prev_tick = ns.get(REDRAW_LAST_TICK_KEY)
    expected_interval = float(ns.get(REDRAW_LAST_INTERVAL_KEY, 0.2))
    load_ewma = float(ns.get(REDRAW_LOAD_EWMA_KEY, 1.0))

    if isinstance(prev_tick, (int, float)):
        dt = max(0.0, now - float(prev_tick))
        if expected_interval > 1e-5:
            # Runtime interval inflation is a useful proxy for render/GPU pressure.
            ratio = dt / expected_interval
            load_ewma = (load_ewma * 0.85) + (ratio * 0.15)
    ns[REDRAW_LAST_TICK_KEY] = now

    context = bpy.context
    wm = context.window_manager
    busy = False
    has_areas = False
    if wm:
        windows = {window.as_pointer(): window for window in wm.windows}
        for window_id in _window_inputs.keys() - windows.keys():
            _window_inputs.pop(window_id)
        for window in windows.values():
            areas = sync_docks(wm, window)
            if areas:
                has_areas = True
                _start_canvas_input(context, window)
            for area in areas.values():
                with context.temp_override(window=window, area=area, region=None):
                    dock = active_dock(context)
                state = settings_for_dock(wm, dock)
                if state and state.tlfc_sidebar_mode == 'STAGGER' and now - dock.stagger_checked > 0.4:
                    # The preview follows the key selection, which changes outside this editor.
                    dock.stagger_checked = now
                    spans = _stagger_spans(context, window, area)
                    if spans != dock.stagger_spans:
                        dock.stagger_spans = spans
                        area.tag_redraw()
                # Input events already redraw; only tweens, preset balls and tooltips need frames.
                if dock.tween.active(now) or dock.animating(now):
                    busy = True
                    area.tag_redraw()
        valid_areas = prune_docks(wm, windows)
        ui_map = ns.get(EDITOR_UI_KEY, {})
        for pointer in ui_map.keys() - valid_areas:
            ui_map.pop(pointer)

    heavy_load = load_ewma >= _pref_float('tlfc_redraw_load_threshold', _prop_default('tlfc_redraw_load_threshold'))
    if not has_areas:
        interval = 0.25
    elif busy:
        interval = 0.04 if heavy_load else 0.016
    else:
        interval = 0.35 if heavy_load else 0.2
    ns[REDRAW_LAST_INTERVAL_KEY] = interval
    ns[REDRAW_LOAD_EWMA_KEY] = load_ewma
    return interval


def _draw_source_button(self, setting):
    if not _pref_bool(setting, _prop_default(setting)):
        return
    self.layout.operator("tlfc.toggle_editor_mode", text="", icon='IPO_BEZIER')


def draw_tlfc_timeline_header(self, context):
    _draw_source_button(self, "tlfc_show_timeline_header_button")


def _stagger_spans(context, window, area):
    from .curve_ops import stagger_groups
    try:
        with context.temp_override(window=window, area=area, region=None):
            return [(first, last) for _curves, first, last in stagger_groups(context)]
    except (RuntimeError, AttributeError):
        return []


def draw_key_menu_items(self, _context):
    self.layout.separator()
    self.layout.operator("tlfc.apply_curve")
    self.layout.operator("tlfc.stagger_keys")


_keymaps = []


def draw_tlfc_graph_header(self, context):
    _draw_source_button(self, "tlfc_show_graph_header_button")


class TLFC_OT_toggle_editor_mode(bpy.types.Operator):
    bl_idname = "tlfc.toggle_editor_mode"
    bl_label = "Open Bezier Curve Editor"

    @classmethod
    def poll(cls, context):
        return bool(context.area and context.area.type in SOURCE_TYPES)

    def execute(self, context):
        if open_dock(context) is None:
            self.report({'WARNING'}, 'Not enough space to split this workspace')
            return {'CANCELLED'}
        _start_canvas_input(context, context.window)
        return {'FINISHED'}


def _start_canvas_input(context, window):
    if window.as_pointer() not in _window_inputs:
        with context.temp_override(window=window, area=None, region=None):
            bpy.ops.tlfc.mouse_edit_curve('INVOKE_DEFAULT')


class TLFC_OT_mouse_edit_curve(bpy.types.Operator):
    bl_idname = "tlfc.mouse_edit_curve"
    bl_label = "Bezier Curve Canvas Input"
    bl_options = {'INTERNAL'}

    _dock = None
    _cursor = None
    _click_origin = None
    _grab_offset = (0.0, 0.0)
    _drag_start = None
    _segments = None
    _hint = None

    @property
    def _drag(self):
        return self._dock.drag

    @_drag.setter
    def _drag(self, value):
        self._dock.drag = value

    def _freeze_view(self, wm, view):
        # Continuous gestures begin at the displayed transform, not a pending zoom target.
        wm.tlfc_view_zoom, wm.tlfc_view_pan_x, wm.tlfc_view_pan_y = view
        view = wm.tlfc_view_zoom, wm.tlfc_view_pan_x, wm.tlfc_view_pan_y
        self._dock.tween.snap('view', view, time.perf_counter())
        return view

    def _set_modal_cursor(self, context, cursor):
        if self._cursor == cursor:
            return
        try:
            if cursor:
                context.window.cursor_modal_set(cursor)
            else:
                context.window.cursor_modal_restore()
            self._cursor = cursor
        except Exception:
            self._cursor = None

    def _clear_modal_cursor(self, context):
        if self._cursor is None:
            return
        try:
            context.window.cursor_modal_restore()
        except Exception:
            pass
        self._cursor = None

    def invoke(self, context, event):
        self._window_id = context.window.as_pointer()
        if self._window_id in _window_inputs:
            return {'CANCELLED'}
        self._token = object()
        _window_inputs[self._window_id] = self._token
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _leave_canvas(self, context):
        if self._dock:
            self._dock.curve_hover = None
            state = settings_for_dock(context.window_manager, self._dock)
            if state:
                _reset_ui_state(state)
            self._drag = None
        self._dock = None
        self._click_origin = self._drag_start = None
        self._finish_auto_apply()
        self._clear_modal_cursor(context)
        self._show_hint(context, None)

    def _show_hint(self, context, text):
        if text != self._hint and context.workspace:
            self._hint = text
            context.workspace.status_text_set(text)

    def _finish_auto_apply(self):
        # Auto-apply edits keys directly while dragging; record them as one undo step.
        if self._segments is not None:
            self._segments = None
            bpy.ops.ed.undo_push(message="Apply Curve")

    def _begin_drag(self, wm, handle, mx, my, slop, ui, *, grab_existing=True):
        self._freeze_view(wm, ui['view'])
        self._drag = handle
        if grab_existing:
            self._drag_start = mx, my, slop
            hx, hy = ui['handles_abs'][handle]
            self._grab_offset = hx - mx, hy - my
        else:
            self._drag_start = None
            self._grab_offset = (0, 0)

        # Rebase on the picture under the pointer, not on the old tween destination.
        values = ui['handle_values']
        if wm.tlfc_sidebar_mode == 'ELASTIC':
            wm.tlfc_elastic_amplitude, wm.tlfc_elastic_period = values
            track = 'elastic'
            values = wm.tlfc_elastic_amplitude, wm.tlfc_elastic_period
        elif wm.tlfc_sidebar_mode == 'STAGGER':
            for name, value in zip(STAGGER_HANDLES, values):
                setattr(wm, name, value)
            track = 'stagger'
        else:
            wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y = values
            track = 'bezier'
            values = wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y
        self._dock.tween.snap(track, values, time.perf_counter())

    def _move_handle(self, context, event, area, ui, handle, *, direct=True):
        wm = editor_settings(context)
        dx, dy = self._grab_offset if direct else (0.0, 0.0)
        nx, ny = _screen_to_editor(event.mouse_x + dx, event.mouse_y + dy, *ui['rect_abs'], *ui['view'])
        if wm.tlfc_sidebar_mode == 'STAGGER':
            scale, shift, margin, low = ui['stagger_map']
            nx = (nx - margin) / (1 - 2 * margin) / scale - shift
            ny = (ny - low) / (1 - margin - low)
            if event.ctrl:
                nx, ny = _snap_grid(nx, ny, wm.tlfc_grid_subdiv)
            # Heights stay inside the item range so every item has one place on the curve.
            ny = _clamp01(ny)
            first = 'tlfc_stagger_h1' if handle == 'h1' else 'tlfc_stagger_h2'
            other = 'tlfc_stagger_h2' if handle == 'h1' else 'tlfc_stagger_h1'
            setattr(wm, first + 'x', nx)
            setattr(wm, first + 'y', ny)
            if event.alt:  # Symmetric spacing: the other handle mirrors through the center.
                setattr(wm, other + 'x', 1.0 - nx)
                setattr(wm, other + 'y', 1.0 - ny)
        elif wm.tlfc_sidebar_mode == 'ELASTIC':
            nx, ny = _clamp01(nx), _clamp01(ny)
            if event.ctrl:
                nx, ny = _snap_grid(nx, ny, wm.tlfc_grid_subdiv)
            if handle == 'h1':
                wm.tlfc_elastic_amplitude = _unit_to_prop("tlfc_elastic_amplitude", ny)
            else:
                period = 1.0 - nx if wm.tlfc_elastic_ease_mode == 'EASE_IN' else nx
                wm.tlfc_elastic_period = _unit_to_prop("tlfc_elastic_period", period)
        else:
            from .curve_ops import clamp_curve, curve_points, set_curve_points
            if event.ctrl:
                nx, ny = _snap_grid(nx, ny, wm.tlfc_grid_subdiv)
            if event.shift:
                nx, ny = _snap_edge(nx, ny, wm.tlfc_snap_threshold)
            handles = [wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y]
            points = [list(p) for p in curve_points(wm)]
            if handle in {'h1', 'h2'}:
                mine = 0 if handle == 'h1' else 2
                handles[mine:mine + 2] = _constrain_handle(handle, nx, ny)
                if event.alt:  # Alt keeps the curve symmetric: the other handle mirrors through the center.
                    handles[2 - mine:4 - mine] = _constrain_handle('h2' if handle == 'h1' else 'h1', 1.0 - nx, 1.0 - ny)
            elif handle[1:].isdigit() and int(handle[1:]) < len(points):
                point = points[int(handle[1:])]
                if handle[0] == 'p':  # Moving a point carries its handles along.
                    point[0], point[1] = nx, ny
                else:
                    dx, dy = nx - point[0], ny - point[1]
                    mine, other = (2, 4) if handle[0] == 'l' else (4, 2)
                    point[mine], point[mine + 1] = dx, dy
                    length, reach = math.hypot(point[other], point[other + 1]), math.hypot(dx, dy)
                    if not event.alt and reach > 1e-9:
                        # Aligned, like Blender's handles: the other side turns too and keeps its length.
                        point[other], point[other + 1] = -dx / reach * length, -dy / reach * length
            (wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y), points = clamp_curve(handles, points)
            set_curve_points(wm, points)

        if direct:
            now = time.perf_counter()
            if wm.tlfc_sidebar_mode == 'ELASTIC':
                self._dock.tween.snap('elastic', (wm.tlfc_elastic_amplitude, wm.tlfc_elastic_period), now)
            elif wm.tlfc_sidebar_mode == 'STAGGER':
                self._dock.tween.snap('stagger', tuple(getattr(wm, name) for name in STAGGER_HANDLES), now)
            else:
                self._dock.tween.snap('bezier', (wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y), now)
        area.tag_redraw()
        if wm.tlfc_auto_apply and wm.tlfc_sidebar_mode != 'STAGGER':
            from .curve_ops import apply_editor_curve, selected_segment_refs
            # Find the selected segments once per gesture, not on every mouse move.
            if self._segments is None:
                self._segments = selected_segment_refs(context)
            apply_editor_curve(wm, self._segments)
            _tag_redraw_dopesheet()

    def _update_cursor(self, context, wm):
        if self._drag == 'divider' or wm.tlfc_hover_divider:
            cursor = 'MOVE_X'
        elif self._drag == 'pan':
            cursor = 'SCROLL_XY'
        elif self._drag not in {None, 'pan', 'divider'}:
            cursor = 'HAND_CLOSED'
        elif wm.tlfc_hover_handle:
            cursor = 'HAND'
        elif wm.tlfc_hover_sidebar:
            cursor = 'DEFAULT'
        else:
            cursor = None
        self._set_modal_cursor(context, cursor)

    def modal(self, context, event):
        if _window_inputs.get(self._window_id) is not self._token:
            return {'CANCELLED'}
        if event.type == 'WINDOW_DEACTIVATE' or not context.screen:
            self._leave_canvas(context)
            return {'PASS_THROUGH'}

        mx, my = event.mouse_x, event.mouse_y
        ui_map = bpy.app.driver_namespace.get(EDITOR_UI_KEY, {})
        same_screen = self._dock and self._dock.screen == context.screen.as_pointer()
        if self._dock and not same_screen:
            self._leave_canvas(context)
        current = None
        if same_screen:
            current = next((area for area in context.screen.areas
                            if area.as_pointer() == self._dock.area and is_curve_editor(area)), None)
        state = settings_for_dock(context.window_manager, self._dock) if current else None
        captured = state and (self._drag or self._click_origin or state.tlfc_pressed_button)
        area = current if captured else next(
            (area for area in context.screen.areas
             if is_curve_editor(area) and _point_in_rect(mx, my, ui_map.get(area.as_pointer(), {}).get(
                 'panel_rect_abs', (0, 0, -1, -1)))), None)
        if area is None or (self._dock and area != current):
            self._leave_canvas(context)
            if current:
                current.tag_redraw()
        if area is None:
            return {'PASS_THROUGH'}
        ui = ui_map.get(area.as_pointer())
        if not ui:
            self._leave_canvas(context)
            return {'PASS_THROUGH'}
        with context.temp_override(area=area, region=None):
            self._dock = active_dock(context)
            if self._dock is None:
                return {'PASS_THROUGH'}
            return self._canvas_event(context, event, area, ui)

    def _canvas_event(self, context, event, area, ui):
        wm = editor_settings(context)
        mx, my = event.mouse_x, event.mouse_y
        canvas = ui['panel_rect_abs']
        on_canvas = _point_in_rect(mx, my, canvas)
        if on_canvas:
            global _last_area
            _last_area = self._dock.area
        if on_canvas and event.type in {'T', 'N'} and event.value == 'PRESS':
            return {'RUNNING_MODAL'}
        in_graph = on_canvas and _point_in_rect(mx, my, ui["rect_abs"])
        was_hovering = wm.tlfc_hover_sidebar
        wm.tlfc_hover_sidebar = on_canvas
        if not on_canvas and not self._drag and not self._click_origin and not wm.tlfc_pressed_button:
            _reset_ui_state(wm)
            self._clear_modal_cursor(context)
            self._show_hint(context, None)
            if was_hovering:
                area.tag_redraw()
            return {'PASS_THROUGH'}

        button = next((b for b in ui["buttons_abs"] if _point_in_rect(mx, my, b["rect"])), None) if on_canvas else None
        over_divider = on_canvas and _point_in_rect(mx, my, ui["divider_abs"])
        nearest, distance_sq = None, math.inf
        if on_canvas and ui["mode"] == wm.tlfc_sidebar_mode and not (over_divider or button):
            for handle, pos in ui['handles_abs'].items():
                if pos is not None:
                    d = (mx - pos[0]) ** 2 + (my - pos[1]) ** 2
                    if d < distance_sq:
                        nearest, distance_sq = handle, d
        grab_radius = max(HANDLE_HIT_RADIUS_PX, 8 * wm.tlfc_display_size)
        over_handle = nearest if distance_sq <= grab_radius ** 2 else None
        hit = max(HANDLE_HIT_RADIUS_PX, 8 * wm.tlfc_display_size) ** 2
        # The nearest spot on the Bezier curve, for double-click to add a point there.
        on_curve = None
        if in_graph and not over_handle and wm.tlfc_sidebar_mode == 'BEZIER' and ui.get('curve_abs'):
            on_curve = min(ui['curve_abs'], key=lambda c: (c[0] - mx) ** 2 + (c[1] - my) ** 2)
            if (on_curve[0] - mx) ** 2 + (on_curve[1] - my) ** 2 > hit:
                on_curve = None
        self._dock.curve_hover = on_curve[:2] if on_curve and not self._drag else None
        can_place = (in_graph and not on_curve and wm.tlfc_sidebar_mode in {'BEZIER', 'STAGGER'}
                     and _pref_bool("tlfc_place_handle", True))
        wm.tlfc_hover_divider = over_divider or self._drag == 'divider'
        wm.tlfc_hover_handle = self._drag if self._drag not in {None, 'pan', 'divider'} else over_handle or ""
        wm.tlfc_hover_button = button["id"] if button else ""
        self._update_cursor(context, wm)
        in_presets = bool(ui['presets_rect_abs']) and _point_in_rect(mx, my, ui['presets_rect_abs'])
        self._show_hint(context, canvas_hint(wm, wm.tlfc_hover_button, wm.tlfc_hover_handle,
                                             over_divider, in_graph, can_place, in_presets, bool(on_curve)))

        point_hovered = wm.tlfc_sidebar_mode == 'BEZIER' and (over_handle or "").startswith('p')
        double = False
        if event.type == 'LEFTMOUSE' and event.value in {'PRESS', 'DOUBLE_CLICK'} and in_graph:
            # Blender's DOUBLE_CLICK can go to another modal handler first; time the two presses too.
            now, last = time.perf_counter(), getattr(self, "_last_press", None)
            slop = 6 * context.preferences.system.ui_scale
            double = event.value == 'DOUBLE_CLICK' or bool(
                last and now - last[0] < context.preferences.inputs.mouse_double_click_time / 1000
                and (mx - last[1]) ** 2 + (my - last[2]) ** 2 <= slop ** 2)
            self._last_press = None if double else (now, mx, my)
        add_point = double and on_curve
        remove_point = point_hovered and not self._drag and (
            double or (event.type in {'X', 'DEL'} and event.value == 'PRESS'))
        if add_point or remove_point:
            from .curve_ops import _auto_apply, add_curve_point, clamp_curve, curve_points, set_curve_points
            handles, points = (wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y), curve_points(wm)
            if add_point:
                handles, points = add_curve_point(handles, points, on_curve[2], on_curve[3])
            elif int(over_handle[1:]) < len(points):  # The hover map can lag a redraw behind.
                points.pop(int(over_handle[1:]))
            (wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y), points = clamp_curve(handles, points)
            set_curve_points(wm, points)
            self._dock.tween.snap('bezier', (wm.tlfc_h1x, wm.tlfc_h1y, wm.tlfc_h2x, wm.tlfc_h2y), time.perf_counter())
            if wm.tlfc_auto_apply:
                _auto_apply(context, wm)
                bpy.ops.ed.undo_push(message="Apply Curve")
                _tag_redraw_dopesheet()
            self._click_origin = None
            area.tag_redraw()
            return {'RUNNING_MODAL'}

        if event.type == 'ESC' and event.value == 'PRESS' and (self._drag or self._click_origin):
            self._finish_auto_apply()
            self._click_origin = self._drag_start = None
            self._drag = None
            _reset_ui_state(wm)
            self._clear_modal_cursor(context)
            area.tag_redraw()
            return {'RUNNING_MODAL'}
        if event.value == 'RELEASE' and event.type in {'LEFTMOUSE', 'MIDDLEMOUSE'}:
            had_press = event.type == 'LEFTMOUSE' and bool(wm.tlfc_pressed_button)
            had_drag = self._drag is not None and (self._drag == 'pan') == (event.type == 'MIDDLEMOUSE')
            had_click = event.type == 'LEFTMOUSE' and self._click_origin is not None
            if had_click:
                x, y, handle, slop = self._click_origin
                self._click_origin = None
                if (mx - x) ** 2 + (my - y) ** 2 > slop ** 2:
                    self._begin_drag(wm, handle, x, y, slop, ui, grab_existing=False)
                    self._move_handle(context, event, area, ui, handle)
                    had_drag = True
                elif in_graph:
                    self._move_handle(context, event, area, ui, handle, direct=False)
            if had_press:
                wm.tlfc_pressed_button = ""
            if had_drag:
                self._drag = self._drag_start = None
            self._finish_auto_apply()
            if had_press or had_drag or had_click:
                if not on_canvas:
                    _reset_ui_state(wm)
                self._update_cursor(context, wm)
                area.tag_redraw()
                return {'RUNNING_MODAL'}
            return {'PASS_THROUGH'}

        if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and on_canvas and not self._drag:
            slop = max(context.preferences.inputs.drag_threshold_mouse,
                       6 * context.preferences.system.ui_scale)
            if over_divider:
                self._drag = 'divider'
                self._divider_offset = mx - ui["divider_x"]
            elif button:
                wm.tlfc_pressed_button = button["id"]
                _invoke_overlay_button(context, button["op"], button["kwargs"], event)
            elif over_handle:
                self._begin_drag(wm, over_handle, mx, my, slop, ui)
            elif can_place and nearest:
                self._click_origin = (mx, my, nearest, slop)
            elif on_curve:
                pass  # Keep the first click of a double-click away from the node editor's own select.
            else:
                return {'PASS_THROUGH'}
            self._update_cursor(context, wm)
            area.tag_redraw()
            return {'RUNNING_MODAL'}

        if event.type == 'RIGHTMOUSE' and event.value == 'PRESS' and button and button['op'] == 'preset_apply':
            bpy.ops.tlfc.edit_preset_at_index('INVOKE_DEFAULT', **button['kwargs'])
            return {'RUNNING_MODAL'}

        if event.type == 'MIDDLEMOUSE' and event.value == 'PRESS' and in_graph and not self._drag and not self._click_origin:
            self._freeze_view(wm, ui['view'])
            self._drag = 'pan'
            self._pan_start = mx, my
            self._pan_origin = ui["view"][1:]
            self._update_cursor(context, wm)
            return {'RUNNING_MODAL'}

        if event.type in {'WHEELUPMOUSE', 'WHEELDOWNMOUSE'} and not self._drag and not self._click_origin and on_canvas:
            up = event.type == 'WHEELUPMOUSE'
            if in_graph:
                old_zoom, pan_x, pan_y = ui['view']
                factor = TLFC_UI_NUMBERS['zoom_wheel_factor']
                zoom = _clamp_prop('tlfc_view_zoom', old_zoom * (factor if up else 1.0 / factor))
                center_x, center_y, scale = _graph_frame(*ui["rect_abs"])
                anchor_x, anchor_y = (mx - center_x) / scale, (my - center_y) / scale
                ratio = zoom / old_zoom
                _set_view_pan(wm, anchor_x + (pan_x - anchor_x) * ratio,
                              anchor_y + (pan_y - anchor_y) * ratio, zoom)
                # Snap from the displayed view, even when a View-menu tween is pending.
                ui['view'] = self._freeze_view(wm, (zoom, wm.tlfc_view_pan_x, wm.tlfc_view_pan_y))
            elif ui['presets_rect_abs'] and _point_in_rect(mx, my, ui['presets_rect_abs']):
                dock = self._dock
                dock.preset_row = max(0, min(ui['preset_last_row'], dock.preset_row + (-1 if up else 1)))
            else:
                return {'PASS_THROUGH'}
            area.tag_redraw()
            return {'RUNNING_MODAL'}

        if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            if self._click_origin:
                x, y, handle, slop = self._click_origin
                if (mx - x) ** 2 + (my - y) ** 2 > slop ** 2:
                    self._click_origin = None
                    self._begin_drag(wm, handle, x, y, slop, ui, grab_existing=False)
                    self._update_cursor(context, wm)
            if self._drag not in {None, 'pan', 'divider'}:
                if self._drag_start:
                    x, y, slop = self._drag_start
                    if (mx - x) ** 2 + (my - y) ** 2 <= slop ** 2:
                        return {'RUNNING_MODAL'}
                    self._drag_start = None
                self._move_handle(context, event, area, ui, self._drag)
            elif self._drag == 'divider':
                min_left, min_right = ui['split_limits']
                left, _, right, _ = canvas
                split = mx - self._divider_offset
                hide_at = right - min_right * 0.5
                self._dock.split = 1.0 if split >= hide_at else (max(left + min_left, split) - left) / (right - left)
            elif self._drag == 'pan':
                _, _, scale = _graph_frame(*ui["rect_abs"])
                start_x, start_y = self._pan_start
                origin_x, origin_y = self._pan_origin
                _set_view_pan(wm, origin_x + (mx - start_x) / scale,
                              origin_y + (my - start_y) / scale, wm.tlfc_view_zoom)
            area.tag_redraw()
            if self._drag or self._cursor:
                return {'RUNNING_MODAL'}

        return {'PASS_THROUGH'}


def _set_view_pan(wm, x, y, zoom):
    limit = TLFC_UI_NUMBERS["pan_limit_base"] / max(TLFC_UI_NUMBERS["pan_zoom_floor"], zoom)
    wm.tlfc_view_pan_x = max(-limit, min(limit, x))
    wm.tlfc_view_pan_y = max(-limit, min(limit, y))


class TLFC_OT_editor_zoom(bpy.types.Operator):
    bl_idname = "tlfc.editor_zoom"
    bl_label = "Bezier Editor Zoom"
    bl_description = "Zoom the editor view in, out, or reset to center"
    mode: bpy.props.EnumProperty(
        items=[
            ('IN', 'In', ''),
            ('OUT', 'Out', ''),
            ('CENTER', 'Center', ''),
        ]
    )

    def execute(self, context):
        wm = editor_settings(context)
        if self.mode == 'IN':
            wm.tlfc_view_zoom = min(_prop_range("tlfc_view_zoom")[1], wm.tlfc_view_zoom * TLFC_UI_NUMBERS["zoom_button_factor"])
        elif self.mode == 'OUT':
            wm.tlfc_view_zoom = max(_prop_range("tlfc_view_zoom")[0], wm.tlfc_view_zoom / TLFC_UI_NUMBERS["zoom_button_factor"])
        else:
            wm.tlfc_view_zoom = _prop_default("tlfc_view_zoom")
            wm.tlfc_view_pan_x = _prop_default("tlfc_view_pan_x")
            wm.tlfc_view_pan_y = _prop_default("tlfc_view_pan_y")
        if context.area:
            context.area.tag_redraw()
        return {'FINISHED'}


class TLFC_MT_curve_view(bpy.types.Menu):
    bl_idname = 'TLFC_MT_curve_view'
    bl_label = 'View'

    def draw(self, context):
        layout = self.layout
        for mode, text, icon in (
            ('IN', 'Zoom In', 'ZOOM_IN'),
            ('OUT', 'Zoom Out', 'ZOOM_OUT'),
            ('CENTER', 'Center', 'PIVOT_CURSOR'),
        ):
            layout.operator('tlfc.editor_zoom', text=text, icon=icon).mode = mode
        layout.separator()

        wm = editor_settings(context)
        layout.prop(wm, 'tlfc_show_handle_labels')
        for name in ('tlfc_grid_subdiv', 'tlfc_snap_threshold', 'tlfc_display_size', 'tlfc_samples'):
            layout.prop(wm, name)
        addon = context.preferences.addons.get(__package__)
        if addon:
            layout.separator()
            layout.prop(addon.preferences, 'tlfc_smooth_graph')
            layout.prop(addon.preferences, 'tlfc_place_handle')
        layout.separator()
        layout.operator('tlfc.open_preset_file', icon='FILE_FOLDER')


class TLFC_MT_curve_editor_menus(bpy.types.Menu):
    bl_idname = 'TLFC_MT_curve_editor_menus'
    bl_label = ''

    def draw(self, _context):
        self.layout.menu(TLFC_MT_curve_view.bl_idname)


def _draw_curve_header(self, context):
    layout = self.layout
    layout.template_header()
    TLFC_MT_curve_editor_menus.draw_collapsible(context, layout)


_header_slot = None


def register_header():
    """Replace only the built-in header draw for our subtype."""
    global _header_slot
    header = bpy.types.NODE_HT_header
    # Initialize Blender's callback list without disrupting other add-ons' hooks.
    header.append(_draw_curve_header)
    header.remove(_draw_curve_header)
    draws = header.draw._draw_funcs
    original = draws[0]

    def draw(self, context):
        if is_curve_editor(context.area):
            _draw_curve_header(self, context)
        else:
            original(self, context)

    draws[0] = draw
    _header_slot = draws, original, draw


def unregister_header():
    global _header_slot
    if _header_slot:
        draws, original, draw = _header_slot
        if draw in draws:
            draws[draws.index(draw)] = original
        _header_slot = None


class TLFC_AP_addon_preferences(bpy.types.AddonPreferences):
    bl_idname = ADDON_MODULE_KEY
    tlfc_redraw_load_threshold: bpy.props.FloatProperty(
        name="Redraw Load Threshold",
        description="Increase redraw interval when measured redraw load exceeds this threshold",
        default=TLFC_PROPERTY_DEFAULTS["tlfc_redraw_load_threshold"],
        min=TLFC_PROPERTY_RANGES["tlfc_redraw_load_threshold"][0],
        max=TLFC_PROPERTY_RANGES["tlfc_redraw_load_threshold"][1],
    )
    tlfc_show_timeline_header_button: bpy.props.BoolProperty(
        name="Show Timeline Header Button",
        description="Show the Bezier editor button in the Timeline and Dope Sheet headers",
        default=TLFC_PROPERTY_DEFAULTS["tlfc_show_timeline_header_button"],
    )
    tlfc_show_graph_header_button: bpy.props.BoolProperty(
        name="Show Graph Header Button",
        description="Show the Bezier editor button in the Graph Editor header",
        default=TLFC_PROPERTY_DEFAULTS["tlfc_show_graph_header_button"],
    )
    tlfc_smooth_graph: bpy.props.BoolProperty(
        name="Animate Graph", default=False,
        description="Ease discrete changes to zoom, handle positions, and handle size",
    )
    tlfc_place_handle: bpy.props.BoolProperty(
        name="Click to Place Handle", default=True,
        description="Click in the Bezier graph to move the nearest handle",
    )

    def draw(self, context):
        layout = self.layout
        col = layout.column(align=True)
        col.label(text=_t("Bezier Curve Editor Overlay"))
        col.prop(self, "tlfc_redraw_load_threshold", text=_t("Redraw Load Threshold"))
        rowB = col.row(align=True)
        rowB.prop(self, "tlfc_show_timeline_header_button", text=_t("Show Timeline Header Button"))
        rowB.prop(self, "tlfc_show_graph_header_button", text=_t("Show Graph Header Button"))


def _curve_properties():
    return {
        "tlfc_samples": bpy.props.IntProperty(
            name="Curve Samples",
            description="Number of curve samples used for drawing the Bezier preview",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_samples"],
            min=TLFC_PROPERTY_RANGES["tlfc_samples"][0],
            max=TLFC_PROPERTY_RANGES["tlfc_samples"][1],
        ),
        "tlfc_display_size": bpy.props.FloatProperty(
            name="Display Size",
            description="Global size multiplier for overlay UI elements",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_display_size"],
            min=TLFC_PROPERTY_RANGES["tlfc_display_size"][0],
            max=TLFC_PROPERTY_RANGES["tlfc_display_size"][1],
        ),
        "tlfc_h1x": bpy.props.FloatProperty(
            name="H1 X",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_h1x"],
            min=TLFC_PROPERTY_RANGES["tlfc_h1x"][0],
            options={'HIDDEN'},
        ),
        "tlfc_h1y": bpy.props.FloatProperty(
            name="H1 Y",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_h1y"],
            options={'HIDDEN'},
        ),
        "tlfc_h2x": bpy.props.FloatProperty(
            name="H2 X",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_h2x"],
            max=TLFC_PROPERTY_RANGES["tlfc_h2x"][1],
            options={'HIDDEN'},
        ),
        "tlfc_h2y": bpy.props.FloatProperty(
            name="H2 Y",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_h2y"],
            options={'HIDDEN'},
        ),
        "tlfc_sidebar_mode": bpy.props.EnumProperty(
            name="Sidebar Mode",
            description="Active easing editor mode",
            items=[
                ('BEZIER',  'Bezier',  'Bezier curve editor'),
                ('ELASTIC', 'Elastic', 'Elastic ease-out editor'),
                ('BOUNCE', 'Bounce', ''),
                ('STAGGER', 'Stagger', 'Offset objects and bones in time along a curve'),
            ],
            default=TLFC_PROPERTY_DEFAULTS["tlfc_sidebar_mode"],
            options={'HIDDEN'},
        ),
        "tlfc_show_speed": bpy.props.BoolProperty(name="Speed", default=False),
        "tlfc_show_handle_labels": bpy.props.BoolProperty(name="Handle Labels", default=True),
        "tlfc_bounce_ease_mode": bpy.props.EnumProperty(
            name="Bounce Ease",
            items=[('EASE_OUT', 'Ease Out', ''), ('EASE_IN', 'Ease In', ''),
               ('EASE_IN_OUT', 'Ease In Out', '')],
            default='EASE_OUT',
            options={'HIDDEN'},
        ),
        "tlfc_elastic_ease_mode": bpy.props.EnumProperty(
            name="Elastic Ease",
            description="Elastic direction mode",
            items=[
                ('EASE_OUT', 'Ease Out', 'Elastic ease out'),
                ('EASE_IN', 'Ease In', 'Elastic ease in'),
            ],
            default=TLFC_PROPERTY_DEFAULTS["tlfc_elastic_ease_mode"],
            options={'HIDDEN'},
        ),
        "tlfc_elastic_amplitude": bpy.props.FloatProperty(
            name="Elastic Amplitude",
            description="Overshoot factor",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_elastic_amplitude"],
            min=TLFC_PROPERTY_RANGES["tlfc_elastic_amplitude"][0],
            max=TLFC_PROPERTY_RANGES["tlfc_elastic_amplitude"][1],
            options={'HIDDEN'},
        ),
        "tlfc_elastic_period": bpy.props.FloatProperty(
            name="Elastic Period",
            description="Oscillation period",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_elastic_period"],
            min=TLFC_PROPERTY_RANGES["tlfc_elastic_period"][0],
            max=TLFC_PROPERTY_RANGES["tlfc_elastic_period"][1],
            options={'HIDDEN'},
        ),
        "tlfc_grid_subdiv": bpy.props.IntProperty(
            name="Grid Subdivisions",
            description="Grid density for the normalized editor view",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_grid_subdiv"],
            min=TLFC_PROPERTY_RANGES["tlfc_grid_subdiv"][0],
            max=TLFC_PROPERTY_RANGES["tlfc_grid_subdiv"][1],
        ),
        "tlfc_auto_apply": bpy.props.BoolProperty(
            name="Auto Apply",
            description="Automatically apply handle edits to selected keyframe segments while dragging",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_auto_apply"],
            options={'HIDDEN'},
        ),
        "tlfc_snap_threshold": bpy.props.FloatProperty(
            name="Edge Snap Threshold",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_snap_threshold"],
            min=TLFC_PROPERTY_RANGES["tlfc_snap_threshold"][0],
            max=TLFC_PROPERTY_RANGES["tlfc_snap_threshold"][1],
            options={'HIDDEN'},
        ),
        "tlfc_view_zoom": bpy.props.FloatProperty(
            name="View Zoom",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_view_zoom"],
            min=TLFC_PROPERTY_RANGES["tlfc_view_zoom"][0],
            max=TLFC_PROPERTY_RANGES["tlfc_view_zoom"][1],
            options={'HIDDEN'},
        ),
        "tlfc_view_pan_x": bpy.props.FloatProperty(
            name="View Pan X",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_view_pan_x"],
            options={'HIDDEN'},
        ),
        "tlfc_view_pan_y": bpy.props.FloatProperty(
            name="View Pan Y",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_view_pan_y"],
            options={'HIDDEN'},
        ),
        **{name: bpy.props.FloatProperty(default=TLFC_PROPERTY_DEFAULTS[name], options={'HIDDEN'})
           for name in STAGGER_HANDLES},
        # Extra Bezier points as JSON: [[x, y, left dx, left dy, right dx, right dy], ...].
        "tlfc_points": bpy.props.StringProperty(options={'HIDDEN'}),
        "tlfc_stagger_align": bpy.props.EnumProperty(
            name="Align",
            items=[('FIRST', 'First', "Line up each item's first selected key on the curve"),
                   ('LAST', 'Last', "Line up each item's last selected key on the curve")],
            default=TLFC_PROPERTY_DEFAULTS["tlfc_stagger_align"],
            options={'HIDDEN'},
        ),
        "tlfc_stagger_range": bpy.props.EnumProperty(
            name="Range",
            items=[('SELECTION', 'Selection', "Spread over the length of the selected keys"),
                   ('FRAMES', 'Frames', "Spread over a set number of frames")],
            default=TLFC_PROPERTY_DEFAULTS["tlfc_stagger_range"],
            options={'HIDDEN'},
        ),
        "tlfc_stagger_frames": bpy.props.FloatProperty(
            name="Frames", description="Frames between the first and the last item",
            default=TLFC_PROPERTY_DEFAULTS["tlfc_stagger_frames"], min=0.0, soft_max=500.0,
            options={'HIDDEN'},
        ),
    }


class TLFC_PG_editor_state(bpy.types.PropertyGroup):
    __annotations__ = _curve_properties() | {
        'tlfc_hover_sidebar': bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'}),
        'tlfc_hover_divider': bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'}),
        'tlfc_hover_button': bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'}),
        'tlfc_pressed_button': bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'}),
        'tlfc_hover_handle': bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'}),
    }


EDITOR_CLASSES = (
    TLFC_PG_editor_state,
    TLFC_AP_addon_preferences,
    TLFC_NT_curve_editor,
    TLFC_MT_curve_view,
    TLFC_MT_curve_editor_menus,
    TLFC_OT_toggle_editor_mode,
    TLFC_OT_mouse_edit_curve,
    TLFC_OT_editor_zoom,
)


def register_editor():
    # Keep the WindowManager properties as a fallback for non-canvas callers.
    for name, prop in _curve_properties().items():
        setattr(bpy.types.WindowManager, name, prop)
    bpy.types.WindowManager.tlfc_editor_states = bpy.props.CollectionProperty(
        type=TLFC_PG_editor_state, options={'SKIP_SAVE'},
    )
    bpy.types.Scene.tlfc_saved_curve = bpy.props.StringProperty(options={'HIDDEN'})
    bpy.types.DOPESHEET_HT_header.append(draw_tlfc_timeline_header)
    bpy.types.GRAPH_HT_header.append(draw_tlfc_graph_header)
    bpy.types.DOPESHEET_MT_key.append(draw_key_menu_items)
    bpy.types.GRAPH_MT_key.append(draw_key_menu_items)
    register_header()
    keyconfig = bpy.context.window_manager.keyconfigs.addon
    if keyconfig:  # None in background mode.
        for name, space in (('Dopesheet', 'DOPESHEET_EDITOR'), ('Graph Editor', 'GRAPH_EDITOR')):
            keymap = keyconfig.keymaps.new(name=name, space_type=space)
            _keymaps.append((keymap, keymap.keymap_items.new("tlfc.apply_curve", 'E', 'PRESS', alt=True)))


def reset_editor(*, restore=False):
    for window in bpy.context.window_manager.windows:
        if window.as_pointer() in _window_inputs:
            window.cursor_modal_restore()
            with bpy.context.temp_override(window=window):
                window.workspace.status_text_set(None)
    _window_inputs.clear()
    reset_docks(bpy.context.window_manager, restore=restore)


def unregister_editor():
    for keymap, item in _keymaps:
        keymap.keymap_items.remove(item)
    _keymaps.clear()
    reset_editor(restore=True)
    unregister_header()
    bpy.types.DOPESHEET_HT_header.remove(draw_tlfc_timeline_header)
    bpy.types.GRAPH_HT_header.remove(draw_tlfc_graph_header)
    bpy.types.DOPESHEET_MT_key.remove(draw_key_menu_items)
    bpy.types.GRAPH_MT_key.remove(draw_key_menu_items)
    del bpy.types.WindowManager.tlfc_editor_states
    del bpy.types.Scene.tlfc_saved_curve
    for name in _curve_properties():
        delattr(bpy.types.WindowManager, name)
