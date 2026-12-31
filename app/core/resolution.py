"""Naming a video frame by its resolution class.

A film released at 3840x1600 is a 4K film with its black bars left out, not a
"1600p" one. A frame therefore belongs to the largest standard 16:9 frame it
nearly fills in either direction, and height alone never decides.
"""

STANDARD_HEIGHTS = (4320, 2160, 1440, 1080, 720, 576, 480)

# How much of a standard frame's width or height counts as filling it. Releases
# are often a little short of the full frame after cropping.
_FILL = 0.9


def standard_width(height: int) -> int:
    """Width of the 16:9 frame of this height: 1080 -> 1920."""
    return int(round((int(height) * 16 / 9) / 2) * 2)


def resolution_class(width: int | None, height: int | None) -> int | None:
    """The standard height this frame is called by: 3840x1600 -> 2160.

    Without a width only the height can be judged. A frame smaller than every
    standard keeps its own height.
    """
    if height is None:
        return None
    height = int(height)
    width = int(width) if width else None
    for standard in STANDARD_HEIGHTS:
        if height >= standard * _FILL:
            return standard
        if width is not None and width >= standard_width(standard) * _FILL:
            return standard
    return height


def meets_minimum_resolution(width: int | None, height: int | None, minimum: int) -> bool:
    """Whether a frame is at least the given resolution, by class or by height."""
    if height is None:
        return False
    return int(height) >= int(minimum) or resolution_class(width, height) >= int(minimum)
