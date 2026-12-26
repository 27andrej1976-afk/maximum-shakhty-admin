"""Replays of public notice formats using synthetic posts, IDs and times."""
from pathlib import Path
import json
import unittest

from core import Store
from events import review_city
from parse_publications import load_index
from pipeline import process, repair_site

ROOT = Path(__file__).parent
NOW = '2026-12-26T16:00:00+03:00'
STREETS = ['пер Фучика', 'ул Горбунова', 'ул Заводская', 'ул Космическая',
           'Кислородный пер', 'ул Тракторная', 'Туркменский пер', 'ул Камышина',
           'ул Объединенная']


def notice(mid, date, streets, site='ул. Горбунова, д. 12 А', restored=False):
    heading = ('Работы завершены' if restored else 'Снижение давления')
    ending = ('завершены. Водоснабжение восстановлено.' if restored else 'с 08-00 час.')
    rows = '\n'.join('г Шахты, ' + label for label in streets)
    return dict(id=mid, publishedAt=date, text=f'{heading}\nРаботы по адресу: {site} {ending}\nАдреса:\n{rows}')


class RegionalReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = load_index(ROOT / 'gar-rostov-20261106.json.gz')
        cls.channels = [dict(s, enabled=True) for s in json.loads(
            (ROOT / 'sources.draft.json').read_text())['channels'] if s.get('identity_verified')]
        cls.shakhty = next(c['id'] for c in cls.index['municipalities'] if c['name'] == 'Шахты')

    def setUp(self):
        self.store = Store(':memory:', self.channels)
        self.addCleanup(self.store.db.close)
        self.catalog = dict(regionId='RU-ROS', dataMode='test', municipalities=self.index['municipalities'],
                            addresses=[])
        self.old = notice('archive', '2026-12-20T08:30:00+03:00', STREETS[:3], 'ул. Фучика, д. 5')
        self.incident = notice('current', '2026-12-25T17:10:00+03:00', STREETS)
        self.restored = notice('restored', '2026-12-26T15:24:00+03:00', STREETS, 'ул.Горбунова, д.12А', True)

    def replay(self, *posts):
        with self.store.db:
            for post in posts:
                self.store._write_post('ursv', post)
        return process(self.store, self.catalog, self.index, NOW)

    def test_exact_site_streets_and_expired_different_repair(self):
        ledger, stats = self.replay(self.old, self.incident, self.restored)
        self.assertEqual(stats['restorations'], 1)
        self.assertEqual(ledger.events(NOW), [])
        self.assertEqual(ledger.pending(), [])
        self.assertEqual(self.replay()[1]['restorations'], 0)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM posts').fetchone()[0], 3)

    def test_two_current_repairs_keep_restoration_pending(self):
        self.old['publishedAt'] = '2026-12-26T08:30:00+03:00'
        ledger, stats = self.replay(self.old, self.incident, self.restored)
        self.assertEqual(stats['restorations'], 0)
        self.assertEqual(len(ledger.events(NOW)), 2)
        self.assertIn('однозначно', ledger.pending()[0]['message'])

    def test_prior_same_site_does_not_disambiguate(self):
        self.old['text'] = self.incident['text']
        self.assertEqual(self.replay(self.old, self.incident, self.restored)[1]['restorations'], 0)

    def test_conflicting_house_and_revision_never_close(self):
        self.restored['text'] = self.restored['text'].replace('12А', '12Б')
        self.assertEqual(self.replay(self.incident, self.restored)[1]['restorations'], 0)
        self.restored['text'] = self.restored['text'].replace('12Б','12А')
        self.incident['text'] += '\nПравка'
        ledger, stats = self.replay(self.incident, self.restored)
        self.assertEqual(stats['restorations'], 0)
        self.assertTrue(ledger.events(NOW)[0]['sourceChanged'])

    def test_ambiguous_house_syntax_does_not_provide_evidence(self):
        self.assertIsNone(repair_site('по адресу: ул. Тестовая, д.12/1 завершены'))
        self.assertIsNone(repair_site('по адресу: ул. Тестовая, д.12-14 завершены'))

    def test_street_lane_conflict_must_not_close_the_event(self):
        rows = ['ул Победная', 'Нагорный пер', 'ул Красноглазова', 'ул Тельмана', 'ул Отважная',
                'ул Футбольная', 'ул Первомайская', 'ул Оборонная', 'ул Котовского',
                'ул Истринская', 'пер Лермонтова']
        start = notice('start','2026-12-26T10:20:00+03:00',rows,'ул. Победная, д. 107')
        rows[3] = 'пер Тельмана'
        end = notice('end','2026-12-26T12:50:00+03:00',rows,'ул.Победная, д.107',True)
        ledger, stats = self.replay(start, end)
        self.assertEqual(stats['restorations'], 0)
        self.assertEqual(len(ledger.events(NOW)[0]['addresses']), 11)
        self.assertIn('другой список улиц', ledger.pending()[0]['message'])

    def test_existing_silent_avenue_omission_repaired_once(self):
        streets = ['пер Минина','ул Железняка','Мастеровой пер','ул Кольцевая','пр-кт Красной Армии',
                   'ул Энгельса','ул Володарского','ул Звездная','ул Парижская Коммуна','ул Мировая Коммуна',
                   'Стадионный пер','пер Стеклова','Иртышский пер','Охотский пер','Путиловский пер',
                   'Каспийский пер','ул Хомякова','ул Амурская','ул Белгородская','ул Лесозащитная']
        ledger, _ = self.replay(notice('avenue','2026-12-26T11:00:00+03:00',streets))
        before = ledger.events(NOW)[0]
        self.assertEqual(len(before['addressIds']), 20)
        original = json.loads(self.store.db.execute('SELECT payload FROM reviewed_events').fetchone()[0])
        legacy = dict(original, parserVersion='source-templates-gar-v2', reviewId='legacy',
                      addressIds=[a['id'] for a in before['addresses'] if a['type']!='пр-кт'])
        self.assertEqual(len(legacy['addressIds']), 19)
        with self.store.db:
            self.store.db.execute('UPDATE reviewed_events SET payload=?',(json.dumps(legacy),))
            self.store.db.execute("UPDATE review_log SET id='legacy', payload=?",(json.dumps(legacy),))
        for _ in range(2):
            ledger, _ = self.replay()
            after = ledger.events(NOW)[0]
            self.assertEqual(after['addressIds'], before['addressIds'])
            self.assertEqual(after['sourceHash'], before['sourceHash'])
            self.assertEqual(after['expiresAt'], before['expiresAt'])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM address_amendments').fetchone()[0], 1)
        self.assertEqual(json.loads(self.store.db.execute('SELECT payload FROM reviewed_events').fetchone()[0]), legacy)

    def test_city_queue_separates_other_cities_but_keeps_unknowns(self):
        power = self.store.channels['donenergo']
        rostov = next(c['id'] for c in self.index['municipalities'] if c['name']=='Ростов-на-Дону')
        power['municipalities'] = [rostov, self.shakhty]
        posts = [dict(id=str(n), channel_id=power['chat_id'], publishedAt=NOW, text=t) for n,t in enumerate([
            'г. Ростов-на-Дону, в 11:00 произошло технологическое нарушение. Отключение в границах: ул. Неизвестная999',
            'Работы по восстановлению электроснабжения продолжаются.'
        ])]
        self.store.ingest('donenergo',posts,'checkpoint',NOW)
        ledger, _ = self.replay()
        feed = ledger.feed(NOW)
        cities = {c['id']:c['health']['power'] for c in feed['municipalities']}
        self.assertEqual(cities[rostov]['pendingReview'], 2)
        self.assertEqual(cities[self.shakhty]['pendingReview'], 1)
        self.assertEqual(cities[self.shakhty]['pendingRegionalOrUnknown'], 1)
        self.assertEqual(cities[self.shakhty]['state'], 'partial')
        self.assertEqual(feed['pendingPublicationCount'], 2)

    def test_mixed_ambiguous_or_forwarded_addresses_are_not_hidden(self):
        names = {'шахты':['a'], 'ростов-на-дону':['b']}
        self.assertEqual(review_city(self.incident,'water',names), 'a')
        self.assertIsNone(review_city(self.incident,'water',{'шахты':['a','b']}))
        self.assertIsNone(review_city(dict(self.incident,forwarded=True),'water',names))
        mixed = self.incident['text']+'\nг Ростов-на-Дону, ул Лесная'
        self.assertIsNone(review_city({'text':mixed},'water',names))
        self.assertIsNone(review_city(self.incident,'mchs',names))

    def test_calendar_year_is_not_a_second_city(self):
        names = {'шахты':['a']}
        text = 'В 15-20 час. 26.12.2026 г. аварийные работы завершены.\nАдреса:\nг Шахты, ул Заводская'
        self.assertEqual(review_city({'text':text}, 'water', names), 'a')
        self.assertIsNone(review_city({'text':'г. Гуково и '+text}, 'water', names))

    def test_mchs_digest_remains_in_regional_review(self):
        cid = 'mchs-rostov-candidate'
        self.store._write_post(cid,dict(id='digest',publishedAt=NOW,
            text='#ЧтоВчераПроизошло? 📢\n\nЗа 25 декабря 2026 года пожарные выезжали на вызовы.'))
        ledger, _ = self.replay()
        self.assertIn('прошедшие сутки', ledger.pending()[0]['message'])
        self.assertIsNone(ledger.pending()[0]['reviewMunicipalityId'])
        self.assertEqual(ledger.events(NOW), [])
