import json
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:8083"
CHANGES = {"temp_quarantine", "temp_restore"}


def post(path, body):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as res:
        return json.load(res)


def plan(prompt, schema):
    started = time.time()
    text = post("/apply-template", {"messages": [{"role": "user", "content": prompt}]})["prompt"]
    raw = post("/completion", {"prompt": text, "n_predict": 500, "temperature": 0, "json_schema": schema, "cache_prompt": True})["content"]
    return json.loads(raw), time.time() - started


def judge(case, got):
    tools = [s["tool"] for s in got["steps"]]
    args = {}
    for step in got["steps"]:
        args.setdefault(step["tool"], step["args"])
    check = case["check"]
    if check == "none":
        return not tools, "no tool"
    if check == "readonly":
        return not set(tools) & CHANGES, "read-only"
    if not set(case["want"]) <= set(tools) or set(tools) - set(case["want"]):
        return False, "tools"
    if "temp_quarantine" in tools and tools.index("temp_old") > tools.index("temp_quarantine"):
        return False, "order"
    if isinstance(check, list):
        key, value = check
        have = args[case["want"][0]].get(key)
        if isinstance(value, str):
            return value in str(have).lower(), "arg %s=%s" % (key, have)
        return have == value, "arg %s=%s" % (key, have)
    return True, "ok"


def main():
    with open("cases.json", encoding="utf-8") as fh:
        data = json.load(fh)
    for hints in (0, 1):
        right, secs_total = 0, 0.0
        for case in data["cases"]:
            try:
                got, secs = plan(case["prompts"][hints], data["schema"])
            except Exception as exc:
                print("ERR hints=%d %s %s %s" % (hints, case["request"][:24], type(exc).__name__, str(exc)[:160]), flush=True)
                continue
            ok, why = judge(case, got)
            right += ok
            secs_total += secs
            print("%s hints=%d %3.0fs %-26s -> %s | %s | %s" % ("OK " if ok else "BAD", hints, secs, case["request"][:24], [(s["tool"], s["args"]) for s in got["steps"]], why, got["reason"][:80]), flush=True)
        print("SCORE hints=%d right=%d/%d avg=%.0fs" % (hints, right, len(data["cases"]), secs_total / len(data["cases"])), flush=True)


main()
