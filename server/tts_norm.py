"""Writes figures and symbols the way they are said in Taiwan, for the voice only. Captions keep them as they are.

Anything it is not sure about stays as it is: names with digits (GPT-4, Q4, H100, 5G), timestamps, dates, versions."""
from __future__ import annotations

import re
from decimal import Decimal

_DIGITS = "零一二三四五六七八九"
_HAN = r"\u4e00-\u9fff"
_MARK = "\x00"                       # in front of what has been written out, while the spacing is tidied


def _below_10000(n: int) -> str:
    out, zero = "", False
    for size, unit in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
        d, n = divmod(n, size)
        if not d:
            zero = bool(out)
            continue
        out += ("零" if zero else "") + ("兩" if d == 2 and size >= 100 else _DIGITS[d]) + unit
        zero = False
    return out


def _integer(n: int) -> str:
    if n == 0:
        return "零"
    out, gap = "", False
    for size, unit in ((10**12, "兆"), (10**8, "億"), (10**4, "萬"), (1, "")):
        group, n = divmod(n, size)
        if not group:
            gap = bool(out)
            continue
        if out and (gap or group < 1000):
            out += "零"
        out += ("兩" if group == 2 and unit else _below_10000(group)) + unit
        gap = False
    return out[1:] if out.startswith("一十") else out


def _spell(digits: str) -> str:
    return "".join(_DIGITS[int(d)] for d in digits)


def _number(text: str) -> str:
    """'1,200' -> 一千兩百, '3.14' -> 三點一四."""
    whole, _, fraction = text.replace(",", "").partition(".")
    if len(whole) > 16 or (len(whole) > 1 and whole[0] == "0"):      # a telephone number or a code
        out = _spell(whole)
    else:
        out = _integer(int(whole))
    return out + ("點" + _spell(fraction) if fraction else "")


_N = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_CURRENCY = {"$": ("", "美元"), "US$": ("", "美元"), "NT$": ("新台幣", "元"), "HK$": ("港幣", "元"),
             "€": ("", "歐元"), "£": ("", "英鎊")}
_SCALE = {"k": 10**3, "thousand": 10**3, "m": 10**6, "million": 10**6, "b": 10**9, "billion": 10**9,
          "t": 10**12, "trillion": 10**12}
_UNIT = {"ms": "毫秒", "mg": "毫克", "ml": "毫升", "mL": "毫升", "kg": "公斤", "km": "公里", "cm": "公分", "mm": "公釐", "nm": "奈米",
         "x": "倍", "×": "倍", "GB": " GB", "TB": " TB", "MB": " MB"}
# what may follow a plain "a-b" for it to be a range, and a lone 2 for it to be 兩
_COUNTED = r"(?:分鐘|小時|秒|天|週|周|個|倍|年|歲|次|人|位|家|名|款|項|台|元|美元|億|萬|兆|公里|公斤|公分|毫克|毫升|度|頁|章|集|成)"

_FIGURE = re.compile(rf"""
    (?<![A-Za-z0-9_.,]) (?<![A-Za-z0-9]-) (?<!\d[:/–—])
    (?P<about>[~～](?=[$€£\d]|NT|US|HK))?
    (?P<sign>
        (?<![\w\]\)%％])[-−+]
        | (?:(?<=[降跌減])|(?<=[降跌減]了)|(?<=減少)|(?<=減少了))[-−]
        | (?<=[{_HAN}])(?<![年月日號點時分秒季週周度元%％])[-−](?={_N}[ ]?(?:度|°[CF]|℃))
    )?
    (?:(?P<cur>(?:NT|US|HK)\$|\$|€|£)[ ]?)?
    (?P<a>{_N})
    (?: (?P<pa>[%％])? [ ]? (?P<sep>[–—~～〜]|-|至|到) [ ]? \$? (?P<b>{_N}) )?
    (?:[ ]?(?P<suffix>[%％]|°C|℃|°F|km/h|mg/dL|(?i:thousand|million|billion|trillion)
        |(?(cur)[KMBT]|(?!))|ms|mg|ml|mL|kg|km|cm|mm|nm|GB|TB|MB|x|×))?
    (?(cur) (?:[ ]?(?P<big>[萬億兆]+))? (?:[ ]?(?P<said>美元|美金|歐元|英鎊|元))? )
    (?![A-Za-z0-9_] | [.,:/]\d | [-–—]\d)
""", re.X)


