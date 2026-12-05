#!/usr/bin/env python3
"""Скринер акций MOEX по принципам Уоррена Баффета.

Источник фундаментальных показателей: таблица МСФО/РСБУ за последний
завершённый год на Смарт-Лабе (https://smart-lab.ru/q/shares_fundamental/).
Цены и размеры лотов: официальный API MOEX ISS.
Единственная внешняя зависимость: requests.

Чек-лист Баффета, применяемый к каждой компании:
  1. Крупный понятный бизнес          -> капитализация >= MIN_CAP_BLN
  2. Стабильная положительная прибыль -> чистая прибыль > 0
  3. Запас прочности по цене          -> 0 < P/E <= MAX_PE
  4. Высокая отдача на капитал        -> ROE >= MIN_ROE (выводится из P/B и P/E)
  5. Низкий долг                     -> долг/EBITDA <= MAX_DEBT_EBITDA
  6. Менеджмент платит акционерам     -> дивдоходность > 0
  7. Долговременное преимущество      -> маржа EBITDA (мягкий критерий, только оценка)

ROE за год выводится как P/B / P/E = прибыль / капитал. Метод честный, но
однолетний: для нефтегаза 2025 год — депрессивный, поэтому borderline-имена
помечаются флагом ROE_SOFT и требуют ручной проверки отчёта за 5-10 лет.

Fail-closed: если страница недоступна или распознано слишком мало строк,
скрипт завершается с ошибкой и НЕ пишет файл результатов.
"""
from __future__ import annotations

import argparse
import html as html_mod
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

# ==============================================================================
# КОНСТАНТЫ
# ==============================================================================

