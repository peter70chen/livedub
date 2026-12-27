import { RECENT, Reporter, Keeper, recoverable, version, captionAt, clock, forget, indexAt, merge, place, preparing, recall, remember, toLoad, pipOffered } from "./sync.js?v=20261227d";

const $ = id => document.getElementById(id);
const video = $("video"), body = document.body;
const DUCKED = 0.18;
const SOUND_LIMIT = 15000, OPEN_LIMIT = 30000, REVIVALS = 3, SERVER_AWAY = 30;      // ms, ms, times in a row, attempts

const MESSAGES = {
  invalid_invite: "邀請碼不正確、已使用過或已過期，請向屋主索取新的", invalid_ticket: "登入連結已過期，請重新從 LiveDub App 開啟",
  rate_limited: "嘗試太多次，請稍後再試", unauthorized: "這台裝置的使用權已結束，請輸入新的邀請碼",
  not_youtube: "這不是 YouTube 影片網址", live_not_supported: "這是直播。劇院模式只支援已上傳的影片，直播請在 Mac 用「即時側錄」",
  missing_yt_dlp: "伺服器還沒有安裝 yt-dlp。請在伺服器執行 brew install yt-dlp", missing_ffmpeg: "伺服器還沒有安裝 ffmpeg。請在伺服器執行 brew install ffmpeg",
  youtube_signin: "YouTube 要求登入驗證，伺服器目前抓不到這部影片", youtube_unavailable: "這部影片無法觀看或是私人影片",
  youtube_failed: "無法解析這部影片。伺服器的 yt-dlp 可能需要更新", youtube_timeout: "YouTube 沒有回應，請再試一次",
  video_unavailable: "無法取得影片畫面", audio_unavailable: "無法讀取影片的聲音", audio_interrupted: "影片連線一直中斷，請稍後再試",
  open_timeout: "伺服器沒有回應，請再試一次", stalled: "翻譯中斷且無法自動恢復，請再開一次", server_busy: "翻譯主機記憶體不足，請稍後再試", failed_gone: "翻譯主機已重新啟動，請再開一次",
  quota: "今天的使用時間已用完，明天會自動恢復", guest_capacity: "翻譯主機目前滿載，請稍後再試",
};
const NOTES = {
  catching_up: "配音跟不上播放速度，暫用美佳，可選聲音固定",
  owner_active: "屋主使用中，暫時只有字幕", live_session: "即時側錄使用其他聲音，結束後恢復所選配音", same_language: "中文影片，只顯示字幕",
  memory: "伺服器記憶體吃緊，暫時只有字幕", paging: "伺服器記憶體吃緊，暫時只有字幕", qwen_busy: "伺服器正在執行其他 AI 工作，暫時只有字幕",
  second_vm: "伺服器記憶體不足，只提供字幕",
};
const say = code => MESSAGES[code] || `發生錯誤（${code}）`;

const saved = JSON.parse(localStorage.getItem("prefs") || "{}");
const prefs = { original: 0.8, dub: 1, voiceOn: true, duck: true, size: 1, white: false, originalText: true, source: "auto", voice: "taiwan_f", ...saved };
const keep = change => { Object.assign(prefs, change); localStorage.setItem("prefs", JSON.stringify(prefs)); };

let pinnedVoice = null, pendingVoice = null;              // retry a manual choice until the server acknowledges it
let job = null, info = null, cues = [], rev = 0, begun = false, shown = null, following = true;
let wanted = false;                    // what the viewer wants: to watch, or not. Only a tap, a key or the system's own buttons change it

async function api(path, data, method = data ? "POST" : "GET", signal = undefined) {
  const r = await fetch("/api/v1/" + path, {
    signal, method, headers: data ? { "Content-Type": "application/json" } : {}, body: data && JSON.stringify(data), credentials: "same-origin",
  });
  const reply = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(reply.error || "http_" + r.status), { status: r.status });
  return reply;
}

// -- what went wrong on this device: a few numbers and states, never what is being watched ----------------------------
const BUILD = version(import.meta.url);
const TOLD_MOST = 20;                  // in a minute
let told = [];
function tell(event, more = {}) {
  const now = Date.now();
  told = told.filter(t => now - t < 60000);
  if (told.length >= TOLD_MOST) return;
  told.push(now);
  const t = where(), ready = info?.ready_until ?? 0, round = x => Math.round(x * 100) / 100;
  fetch("/api/v1/theater/telemetry", {
    method: "POST", keepalive: true, credentials: "same-origin", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      build: BUILD, job: job || "", event, vis: document.visibilityState, t: round(t), paused: video.paused, readyState: video.readyState,
      audioState: ctx?.state || "none", readyUntil: round(ready), lead: round(ready - t), keeper: keeper.state || "idle",
      heldMs: heldAt ? now - heldAt : 0, wantedPlaying: wanted, reloadCount: keeper.reloads, ...more,
    }),
  }).catch(() => {});
}
const faults = new Map();              // the same mistake twelve times a second is told once a minute
function fault(place, e) {
  const err = `${place}:${/^[A-Za-z]{1,32}$/.test(e?.name) ? e.name : "Error"}`;       // its text might hold an address
  if (Date.now() - (faults.get(err) ?? -1e9) < 60000) return;
  faults.set(err, Date.now());
  try { tell("js_error", { err }); } catch { /* the page has not even begun */ }
}
/** One part that fails must not take the others with it. */
function guarded(place, work) {
  try { work(); } catch (e) { fault(place, e); }
}
addEventListener("error", e => { if (e.error) fault("window", e.error); });
addEventListener("unhandledrejection", e => fault("promise", e.reason));

function screen(name) {
  body.dataset.screen = name;
  $("new").hidden = name !== "player";
  if (name === "open") recent();
}

// -- watched on this device. It stays in this browser: the server is never told and nobody else sees it ------------
const RECENT_KEY = "livedub.recent.v1";
let noted = "";                        // job and title that are in the list already

function stored() {
  try { return recall(localStorage.getItem(RECENT_KEY)); } catch { return []; }          // private browsing
}

function store(list) {
  try { localStorage.setItem(RECENT_KEY, JSON.stringify(list)); } catch { /* full, or not allowed */ }
}

function note() {                      // only what YouTube has answered for, so that a wrong address is not kept
  const key = `${job} ${info.title}`;
  if (info.state === "resolving" || key === noted) return;
  noted = key;
  store(remember(stored(), info.video_id, info.title, Date.now()));
}

