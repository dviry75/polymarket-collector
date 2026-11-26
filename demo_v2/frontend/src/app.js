import {registerResearch} from './research.js';
import {pipelineHTML} from './pipeline.js';
import {assets,frames,durations,names,days,freshRule,validateRule,rulePayload,mapRule,mapTrade,cohortQuery,entryTimeLimit,formatDecimal,formatMoney,formatFee,compareDecimal,marketState,healthState} from './model.js';
import {createClient,errorMessage} from './api/client.js';
import {API_BASE} from './config.js';
import {t,localize} from './he.js';
import {resourcesHTML} from './resources.js';
import {registerNotifications} from './notifications.js';
import {registerTradeExports} from './trade_exports.js';
const $=s=>document.querySelector(s);
const esc=v=>String(v??'').replace(/[&<>"'A-Za-z]/g,c=>'&#'+c.codePointAt(0)+';');

const icons={mail:'M3 5h18v14H3zM3 5l9 7 9-7',chart:'M3 3v18h18M7 14l4-5 4 3 6-8',grid:'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',rules:'M5 5h14M5 12h14M5 19h14M8 3v4M16 10v4M10 17v4',settings:'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M5 19l2-2M17 7l2-2',plus:'M12 5v14M5 12h14',chevron:'m9 5 7 7-7 7',down:'m6 9 6 6 6-6',close:'m6 6 12 12M6 18 18 6',logout:'M9 4H4v16h5M10 12h11m-4-4 4 4-4 4',clock:'M12 8v5l3 2M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0',wallet:'M3 6h17v14H3zM3 6V3h14v3M15 10h6v6h-6z',target:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M17 12a5 5 0 1 1-10 0 5 5 0 0 1 10 0M12 10v4',up:'m6 14 6-6 6 6M12 8v12',fall:'m6 10 6 6 6-6M12 4v12',fee:'M6 3h12v18l-3-2-3 2-3-2-3 2zM9 8h6M9 12h6',filter:'M3 5h18l-7 8v6l-4 2v-8z',columns:'M3 4h18v16H3zM9 4v16M15 4v16',edit:'m15 4 5 5-11 11H4v-5zM13 6l5 5',copy:'M8 8h13v13H8zM16 8V3H3v13h5',trash:'M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7M14 10v7',shield:'M12 3 3 7v5c0 5 9 9 9 9s9-4 9-9V7zM8 12l3 3 5-6',activity:'M2 12h5l3-8 4 16 3-8h5',info:'M12 11v6M12 7h.01M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0',arrow:'M19 12H5m6-6-6 6 6 6',refresh:'M20 7v5h-5M4 17v-5h5M6 7a7 7 0 0 1 12-2l2 3M4 16l2 3a7 7 0 0 0 12-2',lock:'M5 10h14v11H5zM8 10V6a4 4 0 0 1 8 0v4',check:'m5 12 4 4L19 6'};
const icon=n=>`<svg viewBox="0 0 24 24" data-icon="${n}" aria-hidden="true"><path d="${icons[n]||icons.grid}"/></svg>`;
const money=formatMoney, price=v=>formatDecimal(v,4), tone=v=>v==null?'muted':compareDecimal(String(v),'0')>0?'up':compareDecimal(String(v),'0')<0?'down':'muted';
const date=iso=>iso?new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Jerusalem',day:'2-digit',month:'2-digit',year:'numeric'}).format(new Date(iso)):'—';
const time=iso=>iso?new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Jerusalem',hour:'2-digit',minute:'2-digit',second:'2-digit'}).format(new Date(iso)):'—';
const mmss=n=>`${String(Math.floor(n/60)).padStart(2,'0')}:${String(n%60).padStart(2,'0')}`;
const parseTime=v=>/^\d+:[0-5]\d$/.test(v)?v.split(':').reduce((a,n)=>a*60+Number(n),0):NaN;

const tradePageSizes=[10,25,50,100];
function storedTradePageSize(){
  try{const value=Number(localStorage.getItem('demo-trade-page-size'));return tradePageSizes.includes(value)?value:10;}
  catch{return 10;}
}
let pageSize=storedTradePageSize();

const emptyData=()=>({user:'',rules:[],allRules:[],trades:[],total:0,kpi:null,markets:null,health:null,healthFetchedAt:null,rulesLoaded:false,tradesLoaded:false,loaded:false,errors:{}});
let data=emptyData(),f={},tab='5m',advanced=false,page=1,draft=null,editing=false,dirty=false,modalAction=null,lastFocus=null;
let healthMode='UNKNOWN',initializing=true,loading=false,busy=false,loginError='',authenticating=false,revision=0,overlaySequence=0;
let optional={exitTime:false,exitReason:true},route=location.hash.slice(1)||'trades';
let cohortController;
const api=createClient(API_BASE,undefined,()=>expireSession());
registerNotifications(api);
registerTradeExports(api);
registerResearch(api,API_BASE);
const exitLabel=value=>({TAKE_PROFIT:'יעד רווח',STOP_LOSS:'עצירת הפסד',MARKET_RESOLUTION:'הכרעת השוק'})[value]??'—';
function expireSession(){revision++;cohortController?.abort();api.clearSession();data=emptyData();draft=null;dirty=false;loading=false;healthMode='UNKNOWN';closeOverlay();loginError='הסשן פג. יש להתחבר מחדש.';location.hash='login';render();}

function toast(msg){$('#toast').textContent=t(msg);$('#toast').style.display='block';clearTimeout(toast.timer);toast.timer=setTimeout(()=>$('#toast').style.display='none',3500);}
function badge(text,cls=''){return `<span class="badge ${cls}">${esc(t(text))}</span>`;}
function nav(path){if(dirty&&route.startsWith('rule'))return confirmAction('Discard unsaved changes?','Your edits have not been saved. Leave this rule editor?',()=>{dirty=false;draft=null;location.hash=path;},'Discard changes');location.hash=path;}
function shell(content){const current=route.startsWith('rule')?'Rules':route==='maintenance'?'Settings & maintenance':route==='research'?'נתוני שוק':'Trades';return localize(`<div class="app"><aside class="sidebar"><a href="#trades" class="brand" data-nav="trades"><div class="logo">${icon('chart')}</div><div><div class="brand-name">Polymarket</div><div class="brand-sub">RESEARCH WORKSPACE</div></div></a><div class="environment"><span>Environment</span>${badge('DEMO','demo')}</div><nav class="nav" aria-label="Main navigation"><div class="nav-label">WORKSPACE</div><a href="#trades" data-nav="trades" class="${current==='Trades'?'active':''}">${icon('grid')}<span>Overview & trades</span></a><a href="#rules" data-nav="rules" class="${current==='Rules'?'active':''}">${icon('rules')}<span>Rules</span><span class="nav-count">${data.rulesLoaded?data.rules.length:'—'}</span></a><a href="#maintenance" data-nav="maintenance" class="${current==='Settings & maintenance'?'active':''}">${icon('settings')}<span>Maintenance</span></a><div class="nav-label">מחקר</div><a href="#research" data-nav="research" class="${route==='research'?'active':''}">${icon('chart')}<span>נתוני שוק</span></a></nav><div class="sidebar-bottom"><div class="research-note"><b>${icon('shield')} A space to experiment</b><p>Simulated trades.<br>No real funds at risk.</p></div><div class="sidebar-foot">${icon('clock')} Asia/Jerusalem</div></div></aside><main class="main"><header class="topbar"><div class="breadcrumb"><span>Workspace</span>${icon('chevron')}<strong>${current}</strong></div>${badge('DEMO','demo')}<div class="top-right"><button class="health-btn ${healthMode==='READY'?'up':healthMode==='DEGRADED'?'warn':'down'}" data-action="health"><i class="dot"></i>${healthMode}${icon('down')}</button><span class="top-divider"></span><div class="user"><span class="avatar">${esc(data.user.slice(0,2).toUpperCase())}</span><span>${esc(data.user)}</span></div><button class="icon ghost" aria-label="Logout" data-action="logout">${icon('logout')}</button></div></header><div class="content"><div data-status-slot>${statusBanner()}</div>${content}<footer class="page-footer"><span>${icon('shield')} סביבת DEMO · מסחר מדומה בלבד</span><span>${route==='research'?'זמני המחקר לפי בחירת התצוגה · סינון ב־UTC':'All times in Asia/Jerusalem'}</span></footer></div></main></div>`);}

function render(){
  route=location.hash.slice(1)||'trades';
  if(initializing){$('#app').innerHTML=localize(`<main class="login-page"><div class="login-card" role="status">${badge('DEMO','demo')}<h2>בודק סשן…</h2><div class="loading"></div></div></main>`);return;}
  if(!data.user||route==='login'){$('#app').innerHTML=localize(login());return;}
  if(route==='rule/new'&&!draft){draft=freshRule();editing=false;}
  if(route.startsWith('rule/edit/')&&!draft){const found=data.rules.find(r=>r.id===route.split('/')[2]);if(found){draft=structuredClone(found);editing=true;}}
  if(route==='research'&&$('demo-market-research')){
    const status=$('.health-btn');
    if(status){status.className='health-btn '+(healthMode==='READY'?'up':healthMode==='DEGRADED'?'warn':'down');status.innerHTML='<i class="dot"></i>'+esc(t(healthMode))+icon('down');}
    const banner=$('[data-status-slot]');if(banner)banner.innerHTML=localize(statusBanner());
    return;
  }
  const content=route==='research'?'<demo-market-research></demo-market-research>':route==='rules'?rulesView():route==='maintenance'?maintenance():route.startsWith('rule/')?(draft?ruleForm():empty('הכלל אינו זמין',loading?'טוען את רשימת הכללים…':'יש לרענן את הנתונים ולנסות שוב.','רענון','refresh')):dashboard();
  // Preserve the independent notification form while refreshing the shell.
  const notificationPanel=$('demo-notifications');
  $('#app').innerHTML=shell(content);
  const notificationSlot=$('[data-notification-slot]');
  if(notificationSlot)notificationSlot.append(notificationPanel??document.createElement('demo-notifications'));
  document.querySelectorAll('[data-action=logout], [data-toggle-rule], [data-duplicate], [data-delete], #rule-form button[type=submit]').forEach(el=>el.disabled=busy);
}
function statusBanner(){
  const errors=Object.entries(data.errors);
  if(errors.length)return `<div class="banner error" role="alert">${icon('activity')}<div><b>לא ניתן לעדכן את כל הנתונים</b><div>נתונים קודמים מסומנים כלא עדכניים. ${errors.map(([key,error])=>esc(key+': '+errorMessage(error))).join('<br>')}</div></div><button data-action="refresh">ניסיון נוסף</button></div>`;
  if(loading)return `<div class="helper" role="status">${data.loaded?'מרענן נתונים…':'טוען נתונים…'}</div>`;
  if(!data.health)return `<div class="banner" role="status">מצב המערכת אינו זמין.</div>`;
  if(healthMode==='READY'&&data.health.entries_allowed)return '';
  return `<div class="banner">${icon('activity')}<div><b>${esc(t(healthMode))}</b><div>${data.health.entries_allowed?'יש רכיבים הדורשים תשומת לב.':'כניסות חדשות אינן זמינות כעת. פרטים במצב המערכת.'}</div></div><button data-action="health">View details</button></div>`;
}
function marketStrip(){
  return `<div class="section-head"><div class="section-title"><h2>Market prices</h2><small>${data.health?.market_data?.status==='CONNECTING'?'מתחבר מחדש · ':data.health?.market_data?.status==='DISCONNECTED'?'מנותק · ':''}${data.markets?'עודכן '+time(data.markets.as_of):'מחירים אינם זמינים'}${data.errors.markets?' · נתונים לא עדכניים':''}</small></div><div class="segment" role="group" aria-label="Market timeframe">${frames.map(tf=>`<button data-frame="${tf}" class="${tab===tf?'active':''}" aria-pressed="${tab===tf}">${tf}</button>`).join('')}</div></div><div class="markets">${assets.map(a=>{
    const m=data.markets?.instances.find(m=>m.is_current&&m.definition.asset===a&&m.definition.timeframe===tab);
    const side=(key)=>{const snapshot=m?.prices?.[key];const state=marketState(snapshot);const fresh=state==='FRESH'&&!data.errors.markets;return `<div class="quote-side"><span>${key}</span><small>${fresh?'עדכני':state==='NOT_LISTENING'?'לא עדכני':state==='UNAVAILABLE'?'לא זמין':'לא עדכני'}</small><small>${snapshot?.listening?'בהאזנה':'ללא האזנה'}</small><dl class="quote-book ${fresh?(key==='UP'?'up':'down'):'muted'}" title="${esc(snapshot?.observed_at??'')}"><div><dt>bid</dt><dd>${price(snapshot?.best_bid)}</dd></div><div><dt>ask</dt><dd>${price(snapshot?.best_ask)}</dd></div></dl></div>`;};
    const left=m?Math.max(0,Math.ceil((Date.parse(m.ends_at)-Date.now())/1000)):null;
    const progress=m?Math.max(0,Math.min(100,(Date.now()-Date.parse(m.starts_at))/(Date.parse(m.ends_at)-Date.parse(m.starts_at))*100)):0;
    return `<div class="market"><div class="market-top"><span class="coin ${a}">${a==='BTC'?'₿':a==='ETH'?'Ξ':a[0]}</span><b>${a}</b><small>${tab}</small></div><small class="market-instance" title="${esc(m?.instance_id??'')}">${esc(m?.slug??m?.instance_id??'אין שוק נוכחי')}</small><div class="market-prices">${side('UP')}${side('DOWN')}</div><div class="market-foot"><span title="${esc(m?.instance_id)}">${esc(m?.status??'לא זמין')}</span><span class="mono" data-ends="${esc(m?.ends_at??'')}">${left==null?'—':mmss(left)+' לסיום'}</span></div><div class="market-progress"><i style="width:${progress}%"></i></div></div>`;
  }).join('')}</div>`;
}
function kpis(){
  const m=data.kpi;
  const values=[['Wallet',money(m?.wallet),'Cash flow in selected scope','wallet',tone(m?.wallet)],['Success rate',m?.success_rate==null?'—':formatDecimal(m.success_rate,1)+'%','Excludes break-even trades','target',''],['Positive trades',m?.positive??'—','Closed with a net profit','up','up'],['Negative trades',m?.negative??'—','Closed with a net loss','fall','down'],['Total trades',m?.total_trades??'—',m?m.open+' open · '+(m.total_trades-m.open)+' closed':'—','chart',''],['Total fees',formatFee(m?.total_fees),'All fees in selected scope','fee','']];
  return `<div class="section-head"><div class="section-title"><h2>Performance overview</h2></div><span class="scope-label">${icon('filter')} Linked to trade filters</span></div><div class="stats-grid">${values.map(([label,value,hint,ic,cls])=>`<div class="stat-card"><div class="stat-label"><span>${label}</span>${icon(ic)}</div><div class="stat-value ${cls}" data-kpi="${label}">${value}</div><div class="stat-hint">${hint}</div></div>`).join('')}</div>`;
}

const options=(values,selected,translate=true)=>values.map(v=>{const [value,label]=Array.isArray(v)?v:[v,v];return `<option value="${esc(value)}" ${String(selected??'')===String(value)?'selected':''}>${esc(translate?t(label):label)}</option>`;}).join('');
function selectFilter(key,label,values){return `<div class="filter"><label for="f-${key}">${label}</label><select id="f-${key}" aria-label="${label}" data-filter="${key}">${options([['',t('All '+label.toLowerCase())],...values],f[key],key!=='rule')}</select></div>`;}
function filters(){return `<div class="filters">${selectFilter('rule','Rules',data.rules.map(r=>[r.id,r.name]))}${selectFilter('asset','Assets',assets)}${selectFilter('tf','Timeframes',frames)}${selectFilter('side','Sides',['UP','DOWN'])}${selectFilter('status','Statuses',['OPEN','CLOSED'])}<button data-action="dates">${icon('clock')}${f.from||f.to?'Custom dates':'All dates'}</button><button data-action="entry-time">${icon('clock')}זמן כניסה בשוק${f.entryStart||f.entryEnd?' •':''}</button><button data-action="advanced" aria-expanded="${advanced}">${icon('filter')}More filters${f.market||f.min||f.max?' •':''}</button>${Object.values(f).some(v=>v&&v!=='percent')?'<button class="ghost" data-action="clear">Reset</button>':''}</div>${advanced?`<div class="advanced"><label>Market<select data-filter="market">${options([['','All markets'],...assets.flatMap(a=>frames.map(t=>a+' '+t))],f.market)}</select></label><label>Movement at entry<select data-filter="measure">${options([['percent','Percentage (%)'],['amount','Price amount (USD)']],f.measure||'percent')}</select></label><label>Minimum<input type="number" step="any" data-filter="min" value="${esc(f.min??'')}" placeholder="No minimum"></label><label>Maximum<input type="number" step="any" data-filter="max" value="${esc(f.max??'')}" placeholder="No maximum"></label><small>Relative to underlying price at market open.<br>Use the asset filter to compare one asset.</small></div>`:''}`;}
function dashboard(){
  const rows=data.trades,total=data.total,pages=Math.max(1,Math.ceil(total/pageSize));
  const numbers=[...new Set([1,...Array.from({length:5},(_,i)=>page-2+i).filter(n=>n>=1&&n<=pages),pages])].sort((a,b)=>a-b);
  return `<div class="page-head"><div><div class="eyebrow">STRATEGY RESEARCH</div><h1>Overview & trades</h1><p class="subtitle">Every trade. Every outcome. A clearer view of your strategies.</p></div><div class="head-actions"><button class="primary" data-action="create">${icon('plus')}Create rule</button></div></div>${marketStrip()}${kpis()}<section class="panel"><div class="table-heading"><h2>Trades <span class="count">${data.tradesLoaded?total:'—'}</span></h2><div class="table-controls"><button data-action="export-trades">${icon('mail')}ייצוא Excel במייל</button><label class="page-size-control">עסקאות בעמוד<select data-page-size>${tradePageSizes.map(size=>`<option value="${size}" ${size===pageSize?'selected':''}>${size}</option>`).join('')}</select></label><button class="ghost" data-action="refresh">רענון</button><button class="ghost" data-action="columns">${icon('columns')}Columns</button></div></div>${filters()}${f.from||f.to?`<div class="filter-summary">${icon('clock')} Entry date: ${esc(f.from||'Beginning')} → ${esc(f.to||'Latest')} · Asia/Jerusalem</div>`:''}${f.entryStart||f.entryEnd?`<div class="filter-summary">${icon('clock')}זמן כניסה מתחילת השוק: <bdi>${mmss(Number(f.entryStart||0))} – ${f.entryEnd?mmss(Number(f.entryEnd)):'סוף כל שוק'}</bdi></div>`:''}${rows.length?tradesTable(rows):empty(data.errors.trades?'טעינת העסקאות נכשלה':loading?'טוען עסקאות…':'No trades yet',data.errors.trades?'אפשר לנסות לרענן שוב.':'עסקאות יוצגו כאשר כללים פעילים ימצאו כניסה מותרת.',data.errors.trades?'רענון':null,'refresh')}<div class="table-foot"><span>${data.tradesLoaded?(rows.length?`${(page-1)*pageSize+1}–${Math.min(page*pageSize,total)} of ${total}`:'0'):'—'} trades</span><div class="pagination"><button data-page="${page-1}" ${page===1||loading?'disabled':''} aria-label="Previous page">‹</button>${numbers.map((n,i)=>`${i&&n>numbers[i-1]+1?'<span>…</span>':''}<button data-page="${n}" ${page===n?'class="active"':''} ${loading?'disabled':''}>${n}</button>`).join('')}<button data-page="${page+1}" ${page>=pages||loading?'disabled':''} aria-label="Next page">›</button></div></div></section>`;
}
function tradesTable(rows){return `<div class="table-wrap"><table data-testid="trades-table" aria-label="Demo trades"><thead><tr>${['מספר עסקה','Rule','Market','Side','Entry time ↓','Entry','Shares',...(optional.exitTime?['Exit time']:[]),'Exit',...(optional.exitReason?['Exit reason']:[]),'Fees','Net P&L','Status',''].map(h=>`<th>${h}</th>`).join('')}</tr></thead><tbody>${rows.map(t=>`<tr><td class="mono" data-trade-serial>${t.serialNumber==null?'—':'#'+esc(t.serialNumber)}</td><td class="rule-cell"><button class="table-link" data-trade="${esc(t.id)}">${esc(t.ruleName)}</button><small class="trade-id" title="${esc(t.id)}">${esc(t.id)}</small></td><td><div class="asset-cell"><span class="coin ${esc(t.asset)}">${t.asset==='BTC'?'₿':t.asset==='ETH'?'Ξ':t.asset[0]}</span><b>${esc(t.asset)}</b><small>${esc(t.tf)}</small></div></td><td>${badge(t.side,t.side==='UP'?'up':'down')}</td><td class="mono">${time(t.entered)}<small>${date(t.entered)}</small></td><td class="num">${price(t.entry)}</td><td class="num">${esc(t.shares)}</td>${optional.exitTime?`<td class="mono">${time(t.exited)}</td>`:''}<td class="num">${price(t.exit)}</td>${optional.exitReason?`<td class="muted">${esc(exitLabel(t.reason))}</td>`:''}<td class="num muted">${formatFee(t.fees)}</td><td class="num ${tone(t.pnl)}">${money(t.pnl,true)}</td><td>${badge(t.status,t.status==='OPEN'?'info':'')}</td><td><button class="icon ghost" data-trade="${esc(t.id)}" aria-label="Details for ${esc(t.id)}">${icon('chevron')}</button></td></tr>`).join('')}</tbody></table></div>`;}
function empty(title,desc,cta,action){return `<div class="empty">${icon('chart')}<h3>${title}</h3><p>${desc}</p>${cta?`<button data-action="${action}" class="primary">${cta}</button>`:''}</div>`;}
function rulesView(){return `<div class="page-head"><div><div class="eyebrow">YOUR STRATEGIES</div><h1>Rules</h1><p class="subtitle">Define an idea. Test it consistently. Learn from the results.</p></div><button class="primary" data-action="create">${icon('plus')}Create rule</button></div><div class="rule-summary"><div class="panel"><small>Total rules</small><strong class="mono">${data.rulesLoaded?data.rules.length:'—'}</strong></div><div class="panel"><small>Enabled</small><strong class="mono up">${data.rulesLoaded?data.rules.filter(r=>r.enabled).length:'—'}</strong></div><div class="panel"><small>Disabled</small><strong class="mono muted">${data.rulesLoaded?data.rules.filter(r=>!r.enabled).length:'—'}</strong></div></div><div class="panel"><div class="table-heading"><h2>Strategy rules</h2><small>Independent wallets · Shared research workspace</small></div>${data.rules.length?`<div class="table-wrap"><table data-testid="rules-table" aria-label="Strategy rules"><thead><tr>${['Rule name','Markets','Entry trigger','Trade size','Frequency','TP / SL','Schedule','In-market windows','Status','Trades','Rule wallet','Net P&L','Actions'].map(x=>`<th>${x}</th>`).join('')}</tr></thead><tbody>${data.rules.map(r=>{const m={total:r.tradeCount,wallet:r.wallet,pnl:r.pnl};return `<tr><td><button class="table-link" data-edit="${r.id}">${esc(r.name)}</button>${!r.enabled?'<small>No new entries while disabled</small>':''}</td><td title="${r.markets.join(', ')}">${r.markets.slice(0,2).join(', ')}${r.markets.length>2?` <span class="count">+${r.markets.length-2}</span>`:''}</td><td class="mono">Ask = ${price(r.entry)}</td><td class="mono">${r.shares} shares</td><td>${r.frequency} / window</td><td class="mono"><span class="up">${r.tpOn?price(r.tp):'Off'}</span> / <span class="down">${r.slOn?price(r.sl):'Off'}</span></td><td title="${r.schedule.map(s=>days[s.day]+' '+s.start+'–'+s.end).join('; ')}">${r.schedule.length?r.schedule.length+' time ranges':'24/7'}</td><td title="${r.windows.map(w=>mmss(w.start)+'–'+mmss(w.end)).join('; ')}">${r.windows.length||'Full'} windows</td><td><div style="display:flex;align-items:center;gap:8px"><button class="toggle ${r.enabled?'on':''}" role="switch" aria-checked="${r.enabled}" aria-label="${r.enabled?'Disable':'Enable'} ${esc(r.name)}" data-toggle-rule="${r.id}"></button><small>${r.enabled?'Enabled':'Disabled'}</small></div></td><td class="num">${m.total}</td><td class="num ${tone(m.wallet)}">${money(m.wallet)}</td><td class="num ${tone(m.pnl)}">${money(m.pnl,true)}</td><td><div class="table-actions"><button data-edit="${r.id}" aria-label="Edit ${esc(r.name)}">${icon('edit')}</button><button data-duplicate="${r.id}" aria-label="Duplicate ${esc(r.name)}">${icon('copy')}</button><button data-delete="${r.id}" aria-label="Delete ${esc(r.name)}" class="ghost">${icon('trash')}</button></div></td></tr>`;}).join('')}</tbody></table></div>`:data.errors.rules?empty('טעינת הכללים נכשלה','אפשר לנסות לרענן שוב.','רענון','refresh'):!data.rulesLoaded?empty('טוען כללים…','',null,null):empty('Your first strategy starts here','Choose your markets and define when a rule can enter.','Create rule','create')}</div>`;}
function section(id,num,title,desc,body){return `<section id="${id}" class="panel form-section"><header><span class="section-number">${num}</span><div><h2>${title}</h2><p>${desc}</p></div></header>${body}</section>`;}
function field(label,key,value,suffix='',helper='',extra=''){return `<label class="field">${label}<div class="input-suffix"><input data-draft="${key}" type="number" step="any" value="${esc(value)}" ${extra}><span>${suffix}</span></div>${helper?`<small>${helper}</small>`:''}</label>`;}
function entryWindows(r){return `<div class="helper">חלונות משותפים לכל השווקים שנבחרו, בשניות ודקות מתחילת כל שוק. חלון מעבר לסוף שוק קצר אינו מאריך את השוק. ללא חלונות: כל משך השוק.</div><div class="window-group"><div class="section-head"><h3>חלונות כניסה משותפים</h3><button type="button" class="ghost" data-add-window="shared">${icon('plus')}Add window</button></div>${r.windows.map((w,i)=>`<div class="time-range"><input class="window-input mono" value="${mmss(w.start)}" data-window="shared" data-index="${i}" data-key="start" aria-label="תחילת חלון" placeholder="mm:ss"><span>–</span><input class="window-input mono" value="${mmss(w.end)}" data-window="shared" data-index="${i}" data-key="end" aria-label="סוף חלון" placeholder="mm:ss"><small>elapsed mm:ss</small><button type="button" class="icon ghost" data-remove-window="${i}" aria-label="Remove entry window">${icon('close')}</button></div>`).join('')||'<small>Full market window</small>'}</div>`;}
function ruleForm(){const r=draft;const sections=[['basic','Basic information'],['markets','Markets'],['entry','Entry'],['exits','Take profit & stop loss'],['schedule','General schedule'],['windows','In-market windows'],['conditions','Underlying conditions']];return `<div class="page-head"><div><button class="ghost" data-action="back-rules" style="padding-left:0;margin-bottom:8px">${icon('arrow')}Back to rules</button><h1>${editing?'Edit rule':'Create rule'}</h1><p class="subtitle">Turn your strategy into a clear, repeatable set of conditions.</p></div>${badge('DEMO RULE','demo')}</div><div class="form-layout"><nav class="form-nav" aria-label="Rule sections">${sections.map(([id,title],i)=>`<a href="#${id}" data-section="${id}"><span>0${i+1}</span>${title}</a>`).join('')}</nav><form id="rule-form" novalidate><div id="form-errors" class="errors" role="alert"></div>${section('basic','01','Basic information','Give this strategy a recognizable name.',`<label class="field">Rule name<input data-draft="name" value="${esc(r.name)}" placeholder="e.g. BTC Momentum" maxlength="120" required></label>`)}${section('markets','02','Markets','Select assets and timeframes for this rule.',`<div class="inline-tools"><span>${r.markets.length} of 21 selected</span><button type="button" data-action="all-markets">Select all</button><button type="button" class="ghost" data-action="no-markets">Clear</button></div><div class="market-picker">${assets.map(a=>`<div class="market-choice"><span class="coin ${a}">${a==='BTC'?'₿':a==='ETH'?'Ξ':a[0]}</span><b title="${names[a]}">${a}</b><div>${frames.map(tf=>`<label class="market-check"><input type="checkbox" data-market="${a} ${tf}" ${r.markets.includes(a+' '+tf)?'checked':''} aria-label="${a} ${tf}">${tf}</label>`).join('')}</div></div>`).join('')}</div>`)}${section('entry','03','Entry','Set the trigger, position size and entry limit.',`<div class="field-grid">${field('Entry trigger','entry',r.entry,'USD','Best ask must equal this price exactly.','min="0" max="1"')}${field('Trade size','shares',r.shares,'shares','Minimum 5 shares.','min="5"')}${field('Entry frequency','frequency',r.frequency,'max','Maximum entries per market window.','min="1" step="1"')}</div>`)}${section('exits','04','Take profit & stop loss','Enable either exit condition independently.',`<div class="exit-grid">${[['tp','Take profit','up'],['sl','Stop loss','down']].map(([key,label,cls])=>`<div class="exit-box"><div class="exit-box-head"><b class="${cls}">${label}</b><button type="button" class="toggle ${r[key+'On']?'on':''}" data-draft-toggle="${key}On" role="switch" aria-checked="${r[key+'On']}" aria-label="Enable ${label.toLowerCase()}"></button></div>${r[key+'On']?field(label+' price',key,r[key],'USD','','min="0" max="1"'):'<small>Disabled for this rule</small>'}${key==='sl'&&r.slOn?`<div class="stop-loss-delay"><div class="exit-box-head"><span id="sl-delay-label">השהיית עצירת הפסד</span><button type="button" class="toggle ${r.slDelayOn?'on':''}" data-draft-toggle="slDelayOn" role="switch" aria-checked="${r.slDelayOn}" aria-labelledby="sl-delay-label" aria-describedby="sl-delay-help"></button></div>${r.slDelayOn?field('משך ההשהיה','slDelaySeconds',r.slDelaySeconds,'שניות','1–3600 שניות מהכניסה לעסקה.','min="1" max="3600" step="1"'):''}<small id="sl-delay-help">מרגע הכניסה לעסקה. בתום ההשהיה נבדק המחיר העדכני; אין יציאה בגלל ירידה שחלפה. יעד רווח נשאר פעיל.</small></div>`:''}</div>`).join('')}</div>`)}${section('schedule','05','General schedule','Days and times when this rule is allowed to look for entries.',`<div class="helper">${icon('clock')} Asia/Jerusalem · ${r.schedule.length?'Unselected days are inactive. Overnight ranges continue into the next day.':'No schedule is set. This rule is active 24/7.'}</div>${days.map((day,d)=>{const ranges=r.schedule.map((s,i)=>({...s,index:i})).filter(s=>s.day===d);return `<div class="schedule-row"><label class="day-label"><input type="checkbox" data-day="${d}" ${ranges.length?'checked':''}>${day}</label><div class="time-ranges">${ranges.length?ranges.map(s=>`<div class="time-range"><input type="time" step="1" data-schedule="${s.index}" data-key="start" value="${s.start}" aria-label="${day} start time"><span class="muted">–</span><input type="time" step="1" data-schedule="${s.index}" data-key="end" value="${s.end}" aria-label="${day} end time">${s.end<s.start?'<small class="info" data-overnight>+1 day</small>':''}<button type="button" class="icon ghost" data-remove-schedule="${s.index}" aria-label="Remove time range">${icon('close')}</button></div>`).join(''):'<small style="padding:7px 0">'+(r.schedule.length?'Inactive':'All day')+'</small>'}${ranges.length?`<button type="button" class="ghost" style="align-self:start" data-add-range="${d}">${icon('plus')}Add time range</button>`:''}</div></div>`;}).join('')}`)}${section('windows','06','Entry windows inside market','Times are relative to the beginning of each market window.',entryWindows(r))}${section('conditions','07','Underlying asset conditions','Optional limits on movement since the start of a market.',`<div class="helper">Each condition uses the selected market’s underlying asset. All added conditions must match. Direction and magnitude are configured separately.</div>${r.conditions.map((c,i)=>`<div class="condition"><div class="section-head"><h3>Condition ${i+1}</h3><button type="button" class="icon ghost" data-remove-condition="${i}" aria-label="Remove condition ${i+1}">${icon('close')}</button></div><div class="condition-grid">${[['measure','Measurement',['Percentage','Price Amount']],['direction','Direction',['Positive','Negative','Either / Absolute']],['op','Comparison',['Greater Than','Less Than','Between']]].map(([key,label,vals])=>`<label class="field">${label}<select data-condition="${i}" data-key="${key}">${options(vals,c[key])}</select></label>`).join('')}<label class="field">${c.op==='Between'?'Minimum':'Value'} (${c.measure==='Percentage'?'%':'USD'})<input type="number" min="0" step="any" data-condition="${i}" data-key="min" value="${esc(c.min)}"></label>${c.op==='Between'?`<label class="field">Maximum (${c.measure==='Percentage'?'%':'USD'})<input type="number" min="0" step="any" data-condition="${i}" data-key="max" value="${esc(c.max)}"></label>`:''}</div></div>`).join('')}<button type="button" data-action="add-condition">${icon('plus')}Add condition</button>`)}<div class="form-footer"><small>Changes apply to this demo only.</small><div><button type="button" data-action="back-rules">Cancel</button><button type="submit" class="primary">${icon('check')}${editing?'Save changes':'Create rule'}</button></div></div></form><aside class="panel form-summary" id="rule-summary">${summary()}</aside></div>`;}
function summary(){const r=draft;return `${badge('DEMO','demo')}<h3>${esc(r.name)||'Your new rule'}</h3><small>Strategy summary</small><dl class="summary-list"><div><dt>Markets</dt><dd>${r.markets.length} selected</dd></div><div><dt>Entry</dt><dd class="mono">Ask = ${price(r.entry)}</dd></div><div><dt>Trade size</dt><dd>${esc(r.shares)} shares</dd></div><div><dt>Frequency</dt><dd>${r.frequency} / window</dd></div><div><dt>Take profit</dt><dd class="up">${r.tpOn?price(r.tp):'Disabled'}</dd></div><div><dt>Stop loss</dt><dd class="down">${r.slOn?price(r.sl)+(r.slDelayOn?' · השהיה '+esc(r.slDelaySeconds)+' שניות':''):'Disabled'}</dd></div><div><dt>Schedule</dt><dd>${r.schedule.length?r.schedule.length+' ranges':'24/7'}</dd></div><div><dt>Timezone</dt><dd>Asia/Jerusalem</dd></div><div><dt>Conditions</dt><dd>${r.conditions.length||'None'}</dd></div></dl><div class="helper" style="margin-top:17px;margin-bottom:0">${icon('wallet')} Each rule has its own wallet. Trading data stays separate from LIVE.</div>`;}
function maintenance(){return `<div class="page-head"><div><div class="eyebrow">WORKSPACE SETTINGS</div><h1>Settings & maintenance</h1><p class="subtitle">Manage your demo environment and research data.</p></div></div><div class="maintenance"><div data-notification-slot></div><section class="panel">${data.health?.fee_model?.method==='EMPIRICAL_FLAT_AVERAGE'?`<div class="settings-row"><div><h3>עמלות הדמו</h3><p>עמלות בדמו מחושבות לפי מודל ממוצע היסטורי. עמלה מוגדרת: $${esc(data.health.fee_model.per_action)} לפעולת קנייה או מכירה. ללא עמלה נוספת בהכרעה.</p></div></div>`:''}<div class="settings-row"><div><h3>Environment</h3><p>סשן DEMO עצמאי. אימות באמצעות שרת DEMO והגדרות נפרדות.</p></div>${badge('DEMO','demo')}</div><div class="settings-row"><div><h3>Timezone</h3><p>Schedules, trade times and date filters use the same timezone.</p></div><span class="mono">Asia/Jerusalem</span></div><div class="settings-row"><div><h3>System health</h3><p>View the status of feeds and core services.</p></div><button data-action="health"><i class="dot ${healthMode==='READY'?'up':'warn'}"></i>${healthMode}${icon('chevron')}</button></div></section><section class="panel danger-zone"><div class="danger-title">${icon('shield')}<h2>Danger zone</h2></div><div class="settings-row"><div><h3>Reset trading data</h3><p>Delete all demo trades, wallet history and statistics.<br>Your rules and their settings are preserved.</p></div><button class="danger" data-action="reset-trades">Reset trading data</button></div><div class="settings-row"><div><h3>Factory reset demo</h3><p>Delete all demo trades, wallets, statistics and rules.<br>Start again with an empty research workspace.</p></div><button class="danger" data-action="factory-reset">Factory reset demo</button></div></section></div>`;}
function login(){return `<main class="login-page"><div class="login-brand"><div class="logo">${icon('chart')}</div><b>Polymarket</b>${badge('DEMO','demo')}</div><form class="login-card" id="login-form">${badge('DEMO ENVIRONMENT','demo')}<h1>Welcome back.</h1><p class="subtitle">Your research workspace awaits.</p><label class="field">Username<input name="username" autocomplete="username" placeholder="שם משתמש DEMO" required></label><label class="field">Password<input name="password" type="password" autocomplete="current-password" placeholder="סיסמה" required></label><div role="alert" class="down">${esc(loginError)}</div><button type="submit" class="primary" ${authenticating?'disabled':''}>${authenticating?'מתחבר…':'Login to demo'} ${icon('chevron')}</button><button type="button" class="ghost" data-action="session-retry">בדיקת סשן מחדש</button><p class="login-note">סשן DEMO עצמאי. הסיסמה אינה נשמרת באפליקציה.</p></form><div class="login-footer">${icon('shield')} Simulated environment · No real funds</div></main>`;}
function openOverlay(html,modal=false){lastFocus=document.activeElement;$('#overlay').innerHTML=`<div class="overlay-backdrop ${modal?'modal-wrap':''}"><section class="${modal?'modal':'drawer'}" role="dialog" aria-modal="true" aria-labelledby="dialog-title" tabindex="-1">${localize(html)}</section></div>`;document.body.style.overflow='hidden';$('#overlay [role=dialog]').focus();}
function closeOverlay(){overlaySequence++;$('#overlay').innerHTML='';document.body.style.overflow='';modalAction=null;lastFocus?.isConnected&&lastFocus.focus();}
function detailList(items){return `<dl class="detail-list">${items.map(([label,value])=>`<div><dt>${label}</dt><dd>${value}</dd></div>`).join('')}</dl>`;}

function drawerHead(title){return `<div class="drawer-head"><div><small>DEMO</small><h2 id="dialog-title">${esc(title)}</h2></div><button class="icon ghost" data-action="close" aria-label="Close details">${icon('close')}</button></div>`;}
async function tradeDetails(id){
  openOverlay(drawerHead('טוען פרטי עסקה…')+'<div class="loading" role="status"></div>');const sequence=++overlaySequence;
  try{
    const row=await api.trade(id);if(sequence!==overlaySequence||!data.user)return;
    const tr=mapTrade(row,data.allRules),u=row.entry_provenance?.underlying;
    const movement=v=>v?formatDecimal(v.percent,4,true)+'% · '+money(v.absolute,true):'—';
    openOverlay(`${drawerHead(tr.serialNumber==null?'פרטי עסקה':'עסקה #'+tr.serialNumber)}<div style="display:flex;gap:8px">${badge(tr.asset+' '+tr.tf)}${badge(tr.side,tr.side==='UP'?'up':'down')}${badge(tr.status,tr.status==='OPEN'?'info':'')}</div><div class="pnl-large ${tone(tr.pnl)}">${money(tr.pnl,true)}</div><small>${tr.status==='OPEN'?'Net P&L is available once this trade closes.':'Realized net P&L · After fees'}</small><div class="drawer-section"><h3>Execution</h3>${detailList([['מזהה טכני',esc(tr.id)],['Rule',esc(tr.ruleName)],['Entry time',date(tr.entered)+' · '+time(tr.entered)],['Entry price',price(tr.entry)],['מניות ברוטו',esc(row.gross_shares)],['מניות נטו',esc(row.net_shares)],['Exit time',tr.exited?date(tr.exited)+' · '+time(tr.exited):'—'],['Exit price',price(tr.exit)],['Exit reason',esc(exitLabel(tr.reason))],['עמלת קנייה',formatFee(row.buy_fee)],['עמלת קנייה במניות',esc(row.buy_fee_shares??'—')],['עמלת מכירה',formatFee(row.sell_fee)],['Total fees',formatFee(row.total_fees)],['חיוב בכניסה',money(row.cash_debit)],['תקבול ביציאה',money(row.net_proceeds)]])}</div><div class="drawer-section"><h3>Underlying asset · ${esc(tr.asset)}</h3>${detailList([['Price at market open',money(tr.underlyingOpen)],['Price at entry',money(tr.underlyingEntry)],['Price at exit',money(tr.underlyingExit)],['Movement at entry',movement(tr.movementEntry)],['Movement at exit',movement(tr.movementExit)],['תנועה במהלך העסקה',movement(row.underlying_movements?.during_trade)],['מקור מחקר',esc(u?.current?.source??'—')],['סוג מקור',esc(u?.current?.reference_type??'—')],['מקור הכרעה',esc(u?.settlement_reference??'—')]])}<small>${u?.is_research_proxy?'מחיר מחקר חלופי; אינו מחיר ההכרעה הרשמי.':''}</small></div><div class="helper" style="margin-top:25px">All timestamps use Asia/Jerusalem.</div>`);
  }catch(error){if(sequence===overlaySequence&&data.user)openOverlay(drawerHead('פרטי עסקה')+`<p role="alert">${esc(errorMessage(error))}</p><button data-trade="${esc(id)}">ניסיון נוסף</button>`);}
}
function healthContent(){
  const h=data.health,state=data.errors.health?'UNKNOWN':healthState(h);
  return `${badge(state,state==='READY'?'up':'demo')}<p class="subtitle">${data.errors.health?'נתוני מצב קודמים אינם עדכניים.':h?.entries_allowed?'כניסות חדשות מותרות רק בשווקים ובכללים שהתלויות שלהם תקינות.':'כניסות חדשות חסומות או שמצב המערכת אינו ידוע.'}</p>${resourcesHTML(h?.resources,Date.now(),!!data.errors.health)}${pipelineHTML(h?.pipeline,!!data.errors.health)}<h3 class="health-components-heading">רכיבי המערכת</h3>${(h?.components??[]).map(c=>`<div class="health-row"><div><b>${esc(c.component)}</b><small>${esc(c.reason??'—')}</small></div>${badge(c.state,c.state==='READY'?'up':'down')}</div>`).join('')||'<p>אין נתוני מצב זמינים.</p>'}<small>עודכן ${time(data.healthFetchedAt)}</small><div class="helper">${(h?.blocker_codes??[]).map(code=>esc(code)).join('<br>')}</div>`;
}
function healthDetails(){
  openOverlay(`${drawerHead('System health')}<div id="health-details-content">${healthContent()}</div>`);
  $('#overlay .drawer').classList.add('health-drawer');
}

function confirmAction(title,body,action,label='Confirm',typed=false){modalAction=action;openOverlay(`<div class="modal-symbol">${icon('shield')}</div><h2 id="dialog-title">${title}</h2><p>${body}</p>${typed?'<label for="confirm-text">Type RESET DEMO to confirm</label><input id="confirm-text" autocomplete="off" placeholder="RESET DEMO">':''}<div id="dialog-error" role="alert" class="down"></div><div class="modal-actions"><button data-action="close">Cancel</button><button class="danger solid" data-action="confirm" ${typed?'disabled':''}>${label}</button></div>`,true);modalAction=action;}
function rerenderForm(){const scroll=window.scrollY;render();window.scrollTo(0,scroll);dirty=true;}

async function refresh({clear=false,quiet=false}={}){
  if(!data.user)return;
  const current=++revision;cohortController?.abort();cohortController=new AbortController();const signal=cohortController.signal;
  loading=true;
  if(clear){data.trades=[];data.total=0;data.kpi=null;data.tradesLoaded=false;}
  if(!quiet&&!$('#rule-form'))render();
  let query;
  try{query=cohortQuery(f);}catch(error){data.errors.trades=error;loading=false;render();return;}
  const fullJobs={rules:()=>api.rules(),markets:()=>api.markets(),health:()=>api.health(),trades:()=>api.trades({...query,limit:String(pageSize),offset:String((page-1)*pageSize)},signal),kpi:()=>api.kpi(query,signal)};
  const jobs=route==='research'?{health:fullJobs.health}:quiet&&route!=='trades'?{markets:fullJobs.markets,health:fullJobs.health}:fullJobs;
  const results=await Promise.allSettled(Object.values(jobs).map(fn=>fn()));
  if(current!==revision||!data.user)return;
  for(const [i,key] of Object.keys(jobs).entries()){
    const result=results[i];
    if(result.status==='rejected'){data.errors[key]=result.reason;if(key==='kpi')data.kpi=null;continue;}
    try {
    delete data.errors[key];const value=result.value;
    if(key==='rules'){data.allRules=value.items.map(mapRule);data.rules=data.allRules.filter(r=>!r.archived);data.rulesLoaded=true;}
    else if(key==='trades'){data.trades=value.items.map(row=>mapTrade(row,data.allRules));data.total=value.total;data.tradesLoaded=true;}
    else {data[key]=value;if(key==='health')data.healthFetchedAt=new Date().toISOString();}
    } catch(error) { data.errors[key]=error;if(key==='kpi')data.kpi=null; }
  }
  healthMode=data.errors.health?'UNKNOWN':healthState(data.health);loading=false;data.loaded=true;
  const healthContentTarget=$('#health-details-content');
  if(healthContentTarget)healthContentTarget.innerHTML=localize(healthContent());
  if(page>Math.max(1,Math.ceil(data.total/pageSize))&&!data.errors.trades){page=Math.max(1,Math.ceil(data.total/pageSize));await refresh({clear:true});return;}
  const active=document.activeElement;
  // A navigation/health refresh must not detach a mounted rule input while
  // its input event is updating the draft. Keep the editor and its focus intact.
  if(!$('#rule-form')&&(!quiet||(!route.startsWith('rule/')&&!active?.matches('input,select,textarea'))))render();
  else {const status=$('.health-btn');if(status){status.className='health-btn '+(healthMode==='READY'?'up':'warn');status.innerHTML='<i class="dot"></i>'+esc(t(healthMode))+icon('down');}}
}
async function mutate(action,success='הפעולה הושלמה.'){
  if(busy)return;busy=true;
  document.querySelectorAll('button[data-toggle-rule],button[data-duplicate],button[data-delete],button[data-action=confirm],#rule-form button[type=submit]').forEach(el=>el.disabled=true);
  try{await action();if(!data.user)return;closeOverlay();await refresh();toast(success);}
  catch(error){if(data.user){const target=$('#form-errors')??$('#dialog-error');if(target)target.textContent=errorMessage(error);else toast(errorMessage(error));}}
  finally{busy=false;document.querySelectorAll('button[data-toggle-rule],button[data-duplicate],button[data-delete],button[data-action=confirm],#rule-form button[type=submit]').forEach(el=>el.disabled=false);}
}

document.addEventListener('click',async e=>{
  const el=e.target.closest('button,a[data-nav],a[data-section]');if(!el||el.disabled)return;
  if(el.dataset.nav){e.preventDefault();nav(el.dataset.nav);return;}
  if(el.dataset.section){e.preventDefault();document.getElementById(el.dataset.section)?.scrollIntoView({behavior:'smooth'});return;}
  if(el.dataset.frame){tab=el.dataset.frame;render();return;}
  if(el.dataset.page){page=Number(el.dataset.page);await refresh({clear:true});return;}
  if(el.dataset.trade){await tradeDetails(el.dataset.trade);return;}
  if(el.dataset.edit){draft=null;nav('rule/edit/'+el.dataset.edit);return;}
  if(el.dataset.toggleRule){const rule=data.rules.find(r=>r.id===el.dataset.toggleRule);await mutate(()=>api.ruleAction(rule.id,rule.enabled?'disable':'enable'));return;}
  if(el.dataset.duplicate){await mutate(()=>api.ruleAction(el.dataset.duplicate,'duplicate'),'Rule duplicated with a new wallet. It starts disabled.');return;}
  if(el.dataset.delete){const r=data.rules.find(r=>r.id===el.dataset.delete);confirmAction('ארכוב '+esc(r.name)+'?','הכלל יושבת ויועבר לארכיון. ההיסטוריה והטיפול בפוזיציות קיימות נשמרים.',()=>api.ruleAction(r.id,'archive'),'ארכוב כלל');return;}
  if(el.dataset.draftToggle){draft[el.dataset.draftToggle]=!draft[el.dataset.draftToggle];rerenderForm();return;}
  if(el.dataset.addRange){draft.schedule.push({day:Number(el.dataset.addRange),start:'18:00',end:'23:00'});rerenderForm();return;}
  if(el.dataset.removeSchedule!==undefined){draft.schedule.splice(Number(el.dataset.removeSchedule),1);rerenderForm();return;}
  if(el.dataset.addWindow){draft.windows.push({start:0,end:Math.min(...draft.markets.map(m=>durations[m.split(' ')[1]]),300)});rerenderForm();return;}
  if(el.dataset.removeWindow!==undefined){draft.windows.splice(Number(el.dataset.removeWindow),1);rerenderForm();return;}
  if(el.dataset.removeCondition!==undefined){draft.conditions.splice(Number(el.dataset.removeCondition),1);rerenderForm();return;}
  const action=el.dataset.action;if(!action)return;
  if(action==='export-research'){
    const research=document.querySelector('demo-market-research');
    if(!research?.instance||research.end-research.start>86400)return;
    const filters={instance:research.instance,start:research.start,end:research.end};
    openOverlay(drawerHead('ייצוא נתוני מחקר ל־Excel במייל').replace('aria-label="Close details"','aria-label="סגירת חלון הייצוא"')+'<demo-trade-export></demo-trade-export>',true);
    $('#overlay .modal').classList.add('trade-export-modal');
    document.querySelector('demo-trade-export').configure(filters,0,'research');return;
  }
  if(action==='export-trades'){
    const filters=cohortQuery(f),count=data.total;
    openOverlay(drawerHead('ייצוא עסקאות ל־Excel במייל').replace('aria-label="Close details"','aria-label="סגירת חלון הייצוא"')+'<demo-trade-export></demo-trade-export>',true);
    $('#overlay .modal').classList.add('trade-export-modal');
    document.querySelector('demo-trade-export').configure(filters,count);return;
  }
  if(action==='refresh'){await refresh();return;}
  if(action==='session-retry'){await bootstrap();return;}
  if(action==='create'){draft=null;nav('rule/new');}
  if(action==='back-rules')nav('rules');
  if(action==='logout'){
    const go=async()=>{await api.logout();closeOverlay();revision++;data=emptyData();draft=null;dirty=false;healthMode='UNKNOWN';location.hash='login';render();};
    if(dirty)confirmAction('Leave without saving?','Your rule has unsaved changes.',go,'Logout');else await mutate(go,'יצאת מסביבת DEMO.');
  }
  if(action==='health')healthDetails();
  if(action==='close')closeOverlay();
  if(action==='confirm'){
    if($('#confirm-text')&&$('#confirm-text').value!=='RESET DEMO')return;
    const fn=modalAction;if(fn)await mutate(fn);
  }
  if(action==='advanced'){advanced=!advanced;render();}
  if(action==='clear'){f={};page=1;await refresh({clear:true});}

if(action==='columns')openOverlay(`<h2 id="dialog-title">Table columns</h2><p>Essential trade columns stay visible. Additional underlying data is available in each trade’s details.</p><label><input type="checkbox" data-column="exitTime" ${optional.exitTime?'checked':''}>Exit time</label><label><input type="checkbox" data-column="exitReason" ${optional.exitReason?'checked':''}>Exit reason</label><div class="modal-actions"><button class="primary" data-action="close">Done</button></div>`,true);
if(action==='dates')openOverlay(`<h2 id="dialog-title">Filter by entry date</h2><p>Dates are inclusive, in Asia/Jerusalem.</p><label class="field">From<input id="date-from" type="date" value="${f.from||''}"></label><label class="field">To<input id="date-to" type="date" value="${f.to||''}"></label><div id="date-error" class="down" role="alert"></div><div class="modal-actions"><button data-action="close">Cancel</button><button class="primary" data-action="apply-dates">Apply dates</button></div>`,true);

  if(action==='entry-time'){
    const limit=entryTimeLimit(f);
    openOverlay(`<h2 id="dialog-title">סינון לפי זמן הכניסה בשוק</h2><p>הזמן שעבר מתחילת כל שוק עד הכניסה לעסקה, בדקות ושניות. ההתחלה כלולה והסיום אינו כלול.</p><p>${f.tf?`משך השוק שנבחר: <bdi>${mmss(limit)}</bdi>.`:'משך כל שוק: 5, 15 או 60 דקות. הסינון מחושב בנפרד מתחילת כל שוק.'}</p><label class="field" for="entry-time-from">מזמן<input id="entry-time-from" type="text" dir="ltr" inputmode="numeric" placeholder="00:00" value="${mmss(Number(f.entryStart||0))}" aria-describedby="entry-time-hint"></label><label class="field" for="entry-time-to">עד זמן<input id="entry-time-to" type="text" dir="ltr" inputmode="numeric" placeholder="${f.tf?mmss(limit):'סוף כל שוק'}" value="${f.entryEnd?mmss(Number(f.entryEnd)):''}" aria-describedby="entry-time-hint"></label><small id="entry-time-hint">פורמט דקות:שניות, למשל 02:30. השארת הסיום ריק כוללת עד סוף כל שוק.</small><div id="entry-time-error" class="down" role="alert"></div><div class="modal-actions"><button data-action="close">ביטול</button><button class="ghost" data-action="clear-entry-time">כל משך השוק</button><button class="primary" data-action="apply-entry-time">החל סינון</button></div>`,true);
  }
  if(action==='apply-entry-time'){
    const from=$('#entry-time-from').value.trim(),to=$('#entry-time-to').value.trim(),start=from?parseTime(from):0,end=to?parseTime(to):null,limit=entryTimeLimit(f);
    if(!Number.isSafeInteger(start)||start<0||start>=limit||(end!==null&&(!Number.isSafeInteger(end)||end>limit||end<=start))){$('#entry-time-error').textContent=`יש להזין טווח תקין בין 00:00 ל־${mmss(limit)}, עם סיום מאוחר מההתחלה.`;return;}
    f.entryStart=String(start);f.entryEnd=end===null?'':String(end);page=1;closeOverlay();await refresh({clear:true});
  }
  if(action==='clear-entry-time'){delete f.entryStart;delete f.entryEnd;page=1;closeOverlay();await refresh({clear:true});}
  if(action==='apply-dates'){const from=$('#date-from').value,to=$('#date-to').value;if(from&&to&&from>to){$('#date-error').textContent=t('End date must be on or after the start date.');return;}f.from=from;f.to=to;page=1;closeOverlay();await refresh({clear:true});}
  if(action==='all-markets'){draft.markets=assets.flatMap(a=>frames.map(tf=>a+' '+tf));rerenderForm();}
  if(action==='no-markets'){draft.markets=[];rerenderForm();}
  if(action==='add-condition'){draft.conditions.push({op:'Greater Than',measure:'Percentage',direction:'Positive',min:'0.2',max:'0.4'});rerenderForm();}
  if(action==='reset-trades')confirmAction('Reset trading data?','All demo trades, wallet history and statistics will be deleted. Your rules will be preserved. This cannot be undone.',async()=>{await api.reset('RESET_TRADING_DATA');f={};page=1;},'Reset trading data');
  if(action==='factory-reset')confirmAction('Factory reset demo?','כל עסקאות DEMO, הארנקים, הסטטיסטיקה והכללים יימחקו. פעולה זו משפיעה על סביבת DEMO המשותפת ואינה ניתנת לביטול.',async()=>{await api.reset('FACTORY_RESET_DEMO');f={};page=1;},'Reset everything',true);
});
document.addEventListener('input',e=>{
  const el=e.target;
  if(el.id==='confirm-text'){$('[data-action=confirm]').disabled=el.value!=='RESET DEMO'||busy;return;}
  if(el.dataset.draft){draft[el.dataset.draft]=['frequency','slDelaySeconds'].includes(el.dataset.draft)?(el.value===''?NaN:Number(el.value)):el.value;dirty=true;$('#rule-summary').innerHTML=localize(summary());}
});
document.addEventListener('change',async e=>{
  const el=e.target;
  if(el.hasAttribute('data-page-size')){
    const value=Number(el.value);pageSize=tradePageSizes.includes(value)?value:10;page=1;
    try{localStorage.setItem('demo-trade-page-size',String(pageSize));}catch{}
    await refresh({clear:true});return;
  }
  if(el.dataset.filter){f[el.dataset.filter]=el.value;if(el.dataset.filter==='market'&&el.value){[f.asset,f.tf]=el.value.split(' ');}if(['asset','tf'].includes(el.dataset.filter))f.market='';const limit=entryTimeLimit(f);if(Number(f.entryStart)>=limit)f.entryStart='0';if(Number(f.entryEnd)>limit)f.entryEnd='';page=1;await refresh({clear:true});return;}
  if(el.dataset.column){optional[el.dataset.column]=el.checked;render();return;}
  if(el.dataset.market){draft.markets=el.checked?[...draft.markets,el.dataset.market]:draft.markets.filter(m=>m!==el.dataset.market);rerenderForm();return;}
  if(el.dataset.day!==undefined){const day=Number(el.dataset.day);draft.schedule=el.checked?[...draft.schedule,{day,start:'08:00',end:'18:00'}]:draft.schedule.filter(s=>s.day!==day);rerenderForm();return;}
  if(el.dataset.schedule!==undefined){const range=draft.schedule[Number(el.dataset.schedule)];range[el.dataset.key]=el.value;dirty=true;const row=el.closest('.time-range');row.querySelector('[data-overnight]')?.remove();if(range.end<range.start){const hint=document.createElement('small');hint.className='info';hint.dataset.overnight='';hint.textContent=t('+1 day');row.insertBefore(hint,row.querySelector('button'));}return;}
  if(el.dataset.window){draft.windows[Number(el.dataset.index)][el.dataset.key]=parseTime(el.value);dirty=true;return;}
  if(el.dataset.condition!==undefined){draft.conditions[Number(el.dataset.condition)][el.dataset.key]=el.value;dirty=true;if(!['min','max'].includes(el.dataset.key))rerenderForm();}
});
document.addEventListener('submit',async e=>{
  e.preventDefault();
  if(e.target.id==='login-form'){
    if(authenticating)return;const form=e.target;const username=form.elements.username.value.trim();let password=form.elements.password.value;if(!username||!password)return;
    authenticating=true;loginError='';form.querySelector('button[type=submit]').disabled=true;
    try{const result=await api.login(username,password);form.reset();data=emptyData();data.user=result.user;loginError='';location.hash='trades';render();await refresh();}
    catch(error){loginError=errorMessage(error);render();}
    finally{password='';authenticating=false;if(!data.user)render();}return;
  }
  if(e.target.id==='rule-form'){
    const errors=validateRule(draft);if(errors.length){$('#form-errors').innerHTML='<b>יש לבדוק את ההגדרות הבאות</b><ul>'+errors.map(x=>'<li>'+esc(x)+'</li>').join('')+'</ul>';$('#form-errors').scrollIntoView({behavior:'smooth'});return;}
    await mutate(async()=>{const payload=rulePayload(draft);if(editing)await api.updateRule(draft.id,payload,draft.versionId);else await api.createRule(payload);dirty=false;draft=null;location.hash='rules';},editing?'Rule changes saved.':'Rule created.');
  }
});

document.addEventListener('keydown',e=>{if(!$('#overlay').firstChild)return;if(e.key==='Escape'){closeOverlay();return;}if(e.key==='Tab'){const items=[...$('#overlay').querySelectorAll('button:not(:disabled),input:not(:disabled),select,a[href]')];if(!items.length)return;const first=items[0],last=items.at(-1);if(e.shiftKey&&(document.activeElement===first||document.activeElement.matches('[role=dialog]'))){e.preventDefault();last.focus();}else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first.focus();}}});
$('#overlay').addEventListener('click',e=>{if(e.target.classList.contains('overlay-backdrop')&&!busy)closeOverlay();});
window.addEventListener('hashchange',()=>{closeOverlay();if(!location.hash.startsWith('#rule/')){draft=null;dirty=false;}render();window.scrollTo(0,0);if(data.user&&route!=='login')refresh();});
window.addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue='';}});

