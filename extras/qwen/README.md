# Qwen 감시자 숨김 실행

별도로 설치한 Qwen 감시자의 PowerShell 콘솔을 숨기는 Windows 런처입니다. 현황판 실행에는 필요하지 않습니다.

1. C# 컴파일러가 설치된 환경에서 이 폴더를 열고 `csc.exe /target:winexe /out:WatcherLauncher.exe WatcherLauncher.cs`를 실행합니다.
2. 기존 실행 파일과 스크립트를 백업하고, `-Queue` 인자를 지원하는 신뢰할 수 있는 `watcher.ps1`과 같은 폴더에 `WatcherLauncher.exe`와 `run.vbs`를 놓습니다.
3. 예약 작업에서 `wscript.exe`로 `run.vbs`를 실행하고 큐 번호(1~3)를 전달합니다. 기본값은 1입니다. 출력과 오류는 같은 폴더의 `launcher-qN.log`에 기록됩니다.
