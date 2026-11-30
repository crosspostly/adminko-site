#!/usr/bin/env python3
"""Монитор закупок «Админ.Ко» — полуавтомат: источник → фильтр → скоринг → Telegram.

Запуск (из каталога проекта):
    python3 monitor.py                      # оффлайн-демо на фикстурах, dry-run Telegram
    python3 monitor.py --db data/x.sqlite3  # своя БД (по умолчанию data/tenders.sqlite3)
    python3 monitor.py --reset              # очистить БД перед прогоном (демонстрация дедупа)
    TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=... python3 monitor.py   # реальная отправка
    python3 monitor.py --poll               # обработать нажатия кнопок «участвуем/нет/отложить»
    python3 monitor.py --check-actions stay:96751207   # симулировать нажатие (для демо/тестов)

Выход:
    out/tenders.json          — все прошедшие фильтр с оценкой
    out/digest-YYYY-MM-DD.md  — сводка на день
    out/tg-dryrun-*.txt       — что ушло бы в Telegram
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

import config as C          # noqa: E402
import normalize as N       # noqa: E402
import notify               # noqa: E402
import sources              # noqa: E402
from store import Store     # noqa: E402

MSK = timezone(timedelta(hours=7))   # Кемерово — UTC+7


def now_msk() -> datetime:
    return datetime.now(MSK)


def run(args) -> int:
    db = Path(args.db)
    if args.reset and db.exists():
        db.unlink()
    store = Store(db)
    if args.seed_history:
        store.seed_demo_history()

    raw, errors = sources.load_all()
    history = store.history()

    accepted: list[N.Tender] = []
    stats = {"raw": len(raw), "skip_no_kw": 0, "skip_geo": 0, "mchs_flag": 0,
             "dup": 0, "new": 0, "updated": 0, "no_notice": 0}

    merged: dict[str, object] = {}

    def rank(r):
        """Карточка информативнее RSS-строки: номер извещения, срок, документация."""
        return (bool(r.notice_number), bool(r.deadline), len(r.dokument_files), bool(r.sum_rub))

    for r in raw:
        key = r.item_id or (r.title[:60] + "|" + r.place[:40])  # RSS и карточка: id агрегатора
        prev = merged.get(key)
        if prev is not None:
            stats["dup"] += 1
            if rank(r) > rank(prev):
                # дополняем более полную запись тем, что есть только в другой
                if not r.title or len(prev.title) > len(r.title):
                    r.title = prev.title
                if not r.place and prev.place:
                    r.place = prev.place
                if not r.region_hint and prev.region_hint:
                    r.region_hint = prev.region_hint
                if not r.sum_rub and prev.sum_rub:
                    r.sum_rub = prev.sum_rub
                merged[key] = r
            continue
        merged[key] = r

    for r in merged.values():
        t = N.to_tender(r, history)
        if t.status == "SKIP":               # только «не по теме» или «вне 1000 км»
            if "вне зоны" in " ".join(t.reasons):
                stats["skip_geo"] += 1
            else:
                stats["skip_no_kw"] += 1
            continue
        if t.mchs_hits:
            stats["mchs_flag"] += 1          # НЕ отсекаем — только помечаем «нужна лицензия МЧС»
        if not t.notice_number:
            stats["no_notice"] += 1
        stats[store.upsert(t)] += 1
        accepted.append(t)

    accepted.sort(key=lambda x: (-x.score, x.status != "GO"))
    out_dir = ROOT / "out"
    out_dir.mkdir(exist_ok=True)

    # --- JSON
    payload = {
        "generated_at": now_msk().isoformat(timespec="seconds"),
        "source_errors": errors,
        "stats": stats,
        "tenders": [t.as_json() for t in accepted],
    }
    (out_dir / "tenders.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # --- Markdown-сводка
    md = build_markdown(payload)
    day = now_msk().strftime("%Y-%m-%d")
    (out_dir / f"digest-{day}.md").write_text(md, encoding="utf-8")

    # --- Telegram
    tg = notify.TG(C.TELEGRAM_BOT_TOKEN, C.TELEGRAM_CHAT_ID)
    tenders_json = [t.as_json() for t in accepted]
    send_list = [t for t in tenders_json if t["status"] in ("GO", "MAYBE", "STOP")]
    sent = notify.send_digest(tg, send_list)
    if tg.dry:
        with open(out_dir / "tg-dryrun-latest.txt", "w", encoding="utf-8") as f:
            f.write(f"# dry-run: {len(send_list)} сообщений (TELEGRAM_BOT_TOKEN не задан)\n")
            for t in send_list:
                f.write("\n" + "=" * 70 + "\n" + notify.render_card(t) + "\n")

    # --- консоль
    # листинг всего потока (сжато) — карточки уже показаны выше как Telegram-payload
    print(f"\n=== ПОТОК (Telegram: 1 сообщение на лот) — {len(send_list)} шт. ===")
    for t in send_list:
        print(f"  [{t['status']:5}] {t['score']:3} · {t['notice_number'] or 'id ' + (t['item_id'] or '?')} · "
              f"{(t['nmck'] or 0):>10,.0f} ₽ · {t['city'] or t['region'][:22]:22} · "
              f"{t['title'][:60]}".replace(",", " "))
    print("\n=== ИТОГ ===")
    print(f"Сырых записей из источников: {stats['raw']} (ошибок разбора: {len(errors)})")
    print(f"Отсеяно по ключевым словам: {stats['skip_no_kw']}, вне зоны: {stats['skip_geo']}, дублей: {stats['dup']}")
    print(f"Лоты с лицензией МЧС (НЕ отсечены, помечены фактом): {stats['mchs_flag']}")
    print(f"Без номера извещения (малая закупка/скрыт): {stats['no_notice']}")
    print(f"В выдачу: {len(accepted)}; Telegram: {'DRY-RUN (stdout/out/tg-dryrun-latest.txt)' if tg.dry else 'отправлено ' + str(len(sent))}")
    print(f"В БД({db}): {store.counts()}")

    if args.check_actions:
        for spec in args.check_actions:
            decision, num = spec.split(":", 1)
            # в демо нажимаем по id карточки источника (малые закупки без номера ЕИС)
            keys = [num, f"rostender:{num}"] if store.get_decision(num) is None else [num]
            row = None
            for k in keys:
                row = store.conn.execute("SELECT notice_number,payload FROM tenders WHERE notice_number=? OR payload LIKE ?",
                                         (k, f'%"item_id": "{num}"%')).fetchone()
                if row:
                    num = row["notice_number"]
                    break
            store.set_decision(num, decision, "cli-demo")
            if row:
                t = json.loads(row["payload"])
                print("\n--- нажатие '" + notify.D_TO_RU[decision] + "' по лоту " + num + " ---")
                print(notify.render_checklist(t, decision))
            else:
                print(f"  ! лот {num} не найден в БД")
    store.close()
    return 0


def build_markdown(p: dict) -> str:
    d = datetime.fromisoformat(p["generated_at"])
    st = p["stats"]
    by = {"GO": [], "MAYBE": [], "STOP": []}
    for t in p["tenders"]:
        by.setdefault(t["status"], []).append(t)
    L = [f"# Закупки Админ.Ко — {d:%d.%m.%Y}", ""]
    L.append(f"Источников отработано: RSS РосТендера + {st['raw']} сырых записей; "
             f"дублей отсеяно {st['dup']}; вне зоны {st['skip_geo']}; не по теме {st['skip_no_kw']}.")
    L.append("")
    counts = ", ".join(f"{k}: {len(v)}" for k, v in by.items() if v)
    L.append(f"**Итого: {counts}**")
    L.append("")
    for status, head in (("GO", "🟢 Идём"), ("MAYBE", "🟡 Может быть"), ("STOP", "🔴 Стоп")):
        if not by[status]:
            continue
        L.append(f"## {head}")
        L.append("| Скор | № | Предмет | НМЦК | Регион | Срок | Флаги |")
        L.append("|---|---|---|---|---|---|---|")
        for t in by[status]:
            nmck = f"{t['nmck']:,.0f} ₽".replace(",", " ") if t["nmck"] else "—"
            flags = "; ".join(t["flags"])[:120] if t["flags"] else ""
            L.append(f"| {t['score']} | {t['notice_number']} | {t['title'][:70]} | {nmck} | "
                     f"{t['region'][:20]}{(' / ' + t['city']) if t['city'] else ''} | {t['deadline'] or '—'} | {flags} |")
        L.append("")
    L.append("## Легенда")
    L.append("• 🟢 приоритет / 🟡 посмотреть — сортировка по скору релевантности (тема + зона + тип работ).")
    L.append("• «Потребуется» — факт о лицензиях/СРО/обеспечении; лот не исключается, решает владелец.")
    L.append("• Предложение (брать самому / субподряд / пропустить) — подсказка, не автоматический отбор.")
    L.append("• Метки «заказчик знакомый / ранее работали» — по истории `awards` (ИНН + номер извещения).")
    L.append("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.getenv("TENDER_DB", str(ROOT / "data" / "tenders.sqlite3")))
    ap.add_argument("--reset", action="store_true", help="удалить БД перед прогоном")
    ap.add_argument("--seed-history", action="store_true", default=True,
                    help="заполнить awards демо-историей, если пусто")
    ap.add_argument("--poll", action="store_true", help="обработать нажатия в Telegram")
    ap.add_argument("--check-actions", nargs="*", help="симулировать нажатия: stay:96751207 skip:96925305")
    args = ap.parse_args()
    if args.poll:
        from notify import TG, poll_updates
        tg = TG(C.TELEGRAM_BOT_TOKEN, C.TELEGRAM_CHAT_ID)
        store = Store(args.db)
        ev = poll_updates(tg, store)
        print(("dry-run: нет токена, опрос Telegram пропущен" if tg.dry else f"обработано нажатий: {len(ev)}"))
        store.close()
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
