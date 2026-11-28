# SPDX-FileCopyrightText: 2026 Wouter Gritter
# SPDX-License-Identifier: GPL-3.0-or-later

FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tzdata \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY radio /app/radio
WORKDIR /app

RUN useradd --uid 1000 --create-home radio && mkdir -p /data && chown radio /data
USER radio
VOLUME /data
ENV PYTHONUNBUFFERED=1 STATIONS_DIR=/stations STATE_FILE=/data/state.json

CMD ["python", "-m", "radio"]
