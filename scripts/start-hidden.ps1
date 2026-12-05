# 无窗口启动器
#
# 为什么存在
# ==========
# 原来的启动方式是 `Start-Process cmd.exe /c start.bat -WindowStyle Hidden`，
# 以及 `Start-Process launcher.bat -WindowStyle Hidden`。
#
# 问题：只要 fork 的是 cmd.exe / .bat，Windows 就会**先创建控制台窗口再隐藏**，
# 于是屏幕上会闪一下黑框。如果宿主进程本身没有控制台（比如从任务计划或
# 后台 job 里拉起），还会额外生成 conhost.exe。一天启动好几次，很难受。
#
# 关键认知
# --------
#   · cmd.exe 和 .bat 是"控制台应用"，创建时**必然**分配控制台。
#     -WindowStyle Hidden 只是"建好再藏"，挡不住那一帧。
#   · CREATE_NO_WINDOW (0x08000000) 才是"根本不分配控制台"。
#   · PowerShell 的 -WindowStyle Hidden 在多数情况下够用，但不如前者确定。
#
# 这个脚本给出两种方案：默认用 Start-Process（够用、简单），
# 加 -UseNative 走 CreateProcess + CREATE_NO_WINDOW（最干净）。
#
# 用法
# ====
#   pwsh -NoProfile -File start-hidden.ps1 -Target bridge
#   pwsh -NoProfile -File start-hidden.ps1 -Target bridge -UseNative
#   pwsh -NoProfile -File start-hidden.ps1 -Target tts -DryRun
#
# 注意：保存本文件必须是 **UTF-8 with BOM**。
# PowerShell 5.1 在没有 BOM 时会按 GBK 解析，中文注释就会变成语法错误。

param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('bridge', 'upstream', 'tts')]
    [string]$Target,

    # 最干净的启动方式：CreateProcess + CREATE_NO_WINDOW
    [switch]$UseNative,

    # 只打印将要执行的东西，不真的启动
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

# ── 路径（优先级：环境变量 > config/paths.json > 默认值）────────────────
$PATHS_CFG = $null
$pathsJson = Join-Path $PSScriptRoot '..\config\paths.json'
if (Test-Path $pathsJson) {
    try {
        $PATHS_CFG = Get-Content -Path $pathsJson -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
        Write-Warning "读取 config/paths.json 失败（忽略）: $_"
    }
}

function Resolve-ConfigValue {
    param(
        [string]$EnvName,
        [string]$CfgKey,
        [string]$Default = ''
    )
    $envVal = [Environment]::GetEnvironmentVariable($EnvName)
    if ($envVal) { return [Environment]::ExpandEnvironmentVariables($envVal) }
    if ($PATHS_CFG -and ($PATHS_CFG.PSObject.Properties.Name -contains $CfgKey)) {
        $cfgVal = [string]$PATHS_CFG.$CfgKey
        if ($cfgVal) { return [Environment]::ExpandEnvironmentVariables($cfgVal) }
    }
    return $Default
}

$NODE = Resolve-ConfigValue -EnvName 'DSH_NODE' -CfgKey 'node' -Default 'C:\Program Files\nodejs\node.exe'
$VENV_PY = Resolve-ConfigValue -EnvName 'TTS_PYTHON' -CfgKey 'tts_python' -Default 'python.exe'
$BRIDGE_DIR = Resolve-ConfigValue -EnvName 'BRIDGE_DIR' -CfgKey 'bridge_dir' -Default ''
$BRIDGE_ENTRY = Resolve-ConfigValue -EnvName 'BRIDGE_ENTRY' -CfgKey 'bridge_entry' -Default 'src\bridge.js'
$UPSTREAM_DIR = Resolve-ConfigValue -EnvName 'ONEBOT_UPSTREAM_DIR' -CfgKey 'onebot_upstream_dir' -Default ''
$TTS_SCRIPT = Resolve-ConfigValue -EnvName 'TTS_SCRIPT' -CfgKey 'tts_script' -Default ''

