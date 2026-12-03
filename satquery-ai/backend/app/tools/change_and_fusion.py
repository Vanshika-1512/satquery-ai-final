"""
Bi-temporal change detection and optical-SAR fusion fallback tools.
Classical, explainable computer-vision implementations (differencing,
thresholding, morphology) matching the SIH-mandated output structure:
change_map, change_regions, change_score.
"""
from __future__ import annotations
from typing import Dict, List, Optional, Tuple
import numpy as np
import cv2
from .vision_tools import compute_landcover_stats
from .spectral_analysis import analyze_spectral_and_biophysical_change


def align_shapes(a: np.ndarray, b: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    h = min(a.shape[0], b.shape[0])
    w = min(a.shape[1], b.shape[1])
    a_r = cv2.resize(a, (w, h), interpolation=cv2.INTER_AREA)
    b_r = cv2.resize(b, (w, h), interpolation=cv2.INTER_AREA)
    return a_r, b_r


def detect_change(
    img_t1: np.ndarray,
    img_t2: np.ndarray,
    sensitivity: float = 1.0,
    meta_t1: Optional[Dict] = None,
    meta_t2: Optional[Dict] = None,
) -> Dict:
    """sensitivity < 1.0 lowers the effective change threshold (more sensitive,
    used by the orchestrator's self-correction retry loop, Innovation #3);
    sensitivity == 1.0 is the standard Otsu-adaptive threshold."""
    a, b = align_shapes(img_t1, img_t2)
    rgb_diff = np.sqrt(np.mean((a.astype(np.float32) - b.astype(np.float32)) ** 2, axis=-1))
    lab_a = cv2.cvtColor(a, cv2.COLOR_RGB2LAB).astype(np.float32)
    lab_b = cv2.cvtColor(b, cv2.COLOR_RGB2LAB).astype(np.float32)
    lab_diff = np.sqrt(np.mean((lab_a - lab_b) ** 2, axis=-1))
    diff = np.clip(0.6 * rgb_diff + 0.4 * lab_diff, 0.0, 255.0)
    diff_blur = cv2.GaussianBlur(diff, (5, 5), 0)
    diff_blur_u8 = diff_blur.astype(np.uint8)

    # Otsu threshold bounded so widespread land-cover change (e.g. >50%
    # deforestation) is not cut in half, while suppressing noise on identical pairs
    otsu_val, _ = cv2.threshold(diff_blur_u8, 0, 255,
                                cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    eff_thresh = max(12.0, min(float(otsu_val), 34.0)) * sensitivity
    eff_thresh = max(1.0, min(254.0, eff_thresh))
    _, change_mask = cv2.threshold(diff_blur_u8, eff_thresh, 255, cv2.THRESH_BINARY)
    kernel = np.ones((3, 3), np.uint8)
    change_mask = cv2.morphologyEx(change_mask, cv2.MORPH_OPEN, kernel)
    change_mask = cv2.morphologyEx(change_mask, cv2.MORPH_CLOSE, kernel)

    change_pct = float(np.sum(change_mask > 0)) / change_mask.size * 100.0

    contours, _ = cv2.findContours(change_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_area = 0.001 * change_mask.size
    diff_norm = diff_blur / (diff_blur.max() + 1e-6)
    regions = []
    for c in contours:
        area = cv2.contourArea(c)
        if area >= min_area:
            x, y, w, h = cv2.boundingRect(c)
            # Region confidence (Innovation #11): mean normalized diff intensity
            # within the region -- a strong, consistent difference is more
            # trustworthy than a faint one that just cleared the Otsu threshold.
            region_diff = diff_norm[y:y + h, x:x + w]
            region_confidence = float(np.clip(0.4 + region_diff.mean() * 1.2, 0.2, 0.97))
            regions.append({"x": int(x), "y": int(y), "w": int(w), "h": int(h),
                             "area_pct": float(area) / change_mask.size * 100.0,
                             "confidence": round(region_confidence, 3)})
    regions = sorted(regions, key=lambda r: -r["area_pct"])[:10]

    stats_a = compute_landcover_stats(a)
    stats_b = compute_landcover_stats(b)

    # Advanced Spectral & Biophysical Analysis (Global + Per-Region)
    spectral_analysis = analyze_spectral_and_biophysical_change(
        a, b, regions=regions, meta_a=meta_t1, meta_b=meta_t2
    )

    # Visualization: change map heat overlay + red-highlighted overlay on "after" image
    heat = cv2.applyColorMap(diff_blur.astype(np.uint8), cv2.COLORMAP_JET)
    heat_rgb = cv2.cvtColor(heat, cv2.COLOR_BGR2RGB)

    overlay = b.copy()
    red = np.zeros_like(overlay)
    red[..., 0] = 255
    alpha = (change_mask > 0).astype(np.float32)[..., None] * 0.5
    overlay = (overlay * (1 - alpha) + red * alpha).astype(np.uint8)

    # Uncertainty-aware region outlines (Innovation #11): outline each region
    # in green/amber/red based on its own confidence, with a text label.
    for r in regions:
        conf = r["confidence"]
        box_color = (60, 220, 100) if conf >= 0.75 else (255, 180, 40) if conf >= 0.5 else (255, 70, 70)
        cv2.rectangle(overlay, (r["x"], r["y"]), (r["x"] + r["w"], r["y"] + r["h"]), box_color, 2)
        cv2.putText(overlay, f"{conf*100:.0f}%", (r["x"], max(12, r["y"] - 5)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.4, box_color, 1, cv2.LINE_AA)

    return {
        "aligned_before": a,
        "aligned_after": b,
        "change_mask": change_mask,
        "change_heatmap": heat_rgb,
        "change_overlay": overlay,
        "change_regions": regions,
        "change_pct": change_pct,
        "stats_before": stats_a,
        "stats_after": stats_b,
        "advanced_change_analysis": spectral_analysis,
    }


def change_vqa_answer(query: str, change_result: Dict) -> Tuple[str, float, List[str], Dict[str, float]]:
    q = query.lower()
    sa, sb = change_result["stats_before"], change_result["stats_after"]
    change_pct = change_result["change_pct"]
    evidence = [f"Overall changed area estimated at {change_pct:.1f}% of the scene "
                f"({len(change_result['change_regions'])} distinct change regions detected)"]
    # Signals surfaced for the knowledge-grounding layer (Innovation #8)
    delta_signals = {
        "change_pct": change_pct,
        "built_up_delta": sb["built_up_pct"] - sa["built_up_pct"],
        "water_delta": sb["water_pct"] - sa["water_pct"],
        "vegetation_delta": sb["vegetation_pct"] - sa["vegetation_pct"],
        "bare_soil_delta": sb["bare_soil_pct"] - sa["bare_soil_pct"],
    }

    def trend(key, label):
        delta = sb[key] - sa[key]
        if abs(delta) < 1.0:
            return f"{label} remained roughly unchanged ({sa[key]:.1f}% -> {sb[key]:.1f}%)"
        direction = "increased" if delta > 0 else "decreased"
        return f"{label} {direction} from {sa[key]:.1f}% to {sb[key]:.1f}%"

    if "built" in q or "urban" in q:
        evidence.append(trend("built_up_pct", "Built-up coverage"))
        delta = sb["built_up_pct"] - sa["built_up_pct"]
        if delta > 1.0:
            answer = f"Built-up area has increased between the two dates ({sa['built_up_pct']:.1f}% -> {sb['built_up_pct']:.1f}%)."
        elif delta < -1.0:
            answer = f"Built-up area has decreased between the two dates ({sa['built_up_pct']:.1f}% -> {sb['built_up_pct']:.1f}%)."
        else:
            answer = f"Built-up area has remained approximately unchanged ({sa['built_up_pct']:.1f}% -> {sb['built_up_pct']:.1f}%)."
        conf = min(0.92, 0.55 + abs(delta) / 20)
        return answer, conf, evidence, delta_signals

    if "water" in q or "flood" in q:
        evidence.append(trend("water_pct", "Water coverage"))
        delta = sb["water_pct"] - sa["water_pct"]
        if delta > 1.0:
            answer = f"Water-covered area has increased ({sa['water_pct']:.1f}% -> {sb['water_pct']:.1f}%), consistent with flooding or inundation."
        elif delta < -1.0:
            answer = f"Water-covered area has decreased ({sa['water_pct']:.1f}% -> {sb['water_pct']:.1f}%), consistent with recession/drying."
        else:
            answer = f"Water-covered area is approximately unchanged ({sa['water_pct']:.1f}% -> {sb['water_pct']:.1f}%)."
        conf = min(0.92, 0.55 + abs(delta) / 20)
        return answer, conf, evidence, delta_signals

    if any(k in q for k in ("vegetation", "forest", "crop", "deforest", "tree", "canopy", "green")):
        evidence.append(trend("vegetation_pct", "Vegetation coverage"))
        evidence.append(trend("bare_soil_pct", "Cleared/agricultural soil"))
        delta = sb["vegetation_pct"] - sa["vegetation_pct"]
        soil_delta = sb["bare_soil_pct"] - sa["bare_soil_pct"]
        direction = "increased" if delta > 1 else ("decreased" if delta < -1 else "remained stable")
        extra = ""
        if delta < -5.0 and soil_delta > 5.0:
            extra = f" Cleared ground/agricultural soil expanded from {sa['bare_soil_pct']:.1f}% to {sb['bare_soil_pct']:.1f}%."
        answer = f"Vegetation coverage has {direction} ({sa['vegetation_pct']:.1f}% -> {sb['vegetation_pct']:.1f}%).{extra}"
        conf = min(0.92, 0.55 + abs(delta) / 20)
        return answer, conf, evidence, delta_signals

    if any(k in q for k in ("soil", "bare", "clear", "agricultur", "farm", "land")):
        evidence.append(trend("bare_soil_pct", "Bare/agricultural soil"))
        evidence.append(trend("vegetation_pct", "Vegetation coverage"))
        delta = sb["bare_soil_pct"] - sa["bare_soil_pct"]
        direction = "increased" if delta > 1 else ("decreased" if delta < -1 else "remained stable")
        answer = (
            f"Exposed/agricultural soil coverage has {direction} ({sa['bare_soil_pct']:.1f}% -> {sb['bare_soil_pct']:.1f}%), "
            f"while vegetation shifted from {sa['vegetation_pct']:.1f}% to {sb['vegetation_pct']:.1f}%."
        )
        conf = min(0.90, 0.55 + abs(delta) / 20)
        return answer, conf, evidence, delta_signals

    if "what changed" in q or "where" in q or "describe" in q:
        top_region = change_result["change_regions"][0] if change_result["change_regions"] else None
        loc = ""
        if top_region:
            loc = f" The largest change region covers approximately {top_region['area_pct']:.1f}% of the scene."
        evidence.append(trend("vegetation_pct", "Vegetation coverage"))
        evidence.append(trend("bare_soil_pct", "Cleared/agricultural soil"))
        evidence.append(trend("built_up_pct", "Built-up coverage"))
        answer = (f"Approximately {change_pct:.1f}% of the scene changed between the two acquisition dates."
                   f"{loc} Vegetation moved from {sa['vegetation_pct']:.1f}% to {sb['vegetation_pct']:.1f}%, "
                   f"bare/agricultural soil from {sa['bare_soil_pct']:.1f}% to {sb['bare_soil_pct']:.1f}%, "
                   f"built-up coverage from {sa['built_up_pct']:.1f}% to {sb['built_up_pct']:.1f}%, "
                   f"and water from {sa['water_pct']:.1f}% to {sb['water_pct']:.1f}%.")
        conf = min(0.9, 0.5 + change_pct / 40)
        return answer, conf, evidence, delta_signals

    evidence.append(trend("vegetation_pct", "Vegetation coverage"))
    evidence.append(trend("bare_soil_pct", "Cleared/agricultural soil"))
    answer = (f"Overall change magnitude is {change_pct:.1f}% of the scene area, detected across "
              f"{len(change_result['change_regions'])} regions. Vegetation shifted from "
              f"{sa['vegetation_pct']:.1f}% to {sb['vegetation_pct']:.1f}% and "
              f"bare/agricultural soil from {sa['bare_soil_pct']:.1f}% to {sb['bare_soil_pct']:.1f}%.")
    conf = min(0.85, 0.5 + change_pct / 40)
    return answer, conf, evidence, delta_signals


def optical_sar_fusion(optical_rgb: np.ndarray, sar_rgb: np.ndarray, query: str) -> Dict:
    from .vision_tools import _classify_landcover_masks

    a, b = align_shapes(optical_rgb, sar_rgb)
    optical_stats = compute_landcover_stats(a)
    opt_masks, v_opt, _ = _classify_landcover_masks(a)
    hsv_opt = cv2.cvtColor(a, cv2.COLOR_RGB2HSV)
    s_opt = hsv_opt[..., 1].astype(np.float32)

    sar_gray = cv2.cvtColor(b, cv2.COLOR_RGB2GRAY).astype(np.float32)
    sar_gray_u8 = sar_gray.astype(np.uint8)
    # Log-scale backscatter visualization (SAR-specific handling)
    sar_log = np.log1p(sar_gray)
    sar_log_norm = ((sar_log - sar_log.min()) / (sar_log.max() - sar_log.min() + 1e-6) * 255).astype(np.uint8)

    # Adaptive Otsu separation between low-backscatter water & land/structure in SAR
    sar_otsu, _ = cv2.threshold(sar_gray_u8, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    sar_water_thresh = min(max(float(sar_otsu) * 0.60, 20.0), 48.0)

    sar_specular_dark = sar_gray < sar_water_thresh
    sar_low_backscatter = sar_gray < max(sar_water_thresh, float(np.percentile(sar_gray, 25)))

    local_mean = cv2.blur(sar_gray, (7, 7))
    local_var = cv2.GaussianBlur(np.abs(cv2.Laplacian(sar_gray, cv2.CV_32F)), (5, 5), 0)
    sar_urban_cue = (
        (local_mean > max(float(sar_otsu) * 1.10, float(np.percentile(local_mean, 55))))
        & (local_var > float(np.percentile(local_var, 48)))
    )

    water_mask_opt = opt_masks["water"]
    builtup_mask_opt = opt_masks["built_up"]
    veg_mask_opt = opt_masks["vegetation"]
    soil_mask_opt = opt_masks["bare_soil"]
    cloud_opt = (s_opt < 28.0) & (v_opt > 215.0)

    # Fused water: optical water corroborated by SAR low backscatter, plus pure
    # dark specular radar water (resolves narrow canals & shadowed/clouded bays)
    fused_water = (water_mask_opt & (sar_gray < float(sar_otsu))) | (
        sar_specular_dark & (~builtup_mask_opt)
    )
    # Remove tiny 1-2 px speckle noise from fused_water
    k3 = np.ones((3, 3), np.uint8)
    fused_water = cv2.morphologyEx(fused_water.astype(np.uint8), cv2.MORPH_OPEN, k3) > 0

    # Fused built-up: optical built-up or SAR bright double-bounce structure,
    # excluding confirmed water and clear optical vegetation
    fused_builtup = (~fused_water) & (~(veg_mask_opt & (~cloud_opt))) & (
        builtup_mask_opt | sar_urban_cue
    )

    # Remaining vegetated and bare-soil surfaces
    fused_veg = veg_mask_opt & (~fused_water) & (~fused_builtup)
    fused_soil = soil_mask_opt & (~fused_water) & (~fused_builtup) & (~fused_veg)

    # Detect bright maritime targets (vessels/ships) inside open water bays
    water_closed = cv2.morphologyEx(fused_water.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    water_interior = cv2.erode(water_closed, np.ones((17, 17), np.uint8)) > 0
    vessel_mask = water_interior & (sar_gray > max(140.0, float(sar_otsu) * 1.7))
    n_labels, _, stats_cc, _ = cv2.connectedComponentsWithStats(vessel_mask.astype(np.uint8))
    vessel_count = 0
    max_vessel_px = max(25, int(0.005 * fused_water.size))
    for lbl in range(1, n_labels):
        area_px = int(stats_cc[lbl, cv2.CC_STAT_AREA])
        if 2 <= area_px <= max_vessel_px:
            vessel_count += 1

    fused_vis = a.copy()
    overlay = np.zeros_like(fused_vis)
    overlay[fused_water] = [0, 120, 255]
    overlay[fused_builtup] = [255, 60, 60]
    overlay[fused_veg] = [40, 180, 90]
    alpha = 0.45
    mask_any = (fused_water | fused_builtup | fused_veg)[..., None].astype(np.float32) * alpha
    fused_vis = (fused_vis * (1 - mask_any) + overlay * mask_any).astype(np.uint8)

    total_px = float(fused_water.size)
    water_pct = float(np.sum(fused_water)) / total_px * 100.0
    builtup_pct = float(np.sum(fused_builtup)) / total_px * 100.0
    veg_pct = float(np.sum(fused_veg)) / total_px * 100.0
    soil_pct = float(np.sum(fused_soil)) / total_px * 100.0
    cloud_pct = float(np.sum(cloud_opt)) / total_px * 100.0

    # Cross-modal agreement across water and built-up cues
    water_union = np.sum(water_mask_opt | sar_low_backscatter)
    water_iou = float(np.sum(water_mask_opt & sar_low_backscatter)) / max(1, water_union)
    urban_union = np.sum(builtup_mask_opt | sar_urban_cue)
    urban_iou = float(np.sum(builtup_mask_opt & sar_urban_cue)) / max(1, urban_union)
    if water_mask_opt.any() and builtup_mask_opt.any():
        agreement = 0.55 * water_iou + 0.45 * urban_iou
    elif water_mask_opt.any():
        agreement = water_iou
    else:
        agreement = urban_iou

    # Build query-specific fused answer
    q = (query or "").lower()
    if any(k in q for k in ("ship", "vessel", "boat", "maritime", "harbor", "port")):
        vessel_note = (
            f"{vessel_count} bright radar point target(s) consistent with maritime vessels or buoys detected within open water."
            if vessel_count > 0 else
            "No distinct isolated bright vessel signatures detected inside open-water interiors."
        )
        answer = (
            f"Fused optical-SAR maritime inspection identifies water covering ~{water_pct:.1f}% of the scene "
            f"(specular low SAR backscatter < {sar_water_thresh:.0f}). {vessel_note} "
            f"Surrounding built-up port/urban infrastructure covers ~{builtup_pct:.1f}%."
        )
    elif any(k in q for k in ("cloud", "weather", "haze", "penetrat")):
        answer = (
            f"Optical cloud/bright-haze coverage is estimated at ~{cloud_pct:.1f}%. "
            f"Using C-band SAR backscatter beneath optical imagery, the fused model identifies "
            f"~{water_pct:.1f}% water, ~{builtup_pct:.1f}% built-up structures, and ~{veg_pct:.1f}% vegetation."
        )
    elif any(k in q for k in ("vegetation", "park", "forest", "green", "tree", "crop")):
        answer = (
            f"Optical multispectral cues combined with SAR volumetric scattering identify vegetation covering "
            f"~{veg_pct:.1f}% of the scene (separated from ~{builtup_pct:.1f}% built-up structures and "
            f"~{water_pct:.1f}% specular water bodies)."
        )
    elif any(k in q for k in ("water", "flood", "river", "lake", "sea", "bay", "canal")) and not any(
        k in q for k in ("built", "urban", "building")
    ):
        answer = (
            f"Fused optical-SAR analysis identifies water bodies covering ~{water_pct:.1f}% of the scene "
            f"(optical spectral cue = {optical_stats['water_pct']:.1f}%, expanded by SAR specular low-backscatter "
            f"detection across bays/canals). Built-up areas cover ~{builtup_pct:.1f}% and vegetation ~{veg_pct:.1f}%."
        )
    elif any(k in q for k in ("built", "urban", "building", "city", "infrastructure")) and not any(
        k in q for k in ("water", "flood", "river", "lake", "sea")
    ):
        answer = (
            f"Fused optical-SAR analysis identifies built-up/urban structures covering ~{builtup_pct:.1f}% of the scene "
            f"(combining optical concrete/structural cues = {optical_stats['built_up_pct']:.1f}% with SAR "
            f"double-bounce backscatter), while vegetation accounts for ~{veg_pct:.1f}% and water ~{water_pct:.1f}%."
        )
    else:
        vessel_txt = f" Open-water SAR inspection also flags {vessel_count} bright vessel-like target(s)." if vessel_count > 0 else ""
        answer = (
            f"Fused optical-SAR analysis identifies built-up areas covering ~{builtup_pct:.1f}%, "
            f"water bodies covering ~{water_pct:.1f}%, vegetation covering ~{veg_pct:.1f}%, and "
            f"bare/exposed ground ~{soil_pct:.1f}% of the scene.{vessel_txt} "
            f"Optical imagery contributed spectral color cues while SAR radar resolved specular water "
            f"boundaries and high-backscatter urban double-bounce structures."
        )

    return {
        "sar_backscatter_vis": np.stack([sar_log_norm] * 3, axis=-1),
        "fused_overlay": fused_vis,
        "optical_aligned": a,
        "sar_aligned": b,
        "water_pct_fused": water_pct,
        "builtup_pct_fused": builtup_pct,
        "vegetation_pct_fused": veg_pct,
        "bare_soil_pct_fused": soil_pct,
        "vessel_count": vessel_count,
        "cross_modal_agreement": agreement,
        "optical_stats": optical_stats,
        "answer": answer,
    }
