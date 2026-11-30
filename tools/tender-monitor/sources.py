"""Загрузка тендеров из публичных источников.

Источники (проверено curl-ом из контейнера 2026-11-30):
  * rss   — РосТендер RSS-лента отрасли «проектирование, монтаж и обслуживание
            сигнализации, пожароохранных, контрольно-пропускных систем и оборудования»
            (https://rostender.info/rss-branch-182.xml). Отдаёт ~900 записей,
            последнюю неделю, без ИНН заказчика и без точного номера ЕИС.
  * html  — карточка РосТендера (номер закупки, цена, срок, место поставки, файлы).
  * bt    — goszakaz.bt.su / kemerov.bt.su (BiCoTender): номер, тип, сумма, регион, файлы.
  * rutend— rutend.ru (Русский Тендер): закон, цена, адрес.
  * eis   — zakupki.gov.ru: ИЗ ЭТОГО КОНТЕЙНЕРА НЕДОСТУПЕН (TCP timeout),
            поэтому в демо используется только сохранённое HTML-извещение-фикстура,
            если она есть в fixtures/eis/.

Все загрузчики принимают путь локального файла. Живой fetch — через --online,
с задержкой между запросами (политика вежливости к чужим сайтам).
"""
from __future__ import annotations

import gzip
import html
import json
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, asdict
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +https://adminko.ru/bot)"  # РосТендер отдаёт страницы Googlebot-у
FIXTURES = Path(__file__).parent / "fixtures"


@dataclass
class RawTender:
    """Сырая запись из источника, до нормализации."""
    source: str                    # rss | rostender | bt | rutend | eis
    source_url: str
    title: str
    sum_rub: float | None = None
    region_hint: str = ""          # «Кемеровская область», «Кемерово»…
    place: str = ""                # адрес/места поставки строкой
    deadline: str = ""             # ISO или DD.MM.YYYY
    published: str = ""
    law: str = ""                  # 44-ФЗ / 223-ФЗ / коммерческая
    method: str = ""               # способ закупки
    customer_name: str = ""
    customer_inn: str = ""
    notice_number: str = ""        # номер извещения ЕИС / № закупки
    dokument_files: list = field(default_factory=list)  # имена файлов документации
    ekis_link: str = ""
    item_id: str = ""              # внутренний id карточки агрегатора (например, 96951207)


# ------------------------------------------------------------------ утилиты
def _get(url: str, timeout: int = 25) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept-Language": "ru-RU,ru;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
        return data


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore")


def _text(h: str) -> str:
    h = re.sub(r"<script.*?</script>", " ", h, flags=re.S)
    h = re.sub(r"<style.*?</style>", " ", h, flags=re.S)
    h = re.sub(r"<[^>]+>", " ", h)
    h = html.unescape(h)
    return re.sub(r"\s+", " ", h).replace("\xa0", " ").strip()


def parse_money(s: str) -> float | None:
    """'2 280 000 ₽' / '819 867.95 RUB' / '9 215 270 руб.' -> float"""
    if not s:
        return None
    m = re.search(r"([\d][\d\s\u00a0]*(?:[.,]\d{1,2})?)", s)
    if not m:
        return None
    num = m.group(1).replace("\u00a0", "").replace(" ", "").replace(",", ".")
    try:
        return float(num)
    except ValueError:
        return None


def ddmm_to_iso(s: str) -> str:
    """'23.11.26' -> '2026-11-23'; '27.11.2026 11:00' -> '2026-11-27 11:00'"""
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{2,4})(?:\s+(\d{2}:\d{2}))?", s)
    if not m:
        return ""
    d, mo, y, t = m.groups()
    y = y if len(y) == 4 else "20" + y
    return f"{y}-{mo}-{d}" + (f" {t}" if t else "")


