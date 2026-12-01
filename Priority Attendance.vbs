Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

repoDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = repoDir & "\.venv\Scripts\pythonw.exe"
serverPy = repoDir & "\server.py"

If Not fso.FileExists(pythonw) Then
    MsgBox "Virtual environment not found. Running setup.bat first...", vbInformation, "Priority Attendance Agent"
    shell.Run """" & repoDir & "\setup.bat""", 1, True
End If

If fso.FileExists(pythonw) Then
    shell.CurrentDirectory = repoDir
    shell.Run """" & pythonw & """ """ & serverPy & """", 0, False
End If
