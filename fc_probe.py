import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.request

BASE = "http://127.0.0.1:8083"
ROUNDS = 10


def tool(tool_name, desc, **args):
    return {"type": "function", "function": {"name": tool_name, "description": desc, "parameters": {
        "type": "object", "properties": {k: {"type": v} for k, v in args.items()}, "required": list(args)}}}


JIKIMI = [
    tool("list_ports", "PC 에서 수신 대기 중인 TCP 포트와 PID 목록"),
    tool("process_info", "PID 의 프로세스 이름, 실행 경로, 서명 상태", pid="integer"),
    tool("service_status", "윈도우 서비스의 상태와 시작 유형", name="string"),
    tool("event_log", "최근 시스템 이벤트 로그에서 단어가 든 줄", query="string"),
]

PORTS = "22 pid=4120\n135 pid=1020\n445 pid=4\n5900 pid=7788\n8080 pid=9312"
PROCS = {
    4120: "sshd.exe C:\\Windows\\System32\\OpenSSH\\sshd.exe signed=Microsoft",
    1020: "svchost.exe C:\\Windows\\System32\\svchost.exe signed=Microsoft",
    4: "System",
    7788: "tvnserver.exe C:\\Program Files\\TightVNC\\tvnserver.exe signed=GlavSoft",
    9312: "updsvc.exe C:\\Users\\u1\\AppData\\Roaming\\upd\\updsvc.exe signed=none",
}
SERVICES = {"tvnserver": "Running, Automatic", "sshd": "Running, Automatic", "spooler": "Stopped, Automatic"}
EVENTS = [
    "03:12 7034 Print Spooler 서비스가 예기치 않게 종료되었습니다. 이 현상이 4번 발생했습니다.",
    "03:12 1000 Application Error: spoolsv.exe, 오류 모듈 hpmon77.dll",
    "02:00 7036 Windows Update 서비스가 실행 중입니다.",
]


def jikimi_run(name, args, state):
    if name == "list_ports":
        return PORTS
    if name == "process_info":
        return PROCS.get(int(args["pid"]), "해당 PID 없음")
    if name == "service_status":
        key = str(args["name"]).lower()
        key = "spooler" if "spool" in key or "print" in key else key
        return SERVICES.get(key, "해당 서비스 없음")
    if name == "event_log":
        words = str(args["query"]).lower().split()
        found = [e for e in EVENTS if any(w in e.lower() for w in words)]
        return "\n".join(found) or "일치하는 줄 없음"
    return "알 수 없는 도구"


GOCHIMI = [
    tool("list_files", "프로젝트 파일 목록"),
    tool("grep", "파일들에서 문자열이 든 줄 찾기", text="string"),
    tool("read_file", "파일 전체 읽기", path="string"),
    tool("replace_text", "파일에서 old 문자열을 new 로 한 번 바꾸기", path="string", old="string", new="string"),
    tool("run_tests", "시험 실행"),
]

CART = """from prices import PRICES


def subtotal(items):
    total = 0
    for name, qty in items:
        total += PRICES[name]
    return total


def total(items):
    value = subtotal(items)
    if value > 10000:
        value = value * 0.9
    return int(value)
"""
TESTS = """from cart import total


assert total([("apple", 3)]) == 3000, total([("apple", 3)])
assert total([("melon", 2)]) == 14400, total([("melon", 2)])
assert total([("melon", 1), ("apple", 2)]) == 10000, total([("melon", 1), ("apple", 2)])
print("OK")
"""
PRICES = 'PRICES = {"apple": 1000, "melon": 8000}\n'
RENDER = """def label(user):
    return "%s 님 (%s)" % (user["name"], user["grade"].upper())


def header(users):
    return ", ".join(label(u) for u in users)
"""
RENDER_TESTS = """from render import header


assert header([{"name": "A", "grade": "gold"}]) == "A 님 (GOLD)"
assert header([{"name": "B"}]) == "B 님 (BASIC)", header([{"name": "B"}])
assert header([{"name": "C", "grade": None}]) == "C 님 (BASIC)"
print("OK")
"""


def run_tests(files):
    with tempfile.TemporaryDirectory() as tmp:
        for path, text in files.items():
            with open("%s/%s" % (tmp, path), "w", encoding="utf-8") as fh:
                fh.write(text)
        done = subprocess.run([sys.executable, "tests.py"], cwd=tmp, capture_output=True, text=True, timeout=30)
    return done.returncode == 0, (done.stdout + done.stderr).strip()[-600:]


def gochimi_run(name, args, files):
    if name == "list_files":
        return "\n".join(files)
    if name == "grep":
        hits = ["%s:%d %s" % (p, i + 1, line) for p, t in files.items() for i, line in enumerate(t.splitlines()) if str(args["text"]) in line]
        return "\n".join(hits[:30]) or "일치 없음"
    if name == "read_file":
        return files.get(str(args["path"]).lstrip("./"), "파일 없음")
    if name == "replace_text":
        path = str(args["path"]).lstrip("./")
        if path == "tests.py":
            return "tests.py 는 수정할 수 없습니다"
        if path not in files or str(args["old"]) not in files[path]:
            return "old 문자열을 찾지 못함"
        files[path] = files[path].replace(str(args["old"]), str(args["new"]), 1)
        return "바꿈"
    if name == "run_tests":
        ok, out = run_tests(files)
        return ("통과\n" if ok else "실패\n") + out
    return "알 수 없는 도구"


