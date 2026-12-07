"""Extension registration and draw-handler lifecycle."""

import bpy

from .config import ADDON_MODULE_KEY, EDITOR_UI_KEY
from .curve_canvas import clear_icons, draw_curve_editor
from .curve_ops import CURVE_CLASSES
from .editor_area import EDITOR_CLASSES, redraw_timer, register_editor, remember_curve, reset_editor, unregister_editor
from .translation import translations_dict

_CLASSES = EDITOR_CLASSES + CURVE_CLASSES
_draw_handle = None


def _register_drawing():
    global _draw_handle
    if _draw_handle is None:
        _draw_handle = bpy.types.SpaceNodeEditor.draw_handler_add(
            draw_curve_editor, (), 'WINDOW', 'POST_PIXEL'
        )
    if not bpy.app.timers.is_registered(redraw_timer):
        bpy.app.timers.register(redraw_timer, first_interval=0.1)


def _unregister_drawing():
    global _draw_handle
    if _draw_handle is not None:
        bpy.types.SpaceNodeEditor.draw_handler_remove(_draw_handle, 'WINDOW')
        _draw_handle = None
    if bpy.app.timers.is_registered(redraw_timer):
        bpy.app.timers.unregister(redraw_timer)
    bpy.app.driver_namespace.pop(EDITOR_UI_KEY, None)


@bpy.app.handlers.persistent
def _on_load_post(_dummy):
    reset_editor()
    _register_drawing()


@bpy.app.handlers.persistent
def _on_save_pre(_dummy):
    remember_curve(bpy.context.window_manager)


def register():
    bpy.app.translations.register(ADDON_MODULE_KEY, translations_dict)
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    register_editor()
    _register_drawing()
    bpy.app.handlers.load_post.append(_on_load_post)
    bpy.app.handlers.save_pre.append(_on_save_pre)


def unregister():
    bpy.app.handlers.load_post.remove(_on_load_post)
    bpy.app.handlers.save_pre.remove(_on_save_pre)
    _unregister_drawing()
    clear_icons()
    unregister_editor()
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
    bpy.app.translations.unregister(ADDON_MODULE_KEY)
