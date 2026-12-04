"""Job keyword targeting for the Resume Builder.

POST /api/resume/keywords  {"job_description": "..."}
-> {"success": true, "job_title": "...", "keywords": [{"term": "CRM", "type": "skill", "importance": "high"}, ...]}

Gemini picks the concrete, checkable requirements from a job ad (hard skills,
tools, certifications, licences, languages). Matching against the CV happens in
the browser, so the CV itself is never sent here. Without AI, a simple
frequency-based extractor still returns useful terms.

Free and sign-in-free, limited per IP address.
"""
from __future__ import annotations

import re
import threading
import time
from collections import Counter, defaultdict, deque

import requests
from flask import Blueprint, jsonify, request

import career_ai

resume_keywords_bp = Blueprint("resume_keywords", __name__, url_prefix="/api/resume")

LIMIT_PER_HOUR = 15
MIN_CHARS, MAX_CHARS = 80, 12000
MAX_KEYWORDS = 20
TYPES = {"skill", "tool", "certification", "license", "language", "qualification"}
IMPORTANCE = {"high", "medium", "low"}
_hits: dict[str, deque] = defaultdict(deque)
_lock = threading.Lock()

PROMPT = """Extract the keywords an applicant tracking system would look for in this job advert.
Only include concrete, checkable requirements: hard skills, software and tools, certifications,
licences (e.g. UAE driving licence), spoken languages, and specific qualifications or degrees.
Do NOT include soft skills or filler (e.g. "team player", "hard-working", "communication skills"),
company names, benefits, salary or location.
Use the advert's own wording, as short terms of 1-4 words. Most important first. At most 20.

Return ONLY a JSON object:
{"job_title": "the job title in the advert",
 "keywords": [{"term": "", "type": "skill|tool|certification|license|language|qualification", "importance": "high|medium|low"}]}

JOB ADVERT:
"""

_STOP = set("""a about above after again all also an and any are as at be because been being below between both but by can could
did do does doing during each few for from further had has have having he her here hers him his how i if in into is it its
just more most no nor not now of off on once only or other our out over own same she should so some such than that the their
them then there these they this those through to too under until up very was we were what when where which while who whom why
will with would you your yours job role position candidate candidates applicant ideal must should required requirements
responsibilities responsible duties including include includes experience years year work working team ability able strong
excellent good knowledge skills skill well based company opportunity apply join looking seeking new our salary benefits uae dubai
abu dhabi sharjah please etc within across ensure provide support related relevant minimum preferred plus""".split())


def _client_ip() -> str:
    fwd = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return fwd or (request.remote_addr or "unknown")


def _allowed(key: str) -> bool:
    now = time.time()
    with _lock:
        q = _hits[key]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= LIMIT_PER_HOUR:
            return False
        q.append(now)
        return True


def sanitize(data: dict) -> dict:
    data = data if isinstance(data, dict) else {}
    out, seen = [], set()
    for k in data.get("keywords") or []:
        if isinstance(k, str):
            k = {"term": k}
        if not isinstance(k, dict):
            continue
        term = re.sub(r"\s+", " ", str(k.get("term") or "")).strip(" .,;:-•")[:50]
        if not term or len(term.split()) > 5 or term.lower() in seen:
            continue
        seen.add(term.lower())
        typ = str(k.get("type") or "skill").lower()
        imp = str(k.get("importance") or "medium").lower()
        out.append({"term": term, "type": typ if typ in TYPES else "skill",
                    "importance": imp if imp in IMPORTANCE else "medium"})
    return {"job_title": re.sub(r"\s+", " ", str(data.get("job_title") or "")).strip()[:80],
            "keywords": out[:MAX_KEYWORDS]}


def basic_keywords(text: str) -> dict:
    """No-AI fallback: phrases and words the advert repeats, never across punctuation."""
    uni: Counter = Counter()
    bi: Counter = Counter()
    shown: dict[str, str] = {}
    for segment in re.split(r"[\n,.;:()!?/•|\-–—]+", text):
        toks = re.findall(r"[A-Za-z][A-Za-z0-9+#]*", segment)
        low = [t.lower() for t in toks]
        for i, t in enumerate(low):
            if t in _STOP or len(t) < 3:
                continue
            uni[t] += 1
            shown.setdefault(t, toks[i])
            if i + 1 < len(low) and low[i + 1] not in _STOP and len(low[i + 1]) >= 3:
                key = f"{t} {low[i + 1]}"
                bi[key] += 1
                shown.setdefault(key, f"{toks[i]} {toks[i + 1]}")
    picked: list[str] = [k for k, n in bi.most_common() if n >= 2][:8]
    for k, n in uni.most_common():
        if len(picked) >= 12 or n < 2:
            break
        if not any(k in p.split() for p in picked):
            picked.append(k)
    return {"job_title": "", "keywords": [{"term": shown[k], "type": "skill", "importance": "medium"} for k in picked]}


def ai_keywords(text: str) -> dict:
    key = career_ai._gemini_key()
    if not key:
        raise RuntimeError("AI is not configured.")
    payload = {
        "contents": [{"parts": [{"text": PROMPT + text[:MAX_CHARS]}]}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 1500, "responseMimeType": "application/json"},
    }
    for model in career_ai._cover_letter_models():
        try:
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                params={"key": key}, json=payload, timeout=30,
            )
            if not r.ok:
                continue
            result = sanitize(career_ai._extract_json_text(r.json()))
            if result["keywords"]:
                return result
        except (requests.RequestException, ValueError):
            continue
    raise RuntimeError("AI could not read the job advert.")


@resume_keywords_bp.post("/keywords")
def job_keywords():
    body = request.get_json(silent=True) or {}
    text = str(body.get("job_description") or "").strip()
    if len(text) < MIN_CHARS:
        return jsonify({"success": False, "error": "Paste the full job advertisement (at least a few lines)."}), 400
    if not _allowed(_client_ip()):
        return jsonify({"success": False, "error": "You've checked many job advertisements in the last hour. Please try again later."}), 429
    try:
        result, partial = ai_keywords(text), False
    except RuntimeError:
        result, partial = basic_keywords(text), True
    if not result["keywords"]:
        return jsonify({"success": False, "error": "We couldn't find clear requirements in this job advertisement."}), 422
    return jsonify({"success": True, "partial": partial, **result})
