import sqlite3
import unittest
from collections import Counter
from datetime import date
from decimal import Decimal

import requests

from prime.hw4 import init_cache, query, rates_for, report, week

XML = b'''<ValCurs Date="08.05.2025"><Valute><CharCode>CNY</CharCode><Nominal>100</Nominal><Value>52,0000</Value><VunitRate>0,5200</VunitRate></Valute></ValCurs>'''


class FakeResponse:
    def __init__(self, status):
        self.status_code = status
        self.content = XML


class FakeCBR:
    def __init__(self, failed_day=None, status=503):
        self.failed_day, self.status, self.calls = failed_day, status, Counter()

    def get(self, url, params, timeout):
        self.calls[params['date_req']] += 1
        return FakeResponse(self.status if params['date_req'] == self.failed_day else 200)


class RatesTest(unittest.TestCase):
    def setUp(self):
        self.days, self.currency = week(32)
        self.failed = self.days[4].strftime('%d/%m/%Y')
        self.db = init_cache(':memory:')
        self.rows = [{'day': str(d), 'attempts': 2, 'successful': 1, 'revenue_kopecks': 10400} for d in self.days]

    def tearDown(self):
        self.db.close()

    def test_failure_retry_recovery_and_cache(self):
        api = FakeCBR(self.failed, 503)
        data = report(self.rows, rates_for(self.db, self.days, self.currency, api, lambda _: None), self.currency)
        self.assertEqual(api.calls[self.failed], 3)
        self.assertEqual(len(data), 7)
        self.assertEqual(data[4]['revenue_kopecks'], 10400)
        self.assertIsNone(data[4]['revenue_currency'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM rates').fetchone()[0], 6)
        api = FakeCBR()
        data = report(self.rows, rates_for(self.db, self.days, self.currency, api, lambda _: None), self.currency)
        self.assertEqual(dict(api.calls), {self.failed: 1})
        self.assertEqual(data[4]['revenue_currency'], '200.00')
        self.assertEqual(data[4]['rate_day'], '2025-05-08')
        self.assertEqual(self.db.execute('SELECT count(*) FROM rates').fetchone()[0], 7)
        api = FakeCBR()
        again = report(self.rows, rates_for(self.db, self.days, self.currency, api, lambda _: None), self.currency)
        self.assertEqual(sum(api.calls.values()), 0)
        self.assertEqual(data, again)
        self.assertEqual(self.db.execute('SELECT count(*) FROM rates').fetchone()[0], 7)

    def test_403_does_not_retry_and_rubles_remain(self):
        api = FakeCBR(self.failed, 403)
        data = report(self.rows, rates_for(self.db, self.days, self.currency, api, lambda _: None), self.currency)
        self.assertEqual(api.calls[self.failed], 1)
        self.assertEqual(data[4]['revenue_kopecks'], 10400)
        self.assertIsNone(data[4]['revenue_currency'])
        self.assertIn('403', data[4]['error'])
        self.assertEqual(len(data), 7)


class QueryTest(unittest.TestCase):
    def test_week_bounds_and_missing_days(self):
        class Cursor:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def execute(self, sql, params):
                self.params = params
            def fetchall(self): return [(date(2025, 4, 9), 3, 2, Decimal('1234'))]
        class Client:
            def __init__(self): self.cur = Cursor()
            def cursor(self): return self.cur
        client = Client()
        days, _ = week(3)
        rows = query(client, 'postgres', days)
        self.assertEqual(client.cur.params[0].isoformat(), '2025-04-09T00:00:00+00:00')
        self.assertEqual(client.cur.params[1].isoformat(), '2025-04-16T00:00:00+00:00')
        self.assertEqual(rows[0]['revenue_kopecks'], 1234)
        self.assertEqual(rows[-1]['attempts'], 0)
        self.assertEqual(len(rows), 7)


if __name__ == '__main__':
    unittest.main()
