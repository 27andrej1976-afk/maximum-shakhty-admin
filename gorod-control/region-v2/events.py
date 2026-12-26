"""Evidence-backed regional event ledger; no invented addresses or coordinates.

A source parser/operator supplies reviewed records with the exact original-post
hash. Unsupported posts remain pending. This is NOT a general Russian NLP parser.
"""
import json
import re
from collections import Counter, defaultdict
from datetime import timedelta
from core import CATEGORIES, utc, covers
from health import snapshot


REVIEW_NOTES = {
    'RESTORATION_ADDRESS_MISMATCH':
        'В сообщении о восстановлении другой список улиц. Требуется сверка с исходной аварией.',
    'AMBIGUOUS_OR_UNMATCHED_RESTORATION':
        'Сообщение о восстановлении пока не удалось однозначно связать с аварией.',
    'MCHS_SCOPE_OR_OFFICIAL_EXPIRY_REVIEW':
        'Публикация МЧС. Территория или срок предупреждения требуют проверки.',
    'UNRESOLVED_GAR_STREETS': 'Не удалось однозначно определить улицы по адресному справочнику.',
}


def expires_at(event):
    if event['category'] == 'mchs':
        return utc(event['end'])
    anchor = event.get('end') or event.get('start') or event['publishedAt']
    return utc(anchor) + timedelta(hours=36)


def review_city(post, category, cities_by_name):
    """Scope only explicit single-city templates, never infer an outage."""
    if post.get('forwarded') or category not in {'water', 'power'}:
        return None
    text = post.get('text', '').strip()
    if category == 'water':
        if text.count('Адреса:') != 1:
            return None
        block = re.split(r'ℹ|🔗|⏱|Ориентировочное время', text.split('Адреса:')[1])[0]
        rows = [line.strip() for line in block.splitlines() if line.strip()]
        if not rows or not all(re.fullmatch(r'г\.?\s+([А-ЯЁа-яё -]+),\s*[^,]+', line) for line in rows):
            return None
        names = {re.split(r'г\.?\s+', line, maxsplit=1)[1].split(',')[0].strip().casefold()
                 for line in rows}
        if len(names) != 1:
            return None
        name = names.pop()
    else:
        hit = re.match(r'^г\.?\s+([А-ЯЁа-яё -]+),[^\n]*?произошло технологическое нарушение', text)
        if not hit:
            return None
        name = hit[1].strip().casefold()
    # A second city, settlement or district-wide notice stays in the common queue.
    rest = re.sub(r'\b\d{1,2}\.\d{1,2}\.\d{4}\s*г\.', '', text, flags=re.I)
    rest = re.sub(r'(?<!\w)г\.?\s+' + re.escape(name) + r'(?=\s*,)', '', rest, flags=re.I)
    if re.search(r'(?<!\w)(?:г\.?\s+(?=[а-я])|город\w*\s|пос[. ]|п\.|ст\.|х\.|с\.\s|'
                 r'станиц\w*\s|хутор\w*\s|сел[оа]\s|пос[её]лок\s|област\w*\b)', rest, re.I):
        return None
    ids = cities_by_name.get(name, [])
    return ids[0] if len(ids) == 1 else None


