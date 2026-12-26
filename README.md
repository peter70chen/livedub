# LiveDub

在 Mac 上看英文、日文等影片時，即時顯示**台灣繁體中文字幕**，也可以在耳機聽**中文口譯**。
辨識、翻譯和語音合成全部在自己的 Mac 上執行：不用付費 API、不上傳聲音，也不保存錄音或字幕。

- 擷取瀏覽器（或整台電腦）的聲音，字幕浮在影片上方，全螢幕也看得到，不擋滑鼠
- 自然女聲／自然男聲（台灣口音），也可用 macOS 內建的「美佳」
- **YouTube 劇院模式**：先翻譯好再播放，字幕和口譯與原句同時開始。Mac 和 iPhone 都用瀏覽器，不必安裝 iOS App
- 用邀請碼讓朋友從外網連線，可隨時停用（[說明](docs/REMOTE.md)）
- 出現在 Dock 和選單列，全域快速鍵開始／暫停

## 架構

| 元件 | 說明 |
|---|---|
| 用戶端 `LiveDub.app` | 擷取聲音、顯示字幕、播放口譯。macOS 15 以上 |
| 伺服器 `YTTranslateServer.app` | Swift，負責加密連線、配對和 Bonjour，由 launchd 在登入後啟動 |
| 推論程序 `server/` | Python + MLX：語音偵測 → 辨識 → 翻譯 → 語音合成 |

```
單機：LiveDub.app ──127.0.0.1──▶ 伺服器（同一台 Apple Silicon Mac）
雙機：LiveDub.app（看影片的 Mac）──家中網路（Bonjour）或 Tailscale──▶ 伺服器（另一台 Mac）
```

兩種架構用同一組程式。單機時在用戶端的「進階設定 → 連線」填 `127.0.0.1`。
連線走 TLS，用戶端會核對伺服器公鑰，每台裝置要先用 8 位數配對碼配對一次。

### 為什麼反應快

四個階段重疊進行，不等前一段全部做完：

1. **辨識**：說話時就持續辨識。停頓約 0.06 秒便先開始辨識整句，確定說完時多半已有結果。
2. **翻譯**：逐字輸出，字幕跟著更新。提示詞中已知的部分（指示和前文）趁對方說話時先讀進 KV cache。
3. **語音**：第一個可以念的片語一出來就開始合成，其餘邊翻邊念。後面的片語接續同一段聲音，音色和語氣不會重來。
   不會切在數字、用語或括號中間，沒說完的句子也不會先念。
4. **播放**：用戶端收到 0.1 秒的聲音就開始播（經 Tailscale 時 0.16 秒）。來不及時會自動多留一點緩衝。

翻譯時會附上前 2–3 句原文和譯文，讓代名詞、主詞和用語前後一致。換語言或安靜超過 30 秒就重新開始。
前文只留在記憶體，不寫入檔案。

**需求**：伺服器要 Apple Silicon，建議 32 GB 以上記憶體。服務本身最多使用 16 GiB。在 M1 Max 64 GB 上開發和測試。
建置需要 Xcode（Swift 6）、Python 3.12 和約 15 GB 磁碟空間。

## 安裝

在伺服器 Mac 執行：

```bash
git clone https://github.com/peter70chen/livedub.git && cd livedub
ROOT=~/livedub-server && mkdir -p $ROOT && chmod 700 $ROOT
python3.12 -m venv $ROOT/.venv && $ROOT/.venv/bin/pip install -r requirements.txt

# 1. 下載模型並核對 SHA-256（下載前請先閱讀下方的模型授權）
$ROOT/.venv/bin/python -m server.assets prepare --root $ROOT/models

# 2. 程式碼、金鑰、連接埠與 LaunchAgent。會自動偵測家中網段和 Tailscale 位址，也可用 --lan、--tailscale-host 指定
ditto . $ROOT/src && cp scripts/ytt $ROOT/ytt
(cd $ROOT/src && ../.venv/bin/python -m server.install --root $ROOT)

# 3. 建置並簽章。沒有設定 SIGN_IDENTITY 時使用 ad-hoc（-）
bash $ROOT/src/scripts/build_apps.sh $ROOT all

$ROOT/ytt start && $ROOT/ytt status
```