# ------------------------------------------------------------------ РосТендер RSS
def load_rostender_rss(path: Path, source_url: str | None = None) -> list[RawTender]:
    """RSS-лента одной отрасли РосТендера. Формат: <item><title>,<description>,<pubDate>,<link>."""
    xml_text = _read(path)
    root = ET.fromstring(xml_text)
    out: list[RawTender] = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        desc = (item.findtext("description") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        desc_txt = _text(desc)                       # «Предмет тендера: X; Место поставки: Y; Цена: N руб.»
        subject = ""
        place = ""
        price = None
        for part in re.split(r"; ?", desc_txt):
            low = part.lower()
            if low.startswith("предмет тендера:"):
                subject = part.split(":", 1)[1].strip()
            elif low.startswith("место поставки:"):
                place = part.split(":", 1)[1].strip()
            elif low.startswith("цена:"):
                price = parse_money(part)
        # предмет: иногда в title «…», иногда обрезка — берём description
        subject = subject or title
        region_hint = ""
        if "/region/" in link:
            region_hint = link.split("/region/")[1].split("/")[0].replace("-", " ")
        iid = ""
        m = re.search(r"/(\d{8})-tender-", link)
        if m:
            iid = m.group(1)
        out.append(RawTender(
            source="rostender-rss",
            source_url=link or (source_url or ""),
            title=subject,
            sum_rub=price,
            region_hint=region_hint,
            place=place,
            published=pub,
            item_id=iid,
        ))
    return out


# ------------------------------------------------------------------ РосТендер карточка
def parse_rostender_card(path: Path, url: str) -> RawTender:
    h = _read(path)
    t = _text(h)
    title = re.search(r"Тендер: (.+?) (?:Приём заявок|Закупка завершена|Начальная цена)", t)
    tit = re.search(r"<title>(.*?)</title>", h, flags=re.S)
    tit2 = None
    if tit:
        tit2 = html.unescape(tit.group(1)).split("|")[0].strip()
        tit2 = re.sub(r"^Тендер на\s+", "", tit2)
    # ГЛАВНОЕ ПОЛЕ КАРТОЧКИ: «Тендер:» часто обрезан («…пожарной сигнализации (ОПС)»), поэтому
    # полный <title> (og-like, до «| Город | Закупка: N |») длиннее и точнее — берём его.
    title_str = max([x for x in ((title.group(1) if title else ""), tit2 or "")], key=len)
    # номер закупки: «Тендер №96751207 от 23.11.26 32616607913 — Оказание услуг…»
    num = re.search(r"Тендер №(\d+)\s*от\s*(\d{2}\.\d{2}\.\d{2})", t)
    # номер закупки в карточке РосТендера — 11–20 знаков («Закупка: 32616607913», «0851100001926000768»)
    eis = re.search(r"Закупка:\s*(\d{11,20})", t)
    if eis is None:
        eis = re.search(re.escape(num.group(1)) + r"\s+(\d{11,20})\b", t) if num else None
    if eis:
        m2 = re.search(re.escape(eis.group(1)) + r"\s+[—-]\s*(.+?)\s+Кемеровской области\.?", t)
        if m2:
            title_str = m2.group(1).strip()
    price = re.search(r"Начальная цена\s+([\d\s\u00a0]+)₽", t)
    deadline = re.search(r"Окончание \(МСК\)\s+(\d{2}\.\d{2}\.\d{4}(?:\s+\d{2}:\d{2})?)", t)
    place = re.search(r"Место поставки\s+(.+?)\s+Организатор закупки", t)
    method = re.search(r"Способ размещения\s+(.+?)\s+(?:Ссылки на источники|Подача заявок|Отрасль)", t)
    files = re.findall(r'"extension":"(\w+)"', h)
    return RawTender(
        source="rostender-card",
        source_url=url,
        title=title_str,
        sum_rub=parse_money(price.group(1)) if price else None,
        region_hint="",
        place=(place.group(1)[:400] if place else ""),
        deadline=ddmm_to_iso(deadline.group(1)) if deadline else "",
        published=ddmm_to_iso(num.group(2)) if num else "",
        method=clean_method(method.group(1) if method else ""),
        notice_number=(eis.group(1) if eis else (num.group(1) if num else "")),
        dokument_files=sorted(set(files)),
        item_id=(num.group(1) if num else ""),
    )


def clean_method(s: str) -> str:
    """«Запросы котировок и предложений Запрос котировок в электронной форме» -> «Запрос котировок в электронной форме»"""
    s = re.sub(r"\s+", " ", s or "").strip()
    for pref in ("Запросы котировок и предложений ", "Аукционы ", "Конкурсы "):
        if s.startswith(pref):
            s = s[len(pref):]
    return s


# ------------------------------------------------------------------ BiCoTender (bt.su)
def parse_bt_card(path: Path, url: str) -> RawTender:
    h = _read(path)
    t = _text(h)
    m = re.search(r"Тендер №(\d+):\s*(.+?)\s*;?\s*\n?.*?Начало показа:\s*(\d{2}\.\d{2}\.\d{4}).*?Окончание:\s*(\d{2}\.\d{2}\.\d{4}).*?Тип:\s*(.+?)\s*Отрасль:", t)
    title = ""
    if m:
        title = m.group(2)
    else:
        title = (re.search(r"Тендер №\d+:\s*(.+?)\s*;", t) or [None, ""])[1] if re.search(r"Тендер №\d+:\s*(.+?)\s*;", t) else ""
    num = re.search(r"Тендер №(\d+)", t)
    region = re.search(r"Регион:\s*(.+?)\s*Сумма контракта", t)
    price = re.search(r"Сумма контракта:\s*([\d\s.,]+)\s*(RUB|руб)", t)
    eis = re.search(r"(\d{17,20})\s*[—;]", t)
    files = re.findall(r"([\w\-.() ]{3,80}\.(?:pdf|docx?|xlsx?|rar|zip|7z))", t)
    return RawTender(
        source="bt",
        source_url=url,
        title=title.strip(),
        sum_rub=parse_money(price.group(1)) if price else None,
        region_hint=(region.group(1) if region else ""),
        place=(region.group(1) if region else ""),
        deadline=ddmm_to_iso(m.group(4)) if m else "",
        published=ddmm_to_iso(m.group(3)) if m else "",
        method=(m.group(5) if m else ""),
        notice_number=(eis.group(1) if eis else (num.group(1) if num else "")),
        dokument_files=[f.strip() for f in files if not f.lower().endswith((".js", ".css"))][:20],
    )


# ------------------------------------------------------------------ Русский Тендер
def parse_rutend_card(path: Path, url: str) -> RawTender:
    t = _text(_read(path))
    num = re.search(r"Тендер №(\d+)", t)
    law = re.search(r"№\s*(44|223|615)-?ФЗ", t)
    price = re.search(r"(\d[\d\s\u00a0]+)\s*руб", t)
    deal = re.search(r"Закупка завершена|Приём заявок", t)
    title = re.search(r"Тендер №\d+\s*(?:№\s*\d+-ФЗ)?\s*(?:Закупка завершена)?\s*[\d\s\u00a0]*\s*руб\.?\s*руб\.?\s*(.+?)\s*-\s*Тендер №", t)
    addr = re.search(r"Тендер №\d+\s+(?:№\s*\d+-ФЗ\s+)?(?:Закупка завершена|Приём заявок)\s+[\d\s\u00a0]+руб\.?\s*руб\.?\s+.+?\s+-\s+Тендер №\d+\s+(.+?)\s+Схема оплаты", t)
    deadline = re.search(r"Окончание подачи заявок\s+(\d{1,2}\s+[а-я]+\s+\d{4})", t)
    return RawTender(
        source="rutend",
        source_url=url,
        title=(title.group(1).strip() if title else ""),
        sum_rub=parse_money(price.group(1)) if price else None,
        place=(addr.group(1) if addr else ""),
        deadline=(deadline.group(1) if deadline else ""),
        law=(f"{law.group(1)}-ФЗ" if law else ""),
        notice_number=(num.group(1) if num else ""),
    )


# ------------------------------------------------------------------ ЕИС HTTP-фикстура
def parse_eis_notice_html(path: Path, url: str) -> RawTender:
    """Сохранившаяся HTML-страница/выгрузка извещения ЕИС (как на printForm/движках-зеркалах).
    Парсим то, что реально встречается в выдаче ЕИС: regNumber, НМЦК, ИКЗ, регион, срок."""
    t = _text(_read(path))
    reg = re.search(r"(?:№\s*|regNumber=)(\d{17,20})", t)
    price = re.search(r"Начальная \(максимальная\) цена контракта:\s*([\d\s\u00a0,.]+)", t)
    region = re.search(r"Регион:\s*(.+?)\s+(?:Информация|Открытые|Начальная)", t)
    title = re.search(r"Наименование объекта закупки:\s*(.+?)\s+(?:Регион|Дата|Размещение)", t)
    cust = re.search(r"Сведения о заказчике:\s*([^;]+);\s*ИНН\s*(\d{10,12})", t)
    deadline = re.search(r"Дата и время окончания срока подачи заявок:\s*([\d.]+\s+[\d:]+)", t)
    return RawTender(
        source="eis",
        source_url=url,
        title=(title.group(1) if title else (re.search(r"(.{10,200})\s+№\s*\d{17,20}", t) or [None, ""])[1]),
        sum_rub=parse_money(price.group(1)) if price else None,
        region_hint=(region.group(1) if region else ""),
        deadline=(deadline.group(1) if deadline else ""),
        customer_name=(cust.group(1) if cust else ""),
        customer_inn=(cust.group(2) if cust else ""),
        notice_number=(reg.group(1) if reg else ""),
    )


# ------------------------------------------------------------------ загрузка набора
SOURCES = {
    # извещениe / карточка -> загрузчик
    "rostender-rss": {
        "glob": "rostender-rss-branch-182.xml",
        "url": "https://rostender.info/rss-branch-182.xml",
        "fn": lambda p, u: load_rostender_rss(p, u),
    },
    "rostender-card": {
        "glob": "rostender-*.html",
        "url": "",
        "fn": parse_rostender_card,
    },
    "bt": {"glob": "bt-*.html", "url": "", "fn": parse_bt_card},
    "rutend": {"glob": "rutend-*.html", "url": "", "fn": parse_rutend_card},
    "eis": {"glob": "eis-*.html", "url": "", "fn": parse_eis_notice_html},
}


def load_locators(path: Path) -> dict[str, str]:
    """fixtures/locators.txt: «<файл> <url>» — откуда реально скачана фикстура."""
    out: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) == 2:
                out[parts[0]] = parts[1]
    return out


