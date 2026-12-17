"""Gemini busy (503) handling for Resume Builder AI suggestions."""
import json
import unittest
from unittest.mock import patch, MagicMock

import launch_hardening as lh


def _resp(status, items=None):
    r = MagicMock()
    r.status_code = status
    r.ok = 200 <= status < 300
    r.json.return_value = {"candidates": [{"content": {"parts": [{"text": json.dumps(items or [])}]}}]}
    return r


OPTS = ["first option text", "second option text", "third option text", "fourth option text"]


class GeminiRetryTests(unittest.TestCase):
    @patch("launch_hardening.time.sleep")
    @patch("launch_hardening.requests.post")
    def test_retries_once_after_every_model_is_busy(self, post, sleep):
        post.side_effect = [_resp(503), _resp(503), _resp(503), _resp(200, OPTS)]
        self.assertEqual(lh._gemini_list("k", "p", 4), OPTS)
        self.assertEqual(post.call_count, 4)
        sleep.assert_called_once_with(2)

    @patch("launch_hardening.time.sleep")
    @patch("launch_hardening.requests.post")
    def test_gives_clear_message_when_still_busy(self, post, _sleep):
        post.return_value = _resp(503)
        with self.assertRaisesRegex(RuntimeError, "temporarily unavailable"):
            lh._gemini_list("k", "p", 4)
        self.assertEqual(post.call_count, 6)  # 3 models, two passes, no more

    @patch("launch_hardening.time.sleep")
    @patch("launch_hardening.requests.post")
    def test_no_retry_when_first_model_answers(self, post, sleep):
        post.return_value = _resp(200, OPTS)
        self.assertEqual(lh._gemini_list("k", "p", 4), OPTS)
        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()

    @patch("launch_hardening.time.sleep")
    @patch("launch_hardening.requests.post")
    def test_more_than_four_keeps_first_four(self, post, _sleep):
        post.return_value = _resp(200, OPTS + ["fifth option text"])
        self.assertEqual(lh._gemini_list("k", "p", 4), OPTS)

    @patch("launch_hardening.time.sleep")
    @patch("launch_hardening.requests.post")
    def test_three_of_four_is_used_instead_of_failing(self, post, _sleep):
        post.return_value = _resp(200, OPTS[:3])
        self.assertEqual(lh._gemini_list("k", "p", 4), OPTS[:3])

    @patch("launch_hardening.requests.post")
    def test_bad_key_is_not_retried(self, post):
        post.return_value = _resp(403)
        with self.assertRaisesRegex(RuntimeError, "authentication"):
            lh._gemini_list("k", "p", 4)
        self.assertEqual(post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
