#!/usr/bin/env python3
"""Импорт истории наших контрактов в awards (для метки «заказчик знакомый / ранее работали»).

Форматы входа:
  python3 import_awards.py history.csv          # CSV с ';', см. history.example.csv
  python3 import_awards.py --from-eis contracts.xlsx   # XLSX выгрузки реестра контрактов ЕИС
                                                       # (колонки ищутся по заголовкам: ИНН заказчика,
                                                       #  Наименование заказчика, Предмет, Цена, Дата, Номер контракта)

CSV: customer_inn;customer_name;subject;sum_rub;date;notice_number;result
  result: won | lost | lost_cancelled (по умолчанию won)
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from store import Store  # noqa: E402


def import_csv(store: Store, path: Path) -> int:
    n = 0
    with open(path, encoding="utf-8") as f:
        for row in csv.DictReader(f, delimiter=";"):
            if not row.get("customer_inn"):
                continue
            store.add_award(
                notice_number=(row.get("notice_number") or None),
                customer_inn=row["customer_inn"].strip(),
                customer_name=(row.get("customer_name") or "").strip(),
                subject=(row.get("subject") or "").strip(),
                contract_sum=float((row.get("sum_rub") or "0").replace(" ", "").replace(",", ".") or 0),
                date=(row.get("date") or "").strip(),
                result=(row.get("result") or "won").strip(),
            )
            n += 1
    return n


def import_eis_xlsx(store: Store, path: Path) -> int:
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise SystemExit("нужен openpyxl: pip install openpyxl")
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = ws.iter_rows(values_only=True)
    header = [str(c or "").lower() for c in next(rows)]
    idx = {
        "inn": next((i for i, h in enumerate(header) if "инн заказчика" in h or ("инн" in h and "постав" not in h)), None),
        "name": next((i for i, h in enumerate(header) if "наименование заказчика" in h or "заказчик" in h), None),
        "subject": next((i for i, h in enumerate(header) if "предмет" in h or "наименование объекта" in h), None),
        "sum": next((i for i, h in enumerate(header) if "цена" in h), None),
        "date": next((i for i, h in enumerate(header) if "дата" in h), None),
        "num": next((i for i, h in enumerate(header) if "номер контракта" in h or "реестровый" in h), None),
    }
    if idx["inn"] is None:
        raise SystemExit(f"в XLSX не найдена колонка «ИНН заказчика». Заголовки: {header[:12]}")
    n = 0
    for r in rows:
        if not r or not r[idx["inn"]]:
            continue
        inn = re.sub(r"\D", "", str(r[idx["inn"]]))
        if len(inn) not in (10, 12):
            continue
        dt = str(r[idx["date"]] or "")[:10] if idx["date"] is not None else ""
        num = re.sub(r"\D", "", str(r[idx["num"]] or "")) if idx["num"] is not None else ""
        store.add_award(num or None, inn,
                        str(r[idx["name"]] or "") if idx["name"] is not None else "",
                        str(r[idx["subject"]] or "") if idx["subject"] is not None else "",
                        float(r[idx["sum"]] or 0) if idx["sum"] is not None and isinstance(r[idx["sum"]], (int, float)) else 0,
                        dt, "won")
        n += 1
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv", nargs="?", help="CSV истории")
    ap.add_argument("--from-eis", help="XLSX реестра контрактов ЕИС")
    ap.add_argument("--db", default=os.getenv("TENDER_DB", str(Path(__file__).parent / "data" / "tenders.sqlite3")))
    a = ap.parse_args()
    store = Store(a.db)
    if a.csv:
        print(f"импортировано из CSV: {import_csv(store, Path(a.csv))}")
    elif a.from_eis:
        print(f"импортировано из XLSX ЕИС: {import_eis_xlsx(store, Path(a.from_eis))}")
    else:
        ap.print_help()
    print("всего записей в awards:", store.conn.execute("SELECT COUNT(*) FROM awards").fetchone()[0])
    store.close()


if __name__ == "__main__":
    main()