# ── 无窗口启动的核心 ─────────────────────────────────────────────────────
# CREATE_NO_WINDOW (0x08000000)：子进程不分配控制台。
# 用它启动的进程没有任何窗口，也不会闪。
#
# 下面三个细节都是"写了更正确"，而不是"不写就会炸"。这里如实说明，
# 免得后来的人看到这堆声明以为是过度工程而删掉：
#
#   · CharSet.Unicode + StringBuilder
#       原始声明漏了 CharSet，且用 string 传 lpCommandLine。实测在 .NET
#       Framework 4.8 / .NET 8 上，中文参数**仍然能正确传递**（2026-12-05
#       对照实验：旧写法与新写法的输出完全一致）。所以这不是一个会让中文
#       路径"必然失败"的 bug。
#       但它的语义是不确定的：结构体按 Unicode 布局，导入却按 Ansi 封送；
#       而 CreateProcess 的文档要求 lpCommandLine 是可写缓冲区（它会原地
#       修改字符串），传只读 string 属于未定义行为。不同 .NET 版本、不同
#       CLR 的封送实现可能给出不同结果。显式写清楚 = 消除这种不确定性。
#
#   · CloseHandle —— 这个是**真的会漏**，不是防御性写法。
#       实测：不关闭句柄调用 30 次，本进程句柄数增长 63（每次约 2.1 个，
#       即 hProcess + hThread）；关闭后同样 30 次只增长 3。
#       即使子进程已退出，这两个内核句柄仍要显式释放。守望进程每 2 分钟
#       轮询一次，服务频繁重启时泄漏会累积。
#
#   · STARTUPINFO 必须 CharSet.Unicode
#       否则结构体按 Ansi 布局，string 字段的偏移和长度都不对。
function Start-NoWindow {
    param(
        [string]$FilePath,
        [string]$Arguments,
        [string]$WorkingDirectory
    )

    if ($DryRun) {
        Write-Host "  [DryRun] $FilePath $Arguments  (cwd=$WorkingDirectory)"
        return
    }

    if (-not ('Win32.Proc' -as [type])) {
        Add-Type -Namespace Win32 -Name Proc -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll", SetLastError = true, CharSet = System.Runtime.InteropServices.CharSet.Unicode)]
public static extern bool CreateProcess(
    string lpApplicationName,
    System.Text.StringBuilder lpCommandLine,
    IntPtr lpProcessAttributes,
    IntPtr lpThreadAttributes,
    bool bInheritHandles,
    uint dwCreationFlags,
    IntPtr lpEnvironment,
    string lpCurrentDirectory,
    ref STARTUPINFO lpStartupInfo,
    out PROCESS_INFORMATION lpProcessInformation);

[System.Runtime.InteropServices.DllImport("kernel32.dll", SetLastError = true)]
public static extern bool CloseHandle(IntPtr hObject);

[System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential, CharSet = System.Runtime.InteropServices.CharSet.Unicode)]
public struct STARTUPINFO {
    public int cb;
    public string lpReserved;
    public string lpDesktop;
    public string lpTitle;
    public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
    public short wShowWindow;
    public short cbReserved2;
    public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
}

[System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential)]
public struct PROCESS_INFORMATION {
    public IntPtr hProcess, hThread;
    public int dwProcessId, dwThreadId;
}
'@
    }

    $si = New-Object Win32.Proc+STARTUPINFO
    $si.cb = [System.Runtime.InteropServices.Marshal]::SizeOf($si)
    $pi = New-Object Win32.Proc+PROCESS_INFORMATION

    $CREATE_NO_WINDOW = 0x08000000
    $cmdBuilder = New-Object System.Text.StringBuilder ('"' + $FilePath + '" ' + $Arguments)
    $cwd = if ($WorkingDirectory) { $WorkingDirectory } else { $null }

    $ok = [Win32.Proc]::CreateProcess(
        $FilePath, $cmdBuilder, [IntPtr]::Zero, [IntPtr]::Zero,
        $false, $CREATE_NO_WINDOW, [IntPtr]::Zero, $cwd,
        [ref]$si, [ref]$pi)

    if (-not $ok) {
        throw "CreateProcess 失败（Win32Error=$([System.Runtime.InteropServices.Marshal]::GetLastWin32Error())）"
    }
    # 必须立即关闭这两个句柄。子进程退出不会自动释放它们 ——
    # 实测每次调用泄漏约 2 个，长期轮询会累积（详见函数头注释）。
    [void][Win32.Proc]::CloseHandle($pi.hThread)
    [void][Win32.Proc]::CloseHandle($pi.hProcess)
    Write-Host "  ✅ 已启动 PID=$($pi.dwProcessId)（无窗口）"
}

