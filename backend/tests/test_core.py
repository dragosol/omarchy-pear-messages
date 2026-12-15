import os
import re
import socket
import subprocess
import stat
import sys
import tempfile
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from pearmsg import bmsg, contacts, store  # noqa: E402
from pearmsg import bluebubbles as BB  # noqa: E402

INCOMING = (
    "BEGIN:BMSG\r\nVERSION:1.0\r\nSTATUS:UNREAD\r\nTYPE:SMS_GSM\r\nFOLDER:telecom/msg/inbox\r\n"
    "BEGIN:VCARD\r\nVERSION:2.1\r\nN:Doe;Jane\r\nTEL:+44 7700 900123\r\nEND:VCARD\r\n"
    "BEGIN:BENV\r\nBEGIN:VCARD\r\nVERSION:2.1\r\nN:\r\nTEL:\r\nEND:VCARD\r\n"
    "BEGIN:BBODY\r\nCHARSET:UTF-8\r\nLENGTH:40\r\nBEGIN:MSG\r\nhello\r\nsecond line\r\nEND:MSG\r\n"
    "END:BBODY\r\nEND:BENV\r\nEND:BMSG\r\n"
)


class BMessageTest(unittest.TestCase):
    def test_parse_incoming(self):
        m = bmsg.parse(INCOMING)
        self.assertEqual(m.type, "SMS_GSM")
        self.assertEqual(m.originator.name, "Jane Doe")
        self.assertEqual(m.originator.address, "+44 7700 900123")
        self.assertEqual(m.text, "hello\nsecond line")

    def test_build_roundtrip(self):
        raw = bmsg.build("+447700900123", "hi there\nline two ✓", name="Jane")
        m = bmsg.parse(raw)
        self.assertEqual(m.recipients[0].address, "+447700900123")
        self.assertEqual(m.text, "hi there\nline two ✓")
        body = raw.split("BEGIN:MSG", 1)[1]
        length = int(raw.split("LENGTH:", 1)[1].split("\r\n", 1)[0])
        self.assertEqual(length, len(("BEGIN:MSG" + body.split("END:MSG", 1)[0] + "END:MSG\r\n").encode()))

    def test_email_recipient(self):
        self.assertIn("EMAIL:someone@icloud.com", bmsg.build("someone@icloud.com", "x"))

    def test_msg_body_with_end_lookalike(self):
        raw = INCOMING.replace("second line", "END:BBODY in text")
        self.assertEqual(bmsg.parse(raw).text, "hello\nEND:BBODY in text")


class ContactsTest(unittest.TestCase):
    def test_key(self):
        self.assertEqual(contacts.key("+44 7700 900123"), contacts.key("07700900123"))
        self.assertEqual(contacts.key("Someone@iCloud.com"), "someone@icloud.com")

    def test_vcards(self):
        raw = ("BEGIN:VCARD\nVERSION:3.0\nN:Doe;Jane;;;\nFN:Jane Doe\nTEL;TYPE=CELL:+1 (555) 010\n"
               " 0123\nEND:VCARD\nBEGIN:VCARD\nVERSION:3.0\nFN:No Number\nEND:VCARD\n")
        cards = contacts.parse_vcards(raw)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["tels"], ["+1 (555) 0100123"])


class DedupTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.s = store.Store(os.path.join(self.dir, "m.db"))
        self.t = time.time() - 30

    def _map(self, handle, text, ts, addr="+447700900123"):
        return {"map_handle": handle, "thread": store.addr_thread(addr), "from_me": False,
                "sender_addr": addr, "text": text, "ts": ts, "unread": True}

    def _bb(self, guid, text, ts, addr="+447700900123", from_me=False, chat=None):
        chat = chat or {"guid": f"iMessage;-;{addr}", "style": 45, "participants": [{"address": addr}]}
        return BB.to_message({"guid": guid, "text": text, "isFromMe": from_me,
                              "handle": None if from_me else {"address": addr},
                              "dateCreated": int(ts * 1000), "chats": [chat]})

    def test_map_then_bb_merges(self):
        a, id1 = self.s.ingest(self._map("h1", "See you at 5", self.t), "iphone")
        b, id2 = self.s.ingest(self._bb("G1", "See you at 5", self.t + 1.4, addr="07700900123"), "bluebubbles")
        self.assertEqual((a, b), ("new", "merged"))
        self.assertEqual(id1, id2)
        m = self.s.message(id1)
        self.assertEqual(m["via"], "both")
        self.assertAlmostEqual(m["ts"], self.t + 1.4, places=2)  # BlueBubbles' exact time wins

    def test_bb_then_map_merges(self):
        self.s.ingest(self._bb("G1", "Hi’", self.t), "bluebubbles")
        what, _ = self.s.ingest(self._map("h1", "Hi'", self.t + 50), "iphone")
        self.assertEqual(what, "merged")
        self.assertEqual(len(self.s.messages(store.addr_thread("+447700900123"))), 1)

    def test_same_text_twice_stays_two(self):
        self.s.ingest(self._map("h1", "ok", self.t), "iphone")
        self.s.ingest(self._map("h2", "ok", self.t + 20), "iphone")
        self.s.ingest(self._bb("G1", "ok", self.t), "bluebubbles")
        self.s.ingest(self._bb("G2", "ok", self.t + 20), "bluebubbles")
        msgs = self.s.messages(store.addr_thread("+447700900123"))
        self.assertEqual(len(msgs), 2)
        self.assertTrue(all(m["via"] == "both" for m in msgs))

    def test_truncated_copy_merges_and_full_text_wins(self):
        full = "Here is the link to the thing we talked about earlier today, have a look when you can https://example.com/a/b"
        _, rid = self.s.ingest(self._map("h1", full[:100], self.t), "iphone")
        what, rid2 = self.s.ingest(self._bb("G1", full, self.t + 1), "bluebubbles")
        self.assertEqual((what, rid2), ("merged", rid))
        self.assertEqual(self.s.message(rid)["text"], full)

    def test_short_prefix_does_not_merge(self):
        self.s.ingest(self._map("h1", "ok", self.t), "iphone")
        self.s.ingest(self._bb("G1", "ok see you", self.t + 1), "bluebubbles")
        self.assertEqual(len(self.s.messages(store.addr_thread("+447700900123"))), 2)

    def test_email_vs_phone_handle_merges(self):
        # the iPhone names the sender by Apple Account email, the Mac by phone number
        _, rid = self.s.ingest(self._map("h1", "cool", self.t, addr="someone@icloud.com"), "iphone")
        what, rid2 = self.s.ingest(self._bb("G1", "cool", self.t - 2), "bluebubbles")
        self.assertEqual((what, rid2), ("merged", rid))
        self.assertEqual(self.s.message(rid)["thread"], store.addr_thread("+447700900123"))

    def test_other_handle_far_apart_stays_separate(self):
        self.s.ingest(self._map("h1", "cool", self.t, addr="someone@icloud.com"), "iphone")
        self.s.ingest(self._bb("G1", "cool", self.t - 60), "bluebubbles")
        self.assertEqual(self.s.db.execute("select count(*) from messages").fetchone()[0], 2)

    def test_merge_orphans_cleans_old_duplicates(self):
        self.s.ingest(self._bb("G1", "?", self.t), "bluebubbles")
        # stored by an older version, which didn't match across handles
        self.s.db.execute("INSERT INTO messages(thread,from_me,sender,sender_addr,text,norm,ts,via,map_handle) "
                          "VALUES('addr:x',0,'someone@icloud.com','someone@icloud.com','?','?',?,'iphone','h9')", (self.t + 2,))
        self.assertEqual(self.s.merge_orphans(), 1)
        rows = self.s.db.execute("select via, map_handle, bb_guid from messages").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("both", "h9", "G1")])

    def test_far_apart_not_merged(self):
        self.s.ingest(self._map("h1", "ok", self.t - 3600), "iphone")
        self.s.ingest(self._bb("G1", "ok", self.t), "bluebubbles")
        self.assertEqual(len(self.s.messages(store.addr_thread("+447700900123"))), 2)

    def test_repeat_is_update(self):
        self.s.ingest(self._bb("G1", "ok", self.t), "bluebubbles")
        what, _ = self.s.ingest(self._bb("G1", "ok", self.t), "bluebubbles")
        self.assertEqual(what, "same")  # nothing new: no broadcast

    def test_group_message_moves_to_group(self):
        chat = {"guid": "iMessage;+;chat99", "style": 43, "displayName": "Family",
                "participants": [{"address": "+447700900123"}, {"address": "+447700900456"}]}
        _, rid = self.s.ingest(self._map("h1", "dinner?", self.t), "iphone")
        self.s.ingest(self._bb("G1", "dinner?", self.t + 2, chat=chat), "bluebubbles")
        m = self.s.message(rid)
        self.assertEqual(m["thread"], "chat:iMessage;+;chat99")
        self.assertEqual(self.s.thread(m["thread"])["title"], "Family")

    def test_sent_via_phone_then_seen_by_bb(self):
        _, rid = self.s.ingest({"temp_id": "t1", "thread": store.addr_thread("+447700900123"),
                                "from_me": True, "text": "on my way", "ts": self.t, "status": "sending"}, "local")
        self.s.set_status(rid, "sent", via="iphone")
        what, rid2 = self.s.ingest(self._bb("G9", "on my way", self.t + 4, from_me=True), "bluebubbles")
        self.assertEqual((what, rid2), ("merged", rid))
        self.assertEqual(self.s.message(rid)["status"], "sent")

    def test_sent_via_bb_matches_temp_guid(self):
        _, rid = self.s.ingest({"temp_id": "temp-abc", "thread": store.addr_thread("+447700900123"),
                                "from_me": True, "text": "x", "ts": self.t, "status": "sending"}, "local")
        n = self._bb("G5", "x", self.t + 400, from_me=True)  # far outside the window
        n["temp_id"] = "temp-abc"
        what, rid2 = self.s.ingest(n, "bluebubbles")
        self.assertEqual((what, rid2), ("merged", rid))

    def test_status_never_goes_backwards(self):
        _, rid = self.s.ingest(self._bb("G1", "x", self.t, from_me=True), "bluebubbles")
        self.s.set_status(rid, "read")
        n = self._bb("G1", "x", self.t, from_me=True)
        n["status"] = "delivered"
        self.s.ingest(n, "bluebubbles")
        self.assertEqual(self.s.message(rid)["status"], "read")

    def test_reaction_before_message(self):
        self.s.react("G1", "+447700900123", "love")
        _, rid = self.s.ingest(self._bb("G1", "x", self.t), "bluebubbles")
        self.assertEqual(self.s.message(rid)["reactions"], {store.C.key("+447700900123"): "love"})

    def test_sms_and_imessage_chats_are_one_thread(self):
        self.s.ingest(self._bb("G1", "a", self.t, chat={"guid": "SMS;-;+447700900123", "style": 45,
                                                          "participants": [{"address": "+447700900123"}]}), "bluebubbles")
        self.s.ingest(self._bb("G2", "b", self.t + 1), "bluebubbles")
        threads = self.s.threads()
        self.assertEqual(len(threads), 1)
        self.assertEqual(threads[0]["bbChat"], "iMessage;-;+447700900123")

    def test_tapback_text(self):
        self.assertTrue(self.s.is_tapback_text("Loved “see you”"))
        self.assertFalse(self.s.is_tapback_text("Loved the film"))


class EffectsTest(unittest.TestCase):
    def setUp(self):
        self.s = store.Store(os.path.join(tempfile.mkdtemp(), "m.db"))

    def test_effect_kept_and_upgraded_on_merge(self):
        t = time.time() - 10
        _, rid = self.s.ingest({"map_handle": "h1", "thread": store.addr_thread("+15550100"), "from_me": False,
                                "sender_addr": "+15550100", "text": "boom", "ts": t}, "iphone")
        self.assertEqual(self.s.message(rid)["effect"], "")      # Bluetooth never carries effects
        n = BB.to_message({"guid": "G1", "text": "boom", "isFromMe": False, "handle": {"address": "+15550100"},
                           "dateCreated": int((t + 1) * 1000), "expressiveSendStyleId": "com.apple.MobileSMS.expressivesend.impact",
                           "chats": [{"guid": "iMessage;-;+15550100", "style": 45, "participants": [{"address": "+15550100"}]}]})
        self.s.ingest(n, "bluebubbles")
        self.assertEqual(self.s.message(rid)["effect"], "com.apple.MobileSMS.expressivesend.impact")
        self.assertEqual(self.s.message(rid)["guid"], "G1")

    def test_my_reaction_roundtrip(self):
        n = BB.to_message({"guid": "G1", "text": "hi", "isFromMe": False, "handle": {"address": "+1"},
                           "dateCreated": int(time.time() * 1000), "chats": []})
        _, rid = self.s.ingest(n, "bluebubbles")
        self.s.react("G1", "me", "love")
        self.assertEqual(self.s.message(rid)["reactions"], {"me": "love"})
        # BlueBubbles echoes our own reaction back as a from-me reaction message
        r = BB.to_message({"guid": "R", "associatedMessageGuid": "p:0/G1", "associatedMessageType": 3000, "isFromMe": True})
        self.s.react(r["target"], r["sender"], r["reaction"])
        self.assertEqual(self.s.message(rid)["reactions"], {})

    def test_old_database_gets_effect_column(self):
        import sqlite3
        path = os.path.join(tempfile.mkdtemp(), "old.db")
        db = sqlite3.connect(path)
        db.executescript(store.SCHEMA.replace(",\n    effect      TEXT NOT NULL DEFAULT ''     -- iMessage bubble/screen effect id", ""))
        db.close()
        s2 = store.Store(path)
        cols = {r[1] for r in s2.db.execute("PRAGMA table_info(messages)")}
        self.assertIn("effect", cols)