function recent(list = stored()) {
  $("recent").hidden = !list.length;
  $("recent-full").hidden = list.length < RECENT;
  $("recent-list").replaceChildren(...list.map(v => {
    const li = document.createElement("li"), again = element("button", "", "again"), drop = element("button", "×", "forget");
    again.type = drop.type = "button";
    again.append(element("span", v.title || v.url));
    again.addEventListener("click", () => { $("url").value = v.url; openVideo(v.url); });
    drop.setAttribute("aria-label", `移除 ${v.title || v.url}`);
    drop.addEventListener("click", () => { const rest = forget(stored(), v.id); store(rest); recent(rest); });
    li.append(again, drop);
    return li;
  }));
}

function signedOut(error) {
  leave();
  shortcutKey = "";
  $("pair-error").textContent = error ? say(error) : "";
  screen("pair");
}

// -- sound: the original goes through a gain node, because iOS ignores video.volume --------------------------------
let ctx = null, original = null, dub = null;
const sounds = new Map();              // cue id + speed -> AudioBuffer, or a promise of one
let playing = [];                      // {id, source, from, to} in the time of ctx

function unlock() {                    // inside the tap, before anything is awaited
  if (navigator.audioSession) navigator.audioSession.type = "playback";      // also with the silent switch on
  if (!ctx) {
    ctx = new (window.AudioContext || window.webkitAudioContext)();
    original = ctx.createGain();
    dub = ctx.createGain();
    ctx.createMediaElementSource(video).connect(original);
    original.connect(ctx.destination);
    dub.connect(ctx.destination);
    ctx.addEventListener("statechange", soundChanged);
    levels();
  }
  resumeSound();
}

// A call, the lock screen or another app takes the sound away: iOS says "interrupted", others "suspended". The picture may
// go on without it, silently, since the original goes through here as well.
let soundLost = 0, soundAsked = 0;     // since when; when it was last asked to come back
let soundTold = false, soundHint = false, soundTap = 0;          // logged; the viewer is asked for a tap; when that came
const silenced = () => ctx?.state === "suspended" || ctx?.state === "interrupted";
function resumeSound() {
  if (!silenced()) return;
  soundAsked = Date.now();
  try { ctx.resume()?.catch(() => {}); } catch { /* the next tap */ }
}
function soundBroke() {
  soundLost ||= Date.now();
  if (soundTold) return;
  soundTold = true;
  tell("audio_interrupted");
}
function soundChanged() {
  if (silenced()) return moving() && !video.paused ? soundBroke() : undefined;
  if (soundLost) { hush(); done.clear(); }       // its clock stood still: what was due then is late now
  [soundLost, soundTold] = [0, false];
}
/** Is a tap needed for the sound? Seen from the clock, because the event may have come while nothing was playing. */
function noSound(now) {
  if (!silenced() || !moving() || video.paused) { soundLost = 0; return false; }
  soundLost ||= now;
  if (now - soundAsked > 2000) resumeSound();
  if (now - soundLost < 1500) return false;
  soundBroke();
  return true;
}
for (const e of ["pointerup", "touchend", "keydown"]) document.addEventListener(e, () => {
  if (soundHint) soundTap = Date.now();
  if (wanted) resumeSound();
}, { capture: true, passive: true });

let ducked = false;
function levels() {
  if (!ctx) return;
  const level = prefs.original * (ducked && prefs.duck ? DUCKED : 1);
  original.gain.setTargetAtTime(level, ctx.currentTime, ducked ? 0.06 : 0.2);
  dub.gain.setTargetAtTime(prefs.dub, ctx.currentTime, 0.03);
}

function hush() {
  for (const p of playing) try { p.source.stop(); } catch { /* had not begun */ }
  playing = [];
}

const speed = () => video.playbackRate || 1;
const soundKey = c => `${c.id}:${c.audio_rev}@${speed()}`;
const taiwan = voice => voice === "taiwan_f" || voice === "taiwan_m";
function matchesVoice(c) {
  const voice = pendingVoice || info?.voice || prefs.voice;
  return !taiwan(voice) || (!c.fallback && c.audio_voice === voice);
}

function load(c) {
  const key = soundKey(c);
  if (sounds.has(key)) return;
  const url = `/api/v1/theater/jobs/${job}/audio/${c.id}.wav?speed=${speed()}&rev=${c.audio_rev}`;
  const late = new AbortController();   // a request that never ends would silence this sentence for good
  setTimeout(() => late.abort(), SOUND_LIMIT);
  const request = fetch(url, { signal: late.signal }).then(r => r.ok ? r.arrayBuffer() : Promise.reject()).then(b => ctx.decodeAudioData(b))
    .then(b => { if (sounds.get(key) === request) sounds.set(key, b); },
      () => setTimeout(() => { if (sounds.get(key) === request) sounds.delete(key); }, 2000));
  sounds.set(key, request);            // clearing the cache also invalidates outstanding decodes
}

const done = new Set();                // cues spoken since the last jump
function speak() {
  const now = ctx.currentTime, t = video.currentTime;
  playing = playing.filter(p => p.to > now);
  if (!pendingVoice && prefs.voiceOn && !video.paused && !video.seeking && video.readyState > 2) {
    for (const c of toLoad(cues, t)) {
      if (!matchesVoice(c)) continue;
      load(c);
      if (ctx.state !== "running") continue;     // its clock stands still
      const buffer = sounds.get(soundKey(c));
      if (done.has(c.id) || !(buffer instanceof AudioBuffer)) continue;
      const busy = Math.max(0, ...playing.map(p => p.to - now)), at = place(c, buffer.duration, t, speed(), busy);
      if (at === "wait") break;
      done.add(c.id);
      if (at === "skip") continue;
      const source = ctx.createBufferSource();
      source.buffer = buffer;
      source.connect(dub);
      source.start(now + at.delay, at.offset);
      playing.push({ id: c.id, source, from: now + at.delay, to: now + at.delay + buffer.duration - at.offset });
    }
  }
  // Up again only 0.35 s after a voice, so that the original does not pump between two sentences.
  const talking = playing.some(p => p.from - 0.05 <= now && now < p.to) || (ducked && playing.some(p => p.from - now < 0.35));
  if (talking) quietSince = now;
  const next = talking || (ducked && now - quietSince < 0.35);
  if (next !== ducked) { ducked = next; levels(); }
  if (sounds.size > 80) for (const k of [...sounds.keys()].slice(0, 30)) sounds.delete(k);
}
let quietSince = 0;

function jumped() {
  hush();
  done.clear();
  if (!dragging && seekPending === null && seekWait === null) sync();
}
for (const e of ["pause", "waiting", "emptied"]) video.addEventListener(e, () => { hush(); done.clear(); });
video.addEventListener("seeking", jumped);
video.addEventListener("ratechange", () => { hush(); done.clear(); });

