# Windows 10 / 11 PowerShell GPU 安装与运行

面向 **Windows 10 x64（建议 1903 / 22H2 及以上）** 与 Windows 11 x64，使用 Python 3.12 x64。所有命令直接通过虚拟环境的 `python.exe` 执行，**兼容 Windows 10 自带的 PowerShell 5.1，无需修改 PowerShell 执行策略**。下面的命令从安装了本技能的项目根目录运行；全局安装时将 `$Skill` 改为实际安装目录。

## Windows 10 前置条件检查

1. **Microsoft Visual C++ 2015–2022 x64 运行库**：Windows 10 若未安装，ONNX Runtime GPU/DirectML 会报 DLL 加载失败。`--check-gpu` 会自动检测 `vc_runtime_present`；如为 `false`，先安装官方运行库：`https://aka.ms/vs/17/release/vc_redist.x64.exe`。
2. **显卡与驱动**：
   - **NVIDIA 显卡走 CUDA 12（最快，首选）**：需要 Windows 10 NVIDIA 驱动 **>= 527.41**（无需手动安装 3GB 完整 CUDA Toolkit，依赖包已内含 CUDA 12 + cuDNN 9 运行库，脚本会自动预加载 DLL）。
   - **NVIDIA 老驱动（< 527.41）或 AMD / Intel 显卡**：直接改用 **DirectML GPU 加速**（支持 Windows 10 1903+ 所有 DirectX 12 显卡，免升级驱动、零 CUDA 依赖）。

## 首次准备（有 GPU 优先安装 GPU 加速版）

客户电脑有独立显卡（NVIDIA / AMD / Intel）时，**直接安装对应 GPU 依赖，不要先装 CPU 版 `requirements-windows.txt`**（避免 `onnxruntime` CPU 与 GPU 包冲突）。

```powershell
$Skill = (Get-Item -LiteralPath '.\.agents\skills\ai-ecommerce-product-images-rembg').FullName
py.exe -3.12 -m venv .\.venv-product-cutout
$Python = (Get-Item -LiteralPath '.\.venv-product-cutout\Scripts\python.exe').FullName
$Script = Join-Path $Skill 'scripts\local_product.py'
```

### 方案 A：Windows 10 NVIDIA 显卡（首选，CUDA 12 加速，免手装 CUDA Toolkit）

```powershell
& $Python -m pip install -r (Join-Path $Skill 'requirements-windows-gpu.txt')
& $Python -X utf8 $Script --check-gpu
```

`requirements-windows-gpu.txt` 会安装 `rembg[gpu]>=2.0.89`、`onnxruntime-gpu>=1.21` 以及 `nvidia-*-cu12`（CUDA 12 + cuDNN 9 运行库），脚本启动时会自动注册 DLL 目录并调用 `onnxruntime.preload_dlls(cuda=True, cudnn=True, msvc=True)`。

### 方案 B：Windows 10 DirectML GPU 加速（AMD / Intel 显卡，或 NVIDIA 驱动 < 527.41）

如果 `--check-gpu` 提示 `driver_warning`（Windows 10 NVIDIA 驱动低于 527.41）或 `CUDAExecutionProvider` 冒烟失败，或者客户电脑为 AMD Radeon / Intel 显卡，切换 DirectML 即可走 GPU 加速：

```powershell
& $Python -m pip uninstall -y onnxruntime onnxruntime-gpu
& $Python -m pip install -r (Join-Path $Skill 'requirements-windows-dml.txt')
& $Python -X utf8 $Script --check-gpu
```

### 方案 C：仅无 GPU 电脑（纯 CPU 回退）

```powershell
& $Python -m pip install -r (Join-Path $Skill 'requirements-windows.txt')
```

### 已有旧 CPU 虚拟环境升级到 GPU（必看）

`onnxruntime`（CPU）与 `onnxruntime-gpu` / `onnxruntime-directml` 共享同名 Python 模块，**绝对不能同时安装**。从旧环境切到 GPU 时，必须先卸载冲突包再安装：

