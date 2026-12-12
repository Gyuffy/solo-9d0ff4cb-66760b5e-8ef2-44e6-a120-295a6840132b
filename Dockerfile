FROM python:3.11-slim

# 运行期环境：不写 .pyc、日志直出、不保留 pip 缓存
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    BAKERY_DATABASE_URL=sqlite:////data/bakery.db

WORKDIR /app

# 先装依赖（利用层缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 再拷应用代码
COPY app ./app

# SQLite 数据目录（Compose 中挂载命名卷到此处）
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# 单 worker：确认逻辑中的进程内锁与 SQLite 写事务足以保证串行核对
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
