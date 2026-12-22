"""Canal Blockage App - FastAPI backend (Step 2: real blockage inference).

Prediction runs in a background thread so large orthophotos never block the
request. Job state and progress are polled from the frontend. Results (per-reach
JSON, GeoJSON, summary) are written under storage/results/<job_id>/.
"""
from __future__ import annotations
import shutil, uuid, datetime, threading, traceback, json, io, csv, re, os, time
from pathlib import Path
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse, Response

from . import config, model_registry, alignments, regions, direct_upload
from .pipeline import runner, geo, refine

app = FastAPI(title="Canal Blockage App", version="0.2.0")
app.add_middleware(CORSMiddleware, allow_origins=config.CORS_ORIGINS + ["*"],
                   allow_methods=["*"], allow_headers=["*"])
app.include_router(direct_upload.router)   # /api/uploads/*, batch mode only

JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()
_RUNNING_STATES = {"queued", "loading_model", "running"}
# Called after every job record save. The GPU worker (batch_worker.py) sets it to publish
# progress to S3; the API leaves it unset.
_on_save = None


def _job_file(job_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{12}", job_id):
        raise HTTPException(404, "Job not found.")
    return config.RESULTS_DIR / job_id / "job.json"


def _job_dir(job_id: str) -> Path:
    return _job_file(job_id).parent


def _save_job(job_id: str):
    path = _job_file(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(JOBS[job_id], default=str))
    os.replace(tmp, path)
    if _on_save is not None:
        _on_save(job_id, JOBS[job_id])


def _now():
    return datetime.datetime.utcnow().isoformat() + "Z"


def _set(job_id, **kw):
    with _LOCK:
        JOBS[job_id].update(**kw)
        _save_job(job_id)


def _worker(job_id: str, align_path: Path, ortho_path: Path, out_dir: Path,
            canal_key="", canal_label="", default_width=6.0, default_ctype="",
            clip_layer=False, dsm_path=None, dtm_path=None):
    try:
        _set(job_id, state="loading_model", progress=2, message="Loading model")
        model, classifier = None, None
        if config.SCORING_METHOD == "open_water":
            model = model_registry.load_segmenter(device=config.DEVICE)
        else:
            classifier, _clf_note = model_registry.load_blockage_classifier()

        # For large layers (the state layer), clip to the orthophoto footprint
        # so only the local canal(s) are read and cut.
        bbox = None
        if clip_layer:
            _set(job_id, progress=4, message=f"Finding canal under the orthophoto ({canal_label or 'canal layer'})")
            layer_crs = geo.read_prj_crs(Path(align_path))
            bbox = geo.footprint_bbox_in_crs(str(ortho_path), layer_crs, pad_m=300.0)

        # Search a wide band around the alignment for the canal actually visible in the
        # orthophoto and move the line onto it, so the narrow scoring strip sits on the canal.
        refine_info = {"refined": False}
        line_prob_path = None
        if refine.available():
            _set(job_id, state="running", progress=5,
                 message="Searching for the canal around the alignment")
            try:
                new_path, line_prob_path, refine_info = refine.refine_alignment(
                    str(ortho_path), align_path, clip_layer, out_dir,
                    progress=lambda p, m: _set(job_id, progress=int(p), message=m))
            except Exception as exc:          # never block scoring on this step
                new_path, line_prob_path = None, None
                refine_info = {"refined": False,
                               "note": f"refinement failed, original alignment used: {exc}"}
            if new_path is not None:
                align_path, bbox = new_path, None
            elif refine_info.get("no_visible_canal"):
                # Do not fall back to the raw shapefile — that is what painted
                # roads and village traces as blocked canals.
                message = refine_info.get("note") or (
                    "Mapped canal lines under this orthophoto are not visible in the imagery.")
                summary = {
                    "canal": canal_key, "canal_label": canal_label,
                    "total_reaches": 0, "covered_reaches": 0,
                    "distribution": {"clear": 0, "partial": 0, "moderate": 0, "blocked": 0},
                    "overlap": False, "message": message,
                    "alignment_refinement": refine_info,
                }
                out_dir = Path(out_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))
                (out_dir / "results.json").write_text("[]")
                (out_dir / "reaches.geojson").write_text(
                    json.dumps({"type": "FeatureCollection", "features": []}))
                (out_dir / "boxes.json").write_text(
                    json.dumps({"tile": canal_label, "width": 1, "height": 1, "boxes": []}))
                _set(job_id, state="completed", progress=100, message="Completed",
                     summary=summary, finished_at=_now())
                return
        else:
            refine_info["note"] = ("refinement switched off (CANAL_REFINE=0)" if not config.REFINE_ENABLED
                                   else f"line model {config.LINE_MODEL_FILE} not installed in "
                                        "config/models; original alignment used")

        _set(job_id, state="running", progress=15, message="Segmenting reaches")

        def cb(p, m):
            _set(job_id, progress=int(p), message=m)

        summary = runner.run_blockage(
            ortho_path=str(ortho_path),
            shp_path=str(align_path),
            model=model, out_dir=str(out_dir), device=config.DEVICE,
            progress_cb=cb, canal_key=canal_key, canal_label=canal_label,
            dsm_path=str(dsm_path) if dsm_path else None,
            dtm_path=str(dtm_path) if dtm_path else None,
            default_width=float(default_width), default_ctype=default_ctype,
            bbox=bbox,
            line_prob_path=str(line_prob_path) if line_prob_path else None,
            line_conf_min=config.LINE_CONF_MIN,
            scoring=config.SCORING_METHOD, classifier=classifier,
            veg_thresholds=config.VEG_THRESHOLDS,
        )
        summary["alignment_refinement"] = refine_info
        (Path(out_dir) / "summary.json").write_text(json.dumps(summary, indent=2))
        _set(job_id, state="completed", progress=100, message="Completed",
             summary=summary, finished_at=_now())
    except Exception as exc:
        _set(job_id, state="failed", error=str(exc),
             trace=traceback.format_exc()[-1500:], finished_at=_now())


