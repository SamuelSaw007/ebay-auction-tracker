"""python -m unittest -v test_tracker   (no network, temp DB, fake clock)"""
import os, tempfile, time, unittest
from unittest import mock

os.environ['TRACKER_DB'] = os.path.join(tempfile.mkdtemp(), 'test.db')
os.environ['DATABASE_URL'] = ''  # never touch Supabase from tests, even if .env has it
import db, ebay, bot, tasks, trello, webapi

END = 1_800_000_000  # fake auction end
MIN = 60


def item(item_id='123456789012', end=END, **kw):
    return dict(item_id=item_id, marketplace='EBAY_US', title='Omega Seamaster $50 [vintage]', url='https://ebay.com/itm/' + item_id,
                image_url='', end_ts=end, price='50.00 USD', bids=3, auction=True, **kw)


class LinkParsing(unittest.TestCase):
    def test_links(self):
        cases = {
            'https://www.ebay.com/itm/123456789012': ('123456789012', 'EBAY_US'),
            'https://www.ebay.com/itm/Vintage-Omega-Watch/123456789012?hash=item1': ('123456789012', 'EBAY_US'),
            'https://www.ebay.co.uk/itm/123456789012#x': ('123456789012', 'EBAY_GB'),
            'ebay.com.au/itm/123456789012': ('123456789012', 'EBAY_AU'),
            'https://m.ebay.de/itm/123456789012': ('123456789012', 'EBAY_DE'),
            'https://www.ebay.com/sch/i.html?item=123456789012': ('123456789012', 'EBAY_US'),
            '123456789012': ('123456789012', 'EBAY_US'),
            'https://www.notebay.com/itm/123456789012': None,
            'https://www.ebay.com/sch/i.html?_nkw=omega': None,
            'https://www.ebay.com/itm/12345678901234567890': None,
            'hello': None,
        }
        for text, want in cases.items():
            self.assertEqual(ebay.parse_link(text), want, text)

    def test_short_link_and_free_text(self):
        with mock.patch.object(ebay, 'resolve', return_value='https://www.ebay.com/itm/987654321098?_trkparms=x') as r:
            self.assertEqual(ebay.find_item('look at this https://ebay.us/m/AbC123 nice'), ('987654321098', 'EBAY_US'))
            r.assert_called_once_with('https://ebay.us/m/AbC123')
        self.assertIsNone(ebay.find_item('no link here'))
        resolved = 'https://www.ebay.com/itm/366845575593?var=&mkevt=1'
        for short in ('https://ebay.io/m/f89iGA', 'ebay.io/m/f89iGA', 'https://ebay.to/abc'):
            with mock.patch.object(ebay, 'resolve', return_value=resolved) as r:
                self.assertEqual(ebay.find_item(short), ('366845575593', 'EBAY_US'), short)
                self.assertTrue(r.call_args.args[0].startswith('https://'))

    def test_problem(self):
        self.assertIn('ended', ebay.problem(item(), END + 1))
        self.assertIsNone(ebay.problem(item(), END - 1))
        bin_ = item() | {'auction': False, 'end_ts': 0, 'available': True}
        self.assertIsNone(ebay.problem(bin_, END), 'in-stock Buy It Now is watchable')
        self.assertIn('sold', ebay.problem(bin_ | {'available': False}, END))
        self.assertIn('sold', ebay.problem(bin_ | {'end_ts': END - 1}, END))

    def test_price_value(self):
        self.assertEqual(ebay.price_value('1,299.50 USD'), 1299.5)
        self.assertIsNone(ebay.price_value('? '))


class AlertTimes(unittest.TestCase):
    def test_alert_times(self):
        self.assertEqual(db.alert_times(END, [60, 15], END - 2 * 3600),
                         [(60, END - 60 * MIN, 'pending'), (15, END - 15 * MIN, 'pending')])
        # added 20 minutes before the end: the 60m reminder is already missed
        self.assertEqual(db.alert_times(END, [60, 15], END - 20 * MIN),
                         [(60, END - 60 * MIN, 'expired'), (15, END - 15 * MIN, 'pending')])

    def test_parse_offsets(self):
        self.assertEqual(db.parse_offsets('15, 60,60,1'), [60, 15, 1])
        for bad in ('', 'abc', '0', '-5,10'):
            self.assertRaises(ValueError, db.parse_offsets, bad)
        self.assertEqual(db.parse_offsets('', allow_empty=True), [])
        self.assertRaises(ValueError, db.parse_offsets, 'x', allow_empty=True)


