"""Нормализация, фильтр релевантности, дедупликация, информационные факты и предложение.

Логика (итоговая вводная владельца):
  * ФИЛЬТР — только релевантность: тематика + регион в зоне 1000 км. Лоты с пожаркой
    и прочими «сложными» требованиями НЕ отсекаются, а идут в поток с фактами.
  * Каждая карточка содержит факты: нужна ли лицензия МЧС, СРО, обеспечение; и строку
    «Предложение»: брать самому / субподряд / пропустить — БЕЗ автоматического исключения.
  * Метки «заказчик знакомый / ранее работали» — по ИНН заказчика и номеру извещения
    из накопленной истории (SQLite, таблица awards).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, asdict

import config as C


# ------------------------------------------------------------------ гео
def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    R = 6371.0
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


CITY_INDEX = {c["name"].lower().replace("ё", "е"): c for c in C.CITIES}
CITY_NAMES_BY_LEN = sorted(CITY_INDEX, key=len, reverse=True)


def norm(s: str) -> str:
    return (s or "").lower().replace("ё", "е").replace("\u00a0", " ")


def city_in_text(text: str) -> dict | None:
    t = norm(text)
    for name in CITY_NAMES_BY_LEN:
        if name in t:
            return CITY_INDEX[name]
    return None


def region_from_text(text: str) -> str:
    t = norm(text)
    for key, val in C.REGION_NAME_MAP.items():
        if key in t:
            return val
    return ""


def geo(place: str, region_hint: str, title: str) -> dict:
    """Город, регион, км от Кемерова.

    nearest_km — километры до БЛИЖАЙШЕГО объекта поставки из списка (объекты в зоне),
    far_km — до самого дальнего. Лот в зоне считается по ближайшему.
    """
    region = region_from_text(place) or region_from_text(region_hint) or region_from_text(title)
    city = city_in_text(place) or city_in_text(region_hint) or city_in_text(title)
    if not region and city:
        region = city["region"]

    kms = []
    if place:
        p = norm(place)

        def _matches(alias: str) -> bool:
            if alias in ("кемерово", "томск", "омск", "курган"):
                return re.search(alias, p) is not None        # короткие корни только целиком
            return alias in p
        for alias, c in CITY_INDEX.items():
            if _matches(alias):
                kms.append(round(haversine_km(C.KEMEROVO, (c["lat"], c["lon"]))))
    if not kms and city:
        kms.append(round(haversine_km(C.KEMEROVO, (city["lat"], city["lon"]))))
    if not kms and region:
        cand = [c for c in C.CITIES if c["region"] == region]
        if cand:
            kms = [round(haversine_km(C.KEMEROVO, (c["lat"], c["lon"]))) for c in cand]
    if kms:
        near = min(kms)
        far = max(kms)
        # город показываем ближайший к Кемерову из найденных, а не первый по алфавиту
        if kms.count(0) or (city and haversine_km(C.KEMEROVO, (city["lat"], city["lon"])) == near):
            city_name = city["name"] if city else ""
        else:
            match = [c for a, c in CITY_INDEX.items() if a in norm(place)]
            city_name = min(match, key=lambda c: haversine_km(C.KEMEROVO, (c["lat"], c["lon"])))["name"] if match else (city["name"] if city else "")
        return {"city": city_name, "region": region, "distance_km": near, "far_km": far}
    return {"city": "", "region": "", "distance_km": None, "far_km": None}


def keyword_hits(text: str, words: list[str]) -> list[str]:
    t = norm(text)
    return [w for w in words if w in t]


# ------------------------------------------------------------------ модель
@dataclass
class Tender:
    notice_number: str
    title: str
    law: str
    method: str
    customer_name: str
    customer_inn: str
    nmck: float | None
    okpd2: str
    region: str
    city: str
    distance_km: int | None
    far_km: int | None
    deadline: str
    doc_url: str
    notice_url: str
    files: list
    source: str
    # результаты анализа
    matched_keywords: list = field(default_factory=list)
    mchs_hits: list = field(default_factory=list)
    is_to: bool = False              # техническое обслуживание
    is_montage: bool = False         # монтаж / установка / поставка с монтажом
    score: int = 0
    status: str = ""                 # GO | MAYBE (SKIP — вне темы/зоны, в выдачу не идёт)
    reasons: list = field(default_factory=list)
    flags: list = field(default_factory=list)   # «заказчик знакомый», «ранее работали»…
    requirements: list = field(default_factory=list)  # ФАКТЫ: лицензия МЧС, СРО, обеспечение
    recommendation: str = ""         # «брать самому» / «субподряд» / «пропустить»
    recommendation_why: str = ""
    item_id: str = ""                # как найти лот на сайте-источнике (id карточки агрегатора)
    has_notice_number: bool = False  # есть ли реальный номер извещения ЕИС/ЭТП
    checklist: list = field(default_factory=list)

    def as_json(self) -> dict:
        return asdict(self)


TO_MARKERS = ["техническ обслуживан", "техобслуживан", "абонентск обслуживан", "то систем",
              "обслуживан системы", "обслуживан оборудован", "регламентн", "сервисн обслуживан",
              "мониторинг систем", "ремонт систем"]
MONTAGE_MARKERS = ["монтаж", "установк", "пусконаладк", "дооборудован", "оснащен", "замен",
                   "поставка и", "строительн"]


# ------------------------------------------------------------------ разбор и оценка
def to_tender(raw, history: dict) -> Tender:
    title = raw.title or ""
    g = geo(raw.place, raw.region_hint, title)
    nt = norm(title + " " + (raw.place or ""))   # место поставки тоже кириллица, регистр уже нормирован
    nt_title = norm(title)
    fam = keyword_hits(title, C.POSITIVE_KEYWORDS)
    # «пожарн» в «охранно-пожарной сигнализации (ОПС)» — нормально; ловим и в месте поставки/описании
    mchs = keyword_hits(title + " " + (raw.place or ""), C.MCHS_KEYWORDS)
    is_to = any(m in nt_title for m in TO_MARKERS)
    is_montage = any(m in nt_title for m in MONTAGE_MARKERS) and not is_to
    t = Tender(
        notice_number=(raw.notice_number or ""),
        title=title,
        law=detect_law(raw),
        method=raw.method,
        customer_name=raw.customer_name,
        customer_inn=raw.customer_inn,
        nmck=raw.sum_rub if (raw.sum_rub or 0) > 0 else None,
        okpd2="",
        region=g["region"],
        city=g["city"],
        distance_km=g["distance_km"],
        far_km=g["far_km"],
        deadline=raw.deadline,
        doc_url=raw.source_url,
        notice_url=link_to_notice(raw),
        files=raw.dokument_files,
        source=raw.source,
        matched_keywords=fam,
        mchs_hits=mchs,
        is_to=is_to,
        is_montage=is_montage,
        item_id=raw.item_id or "",
        has_notice_number=bool(re.match(r"^\d{11,20}$", raw.notice_number or "")),
    )
    t.score, t.status, t.reasons = relevance(t)
    t.requirements = requirements(t)
    mark_history(t, history)
    t.recommendation, t.recommendation_why = recommend(t)
    t.checklist = build_checklist(t)
    return t


def detect_law(raw) -> str:
    if raw.law:
        return raw.law
    n = raw.notice_number or ""
    if re.match(r"^0?3\d{15,18}$", n):     # 033… / 03… — 44-ФЗ, закупки малого объёма
        return "44-ФЗ (ЗМО)"
    if re.match(r"^08\d{15,18}$", n):     # 08… — 44-ФЗ, открытая процедура ЭТП
        return "44-ФЗ"
    if re.match(r"^\d{11,20}$", n):        # 223-ФЗ / ЭТП: номер 11–20 знаков
        return "223-ФЗ / ЭТП"
    return "малая закупка (номер не опубликован)"


def link_to_notice(raw) -> str:
    n = raw.notice_number or ""
    # прямую ссылку на ЕИС даём только для номеров извещений 44-ФЗ/223-ФЗ (18–20 знаков);
    # 11–15-значные номера РосТендера — это id карточки на его же сайте, а не ЕИС
    if re.match(r"^\d{17,20}$", n):
        return f"https://zakupki.gov.ru/epz/order/notice/printForm/view.html?regNumber={n}"
    return raw.source_url


def mchs_topic(t: Tender) -> list[str]:
    return ["охранная/пожарная сигнализация (ОПС)"] if t.mchs_hits else []


def relevance(t: Tender) -> tuple[int, str, list[str]]:
    """Только релевантность (тема + зона). Нет ни темы, ни зоны => SKIP."""
    score_ = 0
    reasons: list[str] = []
    km = t.distance_km
    in_kem = t.region == "Кемеровская область - Кузбасс"
    in_zone = km is not None and km <= C.MAX_DISTANCE_KM
    if not t.matched_keywords:
        # лот с пожаркой/ОПС идёт в поток даже без наших слов: это тот же рынок,
        # владелец решает вручную (субподряд/партнёр с лицензией)
        if t.mchs_hits:
            t.matched_keywords = mchs_topic(t)
            score_ += C.SCORE_RULES["keyword_hit"] // 2
        else:
            return 0, "SKIP", ["нет ключевых слов тематики"]
    if not in_kem and not in_zone:
        return 0, "SKIP", ["вне зоны 1000 км"]

    score_ += min(len(t.matched_keywords), 2) * (C.SCORE_RULES["keyword_hit"] // 2)
    reasons.append(f"тема: {', '.join(t.matched_keywords)}")
    if t.is_to:
        score_ += C.SCORE_RULES["to"]
    elif t.is_montage:
        score_ += C.SCORE_RULES["montage"]
    score_ += C.SCORE_RULES["region_kem"] if in_kem else C.SCORE_RULES["region_zone"]
    reasons.append(f"зона: {t.region or '?'}{(', ' + t.city) if t.city else ''} ({km} км)")

    # приоритет владельца: ТО видеонаблюдения/СКУД/СКС/ИТ — выше, чем пожарка (МЧС)
    if t.mchs_hits:
        score_ -= 8                       # в лоте есть пожарка -> ниже, но из потока не убираем
    elif t.is_to and not t.mchs_hits:
        score_ += 5

    s = t.nmck or 0
    if 200_000 <= s <= 2_000_000:
        score_ += C.SCORE_RULES["sum_sweetspot"]
    elif C.SUM_MIN <= s <= C.SUM_MAX:
        score_ += C.SCORE_RULES["sum_ok"]
    if t.far_km and t.far_km > 500:          # объекты разбросаны по региону — логистика
        score_ -= 5

    # приоритет: профильное ТО в Кузбассе — первым делом
    status = "GO" if score_ >= C.SCORE_GO else "MAYBE"
    return score_, status, reasons


def requirements(t: Tender) -> list[str]:
    """ФАКТЫ о том, что понадобится — сообщаем, но не исключаем лот."""
    req = []
    if t.mchs_hits:
        req.append(f"Нужна лицензия МЧС на монтаж/ТО средств пожарной безопасности — "
                   f"в лоте есть: {', '.join(t.mchs_hits)}")
    s = t.nmck or 0
    if t.law == "44-ФЗ" and s > 1_000_000:
        req.append("44-ФЗ: обеспечение контракта (обычно 5–30% НМЦК), банк. гарантия или деньги на счёте")
    elif t.law == "44-ФЗ":
        req.append("обеспечение контракта (если указано в извещении; при ≤1 млн часто не требуется)")
    if s >= 3_000_000:
        req.append("Крупный лот: банк. гарантия, опыт исполнения соразмерного контракта — при необходимости CRO субподряд")
    if any(k in norm(t.title) for k in ("строительн", "капитальн", "проектир", "проектн")):
        req.append("Возможна СРО на проектно-строительные работы (уточнить в документации)")
    if not t.has_notice_number:
        req.append("Полное ТЗ и требования — в карточке источника (агрегатор закрывает часть данных без подписки)")
    # обеспечение показываем только когда сумма известна (иначе не выдумываем)
    if not req:
        req.append("особых лицензий в предмете не видно — стандартный комплект")
    return req


def mark_history(t: Tender, history: dict) -> None:
    """«заказчик знакомый / ранее работали» по ИНН и номеру извещения."""
    inn = (t.customer_inn or "").strip()
    prev = history.get("by_inn", {}).get(inn, []) if inn else []
    won = history.get("won_numbers", set())
    famous = False
    if t.notice_number and t.notice_number in won:
        t.flags.append("ранее работали: этот номер извещения уже был у нас")
        t.score += 10
        famous = True
    if prev:
        cnt = len(prev)
        last = max(prev, key=lambda x: x.get("date", ""))
        t.flags.append(f"заказчик знакомый: ИНН {inn}, записей в истории — {cnt}, "
                       f"последняя {last.get('date', '')} ({last.get('title', last.get('subject', ''))[:50]})")
        t.score += 8
        famous = True
    if not inn:
        if not t.has_notice_number:
            t.flags.append("требования и ИНН заказчика скрыты — открыть карточку источника по ссылке, "
                           "затем найти номер в ЕИС по предмету")
        else:
            t.flags.append("ИНН заказчика в источнике не указан — историю сверить в реестре контрактов")
    elif not famous:
        t.flags.append(f"новый заказчик (ИНН {inn} в истории не встречался)")


def recommend(t: Tender) -> tuple[str, str]:
    """«Предложение» для владельца. Решение принимает он; это подсказка, не запрет."""
    if t.mchs_hits:
        return ("субподряд", "нет своей лицензии МЧС — у лота пожарная часть; "
                             "подачу можно брать с партнёром-лицензиатом, либо лот на СРО-подрядчика")
    s = t.nmck or 0
    if s > C.SUM_MAX:
        return ("пропустить", f"НМЦК {s:,.0f} ₽ выше 5 млн: обеспечение/банк. гарантия и ресурсы под объём — "
                              f"для 1–2 человек риск; либо субподряд".replace(",", " "))
    if "заказчик знакомый" in " ".join(t.flags):
        return ("брать самому", "с этим заказчиком уже работали — понятные условия, история отношений")
    if s and s < C.SUM_MIN:
        return ("брать самому", "маленькая сумма — быстро оформить, риск минимальный")
    if t.is_to:
        return ("брать самому", "профильное ТО — регулярная выручка, ровно профиль компании")
    if t.is_montage:
        return ("брать самому", "профильный монтаж в зоне — стандартная работа")
    return ("брать самому", "профиль совпал: видеонаблюдение/СКУД/ИТ в своей зоне")


# ------------------------------------------------------------------ чек-лист документов
CHECKLIST_COMMON = [
    "Доверенность/приказ на подписание заявки, ЭЦП участника",
    "Выписка ЕГРЮЛ (не старше 6 мес), уставные документы",
    "Декларация соответствия ст. 31 44-ФЗ (или требования 223-ФЗ)",
    "Справка об отсутствии задолженности (если требует документация)",
]
CHECKLIST_TO = [
    "Штатное расписание / состав сервисной бригады для ТО",
    "Перечень сервисного оборудования и ЗИП",
    "Список аналогичных контрактов на ТО за 3 года (акты/контракты)",
    "Регламент реагирования (SLA: выезд, сроки реакции)",
]
CHECKLIST_MONTAGE = [
    "Проектная документация / ведомость объёмов по ТЗ",
    "Сертификаты на оборудование (видеокамеры, СКУД)",
    "Смета/расчёт цены по позициям ТЗ",
]
CHECKLIST_44FZ = [
    "Обеспечение заявки (0,5–1% НМЦК, спецсчёт/независимая гарантия)",
    "Обеспечение контракта (до 30% НМЦК) — банк. гарантия или деньги",
]


def build_checklist(t: Tender) -> list[str]:
    items = list(CHECKLIST_COMMON)
    items += CHECKLIST_TO if t.is_to else CHECKLIST_MONTAGE
    if t.law == "44-ФЗ":
        items += CHECKLIST_44FZ
    if t.mchs_hits:
        items.insert(2, "Лицензия МЧС партнёра/субподрядчика на пожарные системы (или соглашение о субподряде)")
    far = t.far_km or t.distance_km
    if far and far > 150:
        items.append(f"Логистика: до {far} км до самого дальнего объекта — заложить выезды/командировки")
    if t.files:
        items.append("Загрузить документацию: " + ", ".join(t.files[:8]))
    items.append("Документация лота: " + t.notice_url)
    return items
