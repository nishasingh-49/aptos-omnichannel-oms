FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir --default-timeout=120 --retries 10 -r requirements.txt
COPY . .
ENV PYTHONUNBUFFERED=1
CMD ["gunicorn", "-w", "1", "--threads", "64", "--timeout", "120", "-b", "0.0.0.0:8000", "app.wsgi:app"]