class StateMachine(unittest.TestCase):
    def setUp(self):
        if os.path.exists(db.PATH):
            for suffix in ('', '-wal', '-shm'):
                try: os.remove(db.PATH + suffix)
                except FileNotFoundError: pass
        db.init()
        db.set_setting('chat_id', '42')
        self.sent = []  # (text, alert_id)
        self.fetched = item()

    def send(self, text, alert_id=None):
        self.sent.append((text, alert_id))
        return len(self.sent)  # fake message id

    def fetch(self, w):
        if isinstance(self.fetched, Exception):
            raise self.fetched
        return self.fetched

    def tick(self, t):
        bot.tick(t, send=self.send, fetch=self.fetch)

    def alert(self, offset):
        return db.q('SELECT * FROM alerts WHERE offset_min=?', (offset,))[0]

    def test_repeat_ack_expire(self):
        wid = db.add_watch(item(), 'test', END - 3 * 3600)
        self.assertIsNone(db.add_watch(item(), 'test', END - 3 * 3600), 'duplicate of active item must be blocked')

        self.tick(END - 61 * MIN)
        self.assertEqual(self.sent, [])

        t = END - 60 * MIN
        self.tick(t)                                   # 60m: one-off notice, no button
        self.assertEqual(len(self.sent), 1)
        self.assertIn('60m reminder', self.sent[0][0])
        self.assertNotIn('tap ✅', self.sent[0][0])
        self.assertIsNone(self.sent[0][1], '60m has no ✅ button')
        self.assertEqual(self.alert(60)['status'], 'delivered')
        self.tick(t + 10 * MIN)
        self.assertEqual(len(self.sent), 1, '60m never repeats')

        t15 = END - 15 * MIN
        self.fetched = item() | {'price': '75.00 USD', 'bids': 5}
        self.tick(t15)                                  # 15m: needs ✅, has button
        self.assertEqual(len(self.sent), 2)
        self.assertIn('tap ✅', self.sent[1][0])
        self.assertEqual(self.sent[1][1], self.alert(15)['id'])
        self.assertIn('75.00 USD', self.sent[1][0])     # re-fetched price
        self.tick(t15 + 2 * MIN)                        # before repeat interval: nothing
        self.assertEqual(len(self.sent), 2)
        self.tick(t15 + 3 * MIN)                        # repeat
        self.assertEqual(self.alert(15)['send_count'], 2)
        acked = db.ack('Sam', t15 + 4 * MIN, self.alert(15)['id'])  # button ack
        self.assertEqual((len(acked), self.alert(15)['acked_by']), (1, 'Sam'))
        self.tick(t15 + 9 * MIN)
        self.assertEqual(self.alert(15)['send_count'], 2, 'acked alert must not repeat')

        n = len(self.sent)
        self.tick(END - 1 * MIN)                        # 1m final alert, even though 15m was acked
        self.assertEqual(len(self.sent), n + 1)
        self.assertIn('1 minute left', self.sent[-1][0])
        self.assertIsNone(self.sent[-1][1], '1m has no ✅ button')
        self.assertEqual(self.alert(1)['status'], 'delivered')

        self.tick(END)                                  # auction over
        self.assertEqual({o: self.alert(o)['status'] for o in (60, 15, 1)}, {60: 'delivered', 15: 'acked', 1: 'delivered'})
        self.assertEqual(db.watch(wid)['active'], 0)
        n = len(self.sent)
        self.tick(END + 10 * MIN)
        self.assertEqual(len(self.sent), n, 'nothing after the end')

    def test_unacked_15m_repeats_until_end_and_1m_still_fires(self):
        db.add_watch(item(), 'test', END - 3 * 3600)
        for k in range(0, 15, 3):                       # 15m reminder at 15,12,9,6,3 min before end
            self.tick(END - 15 * MIN + k * MIN)
        self.assertEqual(self.alert(15)['send_count'], 5)
        self.tick(END - 1 * MIN)                        # final 1m alert alongside the outstanding 15m
        self.assertEqual(self.alert(1)['status'], 'delivered')
        self.tick(END)
        self.assertEqual(self.alert(15)['status'], 'expired', 'unacked 15m expires at the end')

    def test_ack_command_acks_all_outstanding(self):
        db.add_watch(item('111111111111'), 'test', END - 3 * 3600)
        db.add_watch(item('222222222222'), 'test', END - 3 * 3600)
        self.tick(END - 15 * MIN)
        self.assertEqual(len(self.sent), 2)
        rows = db.ack('Alex', END - 14 * MIN)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r['status'] for r in db.q('SELECT status FROM alerts WHERE offset_min=15')}, {'acked'})
        self.assertEqual({r['status'] for r in db.q('SELECT status FROM alerts WHERE offset_min=60')}, {'expired'},
                         'first tick at 15m: the overdue 60m is skipped as missed, not sent late')
        self.assertEqual({r['status'] for r in db.q('SELECT status FROM alerts WHERE offset_min=1')}, {'pending'})

    def test_404_warns_once_and_deactivates(self):
        wid = db.add_watch(item(), 'test', END - 3 * 3600)
        self.fetched = ebay.NotFound('x')
        self.tick(END - 60 * MIN)
        self.tick(END - 50 * MIN)
        self.tick(END - 15 * MIN)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('404', self.sent[0][0])
        self.assertEqual(db.watch(wid)['active'], 0)
        self.assertEqual({r['status'] for r in db.q('SELECT status FROM alerts')}, {'expired'})

    def test_send_failure_retries_and_restart_safe(self):
        db.add_watch(item(), 'test', END - 3 * 3600)
        def boom(text, alert_id=None): raise RuntimeError('network down')
        bot.tick(END - 60 * MIN, send=boom, fetch=self.fetch)
        self.assertEqual(self.alert(60)['status'], 'pending')
        # "restart": nothing in memory, state comes back from the DB
        self.tick(END - 59 * MIN)
        self.assertEqual(self.alert(60)['status'], 'delivered')

    def test_offset_change_and_remove(self):
        wid = db.add_watch(item(), 'test', END - 3 * 3600)
        db.set_setting('offsets', '30')
        db.ensure_alerts(END - 3 * 3600)
        self.assertEqual(sorted(r['offset_min'] for r in db.q('SELECT offset_min FROM alerts')), [30])
        db.deactivate(wid)
        self.tick(END - 30 * MIN)
        self.assertEqual(self.sent, [])
        self.assertIsNotNone(db.add_watch(item(), 'test', END - 3 * 3600), 'removed item can be re-added')

    def test_buy_it_now_drop_and_sold(self):
        T = END - 10 * 3600
        bin_ = item('333333333333', end=0) | {'auction': False, 'available': True, 'price': '100.00 USD'}
        wid = db.add_watch(bin_, 'test', T)
        self.assertEqual(db.q('SELECT * FROM alerts WHERE watch_id=?', (wid,)), [], 'Buy It Now gets no reminders')
        self.tick(T + 60)                                  # end_ts 0 must not count as "ended"
        self.assertEqual(db.watch(wid)['active'], 1)
        check = lambda t: bot.check_bins(t, send=self.send, fetch=self.fetch)

        self.fetched = bin_ | {'price': '80.00 USD'}
        check(T + 5 * MIN)                                 # too soon: checked every 15 min
        self.assertEqual(self.sent, [])
        check(T + 15 * MIN)                                # drop 100 -> 80
        self.assertEqual(len(self.sent), 1)
        self.assertIn('Price drop', self.sent[0][0])
        self.assertIn('80.00 USD', self.sent[0][0])
        self.assertIn('20%', self.sent[0][0])
        self.assertEqual(db.watch(wid)['price'], '80.00 USD')

        self.fetched = bin_ | {'price': '90.00 USD'}
        check(T + 30 * MIN)                                # rise: silent, but recorded
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(db.watch(wid)['price'], '90.00 USD')

        self.fetched = bin_ | {'price': '90.00 USD', 'available': False}
        check(T + 45 * MIN)                                # sold out
        self.assertEqual(len(self.sent), 2)
        self.assertIn('Sold or ended', self.sent[1][0])
        self.assertEqual(db.watch(wid)['active'], 0)
        check(T + 90 * MIN)
        self.assertEqual(len(self.sent), 2, 'sold message only once')

    def test_buy_it_now_404_is_sold(self):
        wid = db.add_watch(item('444444444444', end=0) | {'auction': False, 'available': True}, 'test', END - 3600)
        self.fetched = ebay.NotFound('x')
        bot.check_bins(END, send=self.send, fetch=self.fetch)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('Sold or ended', self.sent[0][0])
        self.assertEqual(db.watch(wid)['active'], 0)

    def test_parse_max(self):
        L = 'https://ebay.us/m/abc'
        cases = {f'{L} 500': (500.0, None), f'500 {L}': (500.0, None), f'{L} max 150': (150.0, None),
                 'max $1,250.50 https://www.ebay.com/itm/123456789012': (1250.5, '$'),  # bare $: ambiguous
                 f'{L} max $100 SGD': (100.0, 'SGD'), f'{L} US$1,250.50': (1250.5, 'USD'),
                 **{f'{L} max 100 {c}': (100.0, c) for c in ('GBP', 'EUR', 'USD', 'AUD', 'SGD', 'MYR')},
                 'ebay.com/itm/123456789012 99.9': (99.9, None),
                 f'{L}, max 150 MYR': (150.0, 'MYR'), f'{L}, max 150 myr': (150.0, 'MYR'), f'{L} max150myr': (150.0, 'MYR'),
                 f'{L} max: 150 MYR': (150.0, 'MYR'), f'{L} max=150MYR': (150.0, 'MYR'), f'{L} RM150': (150.0, 'MYR'),
                 f'{L} rm 150': (150.0, 'MYR'), f'{L} MYR 150': (150.0, 'MYR'), f'{L}\nmax bid 150 MYR': (150.0, 'MYR'),
                 f'max 150 MYR {L}': (150.0, 'MYR'), f'{L}, max 150 MYR pls': (150.0, 'MYR'),
                 f'{L} £80': (80.0, 'GBP'), f'{L} 80 gbp': (80.0, 'GBP'), f'{L} S$1,500.5': (1500.5, 'SGD'),
                 f'{L} 150 bid': (150.0, None),
                 '123456789012': None, 'https://ebay.io/m/f89iGA': None, 'https://www.ebay.com/itm/123456789012': None}
        for text, want in cases.items():
            self.assertEqual(bot.parse_max(text), want, text)

    def test_max_bid_warns_once_then_removes_at_20_percent(self):
        T = END - 3 * 3600
        wid = db.add_watch(item(), 'test', T, max_bid=100)
        check = lambda t: bot.check_max(t, send=self.send, fetch=self.fetch)
        self.fetched = item() | {'price': '100.00 USD'}
        check(T + 5 * MIN)                                 # equal to max: not "exceeded"
        self.assertEqual(self.sent, [])
        self.fetched = item() | {'price': '105.00 USD'}
        check(T + 6 * MIN)                                 # too soon: every 5 min until the last 15
        self.assertEqual(self.sent, [])
        check(T + 10 * MIN)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('Over your max', self.sent[0][0])
        self.assertIn('120.00 USD', self.sent[0][0], 'says where it gets removed')
        check(T + 15 * MIN)
        self.assertEqual(len(self.sent), 1, 'over-max notice only once')
        self.fetched = item() | {'price': '120.00 USD'}
        check(T + 20 * MIN)                                # exactly +20%: removed
        self.assertEqual(len(self.sent), 2)
        self.assertIn('Removed', self.sent[1][0])
        self.assertEqual(db.watch(wid)['active'], 0)
        self.assertEqual(db.q("SELECT COUNT(*) AS n FROM alerts WHERE watch_id=? AND status='pending'", (wid,))[0]['n'], 0)

    def test_max_bid_checked_every_minute_near_end_and_via_reminders(self):
        T = END - 14 * MIN
        db.add_watch(item(), 'test', END - 3 * 3600, max_bid=40)
        db.q('UPDATE watches SET checked_ts=?', (T - 60,))
        self.fetched = item() | {'price': '45.00 USD'}
        bot.check_max(T, send=self.send, fetch=self.fetch)  # last 15 min: one minute is enough
        self.assertIn('Over your max', self.sent[0][0])
        self.fetched = item() | {'price': '60.00 USD'}     # the 1m reminder's refresh removes it; no reminder sent
        self.tick(END - MIN)
        self.assertEqual(len(self.sent), 2)
        self.assertIn('Removed', self.sent[1][0])

    def test_reminder_shows_max(self):
        w = db.watch(db.add_watch(item(), 'test', END - 3600, max_bid=40))
        self.assertIn('Your max: <b>40.00 USD</b> ⚠️ exceeded', bot.alert_text(w, 15, END - 900))
        self.assertNotIn('Your max', bot.alert_text(db.watch(db.add_watch(item('2' * 12), 'test', END - 3600)), 15))

    def test_show_currency(self):
        L = 'https://ebay.us/m/abc'
        for text, want in {f'{L} USD': 'USD', f'{L}, myr': 'MYR', f'{L} RM': 'MYR', f'usd {L}': 'USD', f'{L} $': '$',
                           f'{L}': None, f'{L} 150': None, f'{L} max 150 MYR': None, f'{L} pls': None}.items():
            self.assertEqual(bot.parse_show_cur(text), want, text)
        bot._rates.clear()
        with mock.patch.object(ebay, 'lookup', return_value=item()), \
                mock.patch.object(ebay, 'convert', return_value=4.5) as cv:  # 1 USD = 4.5 MYR
            self.assertIn('Which dollar?', bot.add_from_text(f'{L} $', 'Sam', END - 3600))
            self.assertFalse(db.is_watched(item()['item_id']), 'bare $ changes nothing')
            r = bot.add_from_text(f'{L}, myr', 'Sam', END - 3600)
            self.assertIn('Watching', r)
            self.assertIn('225.00 MYR (50.00 USD)', r)
            w = db.q('SELECT * FROM watches')[0]
            self.assertEqual(w['show_cur'], 'MYR')
            self.assertIn('Current bid: <b>225.00 MYR (50.00 USD)</b>', bot.alert_text(w, 15, END - 900))
            self.assertIn('225.00 MYR (50.00 USD)', bot.list_text(END - 900))
            bot.add_from_text(f'{L} 60', 'Sam', END - 3600)  # max-bid parsing still works on a watched link
            self.assertIn('Your max: <b>270.00 MYR (60.00 USD)</b>', bot.alert_text(db.watch(w['id']), 15, END - 900))
            self.assertEqual(cv.call_count, 2, 'rate looked up once (check) + once (cached after)')
            self.assertIn('prices in <b>USD</b>', bot.add_from_text(f'{L} USD', 'Sam', END - 3600))
            self.assertIsNone(db.watch(w['id'])['show_cur'], "the listing's own currency = back to normal")
            self.assertIn('Current bid: <b>50.00 USD</b>', bot.alert_text(db.watch(w['id']), 15, END - 900))
        with mock.patch.object(ebay, 'lookup', return_value=item()), \
                mock.patch.object(ebay, 'convert', side_effect=ValueError('Unknown or unsupported currency: XYZ.')):
            self.assertIn('Not changed', bot.add_from_text(f'{L} xyz', 'Sam', END - 3600))
            db.q("UPDATE watches SET show_cur='EUR'")
            bot._rates.clear()
            self.assertIn('Current bid: <b>50.00 USD</b>', bot.alert_text(db.watch(w['id']), 15, END - 900),
                          'a failed rate lookup never blocks a reminder')

    def test_fetch_uses_sellers_currency(self):
        body = {'title': 'T', 'itemEndDate': '2026-12-30T10:00:00.000Z', 'buyingOptions': ['AUCTION'], 'bidCount': 2,
                'currentBidPrice': {'value': '7.82', 'currency': 'GBP', 'convertedFromValue': '9.99', 'convertedFromCurrency': 'USD'}}
        resp = mock.Mock(status_code=200, json=lambda: body, raise_for_status=lambda: None)
        with mock.patch.object(ebay, 'token', return_value='t'), mock.patch.object(ebay.requests, 'get', return_value=resp):
            self.assertEqual(ebay.fetch('327476281085', 'EBAY_GB')['price'], '9.99 USD')
            del body['currentBidPrice']['convertedFromValue'], body['currentBidPrice']['convertedFromCurrency']
            self.assertEqual(ebay.fetch('327476281085', 'EBAY_GB')['price'], '7.82 GBP', 'no conversion: as given')

    def test_refresh_carries_max_and_show_cur_to_native_currency(self):
        gb = lambda iid: item(iid) | {'price': '7.82 GBP'}
        us = lambda iid: item(iid) | {'price': '9.99 USD'}
        a = db.add_watch(gb('1' * 12), 'test', END - 3600, max_bid=8.0)                       # typed in GBP (old listing currency)
        b = db.add_watch(gb('2' * 12), 'test', END - 3600, max_bid=40.0, max_input='200.00 MYR')  # typed in MYR
        c = db.add_watch(gb('3' * 12), 'test', END - 3600, max_bid=11.75, max_input='15.00 USD')  # typed in USD
        db.q("UPDATE watches SET show_cur='USD' WHERE id=?", (a,))
        with mock.patch.object(ebay, 'convert', side_effect=lambda v, f, t: {('GBP', 'USD'): 1.27, ('MYR', 'USD'): .2222}[(f, t)] * v) as cv:
            for wid, iid in ((a, '1'), (b, '2'), (c, '3')):
                bot.refresh(db.watch(wid), us(iid * 12), END - 1800)
        w = db.watch(a)
        self.assertEqual((w['price'], w['max_bid'], w['max_input'], w['show_cur']), ('9.99 USD', 10.16, '8.00 GBP', None))
        self.assertEqual((db.watch(b)['max_bid'], db.watch(b)['max_input']), (44.44, '200.00 MYR'), 're-derived from what was typed')
        self.assertEqual((db.watch(c)['max_bid'], db.watch(c)['max_input']), (15.0, None), 'typed in USD: exact, no conversion')
        self.assertEqual(cv.call_count, 2)
        seen = []
        bot.check_max(END - 1400, send=self.send, fetch=lambda w: seen.append(w['id']) or us(w['item_id'][0] * 12))
        self.assertEqual(sorted(seen), sorted([a, b, c]), 'the max-bid check really ran')
        self.assertEqual(self.sent, [], 'no false over-max alert after the switch (9.99 < 10.16)')
        d = db.add_watch(gb('4' * 12), 'test', END - 3600, max_bid=8.0)
        with mock.patch.object(ebay, 'convert', side_effect=ValueError('rates down')):
            with self.assertRaises(ValueError):
                bot.refresh(db.watch(d), us('4' * 12), END - 1800)
        self.assertEqual((db.watch(d)['price'], db.watch(d)['max_bid']), ('7.82 GBP', 8.0), 'nothing half-migrated')

    def test_intake_sets_and_updates_max(self):
        with mock.patch.object(ebay, 'lookup', return_value=item()):
            r = bot.add_from_text('https://ebay.us/m/x 45', 'Sam', END - 3600)
            self.assertIn('Max bid: <b>45.00 USD</b>', r)
            self.assertEqual(db.q('SELECT max_bid FROM watches')[0]['max_bid'], 45)
            db.q('UPDATE watches SET max_state=1')
            self.assertIn('Max bid set to <b>70.00 USD</b>', bot.add_from_text('https://ebay.us/m/x 70', 'Sam', END - 3600))
            w = db.q('SELECT * FROM watches')[0]
            self.assertEqual((w['max_bid'], w['max_state']), (70, 0), 're-paste changes the max and re-arms the notice')
            self.assertIn('Already on the watchlist', bot.add_from_text('https://ebay.us/m/x', 'Sam', END - 3600))
        with mock.patch.object(ebay, 'lookup', return_value=item('3' * 12)):
            self.assertIn('Not added', bot.add_from_text('https://ebay.us/m/y 40', 'Sam', END - 3600))  # 50 is +25%
        with mock.patch.object(ebay, 'lookup', return_value=item('5' * 12) | {'price': '30.00 USD'}), \
                mock.patch.object(ebay, 'convert', return_value=36.387) as cv:
            r = bot.add_from_text('https://ebay.us/m/w, max 150 MYR', 'Sam', END - 3600)
            cv.assert_called_once_with(150.0, 'MYR', 'USD')
            self.assertIn('Max bid: <b>36.39 USD (150.00 MYR)</b>', r)
            w = db.q('SELECT * FROM watches WHERE item_id=?', ('5' * 12,))[0]
            self.assertEqual((w['max_bid'], w['max_input']), (36.39, '150.00 MYR'))
            self.assertIn('36.39 USD (150.00 MYR)', bot.alert_text(w, 15, END - 900))
        with mock.patch.object(ebay, 'lookup', return_value=item('6' * 12)), \
                mock.patch.object(ebay, 'convert', side_effect=ValueError('Unknown or unsupported currency: XYZ.')):
            self.assertIn('Unknown or unsupported currency', bot.add_from_text('https://ebay.us/m/v max 150 xyz', 'Sam', END - 3600))
            self.assertFalse(db.is_watched('6' * 12), 'a max that cannot be converted is not silently dropped')
        with mock.patch.object(ebay, 'lookup', return_value=item('7' * 12)), mock.patch.object(ebay, 'convert') as cv:
            bot.add_from_text('https://ebay.us/m/u max 60 usd', 'Sam', END - 3600)
            cv.assert_not_called()  # same currency as the listing
        with mock.patch.object(ebay, 'lookup', return_value=item('8' * 12)):
            self.assertIn('Which dollar?', bot.add_from_text('https://ebay.us/m/t max $100', 'Sam', END - 3600))
            self.assertFalse(db.is_watched('8' * 12), 'bare $ asks for a code instead of guessing USD')
        bin_ = item('4' * 12, end=0) | {'auction': False, 'available': True}
        with mock.patch.object(ebay, 'lookup', return_value=bin_):
            bot.add_from_text('https://ebay.us/m/z 40', 'Sam', END - 3600)
            self.assertIsNone(db.q('SELECT max_bid FROM watches WHERE item_id=?', ('4' * 12,))[0]['max_bid'],
                              'Buy It Now ignores an amount')

    def test_daily_digest_8pm_myt_once(self):
        eight_pm = 1_800_007_200 - (1_800_007_200 + 8 * 3600) % 86400 + 20 * 3600  # 20:00 MYT on some day
        db.add_watch(item('600000000001', end=eight_pm + 3 * 3600), 'test', eight_pm - 3600, max_bid=40)
        db.add_watch(item('600000000002', end=eight_pm + 17 * 3600), 'test', eight_pm - 3600)  # beyond 16 h
        db.add_watch(item('600000000003', end=0) | {'auction': False}, 'test', eight_pm - 3600)  # Buy It Now
        d = lambda t: bot.digest(t, send=self.send)
        d(eight_pm - 60)                                   # 19:59: not yet
        self.assertEqual(self.sent, [])
        d(eight_pm + 30)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('next 16 hours (1)', self.sent[0][0])
        self.assertIn('600000000001', self.sent[0][0])
        self.assertIn('23:00', self.sent[0][0])
        self.assertIn('max 40.00 USD ⚠️', self.sent[0][0])
        d(eight_pm + 90)
        self.assertEqual(len(self.sent), 1, 'once per day')
        d(eight_pm + 86400 + 30)                           # next day, nothing left in the window
        self.assertEqual(len(self.sent), 1, 'no auctions, no message')

    def test_calendar_query(self):
        T = END - 3 * 86400
        db.add_watch(item('500000000001', end=END), 'test', T)                    # live auction in range
        gone = db.add_watch(item('500000000002', end=END + 60), 'test', T)        # removed early: hide
        db.deactivate(gone)
        ended = db.add_watch(item('500000000003', end=END - 3600), 'test', T)     # actually ended: show
        db.deactivate(ended)
        db.add_watch(item('500000000004', end=0) | {'auction': False}, 'test', T)  # Buy It Now: never on calendar
        db.add_watch(item('500000000005', end=END + 8 * 86400), 'test', T)        # outside the week
        got = [w['item_id'] for w in db.auctions_between(END - 86400, END + 86400, END)]
        self.assertEqual(got, ['500000000003', '500000000001'])

    def test_migration_adds_columns(self):
        with db.tx() as run:
            run('DROP TABLE alerts'); run('DROP TABLE watches')
            run('CREATE TABLE watches(id INTEGER PRIMARY KEY, item_id TEXT NOT NULL, marketplace TEXT, title TEXT, url TEXT,'
                ' image_url TEXT, end_ts BIGINT NOT NULL, price TEXT, bids INTEGER, added_by TEXT,'
                ' active INTEGER NOT NULL DEFAULT 1, created_at BIGINT NOT NULL)')
            run("INSERT INTO watches(item_id, end_ts, created_at, title, url) VALUES('1', 5, 1, 't', 'u')")
        db.init()
        w = db.q('SELECT * FROM watches')[0]
        self.assertEqual((w['auction'], w['checked_ts']), (1, None), 'old rows become auctions')

    def test_tick_lease_blocks_overlap(self):
        self.assertTrue(db.claim_tick(1000))
        self.assertFalse(db.claim_tick(1010), 'second overlapping cron call must not run')
        self.assertTrue(db.claim_tick(1060), 'lease expires if a call crashed')
        db.release_tick()
        self.assertTrue(db.claim_tick(1061))
        db.release_tick()
        with mock.patch.object(bot, 'tick'), mock.patch.object(bot, 'flush_outbox'):
            self.assertEqual(bot.run_tick(2000), 'ok')
            self.assertTrue(db.claim_tick(2001), 'run_tick releases the lease')

    def test_request_secrets(self):
        with mock.patch.dict(os.environ, {'CRON_SECRET': 's3cret'}):
            self.assertTrue(bot.authorized('s3cret', 'CRON_SECRET'))
            self.assertFalse(bot.authorized('wrong', 'CRON_SECRET'))
            self.assertFalse(bot.authorized(None, 'CRON_SECRET'))
        with mock.patch.dict(os.environ, {'CRON_SECRET': ''}):
            self.assertFalse(bot.authorized('', 'CRON_SECRET'), 'unset secret must refuse, not allow')

    def msg(self, text, now=END - 3600):
        """Simulate a group message; returns the Telegram API calls the bot made."""
        calls = []
        def fake_tg(method, **p):
            calls.append((method, p))
            return {'message_id': 99}
        with mock.patch.object(bot, 'tg', side_effect=fake_tg):
            bot.handle({'message': {'text': text, 'chat': {'id': 42}, 'from': {'id': 7, 'first_name': 'Sam'}}}, now)
        return calls

    def tap(self, data, now=END - 3600):
        calls = []
        with mock.patch.object(bot, 'tg', side_effect=lambda m, **p: calls.append((m, p)) or {}):
            bot.handle({'callback_query': {'id': 'cb', 'data': data, 'from': {'id': 7, 'first_name': 'Sam'},
                                           'message': {'message_id': 5, 'chat': {'id': 42}}}}, now)
        return calls

    def test_remove_menu_and_button(self):
        a = db.add_watch(item('600000000001'), 'test', END - 3 * 3600)
        b = db.add_watch(item('600000000002'), 'test', END - 3 * 3600)
        calls = self.msg('/remove')
        kb = calls[0][1]['reply_markup']['inline_keyboard']
        self.assertEqual([row[0]['callback_data'] for row in kb], [f'rm:{a}', f'rm:{b}', 'rmall'])
        self.assertTrue(kb[0][0]['text'].startswith('🗑 '))

        calls = self.tap(f'rm:{a}')
        self.assertEqual(db.watch(a)['active'], 0)
        self.assertEqual({r['status'] for r in db.q('SELECT status FROM alerts WHERE watch_id=?', (a,))}, {'expired'})
        self.assertEqual(db.watch(b)['active'], 1, 'only the tapped watch is removed')
        edit = [p for m, p in calls if m == 'editMessageText'][0]
        self.assertIn('Removed', edit['text'])
        self.assertIn('by Sam', edit['text'])

        calls = self.tap(f'rm:{a}')                    # second tap on a stale menu
        self.assertEqual([p['text'] for m, p in calls if m == 'answerCallbackQuery'], ['Already removed'])

    def test_remove_all_needs_confirm(self):
        ids = [db.add_watch(item(f'70000000000{i}'), 'test', END - 3 * 3600) for i in range(3)]
        kb = self.msg('/remove')[0][1]['reply_markup']['inline_keyboard']
        self.assertEqual(kb[-1][0], {'text': '🗑 Remove all (3)', 'callback_data': 'rmall'})

        calls = self.tap('rmall')                        # first tap only asks
        self.assertEqual(len(db.active_watches()), 3)
        confirm = [p for m, p in calls if m == 'editMessageText'][0]
        self.assertEqual([b['callback_data'] for b in confirm['reply_markup']['inline_keyboard'][0]], ['rmall!', 'rmno'])

        self.tap('rmno')                                 # cancel keeps everything
        self.assertEqual(len(db.active_watches()), 3)

        calls = self.tap('rmall!')                       # confirm removes all, stops their reminders
        self.assertEqual(db.active_watches(), [])
        self.assertEqual({r['status'] for r in db.q('SELECT status FROM alerts')}, {'expired'})
        done = [p for m, p in calls if m == 'editMessageText'][0]
        self.assertIn('Removed all 3 watches (by Sam)', done['text'])

        calls = self.tap('rmall!')                       # stale confirm button
        self.assertIn('already empty', [p for m, p in calls if m == 'editMessageText'][0]['text'])

    def test_remove_all_hidden_for_single_watch(self):
        db.add_watch(item('700000000009'), 'test', END - 3 * 3600)
        kb = self.msg('/remove')[0][1]['reply_markup']['inline_keyboard']
        self.assertEqual(len(kb), 1)

    def test_remove_by_link(self):
        a = db.add_watch(item('600000000003'), 'test', END - 3 * 3600)
        calls = self.msg('/remove https://www.ebay.com/itm/600000000003')
        self.assertEqual(db.watch(a)['active'], 0)
        self.assertIn('Removed', calls[0][1]['text'])
        self.assertEqual(len(db.active_watches()), 0, '"/remove <link>" must not re-add the link')
        calls = self.msg('/remove 600000000003')       # already gone
        self.assertIn("isn't on the watchlist", calls[0][1]['text'])
        calls = self.msg('/remove')                     # empty list
        self.assertIn('Nothing on the watchlist', calls[0][1]['text'])

    def test_callback_button_acks_and_edits(self):
        db.add_watch(item(), 'test', END - 3 * 3600)
        self.tick(END - 15 * MIN)
        aid = self.alert(15)['id']
        calls = []
        with mock.patch.object(bot, 'tg', side_effect=lambda m, **p: calls.append((m, p)) or {}):
            bot.handle({'callback_query': {'id': 'cb', 'data': f'ack:{aid}', 'from': {'id': 7, 'first_name': 'Sam'},
                                           'message': {'message_id': 1, 'chat': {'id': 42}}}}, END - 14 * MIN)
        self.assertEqual(self.alert(15)['acked_by'], 'Sam')
        edit = [p for m, p in calls if m == 'editMessageText']
        self.assertEqual(len(edit), 1)
        self.assertIn('Acknowledged by Sam', edit[0]['text'])
        self.assertNotIn('reply_markup', edit[0])


