# Stand-in for the mem0 image. rehearse-deploy.sh copies `uvicorn` beside this file.
FROM python:3.12-alpine
COPY --chmod=755 uvicorn /usr/local/bin/
ARG COACH_VERSION=
LABEL org.opencontainers.image.version=$COACH_VERSION
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
