#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
楽天市場の商品を選定し、Buffer API 経由で Threads の「予約投稿」として登録する。

- 投稿そのものは Buffer が指定時刻に実行する(本スクリプトは予約を積むだけ)。
- GitHub Actions で1日1回実行し、直近 LOOKAHEAD_HOURS 時間ぶんの「空いている投稿枠」だけを埋める。
  何度実行しても同じ枠に二重予約しない(冪等)。
- 投稿文は AI を使わず、手書きの「質問テンプレート」+ 商品リプライ(リンク)で構成する。
  Threads は返信(会話)を最重視するため、本文は「商品名を含む二択/番号選択の質問」にし、
  リンクは自分の投稿へのリプライ側に置く。トピックタグも自動で付ける。
- 返信を誘うだけの「質問のみ投稿」(商品なし)も1日1回混ぜ、アカウント全体のリーチを底上げする。

必須の環境変数:
  RAKUTEN_APP_ID / RAKUTEN_ACCESS_KEY / RAKUTEN_AFFILIATE_ID
  BUFFER_API_KEY            Buffer > Settings > API で発行したキー

任意の環境変数:
  BUFFER_CHANNEL_ID         Threads チャンネルID(未指定ならThreadsチャンネルを自動検出)
  POST_SLOTS_JST            平日の商品投稿の時刻(JST, カンマ区切り) 既定: 12:10,18:00,20:15
  ENGAGE_SLOTS_JST          平日の質問のみ投稿の時刻(JST)          既定: 07:45,22:15 (none で無効化)
  POST_SLOTS_WEEKEND_JST    土日祝の商品投稿の時刻   既定: 15:30,18:00,20:15
  ENGAGE_SLOTS_WEEKEND_JST  土日祝の質問のみ投稿の時刻 既定: 09:30,22:15 (none で無効化)
                            ※時刻は「通勤7-8時 / 昼12-13時 / 帰宅17:30-18:30 / 夜20-21時(最も利用が多い) / 就寝前22時〜」
                              「休日は9-10時・15-16時、以降は平日と同様」という公開ノウハウに合わせた初期値
  HOLIDAYS_JST              祝日として扱う日(YYYY-MM-DD, カンマ区切り)。土日用の枠を使う  例: 2026-11-23
  SALE_EVENTS               開催期間を自分で指定するセール  例: 2026-12-04..2026-12-11:楽天スーパーSALE
                            (カンマ区切りで複数可。開始2日前〜終了日に、セール向けの質問文とリプライ注記を使う)
  ATTACH_IMAGES             商品画像を本文に添付するか 既定: true(画像付きは滞在時間・反応が伸びやすい)
  MAX_IMAGES                添付する画像の最大枚数(1〜4)  既定: 3
  POST_STYLE                本文の型  problem: 購入者の悩み→商品で解決できそう(既定) / question: 質問型(従来) / mixed: 半々
                            ※問題解決型は AI を使わず、scripts/pain_points.py の辞書+商品名の仕様ワードで組み立てる(無料)
  NICHES                    扱うジャンル(カンマ区切り) 既定: daily,seasonal
                            選択肢: daily storage clean home seasonal beauty gadget food
  PR_IN_MAIN                本文の先頭にも【PR】を付けるか 既定: false(リプ欄のリンク側には常に【PR】を付ける)
  ASK_CLOSING_RATIO         本文の締めを「質問」にする割合(0〜1) 既定: 0(購入優先。全て「リプ欄へ誘導」)
  LINK_IN_MAIN_RATIO        リンクを本文に置く実験の割合(0〜1) 既定: 0(リプ欄方式のみ)。本文に置く投稿は【PR】が先頭に付く
  LOOKAHEAD_HOURS           何時間先まで予約を埋めるか    既定: 48
  SLOT_JITTER_MINUTES       各枠に足すランダム分数        既定: 8
  MAX_SCHEDULED             予約の上限(無料プランは10)    既定: 10
  MIN_PRICE / MAX_PRICE     価格帯フィルタ(円)           既定: 2000 / 12000(報酬額が小さい低単価を避ける)
  RAKUTEN_KEYWORD           手動指定キーワード(最優先)
  RAKUTEN_KEYWORDS          カンマ区切りの候補(未指定なら内蔵の季節+定番プール)
  DRY_RUN                   true なら Buffer に送らず内容だけ表示
  USE_FEEDBACK              false なら分析結果(data/feedback.json)を使わない 既定: true
