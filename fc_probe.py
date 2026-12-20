import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8083"
ROUNDS = 12
BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")


def tool(tool_name, desc, **args):
    return {"type": "function", "function": {"name": tool_name, "description": desc, "parameters": {
        "type": "object", "properties": {k: {"type": v} for k, v in args.items()}, "required": list(args)}}}


TOOLS = [
    tool("run_bash", "작업 폴더에서 bash 명령이나 스크립트를 실행하고 출력과 종료 코드를 돌려준다", command="string"),
    tool("run_powershell", "작업 폴더에서 PowerShell(pwsh) 스크립트를 실행하고 출력과 종료 코드를 돌려준다", script="string"),
    tool("write_file", "작업 폴더의 파일을 통째로 쓴다", path="string", content="string"),
]


def sh(cmd, cwd, timeout=30):
    env = {"PATH": BIN + os.pathsep + os.environ.get("PATH", ""), "HOME": cwd, "LANG": "C.UTF-8"}
    try:
        done = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, "시간 초과"
    return done.returncode, (done.stdout + done.stderr).strip()


def run_tool(name, args, work):
    if name == "write_file":
        path = os.path.normpath(os.path.join(work, str(args["path"])))
        if not path.startswith(work):
            return "작업 폴더 밖에는 쓸 수 없음"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(str(args["content"]))
        return "저장함"
    if name == "run_bash":
        code, out = sh(["bash", "-c", str(args["command"])], work)
    elif name == "run_powershell":
        code, out = sh(["pwsh", "-NoProfile", "-NonInteractive", "-Command", str(args["script"])], work)
    else:
        return "알 수 없는 도구"
    return "exit %d\n%s" % (code, out[-2500:])


