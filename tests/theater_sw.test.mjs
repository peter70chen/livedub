import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const ORIGIN = "https://dub.example.com";

function load(windows) {
  const on = {}, did = { shown: [], opened: [], posted: [], focused: 0 };
  const self = {
    location: new URL(ORIGIN + "/theater/sw.js"),
    addEventListener: (name, fn) => { on[name] = fn; },
    skipWaiting() {},
    registration: { showNotification: async (title, options) => did.shown.push({ title, ...options }) },
    clients: {
      claim() {},
      openWindow: async url => did.opened.push(url),
      matchAll: async () => windows.map(path => ({
        url: ORIGIN + path, postMessage: m => did.posted.push(m), focus: async () => did.focused++,
      })),
    },
  };
  vm.runInNewContext(readFileSync(new URL("../web/theater/sw.js", import.meta.url), "utf8"), { self, URL });
  const fire = async (name, event) => {
    let done;
    on[name]({ preventDefault() {}, waitUntil: p => { done = p; }, ...event });
    await done;
  };
  return { fire, did };
}

const tapped = url => ({ notification: { data: { url }, close() {} } });

test("a push shows the one sentence, whatever it carries", async () => {
  const { fire, did } = load([]);
  await fire("push", { data: { json: () => ({ url: "/theater?url=a&job=b" }) } });
  await fire("push", { data: null });
  assert.deepEqual(did.shown.map(n => [n.title, n.body, n.data.url]), [
    ["LiveDub", "LiveDub 已開始準備，點此前往", "/theater?url=a&job=b"],
    ["LiveDub", "LiveDub 已開始準備，點此前往", "/theater"],
  ]);
});

test("a tap tells the open page, or opens one", async () => {
  const open = load(["/theater#job=1"]);
  await open.fire("notificationclick", tapped("/theater?url=a&job=b"));
  assert.equal(JSON.stringify(open.did.posted), JSON.stringify([{ type: "open", url: ORIGIN + "/theater?url=a&job=b" }]));
  assert.deepEqual([open.did.focused, open.did.opened.length], [1, 0]);

  const closed = load([]);
  await closed.fire("notificationclick", tapped("/theater?url=a&job=b"));
  await closed.fire("notificationclick", tapped("https://elsewhere.example/x"));
  assert.deepEqual(closed.did.opened, [ORIGIN + "/theater?url=a&job=b", ORIGIN + "/theater"]);
});
