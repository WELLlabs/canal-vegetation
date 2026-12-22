#!/usr/bin/env bash
# Canal Vegetation: API smoke and negative tests.
# Usage:  ./smoke_test.sh https://canal.example.org        (frontend URL; /api is proxied)
#         ./smoke_test.sh http://localhost:8080
# Run from the scripts/ folder so the relative paths to ../negative resolve.
set -u
BASE="${1:-http://localhost:8080}"
API="$BASE/api"
NEG="$(cd "$(dirname "$0")/../negative" && pwd)"
pass=0; fail=0

check() {  # name expected_code actual_code body
  if [ "$2" = "$3" ]; then echo "PASS  $1 (HTTP $3)"; pass=$((pass+1));
  else echo "FAIL  $1 expected HTTP $2, got $3"; echo "      $4"; fail=$((fail+1)); fi
}

post() {  # returns "code|body"
  local out code
  out=$(curl -s -w '\n%{http_code}' "$@" "$API/predict")
  code=$(echo "$out" | tail -n1); echo "$code|$(echo "$out" | sed '$d')"
}

echo "== Health and configuration =="
r=$(curl -s -w '\n%{http_code}' "$API/health"); check "GET /api/health" 200 "$(echo "$r" | tail -n1)" "$r"
r=$(curl -s "$API/model"); echo "$r" | grep -q '"installed": *true' && { echo "PASS  /api/model installed=true"; pass=$((pass+1)); } || { echo "FAIL  /api/model: $r"; fail=$((fail+1)); }
echo "$r" | grep -q '"alignment_refinement": *{"installed": *true' && { echo "PASS  canal line model loaded"; pass=$((pass+1)); } || { echo "FAIL  canal line model not found (alignment_refinement.installed is false)"; fail=$((fail+1)); }
echo "$r" | grep -q '"key": *"pan_india"[^}]*"installed": *true' && { echo "PASS  pan-India canal layer installed"; pass=$((pass+1)); } || { echo "FAIL  pan-India canal layer missing"; fail=$((fail+1)); }
r=$(curl -s -w '\n%{http_code}' "$API/canals"); check "GET /api/canals" 200 "$(echo "$r" | tail -n1)" "$r"

echo "== Upload validation (all must be rejected with HTTP 400) =="
t() { local name=$1; shift; local res; res=$(post "$@"); check "$name" 400 "${res%%|*}" "${res#*|}"; }
t "N01 wrong format (.jpg)"         -F "orthophoto=@$NEG/N01_wrong_format.jpg"
t "N02 GeoTIFF without CRS"         -F "orthophoto=@$NEG/N02_no_crs.tif"
t "N03 single-band GeoTIFF"         -F "orthophoto=@$NEG/N03_single_band.tif"
t "N04 outside pan-India layer"     -F "orthophoto=@$NEG/N04_outside_india.tif"
t "N06 DSM without DTM"             -F "orthophoto=@$NEG/N06_ortho_for_pairing_tests.tif" -F "dsm=@$NEG/N06_dsm_only.tif"
t "N07 DSM not a GeoTIFF"           -F "orthophoto=@$NEG/N06_ortho_for_pairing_tests.tif" -F "dsm=@$NEG/N07_dsm_wrong_format.png" -F "dtm=@$NEG/N06_dsm_only.tif"
t "N08 alignment as .kml"           -F "orthophoto=@$NEG/N06_ortho_for_pairing_tests.tif" -F "alignment=@$NEG/N08_alignment_wrong_format.kml"
t "N09 corrupt .tif"                -F "orthophoto=@$NEG/N09_corrupt.tif"

echo "== N05 inside India but no canal under the image (accepted, completes with 0 reaches) =="
res=$(post -F "orthophoto=@$NEG/N05_no_canal_arabian_sea.tif"); code=${res%%|*}; body=${res#*|}
check "N05 accepted" 202 "$code" "$body"
jid=$(echo "$body" | sed -n 's/.*"id": *"\([a-f0-9]\{12\}\)".*/\1/p')
if [ -n "$jid" ]; then
  for i in $(seq 1 90); do
    s=$(curl -s "$API/jobs/$jid"); st=$(echo "$s" | sed -n 's/.*"state": *"\([a-z_]*\)".*/\1/p')
    [ "$st" = completed ] || [ "$st" = failed ] && break; sleep 2
  done
  if [ "$st" = completed ] && echo "$s" | grep -q '"total_reaches": *0'; then echo "PASS  N05 completed with 0 reaches"; pass=$((pass+1));
  else echo "FAIL  N05 ended as '$st': $s"; fail=$((fail+1)); fi
fi

echo "== Unknown job id =="
r=$(curl -s -o /dev/null -w '%{http_code}' "$API/jobs/0123456789ab"); check "GET unknown job" 404 "$r" ""

echo; echo "Passed: $pass   Failed: $fail"
[ "$fail" -eq 0 ]
