#!/bin/bash
# Synthesises the self-written test corpus with macOS voices (no playback). usage: make_fixtures.sh <output dir>
set -eu
here=$(cd "$(dirname "$0")/.." && pwd); mkdir -p "$1"; dst=$(cd "$1" && pwd)
python3 -c '
import json,sys
for l in open(sys.argv[1]):
    r=json.loads(l); print(r["id"], {"en":"Samantha","ja":"Kyoko"}[r["lang"]], r["text"], sep="\t")' "$here/fixtures/reference.jsonl" |
while IFS=$'\t' read -r id voice text; do
  [ -s "$dst/$id.wav" ] || say -v "$voice" -o "$dst/$id.wav" --file-format=WAVE --data-format=LEI16@16000 "$text" </dev/null
done
ls "$dst"/*.wav | wc -l
