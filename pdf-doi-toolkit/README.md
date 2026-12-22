# pdf-doi-toolkit — PDF DOI 重命名工具包

将散乱命名的学术 PDF 统一重命名为 `DOI.pdf` 格式。

## 安装

本项目使用 [uv](https://docs.astral.sh/uv/) 管理依赖。

```bash
uv sync
```

**依赖:** 零第三方依赖（仅标准库：`urllib`, `json`, `re`, `threading`, `concurrent.futures`）

## 快速开始

```python
from pdf_doi_toolkit import simple_rename_pipeline

matcher = simple_rename_pipeline("path/to/pdf/directory")
print(matcher.summary())
```

## 分步使用

```python
from pdf_doi_toolkit import DOIMatcher

matcher = DOIMatcher("path/to/pdf/directory")

# 第 1 步：扫描 PDF
matcher.scan_pdfs()
print(f"待处理: {len(matcher.entries)} 篇")

# 第 2 步：CrossRef 查询 + 作者验证
matcher.run_crossref_check()

# 第 3 步：重命名匹配的
matcher.rename_matched()

# 第 4 步：保存报告
matcher.save_report()
```

## 处理 ScienceDirect 格式

```python
matcher = DOIMatcher("path/to/pdfs")
matcher.scan_sciencedirect()
matcher.run_crossref_check()
matcher.rename_matched()
```

## x-mol 人工确认兜底

```python
from pdf_doi_toolkit import XMolFallback

# 生成确认清单
checklist = XMolFallback.generate_checklist(entries)

# 用户确认后执行
matcher.verify_manual_dois({"old.pdf": "10.xxxx/xxxxx"})
```

## Semantic Scholar 兜底 / 交叉核验

CrossRef 有三类短板：arXiv / OpenReview / PMLR 论文没有出版商 DOI，容易被同名 IEEE 论文误命中；
CrossRef 元数据可能滞后（`page=1-1`、不出卷期）；预印本正式发表后可能改名。Semantic Scholar（S2）
作为 CrossRef 之外的可选兜底源和交叉核验源，按标题 / DOI / arXiv ID 查 CorpusID、期刊/会议出处、
卷期页码，并可导出 BibTeX。

### 用法 1：PDF 匹配时兜底（接在 CrossRef 之后）

```bash
# CLI：CrossRef 没查到的条目再用 S2 按标题查一遍
pdf-doi --dir path/to/pdfs --s2-fallback

# 指定 S2 后端（默认 auto）
pdf-doi --dir path/to/pdfs --s2-fallback --s2-backend web
```

```python
matcher = simple_rename_pipeline("path/to/pdfs", s2_fallback=True)
```

`run_s2_fallback()` 只处理「有标题、但 CrossRef 没拿到 DOI」的条目，原地补充
`cr_doi / cr_author / match / note / source="s2"` 以及 `s2_*` 旁证字段（`s2_corpus_id`、
`s2_venue`、`s2_year`、`s2_volume`、`s2_pages`、`s2_note`）；已有 CrossRef 结果的行不会被覆盖。
作者不匹配时只保留 `s2_*` 旁证，不置 `match`。

### 用法 2：核验 .bib 参考文献

```bash
# 默认在 bib 旁边生成 {bib}.s2_report.md；--out 指定输出路径，--limit 只查前 N 条
python -m pdf_doi_toolkit.bib_verify path/to/thesis.bib --backend auto

# 等价入口（pip/uv 安装后）
s2-bib-check path/to/thesis.bib
```

```python
from pdf_doi_toolkit.bib_verify import parse_bib, verify_bib, format_report

entries = parse_bib(open("thesis.bib", encoding="utf-8").read())
rows = verify_bib(entries, client)          # client = SemanticScholarClient(...)
print(format_report(rows, "thesis.bib"))
```

每条文献给出 `status`（`ok` / `diff` / `no_results` / `no_good_match` / `blocked` …）与 `flags`
（`author_diff`、`year_diff`、`volume_diff`、`pages_diff`、`doi_diff`，年份容差 ±1 年以兼容预印本年）。
候选入选要求「作者严格匹配（姓 + 名首字母）且标题词覆盖 ≥ 0.4」，或「标题 F1 ≥ 0.9 且年份相差 ≤ 1」，
避免同词堆叠/同名的无关论文被误配（`strict_authors_match`，与 PDF 流程用的宽松 `authors_match` 并存）。

### Python 客户端

```python
from pdf_doi_toolkit import SemanticScholarClient

client = SemanticScholarClient()                      # backend="auto"
rec = client.search_by_title("Constrained Policy Optimization", "Achiam", 2017)
print(rec["corpus_id"], rec["venue"], rec["year"], rec["doi"], rec["note"])
print(client.to_bibtex(rec))                          # 对齐站点 Cite → BibTeX 的导出规则

client.get_by_doi("10.1109/TPWRS.2016.2589464")       # Graph API，DOI 直查
client.get_by_arxiv("1705.10528")                     # Graph API，arXiv 直查
client.get_paper("10647707")                          # 按 CorpusID / paper hash
```

### 三个后端（`--s2-backend`）

| 后端 | 说明 | 备注 |
|------|------|------|
| `web` | 站点内部 JSON API：`POST /api/1/search`、`GET /api/1/paper/{id}` | 需带 `X-S2-Client` + `X-S2-UI-Version` 头；无有效 `aws-waf-token` cookie 可能被 WAF 以 202/403 拦截 |
| `browser` | 通过 bb-browser CLI 在 semanticscholar.org 页面上下文里做同源 `fetch` | 复用浏览器 cookie / 登录态，可绕过 WAF；每次调用约 2–3 秒 |
| `graph` | 官方 Graph API（`api.semanticscholar.org/graph/v1`） | 支持 `DOI:` / `ARXIV:` / `CorpusID:` 直查和 `citationStyles.bibtex`；无 API key 时 429 限流严格 |
| `auto` | 默认：`web` →（被 WAF 拦截时）`browser` → `graph` | 被拦截的后端在当次 client 生命周期内自动跳过 |

环境变量：`S2_COOKIE`（web 后端 cookie，至少 `aws-waf-token=...`，可从 `bb-browser cookies --tab <id>` 取）、
`S2_API_KEY`（Graph API key）、`S2_UI_VERSION`（覆盖 `X-S2-UI-Version`，站点前端发版后需更新）、
`S2_BB_BROWSER`（指定 bb-browser CLI 可执行文件）。

## 项目结构

```
pdf-doi-toolkit/
├── pdf_doi_toolkit/          # 主包
│   ├── __init__.py           # 导出 + 一键入口
│   ├── config.py             # 所有可调参数
│   ├── utils.py              # 工具函数（作者匹配、DOI 格式处理）
│   ├── crossref.py           # CrossRef API 客户端
│   ├── scanner.py            # PDF 扫描与元数据提取
│   ├── sciencedirect.py      # ScienceDirect PII 解析
│   ├── xmol.py               # x-mol 兜底查询
│   ├── semantic_scholar.py   # Semantic Scholar 客户端（web / browser / graph 后端）
│   ├── bib_verify.py         # .bib 解析 + S2 核验报告
│   └── matcher.py            # DOIMatcher 主引擎
├── demo.py                   # 使用示例
├── tests.py                  # 单元测试
├── test_semantic_scholar.py  # S2 / bib_verify 离线测试
└── README.md                 # 本文件
```

## 关键特性

- **宽松作者匹配** — 容忍 Unicode 差异（`Kutálek` ↔ `Kutalek`）、拼写变体（`Kalahdaran` ↔ `Kaladharan`）、连字符变体
- **自动 .s001 兜底** — CrossRef 返回补充材料后缀时自动剥离重查
- **指数退避重试** — 5 次重试 + 随机抖动，应对 429 限流
- **ScienceDirect 支持** — PII 格式解析 + 按标题查询
- **x-mol 兜底** — 生成搜索链接和确认清单，人工确认后执行
- **Semantic Scholar 兜底 / 交叉核验** — `--s2-fallback` 补 CrossRef 漏检；`bib_verify` 核验 `.bib` 并出 Markdown 报告
- **零依赖** — 仅标准库