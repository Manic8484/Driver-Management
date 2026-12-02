FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY board_auth.py .
COPY device_sessions.py .
COPY automation.py .
COPY test_automation.py .
COPY templates templates
CMD exec gunicorn --bind :${PORT:-8080} --workers 2 --threads 4 --timeout 90 app:app
