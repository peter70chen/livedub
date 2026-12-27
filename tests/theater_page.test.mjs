// The real page (web/theater/app.js) on a make-believe phone: a clock we turn by hand, a player that misbehaves on demand
// and a server that answers from a table. So minutes of trouble take milliseconds. Run: node --test tests/*.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const flush = () => new Promise(r => setImmediate(r));
const JOB = "0123456789abcdef", VIDEO = "abcdefghijk";
const html = readFileSync(new URL("../web/theater/index.html", import.meta.url), "utf8");
const real = Object.fromEntries(["Date", "setTimeout", "clearTimeout", "setInterval"].map(k => [k, globalThis[k]]));

class Target {
  heard = {};
  addEventListener(type, f) { (this.heard[type] ||= []).push(f); }
  fire(type, more = {}) { for (const f of this.heard[type] || []) f({ type, target: this, preventDefault() {}, ...more }); }
}
class Node_ extends Target {
  constructor(id = "") {
    super();
    Object.assign(this, { id, hidden: false, disabled: false, textContent: "", value: "", dataset: {}, children: [], options: {},
      style: { setProperty() {} }, classList: { add() {}, remove() {}, toggle() {}, contains: () => false } });
  }
  append(...c) { this.children.push(...c); }
  replaceChildren(...c) { this.children = c; }
  insertBefore(c) { this.children.push(c); }
  get firstElementChild() { return this.children[0] || null; }
  setAttribute() {} removeAttribute() {} matches() { return false; } focus() {} scrollTo() {} close() {} click() { this.fire("click"); }
}

class Video extends Node_ {
  paused = true; ended = false; seeking = false; playbackRate = 1; readyState = 0; networkState = 0; error = null; currentSrc = "";
  plays = 0; loads = []; at = 0; due = 0; queue = [];
  does = () => "go";                   // what play() does the nth time: go, refuse, ignore (it says yes and stands still), pend
  metadata = () => 300;                // ms until the nth load has a picture, or Infinity
  still = false;
  set src(x) {
    this.loads.push(x);
    Object.assign(this, { currentSrc: "http://phone.test" + x, paused: true, readyState: 0, networkState: 2, at: 0, seeking: false, due: now + this.metadata(this.loads.length) });
  }
  get currentTime() { return this.at; }
  set currentTime(t) { this.at = t; this.queue.push("seeking"); }
  addTextTrack() { return { addCue() {}, removeCue() {}, cues: [] }; }
  load() {}
  play() {
    const does = this.does(++this.plays);
    if (does === "refuse") return Promise.reject(Object.assign(new Error("no"), { name: "NotAllowedError" }));
    if (does === "pend") return new Promise(() => {});
    if (this.paused) { this.paused = false; this.queue.push("play"); }
    this.still = does === "ignore";
    return Promise.resolve();
  }
  pause() { if (!this.paused) { this.paused = true; this.queue.push("pause"); } }
  step(ms) {
    if (this.due && now >= this.due) { this.due = 0; this.readyState = 4; this.networkState = 1; this.queue.push("loadedmetadata"); }
    if (!this.paused && !this.still && this.readyState > 2) { if (!this.moved) this.queue.push("playing"); this.moved = true; this.at += ms / 1000; }
    for (const e of this.queue.splice(0)) this.fire(e);
  }
}
class Sound extends Target {
  state = "suspended"; clock = 0; resumes = 0; may = true;
  constructor() { super(); page.ctx = this; }
  get currentTime() { return this.clock; }
  async decodeAudioData(bytes) { return Object.assign(new AudioBuffer(), { duration: 4, bytes }); }
  createBufferSource() {
    return { connect() {}, start() { page.heard.push(this.buffer.bytes); }, stop() {} };
  }
  createGain() { return { gain: { setTargetAtTime() {} }, connect() {} }; }
  createMediaElementSource() { return { connect() {} }; }
  become(state) { this.state = state; this.fire("statechange"); }
  resume() { this.resumes++; if (!this.may) return Promise.reject(new Error("no")); if (this.state !== "running") this.become("running"); return Promise.resolve(); }
}

