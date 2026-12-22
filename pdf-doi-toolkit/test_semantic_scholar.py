"""
Semantic Scholar 兜底源 —— 离线单元测试（不访问网络）

覆盖:
  - web / graph 响应归一化
  - _pick_best 候选打分（作者/年份加分、覆盖率阈值）
  - to_bibtex 生成（对齐站点 Cite → BibTeX 的规则）
  - search_by_title / get_by_doi / get_by_arxiv 的后端调度与错误处理（monkeypatch）
  - auto 后端在 WAF 拦截（Blocked）时切到下一个后端
  - DOIMatcher.run_s2_fallback 兜底逻辑
  - bib_verify：parse_bib / verify_entry / format_report

运行:
    python test_semantic_scholar.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pdf_doi_toolkit.semantic_scholar import (
    SemanticScholarBlockedError,
    SemanticScholarClient,
    SemanticScholarRateLimitError,
    _title_tokens,
    _full_name,
)
from pdf_doi_toolkit.matcher import DOIMatcher
from pdf_doi_toolkit.utils import strict_authors_match
from pdf_doi_toolkit.bib_verify import (
    parse_bib, verify_entry, verify_bib, format_report, summarize,
)


# ----------------------------------------------------------------------
#  测试夹具（字段取自 bb-browser 抓包的真实响应）
# ----------------------------------------------------------------------

WEB_ITEM_CPO = {
    "id": "dd02fcaeb8c19693a7350a85cba745ed22a8cccc",
    "corpusId": 10647707,
    "title": {"text": "Constrained Policy Optimization"},
    "slug": "Constrained-Policy-Optimization-Achiam-Held",
    "structuredAuthors": [
        {"firstName": "Joshua", "middleNames": [], "lastName": "Achiam"},
        {"firstName": "David", "middleNames": [], "lastName": "Held"},
    ],
    "year": {"text": "2017"},
    "venue": {"text": "International Conference on Machine Learning"},
    "journal": {"pages": "22-31"},
    "doiInfo": {"doi": "10.48550/arXiv.1705.10528"},
    "pubDate": "2017-05-30",
}

WEB_ITEM_GCN = {
    "id": "a0a0a0a0b1b1b1b1c2c2c2c2d3d3d3d3e4e4e4e4",
    "corpusId": 3144218,
    "title": {"text": "Semi-Supervised Classification with Graph Convolutional Networks"},
    "slug": "Semi-Supervised-Classification-with-Graph-Convolutional-Networks-Kipf-Welling",
    "structuredAuthors": [
        {"firstName": "Thomas", "middleNames": [], "lastName": "Kipf"},
        {"firstName": "Max", "middleNames": [], "lastName": "Welling"},
    ],
    "year": {"text": "2016"},
    "venue": {"text": "International Conference on Learning Representations"},
    "journal": {"name": "ArXiv", "volume": "abs/1609.02907"},
    "doiInfo": {"doi": "10.48550/arXiv.1609.02907"},
    "pubDate": "2016-09-09",
}

GRAPH_ITEM_CPO = {
    "paperId": "dd02fcaeb8c19693a7350a85cba745ed22a8cccc",
    "corpusId": 10647707,
    "title": "Constrained Policy Optimization",
    "authors": [{"name": "Joshua Achiam"}, {"name": "David Held"}],
    "year": 2017,
    "venue": "International Conference on Machine Learning",
    "journal": {"name": "ArXiv", "volume": "abs/1705.10528"},
    "externalIds": {"DOI": "10.48550/arXiv.1705.10528", "ArXiv": "1705.10528"},
    "citationStyles": {"bibtex": "@article{Achiam2017,\n  title={Constrained Policy Optimization}\n}"},
    "publicationDate": "2017-05-30",
    "url": "https://www.semanticscholar.org/paper/dd02fcaeb8c19693a7350a85cba745ed22a8cccc",
}


def _mk_client(backend="web"):
    return SemanticScholarClient(backend=backend, request_delay=0, max_retries=1)


# ----------------------------------------------------------------------
#  归一化
# ----------------------------------------------------------------------

def test_normalize_web():
    print("=== 测试 _normalize_web ===")
    rec = SemanticScholarClient._normalize_web(WEB_ITEM_CPO)

    assert rec["paper_id"] == "dd02fcaeb8c19693a7350a85cba745ed22a8cccc"
    assert rec["corpus_id"] == 10647707
    assert rec["title"] == "Constrained Policy Optimization"
    assert rec["author"] == "Joshua Achiam"
    assert rec["authors"] == ["Joshua Achiam", "David Held"]
    assert rec["year"] == "2017"
    assert rec["venue"] == "International Conference on Machine Learning"
    assert rec["journal"] == ""                # CPO 的 journal 只有 pages，无 name
    assert rec["pages"] == "22-31"
    assert rec["volume"] == ""
    assert rec["doi"] == "10.48550/arXiv.1705.10528"
    assert rec["note"] == "ok"
    assert rec["url"].endswith("/Constrained-Policy-Optimization-Achiam-Held/dd02fcaeb8c19693a7350a85cba745ed22a8cccc")
    print("  ✅ CPO 记录字段")

    rec2 = SemanticScholarClient._normalize_web(WEB_ITEM_GCN)
    assert rec2["journal"] == "ArXiv"
    assert rec2["volume"] == "abs/1609.02907"
    assert rec2["pages"] == ""
    assert rec2["year"] == "2016"
    print("  ✅ GCN 记录字段（journal.name/volume）")

    # 空对象
    assert SemanticScholarClient._normalize_web({})["note"] == "ok"
    print()


def test_normalize_graph():
    print("=== 测试 _normalize_graph ===")
    rec = SemanticScholarClient._normalize_graph(GRAPH_ITEM_CPO)
    assert rec["corpus_id"] == 10647707
    assert rec["author"] == "Joshua Achiam"
    assert rec["doi"] == "10.48550/arXiv.1705.10528"
    assert rec["journal"] == "ArXiv"
    assert rec["volume"] == "abs/1705.10528"
    assert rec["bibtex"].startswith("@article{Achiam2017")
    print("  ✅ Graph API 记录字段")
    print()


def test_tokens_and_names():
    print("=== 测试 标题分词 / 姓名拼接 ===")
    assert _title_tokens("Constrained Policy Optimization") == {"constrained", "policy", "optimization"}
    assert _title_tokens("Multi-Agent: Safe RL!") == {"multi", "agent", "safe", "rl"}
    assert _full_name("Joshua", [], "Achiam") == "Joshua Achiam"
    assert _full_name("P.", ["W."], "Abbeel") == "P. W. Abbeel"
    print("  ✅ 分词与姓名")
    print()


def test_strict_authors_match():
    print("=== 测试 strict_authors_match ===")
    # 真阳性
    for a, b in [
        ("Joshua Achiam", "Josh Achiam"),
        ("Thomas N. Kipf", "Thomas Kipf"),
        ("Xiang-Yu Meng", "Xiangyu Meng"),
        ("Lara González-Cabaleiro", "Lara González‐Cabaleiro"),
        ("Kutalek", "Kutálek"),
        ("Kalahdaran", "Kaladharan"),
        ("Ingy ElSayed-Aly", "Ingy Elsayed-Aly"),
        ("Rüdiger Ehlers", "Rudiger Ehlers"),
        ("Achiam", "Joshua Achiam"),                 # 单段姓名按姓比
        ("Seyed Mohammad Taghi Gharibzadeh", "Seyed Mohammad Taghi Ghar"),
        ("Ahmed S. Zamzam", "Ahmed S. Zamzam"),
    ]:
        assert strict_authors_match(a, b), f"应匹配: {a} vs {b}"

    # 真阴性（宽松版 authors_match 在这些例子上会误判为 True）
    for a, b in [
        ("Tianyi Chen", "Min Zhang"),
        ("Ahmed S. Zamzam", "Yuhao Zhou"),
        ("Ankita Sharma", "Anchu Thomas"),
        ("Jingying Yang", "Le-Ping Sun"),
        ("John J Grainger", "B. Subramanyam"),
        ("Alex Ray", "Josh Achiam"),
        ("Wei Zhou", "Wonil Nam"),
        ("", "Test"),
        ("Test", ""),
    ]:
        assert not strict_authors_match(a, b), f"不应匹配: {a} vs {b}"
    print("  ✅ 11 组真阳性 + 9 组真阴性")
    print()


# ----------------------------------------------------------------------
#  _pick_best
# ----------------------------------------------------------------------

def test_pick_best():
    print("=== 测试 _pick_best ===")
    c = _mk_client()
    recs = [
        SemanticScholarClient._normalize_web(WEB_ITEM_CPO),
        SemanticScholarClient._normalize_web(WEB_ITEM_GCN),
    ]

    best = c._pick_best(recs, "Constrained Policy Optimization", "Achiam", 2017)
    assert best and best["title"] == "Constrained Policy Optimization"
    assert best["score"] == 3 + 50 + 30  # 3 词重叠 + 作者 + 年份
    print("  ✅ 精确匹配 + 作者/年份加分")

    # 同名不同作者：作者加分应选中对的
    dup = [
        {"title": "Safe Reinforcement Learning", "author": "John Doe", "year": "2019"},
        {"title": "Safe Reinforcement Learning", "author": "Mohammed Alshiekh", "year": "2018"},
    ]
    best = c._pick_best(dup, "Safe Reinforcement Learning", "Alshiekh", 2018)
    assert best["author"] == "Mohammed Alshiekh"
    print("  ✅ 同名候选用作者区分")

    # 覆盖率不足 → None
    assert c._pick_best(recs, "Quantum Computing Advances in 2024", None, None) is None
    print("  ✅ 覆盖率不足 → no_good_match")

    # 空标题 → None
    assert c._pick_best(recs, "", None, None) is None
    print("  ✅ 空标题")

    # 年份差 1 年 → +20
    b2 = c._pick_best(recs, "Constrained Policy Optimization", None, 2018)
    assert b2["score"] == 3 + 20
    print("  ✅ 年份差 1 年 +20")
    print()


def test_pick_best_acceptance_rules():
    """用 thesis.bib 实测中遇到的误配模式校验入选规则。"""
    print("=== 测试 _pick_best 入选规则（实测误配模式） ===")
    c = _mk_client()

    def rec(title, author, year):
        return {"title": title, "author": author, "year": str(year),
                "corpus_id": 1, "doi": "", "venue": "", "journal": "",
                "volume": "", "pages": ""}

    # 1) 词面重叠高但作者/年份都不对（Chen2022 模式）→ 拒绝
    cands = [
        rec("GridTradeRL: a multi-agent deep reinforcement learning framework for decentralized energy trading",
            "Md Irfan Hossain", 2026),
        rec("Self-Determination Theory and Deep Reinforcement Learning for Personalized Energy Feedback",
            "Min Zhang", 2025),
    ]
    assert c._pick_best(
        cands,
        "Empowering peer-to-peer energy trading in smart grid via deep reinforcement learning",
        "Tianyi Chen", 2022) is None
    print("  ✅ 标题词重叠但作者+年份都不匹配 → no_good_match")

    # 2) 相关但不同的论文（Sharma2024 模式）→ 拒绝
    cands = [rec("Review of Peer-to-Peer Energy Trading for Indian Scenario: Challenges and Opportunities",
                 "Anchu Thomas", 2021)]
    assert c._pick_best(
        cands,
        "Navigating Challenges and Opportunities in Peer-to-Peer Energy Trading: A Comprehensive Review on Indian Scenario",
        "Ankita Sharma", 2024) is None
    print("  ✅ 相关论文（标题相似、作者不同、年份差 3 年）→ no_good_match")

    # 3) 候选标题把查询标题当子串（Grainger1994 模式）→ 拒绝
    cands = [rec("GridMind: LLMs-Powered Agents for Power System Analysis and Operations",
                 "Hong-Wei Jin", 2025)]
    assert c._pick_best(cands, "Power System Analysis", "John J Grainger", 1994) is None
    print("  ✅ 长标题包含短查询（F1 低）+ 作者/年份不符 → no_good_match")

    # 4) 同名不同书（Power System Analysis, 2012, 其他作者）→ 年份不符 → 拒绝
    cands = [rec("Power System Analysis", "B. Subramanyam", 2012)]
    assert c._pick_best(cands, "Power System Analysis", "John J Grainger", 1994) is None
    print("  ✅ 同名但作者、年份都不符 → no_good_match")

    # 5) 标题一致、作者对不上但年份一致（Ray2019SafetyGym 模式）→ 接受，后续可报 author_diff
    cands = [rec("Benchmarking Safe Exploration in Deep Reinforcement Learning", "Josh Achiam", 2019)]
    b = c._pick_best(cands, "Benchmarking Safe Exploration in Deep Reinforcement Learning",
                     "Alex Ray", 2019)
    assert b is not None and b["author"] == "Josh Achiam" and b["title_f1"] == 1.0
    print("  ✅ 标题完全一致 + 年份一致 → 接受（可由 author_diff 提示）")

    # 6) 作者严格匹配 + 标题部分覆盖（≥0.4）→ 接受
    cands = [rec("Smooth Q-Learning: an algorithm for independent learners", "Elmehdi Amhraoui", 2023)]
    b = c._pick_best(
        cands,
        "Smooth Q-Learning: an algorithm for independent learners in stochastic cooperative markov games",
        "Elmehdi Amhraoui", 2023)
    assert b is not None and b["score"] == 8 + 50 + 30
    print("  ✅ 作者严格匹配 + 覆盖率 ≥ 0.4 → 接受")

    # 7) 作者严格匹配但标题覆盖率过低 → 拒绝
    cands = [rec("A completely unrelated paper about power systems", "Elmehdi Amhraoui", 2023)]
    assert c._pick_best(
        cands,
        "Smooth Q-Learning: an algorithm for independent learners in stochastic cooperative markov games",
        "Elmehdi Amhraoui", 2023) is None
    print("  ✅ 作者匹配但标题覆盖率 < 0.4 → 拒绝")

    # 8) 无作者时要求标题 F1 ≥ 0.9
    cands = [rec("Empowering peer-to-peer energy trading in smart grid via deep reinforcement learning "
                 "for multi-agent systems and energy management", "X Y", 2026)]
    assert c._pick_best(cands, "Empowering peer-to-peer energy trading in smart grid via deep reinforcement learning") is None
    b = c._pick_best([rec("Constrained Policy Optimization", "Joshua Achiam", 2017)],
                     "Constrained Policy Optimization")
    assert b is not None
    print("  ✅ 无作者查询：F1 < 0.9 拒绝，完全一致接受")
    print()


# ----------------------------------------------------------------------
#  BibTeX 生成
# ----------------------------------------------------------------------

def test_to_bibtex():
    print("=== 测试 to_bibtex ===")
    rec = SemanticScholarClient._normalize_web(WEB_ITEM_CPO)
    bib = SemanticScholarClient.to_bibtex(rec)

    assert bib.startswith("@inproceedings{Achiam2017ConstrainedPO,"), bib.splitlines()[0]
    assert "booktitle={International Conference on Machine Learning}" in bib
    assert "pages={22--31}" in bib            # 站点导出会因非 @article 丢掉 pages，这里保留
    assert "volume=" not in bib               # 网页数据里没有 volume
    assert "year={2017}" in bib
    assert "author={Joshua Achiam and David Held}" in bib
    assert "url={https://api.semanticscholar.org/CorpusID:10647707}" in bib
    print("  ✅ @inproceedings（CPO）")

    rec2 = SemanticScholarClient._normalize_web(WEB_ITEM_GCN)
    bib2 = SemanticScholarClient.to_bibtex(rec2)
    assert bib2.startswith("@article{Kipf2016SemiSupervisedCW,"), bib2.splitlines()[0]
    assert "journal={ArXiv}" in bib2
    assert "volume={abs/1609.02907}" in bib2
    print("  ✅ @article（GCN）")

    # Graph API 记录自带 citationStyles.bibtex → 优先用
    rec3 = SemanticScholarClient._normalize_graph(GRAPH_ITEM_CPO)
    c = _mk_client("web")
    assert c.get_bibtex(rec3).startswith("@article{Achiam2017")
    print("  ✅ Graph API citationStyles.bibtex 优先")
    print()


# ----------------------------------------------------------------------
#  后端调度 / 错误处理
# ----------------------------------------------------------------------

def test_search_by_title_ok_and_empty():
    print("=== 测试 search_by_title ===")
    c = _mk_client("web")
    c._web_search = lambda q, limit: [SemanticScholarClient._normalize_web(WEB_ITEM_CPO)]
    rec = c.search_by_title("Constrained Policy Optimization", "Achiam", 2017)
    assert rec["note"] == "ok"
    assert rec["corpus_id"] == 10647707
    assert rec["title_coverage"] == 1.0
    print("  ✅ 命中")

    c._web_search = lambda q, limit: []
    assert c.search_by_title("Whatever")["note"] == "no_results"
    print("  ✅ no_results")

    c._web_search = lambda q, limit: [SemanticScholarClient._normalize_web(WEB_ITEM_GCN)]
    assert c.search_by_title("Quantum Computing Advances in 2024")["note"] == "no_good_match"
    print("  ✅ no_good_match")

    assert c.search_by_title("")["note"] == "no_title"
    print("  ✅ no_title")
    print()


def test_blocked_and_auto_fallback():
    print("=== 测试 WAF 拦截与 auto 后端切换 ===")

    # web 被拦截 → note=blocked（固定 web 后端不切换）
    c = _mk_client("web")

    def blocked(q, limit):
        raise SemanticScholarBlockedError("HTTP 202")

    c._web_search = blocked
    assert c.search_by_title("Constrained Policy Optimization")["note"] == "blocked"
    assert "web" in c._disabled
    print("  ✅ web 被拦截 → blocked")

    # auto: web 被拦截 → 自动切 browser
    c2 = SemanticScholarClient(backend="auto", request_delay=0, max_retries=1)
    c2._web_search = blocked
    c2._bb_browser_command = lambda: ["bb-browser"]
    c2._browser_search = lambda q, limit: [SemanticScholarClient._normalize_web(WEB_ITEM_CPO)]
    rec = c2.search_by_title("Constrained Policy Optimization", "Achiam")
    assert rec["note"] == "ok" and rec["corpus_id"] == 10647707
    assert "web" in c2._disabled
    print("  ✅ auto: web 拦截 → browser 命中")

    # auto: web 拦截、无 bb-browser → 落 graph（这里模拟 429 → rate_limited）
    c3 = SemanticScholarClient(backend="auto", request_delay=0, max_retries=1)
    c3._web_search = blocked
    c3._bb_browser_command = lambda: None

    def rl(q, limit):
        raise SemanticScholarRateLimitError("HTTP 429")

    c3._graph_search = rl
    assert c3.search_by_title("Constrained Policy Optimization")["note"] == "rate_limited"
    print("  ✅ auto: web 拦截 → graph 限流 → rate_limited")
    print()


def test_get_by_identifier():
    print("=== 测试 get_by_doi / get_by_arxiv ===")
    calls = []

    c = SemanticScholarClient(backend="graph", request_delay=0, max_retries=1)

    def fake_graph_get(path, params):
        calls.append(path)
        return GRAPH_ITEM_CPO

    c._graph_get = fake_graph_get
    rec = c.get_by_doi("10.48550/arXiv.1705.10528")
    assert rec["note"] == "ok" and rec["corpus_id"] == 10647707
    assert calls[-1] == "paper/DOI:10.48550%2FarXiv.1705.10528"
    print("  ✅ DOI 直查")

    rec = c.get_by_arxiv("arXiv:1705.10528")
    assert rec["note"] == "ok"
    assert calls[-1] == "paper/ARXIV:1705.10528"
    print("  ✅ arXiv 直查（去掉 arXiv: 前缀）")

    rec = c.get_by_arxiv("https://arxiv.org/abs/1705.10528")
    assert calls[-1] == "paper/ARXIV:1705.10528"
    print("  ✅ arXiv URL 归一")

    c._graph_get = lambda path, params: None
    assert c.get_by_doi("10.9999/not.exist")["note"] == "not_found"
    print("  ✅ 404 → not_found")
    print()


def test_get_paper():
    print("=== 测试 get_paper（web 后端 + CorpusID 路由） ===")
    c = _mk_client("web")
    calls = []

    def fake_request(method, url, headers=None, body=None):
        calls.append((method, url))
        if url.endswith("/paper/dd02fcaeb8c19693a7350a85cba745ed22a8cccc"):
            import json as _json
            return 200, _json.dumps({"responseType": "PAPER_DETAIL", "paper": WEB_ITEM_CPO}), None
        if url.endswith("/paper/404notfound"):
            return 404, '{"error":"not found"}', None
        return 202, "", None

    c._request_with_retry = fake_request
    rec = c.get_paper("dd02fcaeb8c19693a7350a85cba745ed22a8cccc")
    assert rec["note"] == "ok" and rec["corpus_id"] == 10647707
    assert calls[-1] == ("GET", "https://www.semanticscholar.org/api/1/paper/dd02fcaeb8c19693a7350a85cba745ed22a8cccc")
    print("  ✅ hash id → 200 解析")

    assert c.get_paper("404notfound")["note"] == "not_found"
    assert c.get_paper("blockedid")["note"] == "blocked"
    print("  ✅ 404 → not_found；202 → blocked")

    # 纯数字 CorpusID → 走 Graph API 标识符直查
    seen = []
    c._graph_get = lambda path, params: (seen.append(path) or GRAPH_ITEM_CPO)
    rec = c.get_paper("10647707")
    assert rec["note"] == "ok" and seen[-1] == "paper/CorpusID:10647707"
    print("  ✅ 数字 CorpusID → paper/CorpusID:xxx（Graph API）")
    print()


def test_browser_search_parse():
    print("=== 测试 browser 后端 eval 响应解析 ===")
    c = _mk_client("browser")
    payload = {'status': 200, 'body': '{"results": [{"corpusId": 1}]}'}
    import json as _json
    c._browser_eval = lambda js: _json.dumps(payload)
    items = c._browser_search("x", 3)
    assert items and items[0]["corpus_id"] == 1
    print("  ✅ 200 解析")

    c._browser_eval = lambda js: _json.dumps({"status": 202, "body": ""})
    try:
        c._browser_search("x", 3)
        assert False, "应抛 Blocked"
    except SemanticScholarBlockedError:
        print("  ✅ 202 → SemanticScholarBlockedError")
    print()


# ----------------------------------------------------------------------
#  Matcher 集成
# ----------------------------------------------------------------------

class _FakeS2:
    def __init__(self, record):
        self.record = record

    def search_by_title(self, title, expected_author=None, expected_year=None, limit=None):
        return dict(self.record)


def _mk_unmatched_matcher():
    m = DOIMatcher(".", no_cache=True)
    m.entries = [{
        "pdf_name": "achiam.pdf",
        "folder_exists": True,
        "json_title": "Constrained Policy Optimization",
        "json_author": "Joshua Achiam",
        "json_doi": "",
    }]
    m.results = [{
        "pdf_name": "achiam.pdf",
        "final_title": "Constrained Policy Optimization",
        "final_author": "Joshua Achiam",
        "cr_doi": None,
        "cr_author": None,
        "match": False,
        "note": "no_results",
    }]
    return m


def test_matcher_s2_fallback():
    print("=== 测试 DOIMatcher.run_s2_fallback ===")
    m = _mk_unmatched_matcher()
    rec = SemanticScholarClient._normalize_web(WEB_ITEM_CPO)
    rec["note"] = "ok"
    m.s2 = _FakeS2(rec)

    hits = m.run_s2_fallback()
    assert len(hits) == 1
    r = m.results[0]
    assert r["cr_doi"] == "10.48550/arXiv.1705.10528"
    assert r["match"] is True
    assert r["source"] == "s2"
    assert r["s2_corpus_id"] == 10647707
    assert r["s2_venue"] == "International Conference on Machine Learning"
    assert "International Conference on Machine Learning" in r["note"]
    assert m.summary()["s2_matched"] == 1
    print("  ✅ 未命中 → S2 命中并原地更新")

    # 已有 CrossRef 结果 → 不参与
    m2 = _mk_unmatched_matcher()
    m2.results[0]["cr_doi"] = "10.1234/existing"
    m2.results[0]["match"] = True
    m2.s2 = _FakeS2(rec)
    assert m2.run_s2_fallback() == []
    assert m2.results[0]["cr_doi"] == "10.1234/existing"
    print("  ✅ 不覆盖已有 CrossRef 结果")

    # 作者不匹配 → 不 match，但保留 s2 旁证
    m3 = _mk_unmatched_matcher()
    m3.entries[0]["json_author"] = "Someone Else"
    bad = dict(rec)
    m3.s2 = _FakeS2(bad)
    assert m3.run_s2_fallback() == []
    assert m3.results[0]["match"] is False
    assert "author_mismatch" in m3.results[0]["s2_note"]
    assert m3.results[0]["s2_corpus_id"] == 10647707
    print("  ✅ 作者不匹配 → 保留旁证、不自动 match")
    print()


# ----------------------------------------------------------------------
#  bib_verify
# ----------------------------------------------------------------------

SAMPLE_BIB = r"""
@inproceedings{Achiam2017CPO,
  title={Constrained Policy Optimization},
  author={Achiam, Joshua and Held, David and Tamar, Aviv},
  booktitle={Proceedings of the 34th International Conference on Machine Learning},
  volume={70},
  pages={22--31},
  year={2017}
}

