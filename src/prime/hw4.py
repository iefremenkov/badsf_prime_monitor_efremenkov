"""Недельная выручка, курсы ЦБ и сравнение хранилищ."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import logging
import os
import sqlite3
import statistics
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from xml.etree import ElementTree

from dotenv import load_dotenv
import requests

URL = "https://www.cbr.ru/scripts/XML_daily.asp"
LOG = logging.getLogger("hw4")


class AppError(Exception):
    """Безопасное для вывода сообщение приложения."""


def week(variant: int) -> tuple[list[date], str]:
    if variant < 1:
        raise AppError("Номер варианта должен быть положительным")
    first = date(2025, 4, 7) + timedelta(days=variant - 1)
    return [first + timedelta(days=i) for i in range(7)], ("USD", "CNY", "JPY")[(variant - 1) % 3]


def connect_pg():
    import psycopg
    dsn = os.environ.get("PRIME_DSN")
    if not dsn:
        raise AppError("Не задан PRIME_DSN")
    return psycopg.connect(dsn.replace("postgresql+psycopg://", "postgresql://", 1), connect_timeout=10)


def connect_ch():
    import clickhouse_connect
    keys = ("CH_HOST", "CH_PORT", "CH_USER", "CH_PASSWORD")
    missing = [key for key in keys if not os.environ.get(key)]
    if missing:
        raise AppError("Не заданы настройки: " + ", ".join(missing))
    return clickhouse_connect.get_client(host=os.environ["CH_HOST"], port=int(os.environ["CH_PORT"]),
                                         username=os.environ["CH_USER"], password=os.environ["CH_PASSWORD"],
                                         database=os.environ.get("CH_DATABASE", "default"), secure=True,
                                         connect_timeout=10, send_receive_timeout=60)


def query(client, backend: str, days: list[date], timings=None) -> list[dict]:
    start = datetime.combine(days[0], datetime.min.time(), tzinfo=timezone.utc)
    end = datetime.combine(days[-1] + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    if backend == "postgres":
        sql = """SELECT (paid_at AT TIME ZONE 'UTC')::date AS day, COUNT(*),
                 COUNT(*) FILTER (WHERE status = 'success'),
                 COALESCE(SUM(amount) FILTER (WHERE status = 'success'), 0) * 100
                 FROM prime.payments WHERE paid_at >= %s AND paid_at < %s GROUP BY 1 ORDER BY 1"""
        with client.cursor() as cursor:
            started = time.perf_counter()
            cursor.execute(sql, (start, end))
            rows = cursor.fetchall()
            elapsed = time.perf_counter() - started
    else:
        sql = """SELECT toDate(paid_at, 'UTC') AS day, count(), countIf(status = 'success'),
                 sumIf(amount, status = 'success') * 100
                 FROM prime.payments WHERE paid_at >= {start:DateTime64(6, 'UTC')}
                 AND paid_at < {end:DateTime64(6, 'UTC')} GROUP BY day ORDER BY day"""
        started = time.perf_counter()
        rows = client.query(sql, parameters={"start": start, "end": end}).result_rows
        elapsed = time.perf_counter() - started
    if timings is not None:
        timings.append(round(elapsed * 1000, 3))
    by_day = {str(row[0]): {"day": str(row[0]), "attempts": int(row[1]), "successful": int(row[2]),
                            "revenue_kopecks": int(Decimal(str(row[3])).quantize(Decimal('1'), rounding=ROUND_HALF_UP))} for row in rows}
    return [by_day.get(str(day), {"day": str(day), "attempts": 0, "successful": 0, "revenue_kopecks": 0}) for day in days]


def init_cache(path: str):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS rates (
        request_day TEXT NOT NULL, currency TEXT NOT NULL, rate_day TEXT NOT NULL,
        rate TEXT NOT NULL, PRIMARY KEY(request_day, currency))""")
    return db


def fetch_rate(day: date, currency: str, session=requests, sleep=time.sleep):
    reason = "неизвестная ошибка"
    for attempt in range(1, 4):
        try:
            response = session.get(URL, params={"date_req": day.strftime("%d/%m/%Y")}, timeout=5)
            code = response.status_code
            if code == 403:
                return None, "HTTP 403: доступ запрещён"
            if code == 429 or 500 <= code <= 599:
                reason = f"HTTP {code}"
            elif code != 200:
                return None, f"HTTP {code}"
            else:
                root = ElementTree.fromstring(response.content)
                rate_day = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
                for item in root.findall("Valute"):
                    if item.findtext("CharCode") == currency:
                        value = item.findtext("VunitRate")
                        rate = (Decimal(value.replace(",", ".")) if value else
                                Decimal(item.findtext("Value").replace(",", ".")) / Decimal(item.findtext("Nominal")))
                        if rate <= 0:
                            raise ValueError("курс должен быть положительным")
                        return (rate_day, rate), None
                return None, f"валюта {currency} отсутствует в ответе"
        except (requests.Timeout, requests.ConnectionError) as exc:
            reason = type(exc).__name__
        except (ElementTree.ParseError, KeyError, ValueError, ArithmeticError, AttributeError) as exc:
            return None, f"некорректный ответ ЦБ ({type(exc).__name__})"
        if attempt < 3:
            sleep(0.5 * attempt)
    return None, f"{reason}; попыток: 3"


