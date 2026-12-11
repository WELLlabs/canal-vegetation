"""Orchestrates a blockage job over one orthophoto and one bundled alignment.

For each 50 m reach whose centre falls inside the orthophoto, it reads a small
window, segments the canal with the fixed UNet, measures how much of the reach
corridor is still open channel, and classifies blockage. Results are written as
JSON, a summary, and a lon/lat GeoJSON for the map (Step 4)."""
from __future__ import annotations
import json, math
from pathlib import Path
import numpy as np
import cv2
import rasterio
from rasterio.windows import Window

from . import geo, segmenter, blockage, silt


def _line_conf(line_prob, pts, step=1.0):
    """Mean line-model canal probability (0-1) sampled about every pixel along a reach polyline."""
    arr, inv = line_prob
    H, W = arr.shape
    px = np.array([inv * p for p in pts], float)                 # (col, row), continuous
    if len(px) < 2:
        return None
    seg = np.hypot(*np.diff(px, axis=0).T)
    cum = np.r_[0, np.cumsum(seg)]
    if cum[-1] <= 0:
        return None
    t = np.arange(0, cum[-1] + 1e-9, step)
    cc = np.interp(t, cum, px[:, 0]).astype(int)
    rr = np.interp(t, cum, px[:, 1]).astype(int)
    ok = (rr >= 0) & (rr < H) & (cc >= 0) & (cc < W)
    if not ok.any():
        return None
    return round(float(arr[rr[ok], cc[ok]].mean()) / 255, 3)


def _pixel_coords(transform, pts):
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    rows, cols = rasterio.transform.rowcol(transform, xs, ys)
    return np.asarray(rows), np.asarray(cols)


# Status colours as BGR (OpenCV) matching the frontend palette.
_BGR = {"clear": (129, 185, 16), "partial": (11, 158, 245),
        "moderate": (22, 115, 249), "blocked": (68, 68, 239),
        "no_canal": (184, 163, 148)}


def _enhance(rgb, valid=None):
    """2-98 percentile contrast stretch per channel, for readable thumbnails."""
    f = rgb.astype(np.float32)
    for ch in range(3):
        v = f[:, :, ch][valid] if valid is not None else f[:, :, ch].ravel()
        v = v[v > 0] if v.size else v
        if v.size:
            lo, hi = np.percentile(v, [2, 98])
            f[:, :, ch] = np.clip((f[:, :, ch] - lo) / (hi - lo + 1e-6) * 255, 0, 255)
    return f.astype(np.uint8)


