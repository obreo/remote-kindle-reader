FROM python:3.12-slim
WORKDIR /app
COPY . .
RUN pip install -r requirements.txt
CMD ["sh", "-c", "exec gunicorn -w 1 -b 0.0.0.0:${PORT:-10000} reader:app"]