FUND_URL = "https://smart-lab.ru/q/shares_fundamental/"
ISS_URL = (
    "https://iss.moex.com/iss/engines/stock/markets/shares/boards/TQBR/"
    "securities/{ticker}.json?iss.only=securities,marketdata"
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
HTTP_TIMEOUT = 30

OUT_FILE = "screen_results.json"

# Пороги фильтров (значения по умолчанию, переопределяются ключами CLI).
MIN_CAP_BLN = 50.0       # «крупный бизнес», млрд руб.
MAX_PE = 15.0            # запас прочности по цене
MIN_ROE = 10.0           # минимальная отдача на капитал, %
STRONG_ROE = 15.0        # «сильная» отдача, %
MAX_DEBT_EBITDA = 1.5    # максимальный долг/EBITDA (нетто-кэш проходит)
MIN_EBITDA_MARGIN = 10.0 # мягкий порог маржи, %
DD_ANOMALY = 25.0        # дивдоходность выше — разовая выплата, флаг
MIN_ROWS_PARSED = 50     # fail-closed: меньше строк — источник испорчен

REPORT_RE = re.compile(r"^(19|20)\d{2}-(МСФО|РСБУ)$")
TR_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
TAG_RE = re.compile(r"<[^>]+>")


# ==============================================================================
# АТОМАРНЫЙ I/O (тот же паттерн, что в moex_tracker)
# ==============================================================================

def atomic_write_json(path: str, data: Any) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ==============================================================================
# ПАРСИНГ
# ==============================================================================

def parse_float_ru(text: str) -> Optional[float]:
    """'1 313.4' -> 1313.4; '11.6%' -> 11.6; '' / '-' / 'n/a' -> None."""
    cleaned = html_mod.unescape(text or "").strip()
    if not cleaned or cleaned in {"-", "—", "n/a", "N/A"}:
        return None
    cleaned = cleaned.replace("%", "").replace("\xa0", "").replace(" ", "")
    cleaned = cleaned.replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def _cell_text(cell_html: str) -> str:
    return TAG_RE.sub("", cell_html).strip()


def parse_fund_table(html: str) -> List[Dict[str, Any]]:
    """Разбирает таблицу фундаменталки в список словарей.

    Строка данных (19 ячеек): № | название | тикер | иконка | иконка |
    кап | EV | выручка | чистая прибыль | ДД ао | ДД ап | ДД/ЧП | P/E |
    P/S | P/B | EV/EBITDA | маржа EBITDA | долг/EBITDA | отчёт.
    """
    rows: List[Dict[str, Any]] = []
    for tr in TR_RE.findall(html):
        cells = [ _cell_text(c) for c in TD_RE.findall(tr) ]
        if len(cells) < 19:
            continue
        report = cells[18].strip()
        if not REPORT_RE.match(report):
            continue  # шапка или мусорная строка
        rows.append(
            {
                "name": cells[1],
                "ticker": cells[2].strip(),
                "cap_bln": parse_float_ru(cells[5]),
                "ev_bln": parse_float_ru(cells[6]),
                "revenue_bln": parse_float_ru(cells[7]),
                "net_income_bln": parse_float_ru(cells[8]),
                "div_yield": parse_float_ru(cells[9]),
                "div_yield_pref": parse_float_ru(cells[10]),
                "payout_pct": parse_float_ru(cells[11]),
                "pe": parse_float_ru(cells[12]),
                "ps": parse_float_ru(cells[13]),
                "pb": parse_float_ru(cells[14]),
                "ev_ebitda": parse_float_ru(cells[15]),
                "ebitda_margin": parse_float_ru(cells[16]),
                "debt_ebitda": parse_float_ru(cells[17]),
                "report": report,
            }
        )
    return rows


def derive_roe(pb: Optional[float], pe: Optional[float]) -> Optional[float]:
    """ROE = прибыль / капитал = (P/B) / (P/E) * 100%."""
    if pb is None or pe is None or pb <= 0 or pe <= 0:
        return None
    return round(pb / pe * 100.0, 1)


# ==============================================================================
# ЧЕК-ЛИСТ БАФФЕТА
# ==============================================================================

def score_company(row: Dict[str, Any], min_cap: float, max_pe: float,
                  min_roe: float) -> Tuple[bool, float, List[str]]:
    """Возвращает (проходит ли жёсткие фильтры, балл 0-100, флаги)."""
    flags: List[str] = []
    roe = derive_roe(row["pb"], row["pe"])
    score = 0.0
    hard_ok = True

    # 1. Крупный бизнес
    cap = row["cap_bln"]
    if cap is not None and cap >= min_cap:
        score += 5
    else:
        hard_ok = False

    # 2. Положительная прибыль
    ni = row["net_income_bln"]
    if ni is not None and ni > 0:
        score += 15
    else:
        hard_ok = False

    # 3. Запас прочности по цене (P/E)
    pe = row["pe"]
    if pe is not None and 0 < pe <= max_pe:
        score += 15
    else:
        hard_ok = False

    # 4. ROE (выведенный)
    if roe is not None and roe >= min_roe:
        if roe >= STRONG_ROE:
            score += 20
        else:
            score += 12
            flags.append("ROE_SOFT")
    else:
        hard_ok = False

    # 5. Долг/EBITDA (нетто-кэш — отрицательное значение — проходит)
    debt = row["debt_ebitda"]
    if debt is not None:
        if debt < 0:
            score += 15
        elif debt <= 0.5:
            score += 15
        elif debt <= MAX_DEBT_EBITDA:
            score += 10
        else:
            hard_ok = False
    else:
        # Долг неизвестен — критерий не проверен, честно помечаем.
        score += 8
        flags.append("ДОЛГ_НЕИЗВЕСТЕН")

    # 6. Дивиденды (дружественность акционерам)
    dd = row["div_yield"]
    if dd is not None and dd > 0:
        if dd > DD_ANOMALY:
            score += 8
            flags.append("ДД_АНОМАЛЬНО_ВЫСОК")
        elif dd >= 5.0:
            score += 15
        else:
            score += 8
    else:
        hard_ok = False

    # 7. Маржа EBITDA — мягкий критерий (ритейл и генерация легитимно низкие)
    margin = row["ebitda_margin"]
    if margin is not None:
        if margin >= 25.0:
            score += 10
        elif margin >= MIN_EBITDA_MARGIN:
            score += 6
        else:
            score += 2
            flags.append("МАРЖА_НИЗКАЯ")
    else:
        score += 4

    # Бонус: МСФО надёжнее РСБУ.
    if row["report"].endswith("МСФО"):
        score += 5
    else:
        flags.append("РСБУ")

    return hard_ok, round(score, 1), flags


# ==============================================================================
# ДАННЫЕ
# ==============================================================================

def create_session() -> requests.Session:
    """Сессия с системными сертификатами Windows — iss.moex.com подписан
    российским корневым CA, которого нет в certifi (тот же паттерн,
    что в moex_tracker.create_moex_session)."""
    import ssl

    from requests.adapters import HTTPAdapter

    session = requests.Session()
    adapter = HTTPAdapter()
    try:
        ctx = ssl.create_default_context()
        ctx.load_default_certs()
        adapter.init_poolmanager(25, 25, ssl_context=ctx)
    except Exception:
        pass
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": USER_AGENT})
    return session


def fetch_fund_html(session: requests.Session) -> str:
    r = session.get(FUND_URL, timeout=HTTP_TIMEOUT,
                    headers={"User-Agent": USER_AGENT})
    if r.status_code != 200:
        raise RuntimeError(f"Смарт-Лаб вернул HTTP {r.status_code}")
    return r.text


def fetch_iss_quote(session: requests.Session,
                    ticker: str) -> Tuple[Optional[float], Optional[int]]:
    """Цена последней сделки и размер лота с MOEX ISS."""
    try:
        r = session.get(ISS_URL.format(ticker=ticker), timeout=HTTP_TIMEOUT)
        if r.status_code != 200:
            return None, None
        data = r.json()
        sec_rows = data["securities"]["data"]
        if not sec_rows:
            return None, None
        sec_cols = data["securities"]["columns"]
        md_rows = data["marketdata"]["data"]
        md_cols = data["marketdata"]["columns"]

        lot = sec_rows[0][sec_cols.index("LOTSIZE")]
        price = md_rows[0][md_cols.index("LAST")] if md_rows else None
        if not isinstance(price, (int, float)):
            price = sec_rows[0][sec_cols.index("PREVPRICE")]

        lot_n = int(lot) if isinstance(lot, (int, float)) else None
        price_f = float(price) if isinstance(price, (int, float)) else None
        return price_f, lot_n
    except Exception:
        return None, None


# ==============================================================================
# ГЛАВНЫЙ СЦЕНАРИЙ
# ==============================================================================

def run(args: argparse.Namespace) -> int:
    session = create_session()

    print("Скринер Баффета: загружаю таблицу фундаменталки Смарт-Лаб…")
    try:
        html = fetch_fund_html(session)
    except Exception as e:
        print(f"ОШИБКА: источник недоступен ({e}). Результаты не записаны.")
        return 1

    rows = parse_fund_table(html)
    if len(rows) < MIN_ROWS_PARSED:
        print(f"ОШИБКА: распознано всего {len(rows)} строк "
              f"(минимум {MIN_ROWS_PARSED}). Похоже, источник изменил формат. "
              f"Результаты не записаны.")
        return 1

    listed = [r for r in rows if r["ticker"]]
    print(f"Сканируется компаний: {len(listed)} "
          f"(строк с тикером; ещё {len(rows) - len(listed)} без тикера, "
          f"например РЖД).")
    print("Внимание: таблица НЕ охватывает банки и финхолдинги (SBER, T, "
          "VTBR, МКБ, Совкомбанк и др.) — их оценивайте вручную: ROE, "
          "достаточность капитала, доля прибыли на дивиденды.")

    scored: List[Dict[str, Any]] = []
    for row in listed:
        hard_ok, score, flags = score_company(
            row, args.min_cap, args.max_pe, args.min_roe
        )
        item = dict(row)
        item["roe"] = derive_roe(row["pb"], row["pe"])
        item["score"] = score
        item["flags"] = flags
        item["passes"] = hard_ok
        scored.append(item)

    passed = [s for s in scored if s["passes"]]
    passed.sort(key=lambda s: (-s["score"], s["ticker"]))

    print(f"Жёсткие фильтры прошли: {len(passed)} из {len(listed)}.")
    print()

    # Цены и лоты с MOEX ISS только для прошедших — экономим запросы.
    print("Запрашиваю цены и лоты с MOEX ISS…")
    for item in passed:
        price, lot = fetch_iss_quote(session, item["ticker"])
        item["price"] = price
        item["lot"] = lot
        item["lot_cost"] = round(price * lot, 2) if price and lot else None
    print()

    header = (
        f"{'#':>2}  {'Тикер':<7} {'Компания':<18} {'Цена':>9} {'Лот':>5} "
        f"{'ДД%':>5} {'P/E':>6} {'ROE%':>6} {'Д/EBITDA':>8} {'Маржа%':>6} "
        f"{'Балл':>5}  Флаги"
    )
    print(header)
    print("-" * len(header))
    for i, s in enumerate(passed[: args.top], 1):
        price = f"{s['price']:.2f}" if s.get("price") else "—"
        lot = f"{s['lot_cost']:.0f}р" if s.get("lot_cost") else str(s.get("lot") or "—")
        dd = f"{s['div_yield']:.1f}" if s.get("div_yield") is not None else "—"
        pe = f"{s['pe']:.1f}" if s.get("pe") is not None else "—"
        roe = f"{s['roe']:.1f}" if s.get("roe") is not None else "—"
        debt = f"{s['debt_ebitda']:.1f}" if s.get("debt_ebitda") is not None else "?"
        margin = f"{s['ebitda_margin']:.0f}" if s.get("ebitda_margin") is not None else "—"
        print(f"{i:>2}  {s['ticker']:<7} {s['name'][:18]:<18} {price:>9} {lot:>5} "
              f"{dd:>5} {pe:>6} {roe:>6} {debt:>8} {margin:>6} {s['score']:>5}  "
              f"{','.join(s['flags'])}")

    # Также показать «почти прошедших»: не хватило одного критерия.
    near: List[Dict[str, Any]] = []
    for s in scored:
        if s["passes"]:
            continue
        fails = []
        if s["cap_bln"] is not None and s["cap_bln"] < args.min_cap:
            fails.append("кап")
        if s["net_income_bln"] is None or s["net_income_bln"] <= 0:
            fails.append("прибыль")
        if s["pe"] is None or not (0 < s["pe"] <= args.max_pe):
            fails.append("P/E")
        if s["roe"] is None or s["roe"] < args.min_roe:
            fails.append(f"ROE={s['roe'] or '—'}")
        if s["debt_ebitda"] is not None and s["debt_ebitda"] > MAX_DEBT_EBITDA:
            fails.append("долг")
        if not s["div_yield"]:
            fails.append("нет див.")
        if len(fails) == 1:
            near.append({**s, "fails": fails})
    near.sort(key=lambda s: (-s["score"], s["ticker"]))

    print()
    print("Почти прошли (не хватил одного критерия):")
    for s in near[:10]:
        print(f"  {s['ticker']:<7} {s['name'][:24]:<24} балл {s['score']:>5}  "
              f"не хватает: {', '.join(s['fails'])}")

    # Атомарная запись результата.
    payload = {
        "generated_at": datetime.now(timezone(timedelta(hours=3))).isoformat(),
        "source": FUND_URL,
        "params": {
            "min_cap_bln": args.min_cap, "max_pe": args.max_pe,
            "min_roe": args.min_roe, "max_debt_ebitda": MAX_DEBT_EBITDA,
        },
        "scanned": len(listed),
        "passed": len(passed),
        "rows": passed,
    }
    if not args.no_save:
        atomic_write_json(OUT_FILE, payload)
        print(f"\nРезультаты записаны в {OUT_FILE} (атомарно).")
    return 0


def main() -> int:
    # Честная кириллица в консоли Windows (cp866 по умолчанию).
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    parser = argparse.ArgumentParser(
        description="Скринер акций MOEX по принципам Уоррена Баффета")
    parser.add_argument("--top", type=int, default=20,
                        help="сколько лидеров печатать (по умолчанию 20)")
    parser.add_argument("--min-cap", type=float, default=MIN_CAP_BLN,
                        help="мин. капитализация, млрд руб.")
    parser.add_argument("--max-pe", type=float, default=MAX_PE,
                        help="макс. P/E")
    parser.add_argument("--min-roe", type=float, default=MIN_ROE,
                        help="мин. ROE, %%")
    parser.add_argument("--no-save", action="store_true",
                        help="не писать screen_results.json")
    args = parser.parse_args()
    sys.exit(run(args))


if __name__ == "__main__":
    main()
