FROM python:3.12-slim

RUN useradd --create-home --uid 10001 signalpilot
WORKDIR /app

COPY pyproject.toml README.md LICENSE DISCLAIMER.md ./
COPY signalpilot ./signalpilot
COPY configs ./configs

RUN pip install --no-cache-dir . \
  && chown -R signalpilot:signalpilot /app

USER signalpilot

ENV SIGNALPILOT_DATA_DIR=/data
VOLUME ["/data"]

ENTRYPOINT ["signalpilot"]
CMD ["--help"]