let now = 0, timers = [], page = null, opened = 0;
/** A phone that has opened the page for a video that is ready. */
async function phone({ hash = "#job=" + JOB, prefs = {} } = {}) {
  now = 1e12 + ++opened * 1e9;
  timers = [];
  const nodes = {}, video = new Video("video"), get = id => nodes[id] ||= id === "video" ? video : new Node_(id);
  for (const id of ["loading", "begin", "wait", "toast", "recent", "recent-full"]) get(id).hidden = true;
  const p = page = { video, get, heard: [], audio: [], syncs: [], told: [], posts: [], ready: () => p.video.at + 30, answers: {}, ctx: null };
  const doc = Object.assign(new Target(), {
    getElementById: get, body: new Node_("body"), documentElement: new Node_("html"), hidden: false, visibilityState: "visible", activeElement: null,
    createElement: () => new Node_(), querySelector: () => null, querySelectorAll: () => [], title: "", pictureInPictureEnabled: false,
  });
  const win = new Target(), box = () => { const m = new Map(); return { getItem: k => m.get(k) ?? null, setItem: (k, v) => m.set(k, v) }; };
  const every = (f, ms, again) => { const id = { f, ms, again, at: now + ms }; timers.push(id); return id; };
  const globals = {
    document: doc, window: { AudioContext: Sound }, navigator: { userAgent: "iPhone" }, localStorage: box(), sessionStorage: box(),
    location: { origin: "http://phone.test", hash, search: "", reload() {} }, history: { replaceState() {} }, AudioBuffer: class {}, VTTCue: class {}, MediaMetadata: class {},
    matchMedia: () => ({ matches: true }), addEventListener: win.addEventListener.bind(win), performance: { now: () => now },
    setInterval: (f, ms) => every(f, ms, true), setTimeout: (f, ms = 0) => every(f, ms, false), clearTimeout: id => { timers = timers.filter(t => t !== id); },
    Date: class extends real.Date { static now() { return now; } },
    fetch: async (url, o = {}) => {
      const path = String(url).replace("/api/v1/", ""), body = o.body && JSON.parse(o.body), json = (reply, status = 200) => ({ ok: status < 400, status, json: async () => reply, text: async () => "" });
      if (path === "theater/telemetry") { p.told.push(body); return json({}); }
      if (path === "me") return json({});
      if (path === "cast") return json({ job: null });
      if (path.includes("/audio/")) {
        p.audio.push(path);
        return { ok: true, arrayBuffer: () => p.wav?.() ?? path };
      }
      if (path.endsWith("/sync")) {
        p.syncs.push(body);
        if (p.offline) return new Promise((_, no) => o.signal.addEventListener("abort", () => no(new DOMException("", "AbortError"))));
        return json({ id: JOB, video_id: VIDEO, state: "ready", error: "", title: "A secret title", duration: 483, voice_note: "", ready_until: p.ready(), rev: 1, video: ["hd"],
          cues: body.since ? [] : [{ id: 1, start: 1, end: 400, zh: "秘密字幕", src: "secret caption", voice: true }], ...p.voiceStatus });
      }
      if (path === "theater/jobs") { p.posts.push(o); return p.answers.open ? p.answers.open(o) : json({ id: JOB }, 201); }
      return json({}, 404);
    },
  };
  for (const [k, value] of Object.entries(globals)) Object.defineProperty(globalThis, k, { value, configurable: true, writable: true });
  localStorage.setItem("prefs", JSON.stringify(prefs));
  p.doc = doc;
  p.win = win;
  p.run = async (seconds, step = 80) => {
    for (const end = now + seconds * 1000; now < end;) {
      now += step;
      video.step(step);
      if (p.ctx?.state === "running") p.ctx.clock += step / 1000;
      for (const t of [...timers]) if (now >= t.at && timers.includes(t)) {
        if (t.again) t.at = Math.max(t.at + t.ms, now); else timers = timers.filter(x => x !== t);      // late, but not twice
        t.f();
      }
      await flush();
    }
    return p;
  };
  p.label = () => get("wait").hidden ? "" : get("wait").textContent;
  p.button = () => get("toggle").textContent;
  p.toggle = () => get("toggle").click();
  p.events = () => p.told.map(e => e.event);
  p.reports = () => p.syncs.at(-1).playing;
  await import(`../web/theater/app.js?v=20261227d&phone=${opened}`);
  await p.run(3);
  return p;
}
/** The same, 5 seconds into the video. */
async function playing(options) {
  const p = await phone(options);
  p.get("begin").click();
  await p.run(5);
  assert.ok(p.video.at > 4 && !p.video.paused && p.label() === "", `${p.video.at} ${p.label()}`);
  [p.video.plays, p.video.loads.length] = [0, 0];
  return p;
}
const TAP = "請點一下畫面繼續播放", RELOAD = "影片載入失敗，點一下畫面重新載入", LATE = "翻譯補讀中…", LOADING = "影片載入中…";

