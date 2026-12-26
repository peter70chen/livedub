"""scripts/tunnel.sh with stand-ins for tailscale, launchctl and cloudflared. Nothing real is changed."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "scripts/tunnel.sh"
OURS, OTHER = "http://127.0.0.1:18790", "http://127.0.0.1:8080"
TAILSCALE = """#!/usr/bin/python3
import json, os, sys
path, a = os.environ["STATE"], sys.argv[1:]
d = json.load(open(path))
if d.get("down"): sys.exit("not running")
if a[0] == "status": print(json.dumps({"Self": {"DNSName": "mac.example.ts.net."}})); sys.exit()
if a[1] == "status": print(json.dumps(d)); sys.exit()
port = next(x for x in a if x.startswith("--https=")).split("=")[1]
site = "mac.example.ts.net:" + port
if a[-1] == "off":
    if site not in d["Web"]: sys.exit("handler does not exist")
    if a[0] == "funnel": d["AllowFunnel"].pop(site, None)
    else: del d["Web"][site], d["TCP"][port]
else:
    d["TCP"][port], d["Web"][site] = {"HTTPS": True}, {"Handlers": {"/": {"Proxy": a[-1]}}}
    if a[0] == "funnel": d["AllowFunnel"][site] = True
json.dump(d, open(path, "w"))
"""
CLOUDFLARED = """#!/bin/sh
case "$*" in *list*) echo '[{"id":"t1"}]';; esac
"""


class TunnelTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for d in ("run", "bin", "logs", ".cloudflared"):
            (self.root / d).mkdir()
        for name, text in (("bin/tailscale", TAILSCALE), ("bin/cloudflared", CLOUDFLARED), ("ytt", "#!/bin/sh\n"),
                           ("bin/launchctl", '#!/bin/sh\necho "$@" >> "$STATE.launchctl"\n')):
            (self.root / name).write_text(text)
            (self.root / name).chmod(0o755)
        for name in ("cert.pem", "t1.json"):
            (self.root / ".cloudflared" / name).touch()
        self.conf, self.state = self.root / "run/service.json", self.root / "state"
        self.agent = self.root / "Library/LaunchAgents/org.livedub.tunnel.plist"
        self.conf.write_text(json.dumps({"gateway_port": 18790, "kept": [1]}))
        self.publish({})

    def publish(self, ports, **more):
        self.state.write_text(json.dumps({
            "TCP": {str(p): {"HTTPS": True} for p in ports}, "AllowFunnel": {},
            "Web": {f"mac.example.ts.net:{p}": {"Handlers": {"/": {"Proxy": to}}} for p, to in ports.items()}, **more}))

    def tunnel(self, *args, ok=True):
        env = {"PATH": f"{self.root}/bin:/usr/bin:/bin", "HOME": str(self.root), "ROOT": str(self.root), "STATE": str(self.state), "YES": "1"}
        r = subprocess.run(["bash", str(SCRIPT), *args], env={**os.environ, **env}, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        d = json.loads(self.state.read_text())
        self.assertEqual({k.split(":")[1] for k in d["Web"]}, set(d["TCP"]))
        return ({int(k.split(":")[1]): v["Handlers"]["/"]["Proxy"] for k, v in d["Web"].items()},
                [int(k.split(":")[1]) for k in d["AllowFunnel"]], json.loads(self.conf.read_text()).get("public_url"))

    def test_only_one_way_in_at_a_time_and_none_after_off(self):
        url = "https://mac.example.ts.net:8443"
        self.assertEqual(self.tunnel("funnel"), ({8443: OURS}, [8443], url))
        self.assertEqual(self.tunnel("tailnet"), ({8443: OURS}, [], url))          # no longer public
        self.assertEqual(self.tunnel("funnel")[1], [8443])
        self.assertEqual(self.tunnel("cloudflare", "dub.example.com"), ({}, [], "https://dub.example.com"))
        self.assertTrue(self.agent.exists())
        self.assertEqual(self.tunnel("tailnet")[0], {8443: OURS})
        self.assertFalse(self.agent.exists())
        self.assertIn("bootout", (self.root / "state.launchctl").read_text().splitlines()[-1])
        self.tunnel("funnel")
        self.assertEqual(self.tunnel("off"), ({}, [], None))
        self.assertEqual(json.loads(self.conf.read_text()), {"gateway_port": 18790, "kept": [1]})

    def test_services_of_other_programs_are_left_alone(self):
        self.publish({443: OTHER, 8443: OTHER})
        self.assertEqual(self.tunnel("funnel"), ({443: OTHER, 8443: OTHER, 10000: OURS}, [10000], "https://mac.example.ts.net:10000"))
        self.assertEqual(self.tunnel("off"), ({443: OTHER, 8443: OTHER}, [], None))
        self.publish({8443: OTHER, 10000: OTHER})
        self.assertEqual(self.tunnel("tailnet", ok=False), ({8443: OTHER, 10000: OTHER}, [], None))

    def test_closed_even_if_the_gateway_port_has_changed(self):
        self.tunnel("funnel")
        c = json.loads(self.conf.read_text())
        self.conf.write_text(json.dumps({**c, "gateway_port": 18799}))
        self.assertEqual(self.tunnel("off"), ({}, [], None))

    def test_off_does_not_claim_success_when_it_cannot_tell(self):
        self.tunnel("funnel")
        self.publish({8443: OURS}, down=True)
        self.assertIsNotNone(self.tunnel("off", ok=False)[2])
        self.conf.write_text(json.dumps({"gateway_port": 18790}))
        self.tunnel("off")                       # never used Tailscale, so it does not matter


if __name__ == "__main__":
    unittest.main()
