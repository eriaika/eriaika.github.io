#!/usr/bin/env python3
"""
PMDA から「患者向けRMP資材（指導せん）を持つ医薬品」だけを抽出して rmp.json を生成する。

出力: scripts/out/rmp.json
アプリの「指導せん一覧」画面がこの JSON を（ホスティング先から）起動時に取得して表示する。

手順:
  1. RMP提出品目一覧 (https://www.pmda.go.jp/rmpHtmlList.html) で全 RMP 品目 + 詳細ページURL を取得
  2. 各品目の詳細ページ (/PmdaSearch/iyakuDetail/GeneralList/{id}) を開き、
     「RMP資材 → 患者向け」列の PDF リンク（＝指導せん）を取り出す
  3. 患者向け資材が 1 つ以上ある品目だけを rmp.json に出力（直リンクを持たせる）

- 標準ライブラリのみ（requests / beautifulsoup4 不要）
- 詳細ページは 660 件ほど。PMDA に配慮して 1 件ごとに 0.6 秒あける（全体で ~10 分）
- PDF は PMDA サーバーへの**リンクのみ**。ファイルはコピー・再配布しない
- 実行: python3 scripts/scrape_rmp.py
"""
from __future__ import annotations

import html
import json
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

LIST_URL = "https://www.pmda.go.jp/rmpHtmlList.html"
BASE = "https://www.pmda.go.jp"
OUT_PATH = Path(__file__).parent / "out" / "rmp.json"
UA = "Mozilla/5.0 (compatible; aikadrill-rmp-bot/1.0; +https://eriaika.github.io/)"
SLEEP_SEC = 0.6

TAG_RE = re.compile(r"<[^>]+>")
BR_RE = re.compile(r"<br\s*/?>", re.I)
HREF_RE = re.compile(r"href=\s*['\"]?([^'\"\s>]+)", re.I)
POPUP_RE = re.compile(r'popUp\("([^"]+)"\)')


def fetch(url: str, tries: int = 3) -> str:
    last = None
    for _ in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as res:
                return res.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5)
    raise RuntimeError(f"fetch failed: {url} ({last})")


def strip_tags(s: str) -> str:
    s = BR_RE.sub("\n", s)
    s = TAG_RE.sub("", s)
    return html.unescape(s).strip()


def abs_url(href: str) -> str:
    href = html.unescape(href.strip())
    if href.startswith("http"):
        return href
    if href.startswith("//"):
        return "https:" + href
    if not href.startswith("/"):
        href = "/" + href
    return BASE + href


# ---- 1. RMP提出品目一覧 --------------------------------------------------------

def parse_row(row_html: str, kana_group: str) -> dict | None:
    cells = re.split(r"</td>\s*<td[^>]*>", "<td>" + row_html)
    if len(cells) < 6:
        return None
    brand_raw, company_raw, generic_raw, _rmp_raw, ym_raw, detail_raw = cells[:6]
    brand_names = [strip_tags(x) for x in BR_RE.split(brand_raw) if strip_tags(x)]
    if not brand_names:
        return None
    detail_href = HREF_RE.search(detail_raw)
    if not detail_href:
        return None
    detail_url = abs_url(detail_href.group(1))
    ym_text = strip_tags(ym_raw)
    m = re.search(r"(\d{4}年\d{1,2}月)", ym_text)
    m2 = re.search(r"\((\d{4}年\d{1,2}月)\s*更新\)", ym_text)
    return {
        "brandNames": brand_names,
        "company": strip_tags(company_raw),
        "genericName": strip_tags(generic_raw),
        "detailUrl": detail_url,
        "detailId": detail_url.rstrip("/").split("/")[-1],
        "submittedYm": m.group(1) if m else None,
        "updatedYm": m2.group(1) if m2 else None,
        "kanaGroup": kana_group,
    }