/** The player says that it plays and does not move, whatever is done. */
function freeze(p) { p.video.still = true; p.video.does = () => "ignore"; }

// -- nothing goes on for ever ----------------------------------------------------------------------------------------
test("a video that never comes back is loaded again three times, then the viewer is asked", async () => {
  const p = await playing();
  freeze(p);
  p.video.metadata = () => Infinity;
  await p.run(400);
  assert.equal(p.video.loads.length, 3);
  assert.deepEqual([p.label(), p.button(), p.reports(), p.video.paused], [RELOAD, "▶", false, true]);
  assert.deepEqual(p.events().filter(e => e === "reload" || e === "recovery_cap"), ["reload", "reload", "reload", "recovery_cap"]);
  const plays = p.video.plays, at = p.syncs.at(-1).position;
  await p.run(600);
  assert.deepEqual([p.video.loads.length, p.video.plays], [3, plays]);
  p.video.does = () => "go";
  p.video.metadata = () => 300;
  p.toggle();                                    // the tap loads it once more, at the same place
  await p.run(5);
  assert.deepEqual([p.video.loads.length, p.label(), p.button(), p.reports()], [4, "", "❚❚", true]);
  assert.ok(p.video.at > at && p.video.at < at + 7, `${p.video.at} ${at}`);
});

test("a video that is there but never moves: neither asked to play nor loaded for ever", async () => {
  const p = await playing();
  freeze(p);
  await p.run(320);
  assert.equal(p.video.loads.length, 3);
  assert.ok(p.video.plays <= 9 + 2 * 3, String(p.video.plays));
  assert.deepEqual([p.label(), p.button(), p.reports()], [RELOAD, "▶", false]);
  const { plays } = p.video;
  await p.run(600);
  assert.deepEqual([p.video.loads.length, p.video.plays], [3, plays]);
});

test("a video that is still arriving is not cut off, and one with an error is not waited for", async () => {
  const p = await playing();
  freeze(p);
  Object.assign(p.video, { readyState: 1, networkState: 2 });
  for (let i = 0; i < 30; i++) { p.video.fire("progress"); await p.run(2); }
  assert.deepEqual([p.video.loads.length, p.label()], [0, LOADING]);
  await p.run(25);                               // and now nothing comes any more
  assert.equal(p.video.loads.length, 1);
  const q = await playing();
  freeze(q);
  q.video.error = { code: 2 };
  await q.run(6);
  assert.equal(q.video.loads.length, 1);
});

