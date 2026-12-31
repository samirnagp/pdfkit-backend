FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_ROOT_USER_ACTION=ignore PIP_DISABLE_PIP_VERSION_CHECK=1 HOME=/home/app

# LibreOffice (Office -> PDF), Poppler (PDF -> JPG), Ghostscript (compress),
# Tesseract + qpdf (OCR). Add more OCR languages: tesseract-ocr-<lang>
RUN apt-get update && apt-get install -y --no-install-recommends \
      libreoffice-writer libreoffice-calc libreoffice-impress \
      fonts-liberation fonts-dejavu-core \
      poppler-utils ghostscript qpdf \
      tesseract-ocr tesseract-ocr-eng tesseract-ocr-hin \
      libglib2.0-0 libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -d /home/app app
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY main.py worker.py upload_guard.py ./

USER app
# Pre-build the LibreOffice profile into the image so containers start converting quickly
RUN soffice -env:UserInstallation=file:///home/app/lo_profile --headless --norestore --terminate_after_init >/dev/null 2>&1 || true
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://localhost:%s/health'%os.getenv('PORT','8000'))" || exit 1
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips=${TRUSTED_PROXY_IPS:-127.0.0.1} --workers 1"]
