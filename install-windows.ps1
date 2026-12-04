# VoiceNote 安装脚本（Windows）
#
# 用法（在本仓库根目录，普通 PowerShell 窗口，不需要管理员）：
#   powershell -ExecutionPolicy Bypass -File .\install-windows.ps1
#
# 可选开关：
#   -Yes          不问问题（下载模型默认回答“是”）
#   -SkipModel    不下载转写模型（之后用 .\voicenote.cmd download-model 下）
#   -SkipFfmpeg   不下载 ffmpeg（自己已经装了的话）
#
# 做四件事：
#   1. 建 .venv（Python 3.12）
#   2. 装 GPU 版 PyTorch（CUDA 12.6 轮子，自带运行时，不用另装 CUDA Toolkit）
#   3. 装 faster-whisper / pyannote（含 CTranslate2 要的 cuBLAS、cuDNN）
#   4. 下载 ffmpeg（转码和播放副本要用）到 .runtime\ffmpeg，再按需下载转写模型
#
# 想用 NVIDIA 显卡：装最新驱动即可，本脚本会自己带 CUDA 运行时。没有显卡也能装，
# 运行时会自动退回 CPU（转写照样能用，只是慢一些）。

param(
  [switch]$Yes,
  [switch]$SkipModel,
  [switch]$SkipFfmpeg
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'      # Invoke-WebRequest 的进度条会让下载慢十几倍
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$hasUv = [bool](Get-Command uv -ErrorAction SilentlyContinue)
$py = "$root\.venv\Scripts\python.exe"

# ---------------------------------------------------------------- 工具函数
function Invoke-Checked {
  # 外部命令（pip / uv / python）失败不会触发 $ErrorActionPreference='Stop'，要自己看退出码
  param([string]$What, [scriptblock]$Run, [switch]$WarnOnly)
  & $Run | Out-Host            # 输出直接显示；不然它会混进函数的返回值，调用方的 | Out-Null 还会把 pip 的输出吞掉
  if ($LASTEXITCODE -ne 0) {
    if ($WarnOnly) { Write-Host "⚠ $What 没成功（退出码 $LASTEXITCODE），继续" -ForegroundColor Yellow; return $false }
    throw "$What 失败（退出码 $LASTEXITCODE）"
  }
  return $true
}

function Install-Packages {
  # 有 uv 就用 uv pip（uv venv 建出来的环境里没有 pip）；没有 uv 就用 venv 自带的 pip
  param([string[]]$Packages, [string]$Index = "", [string]$ExtraIndex = "", [string[]]$More = @())
  if ($hasUv) {
    $a = @("pip", "install", "--python", $py)
    if ($Index) { $a += @("--index-url", $Index) }
    if ($ExtraIndex) { $a += @("--extra-index-url", $ExtraIndex, "--index-strategy", "unsafe-best-match") }
    & uv @a @More @Packages
  } else {
    $a = @("-m", "pip", "install", "--disable-pip-version-check")
    if ($Index) { $a += @("--index-url", $Index) }
    if ($ExtraIndex) { $a += @("--extra-index-url", $ExtraIndex) }
    & $py @a @More @Packages
  }
}

function Find-Python {
  # 没有 uv 时才用到：系统自带的 python.exe 常常只是 Microsoft Store 的占位程序，要验证它真能跑
  foreach ($cand in @("py", "python3.12", "python3.11", "python3.10", "python")) {
    $cmd = Get-Command $cand -ErrorAction SilentlyContinue
    if (-not $cmd) { continue }
    $args2 = if ($cand -eq "py") { @("-3", "-c", "import sys; print('%d.%d' % sys.version_info[:2])") } else { @("-c", "import sys; print('%d.%d' % sys.version_info[:2])") }
    try { $v = & $cmd.Source @args2 2>$null } catch { continue }
    if ($LASTEXITCODE -eq 0 -and "$v" -match '^3\.(1[0-9])$') {
      if ($cand -eq "py") { return @($cmd.Source, "-3") } else { return @($cmd.Source) }
    }
  }
  throw "找不到 Python 3.10+。先装一个：winget install --id Python.Python.3.12  或者装 uv：winget install --id astral-sh.uv"
}

# ---------------------------------------------------------------- 1. 虚拟环境
Write-Host "==> 1/4 建虚拟环境"
if (-not (Test-Path $py)) {
  if ($hasUv) {
    Write-Host "    用 uv 建（会按需下载 Python 3.12）"
    Invoke-Checked "uv venv" { uv venv --python 3.12 "$root\.venv" } | Out-Null
  } else {
    $base = @(Find-Python)        # @() 保证单个结果也是数组，不然下面 $base[0] 取到的是第一个字符
    Write-Host "    用这个 Python：$($base -join ' ')"
    $baseExe, $baseArgs = $base[0], @($base | Select-Object -Skip 1)
    Invoke-Checked "python -m venv" { & $baseExe @baseArgs -m venv "$root\.venv" } | Out-Null
  }
} else {
  Write-Host "    .venv 已存在，复用"
}
if (-not $hasUv) {
  # 没有 uv 却复用了一个没有 pip 的环境（以前用 uv 建的）：说清楚，别让后面报一堆看不懂的错
  & $py -m pip --version *> $null
  if ($LASTEXITCODE -ne 0) { throw ".venv 里没有 pip（它大概是用 uv 建的）。装上 uv（winget install --id astral-sh.uv）或者删掉 .venv 再运行本脚本" }
  Invoke-Checked "升级 pip" { & $py -m pip install -U pip wheel --quiet } -WarnOnly | Out-Null
}

# ---------------------------------------------------------------- 2. PyTorch
Write-Host "==> 2/4 装 PyTorch（CUDA 12.6 版，约 2.5 GB，第一次会久一点）"
# pyannote.audio 4.x 要求 torch>=2.8，所以这里不能用更老的 torch；torch 与 torchaudio 必须同一版本。
# 官方源在国内常常只有 0.5 MB/s，先用上海交大的镜像，不行再退回官方源。
$torchVer = "2.9.1"
$torchPins = @("torch==$torchVer+cu126", "torchaudio==$torchVer+cu126")
$torchIndex = ""
$installed = $false
foreach ($index in @("https://mirror.sjtu.edu.cn/pytorch-wheels/cu126", "https://download.pytorch.org/whl/cu126")) {
  Write-Host "    从 $index 下载…"
  Install-Packages -Packages $torchPins -Index $index -ExtraIndex "https://pypi.org/simple"
  if ($LASTEXITCODE -eq 0) { $installed = $true; $torchIndex = $index; break }
  Write-Host "    这个源不行，换下一个"
}
if (-not $installed) {
  Write-Host "⚠ CUDA 版 PyTorch 没装上：先装 CPU 版，转写能用但会慢很多" -ForegroundColor Yellow
  Invoke-Checked "安装 CPU 版 PyTorch" { Install-Packages -Packages @("torch", "torchaudio") } | Out-Null
}

# ---------------------------------------------------------------- 3. 转写与声纹依赖
Write-Host "==> 3/4 装转写与声纹依赖"
# av 固定 14.2.0：faster-whisper 1.2.x 依赖的 metadata_errors 参数在 av>=19 里被移除了
Invoke-Checked "安装 av" { Install-Packages -Packages @("av==14.2.0") } | Out-Null
if ($installed) {
  # 必须把 torch 的版本钉死、并且带上同一个源：不然 uv 解析 pyannote.audio 的依赖时会把已经装好的
  # CUDA 版 torch 换成 PyPI 上最新的 CPU 版（实测：2.9.1+cu126 → 2.15.0+cpu），显卡就用不上了，而且不报错
  Invoke-Checked "安装 VoiceNote 及其依赖" {
    Install-Packages -Packages (@(".[local]") + $torchPins) -Index $torchIndex -ExtraIndex "https://pypi.org/simple" -More @("-e")
  } | Out-Null
} else {
  Invoke-Checked "安装 VoiceNote 及其依赖" { Install-Packages -Packages @(".[local]") -More @("-e") } | Out-Null
}
# Windows 上 CTranslate2 不会自己去 site-packages\nvidia 里找 DLL，装上这两个轮子，
# 程序启动时会自动把它们的 bin 目录加进搜索路径（见 voicenote/hardware.py）
Invoke-Checked "安装 cuBLAS / cuDNN" { Install-Packages -Packages @("nvidia-cublas-cu12", "nvidia-cudnn-cu12==9.*") } | Out-Null
# torchcodec 的版本要和 torch 对得上，否则 pyannote 一导入就报错；它只是可选加速，装不上不影响转写
if ($hasUv) {
  Invoke-Checked "torchcodec" { Install-Packages -Packages @("torchcodec==0.7.0") -More @("--reinstall-package", "torchcodec") } -WarnOnly | Out-Null
} else {
  Invoke-Checked "torchcodec" { Install-Packages -Packages @("torchcodec==0.7.0") -More @("--force-reinstall", "--no-deps") } -WarnOnly | Out-Null
}

Write-Host "==> 检查 GPU"
function Get-CudaState { (& $py -c "import torch; print(int(torch.cuda.is_available()), torch.__version__)").Trim() }
$state = Get-CudaState
if ($LASTEXITCODE -ne 0) { throw "装完以后 import torch 失败了" }
$hasNvidia = [bool](Get-Command nvidia-smi -ErrorAction SilentlyContinue)
if ($hasNvidia -and $installed -and -not $state.StartsWith("1")) {
  # 有显卡、CUDA 版也装过，却被换成了 CPU 版：把钉死的版本装回来再看一次
  Write-Host "    PyTorch 不是 CUDA 版（$state），重装钉死的版本…" -ForegroundColor Yellow
  $reinstall = if ($hasUv) { @("--reinstall-package", "torch", "--reinstall-package", "torchaudio") } else { @("--force-reinstall", "--no-deps") }
  Install-Packages -Packages $torchPins -Index $torchIndex -ExtraIndex "https://pypi.org/simple" -More $reinstall
  $state = Get-CudaState
}
Write-Host "    torch: $state   (第一个数字是 1 表示 CUDA 可用)"
if ($hasNvidia -and -not $state.StartsWith("1")) {
  Write-Host "⚠ 这台机器有 NVIDIA 显卡，但 PyTorch 没能用上它。先把显卡驱动更新到最新（≥ 525）再重新运行本脚本；转写会先用 CPU。" -ForegroundColor Yellow
}

# ---------------------------------------------------------------- 4. ffmpeg
Write-Host "==> 4/4 ffmpeg"
$ff = "$root\.runtime\ffmpeg"
$ffExe = Get-ChildItem $ff -Recurse -Filter ffmpeg.exe -ErrorAction SilentlyContinue | Select-Object -First 1
if ($SkipFfmpeg) {
  Write-Host "    跳过（-SkipFfmpeg）。请确认 ffmpeg 在 PATH 里，或设置环境变量 VOICENOTE_FFMPEG"
} else {
  if (-not $ffExe) {
    New-Item -ItemType Directory -Force -Path $ff | Out-Null
    $zip = Join-Path $ff 'ffmpeg.zip'
    Write-Host "    下载 ffmpeg…"
    Invoke-WebRequest 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip' -OutFile $zip
    Expand-Archive -LiteralPath $zip -DestinationPath $ff -Force
    Remove-Item $zip
    $ffExe = Get-ChildItem $ff -Recurse -Filter ffmpeg.exe | Select-Object -First 1
  }
  if (-not $ffExe) { throw "ffmpeg 没有装好：$ff 里找不到 ffmpeg.exe" }
  Write-Host "    ffmpeg: $($ffExe.FullName)"
}

# ---------------------------------------------------------------- 配置
# 已有就不动（里面可能有 key）
$cfgDir = Join-Path $env:USERPROFILE ".voicenote"
if (-not (Test-Path "$cfgDir\config.json")) {
  New-Item -ItemType Directory -Force -Path $cfgDir | Out-Null
  Copy-Item "$root\config.example.json" "$cfgDir\config.json"
  & $py -c "from voicenote.permissions import restrict; import sys; restrict(sys.argv[1])" "$cfgDir\config.json"
  Write-Host "==> 已生成配置：$cfgDir\config.json（HF token、大模型 key 可以在网页界面的「设置」里填）"
}

Write-Host ""
Write-Host "✔ 依赖装好了。"
Write-Host ""

# ---------------------------------------------------------------- 模型
# 国内从 Hugging Face 单线程下常常只有 0.1–0.2 MB/s，用仓库自带的多连接下载（约 2 分钟）
$modelDir = Join-Path $env:USERPROFILE ".voicenote\models\faster-whisper-large-v3-turbo"
if ($SkipModel) {
  Write-Host "==> 跳过模型（-SkipModel）。之后运行：.\voicenote.cmd download-model large-v3-turbo --set"
} elseif (Test-Path (Join-Path $modelDir "model.bin")) {
  Write-Host "==> 模型已在本机：$modelDir"
} else {
  $go = $true
  if (-not $Yes) {
    $answer = Read-Host "现在把本地转写模型 large-v3-turbo（约 1.5 GB）下到本机？[Y/n]"
    if ($answer -eq "n" -or $answer -eq "N") { $go = $false }
  }
  if ($go) {
    Write-Host "==> 下载模型（24 个连接，断点续传）"
    $ok = Invoke-Checked "下载模型" { & $py -m voicenote download-model large-v3-turbo --workers 24 --set } -WarnOnly
    if (-not $ok) { Write-Host "    可以稍后再运行：.\voicenote.cmd download-model large-v3-turbo --set" }
  }
}

Write-Host ""
Write-Host "接着运行："
Write-Host "    .\voicenote.cmd doctor     检查环境（会显示用的是 GPU 还是 CPU）"
Write-Host "    .\voicenote.cmd            打开网页界面"
