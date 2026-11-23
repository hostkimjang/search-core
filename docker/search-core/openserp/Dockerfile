FROM karust/openserp:0.8.19@sha256:2d36ccd31a0c02ab29d52579c7cf7cf3831e9cc4a6ba9feced59d2d7eb0c42cb

# Google raw 모드는 HTTPS를 사용한다. 공개 CA를 추가하고 인증서 검증을 유지한다.
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*
USER chrome
