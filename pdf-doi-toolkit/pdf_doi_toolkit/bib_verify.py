"""
BibTeX 参考文献核验 —— 用 Semantic Scholar 做兜底 / 交叉核验。

针对一条 .bib 中的引用（标题 + 第一作者 + 年份），向 Semantic Scholar
按标题检索，补齐并比对 CrossRef 缺失或滞后的字段：

  - 会议 / 预印本论文（无出版商 DOI）的出处、CorpusID 与 arXiv DOI
  - 卷期页码、年份、第一作者是否与 S2 记录一致（flags 提示差异）

命令行:
    python -m pdf_doi_toolkit.bib_verify thesis.bib --out report.md
    python -m pdf_doi_toolkit.bib_verify thesis.bib --backend browser

Python:
    from pdf_doi_toolkit.bib_verify import parse_bib, verify_bib, format_report
    rows = verify_bib(parse_bib(text), SemanticScholarClient())
    print(format_report(rows))
"""

import argparse
import os
import re
import sys
import time
import unicodedata

from .utils import strict_authors_match


# ----------------------------------------------------------------------
#  BibTeX 解析
# ----------------------------------------------------------------------

def _find_matching_brace(text: str, open_idx: int,
                         top_level_quotes: bool = False) -> int:
    """
    text[open_idx] == '{'，返回与之配对的 '}' 下标（-1 = 未闭合）。

    top_level_quotes=True 时，在条目的最外层（depth == 1）把 "..." 当字符串
    跳过（条目字段可用 "..." 包裹）；字段值花括号内部（depth >= 2）的引号
    一律按字面量处理（如 LaTeX 的 \\"{u}）。
    """
    depth = 0
    in_quote = False
    i = open_idx
    n = len(text)
    while i < n:
        c = text[i]
        if in_quote:
            if c == '"' and text[i - 1] != "\\":
                in_quote = False
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        elif top_level_quotes and c == '"' and depth == 1:
            in_quote = True
        i += 1
    return -1


def _parse_fields(body: str) -> dict:
    """把条目 body（key 之后的部分）解析为 {field: value}。"""
    fields = {}
    i, n = 0, len(body)
    while i < n:
        while i < n and body[i] in " \t\r\n,":
            i += 1
        if i >= n:
            break
        m = re.match(r"([A-Za-z][\w\-:]*)\s*=\s*", body[i:])
        if not m:
            break
        name = m.group(1).lower()
        i += m.end()
        if i >= n:
            break
        if body[i] == "{":
            end = _find_matching_brace(body, i)
            if end == -1:
                val, i = body[i + 1:], n
            else:
                val, i = body[i + 1:end], end + 1
        elif body[i] == '"':
            j = i + 1
            depth = 0
            while j < n:
                c = body[j]
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                elif c == '"' and depth == 0 and body[j - 1] != "\\":
                    break
                j += 1
            val, i = body[i + 1:j], j + 1
        else:
            m2 = re.match(r"[^,\n]+", body[i:])
            val = m2.group(0).strip() if m2 else ""
            i += m2.end() if m2 else 0
        fields[name] = re.sub(r"\s+", " ", val).strip()
    return fields


_ACCENTS = {'"': "\u0308", "'": "\u0301", "`": "\u0300", "^": "\u0302", "~": "\u0303", "c": "\u0327"}
_SPECIAL_LETTERS = {"ss": "ß", "aa": "å", "AA": "Å", "o": "ø", "O": "Ø", "l": "ł", "L": "Ł"}


def _latex_accents(value: str) -> str:
    r"""把 \"{u} / \'e / \c{c} 等 LaTeX 重音转成 Unicode（\"{u} → ü）。"""
    def _repl(m):
        acc, ch = m.group(1), m.group(2)
        combining = _ACCENTS.get(acc)
        if combining:
            return unicodedata.normalize("NFC", ch + combining)
        return ch

    value = re.sub(r'\\(["\'`^~c])\s*\{?([A-Za-z])\}?', _repl, value)
    return re.sub(r"\\(ss|aa|AA|o|O|l|L)(?![A-Za-z])", lambda m: _SPECIAL_LETTERS[m.group(1)], value)