@inproceedings{Kipf2017GCN,
  title={Semi-Supervised Classification with Graph Convolutional {Networks}},
  author={Kipf, Thomas N. and Welling, Max},
  booktitle={International Conference on Learning Representations},
  year={2017}
}

@article{Alshiekh2018Shielding,
  title={Safe Reinforcement Learning via Shielding},
  author={Alshiekh, Mohammed and Ehlers, R\"{u}diger and Topcu, Ufuk},
  booktitle={Proceedings of the AAAI Conference on Artificial Intelligence},
  pages={2669--2678},
  year={2018},
  doi={10.1609/aaai.v32i1.11797}
}
"""


def test_parse_bib():
    print("=== 测试 parse_bib ===")
    entries = parse_bib(SAMPLE_BIB)
    assert len(entries) == 3
    e = entries[0]
    assert e["key"] == "Achiam2017CPO"
    assert e["type"] == "inproceedings"
    assert e["author"] == "Joshua Achiam"
    assert e["year"] == "2017"
    assert e["volume"] == "70" and e["pages"] == "22--31"
    assert e["venue"].startswith("Proceedings of the 34th")

    # 花括号保护 + LaTeX 引号转义
    e2 = entries[1]
    assert e2["title"] == "Semi-Supervised Classification with Graph Convolutional Networks"
    e3 = entries[2]
    assert e3["authors"] == ["Mohammed Alshiekh", "R\u00fcdiger Ehlers", "Ufuk Topcu"]
    assert e3["doi"] == "10.1609/aaai.v32i1.11797"
    print("  ✅ 字段解析（嵌套花括号 / LaTeX 重音转 Unicode / doi）")
    print()


def test_verify_entry():
    print("=== 测试 verify_entry ===")
    entries = parse_bib(SAMPLE_BIB)

    class FakeClient:
        def search_by_title(self, title, author=None, year=None, limit=None):
            if "Constrained" in title:
                rec = SemanticScholarClient._normalize_web(WEB_ITEM_CPO)
                rec["note"] = "ok"
                return rec
            if "Semi-Supervised" in title:
                rec = SemanticScholarClient._normalize_web(WEB_ITEM_GCN)
                rec["note"] = "ok"
                return rec
            return {"note": "no_results"}

    rows = verify_bib(entries, FakeClient(), progress=False)
    assert rows[0]["status"] == "ok", rows[0]["flags"]    # CPO: 年份一致、作者一致、pages 22--31 == 22-31
    assert rows[0]["s2_corpus_id"] == 10647707
    assert rows[0]["s2_doi"] == "10.48550/arXiv.1705.10528"

    # GCN: S2 年份 2016（预印本年）vs 文献 2017 → 相差 1 年，属容差内 → ok
    assert rows[1]["status"] == "ok", rows[1]["flags"]
    assert rows[1]["flags"] == []

    # 相差 >1 年才报 year_diff
    stale = dict(entries[1], year="2014")
    row_stale = verify_entry(stale, FakeClient())
    assert row_stale["status"] == "diff"
    assert "year_diff" in row_stale["flags"]

    # 未找到
    assert rows[2]["status"] == "no_results"
    print("  ✅ ok / year_diff(容差±1年) / no_results 判定")

    s = summarize(rows)
    assert s["ok"] == 2 and s["total"] == 3 and s["with_corpus"] == 2
    assert s.get("no_results") == 1
    report = format_report(rows, "sample.bib", "web")
    assert "no_results" in report and "Achiam2017CPO" in report
    print("  ✅ 汇总与报告生成")
    print()


if __name__ == "__main__":
    test_normalize_web()
    test_normalize_graph()
    test_tokens_and_names()
    test_strict_authors_match()
    test_pick_best()
    test_pick_best_acceptance_rules()
    test_to_bibtex()
    test_search_by_title_ok_and_empty()
    test_blocked_and_auto_fallback()
    test_get_by_identifier()
    test_get_paper()
    test_browser_search_parse()
    test_matcher_s2_fallback()
    test_parse_bib()
    test_verify_entry()
    print("Semantic Scholar 离线测试全部通过！")