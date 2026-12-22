"""Company Ledger. Single-studio bookkeeping companion behind a private proxy."""
from excel import ingest
import os, json, sqlite3, secrets, datetime as dt, csv, io, re, subprocess, hashlib, base64, time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore
ocr_lock=BoundedSemaphore(1)
from http.cookies import SimpleCookie
from zoneinfo import ZoneInfo
from contextlib import closing
ROOT=Path(__file__).parent
DATA=Path(os.getenv("DATA_DIR","data"))
DATA.mkdir(exist_ok=True)
DB=DATA/"ledger.db"
PASSWORD=os.getenv("LEDGER_PASSWORD","")
sessions={}
attempts=[]
def db():
    con=sqlite3.connect(DB)
    con.row_factory=sqlite3.Row
    return con
def init():
    with closing(db()) as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,stamp TEXT DEFAULT CURRENT_TIMESTAMP,day TEXT,kind TEXT,body TEXT,token TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS imports(digest TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS docs(id INTEGER PRIMARY KEY,hash TEXT UNIQUE,mime TEXT,raw BLOB,ocr TEXT,stamp TEXT DEFAULT CURRENT_TIMESTAMP);
        """)
def rows(c):
    return [dict(json.loads(r['body']),id=r['id'],stamp=r['stamp']) for r in c.execute('SELECT * FROM events ORDER BY day,id')]
def docs(c):
    return [dict(r) for r in c.execute('SELECT id,ocr,stamp FROM docs ORDER BY id DESC')]
def need(ok,msg):
    if not ok: raise ValueError(msg)
def amt(s):
    s=str(s or '0').strip().replace(',','.')
    need(re.fullmatch(r'\d{1,8}(\.\d{1,2})?',s),'Enter a positive amount with up to two decimals.')
    a,_,b=s.partition('.')
    return int(a)*100+int(b.ljust(2,'0'))
def balance(rs,day):
    return sum(e.get('cash',0) for e in rs if e['day']<=day)
def book(c,p,batch=False):
    if not batch:c.execute('BEGIN IMMEDIATE')
    rs=rows(c)
    k=p['kind']; day=dt.date.fromisoformat(p['day']).isoformat()
    need(day<=dt.datetime.now(ZoneInfo('Europe/Berlin')).date().isoformat(),'Future date')
    e=dict(kind=k,day=day)
    def field(name,required=True):
        t=str(p.get(name,'')).strip()
        need((t or not required) and len(t)<=250,'Check '+name)
        e[name]=t
        return t
    field('operator')
    field('note',False)
    need(not any(x['kind']=='Close' and day[:7]==x['day'][:7] for x in rs),'Month already closed')
    if k=='Price':
        field('service')
        e['price']=amt(p['price'])
        need(e['price']>0,'Missing price')
    elif k=='Shift':
        field('staff')
        start=dt.time.fromisoformat(field('start'));end=dt.time.fromisoformat(field('end'))
        pause=int(p['pause'])
        minutes=(end.hour-start.hour)*60+end.minute-start.minute-pause
        need(pause>=0 and minutes>0,'Check shift and break')
        need(not any(x['kind']=='Shift' and x['day']==day and x['staff']==e['staff'] and x['start']<e['end'] and x['end']>e['start'] for x in rs),'Shift overlaps')
        e.update(minutes=minutes,pause=pause)
    elif k=='Payroll':
        field('staff'); field('ref')
        for n in ('gross','tax','employee','employer','deductions'): e[n]=amt(p[n])
        e['net']=e['gross']-e['tax']-e['employee']-e['deductions']
        need(e['net']>=0 and e['gross']>0,'Check payroll')
        need(not any(x['kind']==k and x['ref']==e['ref'] for x in rs),'Payroll reference already used')
    elif k=='Count':
        field('ref')
        e.update(expected=balance(rs,day),counted=amt(p['counted']))
        need(e['expected']==e['counted'] or e['note'],'Explain the difference')
    elif k=='Close':
        month=[r for r in rs if r['day'][:7]==day[:7]]
        need(month,'No records in this month')
        for d in {r['day'] for r in month if r.get('cash')}:
            counts=[r for r in month if r['day']==d and r['kind']=='Count']
            need(counts and counts[-1]['counted']==balance(rs,d),'Reconcile cash for '+d)
        need(e['note']=='CLOSE','Enter CLOSE to lock this month permanently')
    else:
        need(k in ['Opening','Service','Refund','Expense','Issue','Carry','Return','Wage','Deposit','Withdrawal','To bank','From bank','Tip in','Tip out','Reversal'],'Unknown event')
        ref=field('ref')
        need(not any(r.get('ref')==ref and 'cash' in r for r in rs),'Receipt ID already used. Add a line suffix for split receipts.')
        if k=='Reversal':
            orig=next((x for x in rs if x['id']==int(p['original']) and 'cash' in x),None)
            need(orig and orig['kind'] not in ['Opening','Carry','Reversal'] and orig['day']<=day and e['note'],'Check original ID, date and reason')
            need(not any(x.get('original')==orig['id'] for x in rs),'Already reversed')
            e.update(original=orig['id'])
            for n in ('cash','card','bank','serviceValue','change','value','vat','used','expense','wage','customer'):
                if n in orig:e[n]=-orig[n]
            for n in ('service','voucher','staff','category'):
                if n in orig:e[n]=orig[n]
        else:
            sign=-1 if k in ['Refund','Expense','Return','Wage','Withdrawal','To bank','Tip out'] else 1
            for n in ('cash','card','bank'):e[n]=amt(p.get(n))*sign
            if k in ['To bank','From bank','Opening','Withdrawal','Deposit']:
                need(not e['card'] and not e['bank'],'Use only the cash field')
                if k in ['To bank','From bank']:e['bank']=-e['cash']
            if k=='Opening':need(not any('cash' in r and r['kind']!='Carry' for r in rs),'Opening cash must be first')
            used=amt(p.get('used')) if k in ['Service','Refund'] else 0
            if k=='Carry':
                need(not any(e[n] for n in ['cash','bank','card']),'Carry has no payment')
                used=amt(p['used'])
            value=abs(e['cash']) if k in ['To bank','From bank'] else abs(e['cash']+e['card']+e['bank'])+used
            need(value or k=='Opening','No amount')
            e.update(value=sign*value,used=sign*used)
            if k in ['Service','Refund']:
                field('service');field('staff',False)
                e['serviceValue']=e['value']
            if k in ['Service','Refund','Issue','Return']:e['customer']=e['value']-e['used']
            if k in ['Issue','Carry','Return'] or used:
                code=field('voucher').upper();e['voucher']=code
                prev=[r for r in rs if r.get('voucher')==code]
                if k in ['Issue','Carry']:
                    need(not prev,'Voucher ID already exists');field('voucherType')
                else:need(prev,'Unknown voucher')
                e['change']=e['value'] if k in ['Issue','Carry','Return'] else -e['used']
            if k=='Wage':field('staff');e['wage']=value
            if k=='Expense':
                field('category');field('supplier')
                e.update(expense=value,vat=amt(p.get('vat')))
                need(e['vat']<=value,'VAT exceeds total')
                if p.get('doc'):
                    did=int(p['doc'])
                    need(c.execute('SELECT id FROM docs WHERE id=?',(did,)).fetchone() and not any(r.get('doc')==did for r in rs),'Missing or previously posted receipt')
                    e['doc']=did
        if e['cash'] or k=='Opening':
            need(not any((x.get('cash') or x['kind'] in ['Count','Opening']) and x['day']>day for x in rs),'Enter cash chronologically')
            need(not any(x['kind']=='Close' and x['day'][:7]>day[:7] for x in rs),'Later month locked')
            need(balance(rs,day)+e['cash']>=0,'Negative till balance')
        if 'voucher' in e:
            related=[r for r in rs if r.get('voucher')==e['voucher']]
            need(all(r['day']<=day for r in related),'Voucher dates must be chronological')
            need(sum(r['change'] for r in related)+e['change']>=0,'Insufficient voucher balance')
            if k=='Refund':need(sum(r.get('used',0) for r in related if r['kind']!='Carry')>=-e['used'],'Refund exceeds redeemed credit')
    need(re.fullmatch('[a-zA-Z0-9-]{8,80}',p['token']),'Missing request ID')
    c.execute('INSERT INTO events(day,kind,body,token) VALUES(?,?,?,?)',(day,k,json.dumps(e),p['token']))
    if not batch:c.commit()
def scan(c,p):
    raw=base64.b64decode(p['file'],validate=True)
    typ=next((m for sig,m in [(b'%PDF-','application/pdf'),(b'\xff\xd8','image/jpeg'),(b'\x89PNG\r\n\x1a\n','image/png')] if raw.startswith(sig)),None)
    need(typ and len(raw)<=6000000,'Select a PDF, PNG or JPEG up to 6 MB')
    key=hashlib.sha256(raw).hexdigest()
    need(not c.execute('SELECT id FROM docs WHERE hash=?',(key,)).fetchone(),'Document already in archive')
    def run(args,data):
        return subprocess.run(args,input=data,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=22,check=True).stdout
    try:
        image=run(['pdftoppm','-singlefile','-scale-to','2100','-png','-'],raw) if typ=='application/pdf' else raw
        txt=run(['tesseract','stdin','stdout','-l','deu+eng'],image).decode(errors='replace')[:16000]
    except (OSError,subprocess.SubprocessError): txt=''
    c.execute('INSERT INTO docs(hash,mime,raw,ocr) VALUES(?,?,?,?)',(key,typ,raw,txt));c.commit()

def export(rs):
    buf=io.StringIO()
    out=csv.writer(buf,delimiter=';')
    keys=['id','day','kind','ref','service','cash','card','bank','used','voucher','change','serviceValue','customer','expense','supplier','category','vat','staff','wage','start','end','pause','minutes','gross','tax','employee','employer','deductions','net','counted','expected','doc','original','note','operator','stamp','price','voucherType','value']
    out.writerow(keys)
    def cell(n,x):
        if isinstance(x,int) and n not in ['id','minutes','pause','doc','original']:return f'{x/100:.2f}'.replace('.',',')
        if isinstance(x,str) and x.lstrip().startswith(('=','+','-','@')):return "'"+x
        return x
    for r in rs:out.writerow([cell(n,r.get(n,'')) for n in keys])
    return buf.getvalue().encode('utf-8-sig')
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*a):pass
    def send(self,res,typ='application/json',code=200,cookie=None,name=None):
        if not isinstance(res,bytes):res=json.dumps(res).encode()
        self.send_response(code)
        for k,v in [('Content-Type',typ),('Content-Length',str(len(res))),('Cache-Control','no-store'),('X-Content-Type-Options','nosniff'),('Content-Security-Policy',"default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'")]:self.send_header(k,v)
        if cookie:self.send_header('Set-Cookie','company_ledger_sid='+cookie+'; Path=/; SameSite=Strict; HttpOnly'+('; Secure' if self.headers.get('X-Forwarded-Proto')=='https' else ''))
        if name:self.send_header('Content-Disposition','attachment; filename="'+name+'"')
        self.end_headers();self.wfile.write(res)
    def api(self):
        path=self.path
        if path in ('/','/app.js') and self.command=='GET':
            return self.send((ROOT/('index.html' if path=='/' else 'app.js')).read_bytes(),('text/html' if path=='/' else 'text/javascript')+'; charset=utf-8')
        now=time.time()
        jar=SimpleCookie(self.headers.get('Cookie',''))
        sid=jar['company_ledger_sid'].value if 'company_ledger_sid' in jar else ''
        if self.command=='POST':
            need(self.headers.get('X-Studio')=='local' and self.headers.get_content_type()=='application/json','Invalid request')
            size=int(self.headers.get('Content-Length','0'));need(0<size<8300000,'File too large')
            p=json.loads(self.rfile.read(size))
            if path=='/login':
                attempts[:]=[t for t in attempts if t>now-90]
                need(len(attempts)<8,'Wait 90 seconds before retrying')
                if not secrets.compare_digest(str(p['password']).encode(),PASSWORD.encode()):
                    attempts.append(now);raise ValueError('Incorrect password')
                sid=secrets.token_urlsafe(32);sessions[sid]=now+28800
                return self.send({},cookie=sid)
        if sessions.get(sid,0)<now:return self.send({'error':'Sign in'},code=401)
        with closing(db()) as c:
            if self.command=='POST':
                if path=='/logout':sessions.pop(sid,None)
                elif path=='/book':book(c,p)
                elif path in ('/preview','/import'):
                    try:
                        raw=base64.b64decode(p['file'],validate=True)
                        if path=='/import':need(p['digest']==hashlib.sha256(raw).hexdigest(),'Excel-Datei wurde geändert')
                        result=ingest(c,raw,path=='/import',book,rows)
                    except ValueError:raise
                    except Exception:raise ValueError('Excel-Datei, Pflichtfelder und doppelte Belegnummern prüfen')
                    return self.send(result)
                elif path=='/scan':
                    need(ocr_lock.acquire(False),'OCR busy. Try again shortly.')
                    try:scan(c,p)
                    finally:ocr_lock.release()
                else:raise ValueError('Unknown action')
                return self.send({})
            if path=='/state':return self.send(dict(events=rows(c),docs=docs(c),today=dt.datetime.now(ZoneInfo('Europe/Berlin')).date().isoformat()))
            if re.fullmatch('/doc/[0-9]+',path):
                r=c.execute('SELECT * FROM docs WHERE id=?',(int(path[5:]),)).fetchone()
                need(r,'Unknown document')
                return self.send(r['raw'],r['mime'],name='receipt-'+path[5:]+{'image/jpeg':'.jpg','image/png':'.png','application/pdf':'.pdf'}[r['mime']])
            if re.fullmatch('/export/[0-9]{4}(-[0-9]{2})?',path):
                return self.send(export([r for r in rows(c) if r['day'].startswith(path[8:])]),'text/csv; charset=utf-8',name='ledger-'+path[8:]+'.csv')
            if path=='/backup':return self.send(c.serialize(),'application/octet-stream',name='studio-ledger.db')
            return self.send({},code=404)
    def do_GET(self):
        try:self.api()
        except (ValueError,TypeError,KeyError,AttributeError,sqlite3.IntegrityError) as err:
            self.send({'error':str(err) if isinstance(err,ValueError) else 'Check required fields or duplicate submission'},code=400)
    do_POST=do_GET
if __name__=='__main__':
    if len(PASSWORD)<12:raise SystemExit('Set LEDGER_PASSWORD to at least 12 characters')
    init()
    ThreadingHTTPServer(('0.0.0.0',8080),Handler).serve_forever()