class Ledger:
    def __init__(self, store, catalog):
        self.store = store
        if catalog.get('regionId') != 'RU-ROS':
            raise ValueError('Wrong regional catalog')
        self.catalog = catalog
        self.cities = {x['id']: x for x in catalog.get('municipalities', []) if x.get('verified')}
        self.addresses = {x['id']: x for x in catalog.get('addresses', []) if x.get('verified')}
        self.store.db.executescript('''
            CREATE TABLE IF NOT EXISTS reviewed_events(id TEXT PRIMARY KEY,payload TEXT);
            CREATE TABLE IF NOT EXISTS review_log(id TEXT PRIMARY KEY,payload TEXT);
            CREATE TABLE IF NOT EXISTS address_amendments(id TEXT PRIMARY KEY,event_id TEXT,payload TEXT);
        ''')

    def apply(self, records, now):
        """Validate the entire review batch before atomically applying it."""
        utc(now)
        validated = [self._validate(record, now) for record in records]
        with self.store.db:
            for record in validated:
                raw = json.dumps(record, ensure_ascii=False, sort_keys=True)
                previous = self.store.db.execute('SELECT payload FROM review_log WHERE id=?',
                                                  (record['reviewId'],)).fetchone()
                if previous:
                    if previous[0] != raw:
                        raise ValueError('Review ID cannot be reused for different evidence')
                    continue
                if record['type'] == 'incident':
                    if self.store.db.execute('SELECT 1 FROM reviewed_events WHERE id=?', (record['eventId'],)).fetchone():
                        raise ValueError('Incident ID already exists; submit an explicit amendment')
                    self.store.db.execute('INSERT INTO reviewed_events VALUES(?,?)',
                                          (record['eventId'], raw))
                elif record['type'] in {'restoration', 'cancellation'}:
                    row = self.store.db.execute('SELECT payload FROM reviewed_events WHERE id=?',
                                                (record['targetEventId'],)).fetchone()
                    if not row:
                        raise ValueError('Unknown restoration target')
                    incident = json.loads(row[0])
                    if (incident['category'] != record['category']
                            or incident['municipalityId'] != record['municipalityId']
                            or utc(record['publishedAt']) < utc(incident['publishedAt'])):
                        raise ValueError('Restoration category, city or chronology mismatch')
                    scope = set(record['addressIds'])
                    if record['type'] == 'cancellation':
                        if incident.get('scope') != 'region' or record.get('scope') != 'region' or incident['category'] != 'mchs':
                            raise ValueError('Only an explicit regional MCHS cancellation may close a regional warning')
                    elif not scope or not scope <= set(incident['addressIds']):
                        raise ValueError('Restoration must explicitly identify affected addresses')
                self.store.db.execute('INSERT INTO review_log VALUES(?,?)', (record['reviewId'], raw))

    def projected(self, event):
        row=self.store.db.execute('SELECT payload FROM address_amendments WHERE event_id=? ORDER BY rowid DESC LIMIT 1',
                                  (event['eventId'],)).fetchone()
        return json.loads(row[0]) if row else event

    def enrich_addresses(self, record, now, *, explicit_additions=()):
        """Append audited, address-only enrichment. Original evidence stays immutable."""
        updated=self._validate(record,now)
        row=self.store.db.execute('SELECT payload FROM reviewed_events WHERE id=?',(updated['eventId'],)).fetchone()
        if not row:raise ValueError('Unknown incident')
        previous=self.projected(json.loads(row[0]))
        mutable={'reviewId','parserVersion','addressIds','unresolvedAddresses','addressMatchPrecision'}
        if {k:v for k,v in previous.items() if k not in mutable}!={k:v for k,v in updated.items() if k not in mutable}:
            raise ValueError('Address amendment cannot alter evidence, locality or timing')
        if not set(previous['addressIds'])<=set(updated['addressIds']):raise ValueError('Cannot remove accepted addresses')
        if len(updated.get('unresolvedAddresses',[]))>=len(previous.get('unresolvedAddresses',[])):
            # Older parsers silently missed some explicitly typed avenues.
            # Do not change closed events, house precision, or existing evidence.
            added=set(updated['addressIds'])-set(previous['addressIds'])
            if (not added or not added <= set(explicit_additions)
                    or previous.get('unresolvedAddresses') or updated.get('unresolvedAddresses')
                    or previous.get('addressMatchPrecision') != 'street'
                    or updated.get('addressMatchPrecision') != 'street'
                    or previous.get('category') != 'water' or expires_at(previous) <= utc(now)
                    or self.store.db.execute("SELECT 1 FROM review_log WHERE json_extract(payload,'$.targetEventId')=?",
                                            (previous['eventId'],)).fetchone()):
                return False
        # Some previously unresolved source text must now map to an exact GAR street.
        if not set(updated.get('unresolvedAddresses',[]))<=set(previous.get('unresolvedAddresses',[])):
            raise ValueError('Cannot introduce different unresolved evidence')
        with self.store.db:
            self.store.db.execute('INSERT OR IGNORE INTO address_amendments VALUES(?,?,?)',
                (updated['reviewId'],updated['eventId'],json.dumps(updated,ensure_ascii=False,sort_keys=True)))
        return True

    def _validate(self, record, now):
        r = dict(record)
        for key in ['reviewId', 'sourceId', 'messageId', 'sourceHash', 'category', 'type']:
            if not isinstance(r.get(key), str) or not r[key]:
                raise ValueError('Missing review evidence')
        if r['category'] not in CATEGORIES or r['type'] not in {'incident', 'restoration', 'cancellation'}:
            raise ValueError('Unsupported review kind')
        source = self.store.channels.get(r['sourceId'], {})
        if (not source.get('identity_verified') or source.get('transport') != 'max'
                or r['category'] not in source.get('categories', [])):
            raise ValueError('Unverified MAX category')
        row = self.store.db.execute('SELECT hash,payload FROM posts WHERE channel=? AND id=?',
                                    (r['sourceId'], r['messageId'])).fetchone()
        if not row or r['sourceHash'] != row[0]:
            raise ValueError('Source changed or does not exist')
        post = json.loads(row[1])
        published = utc(post['publishedAt'])
        if published > utc(now):
            raise ValueError('Future publication cannot confirm an incident')
        r['publishedAt'] = post['publishedAt']
        r['url'] = source['url']  # never accept a guessed post URL from a parser
        city = r.get('municipalityId')
        r['municipalityId'] = city
        scope = r.get('scope', 'municipality')
        r['scope'] = scope
        address_ids = r.get('addressIds')
        if scope == 'region':
            if (r['category'] != 'mchs' or not source.get('regionCoverageVerified')
                    or city is not None or address_ids != [] or r['type'] == 'restoration'):
                raise ValueError('Regional warning scope not verified')
        else:
            if scope != 'municipality' or r['type'] == 'cancellation':
                raise ValueError('Invalid territorial scope')
            if city not in self.cities or city not in source.get('municipalities', []):
                raise ValueError('Unverified city coverage')
            if not isinstance(address_ids, list) or not address_ids or len(set(address_ids)) != len(address_ids):
                raise ValueError('Explicit unique addresses required')
            for aid in address_ids:
                a = self.addresses.get(aid, {})
                if a.get('municipalityId') != city or not a.get('streetId'):
                    raise ValueError('Unverified address or cross-city match')
        identifier = 'eventId' if r['type'] == 'incident' else 'targetEventId'
        if not isinstance(r.get(identifier), str) or not re.fullmatch(r'[\w:./-]{1,180}', r[identifier]):
            raise ValueError('Invalid event identifier')
        if r['type'] == 'incident':
            if not isinstance(r.get('title'), str) or not r['title'].strip() or len(r['title']) > 200:
                raise ValueError('Incident title required')
            r['description'] = str(r.get('description', ''))[:4000]
            if r.get('start'):
                utc(r['start'])
            if r.get('end'):
                utc(r['end'])
            if r.get('start') and r.get('end') and utc(r['end']) < utc(r['start']):
                raise ValueError('End precedes start')
            # Warnings with unknown expiry stay in the review queue; no invented 36h expiry.
            if r['category'] == 'mchs' and not r.get('end'):
                raise ValueError('MCHS expiry must be explicit; keep publication pending')
            unresolved=r.get('unresolvedAddresses', [])
            if not isinstance(unresolved,list) or len(unresolved)>200 or any(
                    not isinstance(x,str) or len(x)>500 for x in unresolved):
                raise ValueError('Invalid unresolved address list')
        # Only a fixed reviewed schema is stored/published, not arbitrary parser fields.
        keys = {'reviewId', 'sourceId', 'messageId', 'sourceHash', 'publishedAt', 'url',
                'category', 'type', 'municipalityId', 'addressIds', identifier,
                'title', 'description', 'start', 'end', 'scope', 'unresolvedAddresses', 'parserVersion', 'addressMatchPrecision'}
        return {k: v for k, v in r.items() if k in keys}

    def events(self, now):
        utc(now)
        result = []
        closures=[]
        for row in self.store.db.execute('SELECT payload FROM review_log'):
            r=json.loads(row[0])
            if r['type'] not in {'restoration','cancellation'}:continue
            current=self.store.db.execute('SELECT hash FROM posts WHERE channel=? AND id=?',
                (r['sourceId'],r['messageId'])).fetchone()
            if current and current[0]==r['sourceHash']:closures.append(r)
        for row in self.store.db.execute('SELECT payload FROM reviewed_events'):
            e = self.projected(json.loads(row[0]))
            expires = expires_at(e)
            if utc(now) >= expires:
                continue
            if any(r['type'] == 'cancellation' and r['targetEventId'] == e['eventId']
                   and utc(r['publishedAt']) <= utc(now) for r in closures):
                continue
            removed = {aid for r in closures if r['targetEventId'] == e['eventId']
                       and utc(r['publishedAt']) <= utc(now) for aid in r['addressIds']}
            remaining = [aid for aid in e['addressIds'] if aid not in removed]
            if not remaining and e.get('scope') != 'region':
                continue
            current = self.store.db.execute('SELECT hash FROM posts WHERE channel=? AND id=?',
                                            (e['sourceId'], e['messageId'])).fetchone()
            changed = not current or current[0] != e['sourceHash']
            e = dict(e, id=e['eventId'], addressIds=remaining,
                     expiresAt=expires.isoformat(), sourceChanged=changed,
                     status='unconfirmed' if changed or e.get('end') and utc(e['end']) <= utc(now) else 'active')
            e['addresses'] = [dict(self.addresses[aid]) for aid in remaining]
            e['regionId'] = 'RU-ROS'
            e['partialRestoration'] = bool(removed)
            result.append(e)
        return sorted(result, key=lambda e: (e['publishedAt'], e['id']), reverse=True)

    def pending(self):
        reviewed = {(r['sourceId'], r['messageId'], r['sourceHash'])
                    for row in self.store.db.execute('SELECT payload FROM review_log')
                    for r in [self.projected(json.loads(row[0])) if json.loads(row[0]).get('type')=='incident' else json.loads(row[0])] if not r.get('unresolvedAddresses')}
        self.store.db.execute('''CREATE TABLE IF NOT EXISTS post_dispositions(
            channel TEXT,id TEXT,hash TEXT,kind TEXT,reason TEXT,PRIMARY KEY(channel,id,hash))''')
        informational={(r[0],r[1],r[2]) for r in self.store.db.execute(
            "SELECT channel,id,hash FROM post_dispositions WHERE kind='information'")}
        result = []
        cities_by_name = defaultdict(list)
        for city in self.cities.values():
            cities_by_name[city['name'].casefold()].append(city['id'])
        handled = reviewed | informational
        reasons = {(c,i,h): reason for c,i,h,reason in self.store.db.execute(
            "SELECT channel,id,hash,reason FROM post_dispositions WHERE kind='pending'")}
        for source in self.store.channels.values():
            for row in self.store.db.execute('SELECT id,hash,payload FROM posts WHERE channel=?', (source['id'],)):
                if (source['id'], row[0], row[1]) in handled:
                    continue
                post = json.loads(row[2])
                text = post.get('text', '')
                if not text.strip() and post.get('forwarded'):
                    text = next((item.get('text', '') for item in post.get('linkedContent', [])
                                 if item.get('kind') == 'FORWARD' and item.get('text', '').strip()), '')
                category = next(iter(source['categories']))
                city_id = review_city(post, category, cities_by_name) if len(source['categories']) == 1 else None
                reason = reasons.get((source['id'], row[0], row[1]))
                if category == 'mchs' and re.match(r'^#ЧтоВчераПроизошло\?.{0,12}\s+За\s+\d{1,2}\s+[а-яё]+\s+\d{4}\s+года\b', text, re.I):
                    note = 'Сводка МЧС за прошедшие сутки. Сообщение сохранено для проверки.'
                else:
                    note = REVIEW_NOTES.get(reason, 'Публикация ожидает разбора. Адрес и влияние пока не подтверждены.')
                result.append({'id': source['id'] + '/' + row[0], 'sourceId': source['id'],
                               'reviewMunicipalityId': city_id,
                               'category':category,
                               'partiallyAccepted':bool(self.store.db.execute("SELECT 1 FROM reviewed_events WHERE json_extract(payload,'$.sourceId')=? AND json_extract(payload,'$.messageId')=? AND json_extract(payload,'$.sourceHash')=?",(source['id'],row[0],row[1])).fetchone()),
                               'publishedAt': post['publishedAt'], 'url': source['url'],
                               'text': text[:2000], 'forwarded': post.get('forwarded', False),
                               'attachmentCount': post.get('attachmentCount', 0),
                               'message': note})
        return result

    def feed(self, now):
        pending = self.pending()
        common = Counter()
        local = Counter()
        for post in pending:
            target = post['reviewMunicipalityId']
            if target:
                local[post['sourceId'],target] += 1
            else:
                common[post['sourceId']] += 1
        cities = []
        for city in self.cities.values():
            counts = {category: sum(common[s['id']] + local[s['id'], city['id']]
                for s in self.store.channels.values() if s.get('enabled') and s.get('identity_verified')
                and covers(s,category,city['id']) and category in s.get('categories', []))
                for category in CATEGORIES}
            health = snapshot(self.store, city['id'], now, pending_counts=counts)
            for category, row in health['categoryHealth'].items():
                if not row['pendingReview']:
                    continue
                scoped = sum(local[source, city['id']] for source in row['sourceIds'])
                row['pendingInMunicipality'] = scoped
                row['pendingRegionalOrUnknown'] = counts[category] - scoped
                if category == 'mchs':
                    row['message'] += '. Это областные публикации, включая новости и сводки'
                else:
                    row['message'] += (f'. С указанием города — {scoped}, по области или без точной '
                                       f'привязки — {counts[category] - scoped}')
            cities.append({'id': city['id'], 'name': city.get('label',city['name']), 'health': health['categoryHealth']})
        return {'schemaVersion': 1, 'mode': 'max-only', 'regionId': 'RU-ROS',
                'dataMode': self.catalog.get('dataMode', 'production'),
                'generatedAt': now, 'coverage': 'partial' if cities else 'unknown',
                'municipalities': cities, 'events': self.events(now),
                'pendingPublications': sorted(pending,key=lambda p:(p['publishedAt'],p['id']),reverse=True)[:200],
                'pendingPublicationCount':len(pending), 'pendingListLimited':len(pending)>200,
                'notice': 'Отсутствие найденных публикаций не означает отсутствие аварий'}
