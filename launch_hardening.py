"""Launch hardening for EggyPDF.

This module keeps legacy routes backward-compatible while tightening the
pre-marketing production behavior without rewriting the large app.py file.
"""
from __future__ import annotations

import base64
from html import escape as html_escape
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import requests
from flask import jsonify, request

import usage_limits

# Resume Builder AI rounds per section (summary, each job's bullets, skills) per 24 hours.
FREE_AI_ROUNDS = 2
PRO_AI_ROUNDS = 3
FREE_AI_DEVICE_DAILY = 20   # all sections together, per browser
FREE_AI_IP_DAILY = 60       # per public IP (offices and mobile networks share IPs)
AI_IP_PER_MINUTE = 10       # burst guard against scripts
PRO_AI_USER_DAILY = 120
_TITLE_SUFFIXES = re.compile(r"\s+(alternative version|another distinct version|alternative|experienced)$", re.I)

_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_EMAIL_LIMIT_PER_HOUR = 10
_EMAIL_WINDOW_SECONDS = 3600
_email_sends: dict[str, list[float]] = {}
_email_lock = threading.Lock()


def _clean_json_array(text: str, count: int) -> list[str]:
    cleaned = (text or "").replace("```json", "").replace("```", "").strip()
    parsed: Any = None
    try:
        parsed = json.loads(cleaned)
    except Exception:
        match = re.search(r"\[.*\]", cleaned, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
            except Exception:
                parsed = None
    if not isinstance(parsed, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in parsed:
        value = str(item or "").strip()
        key = value.casefold()
        if value and key not in seen:
            seen.add(key)
            out.append(value)
        if len(out) == count:
            break
    return out


def _gemini_list(api_key: str, prompt: str, count: int) -> list[str]:
    """Use current production Flash models with a legacy 2.5 fallback.

    Free-tier Gemini keys are the first traffic Google drops when it is busy (503). When every
    model was briefly busy, wait a moment and try once more before giving up. A set that is one
    option short is still returned rather than failing the whole round.
    """
    models = ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-2.5-flash")
    started = time.monotonic()
    transient = False
    rate_limited = False
    best: list[str] = []
    for attempt in range(2):
        if attempt:
            # Retry only after quick busy answers, never after slow timeouts (keeps the wait short).
            if not (transient or rate_limited) or time.monotonic() - started > 15:
                break
            time.sleep(2)
            transient = rate_limited = False
        for model in models:
            try:
                response = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    params={"key": api_key},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {
                            "responseMimeType": "application/json",
                            "maxOutputTokens": 2200,
                        },
                    },
                    timeout=25,
                )
            except requests.RequestException:
                transient = True
                continue

            if response.status_code in (401, 403):
                raise RuntimeError("AI service authentication failed.")
            if response.status_code == 429:
                rate_limited = True
                continue
            if response.status_code in (500, 502, 503, 504):
                transient = True
                continue
            if response.status_code in (400, 404):
                continue
            if not response.ok:
                continue

            try:
                data = response.json()
                parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
                text = str((parts[0] if parts else {}).get("text") or "")
                values = _clean_json_array(text, count)
                if len(values) == count:
                    return values
                if len(values) > len(best):
                    best = values
            except Exception:
                continue
        if len(best) >= count - 1:
            return best

    if len(best) >= max(2, count - 1):
        return best
    if rate_limited:
        raise RuntimeError("AI is busy right now. Please try again in a minute.")
    if transient:
        raise RuntimeError("AI is temporarily unavailable. Please try again shortly.")
    raise RuntimeError("AI could not generate suggestions right now.")


def _section_key(value, default: str) -> str:
    value = re.sub(r"[^A-Za-z0-9:_-]", "", str(value or ""))[:80]
    return value or default


def _base_title(job_title: str) -> str:
    return _TITLE_SUFFIXES.sub("", " ".join(job_title.split())).casefold()[:120]


