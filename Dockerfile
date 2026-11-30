FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py .
COPY fonts/ ./fonts/

# PDF-отчёты пишутся сюда (примонтируйте volume при желании)
RUN mkdir -p /app/reports

CMD ["python", "main.py"]
