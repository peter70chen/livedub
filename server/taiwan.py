"""Taiwan Traditional Chinese output guard.

OpenCC's s2twp assumes simplified input. Run on text that is already correct it
damages it (我支持你 -> 我支援你), so conversion happens only for clauses that
contain characters which cannot occur in Taiwan text."""
from __future__ import annotations

import json
import re
from pathlib import Path

CONFIG = Path(__file__).parent.parent / "config"

HAN = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_CLAUSE = re.compile(r"([，。！？；：、,;!?\n]+)")
_WIDE = {",": "，", ";": "；", ":": "：", "!": "！", "?": "？"}

def is_han(c: str) -> bool:
    return "\u3400" <= c <= "\u9fff" or "\uf900" <= c <= "\ufaff" or c in "々〇"


class RejectedText(ValueError):
    """The text must not be shown or spoken. str(exc) is a short reason code."""


class Taiwan:
    def __init__(self, config: Path = CONFIG):
        from opencc import OpenCC

        lines = (config / "simplified-only.txt").read_text(encoding="utf-8").splitlines()
        self.simplified_only = frozenset("".join(l for l in lines if not l.startswith("#")))
        terms = json.loads((config / "terms-tw.json").read_text(encoding="utf-8"))
        self._terms = [(re.compile(t["pattern"]), t["to"]) for t in terms["replace"]]
        protect = terms["protect"]
        self._protect = re.compile("|".join(sorted(map(re.escape, protect), key=len, reverse=True)))
        self._protected = protect
        self._s2twp = OpenCC("s2twp")
        self._t2s = OpenCC("t2s")
        self.seen = 0
        self.converted = 0

    def contains_simplified_only(self, text: str) -> bool:
        return any(c in self.simplified_only for c in text)

    def _convert_clause(self, clause: str) -> str:
        held: list[str] = []

        def hold(m: re.Match) -> str:
            held.append(self._protected[m.group()])
            return chr(0xE000 + len(held) - 1)

        out = self._s2twp.convert(self._protect.sub(hold, clause))
        return re.sub(r"[\ue000-\uf8ff]", lambda m: held[ord(m.group()) - 0xE000], out)

    def convert_simplified_spans(self, text: str) -> str:
        return "".join(
            self._convert_clause(p) if self.contains_simplified_only(p) else p
            for p in _CLAUSE.split(text)
        )

    def apply_terms(self, text: str) -> str:
        for pattern, to in self._terms:
            text = pattern.sub(to, text)
        return text

    @staticmethod
    def normalize_punctuation(text: str) -> str:
        text = re.sub(r"\s+", " ", text)
        text = re.sub(rf"(?<=[{HAN}])[.。]{{3,}}", "…", text)
        text = re.sub(rf"(?<=[{HAN}」』）])\s*([,;:!?])\s*", lambda m: _WIDE[m.group(1)], text)
        text = re.sub(rf"([,;:!?])\s*(?=[{HAN}「『（])", lambda m: _WIDE[m.group(1)], text)
        text = re.sub(rf"(?<=[{HAN}」』）])\.(?!\d|\w)\s*", "。", text)
        return re.sub(rf"(?<=[{HAN}，。！？；：、])\s+(?=[{HAN}])", "", text)

    def validate(self, text: str) -> str:
        if not text:
            raise RejectedText("empty")
        if self.contains_simplified_only(text):
            raise RejectedText("simplified_residue")
        if any(ord(c) > 127 and c.isalpha() and not is_han(c) for c in text):
            raise RejectedText("untranslated")
        han = len(re.findall(f"[{HAN}]", text))
        letters = len(re.findall(r"[A-Za-z]", text))
        if not han and letters > 24:  # a bare product or person name is fine, a sentence is not
            raise RejectedText("untranslated")
        return text

    def to_taiwan(self, raw: str) -> str:
        # Private-use placeholders belong only to the conversion pass.
        text = re.sub(r"[\ue000-\uf8ff]", "", raw).strip()
        self.seen += 1
        if self.contains_simplified_only(text):
            self.converted += 1
            text = self.convert_simplified_spans(text)
        return self.validate(self.normalize_punctuation(self.apply_terms(text)))

    def transcript(self, raw: str) -> str:
        """For what was heard rather than translated. It stays what was said, also where `validate` would not let
        a translation through: a sentence in English, a name in another script."""
        try:
            return self.to_taiwan(raw)
        except RejectedText:
            text = re.sub(r"[\ue000-\uf8ff]", "", raw).strip()
            return self.normalize_punctuation(self.apply_terms(self.convert_simplified_spans(text)))

    def to_simplified(self, text: str) -> str:
        """Input form for the Kokoro/misaki G2P, whose dictionaries are simplified."""
        return self._t2s.convert(text)
