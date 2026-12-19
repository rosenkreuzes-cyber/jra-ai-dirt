FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir PyMuPDF==1.26.6 'google-cloud-storage>=2.18,<4'
COPY extract.py source_format.py parse_candidates.py ./
CMD ["python","-u","extract.py"]
