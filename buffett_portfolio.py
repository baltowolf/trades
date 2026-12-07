#!/usr/bin/env python3
"""Портфельный скринер Уоррена Баффета для акций MOEX (единый скрипт).

Разовый запуск: проверяет компании текущего портфеля из portfolio.json по
чек-листу Баффета, сканирует весь ликвидный сегмент биржи и предлагает
изменения: исключить испортившуюся компанию, докупить/сократить для
ребалансировки, добавить новую. При первом запуске (файл портфеля отсутствует
или пуст) предлагает целевую структуру портфеля с весами в процентах.

Акции не продаются по сеткам и стопам: позиции покупаются «навсегда»,
изменения — только по фундаментальным причинам (слом критериев, ребалансировка
с учётом потери дивидендов при продаже).

ИСТОЧНИКИ ДАННЫХ
  1. MOEX ISS (официальный API биржи):
     цена, лот, капитализация, оборот, тип бумаги — все акции board TQBR.
  2. Смарт-Лаб, страницы финансовой отчётности /q/{тикер}/f/y/:
     МСФО 2021-2025 по годам + колонка LTM (последние 12 месяцев).
     Единый формат для ВСЕХ компаний: банки, ИТ, нефтегаз, ритейл.
     Никто не пропускается: у Сбера и Т-Банка страница содержит банковские
     показатели (ROE, NPL, достаточность капитала) так же, как у Лукойла —
     EBITDA и долг.

ЧЕК-ЛИСТ БАФФЕТА (жёсткие критерии, все обязательны)
  1. Крупный понятный бизнес       -> капитализация >= MIN_CAP_BLN
  2. Стабильная прибыль            -> ЧП > 0 минимум в 4 из 5 лет и по LTM
  3. Высокая отдача на капитал     -> медиана ROE за 5 лет >= MIN_ROE
  4. Запас прочности по цене       -> P/E (LTM, иначе 2025) <= MAX_PE
  5. Низкий долг                   -> Долг/EBITDA <= MAX_DEBT_EBITDA
     (для банков вместо долга: NPL <= BANK_NPL_MAX, осн. капитал >= BANK_CAP_MIN)
  6. Менеджмент платит акционерам  -> дивиденды за последний год/LTM > 0

РОE при отрицательном капитале (артефакт байбека, как у HEADhunter) не
проваливает критерий, а помечается флагом и не даёт баллов. Строки выплат
моложе 3 лет помечаются флагом КОРОТКАЯ_ИСТОРИЯ_ВЫПЛАТ.

Веса в целевом портфеле пропорциональны итоговому баллу качества, обрезаны в
коридор [MIN_WEIGHT, MAX_WEIGHT], количество позиций <= MAX_POSITIONS.

FAIL-CLOSED: недоступность биржи или Смарт-Лаба, распознано слишком мало
страниц, битый portfolio.json — скрипт завершается с ошибкой и НЕ выдаёт
рекомендаций. Позиция без данных никогда не считается «прошедшей» молча.

Единственная внешняя зависимость: requests. Запуск:
  python buffett_portfolio.py                # аудит портфеля portfolio.json
  python buffett_portfolio.py --selftest     # самотесты (без сети)
  python buffett_portfolio.py --min-roe 12   # ослабить порог ROE и т.п.
"""
from __future__ import annotations

import argparse
import html as html_mod
import json
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests

# ==============================================================================
# КОНСТАНТЫ
# ==============================================================================

# --- Источники ---------------------------------------------------------------

ISS_URL = (
    "https://iss.moex.com/iss/engines/stock/markets/shares/boards/TQBR/"
    "securities.json?iss.only=securities,marketdata&iss.meta=off"
)
SL_PAGE_URL = "https://smart-lab.ru/q/{ticker}/f/y/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
HTTP_TIMEOUT = 30
HTTP_RETRIES = 2
SL_DELAY = 0.35  # пауза между запросами к Смарт-Лабу, сек

# --- Вселенная сканирования --------------------------------------------------

UNIVERSE_CAP_MIN_BLN = 50.0   # базовый порог капитализации для сканирования
UNIVERSE_TURNOVER_MIN_MLN = 30.0  # порог оборота за день, млн руб.
MIN_PAGES_PARSED = 30         # fail-closed: меньше профилей — источник испорчен

# Контрольный список: гарантия, что ни одна значимая компания не пропущена,
# даже если в день запуска по ней не было сделок (обнулённый оборот).
# Банки, ИТ, нефтегаз, металлы, ритейл, телеком, энергетика, инфраструктура.
MUST_SCAN: List[str] = [
    # банки и финансы
    "SBER", "SBERP", "VTBR", "T", "CBOM", "SVCB", "BSPB", "DOMRF", "LEAS",
    # нефтегаз
    "GAZP", "LKOH", "ROSN", "TATN", "TATNP", "NVTK", "SIBN", "SNGS", "SNGSP",
    # металлы и добыча
    "GMKN", "PLZL", "CHMF", "NLMK", "MAGN", "ALRS", "RUAL", "VSMO", "RASP",
    # ИТ и телеком
    "MTSS", "MGTS", "YDEX", "HEAD", "VKCO", "POSI", "ASTR", "SFIN",
    # ритейл
    "MGNT", "X5", "LENT", "OZON",
    # энергетика
    "IRAO", "FEES", "HYDR", "ENPG",
    # инфраструктура и прочее
    "TRNFP", "MOEX", "PHOR", "AFLT", "FLOT", "PIKK", "MDMG", "AKRN",
    "SGZH", "SELG", "KMAZ", "NMTP",
]

# Отрасли — справочно, для контроля концентрации целевого портфеля.
SECTOR_MAP: Dict[str, str] = {
    "GAZP": "Нефтегаз", "LKOH": "Нефтегаз", "ROSN": "Нефтегаз",
    "TATN": "Нефтегаз", "TATNP": "Нефтегаз", "NVTK": "Нефтегаз",
    "SIBN": "Нефтегаз", "SNGS": "Нефтегаз", "SNGSP": "Нефтегаз",
    "GMKN": "Металлы и добыча", "PLZL": "Металлы и добыча",
    "CHMF": "Металлы и добыча", "NLMK": "Металлы и добыча",
    "MAGN": "Металлы и добыча", "ALRS": "Металлы и добыча",
    "RUAL": "Металлы и добыча", "VSMO": "Металлы и добыча",
    "RASP": "Металлы и добыча", "SELG": "Металлы и добыча",
    "SBER": "Банки и финансы", "SBERP": "Банки и финансы",
    "VTBR": "Банки и финансы", "T": "Банки и финансы",
    "CBOM": "Банки и финансы", "SVCB": "Банки и финансы",
    "BSPB": "Банки и финансы", "DOMRF": "Банки и финансы",
    "LEAS": "Банки и финансы", "MOEX": "Банки и финансы",
    "MTSS": "Телеком и ИТ", "MGTS": "Телеком и ИТ", "YDEX": "Телеком и ИТ",
    "HEAD": "Телеком и ИТ", "VKCO": "Телеком и ИТ", "POSI": "Телеком и ИТ",
    "ASTR": "Телеком и ИТ", "SFIN": "Телеком и ИТ",
    "MGNT": "Ритейл", "X5": "Ритейл", "LENT": "Ритейл", "OZON": "Ритейл",
    "IRAO": "Энергетика", "FEES": "Энергетика", "HYDR": "Энергетика",
    "ENPG": "Энергетика",
    "TRNFP": "Транспорт", "AFLT": "Транспорт", "FLOT": "Транспорт",
    "NMTP": "Транспорт",
    "PHOR": "Химия", "AKRN": "Химия",
    "PIKK": "Девелопмент", "MDMG": "Медицина", "KMAZ": "Машиностроение",
}

# --- Жёсткие критерии Баффета (значения по умолчанию, есть ключи CLI) ---------

MIN_CAP_BLN = 100.0      # «крупный понятный бизнес», млрд руб.
MAX_PE = 10.0            # «запас прочности»: P/E не дороже 10 лет прибыли
MIN_ROE = 15.0           # «высокая отдача на капитал», % (медиана 5 лет)
MAX_DEBT_EBITDA = 1.5    # «низкий долг» (нетто-кэш проходит)
BANK_NPL_MAX = 5.0       # банки: доля просроченных кредитов, %
BANK_CAP_MIN = 8.0       # банки: достаточность основного капитала, %
NI_POS_YEARS_MIN = 4     # прибыльных лет из последних пяти, минимум
ROE_YEARS_MIN = 3        # минимум известных значений ROE для медианы
ROE_ARTIFACT_ABS = 200.0  # |ROE| выше — артефакт (отрицательный капитал)

# --- Конструкция целевого портфеля -------------------------------------------

MAX_POSITIONS = 10       # максимум позиций в целевом портфеле
MAX_WEIGHT = 15.0        # максимум веса одной позиции, %
MIN_WEIGHT = 5.0         # минимум веса одной позиции, %
SECTOR_WARN_PCT = 35.0   # предупреждение при весе отрасли, %

# --- Ребалансировка ------------------------------------------------------------

REBALANCE_BAND_PCT = 4.0   # коридор: |факт-цель| в этих пределах — держать
COMMISSION_PCT = 0.3       # комиссия+проскальзывание, % от суммы сделки

# --- Регуляроки парсера --------------------------------------------------------

