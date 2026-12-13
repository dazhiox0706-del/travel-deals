"""Поиск выгодных авиабилетов: Travelpayouts (данные Aviasales) -> Telegram + веб-страница.

Запуск:
    python finder.py                 # обычная проверка (нужны переменные окружения, см. README)
    python finder.py --demo --out X  # демо-данные без интернета, страница пишется в папку X
"""

from __future__ import annotations

import argparse
import html
import json
import os
import random
import statistics
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
API = "https://api.travelpayouts.com"
HISTORY_KEEP_DAYS = 30
BEST_PER_ROUTE = 3  # сколько самых дешёвых дат хранить на каждое направление

# Лоукостеры: багаж почти всегда платный, в цене только маленькая ручная кладь
LOWCOST = {
    "FR": "Ryanair", "RK": "Ryanair UK", "W6": "Wizz Air", "W4": "Wizz Air Malta",
    "W9": "Wizz Air UK", "5W": "Wizz Air Abu Dhabi", "U2": "easyJet", "EC": "easyJet Europe",
    "DS": "easyJet Switzerland", "EW": "Eurowings", "VY": "Vueling", "HV": "Transavia",
    "TO": "Transavia France", "PC": "Pegasus", "LS": "Jet2", "DY": "Norwegian",
    "D8": "Norwegian", "0B": "Blue Air", "V7": "Volotea", "XQ": "SunExpress", "FZ": "flydubai",
}

AIRLINES = {
    **LOWCOST, "OS": "Austrian", "LH": "Lufthansa", "TK": "Turkish Airlines", "LX": "Swiss",
    "KL": "KLM", "AF": "Air France", "LO": "LOT", "A3": "Aegean", "OA": "Olympic", "SN": "Brussels",
    "IB": "Iberia", "TP": "TAP Portugal", "AZ": "ITA Airways", "BA": "British Airways", "QR": "Qatar Airways",
    "EK": "Emirates", "EY": "Etihad", "OU": "Croatia Airlines", "JU": "Air Serbia", "RO": "Tarom",
    "FB": "Bulgaria Air", "KM": "KM Malta", "MS": "EgyptAir", "AT": "Royal Air Maroc", "UX": "Air Europa",
}

try:
    from zoneinfo import ZoneInfo

    LOCAL_TZ = ZoneInfo("Europe/Bratislava")
except Exception:  # на Windows без пакета tzdata
    LOCAL_TZ = timezone(timedelta(hours=1))


# ----------------------------------------------------------------- утилиты

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def http_get_json(url: str, token: str | None = None):
    req = urllib.request.Request(url, headers={"Accept-Encoding": "identity", "User-Agent": "travel-deals/1.0"})
    if token:
        req.add_header("X-Access-Token", token)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def month_list(n: int) -> list[str]:
    today = date.today()
    y, m = today.year, today.month
    out = []
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


# ----------------------------------------------------------------- справочники

def load_english_names(data_dir: Path, demo: bool) -> dict:
    """Код города -> 'Barcelona, Spain' (для поисковых ссылок Booking/Airbnb)."""
    path = data_dir / "cities_en.json"
    names = load_json(path, {})
    if names or demo:
        return names
    try:
        countries = {c["code"]: c.get("name") or "" for c in http_get_json(f"{API}/data/en/countries.json")}
        for c in http_get_json(f"{API}/data/en/cities.json"):
            country = countries.get(c.get("country_code", ""), "")
            name = c.get("name") or c["code"]
            names[c["code"]] = f"{name}, {country}" if country else name
        save_json(path, names)
    except Exception as exc:
        print(f"! Не удалось загрузить английские названия городов: {exc}", file=sys.stderr)
    return names


# Booking: коды фильтров (проверены на сайте 13.12.2026)
BK_HOTELS, BK_APARTMENTS = "ht_id=204", "ht_id=201"
BK_BREAKFAST, BK_HALF_BOARD = "mealplan=1", "mealplan=9"
BK_ALL_INCLUSIVE = "mealplan=4;mealplan=3"  # all-inclusive + «все приёмы пищи»


