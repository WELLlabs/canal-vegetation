// Relative ('./api'), resolved against the page URL: /api at the root, /canal-blockage/api under a prefix.
const BASE = import.meta.env.VITE_API_URL || './api'

async function j(res) {
  if (!res.ok) {
    let detail = `HTTP ${res.status}`
    try { detail = (await res.json()).detail || detail } catch {}
    throw new Error(detail)
  }
  return res.json()
}

export async function getModel()  { return j(await fetch(`${BASE}/model`)) }
export async function getCanals() { return j(await fetch(`${BASE}/canals`)) }
export async function getJob(id)  { return j(await fetch(`${BASE}/jobs/${id}`)) }
export async function getGeojson(id) { return j(await fetch(`${BASE}/jobs/${id}/geojson`)) }
export async function getLines(id) { return j(await fetch(`${BASE}/jobs/${id}/lines`)) }
export async function getBoxes(id) { return j(await fetch(`${BASE}/jobs/${id}/boxes`)) }
export const overviewUrl = (id) => `${BASE}/jobs/${id}/overview`
export const reachImageUrl = (id, rid) => `${BASE}/jobs/${id}/reach/${rid}/image`

// Upload the files and start the analysis. Resolves with the job record (HTTP 202).
// Batch mode (EC2 + AWS Batch): the browser uploads each file straight to S3 in parts through
// presigned URLs, then calls /api/predict with the job_id. Local mode (laptop): one form upload
// to /api/predict, as before. onUploadProgress(percent, loadedBytes, totalBytes).
export async function runPrediction(opts) {
  let direct = false
  try { direct = (await j(await fetch(`${BASE}/uploads/config`))).direct === true } catch {}
  return direct ? directUpload(opts) : formUpload(opts)
}

function formUpload({ canal, alignment, orthophoto, dsm, dtm, onUploadProgress }) {
  return new Promise((resolve, reject) => {
    const form = new FormData()
    form.append('orthophoto', orthophoto)
    if (alignment) form.append('alignment', alignment)
    if (canal) form.append('canal', canal)
    if (dsm) form.append('dsm', dsm)
    if (dtm) form.append('dtm', dtm)
    const xhr = new XMLHttpRequest()
    xhr.open('POST', `${BASE}/predict`)
    xhr.upload.onprogress = (e) => {
      if (onUploadProgress) onUploadProgress(
        e.lengthComputable ? Math.round(100 * e.loaded / e.total) : null,
        e.loaded, e.total)
    }
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try { resolve(JSON.parse(xhr.responseText)) } catch { resolve({}) }
      } else {
        let d = `Upload failed (HTTP ${xhr.status})`
        try { d = JSON.parse(xhr.responseText).detail || d } catch {}
        reject(new Error(d))
      }
    }
    xhr.onerror = () => reject(new Error('Upload failed — could not reach the server.'))
    xhr.send(form)
  })
}

// ---------------------------------------------------------------------------
// Direct browser-to-S3 multipart upload (batch mode). See backend/app/direct_upload.py.
// ---------------------------------------------------------------------------
const PARTS_IN_FLIGHT = 4          // parts uploaded at the same time
const PART_TRIES = 5               // attempts per part (each retry gets a fresh URL)
const URL_REUSE_MS = 10 * 60 * 1000  // URLs from /start older than this are refreshed first

