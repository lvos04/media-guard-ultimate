# MediaGuard Ultimate — alles-in-één-image voor TrueNAS' gewone "Custom App"-formulier.
#
# Bevat precies dezelfde onderdelen als de losse images (core/recovery, web, AV1-encoder,
# Sonarr- en Radarr-fork); ze worden hier alleen samengevoegd en door mediaguard.aio gestart.
#
#   docker build -f deploy/aio/Dockerfile \
#     --build-context core=apps/core --build-context release=deploy --build-context webcontrole=apps/web/scripts \
#     --build-arg ENCODE_IMAGE=... --build-arg WEB_IMAGE=... \
#     --build-arg SONARR_IMAGE=... --build-arg RADARR_IMAGE=... \
#     -t ghcr.io/lvos04/mediaguard-core:dev-aio deploy/aio
ARG ENCODE_IMAGE=ghcr.io/lvos04/mediaguard-encode:dev
ARG WEB_IMAGE=ghcr.io/lvos04/mediaguard-web:dev
ARG SONARR_IMAGE=ghcr.io/lvos04/mediaguard-sonarr-fork:dev
ARG RADARR_IMAGE=ghcr.io/lvos04/mediaguard-radarr-fork:dev

FROM ghcr.io/gitleaks/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f AS geheimenscan
FROM scratch AS webcontrole
FROM ${WEB_IMAGE} AS web
USER root
# Controleer het daadwerkelijke /app met de poort uit deze checkout.
RUN --mount=type=bind,from=webcontrole,source=/controleer-webpakket.mjs,target=/controleer-webpakket.mjs \
    --mount=type=bind,from=geheimenscan,source=/usr/bin/gitleaks,target=/usr/local/bin/gitleaks \
    set -eu; cd /app/.next; test -s mediaguard-prerender.json; \
    for manifest in prerender-manifest.json server/preview-props.json \
        server/server-reference-manifest.json server/server-reference-manifest.js; do \
        test "$(readlink "$manifest")" = "/run/mediaguard-web/mediaguard-next/${manifest##*/}"; test ! -e "$manifest"; \
    done; node /controleer-webpakket.mjs /app
FROM ${SONARR_IMAGE} AS sonarr
FROM ${RADARR_IMAGE} AS radarr
FROM scratch AS core
FROM scratch AS release

FROM ${ENCODE_IMAGE}
USER root
# PostgreSQL 18 uit het Ubuntu 26.04-archief (ADR-0026, ontwerp MG-140 §2.1), versie vastgezet.
# Geen standaardcluster: de bewaker maakt het cluster zelf in /config/core/postgres/18.
ARG APT_MIRROR=
ARG POSTGRESQL_VERSION=18.6-0ubuntu0.26.04.1
RUN --mount=type=secret,id=ca_bundle,required=false \
    set -eu; APTOPT=""; cp -a /etc/apt/sources.list.d /tmp/apt-sources; \
    if [ -n "${APT_MIRROR}" ]; then sed -i "s|http://archive.ubuntu.com/ubuntu|${APT_MIRROR}|g; s|http://security.ubuntu.com/ubuntu|${APT_MIRROR}|g" /etc/apt/sources.list.d/*.sources; fi; \
    if [ -s /run/secrets/ca_bundle ]; then install -m 0644 /run/secrets/ca_bundle /tmp/apt-ca.crt; APTOPT="-o Acquire::https::CaInfo=/tmp/apt-ca.crt"; fi; \
    mkdir -p /etc/postgresql-common; \
    echo 'create_main_cluster = false' > /etc/postgresql-common/createcluster.conf; \
    apt-get $APTOPT update; \
    DEBIAN_FRONTEND=noninteractive apt-get $APTOPT install -y --no-install-recommends \
      "postgresql-18=${POSTGRESQL_VERSION}" "postgresql-client-18=${POSTGRESQL_VERSION}" \
      "libpq5=${POSTGRESQL_VERSION}"; \
    test -x /usr/lib/postgresql/18/bin/postgres && test -x /usr/lib/postgresql/18/bin/initdb; \
    test ! -e /var/lib/postgresql/18/main; \
    rm -rf /var/lib/apt/lists/* /tmp/apt-ca.crt; \
    rm -rf /etc/apt/sources.list.d && mv /tmp/apt-sources /etc/apt/sources.list.d
# Node uit het web-image (alleen het binary; glibc van Ubuntu is nieuwer, dus compatibel)
COPY --from=web /usr/local/bin/node /usr/local/bin/node
COPY --from=web /app /opt/web
COPY --from=sonarr /app/sonarr /app/sonarr
COPY --from=radarr /app/radarr /app/radarr
# Eén Python-omgeving voor core én encoder (zelfde afhankelijkheden; scheelt ±80 MB en één
# interpreter om bij te werken). Core-bron alleen tijdens de build gekoppeld (geen laag).
RUN --mount=type=secret,id=ca_bundle,required=false \
    --mount=type=bind,from=core,target=/src,rw \
    set -eu; \
    if [ -f /run/secrets/ca_bundle ]; then export PIP_CERT=/run/secrets/ca_bundle; fi; \
    /opt/venv/bin/pip install --no-cache-dir /src; \
    /opt/venv/bin/python -c "import mediaguard.aio, mediaguard.app" >/dev/null; \
    /opt/venv/bin/pip uninstall -y -q pip setuptools wheel 2>/dev/null || true; \
    ln -s /opt/venv /opt/core-venv; \
    node --version; \
    test -x /app/sonarr/bin/Sonarr && test -x /app/radarr/bin/Radarr; \
    mkdir -p /config /work /data /media; \
    install -d -m 0755 -o 568 -g 568 /run/mediaguard; \
    install -d -m 1733 /run/mediaguard-web
COPY --from=release /release-manifest.json /usr/share/mediaguard/release-manifest.json
COPY --from=core --chmod=0755 /mediaguard/aio_healthcheck.py /usr/local/bin/mg-aio-healthcheck

ENV MG_AIO_CONFIG=/config MG_AIO_WORK=/work MG_AIO_DATA=/data \
    MG_RELEASE_MANIFEST=/usr/share/mediaguard/release-manifest.json \
    PUID=568 PGID=568 TZ=Europe/Amsterdam

# De bewaker verlaagt zijn rechten bij de start. Bij een rootstart krijgt web een eigen UID.
USER root
# 30080 UI · 38989/38990 Sonarr · 37878/37879 Radarr (core/recovery/encoder alleen intern)
EXPOSE 30080 38989 38990 37878 37879
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 \
    CMD ["/usr/local/bin/mg-aio-healthcheck"]
STOPSIGNAL SIGTERM
ENTRYPOINT ["/opt/venv/bin/python", "-m", "mediaguard.aio"]
