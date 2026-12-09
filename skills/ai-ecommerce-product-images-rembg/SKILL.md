---
name: ai-ecommerce-product-images-rembg
description: 本地精修电商软管、纸盒、瓶罐等商品实拍。固定使用 danielgatis/rembg 的 birefnet-general 高精度模型自动抠图（本地缺失时自动下载），检测到本机 GPU 时强制优先启用 CUDA/DirectML/ROCm GPU 加速，配合 ViTMatte/PyMatting 边缘精修、提亮调色、去污扶正与构图，导出配套纯白底图和透明 PNG。
---

# 本地商品抠图与精修

保留原照的相机视角、商品结构、印字和纹理。商品图片全程在本机推理，不上传商品图。同款参考可用于对应材质取样，不同商品的成品案例可用于检查亮度、印刷反差和修边质量。

## 模型与下载方式（固定 `birefnet-general`）

本技能固定使用 `danielgatis/rembg` 的 **`birefnet-general`** 模型（1024×1024 高精度分割，MIT 开源商用友好，权重约 928 MiB / 973 MB）。

- **自动下载（默认）**：首次运行 `local_product.py` 时，若本地未找到 `birefnet-general.onnx`，脚本会**自动下载并校验 MD5 后直接用于抠图**（纯离线严禁联网时可加 `--no-download-models`）。
- **命令预下载**：
  - `python <技能目录>/scripts/local_product.py --prepare-model`（或 `rembg d birefnet-general`）
  - 如需同时准备 ViTMatte 半透明精修权重：`python <技能目录>/scripts/local_product.py --prepare-model birefnet-general --vitmatte`
- **手动下载（内网/代理/断点续传）**：
  - 下载地址：`https://github.com/danielgatis/rembg/releases/download/v0.0.0/BiRefNet-general-epoch_244.onnx`
  - MD5 校验：`7a35a0141cbbc80de11d9c9a28f52697`
  - 重命名并放到任一位置（优先前者；若设置了环境变量 `REMBG_HOME` 或 `U2NET_HOME`，以对应目录为准）：
    - macOS / Linux：`~/.rembg/models/birefnet-general/birefnet-general.onnx`（兼容旧路径 `~/.u2net/birefnet-general.onnx`）
    - Windows：`%USERPROFILE%\.rembg\models\birefnet-general\birefnet-general.onnx`（兼容旧路径 `%USERPROFILE%\.u2net\birefnet-general.onnx`）

## GPU 加速策略（有 GPU 必须走 GPU）

客户电脑只要配备 GPU（NVIDIA / AMD / Intel），抠图与 ViTMatte 精修**必须启用 GPU 加速**，禁止在有 GPU 的环境下静默退化到 CPU：

1. **首次或换环境先自检**：运行 `python <技能目录>/scripts/local_product.py --check-gpu`。脚本会检测本机物理 GPU、排查 `onnxruntime` CPU/GPU 冲突包、自动预加载 pip 安装的 CUDA/cuDNN 运行库，并用内置微型卷积算子做真实 GPU 冒烟测试。
2. **有 GPU 但 `gpu_ready: false` 时先修复环境**：
   - **切勿混装** `onnxruntime`（CPU）与 `onnxruntime-gpu` / `onnxruntime-directml`，切换前先执行 `python -m pip uninstall -y onnxruntime onnxruntime-gpu onnxruntime-directml`。
   - **Windows 10 注意事项**：先确认 `vc_runtime_present` 为 `true`（缺少则安装 x64 Visual C++ 2015–2022 运行库 `vc_redist.x64.exe`）。若 NVIDIA 驱动 **>= 527.41**，安装 `<技能目录>/requirements-windows-gpu.txt`（已包含 `rembg[gpu]>=2.0.89`、`onnxruntime-gpu>=1.21` 与 `nvidia-*-cu12` 运行时，无需手装 CUDA Toolkit）；若 `--check-gpu` 提示 `driver_warning`（Windows 10 驱动 < 527.41）或 CUDA 冒烟失败，直接改用 `<技能目录>/requirements-windows-dml.txt`（Windows 10 1903+ DirectML GPU 加速，免升级驱动）。
   - **AMD / Intel GPU（Windows 10/11 DirectML）**：安装 `<技能目录>/requirements-windows-dml.txt`（`rembg>=2.0.89` + `onnxruntime-directml`）。
   - **AMD GPU（Linux ROCm）**：安装 `rembg[rocm]>=2.0.89`。
   - 安装后重新运行 `--check-gpu`，确认 `gpu_ready: true`。
