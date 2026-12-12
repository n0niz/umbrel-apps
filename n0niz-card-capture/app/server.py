"""Card Capture: turn card payment notifications into Firefly III transactions.

An automation app on the phone (MacroDroid, Tasker, ...) forwards each payment
notification to POST /api/hook?key=SECRET. Every card (Krak, Amex, a partner's
Visa, ...) has its own secret key and its own Firefly account, so one phone or
several phones can feed several cards. The text is parsed for amount, currency
and merchant and booked as a withdrawal from that card's account. Anything that
cannot be parsed safely lands in a review list in the web interface.

Standard library only.
"""

import hashlib
import io
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
CONFIG_FILE = DATA_DIR / "config.json"
EVENTS_FILE = DATA_DIR / "events.json"
FX_FILE = DATA_DIR / "fx.json"
PORT = int(os.environ.get("PORT", "8080"))
MAX_EVENTS = 1000
DEDUP_SECONDS = 60          # Android sometimes posts the same notification twice within seconds

DEFAULTS = {
    "firefly_url": os.environ.get("FIREFLY_URL", "http://firefly-iii_server_1:8080"),
    "token": os.environ.get("FIREFLY_TOKEN", ""),
    "account": "Krak Card",
    "currency": "EUR",
    "tag": "krak-card",
    "secret": "",
    "require": "",          # optional regex the text must match to be considered
    "ignore": r"declined|abgelehnt|failed|fehlgeschlagen|top.?up|aufgeladen|deposit|einzahlung",
    "fx_auto": True,        # paid in another currency (baht abroad): convert at the day's rate and book it
    "fx_markup": 0.0,       # % on top of the reference rate, if your card charges a currency fee
}

BASE_IGNORE = r"declined|abgelehnt|failed|fehlgeschlagen|verification|bestätigungscode|code:|tan\b|anmeld|login"
TEMPLATES = {
    "krak": {"name": "Krak Card", "account": "Krak Card", "tag": "krak-card", "app": "Krak",
             "ignore": BASE_IGNORE + r"|top.?up|aufgeladen|deposit|einzahlung"},
    "amex": {"name": "Amex", "account": "Amex", "tag": "amex", "app": "Amex",
             "ignore": BASE_IGNORE + r"|zahlung(?:seingang| erhalten| eingegangen)|payment received|statement|kontoauszug|"
                       r"abrechnung|membership rewards|punkte|points|limit|your payment|ihre zahlung|thank you for your payment|danke für ihre zahlung"},
    "visa": {"name": "DKB Visa", "account": "DKB Visa", "tag": "dkb-visa", "app": "DKB",
             "ignore": BASE_IGNORE + r"|geldeingang|zahlungseingang|überweisung|kontostand|saldo|freigabe|push.?tan|dauerauftrag"},
    "other": {"name": "Card", "account": "Card", "tag": "card", "app": "", "ignore": BASE_IGNORE},
}
CARD_KEYS = ("name", "account", "currency", "tag", "require", "ignore", "app", "digits")
MERGE_SECONDS = 2 * 60

lock = threading.Lock()
fx_lock = threading.Lock()


def new_card(template="other", **over):
    t = TEMPLATES.get(template, TEMPLATES["other"])
    c = {"id": secrets.token_hex(4), "template": template, "currency": "EUR", "require": "", "digits": "",
         "secret": secrets.token_urlsafe(18), **t}
    c.update({k: v for k, v in over.items() if v is not None})
    return c


# --------------------------------------------------------------- storage ---
def load_config():
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(CONFIG_FILE.read_text()))
    except (OSError, ValueError):
        pass
    if not cfg.get("cards"):
        # move the single-card setup of 1.0.x into the first card; its secret stays, so
        # the address already saved in MacroDroid keeps working
        cfg["cards"] = [new_card("krak", id="krak", account=cfg.get("account") or "Krak Card",
                                 currency=cfg.get("currency") or "EUR", tag=cfg.get("tag", "krak-card"),
                                 require=cfg.get("require", ""), ignore=cfg.get("ignore") or TEMPLATES["krak"]["ignore"],
                                 secret=cfg.get("secret") or secrets.token_urlsafe(18))]
        cfg["cards"][0]["name"] = cfg["cards"][0]["account"]
        save_config(cfg)
    return cfg


def card_by_id(cfg, cid):
    return next((c for c in cfg["cards"] if c["id"] == cid), cfg["cards"][0])


def save_config(cfg):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=1))
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG_FILE)


def load_events():
    try:
        return json.loads(EVENTS_FILE.read_text())
    except (OSError, ValueError):
        return []


def save_events(events):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = EVENTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(events[-MAX_EVENTS:], ensure_ascii=False, indent=1))
    os.replace(tmp, EVENTS_FILE)


