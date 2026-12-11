@echo off
rem ============================================================
rem  RAG service launcher (example; used by Task Scheduler)
rem
rem  Copy to  <DAEMON_HOME>\rag\rag-server.cmd  and replace:
rem    <DAEMON_HOME>  -> your install directory
rem    <PYTHON_EXE>   -> absolute path of the Python interpreter
rem                      (the virtual env that has jieba / rank-bm25 /
rem                       chromadb / pymysql / pypdf / python-docx / numpy)
rem
rem  PYTHONUTF8=1            : logs and file IO are always UTF-8
rem  PYTHONDONTWRITEBYTECODE : do not create __pycache__ in the repo
rem ============================================================
set PYTHONUTF8=1
set PYTHONDONTWRITEBYTECODE=1
cd /d <DAEMON_HOME>\rag
"<PYTHON_EXE>" rag_server.py 2>>"<DAEMON_HOME>\rag\rag-stderr.log"
