FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pyproject.toml README.md requirements.lock LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --require-hashes -r requirements.lock && \
    pip install --no-cache-dir --no-deps . && useradd --uid 1000 --create-home planner && \
    mkdir /data && chown planner:planner /data
USER planner
VOLUME ["/data"]
ENTRYPOINT ["mealie-planner"]
CMD ["--config", "/config/planner.yaml", "schedule"]
