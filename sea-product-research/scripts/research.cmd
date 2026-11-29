@echo off
setlocal
set "PROJECT=%~dp0.."
for %%I in ("%PROJECT%") do set "PROJECT=%%~fI"
set "PYTHONPATH=%PROJECT%;%PYTHONPATH%"

if defined SEA_RESEARCH_PYTHON (
    "%SEA_RESEARCH_PYTHON%" -B -X utf8 -m commerce_research %*
    exit /b %ERRORLEVEL%
)
where py >nul 2>nul
if %ERRORLEVEL%==0 (
    py -3 -B -X utf8 -m commerce_research %*
    exit /b %ERRORLEVEL%
)
where python >nul 2>nul
if %ERRORLEVEL%==0 (
    python -B -X utf8 -m commerce_research %*
    exit /b %ERRORLEVEL%
)
if exist "%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" (
    "%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" -B -X utf8 -m commerce_research %*
    exit /b %ERRORLEVEL%
)
echo Python 3.10+ is required. Set SEA_RESEARCH_PYTHON to python.exe path. 1>&2
exit /b 1
