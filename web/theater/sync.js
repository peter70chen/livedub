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

/**
 * One report to the server at a time, but never one that keeps the next from being sent: iOS may freeze a request together
 * with the page and not finish it afterwards, and a server that hears nothing stops reading ahead.
 */
export class Reporter {
  constructor(limit = 8000, now = () => Date.now()) { Object.assign(this, { limit, now, turn: null, since: 0 }); }

  /** An AbortController for a new report, or null while one is under way. `force`: do not wait for that one. */
  begin(force = false) {
    if (this.turn && !force && this.now() - this.since < this.limit) return null;
    this.turn?.abort();
    this.since = this.now();
    return this.turn = new AbortController();
  }

  /** Is this still the report that counts? */
  valid(turn) { return this.turn === turn && !turn.signal.aborted; }
  end(turn) { if (this.turn === turn) this.turn = null; }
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
