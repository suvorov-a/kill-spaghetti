# kill-spaghetti: render SVG previews from bp_layout.py to PNG with headless Microsoft Edge,
# so an agent can look at them with an image viewer / Read tool.
#   powershell -NoProfile -File .claude/skills/kill-spaghetti/scripts/svg2png.ps1 <file.svg> [<file.svg> ...]
# Writes <file>.png next to each SVG. The window size follows the SVG width/height attributes
# (at least 200 px high). A render that takes longer than 45 s is killed and reported.
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Svg)

$edge = @(
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $edge) { Write-Error "Microsoft Edge not found"; exit 1 }

$profileDir = Join-Path $env:TEMP "kill-spaghetti-edge"
foreach ($s in $Svg) {
    $full = (Resolve-Path $s).Path
    $head = Get-Content -LiteralPath $full -TotalCount 1 -Encoding UTF8
    $w = 1600; $h = 900
    if ($head -match 'width="(\d+)" height="(\d+)"') { $w = [int]$Matches[1]; $h = [int]$Matches[2] }
    $h = [Math]::Max($h, 200)
    $png = [IO.Path]::ChangeExtension($full, ".png")
    if (Test-Path $png) { Remove-Item -LiteralPath $png -Force }
    $url = "file:///" + ($full -replace '\\', '/')
    $argv = @("--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
              "--user-data-dir=`"$profileDir`"", "--window-size=$w,$h", "--screenshot=`"$png`"", "`"$url`"")
    $p = Start-Process -FilePath $edge -ArgumentList $argv -PassThru -WindowStyle Hidden
    if (-not $p.WaitForExit(45000)) {
        try { $p.Kill() } catch { }
        Write-Output ("{0}  TIMEOUT (Edge did not finish in 45 s)" -f $full)
        continue
    }
    for ($i = 0; $i -lt 20 -and -not (Test-Path $png); $i++) { Start-Sleep -Milliseconds 100 }
    if (Test-Path $png) { Write-Output ("{0}  ({1}x{2})" -f $png, $w, $h) }
    else { Write-Output ("{0}  FAILED (no PNG written)" -f $full) }
}
