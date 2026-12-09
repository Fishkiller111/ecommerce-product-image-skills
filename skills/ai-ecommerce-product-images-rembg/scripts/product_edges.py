"""Refine automatic masks against the original product photo."""
import math

import numpy as np
from PIL import Image


def _find_cap(rgb, seed):
    """Require a tapered end, two persistent side edges and a separate end edge."""
    import cv2

    widths = np.count_nonzero(seed, axis=1)
    ys = np.flatnonzero(widths >= max(4, widths.max()*.10))
    if not ys.size:
        return None, False
    top, end = ys[[0, -1]]
    length = end-top
    body_width = np.percentile(widths[ys], 85)
    if length < 2.5*body_width or body_width < 22:
        return None, False
    rows = np.arange(max(top, end-round(.34*body_width)), end-round(.13*body_width))
    left = np.argmax(seed[rows], axis=1)
    right = seed.shape[1]-1-np.argmax(seed[rows, ::-1], axis=1)
    width = float(np.median(right-left))
    if width < .40*body_width or width > .89*body_width:
        return None, False
    center = float(np.median((left+right)/2))
    step = max(2, round(width*.035))
    reach = min(round(.98*width), round(.20*length), rgb.shape[0]-end-step-1)
    if reach < .30*width:
        return None, True

    gray = cv2.GaussianBlur(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32), (0, 0), 1.15)
    starts = np.arange(end+max(8, round(.24*width)), end+reach+1)
    middle = slice(round(center-.22*width), round(center+.22*width)+1)
    end_change = (gray[starts+step, middle]-gray[starts-step, middle])
    terminal = np.median(end_change, axis=1)
    supported = (np.sign(terminal[:, None])*end_change > 2.4).mean(axis=1)
    candidates = np.argsort(np.abs(terminal)*supported)[::-1]
    for index in candidates[:8]:
        bottom = int(starts[index])
        if abs(terminal[index]) < 4 or supported[index] < .62:
            continue
        span = bottom-end
        probe = np.arange(end+round(.20*span), bottom-round(.20*span)+1)
        edges = []
        strengths = []
        for sign in (-1, 1):
            xs = np.sort(np.rint(center+sign*np.linspace(.21, .51, 36)*width).astype(int))
            xs = np.unique(xs[(xs >= step) & (xs < gray.shape[1]-step)])
            if not xs.size:
                break
            differences = gray[np.ix_(probe, xs+step)]-gray[np.ix_(probe, xs-step)]
            response = np.median(differences, axis=0)
            agreement = (np.sign(response)*differences > 1).mean(axis=0)
            best = int(np.argmax(np.abs(response)*agreement))
            if abs(response[best]) < 1.35 or agreement[best] < .50:
                break
            edges.append(int(xs[best]))
            strengths.append(abs(response[best]))
        if len(edges) != 2 or not .49*width <= edges[1]-edges[0] <= .94*width:
            continue

        if min(strengths) < 3 and (max(strengths) < 3.4 or abs(terminal[index]) < 7):
            continue

        # Allow for the curved end of a cylindrical cap, guided by weaker marks
        # near either side. The subsequent edge pass still uses the photo.
        x0, x1 = edges
        rounding = min(span*.20, (x1-x0)*.14)
        joined = end-max(3, round(.08*width))
        points = [(x0, joined), (x1, joined), (x1, bottom-rounding)]
        for angle in np.linspace(0, np.pi, 17):
            points.append(((x0+x1)/2+(x1-x0)/2*np.cos(angle), bottom-rounding+rounding*np.sin(angle)))
        patch = np.zeros_like(seed, dtype=np.uint8)
        cv2.fillPoly(patch, [np.rint(points).astype(np.int32)], 1)
        return patch.astype(bool), True
    return None, True