def load_all(fixtures_dir: Path = FIXTURES) -> tuple[list[RawTender], list[str]]:
    """Читает все фикстуры и возвращает (сырые тендеры, список ошибок по файлам)."""
    out: list[RawTender] = []
    errors: list[str] = []
    locators = load_locators(fixtures_dir / "locators.txt")
    locators.update(load_locators(fixtures_dir / "locators.online.txt"))  # свежие > ручные
    rss = fixtures_dir / SOURCES["rostender-rss"]["glob"]
    if rss.exists():
        try:
            out.extend(load_rostender_rss(rss, SOURCES["rostender-rss"]["url"]))
        except Exception as e:  # noqa: BLE001
            errors.append(f"{rss.name}: {type(e).__name__}: {e}")
    for src in ("rostender-card", "bt", "rutend", "eis"):
        for p in sorted(fixtures_dir.glob(SOURCES[src]["glob"])):
            if "category" in p.name or "rss" in p.name:
                continue  # это ленточные/категорийные страницы, не карточки
            # текстовые карточки ближайшего родства — только своим парсером
            try:
                url = locators.get(p.name, "")
                if src == "rostender-card":
                    t = parse_rostender_card(p, url)
                else:
                    t = SOURCES[src]["fn"](p, url)
                if t.title:
                    out.append(t)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{p.name}: {type(e).__name__}: {e}")
    return out, errors


def fetch_online(urls: list[str], out_dir: Path, delay: float = 2.0) -> list[str]:
    """Консервативная онлайн-загрузка: по одному URL, задержка, сохраняем HTML рядом с фикстурами."""
    out_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    for u in urls:
        try:
            data = _get(u)
            name = re.sub(r"[^a-zA-Z0-9._-]+", "_", u.split("/")[-1]) or "page.html"
            (out_dir / name).write_bytes(data)
            saved.append(name)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            saved.append(f"FAIL {u}: {type(e).__name__}")
        time.sleep(delay)  # вежливость
    return saved


if __name__ == "__main__":  # быстрая проверка парсеров
    raw, errs = load_all()
    print(f"Сырых записей: {len(raw)}; ошибок разбора: {len(errs)}")
    for e in errs:
        print("  !", e)
    for r in raw[:3]:
        print(json.dumps(asdict(r), ensure_ascii=False)[:300])
