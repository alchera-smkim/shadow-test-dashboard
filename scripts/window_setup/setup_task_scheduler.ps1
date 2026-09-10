<#
Docker 없는 PC 에서 eKYC S3 백업을 Windows 작업 스케줄러에 등록한다.
관리자 권한 PowerShell 에서 실행 (SYSTEM 계정으로 등록하려면 관리자 권한 필요).

사용 전 준비:
    cd <ToolDir>
    python -m venv venv
    venv\Scripts\pip install -r requirements.txt
    .env 파일 작성 (AWS_BUCKET_NAME, AWS_REGION, AWS_ACCESS_KEY, AWS_SECRET_KEY, PREFIXES)
    OUT_DIR 은 .env 에 설정한다. 생략하면 프로젝트 내부 download 폴더를 사용한다.

-OutDir 을 지정하면 .env 의 OUT_DIR 보다 우선한다.

사용 예:
    .\scripts\window_setup\setup_task_scheduler.ps1                                          # .env OUT_DIR 또는 download 사용
    .\scripts\window_setup\setup_task_scheduler.ps1 -ToolDir "D:\ekyc" -OutDir "D:\ekyc\download" -Time "02:30"
#>
param(
    [string]$ToolDir = (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)),
    [string]$OutDir = "",
    [string]$TaskName = "eKYC S3 Backup",
    [string]$Time = "03:00"
)

$PythonExe = Join-Path $ToolDir "venv\Scripts\python.exe"
$ScriptPath = Join-Path $ToolDir "scripts\backup\backup_images.py"

if (-not (Test-Path $PythonExe)) {
    Write-Error "venv 가 없습니다. 먼저 이 명령으로 만드세요:`n  cd `"$ToolDir`"`n  python -m venv venv`n  venv\Scripts\pip install -r requirements.txt"
    exit 1
}
if (-not (Test-Path $ScriptPath)) {
    Write-Error "backup_images.py 를 찾을 수 없습니다: $ScriptPath"
    exit 1
}
if (-not (Test-Path (Join-Path $ToolDir ".env"))) {
    Write-Warning ".env 파일이 안 보입니다 ($ToolDir\.env). 등록은 계속하지만, 실행 시 --bucket/AWS 키 없음 오류가 날 수 있습니다."
}

# --schedule 은 안 준다 — 상주 대신 Task Scheduler 가 매일 깨워서 1회 실행하고 끝나는 방식.
$ScriptArguments = "`"$ScriptPath`""
if ($OutDir) {
    $ScriptArguments += " --out `"$OutDir`""
}
$Action = New-ScheduledTaskAction -Execute $PythonExe `
    -Argument $ScriptArguments `
    -WorkingDirectory $ToolDir

$Trigger = New-ScheduledTaskTrigger -Daily -At $Time

$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -RunOnlyIfNetworkAvailable `
    -DontStopOnIdleEnd

# SYSTEM 계정으로 등록 — 비밀번호 저장/입력이 필요 없고, 로그인 여부와 무관하게 실행된다.
Register-ScheduledTask -TaskName $TaskName `
    -Action $Action -Trigger $Trigger -Settings $Settings `
    -User "SYSTEM" -RunLevel Highest -Force | Out-Null

Write-Host "등록 완료: '$TaskName' — 매일 $Time 에 SYSTEM 권한으로 실행됩니다(로그인 여부 무관)."
Write-Host "확인:   Get-ScheduledTask -TaskName '$TaskName' | Get-ScheduledTaskInfo"
Write-Host "수동 실행 테스트:   Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "삭제:   Unregister-ScheduledTask -TaskName '$TaskName' -Confirm:`$false"
