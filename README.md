# 商品图处理与模板套版 Agent Skills

这是使用会话内置图片工具的发行版。商品详情图用内置图片生成器排版和布景，商品实拍在本机合成。单独白底与透明抠图用内置图片编辑，固定 PSB 主图及拼图在本机处理。

| 技能 | 用途 |
| --- | --- |
| `ecommerce-template-workflow` | 白底与透明抠图、固定 PSB 主图、分屏详情图及双商品拼图 |
| `psb-template-product-swap` | 保留实拍的固定 PSB 母版套版 |
| `ai-ecommerce-product-images` | 本机商品抠图、提亮、参考调色、精修边缘和白底合成 |

## 安装

准备 Node.js 22.20 或更新版本及 Git。在工作项目目录执行：

```bash
npx --yes skills@1.8.1 add https://github.com/Fishkiller111/ecommerce-product-image-skills/tree/builtin-only --skill ecommerce-template-workflow psb-template-product-swap ai-ecommerce-product-images --agent codex --copy --yes
```

Windows PowerShell：

```powershell
npx.cmd --yes skills@1.8.1 add https://github.com/Fishkiller111/ecommerce-product-image-skills/tree/builtin-only --skill ecommerce-template-workflow psb-template-product-swap ai-ecommerce-product-images --agent codex --copy --yes
```

原先全局安装或需要全局使用时加 `--global`。已有同名技能时，先确认当前会话实际读取的位置，并备份手工改动。安装后打开新会话，调用 `$ecommerce-template-workflow`。

## 制作商品图

- **详情图**提供商品实拍、标题和可核对的卖点。内置生成器逐屏生成背景、文字和插图，放入原商品后检查包装保真、文字和拼接。[详情图流程](skills/ecommerce-template-workflow/references/product-detail.md)
- **白底或透明抠图**提供本次原照。内置编辑后逐项核对包装；需要配套白底时，用已通过复核的透明图在本机合成。[白底和透明抠图流程](skills/ecommerce-template-workflow/references/gpt-cutout.md)
- **主图**提供商品原照或已核验的透明图和文案，用固定 PSB 母版生成 1440 × 1440 PNG。[PSB 套版流程](skills/psb-template-product-swap/SKILL.md)
- **拼图**提供两张真实原照和摆放顺序。成图用同一支撑平面及自然接触阴影。[拼图流程](skills/ecommerce-template-workflow/references/product-collage.md)

## 运行条件

- 生成和编辑依赖当前会话提供的图片工具，使用时无需配置 API Key。严格本地的任务可以使用本机流程。
- 本机渲染用 Python 3.11+ 和技能依赖。详情图的轮廓核验另需 `opencv-python-headless`。
- macOS 本机分割使用 Vision，需 macOS 14+ 与 Xcode 命令行工具。Windows 建议 Python 3.12 64 位，安装技能目录中的 `requirements-windows.txt`。Windows 本地分割首次运行需下载 CPU 模型，已核验的透明 PNG 可直接使用。

发布商品图前，以原照及商品资料核对包装、产品信息和宣称。技术检查记录在输出目录的复核文件。
