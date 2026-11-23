FROM python:3.11-slim-bookworm

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        chromium \
        ca-certificates \
        curl \
        fonts-noto-cjk \
        fonts-liberation \
        libglib2.0-0 \
        libnss3 \
        libnspr4 \
        libx11-6 \
        libx11-xcb1 \
        libxcb1 \
        libxcomposite1 \
        libxdamage1 \
        libxext6 \
        libxfixes3 \
        libxrandr2 \
        libxrender1 \
        libxkbcommon0 \
        libxshmfence1 \
        libxss1 \
        libxtst6 \
        libatk-bridge2.0-0 \
        libatk1.0-0 \
        libatspi2.0-0 \
        libcups2 \
        libdbus-1-3 \
        libdrm2 \
        libgbm1 \
        libcairo2 \
        libcairo-gobject2 \
        libfontconfig1 \
        libgdk-pixbuf-2.0-0 \
        libgtk-3-0 \
        libpango-1.0-0 \
        libpangocairo-1.0-0 \
        libasound2 \
        xvfb \
        xdotool \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
    fastapi \
    uvicorn \
    pydantic \
    cloakbrowser==0.4.8 \
    playwright \
    selenium \
    undetected-chromedriver

ENV CLOAKBROWSER_CACHE_DIR=/opt/cloakbrowser
ENV CLOAKBROWSER_AUTO_UPDATE=false
RUN python -m cloakbrowser install

# 브라우저 공급자가 같은 Chromium 실행 파일을 사용하도록 경로를 고정합니다.
RUN chrome="$(find /opt/cloakbrowser -maxdepth 3 -type f -name chrome | head -n 1)" \
    && ln -s "$chrome" /opt/cloakbrowser/chrome \
    && test -x /opt/cloakbrowser/chrome

COPY src/llm_batch/__init__.py /app/src/llm_batch/__init__.py
COPY src/llm_batch/browser_search /app/src/llm_batch/browser_search
ENV PYTHONPATH=/app/src
ENV BROWSER_SEARCH_CHROME_BINARY=/opt/cloakbrowser/chrome
ENV BROWSER_SEARCH_PROVIDER_ORDER=cloak,naver
ENV BROWSER_SEARCH_GOOGLE_MIN_INTERVAL_SEC=45
ENV BROWSER_SEARCH_GOOGLE_JITTER_SEC=15
ENV BROWSER_SEARCH_BLOCK_COOLDOWN_SEC=7200

EXPOSE 8765
CMD ["python", "-m", "llm_batch.browser_search.server"]
