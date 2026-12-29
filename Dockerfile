FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 LLM_BUDGET_DB=/state/budgets.sqlite
WORKDIR /app
COPY requirements.txt ./
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && pip install --no-cache-dir -r requirements.txt && apt-get purge -y --auto-remove git && rm -rf /var/lib/apt/lists/*
COPY *.py ./
COPY admin_static/ ./admin_static/
EXPOSE 8643 8644
CMD ["python", "main.py"]
