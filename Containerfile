# SPDX-License-Identifier: AGPL-3.0-only
# journalist in a container, socket-activated as journalist.service is: built on the host that runs it
# from `git archive` trees of Journalist (the context) and Gannet (--build-context gannet=...)
FROM registry.fedoraproject.org/fedora:45 AS build

RUN dnf install -y python3.15-freethreading python3.15-freethreading-devel gcc gcc-c++ libffi-devel \
        libxml2-devel libxslt-devel systemd-devel && dnf clean all

# Gannet's [all] deps from its pyproject alone, against an empty stub package: a source change
# leaves this layer cached; the source, copied below, shadows the stub
COPY --from=gannet pyproject.toml README.md /tmp/gannet/
COPY app/requirements.txt /tmp/journalist-requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip \
    python3.15t -m venv /opt/venv \
    && mkdir /tmp/gannet/gannet && touch /tmp/gannet/gannet/__init__.py \
    && /opt/venv/bin/pip install '/tmp/gannet[all]' -r /tmp/journalist-requirements.txt

FROM registry.fedoraproject.org/fedora:45

RUN dnf install -y python3.15-freethreading && dnf clean all
COPY --from=build /opt/venv /opt/venv
COPY --from=gannet gannet /usr/src/app/gannet
COPY app /usr/src/app
COPY http /usr/src/http

WORKDIR /usr/src/app
RUN mkdir -m 1777 log
ENV PYTHON_GIL=0 MIMALLOC_PURGE_DELAY=0 XDG_STATE_HOME=/var/lib/journalist
# the commit the help shows: podman build --build-arg JOURNALIST_COMMIT=…
ARG JOURNALIST_COMMIT=
ENV JOURNALIST_COMMIT=$JOURNALIST_COMMIT
CMD ["/opt/venv/bin/python3", "journal.py", "--static", "gannet/js", "--static", "../http/static", \
     "--idle-exit", "600", "--log_level", "INFO", \
     "--log", "WARNING", "gannet.websocket", "gannet.check", "journalist.source", "--log", "INFO", "__main__"]
