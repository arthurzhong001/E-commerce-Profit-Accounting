$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$workspace = Split-Path -Parent $project
$data = if ($env:SEA_RESEARCH_DATA_DIR) { $env:SEA_RESEARCH_DATA_DIR } else { Join-Path $workspace 'sea-product-research-data' }
$privatePython = Join-Path $data '.venv\Scripts\python.exe'
$bundlePython = if ($env:USERPROFILE) { Join-Path $env:USERPROFILE '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' } else { '' }

if (-not $args.Count) {
    'research.ps1 search-suppliers | browser-capture-batch | check-node | quick-screen | calc-sku | search-baidu-b2b | search-yiwugo | fetch-yiwugo | browser-open | browser-capture | diagnostics | fetch-fx | discover-skus | inquiry | import | attach | screen | prepare | evaluate | collect-fastmoss | study | access | confirm-quote | setup'
    exit 0
}
$action = [string]$args[0]
$remaining = @($args | Select-Object -Skip 1)

function Find-BasePython {
    if ($env:SEA_RESEARCH_PYTHON) {
        if (-not (Test-Path -LiteralPath $env:SEA_RESEARCH_PYTHON -PathType Leaf)) {
            throw 'SEA_RESEARCH_PYTHON needs the full path to Python 3.10+.'
        }
        return @($env:SEA_RESEARCH_PYTHON)
    }
    $launcher = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($launcher) { return @($launcher.Source, '-3') }
    foreach ($name in @('python', 'python3')) {
        $pyCmd = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($pyCmd -and $pyCmd.Source -notlike '*\WindowsApps\*') { return @($pyCmd.Source) }
    }
    if ($bundlePython -and (Test-Path -LiteralPath $bundlePython -PathType Leaf)) { return @($bundlePython) }
    throw 'Python 3.10+ is required. Set SEA_RESEARCH_PYTHON to its full path.'
}

if ($action -eq 'setup') {
    New-Item -ItemType Directory -Force -Path $data | Out-Null
    if (-not (Test-Path -LiteralPath $privatePython -PathType Leaf)) {
        $base = @(Find-BasePython)
        $flags = @($base | Select-Object -Skip 1)
        & $base[0] @flags -X utf8 -m venv (Join-Path $data '.venv')
        if ($LASTEXITCODE -ne 0) {
            & $base[0] @flags -X utf8 -m venv --without-pip (Join-Path $data '.venv')
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }
    }
    Write-Output $privatePython
    exit 0
}

$pythonCommand = @(if (Test-Path -LiteralPath $privatePython -PathType Leaf) { $privatePython } else { Find-BasePython })
$pythonFlags = @($pythonCommand | Select-Object -Skip 1)
$previousPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = $project
    & $pythonCommand[0] @pythonFlags -B -X utf8 -m commerce_research $action @remaining
    exit $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $previousPath
}
