$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$bundlePython = if ($env:USERPROFILE) { Join-Path $env:USERPROFILE '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' } else { '' }

if (-not $args.Count) {
    'Usage: run.ps1 workbench | apify-search | reverse-lookup | db-import | db-list | db-detail | db-rescore | fetch-fx | db-clear | settings | discovery-fetch-amazon | discovery-fetch-apify | discovery-import-csv | discovery-filter | discovery-export-pending | discovery-save-eval | discovery-brief | discovery-promote | discovery-seeds | discovery-ingest-json | discovery-niche-report | discovery-purge-keyword | test [options]'
    exit 0
}

function Find-Python {
    if ($env:SKU_SCREENER_PYTHON) {
        if (-not (Test-Path -LiteralPath $env:SKU_SCREENER_PYTHON -PathType Leaf)) {
            throw 'SKU_SCREENER_PYTHON 必须指向有效的 Python 3.10+ 可执行文件。'
        }
        return @($env:SKU_SCREENER_PYTHON)
    }
    $launcher = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($launcher) { return @($launcher.Source, '-3') }
    foreach ($name in @('python', 'python3')) {
        $cmd = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd -and $cmd.Source -notlike '*\WindowsApps\*') { return @($cmd.Source) }
    }
    if ($bundlePython -and (Test-Path -LiteralPath $bundlePython -PathType Leaf)) { return @($bundlePython) }
    throw '未找到 Python 3.10+，请设置环境变量 SKU_SCREENER_PYTHON。'
}

$py = @(Find-Python)
$flags = @($py | Select-Object -Skip 1)
$prevPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = $project
    if ($args[0] -eq 'test') {
        $previousDataDir = $env:SKU_SCREENER_DATA_DIR
        $testRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
        $testDataDir = [IO.Path]::GetFullPath((Join-Path $testRoot ('sku-screener-tests-' + [guid]::NewGuid())))
        $testArgs = @($args | Select-Object -Skip 1)
        Push-Location -LiteralPath $project
        $createdTestDir = $false
        try {
            New-Item -ItemType Directory -Path $testDataDir | Out-Null
            $createdTestDir = $true
            $env:SKU_SCREENER_DATA_DIR = $testDataDir
            # unittest writes progress and its summary to stderr by default.
            & $py[0] @flags -B -X utf8 -c 'import sys; sys.stderr = sys.stdout; import unittest.__main__' discover -s tests -t . @testArgs
            exit $LASTEXITCODE
        } finally {
            $env:SKU_SCREENER_DATA_DIR = $previousDataDir
            Pop-Location
            if ($createdTestDir -and [IO.Path]::GetDirectoryName($testDataDir).TrimEnd('\', '/') -eq $testRoot.TrimEnd('\', '/')) {
                Remove-Item -LiteralPath $testDataDir -Recurse -Force
            }
        }
    }
    & $py[0] @flags -B -X utf8 -m sku_screener @args
    exit $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $prevPath
}
