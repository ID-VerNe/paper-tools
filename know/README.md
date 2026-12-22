# know — Agent-Queryable Knowledge Layer

给 agent 查的知识层：把 `litrev-extract` 产出的 derived_v2 JSON（claims）和 OCR 全文 md，变成一份可检索、并能精确回到原文段落的 claims 库。

**零 LLM、零网络、零新依赖（stdlib only）**。LLM 永远不在写路径上；只有查询路径由调用方 agent 负责。

在流水线里的位置：

```
litrev-extract  →  derived_v2/*.json  ─┐
DeepSeek-OCR    →  ocr/*.md          ─┴→  know  →  knowledge-base/（index.sqlite + papers/*.md）
```

`know/` 是包（本目录），`knowledge-base/` 是知识层数据本身（独立 git 仓库，父仓库 gitignore）。

## 文件结构

```
know/
├── know.py        # CLI：ingest / validate / search / flag / concept
├── anchors.py     # 确定性分段 + sha1-8 内容寻址锚点 + 模糊回退（零 LLM）
├── derive.py      # 扫 derived_v2 JSON 的 evidence_quotes → claim 行 → 锚点
├── identity.py    # 论文身份三层映射（doi_map > metadata JSON > unresolved）
├── config.py      # SQLite schema（papers / claims / FTS5）+ 2 字符 CJK LIKE 兜底
└── tests/         # unittest，84 tests
```

## 快速开始

`know.py` 用同目录顶层 import，**必须在 `know/` 目录下运行**。

```bash
cd know

# 1. 握手：查前先校验（期望 validate: OK）
KNOW_DB=../knowledge-base/index.sqlite KNOW_KB=../knowledge-base \
  uv run --no-project python know.py validate

# 2. 检索一个概念
KNOW_DB=../knowledge-base/index.sqlite \
  uv run --no-project python know.py search "P2P"

# 3. 跑测试
uv run --no-project python -m unittest discover tests
```

PowerShell 下先把环境变量设好（`$env:KNOW_DB = "..\knowledge-base\index.sqlite"`、`$env:KNOW_KB = "..\knowledge-base"`）再运行。`search` 多词组合查空时，按 `knowledge-base/schema.md` §8 放宽关键词（去修饰词、用核心名词）。

## CLI

| 命令 | 说明 |
|---|---|
| `know.py ingest <ocr_dir> <derived_v2_dir> [--doi-map PATH] [--metadata-dir PATH] [--model-alias NAME] [--project NAME] [--backfill]` | 扫 derived_v2 JSON + OCR md → 写 `index.sqlite` 与 `knowledge-base/papers/*.md`（确定性、幂等）。`--project` 打综述标签；`--backfill` 为覆写前快照（litrev-extract 重跑覆写前先调一次，`log.md` 记 `backfill`） |
| `know.py validate` | 校验 DB / catalog / paper 页 / 锚点一致性。agent 每次 `search` 前自动跑 |
| `know.py search "<concept>"` | FTS5 top-k 检索；2 字符 CJK 查询走 LIKE 兜底，不返回空。输出 `[claim_id] paper_id \| concept \| quote 前 60 字` |
| `know.py flag <claim_id> --note "..."` | 标记 claim 为 `flagged`（**只标不删**，信任链原则） |
| `know.py concept <slug> --query "<concept>"` | 当概念被 ≥2 篇论文命中时，懒创建 `knowledge-base/concepts/<slug>.md` 脚手架（sources 由代码核验，正文由 agent 补） |

### 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `KNOW_DB` | `knowledge-base/index.sqlite` | SQLite 查询底座路径 |
| `KNOW_KB` | `knowledge-base` | markdown 归档目录 |
| `KNOW_DOI_MAP` | 空 | `doi_map.json` 路径（身份映射第 1 层） |
| `KNOW_METADATA_DIR` | 空 | litrev metadata JSON 目录（身份映射第 2 层） |
| `KNOW_MODEL_ALIAS` | `gemini-flash-lite` | 匹配 derived JSON 的模型别名 |
| `KNOW_PROJECT` | `power-system-cyber-security-review` | 论文页的 `project` 标签 |

## 数据产物（`knowledge-base/`）

| 路径 | 类型 | 谁写 |
|---|---|---|
| `index.sqlite` | 查询底座（`papers` / `claims` / FTS5），gitignored、可重建 | 仅代码 |
| `papers/{paper_id}.md` | 每篇一页：frontmatter（doi/title/authors/year/project/identity_status）+ claims + `cite://` 锚点表 | 仅代码 |
| `concepts/{slug}.md` | 每概念一页：定义 + 跨篇演进 + `[[链接]]` | agent 懒创建（层内唯一 LLM 写入） |
| `catalog.md` / `log.md` | 论文索引 / 追加式日志 | 仅代码 |
| `schema.md` | 给 agent 读的查询协议（validate → search → cite:// → 归属作答） | 维护者 |

## 核心概念

- **锚点 `cite://{paper_id}/{anchor}`**：anchor 是段落文本 NFKC 归一化 + 空白折叠后的 sha1-8（`p` 前缀）。实测 OCR 段落漂移 <5%，主锚点命中 ~94%，漂移行走模糊重匹配（difflib ratio ≥0.9），全程无 LLM。
- **claim**：来自 litrev-extract 改造后 prompt 的 `evidence_quote` 字段（≤18 词逐字片段），ingest 时校验可回锚（existence gate），解不到的 `broken`/`unmatched` 丢弃不入库。
- **身份三层**：`clean`（doi_map verified）/ `fmatter_trap`（`.fmatter` 伪 DOI，置空）/ `unresolved`（DOI 置空，保留 title/authors/year）/ `unresolved_meta`（metadata 候选 DOI，标注未验证）。
- **幂等**：重复 ingest 按 `(paper_id, concept, quote)` 去重，不产生重复 claim。
- **标不删**：有冲突只 `flag`，不删除。

## 当前状态

- 知识层内容：84 篇论文 / 172 条 claims（语料 A 34 篇 `power-system-cyber-security-review` + 语料 B 50 篇 `thesis-litrev`），`validate` OK。
- 测试：84/84 通过。
- 已知限制：
  - 语料 B 的 claims 是用 cyber-security 的 prompt 跑的（主题错位，大量 null），真正使用前需 P2P 专属 prompt 重跑；
  - 13 篇 `unresolved_meta` 的 DOI 待人工确认；
  - agent 是否真会在写作时来查这层，尚未经真实使用验证。

## 相关文档

- `../knowledge-base/schema.md` — agent 查询协议（握手、检索、归属、失败分支）
- `../.plan/knowledge-layer-master-plan.md` — 总规划与 Phase 0–3 记录
- `../phase0-lab/PHASE0_REPORT.md` / `PHASE05_REPORT.md` / `PHASE10_REPORT.md` / `PHASE2_REPORT.md` — 实验证据