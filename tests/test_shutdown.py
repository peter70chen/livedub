"""The worker is stopped by a signal. Nothing it has started may stay."""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
WORKER = """
import asyncio, os, sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from server import gateway, theater, worker
from server.guard import Guard
from tests.fakes import FakeEngine, LevelVad
from tests.test_core import FakeMac
root = Path(sys.argv[1])

class Endless:
    folder = root / 'video'
    id, title, language, file, sound, direct, playable, duration = "x", "", "en", None, {}, {}, True, 60.0
    async def resolve(self): await theater.run("/bin/sh", "-c", f"sleep 60 & echo $! > {root}/child; wait", timeout=60)

def listening(event, **more):
    if event == "gateway_listening":
        j = theater.Job(w[0], Endless(), "j", "owner", "i", False)
        w[0].gateway.jobs["j"] = j
        j.start()
w, make = [], worker.Worker
def remember(*a, **k):
    w.append(make(*a, **k))
    return w[0]
with mock.patch.multiple(worker, Engine=lambda *a, **k: FakeEngine(), Silero=lambda *a: LevelVad(), Worker=remember, log=listening,
                         Guard=lambda: Guard(FakeMac(), pids=lambda: [1])):
    code = asyncio.run(worker.serve(SimpleNamespace(models=root / "models", mt="", root=root), os.open(os.devnull, os.O_WRONLY)))
(root / "code").write_text(str(code))
os._exit(0)
"""


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


@unittest.skipUnless(sys.platform == "linux", "needs /proc")
class ShutdownTests(unittest.TestCase):
    def begin(self, root, port):
        (root / "run").mkdir(exist_ok=True)
        (root / "run/service.json").write_text(json.dumps({"gateway_port": port}))
        (root / "child").unlink(missing_ok=True)
        p = subprocess.Popen([sys.executable, "-c", WORKER, str(root)], cwd=ROOT, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdin.close(), p.stderr.close()))
        end = time.monotonic() + 15
        while not ((root / "child").exists() and (root / "child").read_text().strip()):
            self.assertIsNone(p.poll(), p.poll() is not None and p.stderr.read().decode())
            self.assertLess(time.monotonic(), end)
            time.sleep(0.02)
        return p, int((root / "child").read_text())

    def test_signal_and_lost_relay_end_children_and_free_the_port(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for leave in (lambda p: p.send_signal(signal.SIGTERM), lambda p: p.stdin.close()):
                (root / "code").unlink(missing_ok=True)
                p, child = self.begin(root, port)
                self.assertTrue(alive(child))
                leave(p)
                self.assertEqual(p.wait(6), 0, p.stderr.read().decode())
                self.assertEqual((root / "code").read_text(), "0")
                self.assertFalse(alive(child))


if __name__ == "__main__":
    unittest.main()
