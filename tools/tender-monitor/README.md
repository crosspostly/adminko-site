# Монитор тендеров «Админ.Ко» — полуавтомат

Поток: **источник → нормализация → фильтр релевантности → карточка с фактами и предложением → Telegram (1 сообщение на лот, кнопки «Берём / Нет / Позже») → при «Берём» чек-лист документов**.

Принцип: **ничего не отсекается по лицензиям и опыту**. Фильтр только по релевантности (тематика + зона 1000 км). Каждый лот решает человек.

## Запуск

```bash
cd /workspace/adminko/tender-monitor
python3 monitor.py                                  # оффлайн-демо на фикстурах, dry-run Telegram
python3 fetch_online.py --limit 12                  # онлайн: свежий RSS + карточки (сеть нужна)
TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=... python3 monitor.py    # реальная отправка
python3 monitor.py --poll                           # обработка нажатий кнопок (long-polling)
python3 monitor.py --check-actions stay:32616607913 # симулировать «Берём» (демо)
python3 import_awards.py history.csv                # история своих контрактов (метка «заказчик знакомый»)
```

Выход: `out/tenders.json`, `out/digest-YYYY-MM-DD.md`, `out/tg-dryrun-latest.txt`.

## Файлы

| файл | что делает |
|---|---|
| `config.py` | ключевые слова, города+км от Кемерова, диапазон сумм, веса скоринга |
| `sources.py` | парсеры: RSS РосТендера, карточка РосТендера, BiCoTender (bt.su), Русский Тендер, HTML-извещение ЕИС |
| `normalize.py` | гео (haversine), фильтр релевантности, требования (МЧС/СРО/обеспечение), предложение, чек-лист |
| `store.py` | SQLite: дедуп, решения, история заказчиков (`awards`) |
| `notify.py` | Telegram Bot API, inline-кнопки, чек-лист по «Берём» |
| `monitor.py` | точка входа, JSON + Markdown |
| `fetch_online.py` | онлайн-загрузка RSS и карточек (пауза 3 с) |
| `import_awards.py` | импорт истории контрактов (CSV / XLSX реестра ЕИС) |
| `fixtures/` | реальные страницы, скачанные 2026-11-30 (см. `locators.txt`) |
| `.github/workflows/tender-monitor.yml` | cron каждые 30 мин на GitHub Actions |

## Секреты

Только переменные окружения / GitHub Secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`. Шаблон — `.env.example`. `.env`, `data/`, `out/` — в `.gitignore`.

## Демо-история

Если `awards` пуста, `store.seed_demo_history()` кладёт **4 синтетические записи** — чтобы показать метку «заказчик знакомый / ранее работали» (в т.ч. на реальном номере лота 32616607913). Боевой режим — `import_awards.py`.
