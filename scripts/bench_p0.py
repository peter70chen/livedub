"""P0 on-device benchmark: ASR/MT latency, TTS RTF, memory. Real models, real audio.
usage: python -m scripts.bench_p0 --models DIR --audio DIR [--label idle] [--limit N] [--out FILE]"""
import argparse, json, re, subprocess, time, wave
from pathlib import Path
import numpy as np
from server.engine import Engine, TTS_RATE, timed
from server.taiwan import RejectedText


def pct(v, p):
    v = sorted(v)
    return round(v[max(0, -(-len(v) * p // 100) - 1)], 3) if v else None


def footprint(pid):
    out = subprocess.run(["footprint", "-p", str(pid)], capture_output=True, text=True).stdout
    m = re.search(r"Footprint: ([\d.]+ \w+)", out)
    return m.group(1) if m else "?"


def main():
    import os
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", type=Path, required=True)
    ap.add_argument("--audio", type=Path, required=True)
    ap.add_argument("--label", default="idle")
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--voices", nargs="*", default=["taiwan_f", "taiwan_m", "meijia", "kokoro", "qwen"])
    ap.add_argument("--mt", default="mt_8bit")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    e = Engine(a.models, mt=a.mt)
    _, load = timed(e.load)
    res = {"label": a.label, "load_s": round(load, 1), "footprint_captions": footprint(os.getpid())}
    rows = [json.loads(l) for l in open("fixtures/reference.jsonl")]
    zh = []
    for lang in ("en", "ja"):
        asr, mt, dur, miss = [], [], [], []
        for r in [r for r in rows if r["lang"] == lang][:a.limit]:
            with wave.open(str(a.audio / f"{r['id']}.wav")) as w:
                assert (w.getframerate(), w.getnchannels()) == (16000, 1)
                pcm = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768
            (text, _), ta = timed(e.recognize, pcm, lang)
            try:
                out, tm = timed(e.translate, text, lang)
            except RejectedText as x:
                out, tm = f"REJECTED:{x}", 0.0
            asr.append(ta); mt.append(tm); dur.append(len(pcm) / 16000)
            ok = all(re.search(m, out) for m in r["must"])
            if not ok:
                miss.append(r["id"])
            zh.append(out)
            print(f"{r['id']} {'ok ' if ok else 'CHK'} asr={ta:.2f} mt={tm:.2f} | {text} | {out}", flush=True)
        res[lang] = {"n": len(asr), "mean_audio_s": round(sum(dur) / len(dur), 2),
                     "asr_p50": pct(asr, 50), "asr_p95": pct(asr, 95), "mt_p50": pct(mt, 50), "mt_p95": pct(mt, 95),
                     "asr+mt_p95": pct([x + y for x, y in zip(asr, mt)], 95), "keyword_miss": miss}
    for v in a.voices:
        _, tl = timed(e.load_voice, v)
        rtf, first = [], []
        for t in [z for z in zh if not z.startswith("REJ")][::max(1, len(zh) // 10)][:10]:
            t0 = time.monotonic(); f = None; n = 0
            for c in e.speak(t):
                f = f or time.monotonic() - t0; n += len(c) // 2
            first.append(f); rtf.append((time.monotonic() - t0) / (n / TTS_RATE))
        res[v] = {"load_s": round(tl, 1), "n": len(rtf), "rtf_p50": pct(rtf, 50), "rtf_p95": pct(rtf, 95),
                  "first_chunk_p50": pct(first, 50), "first_chunk_p95": pct(first, 95),
                  "footprint": footprint(os.getpid())}
        print(v, res[v], flush=True)
    res["mlx_gib"] = {k: round(v / 1024**3, 2) for k, v in e.memory().items()}
    res["recommended_working_set_gib"] = round(e.mx.device_info()["max_recommended_working_set_size"] / 1024**3, 1)
    res["simplified_conversion_rate"] = f"{e.taiwan.converted}/{e.taiwan.seen}"
    print(json.dumps(res, indent=1, ensure_ascii=False))
    if a.out:
        a.out.write_text(json.dumps(res, indent=1, ensure_ascii=False))


main()
