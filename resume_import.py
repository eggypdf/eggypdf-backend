"""Import an existing CV into the free Resume Builder.

POST /api/resume/import  (multipart field "resume": PDF, DOCX, TXT, JPG or PNG)

The file is read with the same extractor as Career Pro (text, scans, photos,
Word text boxes), then Gemini maps the text onto the builder's fields. The AI
is told to copy, never invent. If the AI is unavailable, contact details are
still filled from simple pattern matching so the user is never left with
nothing.

Limits (AI costs money):
* Career Pro users (signed in, active plan): 8 imports per hour per account.
* Everyone else: 1 import per 24 hours per browser (and per account when
  signed in), with a looser per-IP cap of 6 a day as an abuse backstop.
  Many phones in the UAE share one public IP address (mobile carrier NAT), so
  a strict 1-per-IP rule would block real users who never imported anything.
* Only successful imports count. A file we can't read, or an import where the
  AI was unavailable, gives the attempt back.
Counters live in memory, so they reset when the server restarts.
"""
from __future__ import annotations

import json
import re
import threading
import time
from collections import defaultdict, deque

import requests
from flask import Blueprint, jsonify, request

import career_ai
from career_v2 import extract_resume_upload

resume_import_bp = Blueprint("resume_import", __name__, url_prefix="/api/resume")

MAX_TEXT_CHARS = 14000
PRO_LIMIT, PRO_WINDOW = 8, 3600          # Career Pro: 8 per hour
FREE_LIMIT, FREE_WINDOW = 1, 24 * 3600   # free: 1 per 24 hours per browser/account
FREE_IP_LIMIT = 6                        # free: per public IP per 24 hours (shared mobile IPs)
LIMIT_PER_HOUR = PRO_LIMIT               # kept for older imports of this name
_hits: dict[str, deque] = defaultdict(deque)
_lock = threading.Lock()

LANG_LEVELS = {"Native", "Fluent", "Advanced", "Intermediate", "Basic"}
FIELDS = ("firstName", "lastName", "jobTitle", "email", "phone", "location", "linkedin",
          "visaStatus", "drivingLicense", "summary")
FIELD_LIMITS = {"summary": 1200}

PROMPT = """You convert a resume into structured JSON for a resume builder.
Copy information ONLY from the resume text below. Never invent, guess or improve
facts: no new employers, dates, numbers, skills, degrees or achievements. Keep the
candidate's own wording for job descriptions (you may split it into bullet lines).
If something is not in the resume, use an empty string or an empty list.

Return ONLY a JSON object with exactly these keys:
{
 "firstName": "", "lastName": "", "jobTitle": "current or target job title",
 "email": "", "phone": "", "location": "city, country",
 "linkedin": "LinkedIn URL or handle", "visaStatus": "e.g. Employment Visa, Visit Visa, only if stated",
 "drivingLicense": "only if stated", "summary": "the resume's own profile/summary paragraph",
 "skills": ["short skill names"],
 "exps": [{"title": "", "company": "", "location": "", "start": "Mon YYYY", "end": "Mon YYYY or Present", "desc": "one achievement or duty per line, no bullet symbols"}],
 "edus": [{"degree": "", "school": "", "location": "", "start": "", "end": ""}],
 "langs": [{"name": "", "level": "Native|Fluent|Advanced|Intermediate|Basic or empty"}]
}
List experience newest first. Dates as short month and year (e.g. "Jan 2020") when the resume gives a month, else just the year.

RESUME TEXT:
"""


def _client_ip() -> str:
    fwd = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return fwd or (request.remote_addr or "unknown")


def _device_id() -> str:
    """Random per-browser id sent by the Resume Builder (form field "device")."""
    value = (request.form.get("device") or "").strip()
    return value if re.fullmatch(r"[A-Za-z0-9_-]{16,64}", value) else ""


def _reserve(limits: list[tuple[str, int]], window: int) -> float | None:
    """Record one hit on every key if all are under their limit.
    Returns the timestamp (to give the hit back later) or None when over a limit."""
    now = time.time()
    with _lock:
        for key, limit in limits:
            q = _hits[key]
            while q and now - q[0] > window:
                q.popleft()
            if len(q) >= limit:
                return None
        for key, _limit in limits:
            _hits[key].append(now)
        return now


def _release(limits: list[tuple[str, int]], stamp: float | None) -> None:
    """Give a reserved hit back (the import did not succeed)."""
    if stamp is None:
        return
    with _lock:
        for key, _limit in limits:
            try:
                _hits[key].remove(stamp)
            except ValueError:
                pass


def _allowed(keys: list[str], limit: int, window: int) -> bool:
    """All keys must be under the limit; one hit is then recorded on each."""
    return _reserve([(k, limit) for k in keys], window) is not None


def _viewer() -> tuple[str | None, bool]:
    """(user id or None, has Career Pro). Never fails the request."""
    try:
        from account_routes import current_account_user, user_has_career_pro
        user = current_account_user(required=False)
        if not user or not user.get("id"):
            return None, False
        return str(user["id"]), bool(user_has_career_pro(str(user["id"])))
    except Exception:
        return None, False


def _clean_str(value, limit: int = 160) -> str:
    text = re.sub(r"[ \t]+", " ", str(value or "")).strip()
    return text[:limit]


