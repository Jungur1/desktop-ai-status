using System;
using System.IO;
using System.Diagnostics;
class Launcher {
 static int Main(string[] args) {
  if(args.Length!=1 || !System.Text.RegularExpressions.Regex.IsMatch(args[0],@"\A[123]\z")) return 2;
  string root=AppDomain.CurrentDomain.BaseDirectory;
  string log=Path.Combine(root,"launcher-q"+args[0]+".log");
  try {
   var info=new ProcessStartInfo(Path.Combine(Environment.SystemDirectory,@"WindowsPowerShell\v1.0\powershell.exe"),
    "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File \""+Path.Combine(root,"watcher.ps1")+"\" -Queue "+args[0]);
   info.WorkingDirectory=root;
   info.CreateNoWindow=true;
   info.UseShellExecute=false;
   info.RedirectStandardOutput=info.RedirectStandardError=true;
   using(var p=Process.Start(info)) {
    var output=p.StandardOutput.ReadToEndAsync();
    var error=p.StandardError.ReadToEndAsync();
    p.WaitForExit();
    string message=output.Result+error.Result;
    if(message.Length>0) File.AppendAllText(log,DateTime.Now+" "+message+Environment.NewLine);
    return p.ExitCode;
   }
  } catch(Exception e) { try { File.AppendAllText(log,e+Environment.NewLine); } catch {} return 1; }
 }
}
