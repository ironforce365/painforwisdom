FROM python:3.12-slim

WORKDIR /app

# Generated from requirements.in, transitive packages included; never edit it by hand.
COPY requirements.txt .
RUN pip install --no-cache-dir --no-deps -r requirements.txt \
    && pip check

COPY app.py .

# Below the dependency layer, so a new version does not rebuild it.
ARG COACH_VERSION=0.0.0
ARG COACH_REVISION
LABEL org.opencontainers.image.version="${COACH_VERSION}" \
      org.opencontainers.image.revision="${COACH_REVISION}" \
      org.opencontainers.image.source="https://github.com/ironforce365/painforwisdom"

EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