async function postJson(path, body) {
  const res = await fetch(`${BASE}${path}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  })
  if (!res.ok) {
    let detail = `HTTP ${res.status}`
    try {
      const d = (await res.json()).detail
      detail = Array.isArray(d) ? d.map(x => x.msg).join('; ') : (d || detail)
    } catch {}
    throw new Error(detail)
  }
  return res.json()
}

const sleep = (ms) => new Promise(r => setTimeout(r, ms))

// PUT one part to S3. Resolves with the part's ETag.
function putPart(url, blob, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('PUT', url)
    xhr.upload.onprogress = (e) => onProgress(e.loaded)
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        const etag = xhr.getResponseHeader('ETag')
        if (!etag) {
          const err = new Error('S3 accepted the upload but did not return its ETag. ' +
            'The bucket CORS rule must list ETag under ExposeHeaders.')
          err.fatal = true
          reject(err)
        } else resolve(etag)
      } else {
        const err = new Error(`S3 refused part upload (HTTP ${xhr.status})`)
        err.status = xhr.status
        reject(err)
      }
    }
    xhr.onerror = () => reject(new Error('Upload to S3 failed — check the connection.'))
    xhr.send(blob)
  })
}

async function uploadOneFile(jobId, file, info, issuedAt, onBytes) {
  const urls = new Map(info.urls.map(u => [u.part_number, u.url]))
  const etags = new Array(info.parts)
  let next = 1

  const uploadPart = async (n) => {
    const start = (n - 1) * info.part_size
    const blob = file.slice(start, Math.min(start + info.part_size, file.size))
    for (let attempt = 1; ; attempt++) {
      let url = urls.get(n)
      if (attempt > 1 || Date.now() - issuedAt > URL_REUSE_MS) {
        // Presigned URLs expire with the server's temporary AWS credentials: get a fresh one.
        url = (await postJson('/uploads/part-url', {
          job_id: jobId, role: info.role, upload_id: info.upload_id, part_number: n,
        })).url
      }
      try {
        const etag = await putPart(url, blob, (loaded) => onBytes(n, loaded))
        onBytes(n, blob.size)
        etags[n - 1] = { part_number: n, etag }
        return
      } catch (e) {
        onBytes(n, 0)
        if (e.fatal || attempt >= PART_TRIES) throw e
        await sleep(1000 * 2 ** (attempt - 1))   // 1, 2, 4, 8 s
      }
    }
  }

  let failed = false
  const worker = async () => {
    try {
      while (!failed && next <= info.parts) await uploadPart(next++)
    } catch (e) { failed = true; throw e }
  }
  await Promise.all(Array.from({ length: Math.min(PARTS_IN_FLIGHT, info.parts) }, worker))
  await postJson('/uploads/complete', {
    job_id: jobId, role: info.role, upload_id: info.upload_id, parts: etags,
  })
}

async function directUpload({ canal, alignment, orthophoto, dsm, dtm, onUploadProgress }) {
  const files = [['orthophoto', orthophoto], ['dsm', dsm], ['dtm', dtm], ['alignment', alignment]]
    .filter(([, f]) => f)
  const byRole = Object.fromEntries(files)
  const total = files.reduce((s, [, f]) => s + f.size, 0)

  const started = await postJson('/uploads/start', {
    files: files.map(([role, f]) => ({ role, filename: f.name, size: f.size })),
  })
  const issuedAt = Date.now()
  const jobId = started.job_id

  // Progress across all files: bytes sent per part (a failed part drops back to 0).
  const partBytes = new Map()
  let loaded = 0
  const onBytes = (role, n, bytes) => {
    const k = `${role}:${n}`
    loaded += bytes - (partBytes.get(k) || 0)
    partBytes.set(k, bytes)
    if (onUploadProgress) {
      onUploadProgress(total ? Math.min(99, Math.floor(100 * loaded / total)) : null, loaded, total)
    }
  }

  try {
    for (const info of started.files) {
      await uploadOneFile(jobId, byRole[info.role], info, issuedAt,
        (n, bytes) => onBytes(info.role, n, bytes))
    }
  } catch (e) {
    postJson('/uploads/abort', { job_id: jobId }).catch(() => {})
    throw e
  }
  if (onUploadProgress) onUploadProgress(100, total, total)

  const form = new FormData()
  form.append('job_id', jobId)
  if (canal) form.append('canal', canal)
  const res = await fetch(`${BASE}/predict`, { method: 'POST', body: form })
  return j(res)
}
