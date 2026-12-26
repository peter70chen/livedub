"""Run with python -m server.probe. Resolve a public video without downloading media."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from .theater import TheaterError, youtube_metadata

VIDEO = "jNQXAC9IVRw"  # Me at the zoo


async def main() -> int:
    try:
        raw = await youtube_metadata(Path(sys.prefix).parent, VIDEO, timeout=15)
        info = json.loads(raw)
        if not isinstance(info, dict) or info.get("id") != VIDEO:
            raise TheaterError("youtube_invalid_metadata")
        formats = info.get("formats")
        if not isinstance(formats, list) or not any(isinstance(f, dict) and f.get("url") for f in formats):
            raise TheaterError("youtube_no_formats")
    except TheaterError as exc:
        error = str(exc)
    except OSError:
        error = "yt_dlp_launch_failed"
    except ValueError:
        error = "youtube_invalid_json"
    else:
        print("youtube_ok")
        return 0
    print(error, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
