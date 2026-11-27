FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码 + 示例/演示脚本
COPY app ./app
COPY examples ./examples

# 检查点目录：由 compose 命名卷挂载；进程对该目录可读写
RUN mkdir -p /data/checkpoints
ENV CHECKPOINT_DIR=/data/checkpoints \
    CHECKPOINT_AUTO_RESTORE=true

EXPOSE 8000

# 容器健康检查：标准库即可，不依赖 curl
HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=12 CMD python -c "import json,urllib.request,sys; sys.exit(0 if json.load(urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2))['status']=='ok' else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
