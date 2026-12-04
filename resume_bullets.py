"""Career Pro: rewrite one job's bullet points for a target job.

POST /api/resume/rewrite-bullets
{"title": "...", "company": "...", "notes": "user's own bullets or notes",
 "target_title": "...", "keywords": ["..."]}
-> {"success": true, "bullets": ["...", ...], "used_keywords": ["..."]}

The AI may only reword and organise what the user wrote. It must not add
numbers, tools, employers or achievements the user did not mention, and it
only uses a target keyword when the notes already support it.

Career Pro only. Credits are charged by career_credit_patch (10 credits).
"""
from __future__ import annotations

import json
import re

import requests
from flask import Blueprint, jsonify, request

import career_ai

resume_bullets_bp = Blueprint("resume_bullets", __name__, url_prefix="/api/resume")

MIN_NOTES, MAX_NOTES = 15, 3000
MAX_KEYWORDS = 20

PROMPT = """Rewrite this person's work experience into 3 to 5 strong resume bullet points.

STRICT RULES:
- Use ONLY facts in the notes below. Never add numbers, percentages, team sizes, tools, clients,
  awards or achievements that are not written in the notes.
- You may reword, combine, split and reorder, and start each bullet with a strong action verb.
- Use a target keyword only if the notes clearly show the person did it; never force one in.
- Each bullet: one line, 8 to 25 words, no ending full stop, no bullet symbols, no first person.
- Write in clear, simple English suitable for employers in the UAE and Gulf.

Return ONLY JSON: {"bullets": ["..."], "used_keywords": ["keywords you actually used"]}

JOB TITLE: {title}
COMPANY: {company}
TARGET JOB (optional): {target}
TARGET KEYWORDS (optional): {keywords}
NOTES:
{notes}
"""


def _clean(value, limit: int) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def sanitize(data: dict, keywords: list[str], notes: str) -> dict:
    data = data if isinstance(data, dict) else {}
    bullets, seen = [], set()
    for b in data.get("bullets") or []:
        b = re.sub(r"^\s*(?:[-•*▪●]|\d+[.)])\s*", "", _clean(b, 260)).rstrip(".")
        if 3 <= len(b.split()) <= 40 and b.lower() not in seen:
            seen.add(b.lower())
            bullets.append(b)
    # Guard against invented figures: drop bullets with numbers that are not in the notes.
    note_numbers = set(re.findall(r"\d+(?:[.,]\d+)?", notes))
    safe = [b for b in bullets if set(re.findall(r"\d+(?:[.,]\d+)?", b)) <= note_numbers]
    allowed = {k.lower() for k in keywords}
    used = [k for k in (data.get("used_keywords") or []) if isinstance(k, str) and k.lower() in allowed]
    return {"bullets": safe[:5], "used_keywords": used, "dropped": len(bullets) - len(safe)}


def _viewer_is_pro() -> bool:
    try:
        from account_routes import current_account_user, user_has_career_pro
        user = current_account_user(required=True)
        return bool(user and user_has_career_pro(str(user["id"])))
    except Exception:
        return False


@resume_bullets_bp.post("/rewrite-bullets")
def rewrite_bullets():
    if not _viewer_is_pro():
        return jsonify({"success": False, "upgrade": True,
                        "error": "The AI bullet writer is part of Career Pro."}), 403
    body = request.get_json(silent=True) or {}
    notes = str(body.get("notes") or "").strip()[:MAX_NOTES]
    title = _clean(body.get("title"), 120)
    if len(notes) < MIN_NOTES or not title:
        return jsonify({"success": False,
                        "error": "Add the job title and a few words about what you did in this job first."}), 400
    keywords = [_clean(k, 50) for k in (body.get("keywords") or []) if _clean(k, 50)][:MAX_KEYWORDS]

    key = career_ai._gemini_key()
    if not key:
        return jsonify({"success": False, "error": "The AI writer is temporarily unavailable. Please try again later."}), 503
    prompt = (PROMPT.replace("{title}", title)
              .replace("{company}", _clean(body.get("company"), 120) or "(not given)")
              .replace("{target}", _clean(body.get("target_title"), 120) or "(not given)")
              .replace("{keywords}", ", ".join(keywords) or "(none)")
              .replace("{notes}", notes))
    payload = {"contents": [{"parts": [{"text": prompt}]}],
               "generationConfig": {"temperature": 0.4, "maxOutputTokens": 1200, "responseMimeType": "application/json"}}
    for model in career_ai._cover_letter_models():
        try:
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                              params={"key": key}, json=payload, timeout=30)
            if not r.ok:
                continue
            result = sanitize(career_ai._extract_json_text(r.json()), keywords, notes)
        except (requests.RequestException, ValueError, json.JSONDecodeError):
            continue
        if len(result["bullets"]) >= 2:
            return jsonify({"success": True, **result})
    # A 5xx makes career_credit_patch refund the credits automatically.
    return jsonify({"success": False, "error": "The AI writer is busy. Your credits were not used. Please try again."}), 503