def _clean_latex(value: str) -> str:
    """去掉 BibTeX 的防大小写花括号与常见转义。"""
    value = _latex_accents(value)
    value = value.replace("{", "").replace("}", "")
    value = value.replace("\\&", "&").replace("~", " ")
    return re.sub(r"\s+", " ", value).strip()


def _normalize_bib_author(name: str) -> str:
    """'Achiam, Joshua' → 'Joshua Achiam'；'Joshua Achiam' 原样。"""
    name = _clean_latex(name).strip()
    if "," in name:
        last, _, first = name.partition(",")
        first = first.strip()
        return f"{first} {last.strip()}".strip()
    return name


def parse_bib(text: str) -> list:
    """
    解析 .bib 文本，返回条目列表:
      [{"key", "type", "title", "author", "year", "venue", "volume",
        "pages", "doi", "eprint", "fields"}, ...]

    author 为第一作者全名（'First Last' 形式），venue 取 journal 或 booktitle。
    """
    entries = []
    i, n = 0, len(text)
    while i < n:
        at = text.find("@", i)
        if at == -1:
            break
        m = re.match(r"@\s*([A-Za-z]+)\s*([{(])", text[at:])
        if not m:
            i = at + 1
            continue
        etype = m.group(1).lower()
        open_idx = at + m.end() - 1
        close_idx = _find_matching_brace(text, open_idx, top_level_quotes=True)
        if close_idx == -1:
            break
        inner = text[open_idx + 1:close_idx]
        i = close_idx + 1

        if etype in ("comment", "string", "preamble"):
            continue
        comma = inner.find(",")
        if comma == -1:
            continue
        key = inner[:comma].strip()
        fields = _parse_fields(inner[comma + 1:])

        authors_raw = fields.get("author", "")
        authors = [_normalize_bib_author(a)
                   for a in re.split(r"\s+and\s+", authors_raw) if a.strip()]
        title = _clean_latex(fields.get("title", ""))
        venue = _clean_latex(fields.get("journal") or fields.get("booktitle") or "")

        entries.append({
            "key": key,
            "type": etype,
            "title": title,
            "author": authors[0] if authors else "",
            "authors": authors,
            "year": (fields.get("year") or "").strip(),
            "venue": venue,
            "volume": fields.get("volume", "").strip(),
            "pages": fields.get("pages", "").strip(),
            "doi": fields.get("doi", "").strip(),
            "eprint": fields.get("eprint", "").strip(),
            "fields": fields,
        })
    return entries


# ----------------------------------------------------------------------
#  比对
# ----------------------------------------------------------------------

_MONTH_NAMES = {"jan", "feb", "mar", "apr", "may", "jun",
                "jul", "aug", "sep", "oct", "nov", "dec"}


def _norm_pages(pages: str) -> str:
    """'22--31' / '22–31' / '22 - 31' → '22-31'。"""
    p = re.sub(r"[‐‑‒–—―−]", "-", pages or "")
    p = re.sub(r"\s+", "", p)
    return p.replace("--", "-").strip("-")


def _norm_doi(doi: str) -> str:
    return (doi or "").strip().lower()


def _year_int(year) -> int | None:
    try:
        return int(str(year)[:4])
    except (ValueError, TypeError):
        return None