class TaskBoard(unittest.TestCase):
    def setUp(self):
        db.init()
        with db.tx() as run:
            for t in ('tasks', 'lists', 'projects', 'people', 'notes'):
                run(f'DELETE FROM {t}')
        self.pid = tasks.create_project('Shop launch')
        self.todo, self.done = [l['id'] for l in tasks.lists(self.pid)]

    def order(self, lid):
        return [t['title'] for t in tasks.project_tasks(self.pid) if t['list_id'] == lid]

    def test_new_project_has_default_lists(self):
        self.assertEqual([(l['name'], l['is_done']) for l in tasks.lists(self.pid)], [('To do', 0), ('Done', 1)])

    def test_move_between_neighbours_and_done_flag(self):
        a, b, c = (tasks.add_task(self.pid, self.todo, t) for t in 'ABC')
        tasks.move_task(c, self.todo, before_id=a, after_id=b)          # drag C between A and B
        self.assertEqual(self.order(self.todo), ['A', 'C', 'B'])
        tasks.move_task(a, self.todo, before_id=b)                      # to the bottom
        self.assertEqual(self.order(self.todo), ['C', 'B', 'A'])
        tasks.move_task(b, self.done, now=100)                          # into an empty done list
        self.assertEqual(tasks.task(b)['done_at'], 100)
        tasks.move_task(b, self.todo, now=200)                          # out again: not done
        self.assertIsNone(tasks.task(b)['done_at'])
        tasks.complete_task(c, now=300)
        self.assertEqual((tasks.task(c)['list_id'], tasks.task(c)['done_at']), (self.done, 300))

    def test_filtered_move_keeps_hidden_cards_in_place(self):
        a, b, c = (tasks.add_task(self.pid, self.todo, t) for t in 'ABC')
        tasks.move_task(c, self.todo, after_id=a)                       # board filtered to A and C: C dropped above A
        self.assertEqual(self.order(self.todo), ['C', 'A', 'B'])

    def test_old_boards_fold_into_two_lists(self):
        with db.tx() as run:
            doing = run("INSERT INTO lists(project_id, name, position, is_done) VALUES(?, 'Doing', 5, 0) RETURNING id",
                        (self.pid,))[0]['id']
            shipped = run("INSERT INTO lists(project_id, name, position, is_done) VALUES(?, 'Shipped', 6, 1) RETURNING id",
                          (self.pid,))[0]['id']
        a, b = tasks.add_task(self.pid, doing, 'A'), tasks.add_task(self.pid, shipped, 'B')
        db.init()
        self.assertEqual([(l['id'], l['name']) for l in tasks.lists(self.pid)], [(self.todo, 'To do'), (self.done, 'Done')])
        self.assertEqual((tasks.task(a)['list_id'], tasks.task(b)['list_id']), (self.todo, self.done))

    def test_urgency_and_project_order(self):
        t = tasks.add_task(self.pid, self.todo, 'U')
        tasks.update_task(t, urgency=3)
        self.assertEqual(tasks.task(t)['urgency'], 3)
        other = tasks.create_project('Other')
        tasks.reorder_projects([other, self.pid])
        tasks.update_task(t, pics='3,5')
        self.assertEqual([r['title'] for r in tasks.open_tasks([5])], ['U'], 'filter matches any of several PICs')
        self.assertEqual(webapi._pics(['5', 3, 5]), '5,3')
        with db.tx() as run:
            run('UPDATE tasks SET pics=NULL, pic_id=7 WHERE id=?', (t,))
        db.init()
        self.assertEqual(tasks.task(t)['pics'], '7', 'old single PIC migrates')
        self.assertEqual([p['id'] for p in tasks.projects()], [other, self.pid])

    def test_move_to_other_project_and_stats(self):
        other = tasks.create_project('Other')
        t = tasks.add_task(self.pid, self.todo, 'Y', due_ts=50)
        tasks.add_task(self.pid, self.done, 'Z', due_ts=50)
        self.assertEqual(tasks.stats(now=100)[self.pid], {'total': 2, 'done': 1, 'overdue': 1, 'next_due': None})
        tasks.update_task(t, project_id=other)
        self.assertEqual(tasks.task(t)['list_id'], tasks.lists(other)[0]['id'])
        self.assertEqual([r['title'] for r in tasks.open_tasks()], ['Y'])

    def test_people_deactivate_not_delete(self):
        tasks.save_people([{'id': None, 'name': 'Sam', 'tg_user': '@samx'}, {'id': None, 'name': 'Ana'}])
        sam = next(p for p in tasks.people() if p['name'] == 'Sam')
        self.assertEqual(sam['tg_user'], 'samx')
        tasks.save_people([{'id': sam['id'], 'name': 'Sam', 'tg_user': 'samx'}])
        self.assertEqual([p['name'] for p in tasks.people()], ['Sam'])
        self.assertEqual(len(tasks.people(include_inactive=True)), 2)


