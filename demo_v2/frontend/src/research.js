/** Read-only research page; all requests reuse the existing DEMO session. */
export const escapeHTML=value=>String(value??'—').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const esc=escapeHTML;
const pct=value=>value==null?'לא ידוע':Number(value).toFixed(1)+'%';
const stamp=(value,local=false)=>value==null?'—':new Date(typeof value==='number'?value*1000:value).toLocaleString('he-IL',{timeZone:local?Intl.DateTimeFormat().resolvedOptions().timeZone:'UTC',hour12:false});
const number=value=>value==null?'—':Number(value).toLocaleString('he-IL');
const bytes=value=>value==null?'—':(value/1000000).toFixed(2)+' MB';
const quality=value=>({READY:'מוכן',STALE:'לא עדכני',EMPTY:'ספר ריק',AWAITING_SNAPSHOT:'ממתין לצילום',NOT_LISTENING:'ללא האזנה'})[value]??value;

/** Paths connect only consecutive READY raw seconds. Aggregates are dots, never
 * a fabricated continuous price path. Nulls, stale data and gaps break the path. */
export function pricePaths(items,side,key,start,end,width=900,height=230){
  let path='',previous=null;
  for(const row of items){
    const value=row[side]?.[key];
    if(row[side]?.state!=='READY'||value==null){previous=null;continue;}
    const x=40+(row.second-start)/Math.max(1,end-start)*(width-65),y=15+(1-Number(value))*(height-40);
    path+=(previous!==null&&row.second===previous+1?'L':'M')+x.toFixed(2)+','+y.toFixed(2)+' ';
    previous=row.gap_within_bucket?null:row.second;
  }
  return path;
}

