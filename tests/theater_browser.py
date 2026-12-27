"""Optional integration check. Run python -m tests.theater_browser [output-directory] with Playwright and Chrome."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from server.gateway import Gateway
from server.theater import Job
from tests.fakes import Bench, FakeEngine
from tests.test_theater import FakeMedia, talk

DESKTOP = [(1280, 800), (1280, 720), (1100, 680), (1024, 680), (1024, 640)]
MOBILE = [(402, 874), (440, 956), (390, 844), (820, 820), (720, 900), (900, 720), (874, 402), (956, 440)]


async def layout(page, output):
    for width, height in DESKTOP + MOBILE:
        await page.set_viewport_size({"width": width, "height": height})
        if height < 520:
            await expect(page.locator(".dock")).to_be_hidden()
            await expect(page.locator("#stage-voice")).to_be_visible()
            assert await page.evaluate("document.documentElement.scrollWidth === innerWidth && document.documentElement.scrollHeight === innerHeight")
            print(f"{width}×{height} landscape player fits")
            continue
        await expect(page.locator("#summarize")).to_be_visible()
        overflow = await page.evaluate("""() => {
          const nodes = document.querySelectorAll("html, body, #player, .left, .dock, .mix, .options, .transcript-tools");
          return Math.max(...Array.from(nodes, n => Math.max(n.scrollWidth-n.clientWidth, n.scrollHeight-n.clientHeight)));
        }""")
        print(f"{width}×{height} overflow {overflow}px")
        boxes = {key: await page.locator(key).bounding_box() for key in (
            "#find", "#summarize", "#original", "#dub", "#voice-on", "#duck", "#player-voice", "#speed", ".options .fontsize")}
        for row in (("#find", "#summarize"), ("#original", "#dub", "#voice-on", "#duck"),
                    ("#player-voice", "#speed", ".options .fontsize")):
            items = [boxes[k] for k in row]
            assert max(b["y"] for b in items) < min(b["y"] + b["height"] for b in items), boxes
            assert all(a["x"] + a["width"] < b["x"] for a, b in zip(items, items[1:])), boxes
        assert boxes["#duck"]["y"] < boxes["#speed"]["y"]
        assert all(40 <= boxes[k]["width"] <= 116 for k in ("#original", "#dub")), boxes
        if width in (402, 820) or (width, height) == DESKTOP[0]:
            name = "desktop-layout" if width == 1280 else f"mobile-{width}"
            await page.screenshot(path=output / f"{name}.png")
        assert overflow == 0
        if width >= 1000:
            assert (await page.locator("#original-text").bounding_box())["y"] == boxes["#player-voice"]["y"]


async def exercise(page, url, job, root, output):
    errors = []
    page.on("pageerror", lambda error: errors.append(error))
    await page.goto(f"{url}/theater#job={job.id}")
    await expect(page.locator("#lines li")).to_have_count(6)
    await layout(page, output)
    await page.set_viewport_size({"width": 402, "height": 874})
    await page.fill("#find", "第一")
    await page.click("#summarize")
    status = page.locator("#summary-status")
    await expect(status).to_contain_text("42%")
    assert not (root / "prompt").exists()
    await page.click("#summary-partial")
    await expect(status).to_contain_text("僅總結")
    await expect(page.locator("#summary-text")).to_contain_text("<img src=x>")
    await expect(page.locator("#summary-text img")).to_have_count(0)
    await page.click("#summary-close")
    await page.click("#summarize")
    await expect(status).to_contain_text("42%")
    job.timeline.add(99, 100, "End", "片尾")
    job.timeline.cover(42, 100)
    await expect(status).to_contain_text("完整逐字稿", timeout=8000)
    await expect(page.locator("#export-obsidian")).to_be_visible(timeout=8000)
    assert "[01:39] 片尾" in (root / "prompt").read_text()
    await expect(page.locator("#summary-text")).to_contain_text("回顧主要發現")
    await page.screenshot(path=output / "summary.png")
    await page.click("#export-obsidian")
    feedback = page.locator("#summary-feedback")
    await expect(feedback).to_contain_text("config.local.json")
    async with page.expect_download() as download:
        await page.click("#download-markdown")
    markdown = (await (await download.value).path()).read_text()
    await page.click("#copy-markdown")
    await expect(feedback).to_contain_text("已複製")
    assert await page.evaluate("navigator.clipboard.readText()") == markdown
    await page.click("#summary-close")
    await page.set_viewport_size({"width": 1280, "height": 800})
    await page.click("#summarize")
    await expect(page.locator("#export-obsidian")).to_be_visible(timeout=1200)
    config = root / "config.local.json"
    vault = root / "vault"
    config.write_text(json.dumps({**json.loads(config.read_text()), "obsidian_dir": str(vault),
                                  "obsidian_subfolder": "YouTube 總結"}))
    await page.click("#export-obsidian")
    await expect(feedback).to_contain_text("已匯入 Obsidian：YouTube 總結/")
    note, = vault.rglob("*.md")
    assert note.parent == vault / "YouTube 總結" and "觀星入門-第一集" in note.name
    assert note.read_text() == markdown and "## 影片總結" in markdown and "tags:\n  - YouTube\n  - LiveDub" in markdown
    (root / "prompt").unlink()
    await page.click("#summary-refresh")
    await expect(page.locator("#export-obsidian")).to_be_visible()
    assert (root / "prompt").exists()
    assert not errors, errors


async def main(root, output):
    output.mkdir(parents=True, exist_ok=True)
    (root / "run").mkdir()
    script = """import sys
