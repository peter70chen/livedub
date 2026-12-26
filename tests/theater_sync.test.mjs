// node --test tests/theater_sync.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";
import { captionAt, clock, merge, mustWait, place, toLoad, preparing, RECENT, recall, remember, forget, pipOffered, Reporter, recoverable } from "../web/theater/sync.js";

const cues = [{ id: 1, start: 10, end: 13, voice: true }, { id: 2, start: 14, end: 16, voice: true }, { id: 3, start: 40, end: 42, voice: true }];

test("a caption appears with the first word and stays until the next one or a little longer", () => {
  assert.equal(captionAt(cues, 9.9), null);
  assert.equal(captionAt(cues, 10).id, 1);
  assert.equal(captionAt(cues, 13.5).id, 1);
  assert.equal(captionAt(cues, 14).id, 2);
  assert.equal(captionAt(cues, 25), null);
});

test("a voice begins exactly with its cue, at any playback speed", () => {
  assert.equal(place(cues[0], 3, 8, 1), "wait");
  assert.deepEqual(place(cues[0], 3, 9.5, 1), { delay: 0.5, offset: 0 });
  assert.deepEqual(place(cues[0], 1.5, 9, 2), { delay: 0.5, offset: 0 });
});

test("after a jump into the middle it goes on from there", () => {
  assert.deepEqual(place(cues[0], 3, 12, 1), { delay: 0, offset: 2 });
  assert.deepEqual(place(cues[0], 1.5, 12, 2), { delay: 0, offset: 1 });
  assert.equal(place(cues[0], 3, 12.8, 1), "skip");
});

test("two voices never overlap", () => {
  assert.deepEqual(place(cues[1], 2, 14, 1, 0.4), { delay: 0.4, offset: 0 });
  assert.equal(place(cues[1], 2, 14, 1, 2.5), "skip");
});

test("only what is near is loaded", () => {
  assert.deepEqual(toLoad(cues, 12).map(c => c.id), [1, 2]);
});

test("playback waits for the translation, and not at the end", () => {
  assert.equal(mustWait(10, 30, 100, false), false);
  assert.equal(mustWait(29.8, 30, 100, false), true);
  assert.equal(mustWait(29.8, 32, 100, true), true);
  assert.equal(mustWait(99.8, 100, 100, false), false);
});

test("news replace and stay sorted", () => {
  const out = merge(cues, [{ id: 4, start: 12, end: 13 }, { id: 2, start: 14, end: 16, voice: false }]);
  assert.deepEqual(out.map(c => c.id), [1, 4, 2, 3]);
  assert.equal(out[2].voice, false);
  assert.equal(clock(3723), "1:02:03");
});

test("the wait before playing names what is being done, and ends when the video can start", () => {
  const info = (state, video = ["sd"], voice_note = "") => ({ state, video, voice_note });
  assert.equal(preparing(null, []), "讀取影片中");
  assert.equal(preparing(info("resolving", []), []), "讀取影片中");
  assert.equal(preparing(info("preparing"), []), "翻譯首批字幕中");
  assert.equal(preparing(info("preparing"), [{ voice: false }]), "合成配音中");
  assert.equal(preparing(info("preparing", ["sd"], "off"), [{ voice: false }]), "即將完成");
  assert.equal(preparing(info("ready", []), [{ voice: true }]), "讀取影片中");
  assert.equal(preparing(info("ready"), [{ voice: true }]), null);
});

const A = "aaaaaaaaaaa", B = "bbbbbbbbbbb";

test("watched videos: newest first, each once, and a known title stays", () => {
  let list = remember(remember([], A, "", 1), B, "Bee", 2);
  assert.deepEqual(list.map(e => [e.id, e.title]), [[B, "Bee"], [A, ""]]);
  list = remember(list, A, "Ay", 3);
  assert.deepEqual(list.map(e => [e.id, e.title, e.ts]), [[A, "Ay", 3], [B, "Bee", 2]]);
  assert.equal(remember(list, A, "", 4)[0].title, "Ay");
  assert.equal(list[0].url, `https://youtu.be/${A}`);
  assert.deepEqual(forget(list, A).map(e => e.id), [B]);
  assert.equal(remember(list, "../../x", "no", 5), list);
});

test("watched videos: no more than the limit, and damaged storage is an empty list", () => {
  let list = [];
  for (let i = 0; i < RECENT + 5; i++) list = remember(list, String(i).padStart(11, "0"), `v${i}`, i);
  assert.equal(list.length, RECENT);
  assert.equal(list[0].title, `v${RECENT + 4}`);
  assert.deepEqual(recall(JSON.stringify(list)), list);
  for (const text of [null, "", "{", "{}", "7", '[null, {"id": "short"}]']) assert.deepEqual(recall(text), []);
  assert.equal(recall(JSON.stringify([{ id: A, title: "t", url: "javascript:alert(1)" }]))[0].url, `https://youtu.be/${A}`);
});

test("picture in picture is hidden only where it cannot work", () => {
  assert.equal(pipOffered(0, undefined, true), true);        // Chrome, Edge
  assert.equal(pipOffered(4, undefined, false), false);      // switched off
  assert.equal(pipOffered(4, undefined, undefined), false);  // Firefox
  assert.equal(pipOffered(4, true, true), true);             // Safari
  assert.equal(pipOffered(0, false, true), true);            // Safari, no picture yet: cannot tell
  assert.equal(pipOffered(4, false, true), false);           // iPhone Home Screen app
});

test("one report at a time, and one that never ends does not stop the next", () => {
  let now = 0;
  const r = new Reporter(8000, () => now), frozen = r.begin();
  now = 7999;
  assert.equal(r.begin(), null);
  now = 8000;                                    // the request was frozen with the page: the position is sent again
  const next = r.begin();
  assert.ok(next && frozen.signal.aborted && !next.signal.aborted);
  assert.equal(r.valid(frozen), false);          // an answer to it that still arrives is ignored
  r.end(frozen);                                 // and its end is not the end of the new one
  assert.equal(r.valid(next), true);
  assert.equal(r.begin(), null);
  r.end(next);
  assert.ok(r.begin());
});

test("back from the lock screen the position is reported at once", () => {
  const r = new Reporter(8000, () => 0), old = r.begin(), now = r.begin(true);
  assert.ok(old.signal.aborted && r.valid(now));
  r.cancel();
  assert.ok(now.signal.aborted && r.begin());
});

test("only what a new job can mend is tried again", () => {
  for (const code of ["failed_gone", "audio_interrupted", "stalled", "server_busy"]) assert.equal(recoverable(code), true);
  for (const code of ["quota", "youtube_unavailable", "live_not_supported", ""]) assert.equal(recoverable(code), false);
});
