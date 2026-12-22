# Direct browser-to-S3 uploads (batch mode)

Large orthophotos (10 GB and more) go from the browser straight to S3 in parts, through presigned URLs. Nothing passes through the EC2 disk or the reverse proxy, so uploads are no longer limited by free disk space or by the proxy's one-hour timeout.

This applies only when `CANAL_EXECUTOR=batch` and `CANAL_S3_BUCKET` are set. Local (laptop) mode keeps the single form upload to `/api/predict`, unchanged.

## Flow

1. `POST /api/uploads/start` with `{"files": [{"role", "filename", "size"}]}`. Roles: `orthophoto` (required), `dsm` and `dtm` (both or neither), `alignment` (optional). The server creates the job ID and one S3 multipart upload per file, and returns for each file the `upload_id`, `part_size` (100 MB by default), the number of parts and one presigned URL per part.
2. The browser PUTs each part to its URL and keeps the `ETag` response header. Four parts upload at the same time.
3. `POST /api/uploads/part-url` with `{"job_id", "role", "upload_id", "part_number"}` returns a fresh URL for one part. The browser uses it for any part started more than 10 minutes after step 1, and for every retry, because the API signs with temporary instance-role credentials and the URLs expire with them.
4. `POST /api/uploads/complete` with `{"job_id", "role", "upload_id", "parts": [{"part_number", "etag"}]}` finishes one file. The server then checks that the object size matches the declared size.
5. `POST /api/predict` with the form field `job_id` (and optional `canal`) starts the analysis. The server builds the S3 keys from the job ID, reads only the raster headers from S3 for the CRS and band checks (HTTP range requests through GDAL), writes `spec.json` and submits the AWS Batch job as before.
6. `POST /api/uploads/abort` with `{"job_id"}` cancels unfinished multipart uploads. The browser calls it when an upload fails.

`GET /api/uploads/config` tells the frontend which path to use (`"direct": true` in batch mode).

Object keys (built by the server, never by the browser):

```
inputs/<job_id>/orthophoto.tif
inputs/<job_id>/dsm.tif
inputs/<job_id>/dtm.tif
inputs/<job_id>/alignment.<zip|geojson|json>
```

If the AWS Batch submission fails, the uploaded files stay in S3 and the same `job_id` can be sent to `/api/predict` again without uploading again.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `CANAL_UPLOAD_PART_MB` | 100 | Part size. Raised automatically when a file would need more than 10,000 parts |
| `CANAL_MAX_UPLOAD_GB` | 100 | Largest file accepted by `/api/uploads/start` |
| `CANAL_UPLOAD_URL_EXPIRES_S` | 3600 | Presigned URL lifetime (shorter if the role credentials expire first) |
| `CANAL_S3_ENDPOINT_URL` | empty | S3-compatible endpoint for testing (MinIO, LocalStack, moto). Leave empty on AWS |

`AWS_REGION` must be set on the API, so presigned URLs use the regional endpoint. A redirect from the global endpoint fails the browser's CORS check.

## What the bucket needs (AWS side)

CORS rule on the bucket. `ETag` must be exposed, or the browser cannot read it and the upload stops with a message saying so:

```json
[{
  "AllowedOrigins": ["https://<app domain>"],
  "AllowedMethods": ["PUT"],
  "AllowedHeaders": ["*"],
  "ExposeHeaders": ["ETag"],
  "MaxAgeSeconds": 3000
}]
```

API instance role, on `arn:aws:s3:::<bucket>/inputs/*`: `s3:PutObject` (create, presign, upload part and complete), `s3:AbortMultipartUpload`, `s3:GetObject` (header checks and the size check after completion).

Lifecycle rule: abort incomplete multipart uploads after 1–2 days. Parts of abandoned uploads are billed but do not appear in normal listings.

## Not covered

The app still has no login, so anyone who can reach `/api/uploads/start` can upload up to `CANAL_MAX_UPLOAD_GB` per file to the bucket. Session records of abandoned uploads (small JSON files in `storage/direct_uploads/`) are not cleaned up.
