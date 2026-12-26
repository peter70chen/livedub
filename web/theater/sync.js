// When to show and speak what. No page, no sound: only numbers, so that it can be tested (tests/theater_sync.test.mjs).
// Times are seconds of the video; the video is the only clock.

export const HORIZON = 1.2;        // a voice is handed to the audio hardware this long before it is due
const LATE = 0.12;                 // up to here a voice still counts as on time
const REST = 0.35;                 // less than this left of a voice is not worth starting
const HOLD = 2.5;                  // a caption stays this long if nothing follows it

/** Cues sorted by start; replaces the ones that are already there. */
export function merge(cues, news) {
  if (!news.length) return cues;
  const byId = new Map(cues.map(c => [c.id, c]));
  for (const c of news) byId.set(c.id, c);
  return [...byId.values()].sort((a, b) => a.start - b.start || a.id - b.id);
}

// -- what has been watched on this device: a list in the browser's storage, newest first -------------------------------
export const RECENT = 20;
const videoId = /^[\w-]{11}$/;

/** The stored text as a list; anything that is not one of our entries is dropped. */
export function recall(text) {
  try {
    const list = JSON.parse(text);
    return list.filter(e => e && videoId.test(e.id) && typeof e.title === "string")
      .slice(0, RECENT).map(e => ({ id: e.id, url: `https://youtu.be/${e.id}`, title: e.title, ts: Number(e.ts) || 0 }));
  } catch { return []; }
}

/** The video goes to the top, once. A title that is not known yet does not replace one that is. */
export function remember(list, id, title, ts) {
  if (!videoId.test(id)) return list;
  const old = list.find(e => e.id === id);
  return [{ id, url: `https://youtu.be/${id}`, title: title || old?.title || "", ts }, ...forget(list, id)].slice(0, RECENT);
}

export const forget = (list, id) => list.filter(e => e.id !== id);

/** What a video that cannot be started yet is busy with; null once it can. `cues`: all that have arrived. */
export function preparing(info, cues) {
  if (info?.state === "ready" && info.video.length) return null;
  if (!info || info.state === "resolving" || !info.video.length) return "讀取影片中";
  if (!cues.length) return "翻譯首批字幕中";
  return !info.voice_note && !cues.some(c => c.voice) ? "合成配音中" : "即將完成";
}

/** Index of the last cue that has begun, -1 before the first. */
export function indexAt(cues, t) {
  let lo = 0, hi = cues.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (cues[mid].start <= t + 0.02) lo = mid + 1; else hi = mid;
  }
  return lo - 1;
}

/** The caption to show at `t`, or null. */
export function captionAt(cues, t) {
  const c = cues[indexAt(cues, t)];
  return c && t < c.end + HOLD ? c : null;
}

/** Cues whose voice should be loaded now. */
export function toLoad(cues, t, ahead = 15) {
  return cues.filter(c => c.voice && c.end > t && c.start < t + ahead);
}

/**
 * Where a voice of `length` seconds (already fitted to `speed`) goes.
 * Returns {delay, offset} in seconds of real time, "wait" if it is not due yet, or "skip" if it is over.
 * `busy`: real seconds until the voice before it has finished.
 */
export function place(cue, length, t, speed, busy = 0) {
  const until = (cue.start - t) / speed;
  if (until > HORIZON) return "wait";
  if (until >= -LATE) {
    const delay = Math.max(0, until, busy);
    return delay - until > 2 ? "skip" : { delay, offset: 0 };
  }
  const offset = -until;                         // jumped into the middle of it: go on from there
  if (busy > 0 || length - offset < REST) return "skip";
  return { delay: 0, offset };
}

/** Is the translation ready far enough? `held`: already waiting, so ask for more before going on. */
export function mustWait(t, readyUntil, duration, held) {
  if (duration && readyUntil >= duration - 0.6) return false;
  return readyUntil - t < (held ? 4 : 0.4);
}

const GIVE_UP = 20000, NUDGE = 8000;            // ms: better without a translation than not at all; ask the server again
const AGAIN = 2000;                             // ms between two requests to play
export const MAX_TRIES = 9, MAX_RELOADS = 3;    // after that only the viewer can help; nothing goes on for ever
const HEALTHY = 3;                              // seconds the picture must have run before the two begin anew
const FROZEN = 12000, LOADING = 20000, SLOWER = 8000;      // ms a picture stands still before it is loaded anew; more each time
const FROZEN_MOST = 96000;                      // ms, even if data still arrives
const SLEPT = 2000;                             // ms: more than that between two steps was sleep, which proves nothing

/**
 * Stops the picture until the translation is there, and sees to it that it moves again. Asking a video to play is not
 * enough: iOS may refuse, or accept and not move. So it is asked until `t` really changes, but only so many times; then
 * the viewer has to tap. Only for a viewer who wants to watch: whoever pauses calls reset(), and step() no more.
 *
 * step() is given the state of the player and returns what to do: "pause", "play", "report" (to the server),
 * "reload" (the video, at the same moment), "tap" (stop everything and ask the viewer) or "".
 * `loading`: the video has just been given its address and has no picture yet; `alive`: data for it is arriving;
 * `failed`: the player has reported an error.
 */
export class Keeper {
  constructor() { this.reset(); }

  /** Nothing is expected of the player: a new video, or the viewer has decided. */
  reset() {
    Object.assign(this, { state: "", why: "", since: 0, tried: 0, tries: 0, reloads: 0, at: NaN, from: NaN, moved: 0, last: 0, gaveUp: false, paused: false });
  }

