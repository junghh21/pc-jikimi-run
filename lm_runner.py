import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import websocket

PORT = 8083
BASE = "http://127.0.0.1:%d" % PORT
RELAY = os.environ.get("LM_RELAY_URL", "wss://nucbox.okkjc.co.kr/lmrelay/agent")
IDLE_S = int(os.environ.get("LM_IDLE_S", "1800"))
LIFE_S = int(os.environ.get("LM_LIFE_S", str(340 * 60)))
PING_S = 20
HF = "https://huggingface.co/%s/resolve/main/%s"
MODELS = {
    "qwen4-35b-a3b": {"repo": "unsloth/Qwen4-35B-A3B-GGUF", "files": ["UD-IQ2_XXS/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf", "UD-IQ2_XXS/Qwen4-35B-A3B-UD-IQ2_XXS-00002-of-00002.gguf"], "ctx": 12288, "args": ["--load-mode", "mmap", "--lazy-mode", "on", "-ot", "per_layer_token_embd=CPU", "--no-warmup"]},
    "qwen3.5-9b": {"repo": "unsloth/Qwen3.5-9B-GGUF", "files": ["Qwen3.5-9B-Q4_K_M.gguf"], "ctx": 16384, "args": []},
    "smolswarm-9b": {"repo": "HuggingFaceSwarms/SmolSwarm-9B-GGUF", "files": ["SmolSwarm-9B-Q4_K_M.gguf"], "ctx": 16384, "args": []},
    "qwen3.8-9b-distill": {"repo": "empero-ai/Qwen3.8-9B-Distill-GGUF", "files": ["Qwen3.8-9B-Q4_K_M.gguf"], "ctx": 16384, "args": []},
    "qwen3.5-4b": {"repo": "unsloth/Qwen3.5-4B-GGUF", "files": ["Qwen3.5-4B-Q4_K_M.gguf"], "ctx": 16384, "args": []},
}


def token(wid, key):
    return hmac.new(key.encode("utf8"), wid.encode("utf8"), hashlib.sha256).hexdigest()[:48]


def download(spec):
    os.makedirs("models", exist_ok=True)
    paths = []
    for name in spec["files"]:
        path = os.path.join("models", os.path.basename(name))
        subprocess.run(["curl", "-sSfL", "--retry", "3", "-o", path, HF % (spec["repo"], name)], check=True)
        paths.append(path)
    return paths[0]


def serve(spec, path, binary):
    cmd = [binary, "-m", path, "--host", "127.0.0.1", "--port", str(PORT), "-c", str(spec["ctx"]), "-t", str(os.cpu_count() or 4), "--jinja", "--parallel", "1"] + spec["args"]
    proc = subprocess.Popen(cmd, stdout=open("llm.log", "w"), stderr=subprocess.STDOUT)
    for _ in range(900):
        if proc.poll() is not None:
            raise RuntimeError("llama-server exited %s" % proc.returncode)
        try:
            urllib.request.urlopen(BASE + "/health", timeout=3).read()
            return proc
        except OSError:
            time.sleep(2)
    raise RuntimeError("llama-server did not start")


def local(path, body):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode("utf8"), headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=2400) as res:
            return res.status, json.load(res), None
    except urllib.error.HTTPError as exc:
        return exc.code, None, exc.read().decode("utf8", "replace")[:300]
    except (OSError, ValueError) as exc:
        return 0, None, "%s: %s" % (type(exc).__name__, str(exc)[:200])


class Agent:
    def __init__(self, wid, key, hello):
        self.url = "%s?id=%s&token=%s" % (RELAY, wid, token(wid, key))
        self.hello = hello
        self.lock = threading.Lock()
        self.ws = None
        self.busy = 0
        self.last = time.time()
        self.stop = False

    def send(self, msg):
        with self.lock:
            self.ws.send(json.dumps(msg))

    def answer(self, msg):
        status, body, error = local(msg.get("path") or "/v1/chat/completions", msg.get("body"))
        usage = (body or {}).get("usage") or {}
        print("request %s status %s in %s out %s" % (msg.get("req"), status, usage.get("prompt_tokens"), usage.get("completion_tokens")), flush=True)
        try:
            self.send({"type": "res", "req": msg.get("req"), "status": status, "body": body, "error": error})
        except Exception as exc:
            print("reply lost: %s" % type(exc).__name__, flush=True)
        self.busy -= 1
        self.last = time.time()

    def connect(self):
        self.ws = websocket.create_connection(self.url, timeout=PING_S, header=["User-Agent: Mozilla/5.0 lm-runner"])
        self.send(dict(self.hello, type="hello"))

    def run(self, until):
        failures = 0
        pinged = 0
        while not self.stop and time.time() < until:
            if not self.busy and time.time() - self.last > IDLE_S:
                print("idle, leaving", flush=True)
                return
            try:
                if self.ws is None:
                    self.connect()
                    failures = 0
                    print("connected", flush=True)
                if time.time() - pinged > PING_S:
                    pinged = time.time()
                    self.send({"type": "ping"})
                msg = json.loads(self.ws.recv() or "{}")
                if msg.get("type") != "req":
                    continue
                if msg.get("path") == "/stop":
                    self.send({"type": "res", "req": msg.get("req"), "status": 200, "body": {"ok": True}})
                    self.stop = True
                    continue
                self.busy += 1
                threading.Thread(target=self.answer, args=(msg,), daemon=True).start()
            except websocket.WebSocketTimeoutException:
                continue
            except Exception as exc:
                failures += 1
                print("relay connection: %s" % type(exc).__name__, flush=True)
                self.ws = None
                if failures > 30:
                    raise SystemExit("cannot reach the relay")
                time.sleep(min(30, 2 * failures))


def main():
    wid, model, binary = os.environ["LM_WID"], os.environ["LM_MODEL"], sys.argv[1]
    key = os.environ["RUNNER_RELAY_KEY"]
    spec = MODELS[model]
    began = time.time()
    proc = serve(spec, download(spec), binary)
    hello = {"model": model, "venue": "actions", "device": "cpu", "ready": True, "sticky": True, "ctx": spec["ctx"], "load_s": round(time.time() - began, 1), "started": began}
    try:
        Agent(wid, key, hello).run(began + LIFE_S)
    finally:
        proc.kill()


if __name__ == "__main__":
    main()