def _free_ai_suggestions():
    """Free Resume Builder AI: 2 rounds per section for free users, 3 for Career Pro."""
    api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GEMINI_API") or "").strip()
    if not api_key:
        return jsonify({"error": "AI service is not configured."}), 503

    body = request.get_json(silent=True) or {}
    job_title = str(body.get("job_title") or "").strip()[:180]
    suggest_type = str(body.get("type") or "bullets").strip().lower()
    if not job_title:
        return jsonify({"error": "Please provide a job title."}), 400
    if suggest_type not in {"bullets", "summary", "skills"}:
        return jsonify({"error": "Invalid type. Use bullets, summary, or skills."}), 400
    try:
        round_no = max(1, min(3, int(body.get("round") or 1)))
    except (TypeError, ValueError):
        round_no = 1
    if _base_title(job_title) != " ".join(job_title.split()).casefold()[:120]:
        round_no = max(round_no, 2)  # older pages add a word to the title for round 2

    ip = usage_limits.client_ip()
    device = usage_limits.device_id(body.get("device"))
    user_id, is_pro = usage_limits.viewer()
    who = f"user:{user_id}" if is_pro else (f"device:{device}" if device else f"ip:{ip}")
    section = f"{suggest_type}:{_section_key(body.get('section_key'), suggest_type)}:{_base_title(job_title)}"
    rounds = PRO_AI_ROUNDS if is_pro else FREE_AI_ROUNDS
    limits = [(f"ai-round:{who}:{section}", rounds, usage_limits.DAY),
              (f"ai-burst:ip:{ip}", AI_IP_PER_MINUTE, 60)]
    if is_pro:
        limits.append((f"ai-day:user:{user_id}", PRO_AI_USER_DAILY, usage_limits.DAY))
    else:
        limits.append((f"ai-day:ip:{ip}", FREE_AI_IP_DAILY, usage_limits.DAY))
        if device:
            limits.append((f"ai-day:device:{device}", FREE_AI_DEVICE_DAILY, usage_limits.DAY))

    stamp = usage_limits.reserve(limits)
    if stamp is None:
        if usage_limits.used(f"ai-burst:ip:{ip}", 60) >= AI_IP_PER_MINUTE:
            return jsonify({"error": "Too many AI requests at once. Please wait a minute and try again."}), 429
        if usage_limits.used(limits[0][0], usage_limits.DAY) >= rounds:
            if is_pro:
                msg = (f"You've used all {PRO_AI_ROUNDS} AI rounds for this section today. "
                       "Pick one of the options above or edit the text yourself.")
                return jsonify({"error": msg, "rounds_used": rounds, "max_rounds": rounds}), 429
            msg = (f"You've used your {FREE_AI_ROUNDS} free AI rounds for this section. Pick one of the options "
                   f"above, or get Career Pro for {PRO_AI_ROUNDS} rounds written from your own experience.")
            return jsonify({"error": msg, "upgrade": True, "rounds_used": rounds, "max_rounds": rounds}), 429
        if is_pro:
            return jsonify({"error": "You've reached today's AI limit. Please try again tomorrow."}), 429
        return jsonify({"error": "You've reached today's free AI limit. Please try again tomorrow, "
                                 "or get Career Pro for more AI help.", "upgrade": True}), 429

    if suggest_type == "bullets":
        count = 4
        prompt = f"""Write exactly 4 general resume bullet-point suggestions for a {job_title}.
Rules:
- Start each option with a strong action verb.
- Keep each option 10-22 words.
- Write responsibility-focused examples that a user can edit to match their real experience.
- Do NOT invent numerical metrics, revenue, percentages, team sizes, employers, certifications, years, awards, or achievements.
- Do NOT claim results or facts that were not provided by the user.
- Keep the wording ATS-friendly and natural.
Return ONLY a valid JSON array of exactly 4 strings."""
    elif suggest_type == "summary":
        count = 4
        prompt = f"""Write exactly 4 concise professional resume-summary options for a {job_title}.
Rules:
- Each option must be 2 sentences and under 55 words.
- Keep the wording professional, ATS-friendly, and adaptable.
- Do NOT invent years of experience, certifications, employers, metrics, awards, or specific achievements.
- Avoid unsupported claims such as being top-ranked or exceeding targets.
Return ONLY a valid JSON array of exactly 4 strings."""
    else:
        count = 8
        prompt = f"""List exactly 8 commonly requested professional skills for a {job_title}.
Return only skill names. Do not invent certifications or claim that the user has these skills.
Return ONLY a valid JSON array of exactly 8 short strings."""
    if round_no > 1 and suggest_type != "skills":
        prompt += ("\nThis is a second set: use clearly different wording and focus areas from the most "
                   "common, generic options for this role.")

    try:
        suggestions = _gemini_list(api_key, prompt, count)
    except RuntimeError as exc:
        usage_limits.release(limits, stamp)  # failed generations do not use up a round
        return jsonify({"error": str(exc)}), 503
    except Exception:
        usage_limits.release(limits, stamp)
        raise
    used = usage_limits.used(limits[0][0], usage_limits.DAY)
    return jsonify({"suggestions": suggestions, "rounds_used": used, "max_rounds": rounds})