def stay_links(o: dict, en_names: dict, cfg: dict) -> list[tuple[str, str]]:
    city = en_names.get(o["dest"], o["dest"])
    checkin, checkout = o["dep"][:10], o["ret"][:10]
    base = {
        "ss": city, "checkin": checkin, "checkout": checkout, "group_adults": 2,
        "no_rooms": 1, "group_children": 0, "selected_currency": "EUR", "lang": "ru",
    }

    def booking(*filters: str) -> str:
        params = dict(base)
        if filters:
            params["nflt"] = ";".join(filters)
        return "https://www.booking.com/searchresults.html?" + urllib.parse.urlencode(params)

    max_night = int(cfg.get("hotel_max_price_per_night", 100))
    airbnb = (
        "https://www.airbnb.com/s/" + urllib.parse.quote(city.replace(", ", "--").replace(" ", "-"))
        + "/homes?" + urllib.parse.urlencode(
            {"checkin": checkin, "checkout": checkout, "adults": 2,
             "room_types[]": "Entire home/apt", "currency": "EUR"}, quote_via=urllib.parse.quote)
    )
    return [
        ("Все отели", booking(BK_HOTELS)),
        (f"Отели до {max_night} €", booking(BK_HOTELS, f"price=EUR-min-{max_night}-1")),
        ("С завтраком", booking(BK_HOTELS, BK_BREAKFAST)),
        ("Завтрак+ужин", booking(BK_HOTELS, BK_HALF_BOARD)),
        ("Всё включено", booking(BK_ALL_INCLUSIVE)),
        ("Апартаменты Booking", booking(BK_APARTMENTS)),
        ("Airbnb", airbnb),
    ]


def load_places(data_dir: Path, demo: bool) -> tuple[dict, dict]:
    """Города (код -> {name, country}) и страны (код -> название) на русском."""
    cities_path, countries_path = data_dir / "cities.json", data_dir / "countries.json"
    cities, countries = load_json(cities_path, {}), load_json(countries_path, {})
    if (cities and countries) or demo:
        return cities, countries
    try:
        raw_c = http_get_json(f"{API}/data/ru/cities.json")
        cities = {c["code"]: {"name": c.get("name") or c["code"], "country": c.get("country_code", "")} for c in raw_c}
        raw_k = http_get_json(f"{API}/data/ru/countries.json")
        countries = {c["code"]: c.get("name") or c["code"] for c in raw_k}
        save_json(cities_path, cities)
        save_json(countries_path, countries)
    except Exception as exc:  # без справочника работаем на кодах
        print(f"! Не удалось загрузить справочник городов: {exc}", file=sys.stderr)
    return cities, countries


# ----------------------------------------------------------------- получение цен

def fetch_offers(cfg: dict, token: str) -> list[dict]:
    offers = []
    dests = cfg.get("destinations") or [None]
    for origin in cfg["origins"]:
        for dest in dests:
            for month in month_list(cfg.get("months_ahead", 6)):
                params = {
                    "origin": origin, "departure_at": month, "one_way": "false",
                    "currency": "eur", "sorting": "price", "limit": 1000, "unique": "false",
                }
                if dest:
                    params["destination"] = dest
                url = f"{API}/aviasales/v3/prices_for_dates?" + urllib.parse.urlencode(params)
                try:
                    resp = http_get_json(url, token)
                except urllib.error.HTTPError as exc:
                    print(f"! {origin}->{dest or '*'} {month}: HTTP {exc.code} {exc.read()[:200]!r}", file=sys.stderr)
                    if exc.code in (401, 403):
                        raise SystemExit("Токен Travelpayouts не принят — проверьте секрет TRAVELPAYOUTS_TOKEN")
                    continue
                except Exception as exc:
                    print(f"! {origin}->{dest or '*'} {month}: {exc}", file=sys.stderr)
                    continue
                if not resp.get("success", True):
                    print(f"! {origin}->{dest or '*'} {month}: {resp.get('error')}", file=sys.stderr)
                    continue
                for r in resp.get("data", []):
                    offer = normalize(r, origin)
                    if offer:
                        offers.append(offer)
    return offers