// -- captions --------------------------------------------------------------------------------------------------------
// The browser's own caption track takes over where the page cannot draw: picture in picture and the native full screen.
const track = video.addTextTrack("subtitles", "繁體中文（LiveDub）", "zh-TW");
track.mode = "hidden";
const native = on => () => { track.mode = on ? "showing" : "hidden"; };
video.addEventListener("webkitbeginfullscreen", native(true));
video.addEventListener("webkitendfullscreen", native(false));
video.addEventListener("enterpictureinpicture", native(true));
video.addEventListener("leavepictureinpicture", native(false));
video.addEventListener("webkitpresentationmodechanged", () => native(video.webkitPresentationMode !== "inline")());

const tracked = new Set();
function addToTrack(c) {
  if (tracked.has(c.id)) return;
  tracked.add(c.id);
  const v = new VTTCue(c.start, c.end, c.zh);
  v.line = -2;
  track.addCue(v);
}

function element(tag, text, name) {
  const e = document.createElement(tag);
  e.textContent = text;                          // text from a video is never treated as markup
  if (name) e.className = name;
  return e;
}

function line(c) {
  const li = document.createElement("li"), b = document.createElement("button");
  li.dataset.id = c.id;
  b.append(element("time", clock(c.start)), element("span", c.zh, "zh"), element("span", c.src, "src"));
  b.addEventListener("click", () => { following = true; seekTo(c.start); if (begun) wantPlay(); });
  li.append(b);
  return li;
}

function received(news) {
  if (!news.length) return;
  cues = merge(cues, news);
  const list = $("lines"), there = new Map([...list.children].map(li => [Number(li.dataset.id), li]));
  let before = list.firstElementChild;
  for (const c of cues) {
    const li = there.get(c.id);
    if (li) { before = li.nextElementSibling; continue; }
    list.insertBefore(line(c), before);
    addToTrack(c);
  }
  filter();
}

function show() {
  const t = video.currentTime, c = captionAt(cues, t);
  if (c === shown) return;
  shown = c;
  $("now-zh").textContent = c ? c.zh : "";
  $("now-src").textContent = c ? c.src : "";
  const p = element("p", c ? c.zh : "");
  if (c) p.append(element("small", c.src));
  $("overlay").replaceChildren(...(c ? [p] : []));
  document.querySelector("#lines li.on")?.classList.remove("on");
  const at = cues[indexAt(cues, t)], li = at && document.querySelector(`#lines li[data-id="${at.id}"]`);
  li?.classList.add("on");
  if (li && following && !$("find").value) {
    const list = $("lines");
    list.scrollTo({ top: li.offsetTop - list.clientHeight / 3, behavior: "smooth" });
  }
}
let touched = 0;
for (const e of ["wheel", "touchmove"]) $("lines").addEventListener(e, () => { following = false; clearTimeout(touched); touched = setTimeout(() => { following = true; }, 6000); }, { passive: true });
function filter() {
  const q = $("find").value.trim().toLowerCase();
  for (const li of $("lines").children) li.hidden = Boolean(q) && !li.textContent.toLowerCase().includes(q);
}
$("find").addEventListener("input", filter);

// -- summary of the server's entire transcript, independent of search and the local cue revision ---------------------
const summary = $("summary"), progress = $("summary-progress"), feedback = $("summary-feedback");
let summaryVisit = 0, noteReady = null;

async function summarize(partial = false, refresh = false) {
  const visit = ++summaryVisit, mine = job;
  const active = () => visit === summaryVisit && summary.open && job === mine;
  noteReady = null;
  $("summary-partial").hidden = $("summary-actions").hidden = true;
  $("summary-text").textContent = feedback.textContent = "";
  $("summary-status").textContent = "正在確認逐字稿完整度…";
  progress.hidden = false;
  progress.removeAttribute("value");
  let token;
  try {
    while (active()) {
      const result = await api(`theater/jobs/${mine}/summary`, { wait_complete: true, partial, refresh, token }, "POST", limited(15000));
      if (!active()) return;
      if (result.state === "ready") {
        noteReady = result;
        progress.hidden = $("summary-partial").hidden = true;
        $("summary-status").textContent = result.partial
          ? `僅總結已完成的部分逐字稿（${result.percent}%）` : "Gemini · 完整逐字稿";
        $("summary-text").textContent = result.summary;
        $("summary-actions").hidden = $("export-obsidian").disabled = false;
        return;
      }
      if (result.state === "waiting") {
        progress.value = result.percent;
        $("summary-partial").hidden = !result.has_cues;
        $("summary-status").textContent = result.blocked || `目前已完成 ${result.percent}% 逐字稿，為確保使用完整逐字稿總結，正在加速補齊剩餘字幕…`;
        if (result.blocked) return;
      } else {
        token = result.token;
        $("summary-partial").hidden = true;
        progress.removeAttribute("value");
        $("summary-status").textContent = result.state === "busy" ? "正在等待上一份總結完成…"
          : partial ? "Gemini 正在整理部分逐字稿…" : "逐字稿已完成 100%，Gemini 正在整理完整內容…";
      }
      await new Promise(resolve => setTimeout(resolve, 1500));
    }
  } catch (e) {
    if (!active()) return;
    progress.hidden = $("summary-partial").hidden = true;
    $("summary-status").textContent = e.status ? MESSAGES[e.message] || e.message : "無法連線，請稍後再試。";
  }
}
$("summarize").addEventListener("click", () => { summary.showModal(); summarize(); });
$("summary-close").addEventListener("click", () => summary.close());
summary.addEventListener("close", () => { summaryVisit++; noteReady = null; });
$("summary-partial").addEventListener("click", () => summarize(true));
$("summary-refresh").addEventListener("click", () => summarize(false, true));
$("export-obsidian").addEventListener("click", async () => {
  const note = noteReady;
  $("export-obsidian").disabled = true;
  feedback.textContent = "正在匯入…";
  try {
    const reply = await api(`theater/jobs/${job}/export-obsidian`, { id: note.id, partial: note.partial }, "POST", limited(15000));
    if (note === noteReady) feedback.textContent = "已匯入 Obsidian：" + reply.path;
  } catch (e) {
    if (note === noteReady) feedback.textContent = e.status ? MESSAGES[e.message] || e.message : "匯入失敗，請重試或下載 Markdown。";
  } finally {
    if (note === noteReady) $("export-obsidian").disabled = false;
  }
});
$("copy-markdown").addEventListener("click", async () => {
  const note = noteReady;
  try {
    await navigator.clipboard.writeText(note.markdown);
    if (note === noteReady) feedback.textContent = "已複製 Markdown";
  } catch {
    if (note === noteReady) feedback.textContent = "無法存取剪貼簿，請下載 Markdown。";
  }
});
$("download-markdown").addEventListener("click", () => {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([noteReady.markdown], { type: "text/markdown;charset=utf-8" }));
  link.download = noteReady.filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
});

