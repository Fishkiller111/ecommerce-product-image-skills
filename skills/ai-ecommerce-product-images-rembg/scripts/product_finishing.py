"""Conservative surface retouching and in-plane alignment for opaque packshots."""
import math

import numpy as np
from PIL import Image


def confirmed_mask(signal, radius, cv2):
    """Use the click to select a spot. The search circle is never the repair mask."""
    y, x = np.ogrid[-radius:radius+1, -radius:radius+1]
    circle = x*x + y*y <= radius*radius
    peak = signal[circle & (x*x + y*y <= min(radius, 3)**2)].max()
    if peak < 16:
        return None
    for threshold in dict.fromkeys((max(10, min(14, int(peak) // 5)), max(16, int(peak) // 2))):
        _, labels = cv2.connectedComponents((circle & (signal >= threshold)).astype(np.uint8), connectivity=8)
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


def _confirmed_color_deviation(lab_patch, radius, cv2):
    """Fallback anomaly signal for light scuffs or larger stains at a confirmed point."""
    y, x = np.ogrid[-radius:radius+1, -radius:radius+1]
    dist2 = x*x + y*y
    ring = (dist2 >= max(4, (radius * .72)**2)) & (dist2 <= radius*radius)
    if np.count_nonzero(ring) < 12:
        return None
    ring_lab = lab_patch[ring].astype(np.float32)
    lo, mid, hi = np.percentile(ring_lab, (10, 50, 90), axis=0)
    # Require a reasonably consistent surrounding collar so color corners stay untouched.
    if (hi - lo).max() > 32:
        return None
    delta = np.linalg.norm(lab_patch.astype(np.float32) - mid, axis=2)
    return confirmed_mask(delta, radius, cv2)


def flat_patch(rgb, lab, spot, donors):
    """Keep gentle color gradients on smooth print without copying row noise."""
    if donors.sum() < 12:
        return None
    yy, xx = np.indices(spot.shape)
    design = np.stack((xx, yy, np.ones_like(xx)), axis=-1)
    samples, material = design[donors], lab[donors]
    chromatic = np.max(np.abs(np.median(material[:, 1:], axis=0)-128)) > 17
    fit = np.linalg.lstsq(samples, material, rcond=None)[0]
    error = np.abs(material - samples @ fit)
    consistent = (error <= ((9, 6, 6) if chromatic else (7, 5, 5))).all(axis=1)
    if consistent.sum() < (.80 if chromatic else .90) * len(samples):
        return None
    samples, material = samples[consistent], material[consistent]
    # Neutral cap stock often has narrow ribs. Use directional sampling
    # unless the measured surface is almost perfectly flat.
    limits = (6.5, 3.5, 3.5) if chromatic else (1.25, 1.25, 1.25)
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


def _expand_feathered_spot(spot, drop_patch, cv2, *, threshold=10, edge_threshold=6):
    """Include immediate feathered halo pixels around a detected dark smudge."""
    outer = cv2.dilate(spot.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
    halo = outer & (drop_patch >= threshold)
    if np.any(halo & ~spot):
        _, labels = cv2.connectedComponents((spot | halo).astype(np.uint8), connectivity=8)
        keep = set(np.unique(labels[spot])) - {0}
        spot = np.isin(labels, list(keep))
    rim = cv2.dilate(spot.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool) & ~spot
    if edge_threshold is not None and np.any(rim & (drop_patch >= edge_threshold)):
        spot = spot | (rim & (drop_patch >= edge_threshold))
    return spot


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
    max_spot = max(span, min(26, round(short_side * .08)))
    interior = cv2.erode(opaque.astype(np.uint8), np.ones((5, 5), np.uint8),
                         borderType=cv2.BORDER_CONSTANT, borderValue=0).astype(bool)
    repair = np.zeros(opaque.shape, dtype=np.uint8)
    if (automatic and short_side >= 32) or points:
        lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)
        lab16 = lab.astype(np.int16)
        light = lab[:, :, 0]
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (span * 2 + 1, span * 2 + 1))
        darkness = cv2.morphologyEx(light, cv2.MORPH_BLACKHAT, kernel)
    if automatic and short_side >= 32:
        # Track A: subtle isolated spots on quiet, smooth near-neutral stock.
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
            if mid[0] >= 145 and np.max(np.abs(mid[1:]-128)) <= 17 and (hi-lo).max() <= 19:
                spot = _expand_feathered_spot(spot, darkness[region], cv2)
                repair[region][spot] = 255

        # Track B & C: clear isolated dark dust specks on ribbed light caps
        # and isolated dark/black smudges on uniform colored bands/panels.
        strong = (darkness >= 22) & interior
        _, s_labels, s_boxes, _ = cv2.connectedComponentsWithStats(strong.astype(np.uint8), connectivity=8)
        for label, (x, y, w, h, area) in enumerate(s_boxes[1:], 1):
            if not (2 <= area <= max_spot * max_spot * .6 and max(w, h) <= max_spot
                    and max(w, h) <= 2.5 * min(w, h)):
                continue
            pad = max(6, min(14, round(max(w, h) * .5) + 4))
            if x < pad or y < pad or x+w+pad > image.width or y+h+pad > image.height:
                continue
            region = np.s_[y-pad:y+h+pad, x-pad:x+w+pad]
            spot = s_labels[region] == label
            if np.any(repair[region][spot]):
                continue
            peak = int(darkness[region][spot].max())
            if peak < 40 or not interior[region].all():
                continue
            dil_in = cv2.dilate(spot.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
            dil_out = cv2.dilate(spot.astype(np.uint8), np.ones((9, 9), np.uint8)).astype(bool)
            collar = dil_out & ~dil_in
            if int(darkness[region][collar].max()) >= 30:
                continue
            mat = lab[region][collar]
            lo, mid, hi = np.percentile(mat, (10, 50, 90), axis=0)
            spread = hi - lo
            if not (spread[0] <= 22 and spread[1] <= 8 and spread[2] <= 8):
                continue

            collar_chroma = float(np.max(np.abs(mid[1:] - 128)))
            wpad = max(16, max(w, h) + 6)
            wy0, wy1 = max(0, y - wpad), min(image.height, y + h + wpad)
            wx0, wx1 = max(0, x - wpad), min(image.width, x + w + wpad)
            w_lab = lab16[wy0:wy1, wx0:wx1]
            w_int = interior[wy0:wy1, wx0:wx1]
            w_diff_ab = np.max(np.abs(w_lab[:, :, 1:] - mid[1:]), axis=2)
            w_diff_l = np.abs(w_lab[:, :, 0] - mid[0])

            matched = False
            if collar_chroma <= 17 and mid[0] >= 145 and max(w, h) <= span:
                # Track B: ribbed/textured neutral light stock (protecting text counters & barcodes).
                same_material = float(np.mean((w_diff_ab <= 12) & (w_diff_l <= 38) & w_int))
                other_strong_dark = np.any(
                    (darkness[wy0:wy1, wx0:wx1] >= 45) & (s_labels[wy0:wy1, wx0:wx1] != label)
                )
                if same_material >= .80 and not other_strong_dark:
                    matched = True
            elif collar_chroma > 17 and mid[0] >= 90 and peak >= 65:
                # Track C: isolated dark/black blotch on a uniform chromatic stripe/panel.
                fill_ratio = area / float(w * h)
                spot_vals = lab16[region][spot]
                spot_mid = np.median(spot_vals, axis=0)
                spot_chroma = float(np.max(np.abs(spot_mid[1:] - 128)))
                true_drop = float(mid[0] - spot_vals[:, 0].min())
                if (max(w, h) <= 2.0 * min(w, h) and fill_ratio >= .42
                        and spread[0] <= 20 and true_drop >= 65
                        and spot_chroma < collar_chroma * .72):
                    same_band = (w_diff_ab <= 14) & (w_diff_l <= 35) & w_int
                    other_dark = ((mid[0] - w_lab[:, :, 0]) >= 40) & (s_labels[wy0:wy1, wx0:wx1] != label) & w_int
                    w_spot = np.zeros_like(other_dark)
                    w_spot[y-wy0:y+h-wy0, x-wx0:x+w-wx0] = (s_labels[y:y+h, x:x+w] == label)
                    other_dark &= ~cv2.dilate(w_spot.astype(np.uint8), np.ones((7, 7), np.uint8)).astype(bool)
                    n_cc, cc_lbl = cv2.connectedComponents(other_dark.astype(np.uint8), connectivity=8)
                    peer_dark = False
                    for cid in range(1, n_cc):
                        cm = cc_lbl == cid
                        c_ring = cv2.dilate(cm.astype(np.uint8), np.ones((7, 7), np.uint8)).astype(bool) & ~cm
                        if c_ring.any() and float(np.mean(same_band[c_ring])) >= .60:
                            peer_dark = True
                            break
                    if not peer_dark:
                        matched = True
                        local_drop = np.clip(mid[0] - lab16[region][:, :, 0], 0, 255)
                        spot = _expand_feathered_spot(spot, local_drop, cv2)
                        if interior[region][spot].all():
                            repair[region][spot] = 255
                        continue

            if matched:
                spot = _expand_feathered_spot(spot, darkness[region], cv2)
                if interior[region][spot].all():
                    repair[region][spot] = 255

    unmatched = []
    max_radius = max(3, min(36, round(short_side * .15)))
    for x, y, radius in points:
        if not (1 <= radius <= max_radius
                and radius < x < image.width-radius-1 and radius < y < image.height-radius-1):
            raise ValueError('污点坐标或半径超出实拍允许范围')
        region = np.s_[y-radius:y+radius+1, x-radius:x+radius+1]
        spot = confirmed_mask(darkness[region], radius, cv2)
        if spot is None:
            spot = _confirmed_color_deviation(lab[region], radius, cv2)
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
            margin = max(2, min(6, round(max(w, h) * .20) + 1))
            region = np.s_[max(0, y-margin):min(image.height, y+h+margin),
                           max(0, x-margin):min(image.width, x+w+margin)]
            spot = components[region] == label
            colors = rgb[region]
            material = lab16[region]
            local_donors = donors[region]
            # Prefer a clean outer collar around larger spots so JPEG ringing on the
            # immediate 1px rim and neighboring stripes at box corners do not bleed in.
            outer_collar = (
                local_donors
                & cv2.dilate(spot.astype(np.uint8), np.ones((9, 9), np.uint8)).astype(bool)
                & ~cv2.dilate(spot.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
            ) if np.count_nonzero(spot) >= 60 else (
                local_donors & cv2.dilate(spot.astype(np.uint8), np.ones((7, 7), np.uint8)).astype(bool)
            )
            patched = flat_patch(colors, material, spot, outer_collar if outer_collar.sum() >= 12 else local_donors)
            if patched is None and outer_collar.sum() != local_donors.sum():
                patched = flat_patch(colors, material, spot, local_donors)
            if patched is None:
                patched = texture_patch(colors, material, spot, local_donors)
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
