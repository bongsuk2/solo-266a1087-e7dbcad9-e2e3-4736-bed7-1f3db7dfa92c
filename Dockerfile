FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    REPAIR_DB_PATH=/app/data/repair.db

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 复制应用代码与模板/静态资源
COPY app.py ./
COPY templates ./templates
COPY static ./static

# 数据目录（compose 中以命名卷挂载，SQLite 文件持久化）
RUN mkdir -p /app/data

EXPOSE 5000

# 容器内直接运行 Flask 应用；单进程 + SQLite，避免多 worker 写锁竞争
CMD ["python", "app.py"]
