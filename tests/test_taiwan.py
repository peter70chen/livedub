import unittest

from server.taiwan import RejectedText, Taiwan

# REVIEW-OPUS.md B6: correct Taiwan text that unconditional OpenCC corrupts.
NINE = [
    "我支持你的決定。", "他通過了考試。", "請簽署這份法律文件。", "手術程序已經完成。",
    "她是我的約會對象。", "今天的比賽項目", "這是高級餐廳", "台灣的里長", "余先生",
]


class TaiwanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tw = Taiwan()

    def test_nine_sentence_regression(self):
        for i, s in enumerate(NINE, 1):
            with self.subTest(n=i, sentence=s):
                got = self.tw.to_taiwan(s)
                print(f"  B6 {i}/9  in={s}  out={got}  {'PASS' if got == s else 'FAIL'}")
                self.assertEqual(got, s)

    def test_simplified_input_keeps_protected_words(self):
        for raw, want in {
            "我支持你们的决定。": "我支持你們的決定。",
            "他们通过了考试。": "他們通過了考試。",
            "请签署这份法律文件。": "請簽署這份法律文件。",
            "软件和鼠标": "軟體和滑鼠",
            "这个视频在网络上": "這個影片在網路上",
            "听说体育馆的机会很好": "聽說體育館的機會很好",
        }.items():
            with self.subTest(raw=raw):
                self.assertEqual(self.tw.to_taiwan(raw), want)

    def test_only_the_simplified_clause_is_converted(self):
        self.assertEqual(self.tw.to_taiwan("里長支持我，这个很好。"), "里長支持我，這個很好。")

    def test_terms_do_not_cross_word_boundaries(self):
        for s in ["電視頻道很多", "出租車位", "服務器材", "簡短信件", "刺激光線", "我相信息事寧人"]:
            with self.subTest(s=s):
                self.assertEqual(self.tw.to_taiwan(s), s)
        self.assertEqual(self.tw.to_taiwan("看視頻時移動鼠標"), "看影片時移動滑鼠")

    def test_shared_characters_never_listed(self):
        self.assertFalse(self.tw.simplified_only & set("里后余干台只么云制系面松谷丑斗几了出回向志表范"))
        self.assertTrue(set("软发这们说国") <= self.tw.simplified_only)

    def test_punctuation(self):
        self.assertEqual(self.tw.to_taiwan("我想說..."), "我想說…")
        self.assertEqual(self.tw.to_taiwan("你好,今天是3.5度."), "你好，今天是3.5度。")
        self.assertEqual(self.tw.to_taiwan("他說 : 「好」!"), "他說：「好」！")
        self.assertEqual(self.tw.to_taiwan("用 iPhone 17, 很好"), "用 iPhone 17，很好")

    def test_video_and_tech_vocabulary_in_both_scripts(self):
        for pair in """
        視頻 影片 博主 創作者 UP主 創作者 點贊 按讚 點讚 按讚 信息 資訊 質量 品質
        內存 記憶體 芯片 晶片 算法 演算法 軟件 軟體 硬件 硬體 數據 數據 項目 專案
        鏈接 連結 評論區 留言區 關注 追蹤 彈幕 留言 社區 社群 反饋 回饋 優化 優化
        接口 介面 服務器 伺服器 默認 預設 激活 啟用 屏幕 螢幕 鼠標 滑鼠 激光 雷射
        人工智能 人工智慧 大模型 大型模型 調用 呼叫 交互 互動 體驗 體驗 靠譜 可靠
        給力 厲害 啥 什麼 咱們 我們
        """.strip().splitlines():
            words = pair.split()
            for raw, want in zip(words[::2], words[1::2]):
                for text in (raw, self.tw.to_simplified(raw), want):
                    with self.subTest(text=text):
                        self.assertEqual(self.tw.to_taiwan(text), want)

    def test_context_and_valid_taiwanese_homographs(self):
        for s in ("電視訊號和電視頻道", "演算法和計算法", "社區大學", "我們社區的里長",
                  "請關注地震消息", "比賽項目和檢查項目", "質量守恆和物體的質量", "電子的質量很小",
                  "數據機", "國內存款", "交互作用", "強調用心", "連接口罩", "直接口服", "軟體包括", "強調用戶", "微博主頁", "放大模型", "支持你的決定"):
            with self.subTest(text=s):
                self.assertEqual(self.tw.to_taiwan(s), s)
        for raw, want in [
            ("請按贊並關注。", "請按讚並追蹤。"),
            ("請註冊頻道，並給予高評分。", "請訂閱頻道，並按讚。"),
            ("軟件包", "套件"),
            ("请点赞关注我的频道。", "請按讚追蹤我的頻道。"),
            ("视频质量很好，评论区有链接。", "影片品質很好，留言區有連結。"),
            ("這個開源項目支援社區貼文。", "這個開源專案支援社群貼文。"),
            ("咱们为啥要优化算法？", "我們為什麼要最佳化演算法？"),
        ]:
            self.assertEqual(self.tw.to_taiwan(raw), want)

    def test_expanded_terms_in_both_scripts(self):
        for raw, want in [
            ("呼叫這個函數，再讀回來。", "呼叫這個函式，再讀回來。"),
            ("函數呼叫很慢", "函式呼叫很慢"),
            ("回調函數", "回呼函式"),
            ("貴了1萬5000日元。", "貴了1萬5000日圓。"),
            ("美元兌日元走弱", "美元兌日圓走弱"),
            ("日元貶值", "日圓貶值"),
            ("美聯儲沒有降息", "聯準會沒有降息"),
            ("聯儲局決定加息", "聯準會決定升息"),
            ("美債收益率上升", "美債殖利率上升"),
            ("股息收益率是4%", "股息殖利率是4%"),
            ("市盈率和市淨率", "本益比和股價淨值比"),
            ("納斯達克和通脹", "那斯達克和通膨"),
            ("首席執行官", "執行長"),
            ("運營成本降低了", "營運成本降低了"),
            ("讓實時影片可以運作", "讓即時影片可以運作"),
            ("每百万輸入", "每百萬輸入"),
            ("投資人對這個項目很感興趣，但不清楚它的估值。", "投資人對這個專案很感興趣，但不清楚它的估值。"),
            ("多個智能體", "多個代理"),
            ("AI 智能體系統", "AI 代理系統"),
            ("幫我寫代碼，這段代碼有錯", "幫我寫程式碼，這段程式碼有錯"),
            ("AI 編程工具", "AI 程式設計工具"),
            ("調試程式", "除錯程式"),
            ("網路帶寬和顯存", "網路頻寬和視訊記憶體"),
            ("下雨的概率", "下雨的機率"),
            ("我的博客", "我的部落格"),
            ("在線課程", "線上課程"),
            ("這個方便麵很好吃", "這個泡麵很好吃"),
            ("胰腺癌和幽門螺桿菌", "胰臟癌和幽門螺旋桿菌"),
            ("阿爾茨海默症、艾滋病", "阿茲海默症、愛滋病"),
            ("心肌梗死，貼創可貼", "心肌梗塞，貼OK繃"),
        ]:
            for text in (raw, self.tw.to_simplified(raw), want):
                with self.subTest(text=text):
                    self.assertEqual(self.tw.to_taiwan(text), want)

    def test_expanded_terms_leave_valid_taiwanese_alone(self):
        for s in (
            # 項目 as an item or event
            "這個項目", "那個項目很重要", "三個項目", "新增項目", "完成項目後打勾", "投資項目有三個", "我們的項目是游泳",
            "今年新增了三個新的項目。",
            # 質量 as physical mass
            "物體的質量是兩公斤", "所以它們的質量完全不一樣",
            # valid compounds that contain a listed string
            "大數據分析", "數據機", "這是二次函數", "試算表的函數", "股票代碼", "錯誤代碼", "國家代碼是886",
            "基金的收益率", "今日元大投信公布", "生日元素", "節日元素很多", "三日元宵活動",
            "航運營收創新高", "貨運營業額", "幸運營造公司", "其實時間不多", "其實更新很慢", "確實顯示出來", "現實時空",
            "增加息票", "附加息很低", "更加息事寧人", "明顯存在", "寬鬆政策帶寬鬆資金", "博客來買書", "賭博客",
            "正在線上課", "大概率先完成", "很方便麵包店就在旁邊", "這樣比較方便麵對客戶", "改編程度很高",
            "新編程序", "空調試運轉", "智能體質測驗", "框架和權重", "算力不足", "擔心梗在心裡", "他的智慧體現在細節", "多一點智慧體悟", "智慧體操",
            "請輸入這組優惠代碼", "填寫代碼後送出",
        ):
            with self.subTest(text=s):
                self.assertEqual(self.tw.to_taiwan(s), s)

    def test_rejects(self):
        for s, why in {"": "empty", "これは翻訳されていない": "untranslated", "不要把門留 açık。": "untranslated",
                       "撰寫軟體的 τρόπο。": "untranslated",
                       "This sentence was never translated at all.": "untranslated"}.items():
            with self.subTest(s=s), self.assertRaisesRegex(RejectedText, why):
                self.tw.to_taiwan(s)
        self.assertEqual(self.tw.to_taiwan("Netflix"), "Netflix")
        with self.assertRaisesRegex(RejectedText, "simplified_residue"):
            self.tw.validate("这")


if __name__ == "__main__":
    unittest.main()


def test_taiwan_sentences():
    from pathlib import Path

    tw = Taiwan()
    fixture = Path(__file__).parent / "fixtures/tw_sentences.tsv"
    rows = fixture.read_text(encoding="utf-8").splitlines()
    assert len(set(rows)) >= 200
    for line, row in enumerate(rows, 1):
        raw, expected = row.split("\t")
        assert tw.to_taiwan(raw) == expected, f"line {line}: {raw}"
