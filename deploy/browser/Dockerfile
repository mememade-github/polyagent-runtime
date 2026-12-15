ARG EXECUTOR
FROM ${EXECUTOR} AS components
USER root
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libx11-6 libxcomposite1 libxdamage1 \
    libxext6 libxfixes3 libxrandr2 libgbm1 libasound2t64 libcups2t64 libdbus-1-3 \
    libdrm2 libxkbcommon0 libexpat1 libpango-1.0-0 libcairo2 libatspi2.0-0 \
    libfontconfig1 fonts-liberation fonts-nanum && apt-get clean
COPY browser /extension/browser/
COPY pack.py browser-pack.py
RUN python -I -B browser-pack.py

FROM ${EXECUTOR}
COPY --from=components /executor/browser.cpio /executor/browser.cpio
COPY browser.js /executor/browser.js
LABEL org.polyagent.browser="chromium-1259" org.polyagent.controls="1" org.polyagent.collection="1" org.polyagent.upload="1"
