FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY atlas ./atlas
COPY skills ./skills

RUN pip install --no-cache-dir .

EXPOSE 8080
ENTRYPOINT ["atlas", "serve", "--http", ":8080"]
