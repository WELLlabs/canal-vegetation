#!/usr/bin/env python3
"""Check a finished Canal Vegetation job and, optionally, compare it with a field-verified reference.

Usage:
  python3 check_job_outputs.py BASE_URL JOB_ID
  python3 check_job_outputs.py BASE_URL JOB_ID --reference ../reference/R1_attanur_field_verified_index.csv --area ATTANUR_2

BASE_URL is the frontend URL (for example http://localhost:8080); /api is proxied by nginx.
Needs only the Python standard library.

What it checks
  1. The job finished with state "completed".
  2. results, geojson, csv, lines endpoints answer 200; overview and boxes answer 200 when any reach was scored.
  3. Every scored reach has an allowed status, blockpct 0-100, and a class consistent with the 5/40/70 thresholds.
  4. summary.distribution matches the reach statuses.
With --reference: matches reaches by canal name and chainage (metres) and reports exact and within-one-class agreement.
The comparison is informational; the reference was produced by the earlier core pipeline, not this app.
"""
import argparse, csv, io, json, sys, urllib.request, urllib.error

CLASSES = ["clear", "partial", "moderate", "blocked"]
REF_MAP = {"clear": "clear", "partial": "partial", "moderate": "moderate", "full": "blocked", "blocked": "blocked"}


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=120) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def cls(pct, t=(5, 40, 70)):
    return "clear" if pct <= t[0] else "partial" if pct <= t[1] else "moderate" if pct <= t[2] else "blocked"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("base"); ap.add_argument("job")
    ap.add_argument("--reference"); ap.add_argument("--area", help="filter the reference CSV by its area column")
    a = ap.parse_args()
    api = a.base.rstrip("/") + "/api/jobs/" + a.job
    ok = True

    def report(name, good, extra=""):
        nonlocal ok
        ok &= bool(good)
        print(("PASS  " if good else "FAIL  ") + name + (f"  {extra}" if extra else ""))

    code, body = get(api)
    if code != 200:
        print(f"FAIL  job {a.job}: HTTP {code} {body[:200]!r}"); sys.exit(1)
    job = json.loads(body)
    report("job completed", job.get("state") == "completed", f"state={job.get('state')} error={job.get('error')}")
    if job.get("state") != "completed":
        sys.exit(1)
    s = job.get("summary") or {}
    print(f"      source={job.get('source')}  canal={job.get('canal_label')}  total_reaches={s.get('total_reaches')}  "
          f"covered={s.get('covered_reaches')}  distribution={s.get('distribution')}  silt={'yes' if s.get('silt') else 'no'}")
    if s.get("message"):
        print(f"      message: {s['message']}")
    ref_note = (s.get("alignment_refinement") or {}).get("note")
    if ref_note:
        print(f"      refinement note: {ref_note}")

    scored = s.get("covered_reaches", 0) or 0
    for ep in ("results", "geojson", "csv", "lines") + (("overview", "boxes") if scored else ()):
        c, _ = get(f"{api}/{ep}")
        report(f"GET /{ep}", c == 200, f"HTTP {c}")

    c, body = get(f"{api}/results")
    rows = json.loads(body) if c == 200 else []
    thresholds = tuple((s.get("scoring") or {}).get("thresholds") or (5, 40, 70))
    method = (s.get("scoring") or {}).get("method")
    bad, counts = [], {k: 0 for k in CLASSES}
    for r in rows:
        st = r.get("status")
        if st in counts:
            counts[st] += 1
            p = r.get("blockpct")
            if p is None or not (0 <= p <= 100):
                bad.append((r.get("id"), "blockpct out of range", p))
            elif method == "vegetation_cover" and cls(p, thresholds) != st:
                bad.append((r.get("id"), f"status {st} does not match blockpct {p}", None))
        elif st not in ("not_covered", "no_canal", "needs_review", None):
            bad.append((r.get("id"), f"unexpected status {st}", None))
    report("reach values valid", not bad, f"{len(bad)} problem(s): {bad[:5]}" if bad else f"{sum(counts.values())} scored reaches")
    report("summary distribution matches reaches", counts == s.get("distribution"), f"reaches={counts}")

    c, body = get(f"{api}/csv")
    if c == 200:
        hdr = next(csv.reader(io.StringIO(body.decode())))
        need = {"id", "chainage", "status", "blockpct", "lon", "lat"}
        report("CSV header", need <= set(hdr), ",".join(hdr))

    if a.reference and rows:
        ref = list(csv.DictReader(open(a.reference, newline="")))
        if a.area:
            ref = [r for r in ref if r.get("area") == a.area]
        # Reach ids are renumbered by the app, so match on (canal name, chainage in metres).
        key = lambda canal, ch: (str(canal or "").strip().lower(), round(float(ch)))
        by_ch = {key(r.get("canal"), r["chainage"]): r for r in rows
                 if r.get("status") in CLASSES and r.get("chainage") is not None}
        pairs = [(REF_MAP.get(r["status"]), by_ch.get(key(r.get("canal"), r["chainage_m"]))) for r in ref]
        pairs = [(rs, ap_) for rs, ap_ in pairs if rs and ap_]
        if not pairs:
            print("INFO  no reaches matched the reference by chainage (use the A1/A2 TLBC alignment with an Attanur orthophoto)")
        else:
            exact = sum(rs == ap_["status"] for rs, ap_ in pairs)
            near = sum(abs(CLASSES.index(rs) - CLASSES.index(ap_["status"])) <= 1 for rs, ap_ in pairs)
            n = len(pairs)
            print(f"INFO  reference comparison on {n} matched reaches: exact class {exact}/{n} ({100*exact/n:.0f} per cent), "
                  f"within one class {near}/{n} ({100*near/n:.0f} per cent)")
    print("\nRESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