@app.get("/api/health")
def health():
    return {"status": "ok", "time": _now()}


@app.get("/api/model")
def model():
    info = model_registry.model_info()
    info["alignment_refinement"] = {
        "installed": refine.available(),
        "name": config.LINE_MODEL_FILE if refine.available() else None,
    }
    info["canal_layers"] = {
        "regions": regions.list_regions(),
    }
    return info


@app.get("/api/canals")
def canals():
    return {"canals": alignments.list_canals()}


_ALIGN_EXTS = {".zip", ".geojson", ".json", ".shp"}


def _check_orthophoto(src) -> None:
    """CRS, band and size checks. ``src`` is a local path or an s3:// URI (header only)."""
    import rasterio
    try:
        with rasterio.open(str(src)) as raster:
            if raster.crs is None:
                raise HTTPException(400, "Orthophoto has no coordinate reference system (CRS).")
            if raster.count < 3:
                raise HTTPException(400, "Orthophoto must contain at least three RGB bands.")
            if raster.width < 2 or raster.height < 2:
                raise HTTPException(400, "Orthophoto contains no usable image area.")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Could not read the uploaded GeoTIFF: {exc}") from exc


def _check_elevation(label: str, src) -> None:
    import rasterio
    try:
        with rasterio.open(str(src)) as raster:
            if raster.crs is None or raster.count < 1:
                raise HTTPException(400, f"{label} needs a CRS and at least one elevation band.")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Could not read the uploaded {label}: {exc}") from exc


def _resolve_reach_source(canal: str | None, ortho_src, uploaded_alignment: tuple | None) -> dict:
    """Where the reaches come from. Priority: uploaded alignment > bundled canal key
    > matching state centreline. ``uploaded_alignment`` is (path, original filename)."""
    src = dict(canal_key=canal or "", canal_label="", default_width=6.0, default_ctype="",
               clip_layer=False)
    if uploaded_alignment is not None:
        path, filename = uploaded_alignment
        src.update(align_path=Path(path), canal_label=Path(filename).stem, source="uploaded")
    elif src["canal_key"] and src["canal_key"] in alignments.CANALS:
        c = alignments.CANALS[src["canal_key"]]
        src.update(align_path=alignments.shapefile_path(src["canal_key"]), canal_label=c["label"],
                   default_width=float(c.get("width", 6.0)), default_ctype=c.get("ctype", ""),
                   source="bundled")
    else:
        region = regions.pick_for_orthophoto(ortho_src)
        if region:
            src.update(align_path=region["path"], canal_key=region["key"],
                       canal_label=region["label"], default_width=region["width"],
                       default_ctype=region["ctype"], clip_layer=True, source="region")
        elif not regions.any_installed():
            raise HTTPException(
                500, "No canal layer is installed. Drop the pan-India shapefile (Canal.shp with "
                     ".shx, .dbf, .prj) in backend/app/assets/regions/PAN_INDIA/.")
        else:
            raise HTTPException(
                400, "This orthophoto is outside the installed canal layer. Upload the "
                     "canal alignment (zipped shapefile or GeoJSON) to score it.")
    return src


