# Windows PowerShell 安装与运行

面向 Windows 10 和 Windows 11 x64，使用 Python 3.12 x64。下面的命令从安装了本技能的项目根目录运行。全局安装时，将 `$Skill` 改为实际安装目录。

## 首次准备

```powershell
$Skill = (Get-Item -LiteralPath '.\.agents\skills\ai-ecommerce-product-images-rembg').FullName
py.exe -3.12 -m venv .\.venv-product-cutout
$Python = (Get-Item -LiteralPath '.\.venv-product-cutout\Scripts\python.exe').FullName
& $Python -m pip install -r (Join-Path $Skill 'requirements-windows.txt')
```

若有 NVIDIA CUDA GPU，可额外安装 GPU 版 ONNX Runtime 以大幅提速：

```powershell
& $Python -m pip install "rembg[gpu]>=2.0.89"
```

若有已安装的 Python 3.12 x64 而命令行里没有 `py.exe`，可使用该解释器的完整路径执行 `-m venv`。直接调用虚拟环境里的 `python.exe` 即可。

## 模型下载方式（固定 `birefnet-general`）

本技能固定使用 `birefnet-general` 模型（`BiRefNet-general-epoch_244.onnx`，约 928 MiB / 973 MB，MIT 开源协议）。商品图片全程在本机推理，仅首次缺少权重时下载模型文件：

1. **自动下载（默认）**：直接运行下面的处理命令即可；若本地不存在 `birefnet-general.onnx`，脚本会自动下载并校验 MD5 后继续抠图（内网严格禁止自动下载时可加 `--no-download-models`）。
2. **提前预下载**：
```powershell
$Script = Join-Path $Skill 'scripts\local_product.py'
& $Python -X utf8 $Script --prepare-model
# 如需透明瓶盖/毛发等精细半透明边缘，可同时准备 ViTMatte：
# & $Python -X utf8 $Script --prepare-model birefnet-general --vitmatte
```
3. **手动下载并放置**（适合代理/离线拷贝）：
   - 下载地址：`https://github.com/danielgatis/rembg/releases/download/v0.0.0/BiRefNet-general-epoch_244.onnx`
   - MD5：`7a35a0141cbbc80de11d9c9a28f52697`
   - 保存为 `%USERPROFILE%\.rembg\models\birefnet-general\birefnet-general.onnx`（也兼容旧版平铺路径 `%USERPROFILE%\.u2net\birefnet-general.onnx`）。若需自定义模型目录，在预下载和抠图前设置同一个 `$env:REMBG_HOME`（或 `$env:U2NET_HOME`）绝对路径。

## 处理商品图

```powershell
$Script = Join-Path $Skill 'scripts\local_product.py'

# 单张商品图（固定使用 birefnet-general，缺少权重时自动下载）
& $Python -X utf8 $Script '.\素材\商品 原照.jpg' --out '.\输出\商品 01'

# 批量处理整个目录（自动复用已加载的 ONNX 会话，显著提速）
& $Python -X utf8 $Script '.\素材\待处理目录' --out '.\输出\批次01'

# 半透明瓶盖或复杂细节边缘启用 ViTMatte 精修
& $Python -X utf8 $Script '.\素材\透明瓶罐.jpg' --out '.\输出\商品 02' --vitmatte
```

`--out` 指向每次新建的输出目录。用同尺寸灰度蒙版重跑时加入 `--mask '.\素材\商品 蒙版.png'`。背景和商品边界清楚时，也可用 `--backend grabcut --rect X Y WIDTH HEIGHT`。矩形使用原照经 EXIF 方向校正后的坐标。调色、配方和验收按[参考调色与修边](reference-finishing.md)执行。

若遇到网络下载中断或失败，可按上方“手动下载”链接下载并校验 MD5 后放到目标目录再重跑。若报 ONNX Runtime 的 DLL 导入错误，检查 Python 位数和微软的 x64 Visual C++ 运行库。[ONNX Runtime 安装说明](https://onnxruntime.ai/docs/install/)
