# 外網連線、邀請碼與劇院模式

預設全部關閉。沒有執行下面的指令時，伺服器和以前一樣只接受家中網路和 Tailscale 的已配對裝置。

## 1. 開啟

```bash
brew install yt-dlp ffmpeg                      # 劇院模式需要。yt-dlp 請保持更新，YouTube 常改版
$ROOT/.venv/bin/pip install -r requirements.txt
$ROOT/ytt gateway on                            # 只在 127.0.0.1 開一個埠，還沒有對外
$ROOT/ytt gateway check                         # missing 應該是空的
```

## 2. 選一種連線方式

| 指令 | 誰連得到 | 適合 |
|---|---|---|
| `ytt tunnel tailnet` | 只有自己 tailnet 內的裝置 | 只有自己的 iPhone 和 Mac |
| `ytt tunnel cloudflare dub.example.com` | 網際網路 | 給朋友用。需要在 Cloudflare 有自己的網域 |
| `ytt tunnel funnel` | 網際網路 | 給朋友用，不需要網域。頻寬有限制，延遲較高 |
| `ytt tunnel off` | 關閉 | |

一次只會開一種：切換或關閉時，會先關掉這個指令之前開啟的通道，包括 Funnel。
Tailscale 使用 8443 埠，已被其他服務占用時改用 10000。其他服務的設定不會變更。
對外的兩種會先說明並要求確認。通道只指向這一個埠，沒有路由到家中網路的其他裝置。
設定完成後重新建置用戶端（`build_apps.sh $ROOT client`），邀請碼就不必再附上網址。

Cloudflare 免費方案的條款限制用它傳送大量影片。朋友要常看劇院模式時，請改用 Funnel 或自己的主機；即時側錄只傳聲音和文字，沒有這個問題。

## 3. 邀請朋友

```
ytt invite new --name 小明 [--days 7] [--minutes 120]     產生 LD-XXXX-XXXX@網址
ytt invite new --owner                                    自己的 iPhone 或瀏覽器，30 分鐘內輸入，之後不會到期
ytt invite list
ytt invite revoke <邀請碼或 id>                            立刻中斷連線
```

選單列「譯」也有同樣的功能。桌面小工具可用 `scripts/pairing-helper.applescript` 建置。

朋友複製邀請碼後打開 `LiveDub.app`，會看到「偵測到邀請碼」，按「一鍵連線」即可。macOS 可能會先詢問是否允許讀取剪貼簿。
每組邀請碼只能給一台裝置使用一次。

`run/service.json` 可調整：`max_guest_streams`（預設 1）、`theater_max_height`（預設 1080）。修改後執行 `ytt restart`。

- **屋主優先**：屋主觀看時，朋友會改為只有字幕，運算也排在屋主後面。名額不足時由朋友讓出。
- **閒置**：朋友 180 秒沒有語音，或劇院模式暫停 180 秒，就讓出名額。
- **每日分鐘數**：只計算偵測到說話的時間。

## 4. 劇院模式

- Mac：在瀏覽器打開 YouTube 影片，再按 `LiveDub.app` 的「YouTube 劇院模式（0 秒預讀）」。
- iPhone：打開 `https://網址/theater`，「加入主畫面」，從主畫面打開後輸入邀請碼。畫面上的「iPhone 捷徑」說明如何從 YouTube App 一鍵分享。
- 分享捷徑不會打開任何畫面：影片在背景開始準備，加入主畫面的 LiveDub 收到通知「LiveDub 已開始準備，點此前往」（iOS 16.4 以上，需在該處按「開啟通知」）。
  推播經由瀏覽器廠商的推播服務傳送，內容加密，只含影片代碼。金鑰在 `run/vapid.json`，訂閱在 `run/push.json`。
- 產生捷徑：`python3 scripts/make-ios-shortcut.py -o /tmp/u.shortcut`，再 `shortcuts sign --mode anyone -i /tmp/u.shortcut -o run/livedub.shortcut`。

伺服器從播放位置往前預讀 30 秒，所以字幕和口譯會和原句同時開始。跳到別處時從該處重新預讀。
只支援已上傳的影片。直播請用 Mac 的即時側錄。主機在 `run/theater` 暫存影片、影片資訊、配音和字幕。`cues.json` 保存翻譯進度，服務重啟後可沿用原本的工作。刪除工作或閒置 30 分鐘後會清除暫存，啟動時也會清理過期檔案。

請只用於自己有權觀看的影片，並遵守 YouTube 的服務條款。

## 安全設計

- 伺服器只保存邀請碼和裝置金鑰的 SHA-256。瀏覽器的金鑰放在 `HttpOnly`、`SameSite=Strict` 的 cookie。
- 輸入錯誤：同一來源每分鐘 5 次，累計 10 次停用一小時，全部來源每分鐘 30 次。
- 管理功能不在對外的埠上，而是在只有本人能開啟的 `run/gateway.sock`。經過通道的連線來源也是 `127.0.0.1`，所以不能以位址判斷是不是屋主。
- WebSocket 在升級前就檢查金鑰。停用邀請碼時以代碼 `4003` 關閉。
- 捷徑金鑰只能送出影片。
- 推播訂閱只接受瀏覽器廠商的推播服務位址，不跟隨轉址；停用邀請碼時一併刪除。
- 用戶端傳來的 YouTube 網址只取 11 個字元的影片代碼，不會直接交給任何程式。
