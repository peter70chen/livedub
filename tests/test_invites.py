import stat
import tempfile
import unittest
from pathlib import Path

from server.invites import DAY, GUEST, OWNER, InviteStore, Refused, normalize


class InviteTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.now, self.ended = 1_800_000_000.0, []
        self.path = Path(folder.name) / "invites.json"
        self.s = self.open()

    def open(self):
        return InviteStore(self.path, lambda: self.now, lambda i, why: self.ended.append((i.id, why)))

    def refused(self, code, peer="1.1.1.1"):
        with self.assertRaises(Refused) as e:
            self.s.exchange(code, "Mac", peer)
        return str(e.exception)

    def test_code_format_and_typing_mistakes(self):
        _, code = self.s.create("小明")
        self.assertRegex(code, r"^LD-[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$")
        self.assertEqual(normalize(" ld-oil0abcd "), "LD-0110-ABCD")
        for bad in ("LD-UUUU-AAAA", "LD-123-4567", "12345678", ""):
            self.assertIsNone(normalize(bad))

    def test_one_code_one_device(self):
        i, code = self.s.create()
        _, token = self.s.exchange(code.lower(), "Mac\n", "1.1.1.1")
        self.assertEqual((self.s.authenticate(token).id, i.device), (i.id, "Mac"))
        self.assertEqual(self.refused(code), "invalid_invite")

    def test_nothing_secret_is_stored(self):
        _, code = self.s.create()
        _, token = self.s.exchange(code, "Mac", "1.1.1.1")
        text = self.path.read_text()
        self.assertNotIn(token, text)
        self.assertNotIn(code, text)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertIsNotNone(self.open().authenticate(token))         # after a restart

    def test_revocation_by_code_or_id_is_immediate(self):
        for by_code in (True, False):
            i, code = self.s.create()
            _, token = self.s.exchange(code, "Mac", "1.1.1.1")
            self.assertIs(self.s.revoke(code if by_code else i.id), i)
            self.assertIsNone(self.s.authenticate(token))
            self.assertEqual(self.ended[-1], (i.id, "revoked"))
            self.assertIsNone(self.s.revoke(i.id))

    def test_expiry_ends_code_and_access(self):
        _, unused = self.s.create(days=1)
        i, code = self.s.create(days=1)
        _, token = self.s.exchange(code, "Mac", "1.1.1.1")
        self.now += DAY + 1
        self.assertIsNone(self.s.authenticate(token))
        self.assertEqual(self.refused(unused), "invalid_invite")
        self.s.sweep()
        self.assertIn((i.id, "expired"), self.ended)

    def test_owner_code_is_short_lived_but_the_device_stays(self):
        _, code = self.s.create(tier=OWNER)
        _, token = self.s.exchange(code, "iPhone", "1.1.1.1")
        self.now += 90 * DAY
        self.s.sweep()
        self.assertEqual(self.s.authenticate(token).tier, OWNER)

    def test_guessing_is_limited_per_peer_and_overall(self):
        _, code = self.s.create()
        for _ in range(5):
            self.assertEqual(self.refused("LD-0000-0000"), "invalid_invite")
        self.assertEqual(self.refused(code), "rate_limited")
        self.now += 61
        for _ in range(5):
            self.refused("LD-0000-0000")
        self.now += 61
        self.assertEqual(self.refused(code), "rate_limited")          # ten wrong ones: an hour
        for n in range(30):
            self.refused("LD-0000-0000", f"2.2.2.{n}")
        self.assertEqual(self.refused(code, "3.3.3.3"), "rate_limited")
        self.now += 61
        self.s.exchange(code, "Mac", "3.3.3.3")

    def test_daily_quota_starts_again_the_next_day(self):
        i, _ = self.s.create(daily_minutes=1)
        self.assertTrue(self.s.charge(i, 59))
        self.assertFalse(self.s.charge(i, 2))
        self.now += DAY
        self.assertEqual(self.s.left(i), 60)
        unlimited, _ = self.s.create(daily_minutes=0)
        self.assertTrue(self.s.charge(unlimited, 1e6))

    def test_tickets_work_once_and_end_with_their_device(self):
        t = self.s.ticket(OWNER, "mac-1", "Mac")
        i, token = self.s.redeem(t, "1.1.1.1")
        with self.assertRaises(Refused):
            self.s.redeem(t, "1.1.1.1")
        late = self.s.ticket(OWNER, "mac-1", "Mac")
        self.now += 61
        with self.assertRaises(Refused):
            self.s.redeem(late, "1.1.1.1")
        self.s.keep_parents({"mac-1"})
        self.assertIs(self.s.authenticate(token), i)
        self.s.keep_parents(set())
        self.assertIsNone(self.s.authenticate(token))

    def test_browser_of_a_remote_owner_survives_a_restart(self):
        for tier in (OWNER, GUEST):
            i, code = self.s.create(tier=tier)
            _, device = self.s.exchange(code, "Mac", "1.1.1.1")
            count = len(self.s.invites)
            same, web = self.s.redeem(self.s.ticket(tier, i.id, "Mac"), "1.1.1.1")
            self.assertEqual((same.id, len(self.s.invites)), (i.id, count))        # no second record
            self.s = self.open()
            self.s.keep_parents({"mac-1"})       # the relay only knows the Macs paired at home
            self.assertEqual({self.s.authenticate(t).id for t in (web, device)}, {i.id})
            late = self.s.ticket(tier, i.id, "Mac")
            self.s.revoke(i.id)
            self.assertIsNone(self.s.authenticate(web))
            with self.assertRaises(Refused):
                self.s.redeem(late, "1.1.1.1")

    def test_shortcut_key_can_only_cast(self):
        i, code = self.s.create()
        self.s.exchange(code, "iPhone", "1.1.1.1")
        key = self.s.cast_token(i)
        self.assertIsNone(self.s.authenticate(key))
        self.assertIs(self.s.authenticate(key, cast=True), i)
