# yt-translate.v1

WebSocket over TLS 1.3, path `/v1`, required subprotocol `yt-translate.v1`. A request with an `Origin`
header (a web page) or without the subprotocol gets HTTP 400. The client accepts the server only if the
SHA-256 of its public key (X9.63) equals the hash built into the app; names and CAs are not used.
Text messages are JSON (≤ 16 KiB). Times are microseconds of *captured* audio since the start of the epoch.

## Authentication (relay)

| Direction | Message |
|---|---|
| S→C | `auth.required {v, name}` |
| C→S | `auth.token {device_id, token}` or `auth.pin {pin, device_name}` |
| S→C | `auth.ok {device_id, route, token?}`; `token` only once, in reply to a PIN |
| S→C | `error {code, retryable}`: `invalid_token`, `invalid_pin`, `rate_limited {retry_after_ms}`, then close |

A PIN has 8 digits, exists only in memory, lives 30 minutes and is made on request. 5 wrong PINs per address
in 5 minutes (30 per minute overall) are answered with `rate_limited`. Paired devices are not affected.

## Remote access (gateway)

The same protocol without `auth.*` from the client, at `wss://<host>/ws/translate`, with a normal certificate and
`Authorization: Bearer <device_token>`. A wrong token gets HTTP 401 before the upgrade. The server begins with `auth.ok`.

| Request | Answer |
|---|---|
| `POST /api/v1/pair {invite_code, device_label}` | `{device_token, tier, expires, minutes_left}`; 403 `invalid_invite`, 429 `rate_limited` |
| `GET /api/v1/me` | the same without the token; 401 when access has ended |

On revocation: `error {code: "revoked"｜"expired"}`, then close code 4003. `busy` has two more reasons for guests, `guest_capacity`
and `quota`; `voice.unavailable` and `session.closed` have `owner_active`, and `session.closed` has `quota`.

`theater.link {url}` works on any authenticated connection, before a session too. Answer: `theater.link {url}`, an address that signs a
browser in once within 60 s, or `theater.link {code}`: `theater_unavailable`, `theater_no_url`.

### Theater

`POST /api/v1/theater/jobs {url, source?, voice?}` → job. `POST …/jobs/{id}/sync {position, playing, since}` once a second and after a jump →
`{state, ready_until, cues, rev, video, voice_note}`; `cues` are those changed after `since`. `GET …/video`, `…/audio/{cue}.wav?speed=`,
`…/cues.json`, `…/captions.vtt`. `POST /api/v1/cast {url}` does the same for the iOS Shortcut; the page collects it with `GET /api/v1/cast`.

## Session

Every message after `session.start` carries `sid` and `epoch`. Data of an older epoch is ignored.

| Direction | Message |
|---|---|
| C→S | `session.start {v:1, epoch:1, source, target:"zh-TW", mode, voice}` |
| C→S | `session.pause {sid, epoch}`, `session.resume {sid, epoch+1, source, mode, voice}`, `session.stop {sid}` |
| S→C | `session.warming`, `session.ready {source, mode, voice, credit_frames}`, `session.paused`, `session.idle` / `session.active`, `session.closed {reason}` |
| S→C | `error {code:"busy", reason:"capacity"｜"memory", active, limit, retryable:true}` |

`source`: `en`, `ja`, … or `auto`. `mode`/`voice`: `captions`/`off`, `voice`/`taiwan_f` (default), `voice`/`taiwan_m`, `voice`/`meijia`, `voice`/`qwen`, `voice`/`kokoro`. Each is one fixed speaker; the server never substitutes another.

## Captions

- `caption.partial {segment, rev, text, replaces?:[…]}`: provisional; a higher `rev` replaces a lower one. Sent while the
  speaker is talking, and again while the final translation is being written. `replaces` names the unfinished caption
  that is being completed, so that the two are not shown together.
- `caption.final {segment, replaces:[…], text, source, target, incomplete, forced, start_us, end_us, …_ms}`.
  `replaces` names earlier finals that must be removed: a sentence cut by a pause or the 3.2 s cap is translated
  again as a whole. `incomplete` finals are shown but not spoken until completed or the continuation window expires (0.9 s idle).
- `segment.rejected {segment, code, replaces?}`: nothing to show (`no_speech`, `repeated`, `overloaded`, …).

## Voice

`tts.begin {segment, format:"pcm16le/24000/1", end_us, first_chunk_ms}`, binary frames, then
`tts.end {segment, samples}` or `tts.cancel {segment, code}`. The client reports
`playback.progress {sid, epoch, segment, played_samples}`; the server keeps at most 3 s of voice ahead of it.
`playback.dropped {epoch, segment}` tells it that a sentence would have started more than 3 s late: the server stops
producing it and frees its credit.

Lag is the time since the original of an *unstarted* sentence ended. What the client still has to play of the current
sentence is not added. Only when the measured lag exceeds 3 s is the oldest unstarted sentence given up, with
`tts.cancel {code:"stale"}`. Sentences are never given up because of their number; the 3 s credit slows production.

| Message | Meaning |
|---|---|
| `voice.suspended {reason}` | `qwen_busy`, `paging`, `memory` or `second_vm`; ends with `voice.resumed` |
| `voice.unavailable {reason}` | no voice for the rest of the epoch: `shared_load` (another viewer joined and the projected load would exceed 0.70; a single viewer is only limited by measured load), `overload` (measured load), `memory`, `voice_capacity`, `engine_in_use`, … |
| `tts.cancel {code}` | `stale`, `voice_ended` and `suspended` (not begun when the voice went away), `memory`, `empty`, `failed` |

When the voice goes away during a session, the sentence being spoken is finished first: `tts.end` comes before
`voice.unavailable`. Captions go on in the same epoch with the same numbering. The client plays what it has received
and only then gives the original sound back to the browser. `voice-ending.json` is a trace of this made by the real
worker (`UPDATE_TRACE=1`) and replayed by the client's tests.

After 5 minutes without speech the server sends `session.idle` and may unload its models 15 minutes later. When speech
returns it loads them again *before* any inference, keeps the speech that woke it, and sends
`session.active {mode, voice}`, which can differ from before if there is no longer room for the voice.

## Binary frames

24-byte big-endian header: `u8 version=1, u8 kind (1 up, 2 down), u16 flags=0, u32 epoch, u32 segment, u32 seq, u64 pts_us`.
Up: exactly 640 bytes (20 ms, 16 kHz, mono, s16le), `segment`=0. Down: 2–1920 bytes (≤ 40 ms, 24 kHz), `segment`>0.
A gap in `seq` upstream means dropped audio. `flow.ack {through_seq, credit_frames:50}`: at most 50 frames unacknowledged.

`vectors.json` is tested by both the Python and the Swift implementation.
