"""Use the regional production feed only while the agency's main RSS is unavailable."""
import re
from datetime import datetime, timedelta
from hashlib import sha256

REGIONAL_FEED = 'https://chat.sportoskop.ru/don-control/feed.json'
CHANNEL = 'https://max.ru/id6164228703_gos'
SOURCE = 'mchs-rostov-candidate'
OFFICIAL_POST = re.compile(re.escape(CHANNEL) + r'(?:/[A-Za-z0-9_-]+)?/?\Z')


def instant(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def recent(value, now):
    stamp = instant(value)
    return stamp is not None and -timedelta(minutes=2) <= now - stamp <= timedelta(minutes=15)


def regional_warnings(feed, now):
    if (feed.get('schemaVersion') != 1 or feed.get('regionId') != 'RU-ROS'
            or feed.get('mode') != 'max-only' or feed.get('dataMode') != 'production'
            or not recent(feed.get('generatedAt'), now) or not isinstance(feed.get('events'), list)):
        raise ValueError('Нет свежей рабочей сводки Ростовской области')
    city, = [m for m in feed['municipalities'] if m.get('name') == 'Шахты']
    health = city['health']['mchs']
    if (health.get('state') not in ('read', 'partial') or SOURCE not in (health.get('sourceIds') or [])
            or not recent(health.get('lastSuccessAt'), now)):
        raise ValueError('Нет свежего подтверждения чтения канала МЧС')
    accepted = {}
    for event in feed['events']:
        if (event.get('category') != 'mchs' or event.get('sourceId') != SOURCE
                or event.get('status') != 'active' or event.get('requiresReview')
                or event.get('reviewRequired') or event.get('sourceChanged')
                or not event.get('id') or not isinstance(event.get('title'), str) or not event['title'].strip()
                or not OFFICIAL_POST.fullmatch(event.get('url') or '')):
            continue
        scope = event.get('scope')
        if scope != 'region' and not (scope == 'municipality' and event.get('municipalityId') == city['id']):
            continue
        published = instant(event.get('publishedAt'))
        expires = instant(event.get('expiresAt'))
        end = instant(event.get('end')) if event.get('end') else expires
        if not published or not expires or not end or not published <= now < min(end, expires):
            continue
        ident = 'mchs-max-' + sha256(str(event['id']).encode()).hexdigest()[:24]
        accepted[ident] = {
            'id': ident, 'category': 'mchs', 'kind': 'warning', 'sourceId': 'mchs',
            'source': 'МЧС Ростовской области · MAX', 'origin': 'regional_max',
            'scope': 'region' if scope == 'region' else 'city', 'status': 'active',
            'publishedAt': published.isoformat(), 'start': event.get('start') or published.isoformat(),
            'end': min(end, expires).isoformat(), 'url': event['url'], 'title': event['title'],
            'description': str(event.get('description') or '')[:510], 'affected': [], 'point': None,
            'precision': 'region' if scope == 'region' else 'city', 'confidence': 'official'
        }
    return list(accepted.values()), {
        'id': 'mchs', 'status': 'partial', 'readStatus': 'ok', 'coverage': 'partial',
        'transport': 'regional_max', 'url': CHANNEL, 'checkedAt': health['lastSuccessAt'],
        'matchingPosts': len(accepted),
        'note': 'Основная RSS-лента МЧС недоступна или устарела. Резерв — официальный канал МЧС в MAX через «Дон под контролем». Показаны проверенные предупреждения для Шахт и всей области. Охват частичный.'
    }
