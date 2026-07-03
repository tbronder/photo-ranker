FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir pillow pillow-heif numpy
WORKDIR /app
COPY app.py ui.html ./
EXPOSE 8080
ENV DATA_DIR=/data
CMD ["python", "app.py"]
