FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-jpn tesseract-ocr-eng && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir PyMuPDF==1.26.6 Pillow==11.3.0 'google-cloud-storage>=2.18,<4'
COPY repair.py extract.py parse_candidates.py source_format.py ./
ENV OMP_THREAD_LIMIT=2 PYTHONUNBUFFERED=1
CMD ["python","-u","repair.py"]
