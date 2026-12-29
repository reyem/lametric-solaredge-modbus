FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1
RUN useradd --uid 10001 app && mkdir /data && chown app /data
COPY app.py index.html /app/
USER app
VOLUME /data
EXPOSE 8765
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8765/healthz', timeout=4)"]
CMD ["python", "/app/app.py"]
