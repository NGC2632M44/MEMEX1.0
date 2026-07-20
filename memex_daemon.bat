@echo off
REM MEMEX2.0 daemon 启动脚本（有窗口，便于排错）
REM 双击即可前台运行；Ctrl+C 停止
REM 用法：把此文件放项目根，cd /d "%~dp0" 自动切到脚本所在目录
cd /d "%~dp0"
python -m memex.daemon %*
