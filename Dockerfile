# syntax=docker/dockerfile:1

# ---- Stage 1: build the Angular front end ----
# Docker's layer cache is what decides whether Angular needs rebuilding: if
# nothing under FrontEnd/ changed, both the npm ci and ng build layers are
# reused and this stage costs nothing. Keep the Node major version in step
# with FrontEnd/node_env.
FROM node:24-slim AS frontend
WORKDIR /src

# The package's "prepare" script installs husky git hooks; there is no git
# checkout in here, so turn it off.
ENV HUSKY=0

# Dependencies first, so that source-only changes reuse the npm ci layer.
COPY FrontEnd/package.json FrontEnd/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund

COPY FrontEnd/ ./

# production -> the production configuration, development -> devprod.
ARG ENVIRONMENT
RUN case "$ENVIRONMENT" in \
      production)  config=production ;; \
      development) config=devprod ;; \
      *) echo "ENVIRONMENT build arg must be 'production' or 'development' (got: '$ENVIRONMENT')" >&2; exit 1 ;; \
    esac && \
    npx ng build --configuration "$config"

# ---- Stage 2: the uWSGI/Flask back end, serving the built front end ----
FROM python:3.13-slim

EXPOSE 9000
WORKDIR /opt/wsgi

# Use a UTF-8 locale. uWSGI's embedded Python interpreter doesn't do the
# C-locale coercion the python CLI does, so without this the filesystem
# encoding can end up ASCII and any non-ASCII argument passed to a subprocess
# (e.g. a git commit message) raises UnicodeEncodeError.
ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

# Install system dependencies including uwsgi and git
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    python3-dev \
    git \
    tzdata \
 && rm -rf /var/lib/apt/lists/*

# Force a UTF-8 environment. The slim image ships no locale, so the default
# C/POSIX locale makes sys.getfilesystemencoding() 'ascii'. That breaks
# subprocess calls (e.g. git commit) whose arguments contain non-ASCII
# characters, such as an uploaded filename with a curly quote. PYTHONUTF8=1
# puts the interpreter in UTF-8 mode; LANG/LC_ALL cover git and other
# child processes.
ENV PYTHONUTF8=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

# Set timezone
ENV TZ=America/Chicago
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

# Create system group and user
ENV SERVICE_NAME="uwsgi"
RUN addgroup --gid 1001 --system $SERVICE_NAME && \
    adduser --uid 1001 --gid 1001 --system --disabled-login --shell /bin/false $SERVICE_NAME && \
    mkdir -p /var/log/$SERVICE_NAME && \
    mkdir -p /opt/venv && \
    chown $SERVICE_NAME:$SERVICE_NAME /var/log/$SERVICE_NAME /opt/venv /opt/wsgi
USER $SERVICE_NAME

# Create virtual environment
ENV VENV_PATH="/opt/venv"
RUN python3 -m venv $VENV_PATH
ENV PATH="$VENV_PATH/bin:$PATH"

# Upgrade pip inside venv
RUN pip install --upgrade pip setuptools wheel uv uwsgi==2.0.31

# Copy the dependency lists early for caching
COPY --chown=$SERVICE_NAME:$SERVICE_NAME ./BackEnd/bmrbdep/pyproject.toml ./BackEnd/bmrbdep/uv.lock /opt/wsgi/

# Install exactly the locked Python dependencies inside venv. (--inexact keeps uwsgi, which isn't one of them.)
RUN UV_PROJECT_ENVIRONMENT=$VENV_PATH uv sync --frozen --no-dev --no-install-project --inexact --no-cache

# Copy code and config
COPY --chown=$SERVICE_NAME:$SERVICE_NAME ./wsgi.conf /opt/wsgi/wsgi.conf
COPY --chown=$SERVICE_NAME:$SERVICE_NAME ./BackEnd/bmrbdep/ /opt/wsgi/bmrbdep/
COPY --chown=$SERVICE_NAME:$SERVICE_NAME --from=frontend /src/dist/ /opt/wsgi/dist/

# To rescan the entries: docker exec -it bmrbdep /opt/wsgi/rescan.sh
COPY --chown=$SERVICE_NAME:$SERVICE_NAME ./rescan.sh /opt/wsgi/rescan.sh

# The git branch and commit being deployed (deploy.sh passes it in). Recorded
# on new depositions and reported to the front end via /session-info. Kept as
# the last layer, since it changes on every commit.
ARG BMRBDEP_VERSION=unknown
RUN echo "$BMRBDEP_VERSION" > /opt/wsgi/bmrbdep/version.txt

CMD ["uwsgi", "--ini", "/opt/wsgi/wsgi.conf"]