// -- the viewer decides ----------------------------------------------------------------------------------------------
test("paused while the video is loaded anew: it stays paused, also when the picture comes", async () => {
  const p = await playing();
  freeze(p);
  p.video.metadata = () => 15000;
  await p.run(14);
  assert.deepEqual([p.video.loads.length, p.button()], [1, "❚❚"]);
  p.toggle();
  p.video.does = () => "go";
  const { plays } = p.video, at = p.syncs.at(-1).position;
  await p.run(60);
  assert.deepEqual([p.video.plays, p.video.paused, p.button(), p.reports(), p.label()], [plays, true, "▶", false, ""]);
  assert.ok(Math.abs(p.video.at - at) < 0.5);    // the place is kept all the same
  p.toggle();
  await p.run(3);
  assert.ok(!p.video.paused && p.video.at > at + 2);
});

test("paused with the headphones while it is being started: it is not started again", async () => {
  const p = await playing();
  p.ready = () => 5.2;
  await p.run(3);
  assert.equal(p.label(), LATE);
  p.ready = () => 100;
  p.video.does = () => "ignore";
  await p.run(1.5);
  assert.equal(p.video.paused, false);           // asked to play, and has not moved yet
  p.video.pause();                               // not through the page
  p.video.does = () => "go";
  const { plays } = p.video;
  await p.run(120);
  assert.deepEqual([p.video.plays, p.video.paused, p.button(), p.reports()], [plays, true, "▶", false]);
  p.video.play();                                // and play, on the headphones
  await p.run(3);
  assert.deepEqual([p.video.paused, p.button(), p.reports()], [false, "❚❚", true]);
});

test("paused while it waits for the translation: it does not go on when that is there", async () => {
  const p = await playing();
  p.ready = () => 5.2;
  await p.run(3);
  assert.deepEqual([p.label(), p.button()], [LATE, "❚❚"]);
  p.toggle();
  p.ready = () => 100;
  await p.run(60);
  assert.deepEqual([p.video.plays, p.video.paused, p.button(), p.label()], [0, true, "▶", ""]);
  assert.deepEqual(p.events(), ["hold_enter", "hold_exit"]);
});

test("refused for good: it says so, shows ▶ and does not tell the server that it plays", async () => {
  const p = await playing();
  p.ready = () => 5.2;
  await p.run(3);
  p.ready = () => 100;
  p.video.does = () => "refuse";
  await p.run(120);
  assert.equal(p.video.plays, 10);
  assert.deepEqual([p.label(), p.button(), p.reports()], [TAP, "▶", false]);
  assert.equal(p.events().filter(e => e === "recovery_cap").length, 1);
  p.video.does = () => "go";
  p.video.click();
  await p.run(3);
  assert.deepEqual([p.video.paused, p.label(), p.button()], [false, "", "❚❚"]);
});

test("a jump while the video is loaded wins over the place where it was", async () => {
  const p = await playing();
  freeze(p);
  p.video.metadata = () => 5000;
  await p.run(13);
  assert.equal(p.video.loads.length, 1);
  p.video.does = () => "go";
  p.ready = () => 400;
  p.get("seek").fire("change", { target: { value: "200" } });
  await p.run(1);
  assert.equal(p.syncs.at(-1).position, 200);
  await p.run(8);
  assert.ok(p.video.at > 201 && p.video.at < 210, String(p.video.at));
});

test("an answer to an earlier load does not count", async () => {
  const p = await playing();
  freeze(p);
  p.video.metadata = () => Infinity;
  await p.run(13);
  p.video.currentSrc = p.video.currentSrc.replace(/load=\d+/, "load=1");
  const { plays } = p.video;
  p.video.fire("loadedmetadata");
  assert.deepEqual([p.video.at, p.video.plays], [0, plays]);
});

test("the first play() that is never answered ends in a prompt, not in 載入影片中 for ever", async () => {
  const p = await phone();
  p.video.does = () => "pend";
  p.get("begin").click();
  await p.run(60);
  assert.deepEqual([p.video.plays, p.label(), p.get("loading").hidden, p.button()], [10, TAP, true, "▶"]);
  p.video.does = () => "go";
  p.video.click();
  await p.run(3);
  assert.ok(p.video.at > 2);
});

