FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 NDS_DB=/app/instance/nds_validation96.sqlite3
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home --uid 10001 nds
COPY --chown=nds:nds . .
RUN mkdir -p /app/instance && chown nds:nds /app/instance
USER nds
EXPOSE 8000
CMD ["python", "app.py", "serve", "--host", "0.0.0.0", "--port", "8000"]