class ReplyTest(unittest.TestCase):
    def setUp(self):
        self.s = store.Store(os.path.join(tempfile.mkdtemp(), "m.db"))
        self.t = time.time() - 100

    def _bb(self, guid, text, dt, from_me=False, root="", part=""):
        return BB.to_message({"guid": guid, "text": text, "isFromMe": from_me,
                              "handle": None if from_me else {"address": "+15550100"},
                              "dateCreated": int((self.t + dt) * 1000), "threadOriginatorGuid": root or None,
                              "threadOriginatorPart": part or None,
                              "chats": [{"guid": "iMessage;-;+15550100", "style": 45,
                                         "participants": [{"address": "+15550100"}]}]})

    def test_parse(self):
        n = self._bb("R1", "yes", 1, root="G1", part="2:0:31")
        self.assertEqual((n["reply_to"], n["reply_part"]), ("G1", 2))
        self.assertEqual(self._bb("G1", "hi", 0)["reply_to"], "")

    def test_quote_is_the_message_before_in_the_thread(self):
        _, root = self.s.ingest(self._bb("G1", "dinner?", 0), "bluebubbles")
        self.s.ingest(self._bb("X", "unrelated", 1, from_me=True), "bluebubbles")
        _, r1 = self.s.ingest(self._bb("R1", "yes", 2, from_me=True, root="G1"), "bluebubbles")
        _, r2 = self.s.ingest(self._bb("R2", "7pm", 3, root="G1"), "bluebubbles")
        self.assertEqual(self.s.message(root)["replyCount"], 2)
        self.assertEqual(self.s.message(r1)["quote"]["id"], root)
        self.assertEqual(self.s.message(r2)["quote"]["id"], r1)      # not the root: the one before it
        self.assertEqual(self.s.message(r2)["replyRoot"], root)
        self.assertEqual([m["id"] for m in self.s.reply_thread("G1")], [root, r1, r2])
        self.assertEqual(self.s.reply_root(r2)["id"], root)
        self.assertEqual(self.s.message(r2)["quote"]["senderName"], "")

    def test_missing_root(self):
        _, r1 = self.s.ingest(self._bb("R1", "yes", 2, root="OLD"), "bluebubbles")
        self.assertIsNone(self.s.message(r1)["quote"])
        self.assertEqual(self.s.missing_roots(["OLD", "OLD"]), ["OLD"])

    def test_my_send_keeps_its_thread_when_the_mac_reports_it(self):
        self.s.ingest(self._bb("G1", "dinner?", 0), "bluebubbles")
        _, mine = self.s.ingest({"temp_id": "temp-1", "thread": store.addr_thread("+15550100"), "from_me": True,
                                 "text": "sure", "ts": self.t + 5, "status": "sending", "reply_to": "G1"}, "local")
        n = self._bb("R9", "sure", 5, from_me=True, root="G1")
        n["temp_id"] = "temp-1"
        what, rid = self.s.ingest(n, "bluebubbles")
        self.assertEqual((what, rid), ("merged", mine))
        self.assertEqual(self.s.message(mine)["replyTo"], "G1")


class IdentityTest(unittest.TestCase):
    def setUp(self):
        self.s = store.Store(os.path.join(tempfile.mkdtemp(), "m.db"))
        self.t = time.time() - 100

    def _bb(self, guid, text, ts, addr, from_me=False):
        return BB.to_message({"guid": guid, "text": text, "isFromMe": from_me,
                              "handle": None if from_me else {"address": addr}, "dateCreated": int(ts * 1000),
                              "chats": [{"guid": f"iMessage;-;{addr}", "style": 45, "participants": [{"address": addr}]}]})

    def test_messaging_yourself_is_one_thread_shown_once(self):
        # you text yourself at your number and at your email; Messages keeps a sent and a received copy
        for i, (addr, text) in enumerate([("+16135550100", "Wow"), ("me@icloud.com", "Happy birthday!")]):
            self.s.ingest(self._bb(f"O{i}", text, self.t + i * 10, addr, from_me=True), "bluebubbles")
            self.s.ingest(self._bb(f"I{i}", text, self.t + i * 10, addr), "bluebubbles")
        self.assertEqual(len(self.s.threads()), 2)
        self.assertTrue(self.s.learn_self())
        self.s.rethread()
        threads = self.s.threads()
        self.assertEqual([t["id"] for t in threads], ["addr:self"])
        msgs = self.s.messages("addr:self")
        self.assertEqual([(m["text"], m["fromMe"]) for m in msgs], [("Wow", True), ("Happy birthday!", True)])
        # later self-messages go straight there, once
        self.s.ingest(self._bb("I9", "again", self.t + 50, "me@icloud.com"), "bluebubbles")
        self.s.ingest(self._bb("O9", "again", self.t + 50, "me@icloud.com", from_me=True), "bluebubbles")
        self.assertEqual([m["text"] for m in self.s.messages("addr:self")][-1:], ["again"])
        self.assertEqual(len(self.s.messages("addr:self")), 3)

    def test_one_card_two_numbers_one_thread(self):
        self.s.set_contacts([{"name": "Sam", "tels": ["+447700900123", "+447700900999"], "emails": []}], "iphone")
        self.s.ingest(self._bb("A", "hi", self.t, "+447700900123"), "bluebubbles")
        self.s.ingest(self._bb("B", "yo", self.t + 5, "+447700900999"), "bluebubbles")
        self.assertEqual(len(self.s.threads()), 1)
        self.assertEqual(self.s.threads()[0]["title"], "Sam")

    def test_shared_landline_does_not_fuse_people(self):
        self.s.set_contacts([{"name": "Ana", "tels": ["+15550001111", "+15550002222"], "emails": []},
                             {"name": "Bo", "tels": ["+15550001111", "+15550003333"], "emails": []}], "iphone")
        self.s.ingest(self._bb("A", "a", self.t, "+15550002222"), "bluebubbles")
        self.s.ingest(self._bb("B", "b", self.t + 1, "+15550003333"), "bluebubbles")
        self.s.ingest(self._bb("C", "c", self.t + 2, "+15550001111"), "bluebubbles")
        self.assertEqual(len(self.s.threads()), 3)


class TextEffectsTest(unittest.TestCase):
    def test_runs_and_segments(self):
        ab = [{"string": "Wow! 🤯 so big", "runs": [
            {"range": [0, 8], "attributes": {"__kIMTextEffectAttributeName": 12, "__kIMMessagePartAttributeName": 0}},
            {"range": [8, 3], "attributes": {"__kIMMessagePartAttributeName": 0}},
            {"range": [11, 3], "attributes": {"__kIMTextBoldAttributeName": 1}}]}]
        runs = BB.text_runs(ab)
        self.assertEqual(runs, [{"start": 0, "length": 8, "styles": [], "effect": "explode"},
                                {"start": 11, "length": 3, "styles": ["bold"], "effect": ""}])
        segs = store._segments("Wow! 🤯 so big", runs)
        self.assertEqual(segs, [{"text": "Wow! 🤯 ", "styles": [], "effect": "explode"},
                                {"text": "so ", "styles": [], "effect": ""},
                                {"text": "big", "styles": ["bold"], "effect": ""}])

    def test_plain_text_has_no_segments(self):
        self.assertEqual(store._segments("hello", []), [])


class TapbackTextTest(unittest.TestCase):
    def test_languages(self):
        from pearmsg import tapback
        cases = {
            "Loved “see you at 7”": ("love", "see you at 7"),
            "a attribué la mention « Adore » à « nice im right about to start! »": ("love", "nice im right about to start!"),
            "a attribué la mention « J’aime » à « ok »": ("like", "ok"),
            "a attribué la mention « Je n’aime pas » à « ok »": ("dislike", "ok"),
            "Laughed at “lol”": ("laugh", "lol"),
            "Emphasized “really”": ("emphasize", "really"),
            "Questioned “what”": ("question", "what"),
            "Reacted 😂 to “that meme”": ("😂", "that meme"),
            "a réagi avec 🔥 à « la photo »": ("🔥", "la photo"),
            "Removed a heart from “hi”": ("", "hi"),
            "Le encantó “hola”": ("love", "hola"),
        }
        for text, (kind, quoted) in cases.items():
            tb = tapback.parse(text)
            self.assertIsNotNone(tb, text)
            self.assertEqual((tb.kind, tb.quoted), (kind, quoted), text)

    def test_ordinary_messages_are_not_reactions(self):
        from pearmsg import tapback
        for text in ["He said “I loved it” and then left, can you believe that he actually did that?!",
                     "see you at 7", "“quote only”", "I adore this"]:
            self.assertIsNone(tapback.parse(text), text)

    def test_cleanup_turns_stored_text_into_reaction(self):
        s = store.Store(os.path.join(tempfile.mkdtemp(), "m.db"))
        t = time.time() - 100
        th = store.addr_thread("+16135550100")
        _, target = s.ingest({"bb_guid": "G1", "thread": th, "from_me": True, "text": "nice im right about to start!",
                              "ts": t}, "bluebubbles")
        s.ingest({"map_handle": "h1", "thread": th, "from_me": False, "sender_addr": "+16135550100",
                  "text": "a attribué la mention « Adore » à « nice im right about to start! »", "ts": t + 30}, "iphone")
        s.cleanup_reaction_texts()
        msgs = s.messages(th)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(list(msgs[0]["reactions"].values()), ["love"])


class EnrichmentTest(unittest.TestCase):
    def test_bluetooth_message_gets_mac_details_later(self):
        s = store.Store(os.path.join(tempfile.mkdtemp(), "m.db"))
        t = time.time() - 300
        th = store.addr_thread("+16135550100")
        # while BlueBubbles was offline: plain text from the iPhone, and its reaction as text
        _, rid = s.ingest({"map_handle": "h1", "thread": th, "from_me": False, "sender_addr": "+16135550100",
                           "text": "Wow! huge news", "ts": t}, "iphone")
        s.react_row(rid, "+1 (613) 555-0100", "love")
        # the Mac catches up: the same message with its text effect, a photo and the real reaction
        n = BB.to_message({"guid": "G1", "text": "Wow! huge news", "isFromMe": False, "handle": {"address": "+16135550100"},
                           "dateCreated": int((t + 2) * 1000), "expressiveSendStyleId": "com.apple.MobileSMS.expressivesend.impact",
                           "attributedBody": [{"string": "Wow! huge news", "runs": [{"range": [0, 4], "attributes": {"__kIMTextEffectAttributeName": 12}}]}],
                           "attachments": [{"guid": "A1", "mimeType": "image/jpeg", "transferName": "p.jpg", "totalBytes": 10}],
                           "chats": [{"guid": "iMessage;-;+16135550100", "style": 45, "participants": [{"address": "+16135550100"}]}]})
        self.assertEqual(s.ingest(n, "bluebubbles")[0], "merged")
        r = BB.to_message({"guid": "R1", "associatedMessageGuid": "p:0/G1", "associatedMessageType": "love",
                           "isFromMe": False, "handle": {"address": "+16135550100"}})
        s.react(r["target"], r["sender"], r["reaction"])
        m = s.messages(th)[0]
        self.assertEqual(len(s.messages(th)), 1)
        self.assertEqual(m["via"], "both")
        self.assertEqual(m["effect"], "com.apple.MobileSMS.expressivesend.impact")
        self.assertEqual(m["segments"][0]["effect"], "explode")
        self.assertEqual([a["guid"] for a in m["attachments"]], ["A1"])
        self.assertEqual(m["reactions"], {store.C.key("+16135550100"): "love"})   # one heart, not two


class PruneTest(unittest.TestCase):
    def test_limits_keep_unread_and_unsent(self):
        s = store.Store(os.path.join(tempfile.mkdtemp(), "m.db"))
        th = store.addr_thread("+16135550100")
        t = time.time() - 1000
        for i in range(10):
            s.ingest({"bb_guid": f"G{i}", "thread": th, "from_me": False, "sender_addr": "+16135550100",
                      "text": f"m{i}", "ts": t + i}, "bluebubbles")
        s.ingest({"temp_id": "q", "thread": th, "from_me": True, "text": "waiting", "ts": t - 5, "status": "queued"}, "local")
        s.db.execute("UPDATE messages SET unread=1 WHERE bb_guid='G0'")
        self.assertEqual(s.prune(per_chat=4, total=0), 5)          # G1..G5 go; G0 is unread, the queued one stays
        left = {m["text"] for m in s.messages(th)}
        self.assertEqual(left, {"m0", "waiting", "m6", "m7", "m8", "m9"})


class BBTest(unittest.TestCase):
    def test_reaction_parse(self):
        r = BB.to_message({"guid": "R", "associatedMessageGuid": "p:0/ABC", "associatedMessageType": 2001,
                           "isFromMe": False, "handle": {"address": "+1"}})
        self.assertEqual((r["kind"], r["target"], r["reaction"]), ("reaction", "ABC", "like"))
        r = BB.to_message({"guid": "R", "associatedMessageGuid": "ABC", "associatedMessageType": 3001,
                           "isFromMe": True})
        self.assertEqual(r["reaction"], "")

    def test_string_and_emoji_reactions(self):
        r = BB.to_message({"associatedMessageGuid": "p:0/A", "associatedMessageType": "2006", "isFromMe": False,
                           "handle": {"address": "+1"}, "text": "Reacted 😂 to “hello there”"})
        self.assertEqual(r["reaction"], "😂")
        r = BB.to_message({"associatedMessageGuid": "p:0/A", "associatedMessageType": "3006", "isFromMe": False,
                           "handle": {"address": "+1"}, "text": "Removed a 😂 from “hello there”"})
        self.assertEqual(r["reaction"], "")
        r = BB.to_message({"associatedMessageGuid": "A", "associatedMessageType": "laugh", "isFromMe": True})
        self.assertEqual((r["reaction"], r["sender"]), ("laugh", "me"))


