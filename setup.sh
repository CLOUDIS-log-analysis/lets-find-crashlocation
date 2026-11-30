#!/usr/bin/env bash
# setup.sh — 운영 시작 전: 코어가 생기는 환경을 만들고 서버를 실행
#
# 사용법:  <crashrepo>/setup.sh [재현 폴더]        (기본: 현재 폴더)
#   재현 폴더 = docker-compose.yml 과 crash.env 가 있는 폴더
#
#   1. <재현 폴더>/crash/ 생성, core_pattern 설정 (바꾸기 전 값은 crash/state 에 저장)
#   2. crash/override.yml 생성 (init, ulimit core, crash/cores → 컨테이너 /cores)
#   3. 서버 실행 (docker compose up -d) + 설정이 컨테이너에 들어갔는지 확인
#   4. 운영 시작 정보 저장 (crash/state) → crashlocation.sh 가 사용
set -euo pipefail

R=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
DIR=$(cd "${1:-.}" && pwd)
[ -f "$DIR/crash.env" ] || { echo "ERROR: $DIR/crash.env 없음 → cp $R/crash.env.example $DIR/crash.env 후 작성"; exit 1; }
source "$DIR/crash.env"

: "${CASE:?crash.env 에 CASE 없음}" "${SERVICE:?crash.env 에 SERVICE 없음}" "${EXE:?crash.env 에 EXE 없음}"
[ -n "${LOG+x}" ] || { echo "ERROR: crash.env 에 LOG 없음 (파일 로그가 없으면 LOG= 처럼 빈 값으로 적음)"; exit 1; }
COMPOSE=${COMPOSE:-docker-compose.yml}
[[ $CASE =~ ^[a-z0-9][a-z0-9-]*$ ]] || { echo "ERROR: CASE='$CASE' (소문자·숫자·- 만 가능)"; exit 1; }
[ -f "$DIR/$COMPOSE" ] || { echo "ERROR: $DIR/$COMPOSE 없음"; exit 1; }

OUT=$DIR/crash
OVR=$OUT/override.yml
DC="docker compose -f $DIR/$COMPOSE -f $OVR"
PATTERN=/cores/core.%e.%P

# 1. 코어 저장 환경
mkdir -p "$OUT/cores"
chmod 777 "$OUT/cores"                       # 컨테이너 안 프로세스(postgres, redis 등)가 코어를 씀
PREV=$(cat /proc/sys/kernel/core_pattern)
if [ "$PREV" != "$PATTERN" ]; then
  echo "core_pattern: '$PREV' → '$PATTERN' (sudo, 호스트 전체 설정)"
  sudo sysctl -w kernel.core_pattern="$PATTERN" >/dev/null
elif [ -f "$OUT/state" ]; then
  PREV=$(source "$OUT/state"; echo "${PREV_PATTERN:-$PATTERN}")   # 다시 실행해도 원래 값 유지
fi

# 2. override
cat > "$OVR" <<EOF
services:
  $SERVICE:
    init: true
    ulimits:
      core: -1
    volumes:
      - $OUT/cores:/cores
EOF

# 3. 서버 실행 (로그 시작 줄은 실행 전에 기록 → 시작 직후 크래시도 포함)
if [ -n "${LOG:-}" ]; then                   # 컨테이너(다른 uid)가 쓰고 호스트가 읽을 수 있게
  mkdir -p "$(dirname "$DIR/$LOG")" 2>/dev/null || sudo mkdir -p "$(dirname "$DIR/$LOG")"
  [ -e "$DIR/$LOG" ] || touch "$DIR/$LOG" 2>/dev/null || sudo touch "$DIR/$LOG"
  chmod a+rw "$DIR/$LOG" 2>/dev/null || sudo chmod a+rw "$DIR/$LOG"
fi
L0=0
if [ -n "${LOG:-}" ] && [ -r "$DIR/$LOG" ]; then L0=$(wc -l < "$DIR/$LOG"); fi
touch "$OUT/.start"                          # 이 시각 이후 생긴 코어 = 이번 운영의 코어

$DC up -d
CID=$($DC ps -aq "$SERVICE" | head -1)
[ -n "$CID" ] || { echo "ERROR: $SERVICE 컨테이너가 만들어지지 않음"; exit 1; }
sleep "${SETTLE:-3}"                         # 시작 직후 바로 죽는 경우를 잡기 위해 잠시 대기
if [ "$(docker inspect -f '{{.State.Running}}' "$CID")" != true ]; then
  CODE=$(docker inspect -f '{{.State.ExitCode}}' "$CID")
  echo "ERROR: $SERVICE 컨테이너가 시작 직후 종료됨 (exit $CODE)"
  if [ "$CODE" -gt 128 ]; then
    echo "  시그널 $((CODE - 128)) 로 종료 → 크래시로 보임. 코어가 생겼다면 crashlocation.sh 실행"
  else
    echo "  시그널이 아닌 정상 종료 코드 → 설정·실행 오류. 컨테이너 로그 마지막 20줄:"
    docker logs --tail 20 "$CID" 2>&1 | sed 's/^/    /'
  fi
  IMG=$(docker inspect -f '{{.Image}}' "$CID")
  printf 'CASE=%q\nL0=%q\nIMG=%q\nPREV_PATTERN=%q\n' "$CASE" "$L0" "$IMG" "$PREV" > "$OUT/state"
  exit 1
fi
LIM=$($DC exec -T "$SERVICE" sh -c 'ulimit -c' 2>/dev/null || echo "확인 불가")
[ "$LIM" = unlimited ] || echo "WARN: 컨테이너 안 ulimit -c = $LIM (unlimited 아님 → 코어가 잘리거나 안 생길 수 있음)"
$DC exec -T "$SERVICE" sh -c 'test -d /cores && test -w /cores' 2>/dev/null \
  || echo "WARN: 컨테이너 안 /cores 에 쓸 수 없음 → 코어가 저장되지 않을 수 있음"

# 4. 운영 시작 정보
IMG=$(docker inspect -f '{{.Image}}' "$CID")
printf 'CASE=%q\nL0=%q\nIMG=%q\nPREV_PATTERN=%q\n' "$CASE" "$L0" "$IMG" "$PREV" > "$OUT/state"

cat <<EOF

설정 완료: $CASE ($SERVICE 실행 중)
  수집할 로그       : 컨테이너 stdout${LOG:+ + $DIR/$LOG}
  크래시가 나면     : $R/crashlocation.sh $DIR
  서버 종료         : $DC down
EOF
if [ "$PREV" != "$PATTERN" ]; then
  echo "  core_pattern 복구: sudo sysctl -w kernel.core_pattern='$PREV'"
fi

