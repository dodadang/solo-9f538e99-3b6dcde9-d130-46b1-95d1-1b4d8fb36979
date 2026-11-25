FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# 归档数据落在挂载卷上，容器重建后离线取图仍可用。
ENV ARCHIVE_ROOT=/data/archive
RUN mkdir -p "$ARCHIVE_ROOT"
VOLUME ["/data/archive"]

EXPOSE 5000
CMD ["python", "app.py"]