# ── 桥接 ─────────────────────────────────────────────────────────────────
# 自动重启不在 PowerShell 里写 while 循环：
#   · Start-Job 会随父进程死掉；
#   · 前台循环会把调用方卡住。
# 所以桥接掉了由守望进程（watch-fish.py）或下一次启动脚本重新拉起。
function Start-Bridge {
    if (-not $BRIDGE_DIR) { throw 'BRIDGE_DIR 未设置（可用环境变量或 config/paths.json 配置）' }

    # 加固 state/ 目录 ACL（里面存着会话令牌）
    $hardener = Join-Path $BRIDGE_DIR 'scripts\harden-state-acl.mjs'
    if ((Test-Path $hardener) -and -not $DryRun) {
        Write-Host '[bridge] 加固 state/ ACL…'
        & $NODE $hardener --quiet 2>&1 | Out-Null
    }

    Write-Host '[bridge] 启动…'
    if ($DryRun) {
        Write-Host "  [DryRun] $NODE $BRIDGE_ENTRY  (cwd=$BRIDGE_DIR)"
        return
    }

    if ($UseNative) {
        Start-NoWindow -FilePath $NODE -Arguments $BRIDGE_ENTRY -WorkingDirectory $BRIDGE_DIR
    } else {
        Start-Process -FilePath $NODE `
            -ArgumentList $BRIDGE_ENTRY `
            -WorkingDirectory $BRIDGE_DIR `
            -WindowStyle Hidden `
            -PassThru | ForEach-Object { Write-Host "  ✅ 已启动 PID=$($_.Id)" }
    }
}

# ── 上游 OneBot 网关 ─────────────────────────────────────────────────────
function Start-Upstream {
    if (-not $UPSTREAM_DIR) { throw 'ONEBOT_UPSTREAM_DIR 未设置（可用环境变量或 config/paths.json 配置）' }

    $logDir = Join-Path $UPSTREAM_DIR 'logs'
    if (-not $DryRun -and -not (Test-Path $logDir)) {
        New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    }
    $log = Join-Path $logDir 'launcher.log'

    $verCheck = Join-Path $UPSTREAM_DIR 'check-node-version.cjs'
    if ((Test-Path $verCheck) -and -not $DryRun) {
        Write-Host '[upstream] 检查 node 版本…'
        & $NODE $verCheck *>> $log
        if ($LASTEXITCODE -ne 0) {
            "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] node version check failed" |
                Out-File -FilePath $log -Append -Encoding utf8
            Write-Host '[upstream] node 版本检查失败，退出'
            return
        }
    }

    Write-Host '[upstream] 启动…'
    if ($DryRun) {
        Write-Host "  [DryRun] $NODE ./index.mjs  (cwd=$UPSTREAM_DIR)"
        return
    }
    if ($UseNative) {
        Start-NoWindow -FilePath $NODE -Arguments './index.mjs' -WorkingDirectory $UPSTREAM_DIR
    } else {
        Start-Process -FilePath $NODE `
            -ArgumentList './index.mjs' `
            -WorkingDirectory $UPSTREAM_DIR `
            -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput $log `
            -RedirectStandardError "$log.err" `
            -ErrorAction Stop | ForEach-Object { Write-Host "  ✅ 已启动 PID=$($_.Id)" }
    }
}

# ── TTS 服务 ─────────────────────────────────────────────────────────────
function Start-Tts {
    if (-not $TTS_SCRIPT) { throw 'TTS_SCRIPT 未设置（可用环境变量或 config/paths.json 配置）' }
    Write-Host '[tts] 启动…'
    if ($DryRun) {
        Write-Host "  [DryRun] $VENV_PY $TTS_SCRIPT"
        return
    }
    $ttsDir = Split-Path $TTS_SCRIPT
    if ($UseNative) {
        Start-NoWindow -FilePath $VENV_PY -Arguments "`"$TTS_SCRIPT`"" -WorkingDirectory $ttsDir
    } else {
        Start-Process -FilePath $VENV_PY `
            -ArgumentList "`"$TTS_SCRIPT`"" `
            -WorkingDirectory $ttsDir `
            -WindowStyle Hidden -PassThru `
            -ErrorAction Stop | ForEach-Object { Write-Host "  ✅ 已启动 PID=$($_.Id)" }
    }
}

# ── 入口 ─────────────────────────────────────────────────────────────────
Write-Host "=== start-hidden.ps1 -Target $Target ==="
switch ($Target) {
    'bridge'   { Start-Bridge }
    'upstream' { Start-Upstream }
    'tts'      { Start-Tts }
}
