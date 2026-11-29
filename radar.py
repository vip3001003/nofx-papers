#!/usr/bin/env python3
"""Versioned arXiv discovery. Only the generated radar/ directory is written."""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import html
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

UTC = dt.timezone.utc
API = "https://export.arxiv.org/api/query"
ATOM = "{http://www.w3.org/2005/Atom}"
OS = "{http://a9.com/-/spec/opensearch/1.1/}"
ARXIV = "{http://arxiv.org/schemas/atom}"
ID = re.compile(r"((?:[0-9]{4}\.[0-9]{4,5}|[a-z][a-z.-]+/[0-9]{7}))v([1-9][0-9]*)", re.I)
BASE_ID = re.compile(r"^(?:[0-9]{4}\.[0-9]{4,5}|[a-z][a-z.-]+/[0-9]{7})$", re.I)
FIN_CATS = ("CP", "EC", "GN", "MF", "PM", "PR", "RM", "ST", "TR")
CROSS_CATS = ("cond-mat.stat-mech", "nlin.AO", "physics.soc-ph", "cs.IT", "cs.NE", "q-bio.PE")
BRIDGES = ("financial market", "financial markets", "stock market", "stock markets",
           "cryptocurrency", "cryptocurrencies", "bitcoin", "market microstructure",
           "order book", "order flow", "trading costs", "portfolio selection")
QUERIES = {
    "quant_finance": " OR ".join("cat:q-fin." + k for k in FIN_CATS),
    "cross_discipline": "(" + " OR ".join("cat:" + k for k in CROSS_CATS) + ") AND ("
    + " OR ".join(f'{field}:"{term}"' for term in BRIDGES for field in ("ti", "abs")) + ")",
}
FINANCE = re.compile(r"\b(?:cryptocurrenc(?:y|ies)|bitcoin|ethereum|hyperliquid|binance|crypto|"
                     r"financial markets?|stock markets?|equity markets?|markets? microstructure|"
                     r"(?:financial|investment|equity|factor|optimal|asset|stocks?) portfolios?|"
                     r"portfolio (?:selection|optimization|management|weights?|risk)|"
                     r"order[- ]books?|order[- ]flow|market making|trading costs?|transaction costs?|"
                     r"asset returns?|financial time series|realized vari(?:ance|ances)|"
                     r"volatility forecast(?:s|ing)?|downside risk|bid[- ]ask spreads?)\b", re.I)
TOPICS = {
    "波动率": r"\b(?:volatility|realized variance|volatility clustering|heteroskedasticity|roughness|regime switch(?:ing)?)\b",
    "流动性与执行": r"\b(?:liquidity|illiquidity|order[- ]books?|order[- ]flow|market microstructure|"
                     r"market making|market impact|price impact|bid[- ]ask|optimal execution|slippage|adverse selection)\b",
    "交易成本与因子": r"\b(?:transaction costs?|trading costs?|turnover|factor portfolios?|factor model|"
                       r"momentum|mean reversion|signal decay|implementable returns?)\b",
    "组合与风险": r"\b(?:tail risk|drawdown|portfolio (?:optimization|selection|construction|risk)|"
                   r"position sizing|value.at.risk|expected shortfall|downside risk)\b",
}
COMPILED = {tag: re.compile(pattern, re.I) for tag, pattern in TOPICS.items()}
ARCHIVE_LINK = re.compile(r"\]\(https://arxiv\.org/abs/([^\s)]+)\)")
MAX_BYTES = 8 * 1024 * 1024
PAGE_SIZE = 100
MAX_PAGES = 8
MAX_DAYS = 14
OVERLAP_DAYS = 7
PUBLISH_LAG_DAYS = 2


class CoverageError(RuntimeError):
    pass


def day(text: str) -> dt.date:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValueError("日期格式应为 YYYY-MM-DD")
    return dt.date.fromisoformat(text)


def date_of(value: str) -> dt.date:
    t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.utcoffset() is None:
        raise ValueError("arXiv 时间缺少时区")
    return t.astimezone(UTC).date()


def clean(text: str) -> str:
    return " ".join(text.split())


def classify(paper: dict) -> list[str]:
    # Match full words/phrases over both fields, not a raw substring count.
    combined = paper["title"] + " " + paper["abstract"]
    if not FINANCE.search(combined):
        return []
    return [tag for tag, pat in COMPILED.items() if pat.search(combined)]


