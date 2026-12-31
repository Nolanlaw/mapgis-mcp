"""Bounded-memory checks for RGB print rasters."""
import math

import cv2
import numpy as np

from ..foundation import BridgeError


def check_tiff_ink(raster, *, empty='PLOT_EXPORT_EMPTY_IMAGE',
                   insufficient='PLOT_EXPORT_INSUFFICIENT_INK'):
    """Exclude isolated specks. A long thin stroke can cover very little paper."""
    width, height = raster.width, raster.height
    minimum = max(8, int(width * height * 1e-4))
    stripe = max(1, 1_000_000 // width)
    ink = supported = 0
    left, top, right, bottom = width, height, 0, 0
    for start in range(0, height, stripe):
        end = min(start + stripe, height)
        # One row of overlap makes diagonal lines continuous at strip boundaries.
        first, last = max(0, start - 1), min(height, end + 1)
        rgb = raster.read(window=((first, last), (0, width)))
        mask = np.any(rgb < 245, axis=0).astype(np.uint8)
        rows = slice(start - first, end - first)
        ink += int(mask[rows].sum())
        neighbours = cv2.boxFilter(mask, -1, (3, 3), normalize=False, borderType=cv2.BORDER_CONSTANT)
        useful = mask[rows] & (neighbours[rows] > 1)
        count = int(useful.sum())
        if count:
            supported += count
            x, y, w, h = cv2.boundingRect(useful)
            left, top = min(left, x), min(top, start + y)
            right, bottom = max(right, x + w), max(bottom, start + y + h)
    if not ink:
        raise BridgeError(empty)
    span = max(0, right - left, bottom - top)
    if supported < 8 or (supported < minimum and span < max(8, math.ceil(max(width, height) * .01))):
        raise BridgeError(f'{insufficient}: {supported} supported pixels, span {span}px')
    return ink
