FROM mcr.microsoft.com/playwright/python:v1.55.0-noble
WORKDIR /app
RUN pip install --no-cache-dir playwright==1.55.0 requests==2.32.5
COPY app.py ./
CMD ["python", "-u", "app.py"]
