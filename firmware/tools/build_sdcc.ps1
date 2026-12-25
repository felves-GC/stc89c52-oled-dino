# Build the STC89C52RC dino firmware with SDCC 4.5.0 (ASCII-only script).
# Usage (from the firmware directory):
#   powershell -ExecutionPolicy Bypass -File .\tools\build_sdcc.ps1
# Override tool discovery with the SDCC and PACKIHX environment variables if needed.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$src = Join-Path $root 'src'
$out = Join-Path $root 'build'
New-Item -ItemType Directory -Force -Path $out | Out-Null
Copy-Item -Path (Join-Path $src '*.c'), (Join-Path $src '*.h') -Destination $out -Force
if ($env:SDCC) {
  $sdcc = $env:SDCC
} else {
  $sdccCmd = Get-Command sdcc -ErrorAction SilentlyContinue
  if ($sdccCmd) { $sdcc = $sdccCmd.Source } else { $sdcc = 'C:\Program Files\SDCC\bin\sdcc.exe' }
}
if ($env:PACKIHX) {
  $pack = $env:PACKIHX
} else {
  $packCmd = Get-Command packihx -ErrorAction SilentlyContinue
  if ($packCmd) { $pack = $packCmd.Source } else { $pack = Join-Path (Split-Path -Parent $sdcc) 'packihx.exe' }
}
if (-not (Test-Path -LiteralPath $sdcc)) { throw "sdcc not found: $sdcc (add it to PATH or set SDCC)" }
if (-not (Test-Path -LiteralPath $pack)) { throw "packihx not found: $pack (add it to PATH or set PACKIHX)" }
Push-Location $out
try {
  Get-ChildItem -File -Filter '*.rel' | Remove-Item -Force
  Remove-Item -LiteralPath 'main.ihx', 'main.hex' -ErrorAction SilentlyContinue
  foreach ($f in @('main.c', 'oled.c', 'mirror.c', 'buzzer.c')) {
    & $sdcc -mmcs51 --model-small --std-c11 --opt-code-size -c $f
    if ($LASTEXITCODE -ne 0) { throw "compile failed: $f" }
  }
  & $sdcc -mmcs51 --model-small --std-c11 --opt-code-size -o main.ihx main.rel oled.rel mirror.rel buzzer.rel
  if ($LASTEXITCODE -ne 0) { throw 'link failed' }
  & $pack main.ihx | Set-Content -LiteralPath main.hex -Encoding Ascii
  if ($LASTEXITCODE -ne 0) { throw 'packihx failed' }
  Write-Output 'BUILD_OK'
  Get-Item main.ihx, main.hex | Select-Object Name, Length
  Get-Content main.mem | Select-Object -Last 10
} finally { Pop-Location }
