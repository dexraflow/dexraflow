# One image for all programs of the server: the API, the worker, the way out, and the commands of the staff. In development.
#   docker build -f docker/server.Dockerfile -t dexraflow-server .
#   docker run --rm --read-only --tmpfs /work:rw,noexec,nosuid,size=16m,uid=10001,gid=10001,mode=700 --cap-drop ALL dexraflow-server --help
# (Without uid= the folder in memory belongs to root, and the programs cannot write there.) docker/test-server.sh starts all of it, as a cloud would.
# It holds no setting and no key: whoever starts it gives those. It writes in /work only, so the rest can be read-only.
# There is no HEALTHCHECK on purpose: each program has its own question, `python -m dexraflow.server.health api|worker|egress`,
# and Amazon's container service ignores one that is written here.

# 3.13-slim-trixie of 23 December 2026, for amd64 and arm64. A tag can be pointed at something else; this number cannot
FROM python:3.13.18-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY docker/server-requirements.txt /tmp/requirements.txt
RUN python -m venv --without-pip /opt/dexraflow \
 && pip --python /opt/dexraflow/bin/python install --require-hashes --only-binary :all: -r /tmp/requirements.txt
COPY LICENSE /opt/dexraflow/app/
COPY dexraflow /opt/dexraflow/app/dexraflow
# Python's own form of the files, because the program cannot write it later
RUN /opt/dexraflow/bin/python -m compileall -q /opt/dexraflow/app

FROM python:3.13.18-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
# ssh-keygen checks the signatures of approvals. Its version comes from Debian's own signed list, so it is the newest at the time of the build
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --no-create-home --home-dir /work --shell /usr/sbin/nologin --uid 10001 dexraflow \
 && install -d -o 10001 -m 700 /work
# The authorities of Amazon's databases, for sslmode=verify-full. When Amazon changes the file, the build stops here until somebody looked at it:
#   curl -s https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem | sha256sum
ADD --checksum=sha256:90a6f1a7978a1b1b096dca6c57511ca48d3b8cf052f8e704baf358f34ea2f21b --chmod=444 https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem /etc/ssl/rds-global-bundle.pem
COPY --from=build /opt/dexraflow /opt/dexraflow
ENV PATH=/opt/dexraflow/bin:/usr/local/bin:/usr/bin:/bin \
    PYTHONPATH=/opt/dexraflow/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/work \
    TMPDIR=/work \
    DEXRAFLOW_LOG=off
USER 10001:10001
WORKDIR /work
# After the folder has its owner: whatever is mounted here without a source, as in Amazon's container service, then belongs to this user
VOLUME /work
ENTRYPOINT ["python", "-m", "dexraflow.server.admin"]
CMD ["--help"]