# --------------------------------------------------------------- parsing ---
CUR_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP", "₺": "TRY", "฿": "THB", "¥": "JPY", "CHF": "CHF"}
CODE = r"(EUR|USD|GBP|CHF|THB|TRY|JPY|PLN|CZK|HUF|SEK|NOK|DKK|AUD|CAD)"
NUM = r"(\d{1,3}(?:[.,\s]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
AMOUNT_PATTERNS = [
    re.compile(r"([€$£₺฿¥])\s?" + NUM),                 # €12,34
    re.compile(NUM + r"\s?([€$£₺฿¥])"),                 # 12,34 €
    re.compile(CODE + r"\s?" + NUM, re.I),              # EUR 12.34
    re.compile(NUM + r"\s?" + CODE, re.I),              # 12.34 EUR
]
# a "shop" that is no shop: the notification is about the card bill being paid, not a purchase
GENERIC_MERCHANT = re.compile(r"(?:card |karten)?(?:payment|zahlung|bezahlung)|purchase|einkauf|transaction|umsatz|belastung", re.I)
REFUND = re.compile(r"refund|erstatt|gutschrift|returned|zurückerstatt|reversal|storniert", re.I)
# note: Krak adds "…Bitcoin-Cashback erhalten" to every payment, so cashback must NOT mean refund
GENERIC_TITLES = re.compile(r"^(krak|kraken|payment|zahlung|card payment|kartenzahlung|transaction|"
                            r"transaktion|purchase|einkauf|google wallet|google pay|wallet|neue? zahlung|dkb|zahlung erfolgreich)\b", re.I)
MERCHANT_PATTERNS = [
    # DKB: "1,09 EUR (1,09 EUR), GOOGLE *Google Play Ap, Visa Kreditkarte ****9281"
    re.compile(r"^\s*(?:zahlung erfolgreich|payment successful)?\s*(?:\([^)]*\))?\s*,\s*(.+?)\s*,\s*(?:visa|master|maestro|debit|kredit|giro|karte|card)\b", re.I),
    re.compile(r"\b(?:at|bei|an|to|für|for|from|von|@|merchant:|händler:)\s+(.+?)(?=\s+(?:for|für|with|mit|on|am|was|wurde|via|using|um|bezahlt|gezahlt|getätigt|abgebucht|paid|spent)\b|[.!,;(]|$)", re.I),
    re.compile(r"^(.+?)\s*[:\-–]\s*$"),
]


def to_number(s):
    s = s.replace(" ", "").replace(" ", "")
    if "," in s and "." in s:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        s = s.replace("." if dec == "," else ",", "").replace(",", ".")
    elif "," in s:
        head, tail = s.rsplit(",", 1)
        s = (head.replace(",", "") + "." + tail) if len(tail) in (1, 2) else s.replace(",", "")
    elif "." in s:
        head, tail = s.rsplit(".", 1)
        if len(tail) == 3 and head.isdigit():
            s = head + tail                      # 1.234 -> thousands
    return float(s)


def find_amount(text):
    for pat in AMOUNT_PATTERNS:
        m = pat.search(text)
        if not m:
            continue
        a, b = m.group(1), m.group(2)
        cur_raw, num = (a, b) if not re.match(r"\d", a) else (b, a)
        cur = CUR_SYMBOLS.get(cur_raw, cur_raw.upper())
        try:
            return to_number(num), cur, m.span()
        except ValueError:
            continue
    return None, None, None


CARD_DIGITS = re.compile(r"(?:[*•·x]{2,}|\.\.|endet auf|ending(?: in)?|karte)\s*(\d{4})\b", re.I)


LOOKS_LIKE_CARD = re.compile(r"(?:kredit|debit)?karte|\bcard\b|[*•·]{2,}\s*\d{4}|\bvisa\b|mastercard|maestro|american express|\bamex\b|girocard", re.I)
CARD_WORDS = {"amex": re.compile(r"american express|\bamex\b", re.I), "visa": re.compile(r"\bvisa\b", re.I),
              "krak": re.compile(r"\bkrak\b", re.I)}


def card_digits(text):
    return CARD_DIGITS.findall(text or "")


def clean_merchant(s):
    s = re.sub(r"\s+", " ", s.replace('"', "")).strip(" \t-–:.,;'")
    if "*" in s:                      # "PAYPAL *STEAM", "GOOGLE *Google Play" -> the part after the star
        tail = s.split("*", 1)[1].strip()
        if len(tail) >= 3:
            s = tail
    s = re.sub(r"\b(?:successful(?:ly)?|erfolgreich|approved|genehmigt)\b", "", s, flags=re.I).strip(" -–:.,")
    s = re.sub(r"^(?:(?:von|from|bei|at)\s+)+", "", s, flags=re.I)   # "Erstattung von 1,09 € von X" -> "X"
    if REFUND.fullmatch(s.strip()) or re.fullmatch(r"(?:rück|rueck)?erstattung|gutschrift|refund(?:ed)?", s.strip(), re.I):
        return ""                     # "Rückerstattung: 1,09 €" names no merchant
    return s[:80]