TABLE_RE = re.compile(r"<table[^>]*>(.*?)</table>", re.S)
TR_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
TH_RE = re.compile(r"<th[^>]*>(.*?)</th>", re.S)
TAG_RE = re.compile(r"<[^>]+>")
YEAR_RE = re.compile(r"^(19|20)\d{2}$")

# Ярлыки строк на странице Смарт-Лаба.
LBL_NI = "Чистая прибыль, млрд руб"
LBL_ROE = "ROE, %"
LBL_PE = "P/E"
LBL_DIV_AO = "Дивиденд, руб/акцию"
LBL_DIV_AP = "Дивиденд ап, руб/акцию"
LBL_DEBT_EBITDA = "Долг/EBITDA"
LBL_NET_DEBT = "Чистый долг, млрд руб"
LBL_MARGIN = "Рентаб EBITDA, %"
LBL_PAYOUT = "Дивиденды/прибыль, %"
LBL_CAPITAL = "Капитал, млрд руб"          # банки
LBL_ASSETS_BANK = "Активы банка, млрд руб"  # банки
LBL_NPL = "Просроченные кредиты, NPL, %"    # банки
LBL_CAP_RATIO = "Дост.осн капитала, %"      # банки
LBL_BV = "Баланс стоимость, млрд руб"        # собственный капитал (не банки)

MSK = timezone(timedelta(hours=3))


# ==============================================================================
# УТИЛИТЫ
# ==============================================================================

def _cell_text(cell_html: str) -> str:
    return html_mod.unescape(TAG_RE.sub("", cell_html or "")).strip()


def parse_float_ru(text: str) -> Optional[float]:
    """'1 313.4' -> 1313.4; '11.6%' -> 11.6; '' / '-' / 'n/a' / '?' -> None."""
    cleaned = _cell_text(text or "")
    if not cleaned or cleaned in {"-", "–", "—", "n/a", "N/A", "?", "&nbsp;"}:
        return None
    cleaned = cleaned.replace("%", "").replace("\xa0", "").replace(" ", "")
    cleaned = cleaned.replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def requires_nonqual_test(listlevel: Any) -> bool:
    """Бумаги 3-го уровня листинга и вне списков = «нестандартные»:
    брокеры обязаны предлагать неквалам тестирование рисков (456-ФЗ).
    Уровень 1-2 — стандартные бумаги, теста не требуют."""
    return listlevel not in (1, 2, "1", "2")


def fmt_opt(v: Optional[float], nd: int = 1, suffix: str = "") -> str:
    if v is None:
        return "—"
    return f"{v:.{nd}f}{suffix}"


def median_or_none(values: Sequence[float]) -> Optional[float]:
    real = [v for v in values if v is not None]
    if not real:
        return None
    return float(statistics.median(real))


# ==============================================================================
# HTTP
# ==============================================================================

def create_session() -> requests.Session:
    """Сессия с системными сертификатами Windows: iss.moex.com и smart-lab.ru
    подписаны российскими корневыми CA, которых нет в certifi."""
    import ssl

    from requests.adapters import HTTPAdapter

    session = requests.Session()
    adapter = HTTPAdapter()
    try:
        ctx = ssl.create_default_context()
        ctx.load_default_certs()
        adapter.init_poolmanager(25, 25, ssl_context=ctx)
    except Exception:
        pass  # запасной путь — сертификаты из пакета requests
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": USER_AGENT})
    return session


def http_get(session: requests.Session, url: str,
             retries: int = HTTP_RETRIES) -> Optional[requests.Response]:
    """GET с повторами. Возвращает None, если все попытки провалились."""
    for attempt in range(retries + 1):
        try:
            r = session.get(url, timeout=HTTP_TIMEOUT)
            if r.status_code in (200, 404):
                return r
            if r.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            return r
        except requests.RequestException:
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
    return None


# ==============================================================================
# MOEX ISS: ВСЕЛЕННАЯ
# ==============================================================================

def fetch_moex_universe(session: requests.Session) -> Dict[str, Dict[str, Any]]:
    """Все акции TQBR: тикер -> {name, price, lot, sectype, cap_bln, valtoday_mln}.

    Fail-closed: недоступная биржа или неожиданная структура -> исключение.
    """
    r = http_get(session, ISS_URL)
    if r is None or r.status_code != 200:
        raise RuntimeError("MOEX ISS недоступен")
    try:
        data = r.json()
        scols = data["securities"]["columns"]
        mcols = data["marketdata"]["columns"]
        sec_rows = data["securities"]["data"]
        md_rows = data["marketdata"]["data"]
    except Exception as e:
        raise RuntimeError(f"MOEX ISS: неожиданный формат ответа ({e})")

    def si(col: str) -> int:
        return scols.index(col)

    def mi(col: str) -> int:
        return mcols.index(col)

    universe: Dict[str, Dict[str, Any]] = {}
    for row in sec_rows:
        secid = row[si("SECID")]
        if not secid:
            continue
        universe[secid] = {
            "name": row[si("SHORTNAME")] or secid,
            "lot": int(row[si("LOTSIZE")] or 1),
            "sectype": str(row[si("SECTYPE")] or ""),
            "listlevel": row[si("LISTLEVEL")],
            "cap_bln": None,
            "valtoday_mln": 0.0,
            "price": None,
        }
    for row in md_rows:
        secid = row[mi("SECID")]
        item = universe.get(secid)
        if item is None:
            continue
        cap = row[mi("ISSUECAPITALIZATION")]
        val = row[mi("VALTODAY")]
        last = row[mi("LAST")]
        mp = row[mi("MARKETPRICE")]
        prev = row[mi("LCLOSEPRICE")]
        item["cap_bln"] = float(cap) / 1e9 if isinstance(cap, (int, float)) else None
        item["valtoday_mln"] = float(val) / 1e6 if isinstance(val, (int, float)) else 0.0
        price = last if isinstance(last, (int, float)) and last > 0 else None
        if price is None:
            price = mp if isinstance(mp, (int, float)) and mp > 0 else None
        if price is None:
            price = prev if isinstance(prev, (int, float)) and prev > 0 else None
        item["price"] = price
    if not universe:
        raise RuntimeError("MOEX ISS вернул пустой список бумаг")
    return universe


def build_scan_list(universe: Dict[str, Dict[str, Any]],
                    portfolio_tickers: List[str]
                    ) -> Tuple[List[str], List[str], bool]:
    """Список компаний для сканирования и список исключённых (для отчёта).

    Правила: (кап >= UNIVERSE_CAP_MIN и оборот >= UNIVERSE_TURNOVER_MIN)
    ИЛИ кап >= 200 млрд (крупняк проверяется всегда, даже в тихий день)
    ИЛИ тикер из контрольного списка ИЛИ из портфеля. Фонды (не акции)
    отсеиваются. Если по всем крупным бумагам нулевой оборот (выходной день
    до открытия), фильтр ликвидности не применяется.
    """
    big = [t for t, v in universe.items()
           if (v.get("cap_bln") or 0) >= 200.0 and v["sectype"] in ("1", "2")]
    liq_ratio = (sum(1 for t in big if universe[t]["valtoday_mln"] > 0)
                 / max(len(big), 1))
    liquid_filter_on = liq_ratio > 0.5

    scan: Dict[str, str] = {}   # тикер -> причина включения
    skipped: List[str] = []
    for t, v in sorted(universe.items()):
        if v["sectype"] not in ("1", "2"):
            continue  # фонды, ETF, депозитарные расписки вне чек-листа
        cap = v.get("cap_bln") or 0.0
        val = v.get("valtoday_mln") or 0.0
        if cap >= 200.0:
            scan[t] = "кап>=200 млрд"
        elif cap >= UNIVERSE_CAP_MIN_BLN and (val >= UNIVERSE_TURNOVER_MIN_MLN
                                              or not liquid_filter_on):
            scan[t] = "кап>=50 млрд и ликвидна"
        elif cap >= UNIVERSE_CAP_MIN_BLN:
            skipped.append(t)
    for t in MUST_SCAN:
        if t in universe and universe[t]["sectype"] in ("1", "2"):
            scan.setdefault(t, "контрольный список")
    for t in portfolio_tickers:
        if t in universe and universe[t]["sectype"] in ("1", "2"):
            scan.setdefault(t, "в портфеле")
    skipped = [t for t in skipped if t not in scan]
    return sorted(scan), skipped, liquid_filter_on


# ==============================================================================
# СМАРТ-ЛАБ: ПАРСИНГ СТРАНИЦЫ ФИНОТЧЁТНОСТИ
# ==============================================================================

def parse_fin_page(page_html: str) -> Optional[Dict[str, Any]]:
    """Разбирает главную таблицу МСФО со страницы /q/{тикер}/f/y/.

    Возвращает {"years": [2021..2025], "rows": {ярлык: {год: значение}}}
    со спец-ключом "_ltm" в каждом ряду. None, если таблица/заголовок годов
    не распознаны (fail-closed на уровне компании).
    """
    tables = TABLE_RE.findall(page_html)
    if not tables:
        return None
    trs = TR_RE.findall(tables[0])

    # Заголовок с годами: td, целиком состоящий из 4-значного года.
    year_map: Optional[Dict[int, int]] = None
    for tr in trs:
        tds = TD_RE.findall(tr)
        ys: Dict[int, int] = {}
        for i, td in enumerate(tds):
            v = _cell_text(td)
            if YEAR_RE.match(v):
                ys[int(v)] = i
        if len(ys) >= 4:
            year_map = ys
            break
    if year_map is None:
        return None

    ltm_idx = max(year_map.values()) + 2  # после годов идёт пустая ltm-колонка
    rows: Dict[str, Dict[Any, Optional[float]]] = {}
    for tr in trs:
        ths = TH_RE.findall(tr)
        if not ths:
            continue
        label = _cell_text(ths[0])
        if not label:
            continue
        tds = [_cell_text(td) for td in TD_RE.findall(tr)]
        series: Dict[Any, Optional[float]] = {
            year: (parse_float_ru(tds[i]) if i < len(tds) else None)
            for year, i in year_map.items()
        }
        series["_ltm"] = parse_float_ru(tds[ltm_idx]) if ltm_idx < len(tds) else None
        rows[label] = series
    return {"years": sorted(year_map), "rows": rows}


