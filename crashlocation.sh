#!/usr/bin/env bash
# crashlocation.sh — 크래시 후: 수집 → 분석 이미지 빌드 → 위치 출력 (명령 하나)
#
# 사용법:  <crashrepo>/crashlocation.sh [재현 폴더]   (기본: 현재 폴더)
#   setup.sh 이후 생긴 가장 최근 코어를 분석함. 서버는 건드리지 않음 (종료는 사용자가 결정).
#
# 선택 환경 변수
#   CORE=<경로>     분석할 코어를 직접 지정 (예: 이미 분석한 코어 다시 분석 → CORE=crash/crash.core)
#   CORE_WAIT=60    코어가 아직 없을 때 기다리는 최대 초
#   LOCATE_FORMAT   text(기본) / json / both
#
# 결과 (<재현 폴더>/crash/)
#   result.txt   위치 출력        crash.core  분석한 코어 (이전 것은 crash.core.prev)
#   crash.log    분석에 쓴 로그   build.log   분석 이미지 빌드 기록
set -euo pipefail

R=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
DIR=$(cd "${1:-.}" && pwd)
OUT=$DIR/crash
[ -f "$DIR/crash.env" ] || { echo "ERROR: $DIR/crash.env 없음"; exit 1; }
[ -f "$OUT/state" ]     || { echo "ERROR: $OUT/state 없음 → 먼저 setup.sh 실행"; exit 1; }
source "$DIR/crash.env"
source "$OUT/state"                          # CASE, L0, IMG, PREV_PATTERN
COMPOSE=${COMPOSE:-docker-compose.yml}
DC="docker compose -f $DIR/$COMPOSE -f $OUT/override.yml"
CORE_WAIT=${CORE_WAIT:-60}

step() { printf '[%s] %-20s ' "$1" "$2"; }
fail() { echo "실패"; echo "ERROR: $*"; exit 1; }

# 1. 코어
step 1/4 "코어 수집"
if [ -n "${CORE:-}" ]; then
  core=$(readlink -f "$CORE")
  [ -f "$core" ] || fail "$CORE 없음"
else
  core=""
  for ((i = 0; i < CORE_WAIT; i++)); do
    core=$(find "$OUT/cores" -maxdepth 1 -type f -newer "$OUT/.start" -printf '%T@ %p\n' \
             | sort -n | tail -1 | cut -d' ' -f2-)
    [ -n "$core" ] && break
    sleep 1
  done
  [ -n "$core" ] || fail "setup 이후 생긴 코어 없음 (${CORE_WAIT}초 대기). 이미 분석한 코어는 CORE=$OUT/crash.core 로 지정"
fi
s1=-1
while s2=$(stat -c %s "$core"); [ "$s1" != "$s2" ]; do s1=$s2; sleep 1; done   # 쓰기가 끝날 때까지
if [ "$core" != "$OUT/crash.core" ]; then
  [ -f "$OUT/crash.core" ] && mv -f "$OUT/crash.core" "$OUT/crash.core.prev"
  mv "$core" "$OUT/crash.core"
fi
echo "완료 ($(basename "$core"), $(du -h "$OUT/crash.core" | cut -f1))"

# 2. 크래시 난 이미지 + 로그
step 2/4 "이미지·로그 보존"
note=""
cid=$($DC ps -aq "$SERVICE" 2>/dev/null | head -1 || true)
if [ -n "$cid" ]; then
  img=$(docker inspect -f '{{.Image}}' "$cid")
  docker logs "$cid" > "$OUT/crash.log" 2>&1
else
  img=$IMG
  : > "$OUT/crash.log"
  note=" (컨테이너 없음 → setup 시점 이미지 사용, 컨테이너 로그 없음)"
fi
docker tag "$img" "crashbase:$CASE"
if [ -n "${LOG:-}" ]; then
  if [ -e "$DIR/$LOG" ] && [ ! -r "$DIR/$LOG" ]; then sudo chmod a+r "$DIR/$LOG"; fi
  if [ -r "$DIR/$LOG" ]; then
    n=$(wc -l < "$DIR/$LOG")
    start=$(( n >= L0 ? L0 + 1 : 1 ))          # 로그가 교체·축소됐으면 처음부터
    tail -n +"$start" "$DIR/$LOG" >> "$OUT/crash.log"
  else
    note="$note (파일 로그 $LOG 읽을 수 없음)"
  fi
fi
echo "완료 (로그 $(wc -l < "$OUT/crash.log")줄)$note"

# 3. 분석 이미지 = 크래시 난 이미지 + gdb + 디버그 정보
step 3/4 "분석 이미지 빌드"
rc=0
docker build --build-arg BASE="crashbase:$CASE" --build-arg EXE="$EXE" \
  --build-arg REPO_FIX="${REPO_FIX:-}" --build-arg EXTRA_REPO="${EXTRA_REPO:-}" \
  --progress=plain -t "dbg:$CASE" - < "$R/Dockerfile" > "$OUT/build.log" 2>&1 || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "실패"
  grep -E '^#[0-9]+ [0-9.]+ (INFO:|WARN:)|ERROR' "$OUT/build.log" | tail -5 || true
  echo "ERROR: 빌드 실패 → $OUT/build.log"; exit 1
fi
echo "완료"
grep -E '^#[0-9]+ [0-9.]+ WARN:' "$OUT/build.log" | sed 's/^#[0-9]* [0-9.]* /      /' || true

# 4. 위치 출력
step 4/4 "위치 분석"
docker run --rm -e LANG=C.UTF-8 -e LOCATE_LOG=/data/crash.log \
  ${LOCATE_FORMAT:+-e LOCATE_FORMAT=$LOCATE_FORMAT} \
  -v "$OUT:/data:ro" -v "$R/locate.py:/locate.py:ro" \
  --entrypoint gdb "dbg:$CASE" -q -batch -x /locate.py "$EXE" /data/crash.core 2>/dev/null \
  | sed -n '/^==== crash locator/,$p' > "$OUT/result.txt" || true
[ -s "$OUT/result.txt" ] || fail "출력 없음 (2>/dev/null 을 빼고 docker run 을 직접 실행해 오류 확인)"
echo "완료"

echo
cat "$OUT/result.txt"
echo
echo "(저장: $OUT/result.txt)"

