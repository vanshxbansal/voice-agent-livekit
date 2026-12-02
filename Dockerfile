# One image, three processes (api, compliance-worker, agent). Compose picks the command.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 libglib2.0-0 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shared shared
COPY backend backend
COPY agent agent
COPY web web
COPY scripts scripts
RUN useradd --create-home app
USER app