def _row(parsed: Dict[str, Any], label: str) -> Dict[Any, Optional[float]]:
    return parsed["rows"].get(label, {})


def resolve_page_ticker(ticker: str) -> List[str]:
    """Порядок попыток: свой тикер, затем базовый без суффикса 'P'
    (страница SBERP отсутствует — данные префов лежат на странице SBER)."""
    out = [ticker]
    if ticker.endswith("P") and len(ticker) > 1:
        out.append(ticker[:-1])
    return out


def fetch_company_metrics(
    session: requests.Session, ticker: str,
    universe: Dict[str, Dict[str, Any]],
    sl_delay: float = SL_DELAY,
) -> Dict[str, Any]:
    """Собирает все метрики одной компании: биржа + страница Смарт-Лаба.

    Никогда не бросает исключение наружу: возвращает статус
    НЕТ_ДАННЫХ/НЕТ_ЦЕНЫ — позиция без данных не может «пройти» молча.
    """
    sec = universe.get(ticker, {})
    m: Dict[str, Any] = {
        "ticker": ticker,
        "name": sec.get("name", ticker),
        "sector": SECTOR_MAP.get(ticker, "Прочее"),
        "price": sec.get("price"),
        "lot": sec.get("lot") or 1,
        "cap_bln": sec.get("cap_bln"),
        "valtoday_mln": sec.get("valtoday_mln", 0.0),
        "is_bank": False,
        "listlevel": sec.get("listlevel"),
        "status": "ОК",
        "fails": [],
        "flags": [],
    }

    # Капитализация компании: у префов берём кап базового тикера (SBERP -> SBER).
    cap = m["cap_bln"] or 0.0
    if ticker.endswith("P") and ticker[:-1] in universe:
        base_cap = universe[ticker[:-1]].get("cap_bln") or 0.0
        m["cap_bln"] = max(cap, base_cap) if base_cap > 0 else m["cap_bln"]

    page = None
    page_ticker = ticker
    for cand in resolve_page_ticker(ticker):
        r = http_get(session, SL_PAGE_URL.format(ticker=cand))
        if r is not None and r.status_code == 200:
            r.encoding = "utf-8"
            page = parse_fin_page(r.text)
            page_ticker = cand
            break
        if r is not None and r.status_code == 404:
            continue
        time.sleep(sl_delay)
    if page is None:
        m["status"] = "НЕТ_ДАННЫХ_СТРАНИЦА"
        return m
    m["page_ticker"] = page_ticker

    rows = page["rows"]
    m["is_bank"] = LBL_ASSETS_BANK in rows or LBL_CAPITAL in rows
    pref_class = ticker.endswith("P") and page_ticker != ticker

    def series(label: str) -> Dict[Any, Optional[float]]:
        return rows.get(label, {})

    def year_val(label: str, year_from_end: int = 1) -> Optional[float]:
        s = series(label)
        years = [y for y in s if y != "_ltm"]
        if not years:
            return None
        y = years[-year_from_end] if year_from_end <= len(years) else None
        return s.get(y) if y is not None else None

    ltm = series(LBL_NI).get("_ltm")
    ni_years = {y: v for y, v in series(LBL_NI).items() if y != "_ltm"}
    m["ni"] = ni_years
    m["ni_ltm"] = ltm

    m["roe"] = {y: v for y, v in series(LBL_ROE).items() if y != "_ltm"}
    m["roe_ltm"] = series(LBL_ROE).get("_ltm")

    m["pe"] = {y: v for y, v in series(LBL_PE).items() if y != "_ltm"}
    m["pe_ltm"] = series(LBL_PE).get("_ltm")

    div_label = LBL_DIV_AP if pref_class else LBL_DIV_AO
    m["div"] = {y: v for y, v in series(div_label).items() if y != "_ltm"}
    m["div_ltm"] = series(div_label).get("_ltm")
    m["pref_class"] = pref_class

    m["debt_ebitda"] = {y: v for y, v in series(LBL_DEBT_EBITDA).items()
                        if y != "_ltm"}
    m["debt_ebitda_ltm"] = series(LBL_DEBT_EBITDA).get("_ltm")
    m["net_debt_2025"] = year_val(LBL_NET_DEBT)
    m["ebitda_margin_ltm"] = series(LBL_MARGIN).get("_ltm") or year_val(LBL_MARGIN)
    m["payout_2025"] = year_val(LBL_PAYOUT)
    m["bv_2025"] = year_val(LBL_BV)

    m["npl_2025"] = year_val(LBL_NPL) or series(LBL_NPL).get("_ltm")
    m["cap_ratio_2025"] = year_val(LBL_CAP_RATIO) or series(LBL_CAP_RATIO).get("_ltm")

    # --- Производные величины ---------------------------------------------

    # Годы стабильности.
    m["ni_pos_years"] = sum(1 for v in ni_years.values() if v is not None and v > 0)
    m["div_years"] = sum(1 for v in m["div"].values() if v is not None and v > 0)

    # Медиана ROE за 5 лет (артефакты отрицательного капитала отсеиваем).
    roe_real = [v for v in m["roe"].values()
                if v is not None and abs(v) <= ROE_ARTIFACT_ABS]
    m["roe_artifact"] = any(v is not None and abs(v) > ROE_ARTIFACT_ABS
                            for v in m["roe"].values())
    m["roe_med"] = (float(statistics.median(roe_real))
                    if len(roe_real) >= 1 else None)

    # P/E: свежий LTM, иначе последний завершённый год.
    pe_ltm, pe_year = m["pe_ltm"], year_val(LBL_PE)
    pe_eff = pe_ltm if pe_ltm is not None and pe_ltm > 0 else pe_year
    if pe_eff is None or pe_eff <= 0:
        # Проверим расчёт: капитализация / свежая прибыль.
        ni_fresh = ltm if ltm is not None else year_val(LBL_NI)
        if (m["cap_bln"] and ni_fresh and ni_fresh > 0):
            pe_eff = m["cap_bln"] / ni_fresh
            m["flags"].append("P/E_РАСЧЁТНЫЙ")
    m["pe_eff"] = pe_eff

    # Дивдоходность: дивиденд LTM (иначе за последний год) / текущая цена.
    div_latest = m["div_ltm"]
    if div_latest is None:
        div_latest = next((v for v in reversed(list(m["div"].values()))
                           if v is not None), None)
    m["div_latest"] = div_latest
    if m["price"] and div_latest:
        m["div_yield"] = div_latest / m["price"] * 100.0
    else:
        m["div_yield"] = 0.0

    # Долг/EBITDA: свежий LTM в приоритете, иначе последний завершённый год
    # (кейс PLZL: за 2025 долг был 1.07, но LTM уже 3.11 из-за капекса).
    m["debt_ebitda_eff"] = (m["debt_ebitda_ltm"]
                            if m["debt_ebitda_ltm"] is not None
                            else year_val(LBL_DEBT_EBITDA))

    if m["price"] is None:
        m["status"] = "НЕТ_ЦЕНЫ"
    return m


# ==============================================================================
# ЧЕК-ЛИСТ БАФФЕТА
# ==============================================================================