// -- the video on the server ---------------------------------------------------------------------------------------
let quality = "";
const reporter = new Reporter();
const keeper = new Keeper();
let comeback = null;                   // {at, load}: where to go on once the video that is being loaded is there
let loads = 0;                         // the number of the last load; an answer to an earlier one counts no more
let visit = 0, revived = 0;            // changes with every video that is opened; new jobs in a row for this one
let ours = false;                      // the next "pause" is not the viewer's
let starting = false;                  // the first picture has not been seen yet
let arriving = 0;                      // when data for the video last came
let dragging = false, seekPending = null, seekWait = null, seekDeadline = 0;
const where = () => seekWait ?? comeback?.at ?? (video.currentTime || 0);
const moving = () => wanted && !keeper.needsTap && Boolean(seekWait !== null || comeback || !video.paused || keeper.busy);      // or will be, by itself

function setVideo() {
  // The sharp file replaces the first one only while nothing is playing: a new address interrupts the picture.
  const best = info.video[0];
  if ((quality && seekWait !== null) || !best || best === quality || (quality && begun && !comeback && wanted)) return;
  quality = best;
  loadVideo(where());
}

/** Until it is there `currentTime` is 0, which must not be taken for the place where the viewer is. */
function loadVideo(at) {
  const play = begun && wanted && seekWait === null;
  comeback = at > 0.5 || play ? { at, load: ++loads } : (++loads, null);
  ours ||= !video.paused;
  arriving = 0;
  video.src = `/api/v1/theater/jobs/${job}/video?q=${quality}&load=${loads}`;
  if (!play) return;
  keeper.resume(at, Date.now());
  ask();                               // an iPhone loads nothing before it is asked to play
}
video.addEventListener("loadedmetadata", () => {
  if (!comeback || !job || comeback.load !== loads || !video.currentSrc.endsWith(`&load=${loads}`)) return;
  const { at } = comeback;
  comeback = null;
  video.currentTime = at;
  if (!wanted || seekWait !== null) return;  // paused meanwhile
  keeper.resume(at, Date.now());
  ask();
});
video.addEventListener("progress", () => { arriving = Date.now(); });

// Every wish to play, pause or jump goes through these.
/** For the keeper and for the viewer alike. If it is refused the keeper asks again. */
function ask() {
  const mine = loads;
  resumeSound();
  Promise.resolve(video.play()).catch(e => {
    if (mine !== loads || !wanted || !job || e?.name === "AbortError") return;       // called off by ourselves
    tell("play_refused", { err: `play:${/^[A-Za-z]{1,32}$/.test(e?.name) ? e.name : "Error"}` });
    if (!starting || e?.name !== "NotAllowedError") return;
    [begun, wanted, starting] = [false, false, false];                               // back to the big button
    keeper.reset();
    waiting();
  });
}

function wantPlay() {                  // inside a tap, when iOS refuses nothing
  unlock();
  const again = quality && (video.error || (keeper.state === "tap" && keeper.why === "load"));
  wanted = true;
  keeper.reset();
  if (!job || seekWait !== null || (comeback && !quality)) return;    // a new job is on its way, and will begin by itself
  if (again) return loadVideo(where());
  keeper.resume(where(), Date.now());
  ask();
}

function wantPause() {
  wanted = false;                      // also what is still being loaded stays paused
  keeper.reset();
  video.pause();
}

function seekTo(t) {
  t = Math.max(0, Math.min(t, info?.duration || t));
  const covered = info?.covered?.find(([a, b]) => a <= t && t < b);
  const ready = covered && covered[1] >= Math.min(t + 4, info.duration - 0.05);
  const wasWaiting = keeper.busy || seekWait !== null;
  hush();
  done.clear();
  keeper.reset();
  seekPending = t;
  seekWait = ready ? null : t;
  seekDeadline = Date.now() + 35000;
  if (!ready) halt();
  if (comeback) comeback.at = t; else video.currentTime = t;
  $("seek").value = t;
  wait(ready ? "" : `正在準備 ${clock(t)} 附近翻譯…`);
  if (ready) {
    info.ready_until = covered[1];
    keeper.jump(t, Date.now());
    if (wasWaiting && wanted && video.paused && !comeback) wantPlay();
  }
  sync(true);
}

// A deliberate jump waits for its own response, even beyond Keeper's normal stall timeout.
// Fetch the first matching WAV while paused so that the start of the sentence is audible.
function finishSeek() {
  const t = seekWait;
  const expired = Date.now() >= seekDeadline;
  const dubOn = !expired && prefs.voiceOn && info.voice !== "off";
  const translated = info.ready_until >= Math.min(t + 4, info.duration - 0.05);
  if (!expired && (seekPending !== null || comeback || !translated)) return;
  if (dubOn && (pendingVoice || info.seek_ready === false)) return;
  if (dubOn && info.seek_voice != null && ctx) {
    const c = cues.find(c => c.id === info.seek_voice);
    if (!c?.voice || !matchesVoice(c)) return;
    load(c);
    if (!(sounds.get(soundKey(c)) instanceof AudioBuffer)) return;
  }
  seekWait = null;
  // Stop waiting for synthesis or the WAV. Let normal playback recovery take over even if sync stalled.
  if (expired) {
    seekPending = null;
    keeper.gaveUp = !translated;
  }
  if (!comeback && Math.abs(video.currentTime - t) > 0.1) video.currentTime = t;
  wait("");
  if (begun && wanted) {
    keeper.resume(t, Date.now());
    ask();
  }
}

function halt() {                      // not the viewer: the translation is late, or nothing helps any more
  if (video.paused) return;
  ours = true;
  video.pause();
}

// The lock screen, headphones and the Control Center speak to the video itself.
video.addEventListener("pause", () => {
  if (ours) { ours = false; return; }
  if (!begun || !wanted || !video.paused) return;
  wanted = false;
  if (keeper.state === "resume" && !video.ended) keeper.giveUp("play"); else keeper.reset();       // perhaps iOS: so it is said
});
video.addEventListener("play", () => {
  if (video.paused) return;            // stopped again already
  ours = false;
  if (begun && !wanted) {
    wanted = true;
    keeper.reset();
    keeper.resume(where(), Date.now());
  }
  resumeSound();
});
video.addEventListener("ended", () => { wanted = false; keeper.reset(); });