from pathlib import Path
text = sys.stdin.read()
Path(sys.argv[1]).write_text(text)
print("重點整理\\n\\n[00:00] 介紹觀測方法，選好地點後讓眼睛適應黑暗，再找出北方的星座。\\n[01:39] 回顧主要發現。"
      if "片尾" in text else "部分摘要：先選擇觀測地點，再讓眼睛適應黑暗，從北方的星座開始觀察並記下天空的變化。<img src=x>")
"""
    (root / "config.local.json").write_text(json.dumps({"gemini_cmd": [sys.executable, "-c", script, str(root / "prompt")]}))
    bench = Bench(FakeEngine())
    gateway = Gateway(bench.worker, root, {"gateway_port": 1})
    invite, code = gateway.store.create(tier="owner")
    media = FakeMedia(talk(1))
    media.title, media.duration = '觀星入門 / 第一集：如何開始觀測夜空', 100
    media.file = media.folder / "video.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=0x10151f:s=640x360:d=1",
                    "-c:v", "libx264", str(media.file)], check=True)
    job = Job(bench.worker, media, "0123456789abcdef", gateway._key(invite), invite.id, False, state="ready")
    gateway.jobs[job.id] = job
    job.timeline.cover(0, 42)
    for i, line in enumerate(["第一步是選定觀測地點。", "讓眼睛慢慢適應黑暗。", "從北方的星座開始。", "留意星星的亮度。", "接著找出銀河的位置。", "記下天空的變化。"]):
        job.timeline.add(i * 7, i * 7 + 6, "Observing the night sky", line)
    try:
        async with TestServer(gateway.app()) as server, async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome")
            page = await browser.new_page(permissions=["clipboard-read", "clipboard-write"])
            url = str(server.make_url("")).rstrip("/")
            await page.request.post(url + "/api/v1/pair", data={"invite_code": code})
            await exercise(page, url, job, root, output)
            await browser.close()
    finally:
        await job.close()
        bench.worker.scheduler.stop()
        bench.worker.thread.join(2)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ):
        for key in ("GEMINI_CMD", "OBSIDIAN_DIR", "OBSIDIAN_SUBFOLDER"):
            os.environ.pop("LIVEDUB_" + key, None)
        asyncio.run(main(Path(directory), Path(sys.argv[1]) if len(sys.argv) > 1 else Path(directory)))
