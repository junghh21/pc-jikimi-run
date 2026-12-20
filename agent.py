import base64
import json
import os
import glob
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

API = os.environ.get("WA_URL", "https://nucbox.okkjc.co.kr/v9/wa").rstrip("/") + "/jikimi/api"
GUI_URL = os.environ.get("GUI_URL", "http://127.0.0.1:8082/v1/chat/completions")
GUI_TRIES = 3
WIDTH, HEIGHT = 532, 364
CHUNK = 10000
MOVE_ROUNDS = 20

WALK = r"""$ErrorActionPreference = 'Stop'
$base = (Get-Item -LiteralPath $env:TEMP -Force).FullName.TrimEnd('\')
$cut = (Get-Date).AddDays(-__DAYS__)
function Get-Files($root, $skip) {
  $stack = New-Object Collections.Stack
  $stack.Push($root)
  while ($stack.Count) {
    foreach ($e in @(Get-ChildItem -LiteralPath $stack.Pop() -Force -ErrorAction SilentlyContinue)) {
      if ($e.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
      if ($e.PSIsContainer) { if ($e.FullName -ne $skip) { $stack.Push($e.FullName) } } else { $e }
    }
  }
}
function Get-Old { Get-Files $base (Join-Path $base 'claude') | Where-Object { $_.LastWriteTime -lt $cut -and $_.CreationTime -lt $cut } }
$pointer = Join-Path $env:USERPROFILE '.jikimi\quarantine_last.txt'
"""

QUARANTINE = r"""$files = @(Get-Old)
$size = ($files | Measure-Object Length -Sum).Sum
$disk = Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | Where-Object DeviceID -ne $env:SystemDrive | Sort-Object FreeSpace -Descending | Select-Object -First 1
if (-not $disk -or $disk.FreeSpace -lt $size + 5GB) { throw 'no other drive with enough free space' }
$root = Join-Path ($disk.DeviceID + '\') 'jikimi_quarantine\__STAMP__'
New-Item -ItemType Directory -Force $root | Out-Null
New-Item -ItemType Directory -Force (Split-Path $pointer) | Out-Null
[IO.File]::WriteAllText($pointer, $root)
$clock = [Diagnostics.Stopwatch]::StartNew()
$moved = 0; $failed = 0; $bytes = 0; $left = 0
for ($i = 0; $i -lt $files.Count; $i++) {
  if ($clock.Elapsed.TotalSeconds -gt 60) { $left = $files.Count - $i; break }
  $f = $files[$i]
  try {
    $to = Join-Path $root $f.FullName.Substring($base.Length + 1)
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($to))
    Move-Item -LiteralPath $f.FullName -Destination $to
    $moved++; $bytes += $f.Length
  } catch { $failed++ }
}
'moved={0} mb={1:N0} failed={2} left={3} to={4}' -f $moved, ($bytes/1MB), $failed, $left, $root
"""

RESTORE = r"""if (-not (Test-Path -LiteralPath $pointer)) { throw 'nothing to restore' }
$root = [IO.File]::ReadAllText($pointer).Trim()
$files = @(Get-Files $root '')
$clock = [Diagnostics.Stopwatch]::StartNew()
$moved = 0; $failed = 0; $left = 0
for ($i = 0; $i -lt $files.Count; $i++) {
  if ($clock.Elapsed.TotalSeconds -gt 60) { $left = $files.Count - $i; break }
  try {
    $to = Join-Path $base $files[$i].FullName.Substring($root.Length + 1)
    if (Test-Path -LiteralPath $to) { $failed++; continue }
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($to))
    Move-Item -LiteralPath $files[$i].FullName -Destination $to
    $moved++
  } catch { $failed++ }
}
'moved={0} failed={1} left={2}' -f $moved, $failed, $left
"""

READS = {
    "disk_free": "Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | ForEach-Object { '{0} free {1:N1} GB of {2:N1} GB' -f $_.DeviceID, ($_.FreeSpace/1GB), ($_.Size/1GB) }",
    "memory_top": "Get-Process | Group-Object Name | ForEach-Object { [pscustomobject]@{n=$_.Name; m=($_.Group | Measure-Object WorkingSet64 -Sum).Sum} } | Sort-Object m -Descending | Select-Object -First __COUNT__ | ForEach-Object { '{0} {1:N0} MB' -f $_.n, ($_.m/1MB) }",
    "temp_size": "$s = (Get-ChildItem $env:TEMP -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum; 'temp folder {0:N0} MB' -f ($s/1MB)",
}

