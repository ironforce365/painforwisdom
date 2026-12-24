# Stand-in for the coach image, built by scripts/rehearse-deploy.sh. It carries the repo's
# real compose file, scripts, watchdog and unit, and answers the compose file's commands
# with stubs. Without COACH_VERSION it is a v0.1.19 image: /health has no version.
FROM python:3.12-alpine
WORKDIR /app
COPY --chmod=755 uvicorn curl /usr/local/bin/
COPY telegram_bot ./telegram_bot
COPY docker-compose.yml ./
COPY scripts ./scripts
COPY watchdog ./watchdog
COPY systemd ./systemd
ARG COACH_VERSION=
ENV COACH_VERSION=$COACH_VERSION
LABEL org.opencontainers.image.version=$COACH_VERSION