def _pro_generate_ai_set(section: str, job_title: str, source_context: str, previous: list[str]) -> list[str]:
    """Career Pro 4-option generator using current model fallbacks and factual prompts."""
    api_key = (os.getenv("GEMINI_API") or os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("AI service is not configured.")
    avoid = "\n".join(f"- {x}" for x in previous[-12:]) or "(none)"
    if section == "summary":
        prompt = f"""Write exactly 4 distinct professional resume summaries for this candidate.
Target role: {job_title}
Candidate context: {source_context[:6000]}
Rules:
- Each option must be 2 concise sentences and under 55 words.
- Keep the writing ATS-friendly and natural.
- Use only information supported by the candidate context.
- Never invent employers, qualifications, metrics, years, team sizes, certifications, awards, or achievements.
- Make all 4 options meaningfully different in wording and emphasis.
- Do not repeat any previous option listed below.
Previous options to avoid:\n{avoid}
Return ONLY a valid JSON array of exactly 4 strings."""
    else:
        prompt = f"""Write exactly 4 professional resume bullet-point options for this work experience.
Role: {job_title}
Context: {source_context[:6000]}
Rules:
- Each option must start with a strong action verb and be 10-22 words.
- Keep wording ATS-friendly and realistic.
- Use only facts supported by the supplied context.
- Never invent numerical metrics, revenue, employers, certifications, tools, years, team sizes, awards, or achievements.
- Make all 4 options meaningfully different.
- Do not repeat any previous option listed below.
Previous options to avoid:\n{avoid}
Return ONLY a valid JSON array of exactly 4 strings."""
    return _gemini_list(api_key, prompt, 4)


def _can_send_email(user_id: str) -> bool:
    now = time.monotonic()
    with _email_lock:
        recent = [t for t in _email_sends.get(user_id, []) if now - t < _EMAIL_WINDOW_SECONDS]
        if len(recent) >= _EMAIL_LIMIT_PER_HOUR:
            _email_sends[user_id] = recent
            return False
        recent.append(now)
        _email_sends[user_id] = recent
        return True


def _career_email_resume():
    """Career Pro email delivery to any valid recipient chosen by the user."""
    import resume_routes

    try:
        user = resume_routes._career_user()
        body = request.get_json(silent=True) or {}
        account_email = str(user.get("email") or "").strip().lower()
        recipient = str(body.get("recipient_email") or body.get("email") or account_email).strip().lower()
        pdf_base64 = str(body.get("pdf_base64") or "").strip()
        resume_html = str(body.get("html") or "")
        filename = str(body.get("filename") or "EggyPDF_Resume.pdf").strip()
        candidate = re.sub(r"[\r\n\t<>]+", " ", str(body.get("candidate_name") or "")).strip()[:80]

        if len(recipient) > 254 or not _EMAIL_RE.match(recipient):
            return jsonify({"success": False, "error": "Enter a valid recipient email address."}), 400
        if not pdf_base64 and not resume_html.strip():
            return jsonify({"success": False, "error": "Resume PDF is required."}), 400
        if not _can_send_email(str(user.get("id") or account_email)):
            return jsonify({"success": False, "error": "You have reached the limit of 10 resume emails per hour. Please try again later."}), 429

        if resume_html.strip():
            # Preferred: real text PDF that applicant tracking systems can read.
            try:
                from resume_pdf import ResumePdfError, render_resume_pdf
            except Exception as exc:  # deploy is missing the PDF renderer
                raise RuntimeError("Resume email is temporarily unavailable. Please download the PDF instead.") from exc
            try:
                decoded = render_resume_pdf(resume_html)
            except ResumePdfError as exc:
                return jsonify({"success": False, "error": str(exc)}), 400
            except Exception as exc:
                raise RuntimeError("We could not build your resume PDF. Please try again.") from exc
            pdf_base64 = base64.b64encode(decoded).decode("ascii")
        else:
            # Older frontends still upload an already-built PDF.
            if pdf_base64.startswith("data:"):
                pdf_base64 = pdf_base64.split(",", 1)[-1]
            try:
                decoded = base64.b64decode(pdf_base64, validate=True)
            except Exception:
                return jsonify({"success": False, "error": "The generated PDF could not be read."}), 400
        if len(decoded) > resume_routes._MAX_PDF_BYTES:
            return jsonify({"success": False, "error": "The generated resume is too large to email."}), 413

        if not filename.lower().endswith(".pdf"):
            filename += ".pdf"
        filename = re.sub(r"[^A-Za-z0-9_.-]+", "_", filename)[:120]

        api_key = os.getenv("BREVO_API_KEY", "").strip()
        sender_email = os.getenv("BREVO_SENDER_EMAIL", "").strip()
        sender_name = os.getenv("BREVO_SENDER_NAME", "EggyPDF").strip() or "EggyPDF"
        if not api_key or not sender_email:
            raise RuntimeError("Resume email delivery is not configured yet.")

        payload: dict[str, Any] = {
            "sender": {"name": sender_name, "email": sender_email},
            "to": [{"email": recipient}],
            "subject": (f"Resume of {candidate}" if candidate else "Resume attached") + " — sent via EggyPDF",
            "htmlContent": (
                "<html><body style='font-family:Arial,sans-serif;color:#1a1a2e;line-height:1.5'>"
                f"<p>Hello,</p><p>Please find attached the resume of <b>{html_escape(candidate) if candidate else 'the applicant'}</b>.</p>"
                + (f"<p>To contact the applicant, simply reply to this email or write to {html_escape(account_email)}.</p>" if _EMAIL_RE.match(account_email) else "")
                + "<p style='color:#6b7280;font-size:12px;margin-top:24px'>This resume was sent by the applicant using "
                "EggyPDF Career Pro. EggyPDF does not review or verify resume content.</p></body></html>"
            ),
            "attachment": [{"content": pdf_base64, "name": filename}],
        }
        if _EMAIL_RE.match(account_email):
            payload["replyTo"] = {"email": account_email, "name": candidate or "EggyPDF Career Pro user"}

        response = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={"accept": "application/json", "api-key": api_key, "content-type": "application/json"},
            json=payload,
            timeout=30,
        )
        if not response.ok:
            try:
                message = (response.json() or {}).get("message")
            except Exception:
                message = None
            raise RuntimeError(message or "Could not email your resume right now.")
        return jsonify({"success": True, "email": recipient})
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 403
    except RuntimeError as exc:
        return jsonify({"success": False, "error": str(exc)}), 503