def fetch_base_list() -> list[dict]:
    html_text = fetch(LIST_URL)
    items: list[dict] = []
    for tbl_m in re.finditer(
        r'<table[^>]*id="select\d+"[^>]*summary="RMP提出品目一覧\s*（([^）]+)）"[^>]*>(.*?)</table>',
        html_text,
        re.S,
    ):
        group = re.sub(r"\s+", "", tbl_m.group(1))
        for row_html in re.findall(r"<tr>\s*<td>(.*?)</tr>", tbl_m.group(2), re.S):
            row = parse_row(row_html, group)
            if row:
                items.append(row)
    return items


# ---- 2. 詳細ページの「患者向け」RMP資材 ---------------------------------------

def _links_from_cell(cell_html: str, seen: set[str], default_title: str) -> list[dict]:
    out: list[dict] = []
    for a in re.findall(r"<a\b[^>]*>.*?</a>", cell_html, re.S):
        hm = HREF_RE.search(a)
        if not hm:
            continue
        url = abs_url(hm.group(1))
        if ".pdf" not in url.lower() or url in seen:
            continue
        seen.add(url)
        pm = POPUP_RE.search(a)
        title = strip_tags(pm.group(1)) if pm else strip_tags(a)
        out.append({"title": title or default_title, "url": url})
    return out


def extract_materials(detail_html: str) -> tuple[list[dict], list[dict]]:
    """詳細ページの RMP資材テーブル（id='toc'）から、
    6番目のセル＝医療従事者向け、7番目のセル＝患者向け の PDF リンクを取り出す。
    戻り値: (患者向け, 医療従事者向け)。URL 重複はテーブル内で除外。"""
    patient: list[dict] = []
    hcp: list[dict] = []
    seen: set[str] = set()
    for tbl in re.findall(r"<table[^>]*id='toc'[^>]*>(.*?)</table>", detail_html, re.S):
        body = re.search(r"<tbody>(.*?)</tbody>", tbl, re.S)
        if not body:
            continue
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", body.group(1), re.S):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
            if len(tds) < 7:
                continue
            hcp += _links_from_cell(tds[5], seen, "医療従事者向け資材")
            patient += _links_from_cell(tds[6], seen, "患者向け資材")
    return patient, hcp


# ---- main -------------------------------------------------------------------

def main() -> int:
    print(f"fetching list: {LIST_URL}", file=sys.stderr)
    base = fetch_base_list()
    print(f"  {len(base)} RMP items", file=sys.stderr)
    if len(base) < 200:
        print("WARNING: 一覧の件数が少なすぎます。PMDAの構造変更の可能性", file=sys.stderr)

    result: list[dict] = []
    for i, it in enumerate(base, 1):
        try:
            detail = fetch(it["detailUrl"])
            patient, hcp = extract_materials(detail)
        except Exception as e:  # noqa: BLE001
            print(f"  [skip] {it['brandNames'][0]}: {e}", file=sys.stderr)
            patient, hcp = [], []
        if patient:  # 患者向け資材がある品目だけ出力（医療従事者向けは付随情報）
            result.append(
                {
                    "brandNames": it["brandNames"],
                    "company": it["company"],
                    "genericName": it["genericName"],
                    "patientMaterials": patient,
                    "hcpMaterials": hcp,
                    "detailUrl": it["detailUrl"],
                    "submittedYm": it["submittedYm"],
                    "updatedYm": it["updatedYm"],
                    "kanaGroup": it["kanaGroup"],
                }
            )
        if i % 50 == 0:
            print(f"  {i}/{len(base)}  （患者向け資材あり: {len(result)}）", file=sys.stderr)
        time.sleep(SLEEP_SEC)

    payload = {
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": LIST_URL,
        "note": "PMDA『RMP提出品目一覧』の各品目詳細から「RMP資材（患者向け）」を抽出。"
        "PDFの著作権はPMDA・各社に帰属。本データはリンクのみ。",
        "count": len(result),
        "items": result,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"wrote {OUT_PATH}  （患者向け資材あり {len(result)} / 全{len(base)}品目）", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
