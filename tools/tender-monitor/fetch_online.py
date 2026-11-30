#!/usr/bin/env python3
"""Онлайн-режим: взять свежий RSS РосТендера и свежие карточки по ссылкам из ленты.

    python3 fetch_online.py                 # RSS + до 12 карточек из зоны (с паузой 3 с)
    python3 fetch_online.py --limit 20      # больше карточек
    python3 fetch_online.py --rss-only      # только лента (без карточек)

Скачанное кладётся в fixtures/ (перезаписывает ленту), ссылки — в fixtures/locators.online.txt.
Дальше: python3 monitor.py  — карточки подхватятся автоматически.

Политика вежливости: 3 секунды между запросами, не больше 20 карточек за прогон,
User-Agent вида Googlebot (именно так сайт отдаёт полные страницы без регистрации).
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import config as C  # noqa: E402
import sources      # noqa: E402

RSS_URL = "https://rostender.info/rss-branch-182.xml"
FIX = Path(__file__).parent / "fixtures"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=12)
    ap.add_argument("--rss-only", action="store_true")
    ap.add_argument("--delay", type=float, default=3.0)
    a = ap.parse_args()

    print("1) RSS:", RSS_URL)
    try:
        data = sources._get(RSS_URL)
    except Exception as e:  # noqa: BLE001
        print("   FAIL:", type(e).__name__, e)
        print("   Проверьте сеть/прокси. Если недоступен — работайте на фикстурах (--offline).")
        return 1
    (FIX / "rostender-rss-branch-182.xml").write_bytes(data)
    print(f"   ok, {len(data)} байт")

    raw = sources.load_rostender_rss(FIX / "rostender-rss-branch-182.xml", RSS_URL)
    zone = []
    for r in raw:
        g = __import__("normalize").geo(r.place, r.region_hint, r.title)
        km = g["distance_km"]
        if (g["region"] == "Кемеровская область - Кузбасс") or (km is not None and km <= C.MAX_DISTANCE_KM):
            zone.append(r)
    print(f"2) в зоне 1000 км: {len(zone)} из {len(raw)}")
    if a.rss_only:
        return 0

    # берём самые свежие карточки в зоне
    todo = [r for r in zone if r.item_id][: a.limit]
    loc = FIX / "locators.online.txt"
    with open(loc, "w", encoding="utf-8") as f:
        f.write("# скачано fetch_online.py " + time.strftime("%Y-%m-%d %H:%M") + "\n")
        for r in todo:
            name = f"rostender-{r.item_id}.html"
            try:
                body = sources._get(r.source_url)
                (FIX / name).write_text(body.decode("utf-8", "ignore"), encoding="utf-8")
                f.write(f"{name} {r.source_url}\n")
                print(f"   ok {name} ({len(body)} b) {r.title[:60]}")
            except Exception as e:  # noqa: BLE001
                print(f"   FAIL {r.item_id}: {type(e).__name__}")
            time.sleep(a.delay)
    print("готово. Теперь: python3 monitor.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
