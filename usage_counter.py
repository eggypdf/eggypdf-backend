"""Private usage counter: which tool was used, how, and on which kind of device.

The browser sends only a tool name, an action, "mobile"/"desktop", two yes/no
flags, a country code, a traffic source from a fixed list and a language code. Nothing that identifies a visitor or a file is received or stored.
The report needs USAGE_STATS_KEY, set by the owner in Render.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import requests
from flask import Blueprint, jsonify, request

import usage_limits
from account_routes import _cfg, _service_headers

usage_counter_bp = Blueprint("usage_counter", __name__)
log = logging.getLogger(__name__)

ACTIONS = {
    "open", "pdf", "word", "excel", "powerpoint", "image", "zip", "text", "project", "other",
    "share", "import_pdf", "import_word", "import_excel",
}
_TOOL_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,39}")
SOURCES = {
    "google", "bing", "search", "tiktok", "instagram", "facebook", "youtube", "whatsapp", "x", "linkedin",
    "pinterest", "reddit", "telegram", "snapchat", "ai", "direct", "other",
}
_BOT_RE = re.compile(r"bot|crawl|spider|slurp|headless|lighthouse|claude-agent|facebookexternalhit|preview", re.I)
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="usage")
_waiting = threading.BoundedSemaphore(200)


def _rpc(name: str, body: dict, timeout: int):
    url, _, _ = _cfg()
    return requests.post(f"{url}/rest/v1/rpc/{name}", headers=_service_headers(), json=body, timeout=timeout)


def _save(row: dict) -> None:
    try:
        if row["p_action"] == "ping":  # "still using this tool", for the live view only
            keep = ("p_tool", "p_action", "p_device", "p_country", "p_source")
            _rpc("usage_ping", {k: row[k] for k in keep}, 10)
            return
        r = _rpc("usage_track", row, 10)
        if r.status_code == 404:  # the newer database setup has not been run yet
            basic = {k: v for k, v in row.items() if k not in ("p_country", "p_source", "p_lang")}
            r = _rpc("usage_bump", basic, 10)
        if not r.ok:
            log.warning("usage counter: database answered %s", r.status_code)
    except Exception as exc:  # never let counting disturb the tools
        log.warning("usage counter: %s", exc.__class__.__name__)
    finally:
        _waiting.release()


@usage_counter_bp.post("/api/usage")
def record():
    raw = request.get_data(cache=False)[:600]
    try:
        d = json.loads(raw)
        tool, action = str(d["t"]), str(d["a"])
    except (ValueError, KeyError, TypeError):
        return "", 204
    if not _TOOL_RE.fullmatch(tool) or action not in ACTIONS | {"ping"}:
        return "", 204
    if _BOT_RE.search(request.headers.get("User-Agent") or ""):
        return "", 204
    country, source, lang = (str(d.get(k) or "") for k in ("c", "s", "l"))
    # Many phones can share one mobile-network address, so pings get their own, larger allowance.
    bucket, cap = ("usage-ping", 1500) if action == "ping" else ("usage", 300)
    if usage_limits.reserve([(f"{bucket}:{usage_limits.client_ip()}", cap, 3600)]) is None:
        return "", 204
    if _waiting.acquire(blocking=False):
        _pool.submit(_save, {
            "p_tool": tool, "p_action": action,
            "p_device": "mobile" if d.get("d") == "mobile" else "desktop",
            "p_new": d.get("n") is True, "p_back": d.get("b") is True,
            "p_country": country if re.fullmatch(r"[A-Z]{2}", country) and country != "XX" else "",
            "p_source": source if source in SOURCES else "",
            "p_lang": lang if re.fullmatch(r"[a-z]{2,3}", lang) else "",
        })
    return "", 204


def _guarded(bucket: str, cap: int, rpc: str, body: dict):
    key = os.getenv("USAGE_STATS_KEY", "").strip()
    if len(key) < 16:
        return jsonify(error="The stats key is not set in Render yet (USAGE_STATS_KEY, at least 16 characters)."), 503
    if usage_limits.reserve([(f"{bucket}:{usage_limits.client_ip()}", cap, 3600)]) is None:
        return jsonify(error="Too many tries. Wait an hour and try again."), 429
    sent = (request.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(sent.encode(), key.encode()):
        # Wrong keys share one small allowance, whichever address they were sent to.
        if usage_limits.reserve([(f"usage-badkey:{usage_limits.client_ip()}", 30, 3600)]) is None:
            return jsonify(error="Too many tries. Wait an hour and try again."), 429
        return jsonify(error="That key is not correct."), 401
    try:
        r = _rpc(rpc, body, 20)
    except Exception:
        return jsonify(error="The database could not be reached. Try again in a minute."), 502
    if r.status_code == 404:
        return jsonify(error="The database setup is missing. Run usage_insights_setup.sql in Supabase.", setup=True), 503
    if not r.ok:
        return jsonify(error=f"The database refused the request ({r.status_code})."), 502
    out = jsonify(r.json())
    out.headers["Cache-Control"] = "no-store"
    return out


@usage_counter_bp.get("/api/usage/report")
def report():
    days = min(365, max(1, request.args.get("days", 30, type=int) or 30))
    return _guarded("usage-report", 90, "usage_report", {"p_days": days})


@usage_counter_bp.get("/api/usage/live")
def live():
    return _guarded("usage-live", 600, "usage_live_view", {})