/** Tells the server where we are, which is what keeps it reading ahead, and brings the news. */
async function sync(force = false) {
  if (!job || dragging) return;
  const turn = reporter.begin(force);
  if (!turn) return;
  const mine = job;
  try {
    const playing = begun && moving() && seekWait === null;
    const report = { position: where(), playing, speed: speed(), since: rev };
    if (seekPending !== null) report.seek_to = seekPending;
    if (pendingVoice) report.voice = pendingVoice;
    const reply = await api(`theater/jobs/${mine}/sync`, report, "POST", turn.signal);
    if (mine !== job || !reporter.valid(turn)) return;
    seekPending = null;
    if (pinnedVoice) {
      pendingVoice = reply.voice === pinnedVoice && reply.synthesis_voice === pinnedVoice ? null : pinnedVoice;
    }
    if (info && info.voice_rev !== reply.voice_rev) clearAudio();
    info = reply;
    showVoice();
    rev = info.rev;
    received(info.cues);
    if (info.state === "error") return recoverable(info.error) ? revive(info.error) : failed(info.error);
    if (info.ready_until > revivedAt + 60) revived = 0;
    note();
    setVideo();
    status();
    guarded("hold", hold);
  } catch (e) {
    if (mine !== job || !reporter.valid(turn)) return;       // another report has taken its place
    if (e.status === 401) signedOut("unauthorized");
    else if (e.status === 404) revive("failed_gone");
    else if (e.status) $("note").textContent = say(e.message);
    else $("note").textContent = "連線中斷，重新連線中…";
  } finally { reporter.end(turn); }
}
// Timers stand still while the phone is locked. The server hears of us as soon as we are back.
function awake() {
  if (!job) return;
  sync(true);
  resumeSound();
  tick();
}
for (const e of ["pageshow", "online", "focus"]) addEventListener(e, awake);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  if (job) tell("page_visible");
  awake();
});

let revivedAt = 0;
/** The same video in a new job, going on where it was: nobody has to open it again because the server restarted. */
async function revive(code) {
  if (!info?.video_id || revived >= REVIVALS) return failed(code);
  const url = `https://youtu.be/${info.video_id}`, back = where();
  const wasBegun = begun, mine = ++visit;
  revived++;
  revivedAt = back;
  keeper.reset();
  reporter.cancel();
  comeback = { at: back, load: 0 };
  summary.close();
  job = null;                          // the interval leaves everything alone until there is a new one
  loads++;
  halt();
  $("wait").textContent = "重新連線中…";
  $("wait").hidden = !wasBegun;
  for (let left = SERVER_AWAY; ; left--) {
    try {
      const made = await api("theater/jobs", { url, source: prefs.source, voice: prefs.voice }, "POST", limited(10000));
      if (mine !== visit) return;
      forgetCues();
      [job, info, quality] = [made.id, made, ""];
      if (!wasBegun) comeback = null;
      history.replaceState(null, "", "#job=" + job);
      return sync(true);
    } catch (e) {
      if (mine !== visit) return;
      if (e.status === 401) return signedOut("unauthorized");
      if ((e.status && e.status < 500) || !left) return failed(e.status ? e.message : code);
      await new Promise(r => setTimeout(r, 2000));           // it is still starting
      if (mine !== visit) return;
    }
  }
}

function limited(ms) {
  const c = new AbortController();
  setTimeout(() => c.abort(), ms);
  return c.signal;
}

// -- until the first picture ------------------------------------------------------------------------------------------
let since = 0;

function cover(title, step) {
  $("loading").hidden = false;
  $("begin").hidden = true;
  $("loading-title").textContent = title;
  $("loading-step").textContent = step;
}

function waiting() {
  const step = preparing(info, cues);
  $("toggle").disabled = !begun && step !== null;
  if (begun) return;                             // "載入影片中" stays until it plays
  if (step === null) {
    $("loading").hidden = true;
    $("begin").hidden = false;
  } else cover(info?.voice_note ? "請稍候，正在準備翻譯…" : "請稍候，正在準備翻譯與配音…", step);
}

function play() {                                // inside a tap: iOS allows sound only from there
  begun = starting = true;
  since = performance.now();
  cover("請稍候…", "載入影片中");
  wantPlay();
  if (navigator.mediaSession) navigator.mediaSession.metadata = new MediaMetadata({ title: info.title, artist: "LiveDub" });
  sync();
}
video.addEventListener("playing", () => { starting = false; });
for (const e of ["playing", "pause"]) video.addEventListener(e, () => { if (begun) $("loading").hidden = true; });

function status() {
  waiting();
  document.title = info.title ? `${info.title} — LiveDub` : "LiveDub 劇院模式";
  const duration = info.duration || 1;
  const seek = $("seek");
  seek.max = duration;
  const bands = (info.covered || []).map(([a, b]) => {
    const left = 100 * a / duration, right = 100 * b / duration;
    return `transparent ${left}%, #73bcae ${left}% ${right}%, transparent ${right}%`;
  });
  // Transparent stops keep the gaps between translated ranges visible.
  seek.style.setProperty("--coverage", bands.length ? `linear-gradient(to right, ${bands.join(", ")})` : "none");
  const fallback = info.voice_note === "catching_up" || (info.synthesis_voice === "meijia" && info.voice !== "meijia");
  const hint = pendingVoice ? "正在切換配音…" : NOTES[fallback ? "catching_up" : info.voice_note];
  $("note").textContent = [hint, info.title].filter(Boolean).join("・");
  $("note").title = info.title || "";
  $("stage-note").textContent = hint || "";
  $("stage-note").classList.toggle("fallback", fallback);
}

function failed(code) {
  leave();
  $("open-error").textContent = say(code);
  screen("open");
}

function leave() {
  summary.close();
  visit++;
  reporter.cancel();
  dragging = false;
  job = info = comeback = pinnedVoice = pendingVoice = seekPending = seekWait = null;
  [begun, wanted, starting, quality, revived, heldAt] = [false, false, false, "", 0, 0];
  loads++;
  keeper.reset();
  wait("");
  forgetCues();
  body.classList.remove("sideways", "filled");
  video.removeAttribute("src");
  video.load();
}

function clearAudio() {
  hush();
  sounds.clear();
  done.clear();
}

