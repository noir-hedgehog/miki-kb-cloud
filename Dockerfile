FROM python:3.12-slim

WORKDIR /app
# 只用标准库，无需 pip 安装任何依赖
COPY schema.sql db.py importer.py server.py import_kb.py sync_package.py ./

ENV KB_DB=/data/kb.sqlite3 \
    PYTHONUNBUFFERED=1
RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/stats',timeout=4).status==200 else 1)"

CMD ["python", "server.py", "--host", "0.0.0.0", "--port", "8080", "--db", "/data/kb.sqlite3"]