"""Binary formats. docs: protocol/v1/PROTOCOL.md; shared vectors: protocol/v1/vectors.json"""
from __future__ import annotations

import struct
from dataclasses import dataclass

AUDIO = struct.Struct(">BBHIIIQ")   # version kind flags epoch segment seq pts_us
PIPE = struct.Struct(">IIB")        # length of (connection, type, body), connection, type
UP, DOWN = 1, 2
FRAME_SAMPLES = 320                 # 20 ms at 16 kHz
UP_BYTES = FRAME_SAMPLES * 2
DOWN_BYTES = 1920                   # 40 ms at 24 kHz
JSON, BINARY, OPEN, CLOSE = 1, 2, 3, 4
MAX_PIPE = 64 * 1024
MAX_JSON = 16 * 1024


@dataclass(frozen=True, slots=True)
class Frame:
    kind: int
    epoch: int
    segment: int
    seq: int
    pts_us: int
    pcm: bytes


def encode(f: Frame) -> bytes:
    return AUDIO.pack(1, f.kind, 0, f.epoch, f.segment, f.seq, f.pts_us) + f.pcm


def decode(data: bytes, direction: int) -> Frame:
    if len(data) < AUDIO.size:
        raise ValueError("short frame")
    version, kind, flags, epoch, segment, seq, pts = AUDIO.unpack_from(data)
    pcm = data[AUDIO.size:]
    if version != 1 or flags or kind != direction or epoch == 0:
        raise ValueError("bad header")
    if direction == UP and (len(pcm) != UP_BYTES or segment):
        raise ValueError("bad upstream frame")
    if direction == DOWN and (not pcm or len(pcm) > DOWN_BYTES or len(pcm) % 2 or not segment):
        raise ValueError("bad downstream frame")
    return Frame(kind, epoch, segment, seq, pts, pcm)


def pack_pipe(conn: int, kind: int, body: bytes = b"") -> bytes:
    return PIPE.pack(5 + len(body), conn, kind) + body