def normalize(r: dict, origin: str) -> dict | None:
    try:
        dep = datetime.fromisoformat(r["departure_at"])
        ret = datetime.fromisoformat(r["return_at"]) if r.get("return_at") else None
    except (KeyError, ValueError):
        return None
    if ret is None:
        return None
    link = r.get("link") or ""
    return {
        "origin": origin,
        "origin_airport": r.get("origin_airport") or origin,
        "dest": r.get("destination") or r.get("destination_airport"),
        "dest_airport": r.get("destination_airport") or r.get("destination"),
        "price": float(r["price"]),
        "airline": r.get("airline", ""),
        "dep": dep.isoformat(),
        "ret": ret.isoformat(),
        "days": (ret.date() - dep.date()).days,
        "transfers": int(r.get("transfers") or 0),
        "return_transfers": int(r.get("return_transfers") or 0),
        "link": ("https://www.aviasales.com" + link) if link.startswith("/") else link,
    }


def demo_offers(cfg: dict) -> list[dict]:
    rnd = random.Random()
    dests = cfg.get("destinations") or ["BCN", "LIS", "ATH", "AYT", "LON", "ROM", "PMI", "TFS", "HRG", "MLA"]
    airlines = ["FR", "W6", "OS", "TK", "U2", "LH"]
    out = []
    start = date.today() + timedelta(days=10)
    for origin in cfg["origins"]:
        for dest in dests:
            for _ in range(6):
                d = start + timedelta(days=rnd.randint(0, 150))
                days = rnd.randint(cfg["trip_min_days"], cfg["trip_max_days"])
                dep = datetime(d.year, d.month, d.day, rnd.choice([6, 9, 14, 19]), 30, tzinfo=LOCAL_TZ)
                ret = dep + timedelta(days=days, hours=rnd.randint(-5, 5))
                out.append({
                    "origin": origin, "origin_airport": origin, "dest": dest, "dest_airport": dest,
                    "price": float(rnd.randint(35, 320)), "airline": rnd.choice(airlines),
                    "dep": dep.isoformat(), "ret": ret.isoformat(), "days": (ret.date() - dep.date()).days,
                    "transfers": rnd.choice([0, 0, 1, 2]), "return_transfers": rnd.choice([0, 1]),
                    "link": "https://www.aviasales.com/",
                })
    return out


# ----------------------------------------------------------------- анализ

def route_key(o: dict) -> str:
    return f"{o['origin']}-{o['dest']}-{o['dep'][:7]}"


def offer_key(o: dict) -> str:
    return f"{o['origin']}-{o['dest']}-{o['dep'][:10]}-{o['ret'][:10]}"


def filter_offers(offers: list[dict], cfg: dict, cities: dict) -> list[dict]:
    excl = set(cfg.get("exclude_countries", []))
    today = date.today().isoformat()
    seen, out = set(), []
    for o in sorted(offers, key=lambda x: x["price"]):
        if not o["dest"] or o["dest"] == o["origin"] or o["dep"][:10] < today:
            continue
        if not (cfg["trip_min_days"] <= o["days"] <= cfg["trip_max_days"]):
            continue
        if max(o["transfers"], o["return_transfers"]) > cfg["max_transfers"]:
            continue
        if cities.get(o["dest"], {}).get("country") in excl:
            continue
        k = offer_key(o)
        if k in seen:
            continue
        seen.add(k)
        out.append(o)
    return out


