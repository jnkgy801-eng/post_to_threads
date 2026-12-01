# -*- coding: utf-8 -*-
"""購入導線型の投稿文の回帰テスト(外部通信なし・標準ライブラリのみ)。

実行: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import random
import re
import sys
import unittest
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import schedule_to_buffer as sb  # noqa: E402

# 効能の断定・最上級・体験の偽装になり得る語(景表法・薬機法対策)。本文・リプライに出てはいけない。
BANNED = re.compile(r"除菌|消臭|改善|予防|治る|効く|最安|最安値|日本一|No\.?1|使ってみた|買ってみた|愛用中|在庫わずか|残りわずか")


def make_item(name: str, price: int = 3980, avg: float | None = 4.5, count: int | None = 1200,
              free: bool = True, catchcopy: str = "") -> sb.Item:
    return sb.Item(code="shop:1", shop_code="shop", name=name, price=price, url="https://example.com/aff",
                   review_avg=avg, review_count=count, postage_free=free, catchcopy=catchcopy)


class UnitPriceTest(unittest.TestCase):
    def test_single_quantity_is_computed(self) -> None:
        up = sb.compute_unit_price("トイレットペーパー シングル 96ロール", 3980, "トイレットペーパー")
        self.assertEqual((round(up[0]), up[1]), (41, "1ロール"))

    def test_weight_is_normalized(self) -> None:
        up = sb.compute_unit_price("洗濯洗剤 詰め替え 1500g", 1500, "洗濯洗剤")
        self.assertEqual((round(up[0]), up[1]), (1000, "1kg"))

    def test_ambiguous_quantity_is_skipped(self) -> None:
        for name in ("トイレットペーパー 12ロール×8パック(96ロール)", "トイレットペーパー 96ロール 2個セット",
                     "洗濯洗剤 本体400g 詰め替え1000g"):
            kw = "洗濯洗剤" if "洗剤" in name else "トイレットペーパー"
            self.assertIsNone(sb.compute_unit_price(name, 3980, kw), name)

    def test_unknown_keyword_or_out_of_range(self) -> None:
        self.assertIsNone(sb.compute_unit_price("電気毛布 130cm", 5000, "電気毛布"))
        self.assertIsNone(sb.compute_unit_price("トイレットペーパー 2ロール", 500, "トイレットペーパー"))


class DealTest(unittest.TestCase):
    def _items(self, target_price: int, peer_price: int = 5000, peers: int = 9) -> list[sb.Item]:
        base = [make_item(f"トイレットペーパー {n}ロール", price=peer_price * n // 96) for n in [96] * peers]
        base = [sb.Item(code=f"s:{i}", **{k: v for k, v in vars(it).items() if k != "code"}) for i, it in enumerate(base)]
        target = sb.Item(code="s:t", **{k: v for k, v in vars(make_item("トイレットペーパー 96ロール", price=target_price)).items()
                                        if k != "code"})
        return sb.annotate_unit_prices(base + [target], "トイレットペーパー")

    def test_cheaper_than_median_is_explained_with_basis(self) -> None:
        target = self._items(3500)[-1]
        self.assertEqual(sb.deal_percent(target), 30)
        text = sb.deal_text(target) or ""
        self.assertIn("中央値", text)
        self.assertIn("30%安い", text)

    def test_no_deal_when_not_cheaper_or_too_few_peers_or_implausible(self) -> None:
        self.assertIsNone(sb.deal_percent(self._items(4800)[-1]))          # 4%差
        self.assertIsNone(sb.deal_percent(self._items(3500, peers=3)[-1]))  # 比較対象が少ない
        self.assertIsNone(sb.deal_percent(self._items(1000)[-1]))          # 80%差=誤読を疑う


class ProofLineTest(unittest.TestCase):
    def test_low_review_count_is_hidden(self) -> None:
        text, _ = sb.build_proof_line(make_item("x", count=40), with_reviews=True, with_price=True)
        self.assertNotIn("★", text)

    def test_reviews_not_repeated_when_solution_uses_them(self) -> None:
        text, _ = sb.build_proof_line(make_item("x"), with_reviews=False, with_price=True)
        self.assertNotIn("★", text)
        self.assertIn("3,980円", text)


class ThreadTest(unittest.TestCase):
    def setUp(self) -> None:
        random.seed(0)

    def test_many_random_posts_are_safe(self) -> None:
        items = [
            ("電気毛布", make_item("電気毛布 敷き 速暖 洗える シングル")),
            ("トイレットペーパー", make_item("トイレットペーパー シングル 96ロール 長持ち")),
            ("洗濯洗剤", make_item("洗濯洗剤 部屋干し 詰め替え 4kg", count=None, avg=None)),
            ("食器用洗剤", make_item("食器用洗剤 手にやさしい", count=30)),
        ]
        for _ in range(100):
            kw, item = random.choice(items)
            t = sb.build_thread(item, kw, "daily", [], None, day=date(2026, 11, 16), keyword=kw, style="problem")
            self.assertLessEqual(len(t.main_text), sb.THREADS_TEXT_MAX)
            self.assertFalse(t.main_text.startswith(sb.PR_LABEL))  # 既定は本文にPRなし
            self.assertEqual(t.closing_type, "ask")  # 既定は質問で締める(リプ欄誘導の本文は閲覧数が極端に低かった)
            self.assertNotIn("リプ欄", t.main_text)
            self.assertIn(sb.PR_LABEL, t.reply_text)
            self.assertIn(item.url, t.reply_text)
            self.assertNotIn(item.url, t.main_text)  # リンクはリプ欄のみ
            self.assertIsNone(BANNED.search(t.main_text), t.main_text)
            self.assertIsNone(BANNED.search(t.reply_text), t.reply_text)
            self.assertNotIn("\n\n\n", t.main_text)

    def test_pr_in_main_can_be_enabled(self) -> None:
        item = make_item("電気毛布 洗える")
        t = sb.build_thread(item, "電気毛布", "seasonal", [], None, keyword="電気毛布", style="problem", pr_in_main=True)
        self.assertTrue(t.main_text.startswith(sb.PR_LABEL))

    def test_ask_ratio_extremes(self) -> None:
        item = make_item("電気毛布 洗える")
        for ratio, expected in ((0.0, "cta"), (1.0, "ask")):
            t = sb.build_thread(item, "電気毛布", "seasonal", [], None, keyword="電気毛布", style="problem", ask_ratio=ratio)
            self.assertEqual(t.closing_type, expected)


class ReportImportTest(unittest.TestCase):
    def test_weights_shrink_and_clamp(self) -> None:
        from collections import Counter
        import import_rakuten_report as imp
        posts = Counter({"A": 10, "B": 10, "C": 1})
        w = imp.build_weights({"A": 1000.0, "B": 0.0, "C": 0.0}, posts)
        self.assertGreater(w["A"], 1.0)
        self.assertLess(w["B"], 1.0)
        self.assertGreaterEqual(min(w.values()), imp.WEIGHT_MIN)
        self.assertLessEqual(max(w.values()), imp.WEIGHT_MAX)
        self.assertEqual(imp.build_weights({}, posts), {})  # 報酬ゼロなら何も作らない

    def test_column_detection(self) -> None:
        import import_rakuten_report as imp
        self.assertEqual(imp.find_column(["日付", "ショップ名", "確定報酬額"], imp.REVENUE_COLUMN_HINTS), "確定報酬額")
        self.assertIsNone(imp.find_column(["日付", "クリック数"], imp.SHOP_COLUMN_HINTS))


class LinkAndPointDayTest(unittest.TestCase):
    def setUp(self) -> None:
        random.seed(1)

    def test_link_in_main_has_pr_and_fits(self) -> None:
        item = make_item("電気毛布 洗える シングル")
        t = sb.build_thread(item, "電気毛布", "seasonal", [], None, keyword="電気毛布", style="problem", link_in_main_ratio=1.0)
        self.assertTrue(t.link_in_main)
        self.assertIsNone(t.reply_text)
        self.assertTrue(t.main_text.startswith(sb.PR_LABEL))  # 本文にリンクを置くなら広告表示は必須
        self.assertTrue(t.main_text.endswith(item.url))
        self.assertLessEqual(len(t.main_text), sb.THREADS_TEXT_MAX)

    def test_link_in_main_never_breaks_url(self) -> None:
        # 長いURLでも、本文に収まるなら本文に、収まらなければリプ欄に。どちらでもURLは完全な形で残る
        for n in range(20):
            random.seed(n)
            item = make_item("電気毛布 洗える 長い商品名" * 3)
            item = sb.Item(**{**vars(item), "url": "https://hb.afl.rakuten.co.jp/" + "a" * 345})
            t = sb.build_thread(item, "電気毛布", "seasonal", [], None, keyword="電気毛布", style="problem", link_in_main_ratio=1.0)
            holder = t.main_text if t.link_in_main else (t.reply_text or "")
            self.assertTrue(holder.endswith(item.url))
            self.assertLessEqual(len(t.main_text), sb.THREADS_TEXT_MAX)

    def test_point_day_is_in_main_once(self) -> None:
        item = make_item("電気毛布 洗える")
        t = sb.build_thread(item, "電気毛布", "seasonal", [], None, day=date(2026, 11, 15), keyword="電気毛布", style="problem",
                            ask_ratio=0.0)
        self.assertIn("5と0のつく日", t.main_text)
        self.assertIn("要エントリー", t.main_text)
        self.assertNotIn("5と0のつく日", t.reply_text or "")
        t2 = sb.build_thread(item, "電気毛布", "seasonal", [], None, day=date(2026, 11, 17), keyword="電気毛布", style="problem",
                             ask_ratio=0.0)
        self.assertNotIn("5と0のつく日", t2.main_text)
        # 質問締め(既定)のときは、本文を広告っぽくしないためリプ欄に入れる
        t3 = sb.build_thread(item, "電気毛布", "seasonal", [], None, day=date(2026, 11, 15), keyword="電気毛布", style="problem")
        self.assertNotIn("5と0のつく日", t3.main_text)
        self.assertIn("5と0のつく日", t3.reply_text or "")


BF = "2026-11-19T20:00..2026-11-25T01:59:楽天ブラックフライデー"


class SaleWindowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.w = sb._parse_sale_windows(BF)
        self.jst = sb.JST

    def test_before_and_during_are_worded_differently(self) -> None:
        before = sb.sale_text_for(datetime(2026, 11, 19, 12, 10, tzinfo=self.jst), self.w)
        during = sb.sale_text_for(datetime(2026, 11, 19, 20, 15, tzinfo=self.jst), self.w)
        self.assertIn("11/19 20:00から", before)
        self.assertNotIn("開催中", before)  # 開始前に「開催中」と書かない
        self.assertIn("開催中", during)
        self.assertIn("対象・条件はリンク先でご確認ください", during)

    def test_outside_window_has_no_text(self) -> None:
        self.assertIsNone(sb.sale_text_for(datetime(2026, 11, 25, 7, 45, tzinfo=self.jst), self.w))  # 終了後
        self.assertIsNone(sb.sale_text_for(datetime(2026, 11, 10, 12, 0, tzinfo=self.jst), self.w))  # 2日前より前

    def test_date_level_events_end_on_previous_day_when_ends_early_morning(self) -> None:
        (start, end, _), = sb._parse_sale_events(BF)
        self.assertEqual((start, end), (date(2026, 11, 19), date(2026, 11, 24)))

    def test_legacy_date_only_format_still_works(self) -> None:
        (start, end, name), = sb._parse_sale_events("2026-12-04..2026-12-11:楽天スーパーSALE")
        self.assertEqual((start, end, name), (date(2026, 12, 4), date(2026, 12, 11), "楽天スーパーSALE"))


class EngageOfferTest(unittest.TestCase):
    def setUp(self) -> None:
        random.seed(1)

    def test_reply_is_pr_labeled_factual_and_keeps_url(self) -> None:
        item = make_item("洗濯洗剤 詰め替え 1000g", price=980)
        for ceiling in (None, 1000):
            reply = sb.build_engage_offer_reply(item, ceiling=ceiling, day=date(2026, 11, 20),
                                                sale_text="楽天ブラックフライデー開催中(〜11/25 01:59)。対象・条件はリンク先でご確認ください")
            self.assertTrue(reply.startswith(sb.PR_LABEL))
            self.assertTrue(reply.endswith(item.url))
            self.assertLessEqual(len(reply), sb.THREADS_TEXT_MAX)
            self.assertIsNone(BANNED.search(reply), reply)
        self.assertIn("1,000円以内", sb.build_engage_offer_reply(item, ceiling=1000, day=None, sale_text=None))

    def test_ceiling_claim_only_when_price_fits(self) -> None:
        item = make_item("x", price=1500)
        reply = sb.build_engage_offer_reply(item, ceiling=1000, day=None, sale_text=None)
        self.assertNotIn("1,000円以内", reply)  # 超過していたら「◯円以内」と言わない

    def test_offer_specs_match_question_ceilings(self) -> None:
        questions = dict(sb.ENGAGEMENT_QUESTIONS)
        for qid, spec in sb.ENGAGE_OFFERS.items():
            self.assertIn(qid, questions)
            self.assertLessEqual(spec.min_price, spec.max_price)
            if spec.ceiling is not None:
                self.assertEqual(spec.max_price, spec.ceiling)  # 質問文の上限=探す価格の上限
                self.assertIn(f"{spec.ceiling:,}円以内", questions[qid])
            for niche in spec.niches:
                self.assertTrue(niche == "seasonal" or niche in sb.NICHE_KEYWORDS, niche)

    def test_sale_questions_format(self) -> None:
        for _id, text in sb.ENGAGE_SALE_QUESTIONS:
            out = text.format(event="楽天ブラックフライデー")
            self.assertNotIn("{", out)
            self.assertLessEqual(len(out), sb.THREADS_TEXT_MAX)
            self.assertIsNone(BANNED.search(out), out)

    def test_defaults_prefer_reach(self) -> None:
        self.assertEqual(sb.DEFAULT_ASK_CLOSING_RATIO, 1.0)
        self.assertEqual({i for i, _ in sb.PS_FRAMES}, {6, 7, 11})


class UrlSafetyTest(unittest.TestCase):
    def test_reply_never_cuts_url(self) -> None:
        url = "https://hb.afl.rakuten.co.jp/" + "b" * 340
        reply = "説明" * 150 + "\n" + url
        fitted = sb._fit_reply(reply, url, sb.THREADS_TEXT_MAX)
        self.assertLessEqual(len(fitted), sb.THREADS_TEXT_MAX)
        self.assertTrue(fitted.endswith(url))


class GenreTest(unittest.TestCase):
    def test_every_default_keyword_has_pain_points(self) -> None:
        from pain_points import PAIN_POINTS
        pairs = [p for n in sb.DEFAULT_NICHES.split(",") if n in sb.NICHE_KEYWORDS for p in sb.NICHE_KEYWORDS[n]]
        for month in sb.SEASONAL_KEYWORDS.values():
            pairs += month
        missing = sorted({q for q, _ in pairs} - set(PAIN_POINTS))
        self.assertEqual(missing, [])


class DiscoveryDefaultsTest(unittest.TestCase):
    """2026-11-30 の見直し(発見型ジャンル・価格帯・送料無料・質問型既定)の回帰テスト。"""

    ENV = {"RAKUTEN_APP_ID": "a", "RAKUTEN_ACCESS_KEY": "b", "RAKUTEN_AFFILIATE_ID": "c", "BUFFER_API_KEY": "d"}

    def _cfg(self, **extra: str) -> sb.Config:
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {**self.ENV, **extra}, clear=True):
            return sb.load_config()

    def test_defaults(self) -> None:
        cfg = self._cfg()
        self.assertEqual(cfg.post_style, "question")
        self.assertEqual(cfg.link_in_main_ratio, 0.0)
        self.assertIn("finds", cfg.niches)
        self.assertNotIn("daily", cfg.niches)  # 消耗品は既定から外した
        self.assertTrue(cfg.require_free_shipping)
        self.assertFalse(cfg.price_override)

    def test_category_price_band_and_override(self) -> None:
        cfg = self._cfg()
        eff = sb.cfg_for_category(cfg, "finds")
        self.assertEqual((eff.min_price, eff.max_price), sb.NICHE_PRICE_BANDS["finds"])
        self.assertEqual(sb.cfg_for_category(cfg, "general"), cfg)  # 帯の無いカテゴリはそのまま
        fixed = self._cfg(MAX_PRICE="9000")
        self.assertTrue(fixed.price_override)
        self.assertEqual(sb.cfg_for_category(fixed, "finds"), fixed)  # 明示指定が優先

    def test_free_shipping_is_required_by_default(self) -> None:
        cfg = self._cfg()
        self.assertTrue(sb._is_eligible(make_item("x", price=1500, free=True), cfg))
        self.assertFalse(sb._is_eligible(make_item("x", price=1500, free=False), cfg))
        loose = self._cfg(REQUIRE_FREE_SHIPPING="false")
        self.assertTrue(sb._is_eligible(make_item("x", price=1500, free=False), loose))

    def test_every_default_category_has_templates_and_topic(self) -> None:
        for niche in sb.DEFAULT_NICHES.split(","):
            if niche != "seasonal":
                self.assertIn(niche, sb.TEMPLATES, niche)
                self.assertIn(niche, sb.CATEGORY_TOPIC, niche)
                self.assertIn(niche, sb.NICHE_PRICE_BANDS, niche)

    def test_finds_questions_are_safe_and_formatted(self) -> None:
        for _id, text in sb.TEMPLATES["finds"]:
            out = text.format(n="ケーブルクリップ")
            self.assertNotIn("{", out)
            self.assertLessEqual(len(out), sb.THREADS_TEXT_MAX)
            self.assertIsNone(BANNED.search(out), out)

    def test_new_engagement_questions_have_offers_and_stay_in_band(self) -> None:
        questions = dict(sb.ENGAGEMENT_QUESTIONS)
        for qid in (22, 23, 24, 25):
            self.assertIn(qid, questions)
            self.assertIn(qid, sb.ENGAGE_OFFERS)
            self.assertIsNone(BANNED.search(questions[qid]), questions[qid])
        for qid, spec in sb.ENGAGE_OFFERS.items():
            self.assertLessEqual(spec.max_price, 5000, qid)  # 質問に添える商品は5,000円以内

    def test_select_item_applies_band_but_not_for_offers(self) -> None:
        from unittest import mock
        cfg = self._cfg()
        cheap, mid = make_item("a", price=2500), make_item("b", price=6000)
        mid = sb.replace(mid, code="shop:2")
        with mock.patch.object(sb, "fetch_items", return_value=[cheap, mid]), mock.patch.object(sb.time, "sleep"):
            picked = sb.select_item([("q", "n", "finds")], set(), cfg)
            self.assertEqual(picked[0].price, 2500)  # finds は3,000円以内だけ
            offer_cfg = sb.replace(cfg, min_price=5000, max_price=8000)
            picked = sb.select_item([("q", "n", "finds")], set(), offer_cfg, use_price_bands=False)
            self.assertEqual(picked[0].price, 6000)  # 質問に添える商品は質問側の価格帯を使う


class FunnelReportTest(unittest.TestCase):
    CSV = ('"期間別成果: 2026.11"\n\n発生日,成果報酬,クリック数,売上件数,売上金額\ndate,rewards,clicks,sales,amount\n'
           '2026-11-01,0,14,0,0\n2026-11-03,0,6,0,0\n2026-11-04,50,10,1,2500\n')

    def test_daily_csv_is_detected_and_parsed(self) -> None:
        import tempfile
        import funnel_report as fr
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "monthly.csv"
            path.write_text("\ufeff" + self.CSV, encoding="utf-8")
            self.assertTrue(fr.is_daily_report(path))
            daily = fr.load_daily([path])
            self.assertEqual(sum(v["clicks"] for v in daily.values()), 30)
            self.assertEqual(daily[date(2026, 11, 4)]["sales"], 1)
            shop = Path(tmp) / "shop.csv"
            shop.write_text("ショップ名,報酬\nA店,100\n", encoding="utf-8")
            self.assertFalse(fr.is_daily_report(shop))  # ショップ別レポートは日次扱いしない

    def test_rule_of_three(self) -> None:
        import funnel_report as fr
        self.assertAlmostEqual(fr.upper95(174), 0.0169, places=3)  # 174件で0件 → 約1.7%以下

    def test_report_renders_with_and_without_sales(self) -> None:
        import funnel_report as fr
        daily = {date(2026, 11, 1): {"clicks": 40, "sales": 0, "reward": 0, "amount": 0},
                 date(2026, 11, 3): {"clicks": 20, "sales": 0, "reward": 0, "amount": 0}}
        text = fr.build_report(daily, [])
        self.assertIn("クリック 60件", text)
        self.assertIn("成果0件", text)
        daily[date(2026, 11, 3)]["sales"] = 2
        self.assertIn("購入率", fr.build_report(daily, []))


if __name__ == "__main__":
    unittest.main()
