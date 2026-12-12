FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git curl jq build-essential \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --home-dir /work runner

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && python -m playwright install --with-deps chromium
COPY . .

ENV PYTHONUNBUFFERED=1 DATA_DIR=/data WORK_DIR=/work TZ=Asia/Kolkata
CMD ["python", "-m", "agent.main"]
