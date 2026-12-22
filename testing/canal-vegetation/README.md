# Canal Vegetation: end-to-end test package

Prepared December 18 for the DevOps end-to-end test. The testing guide (separate document) explains each case; this folder holds the files.

| Folder | Contents |
|---|---|
| `config/` | `canal-vegetation.env.example`: every backend environment variable with its default |
| `negative/` | N01–N09: files the app must reject (HTTP 400) or accept with 0 reaches (N05) |
| `alignments/` | A1, A2: TLBC D95 Attanur alignment as GeoJSON and as zipped shapefile (322 reaches). A3: Hattikuni raw centreline (GeoJSON) |
| `reference/` | R1: Attanur field-verified results (191 reaches, ATTANUR_2, ATTANUR_3, SHAKAPUR). R2: NRBC D-10 field-verified results (570 reaches) |
| `scripts/` | `smoke_test.sh` (health, configuration, all negative cases); `check_job_outputs.py` (checks a finished job, optional comparison with R1/R2) |
| `orthophotos/` | Real drone orthophoto test crops (to be added) |

Quick start, from `scripts/`:

```
./smoke_test.sh https://<frontend-host>
python3 check_job_outputs.py https://<frontend-host> <job_id> --reference ../reference/R1_attanur_field_verified_index.csv --area ATTANUR_2
```

The reference CSVs use `full` where the app says `blocked`; the check script maps one to the other. The reference was produced by the earlier core pipeline, so agreement is reported for information, not as a pass or fail criterion.

All negative cases and both scripts were run against the backend code at commit `bb15b08` (version 0.1.5) before sharing.
