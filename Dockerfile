FROM mcr.microsoft.com/playwright/python:v1.49.1-noble
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY scraper_server.py .
CMD ["uvicorn", "scraper_server:app", "--host", "0.0.0.0", "--port", "8080"]
