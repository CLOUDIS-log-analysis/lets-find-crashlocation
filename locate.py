# locate.py — 코어 덤프에서 크래시 위치(파일:줄)를 찾음
# 실행: gdb -q -batch -x locate.py <실행파일> <코어>
# 환경 변수
#   LOCATE_LOG=<로그 파일>    있으면 2a(로그 확인)를 실행
#   LOCATE_FORMAT=text|json|both   기본 text. json이면 기계용 한 줄 (RESULT ...)
#
# 흐름
#   -1 전제 조건 → 0 시그널 정보 (외부 종료, 핸들러 경계, 자체 종료 판별)
#   자체 종료이면  2a 로그 확인 → 2b 인자 확인 → 3 (+ 호출 위치)
#   아니면         3 자체 코드 최상단
import gdb
import json
import os
import re
import struct
import subprocess
import traceback

# ---------------- 설정 ----------------
FRAME_LIMIT = 200          # 프레임 탐색 상한 (스택 오버플로 대비)
LINE_TOL    = 5            # 2a·2b 위치 일치 허용 줄 차이 (여러 줄 매크로 대비)
SRC_EXT     = (".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp")
LOG_TAIL    = 64 << 20     # 2a: 로그 끝에서 읽을 최대 바이트

# 자체 종료로 보는 C/C++ 런타임 종료 함수 (SW와 무관한 공통 이름)
TERM_FUNCS = {
    "abort", "__GI_abort", "raise", "__GI_raise",
    "pthread_kill", "__pthread_kill", "__pthread_kill_implementation", "__pthread_kill_internal",
    "__assert_fail", "__assert_fail_base", "__assert_perror_fail",
    "__stack_chk_fail", "__fortify_fail", "__chk_fail", "__libc_message",
    "std::terminate", "__cxa_call_terminate", "__cxxabiv1::__terminate",
}

# ablation 스위치 (평소에는 모두 True)
USE_CUT     = True         # 0: 가장 아래 <signal handler called> 위쪽 버리기
USE_LOG     = True         # 2a: 로그 확인
USE_BRANCH1 = True         # 2b: 인자 확인
USE_A1      = True         # 2b: 위치 인자 따라 내려가기
USE_B1      = True         # 3: 호출 위치 출력


class Fail(Exception):
    pass


# ================= -1. 전제 조건 =================
def core_path():
    try:
        out = gdb.execute("info files", to_string=True)
    except gdb.error:
        return None
    m = re.search(r"Local core dump file:\s*`([^']+)'", out)
    return m.group(1) if m else None


