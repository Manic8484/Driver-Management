FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py board_auth.py device_sessions.py automation.py test_automation.py .
COPY templates templates
CMD exec gunicorn --bind :${PORT:-8080} --workers 2 --threads 4 --timeout 90 app:app
