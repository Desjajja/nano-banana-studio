---
name: nano-banana-studio
description: >
  All-in-one image generation and editing studio powered by Gemini Nano Banana 3
  (gemini-nano-banana-3 via Interactions API v1beta). Use when generating images,
  doing multi-turn chained edits, Hard Mask local replacement (--interactive),
  transparent PNG object cutout / crowded-scene dual-image redbox segmentation,
  multi-layer PNG decomposition, or 2K/4K/8K direct upscaling.
---

# Nano Banana Studio (`gemini-nano-banana-3`)

Use `scripts/nb_cli.py` for all Gemini Nano Banana 3 image tasks instead of writing ad-hoc SDK boilerplate. The CLI automatically enforces `v1beta` (`timeout=300_000`), API key resolution (`.env.local` / `.env`: `GOOGLE_AI_STUDIO_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`), EXIF orientation correction, and exponential backoff on `429`/`503`.

## 1. Intent Routing Table

| User Intent | Subcommand | Key Flags | Notes |
| :--- | :--- | :--- | :--- |
| 文生图 / 生成素材 / 透明底图标 | `generate` | `-p`, `-o`, `--size`, `--aspect-ratio`, `--transparent` | 透明底自动强制 `image/png` |
| 多轮迭代修图 / 风格迁移 / 融合参考图 | `edit` | `-p`, `-o`, `-i` (可重复), `--prev-id` | 复用上一轮 `interaction_id`，免重复传图 |
| **局部元素替换（精准锁定其余像素）** | `replace` | `-i`, `-p`, `-o`, `--interactive` 或 `--mask` | 优先 `--interactive` 弹窗涂抹/拉框 |
| **对象抠图（透明底 PNG）** | `segment` | `-i`, `-p`, `-o`, `--interactive`, `--center` | 默认原位保留；加 `--center` 居中输出独立素材 |
| 图层拆解（背景/中景/前景/文字） | `decompose` | `-i`, `-o <dir>`, `--size` | 输出 `layer_0.png` ~ `layer_N.png` |
| 直接超分（2K / 4K / 8K） | `upscale` | `-i`, `-o`, `--size 2K\|4K\|8K` | 1K→8K 自动拆为 `1K→2K→8K` 两步 |

## 2. Quick CLI Examples

Run via `uv run` (zero setup, reads inline script metadata) or `python3` (if `google-genai`, `Pillow`, `python-dotenv` are installed).
**默认归档与自动预览**：省略 `-o` 时，CLI 会自动将生成结果归档到 `<输入图同目录>/out/YYYY-MM-DD/`（文生图为 `./out/YYYY-MM-DD/`），生成完毕后自动调用本机默认图片浏览器打开（macOS Preview；如需关闭自动打开可加 `--no-open`）。除非用户显式指定保存路径，否则**优先省略 `-o`**。

```bash
# 1. 文生图（支持 --transparent 透明通道，自动存至 ./out/YYYY-MM-DD/ 并打开预览）
uv run scripts/nb_cli.py generate \
  -p "Minimalist 3D glass coffee cup icon, soft studio lighting" \
  --size 2K --transparent

# 2. 多轮链式编辑（传入上一步返回的 interaction_id）
uv run scripts/nb_cli.py edit \
  --prev-id "<interaction_id>" \
  -p "Change the liquid inside to matcha latte with subtle steam" \
  --size 2K

# 3. Hard Mask 局部替换（弹出多区域标注页，提交后自动关闭并存至 <原图目录>/out/YYYY-MM-DD/）
uv run scripts/nb_cli.py replace \
  -i photo.jpg --interactive \
  -p "Replace the mug with a vintage brass lantern matching warm table lighting"

# 4. 拥挤场景对象抠图（弹出红框页，默认原位保留，加 --center 居中输出独立素材）
uv run scripts/nb_cli.py segment \
  -i street.jpg --interactive \
  -p "The person wearing a yellow raincoat"

# 5. 图层拆解（严禁透明底，自动设 background=auto + thinking_level=high）
uv run scripts/nb_cli.py decompose \
  -i poster.png --size 2K

# 6. 直接超分（自动处理 1K -> 2K -> 8K 两步升频）
uv run scripts/nb_cli.py upscale \
  -i lowres.png --size 8K
```