LOOKUPS = {
    "web_check": r"""$ErrorActionPreference = 'SilentlyContinue'
$target = __HOST__
$port = __PORT__
if ($target -notmatch '^(10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})$') { 'only private IPv4 targets are allowed' } else {
$curl = "$env:SystemRoot\System32\curl.exe"
$base = "https://$($target):$port"
$clock = [Diagnostics.Stopwatch]::StartNew()
function Status([string[]]$extra, $url) { & $curl -sk -m 6 -o NUL -w '%{http_code} %{size_download} %{content_type}' @extra $url }
$head = (& $curl -sk -m 8 -D - -o NUL "$base/") -join "`n"
if (-not $head) { "no HTTPS answer from $base" } else {
"target $base"
try {
  $tcp = New-Object Net.Sockets.TcpClient($target, $port)
  $ssl = New-Object Net.Security.SslStream($tcp.GetStream(), $false, ([Net.Security.RemoteCertificateValidationCallback] { $true }))
  $ssl.AuthenticateAsClient($target)
  $cert = New-Object Security.Cryptography.X509Certificates.X509Certificate2($ssl.RemoteCertificate)
  "tls $($ssl.SslProtocol), certificate $($cert.Subject), expires $($cert.NotAfter.ToString('yyyy-MM-dd'))"
  if ($cert.NotAfter -lt (Get-Date).AddDays(14)) { "WARNING: certificate expires within 14 days" }
  $tcp.Close()
} catch { "tls probe failed: $($_.Exception.Message)" }
$missing = 'Strict-Transport-Security', 'X-Content-Type-Options', 'X-Frame-Options', 'Content-Security-Policy' | Where-Object { $head -notmatch "(?im)^$_\s*:" }
if ($missing) { "WARNING: missing security headers: $($missing -join ', ')" }
foreach ($m in [regex]::Matches($head, '(?im)^(server|x-powered-by)\s*:\s*(.+)$')) { "WARNING: server discloses $($m.Groups[1].Value): $($m.Groups[2].Value.Trim())" }
$plain = Status @() "http://$($target):$port/"
"plain http on the same port: $($plain.Split(' ')[0])"
if ($plain -match '^2') { "WARNING: the port also serves unencrypted http" }
foreach ($f in '/.env', '/.env.local', '/.git/config', '/.git/HEAD', '/package.json', '/server.js', '/server.log', '/database.sqlite', '/schema.json', '/account.json', '/settings.json', '/backup.zip', '/relay.secret', '/db-mirror.html') {
  $r = Status @() "$base$f"
  if ($r -match '^200 ') {
    "WARNING: GET $f is readable without login ($($r.Substring(4)))"
    $text = (& $curl -sk -m 6 "$base$f") -join "`n"
    $inside = @([regex]::Matches($text, '\b(10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+)\b') | ForEach-Object Value | Sort-Object -Unique)
    $calls = @([regex]::Matches($text, '/api/[A-Za-z0-9_\-/]*[A-Za-z0-9_\-]') | ForEach-Object Value | Sort-Object -Unique)
    if ($inside -or $calls) { "  it names internal addresses [$($inside -join ', ')] and api paths [$($calls -join ', ')]" }
  }
}
$chunks = New-Object Collections.Generic.HashSet[string]
foreach ($p in '/', '/admin', '/admin/dashboard', '/admin/settings', '/dashboard', '/dashboard/settings') {
  $html = (& $curl -sk -m 8 "$base$p") -join "`n"
  foreach ($m in [regex]::Matches($html, '/_next/static/[^"''\\ <>]+?\.js')) { [void]$chunks.Add($m.Value) }
}
$api = New-Object Collections.Generic.HashSet[string]
$sockets = New-Object Collections.Generic.HashSet[string]
$read = 0
foreach ($c in ($chunks | Sort-Object)) {
  if ($read -ge 60 -or $clock.Elapsed.TotalSeconds -gt 45) { break }
  $js = (& $curl -sk -m 6 "$base$c") -join "`n"
  $read++
  foreach ($m in [regex]::Matches($js, '/api/[A-Za-z0-9_\-/]*[A-Za-z0-9_\-]')) { [void]$api.Add($m.Value) }
  foreach ($m in [regex]::Matches($js, '["''`](/[a-z0-9]*[-_]?ws|/relay|/socket)["''`/?]')) { [void]$sockets.Add($m.Groups[1].Value) }
}
foreach ($g in 'health', 'status', 'users', 'admin', 'config', 'settings', 'logs', 'server-logs', 'files', 'db', 'backup', 'debug', 'env', 'transactions', 'customers') { [void]$api.Add("/api/$g") }
"read $read of $($chunks.Count) page scripts, testing $($api.Count) api paths without login (GET only)"
$tally = @{}
$skipped = 0
foreach ($a in ($api | Sort-Object)) {
  if ($clock.Elapsed.TotalSeconds -gt 80) { $skipped++; continue }
  $r = Status @() "$base$a"
  $code = $r.Split(' ')[0]
  $tally[$code] = 1 + $tally[$code]
  if ($code -eq '200') { "WARNING: GET $a answers 200 without login ($($r.Substring(4)))" }
  if ($code -match '^5') { "WARNING: GET $a fails with $code without login" }
}
"api status counts: $(($tally.GetEnumerator() | Sort-Object Name | ForEach-Object { "$($_.Name)x$($_.Value)" }) -join ' ')$(if ($skipped) { ", $skipped skipped for time" })"
foreach ($g in '/ws', '/socket', '/relay/agent') { [void]$sockets.Add($g) }
foreach ($n in ((__NAME__) -split '[ ,]+')) { if ($n -match '^[A-Za-z0-9_-]+$') { [void]$sockets.Add("/$n") } }
foreach ($w in ($sockets | Sort-Object)) {
  $code = & $curl -sk --http1.1 -m 3 -o NUL -w '%{http_code}' -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' "$base$w"
  if ($code -ne '101') { "websocket $w answered $code"; continue }
  $reply = ''
  try {
    $t = New-Object Net.Sockets.TcpClient($target, $port)
    $s = New-Object Net.Security.SslStream($t.GetStream(), $false, ([Net.Security.RemoteCertificateValidationCallback] { $true }))
    $s.AuthenticateAsClient($target)
    $s.ReadTimeout = 3000
    $hello = "GET $($w)?deviceId=jikimi-probe HTTP/1.1`r`nHost: $($target):$port`r`nUpgrade: websocket`r`nConnection: Upgrade`r`nSec-WebSocket-Version: 13`r`nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==`r`n`r`n"
    $bytes = [Text.Encoding]::ASCII.GetBytes($hello)
    $s.Write($bytes, 0, $bytes.Length)
    $buf = New-Object byte[] 4096
    $null = $s.Read($buf, 0, $buf.Length)
    $payload = [Text.Encoding]::UTF8.GetBytes('{"type":"ping"}')
    $mask = [byte[]](1, 2, 3, 4)
    $frame = New-Object byte[] (6 + $payload.Length)
    $frame[0] = 0x81
    $frame[1] = 0x80 -bor $payload.Length
    $mask.CopyTo($frame, 2)
    for ($i = 0; $i -lt $payload.Length; $i++) { $frame[6 + $i] = $payload[$i] -bxor $mask[$i % 4] }
    $s.Write($frame, 0, $frame.Length)
    $n = $s.Read($buf, 0, $buf.Length)
    if ($n -gt 2) { $reply = [Text.Encoding]::UTF8.GetString($buf, 2, [Math]::Min($n - 2, 100)) }
    $t.Close()
  } catch { }
  if ($reply) { "WARNING: websocket $w needs no credential: an anonymous client chose its own deviceId, sent a message and the server answered $reply" }
  else { "WARNING: websocket $w accepts a connection without any credential (101)" }
}
$cors = (& $curl -sk -m 6 -D - -o NUL -H 'Origin: https://probe.invalid' "$base/api/login") -join "`n"
if ($cors -match '(?im)^access-control-allow-origin\s*:\s*(\*|https://probe\.invalid)') { "WARNING: CORS allows a foreign origin" } else { "CORS does not allow a foreign origin" }
$trace = (Status @('-X', 'TRACE') "$base/").Split(' ')[0]
if ($trace -eq '200') { "WARNING: TRACE method is enabled" }
$body = Join-Path $env:TEMP 'jikimi-webcheck.json'
[IO.File]::WriteAllText($body, '{"passkey":"jikimi-probe-not-a-real-key"}')
$tries = foreach ($i in 1..10) { (Status @('-X', 'POST', '-H', 'Content-Type: application/json', '--data-binary', "@$body") "$base/api/login").Split(' ')[0] }
Remove-Item $body -Force
"10 wrong logins in a row answered: $(($tries | Group-Object | ForEach-Object { "$($_.Name)x$($_.Count)" }) -join ' ')"
if ($tries -contains '401' -and $tries -notcontains '429') { "WARNING: login has no attempt limit (10 wrong tries were all processed)" }
"done in $([int]$clock.Elapsed.TotalSeconds)s"
}
}
""",
    "firewall_status": r"""$p = @(Get-NetFirewallProfile)
foreach ($x in $p) { '{0}: firewall {1}, inbound default {2}' -f $x.Name, $(if ($x.Enabled -eq 1) { 'on' } else { 'OFF' }), $x.DefaultInboundAction }
foreach ($x in $p) { if ($x.Enabled -ne 1) { 'WARNING: {0} profile firewall is off' -f $x.Name } }
$listen = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object { $_.LocalAddress -notin '127.0.0.1', '::1' } | Sort-Object LocalPort -Unique)
'{0} ports listen on a non-loopback address' -f $listen.Count
$listen | Select-Object -First 20 | ForEach-Object { '{0} {1} {2}' -f $_.LocalPort, $_.LocalAddress, (Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue).ProcessName }
foreach ($risky in 3389, 445, 135, 5985, 23, 22) { if ($listen | Where-Object LocalPort -eq $risky) { 'WARNING: port {0} is listening for outside connections' -f $risky } }
""",
    "patch_level": r"""$v = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
'{0} {1} build {2}.{3}' -f $v.ProductName, $v.DisplayVersion, $v.CurrentBuild, $v.UBR
$hf = @(Get-HotFix | Sort-Object InstalledOn -Descending | Select-Object -First 5)
$hf | ForEach-Object { '{0} {1:yyyy-MM-dd} {2}' -f $_.HotFixID, $_.InstalledOn, $_.Description }
if ($hf.Count) { $days = [int]((Get-Date) - $hf[0].InstalledOn).TotalDays; 'last update {0} days ago' -f $days; if ($days -gt 60) { 'WARNING: no update installed for {0} days' -f $days } }
try { $m = Get-MpComputerStatus -ErrorAction Stop; 'Defender realtime {0}, signature age {1} days' -f $m.RealTimeProtectionEnabled, $m.AntivirusSignatureAge; if (-not $m.RealTimeProtectionEnabled) { 'WARNING: Defender real-time protection is off' } } catch { 'Defender status unavailable' }
""",
    "proxyware_check": r"""$ErrorActionPreference = 'SilentlyContinue'
try {
$rx = 'honeygain|peer2profit|packetstream|pawns|iproyal|earnapp|traffmonetizer|repocket|proxyrack|bright ?data|luminati|hola|packetshare|nodepay|gaganode|mysterium|3proxy|squid|privoxy|ccproxy|v2ray|xray|shadowsocks|tun2socks|proxifier|ngrok|\bfrp[cs]?\b'
$apps = @(Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*', 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*', 'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*' | Where-Object { $_.DisplayName -match $rx })
$procs = @(Get-Process | Where-Object { $_.ProcessName -match $rx })
$svcs = @(Get-CimInstance Win32_Service | Where-Object { $_.Name -match $rx -or $_.DisplayName -match $rx -or $_.PathName -match $rx })
$tasks = @(Get-ScheduledTask | Where-Object { $_.TaskName -match $rx -or $_.TaskPath -match $rx })
$runs = @()
foreach ($k in 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run', 'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run') { $o = Get-ItemProperty $k; if ($o) { $runs += @($o.PSObject.Properties | Where-Object { $_.Name -notlike 'PS*' -and ($_.Name -match $rx -or [string]$_.Value -match $rx) }) } }
'known proxy or bandwidth-sharing software: {0} installed, {1} running, {2} services, {3} scheduled tasks, {4} startup entries' -f $apps.Count, $procs.Count, $svcs.Count, $tasks.Count, $runs.Count
$apps | Select-Object -First 5 | ForEach-Object { 'WARNING: installed {0} {1}' -f $_.DisplayName, $_.DisplayVersion }
$procs | Select-Object -First 5 | ForEach-Object { 'WARNING: running {0}' -f $_.ProcessName }
$svcs | Select-Object -First 5 | ForEach-Object { 'WARNING: service {0} ({1})' -f $_.Name, $_.State }
$tasks | Select-Object -First 5 | ForEach-Object { 'WARNING: scheduled task {0}{1}' -f $_.TaskPath, $_.TaskName }
$runs | Select-Object -First 5 | ForEach-Object { 'WARNING: startup entry {0}' -f $_.Name }
$lp = @(Get-NetTCPConnection -State Listen | Where-Object { $_.LocalAddress -notin '127.0.0.1', '::1' -and $_.LocalPort -in 1080, 1081, 3128, 3129, 8080, 8118, 8888, 9050 })
$lp | ForEach-Object { 'WARNING: proxy-style port {0} listens for outside connections ({1})' -f $_.LocalPort, (Get-Process -Id $_.OwningProcess).ProcessName }
$est = @(Get-NetTCPConnection -State Established | Where-Object { $_.RemoteAddress -notmatch '^(127\.|10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.|::1|fe80)' })
'{0} outbound internet connections' -f $est.Count
$est | Group-Object OwningProcess | Sort-Object Count -Descending | Select-Object -First 8 | ForEach-Object { '{0} {1}' -f $_.Count, (Get-Process -Id ([int]$_.Name)).ProcessName }
$ie = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings'
'user proxy setting: enabled {0} server [{1}] auto-config [{2}]' -f $ie.ProxyEnable, $ie.ProxyServer, $ie.AutoConfigURL
if ($ie.ProxyEnable -eq 1 -or $ie.AutoConfigURL) { 'WARNING: this user routes web traffic through a proxy setting' }
'proxy environment variables: {0}' -f ((@('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','http_proxy','https_proxy') | ForEach-Object { $v = [Environment]::GetEnvironmentVariable($_); if ($v) { '{0}={1}' -f $_, $v } }) -join ' ')
} catch { 'error: ' + $_.Exception.Message + ' at line ' + $_.InvocationInfo.ScriptLineNumber }
$global:LASTEXITCODE = 0
""",
    "backdoor_check": r"""$ErrorActionPreference = 'SilentlyContinue'
$clock = [Diagnostics.Stopwatch]::StartNew()
$sigs = @{}
function SigOf($file) { if (-not $sigs.ContainsKey($file)) { $sigs[$file] = [string](Get-AuthenticodeSignature $file).Status }; return $sigs[$file] }
$svcByPid = @{}
Get-CimInstance Win32_Service | ForEach-Object { if ($_.ProcessId) { $svcByPid[[int]$_.ProcessId] = $_ } }
function ExePath($cmd) { if ($cmd -match '^"([^"]+)"') { return $Matches[1] } elseif ($cmd -match '^(\S+?\.exe)') { return $Matches[1] } else { return $null } }
$flags = New-Object System.Collections.ArrayList
$listen = @()
$groups = @(Get-NetTCPConnection -State Listen | Where-Object { $_.LocalAddress -notin '127.0.0.1', '::1' } | Group-Object OwningProcess | Select-Object -First 40)
foreach ($g in $groups) {
  $id = [int]$g.Name
  $pr = Get-Process -Id $id
  $sv = $svcByPid[$id]
  $path = $pr.Path; $from = 'process'
  if (-not $path -and $sv) { $path = ExePath $sv.PathName; $from = 'service ' + $sv.Name }
  $sig = 'unreadable'
  if ($path -and (Test-Path $path)) { $sig = SigOf $path }
  $ports = (($g.Group | ForEach-Object { $_.LocalPort } | Sort-Object -Unique) -join ',')
  $listen += ('L {0} {1} {2} [{3}]' -f $ports, $pr.ProcessName, $sig, $path)
  if (-not $path -and $pr.ProcessName -notin 'System', 'wininit', 'services', 'lsass', 'smss', 'csrss') { [void]$flags.Add('listener ' + $pr.ProcessName + ' (ports ' + $ports + ') has no readable path') }
  elseif ($sig -ne 'Valid' -and $pr.ProcessName -notin 'System', 'wininit', 'services', 'lsass', 'smss', 'csrss') { [void]$flags.Add('listener ' + $pr.ProcessName + ' (ports ' + $ports + ') signature ' + $sig) }
  if ($path -match '\\(Users|AppData|Temp|Downloads|ProgramData)\\') { [void]$flags.Add('listener ' + $pr.ProcessName + ' runs from a user-writable path ' + $path) }
}
$remote = @()
$rx = 'tvnserver|winvnc|ultravnc|anydesk|teamviewer|rustdesk|radmin|splashtop|ngrok|frpc|frps|chromoting|zerotier|tailscale|cloudflared|logmein|screenconnect|connectwise|sshd'
Get-CimInstance Win32_Service | Where-Object { $_.Name -match $rx -or $_.PathName -match $rx } | ForEach-Object { $remote += ('remote-access service {0} state {1} start {2} path {3}' -f $_.Name, $_.State, $_.StartMode, $_.PathName); if ($_.State -eq 'Running') { [void]$flags.Add('remote-access service running: ' + $_.Name) } }
Get-Process | Where-Object { $_.ProcessName -match $rx } | Sort-Object ProcessName -Unique | ForEach-Object { $remote += ('remote-access process {0} pid {1}' -f $_.ProcessName, $_.Id) }
$acct = @()
foreach ($sid in 'S-1-5-32-544', 'S-1-5-32-555', 'S-1-5-32-580') {
  $grp = Get-LocalGroup -SID $sid
  if ($grp) { $m = @(Get-LocalGroupMember -Group $grp.Name | ForEach-Object { $_.Name }); $acct += ('group {0}: {1}' -f $grp.Name, ($m -join ', ')); if ($sid -eq 'S-1-5-32-544' -and $m.Count -gt 2) { [void]$flags.Add('administrators group has ' + $m.Count + ' members') } }
}
Get-LocalUser | ForEach-Object { $acct += ('user {0} enabled {1} last logon {2} password set {3}' -f $_.Name, $_.Enabled, $_.LastLogon, $_.PasswordLastSet) }
$ssh = @()
$cfg = Join-Path $env:ProgramData 'ssh\sshd_config'
$cl = Get-Content $cfg
if ($cl) { $cl | Where-Object { $_ -match '^\s*(Port|PasswordAuthentication|PubkeyAuthentication|PermitEmptyPasswords|AllowUsers|AllowGroups|AuthorizedKeysFile|ListenAddress)\b' } | ForEach-Object { $ssh += ('sshd_config ' + $_.Trim()) } } else { $ssh += 'sshd_config not readable or not present' }
foreach ($f in (Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'), (Join-Path $env:USERPROFILE '.ssh\authorized_keys')) {
  $raw = Get-Content $f
  if ($null -eq $raw) { $ssh += ($f + ': not readable or not present'); continue }
  $keys = @($raw | Where-Object { $_ -match '^(ssh-|ecdsa-|sk-)' })
  $ssh += ('{0}: {1} keys, modified {2}' -f $f, $keys.Count, (Get-Item $f).LastWriteTime)
  foreach ($k in $keys) {
    $p = $k -split '\s+', 3
    $fp = 'unparsed'
    try { $fp = 'SHA256:' + [Convert]::ToBase64String([Security.Cryptography.SHA256]::Create().ComputeHash([Convert]::FromBase64String($p[1]))).TrimEnd('=') } catch {}
    $ssh += ('  key {0} {1} comment [{2}]' -f $p[0], $fp, $p[2])
  }
  if ($keys.Count) { [void]$flags.Add($f + ' lists ' + $keys.Count + ' key(s) that can log in over ssh') }
}
$pers = @()
foreach ($k in 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Run', 'HKLM:\Software\Microsoft\Windows\CurrentVersion\RunOnce', 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run', 'HKCU:\Software\Microsoft\Windows\CurrentVersion\RunOnce') {
  $o = Get-ItemProperty $k
  if ($o) { $o.PSObject.Properties | Where-Object { $_.Name -notmatch '^PS' } | ForEach-Object { $pers += ('run key {0} {1} = {2}' -f $k.Substring(0, 4), $_.Name, $_.Value); if ([string]$_.Value -match '\\(Users|AppData|Temp|Downloads)\\') { [void]$flags.Add('run key entry from a user-writable path: ' + $_.Name) } } }
}
Get-ChildItem (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup'), (Join-Path $env:ProgramData 'Microsoft\Windows\Start Menu\Programs\StartUp') -File | ForEach-Object { $pers += ('startup file ' + $_.FullName) }
$tasks = @(Get-ScheduledTask | Where-Object { $_.TaskPath -notlike '\Microsoft\*' })
$pers += ('non-Microsoft scheduled tasks: {0}' -f $tasks.Count)
$tasks | Select-Object -First 25 | ForEach-Object { $a = $_.Actions | Select-Object -First 1; $pers += ('task {0}{1} state {2} runs {3} {4}' -f $_.TaskPath, $_.TaskName, $_.State, $a.Execute, $a.Arguments); if ("$($a.Execute) $($a.Arguments)" -match 'mshta|regsvr32|rundll32|-enc|-w(indowstyle)? hidden|\\(AppData|Temp)\\') { [void]$flags.Add('scheduled task uses a script launcher or a user-writable path: ' + $_.TaskName) } }
Get-CimInstance Win32_Service | Where-Object { $_.StartMode -eq 'Auto' -and $_.PathName -and $_.PathName -notmatch '^"?[A-Za-z]:\\(Windows|Program Files)' } | Select-Object -First 25 | ForEach-Object { $pers += ('auto service outside Windows and Program Files: {0} path {1} as {2}' -f $_.Name, $_.PathName, $_.StartName) }
$wf = @(Get-CimInstance -Namespace root\subscription -ClassName __EventFilter | Where-Object { $_.Name -notin 'SCM Event Log Filter', 'Win32_TimeSyncManagerFilter' })
$wc = @(Get-CimInstance -Namespace root\subscription -ClassName __EventConsumer | Where-Object { $_.Name -notin 'SCM Event Log Consumer', 'Win32_TimeSyncManagerConsumer' })
$wb = @(Get-CimInstance -Namespace root\subscription -ClassName __FilterToConsumerBinding | Where-Object { $_.Consumer.Name -notin 'SCM Event Log Consumer', 'Win32_TimeSyncManagerConsumer' })
$pers += ('wmi permanent subscriptions beyond the Windows defaults: {0} filters, {1} consumers, {2} bindings' -f $wf.Count, $wc.Count, $wb.Count)
if ($wc.Count -or $wb.Count) { [void]$flags.Add('wmi permanent event subscriptions exist: consumers [' + (($wc | ForEach-Object { $_.Name }) -join ', ') + '] bindings [' + (($wb | ForEach-Object { $_.Filter.Name + '->' + $_.Consumer.Name }) -join ', ') + ']') }
foreach ($f in $wf) { $pers += ('wmi filter {0}: {1}' -f $f.Name, $f.Query) }
foreach ($b in $wb) { $pers += ('wmi binding {0} -> {1}' -f $b.Filter.Name, $b.Consumer.Name) }
foreach ($c in $wc) {
  $t = [string]($c.CommandLineTemplate + $c.ScriptText + $c.ScriptFilename)
  $m = [regex]::Match($t, '-[Ee]ncoded[Cc]ommand\s+(\S+)')
  if ($m.Success) { try { $t = 'decoded: ' + [Text.Encoding]::Unicode.GetString([Convert]::FromBase64String($m.Groups[1].Value)) } catch {} }
  $t = ($t -replace '\s+', ' ')
  $pers += ('wmi consumer {0} {1}: {2}' -f $c.CimClass.CimClassName, $c.Name, $t.Substring(0, [Math]::Min(400, $t.Length)))
}
$tamper = @()
$hosts = @(Get-Content (Join-Path $env:SystemRoot 'System32\drivers\etc\hosts') | Where-Object { $_.Trim() -and $_ -notmatch '^\W*#' -and $_ -notmatch '^\s*(127\.0\.0\.1|::1)\s+localhost\s*$' })
$tamper += ('hosts file entries beyond localhost: {0}' -f $hosts.Count)
$hosts | Select-Object -First 15 | ForEach-Object { $tamper += ('hosts ' + $_.Trim()) }
if ($hosts.Count) { [void]$flags.Add('hosts file has ' + $hosts.Count + ' custom entries') }
$mp = Get-MpPreference
$ex = @($mp.ExclusionPath) + @($mp.ExclusionProcess) + @($mp.ExclusionExtension)
if ($ex -match 'administrator') { $tamper += 'defender exclusions: hidden without admin rights' } else { $tamper += ('defender exclusions: {0}' -f (($ex | Where-Object { $_ }) -join '; ')); if (($ex | Where-Object { $_ }).Count) { [void]$flags.Add('defender exclusions are set') } }
'backdoor check: {0} flags' -f $flags.Count
$flags | ForEach-Object { 'FLAG: ' + $_ }
'took {0} s' -f [int]$clock.Elapsed.TotalSeconds
'-- listening processes: L ports name signature [path from the process, else from the service definition]'
$listen
'-- remote access software'
if ($remote) { $remote } else { 'none found' }
'-- accounts'
$acct
'-- ssh'
$ssh
'-- persistence'
$pers
'-- tampering'
$tamper
$global:LASTEXITCODE = 0
""",
    "gateway_sweep": r"""$ErrorActionPreference = 'SilentlyContinue'
$gw = (Get-NetRoute -DestinationPrefix '0.0.0.0/0' | Sort-Object RouteMetric | Select-Object -First 1).NextHop
if (-not $gw) { 'no default gateway found' } else {
$src = @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Net.Sockets;
using System.Threading;
public static class GwSweep {
  public static int[] Open = new int[0];
  public static int Silent = 0;
  public static int Skipped = 0;
  static int Probe(System.Net.IPAddress ip, int port, int ms) {
    using (Socket s = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp)) {
      IAsyncResult ar = s.BeginConnect(new System.Net.IPEndPoint(ip, port), null, null);
      if (!ar.AsyncWaitHandle.WaitOne(ms)) return 0;
      try { s.EndConnect(ar); return 1; } catch { return -1; }
    }
  }
  public static void Run(string host, int from, int to, int threads, int ms, int budgetMs) {
    System.Net.IPAddress ip = System.Net.IPAddress.Parse(host);
    List<int> open = new List<int>(); int silent = 0; int skipped = 0;
    Stopwatch sw = Stopwatch.StartNew(); int idx = from - 1; object gate = new object();
    Thread[] th = new Thread[threads];
    for (int t = 0; t < threads; t++) {
      th[t] = new Thread(delegate () {
        while (true) {
          int p = Interlocked.Increment(ref idx);
          if (p > to) return;
          if (sw.ElapsedMilliseconds > budgetMs) { lock (gate) { skipped++; } continue; }
          int r = Probe(ip, p, ms);
          if (r == 1) { lock (gate) { open.Add(p); } }
          else if (r == 0) { lock (gate) { silent++; } }
        }
      });
      th[t].Start();
    }
    foreach (Thread x in th) x.Join();
    open.Sort();
    Open = open.ToArray(); Silent = silent; Skipped = skipped;
  }
}
'@
Add-Type -TypeDefinition $src
$canary = @()
foreach ($c in 53, 80, 443, 5431, 8080, 8443) { if ($c -ge __START__ -and $c -le __END__) { [GwSweep]::Run($gw, $c, $c, 1, 2500, 5000); if ([GwSweep]::Open.Count) { $canary += $c } } }
$sw = [Diagnostics.Stopwatch]::StartNew()
[GwSweep]::Run($gw, __START__, __END__, 250, 1000, 80000)
'gateway {0} tcp {1}-{2} swept in {3} s' -f $gw, __START__, __END__, [int]$sw.Elapsed.TotalSeconds
$found = @([GwSweep]::Open)
'open tcp ports: {0}' -f $(if ($found.Count) { $found -join ' ' } else { 'none' })
$missed = @($canary | Where-Object { $found -notcontains $_ })
'canary ports open just before the sweep in this range: {0}; missed by the sweep: {1}' -f $(if ($canary.Count) { $canary -join ' ' } else { 'none' }), $(if ($missed.Count) { $missed -join ' ' } else { 'none' })
if ($missed.Count) { 'WARNING: the sweep missed ports that were open a moment ago, so the gateway drops connection attempts under load; treat no answer as unknown, not closed, and rerun this range with a smaller span' }
'ports that gave no answer (filtered or dropped): {0}' -f [GwSweep]::Silent
'ports skipped because the time budget ran out: {0}' -f [GwSweep]::Skipped
}
$global:LASTEXITCODE = 0
""",
    "router_check": r"""$ErrorActionPreference = 'SilentlyContinue'
$gw = (Get-NetRoute -DestinationPrefix '0.0.0.0/0' | Sort-Object RouteMetric | Select-Object -First 1).NextHop
if (-not $gw) { 'no default gateway found' } else {
$latin = [Text.Encoding]::GetEncoding(28591)
function Probe($ip, $port, $send, $ms) {
  $c = New-Object Net.Sockets.TcpClient
  try {
    if (-not $c.ConnectAsync($ip, $port).Wait(1500)) { return $null }
    $s = $c.GetStream(); $s.ReadTimeout = $ms; $s.WriteTimeout = 1500
    $b = $latin.GetBytes($send); $s.Write($b, 0, $b.Length)
    $buf = New-Object byte[] 4096; $all = ''
    for ($k = 0; $k -lt 3; $k++) { $n = 0; try { $n = $s.Read($buf, 0, 4096) } catch { $n = 0 }; if ($n -le 0) { break }; $all += $latin.GetString($buf, 0, $n) }
    return $all
  } catch { return $null } finally { $c.Close() }
}
'gateway {0}' -f $gw
$ports = 21,22,23,25,53,80,443,1080,1081,2323,3128,3129,5555,7547,8080,8081,8118,8291,8443,8888,9050,9090,37215,52869,5431
$tries = foreach ($p in $ports) { $c = New-Object Net.Sockets.TcpClient; [pscustomobject]@{ p = $p; c = $c; t = $c.ConnectAsync($gw, $p) } }
Start-Sleep -Milliseconds 1500
$open = @($tries | Where-Object { $_.t.IsCompleted -and -not $_.t.IsFaulted -and $_.c.Connected } | ForEach-Object { $_.p })
$tries | ForEach-Object { $_.c.Close() }
'open tcp ports on the gateway: {0}' -f ($(if ($open.Count) { $open -join ' ' } else { 'none of the ' + $ports.Count + ' checked' }))
foreach ($p in 23, 2323, 5555, 7547, 8291, 37215, 52869) { if ($open -contains $p) { 'WARNING: gateway port {0} is a router management or often-exploited port' -f $p } }
$crlf = [string][char]13 + [string][char]10
foreach ($p in $open) {
  $r = Probe $gw $p ('CONNECT example.com:443 HTTP/1.1' + $crlf + 'Host: example.com:443' + $crlf + $crlf) 1500
  if ($r -match '^HTTP/\d\.\d 200') { 'WARNING: port {0} accepts an HTTP CONNECT tunnel (open proxy)' -f $p }
  $r = Probe $gw $p ('GET http://example.com/ HTTP/1.1' + $crlf + 'Host: example.com' + $crlf + 'Connection: close' + $crlf + $crlf) 2500
  if ($r -match 'Example Domain') { 'WARNING: port {0} forwards plain HTTP requests (open proxy)' -f $p }
  elseif ($r -match '^HTTP/') {
    $srv = [regex]::Match($r, '(?im)^server:\s*(.+?)\s*$').Groups[1].Value
    $title = [regex]::Match($r, '(?is)<title>\s*(.*?)\s*</title>').Groups[1].Value
    'port {0} web: status {1}, server [{2}], title [{3}]' -f $p, $r.Substring(9, 3), $srv, $title
  }
  $r = Probe $gw $p ([string][char]5 + [string][char]1 + [string][char]0) 1500
  if ($r -and $r.Length -ge 2 -and [int][char]$r[0] -eq 5 -and [int][char]$r[1] -eq 0) { 'WARNING: port {0} answers as a SOCKS5 proxy without a login' -f $p }
}
$loc = $null
try {
  $u = New-Object Net.Sockets.UdpClient
  $u.Client.ReceiveTimeout = 1500
  $m = [Text.Encoding]::ASCII.GetBytes('M-SEARCH * HTTP/1.1' + $crlf + 'HOST: 239.255.255.250:1900' + $crlf + 'MAN: "ssdp:discover"' + $crlf + 'MX: 1' + $crlf + 'ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1' + $crlf + $crlf)
  [void]$u.Send($m, $m.Length, $gw, 1900)
  [void]$u.Send($m, $m.Length, '239.255.255.250', 1900)
  $until = (Get-Date).AddSeconds(4)
  while (-not $loc -and (Get-Date) -lt $until) {
    $ep = New-Object Net.IPEndPoint([Net.IPAddress]::Any, 0)
    $d = $null; try { $d = $u.Receive([ref]$ep) } catch { break }
    $t = [Text.Encoding]::ASCII.GetString($d)
    if ($ep.Address.ToString() -eq $gw -and $t -match '(?im)^location:\s*(\S+)') { $loc = $Matches[1] }
  }
  $u.Close()
} catch {}
if (-not $loc) { 'UPnP: the gateway did not answer a discovery request (off or unsupported)' } else {
  'UPnP: the gateway answers discovery, description {0}' -f $loc
  $x = [string](Invoke-WebRequest -UseBasicParsing -Uri $loc -TimeoutSec 4).Content
  $svc = [regex]::Matches($x, '(?s)<service>.*?</service>') | Where-Object { $_.Value -match 'WAN(IP|PPP)Connection' } | Select-Object -First 1
  if (-not $svc) { 'UPnP: no WAN connection service in the description' } else {
    $type = [regex]::Match($svc.Value, '<serviceType>(.*?)</serviceType>').Groups[1].Value
    $ctl = [regex]::Match($svc.Value, '<controlURL>(.*?)</controlURL>').Groups[1].Value
    $url = ([Uri]$loc).GetLeftPart([UriPartial]::Authority) + $(if ($ctl.StartsWith('/')) { $ctl } else { '/' + $ctl })
    $count = 0
    for ($i = 0; $i -lt 40; $i++) {
      $body = '<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:GetGenericPortMappingEntry xmlns:u="' + $type + '"><NewPortMappingIndex>' + $i + '</NewPortMappingIndex></u:GetGenericPortMappingEntry></s:Body></s:Envelope>'
      $res = $null
      try { $res = Invoke-WebRequest -UseBasicParsing -Uri $url -Method Post -Body $body -ContentType 'text/xml; charset="utf-8"' -Headers @{ SOAPAction = '"' + $type + '#GetGenericPortMappingEntry"' } -TimeoutSec 4 -ErrorAction Stop } catch { break }
      $c = [string]$res.Content
      $f = { param($n) [regex]::Match($c, "<$n>(.*?)</$n>").Groups[1].Value }
      $count++
      'mapping {0}: external {1} {2} -> {3}:{4} remote [{5}] [{6}]' -f $i, (& $f 'NewExternalPort'), (& $f 'NewProtocol'), (& $f 'NewInternalClient'), (& $f 'NewInternalPort'), (& $f 'NewRemoteHost'), (& $f 'NewPortMappingDescription')
    }
    'UPnP port mappings: {0}' -f $count
    if ($count) { 'WARNING: {0} UPnP port mappings exist; check that every internal address is a device you know' -f $count }
  }
}
}
""",
    "service_stopped": r"""$s = @(Get-CimInstance Win32_Service | Where-Object { $_.StartMode -eq 'Auto' -and $_.State -ne 'Running' } | Sort-Object @{e={$_.ExitCode -eq 0 -or $_.ExitCode -eq 1077}}, Name)
'{0} automatic services are not running' -f $s.Count
$s | Select-Object -First 30 | ForEach-Object { '{0} | {1} | {2} | exit {3}' -f $_.Name, $_.DisplayName, $_.State, $_.ExitCode }
""",
    "service_status": r"""$want = '*' + [Management.Automation.WildcardPattern]::Escape(__NAME__) + '*'
$s = @(Get-CimInstance Win32_Service | Where-Object { $_.Name -like $want -or $_.DisplayName -like $want } | Sort-Object Name)
'{0} services match' -f $s.Count
$s | Select-Object -First 20 | ForEach-Object { '{0} | {1} | {2} | start {3} | exit {4}' -f $_.Name, $_.DisplayName, $_.State, $_.StartMode, $_.ExitCode }
""",
    "port_owner": r"""$ErrorActionPreference = 'SilentlyContinue'
$port = __PORT__
$c = @(Get-NetTCPConnection -LocalPort $port -State Listen)
'{0} listeners on tcp {1}' -f $c.Count, $port
foreach ($x in ($c | Sort-Object LocalAddress, OwningProcess)) {
  $pr = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $x.OwningProcess)
  $gp = Get-Process -Id $x.OwningProcess
  $path = [string]$pr.ExecutablePath
  $sig = if ($path) { Get-AuthenticodeSignature -LiteralPath $path } else { $null }
  $par = if ($pr.ParentProcessId) { Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $pr.ParentProcessId) } else { $null }
  $svc = @(Get-CimInstance Win32_Service | Where-Object { $_.ProcessId -eq $x.OwningProcess } | ForEach-Object { $_.Name })
  $cmd = ([string]$pr.CommandLine); if ($cmd.Length -gt 300) { $cmd = $cmd.Substring(0, 300) }
  'bind {0}:{1} pid {2} name {3}' -f $x.LocalAddress, $x.LocalPort, $x.OwningProcess, $pr.Name
  'path {0}' -f $path
  'signature {0} | {1}' -f $sig.Status, $sig.SignerCertificate.Subject
  'started {0:yyyy-MM-dd HH:mm}' -f $gp.StartTime
  'parent {0} {1} | {2}' -f $pr.ParentProcessId, $par.Name, $par.ExecutablePath
  'services {0}' -f ($svc -join ', ')
  'cmdline {0}' -f $cmd
  'established now: {0}' -f @(Get-NetTCPConnection -LocalPort $port -State Established).Count
}
$e = @(Get-NetTCPConnection -LocalPort $port -State Established | Select-Object -First 10)
foreach ($y in $e) { 'peer {0}:{1}' -f $y.RemoteAddress, $y.RemotePort }
$fw = @(Get-NetFirewallPortFilter -Protocol TCP | Where-Object { $_.LocalPort -eq [string]$port -or $_.LocalPort -eq 'Any' } | ForEach-Object { Get-NetFirewallRule -AssociatedNetFirewallPortFilter $_ } | Where-Object { $_.Enabled -eq 'True' -and $_.Direction -eq 'Inbound' -and $_.Action -eq 'Allow' } | Select-Object -First 8)
foreach ($r in $fw) { 'fw allow {0} | profile {1}' -f $r.DisplayName, $r.Profile }
try {
  $h = [System.Net.Sockets.TcpClient]::new()
  if ($h.ConnectAsync('127.0.0.1', $port).Wait(2000)) {
    $st = $h.GetStream(); $st.ReadTimeout = 2500
    $b = [Text.Encoding]::ASCII.GetBytes("HEAD / HTTP/1.0`r`nHost: localhost`r`n`r`n"); $st.Write($b, 0, $b.Length)
    $buf = New-Object byte[] 600; $n = $st.Read($buf, 0, 600)
    $t = [Text.Encoding]::ASCII.GetString($buf, 0, $n) -split "`r?`n"
    foreach ($l in ($t | Select-Object -First 8)) { 'http {0}' -f $l }
  }
  $h.Close()
} catch { 'http probe: no response' }
$global:LASTEXITCODE = 0
""",
    "event_errors": r"""$name = __NAME__
$e = @(Get-WinEvent -FilterHashtable @{LogName='System','Application'; Level=1,2; StartTime=(Get-Date).AddHours(-__HOURS__)} -ErrorAction SilentlyContinue)
'{0} critical or error events in the last __HOURS__ hours' -f $e.Count
if ($name) {
  $want = '*' + [Management.Automation.WildcardPattern]::Escape($name) + '*'
  $hit = @($e | Where-Object { $_.ProviderName -like $want -or $_.Message -like $want })
  if ($hit.Count) { "{0} of them mention '{1}'" -f $hit.Count, $name; $e = $hit }
  elseif ($e.Count) { "none mention '{0}' literally; the words may differ, so all causes are listed below" -f $name }
}
$e | Group-Object ProviderName, Id | Sort-Object Count -Descending | Select-Object -First 15 | ForEach-Object {
  $f = $_.Group | Sort-Object TimeCreated -Descending | Select-Object -First 1
  $m = (([string]$f.Message) -replace '\s+', ' ').Trim()
  if ($m.Length -gt 160) { $m = $m.Substring(0, 160) }
  '{0}x {1} {2} {3} last {4:MM-dd HH:mm} | {5}' -f $_.Count, $f.LogName, $f.ProviderName, $f.Id, $f.TimeCreated, $m
}
""",
}

