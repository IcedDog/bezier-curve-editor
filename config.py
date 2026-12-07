"""Defaults, theme fallbacks and shared property helpers."""

import bpy

ADDON_MODULE_KEY = __package__


EDITOR_UI_KEY = "TLFC_EDITOR_UI"
PRESET_FILE = "curve_presets.txt"

HANDLE_HIT_RADIUS_PX = 10

REDRAW_LOAD_EWMA_KEY = "TLFC_REDRAW_LOAD_EWMA"
REDRAW_LAST_TICK_KEY = "TLFC_REDRAW_LAST_TICK"
REDRAW_LAST_INTERVAL_KEY = "TLFC_REDRAW_LAST_INTERVAL"

TLFC_PROPERTY_DEFAULTS = {
	"tlfc_redraw_load_threshold": 1.65,
	"tlfc_show_timeline_header_button": True,

	"tlfc_show_graph_header_button": True,

	"tlfc_samples": 32,

	"tlfc_display_size": 1.5,
	"tlfc_h1x": 0.333,
	"tlfc_h1y": 0.0,
	"tlfc_h2x": 0.667,
	"tlfc_h2y": 1.0,
	"tlfc_sidebar_mode": "BEZIER",
	"tlfc_elastic_ease_mode": "EASE_OUT",
	"tlfc_elastic_amplitude": 1.0,
	"tlfc_elastic_period": 0.3,
	"tlfc_grid_subdiv": 4,
	"tlfc_auto_apply": False,
	"tlfc_snap_threshold": 0.1,
	"tlfc_view_zoom": 1.0,
	"tlfc_view_pan_x": 0.0,
	"tlfc_view_pan_y": 0.0,
	# Stagger curve from (0, 1) = first item to (1, 0) = last item; x is its share of the spread.
	"tlfc_stagger_h1x": 0.333,
	"tlfc_stagger_h1y": 0.667,
	"tlfc_stagger_h2x": 0.667,
	"tlfc_stagger_h2y": 0.333,
	"tlfc_stagger_align": "FIRST",
	"tlfc_stagger_range": "SELECTION",
	"tlfc_stagger_frames": 10.0,
}

TLFC_PROPERTY_RANGES = {
	"tlfc_redraw_load_threshold": (1.05, 5.0),

	"tlfc_samples": (24, 400),
	"tlfc_display_size": (0.75, 3.0),
	"tlfc_h1x": (0.0, None),
	"tlfc_h1y": (None, None),
	"tlfc_h2x": (None, 1.0),
	"tlfc_h2y": (None, None),
	"tlfc_elastic_amplitude": (0.0, 2.0),
	"tlfc_elastic_period": (0.05, 1.0),
	"tlfc_grid_subdiv": (1, 64),
	"tlfc_snap_threshold": (0.0, 1.0),
	"tlfc_view_zoom": (0.2, 6.0),

}

TLFC_UI_NUMBERS = {

	"zoom_wheel_factor": 1.15,
	"zoom_button_factor": 1.2,
	"pan_limit_base": 1.5,
	"pan_zoom_floor": 0.1,
	"elastic_handle_x": 0.10,
	"elastic_handle_y": 0.25,
	"divider_hit_px": 6,
}