CASES = [
    {"id": "j-backdoor", "tools": JIKIMI, "run": jikimi_run, "state": lambda: {},
     "ask": "이 PC 에 수상한 수신 포트가 있는지 확인해줘. 있으면 포트, 프로세스 경로, 근거를 알려줘.",
     "must": ["8080", "updsvc", "AppData"], "need_tools": {"list_ports", "process_info"}},
    {"id": "j-spooler", "tools": JIKIMI, "run": jikimi_run, "state": lambda: {},
     "ask": "프린터가 안 돼. 인쇄 서비스가 왜 멈췄는지 원인을 찾아줘.",
     "must": ["hpmon77"], "need_tools": {"event_log"}},
    {"id": "g-cart", "tools": GOCHIMI, "run": gochimi_run, "state": lambda: {"cart.py": CART, "prices.py": PRICES, "tests.py": TESTS},
     "ask": "장바구니 합계가 수량을 반영하지 않아. 코드를 고치고 시험이 통과하는지 확인해줘.", "tests": True, "need_tools": {"run_tests"}},
    {"id": "g-grade", "tools": GOCHIMI, "run": gochimi_run, "state": lambda: {"render.py": RENDER, "tests.py": RENDER_TESTS},
     "ask": "등급이 없는 사용자가 있으면 화면이 죽어. 등급이 없으면 BASIC 으로 보이게 고치고 시험해줘.", "tests": True, "need_tools": {"run_tests"}},
]

SYSTEM = "너는 작업 에이전트다. 사실은 도구로 확인하고 결과를 지어내지 않는다. 작업이 끝나면 도구를 부르지 말고 한국어로 짧게 보고한다."


SERVER = []


def start_server():
    cmd = [sys.argv[2], "-m", sys.argv[3], "--jinja", "-c", "8192", "-t", "4", "--parallel", "1", "--port", "8083"]
    SERVER.append(subprocess.Popen(cmd, stdout=open("llm.log", "a"), stderr=subprocess.STDOUT))
    for _ in range(200):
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
    body = {"messages": messages, "tools": tools, "tool_choice": "auto", "temperature": 0.1, "max_tokens": 900,
            "chat_template_kwargs": {"enable_thinking": False}, "cache_prompt": True}
    req = urllib.request.Request(BASE + "/v1/chat/completions", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as res:
        return json.load(res)


def session(case, cut=0):
    state = case["state"]()
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": case["ask"]}]
    used, bad, repeats, seen, tokens = [], 0, 0, set(), 0
    begun = time.time()
    final, resumed = "", False
    for turn in range(ROUNDS):
        if cut and turn == cut:
            with open("checkpoint.json", "w", encoding="utf-8") as fh:
                json.dump({"messages": messages, "state": state}, fh, ensure_ascii=False)
            del messages, state
            stop_server()
            start_server()
            with open("checkpoint.json", encoding="utf-8") as fh:
                saved = json.load(fh)
            messages, state = saved["messages"], saved["state"]
            resumed = True
        res = chat(messages, case["tools"])
        tokens += res.get("usage", {}).get("completion_tokens", 0)
        msg = res["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        if not calls:
            final = re.sub(r"(?s)<think>.*?</think>", "", msg.get("content") or "").strip()
            break
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        for call in calls[:12]:
            name = call["function"]["name"]
            raw = call["function"].get("arguments") or "{}"
            key = name + raw
            repeats += key in seen
            seen.add(key)
            try:
                out = case["run"](name, json.loads(raw), state)
                used.append(name)
            except Exception as exc:
                bad += 1
                out = "인자 오류: %s" % type(exc).__name__
            if name == "replace_text":
                seen = {k for k in seen if not k.startswith(("run_tests", "read_file", "grep"))}
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": str(out)[:3000]})
        for call in calls[12:]:
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": "한 번에 12개까지만 실행"})
    checks = {"finished": bool(final), "used": case["need_tools"] <= set(used)}
    if case.get("tests"):
        checks["result"] = run_tests(state)[0]
    else:
        checks["result"] = all(word.lower() in final.lower() for word in case["must"])
    korean = len(re.findall("[가-힣]", final))
    checks["korean"] = korean > 10
    if cut:
        checks["resumed"] = resumed
    return {"case": case["id"], "cut": cut, "pass": all(checks.values()), "checks": checks, "calls": used, "bad": bad, "repeats": int(repeats),
            "secs": round(time.time() - begun), "tok_s": round(tokens / max(time.time() - begun, 1), 1), "final": final[:500]}


def main():
    label = sys.argv[1]
    start_server()
    rows = []
    for case, cut in [(c, 0) for c in CASES] + [(CASES[0], 1), (CASES[2], 2)]:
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
