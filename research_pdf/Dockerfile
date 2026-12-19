FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir 'requests>=2.32,<3' 'PyMuPDF>=1.24,<2' 'google-cloud-storage>=2.18,<4'
COPY collect.py .
CMD ["python","-u","collect.py"]
