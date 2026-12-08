"""Conservative surface retouching and in-plane alignment for opaque packshots."""
import math

import numpy as np
from PIL import Image


def confirmed_mask(darkness, radius, cv2):
    """Use the click to select a spot. The search circle is never the repair mask."""
    y, x = np.ogrid[-radius:radius+1, -radius:radius+1]
    circle = x*x + y*y <= radius*radius
    peak = darkness[circle & (x*x + y*y <= min(radius, 3)**2)].max()
    if peak < 16:
        return None
    for threshold in dict.fromkeys((max(10, min(14, int(peak) // 5)), max(16, int(peak) // 2))):
        _, labels = cv2.connectedComponents((circle & (darkness >= threshold)).astype(np.uint8), connectivity=8)
        rows, cols = np.nonzero(labels)
        if not len(rows):
            continue
        distance = (rows - radius)**2 + (cols - radius)**2
        nearest = int(distance.argmin())
        if distance[nearest] > min(radius, 3)**2:
            continue
        spot = labels == labels[rows[nearest], cols[nearest]]
        if not np.any(spot & (x*x + y*y > (radius-.5)**2)):
            return spot
    return None


def flat_patch(rgb, lab, spot, donors):
    """Keep gentle color gradients on smooth print without copying row noise."""
    if donors.sum() < 12:
        return None
    yy, xx = np.indices(spot.shape)
    design = np.stack((xx, yy, np.ones_like(xx)), axis=-1)
    samples, material = design[donors], lab[donors]
    fit = np.linalg.lstsq(samples, material, rcond=None)[0]
    error = np.abs(material - samples @ fit)
    consistent = (error <= (7, 5, 5)).all(axis=1)
    if consistent.sum() < .9 * len(samples):
        return None
    samples, material = samples[consistent], material[consistent]
    # Neutral cap stock often has narrow ribs. Use directional sampling
    # unless the measured surface is almost perfectly flat.
    chromatic = np.max(np.abs(np.median(material[:, 1:], axis=0)-128)) > 17
    limits = (4.5, 2.5, 2.5) if chromatic else (1.25, 1.25, 1.25)
    fit = np.linalg.lstsq(samples, material, rcond=None)[0]
    error = np.abs(material - samples @ fit)
    if np.any(np.percentile(error, 90, axis=0) > limits):
        return None
    fit = np.linalg.lstsq(samples, rgb[donors][consistent], rcond=None)[0]
    patch = rgb.copy()
    patch[spot] = np.clip(np.rint(design[spot] @ fit), 0, 255).astype(np.uint8)
    return patch


def texture_patch(rgb, lab, spot, donors):
    """Interpolate along the axis with matching intact material on both sides."""
    best = None
    for vertical in (False, True):
        target = spot.T if vertical else spot
        valid = donors.T if vertical else donors
        colors = rgb.swapaxes(0, 1) if vertical else rgb
        material = lab.swapaxes(0, 1) if vertical else lab
        runs = []
        errors = []
        for row in np.flatnonzero(target.any(axis=1)):
            pixels = np.flatnonzero(target[row])
            for run in np.split(pixels, np.flatnonzero(np.diff(pixels) > 1) + 1):
                left, right = run[0]-1, run[-1]+1
                if not (0 <= left < right < target.shape[1] and valid[row, left] and valid[row, right]):
                    break
                error = np.max(np.abs(material[row, left]-material[row, right]) / (25, 12, 12))
                if error > 1:
                    break
                errors.append(error)
                runs.append((row, run, left, right))
            else:
                continue
            break
        else:
            score = float(np.mean(errors))
            if best is None or score < best[0]:
                best = (score, vertical, colors, runs)
    if best is None:
        return None
    _, vertical, colors, runs = best
    patch = colors.copy()
    for row, run, left, right in runs:
        weight = ((run - left) / (right-left))[:, None]
        patch[row, run] = np.rint(colors[row, left]*(1-weight) + colors[row, right]*weight)
    return patch.swapaxes(0, 1) if vertical else patch


def clean_surface(image, points=(), *, automatic=True):
    """Retouch selected pixels only. Coordinates are relative to the subject crop."""
    if not automatic and not points:
        return image, {'mode': 'off', 'regions': [], 'pixels_changed': 0}
    try:
        import cv2
    except ImportError:
        if points:
            raise ValueError('污点精修需要本地 OpenCV：opencv-python-headless') from None
        return image, {'mode': 'opencv-unavailable', 'regions': [], 'pixels_changed': 0}

    rgba = np.array(image)
    rgb = np.ascontiguousarray(rgba[:, :, :3])
    opaque = rgba[:, :, 3] >= 250
    short_side = min(image.size)
    span = max(3, min(14, round(short_side * .045)))
    interior = cv2.erode(opaque.astype(np.uint8), np.ones((5, 5), np.uint8),
                         borderType=cv2.BORDER_CONSTANT, borderValue=0).astype(bool)
    repair = np.zeros(opaque.shape, dtype=np.uint8)
    if (automatic and short_side >= 32) or points:
        lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)
        light = lab[:, :, 0]
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (span * 2 + 1, span * 2 + 1))
        darkness = cv2.morphologyEx(light, cv2.MORPH_BLACKHAT, kernel)
    if automatic and short_side >= 32:
        candidates = (darkness >= 16) & interior
        _, labels, boxes, _ = cv2.connectedComponentsWithStats(candidates.astype(np.uint8), connectivity=8)
        for label, (x, y, w, h, area) in enumerate(boxes[1:], 1):
            if not (1 <= area <= span * span * .6 and max(w, h) <= span
                    and max(w, h) <= 3 * min(w, h)):
                continue
            pad = min(span, max(4, max(w, h)+1))
            if x < pad or y < pad or x+w+pad > image.width or y+h+pad > image.height:
                continue
            region = np.s_[y-pad:y+h+pad, x-pad:x+w+pad]
            spot = labels[region] == label
            if darkness[region][spot].max() < 26:
                continue
            ring = ~cv2.dilate(spot.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
            if not interior[region].all() or np.any(candidates[region] & ring):
                continue
            material = lab[region][ring]
            lo, mid, hi = np.percentile(material, (10, 50, 90), axis=0)
            # Automatic edits stay on quiet, near-neutral stock. Colored print
            # and uncertain marks can only be cleaned at a confirmed point.
            if mid[0] >= 145 and np.max(np.abs(mid[1:]-128)) <= 17 and (hi-lo).max() <= 19:
                repair[region][spot] = 255

    unmatched = []
    for x, y, radius in points:
        if not (1 <= radius <= max(3, min(24, round(short_side * .12)))
                and radius < x < image.width-radius-1 and radius < y < image.height-radius-1):
            raise ValueError('污点坐标或半径超出实拍允许范围')
        region = np.s_[y-radius:y+radius+1, x-radius:x+radius+1]
        spot = confirmed_mask(darkness[region], radius, cv2)
        if spot is None or not interior[region][spot].all():
            unmatched.append([x, y, radius])
            continue
        repair[region][spot] = 255

    regions, unrepaired, pixels_changed = [], [], 0
    if repair.any():
        _, components, boxes, _ = cv2.connectedComponentsWithStats(repair, connectivity=8)
        donors = interior & (repair == 0)
        for label, (x, y, w, h, _) in enumerate(boxes[1:], 1):
            rect = [int(x), int(y), int(x+w), int(y+h)]
            region = np.s_[max(0,y-2):y+h+2, max(0,x-2):x+w+2]
            spot = components[region] == label
            colors = rgb[region]
            material = lab[region].astype(np.int16)
            patched = flat_patch(colors, material, spot, donors[region])
            if patched is None:
                patched = texture_patch(colors, material, spot, donors[region])
            if patched is None:
                unrepaired.append(rect)
                continue
            regions.append(rect)
            rgba[region][spot, :3] = patched[spot]
        changed = np.any(rgb != rgba[:, :, :3], axis=2)
        pixels_changed = int(np.count_nonzero(changed))
        image = Image.fromarray(rgba)
    return image, {'mode': 'auto' if automatic else 'confirmed-points',
                   'regions': regions, 'pixels_changed': pixels_changed,
                   'unrepaired_regions': unrepaired, 'unmatched_points': unmatched}


def alignment_angle(alpha):
    """Find a slight tilt around horizontal/vertical from stable body sections."""
    solid = np.asarray(alpha) >= 240
    horizontal = alpha.width > alpha.height
    if horizontal:
        solid = solid.T
    length, span = solid.shape
    if length < 50 or length < 1.4 * span:
        return 0.0
    top, bottom = round(length * .22), round(length * .88)
    band = solid[top:bottom]
    rows = np.arange(top, bottom)
    widths = band.sum(axis=1)
    left = band.argmax(axis=1)
    right = span - 1 - band[:, ::-1].argmax(axis=1)
    valid = (widths >= max(12, widths.max() * .55)) & (widths >= (right-left+1) * .94)
    rows, centers = rows[valid], (left[valid] + right[valid]) / 2
    if len(rows) < (bottom-top) * .8:
        return 0.0
    slope, intercept = np.polyfit(rows, centers, 1)
    residual = np.abs(centers - (slope * rows + intercept))
    if np.percentile(residual, 90) > max(1.25, span * .019):
        return 0.0
    slope_a = np.polyfit(rows[:len(rows)//2], centers[:len(rows)//2], 1)[0]
    slope_b = np.polyfit(rows[len(rows)//2:], centers[len(rows)//2:], 1)[0]
    if abs(slope_a-slope_b) > .045:
        return 0.0
    correction = math.degrees(math.atan(slope)) * (1 if horizontal else -1)
    return round(correction, 3) if .35 <= abs(correction) <= 10 else 0.0


def fit_canvas(image, size, fill, upscale_limit, angle):
    if angle:
        image = image.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    image = image.crop(image.getchannel('A').getbbox())
    scale = min(size * fill / max(image.size), upscale_limit)
    target = image.resize(tuple(max(1, round(v*scale)) for v in image.size), Image.Resampling.LANCZOS)
    canvas = Image.new('RGBA', (size, size))
    canvas.alpha_composite(target, ((size-target.width)//2, (size-target.height)//2))
    return canvas, target.size, scale