def run_blockage(ortho_path, shp_path, model, out_dir, device="cpu",
                 progress_cb=None, canal_key="", canal_label="",
                 dsm_path=None, dtm_path=None, default_width=6.0,
                 default_ctype="", bbox=None, line_prob_path=None, line_conf_min=0.3,
                 scoring="vegetation", classifier=None, veg_thresholds=blockage.VEG_THRESHOLDS):
    out_dir = Path(out_dir); out_dir.mkdir(parents=True, exist_ok=True)
    # Canal probability from the line model (written by the refinement step). A reach whose line
    # runs where that model sees no canal (a road, a bund, a field edge, or a canal hidden under
    # canopy) is marked "no_canal" for review instead of being scored as blocked.
    line_prob = None
    if line_prob_path:
        from scipy import ndimage as _ndi
        with rasterio.open(line_prob_path) as _lp:
            line_prob = (_ndi.maximum_filter(_lp.read(1), 5), ~_lp.transform)
    n_nocanal = 0
    n_check = 0
    open_water = scoring == "open_water"
    img_dir = out_dir / "reaches"; img_dir.mkdir(parents=True, exist_ok=True)
    reaches, src_crs = geo.load_reaches_any(
        Path(shp_path), default_width=default_width, default_ctype=default_ctype,
        bbox=bbox)

    results, counts = [], {"clear": 0, "partial": 0, "moderate": 0, "blocked": 0}
    covered = 0
    canvas = None; vs = 1  # overview thumbnail + downscale factor

    with rasterio.open(ortho_path) as src:
        transform, H, W = src.transform, src.height, src.width
        px_m = abs(transform.a)
        b = src.bounds
        nbands = src.count
        dst_crs = src.crs

        # Downscaled, contrast-stretched overview for the chain view.
        vs = max(1, math.ceil(max(H, W) / 4096))       # up to 4096 px, so the chain view can zoom
        vh, vw = H // vs, W // vs
        thumb = src.read(list(range(1, min(nbands, 4) + 1)),
                         out_shape=(min(nbands, 4), vh, vw))
        tvalid = (thumb[3] == 255) if thumb.shape[0] >= 4 else None
        canvas = cv2.cvtColor(
            _enhance(np.transpose(thumb[:3], (1, 2, 0)), tvalid),
            cv2.COLOR_RGB2BGR).copy()
        clean_canvas = canvas.copy()

        # reproject alignment into the ortho CRS for pixel mapping
        pts_world = [geo.reproject_pts(r["pts"], src_crs, dst_crs) for r in reaches]

        total = len(reaches)
        for i, (r, pw) in enumerate(zip(reaches, pts_world)):
            if progress_cb and i % 10 == 0:
                progress_cb(int(15 + 80 * i / max(1, total)),
                            f"Reach {i+1}/{total}")
            cx = sum(p[0] for p in pw) / len(pw)
            cy = sum(p[1] for p in pw) / len(pw)
            rec = {"id": r["id"], "canal": r["canal"], "ctype": r["ctype"],
                   "width": r["width"], "chainage": r["chainage"]}
            # lon/lat centroid + full line for the map
            (lon, lat), = geo.to_lonlat([(cx, cy)], dst_crs)
            rec["lon"], rec["lat"] = round(lon, 6), round(lat, 6)
            rec["_line"] = [[round(x, 6), round(y, 6)]
                            for x, y in geo.to_lonlat(pw, dst_crs)]

            # Covered if the reach's own extent overlaps the orthophoto bounds
            # (not just its midpoint), so reaches crossing a tile edge still count.
            rxs = [p[0] for p in pw]; rys = [p[1] for p in pw]
            if (max(rxs) < b.left or min(rxs) > b.right or
                    max(rys) < b.bottom or min(rys) > b.top):
                rec.update(status="not_covered", blockpct=None)
                results.append(rec); continue

            half = max(2, int((0.5 + r["width"] / 2) / px_m))
            margin = half + 8
            rows, cols = _pixel_coords(transform, pw)
            ins = (rows >= 0) & (rows < H) & (cols >= 0) & (cols < W)
            rows, cols = rows[ins], cols[ins]
            rec["_overview_line"] = [[round(float(c / vs), 2), round(float(r / vs), 2)]
                                     for r, c in zip(rows, cols)]
            if len(rows) < 2:
                rec.update(status="not_covered", blockpct=None)
                results.append(rec); continue

            r0 = max(0, int(rows.min()) - margin); r1 = min(H, int(rows.max()) + margin)
            c0 = max(0, int(cols.min()) - margin); c1 = min(W, int(cols.max()) + margin)
            if r1 - r0 < 4 or c1 - c0 < 4:
                rec.update(status="not_covered", blockpct=None)
                results.append(rec); continue

            data = src.read(list(range(1, min(nbands, 4) + 1)),
                            window=Window(c0, r0, c1 - c0, r1 - r0))
            if data.shape[0] >= 4:
                valid = data[3] == 255
            else:
                valid = np.ones(data.shape[1:], bool)
            if valid.mean() < 0.3:
                rec.update(status="not_covered", blockpct=None)
                results.append(rec); continue

            rgb_chw = data[:3]
            rgb_hwc = np.transpose(rgb_chw, (1, 2, 0)).astype(np.uint8)

            # corridor mask from the reach polyline
            corridor = np.zeros(valid.shape, np.uint8)
            loc = np.array([[int(cols[k] - c0), int(rows[k] - r0)]
                            for k in range(len(rows))], np.int32)
            cv2.polylines(corridor, [loc], False, 255, max(2, 2 * half))
            corridor = ((corridor > 0) & valid).astype(np.uint8)

            if open_water:
                prob = segmenter.segment_window(model, rgb_chw, valid, device=device)
                m = blockage.reach_blockage(prob, corridor, rgb_hwc)
            else:
                m = blockage.reach_vegetation(rgb_hwc, corridor, loc, px_m, classifier, veg_thresholds)
            rec.update(m)
            if line_prob is not None and m["status"] in counts:
                lc = _line_conf(line_prob, pw)
                rec["line_conf"] = lc
                if lc is not None and lc < line_conf_min:
                    if open_water:
                        rec.update(status="no_canal", scored_status=m["status"], blockpct=None)
                        n_nocanal += 1
                    else:
                        # Do not present a blockage number as valid when the canal location itself
                        # is uncertain. Preserve the vegetation estimate for audit, but exclude it
                        # from scored totals and exports' primary score field.
                        rec.update(status="needs_review", line_check=True,
                                   provisional_blockpct=m.get("blockpct"), blockpct=None)
                        n_check += 1
            if m["status"] in counts:
                if rec["status"] in counts:
                    counts[rec["status"]] += 1; covered += 1
                # Save a small zoom image of the reach for the detail panel.
                crop = rgb_hwc
                ch, cw = crop.shape[:2]
                scale = 420.0 / max(ch, cw)
                if scale < 1:
                    crop = cv2.resize(crop, (max(1, int(cw * scale)),
                                             max(1, int(ch * scale))))
                cv2.imwrite(str(img_dir / f"{r['id']}.jpg"),
                            cv2.cvtColor(crop, cv2.COLOR_RGB2BGR),
                            [cv2.IMWRITE_JPEG_QUALITY, 80])
                rec["has_image"] = True
                rec["_px"] = [c0, r0, c1, r1]  # full-res window (for overview)
            results.append(rec)

    # --- Optional silt stage: only when both elevation files are supplied ---
    silt_summary = None
    if dsm_path and dtm_path and covered:
        if progress_cb:
            progress_cb(92, "Estimating silt from DSM - DTM")
        with rasterio.open(dsm_path) as dsm_src, rasterio.open(dtm_path) as dtm_src:
            dsm_crs = dsm_src.crs
            sil_counts = {"low": 0, "medium": 0, "high": 0}
            tot_vol = 0.0; depths = []; n_sil = 0
            for i, rec in enumerate(results):
                if rec.get("status") not in counts:
                    continue
                pts_dsm = geo.reproject_pts(reaches[i]["pts"], src_crs, dsm_crs)
                s = silt.reach_silt(dsm_src, dtm_src, pts_dsm, reaches[i]["width"])
                if s is None:
                    continue
                rec.update(s)
                sil_counts[s["silt_class"]] += 1
                tot_vol += s["silt_vol_m3"]; depths.append(s["silt_mean_m"]); n_sil += 1
        silt_summary = {
            "reaches": n_sil,
            "distribution": sil_counts,
            "total_volume_m3": round(tot_vol, 1),
            "mean_depth_m": round(float(sum(depths) / len(depths)), 3) if depths else 0.0,
        }

    # --- Chain overview: draw numbered, colour-coded reach boxes on the thumbnail ---
    boxes = []
    if canvas is not None and covered:
        font = cv2.FONT_HERSHEY_SIMPLEX
        vh, vw = canvas.shape[:2]
        for rec in results:
            px = rec.get("_px")
            if not px:
                continue
            x1, y1 = int(px[0] / vs), int(px[1] / vs)
            x2, y2 = int(px[2] / vs), int(px[3] / vs)
            col = _BGR.get(rec["status"], (150, 150, 150))
            cv2.rectangle(canvas, (x1, y1), (x2, y2), col, 2)
            lbl = str(rec["id"])
            cv2.putText(canvas, lbl, (x1, max(11, y1 - 3)), font, 0.42, (255, 255, 255), 3, cv2.LINE_AA)
            cv2.putText(canvas, lbl, (x1, max(11, y1 - 3)), font, 0.42, (0, 0, 0), 1, cv2.LINE_AA)
            boxes.append({"id": rec["id"], "x": x1, "y": y1,
                          "w": max(3, x2 - x1), "h": max(3, y2 - y1),
                          "line": rec.get("_overview_line", []),
                          "status": rec["status"], "blockpct": rec.get("blockpct"),
                          "provisional_blockpct": rec.get("provisional_blockpct"),
                          "openpct": rec.get("openpct"), "vegpct": rec.get("vegpct"),
                          "width": rec.get("width"), "canal": rec.get("canal"),
                          "chainage": rec.get("chainage"),
                          "lon": rec.get("lon"), "lat": rec.get("lat"),
                          "silt_class": rec.get("silt_class"),
                          "silt_mean_m": rec.get("silt_mean_m"),
                          "silt_vol_m3": rec.get("silt_vol_m3"),
                          "line_conf": rec.get("line_conf"),
                          "line_check": bool(rec.get("line_check")),
                          "waterpct": rec.get("waterpct"),
                          "has_image": True})
        cv2.imwrite(str(out_dir / "overview.png"), canvas)
        cv2.imwrite(str(out_dir / "overview.jpg"), clean_canvas, [cv2.IMWRITE_JPEG_QUALITY, 85])
        (out_dir / "boxes.json").write_text(json.dumps(
            {"tile": canal_label, "width": vw, "height": vh, "boxes": boxes}))

    if progress_cb:
        progress_cb(97, "Writing results")

    # GeoJSON (lon/lat LineStrings) for the map, colored by status
    feats = []
    for rec in results:
        line = rec.get("_line")
        if not line or len(line) < 2:
            continue
        feats.append({"type": "Feature",
                      "geometry": {"type": "LineString", "coordinates": line},
                      "properties": {k: rec.get(k) for k in
                                     ("id", "status", "blockpct", "openpct",
                                      "vegpct", "chainage", "width", "canal",
                                      "silt_class", "silt_mean_m", "silt_vol_m3",
                                      "has_image", "lon", "lat", "line_conf",
                                      "waterpct", "line_check", "provisional_blockpct")}})
    geojson = {"type": "FeatureCollection", "features": feats}

    # --- Honest detection guard: the model segments the OPEN water channel. On a
    # dry / earthen / vegetation-choked canal it detects almost nothing, pushing
    # every reach to "blocked" with low confidence. Flag that so the numbers are
    # not mistaken for real blockage.
    scored = [r for r in results if r.get("status") in counts]
    model_warning = None
    if scored and open_water:
        mean_conf = sum((r.get("conf") or 0.0) for r in scored) / len(scored)
        mean_open = sum((r.get("openpct") or 0) for r in scored) / len(scored)
        blocked_frac = counts["blocked"] / len(scored)
        if mean_conf < 0.15 and mean_open < 5 and blocked_frac > 0.8:
            model_warning = (
                "The model detected almost no open water channel along this canal "
                f"(mean confidence {round(mean_conf, 3)}, mean open channel "
                f"{round(mean_open, 1)}%). This usually means a dry, earthen or "
                "vegetation-covered canal, which the current open-water model was "
                "not trained on, so the blockage scores below are unreliable for "
                "this canal and should not be used until the model is retrained on "
                "this canal type."
            )

    summary = {
        "canal": canal_key, "canal_label": canal_label,
        "total_reaches": len(results), "covered_reaches": covered,
        "distribution": counts,
        "overlap": covered > 0,
        "silt": silt_summary,
        "model_warning": model_warning,
        "no_canal_reaches": n_nocanal,
        "no_canal_note": ("Reaches where the line model sees no canal along the line (a road, bund or "
                          "field edge, or a canal hidden under trees) are marked no_canal and not "
                          "scored. Check them in the reach images.") if n_nocanal else None,
        "coverage_note": "Reaches outside this orthophoto are marked not_covered.",
        "scoring": ({"method": "open_water"} if open_water else
                    {"method": "classifier" if classifier is not None else "vegetation_cover",
                     "thresholds": list(veg_thresholds)}),
        "line_check_reaches": n_check,
    }
    if covered == 0:
        summary["message"] = (
            f"No canal from {canal_label or 'the canal layer'} falls under this orthophoto, so no "
            "reaches could be scored. Check that the orthophoto is correctly "
            "georeferenced, or upload a canal alignment for this area."
        )
    clean = [{k: v for k, v in rec.items() if not k.startswith("_")}
             for rec in results]
    (out_dir / "results.json").write_text(json.dumps(clean, indent=2))
    (out_dir / "reaches.geojson").write_text(json.dumps(geojson))
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    if progress_cb:
        progress_cb(100, "Done")
    return summary