class TasksApi(unittest.TestCase):
    def setUp(self):
        TaskBoard.setUp(self)
        os.environ.update(APP_PASSWORD='pw', CRON_SECRET='cs')
        self.tok = webapi.dispatch({'op': 'login', 'password': 'pw'})[1]['token']

    def call(self, op, **args):
        return webapi.dispatch({'op': op, 'args': args, 'token': self.tok})

    def test_login_and_token(self):
        with mock.patch.object(webapi.time, 'sleep'):
            self.assertEqual(webapi.dispatch({'op': 'login', 'password': 'nope'})[0], 401)
        self.assertEqual(webapi.dispatch({'op': 'load', 'token': 'x.y'})[0], 401)
        self.assertEqual(webapi.dispatch({'op': 'load', 'token': self.tok}, now=time.time() + 31 * 86400)[0], 401,
                         'tokens expire after 30 days')
        os.environ['APP_PASSWORD'] = 'changed'
        self.assertEqual(self.call('load')[0], 401, 'changing the password logs everyone out')

    def test_ops_return_fresh_state(self):
        code, out = self.call('add_task', project_id=self.pid, list_id=self.todo, title='  Call DHL ')
        self.assertEqual(code, 200)
        self.assertEqual([t['title'] for t in out['state']['tasks'] if t['id'] == out['id']], ['Call DHL'])
        code, out = self.call('update_task', id=out['id'], pics=[], due_ts='', notes='')
        self.assertEqual(code, 200)
        self.assertEqual(self.call('update_task', id=1, title='  ')[0], 400)
        self.assertEqual(self.call('bogus')[0], 400)
        self.assertEqual(self.call('move_task')[0], 400, 'missing args are a 400, not a crash')
        self.assertEqual(self.call('update_task', id=1, urgency=9)[1]['state']['tasks'][0]['urgency'], 3, 'clamped')
        self.assertEqual(self.call('add_list', project_id=self.pid, name='X')[0], 400, 'lists are fixed now')


    def test_notes(self):
        self.assertEqual(self.call('add_note', text='  ')[0], 400)
        code, out = self.call('add_note', author='Sam', text=' Shop closed Friday ', pinned=True)
        self.assertEqual((code, [(n['author'], n['text'], n['pinned']) for n in out['notes']]), (200, [('Sam', 'Shop closed Friday', 1)]))
        self.call('add_note', text='hi')
        self.assertEqual(self.call('edit_note', id=out['id'], text='  ')[0], 400)
        edited = self.call('edit_note', id=out['id'], text='Shop closed Saturday')[1]['notes'][0]
        self.assertEqual(edited['text'], 'Shop closed Saturday')
        self.assertIsNotNone(edited['edited_at'])
        self.assertEqual(self.call('edit_note', id=999, text='x')[0], 400)
        self.assertEqual(self.call('pin_note', id=out['id'], pinned=False)[1]['notes'][0]['pinned'], 0)
        self.assertEqual([n['text'] for n in self.call('delete_note', id=out['id'])[1]['notes']], ['hi'])

    def test_watch_ops(self):
        soon = int(time.time()) + 3600
        with mock.patch.object(webapi.ebay, 'fetch', side_effect=lambda i, mp: item(i, end=soon)):
            code, out = self.call('add_watch', item_id='111', max_amount='100', currency='USD')
            self.assertEqual(code, 200)
            self.assertEqual([w['max_bid'] for w in out['watch']['watches']], [100])
            self.assertEqual(self.call('add_watch', item_id='111')[0], 400, 'already watched')
            self.assertEqual(self.call('add_watch', item_id='222', max_amount='30', currency='USD')[0], 400,
                             'bid 50 is already >20% over a 30 max')
        wid = out['id']
        with mock.patch.object(webapi.bot.ebay, 'convert', return_value=40.0):
            self.assertEqual(self.call('set_max', id=wid, max_amount='160', currency='MYR')[0], 200)
        w = db.watch(wid)
        self.assertEqual((w['max_bid'], w['max_input']), (40.0, '160.00 MYR'))
        self.assertEqual(self.call('calendar', start=soon - 10, end=soon + 10)[1]['rows'][0]['id'], wid)
        self.assertEqual(self.call('save_settings', offsets='60,15', ack_offsets='5', repeat_min=3)[0], 400)
        self.assertEqual(self.call('save_settings', offsets='60,15', ack_offsets='15', repeat_min=3, chat_id='-1')[0], 200)
        self.assertEqual(db.setting('offsets'), '60,15')
        code, out = self.call('remove_watch', id=wid)
        self.assertEqual((code, out['watch']['watches']), (200, []))



