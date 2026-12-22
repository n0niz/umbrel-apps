const prices={}
const $=s=>document.querySelector(s), esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
let state,month='',tab='Übersicht',action='Service',doc='',operator='',timer
const labels={Service:'Massage',Issue:'Gutscheinverkauf',Expense:'Ausgabe',Refund:'Erstattung',Wage:'Nettolohn',Opening:'Anfangsbestand',Carry:'Gutscheinübertrag',Return:'Gutscheinrückgabe',Deposit:'Einlage',Withdrawal:'Entnahme','To bank':'Bankeinzahlung','From bank':'Bankabhebung','Tip in':'Trinkgeld ein','Tip out':'Trinkgeld aus',Reversal:'Storno',Count:'Kassensturz',Shift:'Arbeitszeit',Payroll:'Abrechnung',Price:'Preis',Close:'Monatssperre'}
const money=x=>'<span>'+((x||0)/100).toLocaleString('de-DE',{style:'currency',currency:'EUR'})+'</span>'
const sum=(a,k)=>a.reduce((s,r)=>s+(r[k]||0),0),unique=a=>[...new Set(a.filter(Boolean))]
const table=(heads,rows)=>'<table><thead><tr>'+heads.split('|').map(h=>'<th>'+h+'</th>').join('')+'</tr></thead><tbody>'+rows.map(r=>'<tr>'+r.map(v=>'<td class="'+(String(v).startsWith('<span>')?'num':'')+'">'+v+'</td>').join('')+'</tr>').join('')+'</tbody></table>'+(rows.length?'':'<p>Noch keine Einträge im Zeitraum.</p>')
const input=(name,title,type='text',value='',req=true)=>'<label>'+title+'<input '+(req?'required ':'')+(type=='number'?'min="0" step="0.01" ':'')+'type="'+type+'" name="'+name+'" value="'+esc(value)+'"></label>'
const cash=(n,t,v='')=>input(n,t+' €','number',v,false)
const select=(n,t,opts,val)=>'<label>'+t+'<select name="'+n+'">'+Object.entries(opts).map(([v,l])=>'<option value="'+esc(v)+'" '+(v==val?'selected':'')+'>'+esc(l)+'</option>').join('')+'</select></label>'
const menu=(n,t,arr,v)=>select(n,t,Object.fromEntries(arr.map(x=>[x,x])),v)
function show(s){$('#msg').textContent=s;clearTimeout(timer);timer=setTimeout(()=>$('#msg').textContent='',6000)}
async function api(url,data){
 let res=await fetch(url,data?{method:'POST',headers:{'Content-Type':'application/json','X-Studio':'local'},body:JSON.stringify(data)}:{})
 if(res.status==401){login();throw Error('Bitte anmelden')}
 let j=await res.json();if(!res.ok)throw Error(j.error);return j
}
function login(){state=null;$('#tools').innerHTML='';$('#view').innerHTML='<section id="login"><h1>Company Ledger</h1><p>Betriebliche Buchhaltung</p><form id="access">'+input('password','Passwort','password')+'<button type="submit">Anmelden</button></form></section>'}
async function load(){state=await api('/state');month=month||state.today.slice(0,7);render()}
function form(kind,inner,caption='Speichern'){
 const day=month==state.today.slice(0,7)?state.today:month+'-01'
 return '<section><form id="entry"><h2>'+labels[kind]+'</h2><input type="hidden" name="kind" value="'+kind+'">'+input('day','Datum','date',day)+input('operator','Bearbeitet von','text',operator)+inner+input('note','Vermerk / Grund','text','',false)+'<button type="submit">'+caption+'</button></form></section>'
}
function tiles(obj){return '<div class="grid">'+Object.entries(obj).map(([k,v])=>'<div class="tile"><small>'+esc(k)+'</small><b>'+v+'</b></div>').join('')+'</div>'}
function render(){
 let all=state.events,a=all.filter(x=>x.day.startsWith(month)),prior=all.filter(x=>x.day.slice(0,7)<month),to=prior.concat(a),tx=a.filter(x=>'cash'in x),end=sum(to,'cash'),services={...prices},body=''
 for(let r of all.filter(x=>x.kind=='Price'))services[r.service]=r.price
 const tabs=['Übersicht','Buchen','Journal','Kassenbuch','Gutscheine','Belege','Zeiten','Lohn','Preise','Excel','Abschluss']
 $('#tools').innerHTML='<button data-logout>Abmelden</button>'
 const ref=input('ref','Beleg-Nr. / Zeilen-ID'),staff=input('staff','Personal-ID'),vouch=input('voucher','Gutschein-ID'),pick=state.docs.find(r=>r.id==doc)
 const history=()=>table('Datum|ID|Vorgang|Beleg|Leistung / Zweck|Bar|Karte|Bank|GS genutzt|GS-ID|Personal|Erfasst von|Vermerk',tx.slice().reverse().map(x=>[x.day,x.id,labels[x.kind],esc(x.ref),esc(x.service||x.category||x.original||''),money(x.cash),money(x.card),money(x.bank),x.kind=='Carry'?'':money(x.used),esc(x.voucher),esc(x.staff),esc(x.operator),esc(x.note)]))
 if(tab=='Übersicht'){
 body=tiles({'Kundenzahlungen':money(sum(a,'customer')),'Leistungswert':money(sum(a,'serviceValue')),'Ausgaben ohne Lohn':money(sum(a,'expense')),'Kassenbestand':money(end)})+'<section><div class="row"><button class="on" data-action="Service">+ Massage</button><button data-action="Expense">Ausgabe</button><button data-action="Issue">Gutschein</button><button data-tab="Kassenbuch">Kasse zählen</button></div><p>Gutscheinverkauf zählt zur Zahlung, Einlösung zum Leistungswert. Beträge brutto.</p></section><section><h2>Letzte Buchungen</h2>'+history()+'</section>'
 }
 if(tab=='Buchen'){
 let k=action,inner=ref,svc=['Service','Refund'].includes(k)
 body='<section>'+select('choice','Vorgang',Object.fromEntries(Object.entries(labels).slice(0,15)),k)+'<p>Alle Beträge positiv eingeben. Die Buchungsart bestimmt das Vorzeichen. Bei Teilzahlung den vorgeschlagenen Barbetrag anpassen.</p></section>'
 if(k=='Reversal')inner+=input('original','Original-ID','number')
 else{
 if(svc)inner+=select('service','Leistung',{'':'Bitte auswählen',...Object.fromEntries(Object.entries(services).map(([s,c])=>[s,s+'  /  '+(c/100).toFixed(2)+' €']))})+input('staff','Personal-ID','text','',false)+input('voucher','Gutschein-ID','text','',false)+cash('used','Eingelöst')
 if(['Issue','Carry','Return'].includes(k))inner+=vouch+(k=='Return'?'':menu('voucherType','Gutscheintyp',['Offen','Einzweck','Mehrzweck']))
 if(k=='Wage')inner+=staff
 let text=pick?.ocr||'',matches=[...text.matchAll(/(?:gesamt|summe|total|betrag)[^\d\n]{0,16}(\d+[.,]\d{2})/gi)]
 if(k=='Expense')inner+=input('supplier','Lieferant','text',text.split('\n')[0].slice(0,80))+menu('category','Kategorie',['Massagebedarf','Wäsche','Hygiene','Miete','Energie','Gebühren','Werbung','Versicherung','Büro','Ausstattung','Software','Beratung','Sonstiges'])+cash('vat','USt laut Beleg')+(pick?'<input type="hidden" name="doc" value="'+pick.id+'"><div class="wide"><b>Scan #'+pick.id+' prüfen. Betragshinweis: '+esc(matches.at(-1)?.[1]||'—')+'</b><pre>'+esc(text)+'</pre></div>':'')
 if(k=='Carry')inner+=cash('used','Restwert')
 else inner+=cash('cash','Bar')+(['Deposit','Withdrawal','Opening','To bank','From bank'].includes(k)?'':cash('card','Karte')+cash('bank','Bank'))
 }
 body+=form(k,inner,'Prüfen und buchen')
 }
 if(tab=='Journal')body='<section>'+history()+'</section><button data-action="Reversal">Storno mit Original-ID</button>'
 if(tab=='Kassenbuch'){
 let running=sum(prior,'cash')
 body=tiles({'Anfang':money(running),'Eingang':money(sum(a.filter(x=>x.cash>0),'cash')),'Ausgang':money(-sum(a.filter(x=>x.cash<0),'cash')),'Ende':money(end)})+form('Count',ref+input('counted','Gezählt €','number'))+'<section><h2>Zählungen</h2>'+table('Datum|Bericht|Soll bei Zählung|Ist|Differenz zum aktuellen Buch|Kürzel|Erklärung',a.filter(x=>x.kind=='Count').map(x=>[x.day,esc(x.ref),money(x.expected),money(x.counted),money(x.counted-sum(to.filter(r=>r.day<=x.day),'cash')),esc(x.operator),esc(x.note)]))+'</section><section>'+table('Datum|Journal-ID|Beleg|Vorgang|Eingang|Ausgang|Bestand',tx.filter(x=>x.cash).map(x=>[x.day,x.id,esc(x.ref),labels[x.kind],money(Math.max(x.cash,0)),money(Math.max(-x.cash,0)),money(running+=x.cash)]))+'</section>'
 }
 if(tab=='Gutscheine')body=tiles({'Offener Wert':money(sum(to,'change')),'Verkauf im Monat':money(sum(a.filter(x=>x.kind=='Issue'),'value'))})+'<section><div class="row"><button data-action="Issue">Verkaufen</button><button data-action="Carry">Altbestand</button><button data-action="Service">Einlösen</button></div><br>'+table('Gutschein|Ausgabe|Typ|Änderung im Monat|Restwert|Journal-IDs',unique(to.map(x=>x.voucher)).map(v=>{let q=to.filter(x=>x.voucher==v);return [esc(v),q[0].day,esc(q[0].voucherType),money(sum(q.filter(x=>x.day.startsWith(month)),'change')),money(sum(q,'change')),q.map(r=>r.id).join(', ')]}))+'</section>'
 if(tab=='Belege')body='<section><h2>Beleg einlesen</h2><p>JPEG, PNG oder PDF bis 6 MB. Die lokale Texterkennung liest bei PDF nur Seite 1. Vor dem Buchen alle Werte am Original prüfen.</p><input type="file" id="scan" accept="image/jpeg,image/png,application/pdf"></section><section><h2>Archiv aller Monate</h2>'+table('Dokument|Eingang UTC|Textvorschau|Journal',state.docs.map(x=>{let post=all.find(r=>r.doc==x.id);return ['<a href="/doc/'+x.id+'">#'+x.id+'</a>',x.stamp,esc(x.ocr.slice(0,42)||'Manuell prüfen'),post?'#'+post.id:'<button data-review="'+x.id+'">Prüfen</button>']}))+'</section>'
 if(tab=='Zeiten')body=form('Shift',staff+input('start','Beginn','time')+input('end','Ende','time')+input('pause','Pause in Minuten','number','0'))+'<section>'+table('Tag|Personal|Beginn|Ende|Pause min|Stunden',a.filter(x=>x.kind=='Shift').map(x=>[x.day,esc(x.staff),x.start,x.end,x.pause,(x.minutes/60).toFixed(2)]))+'</section>'
 if(tab=='Lohn')body='<section>Abrechnung aus dem Lohnbüro übernehmen. Monatsvergleich nach Zahlungsdatum. <button data-action="Wage">Nettolohn zahlen</button></section>'+form('Payroll',staff+ref+input('gross','Brutto €','number')+cash('tax','Steuern')+cash('employee','SV AN')+cash('employer','SV AG')+cash('deductions','Weitere Abzüge'))+'<section>'+table('Personal|Stunden|Brutto|SV AG|Netto Soll|Gezahlt|Offen',unique(a.map(x=>x.staff)).map(s=>{let q=a.filter(x=>x.staff==s);return [esc(s),(sum(q,'minutes')/60).toFixed(2),...['gross','employer','net','wage'].map(k=>money(sum(q,k))),money(sum(q,'net')-sum(q,'wage'))]}))+'</section>'
 if(tab=='Preise')body=form('Price',input('service','Leistung inkl. Dauer und Personen')+input('price','Neuer Preis €','number'))+'<section>'+table('Leistung|Listenpreis|Leistungswert im Monat',Object.entries(services).map(([s,v])=>[esc(s),money(v),money(sum(a.filter(x=>x.service==s),'serviceValue'))]))+'</section>'

 if(tab=='Excel')body='<section><h2>Monatsbuch importieren</h2><p>Excel-Vorlage (.xlsx) auswählen. Die Vorschau prüft Preise, Journal, Gutscheinüberträge, Kassensturz, Arbeitszeiten und Abrechnungen. Berechnete Summen und Belegbilder werden nicht übernommen.</p><input type="file" id="xlsx" accept=".xlsx"><div id="preview"></div></section>'
 if(tab=='Abschluss'){
 const y=month.slice(0,4),yr=all.filter(x=>x.day.startsWith(y)),q=yr.filter(x=>Math.ceil(+x.day.slice(5,7)/3)==Math.ceil(+month.slice(5)/3))
 body='<section><h2>Bruttowerte in Euro</h2>'+table('Position|Monat|Quartal|Jahr',Object.entries({serviceValue:'Leistungen',customer:'Kundenzahlungen',expense:'Ausgaben',vat:'USt laut Ausgabenbelegen',wage:'Nettolöhne',cash:'Barbewegung inkl. Anfang',card:'Karte',bank:'Bank',change:'Veränderung Gutscheinbestand'}).map(([k,l])=>[l,...[a,q,yr].map(t=>money(sum(t,k)))]))+'<p>Abgleich mit Bank, Terminal, Lohnbüro und Originalbelegen vor der Sperre. Keine Steuerberechnung.</p><div class="row"><a href="/export/'+month+'">Monat CSV</a><a href="/export/'+y+'">Jahr CSV</a><a href="/backup">Sicherung inkl. Belege</a></div></section>'+(a.some(x=>x.kind=='Close')?'<section>Monat gesperrt.</section>':'<p>Endgültige Sperre für den gewählten Monat. Zuerst Sicherung erstellen. Als Vermerk CLOSE eingeben.</p>'+form('Close','','Monat sperren'))
 }
 $('#view').innerHTML='<nav>'+tabs.map(t=>'<button class="'+(tab==t?'on':'')+'" data-tab="'+t+'">'+t+'</button>').join('')+'</nav><div class="row"><h1>'+tab+'</h1><label class="push"><input id="month" type="month" value="'+month+'"></label></div>'+body
 if($('[name=service]')?.tagName=='SELECT')$('[name=service]').onchange=e=>{if(services[e.target.value])$('[name=cash]').value=(services[e.target.value]/100).toFixed(2)}
}
document.onclick=async e=>{
 let el=e.target.closest('button');if(!el)return
 let d=el.dataset
 if('logout'in d){await api('/logout',{});login();return}
 if(d.tab||d.action||d.review){doc=d.review||'';tab=d.tab||'Buchen';action=d.action||(doc?'Expense':'Service');render()}
}
document.onchange=e=>{
 if(e.target.id=='month'&&e.target.value){month=e.target.value;render()}
 if(e.target.name=='choice'){doc='';action=e.target.value;render()}
 if(e.target.id=='xlsx'){
 let file=e.target.files[0];$('#preview').innerHTML='';if(!file)return
 if(file.size>6000000)return show('Maximal 6 MB')
 let reader=new FileReader()
 reader.onload=async()=>{try{
 const file=reader.result.split(',')[1],resp=await api('/preview',{file})
 $('#preview').innerHTML='<h2>Vorschau</h2>'+table('Vorgang|Anzahl',Object.entries(resp.counts).map(([k,n])=>[esc(labels[k]),n]))+'<p>Vor dem Import Sicherung erstellen. Der Import wird dauerhaft gespeichert.</p><button id="accept">Import bestätigen</button>'
 $('#accept').onclick=async ev=>{ev.target.disabled=true;try{await api('/import',{file,digest:resp.digest});tab='Preise';await load();show(resp.total+' Einträge übernommen')}catch(err){show(err.message);ev.target.disabled=false}}
 }catch(err){show(err.message)}}
 reader.readAsDataURL(file)
 }
 if(e.target.id=='scan'){
 let f=e.target.files[0];if(!f)return
 if(f.size>6000000)return show('Maximal 6 MB')
 e.target.disabled=true;show('Texterkennung läuft …')
 let reader=new FileReader()
 reader.onload=async()=>{try{await api('/scan',{file:reader.result.split(',')[1]});await load();show('Beleg gespeichert')}catch(err){show(err.message);e.target.disabled=false}}
 reader.readAsDataURL(f)
 }
}
document.onsubmit=async e=>{
 e.preventDefault();let f=e.target,p=Object.fromEntries(new FormData(f)),loginForm=f.id=='access'
 if(!loginForm){
 if(p.kind=='Close'&&p.day.slice(0,7)!=month)return show('Monat prüfen')
 if(!confirm(labels[p.kind]+' am '+p.day+' speichern?'+(p.ref?'\nBeleg '+p.ref:'')+(p.cash||p.bank||p.card?'\nBar '+(p.cash||0)+' / Karte '+(p.card||0)+' / Bank '+(p.bank||0)+' €':'')))return
 operator=p.operator
 p.token=f.dataset.token||Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');f.dataset.token=p.token
 }
 let button=f.querySelector('button');button.disabled=true
 try{await api(loginForm?'/login':'/book',p);doc='';if(!loginForm){month=p.day.slice(0,7);show('Gespeichert')}await load()}catch(err){show(err.message);button.disabled=false}
}
load().catch(e=>{if(e.message!='Bitte anmelden')show(e.message)})