def rates_for(db, days, currency, session=requests, sleep=time.sleep):
    result = {}
    for day in days:
        row = db.execute("SELECT rate_day, rate FROM rates WHERE request_day=? AND currency=?", (str(day), currency)).fetchone()
        if row:
            result[str(day)] = (row[0], Decimal(row[1]), None)
            continue
        rate, error = fetch_rate(day, currency, session, sleep)
        if error:
            LOG.warning("%s %s: %s", day, currency, error)
            result[str(day)] = (None, None, error)
        else:
            rate_day, value = rate
            db.execute("INSERT INTO rates VALUES (?, ?, ?, ?)", (str(day), currency, str(rate_day), str(value)))
            db.commit()
            result[str(day)] = (str(rate_day), value, None)
    return result


def report(rows, rates, currency):
    enriched = []
    for row in rows:
        rate_day, rate, error = rates[row["day"]]
        amount = (Decimal(row["revenue_kopecks"]) / 100 / rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if rate else None
        enriched.append({**row, "currency": currency, "rate_day": rate_day, "rub_per_unit": str(rate) if rate else None,
                         "revenue_currency": str(amount) if amount is not None else None, "error": error})
    return enriched


def peak_mib():
    if sys.platform == "win32":
        import psutil
        return psutil.Process().memory_info().peak_wset / 2**20
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (2**20 if sys.platform == "darwin" else 2**10)


def benchmark(backend, days, repeats):
    client = connect_pg() if backend == "postgres" else connect_ch()
    try:
        query(client, backend, days)
        timings = []
        for _ in range(repeats):
            rows = query(client, backend, days, timings)
        return {"backend": backend, "rows": rows, "times_ms": timings,
                "median_ms": statistics.median(timings), "peak_mib": round(peak_mib(), 3)}
    finally:
        client.close()


def main():
    load_dotenv()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("variant", help="Узнать свой вариант в PostgreSQL")
    for name in ("report", "compare", "_bench"):
        p = sub.add_parser(name)
        p.add_argument("--variant", type=int, required=True)
        if name == "report":
            p.add_argument("--cache", default="rates.sqlite3")
        else:
            p.add_argument("--repeats", type=int, default=3)
        if name == "_bench":
            p.add_argument("--backend", choices=("postgres", "clickhouse"), required=True)
    args = parser.parse_args()
    try:
        if args.command == "variant":
            client = connect_pg()
            try:
                with client.cursor() as cursor:
                    cursor.execute("SELECT variant FROM prime.hw3_variants WHERE login = current_user")
                    row = cursor.fetchone()
                if not row:
                    raise AppError("Вариант для текущего пользователя не найден")
                days, currency = week(int(row[0]))
                print(json.dumps({"variant": int(row[0]), "first_day": str(days[0]), "last_day": str(days[-1]), "currency": currency}, ensure_ascii=False))
            finally:
                client.close()
            return
        days, currency = week(args.variant)
        if args.command == "report":
            client = connect_pg()
            try:
                rows = query(client, "postgres", days)
            finally:
                client.close()
            with closing(init_cache(args.cache)) as db:
                output = report(rows, rates_for(db, days, currency), currency)
            print(json.dumps(output, ensure_ascii=False, indent=2))
        elif args.command == "_bench":
            if args.repeats < 3:
                raise AppError("Необходимо не менее трёх повторов")
            print(json.dumps(benchmark(args.backend, days, args.repeats), ensure_ascii=False))
        else:
            if args.repeats < 3:
                raise AppError("Необходимо не менее трёх повторов")
            results = []
            for backend in ("postgres", "clickhouse"):
                proc = subprocess.run([sys.executable, "-m", "prime.hw4", "_bench", "--variant", str(args.variant),
                                       "--repeats", str(args.repeats), "--backend", backend], capture_output=True, text=True)
                if proc.returncode:
                    print(f"{backend}: процесс замера завершился ошибкой; {proc.stderr.strip()}", file=sys.stderr)
                    return 1
                results.append(json.loads(proc.stdout))
            for a, b in zip(results[0]["rows"], results[1]["rows"]):
                if a != b:
                    raise AppError(f"Расхождение данных за {a['day']}: PostgreSQL {a}; ClickHouse {b}")
            print(json.dumps({"first_day": str(days[0]), "last_day": str(days[-1]), "results": results}, ensure_ascii=False, indent=2))
    except Exception as exc:
        # Сообщения драйверов могут содержать строку подключения и пароль.
        safe = str(exc) if isinstance(exc, AppError) else type(exc).__name__
        LOG.error("%s: %s", type(exc).__name__, safe)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
