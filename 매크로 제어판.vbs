Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
scriptPath = fso.BuildPath(root, "tools\auto-hunt-control-panel.ps1")
pwshPath = "C:\Users\k1j1s\.cache\codex-runtimes\codex-primary-runtime\dependencies\native\powershell\pwsh.exe"
arguments = "-NoLogo -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & scriptPath & """"

' Run the panel elevated once so it can reliably stop workers that were
' started by an elevated session. Otherwise mode changes fail with Access Denied.
Set app = CreateObject("Shell.Application")
app.ShellExecute pwshPath, arguments, root, "runas", 0