window.addEventListener('offline',()=>{data.errors.markets=new Error('OFFLINE');render();});
window.addEventListener('online',()=>{if(data.user)refresh();});
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&data.user)refresh({quiet:true});});
setInterval(()=>{if(!document.hidden&&data.user&&!loading&&!busy)refresh({quiet:true});},10000);
setInterval(()=>{if(document.hidden)return;const resourcePanel=$('#health-details-content .resource-panel');if(resourcePanel){const holder=document.createElement('div');holder.innerHTML=resourcesHTML(data.health?.resources,Date.now(),!!data.errors.health);resourcePanel.replaceWith(holder.firstElementChild);}if(route!=='trades')return;document.querySelectorAll('[data-ends]').forEach(el=>{el.textContent=el.dataset.ends?mmss(Math.max(0,Math.ceil((Date.parse(el.dataset.ends)-Date.now())/1000)))+' לסיום':'—';});
  // Repaint market freshness when the backend snapshot ages, without refreshing or changing inputs.
  if(data.user&&data.markets){const markets=$('.markets');if(markets){const holder=document.createElement('div');holder.innerHTML=marketStrip();markets.replaceWith(holder.querySelector('.markets'));}}
},1000);
async function bootstrap(){
  initializing=true;render();
  try{const result=await api.current();data.user=result.user;loginError='';if(location.hash==='#login')location.hash='trades';}
  catch(error){if(error.status!==401)loginError=errorMessage(error);}
  finally{initializing=false;render();}
  if(data.user)await refresh();
}
bootstrap();
