"""Multi-currency reference FX fetcher (THB, MYR, VND, PHP, SGD, IDR vs CNY)."""
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from xml.etree import ElementTree as ET

from .io import atomic_bytes, atomic_text
from .paths import data_path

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
    if not isinstance(data, dict) or data.get('result') != 'success' or not isinstance(data.get('rates'), dict):
        raise ValueError('Invalid open.er-api payload')
    if data.get('base_code') != 'CNY':
        raise ValueError('汇率响应的基准币种须为 CNY')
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


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    with atomic_bytes(path) as handle:
        handle.write(data)


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_source(url: str, limit: int) -> bytes:
    req = Request(url, headers={'User-Agent': 'sku-screener/1.0'})
    with build_opener(ProxyHandler({}), _NoRedirects()).open(req, timeout=15) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError(f'FX response exceeds {limit} bytes')
    return body


def refresh_all(root=None):
    """Fetch live CNY -> SEA currencies from open.er-api.com and optionally persist atomically."""
    body = _fetch_source(OPEN_ER_SOURCE, 200_000)
    record = parse_open_er(body)
    record['observed_at'] = datetime.now(timezone.utc).isoformat()
    if root is not None:
        root = Path(root)
        _write_bytes_atomic(root / 'open-er-cny.json', body)
        with atomic_text(root / 'fx-observation.json') as fh:
            fh.write(json.dumps(record, ensure_ascii=False, indent=2))
    return record


def refresh(root, currency='THB'):
    """Refresh single currency; uses open.er-api for VND (absent in ECB) or as fallback."""
    if currency == 'VND':
        return refresh_all(root)
    try:
        body = _fetch_source(ECB_SOURCE, 100_000)
        record = parse_ecb(body, currency=currency)
        record['observed_at'] = datetime.now(timezone.utc).isoformat()
        root = Path(root)
        _write_bytes_atomic(root / 'ecb-reference.xml', body)
        with atomic_text(root / f'fx-ecb-{currency.lower()}.json') as fh:
            fh.write(json.dumps(record, ensure_ascii=False, indent=2))
        return record
    except Exception:
        return refresh_all(root)


def _is_fresh(observed_at: str | None, *, as_of: date | None = None, max_age_days: int = 7) -> bool:
    if not observed_at:
        return False
    try:
        ts = datetime.fromisoformat(observed_at.replace('Z', '+00:00'))
        obs_date = ts.astimezone(timezone.utc).date() if ts.tzinfo is not None else ts.date()
    except ValueError:
        return False
    today = as_of or datetime.now(timezone.utc).date()
    return timedelta(0) <= (today - obs_date) <= timedelta(days=max_age_days)


def retained(root, as_of=None, currency='THB', max_age_days=7):
    try:
        root = Path(root)
        obs_path = root / 'fx-observation.json'
        if obs_path.is_file():
            record = json.loads(obs_path.read_text(encoding='utf-8'))
            if record.get('schema_version') == 'multi-fx-v1':
                if not _is_fresh(record.get('observed_at'), as_of=as_of, max_age_days=max_age_days):
                    return None
                raw_path = root / 'open-er-cny.json'
                if raw_path.is_file():
                    verified = parse_open_er(raw_path.read_bytes())
                    if verified.get('payload_sha256') == record.get('payload_sha256'):
                        return {**verified, 'observed_at': record.get('observed_at')}
                return None
        ecb_path = root / f'fx-ecb-{currency.lower()}.json'
        if not ecb_path.is_file():
            ecb_path = obs_path
        record = json.loads(ecb_path.read_text(encoding='utf-8'))
        verified = parse_ecb((root / 'ecb-reference.xml').read_bytes(), today=as_of, currency=currency)
        if any(record.get(k) != verified[k] for k in verified):
            return None
        return {**verified, 'observed_at': record.get('observed_at')}
    except (OSError, ValueError, KeyError, ET.ParseError, InvalidOperation):
        return None


def load_live_fx_map(root=None, *, max_age_days: int = 7) -> dict[str, str]:
    """Return fresh currency->rate_per_cny map from local FX cache, or {} when absent/stale."""
    try:
        target = Path(root) if root is not None else data_path('fx')
        rec = retained(target, max_age_days=max_age_days)
        if isinstance(rec, dict) and isinstance(rec.get('rates_per_cny'), dict):
            return dict(rec['rates_per_cny'])
    except Exception:
        pass
    return {}
