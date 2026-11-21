FROM python:3.12-slim

RUN useradd --create-home --uid 10001 signalpilot
WORKDIR /app

COPY pyproject.toml README.md LICENSE DISCLAIMER.md ./
COPY signalpilot ./signalpilot
COPY configs ./configs
COPY packaging ./packaging

RUN pip install --no-cache-dir ".[exchange]" \
  && mkdir -p /data /app/configs \
  && chown -R signalpilot:signalpilot /app /data

USER signalpilot

ENV SIGNALPILOT_DATA_DIR=/data
ENV SIGNALPILOT_GUI_HOST=127.0.0.1
ENV SIGNALPILOT_GUI_PORT=8765
VOLUME ["/data"]

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=3)" || exit 1

ENTRYPOINT ["signalpilot"]
CMD ["gui", "--host", "127.0.0.1", "--port", "8765", "--no-open-browser"]
