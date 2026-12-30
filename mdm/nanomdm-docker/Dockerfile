# Minimal multi-arch scratch image for micromdm/nanomdm with verified SHA-256 checksums.
FROM alpine:3.21 AS fetch
ARG NANOMDM_VERSION=0.9.0
ARG TARGETARCH
RUN apk add --no-cache curl unzip ca-certificates \
 && case "${TARGETARCH}" in \
      amd64) SHA256="1f5a65fc92c46618853c02d4e5bb6d8088f39499e4ae1bb79aef9e60cd53b185" ;; \
      arm64) SHA256="2ee39349fc79ff34fd7c072da38e56ecabb0d8694e5af389352de6b1c1982340" ;; \
      *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
 && ARCHIVE="nanomdm-linux-${TARGETARCH}-v${NANOMDM_VERSION}.zip" \
 && curl -fsSL "https://github.com/micromdm/nanomdm/releases/download/v${NANOMDM_VERSION}/${ARCHIVE}" -o /tmp/nanomdm.zip \
 && echo "${SHA256}  /tmp/nanomdm.zip" | sha256sum -c - \
 && unzip -q /tmp/nanomdm.zip -d /tmp/nanomdm \
 && install -m 0755 "/tmp/nanomdm/nanomdm-linux-${TARGETARCH}-v${NANOMDM_VERSION}/nanomdm-linux-${TARGETARCH}" /nanomdm

FROM scratch
COPY --from=fetch /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
COPY --from=fetch /nanomdm /nanomdm
USER 65532:65532
EXPOSE 9000
ENTRYPOINT ["/nanomdm"]