// -- slow timers, mistakes, coming back ------------------------------------------------------------------------------
test("with a step only every three seconds it still asks again, and in the end for a tap", async () => {
  const p = await playing();
  p.ready = () => 5.2;
  await p.run(3);
  p.ready = () => 100;
  p.video.does = () => "refuse";
  await p.run(210, 3000);
  assert.deepEqual([p.video.plays, p.label()], [10, TAP]);
  const q = await playing();                     // and a frozen picture is noticed
  freeze(q);
  await q.run(400, 3000);
  assert.deepEqual([q.video.loads.length, q.label()], [3, RELOAD]);
});

test("a mistake in the voice or the captions does not keep it waiting", async () => {
  const p = await playing();
  p.ready = () => 5.2;
  await p.run(3);
  assert.equal(p.label(), LATE);
  Object.defineProperty(p.ctx, "currentTime", { get() { throw new TypeError("https://youtu.be/secret"); } });
  Object.defineProperty(p.video, "currentTime", { get() { if (new Error().stack.includes("at show")) throw new RangeError("x"); return this.at; }, set(t) { this.at = t; } });
  p.ready = () => 100;
  await p.run(3);
  assert.deepEqual([p.label(), p.video.paused], ["", false]);
  assert.ok(p.video.at > 6);
  assert.deepEqual(p.told.filter(e => e.event === "js_error").map(e => e.err).sort(), ["show:RangeError", "speak:TypeError"]);      // once each
});

test("back in front the wait is judged at once, without any timer", async () => {
  for (const back of [p => p.doc.fire("visibilitychange"), p => p.win.fire("pageshow"), p => p.win.fire("focus")]) {
    const p = await playing();
    p.ready = () => 5.2;
    await p.run(3);
    assert.equal(p.label(), LATE);
    p.ready = () => 100;
    timers = [];                                 // the phone has put the page to sleep
    now += 53000;
    back(p);
    await flush();
    await flush();
    assert.deepEqual([p.label(), p.video.paused, p.video.plays], ["", false, 1]);
  }
});

// -- sound -----------------------------------------------------------------------------------------------------------
test("the sound is taken away by a call: asked back, and if that fails a tap is asked for, which does not pause", async () => {
  const p = await playing();
  p.ctx.may = false;
  p.ctx.become("interrupted");
  await p.run(4);
  assert.deepEqual([p.label(), p.video.paused, p.button()], ["點一下畫面恢復聲音", false, "❚❚"]);
  assert.deepEqual(p.events(), ["audio_interrupted"]);
  assert.ok(p.ctx.resumes > 1);
  p.ctx.may = true;
  p.doc.fire("pointerup");                       // the finger, and then the click
  p.video.click();
  await p.run(1);
  assert.deepEqual([p.ctx.state, p.label(), p.video.paused], ["running", "", false]);
  p.ctx.may = false;
  p.ctx.become("suspended");
  p.ctx.may = true;
  p.doc.fire("visibilitychange");
  assert.equal(p.ctx.state, "running");
});

// -- opening a video, and what is reported ---------------------------------------------------------------------------
test("the button that opens a video is the one that waits, and not for ever", async () => {
  const paste = /<button[^>]*id="url-paste"[^>]*>貼上</, submit = /<button type="submit" id="open-submit"[^>]*>開始</;
  assert.ok(paste.test(html) && submit.test(html));
  const p = await phone({ hash: "" });
  p.get("url-paste").textContent = "貼上";
  p.answers.open = o => new Promise((_, no) => o.signal.addEventListener("abort", () => no(new DOMException("", "AbortError"))));
  p.get("open-form").fire("submit");
  await p.run(1);
  assert.deepEqual([p.get("open-submit").disabled, p.get("open-submit").textContent], [true, "請稍候…"]);
  assert.deepEqual([p.get("url-paste").disabled, p.get("url-paste").textContent], [false, "貼上"]);
  await p.run(30);
  assert.deepEqual([p.get("open-submit").disabled, p.get("open-submit").textContent, p.get("open-error").textContent],
    [false, "開始", "伺服器沒有回應，請再試一次"]);
  assert.equal(p.get("url-paste").textContent, "貼上");
});

