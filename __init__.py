bl_info = {
    "name": "Bezier Curve Editor",
    "author": "IcedDog",
    "version": (2, 0, 0),
    "blender": (4, 2, 0),
    "location": "Timeline / Dope Sheet / Graph Editor > Header",
    "description": "Bezier curve editor for keyframe easing",
    "category": "Animation",
}

from .main import register, unregister

__all__ = ("register", "unregister")
