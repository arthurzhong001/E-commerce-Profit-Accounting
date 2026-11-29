"""Multi-currency reference FX fetcher (THB, MYR, VND, PHP, SGD, IDR vs CNY)."""
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

ECB_SOURCE = 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml'
OPEN_ER_SOURCE = 'https://open.er-api.com/v6/latest/CNY'
SUPPORTED_CURRENCIES = ('THB', 'MYR', 'VND', 'PHP', 'SGD', 'IDR')

# Offline fallback mid-rates (market currency per 1 CNY) used only when live FX is not fetched.
FALLBACK_RATES_PER_CNY = {
    'THB': '4.78',
    'MYR': '0.62',
    'VND': '3520.00',
    'PHP': '8.15',
    'SGD': '0.186',
    'IDR': '2210.00',
}


def parse_open_er(body):
    data = json.loads(body.decode('utf-8'))
    if data.get('result') != 'success' or not isinstance(data.get('rates'), dict):
        raise ValueError('Invalid open.er-api payload')
    rates = {}
    for code in SUPPORTED_CURRENCIES:
        raw = data['rates'].get(code)
        if raw is None:
            continue
        val = Decimal(str(raw))
        if val.is_finite() and val > 0:
            rates[code] = format(val, 'f')
    if not rates:
        raise ValueError('No SEA currencies found in FX response')
    return {
        'schema_version': 'multi-fx-v1',
        'source': OPEN_ER_SOURCE,
        'reference_date': data.get('time_last_update_utc') or datetime.now(timezone.utc).date().isoformat(),
        'rates_per_cny': rates,
        **{f'{k.lower()}_per_cny': v for k, v in rates.items()},
        'scope': 'informational_mid_rate_apply_settlement_haircut_for_payout',
        'payload_sha256': hashlib.sha256(body).hexdigest(),
    }


def parse_ecb(body, today=None, currency='THB'):
    if len(body) > 100000:
        raise ValueError('ECB document exceeds limit')
    root = ET.fromstring(body)
    rates = {}
    days = []
    for node in root.iter():
        if 'time' in node.attrib:
            days.append(date.fromisoformat(node.attrib['time']))
        if 'currency' in node.attrib:
            rate_currency = node.attrib['currency']
            if rate_currency in rates:
                raise ValueError('Duplicate ECB currency')
            value = Decimal(node.attrib['rate'])
            if not value.is_finite() or value <= 0:
                raise ValueError('Invalid ECB rate')
            rates[rate_currency] = value
    today = today or datetime.now(timezone(timedelta(hours=8))).date()
    if len(days) != 1 or not timedelta(0) <= today - days[0] <= timedelta(days=7):
        raise ValueError('ECB reference date is future or stale')
    if currency not in SUPPORTED_CURRENCIES:
        raise ValueError('Unsupported currency')
    if not {currency, 'CNY'} <= rates.keys():
        raise ValueError(f'Required ECB currencies absent (ECB does not publish {currency}; use refresh_all)')
    return {
        'schema_version': 'ecb-reference-fx-v1',
        'source': ECB_SOURCE,
        'reference_date': str(days[0]),
        currency.lower() + '_per_cny': str(rates[currency] / rates['CNY']),
        'eur_' + currency.lower(): str(rates[currency]),
        'eur_cny': str(rates['CNY']),
        'scope': 'informational_reference_not_settlement_quote',
        'xml_sha256': hashlib.sha256(body).hexdigest(),
    }


def refresh_all(root=None):
    """Fetch live CNY -> SEA currencies from open.er-api.com and optionally persist."""
    req = Request(OPEN_ER_SOURCE, headers={'User-Agent': 'sea-product-research/1.0'})
    with urlopen(req, timeout=15) as response:
        body = response.read(200_000)
    record = parse_open_er(body)
    record['observed_at'] = datetime.now(timezone.utc).isoformat()
    if root is not None:
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        (root / 'open-er-cny.json').write_bytes(body)
        (root / 'fx-observation.json').write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
    return record


def refresh(root, currency='THB'):
    """Refresh single currency; uses open.er-api for VND (absent in ECB) or as fallback."""
    if currency == 'VND':
        return refresh_all(root)
    try:
        with urlopen(ECB_SOURCE, timeout=15) as response:
            body = response.read(100001)
        record = parse_ecb(body, currency=currency)
        record['observed_at'] = datetime.now(timezone.utc).isoformat()
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        (root / 'ecb-reference.xml').write_bytes(body)
        (root / 'fx-observation.json').write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
        return record
    except Exception:
        return refresh_all(root)


def retained(root, as_of=None, currency='THB'):
    try:
        root = Path(root)
        record = json.loads((root / 'fx-observation.json').read_text(encoding='utf-8'))
        if record.get('schema_version') == 'multi-fx-v1':
            raw_path = root / 'open-er-cny.json'
            if raw_path.is_file():
                verified = parse_open_er(raw_path.read_bytes())
                if verified.get('payload_sha256') == record.get('payload_sha256'):
                    return {**verified, 'observed_at': record.get('observed_at')}
            return None
        verified = parse_ecb((root / 'ecb-reference.xml').read_bytes(), today=as_of, currency=currency)
        if any(record.get(k) != verified[k] for k in verified):
            return None
        return {**verified, 'observed_at': record.get('observed_at')}
    except (OSError, ValueError, KeyError, ET.ParseError, InvalidOperation):
        return None
