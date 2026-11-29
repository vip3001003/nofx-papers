import contextlib
import datetime as dt
import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.error import HTTPError

import radar

D = dt.date(2026, 11, 29)
P = "2026-11-24T12:34:56Z"


def paper(id="2611.07287", v=1, title="Neural Realized Measures: Forecast-Supervised Intraday Aggregation for Volatility Forecasting",
          abstract="Five-minute data for six cryptocurrencies are used to predict realized variance."):
    return {"id": id, "version": v, "title": title, "abstract": abstract,
            "published": P, "updated": P, "categories": ["q-fin.ST"], "authors": ["A"],
            "doi": "", "url": f"https://arxiv.org/abs/{id}v{v}"}


def feed(total, offset, rows):
    x = ET.Element(radar.ATOM + "feed")
    ET.SubElement(x, radar.OS + "totalResults").text = str(total)
    ET.SubElement(x, radar.OS + "startIndex").text = str(offset)
    for p in rows:
        e = ET.SubElement(x, radar.ATOM + "entry")
        for field, k in [("id", "url"), ("title", "title"), ("summary", "abstract"),
                         ("published", "published"), ("updated", "updated")]:
            ET.SubElement(e, radar.ATOM + field).text = p[k]
        for cat in p["categories"]:
            ET.SubElement(e, radar.ATOM + "category", {"term": cat})
    return ET.tostring(x)


def empty(*_):
    return feed(0, 0, [])


class RadarTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "radar" / "state.json"

    def test_selection_cases(self):
        self.assertIn("波动率", radar.classify(paper()))
        self.assertIn("交易成本与因子", radar.classify(paper("2611.09834", title="The Logic of Factor Portfolios: Boolean Rules, Interactions, and Trading Costs", abstract="Compare thresholds and turnover.")))
        self.assertIn("流动性与执行", radar.classify(paper("2611.10574", title="Is price-impact decay statistically identifiable by propagator estimation?", abstract="Long memory of market-order flow and the fine balance of the price impact kernel.")))
        self.assertEqual([], radar.classify(paper("2611.02541", title="Topological origin of the Gutenberg-Richter law", abstract="Fault networks and seismic critical transition, regime, risk, and pressure.")))

    def test_multiple_pages(self):
        records = [paper(id=f"2611.{i:05}") for i in range(1, 9)]
        calls = []
        def fake(q, offset, size):
            calls.append(offset)
            return feed(8, offset, records[offset:offset+size])
        s = {"pages": 0}
        r = radar.feed_window(fake, "cat:q-fin.ST", D-dt.timedelta(days=6), D, s, 3, 4)
        self.assertEqual((len(r), calls, s["pages"]), (8, [0, 3, 6], 3))

    def test_dense_date_range_splits(self):
        records = [paper(f"2611.{i:05}") for i in range(1, 5)]
        for p in records[2:]:
            p["published"] = p["updated"] = "2026-11-25T01:00:00Z"
        def fake(q, offset, size):
            if "202611240000 TO 202611252359" in q: items = records
            elif "202611240000 TO 202611242359" in q: items = records[:2]
            else: items = records[2:]
            return feed(len(items), offset, items[offset:offset+size])
        s = {"pages": 0}
        found = radar.feed_window(fake, "cat:q-fin.ST", radar.day("2026-11-24"), radar.day("2026-11-25"), s, 2, 1)
        self.assertEqual((len(found), s["pages"]), (4, 3))

    def test_duplicate_and_changed_total_not_certified(self):
        first = [paper(f"2611.{i:05}") for i in range(1, 101)]
        for n, rows in ((101, [first[0]]), (102, [paper("2611.00101"), paper("2611.00102")])):
            def fake(q, offset, size):
                return feed(n, offset, rows) if offset else feed(101, offset, first)
            self.assertEqual(radar.run(fake, self.root, D, apply=True)["status"], "query_failed")
            self.assertFalse(self.path.exists())

    def test_malformed_and_truncated_are_not_empty(self):
        for reply in (b"<html/>", feed(1, 0, []), feed(0, 5, [])):
            self.assertEqual(radar.run(lambda *_: reply, self.root, D)["status"], "query_failed")

    def test_one_failed_feed_nonzero_exit_existing_checkpoint_unchanged(self):
        radar.run(empty, self.root, D, apply=True)
        before = self.path.read_bytes()
        def partial(q, *_):
            if "nlin.AO" in q:
                raise radar.CoverageError("simulated outage")
            return feed(1, 0, [paper()])
        with contextlib.redirect_stdout(io.StringIO()) as result:
            rc = radar.main(["--root", str(self.root), "--apply"], partial, today=D+dt.timedelta(days=1))
        self.assertEqual(rc, 1)
        out = json.loads(result.getvalue())
        self.assertEqual([r["status"] for r in out["sources"].values()], ["failed", "ok"])
        self.assertEqual(before, self.path.read_bytes())

    def test_empty_success_preview_and_apply(self):
        r = radar.run(empty, self.root, D)
        self.assertEqual((r["status"], r["unique"], r["storage"]), ("ok", 0, "not_written"))
        self.assertFalse(self.path.exists())
        r = radar.run(empty, self.root, D, apply=True)
        self.assertEqual(r["checkpoint_after"], "2026-11-27")

    def test_backfill_and_long_gap(self):
        radar.run(empty, self.root, D, apply=True)
        radar.run(empty, self.root, D+dt.timedelta(days=40), radar.day("2026-11-16"), radar.day("2026-11-24"), apply=True)
        self.assertEqual(radar.read_state(self.path)["through"], "2026-11-27")
        r = radar.run(empty, self.root, D+dt.timedelta(days=40), apply=True)
        self.assertEqual(r["from"], "2026-11-21")
        self.assertEqual(r["checkpoint_after"], "2026-12-04")
        self.assertTrue(r["backlog_days"] > 0)

    def test_idempotency_version_and_legacy(self):
        f = lambda *_: feed(1, 0, [paper()])
        old = self.root / "PAPERS.md"
        old.write_text("[link](https://arxiv.org/abs/2611.07287)", encoding="utf-8")
        self.assertEqual(radar.run(f, self.root, D, apply=True)["also_in_legacy"], 1)
        a = self.path.read_bytes()
        self.assertEqual(radar.run(f, self.root, D, apply=True)["new_to_queue"], 0)
        self.assertEqual(a, self.path.read_bytes())
        v2 = paper(v=2, title="Revised research on volatility forecasting")
        r = radar.run(lambda *_: feed(1, 0, [v2]), self.root, D, apply=True)
        self.assertEqual(r["new_versions"], 1)
        versions = radar.read_state(self.path)["papers"]["2611.07287"]["versions"]
        self.assertEqual(set(versions), {"1", "2"})
        self.assertTrue(all(x["translation_status"] == "pending" for x in versions.values()))
        self.assertIn("待译", (self.root/"radar"/"READING_QUEUE.md").read_text())
        self.assertEqual(old.read_text(), "[link](https://arxiv.org/abs/2611.07287)")

    def test_same_version_conflict(self):
        radar.run(lambda *_: feed(1, 0, [paper()]), self.root, D, apply=True)
        before = self.path.read_bytes()
        r = radar.run(lambda *_: feed(1, 0, [paper(title="conflict")]), self.root, D, apply=True)
        self.assertEqual(r["status"], "record_conflict")
        self.assertEqual(before, self.path.read_bytes())

    def test_retry_limits(self):
        waits = []
        def op(req, timeout):
            self.assertTrue(req.full_url.startswith("https://"))
            raise HTTPError(req.full_url, 429, "wait", {"Retry-After": "15"}, None)
        with self.assertRaisesRegex(radar.CoverageError, "429"):
            radar.Client(opener=op, sleep=waits.append, monotonic=lambda: 0)("abc", 0, 100)
        self.assertEqual(waits.count(15), 2)
        self.assertEqual(len(waits), 5)

    def test_chinese_guides_require_matching_revision(self):
        path = self.root / "radar" / "guides_zh.json"
        path.parent.mkdir()
        path.write_text('{"2611.07287v1":"中文导读"}', encoding="utf-8")
        r = radar.run(lambda *_: feed(1, 0, [paper()]), self.root, D, apply=True)
        q = path.with_name("READING_QUEUE.md")
        self.assertEqual(r["matched_with_chinese_guide"], 1)
        self.assertIn("中文导读", q.read_text().splitlines()[-1])
        r = radar.run(lambda *_: feed(1, 0, [paper(v=2)]), self.root, D, apply=True)
        self.assertEqual(r["matched_with_chinese_guide"], 0)
        self.assertIn("待译", q.read_text().splitlines()[-1])

    def test_md_cells_escape(self):
        s = radar.md("a](/some-link) | <img> `x")
        for c in "|[]<`":
            self.assertNotIn(c, s)


if __name__ == "__main__":
    unittest.main()
