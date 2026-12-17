# Nano Banana Studio (`nano-banana-studio`)

基于 Google AI Studio 最新 **Gemini Nano Banana 3 (`gemini-nano-banana-3`)** `Interactions API (v1beta)` 与 **本地 HTML5 Canvas 人在回路（Human-in-the-Loop）交互标注** 的全能图像编辑 Agent Skill。

---

## 第一部分：给人类看的简介与使用指南

### 这个 Skill 是干嘛的？
CLI / Coding Agent 天生没有鼠标，在**局部改字、局部换物体、拥挤场景精准抠图**时很难凭空猜准像素坐标。`nano-banana-studio` 解决了两个核心痛点：
1. **统一封装 Nano Banana 3 原生高级能力**：一个零样板代码的 Python CLI（`scripts/nb_cli.py`），内置 `v1beta` 长超时、EXIF 方向校正、Hard Mask 预算自动缩放、`429`/`503` 指数退避重试与真实 Token 花费统计。
2. **人在回路（`--interactive`）本地交互选区**：需要精准选区时自动在本地随机端口弹出纯 HTML5 Canvas 页面（零前端依赖），支持：
   - **Codex 风格多区域拉框批注**：拉出 `#1`、`#2`... 虚线框并在右下角悬浮框填写每处修改需求，底部全局栏自动预填你的首轮意见。
   - **自由画笔 / 橡皮擦涂抹**：导出与 EXIF 校正后原图 1:1 的纯二值无损 `mask.png`。
   - **提交后自动关闭网页**、产物默认按天归档至 `<原图同目录>/out/YYYY-MM-DD/`，并自动用系统默认图片浏览器打开预览。

### 当前主分支支持的核心能力
| 模式 | 子命令 | 说明 |
| :--- | :--- | :--- |
| 局部元素/文字替换 | `replace` | 严格遵循官方 2 图 Hard Mask（`base_image` + `mask`）或取消锁定后的 2 图 Visual Prompting，支持 `--interactive` 多区域标注 |
| 对象抠图（透明底 PNG） | `segment` | 拥挤场景双图红框法（`--interactive`），默认原位保留，支持 `--center` 居中输出独立素材 |
| 多轮链式编辑 | `edit` | 通过 `--prev-id` 复用 `interaction_id` 连续迭代，免重复传图 |
| 图层拆解 | `decompose` | 自动拆分为 `layer_0.png` ~ `layer_N.png`（强制 `background="auto"` + `thinking_level="high"`） |
| 直接超分 | `upscale` | 支持 `2K` / `4K` / `8K`，`1K → 8K` 自动拆分为 `1K → 2K → 8K` 两步 |
| 基础文生图 | `generate` | 支持 `1K`~`8K`、宽高比与 `--transparent` 透明通道 |

### 快速使用
1. **准备 API Key**：在 Skill 目录创建 `.env.local`（已被 `.gitignore` 忽略，绝不上传）：
   ```bash
   GOOGLE_AI_STUDIO_API_KEY="你的_Google_AI_Studio_API_Key"
   ```
2. **依赖**：推荐安装 `uv`（脚本自带 inline metadata，`uv run` 零配置即跑），或手动安装 `pip install google-genai Pillow python-dotenv`。
3. **在对话中直接自然语言触发**：
   - *"用 nano-banana-studio 交互式局部替换 `poster.jpg`，把主标题改成「夏日限定」，价格改成「¥16.8」，输出 2K 高清"*
   - *"用 nano-banana-studio 把 `street.jpg` 里穿黄雨衣的人抠出来，输出透明底 PNG"*
   - *"把 `draft.png` 直接超分到 4K"*

---

## 第二部分：给 Agent 看的一键接入指南

> **使用方法**：把下方引用块里的整段内容**直接复制粘贴**发给你的 Coding Agent（Antigravity / Claude Code / Codex / Cursor 等），Agent 会自动完成仓库拉取、Skill 软链接入、运行环境检查与自检验证。

```markdown
请阅读 https://github.com/Desjajja/nano-banana-studio 的 README 和 SKILL.md，帮我把 `nano-banana-studio` 接入当前开发环境并完成初始化自检，严格按以下步骤执行：

1. **拉取仓库**：
   - 若要全局生效（推荐）：将 `https://github.com/Desjajja/nano-banana-studio.git` 克隆到 `~/.agents/skills/nano-banana-studio`（如目录已存在则 `git pull`）。
   - 若仅当前项目生效：克隆到 `./skills/nano-banana-studio`，并在 `./.agents/skills/nano-banana-studio` 创建相对路径软链接 `../../skills/nano-banana-studio`（避免父子目录循环）。

2. **检查运行环境**：
   - 检查本机是否已安装 `uv`；若已安装，优先通过 `uv run scripts/nb_cli.py ...` 调用（脚本内置 PEP 723 依赖元数据，无需手动建 venv）。
   - 若未安装 `uv`，检查 `python3` 是否已安装 `google-genai`、`Pillow`、`python-dotenv`；缺少则提示我安装 `uv` 或执行 `pip install google-genai Pillow python-dotenv`。

3. **引导配置 API Key（严禁提交密钥）**：
   - 检查 Skill 目录下是否存在 `.env.local`（或环境变量 `GOOGLE_AI_STUDIO_API_KEY` / `GEMINI_API_KEY` / `GOOGLE_API_KEY`）。
   - 若未配置，提醒我在 Skill 根目录创建 `.env.local` 写入 `GOOGLE_AI_STUDIO_API_KEY="..."`（注意 `.gitignore` 已忽略 `.env.local`，切勿泄露或提交到 Git）。

4. **运行 `--dry-run` 自检**：
   - 执行一次 `python3 <skill_dir>/scripts/nb_cli.py generate -p "health check" --dry-run`（或 `uv run ...`），确认返回 `"dry_run": true` 与 `debug_cost` 计费结构。
   - 完成后向我汇报：Skill 安装路径、运行方式（`uv` / `python3`）、API Key 就绪状态，以及接下来如何用自然语言触发图片编辑。
```
