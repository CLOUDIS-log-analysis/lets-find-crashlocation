# crashrepo/analysis.Dockerfile
# 크래시 난 이미지 위에 분석 도구 + 디버그 정보를 얹은 분석 이미지
#
# 빌드 인자
#   BASE        크래시 난 컨테이너의 이미지 (crashbase:<케이스>)      [필수]
#   EXE         컨테이너 안 실행 파일 경로                              [필수]
#   REPO_FIX    apt 실패 시 추가로 적용할 sed 규칙 (SW 저장소 아카이브 전환)  [선택]
#   EXTRA_REPO  디버그 패키지용으로 추가할 저장소 한 줄                [선택]

ARG BASE=debian:bookworm-slim
FROM ${BASE}
USER root

# 1. 분석 도구 설치 (apt / apk 자동 판별, 지원 끝난 배포판은 아카이브로 전환)
ARG REPO_FIX=""
RUN if command -v apt-get >/dev/null; then \
      inst() { apt-get install -y --no-install-recommends ca-certificates gdb elfutils python3; }; \
      { apt-get update && inst; } || { \
        echo "INFO: 기본 저장소 실패 → 아카이브로 전환"; \
        sed -i -e 's|deb.debian.org|archive.debian.org|g' \
               -e '/security.debian.org/d' \
               -e 's|archive.ubuntu.com|old-releases.ubuntu.com|g' \
               -e 's|security.ubuntu.com|old-releases.ubuntu.com|g' \
               ${REPO_FIX:+-e "$REPO_FIX"} \
               /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources 2>/dev/null; \
        apt-get -o Acquire::Check-Valid-Until=false update; \
        inst; } || exit 1; \
      rm -rf /var/lib/apt/lists/*; \
    elif command -v apk >/dev/null; then \
      apk add --no-cache ca-certificates gdb elfutils python3; \
    fi

# 2. 디버그 정보 확보
#    있음 → 생략 / 없음 → 같은 버전 -dbgsym, 없으면 -dbg 설치 / 못 구함 → WARN (locate.py가 최종 판정)
ARG EXE=""
ARG EXTRA_REPO=""
RUN [ -n "$EXE" ] || { echo "WARN: EXE 미지정 → 디버그 패키지 생략"; exit 0; }; \
    BIN=$(readlink -f "$EXE"); \
    [ -f "$BIN" ] || { echo "WARN: $EXE 없음"; exit 0; }; \
    if eu-readelf -S "$BIN" | grep -q '\.debug_info'; then \
      echo "INFO: $EXE 에 디버그 정보 있음 → 패키지 생략"; exit 0; fi; \
    command -v dpkg >/dev/null || { echo "WARN: dpkg 없음(apk 등) → 디버그 패키지 자동 설치 미지원"; exit 0; }; \
    P=$(dpkg -S "$BIN" 2>/dev/null | head -1 | cut -d: -f1); \
    [ -n "$P" ] || { echo "WARN: $EXE 는 패키지 소유 아님 + 디버그 정보 없음"; exit 0; }; \
    V=$(dpkg-query -W -f='${Version}' "$P"); \
    [ -z "$EXTRA_REPO" ] || echo "$EXTRA_REPO" > /etc/apt/sources.list.d/extra.list; \
    apt-get update || apt-get -o Acquire::Check-Valid-Until=false update; \
    if   apt-get install -y --no-install-recommends "$P-dbgsym=$V"; then echo "INFO: $P-dbgsym=$V 설치"; \
    elif apt-get install -y --no-install-recommends "$P-dbg=$V";    then echo "INFO: $P-dbg=$V 설치"; \
    else echo "WARN: $P=$V 디버그 패키지 없음"; fi; \
    rm -rf /var/lib/apt/lists/*
