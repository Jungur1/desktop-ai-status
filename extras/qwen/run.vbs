' Run watcher.ps1 without a window (used by Task Scheduler)
' Optional arg 1: queue number (1..3, default 1)
Set sh = CreateObject("WScript.Shell")
root = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
q = "1"
If WScript.Arguments.Count >= 1 Then
    If Trim(WScript.Arguments(0)) <> "" Then q = Trim(WScript.Arguments(0))
End If
sh.Run """" & root & "\WatcherLauncher.exe"" " & q, 0, True