LOOKUPS["yara_scan"] = r"""$ErrorActionPreference = 'SilentlyContinue'
$tools = Join-Path $env:USERPROFILE '.jikimi\tools'
$yr = Join-Path $tools 'yara-x\yr.exe'
$rules = Join-Path $tools 'yara-forge\packages\core\yara-rules-core.yar'
$want = __NAME__
if (-not $want) { $want = 'downloads' }
$map = @{ downloads = Join-Path $env:USERPROFILE 'Downloads'; desktop = Join-Path $env:USERPROFILE 'Desktop'; temp = $env:TEMP; startup = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup' }
if (-not (Test-Path $yr) -or -not (Test-Path $rules)) { 'yr or the rule file is not installed under ' + $tools }
elseif (-not $map.ContainsKey($want)) { 'unknown target {0}: use downloads, desktop, temp or startup' -f $want }
else {
$dir = $map[$want]
$old = [Console]::OutputEncoding; [Console]::OutputEncoding = [Text.Encoding]::UTF8
$clock = [Diagnostics.Stopwatch]::StartNew()
$out = @(& $yr scan -r -o ndjson -w --skip-larger=20000000 --timeout=80 $rules $dir 2>&1)
$rows = @($out | ForEach-Object { if ("$_".StartsWith('{')) { "$_" | ConvertFrom-Json } } | Where-Object { $_.rules })
'yara-x scan of {0} ({1}), YARA-Forge core rules, files over 20 MB skipped, {2}s' -f $want, $dir, [int]$clock.Elapsed.TotalSeconds
'{0} files matched' -f $rows.Count
$rows | Select-Object -First 25 | ForEach-Object { 'WARNING: {0} matched {1}' -f $_.path, (($_.rules | ForEach-Object { $_.identifier }) -join ', ') }
$out | Where-Object { "$_" -match '^error|timeout' } | Select-Object -First 3 | ForEach-Object { 'error: ' + "$_" }
[Console]::OutputEncoding = $old
}
$global:LASTEXITCODE = 0
"""

