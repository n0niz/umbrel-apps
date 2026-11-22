"""Instant sorting without AI: category, topic tags, sender, date and title from the text.
The AI (if Ollama is there) refines this afterwards; your own edits always win."""
import datetime as dt
import re

# category = what kind of document it is (exactly one)
CATEGORIES = [
    ("Rechnung", "🧾", r"\brechnung\b|rechnungsnummer|rechnungsbetrag|invoice|zahlbar bis|abschlagsrechnung|jahresabrechnung|nebenkostenabrechnung|beitragsrechnung"),
    ("Vertrag", "📝", r"\bvertrag\b|vertragsnummer|mietvertrag|arbeitsvertrag|kaufvertrag|vereinbarung|vertragsbeginn|laufzeit|kündigungsfrist|versicherungsschein|police\b|auftragsbestätigung"),
    ("Bescheid", "🏛", r"\bbescheid\b|steuerbescheid|festsetzung|rechtsbehelfsbelehrung|einspruch|widerspruch.{0,40}(innerhalb|frist)|finanzamt|familienkasse|bundesagentur|jugendamt|stadt\s+\w+\s*[-–]|bürgeramt|landesamt"),
    ("Kontoauszug", "🏦", r"kontoauszug|kontostand|saldo|buchungstag|alter kontostand|neuer kontostand|depotauszug|jahressteuerbescheinigung|kontoabschluss"),
    ("Lohnabrechnung", "💼", r"lohnabrechnung|gehaltsabrechnung|entgeltabrechnung|verdienstabrechnung|bezüge|brutto.{0,30}netto|lohnsteuerbescheinigung|sozialversicherungsnachweis"),
    ("Beleg", "🧾", r"kassenbon|quittung|beleg-?nr|bon-?nr|kartenzahlung|ec-?karte|gegeben\s+\d|rückgeld|vielen dank für ihren einkauf|bestellbestätigung|zahlungsbestätigung"),
    ("Versicherung", "🛡", r"versicherung|versicherungsnummer|beitragsanpassung|schadensmeldung|versicherungsnehmer|deckungs"),
    ("Arzt & Gesundheit", "🩺", r"arztbrief|befund|diagnose|krankenkasse|rezept|arbeitsunfähig|praxis dr|klinik|krankenhaus|impf|heil- und kostenplan|labor"),
    ("Urkunde & Zeugnis", "🎓", r"urkunde|zeugnis|zertifikat|bescheinigung|approbation|diplom|teilnahmebestätigung|geburtsurkunde|heiratsurkunde"),
    ("Anleitung & Garantie", "📘", r"bedienungsanleitung|gebrauchsanweisung|garantie|gewährleistung|handbuch|installation|sicherheitshinweise"),
    ("Brief", "✉️", r"sehr geehrte|mit freundlichen grüßen|liebe[rs]?\s+\w+,|hallo\s+\w+,"),
]
OTHER = ("Sonstiges", "📄")
CAT_NAMES = [c[0] for c in CATEGORIES] + [OTHER[0]]
CAT_ICON = {c[0]: c[1] for c in CATEGORIES} | {OTHER[0]: OTHER[1]}

# tags = which area of life it belongs to (several allowed)
TAGS = [
    ("Wohnen", r"miete|vermieter|hausverwaltung|nebenkosten|wohnung|wohnungsgeber|hausrat|grundsteuer|rundfunkbeitrag|beitragsservice|müllabfuhr"),
    ("Energie", r"strom|gas\b|erdgas|fernwärme|stadtwerke|abschlag|zählerstand|kwh|energie"),
    ("Auto", r"\bkfz\b|fahrzeug|kennzeichen|werkstatt|inspektion|tüv|hauptuntersuchung|autohaus|zulassung|kraftfahrzeug|reifen|leasing"),
    ("Versicherung", r"versicherung|police|versicherungsschein|haftpflicht|hausrat|krankenversicherung|beitragsanpassung"),
    ("Steuern", r"steuer|finanzamt|elster|lohnsteuer|einkommensteuer|steuer-?id|steuernummer"),
    ("Bank & Finanzen", r"\bbank\b|sparkasse|volksbank|kredit|darlehen|depot|kontoauszug|iban|überweisung|zinsen|bitcoin|kraken|amex|american express|dkb"),
    ("Arbeit", r"arbeitgeber|gehalt|lohn|arbeitsvertrag|dienstplan|reisekosten|fortbildung|bewerbung|personalabteilung|universitätsklinikum|lwl"),
    ("Gesundheit", r"arzt|praxis|befund|diagnose|krankenkasse|apotheke|rezept|klinik|zahnarzt|physiotherapie|impf"),
    ("Familie & Kind", r"kindergeld|kita|kindergarten|schule|elterngeld|familienkasse|jugendamt|geburt|kinderarzt|betreuung"),
    ("Behörden", r"bürgeramt|stadtverwaltung|landesamt|bundesamt|ausweis|reisepass|meldebescheinigung|amtsgericht|behörde"),
    ("Telefon & Internet", r"mobilfunk|handy|telefon|internet|dsl|glasfaser|vodafone|telekom|o2\b|1&1|router|tarif"),
    ("Abos", r"abonnement|\babo\b|mitgliedschaft|monatlich kündbar|streaming|spotify|netflix|zattoo|fitness"),
    ("Einkauf", r"bestellung|lieferung|lieferschein|amazon|kassenbon|artikelnummer|rücksendung|warenkorb"),
    ("Reisen", r"flug|buchungsbestätigung|hotel|reise|bahn|db fernverkehr|boarding|check-in|urlaub"),
    ("Ausbildung & Studium", r"universität|studium|immatrikulation|semester|prüfung|kurs|weiterbildung|akademie|ihk"),
]
TAG_NAMES = [t[0] for t in TAGS]

