FROM python:3.12-slim
WORKDIR /app
# Offline builds: put wheels in ./wheels (pip download -r requirements.txt -d wheels) and the
# install below uses them without touching the internet.
COPY requirements.txt .
COPY wheels* ./wheels/
RUN if ls wheels/*.whl >/dev/null 2>&1; then \
      pip install --no-cache-dir --no-index --find-links=wheels -r requirements.txt; \
    else pip install --no-cache-dir -r requirements.txt; fi && rm -rf wheels
COPY qcapp ./qcapp
COPY config ./config
RUN useradd --system --uid 10001 qc && mkdir -p /data && chown qc /data
USER qc
ENV QC_DATA_DIR=/data PYTHONDONTWRITEBYTECODE=1
VOLUME ["/data"]
EXPOSE 8000 11112
CMD ["python", "-m", "qcapp", "serve"]