function forgetCues() {                // their numbers begin again with every job
  shown = null;
  [cues, rev] = [[], 0];
  clearAudio();
  tracked.clear();
  for (const c of [...(track.cues || [])]) track.removeCue(c);
  $("lines").replaceChildren();
  $("overlay").replaceChildren();
  $("now-zh").textContent = $("now-src").textContent = "";
}

function enter(id) {
  leave();
  job = id;
  showVoice();
  $("stage-note").textContent = $("note").textContent = "";
  since = performance.now();
  waiting();
  history.replaceState(null, "", "#job=" + id);
  screen("player");
  sync();
}

async function openVideo(url) {
  $("open-error").textContent = "";
  const button = $("open-submit");
  if (button.disabled) return;                 // one video at a time, however often the list is tapped
  button.disabled = true;
  button.textContent = "請稍候…";
  try { enter((await api("theater/jobs", { url, source: prefs.source, voice: prefs.voice }, "POST", limited(OPEN_LIMIT))).id); } catch (e) {
    e.status === 401 ? signedOut() : failed(e.name === "AbortError" ? "open_timeout" : e.message);
  } finally {
    button.disabled = false;
    button.textContent = "開始";
  }
}

// -- keeping picture and translation together -----------------------------------------------------------------------
let heldAt = 0;                        // since when it waits for the translation
function hold() {
  if (!info || dragging) return;
  if (seekWait !== null) {
    halt();
    finishSeek();
    return;
  }
  if (!begun || (comeback && !quality)) return;         // or a new job has no video yet
  const now = Date.now();
  if (wanted) {
    const todo = keeper.step({
      t: where(), ready: info.ready_until, duration: info.duration, paused: video.paused, now,
      loading: Boolean(comeback), failed: Boolean(video.error),
      alive: (video.readyState < 3 || video.seeking) && video.networkState === 2 && now - arriving < 8000,
    });
    if (todo === "pause") halt();
    if (todo === "play") ask();
    if (todo === "report") sync();
    if (todo === "reload") { tell("reload"); loadVideo(where()); }
    if (todo === "tap") {
      tell("recovery_cap");
      wanted = false;                  // nothing more happens by itself
      halt();
    }
  }
  if (keeper.state === "hold" && !heldAt) { heldAt = now; tell("hold_enter", { heldMs: 0 }); }
  if (keeper.state !== "hold" && heldAt) { tell("hold_exit"); heldAt = 0; }
  if (keeper.needsTap) $("loading").hidden = true;               // it would take the tap
  soundHint = noSound(now);
  wait(keeper.label() || (soundHint ? "點一下畫面恢復聲音" : ""));
}

function wait(text) {
  if (text) $("wait").textContent = text;
  $("wait").hidden = !text;
}

function tick() {
  if (ctx) guarded("speak", speak);
  guarded("show", show);
  guarded("hold", hold);
}

setInterval(() => {
  if (!job) return;
  if (!$("loading").hidden) {
    const waited = Math.floor((performance.now() - since) / 1000);
    $("loading-time").textContent = waited ? ` · ${waited} 秒` : "";
  }
  tick();
  $("toggle").textContent = moving() ? "❚❚" : "▶";
  if (!dragging) $("seek").value = where();
  $("clock").textContent = `${clock(dragging ? Number($("seek").value) : where())} / ${clock(info?.duration || 0)}`;
}, 80);
setInterval(() => sync(), 1000);

// -- controls ------------------------------------------------------------------------------------------------------
function toggle() {
  if (!begun) return info && preparing(info, cues) === null ? play() : undefined;
  moving() ? wantPause() : wantPlay();
}
$("begin").addEventListener("click", play);
video.addEventListener("click", () => {
  if (soundHint || Date.now() - soundTap < 700) return unlock();   // "點一下畫面恢復聲音"
  toggle();
});
$("toggle").addEventListener("click", toggle);
$("back").addEventListener("click", () => seekTo(where() - 10));
const slider = $("seek");
function startDrag() {
  dragging = true;
  reporter.cancel();
}
function endDrag() {
  if (!dragging) return;
  // Native ranges can fire change before or after pointerup, or during a touch.
  setTimeout(() => {
    if (!dragging) return;
    dragging = false;
    seekTo(Number(slider.value));
  }, 0);
}
function cancelDrag() { dragging = false; }
addEventListener("blur", cancelDrag);
for (const type of ["pointerdown", "touchstart"]) slider.addEventListener(type, startDrag, { passive: true });
for (const type of ["pointerup", "touchend"]) {
  slider.addEventListener(type, endDrag);
  document.addEventListener(type, endDrag);
}
for (const type of ["pointercancel", "touchcancel"]) slider.addEventListener(type, cancelDrag);
slider.addEventListener("input", () => {
  $("clock").textContent = `${clock(Number(slider.value))} / ${clock(info?.duration || 0)}`;
});
slider.addEventListener("change", e => { if (!dragging) seekTo(Number(e.target.value)); });
$("speed").addEventListener("change", e => { video.playbackRate = Number(e.target.value); });
$("wide").addEventListener("click", () => {
  if (body.matches(".sideways, .filled")) return body.classList.remove("sideways", "filled");
  body.classList.add(innerHeight > innerWidth ? "sideways" : "filled");
});
addEventListener("resize", () => body.classList.remove("sideways"));
// Picture in picture. A failure is always said: a Home Screen app on the iPhone refuses it (WebKit bug 303885).
const pip = $("pip");
const webkitPip = () => video.webkitSupportsPresentationMode?.("picture-in-picture");
const inPip = () => document.pictureInPictureElement === video || video.webkitPresentationMode === "picture-in-picture";
// Hidden only where it cannot work. Safari answers for the device and the video, so it is asked again with each one.
const offerPip = () => { pip.hidden = !pipOffered(video.readyState, webkitPip(), document.pictureInPictureEnabled); };
for (const e of ["loadedmetadata", "emptied"]) video.addEventListener(e, offerPip);
offerPip();

let toastTimer = 0, pipTimer = 0;
function toast(text) {
  $("toast").textContent = text;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4000);
}
function pipFailed() {
  clearTimeout(pipTimer);
  if (!inPip()) toast(navigator.standalone ? "主畫面 App 開不了子母畫面（iOS 限制），請改用 Safari" : "無法開啟子母畫面，請再按一次");
}