def _create_job(job_id: str, src: dict, want_silt: bool) -> dict:
    with _LOCK:
        JOBS[job_id] = {
            "id": job_id, "canal": src["canal_key"], "canal_label": src["canal_label"],
            "source": src["source"], "state": "queued", "progress": 0,
            "message": "Queued", "want_silt": want_silt,
            "silt_note": (None if want_silt else "Upload both DSM and DTM to include silt analysis."),
            "created_at": _now(),
        }
        _save_job(job_id)
    return dict(canal_key=src["canal_key"], canal_label=src["canal_label"],
                default_width=src["default_width"], default_ctype=src["default_ctype"],
                clip_layer=src["clip_layer"])


def _start_batch(job_id: str, up_dir: Path, align_path: Path, run_kwargs: dict,
                 dsm_path, dtm_path, inputs_in_s3: bool = False) -> JSONResponse:
    try:
        batch_job_id = _submit_to_batch(job_id, up_dir, Path(align_path), run_kwargs,
                                        dsm_path, dtm_path, inputs_in_s3=inputs_in_s3)
    except Exception as exc:
        _set(job_id, state="failed", error=f"Could not start the GPU analysis: {exc}",
             finished_at=_now())
        raise HTTPException(502, "Could not start the GPU analysis. Please try again.") from exc
    finally:
        shutil.rmtree(up_dir, ignore_errors=True)   # inputs now live in S3
    _set(job_id, batch_job_id=batch_job_id, message="Queued for a GPU instance")
    return JSONResponse(JOBS[job_id], status_code=202)