def _clean_desc(value) -> str:
    if isinstance(value, list):
        value = "\n".join(str(v) for v in value)
    lines = []
    for line in str(value or "").splitlines():
        line = re.sub(r"^\s*(?:[-•*▪●◦·]|\d+[.)])\s*", "", line).strip()
        if line:
            lines.append(line[:300])
    return "\n".join(lines[:12])


def sanitize(data: dict) -> dict:
    """Force the AI output into exactly the builder's shape and sizes."""
    data = data if isinstance(data, dict) else {}
    out = {k: _clean_str(data.get(k), FIELD_LIMITS.get(k, 160)) for k in FIELDS}
    skills, seen = [], set()
    for s in data.get("skills") or []:
        s = _clean_str(s, 60)
        if s and s.lower() not in seen:
            seen.add(s.lower())
            skills.append(s)
    out["skills"] = skills[:30]
    out["exps"] = [
        {"title": _clean_str(e.get("title")), "company": _clean_str(e.get("company")),
         "location": _clean_str(e.get("location"), 80), "start": _clean_str(e.get("start"), 30),
         "end": _clean_str(e.get("end"), 30), "desc": _clean_desc(e.get("desc"))}
        for e in (data.get("exps") or []) if isinstance(e, dict) and (e.get("title") or e.get("company"))
    ][:12]
    out["edus"] = [
        {"degree": _clean_str(e.get("degree")), "school": _clean_str(e.get("school")),
         "location": _clean_str(e.get("location"), 80), "start": _clean_str(e.get("start"), 30),
         "end": _clean_str(e.get("end"), 30)}
        for e in (data.get("edus") or []) if isinstance(e, dict) and (e.get("degree") or e.get("school"))
    ][:8]
    langs = []
    for l in data.get("langs") or []:
        if not isinstance(l, dict) or not _clean_str(l.get("name")):
            continue
        level = _clean_str(l.get("level"), 20).title()
        langs.append({"name": _clean_str(l.get("name"), 40), "level": level if level in LANG_LEVELS else ""})
    out["langs"] = langs[:8]
    return out


def basic_parse(text: str) -> dict:
    """No-AI fallback: contact details only."""
    email = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", text)
    phone = re.search(r"(?:\+?\d[\d\s().-]{7,}\d)", text)
    linkedin = re.search(r"(?:https?://)?(?:www\.)?linkedin\.com/[\w/-]+", text, re.I)
    first_line = next((l.strip() for l in text.splitlines() if l.strip()), "")
    names = first_line.split() if 1 < len(first_line.split()) <= 4 and not re.search(r"[@\d]", first_line) else []
    return sanitize({
        "firstName": names[0] if names else "",
        "lastName": " ".join(names[1:]) if names else "",
        "email": email.group(0) if email else "",
        "phone": phone.group(0) if phone else "",
        "linkedin": linkedin.group(0) if linkedin else "",
    })


def ai_parse(text: str) -> dict:
    key = career_ai._gemini_key()
    if not key:
        raise RuntimeError("AI is not configured.")
    payload = {
        "contents": [{"parts": [{"text": PROMPT + text[:MAX_TEXT_CHARS]}]}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 4096, "responseMimeType": "application/json"},
    }
    last = ""
    for model in career_ai._cover_letter_models():
        try:
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                params={"key": key}, json=payload, timeout=40,
            )
        except requests.RequestException as exc:
            last = type(exc).__name__
            continue
        if not r.ok:
            last = f"{model}:{r.status_code}"
            continue
        try:
            return sanitize(career_ai._extract_json_text(r.json()))
        except (ValueError, json.JSONDecodeError):
            last = f"{model}:bad-json"
            continue
    raise RuntimeError(f"AI could not read the resume ({last}).")


@resume_import_bp.post("/import")
def import_resume():
    f = request.files.get("resume")
    if not f or not f.filename:
        return jsonify({"success": False, "error": "Choose your CV file to import."}), 400
    user_id, is_pro = _viewer()
    if is_pro:
        limits, window = [(f"pro:{user_id}", PRO_LIMIT)], PRO_WINDOW
        message, upgrade = "You've imported 8 CVs in the last hour. Please try again a little later.", False
    else:
        device = _device_id()
        limits = [(f"ip:{_client_ip()}", FREE_IP_LIMIT if device else FREE_LIMIT)]
        if device:
            limits.append((f"device:{device}", FREE_LIMIT))
        if user_id:
            limits.append((f"user:{user_id}", FREE_LIMIT))
        window = FREE_WINDOW
        message = "Free accounts can import 1 CV per day. Get Career Pro to import up to 8 CVs an hour, or fill in the builder by hand."
        upgrade = True
    stamp = _reserve(limits, window)
    if stamp is None:
        body = {"success": False, "error": message}
        if upgrade:
            body["upgrade"] = True
        return jsonify(body), 429

    try:
        text = extract_resume_upload(f)
    except ValueError as exc:
        _release(limits, stamp)
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        _release(limits, stamp)
        raise

    try:
        data, partial = ai_parse(text), False
    except RuntimeError:
        data, partial = basic_parse(text), True
    if partial:
        _release(limits, stamp)  # the AI did not run, so this does not use up the free import
    filled = sum(1 for k in FIELDS if data.get(k)) + len(data["exps"]) + len(data["edus"]) + len(data["skills"])
    if filled == 0:
        _release(limits, stamp)
        return jsonify({"success": False, "error": "We read your file but couldn't find CV details in it. Please fill in the builder manually."}), 422
    return jsonify({"success": True, "partial": partial, "resume": data})
