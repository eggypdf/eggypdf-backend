"""Limits follow the real visitor address, and one address cannot flood the file tools."""
import io
import os
import unittest
from unittest.mock import patch

import launch_hardening
import usage_limits
from app import _image_dpi, app as pdf_app
from flask import Flask, jsonify


def _ip(headers):
    with Flask(__name__).test_request_context("/", headers=headers, environ_base={"REMOTE_ADDR": "10.0.0.1"}):
        return usage_limits.client_ip()


class VisitorAddressTests(unittest.TestCase):
    def test_made_up_forwarded_address_is_ignored(self):
        for fake in ("1.1.1.1", "8.8.8.8, 203.0.113.5"):
            self.assertEqual(_ip({"CF-Connecting-IP": "203.0.113.5", "X-Forwarded-For": fake}), "203.0.113.5")

    def test_without_cloudflare_the_forwarded_address_is_used(self):
        self.assertEqual(_ip({"X-Forwarded-For": "198.51.100.9, 10.0.0.2"}), "198.51.100.9")
        self.assertEqual(_ip({"X-Forwarded-For": "not-an-address"}), "10.0.0.1")

    def test_ipv6_connection_counts_as_one_visitor(self):
        self.assertEqual(_ip({"CF-Connecting-IP": "2001:db8:1:2::a"}), _ip({"CF-Connecting-IP": "2001:db8:1:2:9::b"}))
        self.assertNotEqual(_ip({"CF-Connecting-IP": "2001:db8:1:2::a"}), _ip({"CF-Connecting-IP": "2001:db8:1:3::a"}))

    def test_shared_cloudflare_worker_address_is_not_one_visitor(self):
        self.assertEqual(_ip({"CF-Connecting-IP": "2a06:98c0:3600::103", "X-Forwarded-For": "198.51.100.9"}), "198.51.100.9")

    def test_old_addresses_are_forgotten(self):
        usage_limits.reset()
        with patch.object(usage_limits, "_MAX_KEYS", 5):
            with patch.object(usage_limits.time, "time", return_value=1000.0):
                for i in range(6):
                    usage_limits.reserve([(f"k{i}", 5, 60)])
            with patch.object(usage_limits.time, "time", return_value=1000.0 + 2 * usage_limits.DAY):
                usage_limits.reserve([("new", 5, 60)])
        self.assertEqual(set(usage_limits._hits), {"new"})
        usage_limits.reset()


class ToolLimitTests(unittest.TestCase):
    def setUp(self):
        usage_limits.reset()
        a = Flask(__name__)
        a.before_request(launch_hardening._tool_limit)
        for path in ("/api/merge", "/api/account/login"):
            a.add_url_rule(path, path, lambda: jsonify(ok=True), methods=["GET", "POST", "OPTIONS"])
        self.c = a.test_client()

    def tearDown(self):
        usage_limits.reset()

    def _post(self, ip, path="/api/merge", fake="9.9.9.9"):
        return self.c.post(path, headers={"CF-Connecting-IP": ip, "X-Forwarded-For": fake}).status_code

    def test_flood_is_stopped_and_others_are_not_affected(self):
        codes = [self._post("203.0.113.5", fake=f"9.9.9.{i}") for i in range(45)]
        self.assertEqual(codes.count(200), 40)
        self.assertEqual(codes.count(429), 5)
        self.assertEqual(self._post("203.0.113.6"), 200)
        self.assertEqual(self._post("203.0.113.5", "/api/account/login"), 200)
        self.assertEqual(self.c.options("/api/merge", headers={"CF-Connecting-IP": "203.0.113.5"}).status_code, 200)

    def test_every_file_tool_on_the_server_is_covered(self):
        tools = {r.rule for r in pdf_app.url_map.iter_rules() if "POST" in r.methods and r.rule.count("/") == 2
                 and r.rule.startswith("/api/")} - {"/api/ai-suggestions", "/api/send-cv-email", "/api/usage"}
        self.assertEqual(tools, launch_hardening.TOOL_PATHS)


class ImageQualityTests(unittest.TestCase):
    def test_quality_stays_in_range(self):
        for sent, used in (("150", 150), ("300", 300), ("99999", 300), ("-5", 36), ("abc", 150), (None, 150)):
            data = {} if sent is None else {"dpi": sent}
            with pdf_app.test_request_context("/", method="POST", data=data):
                self.assertEqual(_image_dpi(), used)


if __name__ == "__main__":
    unittest.main()
