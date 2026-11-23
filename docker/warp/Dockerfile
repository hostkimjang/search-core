FROM ubuntu:24.04

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg iproute2 procps \
    && curl --fail --silent --show-error --output /tmp/cloudflare-warp.gpg https://pkg.cloudflareclient.com/pubkey.gpg \
    && gpg --batch --dearmor --output /usr/share/keyrings/cloudflare-warp-archive-keyring.gpg /tmp/cloudflare-warp.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg] https://pkg.cloudflareclient.com/ noble main" > /etc/apt/sources.list.d/cloudflare-client.list \
    && apt-get update \
    && apt-get install -y cloudflare-warp \
    && rm -rf /var/lib/apt/lists/* /tmp/cloudflare-warp.gpg

COPY setup.sh /usr/local/bin/start-warp
RUN sed -i 's/\r$//' /usr/local/bin/start-warp

CMD ["/bin/bash", "/usr/local/bin/start-warp"]