TLFC_COLORS = {
	"white": (1.0, 1.0, 1.0, 1.0),
	"text_default": (0.96, 0.97, 0.99, 1.0),
	"text_pressed": (0.93, 0.94, 0.96, 1.0),
	"preset_tile_bg": (0.18, 0.20, 0.24, 0.92),
	"preset_tile_border": (0.70, 0.74, 0.82, 0.95),
	"preset_preview_bg": (0.08, 0.09, 0.11, 0.8),
	"preset_preview_border": (0.42, 0.45, 0.52, 0.95),
	"curve_orange": (0.95, 0.62, 0.18, 1.0),
	"preset_title_text": (0.92, 0.94, 0.98, 1.0),
	"button_apply_base": (0.72, 0.36, 0.15, 0.95),
	"button_apply_border": (0.84, 0.77, 0.66, 0.98),
	"button_auto_on_base": (0.14, 0.48, 0.24, 0.95),
	"button_auto_on_border": (0.62, 0.88, 0.66, 0.98),
	"button_auto_off_base": (0.34, 0.20, 0.20, 0.92),
	"button_auto_off_border": (0.84, 0.62, 0.62, 0.95),
	"button_preset_base": (0.22, 0.26, 0.32, 0.90),
	"button_preset_border": (0.66, 0.71, 0.81, 0.95),
	"button_default_base": (0.24, 0.28, 0.36, 0.88),
	"button_default_border": (0.70, 0.74, 0.82, 0.95),
	"graph_bg": (0.03, 0.035, 0.045, 0.7),
	"tab_active_bg": (0.26, 0.30, 0.40, 0.95),
	"tab_inactive_bg": (0.15, 0.17, 0.22, 0.88),
	"tab_active_text": (1.0, 1.0, 1.0, 1.0),
	"tab_inactive_text": (0.72, 0.76, 0.84, 1.0),
	"tab_inactive_hover_text": (0.92, 0.94, 0.98, 1.0),
	"tab_active_outline": (0.50, 0.58, 0.82, 0.90),
	"grid_axis": (0.45, 0.50, 0.65, 1.0),
	"grid_boundary": (0.30, 0.33, 0.39, 0.9),
	"grid_regular": (0.24, 0.26, 0.31, 0.65),
	"speed_curve": (0.42, 0.78, 0.97, 0.36),
	"elastic_curve": (0.42, 0.88, 0.56, 1.0),
	"endpoint_fill": (0.18, 0.20, 0.26, 1.0),
	"endpoint_outline": (0.75, 0.78, 0.85, 0.95),
	"elastic_amp_guide": (0.22, 0.84, 0.96, 0.18),
	"elastic_per_guide": (0.96, 0.48, 0.24, 0.18),
	"handle_amp_fill": (0.22, 0.84, 0.96, 1.0),
	"handle_per_fill": (0.96, 0.48, 0.24, 1.0),
	"handle_outline": (1.0, 1.0, 1.0, 1.0),
	"elastic_amp_label": (0.22, 0.84, 0.96, 0.9),
	"elastic_per_label": (0.96, 0.48, 0.24, 0.9),
	"handle_line": (0.64, 0.66, 0.72, 0.85),
	"bezier_h1_label": (0.22, 0.84, 0.96, 0.75),
	"bezier_h2_label": (0.96, 0.48, 0.24, 0.75),
	"panel_bg": (0.08, 0.09, 0.11, 1.0),
	"panel_border": (0.65, 0.68, 0.74, 1.0),
	"panel_border_hover": (0.90, 0.74, 0.42, 1.0),
	"tooltip_bg": (0.10, 0.10, 0.10, 0.98),
	"tooltip_border": (0.0, 0.0, 0.0, 1.0),
	"tooltip_text": (0.90, 0.90, 0.90, 1.0),



}


def _prop_default(name):
    return TLFC_PROPERTY_DEFAULTS[name]


def _prop_range(name):
    return TLFC_PROPERTY_RANGES[name]


def _clamp_prop(name, value):
    min_v, max_v = _prop_range(name)
    out = value
    if min_v is not None:
        out = max(min_v, out)
    if max_v is not None:
        out = min(max_v, out)
    return out


def _prop_to_unit(name, value):
    """Map a property value to normalized 0..1 space based on configured range."""
    min_v, max_v = _prop_range(name)
    if min_v is None or max_v is None:
        return _clamp01(float(value))
    span = max(1e-8, float(max_v) - float(min_v))
    return _clamp01((float(value) - float(min_v)) / span)


def _unit_to_prop(name, unit_value):
    """Map normalized 0..1 value back to configured property range."""
    min_v, max_v = _prop_range(name)
    u = _clamp01(float(unit_value))
    if min_v is None or max_v is None:
        return _clamp_prop(name, u)
    return _clamp_prop(name, float(min_v) + u * (float(max_v) - float(min_v)))


def _clamp01(x):
    return max(0.0, min(1.0, x))


def _addon_prefs():
    addons = bpy.context.preferences.addons
    addon = addons.get(ADDON_MODULE_KEY)
    return addon.preferences if addon else None


def _pref_bool(name, default=False):
    prefs = _addon_prefs()
    if prefs is None:
        return bool(default)
    return bool(getattr(prefs, name, default))


def _pref_float(name, default=0.0):
    prefs = _addon_prefs()
    if prefs is None:
        return float(default)
    return float(getattr(prefs, name, default))


_t = bpy.app.translations.pgettext
