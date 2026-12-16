import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

API = os.environ.get("WA_URL", "https://nucbox.okkjc.co.kr/v9/wa").rstrip("/") + "/jikimi/api/hosts"
TOOL_URL = os.environ.get("TOOL_URL", "http://127.0.0.1:8081/v1/chat/completions")
GUI_URL = os.environ.get("GUI_URL", "http://127.0.0.1:8082/v1/chat/completions")
GOAL = "Check this PC: free disk space, the processes using the most memory, and the size of the temp folder. Then finish with write_report."
MAX_STEPS = 8
XLAM_SYSTEM = """You are a helpful assistant that can use tools. You are developed by Salesforce xLAM team.
You have access to a set of tools. When using tools, make calls in a single JSON array:

[{"name": "tool_call_name", "arguments": {"name1": "value1", "name2": "value2"}}, ... (additional parallel tool calls as needed)]

If no tool is suitable, state that explicitly. If the user's input lacks required parameters, ask for clarification. Do not interpret or respond until tool results are returned. Once they are available, process them or make additional calls if needed. For tasks that don't require tools, such as casual conversation or general advice, respond directly in plain text. The available tools are:

"""
GUI_TRIES = 3
WIDTH, HEIGHT = 532, 364
ORIGIN = [0, 0]
CHUNK = 10000
TRACE = []

TOOLS = {
    "disk_free": {"description": "Free and total space of every local disk", "parameters": {}, "script": "Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | ForEach-Object { '{0} free {1:N1} GB of {2:N1} GB' -f $_.DeviceID, ($_.FreeSpace/1GB), ($_.Size/1GB) }"},
    "memory_top": {"description": "Processes using the most memory", "parameters": {"count": {"type": "integer", "description": "how many processes, 1 to 10"}}, "script": "Get-Process | Group-Object Name | ForEach-Object { [pscustomobject]@{n=$_.Name; m=($_.Group | Measure-Object WorkingSet64 -Sum).Sum} } | Sort-Object m -Descending | Select-Object -First __COUNT__ | ForEach-Object { '{0} {1:N0} MB' -f $_.n, ($_.m/1MB) }"},
    "temp_size": {"description": "Total size of the user temp folder", "parameters": {}, "script": "$s = (Get-ChildItem $env:TEMP -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum; 'temp folder {0:N0} MB' -f ($s/1MB)"},
    "write_report": {"description": "Write the report from everything observed so far. Call this last.", "parameters": {}, "script": ""},
}

NATIVE = r"""$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class W {
  [StructLayout(LayoutKind.Sequential)] public struct P { public int X; public int Y; }
  [StructLayout(LayoutKind.Sequential)] public struct R { public int L; public int T; public int Ri; public int B; }
  [DllImport("dwmapi.dll")] public static extern int DwmGetWindowAttribute(IntPtr h, int a, out R r, int size);
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(P p);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint x, uint y, uint d, UIntPtr e);
}
'@
[void][W]::SetProcessDPIAware()
$dir = Join-Path $env:USERPROFILE '.jikimi\run_reports'
New-Item -ItemType Directory -Force $dir | Out-Null
"""


def key():
    return os.environ["WA_KEY"]


def http(url, body=None, headers=None, timeout=90):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers=dict({"Content-Type": "application/json", "User-Agent": "pc-jikimi-run"}, **(headers or {})))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.load(res)
    except urllib.error.HTTPError as exc:
        if url in (TOOL_URL, GUI_URL):
            say("model server %d: %s" % (exc.code, exc.read()[:300].decode("utf-8", "replace")))
        raise


def say(text):
    print(time.strftime("%H:%M:%S"), text, flush=True)


def relay(scripts, wait=180):
    host = os.environ["PC_HOST"]
    auth = {"Authorization": "Bearer " + key()}
    steps = [{"kind": "powershell", "shell": "powershell", "command": s, "timeout": 120} for s in scripts]
    for attempt in range(3):
        try:
            row = http("%s/%s/commands" % (API, host), {"kind": "relay_exec", "params": {"steps": steps}}, auth)
            break
        except urllib.error.HTTPError as exc:
            say("pc command post %d: %s" % (exc.code, exc.read()[:200].decode("utf-8", "replace")))
            if attempt == 2:
                raise
            time.sleep(5)
    end = time.time() + wait
    while time.time() < end:
        time.sleep(2)
        try:
            rows = http("%s/%s/commands?limit=20" % (API, host), None, auth)
        except (urllib.error.URLError, TimeoutError):
            continue
        got = next((r for r in rows if r.get("id") == row["id"]), None)
        if got and got.get("state") not in ("queued", "sent", "pending", "approved", "running", None):
            result = got.get("result") or {}
            output = result.get("output") or {}
            parts = re.findall(r"\[[^\]\n]+\] [^\n]*-> (OK|FAIL|BLOCKED)\n(.*?)(?:\n\[exit -?\d+\]|(?=\n\[shell)|\Z)", output.get("text") or "", re.S)
            if got.get("state") != "done" or not parts:
                raise RuntimeError("pc command %s: %s %s" % (got.get("state"), result.get("error"), str(output)[:300]))
            return [(flag == "OK", body.strip()) for flag, body in parts]
    raise RuntimeError("pc command timed out")