@app.post("/api/predict")
async def predict(orthophoto: UploadFile | None = File(None),
                  alignment: UploadFile | None = File(None),
                  canal: str | None = Form(None),
                  dsm: UploadFile | None = File(None),
                  dtm: UploadFile | None = File(None),
                  job_id: str | None = Form(None)):
    """Score canal blockage on any orthophoto.

    Two ways in:
    - ``job_id`` (batch mode): the files are already in S3 under inputs/<job_id>/, uploaded
      straight from the browser (see direct_upload.py). The server builds the keys from the
      job id and reads only the raster headers from S3 for the checks.
    - file upload (local mode, and still accepted in batch mode for small files): the
      orthophoto and optional files come in this request, as before.

    By default the canal is auto-selected from a matching state centreline
    (pan-India by default, see regions.py), clipped to the orthophoto footprint, so the user
    uploads only the orthophoto.
    An optional uploaded ``alignment`` (zipped shapefile or GeoJSON) overrides it;
    the bundled ``canal`` key is still accepted for backward compatibility.
    """
    if job_id:
        if any(f is not None for f in (orthophoto, alignment, dsm, dtm)):
            raise HTTPException(400, "Send either the files or a job_id from a direct upload, "
                                     "not both.")
        return _predict_from_s3(job_id, canal)
    if orthophoto is None:
        raise HTTPException(400, "Choose an orthophoto (GeoTIFF) to upload.")
    if not orthophoto.filename or Path(orthophoto.filename).suffix.lower() not in {".tif", ".tiff"}:
        raise HTTPException(400, "Orthophoto must be a GeoTIFF (.tif or .tiff).")
    if bool(dsm) != bool(dtm):
        raise HTTPException(400, "Silt analysis needs both a DSM and a DTM.")
    if alignment is not None and alignment.filename:
        if Path(alignment.filename).suffix.lower() not in _ALIGN_EXTS - {".shp"}:
            raise HTTPException(
                400, "Alignment must be a zipped shapefile (.zip) or a GeoJSON "
                     "(.geojson / .json).")
    if not model_registry.model_info().get("installed"):
        raise HTTPException(409, "No approved model is installed yet.")

    job_id = uuid.uuid4().hex[:12]
    up_dir = config.UPLOADS_DIR / job_id
    up_dir.mkdir(parents=True, exist_ok=True)
    out_dir = config.RESULTS_DIR / job_id

    def _save(f, name):
        if f is None:
            return None
        dest = up_dir / name
        with dest.open("wb") as out:
            shutil.copyfileobj(f.file, out)
        return dest

    try:
        ortho_path = _save(orthophoto, "orthophoto.tif")
        _check_orthophoto(ortho_path)
        for label, raster_file in (("DSM", dsm), ("DTM", dtm)):
            if raster_file is None:
                continue
            if not raster_file.filename or Path(raster_file.filename).suffix.lower() not in {".tif", ".tiff"}:
                raise HTTPException(400, f"{label} must be a GeoTIFF (.tif or .tiff).")
            _check_elevation(label, _save(raster_file, f"{label.lower()}.tif"))

        uploaded = None
        if alignment is not None and alignment.filename:
            ext = Path(alignment.filename).suffix.lower()
            uploaded = (_save(alignment, f"alignment{ext}"), alignment.filename)
        src = _resolve_reach_source(canal, ortho_path, uploaded)
    except HTTPException:
        shutil.rmtree(up_dir, ignore_errors=True)
        raise

    dsm_path = up_dir / "dsm.tif" if dsm is not None else None
    dtm_path = up_dir / "dtm.tif" if dtm is not None else None
    run_kwargs = _create_job(job_id, src, want_silt=bool(dsm_path and dtm_path))
    align_path = src["align_path"]

    if config.EXECUTOR == "batch":
        return _start_batch(job_id, up_dir, align_path, run_kwargs, dsm_path, dtm_path)

    threading.Thread(
        target=_worker,
        args=(job_id, align_path, ortho_path, out_dir),
        kwargs=dict(run_kwargs, dsm_path=dsm_path, dtm_path=dtm_path),
        daemon=True).start()
    return JSONResponse(JOBS[job_id], status_code=202)


def _predict_from_s3(job_id: str, canal: str | None) -> JSONResponse:
    """Start the analysis on files the browser uploaded straight to S3 (direct_upload.py)."""
    from . import cloud, direct_upload

    if not direct_upload.enabled():
        raise HTTPException(400, "This server takes the files in the request (local mode); "
                                 "job_id is used only with direct S3 uploads in batch mode.")
    files = direct_upload.uploaded_files(job_id)       # 404 / 400 if missing or unfinished
    if "orthophoto" not in files:
        raise HTTPException(400, "Choose an orthophoto (GeoTIFF) to upload.")
    if ("dsm" in files) != ("dtm" in files):
        raise HTTPException(400, "Silt analysis needs both a DSM and a DTM.")
    if job_id in JOBS or _job_file(job_id).exists():
        raise HTTPException(409, "This upload has already been submitted for analysis.")
    if not model_registry.model_info().get("installed"):
        raise HTTPException(409, "No approved model is installed yet.")

    # The worker downloads the inputs from inputs/<job_id>/; these local paths only name them.
    up_dir = config.UPLOADS_DIR / job_id
    ortho_uri = cloud.s3_uri(files["orthophoto"]["key"])
    with cloud.raster_env():
        _check_orthophoto(ortho_uri)
        for role, label in (("dsm", "DSM"), ("dtm", "DTM")):
            if role in files:
                _check_elevation(label, cloud.s3_uri(files[role]["key"]))
        uploaded = None
        if "alignment" in files:
            uploaded = (up_dir / files["alignment"]["name"], files["alignment"]["filename"])
        src = _resolve_reach_source(canal, ortho_uri, uploaded)

    dsm_path = up_dir / files["dsm"]["name"] if "dsm" in files else None
    dtm_path = up_dir / files["dtm"]["name"] if "dtm" in files else None
    run_kwargs = _create_job(job_id, src, want_silt=bool(dsm_path and dtm_path))
    try:
        response = _start_batch(job_id, up_dir, src["align_path"], run_kwargs, dsm_path,
                                dtm_path, inputs_in_s3=True)
    except HTTPException:
        # The files are safe in S3: forget the failed job so the same job_id can be
        # submitted again without uploading 10 GB a second time.
        with _LOCK:
            JOBS.pop(job_id, None)
        shutil.rmtree(_job_dir(job_id), ignore_errors=True)
        raise
    direct_upload.discard_session(job_id)
    return response


