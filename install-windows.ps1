# VoiceNote 安装脚本（Windows）
#
# 用法（在本仓库根目录，普通 PowerShell 窗口，不需要管理员）：
#   powershell -ExecutionPolicy Bypass -File .\install-windows.ps1
#
# 做四件事：
#   1. 建 .venv（Python 3.12）
#   2. 装 GPU 版 PyTorch（CUDA 12.4 轮子，自带运行时，不用另装 CUDA Toolkit）
#   3. 装 faster-whisper / pyannote（含 CTranslate2 要的 cuBLAS、cuDNN）
#   4. 下载 ffmpeg（转码和播放副本要用）到 .runtime\ffmpeg
#
# 想用 NVIDIA 显卡：装最新驱动即可，本脚本会自己带 CUDA 运行时。没有显卡也能装，
# 运行时会自动退回 CPU（转写照样能用，只是慢一些）。

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

function Find-Python {
  # 优先用 uv 装的 3.12；系统自带的 python.exe 常常只是 Microsoft Store 的占位程序
  foreach ($cand in @("$env:USERPROFILE\.local\bin\python3.12.exe",
                      "$env:USERPROFILE\AppData\Roaming\uv\python\cpython-3.12-windows-x86_64-none\python.exe")) {
    if (Test-Path $cand) { return $cand }
  }
  $py = (Get-Command python -ErrorAction SilentlyContinue).Source
  if ($py -and (Test-Path $py)) {
    $v = & $py -V 2>&1
    if ("$v" -match '3\.(1[0-9])') { return $py }
  }
  throw "找不到 Python 3.10+。先装一个：winget install --id Python.Python.3.12  或者用 uv：uv python install 3.12"
}

Write-Host "==> 1/4 建虚拟环境"
$base = Find-Python
Write-Host "    用这个 Python：$base"
if (-not (Test-Path "$root\.venv\Scripts\python.exe")) {
  if (Get-Command uv -ErrorAction SilentlyContinue) { uv venv --python 3.12 "$root\.venv" }
  else { & $base -m venv "$root\.venv" }
} else {
  Write-Host "    .venv 已存在，复用"
}
$py = "$root\.venv\Scripts\python.exe"

Write-Host "==> 2/4 装 PyTorch（CUDA 12.6 版，约 2.5 GB，第一次会久一点）"
& $py -m pip install -U pip wheel --quiet
# pyannote.audio 4.x 要求 torch>=2.8，所以这里不能用更老的 torch；torch 与 torchaudio 必须同一版本。
# 官方源在国内常常只有 0.5 MB/s，先用上海交大的镜像，不行再退回官方源。
$torchVer = "2.9.1"
$installed = $false
foreach ($index in @("https://mirror.sjtu.edu.cn/pytorch-wheels/cu126", "https://download.pytorch.org/whl/cu126")) {
  Write-Host "    从 $index 下载…"
  & $py -m pip install --index-url $index "torch==$torchVer+cu126" "torchaudio==$torchVer+cu126"
  if ($LASTEXITCODE -eq 0) { $installed = $true; break }
  Write-Host "    这个源不行，换下一个"
}
if (-not $installed) { Write-Host "⚠ PyTorch 没装上：先只装 CPU 版也能用（会慢很多）"; & $py -m pip install torch torchaudio }

Write-Host "==> 3/4 装转写与声纹依赖"
# av 固定 14.2.0：faster-whisper 1.2.x 依赖的 metadata_errors 参数在 av>=19 里被移除了
& $py -m pip install "av==14.2.0"
& $py -m pip install -e ".[local]"
# Windows 上 CTranslate2 不会自己去 site-packages\nvidia 里找 DLL，装上这两个轮子，
# 程序启动时会自动把它们的 bin 目录加进搜索路径（见 voicenote/hardware.py）
& $py -m pip install "nvidia-cublas-cu12" "nvidia-cudnn-cu12==9.*"
# torchcodec 的版本必须和 torch 对得上，否则 pyannote 一导入就报错；它只是可选加速，装错就换回配套版
& $py -m pip install --force-reinstall "torchcodec==0.7.0"
& $py -c "import torch; print('torch', torch.__version__, 'CUDA 可用:', torch.cuda.is_available())"

Write-Host "==> 4/4 ffmpeg"
$ff = "$root\.runtime\ffmpeg"
$ffExe = Get-ChildItem $ff -Recurse -Filter ffmpeg.exe -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $ffExe) {
  New-Item -ItemType Directory -Force -Path $ff | Out-Null
  $zip = Join-Path $ff 'ffmpeg.zip'
  Write-Host "    下载 ffmpeg…"
  Invoke-WebRequest 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip' -OutFile $zip
  Expand-Archive -LiteralPath $zip -DestinationPath $ff -Force
  Remove-Item $zip
  $ffExe = Get-ChildItem $ff -Recurse -Filter ffmpeg.exe | Select-Object -First 1
}
Write-Host "    ffmpeg: $($ffExe.FullName)"

# 配置：已有就不动（里面可能有 key）
$cfgDir = Join-Path $env:USERPROFILE ".voicenote"
if (-not (Test-Path "$cfgDir\config.json")) {
  New-Item -ItemType Directory -Force -Path $cfgDir | Out-Null
  Copy-Item "$root\config.example.json" "$cfgDir\config.json"
  Write-Host "==> 已生成配置：$cfgDir\config.json（HF token、大模型 key 可以在网页界面的「设置」里填）"
}

Write-Host ""
Write-Host "✔ 依赖装好了。"
Write-Host ""

# 模型：国内从 Hugging Face 单线程下常常只有 0.1–0.2 MB/s，用仓库自带的多连接下载（约 2 分钟）
$modelDir = Join-Path $env:USERPROFILE ".voicenote\models\faster-whisper-large-v3-turbo"
if (-not (Test-Path (Join-Path $modelDir "model.bin"))) {
  $answer = Read-Host "现在把本地转写模型 large-v3-turbo（约 1.5 GB）下到本机？[Y/n]"
  if ($answer -ne "n" -and $answer -ne "N") {
    Write-Host "==> 下载模型（24 个连接，断点续传）"
    & "$root\.venv\Scripts\python.exe" -m voicenote download-model large-v3-turbo --workers 24 --set
    if ($LASTEXITCODE -ne 0) {
      Write-Host "⚠ 模型没下完。可以稍后再运行：.\\voicenote.cmd download-model large-v3-turbo --set"
    }
  }
} else {
  Write-Host "==> 模型已在本机：$modelDir"
}

Write-Host ""
Write-Host "接着运行："
Write-Host "    .\voicenote.cmd doctor     检查环境（会显示用的是 GPU 还是 CPU）"
Write-Host "    .\voicenote.cmd            打开网页界面"
