import unittest
from datetime import datetime, timedelta, timezone
from mchs_backup import CHANNEL, SOURCE, regional_warnings


class RegionalAlerts(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)
        t = self.now.isoformat()
        self.health = {'state': 'partial', 'sourceIds': [SOURCE], 'lastSuccessAt': t}
        self.feed = {'schemaVersion': 1, 'regionId': 'RU-ROS', 'mode': 'max-only',
                     'dataMode': 'production', 'generatedAt': t, 'events': [],
                     'municipalities': [{'id': 's', 'name': 'Шахты', 'health': {'mchs': self.health}}]}
        self.event = {'id': 'a', 'sourceId': SOURCE, 'category': 'mchs', 'title': 'Тест',
                      'scope': 'municipality', 'municipalityId': 's', 'status': 'active',
                      'url': CHANNEL + '/post1', 'publishedAt': t,
                      'expiresAt': (self.now + timedelta(hours=1)).isoformat()}

    def test_scope_source_review_expiry_and_duplicates(self):
        self.feed['events'] = [self.event, self.event, dict(self.event, id='r', scope='region')]
        for i, change in enumerate([{'municipalityId': 'another'}, {'category': 'water'},
                {'status': 'resolved'}, {'requiresReview': True}, {'sourceChanged': True},
                {'url': CHANNEL + '.other.org/post'}, {'sourceId': 'other'},
                {'end': self.now.isoformat()}, {'expiresAt': self.now.isoformat()}]):
            self.feed['events'].append(dict(self.event, id='other'+str(i), **change))
        events, status = regional_warnings(self.feed, self.now)
        self.assertEqual([e['scope'] for e in events], ['city', 'region'])
        self.assertEqual(status['matchingPosts'], 2)
        self.assertEqual(status['status'], 'partial')

    def test_empty_stale_test_or_unconfirmed_source(self):
        self.assertEqual(regional_warnings(self.feed, self.now)[0], [])
        for change in [{'dataMode': 'test'}, {'generatedAt': (self.now-timedelta(hours=1)).isoformat()}]:
            with self.assertRaises(ValueError):
                regional_warnings(dict(self.feed, **change), self.now)
        self.health['state'] = 'unavailable'
        with self.assertRaises(ValueError):
            regional_warnings(self.feed, self.now)
