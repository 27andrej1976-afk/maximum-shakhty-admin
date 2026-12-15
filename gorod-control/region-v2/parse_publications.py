"""Conservative source templates -> GAR-bound proposals, never guessed locations.

Unsupported text, missing/ambiguous settlement/street, image-only addresses and
unmatched restorations stay pending. Boilerplate about future restoration is
not a confirmation. Gazetteer and original post hashes are mandatory.
"""
import gzip
import json
import re
from collections import defaultdict
from datetime import timedelta, timezone
from pathlib import Path
from core import utc

LABELS={'water':'Вода','power':'Свет','mchs':'МЧС'}
PREFIX=r'(?:\bг\.?|\bгород(?:е)?|\bп\.?|\bпос\.?|\bпоселок|\bх\.?|\bхутор|\bст-ца|\bст\.?|\bстаница|\bс\.?|\bсело|\bрп\.?)\s*'
STREET=re.compile(r'(?<!\w)(ул(?:ица)?|просп(?:ект)?|пр-кт|пр-т|пр\.т|пер(?:еулок)?|бул(?:ьвар)?|пл(?:ощадь)?|шоссе|проезд|пр-д)(?:\.\s*|\s+)',re.I)
TYPES={'ул':'ул.','улица':'ул.','просп':'пр-кт','проспект':'пр-кт','пр-кт':'пр-кт','пр-т':'пр-кт','пр.т':'пр-кт',
       'пер':'пер.','переулок':'пер.','бул':'б-р','бульвар':'б-р','пл':'пл.','площадь':'пл.',
       'шоссе':'ш.','проезд':'проезд','пр-д':'проезд'}


MONTHS={'января':1,'февраля':2,'марта':3,'апреля':4,'мая':5,'июня':6,
        'июля':7,'августа':8,'сентября':9,'октября':10,'ноября':11,'декабря':12}
WATER_PRESSURE=re.compile(r'\bснижено\s+давление\b',re.I)
WATER_AREA=re.compile(r'\b(адреса|по направлениям|в направлении следующих районов улиц)\s*:',re.I)
WATER_END=r'ориентировочное время завершения работ'
WATER_CLOCK=(r'\s*(?:[—–:-]\s*)?(?:до\s+)?([0-9]{1,2})(?:[.:-]([0-9]{2})(?!\d)'
             r'(?:[ \t]+(?:час(?:а|ов)?\.?|ч\.))?|\s+час(?:а|ов)?\b)'
             r'(?:\s*,?\s+([0-9]{1,2})(?:\s+('+'|'.join(MONTHS)+r')\b|\.([0-9]{2})\.([0-9]{2,4})\b))?')


def water_notice_time(match, publication):
    """Resolve an explicitly published Moscow time near the original post date."""
    hour,minute,day,month,month_number,year=match.groups()
    value=publication.replace(hour=int(hour),minute=int(minute or 0),second=0,microsecond=0)
    if not day:
        return value
    target_month=MONTHS[month.lower()] if month else int(month_number)
    for offset in range(-1,8):
        candidate=value+timedelta(days=offset)
        matching_year=not year or str(candidate.year).endswith(year)
        if candidate.day==int(day) and candidate.month==target_month and matching_year:
            return candidate
    raise ValueError('Water notice date outside publication window')


def norm(text):
    return re.sub(r'[^а-яa-z0-9]+',' ',str(text).lower().replace('ё','е')).strip()


def evidence(post):
    if post.get('text','').strip():return post['text'],post['publishedAt'],False
    if post.get('forwarded'):
        for item in post.get('linkedContent',[]):
            if item.get('kind')=='FORWARD' and item.get('text','').strip():
                return item['text'],item.get('publishedAt') or post['publishedAt'],True
    return '',post['publishedAt'],False


