"""Direct browser-to-S3 multipart uploads, used when CANAL_EXECUTOR=batch.

Large orthophotos (10 GB and more) go straight from the browser to S3 in parts, through
presigned URLs. Nothing passes through the EC2 disk or the reverse proxy, so the upload
is not limited by free disk space or by the proxy's one-hour timeout.

Flow (the frontend does this in frontend/src/lib/api.js):
  1. POST /api/uploads/start     {"files": [{"role", "filename", "size"}, ...]}
       -> job_id, and for each file: upload_id, part_size, parts, and one presigned URL per part
  2. PUT each part to its URL (browser -> S3) and keep the ETag response header.
     POST /api/uploads/part-url  {"job_id", "role", "upload_id", "part_number"}
       -> a fresh URL for one part (the AWS credentials are temporary, so URLs expire)
  3. POST /api/uploads/complete  {"job_id", "role", "upload_id", "parts": [{"part_number", "etag"}]}
  4. POST /api/predict           form field job_id (and optional canal): starts the analysis
  POST /api/uploads/abort {"job_id"} cancels unfinished uploads (the browser calls it on failure).

The server builds every S3 key from the job id and the file role; the browser never names a key:
  inputs/<job_id>/orthophoto.tif, dsm.tif, dtm.tif, alignment.<zip|geojson|json>

Local mode (laptop, CANAL_EXECUTOR=local) does not use any of this: the browser keeps posting
the files to /api/predict, and these endpoints answer 404.
"""
from __future__ import annotations
import datetime, json, math, os, re, threading, uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import config

router = APIRouter(prefix="/api/uploads")
_LOCK = threading.Lock()

MAX_PARTS = 10_000                    # S3 limit per multipart upload
MIN_PART_BYTES = 5 * 1024 * 1024      # S3 minimum for every part but the last

# role -> (accepted extensions, object name for an extension, content type)
_ROLES = {
    "orthophoto": ({".tif", ".tiff"}, lambda ext: "orthophoto.tif", "image/tiff"),
    "dsm": ({".tif", ".tiff"}, lambda ext: "dsm.tif", "image/tiff"),
    "dtm": ({".tif", ".tiff"}, lambda ext: "dtm.tif", "image/tiff"),
    "alignment": ({".zip", ".geojson", ".json"}, lambda ext: f"alignment{ext}",
                  "application/octet-stream"),
}
_ROLE_LABELS = {"orthophoto": "Orthophoto", "dsm": "DSM", "dtm": "DTM", "alignment": "Alignment"}


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------
class FileSpec(BaseModel):
    role: str
    filename: str
    size: int


class StartRequest(BaseModel):
    files: list[FileSpec] = Field(min_length=1, max_length=4)


class PartUrlRequest(BaseModel):
    job_id: str
    role: str
    upload_id: str
    part_number: int


class PartDone(BaseModel):
    part_number: int
    etag: str


class CompleteRequest(BaseModel):
    job_id: str
    role: str
    upload_id: str
    parts: list[PartDone] = Field(min_length=1)


class AbortRequest(BaseModel):
    job_id: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def enabled() -> bool:
    return config.EXECUTOR == "batch" and bool(config.S3_BUCKET)


def _require_enabled() -> None:
    if not enabled():
        raise HTTPException(404, "Direct uploads to S3 are used only in batch mode "
                                 "(CANAL_EXECUTOR=batch with CANAL_S3_BUCKET set).")


def _now() -> str:
    return datetime.datetime.utcnow().isoformat() + "Z"


def _check_job_id(job_id: str) -> None:
    if not re.fullmatch(r"[a-f0-9]{12}", job_id or ""):
        raise HTTPException(404, "Upload not found.")


def _session_path(job_id: str) -> Path:
    _check_job_id(job_id)
    return config.DIRECT_UPLOADS_DIR / f"{job_id}.json"


def load_session(job_id: str) -> dict:
    path = _session_path(job_id)
    if not path.exists():
        raise HTTPException(404, "Upload not found. Start the upload again.")
    return json.loads(path.read_text())


