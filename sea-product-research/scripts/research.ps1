$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$workspace = Split-Path -Parent $project
$data = Join-Path $workspace 'sea-product-research-data'
$privatePython = Join-Path $data '.venv\Scripts\python.exe'
$bundlePython = Join-Path $env:USERPROFILE '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'

if (-not $args.Count) {
    'research.ps1 discover-skus | inquiry | import | attach | screen | prepare | evaluate | collect-fastmoss | study | access | confirm-quote | setup'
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
    $python = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($python -and $python.Source -notlike '*\WindowsApps\*') { return @($python.Source) }
    if (Test-Path -LiteralPath $bundlePython -PathType Leaf) { return @($bundlePython) }
    throw 'Python 3.10+ is required. Set SEA_RESEARCH_PYTHON to its full path.'
}

if ($action -eq 'setup') {
    if (-not (Test-Path -LiteralPath $privatePython -PathType Leaf)) {
        $base = @(Find-BasePython)
        $flags = @($base | Select-Object -Skip 1)
        & $base[0] @flags -X utf8 -m venv --without-pip (Join-Path $data '.venv')
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    Write-Output $privatePython
    exit 0
}

$entry = switch ($action) {
    { $_ -in 'discover-skus','inquiry','import','attach','screen','prepare','evaluate','collect-fastmoss' } { 'tools\opportunity_study.py' }
    'study' { 'tools\run_product_study.py' }
    'access' { 'tools\study_access.py' }
    'confirm-quote' { 'tools\confirm_purchase_quote.py' }
    default { throw "Unknown research command: $action" }
}
$pythonCommand = @(if (Test-Path -LiteralPath $privatePython -PathType Leaf) { $privatePython } else { Find-BasePython })
$pythonFlags = @($pythonCommand | Select-Object -Skip 1)
if ($action -notin 'study','access','confirm-quote') { $remaining = @($action) + $remaining }
$previousPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = $project
    & $pythonCommand[0] @pythonFlags -B -X utf8 (Join-Path $project $entry) @remaining
    exit $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $previousPath
}
