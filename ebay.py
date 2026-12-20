"""eBay lookup shared by app.py and bot.py: OAuth client-credentials token, get_item_by_legacy_id,
link / short-link parsing and marketplace mapping. Credentials come from .env (EBAY_APP_ID, EBAY_CERT_ID)."""
import base64, os, re, time
from datetime import datetime
import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'))
API = 'https://api.ebay.com'

# host suffix -> Browse API marketplace id (most specific first so ebay.com.au never matches ebay.com)
MARKETPLACES = {
    'ebay.com.au': 'EBAY_AU', 'ebay.com.hk': 'EBAY_HK', 'ebay.com.my': 'EBAY_MY', 'ebay.com.sg': 'EBAY_SG',
    'ebay.co.uk': 'EBAY_GB', 'ebay.ca': 'EBAY_CA', 'ebay.de': 'EBAY_DE', 'ebay.fr': 'EBAY_FR', 'ebay.it': 'EBAY_IT',
    'ebay.es': 'EBAY_ES', 'ebay.ie': 'EBAY_IE', 'ebay.at': 'EBAY_AT', 'ebay.ch': 'EBAY_CH', 'ebay.nl': 'EBAY_NL',
    'ebay.be': 'EBAY_BE', 'ebay.pl': 'EBAY_PL', 'ebay.com': 'EBAY_US',
}
SHORT = re.compile(r'^(https?://)?(www\.)?ebay\.(us|to|io)/', re.I)  # eBay share-button short links


class NotFound(Exception):
    """Listing is gone (HTTP 404)."""


_tok = {'value': None, 'exp': 0}


def token():
    if time.time() < _tok['exp'] - 60:
        return _tok['value']
    auth = base64.b64encode(f"{os.environ['EBAY_APP_ID']}:{os.environ['EBAY_CERT_ID']}".encode()).decode()
    r = requests.post(API + '/identity/v1/oauth2/token', timeout=30, headers={'Authorization': 'Basic ' + auth},
                      data={'grant_type': 'client_credentials', 'scope': 'https://api.ebay.com/oauth/api_scope'})
    r.raise_for_status()
    d = r.json()
    _tok.update(value=d['access_token'], exp=time.time() + d.get('expires_in', 7200))
    return _tok['value']


def parse_link(text):
    """eBay item URL or bare item number -> (item_id, marketplace), or None. No network."""
    text = (text or '').strip()
    if re.fullmatch(r'\d{9,15}', text):
        return text, 'EBAY_US'
    m = re.match(r'(?:https?://)?([^/\s?#:]+)(\S*)', text, re.I)
    if not m:
        return None
    host, path = m.group(1).lower(), m.group(2)
    mp = next((v for k, v in MARKETPLACES.items() if host == k or host.endswith('.' + k)), None)
    hit = mp and (re.search(r'/itm/(?:[^/?#]+/)?(\d{9,15})(?=[/?#]|$)', path) or
                  re.search(r'[?&](?:item|itemId|iid)=(\d{9,15})', path))
    return (hit.group(1), mp) if hit else None


def resolve(url):
    """Follow a short link (ebay.us / ebay.to) to the real listing URL."""
    return requests.get(url, allow_redirects=True, timeout=15, headers={'User-Agent': 'Mozilla/5.0'}).url


def find_item(text):
    """Pull the first eBay link out of free text (resolving short links). -> (item_id, marketplace) or None."""
    m = re.search(r'https?://\S+', text or '')
    url = m.group(0) if m else (text or '').strip()
    hit = parse_link(url)
    if not hit and SHORT.match(url):
        hit = parse_link(resolve(url if '://' in url else 'https://' + url))
    return hit


def _ts(s):
    return int(datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()) if s else 0


def fetch(item_id, marketplace='EBAY_US'):
    """Current listing data. Raises NotFound on 404."""
    def call(mp):
        return requests.get(API + '/buy/browse/v1/item/get_item_by_legacy_id', params={'legacy_item_id': item_id},
                            headers={'Authorization': 'Bearer ' + token(), 'X-EBAY-C-MARKETPLACE-ID': mp}, timeout=30)
    r = call(marketplace)
    if r.status_code in (400, 409) and marketplace != 'EBAY_US':
        r = call('EBAY_US')  # not every marketplace id is accepted by the Browse API
    if r.status_code == 404:
        raise NotFound(item_id)
    r.raise_for_status()
    d = r.json()
    p = d.get('currentBidPrice') or d.get('price') or {}
    # A foreign site shows a converted price (ebay.co.uk: 7.82 GBP for a US seller's 9.99 USD) that drifts with FX.
    # Use the seller's own amount and currency, whichever eBay site the link came from.
    value, cur = p.get('convertedFromValue') or p.get('value', '?'), p.get('convertedFromCurrency') or p.get('currency', '')
    stock = [a.get('estimatedAvailabilityStatus') for a in d.get('estimatedAvailabilities', [])]
    return dict(item_id=item_id, marketplace=marketplace, title=d.get('title', ''),
                url=d.get('itemWebUrl') or f'https://www.ebay.com/itm/{item_id}',
                image_url=(d.get('image') or {}).get('imageUrl', ''), end_ts=_ts(d.get('itemEndDate')),
                price=f'{value} {cur}'.strip(), bids=int(d.get('bidCount') or 0),
                auction='AUCTION' in d.get('buyingOptions', []),
                available='OUT_OF_STOCK' not in stock)


def price_value(price):
    """'809.95 USD' -> 809.95 (None if unparseable)."""
    try:
        return float(str(price).split()[0].replace(',', ''))
    except (ValueError, IndexError):
        return None


def currency(price):
    """'809.95 USD' -> 'USD' ('' if missing)."""
    parts = str(price).split()
    return parts[1].upper() if len(parts) > 1 else ''


def convert(amount, frm, to):
    """amount in `frm` -> `to`, at the European Central Bank's latest daily rate (frankfurter.dev, free, no key).
    Raises ValueError with a user-facing message."""
    frm, to = frm.upper(), to.upper()
    if frm == to or not to:
        return amount
    try:
        r = requests.get('https://api.frankfurter.dev/v1/latest', params={'amount': amount, 'from': frm, 'to': to}, timeout=15)
    except requests.RequestException as e:
        raise ValueError(f'Currency conversion failed ({e}); try again, or give the max in {to}.')
    if r.status_code == 404:
        raise ValueError(f"Unknown or unsupported currency: {frm}. Use a code like MYR, USD, GBP, EUR, SGD.")
    if not r.ok or to not in r.json().get('rates', {}):
        raise ValueError(f'Currency conversion {frm} → {to} failed; give the max in {to} instead.')
    return float(r.json()['rates'][to])


def problem(it, now=None):
    """Why this listing can't be watched, or None. Auctions must be live; Buy It Now must be in stock."""
    now = now or time.time()
    if it['auction'] and it['end_ts'] <= now:
        return 'This auction has already ended.'
    if not it['auction'] and (not it.get('available', True) or 0 < it['end_ts'] <= now):
        return 'This Buy It Now listing has already sold or ended.'
    return None


def lookup(text):
    """Link/short link/item number -> listing dict. Raises ValueError with a user-facing message."""
    hit = find_item(text)
    if not hit:
        raise ValueError("That doesn't look like an eBay item link.")
    try:
        return fetch(*hit)
    except NotFound:
        raise ValueError('Listing not found — it may have ended or been removed.')