def analyse(offers: list[dict], cfg: dict, history: dict, now_ts: float) -> list[dict]:
    """Добавляет к предложениям 'typical' (обычная цена) и 'discount'; обновляет историю."""
    routes = history.setdefault("routes", {})
    cutoff = now_ts - HISTORY_KEEP_DAYS * 86400

    run_min: dict[str, float] = {}
    for o in offers:
        rk = route_key(o)
        run_min[rk] = min(run_min.get(rk, o["price"]), o["price"])

    for o in offers:
        past = [p for ts, p in routes.get(route_key(o), []) if ts >= cutoff]
        typical = statistics.median(past) if len(past) >= 3 else None
        o["typical"] = round(typical) if typical else None
        o["discount"] = round((1 - o["price"] / typical) * 100) if typical else None

    for rk, price in run_min.items():
        pts = [p for p in routes.get(rk, []) if p[0] >= cutoff]
        pts.append([now_ts, price])
        routes[rk] = pts
    for rk in list(routes):
        routes[rk] = [p for p in routes[rk] if p[0] >= cutoff]
        if not routes[rk]:
            del routes[rk]

    # на каждое направление (откуда-куда) оставляем несколько самых дешёвых дат
    per_route: dict[str, int] = {}
    kept = []
    for o in sorted(offers, key=lambda x: x["price"]):
        if o["price"] > cfg["max_price"]:
            continue
        rk = f"{o['origin']}-{o['dest']}"
        if per_route.get(rk, 0) >= BEST_PER_ROUTE:
            continue
        per_route[rk] = per_route.get(rk, 0) + 1
        kept.append(o)
    return kept


def pick_alerts(offers: list[dict], cfg: dict, history: dict) -> list[dict]:
    notified = history.setdefault("notified", {})
    today = date.today().isoformat()
    for k in [k for k in notified if k.split("-", 2)[2][:10] < today]:
        del notified[k]

    alerts = []
    for o in offers:
        good = o["price"] <= cfg["always_notify_below"] or (
            o["discount"] is not None and o["discount"] >= cfg["discount_percent"]
        )
        if not good:
            continue
        k = offer_key(o)
        prev = notified.get(k)
        if prev is not None and o["price"] > prev * 0.95:  # уже присылали, заметно не подешевело
            continue
        alerts.append(o)
    alerts.sort(key=lambda o: (-(o["discount"] or 0), o["price"]))
    alerts = alerts[: cfg["max_messages_per_run"]]
    for o in alerts:
        notified[offer_key(o)] = o["price"]
    return alerts


# ----------------------------------------------------------------- вывод

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def fmt_date(iso: str) -> str:
    d = datetime.fromisoformat(iso)
    return f"{d:%d.%m} ({WEEKDAYS[d.weekday()]}) {d:%H:%M}"


def baggage_note(airline: str) -> str:
    if airline in LOWCOST:
        return "лоукостер — в цене только маленькая ручная кладь, багаж за доплату"
    return "багаж часто включён — проверьте по ссылке"


def place(code: str, cities: dict, countries: dict) -> str:
    c = cities.get(code)
    if not c:
        return code
    country = countries.get(c.get("country", ""), "")
    return f"{c['name']}, {country}" if country else c["name"]


def telegram_text(o: dict, cities: dict, countries: dict) -> str:
    def stops(n):
        return "прямой" if n == 0 else f"{n} пересадка" if n == 1 else f"{n} пересадки"

    e = html.escape
    lines = [
        f"✈️ <b>{e(place(o['origin'], cities, countries))} → {e(place(o['dest'], cities, countries))}</b>",
        f"💶 <b>{o['price']:.0f} €</b> туда-обратно на 1 чел. (на двоих ≈ {o['price'] * 2:.0f} €)",
    ]
    if o.get("discount"):
        lines.append(f"📉 на {o['discount']}% дешевле обычного (обычно ≈ {o['typical']} €)")
    lines += [
        f"🛫 туда: {fmt_date(o['dep'])}, {stops(o['transfers'])}",
        f"🛬 обратно: {fmt_date(o['ret'])}, {stops(o['return_transfers'])}",
        f"🗓 {o['days']} дн. · {e(AIRLINES.get(o['airline'], o['airline']))}",
        f"🧳 {baggage_note(o['airline'])}",
        f'<a href="{e(o["link"], quote=True)}">✈️ Открыть билет</a>',
    ]
    if o.get("stays"):
        links = " · ".join(f'<a href="{e(url, quote=True)}">{e(label)}</a>' for label, url in o["stays"])
        lines.append(f"🏨 Жильё на эти даты: {links}")
    return "\n".join(lines)