def parse(title, text):
    """Return dict(amount, currency, merchant, kind) or raise ValueError(reason)."""
    full = f"{title}\n{text}".strip()
    amount, currency, span = find_amount(full)
    if amount is None:
        raise ValueError("no amount found")
    if amount <= 0:
        raise ValueError("amount is zero")
    kind = "deposit" if REFUND.search(full) else "withdrawal"
    rest = (full[:span[0]] + " " + full[span[1]:]) if span else full
    merchant = ""
    for line in [l for l in rest.splitlines() if l.strip()] or [rest]:
        for pat in MERCHANT_PATTERNS:
            m = pat.search(line)
            if m and clean_merchant(m.group(1)) and not LOOKS_LIKE_CARD.search(m.group(1)):
                merchant = clean_merchant(m.group(1))
                break
        if merchant:
            break
    if not merchant and title.strip() and not GENERIC_TITLES.search(title.strip()) and not LOOKS_LIKE_CARD.search(title):
        t_amount, _, _ = find_amount(title)
        if t_amount is None:
            merchant = clean_merchant(title)
    return {"amount": round(amount, 2), "currency": currency, "merchant": merchant or "Card payment",
            "kind": kind}


# --------------------------------------------------------------- Firefly ---
def _get_json(url):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "card-capture"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def fx_rate(src, dst, day):
    """How much dst one src was worth on day (YYYY-MM-DD) and where the rate came from.
    The ECB reference rate (via Frankfurter: the last one published on or before that day), else
    open.er-api.com's latest rate. Kept in /data, so every payment of a day gets the same rate."""
    key = f"{day}|{src}|{dst}"
    with fx_lock:
        try:
            cache = json.loads(FX_FILE.read_text())
        except (OSError, ValueError):
            cache = {}
        if key in cache:
            return cache[key]["rate"], cache[key]["source"]
    tries = [(f"https://api.frankfurter.dev/v1/{day}?base={src}&symbols={dst}", "ECB", lambda j: j["rates"][dst]),
             (f"https://api.frankfurter.app/{day}?from={src}&to={dst}", "ECB", lambda j: j["rates"][dst]),
             (f"https://open.er-api.com/v6/latest/{src}", "open.er-api.com", lambda j: j["rates"][dst])]
    errs = []
    for url, source, pick in tries:
        try:
            rate = float(pick(_get_json(url)))
            if rate > 0:
                break
        except Exception as e:  # noqa: BLE001 - try the next source
            errs.append(f"{source}: {e}")
    else:
        raise ValueError("no exchange rate (" + "; ".join(errs)[:200] + ")")
    with fx_lock:
        try:
            cache = json.loads(FX_FILE.read_text())
        except (OSError, ValueError):
            cache = {}
        cache[key] = {"rate": rate, "source": source}
        if len(cache) > 3000:
            cache = dict(list(cache.items())[-2000:])
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        FX_FILE.write_text(json.dumps(cache))
    return rate, source


def convert(cfg, card, ev):
    """A payment in another currency than the card's: the card's amount at the day's rate (an estimate –
    the card's own rate differs by a few cents). The original amount stays in parsed["fx"]."""
    p = ev["parsed"]
    day = ev["received"][:10]
    rate, source = fx_rate(p["currency"], card["currency"], day)
    rate *= 1 + float(cfg.get("fx_markup") or 0) / 100
    p["fx"] = {"amount": p["amount"], "currency": p["currency"], "rate": round(rate, 8), "date": day, "source": source}
    p["amount"], p["currency"] = round(p["amount"] * rate, 2), card["currency"]


def ff(cfg, method, path, body=None, params=None):
    url = cfg["firefly_url"].rstrip("/") + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {cfg['token']}",
                                          "Accept": "application/vnd.api+json",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


def ensure_account(cfg, card):
    page = 1
    while True:
        res = ff(cfg, "GET", "/api/v1/accounts", params={"type": "asset", "limit": 200, "page": page})
        for a in res.get("data", []):
            if a["attributes"]["name"].lower() == card["account"].lower():
                return "exists"
        if not res.get("data") or page >= int(res.get("meta", {}).get("pagination", {}).get("total_pages") or 1):
            break
        page += 1
    ff(cfg, "POST", "/api/v1/accounts", {"name": card["account"], "type": "asset",
                                          "account_role": "defaultAsset", "currency_code": card["currency"]})
    return "created"


