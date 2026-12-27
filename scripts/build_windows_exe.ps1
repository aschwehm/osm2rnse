# Optional: package the GUI as a standalone Windows .exe (dist\osm2rnse-gui.exe).
# Needs Python 3.11+ and PyInstaller (build-time only):  py -m pip install pyinstaller
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) { $python = 'python' }

& $python -c "import sys, PyInstaller; sys.exit(sys.version_info < (3, 11))"
if ($LASTEXITCODE -ne 0) {
    throw "Python 3.11+ with PyInstaller required:  $python -m pip install pyinstaller"
}

$work = Join-Path $root 'build\pyinstaller'
New-Item -ItemType Directory -Force -Path $work | Out-Null
$entry = Join-Path $work 'osm2rnse_gui_entry.py'
# freeze_support() must run first: every worker process starts the .exe again and would open another GUI
Set-Content -Path $entry -Encoding ascii -Value @(
    'import multiprocessing'
    'if __name__ == "__main__":'
    '    multiprocessing.freeze_support()'
    '    from osm2rnse.gui import main'
    '    raise SystemExit(main())'
)

$src = Join-Path $root 'src'
$fonts = Join-Path $src 'osm2rnse\assets\fonts'
& $python -m PyInstaller --noconfirm --clean --onefile --console --name osm2rnse-gui `
    --paths $src `
    --add-data "$fonts\*.woff2;osm2rnse/assets/fonts" `
    --distpath (Join-Path $root 'dist') `
    --workpath $work `
    --specpath $work `
    $entry
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE" }

$exe = Join-Path $root 'dist\osm2rnse-gui.exe'
& $exe --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Smoke check failed for $exe" }

Write-Host "Built $exe"