test("a report holds states and numbers only, and there are never many", async () => {
  const p = await playing();
  assert.equal(p.get("build").textContent, "20261227d");
  p.ready = () => 5.2;
  await p.run(3);
  assert.deepEqual(Object.keys(p.told[0]).sort(), ["audioState", "build", "event", "heldMs", "job", "keeper", "lead", "paused", "readyState",
    "readyUntil", "reloadCount", "t", "vis", "wantedPlaying"]);
  assert.deepEqual([p.told[0].event, p.told[0].build, p.told[0].job, p.told[0].wantedPlaying], ["hold_enter", "20261227d", JOB, true]);
  for (let i = 0; i < 100; i++) p.doc.fire("visibilitychange");
  assert.ok(p.told.length <= 20, String(p.told.length));
  assert.ok(!/secret|秘密|youtu|abcdefghijk/.test(JSON.stringify(p.told)));
});

test("sync reports the player's current speed", async () => {
  const p = await playing();
  assert.equal(p.syncs.at(-1).speed, 1);
  p.video.playbackRate = 1.5;
  await p.run(2);
  assert.equal(p.syncs.at(-1).speed, 1.5);
});

test("cold open uses the saved neural voice, including while buffering", async () => {
  for (const voice of ["taiwan_f", "taiwan_m"]) {
    const p = await phone({ hash: "#v=" + VIDEO, prefs: { voice } });
    assert.equal(JSON.parse(p.posts[0].body).voice, voice);
    assert.equal(p.get("player-voice").value, voice);
    assert.ok(p.syncs.every(s => !s.playing && !s.voice));
  }
});

test("a manual voice choice during fallback syncs immediately without reloading the video", async () => {
  for (const [id, voice] of [["player-voice", "taiwan_f"], ["stage-voice", "taiwan_m"]]) {
    const p = await playing({ prefs: { voice: "taiwan_f" } });
    p.voiceStatus = { voice: "qwen", synthesis_voice: "meijia", voice_note: "catching_up" };
    await p.run(2);
    assert.equal(p.get(id).value, "meijia");
    assert.match(p.get("note").textContent, /美佳/);
    assert.equal(JSON.parse(localStorage.getItem("prefs")).voice, "taiwan_f");
    const before = p.syncs.length;
    p.voiceStatus = { voice, synthesis_voice: voice };
    p.get(id).value = voice;
    p.get(id).fire("change");
    assert.equal(p.syncs.length, before + 1);
    assert.equal(p.syncs.at(-1).voice, voice);
    await p.run(12);
    assert.equal(p.get("player-voice").value, voice);
    assert.equal(p.get("stage-voice").value, voice);
    assert.equal(JSON.parse(localStorage.getItem("prefs")).voice, voice);
    assert.equal(p.video.loads.length, 0);
    assert.doesNotMatch(p.get("note").textContent, /美佳/);
  }
});

test("buffered fallback remains selectable after normal synthesis resumes", async () => {
  const p = await playing();
  p.voiceStatus = { voice: "qwen", synthesis_voice: "qwen", voice_note: "catching_up" };
  await p.run(2);
  assert.equal(p.get("player-voice").value, "meijia");
  assert.match(p.get("stage-note").textContent, /美佳/);
});

test("a new video with a neural voice is audible after a captions-only choice", async () => {
  const p = await phone({ hash: "", prefs: { voice: "off", voiceOn: false } });
  p.get("voice").value = "taiwan_m";
  p.get("voice").fire("change");
  assert.equal(JSON.parse(localStorage.getItem("prefs")).voiceOn, true);
});

