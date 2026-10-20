FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HOME=/home/app

# LibreOffice (Office -> PDF), Poppler (PDF -> JPG), Ghostscript (compress),
# Tesseract + qpdf (OCR). Add more OCR languages: tesseract-ocr-<lang>
RUN apt-get update && apt-get install -y --no-install-recommends \
      libreoffice-writer libreoffice-calc libreoffice-impress \
      fonts-liberation fonts-dejavu-core \
      poppler-utils ghostscript qpdf \
      tesseract-ocr tesseract-ocr-eng tesseract-ocr-hin \
      libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -d /home/app app
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY main.py .

USER app
EXPOSE 8000
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers"]