class QmlTextFormatTest(unittest.TestCase):
    """Received message text, contact names and group names reach QML labels. A label left on
    the default Text.AutoText parses them as rich text, so a sender could include an <img> and
    make Qt fetch any URL, including a loopback or private-network one that never passes the
    link previewer's public-IP checks. Every label must therefore declare PlainText, and the
    one deliberate RichText element must only ever be fed escaped text."""

    APP = os.path.join(os.path.dirname(__file__), "..", "..", "app")
    # A word boundary, not a line anchor: `delegate: Text {` and `component Foo: Text {` are
    # elements too. A ^ anchor skipped them, this test still passed, and the reviewer then
    # found one of them. TextInput has no textFormat property, so it is excluded by name.
    ELEMENT = re.compile(r"(?<![A-Za-z0-9_])(TextEdit|TextArea|TextInput|Text)\s*\{")

    def _qml(self):
        for name in sorted(os.listdir(self.APP)):
            if name.endswith(".qml"):
                with open(os.path.join(self.APP, name)) as fh:
                    yield name, fh.read().split("\n")

    @staticmethod
    def _own_block(src, start):
        """The text of one element's own block, from just after its `{` to its matching `}`,
        with every nested child element's block cut out. A fixed window of lines after the
        element was what this used to read: a one-line element like
        `Text { id: tMeasure; visible: false; text: ... }` then borrowed the next element's
        `textFormat` and passed while sitting on AutoText."""
        depth, j = 1, start
        while depth and j < len(src):
            depth += {"{": 1, "}": -1}.get(src[j], 0)
            j += 1
        own, d = [], 0
        for ch in src[start:j - 1]:
            if ch == "{":
                d += 1
            elif ch == "}":
                d -= 1
            elif d == 0:
                own.append(ch)
        return "".join(own)

    def test_every_text_element_declares_a_format(self):
        missing = []
        for name, lines in self._qml():
            src = "\n".join(lines)
            for found in self.ELEMENT.finditer(src):
                if found.group(1) == "TextInput":
                    continue
                if not re.search(r"\btextFormat\s*:", self._own_block(src, found.end())):
                    line = src[:found.start()].count("\n") + 1
                    missing.append(f"{name}:{line} {lines[line - 1].strip()[:60]}")
        self.assertEqual(missing, [], "text elements on the AutoText default:\n" + "\n".join(missing))

    def test_a_one_line_element_cannot_borrow_its_neighbours_format(self):
        """The shape that got through at 466e660: a one-line element followed by one that does
        declare a format."""
        src = "Text { id: a; text: m.text }\nText {\n    textFormat: Text.RichText\n}"
        first = self.ELEMENT.search(src)
        self.assertNotIn("textFormat", self._own_block(src, first.end()))

    def test_only_message_bubbles_use_rich_text(self):
        """The message bubble in the conversation and the one in an open reply thread are the
        only rich-text elements, and both must be fed through linkify()/styledHtml()."""
        rich = []
        for name, lines in self._qml():
            for i, line in enumerate(lines):
                if re.search(r"textFormat:\s*\w+\.(RichText|StyledText|AutoText)", line):
                    rich.append((name, i + 1, line.strip()))
        self.assertEqual(len(rich), 2, f"expected the two message bubbles to be rich text, got {rich}")
        for name, lineno, _ in rich:
            self.assertEqual(name, "shell.qml")
            # it must take its text from linkify()/styledHtml(), both of which run escapeHtml()
            block = "\n".join(dict(self._qml())[name][lineno - 6:lineno + 6])
            self.assertTrue("root.linkify(" in block or "root.styledHtml(" in block,
                            f"the rich-text element at {name}:{lineno} is not fed through linkify()")

    def test_escapehtml_neutralises_an_img_tag(self):
        """Mirror of app/shell.qml's escapeHtml, which is what keeps the bubble safe."""
        def escape_html(s):
            return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        evil = '<img src="http://127.0.0.1:9/x.png">'
        self.assertNotIn("<img", escape_html(evil))
        self.assertIn("&lt;img", escape_html(evil))


class StandardInstallationTest(unittest.TestCase):
    """The marketplace only offers a plain copy-paste install for a listing whose baseline has
    no capabilities beyond `installer`. `privilege`, `package-manager` and `service-management`
    are all triggered by prose and scripts rather than by behaviour, so they come back easily.
    These pin the three that were removed in 1.1.0."""

    ROOT = os.path.join(os.path.dirname(__file__), "..", "..")

    def _text(self, *names):
        out = {}
        for name in names:
            path = os.path.join(self.ROOT, name)
            if os.path.exists(path):
                with open(path, errors="replace") as fh:
                    out[name] = fh.read()
        return out

    SKIP_DIRS = {".git", "__pycache__", "node_modules"}

    def _repo_files(self):
        """Every tracked text file. The first version of this test looked at three files by
        name and so could not see the three systemctl calls that survived in app/launch.sh,
        backend/pearmsg/__main__.py and backend/pearmsg/iphone.py. A guard that names its own
        haystack only proves what it was already looking at."""
        for base, dirs, names in os.walk(self.ROOT):
            dirs[:] = [d for d in dirs if d not in self.SKIP_DIRS]
            for name in names:
                if name.endswith((".png", ".jpg", ".webp", ".svg", ".mp4", ".db")):
                    continue
                path = os.path.join(base, name)
                rel = os.path.relpath(path, self.ROOT)
                if rel.startswith("backend/tests"):
                    continue
                try:
                    with open(path, errors="replace") as fh:
                        yield rel, fh.read()
                except OSError:
                    continue

    def test_no_service_manager_anywhere(self):
        """A systemd unit, or any systemctl call anywhere in the repository, reinstates
        `service-management`. The marketplace cites prose and scripts alike."""
        self.assertFalse(os.path.exists(os.path.join(self.ROOT, "systemd")),
                         "the systemd/ folder is back")
        hits = []
        for rel, body in self._repo_files():
            for n, line in enumerate(body.split("\n"), 1):
                if "systemctl" in line:
                    hits.append(f"{rel}:{n} {line.strip()[:70]}")
        self.assertEqual(hits, [], "systemctl appears in:\n" + "\n".join(hits))

    def test_no_package_manager_or_privilege_prose(self):
        """`sudo pacman -S ...` in a README is enough for both capabilities; Omarchy already
        ships every dependency, so there is nothing to tell anyone to install."""
        bad = []
        for rel, body in self._repo_files():
            for n, line in enumerate(body.split("\n"), 1):
                if "pacman" in line:
                    bad.append(f"{rel}:{n} pacman: {line.strip()[:60]}")
                if ("sudo" in line or "pkexec" in line) and not (
                        "no elevated" in line or "never" in line):
                    bad.append(f"{rel}:{n} privilege: {line.strip()[:60]}")
        self.assertEqual(bad, [], "package-manager/privilege triggers:\n" + "\n".join(bad))

    def test_the_plugin_runs_the_daemon(self):
        """With no unit file, the service plugin is what keeps pear-messagesd alive."""
        with open(os.path.join(self.ROOT, "plugin", "Service.qml")) as fh:
            qml = fh.read()
        self.assertIn('"pearmsg", "daemon"', qml, "Service.qml no longer starts the daemon")
        self.assertIn("workingDirectory", qml)
        self.assertIn("Timer", qml, "nothing restarts the daemon after it exits")

    def test_the_plugin_installs_the_app_itself(self):
        """`omarchy plugin add` alone has to give the whole app: the plugin runs the repository's
        own install.sh on first load and again when the checkout's version changes."""
        with open(os.path.join(self.ROOT, "plugin", "Service.qml")) as fh:
            qml = fh.read()
        self.assertIn('command: [root.checkout + "/install.sh"]', qml, "the plugin no longer installs the app")
        self.assertRegex(qml, r'cmp -s "\$2" "\$3/manifest\.json"', "an update no longer re-installs")
        # paths reach the shell as arguments, never spliced into the script
        found = re.search(r"""command: \["sh", "-c", ('[^']*'|"[^"]*")""", qml)
        self.assertIsNotNone(found, "the install check is gone")
        self.assertNotIn("root.", found.group(1), "a path is spliced into the shell script")
        # the service starts only after the install decision, from the installed copy when it worked
        self.assertNotIn("property Process probe", qml)

    def test_install_sh_only_copies(self):
        """What the plugin runs by itself must stay a local copy: nothing fetched, nothing built,
        no privilege, no service manager."""
        with open(os.path.join(self.ROOT, "install.sh")) as fh:
            body = "\n".join(l for l in fh.read().split("\n") if not l.lstrip().startswith("#"))
        for word in ("curl", "wget", "pip ", "git ", "npm", "cargo", "sudo", "pkexec", "systemctl", "pacman"):
            self.assertNotIn(word, body, f"install.sh now runs {word.strip()}")

    def test_the_readme_install_is_one_command(self):
        with open(os.path.join(self.ROOT, "README.md")) as fh:
            readme = fh.read()
        block = re.search(r"## Install\n\n```bash\n(.*?)```", readme, re.S)
        self.assertIsNotNone(block, "the README's install block moved")
        lines = [l for l in block.group(1).split("\n") if l.strip()]
        self.assertEqual(lines, ["omarchy plugin add https://github.com/dragosol/omarchy-pear-messages.git --enable"])

    def test_daemon_sets_its_own_umask(self):
        """UMask=0077 came from the unit file. Losing it silently would undo the journal and
        cache permission fixes' backstop."""
        with open(os.path.join(self.ROOT, "backend", "pearmsg", "daemon.py")) as fh:
            body = fh.read()
        self.assertIn("os.umask(0o077)", body)


class LinkPreviewAddressTest(unittest.TestCase):
    """A sender picks the hostname in a link, so a sender picks what the previewer resolves to.

    `ipaddress` compares an address to a network of the other version as False rather than
    raising, so `ip in CGNAT` never fired for IPv6 and `::ffff:100.64.1.2` passed as public
    while the socket reached 100.64.1.2 on somebody's tailnet. Every IPv6 form that embeds an
    IPv4 address is checked as that address now, not only the mapped one."""

    PRIVATE = [
        "100.64.1.2", "::ffff:100.64.1.2",        # CGNAT, plain and v4-mapped
        "::ffff:127.0.0.1", "::ffff:192.168.1.5", "::ffff:10.0.0.1", "::ffff:169.254.1.1",
        "2002:6440:0102::1",                      # 6to4 around 100.64.1.2
        "64:ff9b::6440:102",                      # NAT64 around 100.64.1.2
        "127.0.0.1", "192.168.1.1", "10.0.0.1", "169.254.1.1", "::1", "0.0.0.0",
        "224.0.0.1", "fe80::1", "fc00::1",
    ]
    PUBLIC = ["8.8.8.8", "1.1.1.1", "::ffff:8.8.8.8", "2001:4860:4860::8888", "2606:4700::1111"]

    def test_private_and_embedded_private_are_refused(self):
        from pearmsg.linkpreview import _is_public
        import ipaddress
        for text in self.PRIVATE:
            with self.subTest(address=text):
                self.assertFalse(_is_public(ipaddress.ip_address(text)),
                                 f"{text} was treated as a public address")

    def test_public_addresses_still_work(self):
        from pearmsg.linkpreview import _is_public
        import ipaddress
        for text in self.PUBLIC:
            with self.subTest(address=text):
                self.assertTrue(_is_public(ipaddress.ip_address(text)),
                                f"{text} was refused but is public")

    def test_version_mismatch_cannot_silently_pass(self):
        """The shape of the original bug: a v6 address tested against a v4 network."""
        import ipaddress
        from pearmsg.linkpreview import CGNAT
        self.assertFalse(ipaddress.ip_address("::ffff:100.64.1.2") in CGNAT,
                         "ipaddress now raises instead of returning False; revisit _is_public")


class LinkifyEscapingTest(unittest.TestCase):
    """linkify() drops the matched URL into href="...", and its URL pattern allows a quote in
    the middle, so escaping only < > & let a sender close the attribute and add their own.
    style="background-image:url(...)" then fetches with no click and without the link
    previewer's address checks running at all."""

    import re as _re
    ESCAPE = _re.compile(r"function escapeHtml\(s\) \{(.+?)\n    \}", _re.S)

    def _escape_body(self):
        path = os.path.join(os.path.dirname(__file__), "..", "..", "app", "shell.qml")
        with open(path) as fh:
            found = self.ESCAPE.search(fh.read())
        self.assertIsNotNone(found, "escapeHtml() is gone or was renamed")
        return found.group(1)

    def test_quotes_are_escaped(self):
        body = self._escape_body()
        for pattern, entity in (('/"/g', "&quot;"), ("/'/g", "&#39;")):
            self.assertIn(pattern, body, f"escapeHtml no longer escapes {pattern}")
            self.assertIn(entity, body)

    def test_ampersand_is_escaped_first(self):
        """&quot; and &#39; introduce an ampersand, so & has to be replaced before them or the
        entities get double-escaped."""
        body = self._escape_body()
        self.assertLess(body.index("/&/g"), body.index('/"/g'),
                        "& must be escaped before the entity replacements")

    def test_the_injection_payload_cannot_escape_the_attribute(self):
        """Mirror of linkify in Python, run against the payload the review described."""
        def escape(s):
            return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                     .replace('"', "&quot;").replace("'", "&#39;"))
        payload = 'look http://a/x"style="background-image:url(http://127.0.0.1/x.png)"y end'
        escaped = escape(payload)
        self.assertNotIn('"', escaped, "a bare quote survived escaping")
        href = f'<a href="{escaped}">'
        self.assertEqual(href.count('"'), 2, "the href attribute is no longer a single value")