def _say(m: re.Match) -> str:
    a, b, sep, cur, suffix = m["a"], m["b"], m["sep"], m["cur"], m["suffix"] or ""
    after = m.string[m.end():]
    counted = re.match(rf"[ ]?{_COUNTED}", after)
    if sep == "-" and not (cur or suffix or counted):
        return m[0]                                  # a score, a code, a part number
    scale = _SCALE.get(suffix.lower()) if suffix != "mm" else None
    year = not (cur or suffix) and re.match(r"[ ]?年", after)
    two = bool(cur or suffix in _UNIT or counted) and not m.string[:m.start()].rstrip().endswith("第")

    def read(x: str) -> str:
        if cur and "." in x:
            x = x.rstrip("0").rstrip(".")
        if year and re.fullmatch(r"(19|20)\d\d", x):
            return _spell(x)
        if scale:
            value = Decimal(x.replace(",", "")) * scale
            x = str(int(value)) if value == int(value) else format(value, "f")
        return "兩" if x == "2" and two else _number(x)

    out = read(a) + ("到" + read(b) if b else "")
    if suffix in ("%", "％") or m["pa"]:
        out = "百分之" + out
        if suffix not in ("", "%", "％"):
            out += suffix
    elif suffix in ("°C", "℃", "°F"):
        out = ("華氏" if suffix == "°F" else "攝氏") + out + "度"
    elif suffix == "km/h":
        out = f"每小時{out}公里"
    elif suffix == "mg/dL":
        out = f"每分升{out}毫克"
    else:
        out += _UNIT.get(suffix, "")
    sign = {"-": "負", "−": "負", "+": "正"}.get(m["sign"] or "", "")
    if sign == "負" and re.search(r"(?:減少|[降跌減])了?\s*$", m.string[:m.start()]):
        sign = ""
    if cur:
        before, unit = _CURRENCY[cur]
        out = before + sign + out + (m["big"] or "") + (m["said"] or unit)
    else:
        out = sign + out
    return _MARK + ("大約" if m["about"] else "") + out


_CLOCK = re.compile(r"(?<![A-Za-z0-9:/])(0?[1-9]|1\d|2[0-3]):([0-5]\d)"
                    r"(?=(?:[AP]M)?(?![A-Za-z0-9:/]))(\s*分)?", re.I)
_CLOCK_BEFORE = re.compile(r"(?:上午|下午|早上|晚上|凌晨|中午|今天|明天|(?<![說講讀唸念跑達])到|至|從)(?:\s*\d{1,2}:\d\d\s*[-–—~到至])?$")
_CLOCK_AFTER = re.compile(r"\s*(?:[AP]M(?![A-Za-z0-9])|開始|開會|起飛|截止)", re.I)
_FRACTION = re.compile(r"(?<![A-Za-z0-9./])([1-9]\d?)/([1-9]\d?)(?![A-Za-z0-9/日月號]|\s*(?:上映|開始|截止|當天))")


def _clock(m: re.Match) -> str:
    before = m.string[:m.start()].rstrip()
    if (re.search(r"比[例分數值率]?(?:是|為|來到)?$", before)
            or re.match(r"\s*的?比[例分數值率]", m.string[m.end():])):
        return m[0]
    if not (m[3] or _CLOCK_BEFORE.search(before) or _CLOCK_AFTER.match(m.string, m.end())):
        return m[0]
    h, minute = int(m[1]), int(m[2])
    hour = "兩" if h == 2 else _integer(h)
    return _MARK + hour + "點" + (_number(m[2]) + "分" if minute else "整")


def _fraction(m: re.Match) -> str:
    # Prefer common proper fractions. Leave dates and expressions like 24/7 alone.
    top, bottom = int(m[1]), int(m[2])
    if top >= bottom or bottom > 10:
        return m[0]
    return _MARK + _integer(bottom) + "分之" + _integer(top)


def normalize_for_tts(text: str) -> str:
    text = re.sub(r"\*+|`+|(?<![A-Za-z0-9])#+[ ]?|[(（\[【][ ]*[)）\]】]", "", text).replace("_", " ")
    # A/B between two words is "A or B". Addresses and the few names written with a slash stay.
    if "://" not in text:
        text = re.sub(rf"(?<![\w./])(?!(?:TCP/IP|I/O|N/A|km/h|mg/dL|和/或)(?![A-Za-z]))([A-Za-z]+|[{_HAN}]+)/([A-Za-z]+|[{_HAN}]+)(?![\w./])", r"\1 或 \2", text)
    text = _CLOCK.sub(_clock, text)
    text = _FRACTION.sub(_fraction, text)
    text = _FIGURE.sub(_say, text)
    text = re.sub(rf"(?<=[{_HAN}，。、！？：；]) +(?={_MARK})", "", text)
    text = re.sub(rf"({_MARK}[^ {_MARK}，。]*?) +(?=[{_HAN}])", r"\1", text)
    return text.replace(_MARK, "")
