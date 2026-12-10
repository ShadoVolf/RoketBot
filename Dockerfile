FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py .
# Файлы веб-консоли обязательны: без них в docker-сборке UI не откроется
COPY static/ ./static/
COPY fonts/ ./fonts/

# PDF-отчёты пишутся сюда (примонтируйте volume при желании)
RUN mkdir -p /app/reports

# Веб-консоль (WEB_UI_PORT) и HTTP-сервер оповещений (ALERT_HTTP_PORT)
EXPOSE 3000 8085

CMD ["python", "main.py"]