for (const [down, up] of [["pointerdown", "pointerup"], ["touchstart", "touchend"]]) {
  test(`${down} keeps the preview through polling, jumps 2:00 → 5:00 and waits for the matching WAV`, async () => {
    const p = await playing(), seek = p.get("seek");
    p.ready = () => 150;
    p.voiceStatus = { covered: [[0, 150]], voice: "taiwan_f", synthesis_voice: "taiwan_f", seek_ready: false };
    await p.run(2);
    p.video.at = 120;
    assert.equal(seek.max, 483);
    seek.fire(down);
    seek.value = "300";
    seek.fire("input");
    const before = p.syncs.length;
    await p.run(3);
    assert.equal(seek.value, "300");
    assert.match(p.get("clock").textContent, /^5:00/);
    assert.equal(p.syncs.length, before);
    seek.fire(up);
    seek.fire("change");
    await p.run(0.2);
    assert.equal(p.video.at, 300);
    assert.equal(p.video.paused, true);
    assert.match(p.label(), /準備 5:00/);
    assert.equal(p.syncs[before].seek_to, 300);
    assert.equal(p.syncs[before].playing, false);
    p.ready = () => 310;
    p.voiceStatus.covered = [[0, 150], [296, 310]];
    await p.run(25); // captions only, longer than Keeper's ordinary stall timeout
    assert.equal(p.video.at, 300);
    assert.equal(p.video.plays, 0);
    let resolve;
    const wav = new Promise(r => { resolve = r; });
    p.wav = () => wav;
    Object.assign(p.voiceStatus, { seek_ready: true, seek_voice: 2, cues: [
      { id: 2, start: 300, end: 304, voice: true, audio_voice: "taiwan_f", audio_rev: 9 },
    ] });
    await p.run(2);
    assert.equal(p.video.paused, true);
    assert.match(p.audio.at(-1), /2\.wav.*rev=9/);
    resolve("taiwan_f");
    await p.run(1);
    assert.equal(p.label(), "");
    assert.ok(p.video.at > 300 && p.video.at < 302);
    assert.deepEqual(p.heard, ["taiwan_f"]);
    assert.equal(p.video.plays, 1);
    seek.fire("change", { target: { value: "120" } });
    assert.equal(p.video.at, 120);
    assert.equal(p.video.paused, false);
    assert.ok(p.syncs.every(s => s.voice !== "meijia"));
  });
}

test("new seek supersedes an offline sync and a manual pause cancels auto-resume", async () => {
  const p = await playing(), seek = p.get("seek");
  p.offline = true;
  await p.run(2);
  seek.fire("change", { target: { value: "300" } });
  assert.equal(p.syncs.at(-1).seek_to, 300);
  p.offline = false;
  p.ready = () => 301;
  seek.fire("change", { target: { value: "420" } });
  await p.run(1);
  assert.equal(p.video.at, 420);
  p.toggle();
  p.ready = () => 450;
  await p.run(5);
  assert.equal(p.video.paused, true);
  assert.equal(p.button(), "▶");
  p.toggle();
  await p.run(1);
  assert.ok(p.video.at > 420);
});

test("both Taiwan voices reject cached Meijia and unmarked audio across seeks", async () => {
  for (const voice of ["taiwan_f", "taiwan_m"]) {
    const p = await playing({ prefs: { voice } });
    p.audio.length = 0;
    p.voiceStatus = { voice, synthesis_voice: voice, covered: [[0, 150]], voice_rev: 1, cues: [
      { id: 1, start: 120, end: 121, voice: true, audio_voice: "meijia", audio_rev: 3 },
      { id: 2, start: 121, end: 122, voice: true, fallback: true, audio_voice: voice, audio_rev: 4 },
      { id: 3, start: 122, end: 123, voice: true },
    ] };
    await p.run(2);
    p.get("player-voice").value = voice;
    p.get("player-voice").fire("change");
    p.get("seek").fire("change", { target: { value: "120" } });
    await p.run(4);
    assert.equal(p.get("player-voice").value, voice);
    assert.deepEqual(p.audio, []);
    assert.deepEqual(p.heard, []);
  }
});