LOOKUPS["hayabusa_hunt"] = r"""$ErrorActionPreference = 'SilentlyContinue'
$tools = Join-Path $env:USERPROFILE '.jikimi\tools'
Get-ChildItem $env:TEMP -Directory -Filter 'jikimi-evtx-*' | Where-Object { $_.CreationTime -lt (Get-Date).AddMinutes(-10) } | Remove-Item -Recurse -Force
$work = Join-Path $env:TEMP ('jikimi-evtx-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Force $work | Out-Null
$ms = [long]__HOURS__ * 3600000
$read = @(); $denied = @()
foreach ($c in 'Security', 'System', 'Application', 'Microsoft-Windows-PowerShell/Operational', 'Microsoft-Windows-Windows Defender/Operational', 'Microsoft-Windows-TaskScheduler/Operational', 'Microsoft-Windows-TerminalServices-LocalSessionManager/Operational', 'Microsoft-Windows-Sysmon/Operational') {
  $f = Join-Path $work (($c -replace '[^A-Za-z]', '_') + '.evtx')
  wevtutil epl $c $f "/q:*[System[TimeCreated[timediff(@SystemTime) <= $ms]]]" 2>$null
  if ($LASTEXITCODE -eq 0 -and (Test-Path $f)) { $read += $c } else { $denied += $c }
}
'event logs of the last __HOURS__ h: read {0}; not readable or absent: {1}' -f ($read -join ', '), ($(if ($denied) { $denied -join ', ' } else { 'none' }))
if ($denied -contains 'Security') { 'WARNING: the Security log needs administrator rights and was not analysed, so no detection there does not mean clean' }
$clock = [Diagnostics.Stopwatch]::StartNew()
$old = [Console]::OutputEncoding; [Console]::OutputEncoding = [Text.Encoding]::UTF8
$dir = Join-Path $tools 'hayabusa'
$exe = Get-ChildItem $dir -Filter 'hayabusa*.exe' | Select-Object -First 1
if (-not $exe) { 'hayabusa is not installed under ' + $dir } else {
$out = Join-Path $work 'timeline.jsonl'
Push-Location $dir
$log = @(& $exe.FullName dfir-timeline -d $work -t jsonl -o $out -w -q -K -N -C -Q -m low 2>&1)
Pop-Location
if (-not (Test-Path $out)) { 'hayabusa wrote no output'; $log | Select-Object -Last 5 | ForEach-Object { "$_" } } else {
$rows = @(Get-Content $out -Encoding UTF8 | ForEach-Object { $_ | ConvertFrom-Json })
'hayabusa: {0} detections of level low and above, {1}s' -f $rows.Count, [int]$clock.Elapsed.TotalSeconds
$rank = @{ emer = 6; crit = 5; high = 4; med = 3; low = 2; info = 1 }
$rows | Group-Object Level, RuleTitle | Sort-Object @{ e = { $rank[[string]$_.Group[0].Level] }; Descending = $true }, @{ e = 'Count'; Descending = $true } | Select-Object -First 25 | ForEach-Object {
  $g = $_.Group[-1]
  $mark = if ($rank[[string]$g.Level] -ge 4) { 'WARNING: ' } else { '' }
  '{0}{1} {2}x {3} (last {4}, {5})' -f $mark, $g.Level, $_.Count, $g.RuleTitle, $g.Timestamp, $g.Channel
}
}
}
[Console]::OutputEncoding = $old
Remove-Item -LiteralPath $work -Recurse -Force
$global:LASTEXITCODE = 0
"""

