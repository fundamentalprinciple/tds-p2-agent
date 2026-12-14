FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    ffmpeg \
    git \
    jq \
    poppler-utils \
    sqlite3 \
    unzip \
    zip \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY src ./src
COPY scripts ./scripts

RUN useradd -m -u 1000 agentuser && \
    mkdir -p /app/data /app/workspaces && \
    chown -R agentuser:agentuser /app

USER agentuser

# Pre-configure git identity so `git commit` works immediately inside task workspaces
RUN git config --global user.name "TDS Student" && \
    git config --global user.email "student@ds.study.iitm.ac.in" && \
    git config --global init.defaultBranch main

EXPOSE 8080

CMD ["python", "-m", "src.main"]
