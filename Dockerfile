FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    BOTS_DIR=/app/bots \
    MANAGER_DIR=/app/manager \
    ARCHIVE_DIR=/app/archive

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 用非管理員身分執行。金鑰與資料庫都不在映像裡，啟動容器時才把主機上的資料夾掛進來：
#   /app/bots     每隻客服機器人一個資料夾（金鑰、綁定碼、資料庫）
#   /app/manager  管理機器人的金鑰與資料（只掛給管理機器人那個容器）
#   /app/archive  每日打包的對話紀錄（只掛給客服機器人那個容器）
RUN useradd --uid 10003 --no-create-home --shell /usr/sbin/nologin bot \
    && mkdir -p /app/bots /app/manager /app/archive \
    && chown -R bot:bot /app/bots /app/manager /app/archive

COPY bot.py manager.py supervisor.py archive.py config.py db.py guard.py texts.py query.py botctl.py shared.env.example ./
COPY tests ./tests

USER bot
# 同一個映像給兩個容器用：客服機器人那個跑 supervisor.py（預設），管理機器人那個跑 manager.py
CMD ["python", "supervisor.py"]