3. **带 `--device gpu` 执行并核验**：当 `--check-gpu` 显示 `gpu_ready: true` 且为 Windows/Linux GPU 机器时，执行 `local_product.py` 时传 `--device gpu`（严格要求 GPU，若因驱动/DLL 异常回退 CPU 会立即报错提醒，不会悄悄跑 CPU），并确认输出 JSON 中 `"acceleration": "gpu"` 与 `review.json` 中 `rembg.active_provider` 为 GPU 提供程序。无独立 GPU 的纯 CPU 机器使用默认 `--device auto`。

## 处理流程

1. **检查 GPU 并跑默认流程。** 先执行 `python <技能目录>/scripts/local_product.py --check-gpu`；客户机有 GPU 时确保 `gpu_ready: true` 后运行 `python <技能目录>/scripts/local_product.py <原图或目录> --device gpu --out <新输出目录>`（无 GPU 机器去掉 `--device gpu` 走 `--device auto`）。默认保留原图 alpha 或同原图匹配的确认配方；普通照片固定调用本地 `rembg` 的 `birefnet-general` 抠图（本地缺失时自动下载），保留 1024×1024 原生软边并通过 PyMatting 恢复前景色、去除背景色边；若输入为已粗抠到纯白底的二次白底图，默认自动执行「白底暗灰残边检测 + 局部法向内收」以清理浅色包装外沿的黑灰残边与外凸灰影（无需时可用 `--no-white-fringe-trim` 关闭）。传多个文件或目录时会自动复用 ONNX 会话批量提速。Windows GPU 安装与 PowerShell 示例见 [PowerShell 操作](references/windows.md)。
2. **对照原照逐段放大查边与查污。** 依次看软管封口、两侧、肩位、盖沿和实体底部，盒装检查折角与长边，瓶罐检查曲线、盖沿和接缝。对照 `white.png`、`preview_dark.png` 和原尺寸图。透明盖、孔洞、毛绒或复杂镂空边缘可加 `--vitmatte`（需要 `rembg>=2.0.80`）或 `--edge-mode preserve --decontaminate`；刚性硬盒/软管需强贴边或漏掉管盖时可用 `--edge-mode guided` 并核对 `review.json` 中的 `edge.cap_check`。发现漏件、多抠、投影或原图边缘灰影残边时，沿实物外沿修正同尺寸灰度 `--mask` 后重跑。处理方式见[精修轮廓](references/reference-finishing.md#精修轮廓)。
3. **核对包材与印刷。** 白色要能辨出接缝和厚薄，彩印提亮后保留色相、纹路和深字反差。偏色明显时，在确定为白或灰的包材内用 `--neutral-rect`。同款换角度或换光线时重新取样，专用配方只按原图指纹复用。按[分区调色](references/reference-finishing.md#按参考图取样)调整，明确保留原曝光和原色时使用 `--strength 0`。
4. **检查构图并主动清理本体黑点与污痕。** 默认目标为主体最长边约占画布 96%。横盒看长边是否水平，瓶罐和软管看中轴是否垂直。核对 `review.json` 的 `framing` 和 `retouch`。脚本已自动清理浅色包材、螺纹白盖与纯色彩印色带上的孤立黑点与灰尘（同时避开文字、条码和字腔）。**交付前 Agent 必须放大检查整个商品本体（含彩条、瓶身和管盖）**：只要仍看到明确黑点、脏污、油渍或浅色擦痕，必须主动定位 EXIF 校正后的原图坐标并用 `--stain-point X Y RADIUS` 重跑清干净（修补仅限真实污迹，保留周边纹理、盖纹和印刷），不能仅口头提醒而不处理。按[构图、扶正与清污](references/reference-finishing.md#构图扶正与清污)放大复核修补前后对比。
5. **验收后交付。** 确认 `white.png` 是 `transparent.png` 叠到纯白后的逐像素结果。核对轮廓、文字和调色后，在 `review.json` 写入 `PASS`。明显残边、缺件、色差或印字损坏记 `REJECTED`。原照关键细节无法核验记 `UNVERIFIABLE`，按样张说明具体部位。见[成品验收](references/reference-finishing.md#成品验收)。

需要 Python 3、带 LittleCMS 的 Pillow、NumPy、OpenCV 和 `rembg`（建议 `>=2.0.89`，有 GPU 时使用 `requirements-windows-gpu.txt` 或 `requirements-windows-dml.txt`，无 GPU 使用 `requirements-windows.txt`）。支持 `--check-gpu`、`--device auto|gpu|cuda|dml|rocm|coreml|cpu` 与 `--threads` 控制推理加速。

交付默认 1440 × 1440 的 sRGB `white.png` 和 `transparent.png`。同时保存原尺寸主体 `native_original_rgba.png`、`native_enhanced_rgba.png`、`mask.png`、深灰预览 `preview_dark.png` 和 `review.json`。