```powershell
& $Python -m pip uninstall -y onnxruntime onnxruntime-gpu onnxruntime-directml
& $Python -m pip install -r (Join-Path $Skill 'requirements-windows-gpu.txt')
& $Python -X utf8 $Script --check-gpu
```

确认 `--check-gpu` 输出中 `"gpu_ready": true` 且 `"active_provider"` 为 `CUDAExecutionProvider` 或 `DmlExecutionProvider`。

若已有 Python 3.12 x64 而命令行里没有 `py.exe`，可使用该解释器的完整路径执行 `-m venv`。直接调用虚拟环境里的 `python.exe` 即可。

## 模型下载方式（固定 `birefnet-general`）

本技能固定使用 `birefnet-general` 模型（`BiRefNet-general-epoch_244.onnx`，约 928 MiB / 973 MB，MIT 开源协议）。商品图片全程在本机推理，仅首次缺少权重时下载模型文件：

1. **自动下载（默认）**：直接运行下面的处理命令即可；若本地不存在 `birefnet-general.onnx`，脚本会自动下载并校验 MD5 后继续抠图（内网严格禁止自动下载时可加 `--no-download-models`）。
2. **提前预下载**：
```powershell
& $Python -X utf8 $Script --prepare-model
# 如需透明瓶盖/毛发等精细半透明边缘，可同时准备 ViTMatte：
# & $Python -X utf8 $Script --prepare-model birefnet-general --vitmatte
```
3. **手动下载并放置**（适合代理/离线拷贝）：
   - 下载地址：`https://github.com/danielgatis/rembg/releases/download/v0.0.0/BiRefNet-general-epoch_244.onnx`
   - MD5：`7a35a0141cbbc80de11d9c9a28f52697`
   - 保存为 `%USERPROFILE%\.rembg\models\birefnet-general\birefnet-general.onnx`（也兼容旧版平铺路径 `%USERPROFILE%\.u2net\birefnet-general.onnx`）。若需自定义模型目录，在预下载和抠图前设置同一个 `$env:REMBG_HOME`（或 `$env:U2NET_HOME`）绝对路径。

## 处理商品图（Windows 10 GPU 加速）

```powershell
$Script = Join-Path $Skill 'scripts\local_product.py'

# 1. 先核验 GPU 已就绪（gpu_ready: true）
& $Python -X utf8 $Script --check-gpu

# 2. 单张商品图（有 GPU 电脑传 --device gpu，防止静默退回 CPU）
& $Python -X utf8 $Script '.\素材\商品 原照.jpg' --device gpu --out '.\输出\商品 01'

# 3. 批量处理整个目录（自动复用已加载的 GPU ONNX 会话，显著提速）
& $Python -X utf8 $Script '.\素材\待处理目录' --device gpu --out '.\输出\批次01'

# 4. 半透明瓶盖或复杂细节边缘启用 ViTMatte 精修（同步走 GPU 提供程序）
& $Python -X utf8 $Script '.\素材\透明瓶罐.jpg' --device gpu --out '.\输出\商品 02' --vitmatte
```

`--out` 指向每次新建的输出目录。若本机确实无 GPU，可省略 `--device gpu`（默认 `--device auto` 走 CPU）。用同尺寸灰度蒙版重跑时加入 `--mask '.\素材\商品 蒙版.png'`。背景和商品边界清楚时，也可用 `--backend grabcut --rect X Y WIDTH HEIGHT`。矩形使用原照经 EXIF 方向校正后的坐标。调色、配方和验收按[参考调色与修边](reference-finishing.md)执行。

若遇到网络下载中断或失败，可按上方“手动下载”链接下载并校验 MD5 后放到目标目录再重跑。若在 Windows 10 上报 ONNX Runtime DLL 导入错误，检查 Python 64 位版本、`vc_redist.x64.exe` 运行库与 NVIDIA 驱动版本，并运行 `--check-gpu` 查看具体报错与修复建议。[ONNX Runtime 安装说明](https://onnxruntime.ai/docs/install/)
