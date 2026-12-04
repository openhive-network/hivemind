# syntax=docker/dockerfile:1.7-labs
# Base docker file having defined environment for build and run of a Hivemind instance.
# Use scripts/ci/build_ci_base_image.sh to build a new version of the CI base image. It must be properly tagged and pushed to the container registry.

ARG POSTGREST_VERSION=409108966606eba9e8f270c76dfb929cae65dba3
# The image the `runtime` stage is: by default built here (runtime-build), as scripts/ci/build_ci_base_image.sh
# does once per tag. CI passes that prebuilt image as the `runtime` build context instead; a build that cannot
# pass a context (AIDEV's publish) names it here.
ARG RUNTIME_IMAGE=runtime-build

FROM registry.gitlab.syncad.com/hive/common-ci-configuration/postgrest:${POSTGREST_VERSION} AS pure_postgrest

FROM --platform=$BUILDPLATFORM python:3.14-slim-bookworm as runtime-build

ARG TARGETPLATFORM
ARG BUILDPLATFORM
ARG PIP_INDEX_URL
ARG PIP_TRUSTED_HOST

ENV LANG=en_US.UTF-8
ENV PIP_INDEX_URL=${PIP_INDEX_URL}
ENV PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST}
ENV TARGETPLATFORM=${TARGETPLATFORM}
ENV BUILDPLATFORM=${BUILDPLATFORM}

