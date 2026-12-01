# crashrepo

Docker 컨테이너에서 실행 중인 서버가 크래시했을 때, 코어와 로그로 **크래시 위치(파일:줄)** 를 출력합니다.
사용자는 `crash.env` 하나만 작성하고, 명령 두 개(`setup.sh`, `crashlocation.sh`)만 실행합니다.

## 요구 사항
- Linux 호스트, Docker + docker compose v2
- sudo 권한 (core_pattern 설정, 처음 한 번)
- 서버가 docker compose 로 실행되는 재현 폴더

## 사용법
```bash
git clone https://github.com/CLOUDIS-log-analysis/lets-find-crashlocation ~/crashrepo

cd <재현 폴더>                                   # docker-compose.yml 이 있는 폴더
cp ~/crashrepo/crash.env.example crash.env        # SERVICE, EXE 등 채우기
~/crashrepo/setup.sh                              # 코어 환경 설정 + 서버 실행

# ... 평소처럼 운영하거나 크래시 재현 ...

~/crashrepo/crashlocation.sh                      # 수집 → 분석 이미지 빌드 → 위치 출력
```
재현 폴더 밖에서는 경로를 인자로 줍니다: `~/crashrepo/crashlocation.sh <재현 폴더>`

## 파일 구조
```
crashrepo/                 이 저장소 (수정하지 않고 사용)
├── setup.sh               운영 전: 코어 환경 + 서버 실행
├── crashlocation.sh       크래시 후: 수집 → 빌드 → 위치 출력
├── Dockerfile             분석 이미지 (크래시 난 이미지 + gdb + 디버그 정보)
├── locate.py              gdb 안에서 실행되는 위치 분석
└── crash.env.example      crash.env 양식

<재현 폴더>/
├── docker-compose.yml
├── crash.env              사용자가 작성
└── crash/                 스크립트가 생성 (프로젝트 .gitignore 에 추가 권장)
    ├── cores/             커널이 코어를 쓰는 곳 (컨테이너의 /cores)
    ├── override.yml       compose 에 덧붙이는 설정 (init, ulimit core, 마운트)
    ├── state              운영 시작 정보 (로그 시작 줄, 이미지, 이전 core_pattern)
    ├── crash.core         분석한 코어 (이전 것은 crash.core.prev)
    ├── crash.log          분석에 쓴 로그 (컨테이너 로그 + 파일 로그)
    ├── build.log          분석 이미지 빌드 기록
    └── result.txt         결과
```

## crash.env
| 항목 | 필수 | 설명 |
|---|---|---|
| `SERVICE` | O | 크래시 나는 서비스 이름 (`docker compose config --services`) |
| `EXE` | O | 컨테이너 안 실행 파일 절대 경로 |
| `CASE` | O | 이미지 태그 이름 (기본: 재현 폴더 이름) |
| `COMPOSE` | | compose 파일 이름 (기본: `docker-compose.yml`) |
| `LOG` | | 파일 로그 경로 (재현 폴더 기준). stdout 로그를 쓰는 SW는 생략 |
| `REPO_FIX` | | 빌드 로그에 SW 저장소 404 가 날 때만 |
| `EXTRA_REPO` | | 디버그 패키지를 못 찾을 때만 |

## 알아 둘 점
- **core_pattern 은 호스트 전체 설정입니다.** `setup.sh` 가 `/cores/core.%e.%P` 로 바꾸며, 바꾸기 전 값과 복구 명령을 출력합니다. `/cores` 가 없는 다른 컨테이너는 코어를 남기지 못합니다. 재부팅하면 원래 값으로 돌아가므로 `setup.sh` 를 다시 실행합니다.
- **`init: true` 를 덧붙입니다.** 서버가 PID 1 이면 abort 가 SIGSEGV 로 바뀌어 원인 판별이 틀어지기 때문입니다.
- **`crashlocation.sh` 는 서버를 내리지 않습니다.** 종료 명령은 `setup.sh` 가 출력합니다.
- **결과 위치는 근본 원인이 아닙니다.** 크래시가 난 줄(또는 SW가 오류를 감지한 줄)입니다.

## 문제 해결
| 증상 | 확인 |
|---|---|
| `setup 이후 생긴 코어 없음` | `setup.sh` 의 WARN (ulimit, /cores), `cat /proc/sys/kernel/core_pattern` |
| `빌드 실패` | `crash/build.log`. 저장소 404 → `REPO_FIX`, 디버그 패키지 없음 → `EXTRA_REPO` |
| `출력 없음` | `crashlocation.sh` 의 docker run 을 `2>/dev/null` 없이 직접 실행 |

