# LiveDub

**English** | [繁體中文](README.zh-TW.md)

**Watch foreign-language video with Traditional Chinese captions and a natural Taiwanese voice in your headphones, all computed on your own Mac.**

Speech recognition, translation and dubbing run locally on Apple Silicon with [MLX](https://github.com/ml-explore/mlx). Released under the [MIT License](LICENSE).

## Why LiveDub

- **Local models.** Translation and dubbing require no cloud AI API, API key or subscription.
- **Made for listening.** The original sound is lowered while a Taiwan-accented voice speaks the translation.
- **Works with YouTube as it is.** A YouTube account or browser cookies are usually not needed.
- **One Mac serves your devices.** Watch on that Mac, another Mac or an iPhone, and invite a friend if you like.

It translates **into** Traditional Chinese (Taiwan) from English, Japanese, Korean, Spanish, French, German, Italian, Portuguese and Russian. Chinese videos get captions only. The interface is in Traditional Chinese.

## Two modes

| | Theater Mode | Live Capture |
|---|---|---|
| Best for | Uploaded YouTube videos | Livestreams, webinars, meetings, any other sound |
| Runs in | A browser or iPhone Home Screen app (PWA) | `LiveDub.app` on macOS |
| Timing | Prepared ahead, in sync with the video | Shortly after each phrase is spoken |

### Theater Mode

Paste a YouTube link, or share it from the YouTube iOS app through a Shortcut. LiveDub reads up to 30 seconds ahead, so captions and voice **start with the original sentence**.

- LiveDub uses creator-uploaded source-language WebVTT when available and falls back to speech recognition. Video metadata helps the translator choose Taiwan terminology.
- If dubbing falls behind, new lines temporarily use the lighter 美佳 voice. LiveDub waits for a buffer and checks whether the selected voice can keep up at the current speed before switching back.
- Clear loading status, then a "ready, tap to play" button
- Adjustable caption size and playback speed (`語速`, 0.75× to 2×); the dubbing follows
- Searchable transcript, picture in picture, separate volumes for original and dubbing
- Recently watched list kept only in that browser (`localStorage`)
- No App Store, TestFlight or Apple Developer account

Livestreams are not supported here; use Live Capture.

### Live Capture

Captions float above any window, including full-screen video, and appear while the translation is still being written. By default the app listens to your browsers; choose 「整台電腦」 (whole computer) under 「進階設定」 (Advanced) for meeting apps and everything else.

The previous 2–3 sentences are given to the translator, so pronouns and terms stay consistent. On an M1 Max, the first caption text typically appeared about 0.6 s after the speaker paused (p50; p95 1.4 s). See the [measurements](docs/P0.md).

## Requirements

**Host Mac** (runs the models)

- Apple Silicon and macOS 15 or later
- 32 GB of memory or more recommended; the service itself is capped at 16 GiB. Developed and tested on an M1 Max with 64 GB
- Xcode with Swift 6, Python 3.12 and about 15 GB of free disk space
- For Theater Mode: `yt-dlp`, `ffmpeg`, and [Tailscale](https://tailscale.com) or a Cloudflare domain to give the page an HTTPS address

**Other devices**: a Mac with macOS 15 or later for `LiveDub.app`, or an iPhone with Safari for Theater Mode.

## Quick start

### 1. Set up the host Mac

Clone this repository (use the green **Code** button for its URL), then:

```bash
git clone <repository-url> livedub && cd livedub
ROOT=~/livedub-server && mkdir -p $ROOT && chmod 700 $ROOT
python3.12 -m venv $ROOT/.venv && $ROOT/.venv/bin/pip install -r requirements.txt

# Download the models and check their SHA-256 (read "Models and licenses" first)
$ROOT/.venv/bin/python -m server.assets prepare --root $ROOT/models

# Install the code, keys, ports and LaunchAgent
ditto . $ROOT/src && cp scripts/ytt $ROOT/ytt
(cd $ROOT/src && ../.venv/bin/python -m server.install --root $ROOT)

# Build and sign both apps (ad-hoc unless SIGN_IDENTITY is set)
bash $ROOT/src/scripts/build_apps.sh $ROOT all

$ROOT/ytt start && $ROOT/ytt status
```

Below, `ytt` means `$ROOT/ytt`.

### 2. Start Live Capture

1. Open `$ROOT/artifacts/LiveDub.app`. If it runs on the host itself, enter `127.0.0.1` under 「進階設定」→「連線」 (Advanced → Connection).
2. Choose the video language and press 「開始」 (Start). Allow local network access and system audio recording.
3. Run `ytt pair` on the host and enter the 8-digit code.

**Another Mac?** Copy the same `LiveDub.app` there and pair it the same way. It finds the host on your home network, then tries Tailscale. To allow a Mac over Tailscale, run `ytt allow <tailscale-ip>` on the host first. The app contains your server's key fingerprint, so it only fits your own host.

### 3. Turn on Theater Mode

```bash
brew install yt-dlp ffmpeg
ytt gateway on          # listens on 127.0.0.1 only
ytt gateway check       # "missing" should be empty
ytt tunnel tailnet      # HTTPS address for devices in your own tailnet
```

On a Mac, open a YouTube video in Safari or Chrome and press 「YouTube 劇院模式」 in `LiveDub.app`.

### 4. Add your iPhone

1. With `ytt tunnel tailnet`, install Tailscale on the iPhone and sign in to the same tailnet.
2. On the host, run `ytt invite new --owner`. The code is valid for 30 minutes.
3. In Safari, open the Theater address it prints, such as `https://<your-host>.ts.net:10000/theater`.
4. Tap Share → **Add to Home Screen**, open LiveDub from there, and enter the `LD-XXXX-XXXX` code.
5. Optional: tap 「iPhone 捷徑」 for the steps to add LiveDub to the YouTube share sheet.

## Sharing and remote access

Nothing is reachable from the internet until you open it.

| Command | Who can reach it |
|---|---|
| `ytt tunnel tailnet` | Devices in your tailnet (Tailscale Serve) |
| `ytt tunnel funnel` | The internet, without your own domain (Tailscale Funnel) |
| `ytt tunnel cloudflare <hostname>` | The internet, through your own Cloudflare domain |
| `ytt tunnel off` | Closes it again |

```bash
ytt invite new --name <guest>    # valid for 7 days, 120 minutes a day by default
ytt invite list
ytt invite revoke <code-or-id>   # disconnects at once
```

- Each code works **once, for one device**. Guests can use Theater Mode or your build of `LiveDub.app`.
- **You come first.** While you are watching, guests switch to captions only and their work runs after yours. If capacity runs out, the guest gives up their place.
- One guest can watch at a time by default. See the [remote access guide](docs/REMOTE.md) (Chinese) for limits and settings.

## Architecture

```mermaid
flowchart LR
    YT["YouTube video"] -->|"yt-dlp + ffmpeg"| VAD
    MAC["Mac audio<br/>LiveDub.app"] -->|"TLS"| RELAY["Swift server"] --> VAD
    subgraph HOST["Host Mac, Python + MLX"]
        VAD["Silero VAD"] --> ASR["Qwen3-ASR-1.7B<br/>8-bit"] --> MT["TranslateGemma 4B<br/>8-bit"] --> TTS["Qwen3-TTS or<br/>macOS voice"]
    end
    MT -->|"captions"| OUT["Mac overlay or<br/>Theater PWA"]
    TTS -->|"voice"| OUT
```

The stages overlap: recognition runs while someone is speaking, and the voice starts before the whole translation is finished.

| Path | Contents |
|---|---|
| `server/` | Speech pipeline, scheduling, invites and Theater gateway (Python, MLX, aiohttp) |
| `native/` | macOS client and server apps (Swift) |
| `web/theater/` | Theater PWA (vanilla JavaScript, no build step) |
| `config/` | Pinned model versions, Taiwan vocabulary, reference voices |
| `scripts/` | `ytt`, app builds, tunnels, tests |
| `protocol/v1/` | [Wire protocol](protocol/v1/PROTOCOL.md) |

## Optional Gemini summaries and Obsidian export

Press 「總結」 beside transcript search. Theater fills any remaining gaps, including skipped sections, before sending the title and timestamped transcript to the configured Gemini command. Only 「只就目前已完成部分總結」 opts into a partial summary. The two summaries are cached separately with the job. You can copy or download Markdown without a vault.

Set `gemini_cmd` in `<root>/config.local.json` under the server's `--root`, outside `src/`. Supply an argument array for a trusted, authenticated, text-only command that writes the summary to stdout within 180 seconds. Disable model tools and file access. Use a model with enough context for the entire video.

LiveDub sends the prompt via stdin by default. For a CLI that reads a file, use `{prompt_file}` as a separate argument, e.g. `["my-cli", "--input-file", "{prompt_file}"]`. LiveDub substitutes the path to a private UTF-8 file, leaves stdin empty and removes the file when the command finishes.

To enable 「匯入 Obsidian」, set `obsidian_dir` to a writable export directory and optionally set `obsidian_subfolder` to a relative folder. Each paired viewer can summarize and export their own jobs to this shared destination. Re-export replaces a matching LiveDub note. Exported files survive job deletion.

`LIVEDUB_GEMINI_CMD`, `LIVEDUB_OBSIDIAN_DIR` and `LIVEDUB_OBSIDIAN_SUBFOLDER` override the corresponding settings. A command can also be a quoted command string. LiveDub splits arguments without running a shell.

## Privacy and security

- **Local playback.** Audio and captions stay between the host and viewing devices unless you request a Gemini summary. Live audio and captions are not saved.
- **What uses the network:** model downloads, YouTube, optional tunnels and the optional Gemini command.
- **Theater cache.** The host saves video, metadata, dubbing, captions and progress under `run/theater/` so playback can resume after a restart. Deleting a job removes its files. Idle jobs expire after 30 minutes, with cleanup on startup if the host was offline.
- **Watch history** is stored per browser and never sent to the server.
- **Invite only.** The server keeps only SHA-256 hashes of invite codes and device tokens. Browser tokens are in `HttpOnly`, `SameSite=Strict` cookies, and failed attempts are rate limited.
- **Strict Content Security Policy:** the Theater page loads scripts only from its own origin and cannot be framed.
- **Admin functions** are never on the tunneled port.

## Everyday commands

```text
ytt status | start | stop | restart | enable | disable
ytt pair | devices | revoke <id>
ytt mt 8bit|4bit        4-bit first needs: server.assets prepare --only mt
ytt gateway on|off|check
ytt logs                no audio, captions or passwords
```

**Good to know**

- Use headphones, or the dubbing will mix with the original sound.
- The natural voices need the most computing power. If the Mac is busy, LiveDub continues with captions only and says why. 「美佳」 (Meijia, a macOS system voice) is the lightest.
- If YouTube videos stop opening, update `yt-dlp` first. YouTube may also refuse some videos or networks.
- If Theater Mode reports `youtube_signin`, you can give `yt-dlp` your YouTube cookies (optional). Put a Netscape-format `cookies.txt` at `~/.config/livedub/youtube-cookies.txt` on the host, or set `LIVEDUB_YT_COOKIES` to another file. Without a usable file, `LIVEDUB_YT_COOKIES_BROWSER` (for example `chrome`) reads them from a browser; this is off by default and macOS may ask for Keychain access. Cookies give access to your account: keep the file private (`chmod 600`). `yt-dlp` may rewrite it.
- To uninstall, run `ytt disable`, then delete `$ROOT` and `~/Library/LaunchAgents/org.livedub.server.plist`.

## Development

```bash
python -m unittest discover -s tests
node --test tests/theater_sync.test.mjs
cd native && swift test
```

Issues and pull requests are welcome.

## Models and licenses

LiveDub's code is [MIT](LICENSE). **No model weights are included**; the setup downloads pinned versions from Hugging Face, each under its own license.

| Purpose | Model | License |
|---|---|---|
| Speech recognition | Qwen3-ASR-1.7B 8-bit | Apache-2.0 |
| Translation | TranslateGemma 4B 8-bit | [Gemma Terms of Use](https://ai.google.dev/gemma/terms); accept them before downloading |
| Natural Taiwan voices | Qwen3-TTS-12Hz-1.7B Base 8-bit | Apache-2.0 |
| Other voices | Qwen3-TTS CustomVoice, Kokoro-82M | Apache-2.0 |
| Speech detection | Silero VAD | MIT |
| 美佳 (Meijia) | macOS system voice | Apple software license; not distributed here |

The natural voices' reference clips are synthetic, not recordings of real people.

Please watch only videos you have the right to use this way, and follow YouTube's Terms of Service.
