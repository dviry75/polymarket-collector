/** Explicit, idempotent manual exports. No sends on open, polling or refresh. */
const escapeHTML=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
export const exportStatuses={QUEUED:'הבקשה בתור',BUILDING:'מכין את קובץ ה־Excel',SENDING:'שולח לשרת הדואר',SENT:'הקובץ התקבל אצל שרת הדואר',FAILED:'הייצוא או השליחה נכשלו',UNKNOWN:'תוצאת השליחה אינה ידועה — לא תתבצע שליחה חוזרת אוטומטית'};
const active=job=>['QUEUED','BUILDING','SENDING'].includes(job.status);
const labels={instance:'מופע שוק',start:'מתאריך UTC — כולל',end:'עד תאריך UTC — כולל',rule_id:'חוק',instance_id:'מופע שוק',asset:'נכס',timeframe:'חלון זמן',side:'כיוון',status:'מצב',from_date:'כניסה החל מ־UTC',to_date:'כניסה עד UTC — לא כולל',movement_min:'תנועת בסיס מזערית',movement_max:'תנועת בסיס מרבית',movement_measurement:'יחידת תנועה',entry_elapsed_min_seconds:'שניות מתחילת השוק — כולל',entry_elapsed_max_seconds:'שניות מתחילת השוק — לא כולל'};
export function exportFilterSummary(filters){
  const entries=Object.entries(filters).filter(([key])=>key!=='movement_measurement'||filters.movement_min!==undefined||filters.movement_max!==undefined);
  return entries.length?`<dl class="detail-list export-filters">${entries.map(([key,value])=>`<div><dt>${escapeHTML(labels[key]??key)}</dt><dd><bdi>${escapeHTML((key==='start'||key==='end')&&typeof value==='number'?new Date(value*1000).toISOString():value)}</bdi></dd></div>`).join('')}</dl>`:'<p class="muted">ללא סינון — כל עסקאות הדמו.</p>';
}
export function registerTradeExports(api){
  customElements.define('demo-trade-export',class extends HTMLElement {
    constructor(){
      super();this.kind='trades';this.filters={};this.expectedCount=0;this.record=null;this.error='';this.selected='';
      this.requestId=crypto.randomUUID();this.submittedRecipient=null;this.jobId=null;this.sending=false;
      this.addEventListener('change',event=>{if(event.target.name==='export-recipient'){this.selected=event.target.value;this.render();}});
      this.addEventListener('submit',event=>{event.preventDefault();event.stopPropagation();this.send();});
      this.addEventListener('click',event=>{if(event.target.closest('[data-export-refresh]'))this.load();});
    }
    configure(filters,count,kind='trades'){this.kind=kind;this.filters=structuredClone(filters);this.expectedCount=count;}
    connectedCallback(){queueMicrotask(()=>{if(this.isConnected)this.load();});this.timer=setInterval(()=>{if(this.record?.jobs.some(active))this.load(true);},2000);}
    disconnectedCallback(){clearInterval(this.timer);}
    async load(quiet=false){
      if(!quiet&&!this.record)this.innerHTML='<p role="status">טוען אפשרויות שליחה…</p>';
      try{const record=await (this.kind==='research'?api.researchExports():api.tradeExports());if(!this.isConnected)return;this.record=record;this.render();}
      catch{if(this.isConnected){this.error='לא ניתן לעדכן את מצב הייצוא. אפשר לרענן מצב; אין צורך לשלוח בקשה חדשה.';this.render();}}
    }
    render(){
      if(!this.record){this.innerHTML=`<p role="alert" class="down">${escapeHTML(this.error)}</p><button data-export-refresh>ניסיון נוסף</button>`;return;}
      const job=this.record.jobs.find(job=>job.id===this.jobId),inProgress=this.record.jobs.some(active);
      const canSend=this.record.transport_enabled&&this.selected&&!this.sending&&!job&&(!inProgress||this.submittedRecipient);
      this.innerHTML=`<form class="trade-export-form"><div class="export-body"><p class="subtitle">${this.kind==='research'?'כל צילומי השוק השמורים במופע ובטווח שנבחרו ייכללו בקובץ Excel — מעבר לעמוד שמוצג. שני הצדדים UP/DOWN, מחירים ביחידות 0–1 וכמויות מקוריות, ללא השלמת חוסרים.':'כל העסקאות שתואמות לסינון ייכללו בקובץ Excel — גם מעבר לעמוד שמוצג.'}</p>
        <div class="helper"><b>${this.kind==='research'?'טווח של עד 24 שעות · צילומים שמורים בלבד':Number(this.expectedCount).toLocaleString('he-IL')+' עסקאות לפי התצוגה האחרונה'}</b><br>הדוח יכלול את הסינון שנבחר. ${this.kind==='research'?'מספר הצילומים עשוי להתעדכן עד ההפקה.':'מספר העסקאות עשוי להתעדכן עד ההפקה.'}</div>
        <details class="export-scope"><summary>הסינון שנבחר</summary>${exportFilterSummary(this.filters)}</details>
        <fieldset class="export-recipients"><legend>למי לשלוח?</legend>${this.record.recipients.map(address=>`<label class="export-recipient"><input type="radio" name="export-recipient" value="${escapeHTML(address)}" ${this.selected===address?'checked':''} ${this.submittedRecipient||this.sending?'disabled':''} required><span dir="ltr">${escapeHTML(address)}</span></label>`).join('')}</fieldset>
        ${!this.record.transport_enabled?'<p class="down" role="status">שליחת מייל כבויה בשרת.</p>':''}
        ${job?`<div class="helper" role="status" data-export-job-status>${escapeHTML(exportStatuses[job.status]??job.status)}${job.row_count!==undefined?`<br>${Number(job.row_count).toLocaleString('he-IL')} ${this.kind==='research'?'צילומים':'עסקאות'} בקובץ`:''}${job.status==='SENT'?'<br>יש לבדוק את תיבת הדואר; אישור שרת הדואר אינו אישור קבלה בתיבה.':''}${job.error?`<br>${escapeHTML({ATTACHMENT_TOO_LARGE:'הקובץ גדול מדי למייל. יש לצמצם את הסינון וליצור בקשה חדשה.',TOO_MANY_ROWS:'מספר העסקאות גדול ממגבלת הקובץ. יש לצמצם את הסינון.',SMTP_REJECTED:'שרת הדואר דחה את השליחה.',WORKER_INTERRUPTED:'ההפקה או השליחה נקטעו.'}[job.error]??'אפשר לבדוק את מצב הבקשה לפני יצירת בקשה חדשה.')}`:''}</div>`:''}
        ${inProgress&&!job?'<p class="muted">בקשת ייצוא נמצאת בטיפול. אפשר לבדוק שוב בעוד רגע.</p>':''}
        <p class="down" role="alert" data-export-error>${escapeHTML(this.error)}</p>
        ${this.record.jobs.length?`<details class="export-history"><summary>שליחות אחרונות</summary>${this.record.jobs.map(item=>`<p><bdi>${escapeHTML(item.recipient)}</bdi><br><small>${escapeHTML(exportStatuses[item.status]??item.status)}</small></p>`).join('')}</details>`:''}
        </div><div class="modal-actions"><button type="button" data-action="close">סגירה</button><button type="button" class="ghost" data-export-refresh>רענון מצב</button><button type="submit" class="primary" ${canSend?'':'disabled'}>${this.sending?'מוסיף לתור…':this.submittedRecipient&&!job?'בדיקת הבקשה / ניסיון חוזר':'שליחת Excel'}</button></div>
      </form>`;
    }
    async send(){
      if(this.sending||!this.selected||!this.record?.transport_enabled||this.jobId)return;
      this.submittedRecipient??=this.selected;this.sending=true;this.error='';this.render();
      try{
        const job=await (this.kind==='research'?api.exportResearch(this.submittedRecipient,this.filters,this.requestId):api.exportTrades(this.submittedRecipient,this.filters,this.requestId));
        if(!this.isConnected)return;this.jobId=job.id;
        this.record.jobs=[job,...this.record.jobs.filter(item=>item.id!==job.id)].slice(0,5);
      }catch(error){
        if(!this.isConnected)return;
        this.error=this.kind==='research'&&error.status===503?'ייצוא המחקר אינו זמין כרגע: אין נתונים שמורים, הדיסק אינו זמין או שאין מרווח משאבים. לא נשלח מייל.':error.status===429?'בקשה אחרת בטיפול או שנשלחה בקשה לאחרונה. יש להמתין ולרענן מצב.':error.code==='DEMO_EXPORT_MAIL_DISABLED'?'שליחת מייל כבויה בשרת.':'לא התקבל אישור לבקשה. ניסיון חוזר ישתמש באותו מזהה כדי למנוע שליחה כפולה.';
        if(error.status)this.submittedRecipient=null;
      }finally{this.sending=false;if(this.isConnected)this.render();}
    }
  });
}
