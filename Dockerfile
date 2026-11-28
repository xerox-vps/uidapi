FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY fetch.py .

ENV PORT=12000 LOG_LEVEL=INFO
EXPOSE 12000

CMD ["python", "fetch.py"]
