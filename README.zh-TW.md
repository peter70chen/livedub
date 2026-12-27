# LiveDub

[English](README.md) | **繁體中文**

**看外語影片時，即時顯示台灣繁體中文字幕，並在耳機裡播放自然的中文口譯，全部由自己的 Mac 運算。**

語音辨識、翻譯和配音都透過 [MLX](https://github.com/ml-explore/mlx) 在 Apple Silicon 上執行。採用 [MIT 授權](LICENSE)。

## 為什麼用 LiveDub

- **本機翻譯與配音**不需要雲端 AI API、API 金鑰或訂閱。
- **適合用聽的**：台灣口音的人聲念出譯文時，會自動壓低原音。
- **直接看 YouTube**：通常不需要 YouTube 帳號，也不需要瀏覽器 cookie。
- **一台 Mac 供多台裝置使用**：可以在同一台 Mac、另一台 Mac 或 iPhone 上看，也能邀請朋友。

支援將英文、日文、韓文、西班牙文、法文、德文、義大利文、葡萄牙文和俄文翻譯成台灣繁體中文。中文影片只顯示字幕。

## 兩種模式

| | 劇院模式 | 即時側錄 |
|---|---|---|
| 適合 | 已上傳的 YouTube 影片 | 直播、線上講座、會議和其他聲音 |
| 使用方式 | 瀏覽器，或加入 iPhone 主畫面（PWA） | macOS 的 `LiveDub.app` |
| 時間 | 預先準備，與影片同步 | 說完一小段後很快出現 |

### 劇院模式

貼上 YouTube 網址，或在 YouTube iOS App 透過「捷徑」分享。LiveDub 最多預讀 30 秒，讓字幕和口譯**與原句同時開始**。

- 優先使用創作者提供的原語言 WebVTT 字幕。沒有合適的字幕時，自動改用語音辨識。翻譯時會參考影片資訊，選用台灣常用的專業詞彙。
- 如果口譯持續跟不上，新句子會暫時改用較省資源的美佳。等預讀量恢復、原本的聲音也能跟上目前的播放速度後，才會自動切回。
- 清楚顯示準備進度，完成後出現「準備好了，點此開始播放」
- 可調整字幕大小和語速（0.75 到 2 倍），口譯會跟著變速
- 可搜尋逐字稿、使用子母畫面，並分別調整原音和口譯音量
- 「最近看過」只存在該瀏覽器的 `localStorage`
- 不需要 App Store、TestFlight 或 Apple 開發者帳號

劇院模式不支援直播，直播請用即時側錄。

### 即時側錄

字幕浮在所有視窗上方，全螢幕也看得到，並隨著翻譯逐步顯示。預設擷取瀏覽器的聲音；要用在會議軟體或其他 App 時，請在「進階設定」選「整台電腦」。

翻譯時會參考前 2–3 句，讓代名詞和用語前後一致。在 M1 Max 上，講者停頓後約 0.6 秒會出現第一段字幕（p50；p95 為 1.4 秒）。詳見[實測紀錄](docs/P0.md)（英文）。

## 需求

**主機 Mac**（執行模型）

- Apple Silicon，macOS 15 以上
- 建議 32 GB 以上記憶體，服務本身最多使用 16 GiB。在 M1 Max 64 GB 上開發和測試
- Xcode（Swift 6）、Python 3.12 和約 15 GB 可用磁碟空間
- 劇院模式另需 `yt-dlp`、`ffmpeg`，以及 [Tailscale](https://tailscale.com) 或 Cloudflare 網域，用來提供 HTTPS 網址

**其他裝置**：使用 `LiveDub.app` 需要 macOS 15 以上的 Mac；iPhone 用 Safari 開啟劇院模式即可。

## 快速開始

### 1. 設定主機 Mac

按 GitHub 頁面的綠色 **Code** 按鈕取得本 repo 的網址，然後執行：

```bash
git clone <repository-url> livedub && cd livedub
ROOT=~/livedub-server && mkdir -p $ROOT && chmod 700 $ROOT
python3.12 -m venv $ROOT/.venv && $ROOT/.venv/bin/pip install -r requirements.txt

# 下載模型並核對 SHA-256（請先閱讀下方的「模型與授權」）
$ROOT/.venv/bin/python -m server.assets prepare --root $ROOT/models

# 安裝程式碼、金鑰、連接埠設定和 LaunchAgent
ditto . $ROOT/src && cp scripts/ytt $ROOT/ytt
(cd $ROOT/src && ../.venv/bin/python -m server.install --root $ROOT)

# 建置並簽署兩個 App（沒有設定 SIGN_IDENTITY 時使用 ad-hoc 簽章）
bash $ROOT/src/scripts/build_apps.sh $ROOT all

$ROOT/ytt start && $ROOT/ytt status
```

以下的 `ytt` 都是指 `$ROOT/ytt`。

### 2. 開始即時側錄

1. 打開 `$ROOT/artifacts/LiveDub.app`。如果就在主機上使用，請在「進階設定」→「連線」填入 `127.0.0.1`。
2. 選擇影片語言，按「開始」，並允許「區域網路」和「系統音訊錄製」。
3. 在主機執行 `ytt pair`，再輸入 8 位數配對碼。

**要在另一台 Mac 上看？** 把同一個 `LiveDub.app` 複製過去，用相同方式配對。它會先在家中網路尋找主機，找不到再改用 Tailscale。要透過 Tailscale 連線時，請先在主機執行 `ytt allow <tailscale-ip>`。App 內含這台伺服器的金鑰指紋，因此只能搭配自己的主機使用。

### 3. 開啟劇院模式

```bash
brew install yt-dlp ffmpeg
ytt gateway on          # 只在 127.0.0.1 上接受連線
ytt gateway check       # missing 應該是空的
ytt tunnel tailnet      # 提供 HTTPS 網址給自己 tailnet 內的裝置
```

在 Mac 上，用 Safari 或 Chrome 打開 YouTube 影片，再按 `LiveDub.app` 的「YouTube 劇院模式」。

### 4. 加入 iPhone

1. 使用 `ytt tunnel tailnet` 時，先在 iPhone 安裝 Tailscale，並登入同一個 tailnet。
2. 在主機執行 `ytt invite new --owner`。邀請碼 30 分鐘內有效。
3. 用 Safari 打開指令顯示的劇院網址，例如 `https://<your-host>.ts.net:10000/theater`。
4. 按「分享」→「**加入主畫面**」，再從主畫面打開 LiveDub，輸入 `LD-XXXX-XXXX` 邀請碼。
5. 想從 YouTube App 直接分享影片時，按「iPhone 捷徑」，依說明設定。

## 分享與外網連線

在你主動開啟之前，網際網路上的裝置都連不進來。

| 指令 | 誰連得到 |
|---|---|
| `ytt tunnel tailnet` | 自己 tailnet 內的裝置（Tailscale Serve） |
| `ytt tunnel funnel` | 網際網路，不需要自己的網域（Tailscale Funnel） |
| `ytt tunnel cloudflare <hostname>` | 網際網路，使用自己的 Cloudflare 網域 |
| `ytt tunnel off` | 關閉 |

```bash
ytt invite new --name <guest>    # 預設 7 天內有效，每天 120 分鐘
ytt invite list
ytt invite revoke <code-or-id>   # 立刻中斷連線
```

- 每組邀請碼只能**在一台裝置上使用一次**。朋友可以用劇院模式，或你建置的 `LiveDub.app`。
- **屋主優先**：你在看影片時，朋友會改為只有字幕，運算也排在你後面。名額不足時由朋友讓出。
- 預設一次只能有一位朋友觀看。限制和設定請見[外網連線說明](docs/REMOTE.md)。

## 架構

```mermaid
flowchart LR
    YT["YouTube 影片"] -->|"yt-dlp + ffmpeg"| VAD
    MAC["Mac 的聲音<br/>LiveDub.app"] -->|"TLS"| RELAY["Swift 伺服器"] --> VAD
    subgraph HOST["主機 Mac，Python + MLX"]
        VAD["Silero VAD"] --> ASR["Qwen3-ASR-1.7B<br/>8-bit"] --> MT["TranslateGemma 4B<br/>8-bit"] --> TTS["Qwen3-TTS 或<br/>macOS 語音"]
    end
    MT -->|"字幕"| OUT["Mac 浮動字幕或<br/>劇院模式 PWA"]
    TTS -->|"口譯"| OUT
```

各階段會重疊進行：對方還在說話時就開始辨識，整句翻譯完成前就開始配音。

| 路徑 | 內容 |
|---|---|
| `server/` | 語音處理、排程、邀請碼和劇院模式服務（Python、MLX、aiohttp） |
| `native/` | macOS 用戶端和伺服器 App（Swift） |
| `web/theater/` | 劇院模式 PWA（原生 JavaScript，不需建置） |
| `config/` | 固定的模型版本、台灣用語、參考音 |
| `scripts/` | `ytt`、App 建置、通道和測試 |
| `protocol/v1/` | [通訊協定](protocol/v1/PROTOCOL.md) |

## 選用 Gemini 總結與 Obsidian 匯出

按逐字稿搜尋欄旁的「總結」，劇院模式會先補齊整部影片的字幕，包括跳過的段落，再將標題和附時間戳記的完整逐字稿交給 Gemini。只有按「只就目前已完成部分總結」才會使用部分內容。兩種總結分開暫存在工作目錄。未設定 Obsidian 也能複製或下載 Markdown。

在伺服器 `--root` 指定的目錄建立 `config.local.json`，放在 `src/` 外。將 `gemini_cmd` 設為已登入且可信任的純文字指令及參數陣列。指令須在 180 秒內將總結寫到標準輸出。請停用模型的工具和檔案存取權限，選用能容納整份逐字稿的模型。

LiveDub 預設透過標準輸入傳送提示。若指令從檔案讀取提示，請將 `{prompt_file}` 放在獨立的參數中，例如 `["my-cli", "--input-file", "{prompt_file}"]`。LiveDub 會將該參數替換成只有目前使用者可讀寫的 UTF-8 暫存檔路徑，保持標準輸入為空，並在指令結束後刪除檔案。

若要「匯入 Obsidian」，請將 `obsidian_dir` 設為可寫入的匯出目錄，可另以 `obsidian_subfolder` 指定相對子目錄。每位已配對的觀眾都能總結自己的影片並匯入這個共用目錄。再次匯入會更新相符的 LiveDub 筆記。刪除工作會保留已匯出的檔案。

環境變數 `LIVEDUB_GEMINI_CMD`、`LIVEDUB_OBSIDIAN_DIR`、`LIVEDUB_OBSIDIAN_SUBFOLDER` 優先於檔案設定。指令也可以用字串指定，含空格的參數請加引號。LiveDub 會拆開參數，不會透過 shell 執行。

## 隱私與安全

- **本機播放**時，聲音和字幕只在主機與觀看裝置之間傳送。選用 Gemini 總結時，會將影片標題及逐字稿交給指定的指令。即時側錄的聲音和字幕不會存檔。
- **會用到網路的部分**：下載模型、YouTube 本身，以及選用的通道與 Gemini 指令。
- **劇院模式暫存檔**存放在主機的 `run/theater/`，包含影片、影片資訊、配音、字幕與進度，方便重啟後接續播放。刪除工作或閒置 30 分鐘後會清除。若主機已離線，則在下次啟動時清除過期檔案。
- **觀看紀錄**：分別存在各個瀏覽器，不會傳給伺服器。
- **僅限受邀裝置**：伺服器只保存邀請碼和裝置金鑰的 SHA-256。瀏覽器金鑰放在 `HttpOnly`、`SameSite=Strict` 的 cookie，輸入錯誤也有次數限制。
- **嚴格的內容安全政策（CSP）**：劇院頁面只載入同源的程式，也不能嵌入其他網頁。
- **管理功能**不會出現在通道所連的連接埠上。

## 常用指令

```text
ytt status | start | stop | restart | enable | disable
ytt pair | devices | revoke <id>
ytt mt 8bit|4bit        使用 4-bit 前要先執行 server.assets prepare --only mt
ytt gateway on|off|check
ytt logs                不含聲音、字幕或密碼
```

**使用提醒**

- 聽口譯時請戴耳機，以免口譯和原音混在一起。
- 自然人聲需要最多運算資源。Mac 忙碌時會改為只有字幕，並顯示原因。「美佳」（macOS 系統語音）最省資源。
- YouTube 影片突然打不開時，請先更新 `yt-dlp`。YouTube 也可能拒絕部分影片或網路的連線。
- 劇院模式出現 `youtube_signin` 時，可以把 YouTube cookie 提供給 `yt-dlp`（選用）。請將 Netscape 格式的 `cookies.txt` 放在主機的 `~/.config/livedub/youtube-cookies.txt`，或用 `LIVEDUB_YT_COOKIES` 指定其他檔案。沒有可用的檔案時，可設定 `LIVEDUB_YT_COOKIES_BROWSER`（例如 `chrome`）直接讀取瀏覽器的 cookie；此功能預設關閉，macOS 可能會要求存取鑰匙圈。cookie 等同帳號的登入憑證，請妥善保管（`chmod 600`）。`yt-dlp` 可能會改寫這個檔案。
- 移除時先執行 `ytt disable`，再刪除 `$ROOT` 和 `~/Library/LaunchAgents/org.livedub.server.plist`。

## 開發

```bash
python -m unittest discover -s tests
node --test tests/theater_sync.test.mjs
cd native && swift test
```

歡迎提出 issue 和 pull request。

## 模型與授權

LiveDub 的程式碼採用 [MIT 授權](LICENSE)。**本 repo 不含任何模型權重**，安裝時會從 Hugging Face 下載固定版本，各自適用原本的授權。

| 用途 | 模型 | 授權 |
|---|---|---|
| 語音辨識 | Qwen3-ASR-1.7B 8-bit | Apache-2.0 |
| 翻譯 | TranslateGemma 4B 8-bit | [Gemma Terms of Use](https://ai.google.dev/gemma/terms)，下載前須自行同意 |
| 自然人聲（台灣口音） | Qwen3-TTS-12Hz-1.7B Base 8-bit | Apache-2.0 |
| 其他聲音 | Qwen3-TTS CustomVoice、Kokoro-82M | Apache-2.0 |
| 語音偵測 | Silero VAD | MIT |
| 美佳 | macOS 系統語音 | Apple 軟體授權條款，本 repo 不散布 |

自然人聲的參考音是合成的，不是真人錄音。

請只用於自己有權觀看的影片，並遵守 YouTube 的服務條款。