用戶端會建在 `$ROOT/artifacts/LiveDub.app`，內含這台伺服器的公鑰指紋，複製到要看影片的 Mac 即可。
其他人的伺服器要用自己建置的用戶端。

有 Apple 開發者憑證時，建議用它簽章，更新後就不必重新授權：
`SIGN_IDENTITY="Apple Development: …" bash scripts/build_apps.sh $ROOT all`。
透過 SSH 建置時，在前面加上 `scripts/in_gui_session.sh 200 /bin/bash`，才能使用登入中的鑰匙圈。

## 使用

1. 打開 `LiveDub.app`，選影片語言，按「開始」。依序允許「區域網路」和「系統音訊錄製」。
2. 出現「需要配對」時，在伺服器的選單列按「譯」→「新增裝置（顯示配對碼）」，或執行 `ytt pair`，再輸入 8 位數字。
3. 要移動字幕時按「調整字幕位置」，直接拖曳字幕或旁邊的控制列，再按「完成」。

關掉視窗後 App 仍在執行，點 Dock 圖示就能叫回設定。聽口譯請戴耳機。
最多 3 台同時看字幕。自然人聲限 1 台，美佳最多 2 台。同時聽口譯時要選同一種聲音。
如果已有另一台正在看影片，自然人聲可能因運算量不足而無法啟動，這時請改選美佳。
原句結束超過 3 秒仍沒開始念的翻譯會略過，記憶體不足或系統忙碌時只留字幕，並顯示原因。

## 管理

```
ytt status                     狀態、使用中的模型、記憶體
ytt start|stop|restart|enable|disable
ytt pair / devices / revoke <id>
ytt mt 8bit|4bit               翻譯模型（4-bit 要先用 assets prepare --only mt 下載）
ytt allow <ip>                 允許一台 Tailscale 裝置連線
ytt gateway on|off|check       朋友和劇院模式用的本機服務，預設關閉
ytt invite new|list|revoke     邀請碼
ytt tunnel tailnet|cloudflare|funnel|off
ytt logs                       記錄（沒有聲音、字幕或密碼）
```

移除：`ytt disable`，再刪除 `$ROOT` 和 `~/Library/LaunchAgents/org.livedub.server.plist`。

## 模型與授權

**本 repo 不含任何模型權重。** `server/assets.py` 依 `config/models.json` 的固定版本，由使用者自行從 Hugging Face 下載。

| 用途 | 模型 | 授權 |
|---|---|---|
| 語音辨識 | Qwen3-ASR-1.7B 8-bit | Apache-2.0 |
| 翻譯 | TranslateGemma 4B 8-bit | [Gemma Terms of Use](https://ai.google.dev/gemma/terms)，下載和使用前須自行同意 |
| 自然人聲 | Qwen3-TTS-12Hz-1.7B Base 8-bit | Apache-2.0 |
| 其他聲音（Vivian／輕量女聲） | Qwen3-TTS CustomVoice／Kokoro-82M | Apache-2.0 |
| 語音偵測 | Silero VAD | MIT |
| 美佳 | macOS 系統語音 | Apple 軟體授權條款。只呼叫系統 API，不含也不散布語音檔 |

自然人聲的參考音（`config/voices`）是用 Qwen3-TTS VoiceDesign 依文字描述合成的，不是任何真人的錄音。

## 開發

```
python -m unittest discover -s tests         協定、斷句、排程、記憶體保護、台灣用語
node --test tests/theater_sync.test.mjs      劇院模式的時間對齊
cd native && swift test                      伺服器與用戶端
scripts/e2e.sh $ROOT /tmp/e2e                對執行中的伺服器做完整測試，需要已配對的測試裝置
```

送進自然人聲的文字一定要先轉成簡體，直接給繁體字時模型可能念成粵語。畫面上的字幕不受影響。
協定見 [`protocol/v1/PROTOCOL.md`](protocol/v1/PROTOCOL.md)，實測見 [`docs/P0.md`](docs/P0.md)。