# ------------------------------------------------------------ payee names ---
# Chains as Firefly already knows them from the imports, so a notification and an
# imported statement end up on the same expense account ("LIDL 1603" -> "Lidl").
CANON = [(r"^LIDL\b", "Lidl"), (r"^EDEKA DRILLER", "Edeka Driller"), (r"^EDEKA\b", "Edeka"), (r"^KAUFLAND\b", "Kaufland"),
         (r"^ALDI\b", "Aldi"), (r"^REWE\b", "REWE"), (r"^NETTO\b", "Netto"), (r"^PENNY\b", "Penny"), (r"^ROSSMANN\b", "Rossmann"),
         (r"^DM[- ]?DROGERIE|^DM\b", "dm-drogerie markt"), (r"^MUELLER \d|^MÜLLER \d", "Müller"), (r"^IKEA\b", "IKEA Dortmund"),
         (r"ZALANDO", "Zalando"), (r"VINTED", "Vinted"), (r"^(AMZN|AMAZON)(?! ?KIDS| ?PRIME)", "Amazon"), (r"AMAZON ?KIDS", "Amazon Kids+"),
         (r"AMZNPRIME|AMAZON ?PRIME", "Amazon Prime"), (r"SATURN", "Saturn"), (r"MEDIA ?MARKT", "MediaMarkt"), (r"^THALIA\b", "Thalia"),
         (r"HENNES|^H&M\b|^HM\.COM", "H&M"), (r"^DEICHMANN", "Deichmann"), (r"^NORDSEE", "Nordsee"), (r"MC ?DONALD", "McDonald's"),
         (r"BURGER KING", "Burger King"), (r"^ARAL\b|^ARAL-", "Aral"), (r"^SHELL\b", "Shell"), (r"PLAYSTATION", "PlayStation Store"),
         (r"HUMBLE ?BUNDLE", "Humble Bundle"), (r"GOOGLE PLAY", "Google Play"), (r"GOOGLE ONE", "Google One"), (r"STEAM", "Steam"),
         (r"CLAUDE|ANTHROPIC", "Claude.ai"), (r"NETFLIX", "Netflix"), (r"SPOTIFY", "Spotify"), (r"LIEFERANDO", "Lieferando"),
         (r"FRANZL", "Franzl Kiosk (Tierpark)"), (r"HORSTHEMKE", "Bäckerei Horsthemke"), (r"MALZERS", "Malzers Backstube"),
         (r"TREFF BOCHUM", "Treff Bochum"), (r"HAARSTARK", "Haarstark"), (r"DOCMORRIS", "DocMorris"), (r"L.?OSTERIA", "L'Osteria")]
_acct_cache = {"t": 0, "names": []}


def _norm(s):
    return " ".join(w for w in re.sub(r"[^a-z0-9äöüß&+ ]", " ", s.lower()).split() if not any(ch.isdigit() for ch in w))


def known_names(cfg):
    """Expense and revenue account names already in Firefly (cached for an hour)."""
    if time.time() - _acct_cache["t"] < 3600:
        return _acct_cache["names"]
    names = []
    for typ in ("expense", "revenue"):
        page = 1
        while page <= 20:
            res = ff(cfg, "GET", "/api/v1/accounts", params={"type": typ, "limit": 200, "page": page})
            names += [a["attributes"]["name"] for a in res.get("data", [])]
            if page >= int(res.get("meta", {}).get("pagination", {}).get("total_pages") or 1):
                break
            page += 1
    _acct_cache.update(t=time.time(), names=names)
    return names


def payee_name(cfg, raw):
    """Tidy a notification merchant into the name Firefly already uses."""
    if not raw or raw == "Card payment":
        return raw
    try:
        names = known_names(cfg)
    except Exception:  # noqa: BLE001 - names are a nicety, booking must not fail on them
        names = []
    tidy = re.sub(r"(\s+[A-Z]?\d[\dA-Z\-/]{2,})+$", "", raw.strip()).strip(" *-")   # store numbers at the end
    n = _norm(tidy)
    exact = [x for x in names if n and _norm(x) == n]
    if exact:                                                   # Firefly already has exactly this payee
        return exact[0]
    up = raw.upper().strip()
    for pat, name in CANON:
        if re.search(pat, up):
            return name
    if n:
        pre = [x for x in names if _norm(x) and (n + " ").startswith(_norm(x) + " ") and len(_norm(x)) >= 4]
        if pre:
            return max(pre, key=lambda x: len(_norm(x)))       # "KAUFLAND BOCHUM" -> existing "Kaufland"
    return tidy.title() if tidy.isupper() and len(tidy) > 3 else tidy


