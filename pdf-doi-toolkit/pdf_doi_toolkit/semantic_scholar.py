"""
Semantic Scholar 查询 / 核验客户端（CrossRef 之外的兜底来源）。

作为 CrossRef 的可选兜底与交叉核验源，覆盖三类 CrossRef 短板：
  - 无出版商 DOI 的会议/预印本论文（arXiv / OpenReview / PMLR …）的出处与 CorpusID
  - CrossRef 元数据滞后（如 page=1-1、无卷期）时的补充字段
  - 预印本正式发表后改名条目的发现

三个后端（backend 参数）:
  web     站点内部 JSON API（bb-browser 抓包确认，默认）:
            POST {S2_WEB_BASE_URL}/search          → 标题搜索
            GET  {S2_WEB_BASE_URL}/paper/{paper_id} → 单篇详情
          必须携带 X-S2-Client: webapp-browser + X-S2-UI-Version 请求头；
          无有效 aws-waf-token cookie 时可能被 WAF 以 HTTP 202/403 拦截，
          抛 SemanticScholarBlockedError。
  browser 通过 bb-browser CLI 在 semanticscholar.org 页面上下文里做同源 fetch
          （带登录态/浏览器 cookie，可绕过 WAF 挑战）。
  graph   官方 Graph API（api.semanticscholar.org/graph/v1）:
            支持 DOI: / ARXIV: / CorpusID: 标识符直查，含 citationStyles(BibTeX)
            共享配额限流严格（429），配置 S2_API_KEY 可提高配额。
  auto    默认：web → （被 WAF 拦截时）browser → graph。

环境变量:
  S2_COOKIE       站点 cookie（至少 aws-waf-token=...），用于 web 后端
  S2_API_KEY      Graph API key（请求头 x-api-key）
  S2_UI_VERSION   覆盖 X-S2-UI-Version（站点前端发版后需要更新）
  S2_BB_BROWSER   指定 bb-browser CLI 可执行文件（默认自动探测）

用法:
    client = SemanticScholarClient()
    rec = client.search_by_title("Constrained Policy Optimization", "Achiam")
    print(rec["corpus_id"], rec["venue"], rec["volume"], rec["pages"])
    print(client.to_bibtex(rec))
    rec2 = client.get_by_doi("10.1109/TPWRS.2016.2589464")
    rec3 = client.get_by_arxiv("1705.10528")
"""

import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import (
    DEFAULT_USER_AGENT,
    S2_BROWSER_DOMAIN,
    S2_GRAPH_BASE_URL,
    S2_GRAPH_FIELDS,
    S2_MAX_RETRIES,
    S2_REQUEST_DELAY,
    S2_SEARCH_PAGE_SIZE,
    S2_TIMEOUT,
    S2_TITLE_COVERAGE_MIN,
    S2_TITLE_F1_STRONG,
    S2_WEB_BASE_URL,
    S2_WEB_CLIENT,
    S2_WEB_UI_VERSION,
)
from .utils import strict_authors_match

# 规范化记录字段（所有公开方法返回同一种结构）
_RECORD_FIELDS = (
    "paper_id", "corpus_id", "doi", "title", "author", "authors",
    "year", "venue", "journal", "volume", "pages", "pub_date",
    "url", "bibtex",
)


class SemanticScholarBlockedError(RuntimeError):
    """站点 API 被 WAF 挑战拦截（HTTP 202 / 403）。"""


class SemanticScholarRateLimitError(RuntimeError):
    """Graph API 429 限流，重试耗尽。"""


def _empty_record(note: str) -> dict:
    """构造一个「未命中」的规范化记录。"""
    rec = {k: "" for k in _RECORD_FIELDS}
    rec["authors"] = []
    rec["corpus_id"] = None
    rec["source"] = "semantic_scholar"
    rec["note"] = note
    return rec


