FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 VOTING_DB=/data/election-v2.db
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m voter && mkdir /data && mkdir -p /home/voter/.deepface && chown voter:voter /data /home/voter/.deepface
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py ballot.py enrollment.py face.py ./
COPY templates/ templates/
COPY static/ static/
USER voter
EXPOSE 5000
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--timeout", "180", "app:app"]