def evaluate_company(m: Dict[str, Any], args: argparse.Namespace) -> Dict[str, Any]:
    """Жёсткие критерии + балл качества 0..95. Возвращает verdict-словарь
    (дополняет метрики m ключами passes/fails/flags/score/parts)."""
    fails: List[str] = []
    flags: List[str] = list(m.get("flags", []))
    parts: Dict[str, float] = {}

    # --- 1. Крупный понятный бизнес ------------------------------------
    cap = m.get("cap_bln")
    if cap is None or cap < args.min_cap:
        fails.append(f"кап {fmt_opt(cap, 0)} < {args.min_cap:.0f} млрд")

    # --- 2. Стабильная прибыль ------------------------------------------
    ni_pos = m.get("ni_pos_years", 0)
    ni_fresh = m.get("ni_ltm")
    if ni_fresh is None:
        ni_vals = [v for v in (m.get("ni") or {}).values() if v is not None]
        ni_fresh = ni_vals[-1] if ni_vals else None
    if ni_pos < args.ni_years_min:
        fails.append(f"прибыль {ni_pos}/5 лет")
    if ni_fresh is None or ni_fresh <= 0:
        fails.append("прибыль LTM ≤ 0")
    parts["прибыль"] = round(ni_pos / 5.0 * 10, 1)

    # --- 3. Высокая отдача на капитал (ROE) ------------------------------
    roe_med = m.get("roe_med")
    roe_known = sum(1 for v in (m.get("roe") or {}).values() if v is not None)
    if m.get("roe_artifact") and (m.get("bv_2025") or 0) < 0:
        flags.append("КАПИТАЛ_ОТРИЦ_БАЙБЕК (ROE неприменим)")
        parts["ROE"] = 8.0
    elif roe_med is None or roe_known < ROE_YEARS_MIN:
        fails.append(f"ROE данных {roe_known}/5 лет")
        parts["ROE"] = 0.0
    elif roe_med < args.min_roe:
        fails.append(f"ROE {roe_med:.1f} < {args.min_roe:.0f}%")
        parts["ROE"] = round(min(max(roe_med, 0.0), 30.0) / 30.0 * 25, 1)
    else:
        parts["ROE"] = round(min(roe_med, 30.0) / 30.0 * 25, 1)

    # --- 4. Запас прочности по цене (P/E) --------------------------------
    pe = m.get("pe_eff")
    if pe is None:
        fails.append("P/E нет данных")
        parts["P/E"] = 0.0
    else:
        if pe > args.max_pe:
            fails.append(f"P/E {pe:.1f} > {args.max_pe:.0f}")
        if pe < 1.0:
            flags.append("P/E_АНОМАЛЬНО_НИЗКИЙ (проверить отчёт)")
        parts["P/E"] = round(max(0.0, min((args.max_pe + 2.0 - pe) / 9.0, 1.0)) * 20, 1)

    # --- 5. Низкий долг ---------------------------------------------------
    if m.get("is_bank"):
        npl = m.get("npl_2025")
        cap_ratio = m.get("cap_ratio_2025")
        if npl is not None and npl > args.bank_npl_max:
            fails.append(f"NPL {npl:.1f}% > {args.bank_npl_max:.0f}%")
        if cap_ratio is None:
            flags.append("ДОСТ_КАПИТАЛА_НЕ_ПРОВЕРЕНА")
            parts["долг"] = 0.0
        elif cap_ratio < args.bank_cap_min:
            fails.append(f"дост. капитала {cap_ratio:.1f}% < {args.bank_cap_min:.0f}%")
            parts["долг"] = 3.0
        else:
            parts["долг"] = 10.0 if cap_ratio >= 12.0 else 6.0
    else:
        debt = m.get("debt_ebitda_eff")
        if debt is None:
            flags.append("ДОЛГ_НЕ_ПРОВЕРЕН (нет Долг/EBITDA)")
            parts["долг"] = 0.0
        elif debt > args.max_debt:
            fails.append(f"Долг/EBITDA {debt:.2f} > {args.max_debt:.1f}")
            parts["долг"] = 0.0
        else:
            parts["долг"] = (10.0 if debt < 0 else 8.0 if debt <= 0.5
                             else 5.0 if debt <= 1.0 else 3.0)

    # --- 6. Менеджмент платит акционерам ----------------------------------
    div_latest = m.get("div_latest")
    if not div_latest or div_latest <= 0:
        fails.append("нет дивидендов LTM")
        parts["выплаты"] = 0.0
        parts["ДД"] = 0.0
    else:
        if m.get("div_years", 0) < 3:
            flags.append(f"КОРОТКАЯ_ИСТОРИЯ_ВЫПЛАТ {m['div_years']}/5 лет")
        if m.get("div_years", 0) <= 2 and m.get("ni_pos_years", 0) >= 4:
            flags.append("ПРОВЕРИТЬ_ДИВИДЕНДЫ_ВРУЧНУЮ (мало известных выплат)")
        parts["выплаты"] = round(m.get("div_years", 0) / 5.0 * 10, 1)
        parts["ДД"] = round(min(m.get("div_yield", 0.0), 15.0) / 15.0 * 15, 1)

    # --- 7. Рентабельность (мягкий критерий, только баллы) -----------------
    if m.get("is_bank"):
        npl = m.get("npl_2025")
        parts["маржа"] = 5.0 if (npl is not None and npl <= 3.0) else 0.0
    else:
        margin = m.get("ebitda_margin_ltm")
        parts["маржа"] = (round(min(max(margin, 0.0), 40.0) / 40.0 * 5, 1)
                          if margin is not None else 0.0)

    # --- Бонус: качество не деградирует по свежим данным ------------------
    roe_ltm = m.get("roe_ltm")
    if (roe_ltm is not None and roe_med is not None
            and roe_med >= args.min_roe and roe_ltm >= roe_med):
        parts["свежесть"] = 5.0
    else:
        parts["свежесть"] = 0.0

    score = round(sum(parts.values()), 1)
    m.update({
        "fails": fails,
        "flags": flags,
        "parts": parts,
        "score": score,
        "passes": (not fails and m.get("status") == "ОК"
                   and m.get("price") is not None),
    })
    return m


# ==============================================================================
# ЦЕЛЕВОЙ ПОРТФЕЛЬ
# ==============================================================================

