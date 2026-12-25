# Skill Agent - 后端 Dockerfile
FROM python:3.11-slim

# 避免 .pyc,确保 stdout 不缓冲
# PYTHONPATH 让 `python -m llm_chat_skill` 找到 src 下的包,无需在镜像里 pip install 本项目
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LLM_CHAT_BIND_HOST=0.0.0.0 \
    PYTHONPATH=/app/src

WORKDIR /app

# 单独装依赖,利用层缓存
COPY requirements.txt ./
RUN pip install -r requirements.txt

# 复制源码
COPY . .

# 默认暴露端口
EXPOSE 8000

# 健康检查
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/health').read()" || exit 1

CMD ["python", "-m", "llm_chat_skill"]