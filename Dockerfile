FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
copy board_auth.py .
copy device_sessions.py .
COPY templates templates
CMD exec gunicorn --bind :${PORT:-8080} --workers 2 --threads 4 app:app