def _legacy_email_disabled():
    return jsonify({
        "error": "This legacy resume-email endpoint is disabled. Use Career Pro resume email delivery instead."
    }), 410


def _patch_temp_file_delivery() -> None:
    """Delete temporary file outputs when Flask closes the download response."""
    import app as app_module

    if getattr(app_module, "_eggy_temp_delivery_patched", False):
        return
    real_send_file = app_module.send_file
    roots = [Path(app_module.UPLOAD_FOLDER).resolve(), Path(app_module.OUTPUT_FOLDER).resolve()]

    def patched_send_file(path_or_file, *args, **kwargs):
        response = real_send_file(path_or_file, *args, **kwargs)
        if isinstance(path_or_file, (str, os.PathLike)):
            path = Path(path_or_file).resolve()
            matched_root = None
            for root in roots:
                try:
                    path.relative_to(root)
                    matched_root = root
                    break
                except ValueError:
                    continue
            if matched_root is not None:
                parent = path.parent

                def remove_after_delivery():
                    try:
                        path.unlink(missing_ok=True)
                    except Exception:
                        pass
                    if parent != matched_root:
                        try:
                            shutil.rmtree(parent, ignore_errors=True)
                        except Exception:
                            pass

                response.call_on_close(remove_after_delivery)
        return response

    app_module.send_file = patched_send_file
    app_module._eggy_temp_delivery_patched = True


