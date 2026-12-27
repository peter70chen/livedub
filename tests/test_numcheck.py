import pytest

from server.engine import drop_glosses
from server.numcheck import check, normalize_magnitudes
from server.taiwan import Taiwan


@pytest.mark.parametrize("source, translation", [
    ("in 2005", "〇六年"), ("in 2020", "一九二〇年"),
    ("in 2019", "一八年"), ("15 or 16", "十六七個"), ("a couple of days", "三天"),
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
    ("100,000", "1萬"),
    ("360万円", "36萬"),
    ("up from 74%", "比去年高了 13%"),
    ("256 gigs to 1TB", "1TB"),
    ("Q4 earnings", "第三季財報"),
    ("the 2nd quarter", "第一季"),
    ("on the 3rd", "四號"),
    ("two countries", "三國"),
    ("3 minutes", "十三分鐘"),
    ("3 minutes", "百分之三"),
    ("3%", "三分鐘"),
    ("2 hours in 2024", "二〇二四年"),
    ("a hundred percent", "百分之十"),
    ("a million dollars", "十萬美元"),
    ("101,000", "十萬兩千"),
    ("2024", "二〇二五年"),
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
    ("in 2010", "一〇年"), ("in 2005", "〇五年"), ("in 2020", "二〇年"), ("in 2005", "零五年"),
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


COLLOQUIAL = [
    ("a couple of days", "兩天"), ("15 or 16", "十五六個"), ("in 2019", "一九年"),
    ("wait 3 minutes", "等三分鐘"),
    ("5 hours", "五小時"),
    ("four models", "四款模型"),
    ("two countries", "兩國"),
    ("six feet", "六英尺"),
    ("in two parts", "分成兩部分"),
    ("zero degrees", "零度"),
    ("1 hour", "一小時"),
    ("Chapter 2", "第二章"),
    ("two kilometers", "二公里"),
    ("seven teams", "七支球隊"),
    ("eight songs", "八首歌"),
    ("nine dollars", "九塊錢"),
    ("ten years ago", "十年前"),
    ("ten miles", "十英里"),
    ("three or four weeks", "三到四週"),
    ("2 hours and 5 minutes", "兩小時又五分鐘"),
    ("two out of five", "五個裡面有兩個"),
    ("three percent", "百分之三"),
    ("Q1 results", "第一季業績"),
    ("Q2 sales", "第二季銷售額"),
    ("Q3 revenue", "第三季營收"),
    ("Q4 earnings", "第四季財報"),
    ("the 1st round", "第一輪"),
    ("the 2nd quarter", "第二季"),
    ("on Monday the 3rd", "三號"),
    ("the 4th floor", "第四樓"),
    ("on the 21st", "二十一號"),
    ("the 32nd episode", "第32集"),
    ("a hundred percent", "百分之百"),
    ("a thousand people", "一千人"),
    ("a million dollars", "一百萬美元"),
    ("a billion", "十億"),
    ("a trillion", "一兆"),
    ("a hundred thousand", "十萬"),
    ("both", "兩個"),
    ("both sides", "雙方"),
    ("twenty twenty-four", "2024"),
    ("in twenty twenty four", "二〇二四年"),
    ("101,000", "十萬一千"),
    ("just in case", "以防萬一"),
    ("please don't", "千萬不要"),
    ("never forget", "千萬別忘了"),
    ("make sure to come", "千萬要來"),
    ("remember this", "千萬記住"),
    ("be very careful", "千萬小心"),
    ("a millionaire", "百萬富翁"),
    ("tell me everything", "一五一十告訴我"),
    ("most likely", "十之八九"),
    ("perfect", "十全十美"),
    ("in a day or so", "一兩天"),
    ("a few days", "兩三天"),
    ("several times", "三四次"),
    ("in his twenties", "他才二十幾歲"),
    ("thousands of people", "數千人"),
    ("millions", "數百萬"),
    ("dozens of people", "數十人"),
    ("several hundred people", "幾百人"),
    ("just in case, wait 3 minutes", "以防萬一，等三分鐘"),
]


@pytest.fixture(scope="module")
def taiwan():
    return Taiwan()


@pytest.mark.parametrize("source, translation", COLLOQUIAL)
def test_colloquial(taiwan, source, translation):
    assert check(source, taiwan.to_taiwan(drop_glosses(translation, source)))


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
