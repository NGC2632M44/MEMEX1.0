' MEMEX2.0 daemon 开机自启脚本（静默无窗口）
' 用法：把此文件复制到 shell:startup 目录（Win+R 输 shell:startup）
' 开机后自动以 pythonw 静默运行 python -m memex.daemon
' 日志在 <base>/data/daemon.log
' 注意：把下面的 base 改成你的项目根目录

Set WshShell = CreateObject("Wscript.Shell")
base = WshShell.CurrentDirectory
WshShell.CurrentDirectory = base
' pythonw 无窗口常驻；0=隐藏窗口；False=不等待
WshShell.Run "pythonw -m memex.daemon", 0, False