export function registerResearch(api,base){
  class ResearchPage extends HTMLElement{
    constructor(){super();this.asset='BTC';this.frame='5m';this.side='up';this.local=false;this.volume=false;this.catalog=[];this.instance='';this.cursor=null;this.cursors=[null];this.page=0;this.nextMarket=null;this.rows=[];this.chart=[];this.status=null;this.stats=null;this.busy=false;this.message='';this.statusBusy=false;this.start=Math.floor(Date.now()/1000)-86400;this.end=Math.floor(Date.now()/1000);this.sequence=0;}
    connectedCallback(){this.addEventListener('change',this.onChange);this.addEventListener('click',this.onClick);this.load();this.timer=setInterval(()=>{if(!document.hidden&&!this.busy)this.loadStatus();},15000);this.addEventListener('pointerover',e=>this.showPoint(e));this.addEventListener('focusin',e=>this.showPoint(e));}
    disconnectedCallback(){clearInterval(this.timer);this.sequence++;}
    showPoint(event){const title=event.target.closest('circle')?.querySelector('title');const slot=this.querySelector('[data-point-detail]');if(title&&slot)slot.textContent=title.textContent;}
    query(extra={}){return new URLSearchParams({start:String(this.start),end:String(this.end),...extra}).toString();}
    async get(path,extra={}){return api.request('/research/'+path+'?'+this.query(extra));}
    async loadStatus(){if(this.statusBusy)return;this.statusBusy=true;try{this.status=await api.request('/research/status');if(this.isConnected)this.paintStatus();}catch{if(this.isConnected){this.status=null;this.paintStatus();}}finally{this.statusBusy=false;}}
    async load(keep=false){
      const sequence=++this.sequence;this.busy=true;this.message='';this.draw();
      try{
        if(!keep){
          await this.loadStatus();
          const result=await this.get('markets',{asset:this.asset,timeframe:this.frame,...(this.nextMarket?{cursor:this.nextMarket}:{})});
          if(sequence!==this.sequence||!this.isConnected)return;
          this.catalog=result.items;this.marketCursor=result.next_cursor;
          if(!this.catalog.some(m=>m.instance_id===this.instance))this.instance=this.catalog[0]?.instance_id??'';
          this.page=0;this.cursors=[null];this.cursor=null;
        }
        if(this.instance){
          // Sequential requests respect the server's single-reader budget.
          const page=await this.get('snapshots',{instance:this.instance,limit:'100',...(this.cursor!=null?{cursor:String(this.cursor)}:{})});
          if(sequence!==this.sequence||!this.isConnected)return;
          this.rows=page.items;this.next=page.next_cursor;
          if(!keep){
            const selected=this.catalog.find(m=>m.instance_id===this.instance);
            const chart=await this.get('chart',{instance:this.instance,points:'400',start:String(Math.max(this.start,selected?.first_second??this.start)),end:String(Math.min(this.end,selected?.last_second??this.end))});
            if(sequence!==this.sequence||!this.isConnected)return;
            this.chart=chart.items;this.bucket=chart.bucket_seconds;
            this.stats=await this.get('quality',{instance:this.instance});
          }
        }else{this.rows=[];this.chart=[];this.stats=null;}
      }catch(error){this.rows=[];this.chart=[];this.stats=null;this.message=error?.status===503?'המחקר אינו זמין כרגע או מוגבל כדי לשמור על ביצועי DEMO.':'לא ניתן להשלים את השליפה. יש לרענן או לצמצם את הטווח.';}
      finally{if(sequence===this.sequence&&this.isConnected){this.busy=false;this.draw();}}
    }
    onChange=event=>{
      const target=event.target,key=target.dataset.research;
      if(!key)return;
      if(key==='side'){this.side=target.value;this.draw();return;}
      if(key==='local'){this.local=target.checked;this.draw();return;}
      if(key==='volume'){this.volume=target.checked;this.draw();return;}
      if(key==='asset')this.asset=target.value;
      if(key==='frame')this.frame=target.value;
      if(key==='instance')this.instance=target.value;
      if(key==='start'||key==='end'){
        const parsed=Date.parse(target.value+'Z')/1000;
        if(!Number.isFinite(parsed))return;
        this[key]=Math.floor(parsed);
      }
      this.nextMarket=null;
      if(this.end<this.start||this.end-this.start>31*86400){this.message='יש לבחור טווח תקין של עד 31 ימים (התאריכים ב־UTC).';this.draw();return;}
      this.load();
    };
    onClick=event=>{
      const button=event.target.closest('button');if(!button||button.disabled)return;
      if(button.dataset.quick){this.end=Math.floor(Date.now()/1000);this.start=this.end-Number(button.dataset.quick);this.nextMarket=null;this.load();}
      if(button.dataset.researchAction==='refresh'){this.nextMarket=null;this.load();}
      if(button.dataset.researchAction==='more-markets'){this.nextMarket=this.marketCursor;this.instance='';this.load();}
      if(button.dataset.researchAction==='first-markets'){this.nextMarket=null;this.instance='';this.load();}
      if(button.dataset.researchAction==='next'){this.cursors[++this.page]=this.next;this.cursor=this.next;this.load(true);}
      if(button.dataset.researchAction==='previous'){this.cursor=this.cursors[--this.page];this.load(true);}
    };
    statusHTML(){
      const s=this.status,live=s?.live,d=s?.durable;
      const state=s?.state==='ACTIVE'?'פועל':s?.state==='OFF'?'כבוי':s?.state==='STOPPED'?'נעצר / תקלה':s?.state==='STARTING'?'מתחיל':'לא זמין';
      const last=d?.available?d.last_saved_second:live?.last_saved_at;
      return `<div class="research-status"><article><small>מצב המקליט</small><strong class="${s?.state==='ACTIVE'?'up':'muted'}">${state}</strong><small>${esc(live?.reason??'אין נתון מהשרת')}</small></article><article><small>סוגי שוק פעילים</small><strong><bdi>${esc(live?.active_families??'—')} / 6</bdi></strong><small>BTC / ETH · ‏5m / 15m / 1h</small></article><article><small>צילומים שנשמרו</small><strong>${number(d?.saved_samples)}</strong><small>צילום אחרון: ${esc(stamp(last,this.local))}</small></article><article><small>אחסון מחקר</small><strong><bdi>${bytes(d?.storage_bytes)}</bdi></strong><small>${pct(d?.available?s?.budget_percent:null)} מהתקציב</small></article></div><p class="research-note-line">התחלה: ${esc(stamp(live?.started_at??d?.last_run?.started_at,this.local))} · סיבת עצירה אחרונה: ${esc(d?.last_run?.reason??live?.reason)} · דגימות שאבדו בריצה הנוכחית: ${number(live?.metrics?.missed_samples)} ${d?.read_error?'· נתוני האחסון אינם זמינים כרגע':''}</p>`;
    }
    paintStatus(){const slot=this.querySelector('[data-research-status]');if(slot)slot.innerHTML=this.statusHTML();const qualitySlot=this.querySelector('[data-research-quality]');if(qualitySlot)qualitySlot.innerHTML=this.qualityHTML();}
    qualityHTML(){return `<div class="section-head"><h2>איכות הקלטה לפי סוג שוק</h2><small>הכיסוי מתייחס לריצה האחרונה שנשמרה</small></div><div class="research-scroll"><table><thead><tr><th>סוג שוק</th><th>כיסוי</th><th>READY</th><th>STALE</th><th>חסרות</th><th>שוק לא זמין (ש׳)</th><th>ללא עדות (ש׳)</th><th>ניתוק (ש׳)</th><th>Rollover</th></tr></thead><tbody>${(this.status?.durable?.families??[]).map(f=>`<tr><td dir="ltr">${esc(f.family)}</td><td>${pct(f.coverage_percent)}</td><td>${pct(f.ready_percent)}</td><td>${pct(f.stale_percent)}</td><td>${number(f.missing_seconds)}</td><td>${number(f.audit?.unavailable_seconds)}</td><td>${number(f.audit?.unknown_seconds)}</td><td>${number(f.audit?.disconnected_seconds)}</td><td>${number(f.audit?.rollovers)}</td></tr>`).join('')||'<tr><td colspan="9">אין עדיין מדדי הקלטה שמורים.</td></tr>'}</tbody></table></div><p class="research-note-line">כיסוי = צילומים שנשמרו / שניות שבהן נצפה שוק שהיה אמור להישמר. כאשר יש שניות ללא עדות או נתונים ישנים ללא מדידה, הכיסוי מוצג כלא ידוע. ניתוקים נמדדים בדגימת שנייה; ניתוק קצר בין דגימות אינו נכלל.</p>`;}
    graph(){
      if(!this.chart.length)return '<div class="research-empty">אין צילומים בטווח שנבחר.</div>';
      const market=this.catalog.find(m=>m.instance_id===this.instance);
      const start=Math.max(this.start,market?.first_second??this.start),end=Math.min(this.end,market?.last_second??this.end),side=this.side;
      const width=Math.max(340,Math.min(900,this.clientWidth-40)),right=width-25;
      const x=r=>40+(r.second-start)/Math.max(1,end-start)*(width-65);
      const y=v=>15+(1-Number(v))*190;
      let previous=null;
      const gaps=this.chart.map(r=>{const gap=r.gap_within_bucket||(previous!=null&&r.bucket_first>previous+1);const left=previous??r.bucket_first;previous=r.bucket_last;return gap?`<rect x="${x({second:left})}" y="15" width="${Math.max(2,x(r)-x({second:left}))}" height="190" class="research-gap"/>`:'';}).join('');
      return `<div class="research-legend"><span class="research-bid">● Best Bid</span><span class="research-ask">● Best Ask</span><span>▧ פער / חוסר רציפות</span></div><svg class="research-chart" viewBox="0 0 ${width} 240" role="img" aria-label="מחירי Best Bid ו־Best Ask"><line x1="40" y1="205" x2="${right}" y2="205" stroke="currentColor" opacity=".2"/>${[0,.25,.5,.75,1].map(n=>`<text x="30" y="${y(n)+4}" text-anchor="end">${n}</text>`).join('')}${gaps}<path class="research-bid-line" d="${pricePaths(this.bucket===1?this.chart:[],side,'bid',start,end,width)}"/><path class="research-ask-line" d="${pricePaths(this.bucket===1?this.chart:[],side,'ask',start,end,width)}"/>${this.chart.flatMap(r=>['bid','ask'].filter(k=>r[side]?.[k]!=null).map(k=>`<circle tabindex="0" class="research-point research-${k}-point" cx="${x(r)}" cy="${y(r[side][k])}" r="${this.bucket>1?2.7:2}"><title>${esc(stamp(r.captured_at,this.local))} ${this.local?'מקומי':'UTC'}\nUTC ${esc(r.captured_at)}\n${k}: ${esc(r[side][k])}\nכמות: ${esc(r[side][k+'_quantity'])}\nאיכות: ${esc(quality(r[side].state))}\n${r.observed_seconds} צילומים בטווח ${r.bucket_first}–${r.bucket_last}\nטווח מחירים שנצפה: ${esc(r[side+'_range']?.join(' – '))}</title></circle>`)).join('')}<text x="40" y="235">${esc(stamp(start,this.local))}</text><text x="${right}" y="235" text-anchor="end">${esc(stamp(end,this.local))}</text></svg><p data-point-detail class="research-tooltip" aria-live="polite">בחרו נקודה בגרף להצגת זמן, מחיר וכמות.</p><p class="research-note-line">${this.bucket>1?`תצוגה מצומצמת: צילום אמיתי ראשון בכל ${this.bucket} שניות, ללא חיבור בין נקודות. טווח המחירים בכל מקטע זמין בנתוני הגרף.`:'רזולוציה: שנייה. קווים מחברים רק צילומי READY עוקבים.'} נתוני המקור נשארים ברזולוציית שנייה.</p>${this.volume?this.volumeGraph():''}`;
    }
    volumeGraph(){const width=Math.max(340,Math.min(900,this.clientWidth-40));const selected=this.catalog.find(m=>m.instance_id===this.instance),start=Math.max(this.start,selected?.first_second??this.start),end=Math.min(this.end,selected?.last_second??this.end);const max=Math.max(1,...this.chart.flatMap(r=>['bid_quantity','ask_quantity'].map(k=>Number(r[this.side]?.[k])||0)));return `<h3>כמויות ברמות המחיר הטובות ביותר</h3><svg class="research-chart research-volume" viewBox="0 0 ${width} 140" role="img" aria-label="כמויות Bid ו־Ask">${this.chart.flatMap(r=>['bid','ask'].map((key,i)=>{const raw=r[this.side]?.[key+'_quantity'],v=Number(raw);return raw!=null&&Number.isFinite(v)?`<line class="research-${key}-line" x1="${40+(r.second-start)/Math.max(1,end-start)*(width-65)+i*2}" x2="${40+(r.second-start)/Math.max(1,end-start)*(width-65)+i*2}" y1="125" y2="${125-v/max*110}"><title>${esc(stamp(r.captured_at,this.local))} · ${key}: ${v}</title></line>`:'';})).join('')}</svg>`;}
    draw(){
      const disabled=this.busy?'disabled':'';
      const datetime=s=>new Date(s*1000).toISOString().slice(0,19);
      const selected=this.catalog.find(m=>m.instance_id===this.instance);
      const csv=base.replace(/\/$/,'')+'/research/export.csv?'+this.query({instance:this.instance});
      this.innerHTML=`<div class="page-head"><div><div class="eyebrow">מחקר · BTC / ETH</div><h1>נתוני שוק</h1><p class="subtitle">Best Bid / Ask וכמויות · צילומי שוק למחקר עתידי</p></div><button data-research-action="refresh" ${disabled}>רענון נתונים</button></div><section data-research-status aria-live="polite">${this.statusHTML()}</section><section class="panel research-filters"><h2>בחירת נתונים</h2><div class="research-filter-grid"><label class="field">נכס<select data-research="asset" ${disabled}>${['BTC','ETH'].map(a=>`<option ${this.asset===a?'selected':''}>${a}</option>`).join('')}</select></label><label class="field">חלון שוק<select data-research="frame" ${disabled}>${[['5m','5 דקות'],['15m','15 דקות'],['1h','שעה']].map(([v,t])=>`<option value="${v}" ${this.frame===v?'selected':''}>${t}</option>`).join('')}</select></label><label class="field">מתאריך ושעה (UTC)<input type="datetime-local" step="1" data-research="start" value="${datetime(this.start)}" ${disabled}></label><label class="field">עד תאריך ושעה (UTC)<input type="datetime-local" step="1" data-research="end" value="${datetime(this.end)}" ${disabled}></label></div><div class="research-tools">${[[3600,'שעה'],[86400,'יום'],[604800,'שבוע'],[2592000,'חודש']].map(([s,t])=>`<button data-quick="${s}" ${disabled}>${t}</button>`).join('')}<small>מוצגים רק צילומים שנשמרו בפועל · טווח מרבי 31 ימים</small></div><label class="field">מופע שוק<select data-research="instance" dir="ltr" ${disabled}>${this.catalog.map(m=>`<option value="${esc(m.instance_id)}" ${this.instance===m.instance_id?'selected':''}>${esc(m.asset+' '+m.timeframe+' · '+stamp(m.starts_at,this.local)+' · '+m.instance_id)}</option>`).join('')||'<option>אין הקלטות בטווח הזה</option>'}</select></label><div class="research-tools">${this.nextMarket?'<button data-research-action="first-markets">תחילת קטלוג</button>':''}${this.marketCursor?'<button data-research-action="more-markets">מופעי שוק נוספים</button>':''}</div>${selected?`<details class="research-identity"><summary>פרטי מופע השוק שנבחר</summary><dl><dt>מזהה מופע</dt><dd>${esc(selected.instance_id)}</dd><dt>תחילה / סיום</dt><dd>${esc(stamp(selected.starts_at,this.local))} — ${esc(stamp(selected.ends_at,this.local))}</dd><dt>UP</dt><dd>${esc(selected.up_token_id)}</dd><dt>DOWN</dt><dd>${esc(selected.down_token_id)}</dd><dt>טווח צילומים שמורים</dt><dd>${esc(stamp(selected.first_second,this.local))} — ${esc(stamp(selected.last_second,this.local))}</dd></dl></details>`:''}</section>${this.message?`<p role="alert" class="errors">${esc(this.message)}</p>`:''}<section class="panel"><div class="section-head"><h2>מחירי שוק</h2><div class="research-tools"><label>צד <select data-research="side"><option value="up" ${this.side==='up'?'selected':''}>UP</option><option value="down" ${this.side==='down'?'selected':''}>DOWN</option></select></label><label><input type="checkbox" data-research="local" ${this.local?'checked':''}> זמן מקומי</label><label><input type="checkbox" data-research="volume" ${this.volume?'checked':''}> גרף כמויות</label></div></div>${this.busy?'<p role="status">טוען צילומים…</p>':this.graph()}<p class="research-note-line">${this.local?'זמן מקומי: '+esc(Intl.DateTimeFormat().resolvedOptions().timeZone):'הזמנים מוצגים ב־UTC'} · מעבר על נקודה מציג זמן, מחיר וכמות.</p></section><section class="panel"><div class="section-head"><h2>צילומים היסטוריים</h2><button data-action="export-research" ${!this.instance||this.busy||this.end-this.start>86400?'disabled':''}>ייצוא Excel במייל</button>${this.instance&&this.end-this.start<=86400?`<a class="research-download" href="${esc(csv)}" download>הורדת CSV · הטווח שנבחר</a>`:'<small>לייצוא CSV יש לבחור מופע וטווח של עד 24 שעות</small>'}</div><div class="research-scroll"><table><thead><tr><th>זמן</th><th>מזהה מופע</th>${['UP','DOWN'].flatMap(side=>['Bid Price','Bid Quantity','Ask Price','Ask Quantity','איכות'].map(k=>`<th>${side} ${k}</th>`)).join('')}</tr></thead><tbody>${this.rows.map(r=>`<tr><td class="mono">${esc(stamp(r.captured_at,this.local))}</td><td class="research-id" title="${esc(r.instance_id)}">${esc(r.instance_id)}</td>${['up','down'].flatMap(side=>['bid','bid_quantity','ask','ask_quantity','state'].map(k=>`<td class="mono">${esc(k==='state'?quality(r[side][k]):r[side][k])}</td>`)).join('')}</tr>`).join('')||'<tr><td colspan="12">אין צילומים להצגה.</td></tr>'}</tbody></table></div><div class="research-tools"><button data-research-action="previous" ${this.page===0||this.busy?'disabled':''}>הקודם</button><span>עמוד ${this.page+1} · עד 100 צילומים</span><button data-research-action="next" ${this.next==null||this.busy?'disabled':''}>הבא</button></div><p class="research-note-line">בטווח הצילומים שנצפה: READY ${pct(this.stats?.ready_percent)} · STALE ${pct(this.stats?.stale_percent)} · EMPTY ${pct(this.stats?.empty_percent)} · שניות חסרות בין הצילום הראשון והאחרון: ${number(this.stats?.missing_seconds)}. זה אינו כיסוי מכל זמן הפעילות.</p></section><section class="panel" data-research-quality>${this.qualityHTML()}</section>`;
    }
  }
  customElements.define('demo-market-research',ResearchPage);
}
