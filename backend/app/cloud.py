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
        _clients[name] = boto3.client(name, region_name=config.AWS_REGION or None)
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