def book(cfg, card, ev):
    p = ev["parsed"]
    name = payee_name(cfg, p["merchant"])
    if name != p["merchant"]:
        ev["booked_as"] = name
    base = {
        "type": p["kind"], "date": ev["received"], "amount": f"{p['amount']:.2f}",
        "description": name, "currency_code": card["currency"],
        "tags": [card["tag"]] if card["tag"] else [], "external_id": "cc-" + ev["id"],
        "notes": f"{ev.get('title', '')}\n{ev.get('text', '')}".strip()[:1000],
    }
    fx = p.get("fx")
    if fx:
        # converted by Card Capture: the original amount as foreign amount, the rate in the note, a tag to find
        # them (the card statement has the exact amount)
        base["notes"] = (f"Paid {fx['amount']:.2f} {fx['currency']} ≈ {p['amount']:.2f} {card['currency']} at the "
                         f"{fx['source']} rate {fx['rate']:.6f} of {fx['date']} (estimate)\n" + base["notes"])[:1000]
        base["tags"] = base["tags"] + ["fx-estimate"]
        base.update(foreign_amount=f"{fx['amount']:.2f}", foreign_currency_code=fx["currency"])
    if p["kind"] == "withdrawal":
        base.update(source_name=card["account"], destination_name=name)
    else:
        base.update(source_name=name, destination_name=card["account"])
    body = {"error_if_duplicate_hash": True, "apply_rules": True, "fire_webhooks": True, "transactions": [base]}
    try:
        res = ff(cfg, "POST", "/api/v1/transactions", body)
    except urllib.error.HTTPError as e:
        if not fx or e.code != 422:
            raise
        err = e.read()
        txt = err.decode(errors="replace")
        if "uplicate" in txt or not re.search(r"foreign|currenc", txt, re.I):
            raise urllib.error.HTTPError(e.url, e.code, e.msg, e.headers, io.BytesIO(err)) from None
        # that currency is not switched on in Firefly: book without the foreign amount (it stays in the note)
        base.pop("foreign_amount"); base.pop("foreign_currency_code")
        res = ff(cfg, "POST", "/api/v1/transactions", body)
    return res.get("data", {}).get("id")


def try_book(cfg, card, ev):
    try:
        ev["firefly_id"] = book(cfg, card, ev)
        fx = (ev.get("parsed") or {}).get("fx")
        ev["status"], ev["reason"] = "booked", (f"converted from {fx['amount']:.2f} {fx['currency']} at the {fx['source']} "
                                                f"rate of {fx['date']} – an estimate, tagged fx-estimate" if fx else "")
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        if e.code == 422 and re.search(r"valid (source|destination) account", body):
            # no auto-create: a renamed account would silently get a second twin
            ev["status"], ev["reason"] = "error", (f"Firefly has no asset account “{card['account']}”. If you renamed it "
                                                   "in Firefly, enter the new name for this card under Settings, then press Book.")
            return
        if e.code == 422 and "uplicate" in body:
            ev["status"], ev["reason"] = "duplicate", "already in Firefly"
        else:
            ev["status"], ev["reason"] = "error", f"Firefly {e.code}: {body[:300]}"
    except Exception as e:
        ev["status"], ev["reason"] = "error", f"Firefly not reachable: {e}"


def waiting_foreign(cfg, events):
    """Payments still in review only because they were paid in another currency."""
    out = []
    for ev in events:
        p = ev.get("parsed")
        if ev.get("status") == "review" and p and not p.get("fx") and str(ev.get("reason", "")).startswith("paid in"):
            if p["currency"] != card_by_id(cfg, ev.get("card", ""))["currency"]:
                out.append(ev)
    return out


def convert_waiting(cfg, ids=None):
    """Convert and book the waiting foreign-currency payments, oldest first. The second notification of a
    payment seen by two apps becomes a duplicate of the first, as when it arrives."""
    done = failed = dup = 0
    with lock:
        events = load_events()
        for ev in sorted(waiting_foreign(cfg, events), key=lambda e: e["received"]):
            if ids and ev["id"] not in ids:
                continue
            card = card_by_id(cfg, ev.get("card", ""))
            try:
                convert(cfg, card, ev)
            except ValueError as e:
                ev["reason"] = f"paid in {ev['parsed']['currency']}, enter the {card['currency']} amount (automatic conversion failed: {e})"
                failed += 1
                continue
            if any(o.get("status") == "booked" and same_payment(o, ev) for o in events):
                ev["status"], ev["reason"] = "duplicate", "same payment as an earlier notification from another app"
                dup += 1
                continue
            try_book(cfg, card, ev)
            if ev["status"] == "booked":
                done += 1
            else:
                failed += 1
        save_events(events)
    return {"booked": done, "duplicates": dup, "failed": failed}


# --------------------------------------------------------------- handling ---
def route_card(cfg, card, full):
    """A notification that names a card number goes to the card with those digits,
    whichever address it was sent to (one Google Wallet macro can serve all cards)."""
    found = card_digits(full)
    digits = lambda c: {d.strip() for d in re.split(r"[,\s]+", c.get("digits") or "") if d.strip()}  # noqa: E731
    if found:
        for c in cfg["cards"]:
            if digits(c) & set(found):
                return c, ""
    # no digits configured for it: go by the card's name in the text ("Visa", "American Express")
    named = [c for c in cfg["cards"] if (CARD_WORDS.get(c.get("template")) or re.compile(re.escape(c["name"]), re.I)).search(full)]
    if named:
        return named[0], ""
    if found and any(digits(c) for c in cfg["cards"]):
        return None, f"card ••{found[0]} is not set up here"
    if found and card.get("template") == "krak" and LOOKS_LIKE_CARD.search(full):
        return None, f"this names card ••{found[0]}, which is not the Krak card – set its last 4 digits under Settings"
    return card, ""


