"""Compare quantities across subtitle languages and spell out magnitudes on retry."""
from __future__ import annotations

import re
from decimal import Decimal

from .engine import digits

_EN = {"trillion": 10**12, "billion": 10**9, "million": 10**6, "thousand": 1000}
_BIG = {"兆": 10**12, "億": 10**8, "亿": 10**8, "萬": 10000, "万": 10000}
_SMALL = {"千": 1000, "百": 100, "十": 10}
_DIGITS = "零〇一二兩两三四五六七八九"
_TRANS = str.maketrans(_DIGITS + "點点，", "0012223456789..,")
_ARABIC = r"(?:\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.\d+)?"
_TERM = re.compile(rf"({_ARABIC})\s*({'|'.join(_EN)})(?![a-z])", re.I)
_HAN = rf"[{_DIGITS}十百千萬万億亿兆]"
# Stop at the next independent figure, but keep 12万4800, 3千5百 and 一億兩千萬 together.
_NUM = re.compile(rf"""
    (?P<sign>負|负|(?<![\dA-Za-z])[-−])?
    (?P<percent>百分之\s*)?
    (?P<value>
        (?P<english>{_TERM.pattern}(?:\s+{_TERM.pattern})*)
        | (?:{_ARABIC}(?:\s*[十百千萬万億亿兆])?|{_HAN})
          (?:{_HAN}|(?<=[十百千萬万億亿兆])\s*{_ARABIC}(?:\s*[十百千萬万億亿兆])?)*
          (?:(?<=[{_DIGITS}])[點点][{_DIGITS}]+[萬万億亿兆]?)?
    )
    (?P<suffix>\s*(?:[%％]|percent(?![a-z])|パーセント))?
""", re.I | re.X)


def _value(m: re.Match) -> Decimal:
    s = m["value"].lower().translate(_TRANS).replace(",", "")
    if m["english"]:
        return sum(Decimal(n) * _EN[unit] for n, unit in _TERM.findall(s))
    s = re.sub(r"\s+", "", s)
    total = group = Decimal(0)
    part = ""
    for char in s:
        if char in _SMALL:
            group += Decimal(part or "1") * _SMALL[char]
            part = ""
        elif char in _BIG:
            total += (group + Decimal(part or "0")) * _BIG[char]
            group, part = Decimal(0), ""
        elif char != "." or "." not in part:
            part += char
    return total + group + Decimal(part or "0")


def numbers(text: str, *, count_one: bool = True) -> set[tuple[Decimal, bool]]:
    """Treat 74% and 百分之七十四 alike, but distinguish 74 from 74%."""
    out = set()
    text = re.sub(r"\btwice\b|\bdouble(?= the\b)|加倍", "2", text, flags=re.I)
    text = re.sub(r"\bper (million|billion|thousand)\b", r"per 1 \1", text, flags=re.I)
    text = re.sub(r"(\d)(?=\s*[-–~到至]\s*\d+(?:\.\d+)?[%％])", r"\1%", text)
    for m in _NUM.finditer(digits(text, small=True)):
        percent = bool(m["percent"] or m["suffix"])
        raw = m["value"]
        # Single characters in 一直, 萬一, 十分 etc. are often words, not figures.
        if not percent and len(raw) == 1 and not raw.isdigit():
            if raw == "一" and not count_one:
                continue
            if raw in _BIG or (m[0] != text.strip() and not re.match(
                    r"美元|美金|歐元|英鎊|[個人本元歲年月日次倍成顆台家件張公斤秒天週隻名位項種碗杯點到至]", m.string[m.end():])):
                continue
        value = _value(m)
        out.add((-value if m["sign"] else value, percent))
    return out


def check(src: str, zh: str) -> bool:
    expected = numbers(src)
    # An indefinite article often becomes 一個, which is not an added quantity.
    return expected == numbers(zh, count_one=(1, False) in expected)


def normalize_magnitudes(text: str) -> str:
    """Only the retry prompt changes. Keep small numbers and the original caption intact."""
    def replace(m: re.Match) -> str:
        raw = m["value"]
        if not raw[0].isdigit():
            return m[0]
        value = _value(m)
        for unit, scale in (("兆", 10**12), ("億", 10**8), ("萬", 10000)):
            if value >= scale:
                amount = format(value / scale, "f")
                if "." in amount:
                    amount = amount.rstrip("0").rstrip(".")
                return (m["sign"] or "") + (m["percent"] or "") + amount + unit + (m["suffix"] or "")
        return m[0]

    return _NUM.sub(replace, digits(text))
