"""Idempotent template processing with persistent evidence and visible fallbacks."""
import json
import re
from parse_publications import Templates,load_index
from events import Ledger,expires_at
from core import utc

VERSION='source-templates-gar-v3'


def repair_site(text):
    """A location in the cause paragraph corroborates a match, never a new marker."""
    header = text.split('Адреса:', 1)[0]
    matches = re.findall(r'по адресу\s*:\s*ул\.\s*([а-яё -]+?)\s*,\s*д\.\s*'
                         r'(\d+)\s*([а-яё]?)(?=\s+(?:с\s+\d|завершены\b))', header, re.I)
    if len(matches) != 1:
        return None
    street, number, suffix = matches[0]
    return ' '.join(street.casefold().split()), number, suffix.casefold()


def restoration_target(candidates, plan, aids, published_at):
    """Use the incident horizon at the time of the notice, never today's time."""
    if len(candidates) == 1:
        event = candidates[0]
        if not set(event['addressIds']) <= set(aids):
            return None
        if plan['category'] == 'water':
            site = repair_site(plan['text'])
            other = repair_site(event.get('description', ''))
            if site and other and site != other:
                return None
        return event
    if not candidates or plan['category'] != 'water':
        return None
    current = [e for e in candidates if utc(published_at) < expires_at(e)]
    if len(current) != 1:
        return None
    event = current[0]
    site = repair_site(plan['text'])
    if (site and site == repair_site(event.get('description', ''))
            and set(event['addressIds']) == set(aids)
            and all(repair_site(e.get('description', '')) != site for e in candidates if e is not event)):
        return event
    return None


def listed_avenues(plan):
    block = plan['text'].partition('Адреса:')[2]
    block = re.split(r'ℹ|🔗|⏱|Ориентировочное время', block)[0]
    return {a['id'] for a in plan['addresses'] if a['type'] == 'пр-кт' and
            re.search(r'^г\.?\s+' + re.escape(plan['city']['name']) + r',\s*пр-кт\.?\s+' +
                      re.escape(a['name']) + r'[ \t]*$', block, re.M | re.I)}