# names that say how it was paid, not where: the shop name from the other app is the better one
PROCESSORS = {"card payment", "sumup", "paypal", "stripe", "klarna", "zettle", "square", "sq", "adyen", "payone",
              "unzer", "mollie", "computop", "worldline", "nexi", "google pay", "apple pay", "krak", "curve"}


def generic_merchant(m):
    return (m or "").strip().lower() in PROCESSORS


def same_payment(a, b):
    """Two notifications about one payment: same card, kind and amount, within 2 minutes, from two DIFFERENT apps.
    The shop names may differ – one app says "SumUp", the other "Treff Bochum".
    Two notifications from the same app are always two payments."""
    pa, pb = a.get("parsed"), b.get("parsed")
    if not pa or not pb or a is b:
        return False
    apps = (a.get("app") or "").strip().lower(), (b.get("app") or "").strip().lower()
    return (a.get("card") == b.get("card") and pa["kind"] == pb["kind"]
            and abs(pa["amount"] - pb["amount"]) < 0.005
            and all(apps) and apps[0] != apps[1]
            and abs(datetime.fromisoformat(a["received"]).timestamp()
                    - datetime.fromisoformat(b["received"]).timestamp()) < MERGE_SECONDS)


def merge_duplicate(cfg, events, card, ev):
    """The same payment seen by two apps (e.g. Google Wallet and the card's own app)."""
    if not ev.get("parsed"):
        return False
    p = ev["parsed"]
    for old in reversed(events[-60:]):
        if old.get("status") not in ("booked", "review", "error") or not same_payment(old, ev):
            continue
        op = old["parsed"]
        if old["status"] != "booked":              # the first one is still waiting here
            ev["status"], ev["reason"] = "duplicate", "same payment as the other notification still waiting here – book that one"
            if generic_merchant(op["merchant"]) and not generic_merchant(p["merchant"]):
                op["merchant"] = p["merchant"]
            return True
        ev["status"], ev["reason"] = "duplicate", "same payment as an earlier notification from another app"
        if generic_merchant(op["merchant"]) and not generic_merchant(p["merchant"]) and old.get("firefly_id"):
            try:
                res = ff(cfg, "GET", f"/api/v1/transactions/{old['firefly_id']}")
                j = res["data"]["attributes"]["transactions"][0]
                nm = payee_name(cfg, p["merchant"])
                upd = {"transaction_journal_id": j["transaction_journal_id"], "description": nm}
                upd["destination_name" if p["kind"] == "withdrawal" else "source_name"] = nm
                ff(cfg, "PUT", f"/api/v1/transactions/{old['firefly_id']}", {"apply_rules": True, "transactions": [upd]})
                op["merchant"] = p["merchant"]
                ev["reason"] += f" · merchant “{nm}” added to the booking"
            except Exception as e:  # noqa: BLE001
                ev["reason"] += f" · could not add the merchant: {e}"
        return True
    return False


def handle_notification(card, title, text, app=""):
    cfg = load_config()
    card, why = route_card(cfg, card, f"{title}\n{text}")
    if not card:
        return {"status": "ignored", "reason": why}
    now = datetime.now(timezone.utc).astimezone()
    fingerprint = hashlib.sha256(f"{card['id']}|{title}|{text}".encode()).hexdigest()[:16]
    ev = {"id": f"{int(time.time() * 1000)}-{fingerprint[:6]}", "received": now.isoformat(timespec="seconds"),
          "title": title[:300], "text": text[:2000], "app": app[:80], "fp": fingerprint, "card": card["id"]}
    with lock:
        events = load_events()
        recent = [e for e in events[-50:] if e.get("fp") == fingerprint
                  and time.time() - datetime.fromisoformat(e["received"]).timestamp() < DEDUP_SECONDS]
        full = f"{title}\n{text}"
        if recent:
            ev["status"], ev["reason"] = "repeat", "identical notification within a minute – usually Android repeating it. If it really was a second payment, book it here."
            try:
                ev["parsed"] = parse(title, text)
            except ValueError:
                pass
        elif card["require"] and not re.search(card["require"], full, re.I):
            ev["status"], ev["reason"] = "ignored", "does not match the required pattern"
        elif card["ignore"] and re.search(card["ignore"], full, re.I):
            ev["status"], ev["reason"] = "ignored", "matches an ignore word"
        else:
            try:
                ev["parsed"] = parse(title, text)
                fx_err = ""
                if ev["parsed"]["currency"] != card["currency"] and cfg.get("fx_auto", True):
                    try:
                        convert(cfg, card, ev)
                    except ValueError as e:
                        fx_err = f" (automatic conversion failed: {e})"
                if ev["parsed"]["currency"] != card["currency"]:
                    ev["status"], ev["reason"] = "review", f"paid in {ev['parsed']['currency']}, enter the {card['currency']} amount{fx_err}"
                elif GENERIC_MERCHANT.fullmatch(ev["parsed"].get("merchant", "").strip()):
                    ev["status"], ev["reason"] = "review", (f"no shop in the notification (“{ev['parsed']['merchant']}”) – usually the card bill "
                                                            "being paid from your bank account, which your bank import already has. Ignore it, or book it if it really was a purchase.")
                elif not cfg["token"]:
                    ev["status"], ev["reason"] = "review", "no Firefly token set yet"
                elif not merge_duplicate(cfg, events, card, ev):
                    try_book(cfg, card, ev)
            except ValueError as e:
                # payment notifications always carry an amount; without one it is most
                # likely a news/summary/security message, so it is only logged
                ev["status"] = "ignored" if str(e) == "no amount found" else "review"
                ev["reason"] = "no amount found (probably not a payment)" if ev["status"] == "ignored" else str(e)
        events.append(ev)
        save_events(events)
    return {"status": ev["status"], "reason": ev.get("reason", ""), "parsed": ev.get("parsed")}


