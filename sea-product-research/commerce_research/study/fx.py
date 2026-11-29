"""ECB reference cross-rate, retained with original XML; never a settlement quote."""
import hashlib
import json
from datetime import date,datetime,timedelta,timezone
from decimal import Decimal,InvalidOperation
from pathlib import Path
from urllib.request import urlopen
from xml.etree import ElementTree as ET

SOURCE='https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml'


def parse_ecb(body,today=None,currency='THB'):
    if len(body)>100000:raise ValueError('ECB document exceeds limit')
    root=ET.fromstring(body);rates={};days=[]
    for node in root.iter():
        if 'time' in node.attrib:days.append(date.fromisoformat(node.attrib['time']))
        if 'currency' in node.attrib:
            rate_currency=node.attrib['currency']
            if rate_currency in rates:raise ValueError('Duplicate ECB currency')
            value=Decimal(node.attrib['rate'])
            if not value.is_finite() or value<=0:raise ValueError('Invalid ECB rate')
            rates[rate_currency]=value
    today=today or datetime.now(timezone(timedelta(hours=8))).date()
    if len(days)!=1 or not timedelta(0)<=today-days[0]<=timedelta(days=7):raise ValueError('ECB reference date is future or stale')
    if currency not in ('THB','MYR','PHP','IDR'):raise ValueError('Unsupported currency')
    if not {currency,'CNY'}<=rates.keys():raise ValueError('Required ECB currencies absent')
    return {'schema_version':'ecb-reference-fx-v1','source':SOURCE,'reference_date':str(days[0]),
            currency.lower()+'_per_cny':str(rates[currency]/rates['CNY']),'eur_'+currency.lower():str(rates[currency]),'eur_cny':str(rates['CNY']),
            'scope':'informational_reference_not_settlement_quote','xml_sha256':hashlib.sha256(body).hexdigest()}


def refresh(root,currency='THB'):
    with urlopen(SOURCE,timeout=15) as response:body=response.read(100001)
    record=parse_ecb(body,currency=currency);record['observed_at']=datetime.now(timezone.utc).isoformat()
    root=Path(root);root.mkdir(parents=True,exist_ok=True)
    (root/'ecb-reference.xml').write_bytes(body)
    (root/'fx-observation.json').write_text(json.dumps(record,ensure_ascii=False,indent=2),encoding='utf-8')
    return record


def retained(root, as_of=None, currency='THB'):
    try:
        root=Path(root);record=json.loads((root/'fx-observation.json').read_text(encoding='utf-8'))
        verified=parse_ecb((root/'ecb-reference.xml').read_bytes(),today=as_of,currency=currency)
        if any(record.get(k)!=verified[k] for k in verified):return None
        return {**verified,'observed_at':record.get('observed_at')}
    except (OSError,ValueError,KeyError,ET.ParseError,InvalidOperation):return None