test("a pinned choice survives a conflicting seek reply and retries without fetching its audio", async () => {
  const p = await playing();
  p.voiceStatus = { voice: "taiwan_m", synthesis_voice: "taiwan_m", voice_rev: 1 };
  const select = p.get("player-voice");
  select.value = "taiwan_m";
  select.fire("change");
  await p.run(1);
  p.audio.length = 0;
  p.voiceStatus = { voice: "meijia", synthesis_voice: "meijia", voice_rev: 2, seek_ready: true, seek_voice: 9,
    cues: [{ id: 9, start: 300, end: 305, voice: true, audio_voice: "meijia", audio_rev: 3 }] };
  p.get("seek").fire("change", { target: { value: "300" } });
  await p.run(2);
  assert.equal(select.value, "taiwan_m");
  assert.equal(p.syncs.at(-1).voice, "taiwan_m");
  assert.equal(p.video.paused, true);
  assert.deepEqual(p.audio, []);
  p.voiceStatus = { voice: "taiwan_m", synthesis_voice: "taiwan_m", voice_rev: 3, seek_ready: true, seek_voice: 9,
    cues: [{ id: 9, start: 300, end: 305, voice: true, audio_voice: "taiwan_m", audio_rev: 4 }] };
  await p.run(2);
  assert.equal(p.video.paused, false);
  assert.match(p.heard[0], /9\.wav.*rev=4/);
});

test("a cancelled drag restores polling without seeking or changing the voice", async () => {
  const p = await playing(), seek = p.get("seek");
  seek.fire("pointerdown");
  seek.value = "300";
  seek.fire("input");
  await p.run(1);
  p.win.fire("blur");
  await p.run(2);
  assert.ok(p.syncs.at(-1).position > 6 && p.syncs.at(-1).position < 10);
  assert.ok(Number(seek.value) < 10);
  assert.ok(p.syncs.every(s => s.seek_to == null && s.voice == null));
});

for (const stall of ["synthesis", "WAV", "sync"]) {
  test(`a seek waiting for ${stall} resumes at 35 seconds`, async () => {
    const p = await playing();
    p.voiceStatus = { voice: "taiwan_f", synthesis_voice: "taiwan_f", seek_ready: stall === "WAV", seek_voice: 8,
      covered: [[0, 45], [295, 340]], cues: [
        { id: 8, start: 300, end: 304, zh: "字幕", voice: true, audio_voice: "taiwan_f", audio_rev: 1 },
      ] };
    p.offline = stall === "sync";
    p.wav = () => new Promise(() => {});
    p.get("seek").fire("change", { target: { value: "300" } });
    await p.run(34.8);
    assert.match(p.label(), /準備 5:00/);
    assert.equal(p.video.paused, true);
    await p.run(1);
    assert.equal(p.video.paused, false);
    assert.equal(p.label(), "");
    assert.ok(p.video.at > 300);
    assert.equal(p.video.plays, 1);
    assert.deepEqual(p.heard, []);
  });
}

test("a second seek renews the voice deadline and a manual pause is respected after expiry", async () => {
  const p = await playing();
  p.voiceStatus = { voice: "taiwan_f", seek_ready: false };
  const jump = value => p.get("seek").fire("change", { target: { value } });
  jump(300);
  await p.run(30);
  jump(350);
  await p.run(10);
  assert.match(p.label(), /準備 5:50/);
  p.toggle();
  await p.run(26);
  assert.equal(p.video.paused, true);
  assert.equal(p.video.plays, 0);
  assert.equal(p.label(), "");
});