def extract_fields(raw, ctype, q):
    """Accept JSON, form data, query parameters or plain text from any automation app."""
    body = raw.decode(errors="replace")
    pick = lambda d, k: str((d.get(k) or [""])[0] if isinstance(d.get(k), list) else d.get(k) or "")
    if "title" in q or "text" in q:
        return pick(q, "title"), pick(q, "text"), pick(q, "app")
    try:
        d = json.loads(body)
        if isinstance(d, dict):
            return str(d.get("title", "")), str(d.get("text", "")), str(d.get("app", ""))
    except ValueError:
        pass
    if "form-urlencoded" in ctype:
        d = urllib.parse.parse_qs(body)
        return pick(d, "title"), pick(d, "text"), pick(d, "app")
    if body.lstrip().startswith("{"):
        # JSON broken by quotes inside the notification text: pull the fields out leniently
        grab = lambda k: (re.search(r'"%s"\s*:\s*"(.*?)"\s*(?:,\s*"\w+"\s*:|\}\s*$)' % k, body, re.S) or [None, ""])[1]
        return grab("title"), grab("text"), grab("app")
    return "", body, ""


# ------------------------------------------------------------------ HTTP ---
class Handler(BaseHTTPRequestHandler):
    server_version = "CardCapture/1.0"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json")

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 100_000:
            raise ValueError("too large")
        return self.rfile.read(n)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path in ("/", "/index.html"):
            return self._send(200, (APP_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        if url.path == "/api/config":
            cfg = load_config()
            out = {"firefly_url": cfg["firefly_url"], "token_set": bool(cfg["token"]), "cards": cfg["cards"],
                   "fx_auto": bool(cfg.get("fx_auto", True)), "fx_markup": float(cfg.get("fx_markup") or 0),
                   "waiting_foreign": len(waiting_foreign(cfg, load_events())),
                   "templates": {k: {"name": v["name"], "app": v["app"]} for k, v in TEMPLATES.items()}}
            return self._json(200, out)
        if url.path == "/api/events":
            return self._json(200, list(reversed(load_events()))[:200])
        self._json(404, {"error": "not found"})

    def do_POST(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        if url.path == "/api/hook":
            cfg = load_config()
            key = q.get("key", [""])[0] or self.headers.get("X-Key", "")
            card = None
            for c in cfg["cards"]:
                if secrets.compare_digest(key.encode(), c["secret"].encode()):
                    card = c
            if not card:
                return self._json(403, {"error": "wrong key"})
            try:
                raw = self._body()
            except ValueError:
                return self._json(413, {"error": "too large"})
            title, text, app = extract_fields(raw, self.headers.get("Content-Type", ""), q)
            if not (title or text).strip():
                return self._json(400, {"error": "empty notification"})
            return self._json(200, handle_notification(card, title, text, app))

        if url.path == "/api/test":
            data = json.loads(self._body() or b"{}")
            try:
                return self._json(200, {"ok": True, "parsed": parse(data.get("title", ""), data.get("text", ""))})
            except ValueError as e:
                return self._json(200, {"ok": False, "reason": str(e)})

        if url.path == "/api/convert":
            cfg = load_config()
            if not cfg["token"]:
                return self._json(400, {"error": "Set the Firefly token in Settings first."})
            try:
                data = json.loads(self._body() or b"{}")
            except ValueError:
                data = {}
            ids = set(data.get("ids") or []) or None
            return self._json(200, convert_waiting(cfg, ids))
        if url.path == "/api/rebook":
            data = json.loads(self._body() or b"{}")
            cfg = load_config()
            with lock:
                events = load_events()
                ev = next((e for e in events if e["id"] == data.get("id")), None)
                if not ev:
                    return self._json(404, {"error": "event not found"})
                if data.get("action") == "merchant":
                    name = (data.get("merchant") or "").strip()[:80]
                    if not name or ev.get("status") != "booked" or not ev.get("firefly_id"):
                        return self._json(400, {"error": "Enter a merchant for a booked payment."})
                    try:
                        res = ff(cfg, "GET", f"/api/v1/transactions/{ev['firefly_id']}")
                        j = res["data"]["attributes"]["transactions"][0]
                        upd = {"transaction_journal_id": j["transaction_journal_id"], "description": name}
                        upd["destination_name" if ev["parsed"]["kind"] == "withdrawal" else "source_name"] = name
                        ff(cfg, "PUT", f"/api/v1/transactions/{ev['firefly_id']}", {"apply_rules": True, "transactions": [upd]})
                    except Exception as e:  # noqa: BLE001
                        return self._json(502, {"error": f"Firefly: {e}"})
                    ev["parsed"]["merchant"] = name
                    ev["reason"] = "merchant added by you"
                elif data.get("action") == "ignore":
                    ev["status"], ev["reason"] = "ignored", "ignored by you"
                else:
                    try:
                        amount = float(str(data["amount"]).replace(",", "."))
                    except (KeyError, ValueError):
                        return self._json(400, {"error": "invalid amount"})
                    card = card_by_id(cfg, ev.get("card", ""))
                    ev["parsed"] = {"amount": round(amount, 2), "currency": card["currency"],
                                    "merchant": (data.get("merchant") or "Card payment").strip()[:80],
                                    "kind": "deposit" if data.get("kind") == "deposit" else "withdrawal"}
                    if not cfg["token"]:
                        return self._json(400, {"error": "Set the Firefly token in Settings first."})
                    twin = next((e for e in events if e.get("status") == "booked" and same_payment(e, ev)), None)
                    if twin and not ev.get("confirm_twin"):
                        # pressing Book on both notifications of one payment would book it twice
                        ev["status"], ev["confirm_twin"] = "repeat", True
                        ev["reason"] = (f"already booked from the {twin.get('app') or 'other'} notification – probably the same "
                                        "payment. Press Ignore, or Book again if it really was a second payment.")
                    else:
                        ev.pop("confirm_twin", None)
                        try_book(cfg, card, ev)
                save_events(events)
            return self._json(200, ev)

        if url.path == "/api/secret":
            data = json.loads(self._body() or b"{}")
            cfg = load_config()
            card = card_by_id(cfg, data.get("card", ""))
            card["secret"] = secrets.token_urlsafe(18)
            save_config(cfg)
            return self._json(200, {"secret": card["secret"]})
        self._json(404, {"error": "not found"})

    def do_PUT(self):
        if self.path != "/api/config":
            return self._json(404, {"error": "not found"})
        try:
            data = json.loads(self._body() or b"{}")
        except ValueError:
            return self._json(400, {"error": "invalid json"})
        cfg = load_config()
        # never send the stored token to a new address: a changed URL needs the token again
        new_url = str(data.get("firefly_url", cfg["firefly_url"])).strip()
        if new_url.rstrip("/") != cfg["firefly_url"].rstrip("/") and not data.get("token"):
            return self._json(400, {"error": "You changed the Firefly address - paste the token again to confirm."})
        if "firefly_url" in data:
            cfg["firefly_url"] = new_url
        if data.get("token"):
            cfg["token"] = data["token"].strip()
        if "fx_auto" in data:
            cfg["fx_auto"] = bool(data["fx_auto"])
        if "fx_markup" in data:
            try:
                cfg["fx_markup"] = max(0.0, min(10.0, float(str(data["fx_markup"]).replace(",", ".") or 0)))
            except ValueError:
                return self._json(400, {"error": "Currency fee must be a number (percent)."})
        if isinstance(data.get("cards"), list):
            old = {c["id"]: c for c in cfg["cards"]}
            cards = []
            for d in data["cards"]:
                c = old.get(d.get("id")) or new_card(d.get("template") or "other")
                for k in CARD_KEYS:
                    if k in d:
                        c[k] = str(d[k]).strip()
                c["currency"] = (c["currency"] or "EUR").upper()[:3]
                for k in ("require", "ignore"):
                    try:
                        re.compile(c[k])
                    except re.error as e:
                        return self._json(400, {"error": f"{c['name']}: {k} is not a valid pattern ({e})"})
                if not c["account"]:
                    return self._json(400, {"error": f"{c['name'] or 'Card'}: account name is required."})
                c["name"] = c["name"] or c["account"]
                cards.append(c)
            if not cards:
                return self._json(400, {"error": "Keep at least one card."})
            if len({c["account"].lower() for c in cards}) < len(cards):
                return self._json(400, {"error": "Two cards use the same Firefly account."})
            cfg["cards"] = cards
        msg = ""
        if cfg["token"]:
            try:
                done = [f"“{c['account']}” {ensure_account(cfg, c)}" for c in cfg["cards"]]
                msg = "Firefly connected · accounts " + ", ".join(done) + "."
            except urllib.error.HTTPError as e:
                return self._json(400, {"error": "Token rejected by Firefly." if e.code == 401 else f"Firefly error {e.code}"})
            except Exception as e:
                return self._json(400, {"error": f"Cannot reach Firefly: {e}"})
        save_config(cfg)
        self._json(200, {"ok": True, "message": msg})


if __name__ == "__main__":
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    load_config()
    print(f"Card Capture on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