def core_build_ids(path):
    """코어에 기록된 모듈들의 build-id 집합. elfutils가 없으면 None"""
    try:
        out = subprocess.run(["eu-unstrip", "-n", "--core", path],
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    ids = set()
    for ln in out.splitlines():
        parts = ln.split()
        if len(parts) > 1 and parts[1] != "-":
            ids.add(parts[1].split("@")[0])
    return ids or None


def check_build_id():
    path = core_path()
    ids = core_build_ids(path) if path else None
    if ids is None:
        return {"build_id_checked": False, "lib_mismatch": []}

    exe = gdb.current_progspace().filename
    main = next((o for o in gdb.objfiles() if o.filename == exe), None)
    if main is not None and main.build_id and main.build_id not in ids:
        raise Fail("build-id 불일치 (코어와 실행 파일이 다름)")

    bad = []
    for o in gdb.objfiles():
        if o is main or not o.build_id or o.owner is not None:   # 별도 디버그 파일은 제외
            continue
        name = os.path.basename(o.filename)
        if "vdso" in name or name.startswith("system-supplied"):
            continue
        if o.build_id not in ids:
            bad.append(name)
    return {"build_id_checked": True, "lib_mismatch": sorted(set(bad))}


def precheck():
    if not gdb.selected_inferior().threads():
        raise Fail("코어에 스레드 없음 (코어 로드 실패)")
    sym = gdb.lookup_global_symbol("main")
    if sym is None or sym.symtab is None:
        raise Fail("실행 파일 디버그 정보 없음")
    return check_build_id()


def core_truncated():
    """코어 파일이 프로그램 헤더가 기대하는 크기보다 작으면 True, 판별 불가면 None"""
    path = core_path()
    if not path:
        return None
    try:
        with open(path, "rb") as fp:
            h = fp.read(64)
            phoff = struct.unpack_from("<Q", h, 32)[0]
            phentsize, phnum = struct.unpack_from("<HH", h, 54)
            need = 0
            for i in range(phnum):
                fp.seek(phoff + i * phentsize)
                p = fp.read(phentsize)
                off = struct.unpack_from("<Q", p, 8)[0]
                filesz = struct.unpack_from("<Q", p, 32)[0]
                need = max(need, off + filesz)
        return os.path.getsize(path) < need
    except Exception:
        return None


# ================= 0. 시그널 정보 =================
def read_siginfo():
    try:
        si = gdb.parse_and_eval("$_siginfo")
    except gdb.error:
        return None                       # 코어에 siginfo 없음
    code = int(si["si_code"])
    info = {"signo": int(si["si_signo"]), "code": code, "pid": None}
    if code <= 0:                         # union: 종료 요청일 때만 si_pid가 유효함
        info["pid"] = int(si["_sifields"]["_kill"]["si_pid"])
    return info


def is_external(si):
    if si is None or si["code"] > 0:
        return False
    tgid = gdb.selected_thread().ptid[0]
    return si["pid"] != tgid


def is_term_request(si):
    return si is None or si["code"] <= 0  # siginfo가 없으면 보수적으로 종료 요청으로 취급


def has_term_func(frames):
    """스택에 C/C++ 런타임 종료 함수가 있는가 (PID 1에서 abort가 SIGSEGV로 바뀐 경우도 잡음)"""
    for fr in frames:
        name = (fr["func"] or "").split("(")[0]
        if name in TERM_FUNCS:
            return True
    return False


def is_self_term(si, frames, external):
    """SW가 스스로 죽었는가: si_code≤0이고 자기 자신이 보냄, 또는 스택에 종료 함수"""
    if external:
        return False
    if si is None or si["code"] <= 0:
        return True
    return has_term_func(frames)


# ---------- 인자 판정 ----------
def as_filename(v):                       # 소스 파일 이름인지 판별
    if v.is_optimized_out:
        return None
    t = v.type.strip_typedefs()
    if t.code != gdb.TYPE_CODE_PTR:
        return None
    tgt = t.target().strip_typedefs()
    if tgt.code != gdb.TYPE_CODE_INT or tgt.sizeof != 1:      # char* 만
        return None
    try:
        s = v.string(errors="replace")    # NUL까지만 읽음
    except gdb.error:                     # 잘못된 포인터 (읽을 수 없는 메모리)
        return None
    if len(s) > 512:
        return None
    return s if s.endswith(SRC_EXT) else None


def as_int(v):                            # 줄 번호인지 판별
    if v.is_optimized_out:
        return None
    t = v.type.strip_typedefs()
    if t.code == gdb.TYPE_CODE_INT and t.sizeof > 1:          # char 제외
        try:
            return int(v)
        except gdb.error:
            return None
    return None


def frame_args(f):
    try:
        b = f.block()                     # 이 프레임 PC가 속한 코드 블록
    except RuntimeError:
        return []                         # 디버그 정보 없음 → 인자 없음으로 처리
    while b is not None and b.function is None:
        b = b.superblock                  # 함수 전체 블록까지 올라감
    if b is None:
        return []
    out = []
    for s in b:
        if s.is_argument:
            try:
                out.append(s.value(f))    # 이 프레임 기준으로 인자 값 읽기
            except Exception:
                out.append(None)          # 못 읽어도 자리는 유지
    return out


def loc_pairs(args):
    """(소스 파일 이름, 바로 다음 정수) 쌍 목록"""
    pairs = []
    for a, b in zip(args, args[1:]):
        if a is None or b is None:
            continue
        fn_, ln = as_filename(a), as_int(b)
        if fn_ is not None and ln is not None:
            pairs.append((fn_, ln))
    return pairs


# ---------- 프레임 수집 ----------
def frame_info(f):
    pc = f.pc()
    sal = f.find_sal()                    # 호출자 프레임은 gdb가 pc-1로 보정함
    st = sal.symtab
    fullname = None
    if st is not None:
        try:
            fullname = st.fullname()
        except Exception:
            fullname = st.filename
    return {
        "pc": pc,
        "func": f.name(),
        "sigtramp": f.type() == gdb.SIGTRAMP_FRAME,   # <signal handler called>인가
        "lib": gdb.solib_name(pc),
        "file": st.filename if st else None,
        "fullname": fullname,
        "line": sal.line if st else None,
        "pairs": loc_pairs(frame_args(f)),
    }


def collect_frames():
    frames, broken, last = [], False, None
    f = gdb.newest_frame()
    while f is not None and len(frames) < FRAME_LIMIT:
        frames.append(frame_info(f))
        last = f
        try:
            f = f.older()
        except gdb.error:                 # unwind 도중 오류
            broken = True
            break
    truncated = f is not None and len(frames) >= FRAME_LIMIT

    # 예외 없이 멈춘 경우도 멈춘 이유로 판단 (corrupt stack 등)
    stop = None
    if last is not None and not truncated:
        stop = last.unwind_stop_reason()
        if stop not in (gdb.FRAME_UNWIND_NO_REASON, gdb.FRAME_UNWIND_OUTERMOST):
            broken = True

    # 가장 아래 <signal handler called>보다 위쪽은 버림
    tramps = [i for i, fr in enumerate(frames) if fr["sigtramp"]]
    cut = tramps[-1] + 1 if (tramps and USE_CUT) else 0
    return frames[cut:], {
        "bt_broken": broken, "truncated": truncated, "cut": cut,
        "stop_reason": gdb.frame_stop_reason_string(stop) if stop is not None else None,
    }


def is_user(fr):
    return fr["lib"] is None and fr["file"] is not None


# ================= 2a. 로그 확인 =================
def mention_re(name):
    """파일 이름 바로 뒤(숫자 없는 구분자 12글자 이내)의 줄 번호를 잡음"""
    return re.compile(r"(?<![\w.])" + re.escape(name)
                      + r"[^\d\n]{0,12}?(?<!\d)(\d+)(?!\d)")


def tail_lines(path):
    """로그 끝에서 LOG_TAIL 바이트만 읽어 마지막 줄부터 돌려줌"""
    with open(path, "rb") as fp:
        fp.seek(0, 2)
        size = fp.tell()
        start = max(0, size - LOG_TAIL)
        fp.seek(start)
        lines = fp.read().decode("utf-8", "replace").splitlines()
    if start:
        lines = lines[1:]                 # 잘린 첫 줄은 버림
    return reversed(lines)


def log_confirm(frames, path):
    """로그를 끝에서부터 읽으며, 스택의 자체 코드 프레임 위치가 언급된 첫 줄을 찾음
    여러 줄 매크로는 로그의 줄(__LINE__)과 스택의 줄이 다를 수 있어 LINE_TOL까지 허용
    반환: (프레임 번호, 로그 줄, 로그에 찍힌 줄 번호) 또는 None"""
    cands = []
    for i, fr in enumerate(frames):
        if is_user(fr) and fr["line"]:
            name = os.path.basename(fr["file"])
            cands.append((i, name, fr["line"], mention_re(name)))
    if not cands:
        return None
    names = {c[1] for c in cands}
    for text in tail_lines(path):
        if not any(n in text for n in names):     # 빠른 거르기
            continue
        for i, name, line, pat in cands:          # 한 줄에 여럿이면 위 프레임 우선
            if name not in text:
                continue
            for m in pat.finditer(text):
                logged = int(m.group(1))
                if abs(logged - line) <= LINE_TOL:
                    return i, text.strip(), logged
    return None


def report_path(frames, i):
    """감지 위치 위에 쌓인 보고 경로 (감지 위치에서 가까운 순)"""
    return [fr["func"] or "??" for fr in reversed(frames[:i])][:4]


# ================= 2b. 인자 확인 =================
def matches(fr, file, line):
    return (fr["file"] is not None
            and os.path.basename(fr["file"]) == os.path.basename(file)
            and abs(fr["line"] - line) <= LINE_TOL)


def find_assert(frames):
    idx = next((i for i, fr in enumerate(frames) if fr["pairs"]), None)
    if idx is None:
        return None
    file, line = frames[idx]["pairs"][0]
    hops, site = 0, None
    while True:
        # 반드시 현재 hit보다 아래에서만 찾음 (무한 루프 방지)
        c = next((j for j in range(idx + 1, len(frames))
                  if matches(frames[j], file, line)), None)
        site = c
        if not USE_A1 or c is None or not frames[c]["pairs"]:
            break
        idx = c
        file, line = frames[c]["pairs"][0]
        hops += 1
    return {"file": file, "line": line, "frame": idx, "hops": hops,
            "reporter": frames[idx]["func"],
            "func": frames[site]["func"] if site is not None else None,
            "confirmed": site is not None}


# ================= 3. 자체 코드 최상단 =================
def first_user(frames):
    return next((i for i, fr in enumerate(frames) if is_user(fr)), None)


def call_boundary(frames, p):
    """P 아래에서 소스 파일이 처음 바뀌는 자체 코드 프레임"""
    base = frames[p]["fullname"]
    for j in range(p + 1, len(frames)):
        if is_user(frames[j]) and frames[j]["fullname"] != base:
            return j
    return None


# ================= 판정 =================
def no_location_reason(frames, diag, core_trunc):
    if core_trunc:
        return "잘린 코어"
    if not frames:
        return "SIGTRAMP 아래 프레임 없음"
    if diag["truncated"]:
        return "프레임 상한 초과"
    if diag["bt_broken"]:
        return "스택 손상 (unwind 실패)"
    if all(fr["lib"] is not None for fr in frames):
        return "라이브러리 프레임만 있음"
    return "자체 코드에 소스 정보 없음"


def fmt(x):
    return f'{x["file"]}:{x["line"]}'


def locate():
    check = precheck()
    si = read_siginfo()
    frames, diag = collect_frames()
    external = is_external(si)
    self_term = is_self_term(si, frames, external)
    log_path = os.environ.get("LOCATE_LOG") or None

    res = {
        "signo": si["signo"] if si else None,
        "si_code": si["code"] if si else None,
        "si_pid": si["pid"] if si else None,
        "siginfo": si is not None,
        "external": external,
        "self_term": self_term,
        "rule": None, "location": None, "func": None, "frame": None,
        "confirmed": None, "evidence": None, "path_above": None,
        "boundary": None, "boundary_func": None, "hops": 0,
        "log": log_path, "log_missing": bool(log_path) and not os.path.isfile(log_path),
        "log_nomatch": False,
        "core_truncated": core_truncated(),
        **check, **diag,
    }

    if self_term:
        # 2a. 로그 확인
        if USE_LOG and log_path and not res["log_missing"]:
            lg = log_confirm(frames, log_path)
            if lg:
                i, text, logged = lg
                res.update(rule="로그 확인", location=fmt(frames[i]), frame=i,
                           func=frames[i]["func"], confirmed=True, evidence=text,
                           log_line=logged, path_above=report_path(frames, i))
                return res
            res["log_nomatch"] = True

        # 2b. 인자 확인
        hit = find_assert(frames) if USE_BRANCH1 else None
        if hit:
            res.update(rule="assert 보고 위치", location=fmt(hit), frame=hit["frame"],
                       hops=hit["hops"], func=hit["func"], reporter=hit["reporter"],
                       confirmed=hit["confirmed"])
            return res

    # 3. 자체 코드 최상단
    p = first_user(frames)
    if p is None:
        res["rule"] = "위치 없음"
        res["reason"] = no_location_reason(frames, diag, res["core_truncated"])
        if frames:
            f0 = frames[0]
            res["frame0"] = {"func": f0["func"], "lib": f0["lib"], "pc": hex(f0["pc"])}
        return res

    res.update(rule="자체 코드 최상단", location=fmt(frames[p]), frame=p, func=frames[p]["func"])
    if USE_B1 and (self_term or is_term_request(si)):
        b = call_boundary(frames, p)
        if b is not None:
            res["boundary"] = fmt(frames[b])
            res["boundary_func"] = frames[b]["func"]
    return res


# ================= 출력 =================
SIGNAMES = {3: "SIGQUIT", 4: "SIGILL", 5: "SIGTRAP", 6: "SIGABRT", 7: "SIGBUS",
            8: "SIGFPE", 11: "SIGSEGV", 24: "SIGXCPU", 25: "SIGXFSZ", 31: "SIGSYS"}


def src_line(loc):
    try:
        file, line = loc.rsplit(":", 1)
        out = gdb.execute(f"list {file}:{line},{line}", to_string=True).strip()
    except (gdb.error, ValueError):
        return None
    if not out or "No such file" in out:  # 분석 이미지에 소스가 없는 경우
        return None
    return out.splitlines()[0]


def fn(name):
    return f"{name}()" if name else ""


def disp(loc):
    """화면 표시용: ./build/../src/x.c:10 → src/x.c:10"""
    if not loc:
        return loc
    file, sep, line = loc.rpartition(":")
    return f"{os.path.normpath(file)}{sep}{line}" if sep else os.path.normpath(loc)


def short(text, n=160):
    return text if len(text) <= n else text[:n] + " …"


def warnings(r):
    w = []
    if r.get("lib_mismatch"):
        w.append("공유 라이브러리가 크래시 당시와 다름: " + ", ".join(r["lib_mismatch"]))
    if r.get("build_id_checked") is False:
        w.append("build-id 검사 생략 (eu-unstrip 없음)")
    if r.get("core_truncated"):
        w.append("코어가 잘림 (일부 메모리 없음)")
    if r.get("bt_broken"):
        w.append("스택 unwind가 중간에 멈춤 (스택 손상 가능)")
    if r.get("siginfo") is False:
        w.append("코어에 시그널 정보 없음 (외부 종료 판별 불가)")
    if r.get("log_missing"):
        w.append(f"로그 파일 없음: {r.get('log')}")
    elif r.get("log_nomatch"):
        w.append("로그에서 스택 위치와 일치하는 보고를 찾지 못함")
    return w


def render_text(r):
    rule = r.get("rule") or ""
    if rule.startswith("실패") or rule.startswith("스크립트 오류"):
        return f"분석 실패: {rule.split(':', 1)[-1].strip()}"

    lines = []
    sig = SIGNAMES.get(r.get("signo"), f"signal {r.get('signo')}")
    if r.get("external"):
        lines.append(f"[외부 종료] PID {r.get('si_pid')}가 {sig}를 보냄. "
                     "아래는 버그 지점이 아니라 종료 순간 실행 중이던 위치임")

    if rule == "위치 없음":
        lines.append(f"크래시 위치  찾지 못함 ({r.get('reason', '')})")
        f0 = r.get("frame0")
        if f0:
            lib = os.path.basename(f0["lib"]) if f0["lib"] else "실행 파일"
            lines.append(f"  frame 0  {f0['func'] or '??'}  ({lib})  {f0['pc']}")

    elif rule == "로그 확인":                                        # 2a
        lines.append(f"감지 위치    {disp(r['location'])}   {fn(r.get('func'))}")
        s = src_line(r["location"])
        if s:
            lines.append(f"  {s}")
        lines.append("  근거      로그의 보고와 스택 프레임 위치가 일치 (확정)")
        stack_line = int(r["location"].rsplit(":", 1)[1])
        if r.get("log_line") is not None and r["log_line"] != stack_line:
            lines.append(f"            로그의 줄 {r['log_line']} = 같은 문장 (여러 줄 매크로라 스택 줄과 다름)")
        lines.append(f"  로그      {short(r.get('evidence') or '')}")
        if r.get("path_above"):
            lines.append("  보고 경로  " + " → ".join(fn(x) for x in r["path_above"]))

    elif rule == "assert 보고 위치":                                 # 2b
        label = "감지 위치  " if r.get("confirmed") else "크래시 위치"
        lines.append(f"{label}  {disp(r['location'])}   {fn(r.get('func'))}")
        s = src_line(r["location"])
        if s:
            lines.append(f"  {s}")
        tag = "확정: 스택의 프레임과 일치" if r.get("confirmed") else "추정: 일치하는 프레임 없음"
        lines.append(f"  근거      {fn(r.get('reporter'))}에 넘긴 파일·줄 ({tag})")

    else:                                                            # 3
        lines.append(f"크래시 위치  {disp(r['location'])}   {fn(r.get('func'))}")
        s = src_line(r["location"])
        if s:
            lines.append(f"  {s}")
        lines.append("  근거      라이브러리를 제외한 첫 자체 코드 프레임")
        if r.get("boundary"):
            crash_file = os.path.basename(r["location"].rsplit(":", 1)[0])
            lines.append(f"호출 위치    {disp(r['boundary'])}   {fn(r.get('boundary_func'))}")
            lines.append(f"  근거      크래시 위치의 파일({crash_file})로 들어오기 직전의 자체 코드 (추정)")
            if not r.get("external"):
                lines.append("  해석      의도적 종료라서, 크래시 위치가 오류 처리 코드이면 이 줄이 종료를 결정한 지점임")

    if r.get("signo") is not None:
        if r.get("external"):
            kind = "외부"
        elif (r.get("si_code") or 0) > 0:
            kind = "자체 종료 (abort가 다른 시그널로 바뀜, 예: PID 1)" if r.get("self_term") else "하드웨어 오류"
        else:
            kind = "자체 abort"
        lines.append(f"  시그널  {sig} ({kind})")
    for w in warnings(r):
        lines.append(f"  주의  {w}")
    return "\n".join(lines)


try:
    out = locate()
except Fail as e:
    out = {"rule": f"실패: {e}"}
except Exception as e:
    traceback.print_exc()
    out = {"rule": f"스크립트 오류: {type(e).__name__}: {e}"}

mode = os.environ.get("LOCATE_FORMAT", "text")
if mode in ("text", "both"):
    print("==== crash locator ====")
    print(render_text(out))
if mode in ("json", "both"):
    print("RESULT " + json.dumps(out, ensure_ascii=False))