_CAT_RE = [(n, re.compile(p, re.I)) for n, _, p in CATEGORIES]
_TAG_RE = [(n, re.compile(p, re.I)) for n, p in TAGS]
_LEGAL = re.compile(r"\b(gmbh(?:\s*&\s*co\.?\s*kg)?|ag|kg|e\.\s?v\.|se|ug|ohg|mbh|kgaa|inc\.?|ltd\.?)\b", re.I)
_ORG = re.compile(r"\b(finanzamt|stadtwerke|krankenkasse|\w*versicherung|sparkasse|volksbank|\w*bank\b|jugendamt|familienkasse|bundesagentur|landesamt|bürgeramt|praxis|\w*klinik\w*|universität\w*|hausverwaltung|stadt\b|kreis\b|amt\b)", re.I)
_SKIP_LINE = re.compile(r"^(seite|page|datum|date|tel|fax|e-?mail|www\.|http|iban|bic|ust|steuer-?nr|kundennummer|rechnungsnummer|herrn?|frau|an\b)", re.I)
_DATE = [
    (re.compile(r"\b(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})\b"), lambda m: (int(m[3]), int(m[2]), int(m[1]))),
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), lambda m: (int(m[1]), int(m[2]), int(m[3]))),
    (re.compile(r"\b(\d{1,2})\.\s?(januar|februar|märz|april|mai|juni|juli|august|september|oktober|november|dezember)\s+(\d{4})\b", re.I),
     lambda m: (int(m[3]), ["januar", "februar", "märz", "april", "mai", "juni", "juli", "august", "september", "oktober", "november", "dezember"].index(m[2].lower()) + 1, int(m[1]))),
]


def category(text, name=""):
    hay = (name + "\n" + (text or "")[:6000])
    best, score = OTHER[0], 0
    for n, rx in _CAT_RE:
        hits = len(rx.findall(hay))
        if n == "Brief":
            hits = min(hits, 1)  # a polite letter is the fallback, not the winner
        if hits > score:
            best, score = n, hits
    return best


def tags(text, name="", folder=""):
    hay = (folder + "\n" + name + "\n" + (text or "")[:8000])
    out = []
    for n, rx in _TAG_RE:
        if len(rx.findall(hay)) >= (1 if n in ("Auto", "Steuern", "Familie & Kind", "Reisen") else 2) or rx.search(folder + " " + name):
            out.append(n)
    return out[:4]


def sender(text):
    lines = [ln.strip() for ln in (text or "").splitlines()[:40] if ln.strip()]
    for ln in lines:  # a company or office in the letterhead
        if len(ln) > 80 or _SKIP_LINE.match(ln):
            continue
        if _LEGAL.search(ln) or _ORG.search(ln):
            ln = re.split(r"\s[·|•,–-]\s|\s{3,}", ln)[0].strip(" ,.-·")
            if 3 <= len(ln) <= 60 and not re.search(r"\d{5}", ln):
                return ln
    m = re.search(r"mit freundlichen grüßen\s*\n+\s*([^\n]{3,50})", text or "", re.I)
    return m.group(1).strip() if m else ""


def doc_date(text, fallback=""):
    today = dt.date.today()
    head = (text or "")[:3000]
    for rx, conv in _DATE:
        for m in rx.finditer(head):
            try:
                d = dt.date(*conv(m))
            except ValueError:
                continue
            if dt.date(1990, 1, 1) <= d <= today + dt.timedelta(days=31):
                return d.isoformat()
    return fallback


def title(name, cat, snd, date):
    stem = re.sub(r"[_]+", " ", re.sub(r"\.[a-z0-9]{2,5}$", "", name, flags=re.I)).strip()
    if stem and not re.fullmatch(r"(scan|img|image|dok|doc|document|dokument|file|pdf|bild|foto|photo|wa|screenshot)?[\s\-_]*[\d\s\-_.()]*", stem, re.I):
        return stem[:120]
    parts = [cat if cat != OTHER[0] else "Dokument"]
    if snd:
        parts.append(snd)
    if date:
        parts.append(f"{date[8:10]}.{date[5:7]}.{date[:4]}")
    return " · ".join(parts)[:120]


def sort(text, name="", folder="", file_date=""):
    cat = category(text, name)
    snd = sender(text)
    d = doc_date(text, file_date)
    return {"cat": cat, "tags": tags(text, name, folder), "sender": snd, "date": d, "title": title(name, cat, snd, d)}