class TapbackLanguageTest(unittest.TestCase):
    """iOS sends a reaction over Bluetooth as a sentence in the phone's language, and it names
    the reaction in its own quotes: "a attribué la mention « Aime » à « … »". The bare word is
    what arrives, without the verb, so a pattern needing "j'aime" missed it and the whole
    sentence was shown as an ordinary message instead of a reaction."""

    REAL = ("a attribué la mention « Aime » à "
            "« good emphasis on the being open to other opportunities »")

    def test_the_reported_french_message_is_a_reaction(self):
        from pearmsg.tapback import parse
        got = parse(self.REAL)
        self.assertIsNotNone(got, "the French 'Aime' form is still read as a plain message")
        self.assertEqual(got.kind, "like")
        self.assertEqual(got.quoted, "good emphasis on the being open to other opportunities")

    def test_named_reactions_across_languages(self):
        from pearmsg.tapback import parse
        for text, kind in [
            ("a attribué la mention « Aime » à « hi »", "like"),
            ("a attribué la mention « Adore » à « hi »", "love"),
            ("a attribué la mention « Haha » à « hi »", "laugh"),
            ("a attribué la mention « Je n’aime pas » à « hi »", "dislike"),
            ("Liked “hi”", "like"),
            ("Le gusta «hi»", "like"),
        ]:
            with self.subTest(text=text):
                got = parse(text)
                self.assertIsNotNone(got, f"not recognised: {text}")
                self.assertEqual(got.kind, kind, f"wrong reaction for: {text}")

    def test_dislike_is_still_checked_before_like(self):
        """'Je n'aime pas' contains 'aime'; the order in KINDS is what keeps it a dislike."""
        from pearmsg.tapback import parse
        self.assertEqual(parse("a attribué la mention « Je n’aime pas » à « hi »").kind, "dislike")

    # Exactly as the phone delivered them over Bluetooth on 2026-10-01..07: non-breaking spaces
    # inside « », a name no list had ("Rires"), and quotes cut off with no closing mark.
    DELIVERED = [
        ("a attribué la mention \u00ab\u00a0Rires\u00a0\u00bb à \u00ab\u00a0those scrumbags...\u00a0\u00bb", "laugh", "those scrumbags..."),
        ("a attribué la mention \u00ab\u00a0Rires\u00a0\u00bb à \u00ab\u00a0Lmao le tired 😂\u00a0\u00bb", "laugh", "Lmao le tired 😂"),
        ("a attribué la mention \u00ab\u00a0Aime\u00a0\u00bb à \u00ab\u00a0All those background colorful renders, "
         "they are all original and made on my computer", "like",
         "All those background colorful renders, they are all original and made on my computer"),
    ]

    def test_what_the_phone_actually_sent(self):
        from pearmsg.tapback import parse
        for text, kind, quoted in self.DELIVERED:
            with self.subTest(text=text):
                got = parse(text)
                self.assertIsNotNone(got, f"still shown as a message: {text!r}")
                self.assertEqual((got.kind, got.quoted), (kind, quoted))

    # As delivered 2026-10-07: the quoted message has quotes of its own.
    NESTED_MSG = ("It’s been shared to my mom, she ignored it so I shared it in the WhatsApp family "
                  "Britannia chat and emphasized that we need to get moving with selling the house "
                  "to which I got a “yes” from her")
    NESTED = "Liked “" + NESTED_MSG + " ”"

    def test_a_quoted_message_with_quotes_inside(self):
        from pearmsg.tapback import parse
        got = parse(self.NESTED)
        self.assertIsNotNone(got, "a message quoting a message that has quotes is shown as a message")
        self.assertEqual((got.kind, got.quoted), ("like", self.NESTED_MSG))

    def test_the_conversation_decides_between_readings(self):
        """Where the quote begins is ambiguous from the text alone; the stored cleanup and the
        phone path take the reading whose quote is a real message."""
        s = store.Store(os.path.join(tempfile.mkdtemp(), "m.db"))
        t = time.time() - 60
        addr = "+16135550199"
        th = store.addr_thread(addr)
        _, mine = s.ingest({"bb_guid": "N1", "thread": th, "from_me": True, "text": self.NESTED_MSG, "ts": t}, "bluebubbles")
        s.ingest({"map_handle": "n1", "thread": th, "from_me": False, "sender_addr": addr, "text": self.NESTED, "ts": t + 5}, "iphone")
        s.cleanup_reaction_texts()
        self.assertFalse([m for m in s.messages(th) if m["text"].startswith("Liked")])
        self.assertEqual(list(s.message(mine)["reactions"].values()), ["like"])

    def test_a_reaction_to_a_photo_quotes_nothing(self):
        """'Liked an image' has no quote to match; it is the latest message with a file."""
        from pearmsg.tapback import candidates
        for text, kind in [("Liked an image", "like"), ("Laughed at a photo", "laugh"),
                           ("a attribué la mention « Adore » à une image", "love"),
                           ("Reacted 😂 to an image", "😂"), ("Le gustó una imagen", "like"),
                           ("Removed a heart from an image", "")]:
            with self.subTest(text=text):
                got = candidates(text)
                self.assertTrue(got and got[0].attachment, f"not read as a reaction to a file: {text}")
                self.assertEqual(got[0].kind, kind)
        for text in ("My dad liked the image", "I sent an image", "look at the photo"):
            with self.subTest(text=text):
                self.assertEqual(candidates(text), [], f"an ordinary message taken for a reaction: {text}")

    def test_a_reaction_to_a_photo_lands_on_the_photo(self):
        s = store.Store(os.path.join(tempfile.mkdtemp(), "m.db"))
        t = time.time() - 60
        addr = "+16135550142"
        th = store.addr_thread(addr)
        _, photo = s.ingest({"bb_guid": "P1", "thread": th, "from_me": True, "text": "", "ts": t,
                             "attachments": [{"guid": "A1", "mime": "image/jpeg", "name": "IMG.jpg"}]}, "bluebubbles")
        s.ingest({"bb_guid": "P2", "thread": th, "from_me": True, "text": "nice right", "ts": t + 1}, "bluebubbles")
        s.ingest({"map_handle": "r1", "thread": th, "from_me": False, "sender_addr": addr, "text": "Loved an image", "ts": t + 5}, "iphone")
        s.cleanup_reaction_texts()
        self.assertFalse([m for m in s.messages(th) if m["text"] == "Loved an image"])
        self.assertEqual(list(s.message(photo)["reactions"].values()), ["love"])

    def test_the_phones_photo_line_merges_with_the_photo(self):
        """Over Bluetooth a photo arrives as 'Attachment: 1 Photo'; BlueBubbles' copy has the file
        and no text. They are one message, whichever comes first."""
        for first in ("iphone", "bluebubbles"):
            with self.subTest(first=first):
                s = store.Store(os.path.join(tempfile.mkdtemp(), "m.db"))
                t = time.time() - 60
                addr = "+16135550143"
                th = store.addr_thread(addr)
                phone = {"map_handle": "m1", "thread": th, "from_me": False, "sender_addr": addr, "text": "Attachment: 1 Photo", "ts": t}
                mac = {"bb_guid": "B1", "thread": th, "from_me": False, "sender_addr": addr, "text": "", "ts": t + 2,
                       "attachments": [{"guid": "A1", "mime": "image/jpeg", "name": "IMG.jpg"}]}
                for src, m in ((("iphone", phone), ("bluebubbles", mac)) if first == "iphone" else (("bluebubbles", mac), ("iphone", phone))):
                    s.ingest(m, src)
                s.merge_orphans()
                rows = s.messages(th)
                self.assertEqual(len(rows), 1, [r["text"] for r in rows])
                self.assertEqual(rows[0]["text"], "")
                self.assertEqual(len(rows[0]["attachments"]), 1)

    def test_a_reaction_name_nobody_listed_is_still_a_reaction(self):
        """The bug this replaces: every new language word needed a code change. The structure is
        what makes it a reaction; an unknown name is kept as its name."""
        from pearmsg.tapback import parse
        got = parse("hat « Gefeiert » zu « see you at 7 » hinzugefügt")
        self.assertIsNone(got, "wording after the quote is not this shape")
        got = parse("a attribué la mention « Célébré » à « see you at 7 »")
        self.assertEqual((got.kind, got.quoted), ("Célébré", "see you at 7"))
        self.assertEqual(parse("a retiré la mention « Rires » de « hi »").kind, "")

    def test_the_stored_sentences_are_cleaned_up(self):
        """What 1.2.1 left in the database becomes a reaction - or, where BlueBubbles already
        delivered this person's reaction, just goes."""
        s = store.Store(os.path.join(tempfile.mkdtemp(), "m.db"))
        t = time.time() - 60
        addr = "+16135550100"
        th = store.addr_thread(addr)
        _, mine = s.ingest({"bb_guid": "G1", "thread": th, "from_me": True, "text": "those scrumbags...", "ts": t}, "bluebubbles")
        _, mine2 = s.ingest({"bb_guid": "G2", "thread": th, "from_me": True, "text": "Lmao le tired 😂", "ts": t + 1}, "bluebubbles")
        s.react("G1", addr, "laugh")                      # BlueBubbles' real one
        for k, q in enumerate(("those scrumbags...", "Lmao le tired 😂")):
            s.ingest({"map_handle": f"h{k}", "thread": th, "from_me": False, "sender_addr": addr,
                      "text": f"a attribué la mention \u00ab\u00a0Rires\u00a0\u00bb à \u00ab\u00a0{q}\u00a0\u00bb", "ts": t + 5 + k}, "iphone")
        s.cleanup_reaction_texts()
        texts = [m["text"] for m in s.messages(th)]
        self.assertFalse([x for x in texts if "mention" in x], "a reaction sentence is still a message")
        self.assertEqual(len(s.message(mine)["reactions"]), 1, "BlueBubbles' reaction was doubled")
        self.assertEqual(list(s.message(mine2)["reactions"].values()), ["laugh"])

    def test_an_ordinary_sentence_is_not_a_reaction(self):
        from pearmsg.tapback import parse
        self.assertIsNone(parse("I really aime this restaurant"))


class ReactionChipLayoutTest(unittest.TestCase):
    """The chip is pinned to the bubble's top edge and is 34 tall. The row has to reserve that
    height above the bubble, or the chip hangs out of its own row and is drawn over the message
    above it. 18 reserved against 26 needed left 8px of it on the previous bubble."""

    CHIP_HEIGHT = 34
    OVERLAP = 8          # how much of the chip should sit over its own bubble

    def _shell(self):
        path = os.path.join(os.path.dirname(__file__), "..", "..", "app", "shell.qml")
        with open(path) as fh:
            return fh.read()

    def test_the_row_reserves_the_whole_chip(self):
        body = self._shell()
        found = re.search(r"height: bubble\.height \+ \(msgItem\.reacts\.length \? (\d+) : 0\)", body)
        self.assertIsNotNone(found, "the reacted-row height rule is gone or was rewritten")
        reserve = int(found.group(1))
        self.assertGreaterEqual(reserve, self.CHIP_HEIGHT - self.OVERLAP,
                                f"{reserve}px reserved for a {self.CHIP_HEIGHT}px chip lets it "
                                f"protrude onto the message above")

    def test_the_chip_is_not_anchored_above_its_row(self):
        body = self._shell()
        for found in re.finditer(r"anchors\.topMargin: (-\d+)", body):
            self.fail(f"a negative topMargin ({found.group(1)}) puts an element outside its row")


class HoverTimeLayoutTest(unittest.TestCase):
    """The hover time used to be drawn beside the bubble, where the react button also appears,
    and the two kept landing on each other. It is now part of the message's own layout: a row
    under the message that opens on hover and pushes the messages below it down. Growing a row
    while the list is pinned to the newest message would make the list follow the growth and
    lift the hovered message out from under the pointer, so open rows hold the view still."""

    def _shell(self):
        path = os.path.join(os.path.dirname(__file__), "..", "..", "app", "shell.qml")
        with open(path) as fh:
            return fh.read()

    def test_no_time_beside_the_bubble(self):
        self.assertNotIn("SideTime", self._shell(), "a timestamp overlay beside the bubble is back")

    def test_the_time_row_is_part_of_the_row_height(self):
        body = self._shell()
        self.assertRegex(body, r"height: col\.implicitHeight \+ timeRow\.height",
                         "the hover time no longer counts in the message's height")
        self.assertIn("anchors.bottom: timeRow.top", body, "the message no longer sits on its time row")

    def test_an_open_time_holds_the_view(self):
        body = self._shell()
        for handler in ("onContentHeightChanged", "onOriginYChanged"):
            found = re.search(handler + r": if \(([^\n]*)\) followGrowth\(\)", body)
            self.assertIsNotNone(found, f"{handler} no longer follows growth")
            self.assertIn("holdView === 0", found.group(1),
                          f"{handler} follows growth while a hover time is open")

    def test_the_time_only_pushes_when_something_is_in_the_way(self):
        body = self._shell()
        self.assertIn("function timeFitsBelow()", body, "the time no longer checks the room below")
        self.assertRegex(body, r"height: msgItem\.showTime && !msgItem\.timeOverlays \?",
                         "a time dropped into the gap below still grows the row")
        self.assertIn("readonly property var topBand", body, "rows no longer say what their top holds")

    def test_the_react_button_is_identifiable(self):
        self.assertIn("id: reactBtn", self._shell(), "reactBtn lost its id")


class MessageListModelTest(unittest.TestCase):
    """Two crashes on 2026-10-07 (SIGSEGV in QQuickItemView::setModel from a socket read) and a
    flicker on every send had one cause: each update gave the message list a new array as its
    model, so Qt rebuilt every row. The list draws from a ListModel of ids changed row by row."""

    def _shell(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "app", "shell.qml")) as fh:
            return fh.read()

    def test_the_list_is_not_given_a_fresh_array(self):
        body = self._shell()
        self.assertNotIn("model: root.msgs", body, "the message list is bound to the array again")
        self.assertIn("model: msgModel", body)
        sync = re.search(r"function syncMsgModel\(\) \{(.*?)\n    \}", body, re.S)
        self.assertIsNotNone(sync, "syncMsgModel is gone")
        for op in ("msgModel.insert(", "msgModel.remove(", "msgModel.move("):
            self.assertIn(op, sync.group(1), f"the sync no longer uses {op}")

    def test_rows_read_their_message_by_id(self):
        body = self._shell()
        self.assertIn("required property int mid", body)
        self.assertIn("root.msgMap[mid]", body)

    def test_new_messages_rise_in_without_moving_the_layout(self):
        body = self._shell()
        self.assertIn("transform: Translate { id: rise }", body, "the arrival is no longer a visual offset")
        self.assertIn("if (root.arriving[mid]) riseIn.start()", body)
        self.assertIn("!list.sliding && holdView === 0) followGrowth()", body,
                      "growth jumps to the end during the glide")


class PhoneOnlyTest(unittest.TestCase):
    """With the Mac connected, a message only the phone reported - though the Mac had the
    conversation at that moment - is not a message: a reaction sentence in any wording, the text
    before an edit, a copy that failed to merge. Seen on 2026-10-07: "Matthew loved a movie",
    "I typed this one with a Horst accent" (edited to "borat")."""

    def setUp(self):
        self.s = store.Store(os.path.join(tempfile.mkdtemp(), "m.db"))
        self.t = time.time() - 3600
        self.addr = "+16135550150"
        self.th = store.addr_thread(self.addr)

    def _mac(self, guid, text, dt):
        return self.s.ingest({"bb_guid": guid, "thread": self.th, "from_me": False, "sender_addr": self.addr,
                              "text": text, "ts": self.t + dt}, "bluebubbles")[1]

    def _phone(self, handle, text, dt):
        return self.s.ingest({"map_handle": handle, "thread": self.th, "from_me": False, "sender_addr": self.addr,
                              "text": text, "ts": self.t + dt}, "iphone")[1]

    def test_what_the_mac_lacks_is_hidden(self):
        self._mac("B1", "I typed this one with a borat accent", 0)
        pre = self._phone("p1", "I typed this one with a Horst accent", -20)
        react = self._phone("p2", "Matthew loved a movie", 30)
        gone = self.s.hide_phone_only(self.t + 3000)
        self.assertEqual(sorted(i for _, i in gone), sorted([pre, react]))
        self.assertEqual([m["text"] for m in self.s.messages(self.th)], ["I typed this one with a borat accent"])

    def test_kept_when_the_mac_has_nothing_from_then(self):
        """The Mac asleep, or no SMS on the Mac: the phone's copy is the only one."""
        self._mac("B1", "earlier", 0)
        sms = self._phone("p1", "your code is 4812", 5000)
        self.assertEqual(self.s.hide_phone_only(self.t + 9000), [])
        self.assertIn(sms, [m["id"] for m in self.s.messages(self.th)])

    def test_kept_until_the_mac_has_been_read_past_it(self):
        self._mac("B1", "hi", 0)
        p = self._phone("p1", "just now", 10)
        self.assertEqual(self.s.hide_phone_only(self.t + 50), [], "hidden before BlueBubbles could have it")
        self.assertIn(p, [m["id"] for m in self.s.messages(self.th)])

    def test_shown_again_when_the_macs_copy_turns_up(self):
        self._mac("B1", "hi", 0)
        p = self._phone("p1", "late on the Mac", 30)
        self.s.hide_phone_only(self.t + 3000)
        self.assertNotIn(p, [m["id"] for m in self.s.messages(self.th)])
        self._mac("B2", "late on the Mac", 31)
        self.assertIn("late on the Mac", [m["text"] for m in self.s.messages(self.th)])
        self.assertEqual(len(self.s.messages(self.th)), 2)


