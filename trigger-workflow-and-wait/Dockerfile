FROM alpine:3.25.0

RUN <<EOF
apk update
apk --no-cache add \
    coreutils \
    curl \
    jq \
    openssl
EOF

COPY entrypoint.sh /entrypoint.sh

ENTRYPOINT ["sh", "/entrypoint.sh"]
