"""Read a Zaffiro30 marker from final A1 pixels only. No timing or attribution."""
import zlib

import numpy as np


_CLASSIC = (712, 291, 496, 279)
_LEFT = (502, 314, 416, 234)
_INSET = (506, 314, 416, 234)
_X = 113 + 34 * np.arange(32)


def _pixels(a1):
    if isinstance(a1, memoryview) and not a1.c_contiguous:
        raise ValueError("Expected a contiguous BGRX byte buffer")
    if isinstance(a1, (bytes, bytearray, memoryview)):
        a1 = np.frombuffer(a1, np.uint8).reshape(720, 1920, 4)
    if isinstance(a1, np.ndarray) and a1.shape == (720, 1920) and a1.dtype == "<u4":
        a1 = a1.view(np.uint8).reshape(720, 1920, 4)
    if (not isinstance(a1, np.ndarray) or a1.dtype != np.uint8
            or a1.shape not in ((720, 1920, 3), (720, 1920, 4))):
        raise ValueError("Expected 1920x720 A1 pixels")
    return a1


def read_id(a1, *, box=_CLASSIC) -> int | None:
    """Return 0..719, or None for absent/invalid marks. Invalid raster formats raise ValueError.

    Input is a 1920x720 BGRX byte buffer, the packed <u4 array from verify_frames.bitmap,
    or a uint8 array of RGB/BGR pixels with optional unused fourth channel.
    Select the Classic or left Main rectangle explicitly. Never search for a valid word.
    """
    if (not isinstance(box, (tuple, list)) or not all(type(v) is int for v in box)
            or tuple(box) not in (_CLASSIC, _LEFT, _INSET)):
        raise ValueError("Expected the Classic or left Main rectangle")
    x, y, w, h = box
    return _read_roi(_pixels(a1)[y:y+h, x:x+w])


def _read_roi(roi):
    # Floor each scaled centre independently. A rounded constant step would drift.
    h, w = roi.shape[:2]
    centres = _X * w // 1280
    gaps = (_X[:-1] + 17) * w // 1280
    y = 242 * h // 720
    # Require a neutral 5x19 interior per cell, with dark gaps and margins.
    band = roi[y-9:y+10, :, :3]
    cells = band[:, centres[:, None] + np.arange(-2, 3)]
    dark = cells.max(axis=(0, 2, 3)) <= 95
    light = cells.min(axis=(0, 2, 3)) >= 160
    if (not (dark | light).all() or np.ptp(cells, axis=3).max() > 16
            or band[:, gaps].max() > 95
            or roi[[y-17, y+17]][:, centres, :3].max() > 95):
        return None

    word, inverse = np.packbits(light, bitorder="big").view(">u2").tolist()
    if (word & 0x8000) == 0 or (word ^ inverse) != 0xffff:
        return None
    index = (word >> 5) & 0x3ff
    if index >= 720 or (word & 31) != (zlib.crc32(index.to_bytes(2, "big")) & 31):
        return None
    return index


def matches_projection(a1, expected_id, projected) -> bool:
    """Check both the bound Main ID and the exact filtered CSI crop in A1 channel order.

    The caller must establish the capture/offer/latch link independently.
    """
    if not isinstance(projected, np.ndarray) or projected.dtype != np.uint8 or projected.shape != (279, 496, 3):
        raise ValueError("Expected a 496x279 three-channel projection")
    return (type(expected_id) is int and read_id(a1) == expected_id
            and np.array_equal(_pixels(a1)[291:570, 712:1208, :3], projected))