pip.addEventListener("click", () => {          // nothing is awaited first: Safari wants the tap itself
  clearTimeout(pipTimer);
  if (inPip()) {
    if (document.pictureInPictureElement) document.exitPictureInPicture().catch(() => {});
    else video.webkitSetPresentationMode("inline");
    return;
  }
  if (!begun || !video.readyState) return toast("開始播放後才能使用子母畫面");
  try {
    if (webkitPip()) video.webkitSetPresentationMode("picture-in-picture");
    else video.requestPictureInPicture().catch(pipFailed);
  } catch { return pipFailed(); }
  pipTimer = setTimeout(pipFailed, 1500);      // some refuse without saying so
});
// The page is hidden while the small window is watched elsewhere, and its timers slow to once a second. The video's own
// events do not, so they keep the voice and the captions on time.
video.addEventListener("timeupdate", () => { if (job && document.hidden) tick(); });
addEventListener("keydown", e => {
  if (!job || e.target.matches("input, select, button") || $("help").open || summary.open) return;
  if (e.key === " ") { e.preventDefault(); toggle(); }
  if (e.key === "ArrowLeft") seekTo(where() - 5);
  if (e.key === "ArrowRight") seekTo(where() + 5);
  if (e.key === "f") $("wide").click();
});

const SIZES = [[0.85, "小"], [1, "中"], [1.2, "大"], [1.4, "特大"]];
// The nearest step, so that a size saved by an earlier version still counts.
const sizeIndex = () => SIZES.reduce((best, [v], i) => Math.abs(v - prefs.size) < Math.abs(SIZES[best][0] - prefs.size) ? i : best, 0);

// Display the actual voice, so even the originally selected voice is a new choice
// during fallback. Only a user action may update the preference for the next video.
const voiceControls = [$("player-voice"), $("stage-voice")];
function showVoice() {
  const current = info?.voice_note === "catching_up" ? "meijia" : info?.synthesis_voice || info?.voice;
  const voice = pendingVoice || (taiwan(info?.voice) ? info.voice : current) || prefs.voice;
  for (const select of voiceControls) {
    if (select.value !== voice) select.value = voice;
  }
}
for (const select of voiceControls) {
  select.innerHTML = $("voice").innerHTML;
  select.addEventListener("change", () => {
    pinnedVoice = pendingVoice = select.value;
    keep({ voice: pendingVoice, voiceOn: pendingVoice !== "off" });
    clearAudio();
    apply();
    sync(true);
  });
}

function apply() {
  $("original").value = prefs.original;
  $("dub").value = prefs.dub;
  $("source").value = prefs.source;
  $("voice").value = prefs.voice;
  showVoice();
  $("voice-on").setAttribute("aria-pressed", prefs.voiceOn);
  $("duck").setAttribute("aria-pressed", prefs.duck);
  $("original-text").setAttribute("aria-pressed", prefs.originalText);
  body.classList.toggle("no-original", !prefs.originalText);
  const step = sizeIndex();
  document.documentElement.style.setProperty("--size", SIZES[step][0]);
  for (const out of document.querySelectorAll(".fontsize output")) out.textContent = SIZES[step][1];
  for (const b of document.querySelectorAll(".fontsize button")) b.disabled = !SIZES[step + Number(b.dataset.step)];
  document.documentElement.style.setProperty("--caption", prefs.white ? "#fff" : "#ffd60a");
  levels();
}
const change = make => e => { keep(make(e)); apply(); };
$("original").addEventListener("input", change(e => ({ original: Number(e.target.value) })));
$("dub").addEventListener("input", change(e => ({ dub: Number(e.target.value) })));
$("source").addEventListener("change", change(e => ({ source: e.target.value })));
$("voice").addEventListener("change", change(e => ({ voice: e.target.value, voiceOn: e.target.value !== "off" })));
for (const control of [$("source"), $("voice"), ...voiceControls]) control.addEventListener("change", () => {     // the server uses them for shared videos
  if (canNotify() && Notification.permission === "granted") subscribe(false).catch(() => {});
});
$("duck").addEventListener("click", change(() => ({ duck: !prefs.duck })));
for (const b of document.querySelectorAll(".fontsize button")) {
  b.addEventListener("click", change(() => ({ size: SIZES[sizeIndex() + Number(b.dataset.step)]?.[0] ?? prefs.size })));
}
$("colour").addEventListener("click", change(() => ({ white: !prefs.white })));
$("original-text").addEventListener("click", change(() => ({ originalText: !prefs.originalText })));
$("voice-on").addEventListener("click", () => { keep({ voiceOn: !prefs.voiceOn }); hush(); done.clear(); apply(); });

$("pair-form").addEventListener("submit", async e => {
  e.preventDefault();
  const phone = /iPhone|iPad/.exec(navigator.userAgent)?.[0] || "瀏覽器";
  try {
    // A code may carry the server's address for the Mac app; here we are on it already.
    await api("pair", { invite_code: $("code").value.trim().split("@")[0], device_label: phone });
    $("code").value = "";
    start();
  } catch (x) { $("pair-error").textContent = say(x.message); }
});
$("open-form").addEventListener("submit", e => { e.preventDefault(); openVideo($("url").value); });
$("new").addEventListener("click", () => {
  const old = job;
  leave();
  history.replaceState(null, "", "/theater");
  if (old) api(`theater/jobs/${old}`, null, "DELETE").catch(() => {});
  screen("open");
});

let pasteTimer = 0;
function pasteNote(text) {
  clearTimeout(pasteTimer);
  $("paste-note").textContent = text;
  if (text) pasteTimer = setTimeout(() => { $("paste-note").textContent = ""; }, 4000);
}
$("url-clear").addEventListener("click", () => { $("url").value = ""; pasteNote(""); $("url").focus(); });     // ready for the next one
$("url-paste").addEventListener("click", async () => {
  pasteNote("");
  try {
    const text = (await navigator.clipboard.readText()).trim();       // the first thing in the tap: Safari asks then
    if (!text) return pasteNote("剪貼簿是空的");
    $("url").value = text;
    $("url").focus();
  } catch { pasteNote("讀不到剪貼簿，請長按輸入框貼上"); }
});
$("recent-clear").addEventListener("click", () => { store([]); recent([]); });