class PullToCheckTest(unittest.TestCase):
    def test_pulling_past_the_bottom_resyncs(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "app", "shell.qml")) as fh:
            body = fh.read()
        self.assertIn("if (list.pushPeak >= list.pullThreshold) root.resyncNow();", body)
        self.assertIn('op: "resync"', body)
        with open(os.path.join(os.path.dirname(__file__), "..", "pearmsg", "daemon.py")) as fh:
            self.assertIn('op == "resync"', fh.read())

    def test_held_views_are_not_glided(self):
        """A message arriving while your fingers hold the view rises into place, and the view
        glides to it only after you let go."""
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "app", "shell.qml")) as fh:
            body = fh.read()
        self.assertIn("if (msgPhys.busy) {\n                        list.catchUp = true;", body)
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "app", "ScrollPhysics.qml")) as fh:
            self.assertIn("if (bounceToEnd) bounceTarget = maxY;", fh.read())


class RedirectBodyLimitTest(unittest.TestCase):
    """Only the final response was capped at MAX_BYTES. urllib's redirect handler drains each
    hop with a bare fp.read() first, which has no limit, so a sender's link answering 302 with
    a huge body held all of it in the daemon."""

    def test_a_huge_redirect_body_is_not_read(self):
        import http.server, threading
        from pearmsg import linkpreview

        chunk = b"A" * (1024 * 1024)
        total = 8                                  # MB offered on the hop
        sent = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                if self.path == "/final":
                    body = b"<html><head><title>ok</title></head></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(302)
                self.send_header("Location",
                                 f"http://127.0.0.1:{self.server.server_port}/final")
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(total * 1024 * 1024))
                self.end_headers()
                try:
                    for _ in range(total):
                        self.wfile.write(chunk)
                        sent.append(len(chunk))
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        # the address rules are tested in LinkPreviewAddressTest; this is about the body size
        original = linkpreview._is_public
        linkpreview._is_public = lambda ip: True
        self.addCleanup(lambda: setattr(linkpreview, "_is_public", original))

        # Only that the hop is still followed. How many bytes the *server* manages to push into
        # the socket before the client stops reading depends on kernel buffer sizes and timing,
        # so asserting on it is flaky; the cap itself is checked deterministically below.
        out = linkpreview.fetch(f"http://127.0.0.1:{server.server_port}/start")
        self.assertEqual(out.get("title"), "ok", "the redirect was not followed")

    def test_the_drain_is_capped(self):
        """The mechanism, with no sockets involved: urllib calls fp.read() with no argument on
        a redirect, and that must not be able to return an unbounded amount."""
        from pearmsg import linkpreview

        class Fake:
            def __init__(self):
                self.asked = []
                self.body = b"B" * (32 * 1024 * 1024)

            def read(self, amt=None):
                self.asked.append(amt)
                return self.body if amt is None else self.body[:amt]

        fp = Fake()
        linkpreview._bound_body(fp)
        got = fp.read()                                  # exactly what urllib does
        self.assertLessEqual(len(got), linkpreview.MAX_REDIRECT_BYTES,
                             "an unbounded read got through")
        self.assertEqual(fp.asked[-1], linkpreview.MAX_REDIRECT_BYTES)
        self.assertLessEqual(len(fp.read(64 * 1024 * 1024)), linkpreview.MAX_REDIRECT_BYTES,
                             "an explicit oversized read got through")

    def test_every_redirect_status_is_covered(self):
        from pearmsg import linkpreview
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                self.assertIn(f"http_error_{code}", linkpreview._Redirects.__dict__,
                              f"{code} still uses urllib's unbounded drain")


class TakeOverTest(unittest.TestCase):
    """Only the service's own Python process counts as an older copy to stop."""

    def _spawn(self, argv):
        import subprocess
        p = subprocess.Popen(argv)
        self.addCleanup(p.kill)
        time.sleep(0.3)
        return p.pid

    def test_python_service_is_a_copy(self):
        from pearmsg import daemon
        pid = self._spawn([sys.executable, "-c", "import time; time.sleep(5)", "-m", "pearmsg", "daemon"])
        self.assertTrue(daemon._is_daemon(pid))

    def test_wrapper_mentioning_it_is_not(self):
        from pearmsg import daemon
        # timeout/strace/sh -c: the command line mentions the service, the process is not it
        pid = self._spawn(["sh", "-c", "sleep 5; true", "-m", "pearmsg", "daemon"])   # stays sh
        self.assertFalse(daemon._is_daemon(pid))

    def test_own_ancestor_is_not(self):
        from pearmsg import daemon
        self.assertNotIn(os.getpid(), [p for p in daemon._ancestors()])
        self.assertIn(os.getppid(), daemon._ancestors())


if __name__ == "__main__":
    unittest.main()


class PrivacyOnDiskTest(unittest.TestCase):
    """The database is not the only file your messages land in.

    SQLite gives the write-ahead log and shared-memory files the permissions the main database
    had when it created them, so chmodding the database after connecting leaves messages.db-wal
    world-readable with message text in it while the database itself looks private. These check
    the files on disk rather than the code that writes them, so they keep holding whatever the
    implementation does next.
    """

    def test_database_and_journal_are_private_under_a_permissive_umask(self):
        old = os.umask(0o022)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                folder = os.path.join(tmp, "pear-messages")
                path = os.path.join(folder, "messages.db")
                st = store.Store(path)
                st.db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('probe','PrivateText')")
                st.db.commit()
                for f, want in ((folder, 0o700), (path, 0o600),
                                (path + "-wal", 0o600), (path + "-shm", 0o600)):
                    if not os.path.exists(f):
                        continue
                    mode = stat.S_IMODE(os.stat(f).st_mode)
                    self.assertEqual(mode & 0o077, 0,
                                     f"{os.path.basename(f)} is {oct(mode)}, readable by others")
        finally:
            os.umask(old)

    def test_the_journal_really_does_hold_message_text(self):
        """Guards the test above from passing because the journal happened to be empty."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pear-messages", "messages.db")
            st = store.Store(path)
            st.db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('probe','PrivateText')")
            st.db.commit()
            wal = path + "-wal"
            if os.path.exists(wal):
                with open(wal, "rb") as fh:
                    self.assertIn(b"PrivateText", fh.read())


class MediaPrivacyTest(unittest.TestCase):
    """Photos and videos out of your messages are cached on disk.

    They arrive through os.replace, which keeps the mode of the file being moved, and both
    ffmpeg and a plain open() write 0644 under the usual umask. So the cache filled up with
    world-readable copies of private photos while the directory above them looked fine.
    """

    def test_a_finished_cache_file_is_private(self):
        from pearmsg import media
        old = os.umask(0o022)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                # Stand in for whatever ffmpeg or a download just wrote: 0644.
                dst = os.path.join(tmp, "at_0_ABC-preview.jpg")
                with open(dst, "wb") as fh:
                    fh.write(b"\xff\xd8pretend jpeg")
                self.assertEqual(stat.S_IMODE(os.stat(dst).st_mode) & 0o077, 0o044)
                media._private(dst)
                self.assertEqual(stat.S_IMODE(os.stat(dst).st_mode) & 0o077, 0,
                                 "a cached photo is still readable by other accounts")
        finally:
            os.umask(old)

    def test_cache_directories_are_private_and_repaired(self):
        from pearmsg import daemon
        old = os.umask(0o022)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                d = os.path.join(tmp, "previews")
                os.makedirs(d)                      # as an older version left it: 0755
                self.assertNotEqual(stat.S_IMODE(os.stat(d).st_mode) & 0o077, 0)
                daemon._private_dir(d)
                self.assertEqual(stat.S_IMODE(os.stat(d).st_mode) & 0o077, 0,
                                 "an existing cache directory was not tightened")
        finally:
            os.umask(old)


class ClipboardImageTest(unittest.TestCase):
    """A pasted image is read with a size cap and a deadline: the clipboard's owner decides
    what comes down the pipe and for how long."""

    def setUp(self):
        from pearmsg import daemon as D
        self.D = D
        self.tmp = tempfile.TemporaryDirectory()
        self.bin = os.path.join(self.tmp.name, "bin")
        os.makedirs(self.bin)
        with open(os.path.join(self.bin, "wl-paste"), "w") as f:
            f.write('#!/bin/sh\n[ "$1" = --list-types ] && { echo image/png; exit 0; }\n'
                    'case "$FAKE_CLIP" in ok) head -c 2000 /dev/zero ;; huge) exec cat /dev/zero ;;'
                    ' hang) exec sleep 30 ;; esac\n')
        os.chmod(os.path.join(self.bin, "wl-paste"), 0o755)
        self.env = {k: os.environ.get(k) for k in ("PATH", "FAKE_CLIP")}
        os.environ["PATH"] = self.bin + os.pathsep + os.environ["PATH"]
        self.runtime, D.RUNTIME = D.RUNTIME, self.tmp.name

    def tearDown(self):
        self.D.RUNTIME = self.runtime
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def paste(self, mode, cap=None):
        from gi.repository import GLib
        os.environ["FAKE_CLIP"] = mode
        out = []
        fake = type("F", (), {})()
        fake._file_info = lambda p: self.D.Daemon._file_info(fake, p)
        fake._send = lambda c, m: out.append(m)
        old = self.D.CLIP_IMAGE_MAX
        if cap:
            self.D.CLIP_IMAGE_MAX = cap
        try:
            start = time.monotonic()
            self.D.Daemon._clipboard_image(fake, None, 1)
            ctx = GLib.MainContext.default()
            while not out and time.monotonic() - start < 20:
                ctx.iteration(False)
                time.sleep(0.01)
        finally:
            self.D.CLIP_IMAGE_MAX = old
        left = os.listdir(os.path.join(self.tmp.name, "outgoing"))
        return out[0]["file"], left, time.monotonic() - start

    def test_an_image_is_saved(self):
        info, left, _ = self.paste("ok")
        self.assertEqual(info["size"], 2000)
        self.assertEqual(len(left), 1)

    def test_too_big_is_dropped(self):
        info, left, _ = self.paste("huge", cap=1 << 20)
        self.assertIsNone(info)
        self.assertEqual(left, [])

    def test_a_stalled_provider_hits_the_deadline(self):
        info, left, took = self.paste("hang")
        self.assertIsNone(info)
        self.assertEqual(left, [])
        self.assertLess(took, 12)


def _with_orientation(jpeg: bytes, orientation: int) -> bytes:
    """The JPEG with an APP1 EXIF block carrying only an Orientation tag, as a camera writes it."""
    import struct
    tiff = b"MM\0*" + struct.pack(">I", 8) + struct.pack(">H", 1) \
        + struct.pack(">HHIHH", 0x0112, 3, 1, orientation, 0) + struct.pack(">I", 0)
    body = b"Exif\0\0" + tiff
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body + jpeg[2:]


@unittest.skipUnless(__import__("shutil").which("ffmpeg"), "needs ffmpeg")
class PhotoOrientationTest(unittest.TestCase):
    """iPhone photos showed sideways (#2). BlueBubbles 1.9.12 answers ?width= with a PNG of the
    stored pixels and no orientation tag; only the original's EXIF says how to turn it."""

    W, H = 160, 120                                # stored (sensor) shape: landscape

    def setUp(self):
        import subprocess
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Asymmetric: a red block in the top-left corner on a blue/green gradient.
        self.src_png = os.path.join(self.tmp.name, "src.png")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        f"color=c=blue:s={self.W}x{self.H},geq=r='if(lt(X,40)*lt(Y,30),255,0)':"
                        f"g='X':b='Y*2'", "-frames:v", "1", self.src_png], check=True)
        jpg = os.path.join(self.tmp.name, "src.jpg")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", self.src_png, "-q:v", "2", jpg],
                       check=True)
        with open(jpg, "rb") as f:
            self.jpeg = f.read()
        with open(self.src_png, "rb") as f:
            self.png = f.read()

    def pixels(self, path, w, h):
        import subprocess
        return subprocess.run(["ffmpeg", "-loglevel", "error", "-i", path, "-s", f"{w}x{h}",
                               "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                              capture_output=True, check=True).stdout

    def assertSamePicture(self, a, b, w, h):
        pa, pb = self.pixels(a, w, h), self.pixels(b, w, h)
        self.assertEqual(len(pa), w * h)
        self.assertEqual(len(pb), w * h)
        diff = sum(abs(x - y) for x, y in zip(pa, pb)) / (w * h)
        self.assertLess(diff, 6, f"pictures differ (mean {diff:.1f})")

    def test_image_info(self):
        from pearmsg import media
        self.assertEqual(media.image_info(self.png), (1, self.W, self.H))
        self.assertEqual(media.image_info(self.jpeg), (1, self.W, self.H))
        for o in range(1, 9):
            with self.subTest(orientation=o):
                self.assertEqual(media.image_info(_with_orientation(self.jpeg, o)), (o, self.W, self.H))
        self.assertEqual(media.image_info(b"not an image"), (1, 0, 0))
        self.assertEqual(media.image_info(self.jpeg[:40]), (1, 0, 0))   # cut short

    def test_filters_match_ffmpeg_autorotate(self):
        """Each filter turns the stored pixels the way ffmpeg itself turns a tagged JPEG."""
        import subprocess
        from pearmsg import media
        for o, vf in media._ORIENT_FILTER.items():
            with self.subTest(orientation=o):
                tagged = os.path.join(self.tmp.name, f"o{o}.jpg")
                with open(tagged, "wb") as f:
                    f.write(_with_orientation(self.jpeg, o))
                auto = os.path.join(self.tmp.name, f"auto{o}.png")
                ours = os.path.join(self.tmp.name, f"ours{o}.png")
                subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", tagged, auto], check=True)
                subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", self.src_png, "-vf", vf, ours],
                               check=True)
                w, h = (self.H, self.W) if o >= 5 else (self.W, self.H)
                self.assertSamePicture(auto, ours, w, h)

    def serve(self, preview: bytes, original: bytes):
        import http.server, threading
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                body = preview if "width=" in self.path else original
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return BB.Client(f"http://127.0.0.1:{server.server_port}", "pw"), seen

    def preview_of(self, preview, original):
        from pearmsg import media
        client, seen = self.serve(preview, original)
        dst = os.path.join(self.tmp.name, "out-upright.jpg")
        media.photo_preview(client, "at_0_ABC", dst)
        return dst, seen

    def test_a_sideways_preview_is_turned_upright(self):
        """The reported case: untagged PNG preview, original tagged 6 (portrait)."""
        from pearmsg import media
        dst, _ = self.preview_of(self.png, _with_orientation(self.jpeg, 6))
        with open(dst, "rb") as f:
            self.assertEqual(media.image_info(f.read())[1:], (self.H, self.W), "still sideways")
        tagged = os.path.join(self.tmp.name, "o6.jpg")
        with open(tagged, "wb") as f:
            f.write(_with_orientation(self.jpeg, 6))
        self.assertSamePicture(dst, tagged, self.H, self.W)   # ffmpeg autorotates the reference

    def test_an_upright_preview_is_not_turned_again(self):
        """A server that already turned its copy (and dropped the tag) must not get it turned twice."""
        import subprocess
        from pearmsg import media
        upright = os.path.join(self.tmp.name, "upright.png")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", self.src_png, "-vf", "transpose=1",
                        upright], check=True)
        with open(upright, "rb") as f:
            dst, _ = self.preview_of(f.read(), _with_orientation(self.jpeg, 6))
        with open(dst, "rb") as f:
            self.assertEqual(media.image_info(f.read())[1:], (self.H, self.W))
        self.assertSamePicture(dst, upright, self.H, self.W)

    def test_a_tagged_preview_is_left_to_ffmpeg(self):
        tagged = _with_orientation(self.jpeg, 6)
        dst, seen = self.preview_of(tagged, tagged)
        self.assertEqual(len(seen), 1, "the original was fetched although the preview had its tag")
        from pearmsg import media
        with open(dst, "rb") as f:
            self.assertEqual(media.image_info(f.read())[1:], (self.H, self.W))

    def test_an_untagged_original_changes_nothing(self):
        dst, _ = self.preview_of(self.png, self.jpeg)
        self.assertSamePicture(dst, self.src_png, self.W, self.H)


