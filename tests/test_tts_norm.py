import unittest
from pathlib import Path

from server.engine import Engine
from server.phrases import Phraser
from server.tts_norm import normalize_for_tts as say


class NormTests(unittest.TestCase):
    def check(self, cases):
        for written, spoken in cases.items():
            with self.subTest(written):
                self.assertEqual(say(written), spoken)

    def test_years_and_numbers(self):
        self.check({"2026 年": "二零二六年", "1999年": "一九九九年", "2025–2026 年": "二零二五到二零二六年",
                    "2026": "兩千零二十六", "1,200": "一千兩百", "10,000": "一萬", "12000": "一萬兩千", "20,000": "兩萬",
                    "220,000": "二十二萬", "100000": "十萬", "1005": "一千零五", "100,000,005": "一億零五", "110": "一百一十",
                    "3.14": "三點一四", "0.5": "零點五", "2 個": "兩個", "第 2 個": "第二個", "2 月": "二月", "-5 度": "負五度",
                    "0912345678": "零九一二三四五六七八"})

    def test_percentages(self):
        self.check({"3.5%": "百分之三點五", "100%": "百分之一百", "-2.5%": "負百分之二點五", "+3%": "正百分之三",
                    "漲了 3.5％。": "漲了百分之三點五。"})

    def test_currency(self):
        self.check({"$1,200": "一千兩百美元", "US$1,200": "一千兩百美元", "$100": "一百美元", "NT$500": "新台幣五百元",
                    "$3.5B": "三十五億美元", "$3.5 billion": "三十五億美元", "$1.25B": "十二億五千萬美元",
                    "$1,250 美元": "一千兩百五十美元", "$35 億": "三十五億美元", "$2M": "兩百萬美元", "€20": "二十歐元",
                    "3 billion": "三十億", "$10–20": "十到二十美元"})

    def test_spoken_figures(self):
        self.check({
            "$7.50": "七點五美元", "$12.00": "十二美元", "NT$3.05": "新台幣三點零五元",
            "€7.50–9.00": "七點五到九歐元", "3.50": "三點五零",
            "下跌 -3%": "下跌百分之三", "減少 -5%": "減少百分之五", "降 -2%": "降百分之二",
            "下跌了−3%": "下跌了百分之三", "氣溫 -5 度": "氣溫負五度",
            "1/3 的人": "三分之一的人", "約 2/5": "約五分之二", "3/4 杯": "四分之三杯",
            "早上 10:30": "早上十點三十分", "下午 2:05": "下午兩點零五分",
            "09:00 開會": "九點整開會", "7nm": "七奈米", "3nm": "三奈米", "1.4 nm": "一點四奈米",
        })

    def test_sign_context(self):
        self.check({
            "上午9點-11點": "上午九點-十一點", "3月-5月": "三月-五月",
            "2020年-2024年": "二零二零年-二零二四年", "營收+5%": "營收+百分之五",
            "下跌-3%": "下跌百分之三", "減少了-5%": "減少了百分之五", "降-2%": "降百分之二",
            "氣溫-5度": "氣溫負五度", "氣溫−5°C": "氣溫負攝氏五度",
        })
        for unit in "年月日號點時分秒季週周度元%％":
            with self.subTest(unit=unit):
                self.assertEqual(say(unit + "-5度"), unit + "-五度")

    def test_clock_cues(self):
        for cue in ("上午", "下午", "早上", "晚上", "凌晨", "中午", "今天", "明天", "到", "至", "從"):
            self.assertEqual(say(cue + " 10:30"), cue + "十點三十分")
        self.check({"10:30 AM": "十點三十分 AM", "10:30PM": "十點三十分PM",
                    "10:30 開始": "十點三十分開始", "10:30起飛": "十點三十分起飛",
                    "10:30 截止": "十點三十分截止", "10:30分": "十點三十分",
                    "晚上 9:00-11:00": "晚上九點整-十一點整", "從 9:00 到 11:00": "從九點整到十一點整"})

    def test_mid_sentence_clock_cues(self):
        self.check({
            "營業時間從 9:00 到 17:00": "營業時間從九點整到十七點整",
            "會議從 9:00 到 11:00": "會議從九點整到十一點整",
            "我們從 9:00 到 11:00 開會": "我們從九點整到十一點整開會",
            "營業至 22:00": "營業至二十二點整",
            "活動到 9:00 結束": "活動到九點整結束",
            "等到 10:30 再說": "等到十點三十分再說",
        })

    def test_dates_timestamps_and_non_fractions(self):
        for text in ("2026/1/3", "3/4/2026", "12/25", "1/0", "1/3日", "12:30:45", "25:61", "A1/3",
                     "比例是 1:10", "比分 21:19", "比分來到 21:19", "從 1:10 的比例", "約翰福音 3:16", "影片 00:30 處", "跑了 3:45",
                     "他說到 3:16", "跑到 3:45",
                     "10:30", "凌晨 0:30", "00:30 開始", "比數為 1:10 開始", "1/5 上映"):
            with self.subTest(text=text):
                self.assertEqual(say(text), text)

    def test_ranges(self):
        self.check({"10–20 分鐘": "十到二十分鐘", "10-20%": "百分之十到二十", "10%~20%": "百分之十到二十",
                    "10~20 倍": "十到二十倍", "3-5 天": "三到五天", "~30 分鐘": "大約三十分鐘"})

    def test_units(self):
        self.check({"200ms": "兩百毫秒", "5 mg": "五毫克", "250mL": "兩百五十毫升", "10 ml": "十毫升", "42 km": "四十二公里",
                    "37°C": "攝氏三十七度", "100 km/h": "每小時一百公里", "16 GB": "十六 GB", "10x": "十倍"})

    def test_symbols(self):
        self.check({"**重點**": "重點", "好了（）": "好了", "A/B 測試": "A 或 B 測試", "男生/女生": "男生 或 女生",
                    "TCP/IP": "TCP/IP"})

    def test_what_is_not_a_quantity_is_left_alone(self):
        for text in ("GPT-4", "Q4", "H100", "5G", "4K", "3D", "COVID-19", "RTX 4090Ti", "2026-12-26", "1.2.3",
                     "24/7", "比數 3-2", "https://example.com/a/b", "GPU 和 AI", "今天天氣很好。", ""):
            with self.subTest(text):
                self.assertEqual(say(text), text)

    def test_finance_and_ai_sentences(self):
        self.check({
            "NVIDIA 股價漲了 3.5%，達到 $1,250 美元，2026 年 Q4 營收成長 10–20%":
                "NVIDIA 股價漲了百分之三點五，達到一千兩百五十美元，二零二六年 Q4 營收成長百分之十到二十",
            "GPT-5 的訓練成本約 $500 million，延遲降到 200ms。": "GPT-5 的訓練成本約五億美元，延遲降到兩百毫秒。",
        })

    def test_phrases_never_part_a_figure_from_its_unit(self):
        text = "營收成長了 10–20%，大約是 $3.5 billion 左右，都會在 2026 年完成。"
        phraser = Phraser(lambda t: list(t))
        parts = [p for c in text for p in phraser.feed(c)] + [phraser.rest()]
        self.assertEqual("".join(say(p) for p in parts).replace(" ", ""), say(text).replace(" ", ""))


class SpeakTests(unittest.TestCase):
    def test_only_the_voice_gets_the_words_written_out(self):
        heard = []

        class Voice:
            def stream(self, text):
                heard.append(text)
                return iter(())
        engine = Engine(Path("/nonexistent"))
        engine.voice, engine._tts = "meijia", Voice()
        phrases = ["股價漲了 3.5%，", None, "達到 $1,250。"]
        list(engine.speak(iter(phrases)))
        list(engine.speak("2026 年"))
        self.assertEqual(heard, ["股價漲了百分之三點五，", "達到一千兩百五十美元。", "二零二六年"])
        self.assertEqual(phrases[0], "股價漲了 3.5%，")             # the caption's text is not touched
