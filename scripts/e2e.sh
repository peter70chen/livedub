#!/bin/bash
# Live acceptance on the MBP: every run must finish by itself (exit 0) with a partial -> replace -> final
# chain. usage: e2e.sh ROOT OUTDIR   (needs a paired ROOT/run/probe.cred)
#   en_chain, ja_full: every sentence must be spoken to its end, no exception.
#   en_full: en_chain plus a sentence said straight after 17 s of unbroken speech. Its translation cannot
#            start within 3 s, so the B4 rule may drop it; the trace must prove that this was the reason.
set -u; ROOT=$1; OUT=$2; mkdir -p "$OUT"; cd "$ROOT"; rc=0
run() { # name wav lang voice [extra flag]
  bin/yttprobe run --limit 90 --server run/client.json --cred run/probe.cred --target 127.0.0.1 \
    --wav "fixtures-e2e/$2" --lang "$3" --voice "$4" --expect-chain --expect-voice ${5:-} > "$OUT/$1.txt" 2>&1
  local s=$?; echo "$1 exit=$s $(grep -E '^(complete|late drop|PROBLEM)' "$OUT/$1.txt" | tr '\n' ' ')"; return $s; }
run en-taiwan-f en_chain.wav en taiwan_f || rc=1
run ja-taiwan-f ja_full.wav ja taiwan_f || rc=1
run en-taiwan-m en_chain.wav en taiwan_m || rc=1
run ja-taiwan-m ja_full.wav ja taiwan_m || rc=1
run en-meijia en_chain.wav en meijia & a=$!; run ja-meijia ja_full.wav ja meijia & b=$!
wait $a || rc=1; wait $b || rc=1
run en-natural en_chain.wav en qwen || rc=1
run ja-natural ja_full.wav ja qwen || rc=1
run en-light en_chain.wav en kokoro & a=$!; run ja-light ja_full.wav ja kokoro & b=$!
wait $a || rc=1; wait $b || rc=1
run en-late-drop en_full.wav en kokoro --allow-late-drop || rc=1
[ $rc = 0 ] && echo "E2E PASS" || echo "E2E FAIL"; exit $rc
