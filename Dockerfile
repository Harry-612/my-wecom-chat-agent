FROM python:3.13-slim AS common
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY agent/*.py ./agent/
ENTRYPOINT []

FROM common AS preview
COPY scripts/__init__.py scripts/preview.py ./scripts/
USER 65532:65532
EXPOSE 5173
HEALTHCHECK --interval=30s --timeout=4s --start-period=5s CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:5173/api/health',timeout=2).read()"]
CMD ["python", "-m", "scripts.preview", "--container"]

FROM python:3.13-slim AS gateway
COPY scripts/gateway.py /opt/local_gateway.py
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["python", "-I", "-B", "/opt/local_gateway.py"]

FROM common AS team
RUN apt-get update \
    && apt-get install -y --no-install-recommends unar \
    && rm -rf /var/lib/apt/lists/*
COPY requirements-team.txt /tmp/requirements-team.txt
RUN python -m pip install --no-cache-dir -r /tmp/requirements-team.txt
COPY scripts/__init__.py scripts/local_team.py ./scripts/
COPY frontend_team/ ./frontend_team/
COPY sop/sop_steps.yaml ./sop/sop_steps.yaml
USER 65532:65532
EXPOSE 8790
HEALTHCHECK --interval=20s --timeout=5s --start-period=15s CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8790/api/client_version',timeout=3).read()"]
CMD ["python", "-m", "scripts.local_team"]

FROM common AS setup
COPY scripts/__init__.py scripts/portable_state.py ./scripts/
COPY config/examples/ ./config/examples/
COPY sop/sop_steps.yaml ./sop/sop_steps.yaml
ENTRYPOINT ["python", "-B", "-m", "scripts.portable_state"]

FROM python:3.13-slim AS collector
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN python -m pip install --no-cache-dir pyweworkfinance==1.1.0 "pycryptodome>=3.20"
COPY agent/__init__.py agent/local_paths.py agent/collector_schema.py ./agent/
COPY scripts/__init__.py scripts/collect_live.py ./scripts/
COPY server_archive_sync.py ./
USER 65532:65532
CMD ["python", "-B", "-m", "scripts.collect_live"]