def parse_feed(data: bytes, offset: int, size: int, start: dt.date, end: dt.date):
    try:
        root = ET.fromstring(data)
        if root.tag != ATOM + "feed":
            raise CoverageError("非 arXiv Atom feed")
        total = int(root.findtext(OS + "totalResults", ""))
        actual = int(root.findtext(OS + "startIndex", ""))
        if total < 0 or actual != offset or offset > total:
            raise CoverageError("分页偏移或结果数异常")
        papers = []
        for item in root.findall(ATOM + "entry"):
            raw_id = item.findtext(ATOM + "id", "").strip()
            u = urllib.parse.urlsplit(raw_id)
            match = ID.fullmatch(u.path.removeprefix("/abs/"))
            if u.scheme not in ("http", "https") or u.hostname not in ("arxiv.org", "www.arxiv.org") or not u.path.startswith("/abs/") or not match:
                raise CoverageError(f"arXiv ID 无效或 API 返回错误：{raw_id[:150]}")
            title = clean(item.findtext(ATOM + "title", ""))
            abstract = clean(item.findtext(ATOM + "summary", ""))
            published = item.findtext(ATOM + "published", "")
            updated = item.findtext(ATOM + "updated", "")
            pub_day, up_day = date_of(published), date_of(updated)
            if not title or not abstract or not (start <= pub_day <= end) or up_day < pub_day:
                raise CoverageError(f"条目字段缺失或越出检索窗：{raw_id}")
            key, rev = match.groups()
            arts = sorted({x.attrib["term"] for x in item.findall(ATOM + "category") if x.get("term")})
            if not arts:
                raise CoverageError(f"条目缺少 arXiv 分类：{raw_id}")
            papers.append({"id": key, "version": int(rev), "title": title, "abstract": abstract,
                           "published": published, "updated": updated, "categories": arts,
                           "authors": [clean(x.findtext(ATOM + "name", "")) for x in item.findall(ATOM + "author")],
                           "doi": clean(item.findtext(ARXIV + "doi", "")),
                           "url": f"https://arxiv.org/abs/{key}v{rev}"})
        if len(papers) != min(size, total - offset):
            raise CoverageError(f"分页条数不符：收到 {len(papers)}，宣称总计 {total}，offset={offset}")
        return total, papers
    except (ET.ParseError, ValueError) as exc:
        raise CoverageError("arXiv 返回无法验证的 XML 或字段") from exc


class Client:
    def __init__(self, opener=urllib.request.urlopen, sleep=time.sleep, monotonic=time.monotonic):
        self.open, self.sleep, self.now = opener, sleep, monotonic
        self.last = float("-inf")

    def __call__(self, query: str, offset: int, size: int) -> bytes:
        url = API + "?" + urllib.parse.urlencode({"search_query": query, "start": offset,
                "max_results": size, "sortBy": "submittedDate", "sortOrder": "ascending"})
        req = urllib.request.Request(url, headers={"User-Agent": "NOFX-Paper-Radar/2.0 (+https://github.com/vip3001003/nofx-papers)",
                                                "Accept": "application/atom+xml"})
        for attempt in range(3):
            self.sleep(max(0, 3.2 - (self.now() - self.last)))
            self.last = self.now()
            delay = 6 * 2**attempt
            try:
                with self.open(req, timeout=25) as response:
                    contents = response.read(MAX_BYTES + 1)
                    if len(contents) > MAX_BYTES:
                        raise CoverageError("arXiv 响应超出大小上限")
                    return contents
            except urllib.error.HTTPError as exc:
                if exc.code not in (408, 429, 500, 502, 503, 504):
                    raise CoverageError(f"arXiv HTTP {exc.code}") from exc
                # Respect long Retry-After by deferring, not retrying earlier.
                from email.utils import parsedate_to_datetime
                retry = exc.headers.get("Retry-After", "") if exc.headers else ""
                if retry:
                    try:
                        seconds = int(retry) if retry.isdigit() else (
                            parsedate_to_datetime(retry) - dt.datetime.now(UTC)).total_seconds()
                        delay = max(delay, seconds)
                    except (ValueError, TypeError, OverflowError):
                        raise CoverageError(f"arXiv HTTP {exc.code} 提供了无法解读的 Retry-After") from exc
                if attempt == 2 or delay > 120:
                    raise CoverageError(f"arXiv HTTP {exc.code}；本批停止，留待补跑") from exc
            except (OSError, TimeoutError) as exc:
                if attempt == 2:
                    raise CoverageError("arXiv 网络请求三次未完成") from exc
            self.sleep(delay)
        raise AssertionError("unreachable")