def _search_payload(query: str, page_size: int) -> dict:
    """站点搜索接口 POST /api/1/search 的请求体（bb-browser 抓包字段）。"""
    return {
        "queryString": query,
        "page": 1,
        "pageSize": page_size,
        "sort": "relevance",
        "authors": [],
        "coAuthors": [],
        "venues": [],
        "yearFilter": None,
        "requireViewablePdf": False,
        "fieldsOfStudy": [],
        "hydrateWithDdb": True,
        "includeTldrs": False,
        "performTitleMatch": True,
        "includeBadges": True,
        "getQuerySuggestions": False,
        "cues": [],
        "includePdfVisibility": True,
    }


def _title_tokens(text: str) -> set:
    """标题分词（小写、非字母数字转空格），用于词覆盖率计算。"""
    return {t for t in re.sub(r"[^\w]+", " ", (text or "").lower()).split() if t}


def _full_name(first: str, middle, last: str) -> str:
    """拼接 first / middleNames / last 为全名。"""
    parts = [first or "", " ".join(middle or []), last or ""]
    return " ".join(p for p in parts if p).strip()


def _person_name(name: str) -> str:
    """'Last, First' → 'First Last' 形式不处理；用于 Graph API 的扁平民名。"""
    return (name or "").strip()


class SemanticScholarClient:
    """
    Semantic Scholar 客户端（CrossRef 兜底 / 交叉核验）。

    参数:
        backend: "auto" | "web" | "browser" | "graph"（默认 auto）
        cookie: 站点 cookie 字符串（默认读环境变量 S2_COOKIE）
        api_key: Graph API key（默认读环境变量 S2_API_KEY）
        ui_version: X-S2-UI-Version 覆盖值（默认读 S2_UI_VERSION 或内置常量）
        timeout: 单次 HTTP 超时秒数
        request_delay: 每次请求前的节流间隔秒数
        max_retries: 失败重试次数
        browser_domain: browser 后端 eval 的域名（默认 www.semanticscholar.org）
        page_size: 标题搜索返回候选数
    """

    def __init__(self, backend: str = "auto", cookie: str = None,
                 api_key: str = None, ui_version: str = None,
                 timeout: int = None, request_delay: float = None,
                 max_retries: int = None, browser_domain: str = None,
                 page_size: int = None, user_agent: str = None):
        if backend not in ("auto", "web", "browser", "graph"):
            raise ValueError(f"未知 backend: {backend}")
        self.backend = backend
        self.cookie = cookie if cookie is not None else os.environ.get("S2_COOKIE", "")
        self.api_key = api_key if api_key is not None else os.environ.get("S2_API_KEY", "")
        self.ui_version = (ui_version or os.environ.get("S2_UI_VERSION")
                           or S2_WEB_UI_VERSION)
        self.timeout = timeout or S2_TIMEOUT
        self.request_delay = S2_REQUEST_DELAY if request_delay is None else request_delay
        self.max_retries = max_retries or S2_MAX_RETRIES
        self.browser_domain = browser_domain or S2_BROWSER_DOMAIN
        self.page_size = page_size or S2_SEARCH_PAGE_SIZE
        self.user_agent = user_agent or DEFAULT_USER_AGENT

        # auto 模式下：记录已被 WAF 拦截 / 不可用的后端，后续请求跳过
        self._disabled = set()
        self._bb_cmd = None
        self._bb_checked = False

    # ------------------------------------------------------------------
    #  公开方法
    # ------------------------------------------------------------------

    def search_by_title(self, title: str, expected_author: str = None,
                        expected_year: int | str = None, limit: int = None) -> dict:
        """
        按标题搜索 Semantic Scholar，选出最佳匹配。

        参数:
            title: 论文标题（越完整越好）
            expected_author: 期望的第一作者（用于候选打分 + 优先选择）
            expected_year: 期望年份（精确 +30，差 1 年 +20）
            limit: 候选数量（默认 page_size）

        返回:
            规范化记录 dict；未命中时 note 为:
            "no_title" / "no_results" / "no_good_match" / "blocked" /
            "rate_limited" / "retries_exhausted" / "error: ..."
        """
        if not title or not title.strip():
            return _empty_record("no_title")

        candidates, err = self._search_raw(title, limit or self.page_size)
        if err:
            return _empty_record(err)
        if not candidates:
            return _empty_record("no_results")

        best = self._pick_best(candidates, title, expected_author, expected_year)
        if best is None:
            return _empty_record("no_good_match")
        return best

    def get_paper(self, paper_id: str) -> dict:
        """
        按 Semantic Scholar paper_id 查单篇详情。

        - 40 位 hex hash id：web / browser 后端可查（站点 API 不接受数字 CorpusID）
        - 纯数字 CorpusID：自动走 Graph API（paper/CorpusID:xxx）
        """
        if not paper_id:
            return _empty_record("no_id")
        pid = str(paper_id).strip()
        if pid.isdigit():
            return self._lookup_identifier(f"CorpusID:{pid}")
        paper_id = pid
        try:
            if self.backend == "graph":
                raw = self._graph_get(f"paper/{paper_id}", {"fields": S2_GRAPH_FIELDS})
                rec = self._normalize_graph(raw) if raw else None
            elif self.backend == "browser":
                raw = self._browser_get_paper(paper_id)
                rec = self._normalize_web(raw) if raw else None
            else:
                status, text, err = self._request_with_retry(
                    "GET", f"{S2_WEB_BASE_URL}/paper/{paper_id}",
                    headers=self._web_headers(),
                )
                if err:
                    return _empty_record(f"error: {err}")
                if status in (202, 403):
                    raise SemanticScholarBlockedError(f"HTTP {status}")
                if status == 404:
                    rec = None
                elif status == 200:
                    data = json.loads(text)
                    rec = self._normalize_web(data.get("paper", data))
                else:
                    return _empty_record(f"error: HTTP {status}")
        except SemanticScholarBlockedError:
            return _empty_record("blocked")
        except Exception as e:  # noqa: BLE001 - 返回 note 而非抛错
            return _empty_record(f"error: {str(e)[:60]}")

        if not rec:
            return _empty_record("not_found")
        rec["note"] = "ok"
        return rec

    def get_by_doi(self, doi: str) -> dict:
        """
        按 DOI 直查（走 Graph API：站点内部 API 不支持 DOI 标识符查询）。
        """
        if not doi:
            return _empty_record("no_doi")
        return self._lookup_identifier(f"DOI:{doi.strip()}")

    def get_by_arxiv(self, arxiv_id: str) -> dict:
        """
        按 arXiv ID 直查（如 "1705.10528"；走 Graph API）。
        """
        if not arxiv_id:
            return _empty_record("no_arxiv_id")
        ident = arxiv_id.strip()
        for prefix in ("https://arxiv.org/abs/", "http://arxiv.org/abs/", "arXiv:", "ARXIV:"):
            if ident.startswith(prefix):
                ident = ident[len(prefix):]
        return self._lookup_identifier(f"ARXIV:{ident}")

    def get_bibtex(self, record_or_id) -> str:
        """
        导出 BibTeX 字符串。

        参数可以是:
          - 规范化记录 dict（search_by_title / get_by_* 的返回）→ 本地生成
            （Graph API 记录的 citationStyles.bibtex 优先）
          - paper_id / "DOI:xxx" / "ARXIV:xxx" 字符串 → 先查再生成
        """
        if isinstance(record_or_id, str):
            ident = record_or_id.strip()
            if ident.startswith(("DOI:", "ARXIV:", "CorpusID:", "CorpusId:")):
                rec = self._lookup_identifier(ident)
            elif ident.startswith("10."):
                rec = self.get_by_doi(ident)
            else:
                rec = self.get_paper(ident)
        else:
            rec = record_or_id or {}
        if not rec or rec.get("note") not in (None, "ok"):
            return ""
        if rec.get("bibtex"):
            return rec["bibtex"]
        return self.to_bibtex(rec)

    @staticmethod
    def to_bibtex(record: dict) -> str:
        """
        由规范化记录生成 BibTeX（结构对齐站点 Cite → BibTeX 导出）:
          - journal 有 name → @article(journal=...)，否则 @inproceedings(booktitle=venue)
          - key = 第一作者姓 + 年份 + 标题前三个词首字母（首词原样）
          - 与站点导出的差异：volume / pages 只要存在就输出（站点仅在 @article 时输出）
        """
        title = record.get("title") or ""
        authors = list(record.get("authors") or [])
        if not authors and record.get("author"):
            authors = [record["author"]]
        journal = record.get("journal") or ""
        venue = record.get("venue") or ""
        year = str(record.get("year") or "")
        volume = str(record.get("volume") or "")
        pages = str(record.get("pages") or "")
        corpus_id = record.get("corpus_id")
        url = (f"https://api.semanticscholar.org/CorpusID:{corpus_id}"
               if corpus_id else (record.get("url") or ""))

        entry_type = "article" if journal else "inproceedings"

        words = title.split()
        tail = "".join(w if i == 0 else w[:1].upper()
                       for i, w in enumerate(words[:3]))
        first = authors[0] if authors else ""
        last_name = first.split()[-1] if first else ""
        cite_key = re.sub(r"\W", "", f"{last_name}{year}{tail}")[:45] or "ref"

        if pages and "-" in pages and "--" not in pages:
            pages = pages.replace("-", "--")

        fields = [("title", title), ("author", " and ".join(authors))]
        if journal:
            fields.append(("journal", journal))
        elif venue:
            fields.append(("booktitle", venue))
        if year:
            fields.append(("year", year))
        if volume:
            fields.append(("volume", volume))
        if pages:
            fields.append(("pages", pages))
        if url:
            fields.append(("url", url))

        body = ",\n  ".join(f"{k}={{{v}}}" for k, v in fields)
        return f"@{entry_type}{{{cite_key},\n  {body}\n}}"

    # ------------------------------------------------------------------
    #  后端调度
    # ------------------------------------------------------------------

    def _backend_order(self) -> list:
        if self.backend != "auto":
            return [self.backend]
        order = ["web"]
        if self._bb_browser_command():
            order.append("browser")
        order.append("graph")
        return [b for b in order if b not in self._disabled]

    def _search_raw(self, query: str, limit: int):
        """按后端顺序尝试搜索，返回 (候选记录列表, 错误 note)。"""
        errors = []
        for backend in self._backend_order():
            try:
                if backend == "web":
                    items = self._web_search(query, limit)
                elif backend == "browser":
                    items = self._browser_search(query, limit)
                else:
                    items = self._graph_search(query, limit)
                return items, None
            except SemanticScholarBlockedError:
                self._disabled.add(backend)
                errors.append(f"{backend} blocked")
            except SemanticScholarRateLimitError:
                errors.append(f"{backend} rate_limited")
            except Exception as e:  # noqa: BLE001
                errors.append(f"{backend}: {str(e)[:40]}")
        if not errors:
            return [], "retries_exhausted"
        if all("blocked" in e for e in errors):
            return [], "blocked"
        if any("rate_limited" in e for e in errors):
            return [], "rate_limited"
        return [], errors[-1][:60]

    # ------------------------------------------------------------------
    #  web 后端（站点内部 API）
    # ------------------------------------------------------------------

    def _web_headers(self) -> dict:
        headers = {
            "X-S2-Client": S2_WEB_CLIENT,
            "X-S2-UI-Version": self.ui_version,
            "Origin": "https://www.semanticscholar.org",
            "Referer": "https://www.semanticscholar.org/",
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    def _web_search(self, query: str, limit: int) -> list:
        payload = _search_payload(query, limit)
        status, text, err = self._request_with_retry(
            "POST", f"{S2_WEB_BASE_URL}/search", self._web_headers(), payload,
        )
        if err:
            raise RuntimeError(err)
        if status in (202, 403):
            raise SemanticScholarBlockedError(f"HTTP {status}")
        if status != 200:
            raise RuntimeError(f"HTTP {status}")
        data = json.loads(text)
        return [self._normalize_web(item) for item in data.get("results", [])]

    # ------------------------------------------------------------------
    #  browser 后端（bb-browser eval 同源 fetch）
    # ------------------------------------------------------------------

    def _bb_browser_command(self):
        """定位 bb-browser CLI，返回命令前缀 list 或 None。"""
        if self._bb_checked:
            return self._bb_cmd
        self._bb_checked = True
        env = os.environ.get("S2_BB_BROWSER")
        if env and os.path.exists(env):
            self._bb_cmd = [env]
            return self._bb_cmd
        # Windows: npm 的 .cmd/.exe shim 可能指向不存在的 dist，优先 node + cli.js
        appdata = os.environ.get("APPDATA")
        if appdata:
            cli = os.path.join(appdata, "npm", "node_modules", "@id-verne",
                               "bb-browser", "dist", "cli.js")
            node = shutil.which("node")
            if os.path.exists(cli) and node:
                self._bb_cmd = [node, cli]
                return self._bb_cmd
        exe = shutil.which("bb-browser")
        if exe:
            self._bb_cmd = [exe]
        return self._bb_cmd

    def _browser_eval(self, js: str) -> str:
        cmd = self._bb_browser_command()
        if not cmd:
            raise RuntimeError("bb-browser not found")
        proc = subprocess.run(
            cmd + ["eval", js, "--domain", self.browser_domain],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=self.timeout + 30,
        )
        if proc.returncode != 0:
            msg = (proc.stderr or proc.stdout or "").strip()[:120]
            raise RuntimeError(f"bb-browser eval failed: {msg}")
        return proc.stdout.strip()

    @staticmethod
    def _parse_eval_response(text: str) -> tuple:
        """解析 eval 返回的 {"status":..., "body":"..."} → (status, body)。"""
        obj = json.loads(text)
        return int(obj.get("status", 0)), obj.get("body", "")

    def _browser_search(self, query: str, limit: int) -> list:
        payload = json.dumps(_search_payload(query, limit))
        js = (
            "fetch('/api/1/search',{method:'POST',headers:{'Content-Type':'application/json',"
            f"'X-S2-Client':'{S2_WEB_CLIENT}','X-S2-UI-Version':'{self.ui_version}'}},"
            f"body:{json.dumps(payload)}}})"
            ".then(r=>r.text().then(t=>JSON.stringify({status:r.status,body:t})))"
        )
        status, body = self._parse_eval_response(self._browser_eval(js))
        if status in (202, 403):
            raise SemanticScholarBlockedError(f"HTTP {status}")
        if status != 200:
            raise RuntimeError(f"HTTP {status}")
        data = json.loads(body)
        return [self._normalize_web(item) for item in data.get("results", [])]

    def _browser_get_paper(self, paper_id: str):
        js = ("fetch('/api/1/paper/" + paper_id + "')"
              ".then(r=>r.text().then(t=>JSON.stringify({status:r.status,body:t})))")
        status, body = self._parse_eval_response(self._browser_eval(js))
        if status != 200:
            return None
        data = json.loads(body)
        return data.get("paper", data)

    # ------------------------------------------------------------------
    #  graph 后端（官方 API）
    # ------------------------------------------------------------------

    def _graph_get(self, path: str, params: dict):
        url = f"{S2_GRAPH_BASE_URL}/{path}?{urllib.parse.urlencode(params)}"
        headers = {}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        for attempt in range(1, self.max_retries + 1):
            status, text, err = self._request_once("GET", url, headers)
            if err:
                if attempt < self.max_retries:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                raise RuntimeError(err)
            if status == 200:
                return json.loads(text)
            if status == 404:
                return None
            if status == 429:
                if attempt < self.max_retries:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                raise SemanticScholarRateLimitError("HTTP 429")
            raise RuntimeError(f"HTTP {status}")
        raise SemanticScholarRateLimitError("HTTP 429")

    def _graph_search(self, query: str, limit: int) -> list:
        data = self._graph_get("paper/search", {
            "query": query, "limit": limit, "fields": S2_GRAPH_FIELDS,
        })
        if not data:
            return []
        return [self._normalize_graph(item) for item in data.get("data", [])]

    def _lookup_identifier(self, ident: str) -> dict:
        """Graph API 标识符直查（DOI:xxx / ARXIV:xxx / CorpusID:xxx）。"""
        try:
            raw = self._graph_get(f"paper/{urllib.parse.quote(ident, safe=':')}",
                                  {"fields": S2_GRAPH_FIELDS})
        except SemanticScholarRateLimitError:
            return _empty_record("rate_limited")
        except Exception as e:  # noqa: BLE001
            return _empty_record(f"error: {str(e)[:60]}")
        if not raw:
            return _empty_record("not_found")
        rec = self._normalize_graph(raw)
        rec["note"] = "ok"
        return rec

    # ------------------------------------------------------------------
    #  底层 HTTP
    # ------------------------------------------------------------------

    def _request_once(self, method: str, url: str, headers: dict = None,
                      body: dict = None):
        """发一次请求，返回 (status, text, err)；不因 HTTP 4xx/5xx 抛错。"""
        hdrs = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace"), None
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace"), None
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            return 0, "", str(e)[:80]

    def _request_with_retry(self, method: str, url: str, headers: dict = None,
                            body: dict = None):
        """带节流 + 重试的请求。返回 (status, text, err)。"""
        last_err = None
        for attempt in range(1, self.max_retries + 1):
            if self.request_delay:
                time.sleep(self.request_delay if attempt == 1 else self.request_delay * attempt)
            status, text, err = self._request_once(method, url, headers, body)
            if err is None:
                if status == 429 and attempt < self.max_retries:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                return status, text, None
            last_err = err
            if attempt < self.max_retries:
                time.sleep(min(2 ** attempt, 8))
        return 0, "", last_err or "retries_exhausted"

    # ------------------------------------------------------------------
    #  结果归一化
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_web(item: dict) -> dict:
        """站点内部 API 的 paper 对象 → 规范化记录。"""
        rec = _empty_record("ok")
        if not item:
            return rec

        title = item.get("title") or {}
        if isinstance(title, dict):
            title = title.get("text") or ""

        year = item.get("year") or {}
        if isinstance(year, dict):
            year = year.get("text") or ""

        venue = item.get("venue") or {}
        if isinstance(venue, dict):
            venue = venue.get("text") or ""

        journal_obj = item.get("journal") or {}
        doi_info = item.get("doiInfo") or {}

        # 作者：优先 structuredAuthors，其次 authors 的嵌套结构
        authors = []
        for sa in item.get("structuredAuthors") or []:
            name = _full_name(sa.get("firstName", ""), sa.get("middleNames"),
                              sa.get("lastName", ""))
            if name:
                authors.append(name)
        if not authors:
            for pair in item.get("authors") or []:
                first = pair[0] if isinstance(pair, (list, tuple)) and pair else pair
                name = (first or {}).get("name", "") if isinstance(first, dict) else ""
                if name:
                    authors.append(name)

        rec.update({
            "paper_id": item.get("id") or "",
            "corpus_id": item.get("corpusId"),
            "doi": doi_info.get("doi") or "",
            "title": title,
            "author": authors[0] if authors else "",
            "authors": authors,
            "year": str(year),
            "venue": venue,
            "journal": journal_obj.get("name") or "",
            "volume": str(journal_obj.get("volume") or ""),
            "pages": str(journal_obj.get("pages") or ""),
            "pub_date": item.get("pubDate") or "",
            "url": SemanticScholarClient._paper_url(item),
            "bibtex": "",
            "note": "ok",
        })
        return rec

    @staticmethod
    def _paper_url(item: dict) -> str:
        pid = item.get("id") or ""
        slug = item.get("slug") or ""
        if pid and slug:
            return f"https://www.semanticscholar.org/paper/{slug}/{pid}"
        if pid:
            return f"https://www.semanticscholar.org/paper/{pid}"
        return ""

    @staticmethod
    def _normalize_graph(item: dict) -> dict:
        """Graph API 的 paper 对象 → 规范化记录。"""
        rec = _empty_record("ok")
        if not item:
            return rec

        authors = [a.get("name", "") for a in (item.get("authors") or []) if a.get("name")]
        journal_obj = item.get("journal") or {}
        ext = item.get("externalIds") or {}
        styles = item.get("citationStyles") or {}

        rec.update({
            "paper_id": item.get("paperId") or "",
            "corpus_id": item.get("corpusId"),
            "doi": ext.get("DOI") or "",
            "title": item.get("title") or "",
            "author": authors[0] if authors else "",
            "authors": authors,
            "year": str(item.get("year") or ""),
            "venue": item.get("venue") or "",
            "journal": journal_obj.get("name") or "",
            "volume": str(journal_obj.get("volume") or ""),
            "pages": str(journal_obj.get("pages") or ""),
            "pub_date": item.get("publicationDate") or "",
            "url": item.get("url") or "",
            "bibtex": styles.get("bibtex") or "",
            "note": "ok",
        })
        return rec

    # ------------------------------------------------------------------
    #  候选打分
    # ------------------------------------------------------------------

    def _pick_best(self, candidates: list, title: str,
                   expected_author: str = None,
                   expected_year: int | str = None) -> dict | None:
        """
        从候选中选最佳匹配。

        评分规则（对齐 CrossRefClient._pick_best）:
          - 标题共享词数（基础分）
          - 第一作者严格匹配 +50
          - 年份匹配：精确 +30，差 1 年 +20

        入选条件（需先通过，再按得分取最高）:
          - 有 expected_author: 作者严格匹配 且 标题词覆盖率 ≥ S2_TITLE_COVERAGE_MIN
            或 标题 F1 ≥ S2_TITLE_F1_STRONG 且年份相差 ≤ 1 年
          - 无 expected_author: 标题 F1 ≥ S2_TITLE_F1_STRONG

        标题 F1 = 2·共享词数 / (查询词数 + 候选词数)，对「候选标题很长、只包含查询词的
        一小段」的情况有惩罚（如 "Power System Analysis" vs "GridMind: … Power System Analysis"）。
        """
        q_tokens = _title_tokens(title)
        if not q_tokens:
            return None

        expected_year_int = None
        if expected_year not in (None, ""):
            try:
                expected_year_int = int(str(expected_year)[:4])
            except ValueError:
                expected_year_int = None

        accepted = []
        for rec in candidates:
            c_tokens = _title_tokens(rec.get("title", ""))
            shared = len(q_tokens & c_tokens)
            coverage = shared / len(q_tokens)
            f1 = (2 * shared / (len(q_tokens) + len(c_tokens))) if c_tokens else 0.0

            author_ok = bool(expected_author) and strict_authors_match(
                expected_author, rec.get("author", ""))
            score = shared + (50 if author_ok else 0)

            year_ok = False
            if expected_year_int is not None:
                try:
                    year = int(str(rec.get("year") or "")[:4])
                except ValueError:
                    year = None
                if year is not None:
                    if year == expected_year_int:
                        year_ok = True
                        score += 30
                    elif abs(year - expected_year_int) <= 1:
                        year_ok = True
                        score += 20

            if expected_author:
                ok = ((author_ok and coverage >= S2_TITLE_COVERAGE_MIN)
                      or (f1 >= S2_TITLE_F1_STRONG and year_ok))
            else:
                ok = f1 >= S2_TITLE_F1_STRONG
            if ok:
                accepted.append((score, rec, coverage, f1))

        if not accepted:
            return None

        score, best, coverage, f1 = max(accepted, key=lambda x: x[0])
        out = dict(best)
        out["score"] = score
        out["title_coverage"] = round(coverage, 2)
        out["title_f1"] = round(f1, 2)
        out["note"] = "ok"
        return out