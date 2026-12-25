import os
import unittest
from unittest.mock import MagicMock, patch

from flask import Flask

import usage_counter

# A small app of its own: importing wsgi installs global Career patches that change other tests.
app = Flask(__name__)
app.register_blueprint(usage_counter.usage_counter_bp)

ENV = {"SUPABASE_URL": "https://example.supabase.co", "SUPABASE_ANON_KEY": "anon-test",
       "SUPABASE_SERVICE_ROLE_KEY": "service-test", "USAGE_STATS_KEY": "k" * 24}


class UsageCounterTests(unittest.TestCase):
    def setUp(self):
        self.c = app.test_client()
        p = patch.dict(os.environ, ENV); p.start(); self.addCleanup(p.stop)
        usage_counter.usage_limits._hits.clear()

    def send(self, body, ip="1.1.1.1"):
        return self.c.post("/api/usage", data=body, content_type="text/plain", headers={"X-Forwarded-For": ip})

    def test_valid_event_is_saved_without_identity(self):
        with patch.object(usage_counter._pool, "submit") as sub:
            self.assertEqual(self.send('{"t":"studio","a":"word","d":"mobile","n":true,"b":false,"file":"cv.pdf"}').status_code, 204)
        row = sub.call_args[0][1]; usage_counter._waiting.release()
        self.assertEqual(row, {"p_tool": "studio", "p_action": "word", "p_device": "mobile", "p_new": True, "p_back": False,
                               "p_country": "", "p_source": "", "p_lang": ""})

    def test_details_are_checked(self):
        with patch.object(usage_counter._pool, "submit") as sub, patch.object(usage_counter, "_waiting"):
            self.send('{"t":"studio","a":"open","c":"AE","s":"tiktok","l":"ur"}')
            self.send('{"t":"studio","a":"open","c":"<b>","s":"evil","l":"x1"}')
        got = [[c[0][1][k] for k in ("p_country", "p_source", "p_lang")] for c in sub.call_args_list]
        self.assertEqual(got, [["AE", "tiktok", "ur"], ["", "", ""]])

    def test_ping_only_touches_the_live_view(self):
        with patch.object(usage_counter, "_rpc") as rpc:
            usage_counter._waiting.acquire()
            usage_counter._save({"p_tool": "studio", "p_action": "ping", "p_device": "mobile", "p_new": False,
                                 "p_back": False, "p_country": "AE", "p_source": "google", "p_lang": "en"})
        self.assertEqual([c[0][0] for c in rpc.call_args_list], ["usage_ping"])
        self.assertNotIn("p_lang", rpc.call_args[0][1])

    def test_live_needs_the_key_and_guessing_is_capped(self):
        with patch.object(usage_counter, "_rpc") as rpc:
            codes = [self.c.get("/api/usage/live", headers={"Authorization": "Bearer no"}).status_code for _ in range(32)]
            self.assertEqual((codes[0], codes[-1]), (401, 429)); rpc.assert_not_called()
            rpc.return_value = MagicMock(ok=True, status_code=200, json=lambda: {"now": []})
            r = self.c.get("/api/usage/live", headers={"Authorization": "Bearer " + "k" * 24})
            self.assertEqual((r.status_code, r.json), (200, {"now": []}))

    def test_bots_are_not_counted(self):
        with patch.object(usage_counter._pool, "submit") as sub:
            self.c.post("/api/usage", data='{"t":"studio","a":"open"}', headers={"User-Agent": "Googlebot/2.1"})
        sub.assert_not_called()

    def test_old_database_still_counts(self):
        with patch.object(usage_counter, "_rpc", side_effect=[MagicMock(status_code=404), MagicMock(ok=True)]) as rpc:
            usage_counter._waiting.acquire()
            usage_counter._save({"p_tool": "studio", "p_action": "open", "p_country": "AE", "p_source": "", "p_lang": ""})
        self.assertEqual(rpc.call_args[0][:2], ("usage_bump", {"p_tool": "studio", "p_action": "open"}))

    def test_bad_events_are_ignored(self):
        with patch.object(usage_counter._pool, "submit") as sub:
            for b in ("", "x", "[]", "null", '{"t":"a b","a":"pdf"}', '{"t":"studio","a":"hack"}', '{"t":"' + "a" * 900 + '","a":"pdf"}'):
                self.assertEqual(self.send(b).status_code, 204)
        sub.assert_not_called()

    def test_flood_is_capped(self):
        with patch.object(usage_counter._pool, "submit") as sub, patch.object(usage_counter, "_waiting"):
            for _ in range(320):
                self.send('{"t":"studio","a":"pdf"}', "2.2.2.2")
        self.assertEqual(sub.call_count, 300)

    def test_database_failure_is_silent_and_frees_the_slot(self):
        with patch.object(usage_counter, "_rpc", side_effect=OSError):
            before = usage_counter._waiting._value
            usage_counter._waiting.acquire(); usage_counter._save({"p_action": "open"})
            self.assertEqual(usage_counter._waiting._value, before)

    def test_report_needs_the_key(self):
        with patch.object(usage_counter, "_rpc") as rpc:
            self.assertEqual(self.c.get("/api/usage/report").status_code, 401)
            self.assertEqual(self.c.get("/api/usage/report", headers={"Authorization": "Bearer nope"}).status_code, 401)
            rpc.assert_not_called()
            with patch.dict(os.environ, {"USAGE_STATS_KEY": ""}):
                self.assertEqual(self.c.get("/api/usage/report", headers={"Authorization": "Bearer "}).status_code, 503)
            rpc.return_value = MagicMock(ok=True, status_code=200, json=lambda: {"rows": []})
            r = self.c.get("/api/usage/report?days=7", headers={"Authorization": "Bearer " + "k" * 24})
            self.assertEqual((r.status_code, r.json), (200, {"rows": []}))
            self.assertEqual(rpc.call_args[0][1], {"p_days": 7})


if __name__ == "__main__":
    unittest.main()
