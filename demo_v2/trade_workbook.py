"""Streaming, dependency-free XLSX for a read-only DEMO cohort snapshot.

Only scalar trade/report columns are exported. No credentials, raw provenance,
network adapters, financial writes, or full-history Python materialization.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3
import time
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile
from zoneinfo import ZoneInfo

from .api.read_model import TradeFilter, _selection, cohort_kpi

LOCAL = ZoneInfo('Asia/Jerusalem')
MAX_XLSX_BYTES = 12 * 1024 * 1024
MAX_ROWS = 1_000_000
MAX_SECONDS = 180
NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
HEADERS = (
    'מספר עסקה','מזהה עסקה','שם חוק בעת הכניסה','גרסת חוק','שוק','כיוון','מצב',
    'כניסה — שעון ישראל','יציאה — שעון ישראל','מחיר כניסה (סנט)','מחיר יציאה (סנט)',
    'מניות ברוטו','מניות נטו','סכום כניסה ($)','עמלת קנייה ($)','עמלת מכירה ($)',
    'סך עמלות ($)','חיוב בכניסה ($)','תקבול ברוטו ($)','תקבול נטו ($)','רווח/הפסד נקי ($)',
    'תוצאה','סיבת יציאה','מזהה מופע שוק','זמן כניסה UTC','זמן יציאה UTC',
)
FILTER_LABELS = {'rule_id':'מזהה חוק','instance_id':'מופע שוק','asset':'נכס','timeframe':'חלון זמן',
    'side':'כיוון','status':'מצב','from_date':'מועד כניסה החל מ־UTC (כולל)',
    'to_date':'מועד כניסה עד UTC (לא כולל)','movement_measurement':'יחידת תנועת נכס הבסיס',
    'movement_min':'תנועת בסיס מזערית','movement_max':'תנועת בסיס מרבית',
    'entry_elapsed_min_seconds':'שניות מתחילת השוק — כולל','entry_elapsed_max_seconds':'שניות מתחילת השוק — לא כולל'}


class ExportLimit(ValueError):
    pass


@contextmanager
def snapshot(config):
    # Repeat DEMO path validation at the I/O boundary, including symlink escapes.
    from .config import DemoConfig
    checked = DemoConfig(data_dir=config.data_dir,db_path=config.db_path)
    conn = sqlite3.connect(checked.db_path.as_uri()+'?mode=ro',uri=True,timeout=2)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('PRAGMA cache_size=-2048')
        conn.execute('BEGIN')
        tables=conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        if not tables or any(not r[0].startswith(('demo_v2_','sqlite_')) for r in tables):
            raise ValueError('Not a dedicated DEMO database')
        yield conn
    finally:
        conn.close()


def xml_text(value):
    # XML 1.0 cannot represent control characters; retain ordinary Unicode/RTL.
    value=re.sub('[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]','',str(value))
    return escape(value)


def column(index):
    value=''
    while index:
        index,remainder=divmod(index-1,26);value=chr(65+remainder)+value
    return value


def cell(value,ref,header=False):
    if value is None:return f'<c r="{ref}"/>'
    if header:return f'<c r="{ref}" s="1" t="inlineStr"><is><t xml:space="preserve">{xml_text(value)}</t></is></c>'
    if isinstance(value,datetime):
        local=value.astimezone(LOCAL).replace(tzinfo=None)
        number=Decimal(str((local-datetime(1899,12,30)).total_seconds()))/Decimal(86400)
        return f'<c r="{ref}" s="3"><v>{number}</v></c>'
    if isinstance(value,(Decimal,int)):
        number=Decimal(value)
        if not number.is_finite():raise ValueError('Non-finite report number')
        # Excel has 15 significant digits. Keep exceptionally precise values as
        # explicit text instead of silently losing their financial precision.
        if len(number.normalize().as_tuple().digits)<=15:
            return f'<c r="{ref}" s="2"><v>{number}</v></c>'
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{xml_text(value)}</t></is></c>'


def sheet(archive,name,rows,*,table=False,widths=None):
    with archive.open(name,'w') as out:
        out.write(f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="{NS}">'.encode())
        out.write(b'<sheetViews><sheetView workbookViewId="0" rightToLeft="1"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>')
        if widths:
            out.write(('<cols>'+''.join(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>' for i,w in enumerate(widths,1))+'</cols>').encode())
        out.write(b'<sheetData>');count=0;last_width=0
        for count,values in enumerate(rows,1):
            if count>MAX_ROWS+1:raise ExportLimit('TOO_MANY_ROWS')
            last_width=max(last_width,len(values))
            height=' ht="36" customHeight="1"' if count==1 else ''
            out.write((f'<row r="{count}"{height}>'+''.join(cell(value,f'{column(i)}{count}',count==1) for i,value in enumerate(values,1))+'</row>').encode())
            if count%1024==0 and archive.fp.tell()>MAX_XLSX_BYTES:raise ExportLimit('ATTACHMENT_TOO_LARGE')
        out.write(b'</sheetData>')
        if table:out.write(f'<autoFilter ref="A1:{column(last_width)}{max(1,count)}"/>'.encode())
        out.write(b'</worksheet>')
    return max(0,count-1)


def workbook_rows(conn,filters):
    source,where,params=_selection(conn,filters)
    if 'JOIN demo_v2_instances i' not in source:
        source+=' JOIN demo_v2_instances i INDEXED BY demo_v2_read_instances_identity ON i.id=p.instance_id'
    source+=' LEFT JOIN demo_v2_rule_versions v ON v.id=p.rule_version_id LEFT JOIN demo_v2_meta m ON m.key=\'trade_serial:\'||p.id'
    columns=('p.id,p.rule_version_id,p.instance_id,p.side,p.status,p.entry_at,p.exit_at,p.entry_price_text,p.exit_price_text,'
        'p.gross_shares_text,p.net_shares_text,p.entry_notional_text,p.buy_fee_text,p.sell_fee_text,p.cash_debit_text,'
        'p.gross_proceeds_text,p.net_proceeds_text,p.net_pnl_text,p.result,p.exit_reason,'
        "i.definition_id,m.value AS serial_number,json_extract(v.snapshot_json,'$.name') AS rule_name")
    cursor=conn.execute('SELECT '+columns+source+where+' ORDER BY p.entry_at DESC,p.id DESC',params)
    yield HEADERS
    for row in cursor:
        dec=lambda key:Decimal(row[key]) if row[key] is not None else None
        stamp=lambda key:datetime.fromisoformat(row[key]) if row[key] else None
        buy,sell=dec('buy_fee_text'),dec('sell_fee_text')
        yield (int(row['serial_number']) if row['serial_number'] is not None else None,
            row['id'],row['rule_name'],row['rule_version_id'],row['definition_id'],row['side'],row['status'],
            stamp('entry_at'),stamp('exit_at'),dec('entry_price_text')*100,
            dec('exit_price_text')*100 if row['exit_price_text'] is not None else None,
            dec('gross_shares_text'),dec('net_shares_text'),dec('entry_notional_text'),buy,sell,
            buy+(sell or Decimal(0)),dec('cash_debit_text'),dec('gross_proceeds_text'),dec('net_proceeds_text'),
            dec('net_pnl_text'),row['result'],row['exit_reason'],row['instance_id'],row['entry_at'],row['exit_at'])


def build_workbook(config,filters,path):
    filters=TradeFilter.model_validate(filters)
    started=time.monotonic()
    with snapshot(config) as conn:
        conn.set_progress_handler(lambda:int(time.monotonic()-started>MAX_SECONDS),10000)
        as_of=datetime.now(timezone.utc)
        totals=cohort_kpi(conn,filters)
        if totals['total_trades']>MAX_ROWS:raise ExportLimit('TOO_MANY_ROWS')
        summary=[('דוח עסקאות DEMO מסונן','ערך'),('מועד תמונת הנתונים — שעון ישראל',as_of),
            ('אזור זמן','Asia/Jerusalem'),('סדר עסקאות','מועד כניסה ומזהה — מהחדש לישן'),
            ('מחירים','בסנטים; סכומי כסף ועמלות בדולרים'),('דיוק','ערך מעבר ל־15 ספרות משמעותיות נשמר כטקסט'),
            ('היקף','כל העסקאות התואמות לסינון, ללא הגבלת עמוד'),
            ('סך עסקאות',totals['total_trades']),('עסקאות פתוחות',totals['open']),('רווחיות',totals['positive']),
            ('מפסידות',totals['negative']),('מאוזנות',totals['break_even']),
            ('אחוז הצלחה',Decimal(totals['success_rate']) if totals['success_rate'] is not None else None),
            ('תזרים מסונן ($)',Decimal(totals['wallet'])),('סך עמלות ($)',Decimal(totals['total_fees'])),
            ('סינון פעיל','ללא סינון' if not filters.model_dump(exclude_none=True,exclude_defaults=True) else 'מפורט בהמשך')]
        summary += [(FILTER_LABELS.get(k,k),v) for k,v in filters.model_dump(mode='json',exclude_none=True).items()]
        count=write_workbook(path,summary,workbook_rows(conn,filters),widths=(15,38,30,38,16,12,12,24,24,*([19]*12),16,22,38,30,30))
        if count!=totals['total_trades']:raise ValueError('Cohort report count mismatch')
    size=Path(path).stat().st_size
    if size>MAX_XLSX_BYTES:raise ExportLimit('ATTACHMENT_TOO_LARGE')
    return {'row_count':count,'file_bytes':size,'snapshot_at':as_of.isoformat()}


def write_workbook(path,summary,rows,*,detail_name="עסקאות",widths=None):
    with ZipFile(path,'w',compression=ZIP_DEFLATED,compresslevel=6) as archive:
        archive.writestr('[Content_Types].xml','<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
        archive.writestr('_rels/.rels','<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        archive.writestr('xl/workbook.xml',f'<?xml version="1.0"?><workbook xmlns="{NS}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="סיכום וסינון" sheetId="1" r:id="rId1"/><sheet name="{xml_text(detail_name)}" sheetId="2" r:id="rId2"/></sheets></workbook>')
        archive.writestr('xl/_rels/workbook.xml.rels','<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/><Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
        archive.writestr('xl/styles.xml',f'<?xml version="1.0"?><styleSheet xmlns="{NS}"><numFmts count="2"><numFmt numFmtId="164" formatCode="0.########"/><numFmt numFmtId="165" formatCode="dd/mm/yyyy hh:mm:ss"/></numFmts><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF0F766E"/></patternFill></fill></fills><borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="4"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyAlignment="1"><alignment wrapText="1" vertical="center"/></xf><xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/><xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
        sheet(archive,'xl/worksheets/sheet1.xml',summary,widths=(54,48))
        count=sheet(archive,'xl/worksheets/sheet2.xml',rows,table=True,widths=widths)
    return count