LOOKUPS["chainsaw_hunt"] = r"""$ErrorActionPreference = 'SilentlyContinue'
$tools = Join-Path $env:USERPROFILE '.jikimi\tools'
Get-ChildItem $env:TEMP -Directory -Filter 'jikimi-evtx-*' | Where-Object { $_.CreationTime -lt (Get-Date).AddMinutes(-10) } | Remove-Item -Recurse -Force
$work = Join-Path $env:TEMP ('jikimi-evtx-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Force $work | Out-Null
$ms = [long]__HOURS__ * 3600000
$read = @(); $denied = @()
foreach ($c in 'Security', 'System', 'Application', 'Microsoft-Windows-PowerShell/Operational', 'Microsoft-Windows-Windows Defender/Operational', 'Microsoft-Windows-TaskScheduler/Operational', 'Microsoft-Windows-TerminalServices-LocalSessionManager/Operational', 'Microsoft-Windows-Sysmon/Operational') {
  $f = Join-Path $work (($c -replace '[^A-Za-z]', '_') + '.evtx')
  wevtutil epl $c $f "/q:*[System[TimeCreated[timediff(@SystemTime) <= $ms]]]" 2>$null
  if ($LASTEXITCODE -eq 0 -and (Test-Path $f)) { $read += $c } else { $denied += $c }
}
'event logs of the last __HOURS__ h: read {0}; not readable or absent: {1}' -f ($read -join ', '), ($(if ($denied) { $denied -join ', ' } else { 'none' }))
if ($denied -contains 'Security') { 'WARNING: the Security log needs administrator rights and was not analysed, so no detection there does not mean clean' }
$clock = [Diagnostics.Stopwatch]::StartNew()
$old = [Console]::OutputEncoding; [Console]::OutputEncoding = [Text.Encoding]::UTF8
$dir = Join-Path $tools 'chainsaw\chainsaw'
$exe = Join-Path $dir 'chainsaw_x86_64-pc-windows-msvc.exe'
if (-not (Test-Path $exe)) { 'chainsaw is not installed under ' + $dir } else {
$out = Join-Path $work 'hunt.json'
$log = @(& $exe hunt $work -s (Join-Path $dir 'sigma\rules') --mapping (Join-Path $dir 'mappings\sigma-event-logs-all.yml') -r (Join-Path $dir 'rules') --level critical --level high --level medium --skip-errors --json -o $out 2>&1)
if (-not (Test-Path $out)) { 'chainsaw wrote no output'; $log | Select-Object -Last 5 | ForEach-Object { "$_" } } else {
$rows = @(Get-Content $out -Raw -Encoding UTF8 | ConvertFrom-Json | ForEach-Object { $_ })
'chainsaw: {0} detections of level medium and above, {1}s' -f $rows.Count, [int]$clock.Elapsed.TotalSeconds
$rank = @{ critical = 5; high = 4; medium = 3; low = 2; info = 1 }
$rows | Group-Object level, name | Sort-Object @{ e = { $rank[[string]$_.Group[0].level] }; Descending = $true }, @{ e = 'Count'; Descending = $true } | Select-Object -First 25 | ForEach-Object {
  $g = $_.Group[-1]
  $mark = if ($rank[[string]$g.level] -ge 4) { 'WARNING: ' } else { '' }
  '{0}{1} {2}x {3} (last {4})' -f $mark, $g.level, $_.Count, $g.name, $g.timestamp
}
}
}
[Console]::OutputEncoding = $old
Remove-Item -LiteralPath $work -Recurse -Force
$global:LASTEXITCODE = 0
"""