$("cast-url").textContent = location.origin + "/api/v1/cast";
$("download-url").textContent = location.origin + "/theater/livedub.shortcut";
$("help-open").addEventListener("click", () => {
  $("help").showModal();
  notifications();
  // Only a server that has made and signed the file offers it
  fetch("/theater/livedub.shortcut", { method: "HEAD" }).then(r => { $("get-shortcut").hidden = !r.ok; }, () => {});
});
$("help-close").addEventListener("click", () => $("help").close());
let shortcutKey = "";                  // only while the page is open: asking again would end the one in the shortcut
$("key").addEventListener("click", async () => {
  const note = $("key-note"), out = $("key-value");
  const key = shortcutKey ? Promise.resolve(shortcutKey) : api("shortcut", {}).then(r => shortcutKey = r.token);
  // Safari allows the clipboard only within the tap, so it is handed a promise before anything is awaited.
  let copied;
  try {
    copied = navigator.clipboard.write([new ClipboardItem({ "text/plain": key.then(k => new Blob([k], { type: "text/plain" })) })]);
  } catch {
    copied = key.then(k => navigator.clipboard.writeText(k));
  }
  try {
    out.textContent = await key;
    out.hidden = false;
  } catch (e) { note.textContent = e.status === 401 ? "請先輸入邀請碼" : say(e.message); return; }
  note.textContent = await copied.then(() => "已複製 ✓", () => "請長按上面的金鑰複製");
});

// -- notifications, and arriving from one ----------------------------------------------------------------------------
const worker = "serviceWorker" in navigator
  ? navigator.serviceWorker.register("/theater/sw.js?v=20261227d", { scope: "/theater" }).catch(() => null) : Promise.resolve(null);
const installed = () => navigator.standalone === true || matchMedia("(display-mode: standalone)").matches;
const canNotify = () => "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
const bytes = text => Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0));

async function subscribe(create) {
  if (!await worker) throw new Error("push_unavailable");
  const push = (await navigator.serviceWorker.ready).pushManager;
  let sub = await push.getSubscription();
  if (!sub && !create) return false;
  const key = bytes((await api("push/key")).key), old = sub && new Uint8Array(sub.options.applicationServerKey || []);
  if (old && String(old) !== String(key)) { await sub.unsubscribe(); sub = null; }        // the server has new keys
  sub ||= await push.subscribe({ userVisibleOnly: true, applicationServerKey: key });
  await api("push/subscribe", { ...sub.toJSON(), source: prefs.source, voice: prefs.voice });
  return true;
}

function notified(on, note = "") {
  $("notify").textContent = on ? "已開啟通知 ✓" : "開啟通知";
  $("notify-note").textContent = note;
}

async function notifications() {
  if (/iPhone|iPad/.test(navigator.userAgent) && !installed()) return notified(false, "請先將此頁加入主畫面，再從主畫面開啟");
  if (!canNotify()) return notified(false, "這個瀏覽器不支援通知（iPhone 需要 iOS 16.4 以上）");
  if (Notification.permission === "denied") return notified(false, "通知已被關閉，請到「設定」→「通知」→ LiveDub 開啟");
  try { notified(Notification.permission === "granted" && await subscribe(false)); } catch { notified(false); }
}

$("notify").addEventListener("click", async () => {
  if ((/iPhone|iPad/.test(navigator.userAgent) && !installed()) || !canNotify()) return notifications();
  const asked = Notification.requestPermission();        // first thing in the tap
  try {
    if (await asked !== "granted") return notifications();
    await subscribe(true);
    notified(true);
  } catch (e) { notified(false, e.status === 401 ? "請先輸入邀請碼" : "無法開啟通知，請再試一次"); }
});

let shared = "", sharedJob = "";       // a video from the share sheet, kept while the invitation code is typed

/** The video of a shared link: the job the server has begun for it, or a new one if that is gone. */
async function follow(url, id) {
  if (id) {
    if (id === job) return;
    try {
      await api(`theater/jobs/${encodeURIComponent(id)}`);
      if (id !== job) enter(id);
      return;
    } catch (e) { if (e.status === 401) return signedOut(); }
  }
  leave();
  history.replaceState(null, "", "/theater");
  screen("open");
  $("url").value = url;
  return openVideo(url);
}

function arrived(address) {            // from the service worker, when a notification is tapped
  const q = new URL(address, location.origin).searchParams;
  if (!q.get("url")) return sent();
  $("help").close();
  if (body.dataset.screen === "pair" || body.dataset.screen === "loading") [shared, sharedJob] = [q.get("url"), q.get("job") || ""];
  else follow(q.get("url"), q.get("job"));
}
navigator.serviceWorker?.addEventListener("message", e => { if (e.data?.type === "open") arrived(e.data.url); });
navigator.serviceWorker?.startMessages();

// -- start ---------------------------------------------------------------------------------------------------------
async function start() {
  // Everything secret is behind the #, which browsers do not send and servers do not log.
  const wanted = new URLSearchParams(location.hash.slice(1));
  const linked = new URLSearchParams(location.search);
  if (linked.get("url")) [shared, sharedJob] = [linked.get("url"), linked.get("job") || ""];
  history.replaceState(null, "", "/theater");
  let error = "", me = null;
  try { me = await api("me"); } catch (e) { if (e.status !== 401) error = e.message; }
  if (!me && wanted.get("ticket")) try { me = await api("login", { ticket: wanted.get("ticket") }); } catch (e) { error = e.message; }
  if (!me) return signedOut(error);
  $("account").textContent = me.minutes_left == null ? "" : `今天還可以使用 ${Math.round(me.minutes_left)} 分鐘`;
  if (canNotify() && Notification.permission === "granted") subscribe(false).catch(() => {});   // the server may have lost it
  if (shared) {                        // no tap on 開始: preparing begins now
    const [url, id] = [shared, sharedJob];
    shared = sharedJob = "";
    return follow(url, id);
  }
  if (wanted.get("job")) return enter(wanted.get("job"));
  if (/^[\w-]{11}$/.test(wanted.get("v") || "")) return openVideo("https://youtu.be/" + wanted.get("v"));
  screen("open");
  sent();
}

/** An app on the Home Screen comes back from the background as it was, for days: the page is not loaded again and would
 *  never get a repair. Only while nothing is open, and once for each version. */
async function renew() {
  const mine = BUILD;
  const now = version(await fetch("/theater", { cache: "no-store" }).then(r => r.ok ? r.text() : "", () => ""));
  if (!now || !mine || now === mine || job || $("url").value || $("help").open || body.dataset.screen !== "open") return;
  if (sessionStorage.getItem("renewed") === now) return;
  sessionStorage.setItem("renewed", now);
  location.reload();
}

/** A video the Shortcut has sent from this phone. */
async function sent() {
  if (body.dataset.screen === "pair" || body.dataset.screen === "loading") return;
  try {
    const { job: id } = await api("cast");
    if (id && id !== job) return enter(id);
    if (!job) await renew();
  } catch { /* the next time it comes to the front */ }
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) sent(); });
addEventListener("hashchange", start);
$("build").textContent = BUILD;
apply();
start();
