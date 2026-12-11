"""Adaptive-window paper loop."""

from velocity.engine.window import adaptive_window_seconds

__all__ = ["VelocityEngine", "adaptive_window_seconds"]


def __getattr__(name):
    """Load the trading loop only when a caller asks for it.

    Quote math imports ``adaptive_window_seconds`` while the feeds package
    is still starting. Importing ``VelocityEngine`` here would load
    ``loop``, which imports ``polymarket_us``, which imports ``quotes``
    again and fails on a cold start.
    """
    if name == "VelocityEngine":
        from velocity.engine.loop import VelocityEngine

        globals()["VelocityEngine"] = VelocityEngine
        return VelocityEngine
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
