"""S3 and AWS Batch helpers, used only when CANAL_EXECUTOR=batch (and by the GPU worker).

Credentials come from the EC2 instance role (API) or the Batch job role (worker);
nothing here reads or stores AWS keys.
"""
from __future__ import annotations
import json
from pathlib import Path

from . import config

_clients: dict = {}


def _client(name: str):
    if name not in _clients:
        import boto3
        endpoint = config.S3_ENDPOINT_URL if name == "s3" else ""
        _clients[name] = boto3.client(name, region_name=config.AWS_REGION or None,
                                      endpoint_url=endpoint or None)
    return _clients[name]


def input_key(job_id: str, name: str) -> str:
    return f"{config.S3_INPUTS_PREFIX}/{job_id}/{name}"


def result_prefix(job_id: str) -> str:
    return f"{config.S3_RESULTS_PREFIX}/{job_id}/"


def result_key(job_id: str, name: str) -> str:
    return result_prefix(job_id) + name


def upload_file(path, key: str) -> None:
    _client("s3").upload_file(str(path), config.S3_BUCKET, key)   # multipart for big files


def put_json(key: str, data) -> None:
    _client("s3").put_object(Bucket=config.S3_BUCKET, Key=key,
                             Body=json.dumps(data, default=str).encode(),
                             ContentType="application/json")


def get_json(key: str):
    """The object as JSON, or None if it does not exist (yet)."""
    from botocore.exceptions import ClientError
    try:
        body = _client("s3").get_object(Bucket=config.S3_BUCKET, Key=key)["Body"].read()
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise
    return json.loads(body)


def upload_dir(local_dir, prefix: str, skip: set[str] = frozenset()) -> int:
    local_dir = Path(local_dir)
    n = 0
    for p in sorted(local_dir.rglob("*")):
        if p.is_file() and p.name not in skip:
            upload_file(p, prefix + p.relative_to(local_dir).as_posix())
            n += 1
    return n


def download_prefix(prefix: str, local_dir) -> int:
    """Copy every object under prefix into local_dir (keeping sub-folders)."""
    local_dir = Path(local_dir)
    s3 = _client("s3")
    n = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=config.S3_BUCKET, Prefix=prefix):
        for obj in page.get("Contents", []):
            rel = obj["Key"][len(prefix):]
            if not rel or rel.endswith("/"):
                continue
            dest = local_dir / rel
            if local_dir.resolve() not in dest.resolve().parents:   # never write outside local_dir
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            s3.download_file(config.S3_BUCKET, obj["Key"], str(dest))
            n += 1
    return n


def download_models(models_dir) -> int:
    return download_prefix(f"{config.S3_MODELS_PREFIX}/", models_dir)


def submit_job(job_id: str) -> str:
    """Submit the GPU analysis; returns the Batch job id."""
    resp = _client("batch").submit_job(
        jobName=f"canal-{job_id}",
        jobQueue=config.BATCH_JOB_QUEUE,
        jobDefinition=config.BATCH_JOB_DEFINITION,   # name = latest revision (pipeline UpdateBatch stage)
        parameters={"job_id": job_id},
    )
    return resp["jobId"]


def describe_job(batch_job_id: str) -> dict | None:
    jobs = _client("batch").describe_jobs(jobs=[batch_job_id]).get("jobs", [])
    return jobs[0] if jobs else None


# ---------------------------------------------------------------------------
# Direct browser-to-S3 multipart uploads (see direct_upload.py).
# The browser PUTs each part to a presigned URL, so the file never touches the EC2 disk.
# ---------------------------------------------------------------------------
def _presign_client():
    """S3 client for presigned URLs: SigV4 and the regional endpoint, so the browser's PUT
    is not redirected (a redirect fails the CORS check)."""
    if "s3_presign" not in _clients:
        import boto3
        from botocore.config import Config
        style = "path" if config.S3_ENDPOINT_URL else "virtual"
        _clients["s3_presign"] = boto3.client(
            "s3", region_name=config.AWS_REGION or None,
            endpoint_url=config.S3_ENDPOINT_URL or None,
            config=Config(signature_version="s3v4", s3={"addressing_style": style}))
    return _clients["s3_presign"]


def create_multipart_upload(key: str, content_type: str) -> str:
    resp = _client("s3").create_multipart_upload(Bucket=config.S3_BUCKET, Key=key,
                                                 ContentType=content_type)
    return resp["UploadId"]


def presign_part(key: str, upload_id: str, part_number: int) -> str:
    """URL for one PUT of one part. It stops working after UPLOAD_URL_EXPIRES_S, or earlier
    when the instance role's temporary credentials it was signed with expire."""
    return _presign_client().generate_presigned_url(
        "upload_part",
        Params={"Bucket": config.S3_BUCKET, "Key": key,
                "UploadId": upload_id, "PartNumber": part_number},
        ExpiresIn=config.UPLOAD_URL_EXPIRES_S)


def complete_multipart_upload(key: str, upload_id: str, parts: list[dict]) -> None:
    """parts: [{"PartNumber": 1, "ETag": "\"...\""}, ...] in ascending order."""
    _client("s3").complete_multipart_upload(Bucket=config.S3_BUCKET, Key=key, UploadId=upload_id,
                                            MultipartUpload={"Parts": parts})


def abort_multipart_upload(key: str, upload_id: str) -> None:
    from botocore.exceptions import ClientError
    try:
        _client("s3").abort_multipart_upload(Bucket=config.S3_BUCKET, Key=key, UploadId=upload_id)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in ("NoSuchUpload", "404"):
            raise


def object_size(key: str) -> int | None:
    """Size in bytes, or None if the object does not exist."""
    from botocore.exceptions import ClientError
    try:
        return int(_client("s3").head_object(Bucket=config.S3_BUCKET, Key=key)["ContentLength"])
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
            return None
        raise


def s3_uri(key: str) -> str:
    return f"s3://{config.S3_BUCKET}/{key}"


def raster_env():
    """rasterio environment for opening s3:// rasters with the API's AWS credentials (the
    instance role). GDAL reads only the header bytes it needs (HTTP range requests), so the
    CRS and band checks never download the whole orthophoto."""
    import boto3
    import rasterio
    from rasterio.session import AWSSession
    opts = {"GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR"}
    endpoint = None
    if config.S3_ENDPOINT_URL:
        from urllib.parse import urlparse
        u = urlparse(config.S3_ENDPOINT_URL)
        endpoint = u.netloc
        opts.update(AWS_HTTPS="YES" if u.scheme == "https" else "NO", AWS_VIRTUAL_HOSTING="FALSE")
    session = AWSSession(boto3.Session(region_name=config.AWS_REGION or None),
                         endpoint_url=endpoint)
    return rasterio.Env(session=session, **opts)