NATIVE = r"""$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class W {
  [StructLayout(LayoutKind.Sequential)] public struct R { public int L; public int T; public int Ri; public int B; }
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
  [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr hdc, uint flags);
  [DllImport("user32.dll")] public static extern IntPtr SendMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  [DllImport("dwmapi.dll")] public static extern int DwmGetWindowAttribute(IntPtr h, int a, out R r, int size);
}
'@
[void][W]::SetProcessDPIAware()
$dir = Join-Path $env:USERPROFILE '.jikimi\\run_reports'
New-Item -ItemType Directory -Force $dir | Out-Null
"""

FRAME = r"""$h = (Get-Process -Id %d).MainWindowHandle
$w = New-Object W+R; [void][W]::GetWindowRect($h, [ref]$w)
$f = New-Object W+R; [void][W]::DwmGetWindowAttribute($h, 9, [ref]$f, 16)
"""


def key():
    return os.environ["WA_KEY"]


def http(url, body=None, headers=None, timeout=90):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers=dict({"Content-Type": "application/json", "User-Agent": "pc-jikimi-run"}, **(headers or {})))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.load(res)
    except urllib.error.HTTPError as exc:
        if url == GUI_URL:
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
            row = http("%s/hosts/%s/commands" % (API, host), {"kind": "relay_exec", "params": {"steps": steps}}, auth)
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
            rows = http("%s/hosts/%s/commands?limit=20" % (API, host), None, auth)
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
$si = New-Object Diagnostics.ProcessStartInfo 'notepad.exe', ('"' + $file + '"')
$si.WindowStyle = 'Minimized'
$p = [Diagnostics.Process]::Start($si)
for ($i = 0; $i -lt 40 -and $p.MainWindowHandle -eq 0; $i++) { Start-Sleep -Milliseconds 250; $p.Refresh() }
if ($p.MainWindowHandle -eq 0) { $p.Kill(); throw 'no window' }
$h = $p.MainWindowHandle
[void][W]::SetWindowPos($h, [IntPtr]::Zero, -4000, 0, %d, %d, 0x14)
[void][W]::ShowWindow($h, 4)
[void][W]::SetWindowPos($h, [IntPtr]::Zero, -4000, 0, %d, %d, 0x14)
"pid=$($p.Id)\"""" % (name, WIDTH + 14, HEIGHT + 8, WIDTH + 14, HEIGHT + 8))
    return int(re.search(r"pid=(\d+)", out).group(1))


