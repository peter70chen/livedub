"""The 16 GiB bound: reservations, the 50 ms watch, peaks between readings, a second VM."""
import subprocess
import sys
import textwrap
import time
import unittest

import numpy as np

from server.guard import Guard, count_tart_vms
from server.memory import CAP, GIB, Budget, OutOfBudget, Watch
from tests.fakes import Bench, Client, FakeEngine, tone
from tests.test_core import FakeMac


class Meter:
    def __init__(self, gib): self.gib = gib
    def __call__(self): return int(self.gib * GIB)


class BudgetTests(unittest.TestCase):
    def test_room_is_booked_before_anything_is_loaded(self):
        m = Meter(3.0); b = Budget(m)
        self.assertTrue(b.reserve("mt"))                      # 3.0 + 7.8
        self.assertTrue(b.reserve("qwen"))                    # + 3.5 = 14.3, nothing allocated yet
        self.assertFalse(b.reserve("mt_8bit"))
        self.assertFalse(b.fits(2.0))
        b.done("qwen")
        self.assertTrue(b.fits(2.0))

    def test_growth_while_loading_is_not_counted_twice(self):
        m = Meter(3.0); b = Budget(m)
        b.reserve("mt"); b.begin("mt")
        m.gib = 10.0                                          # 7.0 of 7.8 has arrived
        self.assertTrue(b.reserve("qwen"))                    # 10.0 + 0.8 + 3.5 + 0.8
        m.gib = 10.5; b.done("mt")
        b.begin("qwen")
        m.gib = 13.9; b.done("qwen")
        self.assertTrue(b.fits(0.8))
        m.gib = 15.6
        self.assertFalse(b.fits(0.8))

    def test_loading_checks_again(self):
        m = Meter(7.0); b = Budget(m)
        self.assertTrue(b.reserve("qwen"))
        m.gib = 13.0                                          # something else grew meanwhile
        with self.assertRaises(OutOfBudget):
            b.begin("qwen")
        self.assertTrue(b.fits(2.5))                          # the booking is gone


class WatchTests(unittest.TestCase):
    def readings(self, *gib):
        it, over = iter(gib), []
        w = Watch(Budget(lambda: int(next(it) * GIB)), over.append)
        n = 0
        while n < len(gib) and w.check():
            n += 1
        return n, over

    def test_first_reading_above_the_cap_acts(self):
        self.assertEqual(self.readings(8, 15.9, 16.0, 13), (4, []))
        n, over = self.readings(8, 16.1, 8, 8)                # a spike of a single reading
        self.assertEqual((n, len(over)), (1, 1))
        n, over = self.readings(8, 9, 16.1, 16.1, 16.1)       # sustained: no ten chances
        self.assertEqual((n, len(over)), (2, 1))

    def test_speaking_with_the_default_models_stays_below_the_unload_line(self):
        from server.guard import FOOTPRINT_UNLOAD
        self.assertGreater(FOOTPRINT_UNLOAD, 11.8 * GIB)     # measured peak while speaking, ASR 1.7B
        self.assertLess(FOOTPRINT_UNLOAD, CAP)

    def test_guard_agrees_on_the_first_poll(self):
        mac = FakeMac(); now = [0.0]
        g = Guard(mac, pids=lambda: [1], clock=lambda: now[0])
        self.assertFalse(g.poll().fatal)
        mac.fp, now[0] = int(16.1 * GIB), 1.0
        self.assertTrue(g.poll().fatal)

    def test_peak_between_two_readings_is_corrected_once(self):
        mac = FakeMac(); now = [0.0]
        g = Guard(mac, pids=lambda: [1], clock=lambda: now[0])
        g.poll()
        mac.top, now[0] = int(16.3 * GIB), 1.0                # already gone, only the kernel saw it
        r = g.poll()
        self.assertEqual((r.reason, r.unload, r.fatal), ("memory", True, False))
        for now[0] in range(2, 14):
            r = g.poll()
        self.assertEqual((r.reason, r.heavy), (None, "memory"))   # the heavy voice stays off longer