def _restore_cap(rgb, seed):
    import cv2

    count, _, stats, _ = cv2.connectedComponentsWithStats(seed.astype(np.uint8), connectivity=8)
    sizes = np.sort(stats[1:, cv2.CC_STAT_AREA])
    if count <= 1 or (len(sizes) > 1 and sizes[-2] > sizes[-1]*.07):
        return seed, 'not-applicable'
    ys, xs = np.where(seed)
    stride = max(1, len(xs)//20_000)
    coords = np.column_stack((xs[::stride], ys[::stride])).astype(np.float32)
    center, axes, variance = cv2.PCACompute2(coords, mean=None)
    if variance[0, 0] < 6*max(.01, variance[1, 0]):
        return seed, 'not-applicable'
    vx, vy = axes[0]
    angle = math.degrees(math.atan2(vy, vx))-90
    angle = (angle+90) % 180-90
    transform = cv2.getRotationMatrix2D(tuple(map(float, center[0])), angle, 1)
    corners = cv2.transform(np.array([[[0., 0.], [rgb.shape[1], 0.], [0., rgb.shape[0]],
                                       [rgb.shape[1], rgb.shape[0]]]], dtype=np.float32), transform)[0]
    origin = np.floor(corners.min(axis=0))
    size = tuple(np.ceil(corners.max(axis=0)-origin).astype(int))
    transform[:, 2] -= origin
    # Low-contrast end analysis only needs moderate resolution. Keep the
    # original resolution for tracing and antialiasing the final contour.
    scale = min(1, 2400/max(size))
    if scale < 1:
        transform *= scale
        size = tuple(math.ceil(value*scale) for value in size)
    aligned = cv2.warpAffine(rgb, transform, size, borderMode=cv2.BORDER_REPLICATE)
    aligned_seed = cv2.warpAffine(seed.astype(np.uint8), transform, size, flags=cv2.INTER_NEAREST).astype(bool)
    patch, tapered = _find_cap(aligned, aligned_seed)
    reverse, reverse_tapered = _find_cap(aligned[::-1], aligned_seed[::-1])
    if patch is None and reverse is None:
        return seed, 'check-tapered-end' if tapered or reverse_tapered else 'not-applicable'
    if patch is None:
        patch = reverse[::-1]
    elif reverse is not None:
        patch |= reverse[::-1]
    restored = cv2.warpAffine(patch.astype(np.uint8), cv2.invertAffineTransform(transform),
                              (seed.shape[1], seed.shape[0]), flags=cv2.INTER_NEAREST).astype(bool)
    return seed | restored, 'recovered-from-edge-evidence'


def _smooth(values, sigma):
    import cv2

    padding = round(3*sigma)+1
    wrapped = np.pad(values, ((padding, padding), (0, 0)), mode='wrap')
    return cv2.GaussianBlur(wrapped[:, None, :], (1, 2*padding+1), sigma)[padding:-padding, 0].reshape(values.shape)


def _guided_contours(rgb, seed, radius):
    import cv2

    # RETR_TREE retains holes and separate items. Approximate only subpixel wiggle.
    contours, _ = cv2.findContours(seed.astype(np.uint8), cv2.RETR_TREE, cv2.CHAIN_APPROX_NONE)
    photo = cv2.GaussianBlur(rgb, (0, 0), .7).astype(np.float32)
    offsets = np.arange(-radius, radius+.25, .5, dtype=np.float32)
    step = max(1.0, radius*.32)
    smooth_contours = []
    for contour in contours:
        if cv2.contourArea(contour) < 5:
            continue
        points = contour[:, 0, :].astype(np.float32)
        sigma = float(np.clip(.033*min(seed.shape), 9, 18))
        base = _smooth(points, 1.35)
        span = max(5, round(sigma*1.4))
        incoming = base-np.roll(base, span, axis=0)
        outgoing = np.roll(base, -span, axis=0)-base
        norms = np.linalg.norm(incoming, axis=1)*np.linalg.norm(outgoing, axis=1)
        straight = np.clip(((incoming*outgoing).sum(axis=1)/np.maximum(norms, 1e-4)-.45)/.5, 0, 1)
        base += (_smooth(points, sigma)-base)*straight[:, None]
        tangent = np.roll(base, -2, axis=0)-np.roll(base, 2, axis=0)
        normals = np.column_stack((-tangent[:, 1], tangent[:, 0]))
        normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-4)
        # OpenCV follows centers of pixels just inside each foreground boundary.
        base += .44*normals
        responses = []
        for offset in offsets:
            before = base+(offset-step)*normals
            after = base+(offset+step)*normals
            change = []
            for start in range(0, len(base), 16000):
                a, b = before[start:start+16000], after[start:start+16000]
                first = cv2.remap(photo, a[:, :1], a[:, 1:], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                second = cv2.remap(photo, b[:, :1], b[:, 1:], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
                change.append(np.linalg.norm(first[:, 0]-second[:, 0], axis=1))
            responses.append(np.concatenate(change))
        strengths = np.column_stack(responses)
        strengths = _smooth(strengths, max(3, radius*1.1))
        middle = int(np.argmin(abs(offsets)))
        winners = np.argmax(strengths-2.6*abs(offsets), axis=1)
        good = (strengths[np.arange(len(base)), winners] > np.maximum(9, strengths[:, middle]*1.10))
        shift = _smooth((offsets[winners]*good)[:, None], max(9, 1.85*radius))
        smooth_contours.append(base+shift*normals)
    return smooth_contours


def refine_product_mask(image, mask, *, recover_caps=True):
    """Conservative contour repair for an automatically masked opaque package."""
    import cv2

    max_alpha = mask.getextrema()[1]
    if max_alpha < 180:
        return mask, {'contour_refined': False, 'cap_check': 'low-alpha-check-source'}
    bounds = mask.point(lambda value: 255 if value >= max(104, round(max_alpha*.50)) else 0).getbbox()
    if not bounds:
        return mask, {'contour_refined': False, 'cap_check': 'empty-seed'}
    x0, y0, x1, y1 = bounds
    short_side = min(x1-x0, y1-y0)
    pad = min(round(short_side*1.1)+8, round(max(x1-x0, y1-y0)*.25)+8) if recover_caps else 8
    box = (max(0, x0-pad), max(0, y0-pad), min(image.width, x1+pad), min(image.height, y1+pad))
    if max(box[2]-box[0], box[3]-box[1]) >= 32767:
        return mask, {'contour_refined': False, 'cap_check': 'source-too-large-for-guided-refinement'}
    rgb = np.asarray(image.crop(box).convert('RGB'))
    seed = np.asarray(mask.crop(box)) >= max(104, round(max_alpha*.50))
    repaired, cap_status = _restore_cap(rgb, seed) if recover_caps else (seed, 'disabled')
    radius = round(float(np.clip(short_side*.009, 2, 6)))
    contours = _guided_contours(rgb, repaired, radius)
    if not contours:
        return mask, {'contour_refined': False, 'cap_check': cap_status}
    height, width = repaired.shape
    scale = max(1, min(4, math.isqrt(40_000_000//(height*width))))
    # Offset to the center of each original pixel for symmetric coverage.
    points = [np.rint((path+.5)*scale-.5).astype(np.int32) for path in contours]
    coverage = np.zeros((height*scale, width*scale), dtype=np.uint8)
    cv2.fillPoly(coverage, points, 255)
    local = Image.fromarray(coverage).resize((width, height), Image.Resampling.BOX)
    result = Image.new('L', image.size)
    result.paste(local, box[:2])
    return result, {'contour_refined': True, 'cap_check': cap_status, 'edge_search_radius_px': radius}


def _circular_true_spans(flags, max_gap=4):
    """Return contiguous index arrays on a circular contour after closing gaps <= max_gap."""
    n = len(flags)
    if n == 0 or not np.any(flags):
        return []
    if np.all(flags):
        return [np.arange(n, dtype=np.int32)]
    cut = int(np.flatnonzero(~flags)[0])
    rolled = np.roll(flags, -cut)
    diff = np.diff(np.concatenate(([0], rolled.astype(np.int8), [0])))
    starts = np.flatnonzero(diff == 1)
    ends = np.flatnonzero(diff == -1) - 1
    merged = []
    for s, e in zip(starts, ends):
        if merged and s - merged[-1][1] - 1 <= max_gap:
            merged[-1][1] = int(e)
        else:
            merged.append([int(s), int(e)])
    # Also check wrap-around gap between last and first run
    if len(merged) > 1 and (merged[0][0] + (n - 1 - merged[-1][1])) <= max_gap:
        last_s, _ = merged.pop()
        first_e = merged[0][1]
        seq = np.concatenate((np.arange(last_s, n, dtype=np.int32), np.arange(0, first_e + 1, dtype=np.int32)))
        merged_seqs = [(seq + cut) % n]
        for s, e in merged[1:]:
            merged_seqs.append((np.arange(s, e + 1, dtype=np.int32) + cut) % n)
        return merged_seqs
    return [(np.arange(s, e + 1, dtype=np.int32) + cut) % n for s, e in merged]


def _distance_and_nearest(core_mask):
    """Return (dist_inside_subject_fallback_unused, nearest_y, nearest_x) to True pixels in core_mask."""
    try:
        from scipy.ndimage import distance_transform_edt
        return distance_transform_edt(~core_mask, return_distances=False, return_indices=True)
    except ImportError:
        import cv2
        _, labels = cv2.distanceTransformWithLabels(
            (~core_mask).astype(np.uint8), cv2.DIST_L2, 5, labelType=cv2.DIST_LABEL_PIXEL
        )
        ys, xs = np.nonzero(core_mask)
        idx = np.clip(labels - 1, 0, len(ys) - 1)
        return ys[idx], xs[idx]


def _distance_inside(solid_mask):
    try:
        from scipy.ndimage import distance_transform_edt
        return distance_transform_edt(solid_mask)
    except ImportError:
        import cv2
        return cv2.distanceTransform(solid_mask.astype(np.uint8), cv2.DIST_L2, 5)


def trim_white_bg_dark_fringe(image, mask):
    """Detect and locally retract dark-gray cutout fringes on pre-cutout pure-white backgrounds.

    Only activates when the source background surrounding the subject is near-pure white
    (a secondary white-background JPEG where an earlier coarse cutout left dark neutral
    fringe pixels or protruding gray lobes along bright/pale packaging edges).
    """
    import cv2

    rgb = np.asarray(image.convert('RGB'))
    alpha = np.asarray(mask.convert('L'))
    seed = alpha >= 128
    if not seed.any():
        return mask, None, {'applied': False, 'reason': 'empty-mask'}

    k_out = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (41, 41))
    k_in = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
    outer_band = (cv2.dilate(seed.astype(np.uint8), k_out) > 0) & (cv2.dilate(seed.astype(np.uint8), k_in) == 0)
    if not outer_band.any():
        return mask, None, {'applied': False, 'reason': 'no-outer-band'}

    band_rgb = rgb[outer_band]
    band_luma = .2126 * band_rgb[:, 0] + .7152 * band_rgb[:, 1] + .0722 * band_rgb[:, 2]
    band_chroma = band_rgb.max(axis=1) - band_rgb.min(axis=1)
    white_ratio = float(np.mean((band_luma >= 246) & (band_chroma <= 10)))
    if white_ratio < .85 or float(np.median(band_luma)) < 250.0 or float(np.median(band_chroma)) > 6.0:
        return mask, None, {
            'applied': False,
            'reason': 'non-white-background',
            'outer_white_ratio': round(white_ratio, 4),
        }

    photo = cv2.GaussianBlur(rgb, (0, 0), .45).astype(np.float32)
    luma_img = .2126 * photo[..., 0] + .7152 * photo[..., 1] + .0722 * photo[..., 2]
    chroma_img = photo.max(axis=2) - photo.min(axis=2)

    contours, _ = cv2.findContours(seed.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    offsets = np.arange(-5.0, 14.5, .5, dtype=np.float32)  # index 10 corresponds to d = 0.0
    d0 = 10
    height, width = alpha.shape
    new_alpha = alpha.copy()
    rgb_fix_depth = np.zeros(alpha.shape, dtype=np.float32)
    kept_spans = []

    for contour in contours:
        if cv2.contourArea(contour) < 400:
            continue
        pts = contour[:, 0, :].astype(np.float32)
        n_pts = len(pts)
        if n_pts < 64:
            continue

        smooth_pts = _smooth(pts, 2.0)
        tangent = np.roll(smooth_pts, -3, axis=0) - np.roll(smooth_pts, 3, axis=0)
        normals = np.column_stack((-tangent[:, 1], tangent[:, 0]))
        normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-4)
        test_in = np.clip(np.rint(pts + 2.5 * normals).astype(int), [0, 0], [width - 1, height - 1])
        test_out = np.clip(np.rint(pts - 2.5 * normals).astype(int), [0, 0], [width - 1, height - 1])
        if seed[test_in[:, 1], test_in[:, 0]].mean() < seed[test_out[:, 1], test_out[:, 0]].mean():
            normals = -normals

        span_c = min(12, max(4, n_pts // 20))
        inc = smooth_pts - np.roll(smooth_pts, span_c, axis=0)
        out_v = np.roll(smooth_pts, -span_c, axis=0) - smooth_pts
        cos_ang = (inc * out_v).sum(axis=1) / np.maximum(
            np.linalg.norm(inc, axis=1) * np.linalg.norm(out_v, axis=1), 1e-4
        )

        # Sample luminance and chroma along inward normals in chunks to stay memory-light
        luma_prof = np.empty((n_pts, len(offsets)), dtype=np.float32)
        chroma_prof = np.empty((n_pts, len(offsets)), dtype=np.float32)
        for oi, dist in enumerate(offsets):
            coords = pts + dist * normals
            col_l, col_c = [], []
            for start in range(0, n_pts, 16000):
                chunk = coords[start:start + 16000]
                mx, my = chunk[:, :1], chunk[:, 1:]
                col_l.append(cv2.remap(luma_img, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)[:, 0])
                col_c.append(cv2.remap(chroma_img, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)[:, 0])
            luma_prof[:, oi] = np.concatenate(col_l)
            chroma_prof[:, oi] = np.concatenate(col_c)

        retract = np.zeros(n_pts, dtype=np.float32)
        strong = np.zeros(n_pts, dtype=bool)
        weak = np.zeros(n_pts, dtype=bool)

        for i in range(n_pts):
            if cos_ang[i] < .50:
                continue
            # Local exterior outside the fringe must be pure/near-pure white
            if float(np.median(luma_prof[i, 0:6])) < 244.0 or float(np.median(chroma_prof[i, 0:6])) > 12.0:
                continue
            # Immediate boundary onset: dark neutral fringe starts right at d in [-1.0, +2.0]
            near_slice = luma_prof[i, d0 - 2:d0 + 5]
            near_idx = (d0 - 2) + int(np.argmin(near_slice))
            l_near = float(luma_prof[i, near_idx])
            if l_near > 220.0 or float(chroma_prof[i, near_idx]) > 20.0:
                continue
            # Follow contiguous dark valley inward up to d = +6.0 px without jumping over a bright interior shelf
            v_idx = near_idx
            l_min = l_near
            for k in range(near_idx + 1, min(d0 + 13, len(offsets) - 4)):
                if luma_prof[i, k] > l_min + 16.0:
                    break
                if luma_prof[i, k] <= l_min:
                    l_min = float(luma_prof[i, k])
                    v_idx = k
            if float(chroma_prof[i, v_idx]) > 20.0:
                continue
            # Bright pale interior shoulder immediately behind the valley
            p_start = v_idx + 2
            p_end = min(v_idx + 14, len(offsets) - 2)
            if p_start >= p_end:
                continue
            p_idx = p_start + int(np.argmax(luma_prof[i, p_start:p_end]))
            l_peak = float(luma_prof[i, p_idx])
            if l_peak < 216.0:
                continue
            in_end = min(p_idx + 7, len(offsets))
            l_inside = float(np.median(luma_prof[i, p_idx:in_end]))
            c_inside = float(np.median(chroma_prof[i, p_idx:in_end]))
            rise_peak = l_peak - l_min
            rise_in = l_inside - l_min
            if l_inside < 210.0 or c_inside > 24.0:
                continue
            is_weak = l_min <= 220.0 and rise_peak >= 24.0 and rise_in >= 20.0
            is_strong = l_min <= 202.0 and rise_peak >= 36.0 and rise_in >= 30.0
            if not is_weak:
                continue
            thresh = l_min + .92 * rise_peak
            hits = np.flatnonzero(luma_prof[i, v_idx:p_idx + 1] >= thresh)
            if not hits.size:
                continue
            h_idx = v_idx + int(hits[0])
            if h_idx > v_idx and luma_prof[i, h_idx] > luma_prof[i, h_idx - 1]:
                frac = (thresh - luma_prof[i, h_idx - 1]) / (luma_prof[i, h_idx] - luma_prof[i, h_idx - 1])
                d_hit = float(offsets[h_idx - 1]) + .5 * float(np.clip(frac, 0.0, 1.0))
            else:
                d_hit = float(offsets[h_idx])
            if d_hit > .3:
                retract[i] = min(d_hit, 9.5)
                weak[i] = True
                strong[i] = is_strong

        for idxs in _circular_true_spans(weak, max_gap=8):
            comp_len = len(idxs)
            n_strong = int(strong[idxs].sum())
            fill_ratio = float(weak[idxs].mean())
            strong_ratio = n_strong / max(comp_len, 1)
            if comp_len < 32 or n_strong < 16 or fill_ratio < .78 or strong_ratio < .50:
                continue

            mean_n_raw = normals[idxs].mean(axis=0)
            n_coh = float(np.linalg.norm(mean_n_raw))
            if n_coh < .92:
                continue
            mean_n = mean_n_raw / max(n_coh, 1e-4)

            r_vals = retract[idxs]
            r_nz = r_vals[r_vals > 0]
            if not r_nz.size:
                continue
            r_med = float(np.median(r_nz))
            r_max = float(r_nz.max())

            s0, s1 = int(idxs[0]), int(idxs[-1])
            pre_idxs = np.array([(s0 - d) % n_pts for d in range(8, 22)])
            post_idxs = np.array([(s1 + d) % n_pts for d in range(8, 22)])
            p_s = pts[pre_idxs].mean(axis=0)
            p_e = pts[post_idxs].mean(axis=0)
            chord_vec = p_e - p_s
            chord_len = float(np.linalg.norm(chord_vec))
            if chord_len > 1.0:
                unit_c = chord_vec / chord_len
                proj = p_s + np.outer((pts[idxs] - p_s) @ unit_c, unit_c)
                outward = -((pts[idxs] - proj) @ mean_n)
                retracted_pts = pts[idxs] + retract[idxs, None] * normals[idxs]
                inward_after = (retracted_pts - proj) @ mean_n
                max_bulge = float(np.percentile(outward, 90))
                med_gouge = float(np.median(inward_after))
                gouge90 = float(np.percentile(inward_after, 90))
            else:
                max_bulge, med_gouge, gouge90 = 0.0, r_med, r_med

            t_pre = pts[(s0 - 4) % n_pts] - pts[(s0 - 22) % n_pts]
            t_post = pts[(s1 + 22) % n_pts] - pts[(s1 + 4) % n_pts]
            flank_cos = float((t_pre @ t_post) / max(np.linalg.norm(t_pre) * np.linalg.norm(t_post), 1e-4))

            is_thin_halo = r_med <= 4.2 and r_max <= 5.5 and med_gouge <= 3.5
            is_protruding_lobe = (
                4.2 < r_med <= 8.5
                and strong_ratio >= .65
                and max_bulge >= 1.8
                and med_gouge <= 3.8
                and gouge90 <= 4.5
            )
            if not (is_thin_halo or is_protruding_lobe):
                continue

            span_r = retract[idxs].copy()
            valid = span_r > 0
            if not valid.all():
                xs_all = np.arange(comp_len)
                span_r = np.interp(xs_all, xs_all[valid], span_r[valid]).astype(np.float32)
            ksize = min(21, max(7, (comp_len // 6) | 1))
            span_r = cv2.GaussianBlur(span_r[:, None], (1, ksize), ksize / 4.0)[:, 0]

            inner_curve = pts[idxs] + span_r[:, None] * normals[idxs]
            fix_d = 2.0

            if is_protruding_lobe and flank_cos >= .80 and chord_len > 1.0:
                s_pre = pts[(s0 - 12) % n_pts]
                s_post = pts[(s1 + 12) % n_pts]
                cv_dir = s_post - s_pre
                cv_len = float(np.linalg.norm(cv_dir))
                if cv_len > 1.0:
                    cu = cv_dir / cv_len
                    chord_pts = s_pre + np.outer((pts[idxs] - s_pre) @ cu, cu)
                    r_chord = ((chord_pts - pts[idxs]) * normals[idxs]).sum(axis=1)
                    residual = np.maximum(0.0, span_r - (r_chord + .8))
                    span_r_capped = np.minimum(span_r, np.maximum(0.0, r_chord + .8))
                    taper_n = 14
                    pre_curve = [pts[(s0 - d) % n_pts] for d in range(taper_n, 0, -1)]
                    post_curve = [pts[(s1 + d) % n_pts] for d in range(1, taper_n + 1)]
                    core_curve = pts[idxs] + span_r_capped[:, None] * normals[idxs]
                    full_curve = np.vstack([pre_curve, core_curve, post_curve]).astype(np.float32)
                    sm_full = cv2.GaussianBlur(full_curve[:, None, :], (1, 15), 3.0)[:, 0, :]
                    blend_w = np.ones(len(full_curve), dtype=np.float32)
                    blend_w[:taper_n] = np.linspace(0.0, 1.0, taper_n)
                    blend_w[-taper_n:] = np.linspace(1.0, 0.0, taper_n)
                    inner_curve = full_curve * (1.0 - blend_w[:, None]) + sm_full * blend_w[:, None]
                    fix_d = float(np.clip(2.2 + np.percentile(residual, 90), 2.5, 4.8))
            else:
                t_start = inner_curve[min(15, comp_len - 1)] - inner_curve[0]
                t_start /= max(float(np.linalg.norm(t_start)), 1e-4)
                t_end = inner_curve[-1] - inner_curve[max(0, comp_len - 16)]
                t_end /= max(float(np.linalg.norm(t_end)), 1e-4)
                near_corner_s = any(cos_ang[(s0 - d) % n_pts] < .68 for d in range(1, 18))
                near_corner_e = any(cos_ang[(s1 + d) % n_pts] < .68 for d in range(1, 18))

                parts = []
                if near_corner_s:
                    parts.append((inner_curve[0] - 14.0 * t_start)[None, :])
                else:
                    taper_n = 10
                    for d in range(taper_n, 0, -1):
                        w_t = .5 * (1.0 + math.cos(math.pi * d / (taper_n + 1)))
                        p_t = (s0 - d) % n_pts
                        parts.append((pts[p_t] + (span_r[0] * w_t) * normals[p_t])[None, :])
                parts.append(inner_curve)
                if near_corner_e:
                    parts.append((inner_curve[-1] + 14.0 * t_end)[None, :])
                else:
                    taper_n = 10
                    for d in range(1, taper_n + 1):
                        w_t = .5 * (1.0 + math.cos(math.pi * d / (taper_n + 1)))
                        p_t = (s1 + d) % n_pts
                        parts.append((pts[p_t] + (span_r[-1] * w_t) * normals[p_t])[None, :])
                inner_curve = np.vstack(parts).astype(np.float32)

            outer_curve = inner_curve - 16.0 * mean_n
            erase_poly = np.vstack([inner_curve, outer_curve[::-1]])
            x0 = max(0, int(math.floor(float(erase_poly[:, 0].min()))) - 4)
            y0 = max(0, int(math.floor(float(erase_poly[:, 1].min()))) - 4)
            x1 = min(width, int(math.ceil(float(erase_poly[:, 0].max()))) + 5)
            y1 = min(height, int(math.ceil(float(erase_poly[:, 1].max()))) + 5)
            bw, bh = x1 - x0, y1 - y0
            if bw <= 0 or bh <= 0:
                continue
            scale = max(1, min(4, math.isqrt(40_000_000 // max(1, bw * bh))))
            poly_hi = np.rint(((erase_poly - [x0, y0]) + .5) * scale - .5).astype(np.int32)
            erase_hi = np.zeros((bh * scale, bw * scale), dtype=np.uint8)
            cv2.fillPoly(erase_hi, [poly_hi], 255)
            erase_cov = np.asarray(Image.fromarray(erase_hi).resize((bw, bh), Image.Resampling.BOX))
            new_alpha[y0:y1, x0:x1] = np.minimum(new_alpha[y0:y1, x0:x1], 255 - erase_cov)

            rad_px = int(math.ceil(fix_d)) + 2
            tmp_zone = np.zeros((bh, bw), dtype=np.uint8)
            ic_local = np.rint(inner_curve - [x0, y0]).astype(np.int32)
            cv2.polylines(tmp_zone, [ic_local], False, 255, thickness=max(3, rad_px * 2))
            zone_bool = tmp_zone > 0
            rgb_fix_depth[y0:y1, x0:x1] = np.where(
                zone_bool,
                np.maximum(rgb_fix_depth[y0:y1, x0:x1], fix_d),
                rgb_fix_depth[y0:y1, x0:x1],
            )
            kept_spans.append({
                'kind': 'thin-halo' if is_thin_halo else 'protruding-lobe',
                'length_px': comp_len,
                'retract_median_px': round(r_med, 2),
                'edge_rgb_fix_px': round(fix_d, 2),
                'bbox': [
                    int(pts[idxs, 0].min()), int(pts[idxs, 1].min()),
                    int(pts[idxs, 0].max()), int(pts[idxs, 1].max()),
                ],
            })

    if not kept_spans:
        return mask, None, {
            'applied': False,
            'reason': 'no-fringe-detected',
            'outer_white_ratio': round(white_ratio, 4),
        }
    return Image.fromarray(new_alpha), rgb_fix_depth, {
        'applied': True,
        'outer_white_ratio': round(white_ratio, 4),
        'spans': kept_spans,
    }


def recover_retracted_edge_rgb(image, rgb_fix_depth):
    """Replace narrow residual dark-neutral fringe RGB along locally retracted pale edges."""
    if rgb_fix_depth is None:
        return image
    rgba = np.array(image)
    alpha = rgba[:, :, 3]
    zone = (rgb_fix_depth > 0) & (alpha > 0)
    if not zone.any():
        return image
    dist_in = _distance_inside(alpha >= 245)
    rgb_f = rgba[:, :, :3].astype(np.float32)
    luma = .2126 * rgb_f[..., 0] + .7152 * rgb_f[..., 1] + .0722 * rgb_f[..., 2]
    chroma = rgb_f.max(axis=2) - rgb_f.min(axis=2)
    max_d = float(rgb_fix_depth[zone].max())
    core = (alpha >= 250) & (dist_in >= max_d + 1.0) & (luma >= 205.0) & (chroma <= 28.0)
    if not core.any():
        return image
    near_y, near_x = _distance_and_nearest(core)
    in_band = zone & (dist_in < rgb_fix_depth + .5)
    is_dark_residual = (luma < 218.0) & (chroma <= 24.0)
    fix_mask = in_band & ((alpha < 250) | is_dark_residual)
    if not fix_mask.any():
        return image
    w_blend = np.clip((rgb_fix_depth + .5 - dist_in) / np.maximum(rgb_fix_depth * .45, 1.0), 0.0, 1.0)
    w_blend = np.where(alpha < 245, 1.0, w_blend)
    core_rgb = rgba[near_y[fix_mask], near_x[fix_mask], :3].astype(np.float32)
    cur_rgb = rgba[fix_mask, :3].astype(np.float32)
    w_m = w_blend[fix_mask, None]
    rgba[fix_mask, :3] = np.rint(cur_rgb * (1.0 - w_m) + core_rgb * w_m).astype(np.uint8)
    rgba[alpha == 0, :3] = 0
    return Image.fromarray(rgba)