def screenshot(pid):
    size = int(re.search(r"len=(\d+)", pc(NATIVE + FRAME % pid + """Start-Sleep -Milliseconds 700
$full = New-Object Drawing.Bitmap ($w.Ri - $w.L), ($w.B - $w.T)
$g = [Drawing.Graphics]::FromImage($full); $hdc = $g.GetHdc()
[void][W]::PrintWindow($h, $hdc, 0); $g.ReleaseHdc($hdc)
$bmp = New-Object Drawing.Bitmap %d, %d
[Drawing.Graphics]::FromImage($bmp).DrawImage($full, -($f.L - $w.L), -($f.T - $w.T), $full.Width, $full.Height)
$enc = [Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object MimeType -eq 'image/jpeg'
$opt = New-Object Drawing.Imaging.EncoderParameters 1
$opt.Param[0] = New-Object Drawing.Imaging.EncoderParameter ([Drawing.Imaging.Encoder]::Quality), 40L
$ms = New-Object IO.MemoryStream
$bmp.Save($ms, $enc, $opt)
$b = [Convert]::ToBase64String($ms.ToArray())
[IO.File]::WriteAllText((Join-Path $dir 'shot.b64'), $b)
"len=$($b.Length)\"""" % (WIDTH, HEIGHT))).group(1))
    reads = ["[IO.File]::ReadAllText((Join-Path $env:USERPROFILE '.jikimi\\run_reports\\shot.b64')).Substring(%d, %d)" % (at, min(CHUNK, size - at)) for at in range(0, size, CHUNK)]
    data = ""
    for start in range(0, len(reads), 8):
        for ok, body in relay(reads[start:start + 8]):
            if not ok:
                raise RuntimeError("screenshot read failed")
            data += body
    pc("Remove-Item (Join-Path $env:USERPROFILE '.jikimi\\run_reports\\shot.b64'); 'removed'")
    if len(data) != size:
        raise RuntimeError("screenshot incomplete: %d of %d" % (len(data), size))
    return data


def click(pid, x, y):
    return pc(NATIVE + FRAME % pid + """$sx = $f.L + %d; $sy = $f.T + %d
$lp = [IntPtr][long](($sy -shl 16) -bor ($sx -band 0xFFFF))
$hit = [W]::SendMessage($h, 0x84, [IntPtr]::Zero, $lp)
if ($hit -eq [IntPtr]20) { [void][W]::PostMessage($h, 0x112, [IntPtr]0xF060, $lp); 'clicked' } else { "no close button at that point (hit $hit)" }""" % (x, y))


def window_alive(pid):
    return pc("Start-Sleep -Milliseconds 800; if (Get-Process -Id %d -ErrorAction SilentlyContinue) { 'alive' } else { 'gone' }" % pid) == "alive"


def gui_route(report_name):
    pid = open_window(report_name)
    say("gui window opened")
    try:
        for attempt in range(GUI_TRIES):
            started = time.time()
            image = screenshot(pid)
            prompt = "You are a GUI agent. Task: close this Notepad window using its close button.\nOutput exactly:\nThought: ...\nAction: click(start_box='(x,y)')"
            body = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image}}, {"type": "text", "text": prompt}]}], "temperature": 0, "max_tokens": 200}
            raw = http(GUI_URL, body, timeout=1200)["choices"][0]["message"].get("content") or ""
            point = re.search(r"Action:.*?\(\s*(\d+)\s*,\s*(\d+)", raw, re.S)
            row = {}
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


