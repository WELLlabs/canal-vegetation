# Pan-India canal layer (default)

`Canal.shp` (+ `.shx`, `.dbf`, `.prj`, `.cpg`): the national canal network, 79,369 lines, Lambert Conformal Conic (WGS84). The app reads the `.prj` and reprojects per orthophoto, and reads only the lines under each orthophoto (shapefile bbox read).

This is the default canal layer because the line model `config/models/canal_lines.pt` was trained for it. To use the Karnataka layer instead, set `CANAL_LAYER=karnataka` for the backend (docker-compose `environment:`).

With Docker running (`regions` is a mounted volume), replacing the files here takes effect on the next analysis; code changes need `docker compose up --build`.
