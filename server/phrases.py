"""Cuts a translation that is still being written into phrases that can already be spoken."""
from __future__ import annotations

import re

SHORTEST = 5                 # fewer characters sound clipped, and the next phrase would not be ready in time
LONG = 6                     # without punctuation, from here on a cut between words will do
AHEAD = 2                    # characters that must follow such a cut: the last word may still grow
_STOP = "，。！？；：、…"
_CLOSE = "」』）)”\"'" + _STOP
# A speaker can take a breath before these. Particles and measure words are missing on purpose.
_BREATH = frozenset("因為 所以 但 但是 不過 而且 然後 如果 就 就是 也 還 還是 都 會 要 想 在 跟 和 把 讓 被 從 可以 "
                    "應該 需要 已經 一直 終於 真的 比較 或 或是 並 並且 卻 才 再 又 只 只是 沒有 為了".split())


def _spoken(text: str) -> int:
    return sum(c.isalnum() for c in text)


class Phraser:
    """`words` splits text into words, `whole(a, b)` says whether cutting there leaves every term intact.
    Joining everything that comes out gives back the text that went in."""

    def __init__(self, words=None, whole=lambda a, b: True):
        self.words, self.whole, self.held = words, whole, ""

    def feed(self, new: str) -> list[str]:
        self.held += new
        out = []
        while cut := self._cut():
            out.append(self.held[:cut])
            self.held = self.held[cut:]
        return out

    def rest(self) -> str:
        held, self.held = self.held, ""
        return held

    def _cut(self) -> int:
        t = self.held
        for m in re.finditer(f"[{_STOP}]", t):
            end = m.end()
            while end < len(t) and t[end] in _CLOSE:
                end += 1
            if end == len(t):                    # a closing mark, or the rest of a number, may follow
                return 0
            if _spoken(t[:end]) >= SHORTEST and self._safe(t, end):
                return end
        if self.words and _spoken(t) >= LONG + AHEAD:
            at = 0
            for word in self.words(t):
                if _spoken(t[:at]) >= LONG and len(t) - at >= AHEAD and word in _BREATH and self._safe(t, at):
                    return at
                at += len(word)
        return 0

    def _safe(self, t: str, at: int) -> bool:
        a, b = t[:at], t[at:]
        if re.search(r"[A-Za-z0-9][^\w\s]?$", a) and re.match(r"[A-Za-z0-9]", b):
            return False                         # 1,200 or 10：30
        if sum(a.count(c) for c in "（(") > sum(a.count(c) for c in "）)"):
            return False                         # may turn out to be a gloss, which is never spoken
        return self.whole(a, b)
