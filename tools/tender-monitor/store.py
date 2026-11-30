"""SQLite-хранилище: дедупликация по номеру извещения, история заказчиков, статусы решений.

Таблицы:
  tenders      — все найденные закупки (PK: notice_number), сверху — последнее состояние
  decisions    — решения владельца из Telegram (участвуем/нет/отложить)
  awards       — история НАШИХ контрактов/участий (заполняется из реестра контрактов ЕИС
                 или вручную): ИНН заказчика, номер извещения, дата, предмет.
                 По ней работает метка «заказчик знакомый / ранее работали».
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenders (
    notice_number TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    law           TEXT,
    method        TEXT,
    customer_name TEXT,
    customer_inn  TEXT,
    nmck          REAL,
    region        TEXT,
    city          TEXT,
    distance_km   INTEGER,
    deadline      TEXT,
    doc_url       TEXT,
    source        TEXT,
    score         INTEGER,
    status        TEXT,
    payload       TEXT,           -- полный JSON карточки
    first_seen    TEXT DEFAULT (datetime('now')),
    last_seen     TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_tenders_inn ON tenders(customer_inn);
CREATE INDEX IF NOT EXISTS idx_tenders_status ON tenders(status);

CREATE TABLE IF NOT EXISTS decisions (
    notice_number TEXT PRIMARY KEY,
    decision      TEXT NOT NULL,               -- stay | skip | later
    decided_at    TEXT DEFAULT (datetime('now')),
    comment       TEXT
);

CREATE TABLE IF NOT EXISTS awards (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    notice_number TEXT,                        -- номер извещения ЕИС
    customer_inn  TEXT,
    customer_name TEXT,
    subject       TEXT,
    contract_sum  REAL,
    date          TEXT,                        -- дата заключения/участия ISO
    result        TEXT                         -- won | lost | lost_cancelled
);
CREATE INDEX IF NOT EXISTS idx_awards_inn ON awards(customer_inn);
"""


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    # -------------------------------------------------------------- tenders
    def seen(self, notice_number: str) -> bool:
        cur = self.conn.execute("SELECT 1 FROM tenders WHERE notice_number=?", (notice_number,))
        return cur.fetchone() is not None

    @staticmethod
    def dedup_key(t) -> str:
        """Ключ дедупликации: реальный номер извещения, иначе «источник:id карточки».

        РосТендер публикует малые закупки без номера ЕИС — тогда единственный стабильный
        ключ это id карточки агрегатора.
        """
        if t.notice_number and len(t.notice_number) >= 11:
            return t.notice_number
        if t.item_id:
            return f"{t.source.split('-')[0]}:{t.item_id}"
        return f"h:{abs(hash(t.title)) % 10**12}"

    def upsert(self, t) -> str:
        """'new' | 'updated'"""
        key = self.dedup_key(t)
        exists = self.seen(key)
        payload = json.dumps(t.as_json(), ensure_ascii=False)
        if exists:
            self.conn.execute(
                """UPDATE tenders SET title=?,nmck=?,deadline=?,score=?,status=?,payload=?,
                   last_seen=datetime('now') WHERE notice_number=?""",
                (t.title, t.nmck, t.deadline, t.score, t.status, payload, key))
            self.conn.commit()
            return "updated"
        self.conn.execute(
            """INSERT INTO tenders(notice_number,title,law,method,customer_name,customer_inn,nmck,region,
               city,distance_km,deadline,doc_url,source,score,status,payload)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (key, t.title, t.law, t.method, t.customer_name, t.customer_inn, t.nmck,
             t.region, t.city, t.distance_km, t.deadline, t.doc_url, t.source, t.score,
             t.status, payload))
        self.conn.commit()
        return "new"

    def set_decision(self, notice_number: str, decision: str, comment: str = "") -> None:
        assert decision in ("stay", "skip", "later")
        self.conn.execute(
            "INSERT INTO decisions(notice_number,decision,decided_at,comment) VALUES(?,?,datetime('now'),?)"
            " ON CONFLICT(notice_number) DO UPDATE SET decision=excluded.decision,"
            " decided_at=excluded.decided_at, comment=excluded.comment",
            (notice_number, decision, comment))
        self.conn.commit()

    def get_decision(self, notice_number: str) -> str | None:
        r = self.conn.execute("SELECT decision FROM decisions WHERE notice_number=?", (notice_number,)).fetchone()
        return r["decision"] if r else None

    def counts(self) -> dict:
        rows = self.conn.execute("SELECT status, COUNT(*) c FROM tenders GROUP BY status").fetchall()
        return {r["status"]: r["c"] for r in rows}

    # -------------------------------------------------------------- history
    def history(self) -> dict:
        """Агрегат для метки «заказчик знакомый»."""
        by_inn: dict[str, list[dict]] = {}
        for r in self.conn.execute("SELECT * FROM awards ORDER BY date"):
            if r["customer_inn"]:
                by_inn.setdefault(r["customer_inn"], []).append(dict(r))
        won = {r["notice_number"] for r in self.conn.execute(
            "SELECT notice_number FROM awards WHERE notice_number IS NOT NULL")}
        return {"by_inn": by_inn, "won_numbers": won}

    def add_award(self, notice_number, customer_inn, customer_name, subject, contract_sum, date, result="won"):
        self.conn.execute(
            "INSERT INTO awards(notice_number,customer_inn,customer_name,subject,contract_sum,date,result)"
            " VALUES(?,?,?,?,?,?,?)",
            (notice_number, customer_inn, customer_name, subject, contract_sum, date, result))
        self.conn.commit()

    def seed_demo_history(self) -> None:
        """ДЕМО-история для проверки метки «заказчик знакомый / ранее работали».

        ВНИМАНИЕ: записи синтетические (выдуманные ИНН/суммы) — только чтобы показать работу метки.
        Боевой режим: `python3 import_awards.py history.csv` или --from-eis (выгрузка реестра
        контрактов ЕИС по нашему ИНН поставщика). См. README.
        """
        if self.conn.execute("SELECT COUNT(*) FROM awards").fetchone()[0]:
            return
        demo = [
            # (номер извещения, ИНН заказчика, название, предмет, сумма, дата, результат)
            (None,          "4212345678", "ДЕМО: Городская поликлиника (синт.)", "ТО СКУД и видеонаблюдения, 12 объектов", 380_000, "2024-05-12", "won"),
            (None,          "4212345678", "ДЕМО: Городская поликлиника (синт.)", "Модернизация слаботочных сетей", 640_000, "2025-02-03", "won"),
            # ниже — реальный номер извещения из живого лота (карточка РосТендера от 23.11.2026),
            # чтобы продемонстрировать ветку «ранее работали: этот номер уже был у нас» / «заказчик знакомый»
            ("32616607913", "4205397499", "ДЕМО: заказчик лота 32616607913 (синт.)", "ТО видео/СКУД", 0, "2026-01-20", "won"),
        ]
        for row in demo:
            self.add_award(*row)
        with open(self.path.parent / "DEMO_HISTORY.txt", "w", encoding="utf-8") as f:
            f.write("awards наполнены ДЕМО-данными (синт. записи), см. store.py:seed_demo_history.\n")

    def close(self):
        self.conn.close()