@unittest.skipUnless(sys.platform == "darwin", "reads the macOS kernel's accounting")
class RealMemoryTests(unittest.TestCase):
    """Real allocations against a cap just above this process, so that the test needs 300 MB, not 16 GiB."""
    HEAD = """
        import os, sys, time, numpy as np
        from server.guard import Guard, Mac
        from server.memory import Budget, Watch
        mac = Mac(); me = os.getpid(); MB = 1 << 20
        cap = mac.footprint(me) + 150 * MB
    """

    def run_child(self, body):
        code = textwrap.dedent(self.HEAD) + textwrap.dedent(body)
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)

    def test_sustained_excess_ends_the_process_at_once(self):
        r = self.run_child("""
            t = [0.0]
            def over(n): print("over", round(time.monotonic() - t[0], 3), flush=True); os._exit(5)
            Watch(Budget(lambda: mac.footprint(me), cap), over).start()
            time.sleep(0.2); t[0] = time.monotonic()
            x = np.ones(300 * MB, np.uint8)
            time.sleep(3); print("still alive")
        """)
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertLess(float(r.stdout.split()[1]), 0.5)

    def test_short_peak_is_found_afterwards(self):
        r = self.run_child("""
            import server.guard as G
            G.CAP = cap
            g = Guard(mac, pids=lambda: [me])
            assert g.poll().reason != "memory"
            import mmap                                   # given back to the kernel at once, unlike malloc
            x = mmap.mmap(-1, 300 * MB)
            for _ in range(300): x.write(b'x' * MB)
            x.close()
            now = mac.footprint(me)
            r = g.poll()
            print(now < cap, r.peak > cap, r.reason, r.unload)
        """)
        self.assertEqual(r.stdout.split(), ["True", "True", "memory", "True"], r.stderr)


class SecondVmTests(unittest.IsolatedAsyncioTestCase):
    ONE = "/opt/homebrew/Cellar/tart/2.43.0/libexec/tart.app/Contents/MacOS/tart run some-vm --no-graphics\n"

    def test_counting(self):
        noise = "/bin/zsh -c tart run x\ntart list\n/System/x/StartupDisk start run\ngrep tart run\n"
        self.assertEqual(count_tart_vms(noise + self.ONE), 1)
        self.assertEqual(count_tart_vms(self.ONE + noise + "tart run ff-build\n"), 2)

    async def test_captions_only_with_the_reason_from_the_start(self):
        mac = FakeMac(); mac.vms = 2
        g = Guard(mac, pids=lambda: [1])
        b = Bench()
        try:
            b.worker.apply(g.poll())                          # what serve() does before the first client
            c = Client(b, 1)
            await b.ready(c, mode="voice", voice="kokoro")
            self.assertEqual(c.of("voice.suspended")[0]["reason"], "second_vm")
            self.assertFalse([x for x in b.engine.calls if x[0] == "load_voice"])
            c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
            await b.until(lambda: c.of("tts.cancel"))
            self.assertTrue(c.of("caption.final"))
            self.assertFalse(c.audio)
        finally:
            b.worker.scheduler.stop()


class WorkerBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def bench(self, gib, **kw):
        self.m = Meter(gib)
        self.b = Bench(budget=Budget(self.m), **kw)
        self.addCleanup(self.b.worker.scheduler.stop)
        return self.b

    async def test_no_admission_without_room_for_the_models(self):
        b = await self.bench(8.0)
        c = Client(b, 1); c.start()
        self.assertEqual((c.events[0]["code"], c.events[0]["reason"]), ("busy", "memory"))

    async def test_voice_without_room_becomes_captions_with_reason(self):
        b = await self.bench(0.5)
        a = Client(b, 1); await b.ready(a)
        a.send(type="session.stop", sid=a.sid, epoch=1)
        self.m.gib = 12.5
        c = Client(b, 2); await b.ready(c, mode="voice", voice="qwen")
        self.assertEqual(c.of("voice.unavailable")[0]["reason"], "memory")
        self.assertFalse([x for x in b.engine.calls if x[0] == "load_voice"])
        c.send(type="session.stop", sid=c.sid, epoch=1)
        d = Client(b, 3); await b.ready(d, mode="voice", voice="kokoro")
        self.assertEqual(d.of("session.ready")[0]["voice"], "kokoro")      # the light one still fits

    async def test_tight_memory_finishes_the_sentence_then_gives_up_the_voice(self):
        b = await self.bench(0.5, engine=FakeEngine(delay=0.05, chunks=5))
        b.engine.script[0.5] = ["one is here.", "two is here."]
        c = Client(b, 1); await b.ready(c, mode="voice", voice="kokoro")
        c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        await b.until(lambda: c.of("tts.begin"))
        self.m.gib = 15.4                                     # a caption fits, a new sentence does not
        c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        await b.until(lambda: c.of("tts.cancel"))
        self.assertEqual(c.of("tts.end")[0]["samples"], 5 * int(24000 * 0.32))
        self.assertEqual((c.of("tts.cancel")[0]["segment"], c.of("tts.cancel")[0]["code"]), (2, "memory"))
        self.assertEqual(len(c.of("caption.final")), 2)
        calls = [x[0] for x in b.engine.calls]
        self.assertLess(calls.index("trim"), calls.index("unload_voice"))
        self.m.gib = 15.8
        c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        await b.until(lambda: c.of("segment.rejected"))
        self.assertEqual(c.of("segment.rejected")[0]["code"], "memory")


if __name__ == "__main__":
    unittest.main()