# ---------------------------------------------------------------------------
# AWS Batch execution (CANAL_EXECUTOR=batch). The GPU worker runs the same _worker()
# (see batch_worker.py); this side only hands over the inputs and follows the job.
# ---------------------------------------------------------------------------
# Settings that belong to this process, not to the analysis.
_NOT_FORWARDED = {"CANAL_EXECUTOR", "CANAL_DEVICE", "CANAL_S3_BUCKET",
                  "CANAL_BATCH_JOB_QUEUE", "CANAL_BATCH_JOB_DEFINITION"}


def _submit_to_batch(job_id: str, up_dir: Path, align_path: Path, run_kwargs: dict,
                     dsm_path, dtm_path, inputs_in_s3: bool = False) -> str:
    from . import cloud
    if not inputs_in_s3:          # direct uploads are already in inputs/<job_id>/
        for f in sorted(up_dir.iterdir()):
            if f.is_file():
                cloud.upload_file(f, cloud.input_key(job_id, f.name))
    # Uploaded alignment -> its file in inputs/; bundled or state layer -> its path inside
    # the app (the worker image contains the same app/assets/).
    if align_path.parent == up_dir:
        alignment = {"upload": align_path.name}
    else:
        alignment = {"app_path": align_path.resolve().relative_to(config.APP_DIR).as_posix()}
    spec = {
        "job_id": job_id,
        "record": JOBS[job_id],
        "alignment": alignment,
        "orthophoto": "orthophoto.tif",
        "dsm": Path(dsm_path).name if dsm_path else None,
        "dtm": Path(dtm_path).name if dtm_path else None,
        "kwargs": run_kwargs,
        # The worker analyses with exactly the API's CANAL_* settings.
        "settings": {k: v for k, v in os.environ.items()
                     if k.startswith("CANAL_") and k not in _NOT_FORWARDED},
    }
    cloud.put_json(cloud.input_key(job_id, "spec.json"), spec)
    return cloud.submit_job(job_id)


_REFRESH_LOCK = threading.Lock()
_LAST_REFRESH: dict[str, float] = {}
_BATCH_WAIT_MESSAGES = {
    "SUBMITTED": "Queued for a GPU instance",
    "PENDING": "Queued for a GPU instance",
    "RUNNABLE": "Starting a GPU instance (a few minutes when none is running)",
    "STARTING": "GPU instance ready, starting the analysis",
}


def _refresh_from_batch(job_id: str) -> None:
    """Bring a running job's record up to date from S3 (worker progress) and Batch (status).
    On completion, copy the results to local storage so every result endpoint works unchanged."""
    if not _REFRESH_LOCK.acquire(blocking=False):
        return                                   # another poll is already refreshing
    try:
        now = time.monotonic()
        if now - _LAST_REFRESH.get(job_id, 0.0) < 3.0:
            return
        _LAST_REFRESH[job_id] = now
        from . import cloud
        record = JOBS[job_id]
        remote = cloud.get_json(cloud.result_key(job_id, "job.json"))
        if remote and remote.get("state") in ("completed", "failed"):
            cloud.download_prefix(cloud.result_prefix(job_id), _job_dir(job_id))
            remote["batch_job_id"] = record.get("batch_job_id")
            with _LOCK:
                JOBS[job_id] = remote
                _save_job(job_id)
            _LAST_REFRESH.pop(job_id, None)
            return
        if remote:                                # worker is running: show its progress
            _set(job_id, **{k: remote[k] for k in ("state", "progress", "message") if k in remote})
        batch_job_id = record.get("batch_job_id")
        if not batch_job_id:
            return
        bj = cloud.describe_job(batch_job_id)
        status = (bj or {}).get("status")
        if status == "FAILED":
            # Crashed, timed out or never started (the worker reports analysis errors itself).
            _set(job_id, state="failed",
                 error=f"GPU job failed: {(bj or {}).get('statusReason') or 'unknown reason'}",
                 finished_at=_now())
        elif status in _BATCH_WAIT_MESSAGES and not remote:
            _set(job_id, state="queued", message=_BATCH_WAIT_MESSAGES[status])
    except Exception:
        # Transient AWS error: keep the last known state; the next poll tries again.
        traceback.print_exc()
    finally:
        _REFRESH_LOCK.release()


