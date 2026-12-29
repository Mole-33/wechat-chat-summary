param(
    [string]$Python = ""
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
if (-not $Python) {
    $Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $Python)) {
        throw "未找到 .venv，请先安装 requirements-dev.txt"
    }
}
$Name = "WeChatAISummary"

Push-Location $ProjectRoot
try {
    $Version = (& $Python -c "import config; print(config.APP_VERSION)").Trim()
    if ($LASTEXITCODE -ne 0 -or -not $Version) { throw "无法读取应用版本号" }

    $BuildDir = Join-Path $ProjectRoot "build"
    $IconPath = Join-Path $BuildDir "app_icon.ico"
    $VersionFile = Join-Path $BuildDir "version_info.txt"
    & $Python "tools\generate_icon.py" --ico $IconPath --version-file $VersionFile --version $Version
    if ($LASTEXITCODE -ne 0) { throw "生成应用图标与版本信息失败" }

    $CommonArgs = @(
        "--noconfirm",
        "--windowed",
        "--optimize", "2",
        "--icon", $IconPath,
        "--version-file", $VersionFile,
        "--add-data", "gui\static;gui\static",
        "--hidden-import", "winotify",
        "--hidden-import", "core.tray",
        "--hidden-import", "core.autostart",
        "--hidden-import", "core.mcp_server",
        "--collect-all", "winotify",
        "--exclude-module", "rich",
        "--exclude-module", "pytest",
        "--exclude-module", "_pytest",
        "--exclude-module", "pluggy",
        "--exclude-module", "iniconfig",
        "--exclude-module", "pygments",
        "--exclude-module", "PIL",
        "--exclude-module", "lxml",
        "--exclude-module", "defusedxml",
        "--exclude-module", "numpy",
        "--exclude-module", "pandas",
        "--exclude-module", "scipy",
        "--exclude-module", "matplotlib",
        "--exclude-module", "asyncio",
        "--exclude-module", "multiprocessing",
        "--exclude-module", "pydoc_data",
        "--exclude-module", "fractions",
        "--exclude-module", "statistics",
        "--exclude-module", "turtle",
        "--exclude-module", "tkinter",
        "--exclude-module", "unittest",
        "--exclude-module", "pydoc",
        "--exclude-module", "doctest",
        "--exclude-module", "pdb",
        "--exclude-module", "bdb",
        "--exclude-module", "idlelib",
        "--exclude-module", "turtledemo",
        "--exclude-module", "curses",
        "--exclude-module", "xmlrpc",
        "--exclude-module", "ftplib",
        "--exclude-module", "imaplib",
        "--exclude-module", "poplib",
        "--exclude-module", "smtplib",
        "--exclude-module", "nntplib",
        "--exclude-module", "telnetlib",
        "--exclude-module", "lib2to3",
        "--exclude-module", "pip",
        "--exclude-module", "setuptools",
        "--exclude-module", "wheel",
        "--exclude-module", "distutils",
        "--exclude-module", "ensurepip",
        "--exclude-module", "venv",
        "--exclude-module", "test"
    )

    # 1. 目录解压秒开便携版 (--onedir -> ZIP，仅首轮传 --clean，二轮复用分析缓存提速)
    & $Python -m PyInstaller --clean --onedir --name $Name @CommonArgs gui_app.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 便携目录版构建失败" }

    $Target = Join-Path $ProjectRoot "dist\$Name"
    Copy-Item -LiteralPath "README.md","Changelog.txt","LICENSE","THIRD_PARTY_NOTICES.md" -Destination $Target -Force
    Copy-Item -LiteralPath "vendor\LICENSE.wechatauto-replica" -Destination $Target -Force
    foreach ($PrivateName in @("data", "reports", "exports", "logs", ".secrets")) {
        $PrivatePath = Join-Path $Target $PrivateName
        if (Test-Path -LiteralPath $PrivatePath) {
            Remove-Item -LiteralPath $PrivatePath -Recurse -Force
        }
    }
    $PrivateFiles = Get-ChildItem -LiteralPath $Target -Recurse -File | Where-Object {
        $_.Name -match '(settings\.json|secrets\.bin|instance\.json|app\.log|\.db(?:-.*)?$|\.pem$|\.key$)'
    }
    if ($PrivateFiles) {
        throw "发布目录包含用户数据或密钥，已停止打包: $($PrivateFiles.FullName -join ', ')"
    }
    $Zip = Join-Path $ProjectRoot "dist\$Name-v$Version-windows-x64.zip"
    if (Test-Path -LiteralPath $Zip) { Remove-Item -LiteralPath $Zip -Force }
    Compress-Archive -Path "$Target\*" -DestinationPath $Zip -CompressionLevel Optimal
    $ZipHash = (Get-FileHash -LiteralPath $Zip -Algorithm SHA256).Hash.ToLowerInvariant()

    # 2. 单文件免解压绿色版 (--onefile -> 独立 .exe)
    $SingleExeBase = "$Name-v$Version-windows-x64"
    & $Python -m PyInstaller --onefile --name $SingleExeBase @CommonArgs gui_app.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 单文件 EXE 构建失败" }

    $Exe = Join-Path $ProjectRoot "dist\$SingleExeBase.exe"
    if (-not (Test-Path -LiteralPath $Exe)) { throw "未找到生成的单文件 EXE: $Exe" }
    $ExeHash = (Get-FileHash -LiteralPath $Exe -Algorithm SHA256).Hash.ToLowerInvariant()

    Write-Host "便携目录版构建完成: $Zip"
    Write-Host "ZIP SHA256: $ZipHash"
    Write-Host "单文件 EXE 构建完成: $Exe"
    Write-Host "EXE SHA256: $ExeHash"
} finally {
    Pop-Location
}
