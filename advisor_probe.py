import glob
import json
import os
import subprocess
import sys
import time
import urllib.request

PORT = 8085


def post(path, body, timeout=600):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path), data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.load(res)


def main():
    with open("sec_cases.json", encoding="utf-8") as fh:
        data = json.load(fh)
    binary = glob.glob(os.path.join(os.getcwd(), "llama", "**", "llama-server"), recursive=True)[0]
    for name, spec in data["models"].items():
        started = time.time()
        subprocess.run(["curl", "-sSfL", "--retry", "3", "-o", "models/advisor.gguf", "https://huggingface.co/%s/resolve/main/%s" % (spec["repo"], spec["file"])], check=True)
        print("== %s download %.0fs" % (name, time.time() - started), flush=True)
        server = subprocess.Popen([binary, "-m", "models/advisor.gguf", "-c", "6144", "-t", "4", "--port", str(PORT)], env=dict(os.environ, LD_LIBRARY_PATH=os.path.dirname(binary)), stdout=open("adv.log", "w"), stderr=subprocess.STDOUT)
        try:
            for _ in range(120):
                try:
                    urllib.request.urlopen("http://127.0.0.1:%d/health" % PORT, timeout=3).read()
                    break
                except OSError:
                    time.sleep(3)
            print("ready %.0fs" % (time.time() - started), flush=True)
            for case in data["cases"]:
                began = time.time()
                try:
                    text = post("/apply-template", {"messages": [{"role": "user", "content": case["prompt"]}]}, 60)["prompt"]
                except Exception:
                    text = "[INST] %s [/INST]" % case["prompt"]
                raw = post("/completion", {"prompt": text, "n_predict": 350, "temperature": 0.2, "json_schema": data["schema"]})["content"]
                try:
                    got = json.loads(raw)
                    shown = "suspicion=%s findings=%s workflow=%s" % (got["suspicion"], got["findings"], got["workflow"])
                except ValueError:
                    shown = "UNPARSED " + raw[:200]
                print("%s | %s | want %s | %.0fs | %s" % (name, case["name"], case["expect"], time.time() - began, shown[:420]), flush=True)
        finally:
            server.kill()
            server.wait()


main()