def verify_entry(entry: dict, client) -> dict:
    """对单条参考文献查 Semantic Scholar 并比对字段，返回结果行 dict。"""
    row = {
        "key": entry["key"], "type": entry["type"],
        "title": entry["title"], "author": entry["author"],
        "year": entry["year"], "venue": entry["venue"],
        "volume": entry["volume"], "pages": entry["pages"],
        "doi": entry["doi"],
        "s2_title": "", "s2_author": "", "s2_year": "", "s2_venue": "",
        "s2_journal": "", "s2_volume": "", "s2_pages": "",
        "s2_doi": "", "s2_corpus_id": None, "s2_url": "",
        "note": "", "status": "", "flags": [],
    }

    rec = client.search_by_title(
        entry["title"], entry["author"] or None, entry["year"] or None,
    )
    note = rec.get("note", "not_found")
    row["note"] = note
    row["s2_corpus_id"] = rec.get("corpus_id")
    row["s2_url"] = rec.get("url", "")
    if note != "ok":
        row["status"] = note
        return row

    row.update({
        "s2_title": rec.get("title", ""),
        "s2_author": rec.get("author", ""),
        "s2_year": rec.get("year", ""),
        "s2_venue": rec.get("venue", ""),
        "s2_journal": rec.get("journal", ""),
        "s2_volume": rec.get("volume", ""),
        "s2_pages": rec.get("pages", ""),
        "s2_doi": rec.get("doi", ""),
    })

    flags = []
    if entry["author"] and not strict_authors_match(entry["author"], rec.get("author", "")):
        flags.append("author_diff")

    y_bib, y_s2 = _year_int(entry["year"]), _year_int(rec.get("year"))
    if y_bib is not None and y_s2 is not None and abs(y_bib - y_s2) > 1:
        flags.append("year_diff")

    if entry["volume"] and rec.get("volume") and entry["volume"] != rec["volume"]:
        flags.append("volume_diff")
    if entry["pages"] and rec.get("pages") and _norm_pages(entry["pages"]) != _norm_pages(rec["pages"]):
        flags.append("pages_diff")
    if entry["doi"] and rec.get("doi") and _norm_doi(entry["doi"]) != _norm_doi(rec["doi"]):
        flags.append("doi_diff")

    row["flags"] = flags
    row["status"] = "diff" if flags else "ok"
    return row


def verify_bib(entries: list, client, delay: float = 0.0,
               progress: bool = True) -> list:
    """逐条核验（单线程；delay 为每条之间的间隔秒数）。"""
    rows = []
    total = len(entries)
    for i, entry in enumerate(entries, 1):
        if not entry.get("title"):
            rows.append({
                "key": entry["key"], "type": entry["type"], "title": "",
                "author": entry.get("author", ""), "year": entry.get("year", ""),
                "venue": entry.get("venue", ""), "volume": entry.get("volume", ""),
                "pages": entry.get("pages", ""), "doi": entry.get("doi", ""),
                "s2_title": "", "s2_author": "", "s2_year": "", "s2_venue": "",
                "s2_journal": "", "s2_volume": "", "s2_pages": "",
                "s2_doi": "", "s2_corpus_id": None, "s2_url": "",
                "note": "no_title", "status": "no_title", "flags": [],
            })
            continue
        row = verify_entry(entry, client)
        rows.append(row)
        if progress:
            mark = {"ok": "OK", "diff": "DIFF"}.get(row["status"], row["status"])
            print(f"  [{i}/{total}] {entry['key'][:28]:28s} {mark:9s} "
                  f"{(row['s2_title'] or '')[:48]}")
        if delay:
            time.sleep(delay)
    return rows


# ----------------------------------------------------------------------
#  报告
# ----------------------------------------------------------------------

def summarize(rows: list) -> dict:
    """统计各状态数量。"""
    s = {"total": len(rows), "ok": 0, "diff": 0}
    for r in rows:
        if r["status"] in ("ok", "diff"):
            s[r["status"]] += 1
        else:
            s[r["status"]] = s.get(r["status"], 0) + 1
    s["with_corpus"] = sum(1 for r in rows if r.get("s2_corpus_id"))
    s["with_s2_doi"] = sum(1 for r in rows if r.get("s2_doi"))
    return s