"""

from __future__ import annotations

import json
import math
import os
import random
import re
import statistics
import sys
import time
import unicodedata
from dataclasses import dataclass, replace
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

from pain_points import has_pain_match, pick_pain_point, render_problem

JST = ZoneInfo("Asia/Tokyo")

BUFFER_API_URL = "https://api.buffer.com"
RAKUTEN_SEARCH_URL = "https://openapi.rakuten.co.jp/ichibams/api/IchibaItem/Search/20260701"
POSTED_FILE = Path(__file__).resolve().parent.parent / "data" / "posted.json"

# Threads の本文上限は500文字。固定コメントなので余裕はあるが念のため。
THREADS_TEXT_MAX = 480
MIN_LEAD_MINUTES = 20  # 予約時刻が近すぎるとBuffer側で弾かれ得るため、これ未満の枠は使わない
MAX_KEYWORD_TRIES = 6  # 1枠あたり、候補が見つかるまで試すキーワード数(送料無料・価格帯の条件で絞られる分、増やした)
HTTP_TIMEOUT = 30
MAX_ATTEMPTS = 3

# ---------------------------------------------------------------------------
# 商品選定: Threads は「ニッチの一貫性」を評価するため、既定は「暮らし・便利グッズ」に絞る。
# (検索キーワード, 投稿文に入れる表示名) のペア。表示名は自然な名詞にしておく。
# ---------------------------------------------------------------------------
Pair = tuple[str, str]


def _p(query: str, name: str | None = None) -> Pair:
    return (query, name or query)


NICHE_KEYWORDS: dict[str, list[Pair]] = {
    # 分析結果(2026-10〜11): 日用消耗品は「誰でも意見がある」ため返信・閲覧が伸び、リピート購入で成果にもつながる。
    # 分析(2026-11-15, 閲覧数の幾何平均): 食器用洗剤342 / 洗濯洗剤185 / 柔軟剤161 / ドリップコーヒー142 が上位。
    # 炭酸水(20)は閲覧が極端に低いため除外。トイレットペーパー(88)は返信率が高い(1.7%)ので残す。
    # ※ 件数が少ない(多くが n<=11)ので「傾向」として扱い、重みは feedback.json 側で自動調整される。
    "daily": [_p("食器用洗剤"), _p("洗濯洗剤"), _p("柔軟剤"), _p("ドリップコーヒー"),
              _p("トイレットペーパー"), _p("ティッシュ ボックス", "ティッシュ")],
    # 分析(2026-11, 楽天アフィリエイトの11月レポート): クリック174件に対して成果0件。消耗品(daily)は「いつもの銘柄」が決まっていて、
    # SNSで見かけても乗り換える理由がない。閲覧数でも daily は最下位(幾何平均40)。一方、Threadsで伸びた質問は
    # 「◯円以内で買ってよかった」「一人暮らしで最初に買えばよかった」など、"発見"と"低予算"の話題。
    # → 既定のジャンルを、読者の関心に合う「発見型の小物(3,000円以内)」に切り替えた。daily は NICHES=daily で戻せる。
    # (体験の偽装はしない。商品ページの事実(評価・件数・価格・送料)だけを根拠にする方針は変えない)
    "finds": [_p("一人暮らし 便利グッズ", "一人暮らしの便利グッズ"), _p("ケーブル クリップ", "ケーブルクリップ"),
              _p("突っ張り棒"), _p("洗濯ネット"), _p("キッチン 便利グッズ", "キッチン便利グッズ"),
              _p("マグネット フック", "マグネットフック"), _p("デスク 収納", "デスク収納")],
    "storage": [_p("収納ケース"), _p("隙間 収納", "隙間収納"), _p("ケーブル 収納", "ケーブル収納"),
                _p("キッチン 収納", "キッチン収納"), _p("衣類 収納", "衣類収納")],
    "clean": [_p("掃除 ブラシ", "掃除グッズ"), _p("洗濯洗剤"), _p("時短 便利グッズ", "時短グッズ"),
              _p("排水口 ネット", "排水口ネット"), _p("スポンジ 食器洗い", "食器洗いスポンジ")],
    # home は閲覧数(幾何平均32, n=5)・入浴剤43/ルームフレグランス29/着る毛布30 と全体的に低いため、既定のジャンルから外した。
    # (NICHES=daily,seasonal,home で再び有効化できる)
    "home": [_p("入浴剤"), _p("アイマスク 温め", "アイマスク"), _p("快眠 枕", "枕")],
    # 以下は既定では使わない(NICHES で追加できる)
    "beauty": [_p("シートマスク"), _p("ヘアオイル"), _p("リップ 保湿", "リップ"), _p("ハンドクリーム"), _p("日焼け止め")],
    # モバイルバッテリーは閲覧数が全体の1/4(幾何平均26)だったため除外
    "gadget": [_p("ワイヤレスイヤホン"), _p("スマホスタンド"), _p("USB 充電器", "充電器")],
    "food": [_p("プロテイン"), _p("ドリップコーヒー"), _p("個包装 お菓子", "お菓子"), _p("インスタント スープ", "スープ")],
}

# 月(JST)ごとの季節キーワード(暮らし・家電・日用品に限定)。「今必要」な商品は反応を取りやすい。
SEASONAL_KEYWORDS: dict[int, list[Pair]] = {
    1: [_p("加湿器"), _p("電気毛布"), _p("セラミックヒーター"), _p("結露 対策", "結露対策"), _p("布団乾燥機")],
    2: [_p("加湿器"), _p("電気毛布"), _p("空気清浄機"), _p("花粉 対策", "花粉対策"), _p("布団乾燥機")],
    3: [_p("花粉 対策", "花粉対策"), _p("空気清浄機"), _p("ロボット掃除機"), _p("洗濯洗剤"), _p("衣替え 収納", "衣替え収納")],
    4: [_p("ロボット掃除機"), _p("洗濯洗剤"), _p("衣替え 収納", "衣替え収納"), _p("除湿剤"), _p("掃除 ブラシ", "掃除グッズ")],
    5: [_p("除湿機"), _p("冷感タオル"), _p("ロボット掃除機"), _p("除湿剤"), _p("網戸 掃除", "網戸掃除")],
    6: [_p("除湿機"), _p("冷感タオル"), _p("日傘"), _p("携帯扇風機"), _p("洗濯洗剤")],
    7: [_p("携帯扇風機"), _p("冷感タオル"), _p("日傘"), _p("冷感 敷きパッド", "冷感敷きパッド"), _p("除湿機")],
    8: [_p("携帯扇風機"), _p("冷感タオル"), _p("日傘"), _p("冷感 敷きパッド", "冷感敷きパッド"), _p("サーキュレーター")],
    9: [_p("空気清浄機"), _p("加湿器"), _p("ロボット掃除機"), _p("衣替え 収納", "衣替え収納"), _p("サーキュレーター")],
    10: [_p("加湿器"), _p("電気毛布"), _p("空気清浄機"), _p("こたつ"), _p("セラミックヒーター")],
    11: [_p("電気毛布"), _p("こたつ"), _p("加湿器"), _p("セラミックヒーター"), _p("空気清浄機")],
    12: [_p("電気毛布"), _p("こたつ"), _p("セラミックヒーター"), _p("加湿器"), _p("結露 対策", "結露対策")],
}
DEFAULT_NICHES = "finds,storage,clean,seasonal"
VALID_NICHES = set(NICHE_KEYWORDS) | {"seasonal"}

# ジャンル別の価格帯(円)。SNSで見かけた商品を「その場で買う」には、価格が低く送料の負担が小さいことが前提になる。
# 質問投稿で伸びたのも「300円・1,000円・3,000円以内」だった。季節家電だけは「今必要」なので上限を上げる。
# MIN_PRICE / MAX_PRICE を環境変数で指定したときは、全ジャンルでそちらを使う。
NICHE_PRICE_BANDS: dict[str, tuple[int, int]] = {
    "finds": (300, 3000), "storage": (500, 3000), "clean": (500, 3000), "home": (500, 4000),
    "daily": (500, 4000), "food": (500, 4000), "beauty": (500, 3000), "gadget": (1000, 5000),
    "seasonal": (1000, 8000),
}

# 投稿対象から外す商品(規制商材・ふるさと納税・中古・予約など)
NG_NAME = re.compile(r"ふるさと納税|中古|医薬品|第[1-3]類|コンタクト|アダルト|大人のおもちゃ|予約販売")
NG_SHOP = re.compile(r"^(f\d{6}-|book$)")  # 自治体(ふるさと納税)・書籍ショップ

# レビュー条件(厳しい順)。上から順に満たす商品を探し、無ければ緩める。
REVIEW_TIERS: tuple[tuple[float, int], ...] = ((4.5, 200), (4.3, 100), (4.0, 30))
DEFAULT_AFFILIATE_RATE = 2.0  # APIが料率(%)を返さない場合の仮定値

# ---------------------------------------------------------------------------
# 投稿文テンプレート(手書き・AI不使用)。{n} に商品カテゴリ名が入る。
# 設計方針(Threadsは「返信」を最重視):
#   1) 何の話か分かるよう、必ず商品カテゴリ名を入れる(興味ベースの配信に必要)
#   2) 末尾は必ず質問。「二択」「番号で答える」形式にして、返信のハードルを下げる
#   3) 2〜3行・50字前後。短すぎる一言は滞在時間も伸びない
# 薬機法・景表法の観点から、効能の断定や「自分が使った」等の体験の偽装は入れない。
# ---------------------------------------------------------------------------
# 分析結果(閲覧数の幾何平均): 反応が良い型 = 「二択で好みを聞く」「失敗談」「こだわり」「金額の条件つき」。
# 悪い型 = 「愛用品を教えて」「重視点の三択」「口コミは見る?」など、答えるのに手間がかかる/誰にも刺さらない質問。
# IDは固定(既存のIDを振り直さない)。削除した文面のIDは欠番のまま残す。
Tpl = tuple[int, str]
TEMPLATES: dict[str, list[Tpl]] = {
    "general": [
        (2, "{n}で「これだけは譲れない」ってポイント、ありますか？\nこだわりを聞きたいです👀"),
        (3, "{n}、安いのと高いの、どっちを買う派？\n理由も知りたいです"),
        (4, "{n}って、つい後回しにしがちじゃないですか？\nみなさんはどうしてますか？"),
        (7, "{n}で失敗したことある人、いますか？\nあるあるを聞きたい😂"),
        # --- 以下、上位パターン(二択・失敗/後悔・金額条件)を踏まえた新規 ---
        (8, "{n}って、結局いくらまでなら出せますか？\n①〜1,000円 ②〜3,000円 ③それ以上\n番号で教えてください👇"),
        (9, "{n}で「もっと早く買えばよかった」って思ったこと、ありますか？\n後悔した人もぜひ😂"),
        (10, "{n}、「これにして正解だった」って選び方、ありますか？\n選んだ理由も聞きたいです👀"),
        (11, "{n}は\n①安いのを使い切る派 ②ちょっといいのを長く使う派\nどっちですか？"),
        # --- 冒頭で止める「フック」付き(1〜3行以内・末尾は質問) ---
        (12, "【正直どっち？】\n{n}、「毎回同じもの」派？「気分で変える」派？\n理由も知りたいです"),
        (13, "ぶっちゃけ、{n}ってどこまでこだわりますか？\n本音を聞かせてください😂"),
        (14, "先に答え合わせです。\n{n}で「買って後悔した」ポイント、1つだけ教えてください👇"),
    ],
    # セール期間中(SALE_EVENTS で指定した期間)だけ使う。{event} にセール名が入る
    "sale": [
        (0, "{event}、{n}は買う予定ですか？\n①もう買った ②これから買う ③様子見"),
        (1, "{event}で{n}を狙ってる人、いますか？\n狙い目の理由も聞きたいです👀"),
        (2, "{event}の買い物リスト、{n}は入ってますか？\n①入ってる ②迷い中 ③入ってない"),
    ],
    "seasonal": [
        (0, "そろそろ{n}の季節ですね。\nもう準備しましたか？\n①もう買った ②これから ③毎年ギリギリ"),
        (1, "{n}、毎年買い替える派？\nそれとも長く使う派？"),
        (2, "{n}って、いつ頃から準備しますか？\n早め派？ギリギリ派？"),
        (3, "この時期の{n}、みなさんはいくらくらいのを選びますか？\n①〜3,000円 ②〜6,000円 ③それ以上"),
    ],
    "storage": [
        (0, "{n}って、見せる派？隠す派？\nどっち派か教えてください👇"),
        (1, "{n}、買ったのに使いこなせてない…ってことありませんか？\nあるある、聞かせてください😂"),
    ],
    "clean": [(0, "{n}、こだわりありますか？\n①安さ重視 ②使い心地重視 ③とりあえず定番")],
    "home": [
        (0, "おうち時間を快適にするのに、{n}って必要だと思いますか？\n①必須 ②あったら嬉しい ③なくて平気"),
        (1, "{n}、使っている人いますか？\n使い心地を教えてほしいです👀"),
    ],
    "daily": [  # 消耗品: 「安いの vs 高いの」が最も伸びたので、その派生を厚めに
        (0, "{n}、安いのと高いの、どっちを買う派？\n理由も知りたいです"),
        (1, "{n}、ネットでまとめ買いする派？\nそれとも店舗でその都度買う派？"),
        (2, "{n}って、ついいつものを選びがちじゃないですか？\n最近乗り換えた人、いますか？"),
    ],
    "beauty": [(0, "{n}、プチプラ派？デパコス派？\nその理由も聞きたいです👇")],
    # 発見型の小物。伸びた型(金額の条件・「もっと早く買えばよかった」・二択)を踏襲。体験の偽装になる「使ってみた」は使わない
    "finds": [
        (0, "{n}、「もっと早く買えばよかった」って思ったこと、ありますか？\n後悔した人もぜひ😂"),
        (1, "{n}って、100均で十分？それともちゃんとしたのを買う派？\n理由も聞きたいです"),
        (2, "{n}、いくらまでなら出せますか？\n①〜500円 ②〜1,500円 ③それ以上\n番号で教えてください👇"),
        (3, "{n}で「これは買って正解だった」ってもの、ありますか？\n選んだ理由も聞きたいです👀"),
    ],
    "gadget": [(0, "{n}、ちゃんと良いものを買う派？コスパ重視派？\nどっちか教えてください👇")],
    "food": [(0, "{n}、ストックしておく派？\n食べたいときに買う派？")],
}

# 「質問のみ」投稿(商品なし・リンクなし)。誰でも答えられる広い話題で返信を集め、アカウント全体のリーチを底上げする。
# 分析結果: 閲覧数の幾何平均は商品投稿の約2.7倍。伸びた型 =「金額の条件」「最初に買えばよかった」「買って正解」。
# 伸びなかった型(最近買ってよかったもの1つだけ/最近ちょっと贅沢)は削除。IDは固定。
ENGAGEMENT_QUESTIONS: list[Tpl] = [
    (1, "「これは買って正解だった」って日用品、ありますか？\nジャンル問わず教えてください！"),
    (2, "100均で「買ってよかった」ものは何ですか？"),
    (3, "一人暮らしで「最初に買えばよかった」と思ったものは？"),
    (4, "家事をラクにしてくれる神アイテム、あれば教えてください🙏"),
    (5, "家の中で一番ストレスを感じる場所はどこ？\n①玄関 ②キッチン ③洗面所 ④クローゼット"),
    (6, "掃除するなら朝派？夜派？"),
    (7, "寝る前のルーティン、みなさんは何してますか？👀"),
    (8, "休日の過ごし方、インドア派？アウトドア派？"),
    (9, "ついつい溜まっちゃうものって何ですか？\n①紙類 ②ケーブル類 ③服 ④その他"),
    (10, "1,000円以内で「生活の質が上がったもの」を教えてください！"),
    (12, "この季節になると買い足すもの、ありますか？"),
    (13, "部屋で一番長く過ごす場所はどこですか？\n①リビング ②寝室 ③ワークスペース"),
    # --- 新規(上位パターンの派生) ---
    (14, "3,000円以内で「買ってよかった」と思った家電・日用品は何ですか？"),
    (15, "一人暮らしを始める人に「これだけは買っとけ」って言うなら何ですか？"),
    (16, "500円以内で「毎日使ってる」ものを教えてください！"),
    (17, "「もっと早く買えばよかった」と思った日用品、ありますか？"),
    # --- 「◯円以内で『買ってよかった』」型(閲覧数の幾何平均が約2,100と、他の質問の約270の8倍だった)の派生 ---
    (18, "2,000円以内で「買ってよかった」と思った日用品は何ですか？"),
    (19, "300円以内で「地味に生活が楽になった」ものを教えてください！"),
    (20, "5,000円以内で「もっと早く買えばよかった」と思った家電は？"),
    (21, "1,500円以内で「ついリピートしてる」ものはありますか？"),
    # --- 新規(2026-11-30): 伸びた「予算つき×買ってよかった/最初に買えばよかった」に、プロフィールの軸(おうち時間・在宅・一人暮らし)を掛け合わせた派生 ---
    (22, "1,000円以内で「おうち時間が快適になった」ものは何ですか？"),
    (23, "在宅ワークの机まわりで、1,500円以内で「買ってよかった」ものは何ですか？"),
    (24, "2,000円以内で「一人暮らしに必要だった」ものを教えてください！"),
    (25, "500円以内で「地味に助かってる」ものはありますか？"),
]
ENGAGEMENT_TOPIC = "暮らし"

# 質問のみ投稿の「商品つき」化。閲覧は取れているのに商品リンクが無い(=収益ゼロ)質問に、自分への返信として商品を1つ置く。
#   本文=質問(広告ではない) / リプ欄=【PR】つきの候補1つ(事実のみ)。体験の偽装はしない。
@dataclass(frozen=True)
class OfferSpec:
    niches: tuple[str, ...]  # NICHE_KEYWORDS のキー、または "seasonal"
    min_price: int
    max_price: int
    ceiling: int | None = None  # 質問文の「◯円以内」。リプ欄で「◯円以内の候補」と言えるのは price<=ceiling のときだけ(max_priceで保証)


# 2026-11-30: 添える商品を「発見型(finds)」中心に変更。消耗品(daily)は「リピート」の質問(21)だけに残した。
ENGAGE_OFFERS: dict[int, OfferSpec] = {
    1: OfferSpec(("finds", "clean", "storage"), 1000, 3000),
    3: OfferSpec(("finds", "clean", "storage"), 1000, 3000),
    4: OfferSpec(("clean", "finds"), 1000, 3000),
    10: OfferSpec(("finds", "home", "clean"), 300, 1000, 1000),
    12: OfferSpec(("seasonal", "finds"), 1000, 5000),
    14: OfferSpec(("finds", "clean", "storage"), 1000, 3000, 3000),
    15: OfferSpec(("finds", "clean", "storage"), 1000, 3000),
    16: OfferSpec(("finds", "clean"), 300, 500, 500),
    17: OfferSpec(("finds", "storage"), 1000, 3000),
    18: OfferSpec(("finds", "clean"), 1000, 2000, 2000),
    20: OfferSpec(("seasonal", "gadget"), 3000, 5000, 5000),
    21: OfferSpec(("daily", "food", "finds"), 500, 1500, 1500),
    22: OfferSpec(("finds", "home"), 300, 1000, 1000),
    23: OfferSpec(("finds",), 300, 1500, 1500),
    24: OfferSpec(("finds", "clean", "storage"), 500, 2000, 2000),
    25: OfferSpec(("finds", "clean"), 300, 500, 500),
}
# セール期間(SALE_EVENTS)の質問。楽天ブラックフライデーのショップ買いまわりは「1ショップ税込1,000円以上」なので、1,000円以上の日用品を置く。
ENGAGE_SALE_QUESTIONS: list[Tpl] = [
    (1, "{event}、買いまわりの「あと1ショップ」で何を足しますか？\n①日用品 ②食品 ③コスメ ④ガジェット"),
    (2, "{event}で「これは買う」と決めているもの、ありますか？\nもう買った人も教えてください！"),
    (3, "{event}の「日用品まとめ買い」、洗剤やペーパー類はもう済ませましたか？\n①済んだ ②これから ③今回は見送り"),
    (4, "去年の{event}で「買ってよかった」ものは何ですか？"),
]
SALE_OFFER = OfferSpec(("finds", "daily"), 1000, 4000)
ENGAGE_OFFER_LEADS = (  # 「定番」「人気」など、事実で裏づけられない評価語は入れない(評価・件数は次の行に事実として出す)
    "選ぶ目安に、候補をひとつ置いておきます👇",
    "参考までに、候補をひとつ置いておきます👇",
)

# トピックタグ(Threadsは1投稿1タグ)。ジャンルごとの広めのタグ。seasonalは商品名を使う。
CATEGORY_TOPIC = {
    "finds": "便利グッズ", "daily": "日用品", "storage": "収納", "clean": "掃除", "home": "おうち時間",
    "beauty": "プチプラコスメ", "gadget": "ガジェット", "food": "グルメ",
}
RECENT_KEEP = 12  # 直近N件のテンプレートは再利用しない(同じ文面の連投を避ける)

# ---------------------------------------------------------------------------
# 問題解決型(POST_STYLE=problem)の文面。AI不使用・無料。
#   本文 = 購入者の悩み(scripts/pain_points.py) + 解決策の一言 + 返信を促す軽い問いかけ。リンクは従来どおりリプライ側。
# 景表法・薬機法の観点から、解決策は「商品ページに書かれた仕様」を根拠にし、断定せず「〜かもしれません」で結ぶ。
# 「使ってみた」等の体験の偽装や、効能効果の表現は入れない。
# テンプレートキーは "ps:{id}"。IDは固定(既存のIDを振り直さない)ので、分析ログ(post_log.jsonl)と突き合わせ可能。
# ---------------------------------------------------------------------------
# 2026-11-30: 既定を質問型に戻した。11月の実績(Threadsの閲覧数と、楽天アフィリエイトの日次クリック):
#   11/01-11/12 質問型の商品投稿(リンクはリプ欄): 1投稿あたり閲覧約200 / 楽天のクリック 1日8.7件
#   11/13-11/20 「悩み→解決」型(problem)         : 1投稿あたり閲覧約50  / 楽天のクリック 1日5.6件
#   11/21-11/30 problem + リンクを本文(LINK_IN_MAIN)+質問に商品リプ: 商品投稿の閲覧は1投稿約38 / クリック 1日2.5件
# クリックは投稿単位ではなく日次でしか分からず、前の投稿に遅れて入るため厳密な比較ではないが、
# 商品投稿の閲覧数の低下に合わせて、クリックも減っている。
DEFAULT_POST_STYLE = "question"
VALID_POST_STYLES = ("problem", "question", "mixed")
# 旧フレーム(ID 1〜5)は「悩み→選択肢になりそう→質問」で閲覧・返信は狙えるが、購入の後押し(根拠・次の行動)が弱かった。
# ID 6〜 は「悩み → 解決の根拠 → 判断材料(評価/送料/単価) → リプ欄へ誘導」の購入導線型。IDは固定で、旧IDは欠番として残す。
#   {problem}=悩み / {solution}=解決の根拠(商品ページの仕様ワード) / {proof}=判断材料(事実のみ) / {cta}=次の行動
# ID 8(「↓」)・9(冒頭が商品名+価格の仕様表)・10(「▼判断材料」)・12(「【チェック】」)は、広告・仕様表に見える冒頭で
# 閲覧数が1〜26まで落ちたため外した(IDは欠番のまま)。
PS_FRAMES: list[Tpl] = [
    (6, "{problem}\n\n{solution}\n{proof}\n\n{cta}"),
    (7, "{n}で、こんな悩みありませんか？\n{problem}\n\n{solution}\n{proof}\n\n{cta}"),
    (11, "{n}を探している人へ。\n{problem}\n{solution}\n{proof}\n\n{cta}"),
]
# 解決策の一言。{feat} は商品名/キャッチコピーに実在した仕様ワード(例: 静音)。断定はせず「合いそう」で結ぶ。
PS_SOLUTIONS_FEATURE = (
    "「{feat}」と明記された{n}なら、この悩みに合いそうです。",
    "{n}を探すなら、「{feat}」とあるものが候補になりそうです。",
    "商品名に「{feat}」とある{n}が、ちょうど良さそうです。",
)
# 仕様ワードが見つからないとき(悩みは「選び方の悩み」になる)は、APIが返す事実(レビュー・価格)を選ぶ目安として述べる。
# 悩みを解決できるとは言わない。
PS_SOLUTIONS_REVIEW = (
    "迷ったら、レビュー{count:,}件(★{avg:.1f})の{n}が目安になりそうです。",
    "選ぶ目安のひとつは、★{avg:.1f}・レビュー{count:,}件の{n}です。",
)
PS_SOLUTION_PRICE = "まずは{price:,}円の{n}から、チェックしてみてください。"
# 次の行動(CTA)。リンクは本文に置けない(リーチ低下を避けるためリプ欄)ので、リプ欄の存在を明示して導線にする。
OFFER_CTAS = (
    "気になる方は、下のリプ欄に詳細を置いておきます👇",
    "価格・レビューの詳細は、下のリプ欄から確認できます👇",
    "リンクは下のリプ欄にあります👇",
    "仕様・サイズは、下のリプ欄で確認できます👇",
    "気になる方は、下のリプ欄をのぞいてみてください👇",
    "商品ページへのリンクは、下のリプ欄です👇",
)
# 本文にリンクを置く実験用(LINK_IN_MAIN_RATIO)。リンクの直前に置くので「こちら」で誘導する。
OFFER_CTAS_MAIN = ("価格・レビューはこちらで確認できます👇", "気になる方は、こちらから商品ページへ👇", "詳細はこちら👇")
# 返信を促す締め(リーチ重視)。全体の ASK_CLOSING_RATIO だけ使い、残りは OFFER_CTAS(購入導線)にする。
PS_CLOSINGS = (
    "同じ悩み、ありませんか？",
    "みなさんは、どう解決していますか？👀",
    "ほかにおすすめの方法があれば、教えてください🙏",
    "{n}選びで気にしていること、聞きたいです👇",
)
# 分析(2026-11-18): 「リプ欄に置きました👇」で締める購入導線型(cta)は閲覧数の中央値が6(n=3)まで落ち、
# 質問で締める従来型(約100)・質問のみ投稿(約320)より大幅に低かった。本文は「会話の入口」、リンクはリプ欄の商品情報、と役割を分ける。
DEFAULT_ASK_CLOSING_RATIO = 1.0
REVIEW_PROOF_MIN = 100  # レビュー件数がこれ未満なら、判断材料として本文に出さない(少数の高評価は信頼材料になりにくい)
PAIN_MATCH_BONUS = 1.15  # 悩みに応える仕様ワードを持つ商品を、選定スコアで少しだけ優遇する

PR_LABEL = "【PR】"  # ステマ規制対応。#タグだとトピックタグ化されるため文字で明示する


class ConfigError(RuntimeError):
    """設定(環境変数)不備。"""


class RakutenError(RuntimeError):
    """楽天API呼び出し失敗。"""


class BufferError(RuntimeError):
    """Buffer API呼び出し失敗。"""


class BufferLimitReached(BufferError):
    """Bufferの予約上限(プラン制限)に到達。以降の予約は無駄なので打ち切る。"""


@dataclass(frozen=True)
class Config:
    rakuten_app_id: str
    rakuten_access_key: str
    rakuten_affiliate_id: str
    buffer_api_key: str
    buffer_channel_id: str
    slots: tuple[tuple[int, int], ...]
    engage_slots: tuple[tuple[int, int], ...]
    niches: tuple[str, ...]
    lookahead_hours: int
    jitter_minutes: int
    max_scheduled: int
    min_price: int
    max_price: int
    manual_keyword: str
    custom_keywords: tuple[str, ...]
    dry_run: bool
    use_feedback: bool = True
    slots_weekend: tuple[tuple[int, int], ...] = ()
    engage_slots_weekend: tuple[tuple[int, int], ...] = ()
    holidays: frozenset[date] = frozenset()
    sale_events: tuple[tuple[date, date, str], ...] = ()
    attach_images: bool = True
    max_images: int = 3
    post_style: str = DEFAULT_POST_STYLE
    pr_in_main: bool = False
    ask_closing_ratio: float = DEFAULT_ASK_CLOSING_RATIO
    link_in_main_ratio: float = 0.0
    sale_windows: tuple[tuple[datetime, datetime, str], ...] = ()  # 時刻つきのセール期間(開始前/開催中の言い分け用)
    require_free_shipping: bool = True  # 送料が別にかかる商品は、SNSからその場で買われにくいので紹介しない
    price_override: bool = False  # MIN_PRICE / MAX_PRICE を明示したとき True(ジャンル別の価格帯を使わない)
    engage_offer_ratio: float = 0.6  # 質問のみ投稿のうち、商品を1つ添える割合(残りは比較用の対照)
    product_life_topic_ratio: float = 0.5  # 商品投稿のトピックタグを、広い「暮らし」にする割合(タグ別の閲覧数比較用)


@dataclass(frozen=True)
class Item:
    code: str
    shop_code: str
    name: str
    price: int
    url: str
    review_avg: float | None
    review_count: int | None
    postage_free: bool
    shop_name: str = ""
    affiliate_rate: float | None = None  # 料率(%)。APIが返す場合のみ
    image_urls: tuple[str, ...] = ()  # 商品画像(https)。Bufferが投稿時に取得する
    catchcopy: str = ""  # 商品のキャッチコピー。悩みに応える仕様ワードの検出にだけ使う(本文には出さない)
    unit_per: float | None = None  # 1ロール/1kg等あたりの価格(商品名から数量が一意に決まるときだけ)
    unit_label: str | None = None  # 単価の単位(例: 1ロール / 1kg)
    peer_unit_median: float | None = None  # 同じ検索結果内の同単位の単価の中央値
    peer_unit_n: int = 0  # 上記の算出に使った件数


# ----------------------------- 設定 ------------------------------------------
def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} は整数で指定してください: {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name} は {minimum} 以上で指定してください: {value}")
    return value


def _parse_slots(raw: str, *, allow_empty: bool = False) -> tuple[tuple[int, int], ...]:
    slots: list[tuple[int, int]] = []
    for token in (t.strip() for t in raw.split(",") if t.strip()):
        m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", token)
        if not m:
            raise ConfigError(f"POST_SLOTS_JST の形式が不正です(HH:MM): {token!r}")
        slots.append((int(m.group(1)), int(m.group(2))))
    if not slots and not allow_empty:
        raise ConfigError("POST_SLOTS_JST が空です")
    return tuple(sorted(set(slots)))


def _parse_engage_slots(raw: str) -> tuple[tuple[int, int], ...]:
    if raw.lower() == "none":
        return ()
    return _parse_slots(raw, allow_empty=True)


def _parse_dates(raw: str) -> frozenset[date]:
    out: set[date] = set()
    for token in (t.strip() for t in raw.split(",") if t.strip()):
        try:
            out.add(date.fromisoformat(token))
        except ValueError as exc:
            raise ConfigError(f"HOLIDAYS_JST の形式が不正です(YYYY-MM-DD): {token!r}") from exc
    return frozenset(out)


def _parse_sale_windows(raw: str) -> tuple[tuple[datetime, datetime, str], ...]:
    """'2026-11-19T20:00..2026-11-25T01:59:楽天ブラックフライデー' 形式(時刻は省略可。省略時は開始00:00・終了23:59)。"""
    windows: list[tuple[datetime, datetime, str]] = []
    pat = r"(\d{4}-\d{2}-\d{2})(?:T(\d{2}:\d{2}))?\.\.(\d{4}-\d{2}-\d{2})(?:T(\d{2}:\d{2}))?:(.+)"
    for token in (t.strip() for t in raw.split(",") if t.strip()):
        m = re.fullmatch(pat, token)
        if not m:
            raise ConfigError(f"SALE_EVENTS の形式が不正です(開始[THH:MM]..終了[THH:MM]:名前): {token!r}")
        try:
            start = datetime.fromisoformat(f"{m.group(1)}T{m.group(2) or '00:00'}").replace(tzinfo=JST)
            end = datetime.fromisoformat(f"{m.group(3)}T{m.group(4) or '23:59'}").replace(tzinfo=JST)
        except ValueError as exc:
            raise ConfigError(f"SALE_EVENTS の日付が不正です: {token!r}") from exc
        if start > end:
            raise ConfigError(f"SALE_EVENTS の開始が終了より後です: {token!r}")
        windows.append((start, end, m.group(5).strip()))
    return tuple(windows)


def _parse_sale_events(raw: str) -> tuple[tuple[date, date, str], ...]:
    """日付単位のセール期間。終了が早朝(6時前)なら、投稿できる最終日は前日として扱う。"""
    events = []
    for start, end, name in _parse_sale_windows(raw):
        last = end.date() - timedelta(days=1) if end.hour < 6 else end.date()
        events.append((start.date(), max(last, start.date()), name))
    return tuple(events)


def sale_window_at(at: datetime, windows: tuple[tuple[datetime, datetime, str], ...]
                   ) -> tuple[str, bool, datetime, datetime] | None:
    """at が「開始2日前〜終了」に入るセール。(名前, 開始済みか, 開始, 終了)。"""
    for start, end, name in windows:
        if start - timedelta(days=2) <= at <= end:
            return name, at >= start, start, end
    return None


def sale_text_for(at: datetime, windows: tuple[tuple[datetime, datetime, str], ...]) -> str | None:
    """リプ欄の注記。開始前に「開催中」と書かないよう、時刻で言い分ける。対象・条件は断定しない。"""
    hit = sale_window_at(at, windows)
    if not hit:
        return None
    name, started, start, end = hit
    if not started:
        return f"{name}は{start.month}/{start.day} {start:%H:%M}から。対象・条件はリンク先でご確認ください"
    return f"{name}開催中(〜{end.month}/{end.day} {end:%H:%M})。対象・条件はリンク先でご確認ください"


def _env_ratio(name: str, default: float) -> float:
    """0〜1 の小数を環境変数から読む。範囲外・不正値は設定ミスとして止める(黙って既定に戻さない)。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} は 0〜1 の数値で指定してください: {raw!r}") from exc
    if not 0.0 <= value <= 1.0:
        raise ConfigError(f"{name} は 0〜1 の範囲で指定してください: {value}")
    return value


