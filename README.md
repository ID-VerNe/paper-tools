# paper-tools

面向系统性文献综述（systematic literature review）的论文处理工具链：从乱命名的 PDF，到可检索、可引用到段落的知识层。

## 流水线概览

```
乱命名 PDF
  │  paper-prep        OCR → 标题提取 → CrossRef DOI 匹配 → 校验 → BibTeX → 重命名
  ▼
OCR markdown + DOI + BibTeX
  │  litrev-extract   LLM 按 prompt 模板做结构化提取（YAML 配置驱动）
  ▼
derived_v2/*.json
  │  know             零 LLM：claims + 段落哈希锚点 → SQLite + markdown 归档
  ▼
knowledge-base/       agent 可查询知识层：know search → cite:// 段落
```

LaTeX 源码另走 `tex2txt` 转纯文本（见文末）。

## 目录

| 目录 | 作用 | 入口文档 |
|---|---|---|
| `tex2txt/` | LaTeX → 纯文本（递归展开 `\input`/`\include`，保留公式与图表源码） | 本文件 |
| `paper-prep/` | 文献预处理流水线 skill（v1.2.0）：`ocr → match → verify → report → bibtex → rename` | `paper-prep/SKILL.md` |
| `pdf-doi-toolkit/` | 按 DOI 重命名 PDF（paper-prep 的依赖） | `pdf-doi-toolkit/README.md` |
| `DeepSeek-OCR/` | DeepSeek-OCR API 的本地封装：PDF/EPUB → Markdown，CLI + GUI | `DeepSeek-OCR/README.md` |
| `scihub/` | 按 DOI 从 Sci-Hub 下载论文（自动镜像回退） | `scihub/README.md` |
| `litrev-extract/` | LLM 结构化提取框架：`litrev init / run / postproc`，YAML 配置、限流重试、断点续跑 | `litrev-extract/README.md` |
| `know/` | 知识层包（查询底座）：`ingest / validate / search / flag / concept`，零 LLM | `know/README.md` |
| `knowledge-base/` | 知识层数据：`index.sqlite` + `papers/` + `concepts/` + `schema.md`（独立 git 仓库，父仓库 gitignore） | `knowledge-base/schema.md` |
| `phase0-lab/` | know 的前期实验证据（Phase 0 / 0.5 / 1.0 / 2 报告与脚本） | `phase0-lab/PHASE0_REPORT.md` |
| `outputs/` | 两轮 multi-lens 调研产物（direction-judge、tech-architecture） | — |
| `llm_wiki/` | 第三方 LLM Wiki 源码克隆，仅供架构参考，未构建（gitignore） | — |

## 快速开始

各工具均使用 [uv](https://docs.astral.sh/uv/) 管理依赖（`uv sync` 后运行）。

### paper-prep — 文献预处理流水线

```bash
uv run python paper-prep/scripts/doi_pipeline.py --article-dir <dir> --step all
# 阶段: ocr → match → verify → report → bibtex → rename
```

### litrev-extract — LLM 结构化提取

```bash
litrev init my-review
cd my-review
export LLM_API_KEY=sk-...
litrev run --model default
litrev postproc --model default
```

### know — 知识层（查询）

```bash
cd know
KNOW_DB=../knowledge-base/index.sqlite KNOW_KB=../knowledge-base \
  uv run --no-project python know.py validate
KNOW_DB=../knowledge-base/index.sqlite \
  uv run --no-project python know.py search "P2P"
```

（PowerShell 下先把 `KNOW_DB`、`KNOW_KB` 用 `$env:...` 设好再运行。）

详见 `know/README.md` 与 `knowledge-base/schema.md`。

## tex2txt — LaTeX to Plain Text Converter

Recursively resolves `\input`/`\include` and converts the LaTeX source to plain text, preserving:

- Mathematical formulas (as LaTeX source)
- Figures, tables, algorithms, tikzpictures (as-is)
- Abstract as a Markdown heading

### Quick Start (GUI)

Double-click `tex2txt/tex2txt_gui.bat`（或 `cd tex2txt && uv run tex2txt-gui`）。

### CLI Usage

```bash
cd tex2txt
uv run python -m tex2txt.cli path/to/main.tex
```

### Architecture

```
tex2txt/
├── src/tex2txt/
│   ├── __init__.py        # Public API re-exports
│   ├── __main__.py        # python -m tex2txt entry point
│   ├── cli.py             # CLI entry point
│   ├── gui.py             # tkinter GUI
│   ├── resolver.py        # \input / \include recursive resolution
│   ├── environment.py     # Environment protection/restoration
│   ├── transforms.py      # Individual LaTeX→text transforms
│   └── processor.py       # Pipeline orchestrator
├── tex2txt_gui.bat        # Double-click to launch GUI
└── pyproject.toml         # uv project config
```

### Adding new transforms

Add a function to `transforms.py`, then insert it into the pipeline in `processor.py:process_tex()`.  Each function receives and returns a single string, making them composable and testable independently.

## 状态备注

- `know` 已灌入 84 篇论文 / 172 条 claims（语料 A 34 篇 `power-system-cyber-security-review` + 语料 B 50 篇 `thesis-litrev`），`validate` OK。
- 规划与 Phase 0–3 记录见 `.plan/knowledge-layer-master-plan.md`。
- 未决事项：语料 B 的 P2P 专属 prompt、13 篇 `unresolved_meta` 的 DOI 人工确认、真实写作场景下的使用验证。