  /** It is stopped, but not by the viewer, and will go on by itself. */
  get busy() { return this.state === "hold" || this.state === "resume"; }

  /** Only a tap helps, or helps sooner. */
  get needsTap() { return this.state === "tap" || (this.state === "resume" && this.paused && this.tries > 1); }

  /** It has just been asked to play at `t`. What has been tried before still counts. */
  resume(t, now) { Object.assign(this, { state: "resume", at: t, from: t, since: now, tried: now, moved: now, last: now }); }

  /** The viewer has gone to `t`, which is not the picture moving. */
  jump(t, now) { Object.assign(this, { at: t, from: t, moved: now, since: now }); }

  /** The end of trying. `why`: "play" if it does not begin, "load" if there is no picture. */
  giveUp(why) {
    Object.assign(this, { state: "tap", why });
    return "tap";
  }

  step({ t, ready, duration, paused, now, loading = false, alive = false, failed = false }) {
    if (this.state === "tap") return "";
    const gap = this.last ? now - this.last : 0;
    if (!this.last) this.moved = this.since = now;
    // Slow timers must not keep it from ever noticing, so each step counts, but for no more than SLEPT.
    const slept = Math.max(0, gap - SLEPT);
    this.moved += slept;
    this.since += slept;
    Object.assign(this, { last: now, paused });
    if (this.gaveUp && ready - t > 4) this.gaveUp = false;
    const must = !loading && !this.gaveUp && mustWait(t, ready, duration, this.state === "hold");
    if (this.state === "hold") {
      if (!must || now - this.since > GIVE_UP) {
        this.gaveUp = must;
        this.resume(t, now);
        return "play";
      }
      if (!paused) return "pause";               // somebody else has started it
      if (now - this.tried <= NUDGE) return "";
      this.tried = now;
      return "report";
    }
    if (!loading && !(Math.abs(t - this.at) <= 0.05)) {          // it moves, or has been moved
      if (paused || !(t > this.at && t - this.at < 0.0025 * gap + 0.5)) this.from = t;
      [this.at, this.moved] = [t, now];
      if (!paused) this.state = "";
      if (t - this.from > HEALTHY) this.tries = this.reloads = 0;
    }
    if (must && !paused && !this.busy) {
      Object.assign(this, { state: "hold", since: now, tried: now });
      return "pause";
    }
    const still = now - this.moved, most = failed ? 2 * AGAIN : (loading ? LOADING : FROZEN) + SLOWER * this.reloads;
    if (paused) {
      this.moved = now;
      if (this.state !== "resume" || now - this.tried < AGAIN) return "";
      if (this.tries >= MAX_TRIES) return this.giveUp("play");
    } else if (still > most && (failed || !alive || still > FROZEN_MOST)) {
      if (this.reloads >= MAX_RELOADS) return this.giveUp("load");
      this.reloads++;
      this.moved = now;
      return "reload";
    } else if (this.state !== "resume" || loading || this.tries >= MAX_TRIES || now - this.tried < AGAIN) return "";
    this.tried = now;
    this.tries++;
    return "play";
  }

  /** What the viewer is told. */
  label() {
    if (this.state === "hold") return "翻譯補讀中…";
    if (this.needsTap) return this.why === "load" ? "影片載入失敗，點一下畫面重新載入" : "請點一下畫面繼續播放";
    return this.last && this.last - this.moved > AGAIN || (this.state === "resume" && this.tries > 1) ? "影片載入中…" : "";
  }
}

/** The version in the address of our own files, from the page or from the address of a module. */
export const version = text => /\/(?:theater\/)?app\.js\?v=(\w+)/.exec(text)?.[1] || "";

/**
 * One report to the server at a time, but never one that keeps the next from being sent: iOS may freeze a request together
 * with the page and not finish it afterwards, and a server that hears nothing stops reading ahead.
 */
export class Reporter {
  constructor(limit = 8000, now = () => Date.now()) { Object.assign(this, { limit, now, turn: null, since: 0, patience: limit }); }

  /** An AbortController for a new report, or null while one is under way. `force`: do not wait for that one. */
  begin(force = false) {
    if (this.turn && !force && this.now() - this.since < this.patience) return null;
    // On a slow line every answer may take longer than that. Always giving up at the same moment would never hear one.
    if (this.turn && !force) this.patience = Math.min(2 * this.patience, 4 * this.limit);
    this.turn?.abort();
    this.since = this.now();
    return this.turn = new AbortController();
  }

  /** Is this still the report that counts? */
  valid(turn) { return this.turn === turn && !turn.signal.aborted; }
  end(turn) {
    if (this.turn !== turn) return;
    this.turn = null;
    this.patience = this.limit;
  }
  cancel() { this.turn?.abort(); this.turn = null; }
}

/** What a new job for the same video can mend: the server has restarted, or gave up on a connection. */
export const recoverable = code => ["failed_gone", "audio_interrupted", "stalled", "server_busy"].includes(code);

export function clock(t) {
  t = Math.max(0, Math.floor(t));
  const h = Math.floor(t / 3600), m = Math.floor(t / 60) % 60, s = String(t % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
}

/** Whether to offer picture in picture. `webkit` is Safari's answer, undefined elsewhere; before there is a picture it
 *  cannot tell, so the button stays. */
export function pipOffered(readyState, webkit, enabled) {
  return webkit === undefined ? Boolean(enabled) : readyState === 0 || webkit;
}