def process(store,catalog,index,now,*,geometry=None):
    templates=Templates(index)
    geometry=geometry or {}
    ledger=Ledger(store,catalog)
    store.db.executescript('''
      CREATE TABLE IF NOT EXISTS post_dispositions(channel TEXT,id TEXT,hash TEXT,kind TEXT,reason TEXT,PRIMARY KEY(channel,id,hash));
      CREATE TABLE IF NOT EXISTS observed_coverage(channel TEXT,locality TEXT,PRIMARY KEY(channel,locality));
    ''')
    for cid,city in store.db.execute('SELECT channel,locality FROM observed_coverage'):
        if cid in store.channels and city in templates.cities:
            source=store.channels[cid];source['municipalities']=list(set(source.get('municipalities',[]))|{city})
    rows=list(store.db.execute('SELECT channel,id,hash,payload FROM posts ORDER BY json_extract(payload,\'$.publishedAt\'),id'))
    stats={'incidents':0,'restorations':0,'pending':0,'information':0,'unchanged':0}
    for cid,mid,digest,raw in rows:
        source=store.channels[cid]
        if not source.get('enabled') or not source.get('identity_verified'):continue
        post=json.loads(raw)
        if utc(post['publishedAt'])>utc(now):continue
        # Existing reviews are immutable; edits retain the old incident as
        # unconfirmed and place the changed evidence back in the review queue.
        review_id=VERSION+':'+cid+':'+mid+':'+digest[:16]
        previous_review=store.db.execute("SELECT payload FROM review_log WHERE json_extract(payload,'$.sourceId')=? AND json_extract(payload,'$.messageId')=? AND json_extract(payload,'$.sourceHash')=? ORDER BY rowid DESC LIMIT 1",(cid,mid,digest)).fetchone()
        previous = json.loads(previous_review[0]) if previous_review else None
        if previous and not previous.get('unresolvedAddresses'):
            if not (previous.get('type') == 'incident' and previous.get('category') == 'water'
                    and previous.get('parserVersion') in {'source-templates-gar-v1','source-templates-gar-v2'}
                    and 'пр-кт' in post.get('text','').lower() and utc(now) < expires_at(previous)):
                stats['unchanged']+=1;continue
        plan=templates.propose(post,source)
        kind=plan['state'];reason=plan['reason']
        if kind in {'incident','restoration'}:
            city=plan.get('city');city_id=city['id'] if city else None
            if city:
                source['municipalities']=list(set(source.get('municipalities',[]))|{city_id})
                store.db.execute('INSERT OR IGNORE INTO observed_coverage VALUES(?,?)',(cid,city_id));store.db.commit()
            aids=[]
            for address in plan['addresses']:
                address=dict(address)
                geo=geometry.get(address['id'])
                if geo:address.update(geo)
                ledger.addresses[address['id']]=address;aids.append(address['id'])
            event_id=cid+':'+mid+(':'+city_id if city_id else ':region')
            record={'reviewId':review_id,'sourceId':cid,'messageId':mid,'sourceHash':digest,
                    'category':plan['category'],'type':kind,'municipalityId':city_id,
                    'scope':plan.get('scope','municipality'),'addressIds':aids,'parserVersion':VERSION}
            if kind=='incident':
                record.update(eventId=event_id,title=plan['title'],description=plan['text'][:4000],
                    start=plan['start'],end=plan['end'],unresolvedAddresses=plan['unresolvedAddresses'],
                    addressMatchPrecision='house-range-unverified' if any(a.get('houseRangeSpecified',True) for a in plan['addresses']) else 'street')
                if store.db.execute('SELECT 1 FROM reviewed_events WHERE id=?',(event_id,)).fetchone():
                    try:
                        explicit = listed_avenues(plan) if previous and city and plan['category']=='water' else ()
                        ledger.enrich_addresses(record,now,explicit_additions=explicit)
                        stats['unchanged']+=1
                        continue
                    except ValueError:
                        kind='pending';reason='CHANGED_INCIDENT_REQUIRES_REVIEW'
            else:
                # Explicit whole-street restoration may also list the repair
                # location. Require coverage of every original address and a
                # single overlapping incident from the same source/city/category.
                candidates=[]
                for event_row in store.db.execute('SELECT payload FROM reviewed_events'):
                    event=ledger.projected(json.loads(event_row[0]))
                    if (event['sourceId']==cid and event['category']==plan['category']
                            and event['municipalityId']==city_id and set(event['addressIds']) & set(aids)
                            and event.get('addressMatchPrecision','street')=='street'
                            and not event.get('unresolvedAddresses') and not plan['unresolvedAddresses']
                            and utc(event['publishedAt'])<=utc(post['publishedAt'])):
                        # Never treat a house/range-specific restoration as a
                        # confirmation for a whole street. That needs a house ledger.
                        if any(a.get('houseRangeSpecified',True) for a in plan['addresses']):continue
                        if store.db.execute("SELECT 1 FROM review_log WHERE json_extract(payload,'$.targetEventId')=?",(event['eventId'],)).fetchone():continue
                        candidates.append(event)
                target=restoration_target(candidates,plan,aids,post['publishedAt'])
                if target:
                    original=store.db.execute('SELECT hash FROM posts WHERE channel=? AND id=?',
                                              (cid,target['messageId'])).fetchone()
                    if not original or original[0] != target['sourceHash']:
                        target=None
                if target:
                    record['targetEventId']=target['eventId']
                    # The ledger closes only addresses belonging to the incident;
                    # the full restoration publication remains immutable evidence.
                    record['addressIds']=list(target['addressIds'])
                else:
                    kind='pending'
                    reason='AMBIGUOUS_OR_UNMATCHED_RESTORATION'
                    if (len(candidates)==1 and plan['category']=='water'
                            and repair_site(plan['text'])
                            and repair_site(plan['text'])==repair_site(candidates[0].get('description',''))
                            and set(candidates[0]['addressIds'])-set(aids)):
                        reason='RESTORATION_ADDRESS_MISMATCH'
            if kind in {'incident','restoration'}:
                ledger.apply([record],now);stats['incidents' if kind=='incident' else 'restorations']+=1
        if kind in {'pending','information'}:stats[kind]+=1
        with store.db:store.db.execute('INSERT OR REPLACE INTO post_dispositions VALUES(?,?,?,?,?)',
            (cid,mid,digest,kind,reason))
    # Keep accepted address evidence across restarts independently of geometry API.
    catalog['addresses']=list(ledger.addresses.values())
    return ledger,stats
