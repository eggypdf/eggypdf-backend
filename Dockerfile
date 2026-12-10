FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ghostscript \
    libreoffice-writer \
    libreoffice-calc \
    libreoffice-impress \
    poppler-utils \
    tesseract-ocr \
    tesseract-ocr-eng \
    libpango-1.0-0 \
    libpangoft2-1.0-0 \
    libharfbuzz-subset0 \
    fonts-liberation \
    fonts-dejavu-core \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the existing PDF backend plus Career Pro/account/billing modules.
COPY app.py smart_compress.py career_engine.py career_routes.py career_free_routes.py career_v2.py career_ai.py career_export.py career_regen.py career_pdf_ai.py career_ai_resilience.py launch_hardening.py account_routes.py account_recovery_routes.py career_security_patch.py career_billing.py career_billing_routes.py career_checkout_session_routes.py career_reconcile_routes.py career_billing_diagnostics.py career_subscription_routes.py career_webhook_routes.py career_credit_patch.py career_plans.py resume_import.py resume_keywords.py resume_bullets.py resume_pdf.py resume_routes.py usage_limits.py wsgi.py ./

ENV PORT=10000
ENV PYTHONUNBUFFERED=1
EXPOSE 10000

# Sized for Render's 1 CPU / 2 GB instance. 8 threads so quick tools keep answering while
# long jobs run; the long jobs themselves run at low priority with their own limits inside
# the app (compression 1 at a time, PDF to Word editable 2 at a time, LibreOffice 1 at a time).
# One worker on purpose: compression job status is kept in this process's memory.
CMD gunicorn wsgi:app --bind 0.0.0.0:$PORT --timeout 300 --workers 1 --threads 8 --worker-class gthread --preload