def script(text, args, stamp):
    hours = max(1, min(168, int(args.get("hours", 24))))
    text = text.replace("__HOURS__", str(hours)).replace("__NAME__", quote(str(args.get("name") or "")[:60]))
    text = text.replace("__HOST__", quote(str(args.get("host") or "")[:60]))
    text = text.replace("__PORT__", str(max(1, min(65535, int(args.get("port", 8080))))))
    first = max(1, min(65535, int(args.get("start", 1))))
    last = max(first, min(65535, first + 10999, int(args.get("end", first + 1023))))
    text = text.replace("__START__", str(first)).replace("__END__", str(last))
    return text.replace("__DAYS__", str(max(7, int(args.get("days", 30))))).replace("__COUNT__", str(max(1, min(10, int(args.get("count", 5)))))).replace("__STAMP__", stamp)


def mover(text, args, stamp):
    total, lines = {"moved": 0, "mb": 0}, []
    for _ in range(MOVE_ROUNDS):
        out = pc(script(WALK + text, args, stamp))
        got = dict(re.findall(r"(\w+)=([\d,]+)", out))
        lines.append(out)
        for key in total:
            total[key] += int(got.get(key, "0").replace(",", ""))
        if not int(got.get("left", "0").replace(",", "")) or not int(got.get("moved", "0").replace(",", "")):
            break
    return "total moved=%d mb=%d\n%s" % (total["moved"], total["mb"], lines[-1])


def code_patch(args):
    wa = API.rsplit("/jikimi/api", 1)[0]
    try:
        got = http(wa + "/code/op", {"op": "patch", "params": {"path": args["file"], "patch": args["patch"]}}, {"Authorization": "Bearer " + key()})
    except urllib.error.HTTPError as exc:
        return False, "patch refused %d: %s" % (exc.code, exc.read()[:600].decode("utf-8", "replace"))
    return bool(got.get("ok")), "patched %s backup=%s\n%s" % (os.path.basename(args["file"]), got.get("backup_id"), str(got.get("diff") or "")[:2500])


def run_tool(name, args, stamp, done):
    if name == "code_patch":
        return code_patch(args)
    if name in READS:
        return True, pc(script(READS[name], args, stamp))
    if name in LOOKUPS:
        return True, pc(script(LOOKUPS[name], args, stamp))
    if name == "temp_old":
        return True, pc(script(WALK + "$f = @(Get-Old); '{0} files {1:N0} MB older than __DAYS__ days' -f $f.Count, (($f | Measure-Object Length -Sum).Sum/1MB)", args, stamp))
    if name == "temp_quarantine":
        return True, mover(QUARANTINE, args, stamp)
    if name == "temp_restore":
        return True, mover(RESTORE, args, stamp)
    if name == "screen_close_report":
        report = "report-%s.txt" % stamp
        save_file(report, "\r\n\r\n".join("[%s]\r\n%s" % (n, o[:600]) for n, o in done))
        closed = gui_route(report)
        return closed, "report %s, closed by the screen model: %s" % (report, closed)
    raise ValueError("unknown tool " + name)


def screen_needed(job):
    return any(s["tool"] == "screen_close_report" for s in job["steps"])


def api(path, body=None):
    return http(API + path, body, {"Authorization": "Bearer " + key()})


LLM = "http://127.0.0.1:8083"


def xlam_plan(rid):
    try:
        given = api("/runner/%s/plan_input" % rid)
        prompt = http(LLM + "/apply-template", {"messages": [{"role": "user", "content": given["prompt"]}]}, timeout=120)["prompt"]
        body = {"raw": http(LLM + "/completion", {"prompt": prompt, "n_predict": 500, "temperature": 0, "json_schema": given["schema"], "cache_prompt": True}, timeout=600)["content"]}
    except Exception as exc:
        body = {"error": "%s: %s" % (type(exc).__name__, str(exc)[:80])}
    return api("/runner/%s/plan" % rid, body)["state"]


ADVISOR = "http://127.0.0.1:8084"


def advise(prompt, schema, tokens):
    try:
        text = http(ADVISOR + "/apply-template", {"messages": [{"role": "user", "content": prompt}]}, timeout=60)["prompt"]
    except Exception:
        text = "[INST] %s [/INST]" % prompt
    return http(ADVISOR + "/completion", {"prompt": text, "n_predict": tokens, "temperature": 0.2, "json_schema": schema}, timeout=600)["content"]


def security_opinion(rid):
    server = None
    started = time.time()
    try:
        given = api("/runner/%s/opinion_input" % rid)
        os.makedirs("models", exist_ok=True)
        subprocess.run(["curl", "-sSfL", "--retry", "3", "--max-time", "480", "-o", "models/advisor.gguf", "https://huggingface.co/%s/resolve/main/%s" % (given["repo"], given["file"])], check=True)
        binary = glob.glob(os.path.join(os.getcwd(), "llama", "**", "llama-server"), recursive=True)[0]
        env = dict(os.environ, LD_LIBRARY_PATH=os.path.dirname(binary))
        server = subprocess.Popen([binary, "-m", "models/advisor.gguf", "-c", "6144", "-t", "4", "--port", "8084"], env=env, stdout=open("advisor.log", "w"), stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                urllib.request.urlopen(ADVISOR + "/health", timeout=3).read()
                break
            except (OSError, urllib.error.URLError):
                time.sleep(3)
        say("advisor %s ready (%.0fs)" % (given["model"], time.time() - started))
        if given.get("items"):
            answers = []
            for item in given["items"]:
                try:
                    answers.append({"id": item["id"], "raw": advise(item["prompt"], item["schema"], 650)})
                except Exception as exc:
                    answers.append({"id": item["id"], "raw": "", "error": type(exc).__name__})
                say("advisor item %d/%d (%.0fs)" % (len(answers), len(given["items"]), time.time() - started))
            body = {"items": answers, "secs": round(time.time() - started, 1)}
        else:
            body = {"raw": advise(given["prompt"], given["schema"], 520), "secs": round(time.time() - started, 1)}
    except Exception as exc:
        body = {"error": "%s: %s" % (type(exc).__name__, str(exc)[:80]), "secs": round(time.time() - started, 1)}
    finally:
        if server:
            server.kill()
    try:
        got = api("/runner/%s/opinion" % rid, body)
        say("security opinion %s: %s (%.0fs)" % (got.get("model"), got.get("risk") or "none: " + str(got.get("error")), time.time() - started))
    except Exception as exc:
        say("security opinion not saved: %s" % type(exc).__name__)


def more_steps(job, index):
    try:
        api("/runner/%s/replan" % job["id"], {})
        end = time.time() + 780
        while True:
            time.sleep(5)
            cur = api("/runner/" + job["id"])
            if not cur.get("replanning"):
                break
            if time.time() > end:
                raise TimeoutError("replan")
    except Exception as exc:
        say("replan skipped: %s" % type(exc).__name__)
        return []
    fresh = cur["steps"][index:]
    if fresh:
        say("replanned: " + ", ".join(s["tool"] for s in fresh))
    return fresh


def run(job):
    done, queue, index, opined = [], list(job["steps"]), 0, False
    good = True
    while queue:
        step = queue.pop(0)
        started = time.time()
        try:
            ok, text = run_tool(step["tool"], step.get("args") or {}, job["id"], done)
        except Exception as exc:
            ok, text = False, "%s: %s" % (type(exc).__name__, str(exc)[:600])
        secs = round(time.time() - started, 1)
        done.append((step["tool"], text))
        api("/runner/%s/report" % job["id"], {"tool": step["tool"], "ok": ok, "text": text[:12000], "secs": secs})
        say("step %d %s %s (%.0fs)" % (index, step["tool"], "ok" if ok else "failed", secs))
        index += 1
        good = ok
        if not ok:
            queue = []
        if not queue:
            if good and not opined and job.get("advisor"):
                opined = True
                security_opinion(job["id"])
            queue = more_steps(job, index)
    return good


def main():
    rid = os.environ["RUN_ID"]
    if not re.fullmatch(r"j[0-9a-f]{12}", rid):
        raise SystemExit("bad run id")
    job = api("/runner/" + rid)
    if sys.argv[1:] == ["plan"]:
        with open(os.environ["GITHUB_OUTPUT"], "a") as fh:
            fh.write("screen=%s\nxlam=%s\n" % (str(screen_needed(job)).lower(), str(job["state"] == "runner_planning").lower()))
        say("steps: " + ", ".join(s["tool"] for s in job["steps"]))
        return 0
    if job["state"] == "runner_planning":
        state = xlam_plan(rid)
        say("small model plan: " + state)
        if state != "approved":
            return 0
        job = api("/runner/" + rid)
        say("steps: " + ", ".join(s["tool"] for s in job["steps"]))
    if job["state"] not in ("approved", "dispatched", "running"):
        raise SystemExit("job is not approved: " + job["state"])
    os.environ["PC_HOST"] = job["host"]
    ok = run(job)
    api("/runner/%s/report" % rid, {"state": "done" if ok else "failed"})
    say("job " + ("done" if ok else "failed"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