class BlueBubblesResponseLimitTest(unittest.TestCase):
    """Replies from the Mac were read whole into memory (marketplace review of 718464e)."""

    def serve(self, handler_body):
        import http.server, threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                handler_body(self)

            do_POST = do_GET

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def big(self, h, code=200, extra=()):
        h.send_response(code)
        for k, v in extra:
            h.send_header(k, v)
        h.send_header("Content-Length", str(8 * 1024 * 1024))
        h.end_headers()
        try:
            for _ in range(8):
                h.wfile.write(b"[" * (1024 * 1024))
        except OSError:
            pass

    def test_an_oversized_answer_is_refused(self):
        url = self.serve(self.big)
        old = BB.MAX_RESPONSE
        BB.MAX_RESPONSE = 1024 * 1024
        try:
            with self.assertRaises(BB.BBError) as cm:
                BB.Client(url, "pw")._req("GET", "/ping")
        finally:
            BB.MAX_RESPONSE = old
        self.assertIn("larger than", str(cm.exception))

    def test_a_redirect_is_not_followed(self):
        """Following one drains the hop with urllib's unbounded read and sends the password on."""
        paths = []

        def handler(h):
            paths.append(h.path)
            if h.path.startswith("/api/v1/ping"):
                self.big(h, 302, [("Location", "/elsewhere")])
            else:
                h.send_response(200)
                h.send_header("Content-Length", "2")
                h.end_headers()
                h.wfile.write(b"{}")
        url = self.serve(handler)
        with self.assertRaises(BB.BBError) as cm:
            BB.Client(url, "pw")._req("GET", "/ping")
        self.assertIn("HTTP 302", str(cm.exception))
        self.assertEqual(len(paths), 1, f"the redirect was followed: {paths}")

    def test_an_oversized_preview_is_refused(self):
        from pearmsg import media
        url = self.serve(self.big)
        old = media.MAX_PREVIEW
        media.MAX_PREVIEW = 1024 * 1024
        try:
            with tempfile.TemporaryDirectory() as tmp, self.assertRaises(media.MediaError):
                media.photo_preview(BB.Client(url, "pw"), "at_0_ABC", os.path.join(tmp, "x.jpg"))
        finally:
            media.MAX_PREVIEW = old


class LinkPreviewDeadlineTest(unittest.TestCase):
    """Review of 35bddb8: the 8 s timeout is per socket wait, so a page that sends a byte every
    few seconds held a preview worker for as long as it liked."""

    def setUp(self):
        import http.server, threading
        from pearmsg import linkpreview
        self.lp = linkpreview

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                body = b"<html><head><title>ok</title></head></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                if self.path == "/drip":
                    self.send_header("Content-Length", "30")
                    self.end_headers()
                    try:
                        for _ in range(30):            # one byte every 0.3 s: never idle for 8 s, 9 s in all
                            self.wfile.write(b"x")
                            self.wfile.flush()
                            time.sleep(0.3)
                    except OSError:
                        pass
                    return
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        saved = (linkpreview._is_public, linkpreview.DEADLINE)
        linkpreview._is_public = lambda ip: True       # the address rules have their own tests
        linkpreview.DEADLINE = 2

        def restore():
            linkpreview._is_public, linkpreview.DEADLINE = saved
            self.server.shutdown()
        self.addCleanup(restore)

    def test_a_dripping_page_is_cut_off_at_the_deadline(self):
        start = time.monotonic()
        with self.assertRaises(self.lp.Blocked):
            self.lp.fetch(self.base + "/drip")
        took = time.monotonic() - start
        self.assertLess(took, 4, f"the fetch ran {took:.1f} s against a 2 s deadline")

    def test_the_next_link_still_works(self):
        with self.assertRaises(self.lp.Blocked):
            self.lp.fetch(self.base + "/drip")
        self.assertEqual(self.lp.fetch(self.base + "/page").get("title"), "ok")
        self.assertIsNone(self.lp._budget.deadline, "the deadline leaked to the next fetch")


class LinkPreviewAdmissionTest(unittest.TestCase):
    """One thread per distinct link, with no limit: now LINK_PREVIEW_SLOTS at once and at most
    LINK_PREVIEW_QUEUE waiting; past that the window is told to ask again later."""

    def test_past_the_queue_no_thread_is_started(self):
        import threading
        from pearmsg import daemon as D
        sent = []
        fake = type("F", (), {})()
        fake.settings = {"linkPreviews": True}
        fake.store = type("S", (), {"link_preview": lambda self, u: None})()
        fake._send = lambda c, m: sent.append(m)
        fake._link_slots = threading.BoundedSemaphore(D.LINK_PREVIEW_SLOTS)
        fake._link_waiting = {f"https://example.com/{i}": [object()]
                              for i in range(D.LINK_PREVIEW_SLOTS + D.LINK_PREVIEW_QUEUE)}
        before = threading.active_count()
        D.Daemon._link_preview(fake, "conn", "https://example.com/one-more")
        self.assertEqual(threading.active_count(), before, "a fetch thread was started anyway")
        self.assertEqual(sent, [{"ev": "link_preview", "url": "https://example.com/one-more",
                                 "ok": False, "busy": True}])
        self.assertNotIn("https://example.com/one-more", fake._link_waiting)

    def test_the_window_asks_again_after_busy(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "app", "shell.qml")) as f:
            src = f.read()
        self.assertIn("if (d.busy) delete l[d.url];", src)


class AttachmentPathTest(unittest.TestCase):
    """Review of 35bddb8: the server's attachment GUID was part of the cache file name, so a GUID
    such as "/tmp/pm" or "../../x" put a preview outside the cache."""

    def test_cache_names_never_carry_the_guid(self):
        from pearmsg import daemon as D
        for guid in ("/tmp/pm", "../../../x", "at_0_ABC/../../y", "a\x00b", "é/..", "x" * 200):
            with self.subTest(guid=guid):
                key = D._file_key(guid)
                self.assertRegex(key, r"^[0-9a-f]{32}$")
        self.assertNotEqual(D._file_key("at_0_A"), D._file_key("at_0_B"))

    def test_a_hostile_guid_stays_in_the_cache(self):
        import threading
        from pearmsg import daemon as D, media
        with tempfile.TemporaryDirectory() as tmp:
            outside = os.path.join(tmp, "outside")
            os.makedirs(outside)
            saved = (D.CACHE, D.RUNTIME, media.photo_preview)
            D.CACHE, D.RUNTIME = os.path.join(tmp, "cache"), os.path.join(tmp, "run")
            asked = []

            def fake_preview(client, guid, dst):
                asked.append(dst)
                with open(dst, "wb") as f:
                    f.write(b"jpeg")
                return dst
            media.photo_preview = fake_preview
            try:
                fake = _FakeDaemon(D, client=object(), bb_online=True)
                for guid in (outside + "/pm", "../../outside/pm"):
                    D.Daemon._attachment(fake, None, 1, guid, "p.jpg", "image/jpeg")
                deadline = time.monotonic() + 5
                while len(asked) < 2 and time.monotonic() < deadline:
                    time.sleep(0.05)
            finally:
                D.CACHE, D.RUNTIME, media.photo_preview = saved
            self.assertEqual(len(asked), 2)
            for dst in asked:
                self.assertEqual(os.path.dirname(dst), os.path.join(tmp, "cache", "previews"), dst)
            self.assertEqual(os.listdir(outside), [], "a file was created outside the cache")


class EffectBoundTest(unittest.TestCase):
    """Review of 35bddb8: every character of a message with a text effect becomes its own item,
    and nothing bounded how many."""

    def test_a_long_message_keeps_no_effect(self):
        from pearmsg import store
        long = "a" * 100_000
        segs = store._segments(long, [{"start": 0, "length": len(long), "styles": [], "effect": "jitter"}])
        self.assertTrue(segs)
        self.assertFalse(any(s["effect"] for s in segs), "a 100,000-character message kept its effect")
        short = "hello there"
        segs = store._segments(short, [{"start": 0, "length": len(short), "styles": ["bold"], "effect": "jitter"}])
        self.assertEqual([(s["effect"], s["styles"]) for s in segs], [("jitter", ["bold"])])
        segs = store._segments(long, [{"start": 0, "length": 5, "styles": ["bold"], "effect": "big"}])
        self.assertEqual(segs[0]["styles"], ["bold"], "styles must survive dropping the effect")

    def test_runs_are_capped(self):
        from pearmsg import store
        text = "ab" * 5000
        runs = [{"start": i, "length": 1, "styles": ["bold" if i % 2 else "italic"], "effect": ""}
                for i in range(10_000)]
        self.assertLessEqual(len(store._segments(text, runs)), 2 * store.MAX_RUNS + 1)
        attributed = [{"runs": [{"range": [i, 1], "attributes": {"__kIMTextBoldAttributeName": 1}}
                                for i in range(10_000)]}]
        self.assertEqual(len(BB.text_runs(attributed)), store.MAX_RUNS)

    @unittest.skipUnless(__import__("shutil").which("quickshell"), "needs quickshell")
    def test_the_component_builds_at_most_its_limit(self):
        """The real EffectText, offscreen: 30,000 characters of jitter (1.2.10 was still building
        it after 100 s)."""
        import shutil, subprocess
        app = os.path.join(os.path.dirname(__file__), "..", "..", "app")
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(os.path.join(app, "EffectText.qml"), tmp)
            with open(os.path.join(tmp, "shell.qml"), "w") as f:
                f.write('''import QtQuick
import Quickshell
ShellRoot {
    EffectText {
        id: et
        width: 400
        segments: [{ text: "ab cd ".repeat(Number(Quickshell.env("ET_TIMES"))), styles: [], effect: "jitter" }]
    }
    Timer {
        interval: 200; running: true
        onTriggered: {
            let n = 0;
            for (let r = 0; r < et.children.length; r++)
                for (const g of et.children[r].children || []) if (g.toString().indexOf("Glyph") >= 0) n++;
            console.warn("GLYPHS " + n);
            Qt.quit();
        }
    }
}
''')
            counts = {}
            for times in (10, 5000):
                env = dict(os.environ, QT_QPA_PLATFORM="offscreen", ET_TIMES=str(times))
                out = subprocess.run(["quickshell", "-p", tmp], env=env, capture_output=True, text=True,
                                     timeout=60).stdout
                m = re.search(r"GLYPHS (\d+)", out)
                self.assertTrue(m, out[-500:])
                counts[times] = int(m.group(1))
        self.assertEqual(counts[10], 60, "a short message lost letters")
        self.assertEqual(counts[5000], 500)


@unittest.skipUnless(__import__("shutil").which("ffmpeg"), "needs ffmpeg")
class PixelBoundTest(unittest.TestCase):
    """Review of 35bddb8: a 995,368-byte PNG declaring 16000 x 16000 is under the byte cap but
    decodes to a 1 GB frame. 1.3 GB peak in ffmpeg on fedora before; refused now."""

    @staticmethod
    def huge_png(w=16000, h=16000) -> bytes:
        import struct, zlib
        def chunk(t, d):
            return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
        c = zlib.compressobj(9)
        row = b"\0" * (w * 4 + 1)
        data = b"".join(c.compress(row) for _ in range(h)) + c.flush()
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
                + chunk(b"IDAT", data) + chunk(b"IEND", b""))

    def test_the_header_check_refuses_it(self):
        from pearmsg import media
        png = self.huge_png()
        self.assertEqual(len(png), 995_368)                 # the reviewer's file, byte for byte in size
        served = PhotoOrientationTest.serve(self, png, png)
        client, _seen = served
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(media.MediaError):
            media.photo_preview(client, "at_0_ABC", os.path.join(tmp, "x.thumb.jpg"))

    def test_ffmpeg_itself_refuses_it(self):
        """The decoder limit, for a picture whose header this code can't read."""
        import resource
        from pearmsg import media
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in")
            with open(src, "wb") as f:
                f.write(self.huge_png())
            start = time.monotonic()
            with media._Watchdog(30) as dog:
                self.assertFalse(media._to_jpeg(src, os.path.join(tmp, "out.jpg"), dog, 600))
            self.assertLess(time.monotonic() - start, 5)
            # the whole test process's children: a full decode alone peaks past 1 GB
            self.assertLess(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss, 600_000)


