#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
楽天アフィリエイトの「期間別成果」(日次CSV)と Threads の閲覧数を突き合わせ、
「閲覧 → クリック → 購入」のどこで止まっているかと、成果を出すのに必要な規模を data/funnel_report.md に書く。

入力:
  data/rakuten_reports/*.csv のうち日次形式のもの(ヘッダーに 発生日/date と クリック数/clicks を含む)
    例: 「期間別成果: 2026.11」の下に  発生日,成果報酬,クリック数,売上件数,売上金額  が並ぶCSV
  data/post_log.jsonl / data/threads_metrics.json (schedule_to_buffer.py / analyze_threads.py が作る)

注意:
  - 楽天のレポートは投稿単位では見られない。クリックは日次の合計で、過去の投稿にも遅れて入るため、
    週ごとの傾向としてだけ読む(投稿1件の優劣は、このレポートからは判定できない)。
  - 「購入率」「必要クリック数」の試算は仮定を置いている。レポート内に仮定であることを明記している。

使い方:
  python scripts/funnel_report.py [CSVのパス ...]   # 省略時は data/rakuten_reports/ の日次形式CSVを全て読む
環境変数(任意): TARGET_YEN 月の目標報酬額(円)。既定 1000 / ASSUMED_REWARD_PER_ORDER 1件あたり報酬の仮定(円)。既定 100
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
REPORT_DIR = DATA_DIR / "rakuten_reports"
POST_LOG = DATA_DIR / "post_log.jsonl"
METRICS_FILE = DATA_DIR / "threads_metrics.json"
OUT_FILE = DATA_DIR / "funnel_report.md"
JST = timezone(timedelta(hours=9))
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 列名(英語行 / 日本語行のどちらでも判定する)
COLUMN_HINTS = {
    "date": ("date", "発生日"),
    "reward": ("rewards", "成果報酬", "報酬"),
    "clicks": ("clicks", "クリック"),
    "sales": ("sales", "売上件数", "件数"),
    "amount": ("amount", "売上金額", "金額"),
}


def read_text(path: Path) -> str:
    for encoding in ("utf-8-sig", "cp932"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"{path.name}: 文字コードを判定できません(UTF-8 / Shift_JIS 以外)")


def _find_header(rows: list[list[str]]) -> tuple[int, dict[str, int]] | None:
    for i, row in enumerate(rows):
        cells = [c.strip().lstrip("\ufeff") for c in row]
        lowered = [c.lower() for c in cells]
        if not (("date" in lowered) or ("発生日" in cells)):
            continue
        cols: dict[str, int] = {}
        for key, hints in COLUMN_HINTS.items():
            for hint in hints:
                idx = next((j for j, c in enumerate(lowered) if hint in c or hint in cells[j]), None)
                if idx is not None:
                    cols[key] = idx
                    break
        if "date" in cols and "clicks" in cols:
            return i, cols
    return None


def is_daily_report(path: Path) -> bool:
    """日次形式(発生日 × クリック数)のCSVか。ショップ別レポートと見分けるために使う。"""
    try:
        rows = list(csv.reader(io.StringIO(read_text(path))))
    except (OSError, ValueError, csv.Error):
        return False
    return _find_header(rows) is not None


def _num(raw: str) -> float:
    cleaned = re.sub(r"[^\d.\-]", "", raw or "")
    try:
        return float(cleaned) if cleaned not in ("", "-", ".") else 0.0
    except ValueError:
        return 0.0


def load_daily(paths: list[Path]) -> dict[date, dict[str, float]]:
    """{日付: {clicks, sales, reward, amount}}。同じ日が複数のファイルにあれば、後のファイルを採用する(再実行しても二重計上しない)。"""
    daily: dict[date, dict[str, float]] = {}
    for path in paths:
        rows = list(csv.reader(io.StringIO(read_text(path))))
        found = _find_header(rows)
        if not found:
            raise ValueError(f"{path.name}: 日次形式のヘッダー(発生日/date, クリック数/clicks)が見つかりません")
        start, cols = found
        for row in rows[start + 1:]:
            if not row or not DATE_RE.match(row[cols["date"]].strip()):
                continue
            day = date.fromisoformat(row[cols["date"]].strip())
            get = lambda key: _num(row[cols[key]]) if key in cols and cols[key] < len(row) else 0.0  # noqa: E731
            daily[day] = {"clicks": get("clicks"), "sales": get("sales"), "reward": get("reward"), "amount": get("amount")}
    return daily


def load_posts() -> list[dict[str, Any]]:
    """投稿ログ + Threadsの実績。閲覧数が取れている投稿だけ返す。"""
    try:
        metrics = json.loads(METRICS_FILE.read_text(encoding="utf-8"))
        lines = POST_LOG.read_text(encoding="utf-8").splitlines()
    except (OSError, json.JSONDecodeError):
        return []
    posts: list[dict[str, Any]] = []
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        rec = metrics.get(entry.get("buffer_post_id"))
        if not isinstance(rec, dict) or not isinstance(rec.get("views"), (int, float)):
            continue
        when = rec.get("posted_at") or entry.get("due_at")
        try:
            day = datetime.fromisoformat(when).astimezone(JST).date()
        except (TypeError, ValueError):
            continue
        has_link = entry.get("kind") == "product" or bool(entry.get("reply_text"))
        posts.append({
            "day": day, "views": int(rec["views"]), "kind": entry.get("kind"), "has_link": has_link,
            "link_in_main": bool(entry.get("link_in_main")),
            "style": "ps" if str(entry.get("template_key", "")).startswith("ps:") else "q",
        })
    return posts


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def upper95(n: int) -> float:
    """n件中0件のとき、真の購入率の95%信頼上限。 1 - 0.05^(1/n)"""
    return 1 - 0.05 ** (1 / n) if n > 0 else 1.0


def build_report(daily: dict[date, dict[str, float]], posts: list[dict[str, Any]]) -> str:
    target = float(os.environ.get("TARGET_YEN", "1000") or 1000)
    reward_assumed = float(os.environ.get("ASSUMED_REWARD_PER_ORDER", "100") or 100)
    first, last = min(daily), max(daily)
    span = [first + timedelta(days=i) for i in range((last - first).days + 1)]  # 行の無い日はクリック0として扱う
    clicks = sum(daily.get(d, {}).get("clicks", 0) for d in span)
    sales = sum(daily.get(d, {}).get("sales", 0) for d in span)
    reward = sum(daily.get(d, {}).get("reward", 0) for d in span)
    days = len(span)

    out = ["# 売上までの流れ(閲覧 → クリック → 購入)", "",
           f"対象: {first} 〜 {last}({days}日) / 楽天アフィリエイトの日次レポート + Threadsの閲覧数", "",
           "## 全体", "",
           f"- クリック {clicks:,.0f}件(1日あたり {clicks / days:.1f}件) / 売上件数 {sales:,.0f}件 / 成果報酬 {reward:,.0f}円"]
    if sales == 0 and clicks >= 30:
        out.append(f"- 成果0件。クリック{clicks:,.0f}件で1件も買われていないので、購入率は**約{upper95(int(clicks)) * 100:.1f}%以下**"
                   "(95%信頼の上限)。偶然では説明しにくく、商品・価格・導線のどこかに課題がある可能性が高い")
    elif clicks > 0:
        out.append(f"- クリックあたりの購入率: {sales / clicks * 100:.2f}%")
    link_posts = [p for p in posts if p["has_link"] and first <= p["day"] <= last]
    link_views = sum(p["views"] for p in link_posts)
    if link_views:
        out.append(f"- リンク付き投稿の閲覧 {link_views:,}回に対してクリック {clicks:,.0f}件(閲覧1,000回あたり {clicks / link_views * 1000:.1f}件)")
    out.append("")

    # ---- 週別 ----
    weeks: dict[date, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for d in span:
        w = weeks[week_start(d)]
        w["days"] += 1
        for k in ("clicks", "sales", "reward"):
            w[k] += daily.get(d, {}).get(k, 0)
    for p in posts:
        if not (first <= p["day"] <= last):
            continue
        w = weeks[week_start(p["day"])]
        if p["kind"] == "product":
            w["prod_n"] += 1
            w["prod_v"] += p["views"]
            if p["link_in_main"]:
                w["lim_n"] += 1
        elif p["has_link"]:
            w["offer_n"] += 1
            w["offer_v"] += p["views"]
        else:
            w["only_n"] += 1
            w["only_v"] += p["views"]
    out += ["## 週別", "",
            "| 週(月曜) | クリック | 1日あたり | 商品投稿 件/閲覧 | 質問+商品リプ 件/閲覧 | 質問のみ 件/閲覧 | 閲覧1,000回あたりのクリック | 売上件数 |",
            "|---|---:|---:|---|---|---|---:|---:|"]
    for ws in sorted(weeks):
        w = weeks[ws]
        lv = w["prod_v"] + w["offer_v"]
        per_k = f"{w['clicks'] / lv * 1000:.1f}" if lv else "-"
        label = f"{ws:%m/%d}" + ("(一部)" if w["days"] < 7 else "")
        out.append(f"| {label} | {w['clicks']:.0f} | {w['clicks'] / w['days']:.1f} | {w['prod_n']:.0f} / {w['prod_v']:.0f} | "
                   f"{w['offer_n']:.0f} / {w['offer_v']:.0f} | {w['only_n']:.0f} / {w['only_v']:.0f} | {per_k} | {w['sales']:.0f} |")
    out += ["", "- クリックは日次の合計で、前の週の投稿にも遅れて入ります。週ごとの傾向として見てください。",
            "- 「商品投稿の閲覧」が減った週は、クリックも減っているかを確認します(閲覧 → クリックの関係)。", ""]

    # ---- 試算 ----
    out += ["## 試算(仮定を置いた目安です)", "",
            f"1件あたりの報酬を{reward_assumed:,.0f}円と仮定(例: 約4,000円の商品 × 料率2〜4%。上限は1商品1,000円)。"
            "実際に成果が出たら、レポートの実績値に置き換えてください。", "",
            "| 購入率の仮定 | 今のクリック数での月間購入件数 | 月間報酬 | 月"f"{target:,.0f}円に必要な月間クリック数 |",
            "|---:|---:|---:|---:|"]
    monthly_clicks = clicks / days * 30
    for cvr in (0.005, 0.01, 0.02):
        orders = monthly_clicks * cvr
        need = target / (reward_assumed * cvr)
        out.append(f"| {cvr * 100:.1f}% | {orders:.1f}件 | {orders * reward_assumed:,.0f}円 | {need:,.0f}回 |")
    out += ["", "読み方: 必要クリック数が今の月間クリック数の何倍かが、「規模を増やす必要がある倍率」です。", ""]

    # ---- 日別 ----
    out += ["## 日別", "", "| 日付 | クリック | 売上件数 | 商品投稿 閲覧 | 質問+商品リプ 閲覧 |", "|---|---:|---:|---:|---:|"]
    by_day: dict[date, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for p in posts:
        if p["kind"] == "product":
            by_day[p["day"]]["prod"] += p["views"]
        elif p["has_link"]:
            by_day[p["day"]]["offer"] += p["views"]
    for d in span:
        row = daily.get(d, {})
        out.append(f"| {d:%m/%d} | {row.get('clicks', 0):.0f} | {row.get('sales', 0):.0f} | "
                   f"{by_day[d]['prod'] if d in by_day else 0} | {by_day[d]['offer'] if d in by_day else 0} |")
    out.append("")
    return "\n".join(out)


def main(argv: list[str]) -> int:
    candidates = [Path(a) for a in argv] or sorted(REPORT_DIR.glob("*.csv"))
    paths = [p for p in candidates if is_daily_report(p)]
    if not paths:
        print("日次形式(発生日 × クリック数)のCSVがありません。楽天アフィリエイトの「期間別成果」のCSVを data/rakuten_reports/ に置いてください。")
        return 0
    try:
        daily = load_daily(paths)
    except (ValueError, OSError, csv.Error) as exc:
        print(f"[エラー] {exc}", file=sys.stderr)
        return 1
    if not daily:
        print("日次データの行がありません。", file=sys.stderr)
        return 1
    OUT_FILE.write_text(build_report(daily, load_posts()), encoding="utf-8")
    print(f"{OUT_FILE.name} を更新しました({len(daily)}日分 / {', '.join(p.name for p in paths)})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