def send_telegram(alerts: list[dict], cfg: dict, cities: dict, countries: dict) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    # TELEGRAM_CHAT_ID может содержать несколько номеров через запятую: группа, мама и т.д.
    chats = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
    if not alerts:
        return
    if not (token and chats):
        print("i Telegram не настроен — сообщения не отправлены")
        return
    for i, o in enumerate(alerts):
        text = telegram_text(o, cities, countries)
        if i == len(alerts) - 1 and cfg.get("page_url"):
            text += f'\n\n<a href="{html.escape(cfg["page_url"], quote=True)}">Все варианты на странице</a>'
        for chat in chats:
            body = urllib.parse.urlencode({
                "chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true",
            }).encode()
            try:
                urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=body, timeout=30)
            except urllib.error.HTTPError as exc:  # один недоступный чат не мешает остальным
                print(f"! Telegram ({chat}): HTTP {exc.code} {exc.read()[:300]!r}", file=sys.stderr)
            except Exception as exc:
                print(f"! Telegram ({chat}): {exc}", file=sys.stderr)


def build_page(offers: list[dict], cfg: dict, cities: dict, countries: dict, out_file: Path) -> None:
    rows = []
    for o in offers:
        c = cities.get(o["dest"], {})
        rows.append({
            **o,
            "from_name": place(o["origin"], cities, countries),
            "to_name": c.get("name", o["dest"]),
            "country": countries.get(c.get("country", ""), c.get("country", "")),
            "airline_name": LOWCOST.get(o["airline"], o["airline"]),
            "lowcost": o["airline"] in LOWCOST,
        })
    payload = {
        "updated": datetime.now(LOCAL_TZ).strftime("%d.%m.%Y %H:%M"),
        "max_price": cfg["max_price"],
        "discount_percent": cfg["discount_percent"],
        "offers": rows,
    }
    data = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    template = (ROOT / "page_template.html").read_text(encoding="utf-8")
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(template.replace("__DATA__", data), encoding="utf-8")


# ----------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="случайные данные без интернета и без Telegram")
    ap.add_argument("--out", type=Path, default=ROOT, help="куда писать data/ и docs/")
    args = ap.parse_args()

    cfg = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))
    data_dir = args.out / "data"
    cities, countries = load_places(ROOT / "data", args.demo)
    history = load_json(data_dir / "history.json", {})

    if args.demo:
        raw = demo_offers(cfg)
        # имитируем прошлые проверки, чтобы было с чем сравнивать
        now = datetime.now(timezone.utc).timestamp()
        for o in raw:
            history.setdefault("routes", {}).setdefault(route_key(o), [[now - h * 3600, o["price"] * 1.6] for h in (3, 2, 1)])
    else:
        token = os.environ.get("TRAVELPAYOUTS_TOKEN")
        if not token:
            raise SystemExit("Нет TRAVELPAYOUTS_TOKEN — см. README")
        raw = fetch_offers(cfg, token)

    offers = filter_offers(raw, cfg, cities)
    offers = analyse(offers, cfg, history, datetime.now(timezone.utc).timestamp())
    alerts = pick_alerts(offers, cfg, history)

    en_names = load_english_names(ROOT / "data", args.demo)
    for o in offers:
        o["stays"] = stay_links(o, en_names, cfg)

    if args.demo:
        print("\n\n".join(telegram_text(o, cities, countries) for o in alerts[:2]))
    else:
        send_telegram(alerts, cfg, cities, countries)

    save_json(data_dir / "history.json", history)
    build_page(offers, cfg, cities, countries, args.out / "docs" / "index.html")
    print(f"Получено {len(raw)}, подходит {len(offers)}, новых выгодных {len(alerts)}")


if __name__ == "__main__":
    main()