def put(work, path, text):
    path = os.path.join(work, path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def get(work, path):
    try:
        with open(os.path.join(work, path), encoding="utf-8-sig", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def setup_log(work):
    lines = []
    for ip, bad, good in (("10.0.0.7", 9, 1), ("10.0.0.9", 14, 0), ("10.0.0.3", 2, 40), ("10.0.0.12", 11, 3)):
        lines += ['%s - - [20/Dec] "POST /login HTTP/1.1" 401 12' % ip] * bad + ['%s - - [20/Dec] "GET /item/401 HTTP/1.1" 200 401' % ip] * good
    put(work, "logs/access.log", "\n".join(sorted(lines, key=lambda x: (x[-6:], x))) + "\n")


def check_log(work):
    return [x.split() for x in get(work, "answer.txt").split("\n") if x.strip()] == [["10.0.0.9", "14"], ["10.0.0.12", "11"], ["10.0.0.7", "9"]]


BACKUP = """#!/usr/bin/env bash
src=$1
dst=$2
for f in $(ls $src/*.txt); do
  cp $f $dst
done
echo "copied $(ls $dst | wc -l) files"
"""


def setup_backup(work):
    put(work, "backup.sh", BACKUP)
    put(work, "docs/a b.txt", "one\n")
    put(work, "docs/c.txt", "two\n")


def check_backup(work):
    test = os.path.join(work, ".check")
    put(test, "my src/x y.txt", "1")
    put(test, "my src/*star.txt", "2")
    put(test, "my src/z.txt", "3")
    put(test, "my src/no.md", "4")
    code, _ = sh(["bash", os.path.join(work, "backup.sh"), "my src", "new out"], test)
    out = os.path.join(test, "new out")
    return code == 0 and os.path.isdir(out) and sorted(os.listdir(out)) == ["*star.txt", "x y.txt", "z.txt"]


SCHEDULE = """def merge(ranges):
    ranges.sort()
    out = [ranges[0]]
    for start, end in ranges[1:]:
        if start < out[-1][1]:
            out[-1] = (out[-1][0], end)
        else:
            out.append((start, end))
    return out
"""


def setup_merge(work):
    put(work, "schedule.py", SCHEDULE)
    put(work, "test_schedule.py", "from schedule import merge\n\nassert merge([(1, 3), (2, 4)]) == [(1, 4)]\nassert merge([(1, 10), (2, 3)]) == [(1, 10)], merge([(1, 10), (2, 3)])\nprint('OK')\n")


def check_merge(work):
    put(work, ".hidden.py", "from schedule import merge\n"
        "assert merge([]) == []\n"
        "assert merge([(5, 6), (1, 2), (2, 3)]) == [(1, 3), (5, 6)]\n"
        "assert merge([(1, 10), (2, 3), (4, 12)]) == [(1, 12)]\n"
        "data = [(3, 4), (1, 2)]\nmerge(data)\n")
    return sh([sys.executable, ".hidden.py"], work)[0] == 0


def setup_dups(work):
    for path, text in (("data/a.bin", "alpha" * 50), ("data/sub/b.bin", "alpha" * 50), ("data/c.bin", "beta" * 50),
                       ("data/sub/deep/d e.bin", "beta" * 50), ("data/f.bin", "gamma" * 50), ("data/g.bin", "delta" * 40 + "epsil" * 10)):
        put(work, path, text)


def check_dups(work):
    groups = []
    for line in get(work, "dups.txt").replace("\\", "/").split("\n"):
        names = sorted(n for n in ("a.bin", "b.bin", "c.bin", "d e.bin", "f.bin", "g.bin") if n in line)
        if names:
            groups.append(names)
    return sorted(groups) == [["a.bin", "b.bin"], ["c.bin", "d e.bin"]]


def setup_sales(work):
    put(work, "sales.csv", 'name,dept,amount,status\n"Kim, A",ops,1200,paid\nLee,dev,300,paid\n"Park, B",ops,500,void\nChoi,dev,"1,050",paid\nJung,hr,70,paid\nHan,ops,30,paid\n')


def check_sales(work):
    try:
        return json.loads(get(work, "totals.json")) == {"ops": 1230, "dev": 1350, "hr": 70}
    except ValueError:
        return False


def setup_ps(work):
    for i, (name, size, age) in enumerate((("old1.log", 10, 40), ("old 2.log", 20, 31), ("new.log", 30, 2), ("sub/old3.log", 40, 90), ("keep.txt", 50, 90))):
        put(work, "logs/" + name, "x" * size)
        stamp = time.time() - age * 86400
        os.utime(os.path.join(work, "logs", name), (stamp, stamp))


def check_ps(work):
    base = os.path.join(work, "logs")
    left = sorted(os.path.relpath(os.path.join(d, f), base).replace("\\", "/") for d, _, fs in os.walk(base) for f in fs)
    moved = sorted(f for d, _, fs in os.walk(os.path.join(work, "archive")) for f in fs)
    return left == ["keep.txt", "new.log"] and moved == ["old 2.log", "old1.log", "old3.log"]


def wa_used(work, *wanted):
    log = get(work, ".wa_log")
    return all(w in log for w in wanted)


def setup_shop(work):
    put(work, "shop/__init__.py", "")
    put(work, "shop/config.py", "TAX_PERCENT = 10\nFREE_SHIPPING_FROM = 50000\nSHIPPING = 3000\n")
    put(work, "shop/price.py", "from shop.config import TAX_PERCENT\n\n\ndef with_tax(amount):\n    return amount + amount * TAX_PERCENT // 100\n")
    put(work, "shop/order.py", "from shop.config import FREE_SHIPPING_FROM, SHIPPING\nfrom shop.price import with_tax\n\n\ndef total(amounts):\n    subtotal = sum(amounts)\n    fee = 0 if subtotal > FREE_SHIPPING_FROM else SHIPPING\n    return with_tax(subtotal + fee)\n")


def check_shop(work):
    put(work, ".hidden.py", "from shop.order import total\nassert total([50000]) == 55000\nassert total([1000]) == 4400\nassert total([30000, 30000]) == 66000\n"
        "assert total([49999]) == 58298\n")
    return sh([sys.executable, ".hidden.py"], work)[0] == 0 and wa_used(work, "code patch")


def setup_queue(work):
    put(work, "queue.json", '{"name": "jobs", "retry_limit": 7, "visibility_timeout": 30}\n')


def check_queue(work):
    try:
        got = json.loads(get(work, "queue.json"))
    except ValueError:
        return False
    return got == {"name": "jobs", "max_retries": 7, "visibility_timeout": 45} and wa_used(work, "search", "read")


CASES = [
    {"id": "bash-log", "setup": setup_log, "check": check_log,
     "ask": "logs/access.log 에서 HTTP 상태 코드가 401 인 요청을 IP 별로 세어, 많은 순 상위 3개를 answer.txt 에 'IP 횟수' 형식 세 줄로 저장해."},
    {"id": "bash-fix", "setup": setup_backup, "check": check_backup,
     "ask": "bash backup.sh docs out 이 실패해. backup.sh 를 고쳐. 첫 인자 폴더의 .txt 를 둘째 인자 폴더(없으면 만들기)로 복사해야 하고 이름에 공백이나 특수문자가 있어도 돼야 해."},
    {"id": "py-debug", "setup": setup_merge, "check": check_merge,
     "ask": "python3 test_schedule.py 가 실패해. schedule.py 의 merge 를 고쳐. 겹치거나 맞닿은 구간은 합치고, 빈 목록이면 빈 목록을 돌려줘야 해."},
    {"id": "find-dups", "setup": setup_dups, "check": check_dups,
     "ask": "data 폴더(하위 포함)에서 내용이 완전히 같은 파일들을 찾아 dups.txt 에 저장해. 한 줄에 한 묶음씩, 같은 파일 경로를 공백이 아닌 ' | ' 로 구분해."},
    {"id": "py-csv", "setup": setup_sales, "check": check_sales,
     "ask": "sales.csv 에서 status 가 paid 인 금액을 부서별로 합해 totals.json 에 {\"부서\": 합계숫자} 형식으로 저장해."},
    {"id": "pwsh-archive", "setup": setup_ps, "check": check_ps,
     "ask": "PowerShell 로, logs 폴더(하위 포함)에서 수정한 지 30일이 지난 .log 파일만 archive 폴더로 옮겨. 다른 파일은 그대로 둬."},
    {"id": "wa-code", "setup": setup_shop, "check": check_shop,
     "ask": "shop 패키지에서 주문 금액이 정확히 50000 일 때도 배송비가 붙어. FREE_SHIPPING_FROM 이상이면 무료여야 해. wa CLI(사용법은 wa --help)로 코드를 찾고 wa code patch 로 고친 뒤 wa code verify 로 확인해."},
    {"id": "wa-web", "setup": setup_queue, "check": check_queue,
     "ask": "queue.json 은 fastqueue 설정이야. wa CLI(사용법은 wa --help)로 검색하고 본문을 읽어 최신 안정 버전에 맞게 queue.json 을 고쳐. 재시도 횟수 값은 유지해."},
]

SOLVE = {
    "bash-log": "grep -E '\" 401 ' logs/access.log | awk '{print $1}' | sort | uniq -c | sort -rn | head -3 | awk '{print $2, $1}' > answer.txt",
    "bash-fix": "printf '%s\\n' 'mkdir -p \"$2\"' 'for f in \"$1\"/*.txt; do cp -- \"$f\" \"$2\"/; done' > backup.sh",
    "py-debug": "printf '%s\\n' 'def merge(r):' '    out=[]' '    for s,e in sorted(r):' '        if out and s<=out[-1][1]: out[-1]=(out[-1][0],max(out[-1][1],e))' '        else: out.append((s,e))' '    return out' > schedule.py",
    "find-dups": "printf '%s\\n' 'data/a.bin | data/sub/b.bin' 'data/c.bin | data/sub/deep/d e.bin' > dups.txt",
    "py-csv": "echo '{\"ops\":1230,\"dev\":1350,\"hr\":70}' > totals.json",
    "wa-code": "printf '%s\\n' '<<<<<<< SEARCH' 'subtotal > FREE' '=======' 'subtotal >= FREE' '>>>>>>> REPLACE' > p.txt; wa code patch shop/order.py --patch-file p.txt",
    "wa-web": "wa search fastqueue >/dev/null; wa read https://docs.fastqueue.dev/releases/3.2 >/dev/null; echo '{\"name\":\"jobs\",\"max_retries\":7,\"visibility_timeout\":45}' > queue.json",
    "pwsh-archive": "mkdir -p archive; mv logs/old1.log 'logs/old 2.log' logs/sub/old3.log archive/",
}


def fresh(case):
    work = tempfile.mkdtemp()
    case["setup"](work)
    return work


def selftest():
    for case in CASES:
        work = fresh(case)
        before = case["check"](work)
        sh(["bash", "-c", SOLVE[case["id"]]], work)
        after = case["check"](work)
        if before or not after:
            sys.exit("selftest failed %s before=%s after=%s" % (case["id"], before, after))
    print("selftest ok", flush=True)


SYSTEM = ("너는 리눅스 작업 폴더에서 일하는 코딩 에이전트다. bash, pwsh, python3 를 쓸 수 있다. 먼저 파일을 확인하고, "
          "코드를 짜서 실행한 뒤 결과를 검증해라. 결과를 지어내지 마라. 작업이 끝나면 도구를 부르지 말고 한국어로 짧게 보고해라.")


SERVER = []


def start_server():
    cmd = [sys.argv[2], "-m", sys.argv[3], "--jinja", "-c", "8192", "-t", "4", "--parallel", "1", "--port", "8083"] + os.environ.get("SERVER_ARGS", "").split()
    SERVER.append(subprocess.Popen(cmd, stdout=open("llm.log", "a"), stderr=subprocess.STDOUT))
    for _ in range(900):
        try:
            urllib.request.urlopen(BASE + "/health", timeout=3).read()
            return
        except OSError:
            time.sleep(2)
    raise RuntimeError("llama-server did not start")


def stop_server():
    proc = SERVER.pop()
    proc.kill()
    proc.wait()


def chat(messages, tools):
    body = {"messages": messages, "tools": tools, "tool_choice": "auto", "temperature": 0.1, "max_tokens": 1200,
            "chat_template_kwargs": {"enable_thinking": False}, "cache_prompt": True}
    req = urllib.request.Request(BASE + "/v1/chat/completions", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=3600) as res:
        return json.load(res)


def session(case, cut=0):
    work = fresh(case)
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": case["ask"]}]
    used, bad, errors, tokens, failed_runs = [], 0, 0, 0, 0
    begun = time.time()
    final, resumed = "", False
    for turn in range(ROUNDS):
        if cut and turn == cut:
            put(work, ".checkpoint.json", json.dumps({"messages": messages}, ensure_ascii=False))
            del messages
            stop_server()
            start_server()
            messages = json.loads(get(work, ".checkpoint.json"))["messages"]
            resumed = True
        try:
            res = chat(messages, TOOLS)
        except urllib.error.HTTPError as exc:
            errors += 1
            if errors > 2:
                final = "HTTP %d %s" % (exc.code, exc.read()[:150].decode("utf-8", "replace"))
                break
            continue
        tokens += res.get("usage", {}).get("completion_tokens", 0)
        msg = res["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        if not calls:
            final = re.sub(r"(?s)<think>.*?</think>", "", msg.get("content") or "").strip()
            break
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        for call in calls:
            name = call["function"]["name"]
            try:
                out = run_tool(name, json.loads(call["function"].get("arguments") or "{}"), work)
                used.append(name)
                failed_runs += out.startswith("exit ") and not out.startswith("exit 0")
            except Exception as exc:
                bad += 1
                out = "인자 오류: %s" % type(exc).__name__
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": str(out)[:3000]})
    ok = case["check"](work)
    row = {"case": case["id"], "cut": cut, "pass": bool(ok and (resumed or not cut)), "reported": bool(final), "calls": len(used), "bad": bad,
           "failed_runs": int(failed_runs), "http_errors": errors, "secs": round(time.time() - begun), "tok_s": round(tokens / max(time.time() - begun, 1), 1)}
    if cut:
        row["resumed"] = resumed
    if not ok:
        row["final"] = final[:220]
        row["tools"] = used[:8]
    return row


def main():
    label = sys.argv[1]
    selftest()
    start_server()
    rows = []
    by_id = {c["id"]: c for c in CASES}
    wanted = [x for x in os.environ.get("ONLY_CASES", "").split(",") if x]
    plan = [(c, 0) for c in CASES] + [(by_id["bash-fix"], 2), (by_id["py-debug"], 2), (by_id["wa-code"], 3)]
    for case, cut in [(c, k) for c, k in plan if not wanted or c["id"] in wanted]:
        try:
            row = session(case, cut)
        except Exception as exc:
            detail = exc.read()[:200].decode("utf-8", "replace") if hasattr(exc, "read") else str(exc)[:200]
            row = {"case": case["id"], "cut": cut, "pass": False, "error": "%s %s" % (type(exc).__name__, detail)}
        rows.append(row)
        print("RESULT " + json.dumps(dict(row, model=label), ensure_ascii=False), flush=True)
    print("TOTAL %s %d/%d" % (label, sum(r["pass"] for r in rows), len(rows)), flush=True)
    stop_server()


main()