Use `--dry-run` on any command to verify payload construction or test `--interactive` 1:1 `mask.png` / `marked.png` export without calling the API.

## 3. Human-in-the-Loop (`--interactive`) & Multi-Region Annotation

> [!IMPORTANT]
> **长超时与预填规则**：当运行带 `--interactive` 的 `replace` 或 `segment` 命令时，CLI 会启动 `127.0.0.1:<random_port>` 临时服务并自动打开浏览器页面，**脚本会阻塞等待用户在浏览器中完成标注并点击“确认提交”**（默认超时 `600s`）。
> - **首轮需求自动预填**：执行 `replace --interactive` / `segment --interactive` 时，**务必把用户第一轮的修改意见传入 `-p`**；页面打开后会自动将其预填到底部「全局描述栏」中，用户既可直接保留/微调，也可在图上拉出多个虚线框（`#1`、`#2`...）并在每个框的悬浮输入框中写下精细区域需求（移除/替换文字或物体）。
> - **多区域严格 2 图提交**：默认开启 Hard Mask 锁定未选区域时，提交严格遵循官方 **2 图规范**（`base_image` + 合并二值 `mask.png` + 带方位/百分比坐标的结构化文本，**不传第 3 张红框图**）；仅当用户手动取消勾选锁定时，改为 2 图 Visual Prompting（干净原图 + 编号红框 `annotated.png`）。
> - Agent 执行命令时，**必须告知用户浏览器已弹出（或给出 stderr 打印的本地 URL）**，并设置足够长的等待超时，切勿过早中断进程；绝不要凭空猜像素坐标伪造 Mask。

## 4. Debug Mode — Cost Footer (Enabled by Default)

> [!IMPORTANT]
> **当前处于 Debug 模式**：每次调用 `nb_cli.py` 生图/修图/超分完成后，CLI 会默认返回 `debug_cost` 字段（包含美元费用、人民币约算、输出规格与 Token 明细）。
> **Agent 在最终回复用户的最后一行，必须附带本次生图花费汇总**，格式示例：
> `💰 本次生图花费：约 $0.0504（≈ ¥0.36）｜规格：2K × 1张｜Tokens(in/think/img)：2260 / 0 / 1680`
> 若同一任务执行了多步（例如先 `replace` 再 `upscale`），需列出分项并给出合计花费。

## 5. Non-Negotiable API Guardrails

1. **禁止废弃接口与参数**：严禁使用 `generate_content`；严禁传 `max_output_tokens`、`temperature`、`top_p`，统一使用 `thinking_level` (`minimal` / `medium` / `high`)。
2. **分辨率必须大写 `K`**：仅允许 `"1K"` / `"2K"` / `"4K"` / `"8K"`。
3. **透明通道规范**：`background="transparent"` 时只能配 `image/png`（严禁 `image/jpeg`）；Prompt 中**不要**出现 `checkerboard`、`white background` 等词。
4. **Hard Mask 1:1 与预算铁律**：`base_image` 须满足 `512×512` ~ `2K` 像素预算且宽高比 `≤ 8:1`（CLI 自动缩放）；Mask 必须为无损 PNG、与校正后原图 1:1 且**至少包含 1 个白色（>127）像素**。
5. **图层拆解铁律**：`decompose` 严禁设置 `background="transparent"`，必须使用 `background="auto"` 且 `thinking_level="high"`。
6. **直接超分铁律**：`upscale` 严禁传文本 prompt、严禁传 `aspect_ratio`；1K 升 8K 必须分 `1K→2K→8K` 两步。

For the full parameter matrix, alpha/layer recomposition tips, and watermark/text removal prompt templates, read [references/api-guardrails.md](references/api-guardrails.md).