class DaemonAttributesTest(unittest.TestCase):
    """1.2.11 read self._link_slots, which nothing ever set: every uncached link preview raised
    in its worker. A fake daemon in the test had it, so the tests passed. This reads the real
    class: every attribute a method reads must be assigned somewhere in it (or be a method)."""

    def test_every_attribute_read_is_set(self):
        import ast, inspect
        from pearmsg import daemon as D
        tree = ast.parse(inspect.getsource(D.Daemon))
        cls = tree.body[0]
        defined = {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        defined |= {t.id for n in cls.body if isinstance(n, ast.Assign) for t in n.targets
                    if isinstance(t, ast.Name)}
        assigned, read = set(), {}
        for node in ast.walk(cls):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
                if isinstance(node.ctx, ast.Store):
                    assigned.add(node.attr)
                else:
                    read.setdefault(node.attr, node.lineno)
        missing = {a: ln for a, ln in read.items() if a not in assigned and a not in defined}
        self.assertEqual(missing, {}, "read but never set (attribute: line in class)")


class _FakeDaemon:
    """Just enough of a daemon for one method, with the real class's own __init__ values."""

    def __init__(self, D, **kw):
        import threading
        self.settings = {"linkPreviews": True}
        self.store = type("S", (), {"link_preview": lambda s, u: None,
                                    "save_link_preview": lambda s, u, p: None})()
        self.conns = []
        self.sent = []
        self._send = lambda c, m: self.sent.append(m)
        self._link_waiting = {}
        self._link_slots = threading.BoundedSemaphore(D.LINK_PREVIEW_SLOTS)
        self._media_slots = threading.BoundedSemaphore(D.MEDIA_SLOTS)
        self._media_jobs = 0
        self._prune_media = lambda: None
        self.__dict__.update(kw)


def _spin(until, seconds=10):
    from gi.repository import GLib
    ctx = GLib.MainContext.default()
    end = time.monotonic() + seconds
    while not until() and time.monotonic() < end:
        ctx.iteration(False)
        time.sleep(0.01)


class WorkerCleanupTest(unittest.TestCase):
    """A worker that fails in any way still answers and gives back its place in the queue."""

    def test_a_failing_link_preview_leaves_no_waiting_entry(self):
        from pearmsg import daemon as D, linkpreview
        fake = _FakeDaemon(D)
        fake.conns = ["conn"]
        saved = linkpreview.fetch
        linkpreview.fetch = lambda url: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            D.Daemon._link_preview(fake, "conn", "https://example.com/x")
            _spin(lambda: fake.sent)
        finally:
            linkpreview.fetch = saved
        self.assertEqual(fake._link_waiting, {})
        self.assertEqual(fake.sent[0]["ok"], False)

    def test_previews_take_turns_and_give_their_place_back(self):
        from pearmsg import daemon as D, media
        with tempfile.TemporaryDirectory() as tmp:
            saved = (D.CACHE, D.RUNTIME, media.photo_preview)
            D.CACHE, D.RUNTIME = os.path.join(tmp, "c"), os.path.join(tmp, "r")
            media.photo_preview = lambda client, guid, dst: (_ for _ in ()).throw(ValueError("odd"))
            try:
                fake = _FakeDaemon(D, client=object(), bb_online=True)
                fake._media_jobs = D.MEDIA_SLOTS + D.MEDIA_QUEUE
                D.Daemon._attachment(fake, None, 1, "at_0_A", "p.jpg", "image/jpeg")
                self.assertEqual(fake.sent[-1].get("busy"), True, "past the queue it must answer busy")
                fake._media_jobs = 0
                D.Daemon._attachment(fake, None, 2, "at_0_B", "p.jpg", "image/jpeg")
                _spin(lambda: len(fake.sent) == 2)
            finally:
                D.CACHE, D.RUNTIME, media.photo_preview = saved
        self.assertEqual(fake.sent[-1]["error"], "odd")
        self.assertEqual(fake._media_jobs, 0, "a failed preview kept its place in the queue")


@unittest.skipUnless(__import__("shutil").which("openssl"), "needs openssl")
class LinkPreviewTLSDeadlineTest(unittest.TestCase):
    """The deadline held the socket object TLS had detached from its descriptor, so it could not
    end a TLS handshake or body (review of 6d7e440)."""

    def setUp(self):
        import ssl, subprocess, threading
        from pearmsg import linkpreview
        self.lp = linkpreview
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cert, key = os.path.join(self.tmp.name, "c.pem"), os.path.join(self.tmp.name, "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        self.server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.server_ctx.load_cert_chain(cert, key)
        client_ctx = ssl.create_default_context(cafile=cert)
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        self.mode = "drip"
        self.held = []

        def serve():
            while True:
                try:
                    conn, _ = self.listener.accept()
                except OSError:
                    return
                self.held.append(conn)
                threading.Thread(target=self.handle, args=(conn,), daemon=True).start()
        threading.Thread(target=serve, daemon=True).start()
        saved = (linkpreview._is_public, linkpreview.DEADLINE, linkpreview._opener)
        linkpreview._is_public = lambda ip: True
        linkpreview.DEADLINE = 2
        linkpreview._opener = urllib.request.build_opener(
            linkpreview._PinnedHTTPHandler, linkpreview._PinnedHTTPSHandler(context=client_ctx),
            linkpreview._Redirects)

        def restore():
            linkpreview._is_public, linkpreview.DEADLINE, linkpreview._opener = saved
            self.listener.close()
            for c in self.held:
                try:
                    c.close()
                except OSError:
                    pass
        self.addCleanup(restore)

    def handle(self, conn):
        try:
            if self.mode == "stall-handshake":
                time.sleep(30)                       # TCP accepted, TLS never answered
                return
            tls = self.server_ctx.wrap_socket(conn, server_side=True)
            tls.recv(4096)
            if self.mode == "ok":
                body = b"<html><head><title>ok</title></head></html>"
                tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: "
                            + str(len(body)).encode() + b"\r\n\r\n" + body)
                return
            tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 30\r\n\r\n")
            for _ in range(30):                      # one byte every 0.3 s over TLS
                tls.sendall(b"x")
                time.sleep(0.3)
        except OSError:
            pass

    def timed(self):
        start = time.monotonic()
        with self.assertRaises((self.lp.Blocked, OSError)):
            self.lp.fetch(f"https://127.0.0.1:{self.port}/")
        return time.monotonic() - start

    def test_a_dripping_tls_body_is_cut_off(self):
        took = self.timed()
        self.assertLess(took, 4, f"TLS body ran {took:.1f} s against a 2 s deadline")

    def test_a_stalled_tls_handshake_is_cut_off(self):
        self.mode = "stall-handshake"
        took = self.timed()
        self.assertLess(took, 4, f"TLS handshake ran {took:.1f} s against a 2 s deadline")

    def test_a_normal_tls_page_still_loads(self):
        self.mode = "ok"
        self.assertEqual(self.lp.fetch(f"https://127.0.0.1:{self.port}/").get("title"), "ok")


class MediaTransferBoundTest(unittest.TestCase):
    """Review of 6d7e440: a moov-first video thumbnail streamed with no overall byte or time
    limit, and an opened original had no byte limit."""

    def setUp(self):
        import http.server, threading
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mode = "flood"
        self.sent = [0]
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                head = b"\0\0\0\x08moov" + b"\0" * 1000          # index first: streamed to ffmpeg
                try:
                    self.wfile.write(head)
                    test.sent[0] += len(head)
                    while test.sent[0] < 200 * 1024 * 1024:
                        if test.mode == "drip":
                            self.wfile.write(b"x")
                            self.wfile.flush()
                            test.sent[0] += 1
                            time.sleep(0.2)
                        else:
                            self.wfile.write(b"x" * 65536)
                            test.sent[0] += 65536
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.client = BB.Client(f"http://127.0.0.1:{server.server_port}", "pw")
        # an ffmpeg that eats its input and never finds a frame
        bindir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "ffmpeg"), "w") as f:
            f.write("#!/bin/sh\nexec cat > /dev/null\n")
        os.chmod(os.path.join(bindir, "ffmpeg"), 0o755)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = bindir + os.pathsep + old_path
        from pearmsg import media
        self.media = media
        saved = (media.AUTO_VIDEO, media.THUMB_DEADLINE, media.PREVIEW_WAIT)
        media.AUTO_VIDEO, media.THUMB_DEADLINE, media.PREVIEW_WAIT = 2 * 1024 * 1024, 2, 1

        def restore():
            os.environ["PATH"] = old_path
            media.AUTO_VIDEO, media.THUMB_DEADLINE, media.PREVIEW_WAIT = saved
        self.addCleanup(restore)

    def thumb(self):
        dst = os.path.join(self.tmp.name, "v.thumb.jpg")
        start = time.monotonic()
        with self.assertRaises(self.media.MediaError):
            self.media.video_thumb(self.client, "at_0_V", 0, dst, self.tmp.name)
        return time.monotonic() - start

    def test_a_flooding_stream_stops_at_the_byte_limit(self):
        took = self.thumb()
        self.assertLess(took, 10)
        # what the client read is at most the limit plus a chunk and the socket buffers
        self.assertLess(self.sent[0], 2 * 1024 * 1024 + 8 * 1024 * 1024,
                        f"{self.sent[0]} bytes went out for a 2 MB limit")

    def test_a_dripping_stream_stops_at_the_deadline(self):
        self.mode = "drip"
        took = self.thumb()
        self.assertLess(took, 2 + 1 + 3, f"ran {took:.1f} s against a 2 s deadline")

    def test_an_original_stops_past_its_size(self):
        dst = os.path.join(self.tmp.name, "orig.mov")
        with self.assertRaises(self.media.MediaError):
            self.media.original(self.client, "at_0_V", dst, 1024 * 1024)
        self.assertFalse(os.path.exists(dst))
        self.assertFalse(os.path.exists(dst + ".part"), "the partial download was left behind")


class PhoneFileBoundTest(unittest.TestCase):
    def test_read_capped(self):
        from pearmsg import iphone
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "f")
            with open(p, "wb") as f:
                f.write(b"a" * 100)
            self.assertEqual(iphone.read_capped(p, 100), b"a" * 100)
            self.assertIsNone(iphone.read_capped(p, 99))


class RealDaemonLinkPreviewTest(unittest.TestCase):
    """The real Daemon.__init__ and _link_preview end to end against a local page, with only
    D-Bus, the phone and the database path stubbed. 1.2.11's previews never got this far."""

    def test_a_link_preview_arrives(self):
        import http.server, threading
        from unittest import mock
        from pearmsg import daemon as D, linkpreview

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"<html><head><title>a real page</title></head></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(D, "DATA", tmp), mock.patch.object(D, "CACHE", tmp), \
                mock.patch.object(D.dbus, "SystemBus"), mock.patch.object(D.dbus, "SessionBus"), \
                mock.patch.object(D.dbus.mainloop.glib, "DBusGMainLoop"), \
                mock.patch.object(D.IP, "AudioGuard"), mock.patch.object(D.IP, "Phone"), \
                mock.patch.object(D.IP, "Pairing"), \
                mock.patch.object(linkpreview, "_is_public", lambda ip: True):
            d = D.Daemon()
            sent = []
            d.conns = ["conn"]
            d._send = lambda c, m: sent.append(m)
            url = f"http://127.0.0.1:{server.server_port}/page"
            d._link_preview("conn", url)
            _spin(lambda: sent)
            d.store.db.close()
        self.assertTrue(sent, "no answer: the worker died")
        self.assertEqual((sent[0]["ok"], sent[0].get("title")), (True, "a real page"))
        self.assertEqual(d._link_waiting, {})


def _within(test, fn, seconds):
    """Run fn on a thread; fail (without hanging the suite) if it isn't over in `seconds`.
    Returns (elapsed, exception or None)."""
    import threading
    out = {}

    def run():
        start = time.monotonic()
        try:
            fn()
        except BaseException as e:
            out["error"] = e
        out["took"] = time.monotonic() - start
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    test.assertFalse(t.is_alive(), f"still running after {seconds} s")
    return out["took"], out.get("error")


class _StallServer:
    """A TCP server whose every connection is handed to `serve(conn)`."""

    def __init__(self, serve):
        import threading
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.conns = []
        self.serve = serve
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        import threading
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(c)
            threading.Thread(target=self._run, args=(c,), daemon=True).start()

    def _run(self, c):
        try:
            self.serve(c)
        except OSError:
            pass

    def close(self):
        self.sock.close()
        for c in self.conns:
            try:
                c.close()
            except OSError:
                pass


class MediaWholeDeadlineTest(unittest.TestCase):
    """Review of e08f20d: the decoder-pipe write and close ran before any timed wait, and a
    photo download had no deadline for the whole of it - only per wait, which a server that
    sends a byte now and then, or never answers a TLS handshake, never trips."""

    def setUp(self):
        from pearmsg import media
        self.media = media
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        saved = (media.PHOTO_DEADLINE, media.THUMB_DEADLINE, media.PREVIEW_WAIT, media.AUTO_VIDEO)
        # the per-wait timeout well past the deadline: only the deadline can end these
        media.PHOTO_DEADLINE, media.THUMB_DEADLINE, media.PREVIEW_WAIT = 2, 2, 30
        media.AUTO_VIDEO = 64 * 1024 * 1024

        def restore():
            (media.PHOTO_DEADLINE, media.THUMB_DEADLINE, media.PREVIEW_WAIT,
             media.AUTO_VIDEO) = saved
        self.addCleanup(restore)

    def server(self, serve):
        s = _StallServer(serve)
        self.addCleanup(s.close)
        return s

    def photo(self, url):
        client = BB.Client(url, "pw")
        dst = os.path.join(self.tmp.name, "p.jpg")
        took, err = _within(self, lambda: self.media.photo_preview(client, "at_0_P", dst), 12)
        self.assertIsInstance(err, self.media.MediaError)
        self.assertLess(took, 2 + 1.5, f"ran {took:.1f} s against a 2 s deadline")

    def test_headers_sent_a_byte_at_a_time(self):
        def serve(c):
            c.recv(65536)
            c.sendall(b"HTTP/1.1 200 OK\r\n")
            while True:
                c.sendall(b"X")
                time.sleep(0.3)
        s = self.server(serve)
        self.photo(f"http://127.0.0.1:{s.port}")

    def test_a_body_sent_a_byte_at_a_time(self):
        def serve(c):
            c.recv(65536)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
            while True:
                c.sendall(b"x")
                time.sleep(0.3)
        s = self.server(serve)
        self.photo(f"http://127.0.0.1:{s.port}")

    def test_a_tls_handshake_that_never_answers(self):
        def serve(c):
            c.recv(65536)
            time.sleep(60)
        s = self.server(serve)
        self.photo(f"https://127.0.0.1:{s.port}")

    @unittest.skipUnless(os.path.exists("/bin/sh"), "needs sh")
    def test_an_ffmpeg_that_stops_reading_its_pipe(self):
        # moov first, so it streams into ffmpeg; this ffmpeg never reads, so the pipe fills and
        # the write blocks - before any check of the deadline could run.
        bindir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "ffmpeg"), "w") as f:
            f.write("#!/bin/sh\nexec sleep 1000\n")
        os.chmod(os.path.join(bindir, "ffmpeg"), 0o755)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = bindir + os.pathsep + old_path
        self.addCleanup(os.environ.__setitem__, "PATH", old_path)

        def serve(c):
            c.recv(65536)
            c.sendall(b"HTTP/1.1 200 OK\r\n\r\n" + b"\0\0\0\x08moov")
            while True:
                c.sendall(b"x" * 65536)
        s = self.server(serve)
        client = BB.Client(f"http://127.0.0.1:{s.port}", "pw")
        dst = os.path.join(self.tmp.name, "v.jpg")
        took, err = _within(self, lambda: self.media.video_thumb(client, "at_0_V", 0, dst,
                                                                 self.tmp.name), 12)
        self.assertIsInstance(err, self.media.MediaError)
        self.assertLess(took, 2 + 1.5, f"ran {took:.1f} s against a 2 s deadline")
        self.assertFalse(os.path.exists(dst))

    def test_an_opened_original_has_a_deadline(self):
        from unittest import mock

        def serve(c):
            c.recv(65536)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
            while True:
                c.sendall(b"x")
                time.sleep(0.3)
        s = self.server(serve)
        client = BB.Client(f"http://127.0.0.1:{s.port}", "pw")
        dst = os.path.join(self.tmp.name, "o.bin")
        with mock.patch.object(self.media, "original_deadline", lambda size: 2):
            took, err = _within(self, lambda: self.media.original(client, "at_0_O", dst, 100000), 12)
        self.assertIsInstance(err, self.media.MediaError)
        self.assertLess(took, 2 + 1.5)
        self.assertFalse(os.path.exists(dst) or os.path.exists(dst + ".part"))

    def test_a_normal_photo_still_arrives(self):
        """The watchdog's duplicate descriptors are closed, and a quick answer is untouched."""
        import shutil as sh
        if not sh.which("ffmpeg"):
            self.skipTest("needs ffmpeg")
        png = os.path.join(self.tmp.name, "src.png")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=red:s=64x48",
                        "-frames:v", "1", png], check=True)
        body = open(png, "rb").read()

        def serve(c):
            while c.recv(65536):
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        s = self.server(serve)
        before = len(os.listdir("/proc/self/fd"))
        client = BB.Client(f"http://127.0.0.1:{s.port}", "pw")
        dst = os.path.join(self.tmp.name, "p.jpg")
        took, err = _within(self, lambda: self.media.photo_preview(client, "at_0_P", dst), 12)
        self.assertIsNone(err)
        self.assertTrue(os.path.getsize(dst) > 0)
        s.close()                       # the server's own ends of the connections
        time.sleep(0.2)
        self.assertLessEqual(len(os.listdir("/proc/self/fd")), before)