class TrelloReminders(unittest.TestCase):
    DUE = 1_800_000_000

    def card(self, cid='c1', due=None, **kw):
        return {'id': cid, 'name': 'Ship <order>', 'shortUrl': 'https://trello.com/c/x', 'list': 'To <do>',
                'due_ts': due or self.DUE, 'members': [{'username': 'SamS', 'fullName': 'Sam Saw'}], **kw}

    def kinds(self, now, sent=(), cards=None):
        return [m[2] for m in trello.due_messages(cards or [self.card()], [1440, 60], now, set(sent), {'sams': 'sam_tg'})]

    def test_timing(self):
        D = self.DUE
        self.assertEqual(self.kinds(D - 2 * 86400), [], 'too early')
        self.assertEqual(self.kinds(D - 1440 * 60), ['1440m'])
        self.assertEqual(self.kinds(D - 1440 * 60 + 5, sent={('c1', D, '1440m')}), [], 'once only')
        self.assertEqual(self.kinds(D - 3600, sent={('c1', D, '1440m')}), ['60m'], 'then the 1 h one')
        self.assertEqual(self.kinds(D - 1800), ['60m'], 'card added late: only the nearest reminder')
        self.assertEqual(self.kinds(D + 60), ['due'])
        self.assertEqual(self.kinds(D + 7 * 3600), [], 'long-overdue cards stay quiet')
        self.assertEqual(self.kinds(D - 3600, sent={('c1', D - 999, '60m')}), ['60m'], 'a new due date re-arms')

    def test_text_and_mentions(self):
        text = trello.due_messages([self.card()], [60], self.DUE - 3600, set(), {'sams': 'sam_tg'})[0][3]
        self.assertEqual(text, '⏰ <b>Trello: Deadline Coming Up</b>\nList: To &lt;do&gt;\n'
                               'Task: <a href="https://trello.com/c/x">Ship &lt;order&gt;</a>\n'
                               'Due Date: Fri 15 Jan 2027, 16:00\nPIC: @sam_tg')
        self.assertIn('PIC: None', trello.card_text(self.card(members=[]), '', {}))
        self.assertEqual(trello.mentions_map('SamS = @sam_tg, bad, ravi=ravi_k'), {'sams': 'sam_tg', 'ravi': 'ravi_k'})
        self.assertEqual(trello.due_ts('2027-01-15T08:00:00.000Z'), 1_800_000_000)

    def test_morning_summary(self):
        db.init()
        db.set_setting('trello_digest_day', '')
        eight = 1_800_007_200 - (1_800_007_200 + 8 * 3600) % 86400 + 8 * 3600  # 08:00 MYT on some day
        H, sent = 3600, []
        run = lambda t, cards: trello.morning_summary(cards, t, sent.append, {})
        cards = [self.card('late', eight + 73 * H, name='Too far'), self.card('b', eight + 71 * H, name='Second'),
                 self.card('a', eight + 2 * H, name='First'), self.card('old', eight - H, name='Overdue')]
        run(eight - 60, cards)
        self.assertEqual(sent, [], '07:59: not yet')
        run(eight + 30, cards)
        run(eight + 90, cards)
        self.assertEqual(len(sent), 1, 'once per day')
        self.assertIn('Next 3 Days (2)', sent[0])
        self.assertLess(sent[0].index('First'), sent[0].index('Second'))
        self.assertNotIn('Too far', sent[0])
        self.assertNotIn('Overdue', sent[0])
        run(eight + 86400 + 30, [cards[0] | {'due_ts': eight + 10 * 86400}])
        self.assertEqual(len(sent), 1, 'nothing due soon, no message')

    def test_check_end_to_end(self):
        db.init()
        db.q('DELETE FROM trello_sent')
        cards = [{'id': 'c1', 'name': 'Pay rent', 'due': '2027-01-15T08:00:00.000Z', 'dueComplete': False,
                  'shortUrl': 'u', 'idList': 'L1', 'members': []},
                 {'id': 'c2', 'name': 'Finished', 'due': '2027-01-15T08:00:00.000Z', 'dueComplete': False,
                  'shortUrl': 'u', 'idList': 'DONE', 'members': []}]
        fake = {'/members/me/boards': [{'id': 'B1', 'name': 'Ops'}, {'id': 'B2', 'name': 'Other'}],
                '/boards/B1/lists': [{'id': 'L1', 'name': 'To do'}, {'id': 'DONE', 'name': 'Done ✅'}],
                '/boards/B1/cards': cards}
        sent = []
        due = trello.due_ts(cards[0]['due'])
        with mock.patch.dict(os.environ, TRELLO_KEY='k', TRELLO_TOKEN='t'),                 mock.patch.object(trello, 'get', side_effect=lambda path, **p: fake[path]):
            db.set_setting('trello_boards', 'ops')
            trello.check(due - 3600, sent.append)
            trello.check(due - 3500, sent.append)
        self.assertEqual(len(sent), 1, 'one reminder; the card in the Done list and the other board are skipped')
        self.assertIn('Pay rent', sent[0])
        self.assertIn('List: To do', sent[0])
        self.assertTrue(db.setting('trello_status').startswith('ok · 1 board'))


if __name__ == '__main__':
    unittest.main()
