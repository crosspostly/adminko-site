"""Telegram: отправка в канал с inline-кнопками и обработка «участвуем / нет / отложить».

Два сценария:
  1) send_digest(tg, tenders) — открывает день: по 1 сообщению на лот с кнопками.
  2) poll_updates(tg, store)   — long-polling: нажатия кнопок пишутся в decisions
     и ответным сообщением показывается чек-лист документов по лоту.

Без TELEGRAM_BOT_TOKEN — dry-run: рендерим текст в stdout как настоящий payload.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request

API = "https://api.telegram.org/bot{token}/{method}"

D_LABELS = {"stay": "✅ Берём", "skip": "❌ Нет", "later": "🕓 Позже"}
D_TO_RU = {"stay": "берём", "skip": "нет", "later": "позже"}


class TG:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = chat_id
        self.dry = not bool(token)

    def call(self, method: str, payload: dict) -> dict:
        if self.dry:
            return {"dry_run": True, "method": method, "payload": payload}
        data = urllib.parse.urlencode(payload, doseq=True).encode()
        req = urllib.request.Request(API.format(token=self.token, method=method), data=data,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())

    def send(self, text: str, reply_markup: dict | None = None, parse_mode: str = "HTML") -> dict:
        p = {"chat_id": self.chat_id, "text": text, "parse_mode": parse_mode,
             "disable_web_page_preview": "true"}
        if reply_markup:
            p["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        return self.call("sendMessage", p)

    def answer_callback(self, cb_id: str, text: str) -> dict:
        return self.call("answerCallbackQuery", {"callback_query_id": cb_id, "text": text, "show_alert": "false"})


# ------------------------------------------------------------------ рендер
def fmt_money(v) -> str:
    if not v:
        return "не указана"
    return f"{v:,.0f} ₽".replace(",", " ")


def render_card(t: dict) -> str:
    s = t["score"]
    badge = {"GO": "🟢 приоритет", "MAYBE": "🟡 посмотреть"}.get(t["status"], "⚪")
    one_line = shorten(t["title"], 140)
    lines = [
        f"<b>{badge} · скор {s}</b>",
        (f"<b>№ {escape(t['notice_number'])}</b> · {escape(t['law'])}" if t["notice_number"]
         else f"<b>№ не опубликован</b> (id источника {escape(t['item_id'] or '—')}) · {escape(t['law'])}"),
        f"👤 Заказчик: {escape(t['customer_name'] or 'скрыт в источнике')}" +
        (f" · ИНН {t['customer_inn']}" if t["customer_inn"] else ""),
        f"📦 {escape(one_line)}",
        f"💰 {fmt_money(t['nmck'])}",
        f"⏳ подача до: {escape(t['deadline'] or 'не указан (уточнить в ЕИС)')}",
        f"📍 {escape(t['region'] or '—')}" + (f", {escape(t['city'])}" if t["city"] else "") +
        (f" · {t['distance_km']} км" + (f"–{t['far_km']} км" if (t.get('far_km') or 0) > (t['distance_km'] or 0) else "")
         if t["distance_km"] is not None else ""),
        f"🧾 Потребуется: {escape('; '.join(t['requirements']))[:600]}",
    ]
    if t["flags"]:
        lines.append("🏷 " + escape("; ".join(t["flags"]))[:300])
    lines.append(f"🧭 Предложение: <b>{escape(t['recommendation'])}</b> — {escape(t['recommendation_why'])[:250]}")
    lines += [f"🔗 {escape(u)}" for u in links(t)][:2]
    return "\n".join(lines)


def links(t: dict) -> list[str]:
    """Ссылка на источник + прямая ссылка на извещение в ЕИС, если номер известен."""
    out = []
    if t.get("notice_url"):
        out.append(t["notice_url"])
    elif t.get("doc_url"):
        out.append(t["doc_url"])
    if t.get("notice_number") and "zakupki.gov.ru" not in (t.get("notice_url") or "") \
            and re.match(r"^\d{11,20}$", t["notice_number"]):
        out.append(f"https://zakupki.gov.ru/epz/order/notice/printForm/view.html?regNumber={t['notice_number']}")
    return out


def shorten(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", (s or "")).strip()
    if len(s) <= n:
        return s
    cut = s[:n].rsplit(" ", 1)[0]
    return cut + "…"


def escape(s: str) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def render_checklist(t: dict, decision: str) -> str:
    head = f"📋 Чек-лист по лоту № {t['notice_number']} ({D_TO_RU.get(decision, decision)})"
    items = "\n".join(f"☐ {escape(i)}" for i in t["checklist"])
    return f"{head}\n{escape(t['title'])[:200]}\n\n{items}"


def keyboard(notice_number: str) -> dict:
    return {"inline_keyboard": [[
        {"text": D_LABELS["stay"], "callback_data": f"d:stay:{notice_number}"},
        {"text": D_LABELS["skip"], "callback_data": f"d:skip:{notice_number}"},
        {"text": D_LABELS["later"], "callback_data": f"d:later:{notice_number}"},
    ]]}


def send_digest(tg: TG, tenders: list[dict]) -> list[dict]:
    out = []
    for t in tenders:
        text = render_card(t)
        kb = keyboard(t["notice_number"]) if t["status"] in ("GO", "MAYBE", "STOP") else None
        res = tg.send(text, kb)
        if tg.dry:
            print("\n--- DRY-RUN telegram sendMessage ---")
            print(text)
            if kb:
                print("keyboard:", json.dumps(kb, ensure_ascii=False))
        out.append({"notice_number": t["notice_number"], "sent": res})
    return out


def poll_updates(tg: TG, store, tenders_by_num: dict | None = None, once: bool = True) -> list[dict]:
    """Long-polling обновлений. Возвращает список обработанных нажатий."""
    tenders_by_num = tenders_by_num or {}
    res = tg.call("getUpdates", {"timeout": 0, "allowed_updates": json.dumps(["callback_query"])})
    handled = []
    if tg.dry:
        return handled
    for upd in res.get("result", []):
        cb = upd.get("callback_query")
        if not cb:
            continue
        data = cb.get("data", "")
        if not data.startswith("d:"):
            continue
        _, decision, num = data.split(":", 2)
        if decision not in D_LABELS:
            continue
        store.set_decision(num, decision, cb.get("from", {}).get("username", ""))
        tg.answer_callback(cb["id"], D_LABELS[decision])
        t = tenders_by_num.get(num)
        if t is None:
            row = store.conn.execute("SELECT payload FROM tenders WHERE notice_number=?", (num,)).fetchone()
            t = json.loads(row["payload"]) if row else None
        if t and decision in ("stay", "later"):
            tg.send(render_checklist(t, decision))
            tg.call("editMessageReplyMarkup", {"chat_id": cb["message"]["chat"]["id"],
                                               "message_id": cb["message"]["message_id"],
                                               "reply_markup": json.dumps({"inline_keyboard": []})})
        handled.append({"notice_number": num, "decision": decision})
    if once:
        return handled
    return handled


if __name__ == "__main__":  # проверка рендера без сети
    demo = {"notice_number": "0000000000000000000", "title": "Тест", "law": "44-ФЗ", "method": "Аукцион",
            "nmck": 500000, "region": "Кемеровская область - Кузбасс", "city": "Кемерово", "distance_km": 0,
            "deadline": "2026-12-01", "customer_name": "X", "customer_inn": "", "source": "test",
            "notice_url": "https://example", "score": 80, "status": "GO", "reasons": ["тест"], "flags": [],
            "checklist": ["доверенность"]}
    print(render_card(demo))
