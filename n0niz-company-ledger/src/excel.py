"""Read the monthly Excel template locally. Never evaluate formulas or fetch links."""
from datetime import date, timedelta
from decimal import Decimal
import io, zipfile, re, posixpath, base64, hashlib, collections
from xml.etree import ElementTree as ET

def sheets(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if sum(x.file_size for x in z.infolist())>32000000 or len(z.infolist())>500:
            raise ValueError('Excel-Datei zu groß')
        def xml(path):
            data=z.read(path)
            if b'<!DOCTYPE' in data.upper():raise ValueError('Unzulässiges XML')
            return ET.fromstring(data)
        def txt(el):return ''.join(t.text or '' for t in el.iter() if t.tag.endswith('}t'))
        strings=[txt(el) for el in xml('xl/sharedStrings.xml')] if 'xl/sharedStrings.xml' in z.namelist() else []
        paths={rel.get('Id'):posixpath.normpath(posixpath.join('xl',rel.get('Target'))).lstrip('/') for rel in xml('xl/_rels/workbook.xml.rels')}
        wb=xml('xl/workbook.xml')
        if any(el.get('date1904') in ('true','1') for el in wb):raise ValueError('1904-Datumsformat nicht unterstützt')
        out={}
        for sh in wb.findall('.//{*}sheet'):
            name=sh.get('name')
            if name not in ('Monat','Preise','Journal','Gutscheine','Zeiten','Lohn','Tageskasse','Belege'):continue
            path=paths[next(v for k,v in sh.attrib.items() if k.endswith('}id'))]
            cells={}
            for c in xml(path).findall('.//{*}c'):
                if c.find('{*}f') is not None:continue
                v=c.findtext('{*}v','')
                if c.get('t')=='s':v=strings[int(v)]
                elif c.get('t')=='inlineStr':v=txt(c)
                if v.strip():cells[c.get('r')]=v.strip()
            out[name]=cells
        return out

def day(x):return (date(1899,12,30)+timedelta(days=int(float(x)))).isoformat()
def clock(x):
    m=round(float(x)*1440)
    return f'{m//60:02}:{m%60:02}'
def amount(x):
    n=Decimal(x or '0')
    if not n.is_finite() or abs(n)>99999999 or n.as_tuple().exponent < -8:raise ValueError('Ungültiger Betrag')
    return format(abs(n),'.2f')
def records(s,existing):
    def lines(name,cols):
        tab=s.get(name,{})
        for i in sorted({int(k[1:]) for k in tab if k[0] in cols and k[1:].isdigit() and int(k[1:])>=7}):
            row=[tab.get(c+str(i),'') for c in cols]
            if any(row):yield i,row
    if not {'Monat','Journal','Preise'}<=s.keys():raise ValueError('Monat, Journal und Preise erforderlich')
    start=day(s['Monat']['C5'])
    items=[];prices={};known={r['service']:r['price'] for r in existing if r['kind']=='Price'}
    def add(kind,d,source,**kw):
        items.append(dict(kind=kind,day=d,operator='Excel',source=source,**kw))
    for i,(code,name,p,dur,price) in lines('Preise','BCDEF'):
        if not all([code,name,p,dur,price]) or code in prices:raise ValueError(f'Preise {i} prüfen')
        title=f'{name} / {int(float(p))} P. / {int(float(dur))} min'
        prices[code]=title
        if known.get(title)!=int(Decimal(amount(price))*100):
            add('Price',date.today().isoformat(),f'Preise {i}',service=title,price=amount(price))
    if s['Monat'].get('C7') is not None:
        opening=Decimal(s['Monat']['C7'])
        if opening<0:raise ValueError('Negativer Anfangsbestand')
        if any('cash' in r and r['kind']!='Carry' for r in existing):
            if sum(r.get('cash',0) for r in existing if r['day']<start)!=opening*100:raise ValueError('Anfangsbestand weicht ab')
        else:add('Opening',start,'Monat C7',cash=amount(opening),ref='OPEN-'+start)
    vouchers={}
    for i,(code,typ,carry) in lines('Gutscheine','BDE'):
        if not code or code in vouchers:raise ValueError(f'Gutscheine {i} prüfen')
        vouchers[code]=typ or 'Offen'
        if Decimal(carry or 0)>0:
            old=[x for x in existing if x.get('voucher')==code.upper()]
            if old:
                if sum(x['change'] for x in old if x['day']<start)!=Decimal(carry)*100:raise ValueError(f'Gutschein {i} abgleichen')
            else:add('Carry',start,f'Gutscheine {i}',voucher=code,voucherType=vouchers[code],used=amount(carry),ref='GS-'+code)
    types=dict(zip(['Massage','Erstattung','GS Verkauf','GS Rückgabe','Ausgabe','Nettolohn','Einlage','Entnahme','Bankeinzahlung','Bankabhebung','Trinkgeld ein','Trinkgeld aus'],['Service','Refund','Issue','Return','Expense','Wage','Deposit','Withdrawal','To bank','From bank','Tip in','Tip out']))
    receipts={a[0]:a for _,a in lines('Belege','CEFGHL') if a[-1]=='Freigabe'}
    ids=set()
    for i,(d,jid,receipt,event,code,cash,card,bank,used,gs,staff,note) in lines('Journal','BCDEFGHIJKLM'):
        if event not in types or not jid or jid in ids or not receipt or not d:raise ValueError(f'Journal {i}: ID, Beleg, Datum oder Vorgang prüfen')
        ids.add(jid)
        kind=types[event]
        if kind in ('To bank','From bank'):
            if Decimal(bank or 0)+Decimal(cash or 0)!=0:raise ValueError(f'Umbuchung {i} prüfen')
            bank=''
        sign=-1 if kind in ('Refund','Return','Expense','Wage','Withdrawal','To bank','Tip out') else 1
        if any(Decimal(n or 0)*sign<0 for n in (cash,card,bank,used)):raise ValueError(f'Vorzeichen Journal {i} prüfen')
        if Decimal(used or 0) and kind not in ('Service','Refund'):raise ValueError(f'Gutschein Journal {i} prüfen')
        details={}
        if kind=='Expense':
            b=receipts.get(jid)
            if b and Decimal(b[3])!=abs(sum(Decimal(n or 0) for n in (cash,card,bank))):raise ValueError(f'Beleg Journal {i} abgleichen')
            details=dict(supplier=b[1] if b else 'Excel',category=b[2] if b else 'Sonstiges',vat=amount(b[4]) if b else '0')
        add(kind,day(d),f'Journal {i}',ref=jid+' / '+receipt,service=prices.get(code,''),cash=amount(cash),card=amount(card),bank=amount(bank),used=amount(used),voucher=gs,voucherType=vouchers.get(gs,'Offen'),staff=staff,note=note,**details)
    for i,(d,staff,a,b,pause) in lines('Zeiten','BCDEF'):
        add('Shift',day(d),f'Zeiten {i}',staff=staff,start=clock(a),end=clock(b),pause=int(float(pause)))
    for i,(staff,g,t,emp,er,ag,paid,ref) in lines('Lohn','BDEFGHLM'):
        if not all([staff,g,t,emp,er,ag,ref]) or any(Decimal(v)<0 for v in [g,t,emp,er,ag]):raise ValueError(f'Lohn {i} prüfen')
        add('Payroll',start,f'Lohn {i}',staff=staff,gross=amount(g),tax=amount(t),employee=amount(emp),deductions=amount(er),employer=amount(ag),ref=ref)
    for i,(count,ref,initial,note) in lines('Tageskasse','GIJK'):
        if count:
            add('Count',(date.fromisoformat(start)+timedelta(days=i-7)).isoformat(),f'Tageskasse {i}',counted=amount(count),ref=ref,note=note)
    for x in items:
        if x['kind']!='Price' and x['day'][:7]!=start[:7]:raise ValueError(x['source']+' außerhalb des Monats')
    return sorted(items,key=lambda x:x['day'])

def ingest(c,raw,apply,book,rows):
    c.execute('BEGIN IMMEDIATE')
    try:
        fingerprint=hashlib.sha256(raw).hexdigest()
        if c.execute('SELECT 1 FROM imports WHERE digest=?',(fingerprint,)).fetchone():raise ValueError('Datei bereits importiert')
        items=records(sheets(raw),rows(c))
        if not items:raise ValueError('Keine neuen Daten')
        for n,item in enumerate(items):
            item['token']=fingerprint+'-'+str(n)
            try:book(c,item,batch=True)
            except ValueError as ex:raise ValueError(item['source']+' / '+str(ex)) from ex
        result=dict(counts=dict(collections.Counter(x['kind'] for x in items)),total=len(items),digest=fingerprint)
        if apply:
            c.execute('INSERT INTO imports VALUES(?)',(fingerprint,))
            c.commit()
        else:c.rollback()
        return result
    except Exception:
        c.rollback()
        raise
