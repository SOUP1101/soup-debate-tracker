"""Shared database and CSV recovery for Debate Desk."""
import csv
import io
import uuid
from datetime import datetime, timezone
from sqlalchemy import (Boolean, Column, Integer, MetaData, String, Table, Text,
                        create_engine, select, update, delete, text)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

FIELDS = {
    'research': ('topic','source','summary','researcher','printed','url'),
    'todo': ('claim','topic','assignee','status','priority'),
}
STATUSES = ['Open','In Progress','Done']
PRIORITIES = ['High','Normal','Low']
REQUIRED = {'research': ('topic','source','summary','researcher'), 'todo': ('claim',)}

class Conflict(Exception):
    pass

def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')

def boolean(value):
    if isinstance(value, bool): return value
    s = str(value).strip().lower()
    if s in ('true','1','yes','y','t'): return True
    if s in ('false','0','no','n','f',''): return False
    raise ValueError('Invalid printed value: ' + s[:50])

def clean(kind, data, partial=False, legacy=False):
    defaults = {'printed':False,'status':'Open','priority':'Normal'}
    result = {}
    for field in FIELDS[kind]:
        if partial and field not in data: continue
        val = data.get(field, defaults.get(field,''))
        if val is None: val = defaults.get(field,'')
        if field == 'printed': val = boolean(val)
        else:
            val = str(val).strip()
            if field in ('status','priority') and not val: val = defaults[field]
            if '\x00' in val: raise ValueError('Text contains an invalid character.')
            if len(val) > 100000: raise ValueError('A field is too long.')
        if field in REQUIRED[kind] and not val and not legacy:
            raise ValueError(f'{field.title()} cannot be empty.')
        if field == 'status' and val not in STATUSES: raise ValueError('Invalid task status.')
        if field == 'priority' and val not in PRIORITIES: raise ValueError('Invalid priority.')
        result[field] = val
    return result

class Store:
    def __init__(self, url):
        if url.startswith('postgres://'): url = 'postgresql://' + url[len('postgres://'):]
        if url.startswith('postgresql://'): url = 'postgresql+psycopg://' + url[len('postgresql://'):]
        self.pg = url.startswith('postgresql+psycopg://')
        if not self.pg and not url.startswith('sqlite:'):
            raise ValueError('Use a PostgreSQL database URL.')
        self.engine = create_engine(url, pool_pre_ping=True, **({'pool_size':3,'max_overflow':3,'pool_recycle':300,'connect_args':{'connect_timeout':8,'sslmode':'require'}} if self.pg else {}))
        self.meta = MetaData(schema='debate_private' if self.pg else None)
        self.tables = {}
        for kind, fields in FIELDS.items():
            self.tables[kind] = Table(kind, self.meta,
                Column('id', String(36), primary_key=True),
                *[Column(f, Boolean if f=='printed' else Text, nullable=False) for f in fields],
                Column('version', Integer, nullable=False),
                Column('updated_at', String(40), nullable=False))
        with self.engine.begin() as conn:
            if self.pg:
                # Serialize first-time setup across app processes.
                conn.execute(text('SELECT pg_advisory_xact_lock(782461902)'))
                conn.execute(text('CREATE SCHEMA IF NOT EXISTS debate_private'))
                conn.execute(text('REVOKE ALL ON SCHEMA debate_private FROM PUBLIC'))
            self.meta.create_all(conn)
            if self.pg:
                for kind in FIELDS:
                    conn.execute(text(f'ALTER TABLE debate_private.{kind} ENABLE ROW LEVEL SECURITY'))

    def rows(self, kind):
        t = self.tables[kind]
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(select(t).order_by(t.c.updated_at.desc(),t.c.id)).mappings()]

    def add(self, kind, values, task=None):
        data = clean(kind, values)
        row_id = str(uuid.uuid4())
        with self.engine.begin() as conn:
            if task is not None:
                if kind != 'research': raise ValueError('Invalid linked task.')
                self._update(conn,'todo',task['id'],task['version'],{'status':'Done'})
            conn.execute(self.tables[kind].insert().values(id=row_id,version=1,updated_at=now(),**data))
        return row_id

    def _update(self, conn, kind, row_id, version, values):
        t = self.tables[kind]
        values = clean(kind, values, partial=True)
        if not values: return
        result = conn.execute(update(t).where(t.c.id==row_id,t.c.version==version).values(**values,version=t.c.version+1,updated_at=now()))
        if result.rowcount != 1:
            raise Conflict('A teammate changed or removed this record. The latest version has been loaded; please review and try again.')

    def edit_many(self, kind, edits):
        # Atomic batch: no partial saves if any row conflicts.
        with self.engine.begin() as conn:
            for row_id, version, values in edits:
                self._update(conn,kind,row_id,version,values)

    def remove(self, kind, row_id, version):
        t = self.tables[kind]
        with self.engine.begin() as conn:
            result = conn.execute(delete(t).where(t.c.id==row_id,t.c.version==version))
            if result.rowcount != 1: raise Conflict('The record changed or was already deleted. Please review the latest list.')

    def restore(self, kind, rows):
        t = self.tables[kind]
        insert = pg_insert if self.pg else sqlite_insert
        count = 0
        with self.engine.begin() as conn:
            for row in rows:
                stmt = insert(t).values(**row,version=1,updated_at=now()).on_conflict_do_nothing(index_elements=['id'])
                count += conn.execute(stmt).rowcount
        return count

def export_csv(kind, rows):
    buf = io.StringIO(newline='')
    writer = csv.DictWriter(buf,fieldnames=['id',*FIELDS[kind]],extrasaction='ignore')
    writer.writeheader(); writer.writerows(rows)
    return buf.getvalue().encode('utf-8-sig')

def parse_csv(kind, raw):
    if len(raw)>10_000_000: raise ValueError('CSV must be under 10 MB.')
    for encoding in ('utf-8-sig','cp932'):
        try: decoded = raw.decode(encoding); break
        except UnicodeDecodeError: continue
    else: raise ValueError('Use UTF-8 or Japanese Windows CSV encoding.')
    reader = csv.DictReader(io.StringIO(decoded,newline=''),strict=True)
    required_headers = {'research':{'topic','source','summary','researcher'},'todo':{'claim'}}[kind]
    headers = reader.fieldnames or []
    if len(headers)!=len(set(headers)) or not required_headers.issubset(headers):
        raise ValueError('Incorrect CSV columns. Required: '+', '.join(sorted(required_headers)))
    if set(headers)-set(('id','version','updated_at',*FIELDS[kind])):
        raise ValueError('Unexpected columns. Use an original or exported debate CSV.')
    result, ids = [], set()
    for line,row in enumerate(reader,2):
        if None in row or any(v is None for v in row.values()): raise ValueError(f'Malformed CSV row {line}.')
        if not any(str(row.get(f,'')).strip() for f in FIELDS[kind]): continue
        try: values = clean(kind,row,legacy=True)
        except ValueError as e: raise ValueError(f'Row {line}: {e}') from e
        original = str(row.get('id','')).strip()
        try: row_id = str(uuid.UUID(original))
        except ValueError:
            identity = original or repr(sorted(values.items()))
            row_id = str(uuid.uuid5(uuid.NAMESPACE_URL,'debate-desk-v1/'+kind+'/'+identity))
        if row_id in ids: raise ValueError(f'Duplicate record ID at row {line}.')
        ids.add(row_id); result.append(dict(id=row_id,**values))
        if len(result)>10000: raise ValueError('Maximum 10,000 rows per import.')
    return result
