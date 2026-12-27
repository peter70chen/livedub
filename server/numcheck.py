"""Compare quantities across subtitle languages and spell out magnitudes on retry."""
from __future__ import annotations

import re
from decimal import Decimal

from .engine import digits

_EN = {"trillion": 10**12, "billion": 10**9, "million": 10**6, "thousand": 1000, "hundred": 100}
_BIG = {"兆": 10**12, "億": 10**8, "亿": 10**8, "萬": 10000, "万": 10000}
_SMALL = {"千": 1000, "百": 100, "十": 10}
_DIGITS = "零〇一二兩两三四五六七八九"
_TRANS = str.maketrans(_DIGITS + "點点，", "0012223456789..,")
_ARABIC = r"(?:\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.\d+)?"
_TERM = re.compile(rf"({_ARABIC})\s*({'|'.join(_EN)})(?![a-z])", re.I)
_HAN = rf"[{_DIGITS}十百千萬万億亿兆]"
# Do not cut a stopword out of an exact figure such as 十萬一千 or 二〇二四年.
_APPROX = re.compile(
    rf"(?<!{_HAN})(?<!\d)(?:萬一|千萬(?=[不別要記小])|百萬富翁|十之八九|一五一十|十全十美"
    rf"|[一兩二三四五六七八九]{{2}}(?=[個天次年月週人倍成分小])"
    rf"|[數幾][十百千萬億]+|[{_DIGITS}]?[十百千萬億]幾)"
)
_YEAR = re.compile(r"\b(nineteen|twenty)\s+((?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
                   r"(?:[ -](?:one|two|three|four|five|six|seven|eight|nine))?)\b", re.I)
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


def numbers(text: str, *, expected: set[tuple[Decimal, bool]] | None = None) -> set[tuple[Decimal, bool]]:
    """Treat 74% and 百分之七十四 alike, but distinguish 74 from 74%."""
    out = set()
    text = _APPROX.sub(" ", text)
    text = _YEAR.sub(lambda m: digits(m[1], small=True) + digits(m[2], small=True), text)
    text = re.sub(r"\btwice\b|\bdouble(?= the\b)|加倍", "2", text, flags=re.I)
    text = re.sub(r"\bper (million|billion|thousand)\b", r"per 1 \1", text, flags=re.I)
    text = re.sub(r"(\d)(?=\s*[-–~到至]\s*\d+(?:\.\d+)?[%％])", r"\1%", text)
    text = digits(text, small=True)
    text = re.sub(r"\ban? (hundred|thousand|million|billion|trillion)\b", r"1 \1", text, flags=re.I)
    for m in _NUM.finditer(text):
        percent = bool(m["percent"] or m["suffix"])
        raw = m["value"]
        value = _value(m)
        # Q4 and 2nd already yield 4 and 2. Accept matching single numerals
        # even without a classifier (第四季, 第二章, 兩國), never parts of 24 or 2%.
        if not percent and len(raw) == 1 and not raw.isdigit():
            wanted = expected is not None and value <= 10 and (value, False) in expected
            if raw in _BIG or (raw == "一" and expected is not None and not wanted):
                continue
            if not wanted and m[0] != text.strip() and not re.match(
                    r"美元|美金|歐元|英鎊|[個人本元歲年月日次倍成顆台家件張公斤秒天週隻名位項種碗杯點到至]", text[m.end():]):
                continue
        out.add((-value if m["sign"] else value, percent))
    return out


def check(src: str, zh: str) -> bool:
    expected = numbers(src)
    # Interpret shorthand only when the source provides the missing digits.
    for year in re.findall(r"\b(?:19|20)\d\d\b", src):
        short = "".join("零一二三四五六七八九"[int(d)] for d in year[-2:]).replace("零", "[零〇]")
        zh = re.sub(rf"(?<!{_HAN})(?<!\d){short}(?=年)", year, zh)
    zh = re.sub(rf"(?<!{_HAN})(?<!\d)十([一二三四五六七八九])([一二三四五六七八九])(?=[個天位人])",
                r"十\1到十\2", zh)
    actual = numbers(zh, expected=expected)
    # "Both" may be explicit (兩個) or implicit (雙方).
    if (2, False) in actual and re.search(r"\b(?:both|a couple of)\b", src, re.I):
        expected.add((Decimal(2), False))
    return expected == actual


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
