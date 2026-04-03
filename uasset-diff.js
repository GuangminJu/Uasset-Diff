var shell = WScript.CreateObject("WScript.Shell");
var fso = new ActiveXObject("Scripting.FileSystemObject");

if (WScript.Arguments.length < 2) {
    WScript.Echo("Usage: uasset-diff.js <base> <mine>");
    WScript.Quit(2);
}

function dq(value) {
    return '"' + String(value).replace(/"/g, '""') + '"';
}

var baseFile = WScript.Arguments.Item(0);
var mineFile = WScript.Arguments.Item(1);

var repoDir = fso.GetParentFolderName(WScript.ScriptFullName);
var pythonExe = "python";
var textTool = repoDir + "\\uasset_diff.py";
var mergeExe = "C:\\Program Files\\TortoiseGit\\bin\\TortoiseGitMerge.exe";

var tempDir = shell.ExpandEnvironmentStrings("%TEMP%") + "\\uasset-diff";
if (!fso.FolderExists(tempDir)) {
    fso.CreateFolder(tempDir);
}

var stamp = String(new Date().getTime());
var leftTxt = tempDir + "\\left-" + stamp + ".txt";
var rightTxt = tempDir + "\\right-" + stamp + ".txt";
var leftErr = tempDir + "\\left-" + stamp + ".err.txt";
var rightErr = tempDir + "\\right-" + stamp + ".err.txt";
var leftTitle = fso.GetFileName(baseFile);
var rightTitle = fso.GetFileName(mineFile);

var dumpLeft =
    "cmd.exe /d /c " +
    dq(dq(pythonExe) + " " + dq(textTool) + " summary " + dq(baseFile) + " > " + dq(leftTxt) + " 2> " + dq(leftErr));
var dumpRight =
    "cmd.exe /d /c " +
    dq(dq(pythonExe) + " " + dq(textTool) + " summary " + dq(mineFile) + " > " + dq(rightTxt) + " 2> " + dq(rightErr));

var rc = shell.Run(dumpLeft, 0, true);
if (rc !== 0) {
    var msg = "Failed to generate left summary.";
    if (fso.FileExists(leftErr)) {
        var ts = fso.OpenTextFile(leftErr, 1);
        msg = msg + "\n\n" + ts.ReadAll();
        ts.Close();
    }
    WScript.Echo(msg);
    WScript.Quit(rc);
}

rc = shell.Run(dumpRight, 0, true);
if (rc !== 0) {
    var msg2 = "Failed to generate right summary.";
    if (fso.FileExists(rightErr)) {
        var ts2 = fso.OpenTextFile(rightErr, 1);
        msg2 = msg2 + "\n\n" + ts2.ReadAll();
        ts2.Close();
    }
    WScript.Echo(msg2);
    WScript.Quit(rc);
}

var mergeCmd =
    dq(mergeExe) +
    " /base:" + dq(leftTxt) +
    " /mine:" + dq(rightTxt) +
    " /basename:" + dq(leftTitle) +
    " /minename:" + dq(rightTitle);

shell.Run(mergeCmd, 1, false);
