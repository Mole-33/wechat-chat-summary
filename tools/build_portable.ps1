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

    $OptimizeArgs = @("--optimize", "2")
    $OptimizeLevel = [int]$OptimizeArgs[1]
    $ExcludeModules = @(
        "rich",
        "pytest",
        "_pytest",
        "pluggy",
        "iniconfig",
        "pygments",
        "PIL",
        "lxml",
        "defusedxml",
        "numpy",
        "pandas",
        "scipy",
        "matplotlib",
        "asyncio",
        "multiprocessing",
        "pydoc_data",
        "fractions",
        "statistics",
        "turtle",
        "tkinter",
        "unittest",
        "pydoc",
        "doctest",
        "pdb",
        "bdb",
        "idlelib",
        "turtledemo",
        "curses",
        "xmlrpc",
        "ftplib",
        "imaplib",
        "poplib",
        "smtplib",
        "nntplib",
        "telnetlib",
        "lib2to3",
        "pip",
        "setuptools",
        "wheel",
        "distutils",
        "ensurepip",
        "venv",
        "test"
    )

    # Generate one shared PyInstaller spec under build\ so Analysis + PYZ run ONCE for both
    # --onedir (portable ZIP) and --onefile (standalone EXE), cutting build time ~40% with zero root litter.
    $SingleExeBase = "$Name-v$Version-windows-x64"
    $SpecPath = Join-Path $BuildDir "$Name.spec"
    $RootPy = $ProjectRoot.Replace("\", "/")
    $IconPy = $IconPath.Replace("\", "/")
    $VersionPy = $VersionFile.Replace("\", "/")
    $ExcludesPy = ($ExcludeModules | ForEach-Object { "'$_'" }) -join ", "
    $SpecContent = @"
# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

winotify_datas, winotify_binaries, winotify_hiddenimports = collect_all('winotify')
zstd_datas, zstd_binaries, zstd_hiddenimports = collect_all('zstandard')

a = Analysis(
    ['$RootPy/gui_app.py'],
    pathex=['$RootPy'],
    binaries=winotify_binaries + zstd_binaries,
    datas=[('$RootPy/gui/static', 'gui/static')] + winotify_datas + zstd_datas,
    hiddenimports=['winotify', 'zstandard', 'core.tray', 'core.autostart', 'core.mcp_server'] + winotify_hiddenimports + zstd_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[$ExcludesPy],
    noarchive=False,
    optimize=$OptimizeLevel,
)
pyz = PYZ(a.pure)

exe_dir = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='$Name',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version='$VersionPy',
    icon=['$IconPy'],
)
coll = COLLECT(
    exe_dir,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='$Name',
)

exe_onefile = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='$SingleExeBase',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version='$VersionPy',
    icon=['$IconPy'],
)
"@
    [IO.File]::WriteAllText($SpecPath, $SpecContent, [Text.UTF8Encoding]::new($false))
    & $Python -m PyInstaller --noconfirm --clean $SpecPath
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 统一构建（便携目录版 + 单文件 EXE）失败" }

    $Target = Join-Path $ProjectRoot "dist\$Name"
    $ZstdEntries = Get-ChildItem -LiteralPath (Join-Path $Target "_internal") -Recurse -ErrorAction SilentlyContinue | Where-Object { $_.FullName -match 'zstd|zstandard' }
    if (-not $ZstdEntries) {
        throw "构建校验失败：dist\$Name\_internal 缺少 zstandard 模块，微信 4.x 压缩消息将无法解压"
    }
    Copy-Item -LiteralPath "README.md","README.en.md","Changelog.txt","LICENSE","THIRD_PARTY_NOTICES.md" -Destination $Target -Force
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
