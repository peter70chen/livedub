"""Model provisioning. `prepare` is the only code in this project that touches
the network; `verify` and everything at run time read local files only."""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import shutil
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

HF = "https://huggingface.co"
LOCK = "assets.lock.json"
CHUNK = 1 << 20


def load_manifest(path: Path) -> dict:
    return json.loads(Path(path).read_text())["models"]


def safe_relative(name: str) -> PurePosixPath:
    p = PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        raise ValueError(f"unsafe path in repository listing: {name!r}")
    return p


def selected(name: str, spec: dict) -> bool:
    if any(fnmatch.fnmatch(name, pat) for pat in spec.get("exclude", [])):
        return False
    return any(fnmatch.fnmatch(name, pat) for pat in spec["include"])


def digest(path: Path, git_blob: bool = False) -> str:
    h = hashlib.sha1(b"blob %d\0" % path.stat().st_size) if git_blob else hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(CHUNK):
            h.update(block)
    return h.hexdigest()


def _fetch(url: str, dest: Path, size: int) -> None:
    """Resumable download."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    have = dest.stat().st_size if dest.exists() else 0
    if have == size:
        return
    req = urllib.request.Request(url, headers={"User-Agent": "model-fetch/1"})
    if have:
        req.add_header("Range", f"bytes={have}-")
    with urllib.request.urlopen(req, timeout=60) as r:
        mode = "ab" if have and r.status == 206 else "wb"
        with dest.open(mode) as f:
            shutil.copyfileobj(r, f, CHUNK)


def prepare_one(key: str, spec: dict, root: Path) -> None:
    final = root / key
    if (final / LOCK).exists():
        lock = json.loads((final / LOCK).read_text())
        if lock["revision"] == spec["revision"] and not verify_one(key, spec, root):
            print(f"{key}: already present", flush=True)
            return
    url = f"{HF}/api/models/{spec['id']}/revision/{spec['revision']}?blobs=true"
    with urllib.request.urlopen(url, timeout=60) as r:
        meta = json.load(r)
    if meta["sha"] != spec["revision"]:
        raise RuntimeError(f"{key}: revision mismatch {meta['sha']}")
    files = [s for s in meta["siblings"] if selected(s["rfilename"], spec)]
    if not files:
        raise RuntimeError(f"{key}: nothing selected")
    part = root / f".{key}.part"

    def one(item: dict) -> tuple[str, dict]:
        rel = safe_relative(item["rfilename"])
        dest = part / rel
        for attempt in range(4):
            try:
                _fetch(f"{HF}/{spec['id']}/resolve/{spec['revision']}/{urllib.parse.quote(str(rel))}",
                       dest, item["size"])
                lfs = item.get("lfs")
                want = lfs["sha256"] if lfs else item["blobId"]
                if digest(dest, git_blob=not lfs) == want:
                    return str(rel), {"size": item["size"], "sha256": digest(dest)}
                dest.unlink()
                error = "hash mismatch"
            except OSError as exc:
                error = str(exc)
            print(f"{key}: retry {rel}: {error}", flush=True)
        raise RuntimeError(f"{key}: cannot fetch {rel}: {error}")

    with ThreadPoolExecutor(8) as pool:
        listing = dict(pool.map(one, files))
    (part / LOCK).write_text(json.dumps(
        {"id": spec["id"], "revision": spec["revision"], "license": spec["license"], "files": listing},
        indent=1, sort_keys=True))
    if final.exists():
        shutil.rmtree(final)
    os.replace(part, final)
    print(f"{key}: ok, {sum(f['size'] for f in listing.values()) / 1e9:.2f} GB", flush=True)


def verify_one(key: str, spec: dict, root: Path, deep: bool = False) -> list[str]:
    """Returns a list of problems. Never uses the network."""
    lock_path = root / key / LOCK
    if not lock_path.exists():
        return [f"{key}: missing (run: python -m server.assets prepare)"]
    lock = json.loads(lock_path.read_text())
    if lock["revision"] != spec["revision"]:
        return [f"{key}: revision {lock['revision'][:8]} does not match manifest {spec['revision'][:8]}"]
    problems = []
    for rel, info in lock["files"].items():
        path = root / key / safe_relative(rel)
        if not path.is_file():
            problems.append(f"{key}: missing file {rel}")
        elif path.stat().st_size != info["size"]:
            problems.append(f"{key}: wrong size {rel}")
        elif deep and digest(path) != info["sha256"]:
            problems.append(f"{key}: wrong SHA-256 {rel}")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="server.assets")
    ap.add_argument("command", choices=["prepare", "verify"])
    ap.add_argument("--manifest", type=Path, default=Path(__file__).parent.parent / "config/models.json")
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--deep", action="store_true", help="recompute SHA-256")
    ap.add_argument("--only", nargs="*")
    a = ap.parse_args(argv)
    models = load_manifest(a.manifest)
    if a.only:
        models = {k: models[k] for k in a.only}
    else:
        models = {k: s for k, s in models.items() if not s.get("optional")}
    if a.command == "prepare":
        a.root.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(len(models)) as pool:
            list(pool.map(lambda kv: prepare_one(*kv, a.root), models.items()))
        return 0
    problems = [p for k, s in models.items() for p in verify_one(k, s, a.root, a.deep)]
    print("\n".join(problems) if problems else f"OK: {', '.join(models)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
