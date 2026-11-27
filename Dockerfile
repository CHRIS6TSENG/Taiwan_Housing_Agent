FROM python:3.12-slim

WORKDIR /app

# 1. 先裝 CPU 版 torch(不會帶任何 NVIDIA 套件)
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --default-timeout=300 --retries 10 torch --index-url https://download.pytorch.org/whl/cpu

# 2. 原本的套件
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --default-timeout=300 --retries 10 -r requirements.txt

# 3. embedding 套件(torch 已經裝好,不會再去抓 GPU 版)
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --default-timeout=300 --retries 10 sentence-transformers

COPY . .

CMD ["python", "main.py"]