def _parse_niches(raw: str) -> tuple[str, ...]:
    niches = tuple(n.strip() for n in raw.split(",") if n.strip())
    unknown = [n for n in niches if n not in VALID_NICHES]
    if unknown or not niches:
        raise ConfigError(f"NICHES が不正です: {unknown or raw!r} (選択肢: {sorted(VALID_NICHES)})")
    return niches


def _parse_post_style(raw: str) -> str:
    if raw not in VALID_POST_STYLES:
        raise ConfigError(f"POST_STYLE が不正です: {raw!r} (選択肢: {list(VALID_POST_STYLES)})")
    return raw


def load_config() -> Config:
    required = ["RAKUTEN_APP_ID", "RAKUTEN_ACCESS_KEY", "RAKUTEN_AFFILIATE_ID", "BUFFER_API_KEY"]
    missing = [k for k in required if not os.environ.get(k, "").strip()]
    if missing:
        # アフィリエイトID欠落は「投稿できるが成果ゼロ」になるため、起動時に止める
        raise ConfigError(f"必須の環境変数が未設定です: {', '.join(missing)}")

    cfg = Config(
        rakuten_app_id=os.environ["RAKUTEN_APP_ID"].strip(),
        rakuten_access_key=os.environ["RAKUTEN_ACCESS_KEY"].strip(),
        rakuten_affiliate_id=os.environ["RAKUTEN_AFFILIATE_ID"].strip(),
        buffer_api_key=os.environ["BUFFER_API_KEY"].strip(),
        buffer_channel_id=os.environ.get("BUFFER_CHANNEL_ID", "").strip(),
        slots=_parse_slots(os.environ.get("POST_SLOTS_JST", "").strip() or "12:10,20:15"),
        engage_slots=_parse_engage_slots(os.environ.get("ENGAGE_SLOTS_JST", "").strip() or "07:45,18:00,22:15"),
        slots_weekend=_parse_slots(os.environ.get("POST_SLOTS_WEEKEND_JST", "").strip() or "15:30,20:15"),
        engage_slots_weekend=_parse_engage_slots(
            os.environ.get("ENGAGE_SLOTS_WEEKEND_JST", "").strip() or "09:30,18:00,22:15"),
        holidays=_parse_dates(os.environ.get("HOLIDAYS_JST", "")),
        sale_events=_parse_sale_events(os.environ.get("SALE_EVENTS", "")),
        # 商品画像つきの商品投稿は閲覧数が低め(幾何平均73 vs 画像なし110)だったため、既定は画像なし
        attach_images=os.environ.get("ATTACH_IMAGES", "").strip().lower() in {"1", "true", "yes"},
        max_images=_env_int("MAX_IMAGES", 3, minimum=1),
        post_style=_parse_post_style(os.environ.get("POST_STYLE", "").strip().lower() or DEFAULT_POST_STYLE),
        niches=_parse_niches(os.environ.get("NICHES", "").strip() or DEFAULT_NICHES),
        lookahead_hours=_env_int("LOOKAHEAD_HOURS", 48, minimum=1),
        jitter_minutes=_env_int("SLOT_JITTER_MINUTES", 8),
        max_scheduled=_env_int("MAX_SCHEDULED", 10, minimum=1),
        min_price=_env_int("MIN_PRICE", 500),
        max_price=_env_int("MAX_PRICE", 8000, minimum=1),
        price_override=bool(os.environ.get("MIN_PRICE", "").strip() or os.environ.get("MAX_PRICE", "").strip()),
        require_free_shipping=os.environ.get("REQUIRE_FREE_SHIPPING", "").strip().lower() not in {"0", "false", "no"},
        manual_keyword=os.environ.get("RAKUTEN_KEYWORD", "").strip(),
        custom_keywords=tuple(
            k.strip() for k in os.environ.get("RAKUTEN_KEYWORDS", "").split(",") if k.strip()
        ),
        dry_run=os.environ.get("DRY_RUN", "").strip().lower() in {"1", "true", "yes"},
        use_feedback=os.environ.get("USE_FEEDBACK", "").strip().lower() not in {"0", "false", "no"},
        pr_in_main=os.environ.get("PR_IN_MAIN", "").strip().lower() in {"1", "true", "yes"},
        ask_closing_ratio=_env_ratio("ASK_CLOSING_RATIO", DEFAULT_ASK_CLOSING_RATIO),
        link_in_main_ratio=_env_ratio("LINK_IN_MAIN_RATIO", 0.0),
        sale_windows=_parse_sale_windows(os.environ.get("SALE_EVENTS", "")),
        engage_offer_ratio=_env_ratio("ENGAGE_OFFER_RATIO", 0.6),
        product_life_topic_ratio=_env_ratio("PRODUCT_LIFE_TOPIC_RATIO", 0.5),
    )
    if cfg.min_price > cfg.max_price:
        raise ConfigError("MIN_PRICE が MAX_PRICE を超えています")
    if cfg.max_images > 4:
        raise ConfigError("MAX_IMAGES は 1〜4 で指定してください")
    return cfg