# File tools: per visitor address. High on purpose, because a whole office or mobile network can
# share one address; it only stops scripts that keep the server busy for everyone else.
TOOL_PATHS = {f"/api/{name}" for name in (
    "merge", "split", "compress", "pdf-to-word", "word-to-pdf", "jpg-to-pdf", "watermark", "protect",
    "pdf-to-jpg", "pdf-to-png", "png-to-pdf", "rotate", "delete-pages", "unlock", "page-numbers", "crop",
    "ppt-to-pdf", "excel-to-pdf", "pdf-to-excel", "pdf-to-text", "pdf-to-ppt")}


def _limit_from_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, "") or default))
    except ValueError:
        return default


def _tool_limit():
    """Runs before a file tool. Returns a clear message when one address sends far too many files."""
    if request.method != "POST" or request.path.rstrip("/") not in TOOL_PATHS:
        return None
    ip = usage_limits.client_ip()
    limits = [(f"tool-min:{ip}", _limit_from_env("TOOL_FILES_PER_MINUTE", 40), 60),
              (f"tool-hour:{ip}", _limit_from_env("TOOL_FILES_PER_HOUR", 400), 3600)]
    if usage_limits.reserve(limits) is None:
        return jsonify({"error": "Too many files from your network at once. Please wait a minute and try again."}), 429
    return None


def install(app) -> None:
    """Install production hardening after all blueprints are registered."""
    if getattr(app, "_eggy_launch_hardening_installed", False):
        return

    import resume_routes

    # Use current model fallbacks for Career Pro resume suggestions.
    resume_routes._generate_ai_set = _pro_generate_ai_set

    # Keep the public Free Resume Builder endpoint but make its prompts factual
    # and move it off retired model fallbacks.
    if "ai_suggestions" in app.view_functions:
        app.view_functions["ai_suggestions"] = _free_ai_suggestions

    # The old unauthenticated CV-mail route is no longer used by the frontend.
    # Keep the URL for compatibility, but do not leave an open mail relay.
    if "send_cv_email" in app.view_functions:
        app.view_functions["send_cv_email"] = _legacy_email_disabled

    # Career Pro users may send their finished resume to any valid recipient.
    if "resume.email_resume" in app.view_functions:
        app.view_functions["resume.email_resume"] = _career_email_resume

    app.before_request(_tool_limit)
    _patch_temp_file_delivery()
    app._eggy_launch_hardening_installed = True