def pc(script, wait=180):
    ok, body = relay([script], wait)[0]
    if not ok:
        raise RuntimeError("pc step failed: " + body[:300])
    return body


def quote(text):
    return "[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('%s'))" % base64.b64encode(text.encode("utf-8")).decode()


def save_file(name, text):
    return pc(NATIVE + "[IO.File]::WriteAllText((Join-Path $dir '%s'), %s, (New-Object Text.UTF8Encoding $true)); 'saved'" % (name, quote(text)))


def open_window(name):
    out = pc(NATIVE + """$file = Join-Path $dir '%s'
$p = Start-Process notepad.exe -ArgumentList ('"' + $file + '"') -PassThru
for ($i = 0; $i -lt 40 -and $p.MainWindowHandle -eq 0; $i++) { Start-Sleep -Milliseconds 250; $p.Refresh() }
if ($p.MainWindowHandle -eq 0) { Stop-Process -Id $p.Id; throw 'no window' }
[void][W]::ShowWindow($p.MainWindowHandle, 1)
[void][W]::SetWindowPos($p.MainWindowHandle, [IntPtr](-1), 40, 40, %d, %d, 0x40)
[void][W]::SetForegroundWindow($p.MainWindowHandle)
Start-Sleep -Milliseconds 500
$r = New-Object W+R
[void][W]::DwmGetWindowAttribute($p.MainWindowHandle, 9, [ref]$r, 16)
"pid=$($p.Id) left=$($r.L) top=$($r.T)\"""" % (name, WIDTH + 14, HEIGHT + 8))
    found = re.search(r"pid=(\d+) left=(-?\d+) top=(-?\d+)", out)
    ORIGIN[:] = int(found.group(2)), int(found.group(3))
    pid = int(found.group(1))
    click(pid, WIDTH // 2, HEIGHT // 2)
    return pid


def screenshot():
    size = int(re.search(r"len=(\d+)", pc(NATIVE + """Start-Sleep -Milliseconds 700
$bmp = New-Object Drawing.Bitmap %d, %d
$g = [Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen(%d, %d, 0, 0, $bmp.Size)
$enc = [Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object MimeType -eq 'image/jpeg'
$opt = New-Object Drawing.Imaging.EncoderParameters 1
$opt.Param[0] = New-Object Drawing.Imaging.EncoderParameter ([Drawing.Imaging.Encoder]::Quality), 40L
$ms = New-Object IO.MemoryStream
$bmp.Save($ms, $enc, $opt)
$b = [Convert]::ToBase64String($ms.ToArray())
[IO.File]::WriteAllText((Join-Path $dir 'shot.b64'), $b)
"len=$($b.Length)\"""" % (WIDTH, HEIGHT, ORIGIN[0], ORIGIN[1]))).group(1))
    reads = [NATIVE + "$b = [IO.File]::ReadAllText((Join-Path $dir 'shot.b64')); $b.Substring(%d, %d)" % (at, min(CHUNK, size - at)) for at in range(0, size, CHUNK)]
    data = ""
    for start in range(0, len(reads), 8):
        for ok, body in relay(reads[start:start + 8]):
            if not ok:
                raise RuntimeError("screenshot read failed")
            data += body
    pc(NATIVE + "Remove-Item (Join-Path $dir 'shot.b64'); 'removed'")
    if len(data) != size:
        raise RuntimeError("screenshot incomplete: %d of %d" % (len(data), size))
    return data


def click(pid, x, y):
    return pc(NATIVE + """$pt = New-Object W+P
$pt.X = %d; $pt.Y = %d
$owner = [uint32]0
[void][W]::GetWindowThreadProcessId([W]::WindowFromPoint($pt), [ref]$owner)
if ($owner -ne %d) { 'refused' } else {
  [void][W]::SetCursorPos($pt.X, $pt.Y)
  [W]::mouse_event(2, 0, 0, 0, [UIntPtr]::Zero)
  [W]::mouse_event(4, 0, 0, 0, [UIntPtr]::Zero)
  'clicked'
}""" % (ORIGIN[0] + x, ORIGIN[1] + y, pid))


def window_alive(pid):
    return pc("Start-Sleep -Milliseconds 800; if (Get-Process -Id %d -ErrorAction SilentlyContinue) { 'alive' } else { 'gone' }" % pid) == "alive"


def schemas():
    return [{"type": "function", "function": {"name": name, "description": t["description"], "parameters": {"type": "object", "properties": t["parameters"], "required": []}}} for name, t in TOOLS.items()]


def parse_call(message):
    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        args = fn.get("arguments") or {}
        return fn.get("name"), json.loads(args) if isinstance(args, str) else args
    found = re.search(r"\[.*\]|\{.*\}", message.get("content") or "", re.S)
    if not found:
        return None, {}
    try:
        data = json.loads(found.group(0))
    except ValueError:
        return None, {}
    data = data[0] if isinstance(data, list) and data else data
    return (data.get("name"), data.get("arguments") or {}) if isinstance(data, dict) else (None, {})


def script_of(name, args):
    script = TOOLS[name]["script"]
    if name == "memory_top":
        try:
            count = int(args.get("count", 5))
        except (TypeError, ValueError):
            count = 5
        script = script.replace("__COUNT__", str(max(1, min(10, count))))
    return script


def choose(seen):
    done = "\n".join("- %s: %s" % (n, o[:600]) for n, o in seen) or "- nothing yet"
    body = {"messages": [{"role": "system", "content": XLAM_SYSTEM + json.dumps([s["function"] for s in schemas()])}, {"role": "user", "content": "%s\n\nAlready observed:\n%s\n\nCall exactly one next tool. Do not repeat a tool that already returned a result." % (GOAL, done)}], "temperature": 0, "max_tokens": 200}
    return http(TOOL_URL, body, timeout=600)["choices"][0]["message"]


def tool_route():
    seen, repeats = [], 0
    for step in range(MAX_STEPS):
        started = time.time()
        message = choose(seen)
        name, args = parse_call(message)
        valid = name in TOOLS
        TRACE.append({"step": step, "route": "tool", "raw": message, "name": name, "valid": valid, "model_s": round(time.time() - started, 1)})
        if not valid or any(n == name for n, _ in seen):
            repeats += 1
            say("step %d tool rejected (%s)" % (step, "repeat" if valid else "unknown name"))
            if repeats >= GUI_TRIES:
                break
            continue
        if name == "write_report":
            say("step %d tool write_report" % step)
            return seen, True
        repeats = 0
        out = pc(script_of(name, args))
        seen.append((name, out))
        TRACE[-1]["observation"] = out
        say("step %d tool %s ok (%.0fs)" % (step, name, time.time() - started))
    return seen, False


def gui_route(report_name):
    pid = open_window(report_name)
    say("gui window opened")
    try:
        for attempt in range(GUI_TRIES):
            started = time.time()
            image = screenshot()
            prompt = "You are a GUI agent. Task: close this Notepad window using its close button.\nOutput exactly:\nThought: ...\nAction: click(start_box='(x,y)')"
            body = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image}}, {"type": "text", "text": prompt}]}], "temperature": 0, "max_tokens": 200}
            raw = http(GUI_URL, body, timeout=1200)["choices"][0]["message"].get("content") or ""
            point = re.search(r"Action:.*?\(\s*(\d+)\s*,\s*(\d+)", raw, re.S)
            row = {"route": "gui", "attempt": attempt, "raw": raw, "model_s": round(time.time() - started, 1)}
            TRACE.append(row)
            if not point:
                say("gui attempt %d: no action" % attempt)
                continue
            x, y = int(point.group(1)), int(point.group(2))
            if not (0 <= x < WIDTH and 0 <= y < HEIGHT):
                row["result"] = "out of window"
                say("gui attempt %d: point outside the window" % attempt)
                continue
            row["result"] = click(pid, x, y)
            row["closed"] = not window_alive(pid)
            say("gui attempt %d: %s, window closed=%s (%.0fs)" % (attempt, row["result"], row["closed"], time.time() - started))
            if row["closed"]:
                return True
        return False
    finally:
        if window_alive(pid):
            pc("Stop-Process -Id %d; 'stopped'" % pid)
            say("gui window closed by the tool route fallback")


def main():
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(time.time() + 9 * 3600))
    started = time.time()
    seen, finished = tool_route()
    report = "지키미 PC 점검 %s\r\n\r\n%s\r\n" % (stamp, "\r\n\r\n".join("[%s]\r\n%s" % (n, o) for n, o in seen))
    name = "report-%s.txt" % stamp
    save_file(name, report)
    say("report saved on the PC (%d observations)" % len(seen))
    closed = None
    try:
        closed = gui_route(name)
    except Exception as exc:
        TRACE.append({"route": "gui", "error": str(exc)[:500]})
        say("gui route failed: %s" % type(exc).__name__)
    summary = {"observations": len(seen), "model_called_write_report": finished, "gui_closed_window": closed, "rejected_calls": sum(1 for t in TRACE if t.get("valid") is False), "secs": round(time.time() - started)}
    save_file("trace-%s.json" % stamp, json.dumps({"summary": summary, "trace": TRACE}, ensure_ascii=False, indent=1)[:60000])
    say("summary " + json.dumps(summary))
    return 0 if len(seen) >= 3 and closed else 1


if __name__ == "__main__":
    sys.exit(main())
