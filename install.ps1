<#
.SYNOPSIS
  The focus app's installer on this PC: a plan by default, -Apply to do it. Safe to run again.

.DESCRIPTION
  Each step says what it does, whether it is already done, and how to do it (the hub's installer, as Plantes').

  The deploy profile is kept in <state>\profile.json (the connector's state folder: $env:FOCUS_CONNECTOR_HOME, else
  ~\.focus-connector), which focus-connector serve reads:
  - local (no file): the PC alone, http://127.0.0.1:<Port>/;
  - network: the same connector, still bound to 127.0.0.1, reached from the phone through a public entry proxy
    (the owner's answer of 2026-12-07, ADR a recorded decision): Tailscale
    serves plain HTTP on this PC's tailnet address only, the entry proxy holds the HTTPS certificate of -Origin and
    forwards over the tailnet with the Host header "via" (Tailscale serve answers no other name). Each device pairs
    once with a one-time code (focus-connector pair, or the PC page's button).
  -Profile changes it; without -Profile the current one is kept.

.PARAMETER Apply
  Run the steps that are not done. Without it, only the plan is printed.

.PARAMETER DeployProfile
  (alias -Profile) local or network.

.PARAMETER Port
  The connector's port and the port Tailscale serves it on (default 8765).

.PARAMETER Origin
  network: the public HTTPS address the entry proxy answers, e.g. https://focus.example.sslip.io; a later run
  keeps the origin saved.

.EXAMPLE
  .\install.ps1
  .\install.ps1 -Profile network -Origin https://focus.example.sslip.io          # the plan
  .\install.ps1 -Profile network -Origin https://focus.example.sslip.io -Apply
  .\install.ps1 -Profile local -Apply       # back to the PC alone: the profile file removed, the serve turned off
#>
# -Profile binds to $DeployProfile: $PROFILE is PowerShell's own automatic variable.
param([switch]$Apply, [Alias('Profile')][ValidateSet('local', 'network')][string]$DeployProfile, [int]$Port = 8765, [string]$Origin)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$state = if ($env:FOCUS_CONNECTOR_HOME) { $env:FOCUS_CONNECTOR_HOME } else { Join-Path $HOME '.focus-connector' }
$profileFile = Join-Path $state 'profile.json'
$saved = if (Test-Path -LiteralPath $profileFile) { Get-Content -LiteralPath $profileFile -Raw | ConvertFrom-Json } else { $null }
$current = if ($saved) { $saved.profile } else { 'local' }
$target = if ($DeployProfile) { $DeployProfile } else { $current }
if (-not $Origin -and $saved -and $saved.origin) { $Origin = $saved.origin }
if ($Origin) {
    $Origin = $Origin.TrimEnd('/')
    if ($Origin -notmatch '^https://[^/]+$') { throw "focus: -Origin must be an https origin such as https://focus.example.sslip.io, not $Origin" }
}
if ($target -eq 'network' -and -not $Origin) { throw 'focus: the network profile needs -Origin https://focus.<the entry> (the address the entry proxy answers)' }

function Get-Python { $c = Get-Command python -ErrorAction SilentlyContinue; if ($c) { $c.Source } else { $null } }
# Where pip puts focus-connector.exe: Python's own Scripts folder, or the user's (a pip install --user, or pip's
# fallback when Python's folder is not writable), which is not on the PATH by default.
function Get-ConnectorExe {
    $py = Get-Python
    if (-not $py) { return $null }
    $dirs = & $py -c "import os, sysconfig; print(sysconfig.get_path('scripts')); print(sysconfig.get_path('scripts', os.name + '_user'))" 2>$null
    foreach ($d in @($dirs)) {
        if (-not $d) { continue }
        $exe = Join-Path $d.Trim() 'focus-connector.exe'
        if (Test-Path -LiteralPath $exe) { return $exe }
    }
    return $null
}
# Whether Python loads the package from this checkout: another clone's install puts the same command on the PATH.
function Test-ThisCheckout {
    $py = Get-Python
    if (-not $py) { return $false }
    $here = & $py -c "import os, sys, importlib.util as u; sys.path = [p for p in sys.path if p]; s = u.find_spec('focus_connector'); r = lambda p: os.path.normcase(os.path.realpath(p)); print(bool(s and s.origin and r(s.origin).startswith(os.path.join(r(sys.argv[1]), ''))))" (Join-Path $root 'src')
    return "$here".Trim() -eq 'True'
}
function Get-Tailscale {
    $cmd = Get-Command tailscale -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    if (-not $env:ProgramFiles) { return $null }      # not Windows
    $exe = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
    if (Test-Path -LiteralPath $exe) { return $exe }
    return $null
}
function Get-TailscaleStatus {
    $ts = Get-Tailscale
    if (-not $ts) { return $null }
    try { (& $ts status --json 2>$null | Out-String) | ConvertFrom-Json } catch { $null }
}
function Get-TailnetName { $s = Get-TailscaleStatus; if ($s -and $s.Self -and $s.Self.DNSName) { $s.Self.DNSName.TrimEnd('.') } else { $null } }
function Get-TailnetIp { $s = Get-TailscaleStatus; if ($s -and $s.Self -and $s.Self.TailscaleIPs) { @($s.Self.TailscaleIPs | Where-Object { $_ -match '^\d+\.' })[0] } else { $null } }
# The Host the entry proxy sends, since Tailscale serve answers only its own name (a 404 for any other).
function Get-ViaHost { $n = Get-TailnetName; if ($n) { "${n}:$Port" } else { $null } }
# Whether Tailscale serves plain HTTP on $Port (the tailnet only) to the local connector.
function Test-Served {
    $ts = Get-Tailscale; $n = Get-TailnetName
    if (-not $ts -or -not $n) { return $false }
    try { $cfg = (& $ts serve status --json 2>$null | Out-String) | ConvertFrom-Json } catch { return $false }
    $tcp = if ($cfg -and $cfg.TCP) { $cfg.TCP."$Port" } else { $null }
    $web = if ($cfg -and $cfg.Web) { $cfg.Web."${n}:$Port" } else { $null }
    return [bool]($tcp -and $tcp.HTTP -and $web -and $web.Handlers.'/'.Proxy -eq "http://127.0.0.1:$Port")
}
# The profile of the connector answering on $Port: none, local or network.
function Get-ServerProfile {
    try { $r = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/me" -TimeoutSec 2; if ($r.profile) { $r.profile } else { 'local' } }
    catch { if ($_.Exception.PSObject.Properties['Response'] -and $_.Exception.Response) { 'other' } else { 'none' } }
}
function Test-Entry { try { (Invoke-RestMethod -Uri "$Origin/api/me" -TimeoutSec 5).ok -eq $true } catch { $false } }
function Stop-Connector {
    & focus-connector stop --port $Port
    Write-Output "       start it again in this profile: brain --project app-focus up focus (or focus-connector serve --root <brain>)"
}

$steps = @(
    @{ name = 'python'; what = 'Python 3.10 or later, on the PATH'
       done = { $p = Get-Python; if (-not $p) { $false } else { [bool](& $p -c 'import sys; print(sys.version_info >= (3, 10))' | Select-String -SimpleMatch 'True' -Quiet) } }
       run = { throw 'install Python 3.10 or later (https://www.python.org), then run this again' } },
    @{ name = 'package'; what = 'the focus-connector command, from this checkout (pip install -e .)'
       done = { ([bool](Get-Command focus-connector -ErrorAction SilentlyContinue) -or [bool](Get-ConnectorExe)) -and (Test-ThisCheckout) }
       run = { & (Get-Python) -m pip install -e $root; if ($LASTEXITCODE) { throw "pip install failed ($LASTEXITCODE)" } } },
    @{ name = 'path'; what = "focus-connector on the PATH (brain up focus runs it by name)$(if (-not (Get-Command focus-connector -ErrorAction SilentlyContinue) -and (Get-ConnectorExe)) { ': add ' + (Split-Path -Parent (Get-ConnectorExe)) + ' to your user PATH' })"
       done = { [bool](Get-Command focus-connector -ErrorAction SilentlyContinue) }
       run = { $exe = Get-ConnectorExe
               if (-not $exe) { throw 'focus-connector.exe was not found in Python''s Scripts folders after pip install' }
               $dir = Split-Path -Parent $exe
               $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
               if (@($userPath -split ';') -notcontains $dir) {
                   [Environment]::SetEnvironmentVariable('Path', $(if ($userPath) { $userPath.TrimEnd(';') + ';' + $dir } else { $dir }), 'User')
               }
               $env:Path = $env:Path.TrimEnd(';') + ';' + $dir
               Write-Output "       $dir added to your user PATH: a new terminal sees it (in this one: `$env:Path += ';$dir')" } }
)

if ($target -eq 'network') {
    $steps += @(
        @{ name = 'tailscale'; what = 'Tailscale installed on this PC (the phone needs no Tailscale: it opens the public entry)'
           done = { [bool](Get-Tailscale) }
           run = { throw 'install Tailscale (https://tailscale.com/download) on this PC, then run this again' } },
        @{ name = 'tailnet'; what = "this PC signed in to the tailnet (the entry proxy reaches it there)"
           done = { $s = Get-TailscaleStatus; [bool]($s -and $s.BackendState -eq 'Running') }
           run = { throw "sign this PC in to the tailnet (a self-hosted Headscale: & '$(Get-Tailscale)' up --login-server https://<its address>, then approve the node there), then run this again" } },
        @{ name = 'serve'; what = "Tailscale serves http://<this PC's tailnet address>:$Port (the tailnet only) to the connector"
           done = { Test-Served }
           run = { & (Get-Tailscale) serve --bg --yes --http=$Port "http://127.0.0.1:$Port"; if ($LASTEXITCODE) { throw "tailscale serve failed ($LASTEXITCODE)" } } },
        @{ name = 'profile'; what = "$profileFile`: the network profile at $Origin"
           done = { if (-not (Test-Path -LiteralPath $profileFile)) { $false } else { $p = Get-Content -LiteralPath $profileFile -Raw | ConvertFrom-Json; $p.profile -eq 'network' -and $p.origin -eq $Origin -and [string]$p.via -eq [string](Get-ViaHost) } }
           run = { $via = Get-ViaHost; if (-not $via) { throw 'no tailnet name yet' }
                   New-Item -ItemType Directory -Force -Path $state | Out-Null
                   $p = [ordered]@{ v = 1; profile = 'network'; origin = $Origin; via = $via; entry = $true; port = $Port }
                   # Without a byte-order mark (Windows PowerShell's -Encoding utf8 writes one).
                   [IO.File]::WriteAllText($profileFile, ($p | ConvertTo-Json), (New-Object System.Text.UTF8Encoding $false)) } },
        @{ name = 'restart'; what = 'no connector left running in the local profile (the next start reads the network one)'
           done = { (Get-ServerProfile) -ne 'local' }
           run = { Stop-Connector } },
        @{ name = 'entry'; what = "the entry proxy answers $Origin with this PC's connector (it must run: brain --project app-focus up focus)"
           done = { Test-Entry }
           run = { $ip = Get-TailnetIp; $via = Get-ViaHost
                   throw "route $Origin at the entry proxy (its HTTPS certificate) to http://$(if ($ip) { $ip } else { '<this PC tailnet address>' }):$Port over the tailnet, sending the Host header $(if ($via) { $via } else { '<this PC tailnet name>:' + $Port }) (with Caddy: reverse_proxy <ip>:$Port { header_up Host <via> }, and flush_interval -1 for the lease's event stream); start the connector and run this again" } }
    )
} elseif ($current -eq 'network') {
    $steps += @(
        @{ name = 'profile'; what = "back to the local profile: $profileFile removed"
           done = { -not (Test-Path -LiteralPath $profileFile) }
           run = { Remove-Item -LiteralPath $profileFile } },
        @{ name = 'serve'; what = "Tailscale no longer serves port $Port"
           done = { -not (Test-Served) }
           run = { & (Get-Tailscale) serve "--http=$Port" off; if ($LASTEXITCODE) { throw "tailscale serve off failed ($LASTEXITCODE)" } } },
        @{ name = 'restart'; what = 'no connector left running in the network profile'
           done = { (Get-ServerProfile) -ne 'network' }
           run = { Stop-Connector } }
    )
}
Write-Output "profile: $current$(if ($target -ne $current) { " -> $target" })"

$todo = 0
foreach ($s in $steps) {
    $isDone = [bool](& $s.done)
    Write-Output ("[{0}] {1,-10} {2}" -f $(if ($isDone) { 'done' } else { 'todo' }), $s.name, $s.what)
    if (-not $isDone) {
        $todo++
        if ($Apply) { & $s.run; Write-Output "       -> done" }
    }
}
$originHint = if ($Origin -and -not ($saved -and $saved.origin -eq $Origin)) { " -Origin $Origin" } else { '' }
if (-not $Apply -and $todo -gt 0) { Write-Output "$todo step(s) to do: run .\install.ps1$(if ($target -ne $current) { " -Profile $target" })$originHint -Apply" }