RUN <<EOF
  set -e

  # Install auto-apt-proxy for automatic apt caching proxy detection (safe no-op when no proxy available)
  apt update && apt install -y --no-install-recommends auto-apt-proxy && rm -rf /var/lib/apt/lists/*

  apt update && DEBIAN_FRONTEND=noniteractive apt install -y  \
    bash \
    joe \
    sudo \
    git \
    ca-certificates \
    postgresql-client \
    libpq-dev \
    wget \
    procps \
    xz-utils \
    python3-cffi \

  DEBIAN_FRONTEND=noniteractive apt-get clean && rm -rf /var/lib/apt/lists/*

  # The haf_admin account common-ci-configuration's setup_ubuntu.sh --haf-admin-account used to create (the
  # script is gone from there; HAF's own copy now ignores the option). It needs sudo to write PostgreSQL's
  # root-owned extension directory.
  useradd -ms /bin/bash -c "HAF admin account" -u 4000 -U "haf_admin" --groups users
  echo "haf_admin ALL=(ALL) NOPASSWD:ALL" >> /etc/sudoers
  chown -R haf_admin:users /home/haf_admin
  # This user needs UID of 1000 to be able to save logs to cache when run in CI
  useradd -ms /bin/bash -c "Hivemind service account" -u 1000 "hivemind" --groups users
  # Grant hivemind sudo access for CI operations (e.g., relaxing pgdata permissions for caching)
  echo "hivemind ALL=(ALL) NOPASSWD:ALL" >> /etc/sudoers
EOF

COPY --chmod=755 --from=pure_postgrest /bin/postgrest /usr/local/bin

SHELL ["/bin/bash", "-c"] 

FROM ${RUNTIME_IMAGE} AS runtime

FROM runtime AS ci-base-image

ARG PIP_INDEX_URL
ARG PIP_TRUSTED_HOST
ENV PIP_INDEX_URL=${PIP_INDEX_URL}
ENV PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST}
ENV LANG=en_US.UTF-8
SHELL ["/bin/bash", "-c"]

RUN <<EOF
  set -e

  apt update
  DEBIAN_FRONTEND=noniteractive apt install -y gcc g++ libffi-dev

  git config --global --add safe.directory /home/hivemind/app
EOF

USER hivemind

ENV PATH=/home/hivemind/.local/bin:${PATH}

RUN pip install --no-cache-dir --upgrade pip setuptools

FROM ci-base-image AS builder

WORKDIR /home/hivemind

SHELL ["/bin/bash", "-c"] 

COPY --chown=hivemind:hivemind . /home/hivemind/app

ARG API_VERSION="0.0.0-dev"
RUN cd /home/hivemind/app \
    && find . -name 'endpoint_schema.sql' -o -name 'hafah_openapi.sql' | while read -r f; do \
         sed -i 's|"version": "[^"]*"|"version": "'"$API_VERSION"'"|' "$f"; \
         sed -i 's|^  version: .*|  version: '"$API_VERSION"'|' "$f"; \
       done

RUN ./app/scripts/ci/build.sh

FROM runtime AS instance

ARG BUILD_TIME
ARG GIT_COMMIT_SHA
ARG GIT_CURRENT_BRANCH
ARG GIT_LAST_LOG_MESSAGE
ARG GIT_LAST_COMMITTER
ARG GIT_LAST_COMMIT_DATE
ARG COMMON_CI_REF=develop
LABEL org.opencontainers.image.created="$BUILD_TIME"
LABEL org.opencontainers.image.url="https://hive.io/"
LABEL org.opencontainers.image.documentation="https://gitlab.syncad.com/hive/hivemind"
LABEL org.opencontainers.image.source="https://gitlab.syncad.com/hive/hivemind"
#LABEL org.opencontainers.image.version="${VERSION}"
LABEL org.opencontainers.image.revision="$GIT_COMMIT_SHA"
LABEL org.opencontainers.image.licenses="MIT"
LABEL org.opencontainers.image.ref.name="Hivemind"
LABEL org.opencontainers.image.title="Hivemind Image"
LABEL org.opencontainers.image.description="Runs Hivemind application"
LABEL io.hive.image.branch="$GIT_CURRENT_BRANCH"
LABEL io.hive.image.commit.log_message="$GIT_LAST_LOG_MESSAGE"
LABEL io.hive.image.commit.author="$GIT_LAST_COMMITTER"
LABEL io.hive.image.commit.date="$GIT_LAST_COMMIT_DATE"

ARG HTTP_PORT=8080
ENV HTTP_PORT=${HTTP_PORT}

# Lets use by default host address from default docker bridge network
ARG POSTGRES_URL="postgresql://hivemind@haf-instance:5432/haf_block_log"
ENV POSTGRES_URL=${POSTGRES_URL}

ARG POSTGRES_ADMIN_URL="postgresql://haf_admin@172.17.0.1:5432/haf_block_log"
ENV POSTGRES_ADMIN_URL=${POSTGRES_ADMIN_URL}

ARG USE_POSTGREST=1
ENV USE_POSTGREST=${USE_POSTGREST}

ENV PGRST_DB_SCHEMA="hivemind_endpoints"
ENV PGRST_DB_ANON_ROLE="hivemind"
ENV PGRST_DB_ROOT_SPEC="home"

ENV LANG=en_US.UTF-8

USER hivemind
WORKDIR /home/hivemind

SHELL ["/bin/bash", "-c"] 

COPY --from=builder --chown=hivemind:hivemind  /home/hivemind/app/dist /home/hivemind/dist 
COPY --from=builder --chown=hivemind:hivemind  /home/hivemind/.hivemind-venv /home/hivemind/.hivemind-venv 
COPY --from=builder --chown=hivemind:hivemind  /home/hivemind/app/docker/docker_entrypoint.sh .
COPY --from=builder --chown=hivemind:hivemind  /home/hivemind/app/docker/block-processing-healthcheck.sh .
COPY --from=builder --chown=hivemind:hivemind  /home/hivemind/app/scripts /home/hivemind/app

# Fetch HAF scripts from common-ci-configuration (no submodule needed)
ADD --chown=hivemind:hivemind --chmod=755 https://gitlab.syncad.com/hive/common-ci-configuration/-/raw/${COMMON_CI_REF}/haf-app-tools/scripts/create_haf_app_role.sh /home/hivemind/haf/scripts/create_haf_app_role.sh
ADD --chown=hivemind:hivemind --chmod=755 https://gitlab.syncad.com/hive/common-ci-configuration/-/raw/${COMMON_CI_REF}/haf-app-tools/scripts/common.sh /home/hivemind/haf/scripts/common.sh
ADD --chmod=755 https://gitlab.syncad.com/hive/common-ci-configuration/-/raw/${COMMON_CI_REF}/haf-app-tools/scripts/run_with_reconnect.sh /usr/local/bin/run_with_reconnect.sh
COPY --from=builder --chown=hivemind:hivemind  /home/hivemind/app/mock_data/block_data /home/hivemind/app/mock_data/block_data
COPY --from=builder --chown=hivemind:hivemind  /home/hivemind/app/mock_data/vops_data /home/hivemind/app/mock_data/vops_data
# No --exclude needed: reputation_tracker and hafah no longer have nested HAF submodules
COPY --from=builder --chown=hivemind:hivemind  /home/hivemind/app/reputation_tracker /home/hivemind/app/reputation_tracker
COPY --from=builder --chown=hivemind:hivemind  /home/hivemind/app/hafah /home/hivemind/app/hafah

# JSON rpc service
EXPOSE ${HTTP_PORT}

STOPSIGNAL SIGINT

ENTRYPOINT [ "/home/hivemind/docker_entrypoint.sh" ]