def _save_session(session: dict) -> None:
    path = _session_path(session["job_id"])
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(session))
    os.replace(tmp, path)


def discard_session(job_id: str) -> None:
    """Forget the session record once the job has been submitted."""
    try:
        _session_path(job_id).unlink()
    except FileNotFoundError:
        pass


def _part_size(size: int) -> int:
    """About CANAL_UPLOAD_PART_MB per part, larger only when a file would need more than
    10,000 parts."""
    part = max(config.UPLOAD_PART_MB * 1024 * 1024, MIN_PART_BYTES)
    if math.ceil(size / part) > MAX_PARTS:
        mib = 1024 * 1024
        part = math.ceil(size / MAX_PARTS / mib) * mib
    return part


def _file_entry(session: dict, role: str, upload_id: str) -> dict:
    entry = session["files"].get(role)
    if entry is None or entry["upload_id"] != upload_id:
        raise HTTPException(404, "Upload not found. Start the upload again.")
    if entry.get("aborted"):
        raise HTTPException(409, "This upload was cancelled. Start the upload again.")
    return entry


def uploaded_files(job_id: str) -> dict:
    """For /api/predict: {role: {"name", "filename", "key"}} of a fully uploaded session.
    Raises 400 if any declared file is not finished."""
    session = load_session(job_id)
    if session.get("aborted"):
        raise HTTPException(409, "This upload was cancelled. Start the upload again.")
    out = {}
    for role, entry in session["files"].items():
        if not entry.get("completed"):
            raise HTTPException(400, f"The {_ROLE_LABELS[role]} upload has not finished yet.")
        out[role] = {k: entry[k] for k in ("name", "filename", "key")}
    return out


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@router.get("/config")
def upload_config():
    """Tells the frontend which upload path to use."""
    return {
        "direct": enabled(),
        "part_size_mb": config.UPLOAD_PART_MB,
        "max_upload_gb": config.MAX_UPLOAD_GB,
    }


@router.post("/start")
def start(req: StartRequest):
    """Create the job id and one S3 multipart upload per file; return the part URLs."""
    _require_enabled()
    from . import cloud

    roles = [f.role for f in req.files]
    if len(set(roles)) != len(roles):
        raise HTTPException(400, "Each file role can appear only once.")
    unknown = [r for r in roles if r not in _ROLES]
    if unknown:
        raise HTTPException(400, f"Unknown file role: {unknown[0]}. "
                                 "Use orthophoto, dsm, dtm or alignment.")
    if "orthophoto" not in roles:
        raise HTTPException(400, "Choose an orthophoto (GeoTIFF) to upload.")
    if ("dsm" in roles) != ("dtm" in roles):
        raise HTTPException(400, "Silt analysis needs both a DSM and a DTM.")

    max_bytes = int(config.MAX_UPLOAD_GB * 1024 ** 3)
    for f in req.files:
        exts, _, _ = _ROLES[f.role]
        label = _ROLE_LABELS[f.role]
        ext = Path(f.filename).suffix.lower()
        if ext not in exts:
            if f.role == "alignment":
                raise HTTPException(400, "Alignment must be a zipped shapefile (.zip) or a GeoJSON "
                                         "(.geojson / .json).")
            raise HTTPException(400, f"{label} must be a GeoTIFF (.tif or .tiff).")
        if f.size <= 0:
            raise HTTPException(400, f"The {label} file is empty.")
        if f.size > max_bytes:
            raise HTTPException(413, f"The {label} file is larger than the "
                                     f"{config.MAX_UPLOAD_GB:g} GB limit.")

    job_id = uuid.uuid4().hex[:12]
    session = {"job_id": job_id, "created_at": _now(), "files": {}}
    response_files = []
    try:
        for f in req.files:
            _, name_for, content_type = _ROLES[f.role]
            name = name_for(Path(f.filename).suffix.lower())
            key = cloud.input_key(job_id, name)
            part_size = _part_size(f.size)
            n_parts = max(1, math.ceil(f.size / part_size))
            upload_id = cloud.create_multipart_upload(key, content_type)
            session["files"][f.role] = {
                "filename": f.filename, "name": name, "key": key, "size": f.size,
                "part_size": part_size, "parts": n_parts, "upload_id": upload_id,
                "completed": False,
            }
            response_files.append({
                "role": f.role, "upload_id": upload_id, "part_size": part_size,
                "parts": n_parts,
                "urls": [{"part_number": i, "url": cloud.presign_part(key, upload_id, i)}
                         for i in range(1, n_parts + 1)],
            })
    except HTTPException:
        raise
    except Exception as exc:
        for entry in session["files"].values():
            try:
                cloud.abort_multipart_upload(entry["key"], entry["upload_id"])
            except Exception:
                pass
        raise HTTPException(502, f"Could not start the upload to S3: {exc}") from exc

    with _LOCK:
        _save_session(session)
    return {"job_id": job_id, "url_expires_in": config.UPLOAD_URL_EXPIRES_S,
            "files": response_files}