@app.get("/api/jobs/{job_id}")
def job(job_id: str):
    record_path = _job_file(job_id)
    if job_id not in JOBS:
        if not record_path.exists():
            raise HTTPException(404, "Job not found.")
        try:
            record = json.loads(record_path.read_text())
            # In batch mode the job keeps running on AWS Batch across an API restart.
            if record.get("state") in _RUNNING_STATES and config.EXECUTOR != "batch":
                record.update(state="failed", error="The server restarted before this analysis finished.",
                              finished_at=_now())
                record_path.write_text(json.dumps(record))
            elif record.get("state") == "completed":
                summary_path = record_path.parent / "summary.json"
                if summary_path.exists():
                    record["summary"] = json.loads(summary_path.read_text())
            JOBS[job_id] = record
        except Exception as exc:
            raise HTTPException(500, "Could not restore this job record.") from exc
    if config.EXECUTOR == "batch" and JOBS[job_id].get("state") in _RUNNING_STATES:
        _refresh_from_batch(job_id)
    return JOBS[job_id]


@app.get("/api/jobs/{job_id}/results")
def results(job_id: str):
    f = _job_dir(job_id) / "results.json"
    if not f.exists():
        raise HTTPException(404, "Results not ready.")
    return FileResponse(f, media_type="application/json")


@app.get("/api/jobs/{job_id}/geojson")
def geojson(job_id: str):
    f = _job_dir(job_id) / "reaches.geojson"
    if not f.exists():
        raise HTTPException(404, "GeoJSON not ready.")
    return FileResponse(f, media_type="application/geo+json")


@app.get("/api/jobs/{job_id}/lines")
def canal_lines(job_id: str):
    """Reference canal lines under the image, plus the traced lines the line model accepted
    (scored) and rejected (not scored), as one WGS84 GeoJSON with a `role` property."""
    f = _job_dir(job_id) / "refined" / "lines_map.geojson"
    if not f.exists():
        return {"type": "FeatureCollection", "features": []}
    return FileResponse(f, media_type="application/geo+json")


@app.get("/api/jobs/{job_id}/csv")
def csv_export(job_id: str):
    f = _job_dir(job_id) / "results.json"
    if not f.exists():
        raise HTTPException(404, "Results not ready.")
    rows = json.loads(f.read_text())
    cols = ["id", "canal", "ctype", "chainage", "width", "status", "blockpct",
            "provisional_blockpct", "line_conf", "line_check", "openpct", "vegpct",
            "silt_class", "silt_mean_m", "silt_vol_m3",
            "lon", "lat"]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition":
                             f'attachment; filename="{job_id}_reaches.csv"'})


@app.get("/api/jobs/{job_id}/reach/{rid}/image")
def reach_image(job_id: str, rid: int):
    f = _job_dir(job_id) / "reaches" / f"{rid}.jpg"
    if not f.exists():
        raise HTTPException(404, "No image for this reach.")
    return FileResponse(f, media_type="image/jpeg")


@app.get("/api/jobs/{job_id}/overview")
def overview(job_id: str):
    # overview.jpg: clean, higher-resolution image for the zoomable chain view (boxes drawn in
    # the browser). overview.png: older jobs, boxes burned in.
    f = _job_dir(job_id) / "overview.jpg"
    if f.exists():
        return FileResponse(f, media_type="image/jpeg")
    f = _job_dir(job_id) / "overview.png"
    if not f.exists():
        raise HTTPException(404, "No overview for this job.")
    return FileResponse(f, media_type="image/png")


@app.get("/api/jobs/{job_id}/boxes")
def boxes(job_id: str):
    f = _job_dir(job_id) / "boxes.json"
    if not f.exists():
        raise HTTPException(404, "No boxes for this job.")
    return FileResponse(f, media_type="application/json")
