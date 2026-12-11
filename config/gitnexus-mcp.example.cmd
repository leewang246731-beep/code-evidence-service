@echo off
rem ============================================================
rem  GitNexus MCP launcher (example, offline / restricted network)
rem
rem  Copy to  <OFFLINE_HOME>\gitnexus-mcp.cmd  and adjust:
rem    <OFFLINE_HOME>  -> the offline GitNexus package root
rem    <DAEMON_HOME>   -> the evidence-service install directory
rem
rem  Usage:
rem    gitnexus-mcp.cmd                 follow the client's working directory
rem    gitnexus-mcp.cmd D:\path\to\repo pin a specific indexed repo
rem
rem  The embedding key is NOT in this file. It comes from:
rem    1) a real environment variable (always wins), or
rem    2) the shared secrets file used by 9999 / 9998:
rem       <DAEMON_HOME>\secrets.env  (or GITNEXUS_SECRETS_FILE)
rem  To rotate: edit that one file, then restart the services and the MCP client.
rem ============================================================
setlocal disableDelayedExpansion
set "GN_HOME=%~dp0"
set "GITNEXUS_NO_UPDATE_NOTIFIER=1"
set "HF_HOME=%GN_HOME%data\hf-cache"
set "GITNEXUS_LBUG_EXTENSION_INSTALL=load-only"
set "GITNEXUS_FTS_CJK_SEGMENTATION=none"

if exist "<DAEMON_HOME>\load-env.cmd" call "<DAEMON_HOME>\load-env.cmd" "%GITNEXUS_SECRETS_FILE%"

if not defined GITNEXUS_EMBEDDING_URL   set "GITNEXUS_EMBEDDING_URL=<EMBEDDING_BASE_URL>"
if not defined GITNEXUS_EMBEDDING_MODEL set "GITNEXUS_EMBEDDING_MODEL=embedding-3"
if not defined GITNEXUS_EMBEDDING_DIMS  set "GITNEXUS_EMBEDDING_DIMS=1024"
if not defined GITNEXUS_EMBEDDING_BATCH_SIZE set "GITNEXUS_EMBEDDING_BATCH_SIZE=64"
if not defined GITNEXUS_EMBEDDING_MIN_INTERVAL_MS set "GITNEXUS_EMBEDDING_MIN_INTERVAL_MS=100"

if not defined GITNEXUS_EMBEDDING_API_KEY goto no_key
goto key_ok
:no_key
echo [WARN] GITNEXUS_EMBEDDING_API_KEY is not set and the shared secrets file was not found. 1>&2
echo [WARN] Vector search will not work until the key is provided. 1>&2
:key_ok

set "GITNEXUS_DIR=%GN_HOME%data"
set "TEMP=%GN_HOME%tmp"
set "TMP=%GN_HOME%tmp"
set "PATH=%GN_HOME%nodejs;%PATH%"
if not "%~1"=="" set "GITNEXUS_MCP_DEFAULT_REPO=%~1"
"%GN_HOME%nodejs\node.exe" "%GN_HOME%app\node_modules\gitnexus\dist\cli\index.js" mcp
endlocal
