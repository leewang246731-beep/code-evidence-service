@echo off
rem load-env.cmd - fill the CALLER's environment from secrets.env.
rem For .cmd launchers only (GitNexus MCP launcher, manual analyze script).
rem The two services (daemon.js, rag_server.py) read secrets.env themselves.
rem
rem Rules (same as the two services):
rem   * a variable that is already set in the real environment always wins
rem   * only variables that are not set yet are filled from the file
rem   * lines starting with # are comments; every other line is KEY=VALUE
rem   * value may be wrapped in a pair of quotes (they are removed); spaces
rem     around KEY and VALUE are ignored; a UTF-8 BOM is ignored
rem   * file missing -> nothing to do, exit 0 (everything may come from the
rem     real environment instead)
rem
rem Usage:  call "C:\evidence-service\daemon\load-env.cmd" "path\to\secrets.env"
rem         (no argument -> secrets.env in the same directory as this script)
rem
rem How to rotate the key / password / embedding model: edit secrets.env,
rem then restart the two services (scheduled tasks GitNexusIndexDaemon and
rem GitNexusRagServer) and any MCP window that uses the launcher.
rem
rem IMPORTANT - no setlocal in this script, on purpose: variables set after
rem setlocal are thrown away when the called script returns, so nothing would
rem reach the launcher. The cost: the caller decides the delayed-expansion
rem state. Launchers call this right after their own
rem "setlocal disableDelayedExpansion"; if delayed expansion is on, a value
rem containing an exclamation mark gets corrupted (this script only warns).
rem
rem Parsing is done by node.exe with the SAME rules as the two services
rem (quotes, spaces, BOM); cmd alone cannot do it. node.exe is taken from
rem GN_NODE, else from the GitNexus offline package next to this folder.
rem Without node.exe the file is read the cmd way: KEY=VALUE lines only
rem (no quotes, no spaces around =, no BOM).
set "GN_SECRETS=%~1"
if not defined GN_SECRETS set "GN_SECRETS=%~dp0secrets.env"
if not exist "%GN_SECRETS%" exit /b 0
set "GN_DE=!"
if not defined GN_DE echo [WARN] load-env.cmd: delayed expansion is on, a value containing an exclamation mark will be corrupted. 1>&2
set "GN_DE="
set "GN_NODE=%GN_NODE%"
if not defined GN_NODE set "GN_NODE=%~dp0..\gitnexus-offline\nodejs\node.exe"
if exist "%GN_NODE%" goto with_node
echo [WARN] load-env.cmd: node.exe not found, reading the secrets file the cmd way (KEY=VALUE only: no quotes, no spaces around =, no BOM). 1>&2
for /f "usebackq eol=# delims=" %%L in ("%GN_SECRETS%") do (
  for /f "tokens=1 delims==" %%K in ("%%L") do (
    if not "%%K"=="%%L" if not defined %%K set "%%L"
  )
)
exit /b 0
:with_node
rem secrets-dump.js prints canonical KEY=VALUE lines using the daemon's own parser (same rules as the two services).
rem The command starts with a quoted path, so the whole command is wrapped in another pair of quotes (cmd /c would
rem otherwise strip the first and last quote and break the arguments).
for /f "usebackq eol=# delims=" %%L in (`""%GN_NODE%" "%~dp0secrets-dump.js" "%GN_SECRETS%""`) do (
  for /f "tokens=1 delims==" %%K in ("%%L") do (
    if not "%%K"=="%%L" if not defined %%K set "%%L"
  )
)
exit /b 0