class Templates:
    def __init__(self,index):
        self.index=index
        self.cities={c['id']:c for c in index['municipalities']}
        self.names=defaultdict(list);self.streets=defaultdict(list)
        for c in self.cities.values():self.names[norm(c['name'])].append(c)
        names=sorted(self.names,key=len,reverse=True)
        self.mention=re.compile(PREFIX+'('+ '|'.join(re.escape(n) for n in names)+r')(?![а-яa-z0-9])',re.I)
        for street in index['streets']:self.streets[street['municipalityId']].append(street)

    def city(self,text):
        clean=norm(text);found={}
        for hit in self.mention.finditer(clean):
            options=self.names[norm(hit.group(1))]
            if len(options)>1:
                options=[c for c in options if any(norm(d) in clean for d in c.get('districts',[]))]
            if len(options)==1:found[options[0]['id']]=options[0]
            else:return None
        return next(iter(found.values())) if len(found)==1 else None

    def addresses(self,body,city):
        # Source lists use both "пер. Ямской" and "Ямской пер".
        # Reorder only a whole bounded address fragment with an explicit type;
        # GAR matching below still decides existence and rejects ambiguity.
        parts=re.split(r'([,;\n])',body)
        suffix=re.compile(r'(.{1,120}?)\s+(ул(?:ица)?|пер(?:еулок)?|просп(?:ект)?|пр-кт|пр-т|пр\.т|бул(?:ьвар)?|пл(?:ощадь)?|шоссе|проезд|пр-д)\.?(\s+(?:д\.?\s*)?\d.*)?',re.I)
        for i in range(0,len(parts),2):
            fragment=parts[i].strip();hit=suffix.fullmatch(fragment)
            if hit and not STREET.search(fragment):parts[i]=hit[2]+' '+hit[1]+(hit[3] or '')
        body=''.join(parts)
        hits=list(STREET.finditer(body));found={};unknown=[]
        for n,hit in enumerate(hits):
            tail=body[hit.end():hits[n+1].start() if n+1<len(hits) else len(body)]
            raw=re.split('[,;\\n]',tail)[0].strip(' .:—–-')
            # A comma separates the street name from house numbers too, not
            # only from the next street. Keep this precision restriction.
            comma_house=bool(re.match(r'[^,;\n]+,[ \t]*(?:д(?:ом(?:а|ов)?)?\.?[ \t]*)?\d',tail,re.I))
            candidate=norm(raw);typ=TYPES[hit.group(1).lower()]
            matching=[s for s in self.streets[city['id']] if s['type']==typ
                      and (candidate==norm(s['name']) or candidate.startswith(norm(s['name'])+' '))]
            if matching:
                longest=max(len(norm(s['name'])) for s in matching)
                matching=[s for s in matching if len(norm(s['name']))==longest]
            matched_name = None
            if len(matching)==1: matched_name=norm(matching[0]['name'])
            elif not matching:
                # Only a unique first-name initial or omitted first name,
                # within the already exact GAR locality and street type.
                aliases=[]
                for street in self.streets[city['id']]:
                    parts=norm(street['name']).split()
                    if street['type']!=typ or len(parts)!=2 or not all(x.isalpha() for x in parts):continue
                    for alias in (parts[1], parts[0][0]+' '+parts[1]):
                        if candidate==alias or candidate.startswith(alias+' '):aliases.append((street,alias))
                if len({street['id'] for street,alias in aliases})==1 and aliases:
                    matching=[aliases[0][0]];matched_name=max((a for st,a in aliases),key=len)
            if len(matching)!=1 or matched_name is None:
                unknown.append(hit.group(0)+raw);continue
            s=matching[0]
            house_tail=candidate[len(matched_name):].strip()
            # Geometry is independent of existence in GAR. Source house/range
            # remains text; a street point must never claim a verified house.
            found[s['id']]={'id':s['id'],'municipalityId':city['id'],'streetId':s['id'],
                'label':s['type']+' '+s['name'],'name':s['name'],'type':s['type'],
                'sourceAddress':hit.group(0)+raw,'houseRangeSpecified':comma_house or bool(re.search(r'\d',house_tail)) or found.get(s['id'],{}).get('houseRangeSpecified',False),'verified':True,'geometryVerified':False,
                'locationPrecision':'street','verification':'GAR '+self.index['version']}
        return list(found.values()),unknown

    def propose(self,post,source):
        text,content_time,forwarded=evidence(post)
        result={'state':'pending','reason':'UNSUPPORTED_FORMAT','text':text,'contentPublishedAt':content_time}
        if not text.strip():return dict(result,reason='ATTACHMENT_OR_EMPTY_TEXT')
        # A reposted old notice never becomes a fresh incident at wrapper time.
        if utc(content_time)>utc(post['publishedAt'])+timedelta(minutes=5):return dict(result,reason='INVALID_CONTENT_TIME')
        cat=next(iter(source['categories']))
        if cat=='mchs':
            dates=re.findall(r'(?<!\d)(\d{1,2})\s+('+ '|'.join(MONTHS)+')',text.lower())
            if (source.get('regionCoverageVerified') and 'штормовое предупреждение' in text.lower()
                    and 'Ростовской области' in text and len(set(dates))==1):
                day,month=dates[0];pub=utc(content_time).astimezone(timezone(timedelta(hours=3)))
                try:start=pub.replace(month=MONTHS[month],day=int(day),hour=0,minute=0,second=0,microsecond=0)
                except ValueError:return dict(result,reason='INVALID_FORECAST_DATE')
                if timedelta(days=-1)<=start-pub<=timedelta(days=7):
                    return dict(result,state='incident',reason='DATED_REGIONAL_WEATHER_WARNING',category=cat,
                        city=None,scope='region',addresses=[],unresolvedAddresses=[],start=start.isoformat(),
                        end=(start+timedelta(days=1)).isoformat(),title='Штормовое предупреждение · Ростовская область')
            return dict(result,reason='MCHS_SCOPE_OR_OFFICIAL_EXPIRY_REVIEW')
        lower=text.lower().replace('ё','е')
        # Strict affirmative wording, not "будет возобновлено без предупреждения".
        restore=bool(re.search(r'(?:электроснабжение|водоснабжение|подача\s+воды)\s+(?:полностью\s+)?восстановлен[аоы]?\b|уведомляем\s+о\s+восстановлении\s+(?:холодного\s+)?водоснабжения',lower))
        water_area=WATER_AREA.search(text) if cat=='water' and not restore else None
        inverted_pressure=bool(water_area and WATER_PRESSURE.search(text[:water_area.start()]))
        alternate_water_notice=bool(water_area and (water_area[1].lower()!='адреса' or inverted_pressure))
        pressure=cat=='water' and ('снижение давления' in lower or inverted_pressure)
        outage=(cat=='power' and 'произошло технологическое нарушение' in lower and 'отключени' in lower
                or cat=='water' and ('отключение воды' in lower or pressure))
        if not restore and not outage:
            relevant=forwarded or re.search(r'отключ|водоснабж|электроснабж|подвоз[а-я]*\s+вод|порыв|ограничен|подач[аиу]\s+вод',lower)
            return dict(result,state='pending' if relevant else 'information',reason='NO_CURRENT_OUTAGE_TEMPLATE')
        city=self.city(re.sub(r'\b[Вв]\s+Шахтах\b','в городе Шахты',text) if alternate_water_notice else text)
        if not city:return dict(result,reason='MISSING_OR_AMBIGUOUS_GAR_LOCALITY')
        if alternate_water_notice:
            body=re.split(r'(?:'+WATER_END+r'|организован подвоз воды|ℹ|🔗|⏱|#)',text[water_area.end():],maxsplit=1,flags=re.I)[0]
        elif 'Адреса:' in text:
            body=text.split('Адреса:',1)[1];body=re.split(r'ℹ|🔗|⏱',body)[0]
        elif cat=='power':
            m=re.search(r'(?:в границах\s*:|в границах|потребителей по)\s*(.*?)(?:\n\s*\n|Ориентировочное)',text,re.I|re.S)
            if not m:return dict(result,reason='MISSING_AFFECTED_ADDRESS_BLOCK')
            body=m.group(1)
        else:return dict(result,reason='MISSING_AFFECTED_ADDRESS_BLOCK')
        addresses,unresolved=self.addresses(body,city)
        if not addresses:return dict(result,reason='UNRESOLVED_GAR_STREETS')
        start=utc(content_time)
        if cat=='power':
            t=re.search(r'\bв\s+(\d{1,2}):(\d{2})\s+произошло',text)
            if t:
                local=start.astimezone(timezone(timedelta(hours=3)))
                try:start=local.replace(hour=int(t[1]),minute=int(t[2]),second=0,microsecond=0)
                except ValueError:return dict(result,reason='INVALID_START_TIME')
                if start>utc(content_time)+timedelta(minutes=5):return dict(result,reason='START_AFTER_PUBLICATION')
        end=None
        t=re.search(r'в течение\s+(\d{1,2})\s+час',text,re.I)
        if t and 0<int(t[1])<=24:end=start+timedelta(hours=int(t[1]))
        else:
            t=re.search(r'Ориентировочное время завершения работ\s+(\d{1,2})[:-](\d{2})',text,re.I)
            if t:
                local=start.astimezone(timezone(timedelta(hours=3)))
                try:proposed=local.replace(hour=int(t[1]),minute=int(t[2]),second=0,microsecond=0)
                except ValueError:return dict(result,reason='INVALID_END_TIME')
                if proposed>=start:end=proposed
        planned=False
        if alternate_water_notice:
            publication=utc(content_time).astimezone(timezone(timedelta(hours=3)))
            introduction=text[:water_area.start()]
            begin_match=re.search(r'\bс'+WATER_CLOCK,introduction,re.I)
            end_match=re.search(WATER_END+WATER_CLOCK,text[water_area.end():],re.I)
            try:
                if begin_match:
                    start=water_notice_time(begin_match,publication)
                if end_match:
                    end=water_notice_time(end_match,publication)
            except ValueError:
                return dict(result,reason='INVALID_WATER_NOTICE_TIME')
            planned=start>publication
            if (end and end<start) or (re.search(r'\bбудет\s+снижено\b',introduction,re.I) and not begin_match):
                return dict(result,reason='AMBIGUOUS_WATER_NOTICE_TIME')
        # The public source's own text can be parsed; anonymous forwarded content
        # is kept but requires operator provenance confirmation before events.
        if forwarded:return dict(result,reason='FORWARDED_PROVENANCE_REVIEW',city=city,addresses=addresses)
        title=LABELS[cat]
        if pressure and not restore:
            title='Плановое снижение давления' if planned else 'Снижение давления'
        return dict(result,state='restoration' if restore else 'incident',reason='SOURCE_TEMPLATE_GAR_MATCH',category=cat,city=city,
                    addresses=addresses,unresolvedAddresses=unresolved,start=start.isoformat(),
                    end=end.isoformat() if end else None,title=title+' · '+city['name'])


def load_index(path):
    return json.loads(gzip.decompress(Path(path).read_bytes()))