# ----------------------------- 投稿済み管理 ----------------------------------
def load_posted_ids() -> set[str]:
    if not POSTED_FILE.exists():
        return set()
    try:
        return set(json.loads(POSTED_FILE.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError) as exc:
        # 空集合で続行すると過去商品を重複投稿するため、壊れている場合は止める
        raise ConfigError(f"{POSTED_FILE} を読み込めません: {exc}") from exc


def save_posted_ids(posted: set[str]) -> None:
    POSTED_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = POSTED_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(posted), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(POSTED_FILE)  # 書き込み途中で落ちてもファイルが壊れないようにする


RECENT_FILE = POSTED_FILE.with_name("recent_templates.json")


def load_recent_templates() -> list[str]:
    """直近に使ったテンプレートのキー。壊れていても致命的ではないので空で続行する。"""
    try:
        data = json.loads(RECENT_FILE.read_text(encoding="utf-8"))
        return [str(k) for k in data][-RECENT_KEEP:]
    except (OSError, json.JSONDecodeError, TypeError):
        return []


def save_recent_templates(recent: list[str]) -> None:
    RECENT_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = RECENT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(recent[-RECENT_KEEP:], ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(RECENT_FILE)


POST_LOG_FILE = POSTED_FILE.with_name("post_log.jsonl")
FEEDBACK_FILE = POSTED_FILE.with_name("feedback.json")
FEEDBACK_KEYS = ("template_weights", "category_weights", "keyword_weights")
WEIGHT_MIN, WEIGHT_MAX = 0.25, 4.0  # ファイルが壊れていても極端な偏りにならないよう読み込み側でも制限する


def load_feedback() -> dict[str, dict[str, float]]:
    """
    scripts/analyze_threads.py が作る重みを読む。
    無い・壊れている・データ不足(active=false)の場合は空 = 従来どおりの完全ランダムで動く。
    """
    try:
        data = json.loads(FEEDBACK_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict) or not data.get("active"):
        return {}
    out: dict[str, dict[str, float]] = {}
    for name in FEEDBACK_KEYS:
        raw = data.get(name)
        if not isinstance(raw, dict):
            continue
        out[name] = {
            str(k): min(WEIGHT_MAX, max(WEIGHT_MIN, float(v)))
            for k, v in raw.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
        }
    return out



SALES_WEIGHTS_FILE = POSTED_FILE.with_name("sales_weights.json")


def load_shop_weights() -> dict[str, float]:
    """scripts/import_rakuten_report.py が作る、ショップ別の売上重み。無い・壊れている場合は空(=影響なし)。"""
    try:
        data = json.loads(SALES_WEIGHTS_FILE.read_text(encoding="utf-8"))
        raw = data.get("shop_weights", {}) if isinstance(data, dict) else {}
        return {
            str(k): min(WEIGHT_MAX, max(WEIGHT_MIN, float(v)))
            for k, v in raw.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
        }
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return {}


def append_post_log(entry: dict[str, Any]) -> None:
    """
    予約成功ごとに1行(JSON Lines)追記する。後で Threads のインサイトや楽天レポートと突き合わせる元データ。
    ログの失敗で本処理(予約)を止めたくないので、書き込みエラーは警告だけ出して続行する。
    """
    try:
        POST_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with POST_LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"[警告] 投稿ログを書き込めませんでした: {exc}", file=sys.stderr)


def make_log_entry(*, post_id: str, due: datetime, kind: str, key: str, topic: str | None,
                   main_text: str, reply_text: str | None, item: Item | None,
                   name: str | None, category: str | None, keyword: str | None,
                   image_count: int = 0, sale_note: str | None = None,
                   pain_feature: str | None = None, closing_type: str | None = None,
                   link_in_main: bool = False, offer: bool = False,
                   offer_ceiling: int | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "logged_at": datetime.now(JST).isoformat(timespec="seconds"),
        "buffer_post_id": post_id,
        "due_at": due.isoformat(timespec="seconds"),  # 予約時刻(JST)。Threads側の投稿との突き合わせに使う
        "hour_jst": due.hour,
        "weekday": due.weekday(),  # 0=月 ... 6=日
        "kind": kind,  # product / engage
        "template_key": key,
        "topic": topic,
        "main_text": main_text,
        "reply_text": reply_text,
        "category": category,
        "keyword": keyword,
        "display_name": name,
        "image_count": image_count,  # 画像付き/なしの比較用
        "sale_note": sale_note,  # 5と0のつく日・セール注記の有無の比較用
        "pain_feature": pain_feature,  # 問題解決型で、解決策の根拠にした仕様ワード(根拠あり/なしの比較用)
        "link_in_main": link_in_main,  # 本文にリンクを置いたか(リプ欄誘導との比較)
        "closing_type": closing_type,  # cta(リプ欄誘導) / ask(質問)。購入導線と返信狙いの比較用
        "offer": offer,  # 質問のみ投稿に商品リプを添えたか(添えない質問との閲覧数比較用)
        "offer_ceiling": offer_ceiling,
    }
    if item:
        entry.update(
            item_code=item.code,
            shop_code=item.shop_code,
            shop_name=item.shop_name,
            item_name=item.name,
            price=item.price,
            review_avg=item.review_avg,
            review_count=item.review_count,
            postage_free=item.postage_free,
            affiliate_rate=item.affiliate_rate,
            unit_per=item.unit_per,
            unit_label=item.unit_label,
            peer_unit_median=item.peer_unit_median,
            deal_percent=deal_percent(item),
        )
    return entry


# ----------------------------- 楽天API ---------------------------------------
def _image_urls(raw: dict[str, Any]) -> tuple[str, ...]:
    """商品画像URL(https)を取り出す。API既定は128px四方なので、見やすい大きさに差し替える。"""
    urls: list[str] = []
    for key in ("mediumImageUrls", "smallImageUrls"):
        for v in raw.get(key) or []:
            u = v.get("imageUrl") if isinstance(v, dict) else v
            if not isinstance(u, str) or not u:
                continue
            if u.startswith("http://"):
                u = "https://" + u[len("http://"):]
            if u.startswith("https://"):
                urls.append(u.split("?")[0] + "?_ex=500x500")
        if urls:
            break
    return tuple(dict.fromkeys(urls))


def fetch_items(keyword: str, cfg: Config) -> list[Item]:
    params = {
        "applicationId": cfg.rakuten_app_id,
        "accessKey": cfg.rakuten_access_key,
        "affiliateId": cfg.rakuten_affiliate_id,
        "keyword": keyword,
        "hits": 30,
        "sort": "standard",
        "format": "json",
        "page": 1,
    }
    try:
        resp = requests.get(
            RAKUTEN_SEARCH_URL,
            params=params,
            headers={"Referer": "https://www.rakuten.co.jp/"},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise RakutenError(f"keyword={keyword!r}: {exc}") from exc

    items: list[Item] = []
    for entry in data.get("Items", []):
        raw: dict[str, Any] = entry.get("Item", entry)
        affiliate_url = raw.get("affiliateUrl") or ""
        if len(affiliate_url) > MAX_AFFILIATE_URL_LEN:
            continue
        if AFFILIATE_URL_HOST not in affiliate_url:
            continue  # 成果が計測されない通常URLは投稿しない(報酬ゼロを防ぐ)
        if str(raw.get("availability", "1")) != "1":
            continue  # 販売不可の商品は紹介しない(クリックされても買えない)
        try:
            rate_raw = raw.get("affiliateRate")
            rate = float(rate_raw) if rate_raw not in (None, "") else None
        except (TypeError, ValueError):
            rate = None
        try:
            code = raw["itemCode"]
            items.append(
                Item(
                    code=code,
                    shop_code=raw.get("shopCode") or code.split(":")[0],
                    name=raw["itemName"],
                    price=int(raw["itemPrice"]),
                    url=affiliate_url,
                    review_avg=float(raw["reviewAverage"]) if raw.get("reviewAverage") not in (None, "") else None,
                    review_count=int(raw["reviewCount"]) if raw.get("reviewCount") not in (None, "") else None,
                    postage_free=raw.get("postageFlag") == 0,
                    shop_name=str(raw.get("shopName") or ""),
                    affiliate_rate=rate,
                    image_urls=_image_urls(raw),
                    catchcopy=str(raw.get("catchcopy") or ""),
                )
            )
        except (KeyError, ValueError, TypeError):
            continue  # 想定外の形式の商品は黙ってスキップ
    return items


def _is_eligible(item: Item, cfg: Config) -> bool:
    if NG_NAME.search(item.name) or NG_SHOP.match(item.shop_code):
        return False
    if cfg.require_free_shipping and not item.postage_free:
        return False  # 低価格帯で送料が別だと、送料が商品代の大きな割合になり、カートに入れる前に離脱されやすい
    return cfg.min_price <= item.price <= cfg.max_price


def cfg_for_category(cfg: Config, category: str) -> Config:
    """ジャンル別の価格帯を適用した設定を返す。MIN_PRICE/MAX_PRICE の明示指定・手動キーワードのときは変更しない。"""
    band = NICHE_PRICE_BANDS.get(category)
    if cfg.price_override or not band:
        return cfg
    return replace(cfg, min_price=band[0], max_price=band[1])


def _pain_text(item: Item) -> str:
    """悩みに応える仕様ワードの検出対象。商品説明文は否定文(「〜ではありません」)を拾い得るので使わない。"""
    return f"{item.name} {item.catchcopy}"


MAX_AFFILIATE_URL_LEN = 350  # これを超えるURLは、【PR】や説明文と合わせて500字に収まらず、途中で切れて壊れるため紹介しない
AFFILIATE_URL_HOST = "hb.afl.rakuten.co.jp"  # 楽天アフィリエイトの計測つきURL
DEAL_BONUS = 1.10  # 同じ検索結果の中央値より単価が安い商品を、少しだけ優先する(購入されやすさの代理)


def _score(item: Item, keyword: str | None = None, shop_weights: dict[str, float] | None = None) -> float:
    """
    信頼度(評価 × レビュー数の対数) × 1件売れたときの報酬見込み(価格 × 料率、対数)。
    信頼度は「押されたリンクが買われる確率」、報酬見込みは「買われたときの金額」の代理指標。
    対数を取るのは、高額商品だけが常に勝って売れにくい物ばかり選ぶことを防ぐため。
    """
    trust = (item.review_avg or 0.0) * math.log10((item.review_count or 0) + 10)
    rate = item.affiliate_rate if item.affiliate_rate and item.affiliate_rate > 0 else DEFAULT_AFFILIATE_RATE
    payout = math.log10(item.price * rate / 100 + 10)
    score = trust * payout + (0.3 if item.postage_free else 0.0)
    if keyword and has_pain_match(keyword, _pain_text(item)):
        score *= PAIN_MATCH_BONUS  # 「悩みを解決する根拠」を本文に書ける商品のほうが、投稿として説得力が出る
    if deal_percent(item) is not None:
        score *= DEAL_BONUS
    if shop_weights:  # 楽天アフィリエイトの売上レポート由来(scripts/import_rakuten_report.py)
        score *= shop_weights.get(item.shop_name, 1.0)
    return score


def pick_best(items: list[Item], excluded: set[str], cfg: Config, keyword: str | None = None,
              shop_weights: dict[str, float] | None = None) -> Item | None:
    pool = [i for i in items if i.code not in excluded and _is_eligible(i, cfg)]
    if not pool:
        return None
    if all(i.review_count is None for i in pool):
        # レビュー項目がAPIから返らない場合は、楽天標準ソート順(人気順)を信頼する
        print("[警告] レビュー情報が取得できないため、レビュー条件なしで選定します", file=sys.stderr)
        return pool[0]
    for min_avg, min_count in REVIEW_TIERS:
        tier = [i for i in pool if (i.review_avg or 0) >= min_avg and (i.review_count or 0) >= min_count]
        if tier:
            return max(tier, key=lambda i: _score(i, keyword, shop_weights))
    return None


# Threads利用者(20〜30代中心・隙間時間に閲覧)が「ついで買い」しやすい日用品を主役にする。
# 季節ワードは増やさず、出現回数だけ減らす(従来は2倍で入れていた)。
DAILY_REPEAT = 2
SEASONAL_REPEAT = 1


def build_keyword_pool(cfg: Config, now: datetime) -> list[tuple[str, str, str]]:
    """(検索キーワード, 表示名, カテゴリ) のリスト。季節ものは2重に入れて当たりやすくする。"""
    if cfg.manual_keyword:
        return [(cfg.manual_keyword, cfg.manual_keyword, "general")]
    if cfg.custom_keywords:
        return [(k, k, "general") for k in cfg.custom_keywords]
    pool: list[tuple[str, str, str]] = []
    for niche in cfg.niches:
        pairs = (SEASONAL_KEYWORDS[now.month] * SEASONAL_REPEAT if niche == "seasonal"
                 else NICHE_KEYWORDS[niche] * (DAILY_REPEAT if niche == "daily" else 1))
        pool += [(q, name, niche) for q, name in pairs]
    return pool


def ordered_candidates(pool: list[tuple[str, str, str]],
                       feedback: dict[str, dict[str, float]] | None) -> list[tuple[str, str, str]]:
    """候補を試す順序を決める。分析結果があれば、反応の良いカテゴリ・キーワードが先頭に来やすい重み付きシャッフル。"""
    if not feedback:
        shuffled = pool[:]
        random.shuffle(shuffled)
        return shuffled
    cat_w = feedback.get("category_weights", {})
    kw_w = feedback.get("keyword_weights", {})

    def sort_key(entry: tuple[str, str, str]) -> float:
        query, _name, category = entry
        weight = cat_w.get(category, 1.0) * kw_w.get(query, 1.0)
        return random.random() ** (1.0 / weight)  # 重み付きランダム順序(Efraimidis-Spirakis法)

    return sorted(pool, key=sort_key, reverse=True)


def select_item(pool: list[tuple[str, str, str]], excluded: set[str], cfg: Config,
                feedback: dict[str, dict[str, float]] | None = None,
                shop_weights: dict[str, float] | None = None,
                use_price_bands: bool = True) -> tuple[Item, str, str, str] | None:
    """(商品, 表示名, カテゴリ, 検索キーワード) を返す。見つからなければ None。"""
    tried: set[str] = set()
    candidates = ordered_candidates(pool, feedback)
    for query, name, category in candidates:
        if query in tried:
            continue
        if len(tried) >= MAX_KEYWORD_TRIES:
            break
        tried.add(query)
        try:
            items = fetch_items(query, cfg)
        except RakutenError as exc:
            print(f"[警告] 楽天API取得失敗: {exc}", file=sys.stderr)
            continue
        # 質問型のときは従来どおりの選定(悩みマッチの優遇なし)にする
        items = annotate_unit_prices(items, query)
        pick_cfg = cfg_for_category(cfg, category) if use_price_bands else cfg
        item = pick_best(items, excluded, pick_cfg, query if cfg.post_style != "question" else None, shop_weights)
        if item:
            print(f"選定: keyword={query!r} / {item.name[:40]}")
            return item, name, category, query
        time.sleep(0.5)  # 楽天APIへの連続アクセスを避ける
    return None


# ----------------------------- 投稿文(固定) ----------------------------------
def clean_item_name(name: str) -> str:
    """商品名から販促文言・日時・記号を除き、重複語を畳む。"""
    s = re.sub(r"クーポン(?:で\s*[\d,]+\s*円|利用|使用|価格)?", " ", name)
    s = re.sub(r"[【\[（(『][^】\]）)』]*[】\]）)』]", " ", s)  # 括弧内の販促文言
    s = re.sub(r"ポイント\s*最大?\s*\d+(?:\.\d+)?倍", " ", s)
    s = re.sub(r"\d{1,2}/\d{1,2}|\d{1,2}:\d{2}", " ", s)
    s = re.sub(r"[!！?？\"'★☆~〜【】\[\]（）()『』]", " ", s)
    for word in ("送料無料", "楽天市場", "楽天", "正規品", "新品", "公式", "数量限定", "在庫限り", "まとめ買い"):
        s = s.replace(word, " ")
    seen: set[str] = set()
    tokens = [t for t in re.sub(r"\s+", " ", s).strip().split(" ") if t and not (t in seen or seen.add(t))]
    return " ".join(tokens) or name


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _pick_fresh(candidates: list[tuple[str, str]], recent: list[str],
                weights: dict[str, float] | None = None) -> tuple[str, str]:
    """
    (key, text) の候補から、直近に使っていないものをランダムに選ぶ。
    除外する履歴は「候補数-1」件までに絞る。履歴が候補数より長いと全候補が除外されて
    同じ文面が連続し得るため、この幅なら最低1件は必ず残る。
    """
    window = recent[-(len(candidates) - 1):] if len(candidates) > 1 else []
    fresh = [c for c in candidates if c[0] not in window]
    if weights:  # 分析結果があれば、反応の良いテンプレートが出やすい重み付き抽選(重みの無いものは1.0)
        return random.choices(fresh, weights=[weights.get(c[0], 1.0) for c in fresh], k=1)[0]
    return random.choice(fresh)


# ---------------------------------------------------------------------------
# 単価の表示と「割安」の根拠づけ。
# 景表法(有利誤認)の観点から、(1) 数量が商品名から一意に決まるときだけ単価を出す、
# (2) 「安い」と書くのは、同じ検索結果の同単位の商品との比較で根拠を示せるときだけにする。
# 「12ロール×8パック」「2個セット」のように倍数が絡む表記は誤計算しやすいので、まとめて対象外にする。
# ---------------------------------------------------------------------------
_COUNT = lambda unit: re.compile(rf"(\d{{1,3}})\s?({unit})")  # noqa: E731
_VOLUME = re.compile(r"(\d{1,5}(?:\.\d{1,2})?)\s?(kg|g|l|ml)(?![a-zA-Z])", re.IGNORECASE)
# キーワード: (正規表現, 種別, 数量の下限, 上限)  種別 count=個数 / volume=重量・容量(kg/L換算)
UNIT_RULES: dict[str, tuple[re.Pattern[str], str, float, float]] = {
    "トイレットペーパー": (_COUNT("ロール"), "count", 6, 400),
    "ドリップコーヒー": (_COUNT("杯|袋|包"), "count", 10, 300),
    "洗濯洗剤": (_VOLUME, "volume", 0.3, 20),
    "柔軟剤": (_VOLUME, "volume", 0.3, 20),
    "食器用洗剤": (_VOLUME, "volume", 0.3, 20),
}
MULTIPLIER_GUARD = re.compile(r"[×✕xX＊*]\s?\d|\d\s?[×✕＊*]|\d+\s?(?:個|袋|本|パック)?\s?(?:セット|ケース|箱)")
PEER_MIN = 8  # 比較に使う同単位の商品が、これ未満なら「安い」とは書かない
DEAL_MIN_PERCENT = 10  # 中央値より何%以上安ければ「安い」と書くか
DEAL_MAX_PERCENT = 60  # これを超える差は、数量の誤読を疑って「安い」と書かない


def compute_unit_price(name: str, price: int, keyword: str | None) -> tuple[float, str] | None:
    """(単価, 単位) を返す。数量が一意に決まらなければ None。"""
    rule = UNIT_RULES.get(keyword or "")
    if not rule or price <= 0:
        return None
    pattern, kind, lo, hi = rule
    text = unicodedata.normalize("NFKC", name)
    if MULTIPLIER_GUARD.search(text):
        return None
    found: set[tuple[float, str]] = set()
    for m in pattern.finditer(text):
        if kind == "count":
            found.add((float(m.group(1)), m.group(2)))
        else:  # kg / L に換算して揃える
            value, unit = float(m.group(1)), m.group(2).lower()
            found.add((value / 1000, "kg") if unit == "g" else (value / 1000, "L") if unit == "ml"
                      else (value, "kg") if unit == "kg" else (value, "L"))
    if len(found) != 1:
        return None  # 0件=不明 / 2件以上=本体+詰め替え等で曖昧
    qty, unit = next(iter(found))
    if not lo <= qty <= hi:
        return None
    return price / qty, f"1{unit}"


def annotate_unit_prices(items: list[Item], keyword: str | None) -> list[Item]:
    """各商品に単価を付け、同じ検索結果内の同単位の中央値(PEER_MIN 件以上のときだけ)を添える。"""
    per_item = [(it, compute_unit_price(it.name, it.price, keyword)) for it in items]
    by_label: dict[str, list[float]] = {}
    for _it, up in per_item:
        if up:
            by_label.setdefault(up[1], []).append(up[0])
    out: list[Item] = []
    for it, up in per_item:
        if not up:
            out.append(it)
            continue
        peers = by_label[up[1]]
        median = statistics.median(peers) if len(peers) >= PEER_MIN else None
        out.append(replace(it, unit_per=up[0], unit_label=up[1],
                           peer_unit_median=median, peer_unit_n=len(peers) if median else 0))
    return out


def deal_percent(item: Item) -> int | None:
    """同じ検索結果の中央値より単価が何%安いか。根拠が足りない・差が不自然なら None。"""
    if not (item.unit_per and item.peer_unit_median and item.peer_unit_n >= PEER_MIN):
        return None
    pct = round((1 - item.unit_per / item.peer_unit_median) * 100)
    return pct if DEAL_MIN_PERCENT <= pct <= DEAL_MAX_PERCENT else None


def _yen(value: float) -> str:
    return f"{value:.0f}円" if value >= 10 else f"{value:.1f}円"


def unit_price_text(item: Item) -> str | None:
    if item.unit_per is None or item.unit_label is None:
        return None
    return f"{item.unit_label}あたり約{_yen(item.unit_per)}"


def deal_text(item: Item) -> str | None:
    """「お得」の詳細。比較の根拠(何と比べたか)を必ず併記する。"""
    pct = deal_percent(item)
    if pct is None or item.peer_unit_median is None:
        return None
    return (f"💡同じ検索結果の{item.peer_unit_n}件の{item.unit_label}あたり中央値(約{_yen(item.peer_unit_median)})より、"
            f"約{pct}%安い単価です")


def build_proof_line(item: Item, *, with_reviews: bool, with_price: bool) -> tuple[str, bool]:
    """
    判断材料(事実のみ)。(テキスト, 単価を含むか) を返す。
    1行目: ★評価・送料無料・単価・価格 / 2行目: 割安の根拠つき説明(比較できたときだけ)。
    レビューは件数が十分なときだけ出す。
    """
    parts: list[str] = []
    if with_reviews and item.review_avg is not None and (item.review_count or 0) >= REVIEW_PROOF_MIN:
        parts.append(f"★{item.review_avg:.1f}({item.review_count:,}件)")
    if item.postage_free:
        parts.append("送料無料")
    unit = unit_price_text(item)
    if unit:
        parts.append(unit)
    if with_price:
        parts.append(f"{item.price:,}円")
    lines = ["・".join(parts)] if parts else []
    deal = deal_text(item)
    if deal:
        lines.append(deal)
    return "\n".join(lines), unit is not None


def sanitize_topic(raw: str) -> str | None:
    """Threadsのトピックタグ規則(ピリオド・&不可、50字以内)に合わせる。"""
    topic = re.sub(r"[.&#＃]", "", raw).strip()
    return topic[:50] or None


POINT_DAYS = frozenset({5, 10, 15, 20, 25, 30})  # 楽天の「5と0のつく日」


def active_event(day: date, events: tuple[tuple[date, date, str], ...]) -> str | None:
    """開始2日前〜終了日のセール名。「セール前から仕込む」ため、開始前も対象にする。"""
    for start, end, name in events:
        if start - timedelta(days=2) <= day <= end:
            return name
    return None


def point_day_note(day: date) -> str | None:
    """5と0のつく日・ワンダフルデー(毎月1日)の注記。特典の条件を省略して誤認させないよう「要エントリー」を添える。"""
    if day.day in POINT_DAYS:
        return "今日は5と0のつく日🎉(要エントリー・楽天カード利用でポイントUP)"
    if (day + timedelta(days=1)).day in POINT_DAYS:
        return "明日は5と0のつく日。今のうちにチェックしておくと◎"
    if day.day == 1:
        return "今日はワンダフルデー(要エントリー)"
    return None


# リプライの一言。リンク先が気になる一言にする(時間がない時は「コチラ！」だけでも可、という公開ノウハウより)。
# 体験の偽装や効能の断定になる表現は入れない。
REPLY_CAPTIONS = ("気になる方はコチラ👇", "ご参考までに👇", "リンクはこちらです👇", "チェックしてみてください👇")
# 問題解決型: 「合うかどうかは本人が確認する」前提の言い回しにする(断定を避ける)
PS_REPLY_CAPTIONS = ("仕様・サイズ・最新の価格はこちらで確認できます👇", "気になる方は、商品ページで詳細をチェック👇", "レビューや在庫もリンク先で確認できます👇")


@dataclass(frozen=True)
class Thread:
    """1投稿ぶんの組み立て結果(本文+リプライ+トピック)。"""

    main_text: str
    reply_text: str | None  # 本文にリンクを置いた投稿(link_in_main)では None
    topic: str | None
    key: str  # テンプレートキー(分析の重み付けに使う)。問題解決型は "ps:{id}"
    pain_feature: str | None = None  # 解決策の根拠にした仕様ワード(無ければ None)。ログに残して効果を比較する
    closing_type: str | None = None  # "cta"(リプ欄へ誘導) / "ask"(質問)。購入導線と返信狙いの比較用
    has_unit_price: bool = False  # 単価を本文に出したか(リプ欄に「目安」の注記を付けるため)
    link_in_main: bool = False  # 本文にリンクを置いたか(リプ欄誘導との比較実験)


def build_reply(item: Item, *, day: date | None, sale_event: str | None,
                captions: tuple[str, ...] = REPLY_CAPTIONS, unit_note: bool = False,
                include_point_note: bool = True, extra: str = "", sale_text: str | None = None) -> str:
    """リンク入りのリプライ。評価・送料・価格を1行に並べて判断材料を渡す。"""
    short_name = _truncate(clean_item_name(item.name), 26)
    parts = []
    if item.review_avg is not None and item.review_count is not None:
        parts.append(f"★{item.review_avg:.1f}({item.review_count:,}件)")
    if item.postage_free:
        parts.append("送料無料")
    parts.append(f"{item.price:,}円")
    caption = random.choice(captions)
    if item.review_count and item.review_count >= 1000:
        caption = f"レビュー{item.review_count:,}件の商品です👇"  # APIの値のみ使う(事実に限る)
    note = point_day_note(day) if (day and include_point_note) else None
    if sale_text:  # 開始前/開催中を時刻つきで正しく言い分けた文(sale_text_for)。対象は断定しない
        note = f"{sale_text}\n{note}" if note else sale_text
    elif sale_event:  # 対象かどうかは断定できないので、リンク先での確認を促す
        note = f"{sale_event}期間です。対象・条件はリンク先でご確認ください"
    head = f"{note}\n{caption}" if note else caption
    tail = ("\n※単価は掲載価格÷数量の目安です。比較は予約時点の楽天検索結果が対象で、送料・クーポンは含みません"
            if unit_note else "")
    facts = " / ".join(parts) + (f"\n{extra}" if extra else "")
    return f"{head}\n{PR_LABEL}{short_name}\n{facts}{tail}\n※価格・在庫は変動します\n{item.url}"


def build_solution_line(item: Item, name: str, feature: str | None) -> str:
    """解決策の一言。根拠は「商品ページの仕様ワード」→「レビュー」→「価格」の順で、事実だけを使う。"""
    if feature:
        return random.choice(PS_SOLUTIONS_FEATURE).format(feat=feature, n=name)
    if item.review_avg is not None and item.review_count:
        return random.choice(PS_SOLUTIONS_REVIEW).format(n=name, avg=item.review_avg, count=item.review_count)
    return PS_SOLUTION_PRICE.format(n=name, price=item.price)


def build_problem_solution_main(item: Item, name: str, keyword: str | None, recent: list[str],
                                template_weights: dict[str, float] | None = None,
                                ask_ratio: float = DEFAULT_ASK_CLOSING_RATIO,
                                day: date | None = None, link_in_main: bool = False,
                                ) -> tuple[str, str, str | None, str, bool]:
    """
    購入導線型の本文(リンクなし)。
    (本文, テンプレートキー, 根拠にした仕様ワード, 締めの種類, 単価を含むか) を返す。
    """
    point, feature = pick_pain_point(keyword, _pain_text(item))
    key, frame = _pick_fresh([(f"ps:{i}", t) for i, t in PS_FRAMES], recent, template_weights)
    # 解決策の根拠が「レビュー/価格」のときは、判断材料の行で同じ数値を繰り返さない
    has_review = item.review_avg is not None and bool(item.review_count)
    proof, has_unit = build_proof_line(
        item,
        with_reviews=feature is not None or not has_review,
        with_price=feature is not None or has_review,
    )
    use_ask = random.random() < ask_ratio and not link_in_main
    closing_type = "ask" if use_ask else "cta"
    if use_ask:  # 本文は会話の入口に徹する。評価・単価・価格などの判断材料はリプ欄の商品情報に置く
        proof, has_unit = "", False
    if use_ask:
        cta = random.choice(PS_CLOSINGS).format(n=name)
    else:
        cta = random.choice(OFFER_CTAS_MAIN if link_in_main else OFFER_CTAS)
    point_note = point_day_note(day) if (day and not use_ask) else None
    if point_note:  # 「今日は5と0のつく日」は購入の背中を押す事実なので、本文の締めの直前に入れる(質問締めのときはリプ欄へ)
        cta = f"{point_note}\n{cta}"
    main_text = frame.format(
        n=name,
        problem=render_problem(point, name),
        solution=build_solution_line(item, name, feature),
        proof=proof,
        cta=cta,
    )
    main_text = re.sub(r"\n{3,}", "\n\n", main_text).strip()  # proofが空のときの空行を畳む
    return main_text, key, feature, closing_type, has_unit


def build_question_main(name: str, category: str, recent: list[str],
                        template_weights: dict[str, float] | None = None,
                        sale_event: str | None = None) -> tuple[str, str]:
    """質問型(従来)の本文。(本文, テンプレートキー) を返す。"""
    cats = [category, "general"] if category in TEMPLATES and category != "general" else ["general"]
    if sale_event and random.random() < 0.5:  # セール期間は半分をセール向けの質問にする
        cats = ["sale"]
    candidates = [(f"{c}:{i}", t) for c in cats for i, t in TEMPLATES[c]]
    key, template = _pick_fresh(candidates, recent, template_weights)
    return _truncate(template.format(n=name, event=sale_event or ""), THREADS_TEXT_MAX), key


def _fit_reply(reply: str, url: str, limit: int) -> str:
    """文字数制限に合わせて説明部分だけを削る。末尾のURLは絶対に切らない(切れると成果が計測されない)。"""
    if len(reply) <= limit:
        return reply
    body = reply[: -len(url)].rstrip("\n") if reply.endswith(url) else reply
    budget = limit - len(url) - 1
    if budget < 10:
        return url
    return f"{_truncate(body, budget)}\n{url}"


def build_thread(item: Item, name: str, category: str, recent: list[str],
                 template_weights: dict[str, float] | None = None, *,
                 day: date | None = None, sale_event: str | None = None,
                 keyword: str | None = None, style: str = DEFAULT_POST_STYLE,
                 pr_in_main: bool = False, ask_ratio: float = DEFAULT_ASK_CLOSING_RATIO,
                 link_in_main_ratio: float = 0.0, sale_text: str | None = None) -> Thread:
    """
    本文は既定でリンクなし(リンクはリプ欄)。style=problem は購入導線型、question は質問、mixed は半々。
    link_in_main_ratio: 本文にリンクを置く実験の割合。長さ超過・単価表示ありの場合はリプ欄方式に戻す。
    """
    use_problem = style == "problem" or (style == "mixed" and random.random() < 0.5)
    feature: str | None = None
    closing_type: str | None = None
    has_unit = False
    link_in_main = use_problem and random.random() < link_in_main_ratio
    for _attempt in range(2):
        if use_problem:
            main_text, key, feature, closing_type, has_unit = build_problem_solution_main(
                item, name, keyword, recent, template_weights, ask_ratio, day=day, link_in_main=link_in_main)
        else:
            main_text, key = build_question_main(name, category, recent, template_weights, sale_event)
        if not link_in_main:
            break
        # リンクを本文に置くと、その投稿自体が広告そのものになるので【PR】は必須。URLは途中で切れると壊れるため、収まらなければ戻す。
        candidate = f"{PR_LABEL}{main_text}\n{item.url}"
        if has_unit or len(candidate) > THREADS_TEXT_MAX:
            link_in_main = False
            continue
        main_text = candidate
        break
    else:  # 2回目も link_in_main=False で組み立て済み
        pass

    if link_in_main:
        reply: str | None = None
    else:
        main_text = _truncate(main_text, THREADS_TEXT_MAX)
        if pr_in_main:
            # ステマ規制: フィードで本文だけを見た人にも広告と分かるよう、先頭に明示する
            main_text = _truncate(f"{PR_LABEL}{main_text}", THREADS_TEXT_MAX)
        reply_extra = ""
        if use_problem and closing_type == "ask":  # 質問締めのときは、単価・割安の根拠(事実)をリプ欄に置く
            reply_extra = "\n".join(t for t in (unit_price_text(item), deal_text(item)) if t)
            has_unit = unit_price_text(item) is not None
        reply = _fit_reply(build_reply(
            item, day=day, sale_event=sale_event,
            captions=PS_REPLY_CAPTIONS if use_problem else REPLY_CAPTIONS, unit_note=has_unit,
            # 購入導線(cta)型は本文に入れたので重複させない。質問締め・質問型はリプ欄に入れる
            include_point_note=(not use_problem) or closing_type == "ask",
            extra=reply_extra, sale_text=sale_text,
        ), item.url, THREADS_TEXT_MAX)
    topic = sanitize_topic(name if category in ("seasonal", "general") else CATEGORY_TOPIC.get(category, name))
    return Thread(main_text, reply, topic, key, feature, closing_type, has_unit, link_in_main)


def build_engagement_post(recent: list[str], template_weights: dict[str, float] | None = None) -> tuple[str, str]:
    """商品なしの質問のみ投稿。(本文, テンプレートキー)"""
    key, text = _pick_fresh([(f"q:{i}", t) for i, t in ENGAGEMENT_QUESTIONS], recent, template_weights)
    return _truncate(text, THREADS_TEXT_MAX), key


def build_sale_engagement_post(event: str, recent: list[str],
                               template_weights: dict[str, float] | None = None) -> tuple[str, str]:
    """セール期間の質問のみ投稿。(本文, テンプレートキー \"qs:N\")"""
    key, text = _pick_fresh([(f"qs:{i}", t) for i, t in ENGAGE_SALE_QUESTIONS], recent, template_weights)
    return _truncate(text.format(event=event), THREADS_TEXT_MAX), key


def offer_pool(spec: OfferSpec, now: datetime) -> list[tuple[str, str, str]]:
    pool: list[tuple[str, str, str]] = []
    for niche in spec.niches:
        pairs = SEASONAL_KEYWORDS[now.month] if niche == "seasonal" else NICHE_KEYWORDS[niche]
        pool += [(q, name, niche) for q, name in pairs]
    return pool


def build_engage_offer_reply(item: Item, *, ceiling: int | None, day: date | None, sale_text: str | None) -> str:
    """質問への「自分の返信」。候補を1つ、事実(評価・送料・価格)だけで置く。体験談・効能は書かない。"""
    short_name = _truncate(clean_item_name(item.name), 26)
    parts = []
    if item.review_avg is not None and item.review_count:
        parts.append(f"★{item.review_avg:.1f}({item.review_count:,}件)")
    if item.postage_free:
        parts.append("送料無料")
    parts.append(f"{item.price:,}円")
    lead = (f"{ceiling:,}円以内の候補を、ひとつ置いておきます👇" if ceiling and item.price <= ceiling
            else random.choice(ENGAGE_OFFER_LEADS))
    notes = [n for n in (sale_text, point_day_note(day) if day else None) if n]
    note_block = ("\n".join(notes) + "\n") if notes else ""
    reply = (f"{PR_LABEL}{lead}\n{short_name}\n{' / '.join(parts)}\n{note_block}"
             f"※価格・在庫は変動します\n{item.url}")
    return _fit_reply(reply, item.url, THREADS_TEXT_MAX)


# ----------------------------- 投稿枠 ----------------------------------------
@dataclass(frozen=True)
class Slot:
    at: datetime
    kind: str  # "product"(商品+リプライ) or "engage"(質問のみ)


def build_slots(now: datetime, cfg: Config) -> list[Slot]:
    """now〜now+LOOKAHEAD の範囲にある、JSTの基準時刻の枠を昇順で返す。"""
    earliest = now + timedelta(minutes=MIN_LEAD_MINUTES)
    latest = now + timedelta(hours=cfg.lookahead_hours)
    slots: dict[datetime, Slot] = {}
    for day_offset in range(cfg.lookahead_hours // 24 + 2):
        day = (now + timedelta(days=day_offset)).date()
        # 休日(土日祝)は「9-10時・15-16時」+ 以降は平日と同様、という利用時間帯に合わせる
        weekend = day.weekday() >= 5 or day in cfg.holidays
        product_slots = cfg.slots_weekend if weekend else cfg.slots
        engage_slots = cfg.engage_slots_weekend if weekend else cfg.engage_slots
        plan = [(h, m, "product") for h, m in product_slots] + [(h, m, "engage") for h, m in engage_slots]
        for hour, minute, kind in plan:
            at = datetime.combine(day, dtime(hour, minute), tzinfo=JST)
            if earliest <= at <= latest:
                slots.setdefault(at, Slot(at, kind))  # 同時刻が重複したら商品枠を優先(先に登録)
    return sorted(slots.values(), key=lambda sl: sl.at)


def slot_is_taken(slot: datetime, scheduled: list[datetime], cfg: Config) -> bool:
    """その枠(ジッター幅を含む)に、既に予約があるか。再実行時の二重予約防止。"""
    start = slot - timedelta(minutes=10)
    end = slot + timedelta(minutes=cfg.jitter_minutes + 10)
    return any(start <= due <= end for due in scheduled)


# ----------------------------- Buffer API ------------------------------------
def buffer_request(
    cfg: Config, query: str, variables: dict[str, Any] | None = None, *, is_write: bool = False
) -> dict[str, Any]:
    """
    Buffer(GraphQL)へリクエストする。
    書き込み(createPost)は冪等キーが無く、タイムアウト後の再送は二重予約になり得る。
    そのため書き込みは429(=未実行)のときだけ再試行し、他の失敗は呼び出し側に任せる
    (次回実行時の slot_is_taken が「実は登録済み」だったケースを吸収する)。
    """
    headers = {
        "Authorization": f"Bearer {cfg.buffer_api_key}",
        "Content-Type": "application/json",
        # 既定のpython-requests UAはWAFに弾かれる事例があるため明示する
        "User-Agent": "Mozilla/5.0 (compatible; rakuten-threads-scheduler/1.0)",
    }
    body: dict[str, Any] = {"query": query}
    if variables:
        body["variables"] = variables

    for attempt in range(1, MAX_ATTEMPTS + 1):
        last = attempt == MAX_ATTEMPTS
        try:
            resp = requests.post(BUFFER_API_URL, headers=headers, json=body, timeout=HTTP_TIMEOUT)
        except requests.RequestException as exc:
            if not is_write and not last:
                time.sleep(2**attempt)
                continue
            raise BufferError(f"通信エラー: {exc}") from exc

        if resp.status_code == 429 or (resp.status_code >= 500 and not is_write):
            if not last:
                try:
                    wait = int(resp.headers.get("Retry-After", ""))
                except ValueError:
                    wait = 5 * 2**attempt
                time.sleep(min(wait, 120))
                continue
            raise BufferError(f"HTTP {resp.status_code}: 再試行上限")
        if resp.status_code != 200:
            raise BufferError(f"HTTP {resp.status_code}: {resp.text[:300]}")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise BufferError(f"JSONとして解釈できません: {resp.text[:300]}") from exc

        errors = payload.get("errors")
        if errors:
            code = (errors[0].get("extensions") or {}).get("code")
            if code == "RATE_LIMIT_EXCEEDED" and not last:
                time.sleep(5 * 2**attempt)
                continue
            raise BufferError(f"GraphQLエラー({code}): {errors[0].get('message')}")
        return payload.get("data") or {}
    raise BufferError("到達不能")  # 型チェッカー向け


def resolve_channel(cfg: Config) -> tuple[str, str]:
    """(organization_id, threads_channel_id) を返す。"""
    data = buffer_request(cfg, "query { account { organizations { id name } } }")
    orgs = (data.get("account") or {}).get("organizations") or []
    if not orgs:
        raise BufferError("Bufferの組織(Organization)が見つかりません")

    for org in orgs:
        query = f'query {{ channels(input: {{ organizationId: {json.dumps(org["id"])} }}) {{ id name service }} }}'
        channels = buffer_request(cfg, query).get("channels") or []
        threads = [c for c in channels if str(c.get("service", "")).lower() == "threads"]
        if cfg.buffer_channel_id:
            threads = [c for c in channels if c["id"] == cfg.buffer_channel_id]
        if len(threads) == 1:
            print(f"Threadsチャンネル: {threads[0].get('name')} ({threads[0]['id']})")
            return org["id"], threads[0]["id"]
        if len(threads) > 1:
            raise BufferError("Threadsチャンネルが複数あります。BUFFER_CHANNEL_ID を指定してください")
    raise BufferError("Threadsチャンネルが見つかりません。BufferでThreadsを接続済みか確認してください")


def fetch_scheduled_due_times(cfg: Config, org_id: str, channel_id: str) -> list[datetime]:
    query = (
        "query { posts(first: 100, input: { "
        f"organizationId: {json.dumps(org_id)}, "
        f"filter: {{ status: [scheduled], channelIds: [{json.dumps(channel_id)}] }} "
        "}) { edges { node { id dueAt } } pageInfo { hasNextPage } } }"
    )
    posts = buffer_request(cfg, query).get("posts") or {}
    if (posts.get("pageInfo") or {}).get("hasNextPage"):
        print("[警告] 予約が100件を超えています。枠の重複判定が不完全になる可能性があります", file=sys.stderr)

    due_times: list[datetime] = []
    for edge in posts.get("edges") or []:
        due = (edge.get("node") or {}).get("dueAt")
        if due:
            due_times.append(datetime.fromisoformat(due.replace("Z", "+00:00")).astimezone(JST))
    return due_times


CREATE_POST_MUTATION = """
mutation CreatePost($input: CreatePostInput!) {
  createPost(input: $input) {
    __typename
    ... on PostActionSuccess { post { id dueAt } }
    ... on MutationError { message }
  }
}
"""


def _create_post(cfg: Config, channel_id: str, due: datetime, main_text: str,
                 reply_text: str | None, topic: str | None, image_urls: tuple[str, ...] = ()) -> str:
    threads_meta: dict[str, Any] = {}
    if reply_text:
        threads_meta["thread"] = [{"text": main_text}, {"text": reply_text}]  # 本文+リプライ
    if topic:
        threads_meta["topic"] = topic
    post_input: dict[str, Any] = {
        "channelId": channel_id,
        "text": main_text,  # ドキュメント仕様: thread[0] と同じ内容にする
        "schedulingType": "automatic",
        "mode": "customScheduled",
        "dueAt": due.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    }
    if threads_meta:
        post_input["metadata"] = {"threads": threads_meta}
    if image_urls:
        # assets は「1要素=1アセット」の順序付き配列(Buffer API仕様)。画像URLは投稿時にBufferが取得する
        post_input["assets"] = [{"image": {"url": u}} for u in image_urls]

    result = buffer_request(cfg, CREATE_POST_MUTATION, {"input": post_input}, is_write=True).get("createPost") or {}
    post = result.get("post")
    if post:
        return post["id"]
    message = result.get("message") or f"不明なレスポンス: {result}"
    if re.search(r"limit|上限|quota", message, re.IGNORECASE):
        raise BufferLimitReached(message)
    raise BufferError(f"{result.get('__typename')}: {message}")


def schedule_post(cfg: Config, channel_id: str, due: datetime, main_text: str,
                  reply_text: str | None = None, topic: str | None = None,
                  image_urls: tuple[str, ...] = ()) -> str:
    """
    予約を作成し Buffer の post id を返す。
    バリデーションエラー(=未登録)で、原因がトピックタグ/画像のときだけ、その要素を外して再試行する。
    """
    try:
        return _create_post(cfg, channel_id, due, main_text, reply_text, topic, image_urls)
    except BufferLimitReached:
        raise
    except BufferError as exc:
        message = str(exc)
        if image_urls and re.search(r"image|asset|media|dimension", message, re.IGNORECASE):
            print(f"[警告] 画像が受け付けられないため、画像なしで再試行します: {exc}", file=sys.stderr)
            return schedule_post(cfg, channel_id, due, main_text, reply_text, topic, ())
        if topic and re.search(r"topic", message, re.IGNORECASE):
            print(f"[警告] トピックタグ({topic})が受け付けられないため、タグ無しで再試行します: {exc}", file=sys.stderr)
            return _create_post(cfg, channel_id, due, main_text, reply_text, None, image_urls)
        raise


# ----------------------------- メイン ----------------------------------------
def main() -> int:
    try:
        cfg = load_config()
        posted = load_posted_ids()
    except ConfigError as exc:
        print(f"[設定エラー] {exc}", file=sys.stderr)
        return 1
    recent = load_recent_templates()
    feedback = load_feedback() if cfg.use_feedback else {}
    if feedback:
        print("分析フィードバック: 有効(" + " / ".join(f"{k.removesuffix('_weights')}={len(v)}件" for k, v in feedback.items()) + ")")
    else:
        print("分析フィードバック: なし(データ不足 または 無効)→ 完全ランダムで選定")
    template_weights = feedback.get("template_weights")
    shop_weights = load_shop_weights() if cfg.use_feedback else {}
    if shop_weights:
        print(f"売上レポート由来のショップ重み: 有効({len(shop_weights)}店)")

    now = datetime.now(JST)
    slots = build_slots(now, cfg)
    print(f"現在(JST): {now:%Y-%m-%d %H:%M} / 対象枠: {len(slots)}件 / ジャンル: {','.join(cfg.niches)} / DRY_RUN={cfg.dry_run}")

    try:
        org_id, channel_id = resolve_channel(cfg)
        scheduled = fetch_scheduled_due_times(cfg, org_id, channel_id)
    except BufferError as exc:
        print(f"[Bufferエラー] {exc}", file=sys.stderr)
        return 1

    open_slots = [sl for sl in slots if not slot_is_taken(sl.at, scheduled, cfg)]
    capacity = max(cfg.max_scheduled - len(scheduled), 0)
    print(f"予約済み: {len(scheduled)}件 / 空き枠: {len(open_slots)}件 / 追加可能: {capacity}件")
    open_slots = open_slots[:capacity]
    if not open_slots:
        print("追加する枠はありません。")
        return 0

    pool = build_keyword_pool(cfg, now)
    chosen_now: set[str] = set()
    failures = 0

    for slot in open_slots:
        item: Item | None = None
        reply_text: str | None = None
        name: str | None = None
        category: str | None = None
        keyword: str | None = None
        image_urls: tuple[str, ...] = ()
        sale_note: str | None = None
        pain_feature: str | None = None
        closing_type: str | None = None
        link_in_main = False
        offer = False
        offer_ceiling: int | None = None
        if slot.kind == "engage":
            window = sale_window_at(slot.at, cfg.sale_windows)
            if window and random.random() < 0.5:  # セール期間は半分をセール向けの質問にする
                main_text, key = build_sale_engagement_post(window[0], recent, template_weights)
                spec: OfferSpec | None = SALE_OFFER
                sale_note = window[0]
            else:
                main_text, key = build_engagement_post(recent, template_weights)
                spec = ENGAGE_OFFERS.get(int(key.split(":")[1]))
            topic: str | None = ENGAGEMENT_TOPIC
            if spec and random.random() < cfg.engage_offer_ratio:
                offer_cfg = replace(cfg, min_price=spec.min_price, max_price=spec.max_price)
                picked = select_item(offer_pool(spec, now), posted | chosen_now, offer_cfg, None, shop_weights,
                                     use_price_bands=False)
                if picked:
                    item, name, _cat, keyword = picked
                    reply_text = build_engage_offer_reply(
                        item, ceiling=spec.ceiling, day=slot.at.date(), sale_text=sale_text_for(slot.at, cfg.sale_windows))
                    offer, offer_ceiling = True, spec.ceiling
                else:
                    print(f"[情報] {slot.at:%m/%d %H:%M} の質問に添える商品が見つからず、質問のみで投稿します")
        else:
            picked = select_item(pool, posted | chosen_now, cfg, feedback, shop_weights)
            if not picked:
                print(f"[警告] {slot.at:%m/%d %H:%M} に使える商品が見つかりませんでした", file=sys.stderr)
                failures += 1
                continue
            item, name, category, keyword = picked
            day = slot.at.date()
            sale_event = active_event(day, cfg.sale_events)
            thread = build_thread(item, name, category, recent, template_weights,
                                  day=day, sale_event=sale_event, keyword=keyword, style=cfg.post_style,
                                  pr_in_main=cfg.pr_in_main, ask_ratio=cfg.ask_closing_ratio,
                                  link_in_main_ratio=cfg.link_in_main_ratio,
                                  sale_text=sale_text_for(slot.at, cfg.sale_windows))
            main_text, reply_text, topic, key = thread.main_text, thread.reply_text, thread.topic, thread.key
            pain_feature = thread.pain_feature
            closing_type = thread.closing_type
            link_in_main = thread.link_in_main
            image_urls = item.image_urls[: cfg.max_images] if cfg.attach_images else ()
            sale_note = sale_event or point_day_note(day)
            if topic and random.random() < cfg.product_life_topic_ratio:
                topic = ENGAGEMENT_TOPIC  # 広い「暮らし」タグでの閲覧数を比較する(トピック別の表で確認)

        due = slot.at + timedelta(minutes=random.randint(0, cfg.jitter_minutes))  # 機械的な定時投稿を避ける
        print(f"--- {due:%Y-%m-%d %H:%M} JST [{slot.kind}] topic={topic} ---\n{main_text}")
        if reply_text:
            print(f"(リプライ)\n{reply_text}")
        if image_urls:
            print(f"(画像 {len(image_urls)}枚) " + " ".join(image_urls))
        print()

        if item:
            chosen_now.add(item.code)
        recent.append(key)
        if cfg.dry_run:
            continue

        try:
            post_id = schedule_post(cfg, channel_id, due, main_text, reply_text, topic, image_urls)
        except BufferLimitReached as exc:
            print(f"[Buffer上限] 予約上限に達したため終了します: {exc}", file=sys.stderr)
            break
        except BufferError as exc:
            print(f"[予約失敗] {due:%m/%d %H:%M}: {exc}", file=sys.stderr)
            recent.remove(key)
            chosen_now.discard(item.code) if item else None
            failures += 1
            continue

        print(f"予約成功: bufferPostId={post_id}")
        if item:
            posted.add(item.code)
            save_posted_ids(posted)  # 途中で落ちても成功分は失わない
        save_recent_templates(recent)
        append_post_log(make_log_entry(
            post_id=post_id, due=due, kind=slot.kind, key=key, topic=topic,
            main_text=main_text, reply_text=reply_text, item=item,
            name=name, category=category, keyword=keyword,
            image_count=len(image_urls), sale_note=sale_note, pain_feature=pain_feature,
            closing_type=closing_type, link_in_main=link_in_main,
            offer=offer, offer_ceiling=offer_ceiling,
        ))
        time.sleep(1)  # Buffer APIのレート制限への配慮

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