def feed_window(client, query, start, end, metrics, size=PAGE_SIZE, max_pages=MAX_PAGES):
    term = f"({query}) AND submittedDate:[{start:%Y%m%d}0000 TO {end:%Y%m%d}2359]"
    papers = {}
    total = None
    for i in range(max_pages):
        offset = i * size
        metrics["pages"] += 1
        n, found = parse_feed(client(term, offset, size), offset, size, start, end)
        if i == 0 and n > size * max_pages:
            if start == end:
                raise CoverageError("单日超过安全分页上限，未推进进度")
            mid = start + (end - start) // 2
            left = feed_window(client, query, start, mid, metrics, size, max_pages)
            right = feed_window(client, query, mid + dt.timedelta(days=1), end, metrics, size, max_pages)
            if set(left) & set(right):
                raise CoverageError("不相交时间窗出现相同 ID")
            return left | right
        if total is None:
            total = n
        elif total != n:
            raise CoverageError("分页期间索引总数变化，未推进进度")
        for p in found:
            if p["id"] in papers:
                raise CoverageError("分页遇到重复 ID，覆盖不完整，未推进进度")
            papers[p["id"]] = p
        if len(papers) == total:
            return papers
    raise CoverageError("分页未完整读完")


def atomic(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(value)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def read_state(path: Path) -> dict:
    if not path.exists():
        return {"schema": 1, "through": None, "papers": {}}
    s = json.loads(path.read_text(encoding="utf-8"))
    if s.get("schema") != 1 or not isinstance(s.get("papers"), dict):
        raise CoverageError("状态格式不兼容，禁止覆盖")
    if s["through"] is not None:
        day(s["through"])
    return s


def selection(before, records, legacy):
    after = copy.deepcopy(before)
    observed = added = newer = selected = already_legacy = 0
    for k, p in sorted(records.items()):
        tags = classify(p)
        existing = after["papers"].get(k)
        observed += 1
        if tags:
            selected += 1
        if not tags and existing is None:
            continue
        if existing is None:
            existing = after["papers"][k] = {"versions": {}, "latest": p["version"]}
            added += 1
            already_legacy += k in legacy
        v = str(p["version"])
        if v in existing["versions"]:
            old = existing["versions"][v]
            # arXiv metadata (e.g. DOI and categories) can change without a
            # paper revision. Keep the first observed record and its provenance.
            if old["title"] != p["title"] or old["abstract"] != p["abstract"]:
                raise CoverageError(f"同一 arXiv 版本正文元数据冲突：{p['url']}")
            continue
        if existing["versions"] and p["version"] > existing["latest"]:
            newer += 1
        existing["versions"][v] = {**p, "topics": tags, "translation_status": "pending"}
        existing["latest"] = max(existing["latest"], p["version"])
    return after, {"unique": observed, "matched": selected, "new_to_queue": added,
                   "also_in_legacy": already_legacy, "new_versions": newer}


def md(value: str) -> str:
    return html.escape(value, quote=False).replace("|", "&#124;").replace("[", "&#91;").replace("]", "&#93;").replace("`", "&#96;")


def read_guides(path: Path) -> dict:
    if not path.exists():
        return {}
    guides = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(guides, dict):
        raise CoverageError("中文导读应为按 arXiv 版本号索引的 JSON 对象")
    for k, v in guides.items():
        if not ID.fullmatch(k) or not isinstance(v, str) or not re.search(r"[\u3400-\u9fff]", v):
            raise CoverageError(f"中文导读版本或内容无效：{k}")
    return guides


def queue(state: dict, guides=None) -> str:
    guides = guides or {}
    rows = [el["versions"][str(el["latest"])] for el in state["papers"].values()]
    rows.sort(key=lambda x: (x["published"], x["id"]), reverse=True)
    text = ["# 论文候选队列（待精读）", "",
            f"当前增量检查点（UTC）：{state['through'] or '未建立'}。候选不是策略结论。旧库原样保留。", "",
            "下表最多显示最近 200 篇当前版本符合规则的候选；完整记录和历次版本见 state.json。", "",
            "| 首次提交 | 主题 | 版本化原文 | 中文导读 |", "|---|---|---|---|"]
    for p in [r for r in rows if r["topics"]][:200]:
        guide = guides.get(f"{p['id']}v{p['version']}")
        zh = md(clean(guide)) if guide else "待译，原文可读"
        text.append(f"| {p['published'][:10]} | {'、'.join(p['topics'])} | [{md(p['title'])}]({p['url']}) | {zh} |")
    return "\n".join(text) + "\n"


def run(client, root, today, first=None, last=None, apply=False):
    state_path = root / "radar" / "state.json"
    state = read_state(state_path)
    guides = read_guides(root / "radar" / "guides_zh.json")
    cutoff = today - dt.timedelta(days=PUBLISH_LAG_DAYS)
    through = day(state["through"]) if state["through"] else None
    if through and through > cutoff:
        raise CoverageError("检查点越过当前安全日期，禁止覆盖")
    if (first is None) != (last is None):
        raise ValueError("补查必须同时指定 --from 与 --to")
    explicit = first is not None
    if explicit:
        if not first <= last <= cutoff or (last-first).days >= MAX_DAYS:
            raise ValueError("补查窗口最多 14 天，不能超过 UTC 今天减 2 天")
        lo, hi = first, last
    else:
        if through is None:
            lo, hi = cutoff - dt.timedelta(days=MAX_DAYS-1), cutoff
        else:
            lo = through - dt.timedelta(days=OVERLAP_DAYS - 1)
            hi = min(cutoff, lo + dt.timedelta(days=MAX_DAYS - 1))
    report = {"from": str(lo), "to": str(hi), "explicit_backfill": explicit,
              "checkpoint_before": state["through"], "checkpoint_after": state["through"],
              "sources": {}, "storage": "not_written"}
    legacy_path = root / "PAPERS.md"
    legacy = set(ARCHIVE_LINK.findall(legacy_path.read_text(encoding="utf-8"))) if legacy_path.exists() else set()
    records = {}
    for name, query in QUERIES.items():
        stats = report["sources"][name] = {"pages": 0}
        try:
            found = feed_window(client, query, lo, hi, stats)
            for k, p in found.items():
                old = records.get(k)
                if old and old["version"] == p["version"] and old != p:
                    raise CoverageError(f"两个来源返回相同版本不同记录：{p['url']}")
                if not old or old["version"] < p["version"]:
                    records[k] = p
            stats.update(status="ok", unique=len(found))
        except (CoverageError, OSError) as exc:
            stats.update(status="failed", error=str(exc))
    if any(s["status"] != "ok" for s in report["sources"].values()):
        report["status"] = "query_failed"
        return report
    try:
        after, counts = selection(state, records, legacy)
    except CoverageError as exc:
        report.update(status="record_conflict", error=str(exc))
        return report
    if not explicit:
        after["through"] = str(hi)
    report.update(counts, status="ok", proposed_checkpoint=after["through"],
                  backlog_days=(cutoff-hi).days if not explicit else None)
    report["matched_with_chinese_guide"] = sum(bool(classify(p)) and f"{p['id']}v{p['version']}" in guides for p in records.values())
    if apply:
        # Render the view first. A later successful run can always reconstruct
        # it from canonical state. GitHub only commits after both writes succeed.
        atomic(root / "radar" / "READING_QUEUE.md", queue(after, guides))
        atomic(state_path, json_text(after))
        report.update(checkpoint_after=after["through"], storage="local_write_ok")
    return report


def main(argv=None, client=None, *, today=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=Path(__file__).resolve().parent)
    p.add_argument("--from", dest="first", type=day)
    p.add_argument("--to", dest="last", type=day)
    p.add_argument("--apply", action="store_true", help="写本地 radar/；默认只预览")
    opt = p.parse_args(argv)
    try:
        report = run(client if client is not None else Client(), opt.root,
                     today if today is not None else dt.datetime.now(UTC).date(),
                     opt.first, opt.last, opt.apply)
    except (ValueError, KeyError, TypeError, UnicodeError, OSError, CoverageError) as exc:
        report = {"status": "error", "error": str(exc), "storage": "not_confirmed"}
    text = json_text(report)
    sys.stdout.write(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### 论文雷达抓取回执\n\n````json\n" + text.replace("```", "'''") + "````\n")
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
