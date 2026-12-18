"""AWS Batch GPU worker:  python -m app.batch_worker <job_id>

Runs one analysis that the API submitted (CANAL_EXECUTOR=batch):
  1. read s3://<bucket>/inputs/<job_id>/spec.json and apply the API's CANAL_* settings
  2. download the inputs and the approved models from S3
  3. run the SAME analysis as local mode (main._worker), on the GPU where the code uses torch
  4. upload results/<job_id>/ and, last, results/<job_id>/job.json (the API treats that
     file's completed/failed state as "results are ready")
Exit code 0 = completed, 1 = failed (Batch then marks the job FAILED; no retry, see Terraform).

The worker never starts or scales AWS Batch: Batch launched this container and terminates
the GPU instance when the queue is empty.
"""
from __future__ import annotations
import json, os, sys, time, traceback

PROGRESS_EVERY_S = 5.0


def _log(msg: str) -> None:
    print(f"[canal-worker] {msg}", flush=True)
    print(f"(testing)")

def main(job_id: str) -> int:
    import boto3

    bucket = os.environ["CANAL_S3_BUCKET"]
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    spec = json.loads(boto3.client("s3", region_name=region)
                      .get_object(Bucket=bucket, Key=f"inputs/{job_id}/spec.json")["Body"].read())

    # API settings first, before app.config is imported; job definition values (CANAL_DEVICE=cuda) win.
    for k, v in (spec.get("settings") or {}).items():
        os.environ.setdefault(k, str(v))
    os.environ["CANAL_EXECUTOR"] = "local"   # inside the worker the analysis runs in-process

    from . import config, cloud, main as api

    def publish(record: dict) -> None:
        cloud.put_json(cloud.result_key(job_id, "job.json"), record)

    t0 = time.time()
    try:
        import torch
        _log(f"job {job_id}: torch {torch.__version__}, cuda={torch.cuda.is_available()}"
             + (f" ({torch.cuda.get_device_name(0)})" if torch.cuda.is_available() else ""))
    except Exception as exc:                                   # torch import problems show up here
        _log(f"torch not usable: {exc}")

    record = dict(spec["record"])
    try:
        n = cloud.download_models(config.MODELS_DIR)
        _log(f"{n} model file(s) from s3://{bucket}/{config.S3_MODELS_PREFIX}/")

        up_dir = config.UPLOADS_DIR / job_id
        cloud.download_prefix(f"{config.S3_INPUTS_PREFIX}/{job_id}/", up_dir)
        out_dir = config.RESULTS_DIR / job_id

        align = spec["alignment"]
        align_path = up_dir / align["upload"] if "upload" in align else config.APP_DIR / align["app_path"]
        if not align_path.exists():
            raise FileNotFoundError(f"alignment not found in the worker: {align}")
        ortho_path = up_dir / spec["orthophoto"]
        dsm_path = up_dir / spec["dsm"] if spec.get("dsm") else None
        dtm_path = up_dir / spec["dtm"] if spec.get("dtm") else None

        # Progress to S3 (throttled). Final states are published only after the results upload.
        last = [0.0]

        def on_save(_jid: str, rec: dict) -> None:
            if rec.get("state") in ("completed", "failed") or time.time() - last[0] < PROGRESS_EVERY_S:
                return
            last[0] = time.time()
            try:
                publish(rec)
            except Exception as exc:
                _log(f"progress upload failed (ignored): {exc}")

        record.update(state="loading_model", progress=1, message="GPU worker started",
                      started_at=api._now())
        api.JOBS[job_id] = record
        api._on_save = on_save
        api._save_job(job_id)

        api._worker(job_id, align_path, ortho_path, out_dir,
                    dsm_path=dsm_path, dtm_path=dtm_path, **spec["kwargs"])

        final = api.JOBS[job_id]
        n = cloud.upload_dir(out_dir, cloud.result_prefix(job_id), skip={"job.json"})
        publish(final)
        _log(f"job {job_id}: {final.get('state')} in {time.time() - t0:.0f}s, {n} result file(s)")
        if final.get("state") != "completed":
            _log(f"error: {final.get('error')}\n{final.get('trace', '')}")
            return 1
        return 0
    except Exception as exc:
        traceback.print_exc()
        record.update(state="failed", error=f"GPU worker error: {exc}",
                      trace=traceback.format_exc()[-1500:], finished_at=api._now())
        try:
            publish(record)
        except Exception:
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    if len(sys.argv) != 2 or not sys.argv[1] or sys.argv[1] == "none":
        print("usage: python -m app.batch_worker <job_id>", file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