class LinkPreviewResolverDeadlineTest(unittest.TestCase):
    """Review of e08f20d: name resolution ran outside the link-preview deadline."""

    def test_a_lookup_that_never_answers(self):
        from unittest import mock
        from pearmsg import linkpreview as LP
        release = __import__("threading").Event()
        self.addCleanup(release.set)

        def slow(*a, **kw):
            release.wait(30)
            raise socket.gaierror("gave up")
        with mock.patch.object(LP, "DEADLINE", 1), mock.patch.object(LP.socket, "getaddrinfo", slow):
            took, err = _within(self, lambda: LP.fetch("http://example.invalid/"), 10)
        self.assertIsInstance(err, LP.Blocked)
        self.assertEqual(str(err), "too slow")
        self.assertLess(took, 1 + 1)

    def test_stuck_lookups_are_capped(self):
        from unittest import mock
        from pearmsg import linkpreview as LP
        release = __import__("threading").Event()
        started = []

        def slow(*a, **kw):
            started.append(1)
            release.wait(30)
            raise socket.gaierror("gave up")
        try:
            with mock.patch.object(LP, "DEADLINE", 0.3), \
                    mock.patch.object(LP.socket, "getaddrinfo", slow):
                errors = [_within(self, lambda: LP.fetch("http://example.invalid/"), 5)[1]
                          for _ in range(LP.RESOLVERS + 3)]
            self.assertEqual(len(started), LP.RESOLVERS)
            self.assertEqual([str(e) for e in errors],
                             ["too slow"] * LP.RESOLVERS + ["busy"] * 3)
        finally:
            release.set()
        _spin(lambda: LP._resolvers.acquire(blocking=False) and (LP._resolvers.release() or True), 5)
        # all slots come back once the lookups finish
        got = [LP._resolvers.acquire(blocking=False) for _ in range(LP.RESOLVERS)]
        for g in got:
            if g:
                LP._resolvers.release()
        self.assertEqual(got, [True] * LP.RESOLVERS)


class OBEXTransferGuardTest(unittest.TestCase):
    """Review of e08f20d: the size bound applied when the downloaded file was read, after obexd
    had already written all of it. The guard cancels the transfer while it runs."""

    def setUp(self):
        from pearmsg import iphone
        self.iphone = iphone
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.target = os.path.join(self.tmp.name, "t.bmsg")
        open(self.target, "wb").close()
        self.cancels = []
        test = self

        class Transfer:
            def Cancel(self, reply_handler, error_handler):
                test.cancels.append(time.monotonic())
                reply_handler()
        self.transfer = Transfer()
        self.finished = []

    def guard(self, limit=1000, seconds=30):
        g = self.iphone.TransferGuard(self.transfer, self.target, limit, seconds,
                                      lambda: self.finished.append(1))
        self.addCleanup(g.stop)
        return g

    def test_a_file_growing_past_its_size_is_cancelled_and_emptied(self):
        g = self.guard()
        with open(self.target, "ab") as f:
            f.write(b"x" * 2000)
        _spin(lambda: self.cancels, 3)
        self.assertEqual(len(self.cancels), 1)
        self.assertEqual(os.path.getsize(self.target), 0)
        self.assertTrue(g.cancelled_at)

    def test_a_declared_or_reported_size_cancels_at_once(self):
        g = self.guard()
        g.progress({"Size": 10_000})
        self.assertEqual(len(self.cancels), 1)
        g2 = self.iphone.TransferGuard(self.transfer, self.target, 1000, 30, lambda: None)
        self.addCleanup(g2.stop)
        g2.progress({"Transferred": 999})
        self.assertEqual(len(self.cancels), 1)
        g2.progress({"Transferred": 1001})
        self.assertEqual(len(self.cancels), 2)

    def test_a_slow_transfer_is_cancelled_at_its_time(self):
        self.guard(seconds=0.5)
        _spin(lambda: self.cancels, 3)
        self.assertEqual(len(self.cancels), 1)

    def test_no_word_from_obexd_after_cancelling_finishes_it_anyway(self):
        from unittest import mock
        with mock.patch.object(self.iphone.TransferGuard, "GRACE", 0.5):
            g = self.guard()
            g.progress({"Size": 10_000})
            _spin(lambda: self.finished, 4)
        self.assertEqual(self.finished, [1])

    def test_the_phone_treats_a_cancelled_body_as_failed(self):
        """Wired into Phone: an over-size Transferred cancels, and the message keeps its
        listing's subject rather than reading the file."""
        from unittest import mock
        P = self.iphone
        ph = P.Phone.__new__(P.Phone)
        ph.transfers, ph.guards, ph.keep_unread, ph.seen = {}, {}, set(), set()
        ph.session, ph.log = "/s", lambda m: None
        ph.ses = mock.Mock()
        bodies = []
        ph._got_body = lambda *a, ok: bodies.append(ok)
        with mock.patch.object(P.dbus, "Interface", lambda obj, iface: self.transfer):
            ph.transfers["/t1"] = (self.target, "h", {}, [], [], "subject")
            ph._guard("/t1", self.target, P.MAX_BMESSAGE, P.BMESSAGE_TIME, {"Size": 0})
            ph._transfer_props("org.bluez.obex.Transfer1", {"Transferred": P.MAX_BMESSAGE + 1},
                               [], path="/t1")
            self.assertEqual(len(self.cancels), 1)
            ph._transfer_props("org.bluez.obex.Transfer1", {"Status": "complete"}, [], path="/t1")
        self.assertEqual(bodies, [False])
        self.assertEqual((ph.transfers, ph.guards), ({}, {}))


class IdlePollTest(unittest.TestCase):
    """Each BlueBubbles poll looks back a minute, so the last minute's messages come back every
    3 seconds unchanged. The daemon still ran its whole-table merge passes and a commit on each
    one, about 22% of a core on a 10,000-message history."""

    def setUp(self):
        try:
            from pearmsg import daemon
        except ImportError as e:
            self.skipTest(f"daemon needs {e.name}")
        self.daemon = daemon
        self.s = store.Store(os.path.join(tempfile.mkdtemp(), "m.db"))
        d = object.__new__(daemon.Daemon)
        d.store, d._recheck, d.bb_state = self.s, False, {"state": "online"}
        d._roots_asked, d.client = set(), None
        d.calls = []
        d._broadcast = d._broadcast_threads = d._identity_changed = lambda *a: None
        d._notify = lambda *a: None
        for name in ("merge_orphans", "merge_local_sends", "learn_self", "hide_phone_only"):
            real = getattr(self.s, name)
            setattr(self.s, name, lambda *a, _n=name, _r=real: (d.calls.append(_n), _r(*a))[1])
        self.d = d
        self.now = int(time.time() * 1000)

    def _bb(self, guid, text, ms):
        return {"guid": guid, "text": text, "dateCreated": ms, "isFromMe": False,
                "handle": {"address": "+16135550150"},
                "chats": [{"guid": "iMessage;-;+16135550150", "participants": [{"address": "+16135550150"}]}]}

    def test_a_poll_with_nothing_new_scans_nothing(self):
        got = [self._bb("G1", "hi", self.now - 5000)]
        self.d._ingest_bb(got)
        self.assertIn("merge_orphans", self.d.calls)
        self.d.calls.clear()
        self.d._ingest_bb(got)
        self.assertEqual(self.d.calls, [])

    def test_a_finished_send_is_merged_on_the_next_poll(self):
        """The Mac's copy of your send can arrive before the send is marked sent; the next
        poll still merges the two though it brings nothing new."""
        got = [self._bb("G1", "hi", self.now - 5000)]
        self.d._ingest_bb(got)
        self.d.calls.clear()
        self.d._recheck = True
        self.d._ingest_bb(got)
        self.assertIn("merge_local_sends", self.d.calls)
        self.assertIn("hide_phone_only", self.d.calls)
        self.d.calls.clear()
        self.d._ingest_bb(got)
        self.assertEqual(self.d.calls, [])

    def test_queued_lookup_and_unmatched_scan_use_indexes(self):
        plan = " ".join(r[3] for r in self.s.db.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM messages WHERE status='queued' ORDER BY ts"))
        self.assertIn("messages_queued", plan)
        self.assertEqual(self.s.db.execute("PRAGMA cache_size").fetchone()[0], -16000)

    def test_a_dropped_client_stops_being_watched(self):
        from gi.repository import GLib
        a, b = socket.socketpair()
        c = self.daemon.Conn(a)
        c.watch = GLib.io_add_watch(a.fileno(), GLib.IO_IN, lambda *x: True)
        self.d.conns = [c]
        watch = c.watch
        self.d._drop(c)
        self.assertEqual(c.watch, 0)
        self.assertIsNone(GLib.MainContext.default().find_source_by_id(watch))
        b.close()


class ComposerKeysTest(unittest.TestCase):
    """The composer is read-only to Qt (see TextEdit.js), and a read-only TextEdit ignores
    the arrow keys, Home and End unless selectByKeyboard is set: the cursor could not move
    without the mouse (#4)."""

    APP = os.path.join(os.path.dirname(__file__), "..", "..", "app")

    def test_composer_asks_for_keyboard_movement(self):
        with open(os.path.join(self.APP, "shell.qml")) as fh:
            body = fh.read()
        composer = body[body.index("id: composer"):]
        composer = composer[:composer.index("BoundedPaste { id: composerPaste")]
        self.assertIn("readOnly: true", composer)
        self.assertIn("selectByKeyboard: true", composer)

    def test_keys_move_the_cursor(self):
        import shutil
        runner = shutil.which("qmltestrunner") or next(
            (p for p in ("/usr/lib/qt6/bin/qmltestrunner", "/usr/lib64/qt6/bin/qmltestrunner") if os.path.exists(p)), None)
        if not runner:
            self.skipTest("needs qmltestrunner")
        tmp = tempfile.mkdtemp()
        shutil.copy(os.path.join(self.APP, "TextEdit.js"), tmp)
        with open(os.path.join(tmp, "tst_keys.qml"), "w") as fh:
            fh.write(COMPOSER_KEYS_QML)
        out = subprocess.run([runner, "-input", os.path.join(tmp, "tst_keys.qml")], capture_output=True, text=True,
                             env=dict(os.environ, QT_QPA_PLATFORM="offscreen"), timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)


# The composer's key setup from shell.qml, driven by Qt's own key events.
COMPOSER_KEYS_QML = """
import QtQuick
import QtQuick.Controls
import QtTest
import "TextEdit.js" as Edit

Item {
    width: 400; height: 300
    property int sent: 0
    TextArea {
        id: composer
        width: 300; height: 100
        textFormat: TextArea.PlainText
        readOnly: true
        selectByKeyboard: true
        Keys.onPressed: function (ev) {
            ev.accepted = Edit.key(composer, ev, {
                multiline: true,
                paste: () => {},
                enter: function (e) { if (e.modifiers & Qt.ShiftModifier) return false; sent++; return true; }
            }, { paste: StandardKey.Paste, selectAll: StandardKey.SelectAll, cut: StandardKey.Cut });
        }
    }
    TestCase {
        name: "ComposerKeys"; when: windowShown
        function test_keys() {
            composer.forceActiveFocus();
            for (const ch of "hello world") keyClick(ch);
            keyClick(Qt.Key_Left);
            compare(composer.cursorPosition, 10, "Left");
            keyClick(Qt.Key_Home);
            compare(composer.cursorPosition, 0, "Home");
            keyClick(Qt.Key_End);
            compare(composer.cursorPosition, 11, "End");
            keyClick(Qt.Key_Left, Qt.ControlModifier);
            compare(composer.cursorPosition, 6, "Ctrl+Left");
            keyClick(Qt.Key_Right, Qt.ShiftModifier);
            keyClick(Qt.Key_Right, Qt.ShiftModifier);
            compare(composer.selectedText, "wo", "Shift+Right");
            keyClick("W");
            compare(composer.text, "hello Wrld", "typing replaces the selection");
            keyClick(Qt.Key_Return, Qt.ShiftModifier);
            compare(composer.text, "hello W\\nrld", "Shift+Enter");
            keyClick(Qt.Key_Up);
            verify(composer.cursorPosition <= 7, "Up");
            keyClick(Qt.Key_Return);
            compare(sent, 1, "Enter sends");
            verify(composer.readOnly);
        }
    }
}
"""
