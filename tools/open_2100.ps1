$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$release = Join-Path $root 'deployment/windows-x64/2.10.0'
$archive = Join-Path $release 'UWB_Board_Programmer_2_10_0_Windows_x64.zip'
$expected = ((Get-Content -LiteralPath (Join-Path $release 'SHA256SUMS.txt') -First 1) -split '\s+')[0]
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $expected) {
    throw 'Invalid ZIP checksum. Download the release again.'
}
$base = Join-Path $env:LOCALAPPDATA "UWBBoardProgrammer/2.10.0"
$exe = Join-Path $base 'UWB Board Programmer 2.10.0.exe'
if (!(Test-Path -LiteralPath $base)) {
    $tempDir = Join-Path $env:TEMP ('UWB2100-' + [guid]::NewGuid())
    Expand-Archive -LiteralPath $archive -DestinationPath $tempDir
    New-Item -ItemType Directory -Force -Path (Split-Path $base) | Out-Null
    Move-Item -LiteralPath (Join-Path $tempDir 'UWB Board Programmer 2.10.0') -Destination $base
}
if (!(Test-Path -LiteralPath $exe)) { throw 'Incomplete installation. Extract the verified ZIP to a fresh folder.' }
Start-Process -FilePath $exe -WorkingDirectory $base
