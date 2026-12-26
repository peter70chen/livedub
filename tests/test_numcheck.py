import pytest

from server.numcheck import check, normalize_magnitudes


@pytest.mark.parametrize("source, translation", [
    ("100,000 chips", "1 萬顆晶片"),
    ("360万円から1800万円", "36萬到180萬日圓"),
    ("256 gigs to 1TB", "換成 1TB"),
    ("up from 74% last year", "比去年高了 13%"),
    ("74%", "74"),
    ("-2.5%", "2.5%"),
    ("1.5 million", "十五萬"),
    ("3 thousand", "三萬"),
    ("12万4800", "12萬"),
    ("2 cases", "2 到 3 例"),
])
def test_mismatch(source, translation):
    assert not check(source, translation)


@pytest.mark.parametrize("source, translation", [
    ("100,000 chips", "十萬顆晶片"),
    ("one hundred thousand", "10 萬"),
    ("360万円", "三百六十萬日圓"),
    ("12万4800円", "124,800 日圓"),
    ("87,000", "8 萬 7 千"),
    ("1.8 billion", "18 億"),
    ("3.05 million", "三百零五萬"),
    ("2 trillion", "兩兆"),
    ("1億2000万", "一億兩千萬"),
    ("2.5 thousand", "兩千五百"),
    ("256 gigs to 1TB", "從 256 GB 到 1 TB"),
    ("2026 and 2026", "二〇二六年"),
    ("74.5 percent", "百分之七十四點五"),
    ("-2.5%", "負百分之二點五"),
    ("3.5%", "3.50％"),
    ("10–20%", "10%到20%"),
    ("a new model", "一個新模型"),
    ("I always agree", "我一直同意"),
    ("for three to six months", "三到六個月"),
    ("two people", "兩個人"),
    ("twice the momentum", "兩倍的動量"),
    ("double the amount", "金額加倍"),
    ("please double check", "請再確認"),
    ("the new one", "新的那個"),
    ("2 million 300 thousand", "兩百三十萬"),
    ("360万円 and 10 dollars", "三百六十萬日圓和十美元"),
    ("Version 3.1", "版本 3.1"),
])
def test_equivalent(source, translation):
    assert check(source, translation)


@pytest.mark.parametrize("source, expected", [
    ("100,000 chips", "10萬 chips"),
    ("360万円", "360萬円"),
    ("one hundred thousand", "10萬"),
    ("1.8 billion", "18億"),
    ("25 thousand or 1.5 million", "2.5萬 or 150萬"),
    ("$12,345.60", "$1.23456萬"),
    ("10% in 2026", "10% in 2026"),
])
def test_prompt(source, expected):
    assert normalize_magnitudes(source) == expected