def dedup_share_classes(passed: List[Dict[str, Any]]
                         ) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Обычная и привилегированная акция — одна компания: в целевой портфель
    берём ао (полное участие в росте); ап — альтернатива с фикс. дивидендом.
    Возвращает (очищенный список, список объединённых пар)."""
    by_base: Dict[str, List[Dict[str, Any]]] = {}
    for p in passed:
        base = p["ticker"][:-1] if p["ticker"].endswith("P") else p["ticker"]
        by_base.setdefault(base, []).append(p)
    merged: List[str] = []
    kept: List[Dict[str, Any]] = []
    for base, group in by_base.items():
        ao = [p for p in group if not p["ticker"].endswith("P")]
        ap = [p for p in group if p["ticker"].endswith("P")]
        keep = ao[0] if ao else ap[0]
        kept.append(keep)
        for p in group:
            if p is not keep:
                merged.append(f"{p['ticker']}->объединён с {keep['ticker']}")
    kept.sort(key=lambda p: p["ticker"])
    return kept, merged


def build_target_weights(passed: List[Dict[str, Any]],
                         args: argparse.Namespace
                         ) -> List[Dict[str, Any]]:
    """Веса целевого портфеля: пропорционально баллу, коридор [min, max].

    Возвращает список позиций с ключом weight_pct, сумма ровно 100.0%.
    """
    ranked = sorted(passed, key=lambda x: (-x["score"], x["ticker"]))
    ranked = ranked[: args.max_positions]
    if not ranked:
        return []
    scores = [max(p["score"], 1.0) for p in ranked]
    total = sum(scores)

    # Если позиций слишком мало для коридора (n*max < 100%), коридор не
    # применяется — веса чисто пропорциональны баллам.
    weights = [s / total * 100.0 for s in scores]
    if len(weights) * args.max_weight < 100.0 - 1e-9:
        rounded = [round(w, 1) for w in weights]
        diff = round(100.0 - sum(rounded), 1)
        if diff != 0.0:
            rounded[0] = round(rounded[0] + diff, 1)
        for p, w in zip(ranked, rounded):
            p["target_weight_pct"] = w
        return ranked

    # Итеративное срезание в коридор с перенормировкой (2 прохода достаточно).
    for _ in range(3):
        weights = [min(max(w, args.min_weight), args.max_weight) for w in weights]
        free = 100.0 - sum(weights)
        room = [args.max_weight - w for w in weights] if free > 0 else \
               [w - args.min_weight for w in weights]
        room_sum = sum(room)
        if abs(free) < 0.05 or room_sum <= 0:
            break
        weights = [w + free * r / room_sum for w, r in zip(weights, room)]

    # Округление до 0.1% с точной добивкой суммы до 100.0.
    rounded = [round(w, 1) for w in weights]
    diff = round(100.0 - sum(rounded), 1)
    if diff != 0.0:
        idx_max = max(range(len(rounded)),
                      key=lambda i: rounded[i] - args.min_weight
                      if diff < 0 else args.max_weight - rounded[i])
        rounded[idx_max] = round(rounded[idx_max] + diff, 1)
    for p, w in zip(ranked, rounded):
        p["target_weight_pct"] = w
    return ranked


def sector_rollup(target: List[Dict[str, Any]]) -> List[Tuple[str, float]]:
    sums: Dict[str, float] = {}
    for p in target:
        sums[p["sector"]] = sums.get(p["sector"], 0.0) + p["target_weight_pct"]
    return sorted(sums.items(), key=lambda kv: -kv[1])


# ==============================================================================
# ПОРТФЕЛЬ ПОЛЬЗОВАТЕЛЯ
# ==============================================================================

PORTFOLIO_FILE = "portfolio.json"


def load_portfolio_strict(path: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Строгое чтение portfolio.json. Битый файл -> (None, ошибка), fail-closed."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None, "файл не найден"
    except Exception as e:
        return None, str(e)
    if not isinstance(data, dict):
        return None, "корень JSON должен быть объектом"
    return data, ""


def extract_positions(portfolio: Dict[str, Any]) -> Tuple[Dict[str, int], float]:
    """{(тикер): количество акций} и кэш. Поля buy_price/mode игнорируются."""
    positions: Dict[str, int] = {}
    cash = 0.0
    for key, val in portfolio.items():
        if key == "CASH":
            if isinstance(val, (int, float)):
                cash = float(val)
            continue
        if not isinstance(val, dict):
            continue
        count = val.get("count", 0)
        if isinstance(count, (int, float)) and count > 0:
            positions[key] = int(count)
    return positions, cash


def recommendation_for_holding(
    ticker: str, count: int, price: Optional[float], lot: int,
    value: Optional[float], weight_now: Optional[float],
    verdict: Optional[Dict[str, Any]], target_weight: Optional[float],
    args: argparse.Namespace,
) -> Dict[str, Any]:
    """Рекомендация по одной позиции портфеля (без учёта новых кандидатов)."""
    rec: Dict[str, Any] = {
        "ticker": ticker, "count": count, "price": price, "lot": lot,
        "value": value, "weight_now": weight_now,
        "action": "", "delta_shares": 0, "delta_rub": 0.0,
        "div_loss_rub": 0.0, "note": "",
    }
    if price is None or not price > 0 or value is None:
        rec["action"] = "НЕТ_ЦЕНЫ — проверить вручную"
        return rec
    if verdict is None:
        rec["action"] = "НЕТ_ДАННЫХ — проверить вручную"
        return rec
    if not verdict.get("passes"):
        rec["action"] = "ИСКЛЮЧИТЬ (на отскоке)"
        rec["fails"] = verdict.get("fails", [])
        rec["delta_shares"] = -count
        rec["delta_rub"] = -value
        rec["div_loss_rub"] = value * verdict.get("div_yield", 0.0) / 100.0
        return rec
    if target_weight is None:
        rec["action"] = ("ДЕРЖАТЬ (проходит, но вне целевого списка "
                         f"— балл {verdict.get('score', 0):.0f} ниже десятки)")
        rec["note"] = ("хотите включить — поднимите --max-positions "
                       f"выше {MAX_POSITIONS}")
        return rec
    delta_w = target_weight - (weight_now or 0.0)
    if abs(delta_w) <= args.band:
        rec["action"] = "ДЕРЖАТЬ"
        rec["note"] = (f"вес {weight_now:.1f}% в коридоре ±{args.band:.0f} п.п. "
                       f"от цели {target_weight:.1f}%")
        return rec
    if delta_w > 0:
        # Полная сумма портфеля выводится из веса позиции: total = value*100/weight.
        total_proxy = value * 100.0 / max(weight_now, 1e-9)
        rub = delta_w / 100.0 * total_proxy
        shares = int(rub / (price * lot)) * lot
        rec["action"] = "ДОКУПИТЬ"
        rec["delta_shares"] = shares
        rec["delta_rub"] = shares * price
        rec["note"] = (f"цель {target_weight:.1f}%, факт {weight_now:.1f}%: "
                       f"+{rub:.0f} ₽ до цели")
        return rec
    # Сокращение: показать потерю дивидендов — она рекуррентная, комиссия разовая.
    total_proxy = value * 100.0 / max(weight_now, 1e-9)
    rub = -delta_w / 100.0 * total_proxy
    shares = min(int(rub / (price * lot)) * lot, count)
    if shares == 0:
        rec["action"] = "ДЕРЖАТЬ"
        rec["note"] = "дельта меньше одного лота"
        return rec
    sold_rub = shares * price
    rec["action"] = "СОКРАТИТЬ"
    rec["delta_shares"] = -shares
    rec["delta_rub"] = -sold_rub
    rec["div_loss_rub"] = sold_rub * verdict.get("div_yield", 0.0) / 100.0
    rec["note"] = (f"цель {target_weight:.1f}%, факт {weight_now:.1f}%; продажа "
                   f"стоит ~{sold_rub * COMMISSION_PCT / 100:.0f} ₽ комиссии "
                   f"разово и −{rec['div_loss_rub']:.0f} ₽/год дивидендов")
    return rec


# ==============================================================================
# ВЫВОД
# ==============================================================================

def print_header(args: argparse.Namespace, scanned: int,
                 skipped_illiq: List[str], liquid_filter_on: bool) -> None:
    print("=" * 100)
    print("ПОРТФЕЛЬНЫЙ СКРИНЕР БАФФЕТА — MOEX   "
          f"{datetime.now(MSK):%d.%m.%Y %H:%M} МСК")
    print("=" * 100)
    print(f"Жёсткие критерии: кап ≥ {args.min_cap:.0f} млрд ₽ | P/E ≤ {args.max_pe:.0f} | "
          f"ROE(медиана 5 лет) ≥ {args.min_roe:.0f}% | Долг/EBITDA ≤ {args.max_debt:.1f} "
          f"(банки: NPL ≤ {args.bank_npl_max:.0f}%, капитал ≥ {args.bank_cap_min:.0f}%) | "
          f"прибыль ≥ {args.ni_years_min}/5 лет | выплаты > 0")
    print(f"Источники: MOEX ISS (цены, капитализация) + Смарт-Лаб (МСФО 2021–2025 + LTM)")
    print(f"Просканировано компаний: {scanned}"
          + (f"; отсеяны по ликвидности (кап 50+ млрд, оборот < "
             f"{UNIVERSE_TURNOVER_MIN_MLN:.0f} млн ₽): {', '.join(skipped_illiq)}"
             if skipped_illiq else ""))
    if not liquid_filter_on:
        print("ВНИМАНИЕ: биржа закрыта (нулевой оборот по крупным бумагам) — "
              "фильтр ликвидности за день не применялся, проверены все крупные.")
    print()


def print_passing(passed: List[Dict[str, Any]]) -> None:
    print(f"--- ЖЁСТКИЕ КРИТЕРИИ ПРОШЛИ: {len(passed)} ---")
    header = (f"{'Тикер':<7} {'Компания':<16} {'Сектор':<18} {'Цена':>9} "
              f"{'ДД%':>5} {'P/E':>6} {'ROE%':>6} {'Долг/EB':>8} {'Балл':>5} "
              f"{'Ур':>2}  Флаги")
    print(header)
    print("-" * len(header))
    for p in passed:
        price = f"{p['price']:.2f}" if p.get("price") else "—"
        debt = (fmt_opt(p.get("debt_ebitda_eff"), 2) if not p["is_bank"]
                else (f"NPL {fmt_opt(p.get('npl_2025'))}%" if p.get("npl_2025") is not None else "банк"))
        flags = list(p["flags"])
        if requires_nonqual_test(p.get("listlevel")):
            flags.insert(0, "ТЕСТ_НЕКВАЛУ")
        print(f"{p['ticker']:<7} {p['name'][:16]:<16} {p['sector'][:18]:<18} "
              f"{price:>9} {fmt_opt(p.get('div_yield')):>5} "
              f"{fmt_opt(p.get('pe_eff')):>6} {fmt_opt(p.get('roe_med')):>6} "
              f"{debt:>8} {p['score']:>5} {p.get('listlevel') or '-':>2}  "
              f"{','.join(flags)}")
    print()


def print_target(target: List[Dict[str, Any]]) -> None:
    print("--- ЦЕЛЕВОЙ ПОРТФЕЛЬ (веса по баллам качества, коридор "
          f"{MIN_WEIGHT:.0f}–{MAX_WEIGHT:.0f}%) ---")
    header = (f"{'#':>2}  {'Тикер':<7} {'Компания':<16} {'Вес%':>5} {'Цена':>9} "
              f"{'Лот':>5} {'На 100к ₽':>9}  Обоснование")
    print(header)
    print("-" * len(header))
    for i, p in enumerate(target, 1):
        price = p.get("price") or 0.0
        per_100k = p["target_weight_pct"] / 100.0 * 100000.0
        lots = int(per_100k / (price * p["lot"])) if price else 0
        basis = (f"балл {p['score']:.0f}: ROE {fmt_opt(p.get('roe_med'))}% "
                 f"(медиана 5 лет), P/E {fmt_opt(p.get('pe_eff'))}, ДД "
                 f"{fmt_opt(p.get('div_yield'))}%, прибыль {p.get('ni_pos_years')}/5 лет, "
                 f"выплаты {p.get('div_years')}/5 лет"
                 + (", Долг/EBITDA " + fmt_opt(p.get('debt_ebitda_eff'), 2)
                    if not p["is_bank"] and p.get("debt_ebitda_eff") is not None
                    else ", банк: NPL " + fmt_opt(p.get("npl_2025")) + "%"
                    if p["is_bank"] else ""))
        if requires_nonqual_test(p.get("listlevel")):
            basis += ("; ВНИМАНИЕ: бумага вне 1-2 уровней листинга — "
                      "неквалу брокер предложит тест")
        print(f"{i:>2}  {p['ticker']:<7} {p['name'][:16]:<16} "
              f"{p['target_weight_pct']:>5.1f} {price:>9.2f} {p['lot']:>5} "
              f"{lots * p['lot']:>9}  {basis}")
    print()
    print("Отрасли целевого портфеля: " + ", ".join(
        f"{sec} {w:.1f}%" for sec, w in sector_rollup(target)))
    for sec, w in sector_rollup(target):
        if w > SECTOR_WARN_PCT:
            print(f"  ! Отрасль «{sec}» весит {w:.1f}% > {SECTOR_WARN_PCT:.0f}% — "
                  "концентрация выше комфортной, рассмотреть лимит вручную.")
    print()


def print_near_miss(scored: List[Dict[str, Any]], top: int = 12) -> None:
    near = [s for s in scored
            if not s.get("passes") and len(s.get("fails", [])) == 1
            and s.get("status") == "ОК"]
    if not near:
        return
    near.sort(key=lambda s: (-s["score"], s["ticker"]))
    print("--- ПОЧТИ ПРОШЛИ (не хватило ровно одного критерия) ---")
    for s in near[:top]:
        print(f"  {s['ticker']:<7} {s['name'][:22]:<22} балл {s['score']:>5.1f}  "
              f"не хватает: {', '.join(s['fails'])}")
    print()


def print_audit(report: Dict[str, Any], args: argparse.Namespace) -> None:
    print("--- АУДИТ ТЕКУЩЕГО ПОРТФЕЛЯ (" + report["path"] + ") ---")
    recs = report["recs"]
    total = report["total_rub"]
    print(f"Стоимость бумаг: {report['shares_rub']:.0f} ₽, кэш: {report['cash']:.0f} ₽, "
          f"всего: {total:.0f} ₽")
    print()
    header = (f"{'Тикер':<7} {'Статус':<10} {'Цена':>9} {'Шт':>6} {'Стоим ₽':>10} "
              f"{'Вес%':>6} {'Цель%':>6}  Действие")
    print(header)
    print("-" * len(header))
    for r in recs:
        price = f"{r['price']:.2f}" if r.get("price") else "—"
        value = f"{r['value']:.0f}" if r.get("value") is not None else "—"
        weight = f"{r['weight_now']:.1f}" if r.get("weight_now") is not None else "—"
        target = (f"{r['target_weight']:.1f}" if r.get("target_weight") is not None
                  else "—")
        fails = (f" [провалы: {'; '.join(r['fails'])}]" if r.get("fails") else "")
        note = f" — {r['note']}" if r.get("note") else ""
        print(f"{r['ticker']:<7} {r['status']:<10} {price:>9} {r['count']:>6} "
              f"{value:>10} {weight:>6} {target:>6}  {r['action']}{fails}{note}")
    print()

    # --- Итоги сделок -------------------------------------------------------
    sells = [r for r in recs if r.get("delta_rub", 0.0) < 0]
    buys = [r for r in recs if r.get("delta_rub", 0.0) > 0]
    adds = report["additions"]
    div_loss_total = sum(r.get("div_loss_rub", 0.0) for r in sells)
    print("ИТОГО ПО РЕКОМЕНДАЦИЯМ:")
    for r in sells:
        extra = (f", потеря дивидендов −{r['div_loss_rub']:.0f} ₽/год"
                 if r["div_loss_rub"] > 0 else "")
        print(f"  продать {r['ticker']:<6} на {-r['delta_rub']:>10.0f} ₽{extra}")
    for r in buys:
        print(f"  докупить {r['ticker']:<5} на {r['delta_rub']:>10.0f} ₽ "
              f"(+{r['delta_shares']} шт)")
    for a in adds:
        div_gain = a["target_rub"] * a["div_yield"] / 100.0
        print(f"  добавить {a['ticker']:<5} на {a['target_rub']:>10.0f} ₽ "
              f"(вес {a['target_weight']:.1f}%, ожидаемые дивиденды "
              f"+{div_gain:.0f} ₽/год при ДД {a['div_yield']:.1f}%)")
    freed = sum(-r.get("delta_rub", 0.0) for r in sells)
    spent = (sum(r.get("delta_rub", 0.0) for r in buys)
             + sum(a["target_rub"] for a in adds))
    budget_gap = spent - freed - report["cash"]
    print(f"  освободится: {freed:.0f} ₽ | кэш сейчас: {report['cash']:.0f} ₽ | "
          f"потребуется на докупки/добавления: {spent:.0f} ₽")
    if budget_gap > 0:
        print(f"  ДЕФИЦИТ БЮДЖЕТА: {budget_gap:.0f} ₽ — внести деньги или "
              "пропорционально уменьшить добавления (цели в % останутся)")
    else:
        print(f"  ПРОФИЦИТ: {-budget_gap:.0f} ₽ остаётся в кэше")
    div_gain_total = sum(a["target_rub"] * a["div_yield"] / 100.0 for a in adds)
    if div_loss_total > 0 or div_gain_total > 0:
        print(f"  дивиденды: продажи заберут −{div_loss_total:.0f} ₽/год, "
              f"докупки/добавления дадут +"
              f"{div_gain_total + sum(r.get('delta_rub', 0.0) * (r.get('div_yield') or 0.0) / 100.0 for r in buys):.0f} ₽/год")

    # Замена исключаемых: кандидаты распределяются по позициям по очереди
    # (лучшая — первому исключаемому и т.д., по кругу, если кандидатов меньше).
    excluded = [r for r in recs if r["action"].startswith("ИСКЛЮЧИТЬ")]
    replacements = report["replacement_candidates"]
    if excluded and replacements:
        for k, r in enumerate(sorted(excluded, key=lambda x: -x["value"])):
            rep = replacements[k % len(replacements)]
            yield_old = (r.get("div_yield") or 0.0)
            delta_div = (r.get("value") or 0.0) * (rep["div_yield"] - yield_old) / 100.0
            print(f"  капитал из {r['ticker']:<5} -> {rep['ticker']} "
                  f"(балл {rep['score']:.0f}, ДД {rep['div_yield']:.1f}%) — "
                  f"чистый эффект по дивидендам: {delta_div:+.0f} ₽/год")

    # Диводоходность портфеля: сейчас и после приведения к цели.
    print(f"  диводоходность портфеля: сейчас {report['yield_now']:.1f}% -> "
          f"после ребалансировки {report['yield_target']:.1f}%")
    print()


# ==============================================================================
# ГЛАВНЫЙ СЦЕНАРИЙ
# ==============================================================================

def run(args: argparse.Namespace) -> int:
    session = create_session()

    # --- Портфель (до сканирования — чтобы включить его тикеры в вселенную) --
    portfolio = None
    if not args.force_first_run:
        data, err = load_portfolio_strict(args.portfolio)
        if err and err != "файл не найден":
            # Битый файл портфеля: fail-closed, никаких рекомендаций.
            print(f"ОШИБКА: {args.portfolio} не читается ({err}). "
                  "Рекомендации НЕ сформированы (fail-closed).")
            return 1
        if err == "файл не найден":
            print(f"Портфель {args.portfolio} не найден — считаю это первым "
                  "запуском и предлагаю целевую структуру.")
        portfolio = data

    positions: Dict[str, int] = {}
    cash = 0.0
    if portfolio is not None:
        positions, cash = extract_positions(portfolio)
        if not positions:
            print("Портфель пуст (нет позиций с count > 0) — считаю это первым "
                  "запуском и предлагаю целевую структуру.")

    # --- Биржа --------------------------------------------------------------
    print("Загружаю список акций с MOEX ISS…", flush=True)
    try:
        universe = fetch_moex_universe(session)
    except RuntimeError as e:
        print(f"ОШИБКА: {e}. Рекомендации НЕ сформированы (fail-closed).")
        return 1

    scan_list, skipped_illiq, liquid_filter_on = build_scan_list(
        universe, list(positions))
    if len(scan_list) < MIN_PAGES_PARSED:
        print(f"ОШИБКА: к сканированию подошло всего {len(scan_list)} компаний "
              f"(минимум {MIN_PAGES_PARSED}). Рекомендации НЕ сформированы.")
        return 1

    # --- Фундаменталка по каждой компании ----------------------------------
    print(f"Сканирую {len(scan_list)} компаний на Смарт-Лабе "
          "(МСФО 2021–2025 + LTM)…", flush=True)
    companies: List[Dict[str, Any]] = []
    no_data: List[str] = []
    for i, ticker in enumerate(scan_list, 1):
        m = fetch_company_metrics(session, ticker, universe, args.sl_delay)
        if i < len(scan_list):
            time.sleep(args.sl_delay)  # вежливая пауза между запросами
        if m["status"] == "НЕТ_ДАННЫХ_СТРАНИЦА":
            no_data.append(ticker)
        m = evaluate_company(m, args)
        companies.append(m)
        if i % 10 == 0 or i == len(scan_list):
            print(f"  … {i}/{len(scan_list)}", flush=True)

    parsed_ok = [c for c in companies if c["status"] in ("ОК", "НЕТ_ЦЕНЫ")]
    if len(parsed_ok) < MIN_PAGES_PARSED:
        print(f"ОШИБКА: распознано профилей {len(parsed_ok)} < {MIN_PAGES_PARSED}. "
              "Похоже, источник изменил формат. Рекомендации НЕ сформированы.")
        return 1
    if no_data:
        print(f"ВНИМАНИЕ: нет страницы финансовой отчётности у: "
              f"{', '.join(no_data)} — они не могли быть оценены и не попали "
              "в кандидаты.")

    # Оценка вселенной. Классы ао/ап одной компании объединяются.
    passed_all = [c for c in companies if c["passes"]]
    passed_all.sort(key=lambda c: (-c["score"], c["ticker"]))
    companies.sort(key=lambda c: (-c["score"], c["ticker"]))
    passed, merged = dedup_share_classes(passed_all)
    if merged:
        print("Объединение классов одной компании: " + "; ".join(merged))

    print_header(args, len(scan_list), skipped_illiq, liquid_filter_on)
    print_passing(passed)
    target = build_target_weights(passed, args)
    if not target:
        print("Ни одна компания не прошла жёсткие критерии. Ослабьте пороги "
              "(напр. --min-roe 12 --max-pe 12) и перезапустите.")
        print_near_miss(companies)
        return 1
    print_target(target)
    print_near_miss(companies)

    # --- Первый запуск: только целевая структура ---------------------------
    if not positions:
        print("РЕЖИМ ПЕРВОГО ЗАПУСКА: портфеля нет — купите позиции выше "
              "траншами, обновите portfolio.json после каждой сделки и "
              "перезапустите скрипт для аудита.")
        return 0

    # --- Аудит и ребалансировка ---------------------------------------------
    target_by_t = {p["ticker"]: p for p in target}
    recs: List[Dict[str, Any]] = []
    shares_rub = 0.0
    for ticker, count in sorted(positions.items()):
        sec = universe.get(ticker, {})
        verdict = next((c for c in companies if c["ticker"] == ticker), None)
        price = sec.get("price") or (verdict or {}).get("price")
        lot = sec.get("lot") or 1
        value = count * price if price else None
        if value:
            shares_rub += value
        recs.append({"ticker": ticker, "count": count, "price": price,
                     "lot": lot, "value": value})
    total = shares_rub + cash

    # Статусы и рекомендации.
    for rec in recs:
        t = rec["ticker"]
        sec = universe.get(t, {})
        verdict = next((c for c in companies if c["ticker"] == t), None)
        rec["weight_now"] = (rec["value"] / total * 100.0
                             if rec["value"] is not None and total > 0 else None)
        rec["div_yield"] = (verdict or {}).get("div_yield", 0.0)
        # Фонды (ETF/ПИФ) вне чек-листа — честно помечаем и не рекомендуем.
        if sec and sec.get("sectype") not in ("1", "2"):
            rec["status"] = "ФОНД"
            rec["action"] = "вне критериев Баффета — решение за владельцем"
            rec["target_weight"] = None
            rec["fails"] = []
            rec["note"] = ""
            continue
        if verdict is None:
            rec["status"] = "НЕТ_НА_БИРЖЕ"
            rec["action"] = "проверить тикер вручную"
            rec["target_weight"] = None
            rec["fails"] = []
            rec["note"] = ""
            continue
        rec["status"] = ("ПРОХОДИТ" if verdict["passes"]
                         else "НЕ_ПРОХОДИТ" if verdict["status"] == "ОК"
                         else verdict["status"])
        tw = target_by_t.get(t)
        rec["target_weight"] = tw["target_weight_pct"] if tw else None
        if tw is None and t.endswith("P"):
            # Преferred-класс той же компании: цель считается по базовому
            # тикеру (TATNP и TATN — одна компания).
            tw = target_by_t.get(t[:-1])
            if tw is not None:
                rec["target_weight"] = tw["target_weight_pct"]
                rec["same_company_as"] = t[:-1]
        rec.update(recommendation_for_holding(
            t, rec["count"], rec["price"], rec["lot"], rec["value"],
            rec["weight_now"], verdict, rec["target_weight"], args))
        if tw is not None and rec.get("same_company_as"):
            rec["note"] = (f"ап-класс одной компании с {rec['same_company_as']} "
                           + (f"; {rec['note']}" if rec.get("note") else ""))

    # Новые кандидаты: прошедшие критерии, которых нет в портфеле.
    additions: List[Dict[str, Any]] = []
    for p in target:
        if p["ticker"] in positions:
            continue
        additions.append({
            "ticker": p["ticker"], "name": p["name"],
            "target_weight": p["target_weight_pct"],
            "target_rub": p["target_weight_pct"] / 100.0 * total,
            "div_yield": p.get("div_yield", 0.0), "score": p["score"],
        })

    # Диводоходность сейчас / после приведения к целевым весам.
    y_now = sum((r["value"] or 0) * (r.get("div_yield") or 0) / 100.0
                for r in recs) / max(total, 1) * 100.0
    y_target = sum(p["target_weight_pct"] * p.get("div_yield", 0.0)
                   for p in target) / 100.0

    replacement_candidates = sorted(
        [p for p in target if p["ticker"] not in positions],
        key=lambda p: -p["score"])

    report = {
        "path": args.portfolio, "recs": recs, "additions": additions,
        "shares_rub": shares_rub, "cash": cash, "total_rub": total,
        "yield_now": y_now, "yield_target": y_target,
        "replacement_candidates": replacement_candidates,
    }
    print_audit(report, args)
    print("Скрипт ничего не покупает и не продаёт: исполните решения сами, "
          "затем обновите portfolio.json (count после каждой сделки).")
    return 0


# ==============================================================================
# САМОТЕСТЫ (--selftest, без сети)
# ==============================================================================

FIXTURE_PAGE = """
<table>
<tr><th colspan="2">Тест-Компании</th><td class="chartrow">&nbsp;</td>
<td><strong>2021</strong></td><td><strong>2022</strong></td>
<td><strong>2023</strong></td><td><strong>2024</strong></td>
<td><strong>2025</strong></td><td class="ltm_spc">&nbsp;</td>
<td class="editrow"><strong>LTM</strong></td></tr>
<tr><th>Чистая прибыль, млрд руб</th><th>?</th><td class="chartrow"></td>
<td>100</td><td>110</td><td>120</td><td>–</td><td>130</td>
<td class="ltm_spc">&nbsp;</td><td>140</td></tr>
<tr><th>ROE, %</th><th>?</th><td class="chartrow"></td>
<td>20%</td><td>21%</td><td>22%</td><td> </td><td>23%</td>
<td class="ltm_spc">&nbsp;</td><td>24%</td></tr>
<tr><th>P/E</th><th>?</th><td class="chartrow"></td>
<td>5.1</td><td>4.9</td><td>4.7</td><td>n/a</td><td>4.5</td>
<td class="ltm_spc">&nbsp;</td><td>4.3</td></tr>
<tr><th>Дивиденд, руб/акцию</th><th>?</th><td class="chartrow"></td>
<td>10</td><td>11</td><td>12</td><td>13</td><td>14</td>
<td class="ltm_spc">&nbsp;</td><td>15</td></tr>
<tr><th>Долг/EBITDA</th><th>?</th><td class="chartrow"></td>
<td>0.5</td><td>0.4</td><td>0.3</td><td>0.2</td><td>-0.1</td>
<td class="ltm_spc">&nbsp;</td><td>-0.2</td></tr>
<tr><th>Баланс стоимость, млрд руб</th><th>?</th><td class="chartrow"></td>
<td>50</td><td>60</td><td>70</td><td>80</td><td>90</td>
<td class="ltm_spc">&nbsp;</td><td>100</td></tr>
</table>
"""


def _approx(a: float, b: float, eps: float = 1e-6) -> bool:
    return abs(a - b) < eps


def run_selftest() -> int:
    checks = 0

    def ok(cond: bool, what: str) -> None:
        nonlocal checks
        if not cond:
            print(f"САМОТЕСТ ПРОВАЛЕН: {what}")
            sys.exit(1)
        checks += 1

    # --- Парсер чисел -------------------------------------------------------
    ok(parse_float_ru("1 313.4") == 1313.4, "пробел как разделитель тысяч")
    ok(parse_float_ru("11.6%") == 11.6, "проценты")
    ok(parse_float_ru("–") is None, "тире = нет данных")
    ok(parse_float_ru("") is None, "пустая ячейка")
    ok(parse_float_ru("1 152,8") == 1152.8, "запятая как десятичный разделитель")

    # --- Парсер страницы -----------------------------------------------------
    parsed = parse_fin_page(FIXTURE_PAGE)
    ok(parsed is not None, "страница распознана")
    ok(parsed["years"] == [2021, 2022, 2023, 2024, 2025], "годы 2021-2025")
    ni = parsed["rows"][LBL_NI]
    ok(ni[2021] == 100.0 and ni[2022] == 110.0, "ЧП 2021/2022")
    ok(ni[2024] is None, "прочерк в ЧП 2024 = None")
    ok(ni["_ltm"] == 140.0, "LTM ЧП")
    ok(parsed["rows"][LBL_ROE]["_ltm"] == 24.0, "LTM ROE")
    ok(parsed["rows"][LBL_PE][2025] == 4.5, "P/E 2025")
    ok(parsed["rows"][LBL_DIV_AO][2024] == 13.0, "дивиденды 2024")
    ok(parse_fin_page("<html>мусор</html>") is None, "мусорный HTML -> None")

    # --- resolve_page_ticker -------------------------------------------------
    ok(resolve_page_ticker("SBERP") == ["SBERP", "SBER"],
       "преф -> базовый тикер как запасной вариант")
    ok(resolve_page_ticker("LKOH") == ["LKOH"], "обычный тикер без изменений")

    # --- Метрики компании из фикстуры --------------------------------------
    m = {
        "ticker": "TST", "name": "Тест", "sector": "Прочее",
        "price": 100.0, "lot": 1, "cap_bln": 500.0, "valtoday_mln": 100.0,
        "is_bank": False, "status": "ОК", "flags": [],
        "ni": parsed["rows"][LBL_NI], "ni_ltm": 140.0,
        "roe": {y: parsed["rows"][LBL_ROE][y] for y in parsed["years"]},
        "roe_ltm": 24.0, "roe_artifact": False,
        "pe": {y: parsed["rows"][LBL_PE][y] for y in parsed["years"]},
        "pe_ltm": 4.3,
        "div": {y: parsed["rows"][LBL_DIV_AO][y] for y in parsed["years"]},
        "div_ltm": 15.0, "pref_class": False,
        "debt_ebitda": {y: parsed["rows"][LBL_DEBT_EBITDA][y]
                        for y in parsed["years"]},
        "debt_ebitda_ltm": -0.2, "bv_2025": 90.0,
        "ni_pos_years": 4, "div_years": 5,
        "roe_med": median_or_none(
            [parsed["rows"][LBL_ROE][y] for y in parsed["years"]]),
        "pe_eff": 4.3, "div_yield": 15.0, "div_latest": 15.0,
        "debt_ebitda_eff": -0.1,
        "ebitda_margin_ltm": 30.0, "npl_2025": None, "cap_ratio_2025": None,
    }
    args = argparse.Namespace(
        min_cap=MIN_CAP_BLN, max_pe=MAX_PE, min_roe=MIN_ROE,
        max_debt=MAX_DEBT_EBITDA, bank_npl_max=BANK_NPL_MAX,
        bank_cap_min=BANK_CAP_MIN, ni_years_min=NI_POS_YEARS_MIN,
        band=REBALANCE_BAND_PCT, max_positions=MAX_POSITIONS,
        min_weight=MIN_WEIGHT, max_weight=MAX_WEIGHT,
    )
    v = evaluate_company(m, args)
    ok(v["passes"], "образцовая компания проходит все критерии")
    ok(v["score"] > 70, f"балл образцовой компании {v['score']} > 70")

    # Провал по P/E.
    m_bad_pe = dict(m)
    m_bad_pe["pe_ltm"] = 44.0
    m_bad_pe["pe"] = {**m["pe"], 2025: 44.0}
    m_bad_pe["pe_eff"] = 44.0
    v2 = evaluate_company(m_bad_pe, args)
    ok(not v2["passes"] and any("P/E" in f for f in v2["fails"]),
       "P/E 44 проваливает критерий цены")

    # Провал по ROE.
    m_bad_roe = dict(m)
    m_bad_roe["roe"] = {y: 9.0 for y in parsed["years"]}
    m_bad_roe["roe_med"] = 9.0
    v3 = evaluate_company(m_bad_roe, args)
    ok(not v3["passes"] and any("ROE" in f for f in v3["fails"]),
       "ROE 9% проваливает критерий отдачи на капитал")

    # Банк с высоким NPL проваливает критерий долга.
    m_bank = dict(m)
    m_bank["is_bank"] = True
    m_bank["npl_2025"] = 9.0
    m_bank["cap_ratio_2025"] = 11.4
    v4 = evaluate_company(m_bank, args)
    ok(not v4["passes"] and any("NPL" in f for f in v4["fails"]),
       "NPL 9% проваливает банковский критерий")

    # Байбек-артефакт: ROE неприменим, но не провал.
    m_bb = dict(m)
    m_bb["roe"] = {y: 549.0 for y in parsed["years"]}
    m_bb["roe_artifact"] = True
    m_bb["bv_2025"] = -100.0
    m_bb["roe_med"] = None
    v5 = evaluate_company(m_bb, args)
    ok(v5["passes"] and any("КАПИТАЛ_ОТРИЦ" in f for f in v5["flags"]),
       "отрицательный капитал (байбек) -> флаг, не провал")

    # --- Веса целевого портфеля ----------------------------------------------
    mk = lambda t, s: {"ticker": t, "score": s}  # noqa: E731
    # Мало позиций (4 шт. не могут дать 100% в коридоре 5-15%): веса чисто
    # пропорциональны баллам, сумма ровно 100%.
    tgt = build_target_weights([mk("A", 90), mk("B", 80), mk("C", 70),
                                mk("D", 60)], args)
    ok(_approx(sum(p["target_weight_pct"] for p in tgt), 100.0),
       "сумма весов ровно 100%")
    ok(tgt[0]["target_weight_pct"] >= tgt[-1]["target_weight_pct"],
       "выше балл — не ниже вес")
    # 8 позиций: коридор 5-15% соблюдается и сумма ровно 100%.
    tgt2 = build_target_weights([mk("A", 90), mk("B", 80), mk("C", 70),
                                 mk("D", 60), mk("E", 50), mk("F", 40),
                                 mk("G", 30), mk("H", 20)], args)
    ok(_approx(sum(p["target_weight_pct"] for p in tgt2), 100.0),
       "8 позиций -> ровно 100%")
    ok(all(MIN_WEIGHT <= p["target_weight_pct"] <= MAX_WEIGHT for p in tgt2),
       f"все веса в коридоре {MIN_WEIGHT}-{MAX_WEIGHT}%")
    tgt3 = build_target_weights([mk("A", 100)] * 8, args)
    ok(_approx(sum(p["target_weight_pct"] for p in tgt3), 100.0),
       "8 равных баллов -> ровно 100%")

    # --- Коридор ребалансировки и лоты ---------------------------------------
    r_hold = recommendation_for_holding("A", 10, 100.0, 1, 50000.0, 25.0,
                                        v, 27.0, args)
    ok(r_hold["action"] == "ДЕРЖАТЬ", "дельта 2 п.п. — в коридоре, держать")
    # вес 25% при стоимости 20000 => весь портфель 80000, продать 10 п.п. = 8000 ₽.
    r_sell = recommendation_for_holding("A", 200, 100.0, 1, 20000.0, 25.0, v,
                                        15.0, args)
    ok(r_sell["action"] == "СОКРАТИТЬ", "дельта 10 п.п. — сокращать")
    ok(r_sell["delta_shares"] == -80, "продажа 8000 ₽ = 80 акций")
    ok(_approx(r_sell["div_loss_rub"], 8000.0 * 15.0 / 100.0),
       "потеря дивидендов = стоимость продажи × ДД")
    r_cap = recommendation_for_holding("A", 50, 100.0, 1, 20000.0, 25.0, v,
                                       15.0, args)
    ok(r_cap["delta_shares"] == -50,
       "продажа ограничена имеющимся количеством акций")
    # Докупка кратно лоту: лот 10, цена 100, цель +10 п.п. от 10% (весь портфель 100000).
    r_lot = recommendation_for_holding("A", 100, 100.0, 10, 10000.0, 10.0, v,
                                       20.0, args)
    ok(r_lot["action"] == "ДОКУПИТЬ" and r_lot["delta_shares"] == 100
       and r_lot["delta_shares"] % 10 == 0,
       "докупка кратно лоту")

    # --- Уровень листинга и тест для неквалов -------------------------------
    ok(requires_nonqual_test(3) and requires_nonqual_test(None),
       "3-й уровень и вне списков -> тест неквалу")
    ok(not requires_nonqual_test(1) and not requires_nonqual_test(2),
       "1-2 уровни -> без теста")

    # --- Портфель: строгое чтение --------------------------------------------
    import tempfile
    import os
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                     encoding="utf-8") as f:
        f.write('{"SBER": {"count": 5, "buy_price": 100}, "CASH": 1000}')
        tmp_path = f.name
    data, err = load_portfolio_strict(tmp_path)
    ok(err == "" and data is not None, "валидный portfolio.json читается")
    pos, cash_v = extract_positions(data)
    ok(pos == {"SBER": 5} and _approx(cash_v, 1000.0),
       "позиции и кэш извлечены, buy_price игнорируется")
    os.unlink(tmp_path)
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                     encoding="utf-8") as f:
        f.write("{битый json")
        tmp_path = f.name
    data2, err2 = load_portfolio_strict(tmp_path)
    ok(data2 is None and err2 != "", "битый portfolio.json -> ошибка fail-closed")
    os.unlink(tmp_path)

    print(f"САМОТЕСТЫ: ОК, {checks} проверок пройдено.")
    return 0


# ==============================================================================
# MAIN
# ==============================================================================

def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    parser = argparse.ArgumentParser(
        description="Портфельный скринер Баффета для MOEX: аудит портфеля "
                    "portfolio.json и предложения по ребалансировке")
    parser.add_argument("--portfolio", nargs="?", const=PORTFOLIO_FILE,
                        default=PORTFOLIO_FILE,
                        help=f"путь к файлу портфеля (по умолчанию {PORTFOLIO_FILE}); "
                             "отсутствие или пустой файл = первый запуск")
    parser.add_argument("--min-cap", type=float, default=MIN_CAP_BLN,
                        help="мин. капитализация, млрд руб. (критерий «крупный бизнес»)")
    parser.add_argument("--max-pe", type=float, default=MAX_PE,
                        help="макс. P/E по свежей прибыли")
    parser.add_argument("--min-roe", type=float, default=MIN_ROE,
                        help="мин. медиана ROE за 5 лет, %%")
    parser.add_argument("--max-debt", type=float, default=MAX_DEBT_EBITDA,
                        help="макс. Долг/EBITDA (нетто-кэш проходит)")
    parser.add_argument("--bank-npl-max", type=float, default=BANK_NPL_MAX,
                        help="банки: макс. NPL, %%")
    parser.add_argument("--bank-cap-min", type=float, default=BANK_CAP_MIN,
                        help="банки: мин. достаточность осн. капитала, %%")
    parser.add_argument("--ni-years-min", type=int, default=NI_POS_YEARS_MIN,
                        help="минимум прибыльных лет из последних пяти")
    parser.add_argument("--band", type=float, default=REBALANCE_BAND_PCT,
                        help="коридор весов для ребалансировки, п.п.")
    parser.add_argument("--max-positions", type=int, default=MAX_POSITIONS,
                        help="максимум позиций в целевом портфеле")
    parser.add_argument("--min-weight", type=float, default=MIN_WEIGHT,
                        help="мин. вес одной позиции в целевом портфеле, %%")
    parser.add_argument("--max-weight", type=float, default=MAX_WEIGHT,
                        help="макс. вес одной позиции в целевом портфеле, %%")
    parser.add_argument("--force-first-run", action="store_true",
                        help="игнорировать portfolio.json и показать целевую структуру")
    parser.add_argument("--sl-delay", type=float, default=SL_DELAY,
                        help="пауза между запросами к Смарт-Лабу, сек")
    parser.add_argument("--selftest", action="store_true",
                        help="самотесты без сети и выход")
    args = parser.parse_args()

    if args.selftest:
        return run_selftest()
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
