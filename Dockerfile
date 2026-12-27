# Docker: только сбор лимитов (headless Chrome + cdp.py usage).
# GUI и переключение десктопного ChatGPT работают на хосте — см. README.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    GPTDESK_DIR=/data \
    CDP_PORT=9336 \
    XDG_RUNTIME_DIR=/tmp/gptdesk-run \
    HOME=/tmp

# python3 + websockets, headless Chrome (из репозитория Google), библиотеки для Chrome.
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip ca-certificates curl gnupg \
        libnss3 libatk1.0-0t64 libatk-bridge2.0-0t64 libcups2t64 libdrm2 \
        libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 \
        libgbm1 libasound2t64 libpango-1.0-0 libcairo2 libx11-xcb1 \
        fonts-liberation xdg-utils iproute2 util-linux \
    && install -d -m 0755 /etc/apt/keyrings \
    && curl -fsSL https://dl.google.com/linux/linux_signing_key.pub \
         | gpg --dearmor -o /etc/apt/keyrings/google-chrome.gpg \
    && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.gpg] http://dl.google.com/linux/chrome/deb/ stable main" \
         > /etc/apt/sources.list.d/google-chrome.list \
    && apt-get update && apt-get install -y --no-install-recommends google-chrome-stable \
    && rm -rf /var/lib/apt/lists/* \
    && pip3 install --no-cache-dir --break-system-packages websockets

WORKDIR /app
COPY cdp.py refresh.sh ./
RUN chmod -R a+rX /app && chmod a+rx /app/refresh.sh /app/cdp.py

# Контейнер запускается от UID хоста (см. docker-compose.yml), чтобы файлы
# в смонтированном каталоге оставались доступны GUI. Пользователь создаётся
# заранее с типовым UID 1000 — при другом UID Docker всё равно работает,
# т.к. код не зависит от записи в /etc/passwd.
VOLUME ["/data"]
ENTRYPOINT ["bash", "/app/refresh.sh"]