@router.post("/part-url")
def part_url(req: PartUrlRequest):
    """A fresh presigned URL for one part."""
    _require_enabled()
    from . import cloud

    session = load_session(req.job_id)
    entry = _file_entry(session, req.role, req.upload_id)
    if entry.get("completed"):
        raise HTTPException(409, f"The {_ROLE_LABELS[req.role]} upload has already finished.")
    if not 1 <= req.part_number <= entry["parts"]:
        raise HTTPException(400, f"Part number must be between 1 and {entry['parts']}.")
    return {"part_number": req.part_number,
            "url": cloud.presign_part(entry["key"], entry["upload_id"], req.part_number),
            "url_expires_in": config.UPLOAD_URL_EXPIRES_S}


@router.post("/complete")
def complete(req: CompleteRequest):
    """Finish one file's multipart upload from its part numbers and ETags."""
    _require_enabled()
    from botocore.exceptions import ClientError
    from . import cloud

    with _LOCK:
        session = load_session(req.job_id)
        entry = _file_entry(session, req.role, req.upload_id)
        label = _ROLE_LABELS[req.role]
        if entry.get("completed"):
            return {"role": req.role, "key": entry["key"], "size": entry["size"]}

        numbers = sorted(p.part_number for p in req.parts)
        if numbers != list(range(1, entry["parts"] + 1)):
            raise HTTPException(400, f"The {label} upload needs parts 1 to {entry['parts']}, "
                                     "each once.")
        if any(not p.etag.strip() for p in req.parts):
            raise HTTPException(400, "Every part needs the ETag that S3 returned for it.")
        parts = [{"PartNumber": p.part_number, "ETag": p.etag.strip()}
                 for p in sorted(req.parts, key=lambda p: p.part_number)]
        try:
            cloud.complete_multipart_upload(entry["key"], entry["upload_id"], parts)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            raise HTTPException(400, f"S3 could not finish the {label} upload ({code}). "
                                     "Upload the file again.") from exc

        size = cloud.object_size(entry["key"])
        if size != entry["size"]:
            raise HTTPException(400, f"The {label} in S3 is {size} bytes, but the file is "
                                     f"{entry['size']} bytes. Upload the file again.")
        entry["completed"] = True
        entry["completed_at"] = _now()
        _save_session(session)
    return {"role": req.role, "key": entry["key"], "size": size}


@router.post("/abort")
def abort(req: AbortRequest):
    """Cancel the unfinished multipart uploads of a session. Files that already finished stay
    in S3 (the bucket's lifecycle rule should expire inputs/ and incomplete uploads)."""
    _require_enabled()
    from . import cloud

    with _LOCK:
        session = load_session(req.job_id)
        aborted = []
        for role, entry in session["files"].items():
            if not entry.get("completed") and not entry.get("aborted"):
                cloud.abort_multipart_upload(entry["key"], entry["upload_id"])
                entry["aborted"] = True
                aborted.append(role)
        session["aborted"] = True
        _save_session(session)
    return {"job_id": req.job_id, "aborted": aborted}
