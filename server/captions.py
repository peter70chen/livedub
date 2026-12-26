"""Decides what a recognised piece of speech means for the caption list.

A sentence cut in half must not be translated as if it were whole: in Japanese the
negation is the last word. An unfinished tail is published as an incomplete caption,
held back from the voice, and retranslated together with the next piece, which then
`replaces` it (REVIEW-OPUS B3)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

MERGE_GAP = 0.7
_END = re.compile(r"[。！？!?…]|\.(?=\s|$)")
_TERMINAL = re.compile(r"[。！？!?…．.]+[\"'”’」』）)]*$")
# An utterance that ends like this is unfinished even if the recogniser added a full stop.
_JA_OPEN = re.compile(r"(?:[てでがをはにへとものや]|から|けど|けれど|ので|のに|たら|なら|ければ|って|思い|とは)$")
_JA_CLOSED = re.compile(r"(?:ですが|ますが|して|みて|って言って|待って|見て|だけど|ですけど|ますけど|ですから|ますから|こんにちは|こんばんは|もの|ものを)$")
_EN_OPEN = re.compile(r"\b(?:and|or|but|because|so|the|a|an|of|to|in|on|at|for|with|from|that|which|who|if|when|is|are|was|were|"
                      r"not|don't|doesn't|didn't|can't|won't|I|we|they|he|she|my|your|our|their|his)$", re.I)


def unfinished(text: str, source: str) -> bool:
    if not text:
        return False
    bare = _TERMINAL.sub("", text).rstrip(" ,、，")
    if source == "ja":
        return not _TERMINAL.search(text) or bool(_JA_OPEN.search(bare) and not _JA_CLOSED.search(bare))
    if source == "en":
        return not _TERMINAL.search(text) or bool(_EN_OPEN.search(bare))
    return not _TERMINAL.search(text)


def split_tail(text: str, source: str, forced: bool) -> tuple[str, str]:
    """(complete sentences, unfinished tail)"""
    text = text.strip()
    ends = [m.end() for m in _END.finditer(text)]
    if forced:
        # The recogniser closes every clip with a full stop; after a cut that means nothing.
        text = _TERMINAL.sub("", text)
        ends = [e for e in ends if e < len(text)]
    elif not unfinished(text, source):
        return text, ""
    else:
        ends = [e for e in ends if e < len(text)]
    cut = ends[-1] if ends else 0
    return text[:cut].strip(), text[cut:].strip()


def join(a: str, b: str, source: str) -> str:
    a = _TERMINAL.sub("", a).rstrip()
    return a + b if source in ("ja", "zh") else f"{a} {b}"


@dataclass(slots=True)
class Piece:
    """Something to translate and show."""
    text: str
    incomplete: bool = False
    closed: bool = False         # incomplete only because it was cut there; it reads like a whole sentence


@dataclass(slots=True)
class Tail:
    segment: int
    text: str
    start: int
    end: int
    timer_from: float | None = None
    closed: bool = False


@dataclass
class Assembler:
    """Per epoch. Feed recognised spans in order; get the pieces to translate."""
    tail: Tail | None = None
    recent: list[str] = field(default_factory=list)

    def feed(self, text: str, source: str, start: int, forced: bool, rate: int = 16000) -> tuple[list[Piece], Tail | None]:
        """Returns the new pieces and the tail they replace, if any."""
        old, self.tail = self.tail, None
        closed = not unfinished(text, source)
        if old and (start - old.end) / rate < MERGE_GAP:
            # At most two spans per voice utterance. A third hard cut used to
            # produce ~10 s of dubbing and starve the next sentence.
            merged = join(old.text, text, source)
            done, tail = split_tail(merged, source, forced)
            if not done:
                done, tail = merged, ""
        else:
            old = None
            done, tail = split_tail(text, source, forced)
        pieces = [Piece(done)] if done else []
        if tail:
            pieces.append(Piece(tail, incomplete=True, closed=closed))
        return pieces, old