def format_report(rows: list, source_path: str = None,
                  backend: str = None) -> str:
    """生成 Markdown 报告。"""
    s = summarize(rows)
    lines = [
        "# BibTeX 参考文献 Semantic Scholar 核验报告",
        "",
    ]
    if source_path:
        lines.append(f"- 输入: `{source_path}`")
    lines.append(f"- 条目数: {s['total']}")
    if backend:
        lines.append(f"- 后端: {backend}")
    lines.append(f"- 生成时间: {time.strftime('%Y-%m-%d %H:%M')}")
    lines += [
        "",
        "## 总览",
        "",
        "| 状态 | 数量 |",
        "|------|:----:|",
        f"| 命中且一致 (ok) | {s['ok']} |",
        f"| 命中但字段有差异 (diff) | {s['diff']} |",
    ]
    for k, v in s.items():
        if k not in ("total", "ok", "diff", "with_corpus", "with_s2_doi"):
            lines.append(f"| {k} | {v} |")
    lines += [
        f"| 有 CorpusID | {s['with_corpus']} |",
        f"| 有 S2 DOI | {s['with_s2_doi']} |",
        "",
    ]

    # 需要人工关注的
    flagged = [r for r in rows if r["status"] not in ("ok",)]
    if flagged:
        lines.append("## 需人工关注")
        lines.append("")
        for r in flagged:
            detail = ", ".join(r.get("flags") or []) or r.get("note", "")
            s2_year = f" / S2 年 {r['s2_year']}" if r.get("s2_year") else ""
            s2_auth = f" / S2 作者 {r['s2_author']}" if r.get("s2_author") else ""
            lines.append(
                f"- **{r['key']}** — {detail} | 文献年 {r['year']}{s2_year}"
                f"{s2_auth} | 标题: {r['title'][:80]}"
            )
        lines.append("")

    # 全量表格
    lines.append("## 逐条结果")
    lines.append("")
    lines.append("| # | key | 标题 | S2 出处 | 年(文献/S2) | 卷(文献/S2) | 页(文献/S2) | CorpusID | S2 DOI | 状态 |")
    lines.append("|---|-----|------|---------|-------------|-------------|-------------|----------|--------|------|")
    for i, r in enumerate(rows, 1):
        s2_venue = r.get("s2_venue") or r.get("s2_journal") or ""
        venue = s2_venue.replace("|", "/")[:38]
        title = r["title"].replace("|", "/")[:52]
        vol = f"{r.get('volume','') or '—'} / {r.get('s2_volume','') or '—'}"
        pg = f"{r.get('pages','') or '—'} / {r.get('s2_pages','') or '—'}"
        yr = f"{r.get('year','') or '—'} / {r.get('s2_year','') or '—'}"
        cid = r.get("s2_corpus_id") or "—"
        doi = (r.get("s2_doi") or "—").replace("|", "/")[:36]
        status = r["status"]
        if r.get("flags"):
            status += f" ({','.join(r['flags'])})"
        lines.append(
            f"| {i} | {r['key']} | {title} | {venue} | {yr} | {vol} | {pg} | "
            f"{cid} | {doi} | {status} |"
        )
    lines.append("")
    return "\n".join(lines)


# ----------------------------------------------------------------------
#  CLI
# ----------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="s2-bib-check",
        description="用 Semantic Scholar 核验 .bib 参考文献（兜底 / 交叉核验）",
    )
    parser.add_argument("bib", help=".bib 文件路径")
    parser.add_argument("--out", help="报告输出路径（默认: {bib}.s2_report.md）")
    parser.add_argument("--backend", default="auto",
                        choices=["auto", "web", "browser", "graph"],
                        help="Semantic Scholar 后端（默认 auto）")
    parser.add_argument("--limit", type=int, default=0,
                        help="只核验前 N 条（0 = 全部）")
    parser.add_argument("--delay", type=float, default=0.0,
                        help="每条之间的间隔秒数")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    bib_path = os.path.abspath(args.bib)
    if not os.path.isfile(bib_path):
        print(f"错误: 文件不存在 — {bib_path}", file=sys.stderr)
        sys.exit(1)

    with open(bib_path, "r", encoding="utf-8") as fh:
        entries = parse_bib(fh.read())
    if args.limit:
        entries = entries[:args.limit]

    from .semantic_scholar import SemanticScholarClient
    client = SemanticScholarClient(backend=args.backend)

    print(f"核验 {len(entries)} 条参考文献（backend={args.backend}）...")
    rows = verify_bib(entries, client, delay=args.delay)

    report = format_report(rows, source_path=bib_path, backend=args.backend)
    out_path = args.out or (bib_path + ".s2_report.md")
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(report)

    s = summarize(rows)
    print()
    print(f"完成: ok={s['ok']}, diff={s['diff']}, 其他={s['total'] - s['ok'] - s['diff']}")
    print(f"报告已保存: {out_path}")


if __name__ == "__main__":
    main()