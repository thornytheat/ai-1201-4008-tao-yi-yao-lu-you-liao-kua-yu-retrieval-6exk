from contextlib import contextmanager
from pathlib import Path
import sqlite3
import json

from .domain import FiringSnapshot, InputError, RevisionConflict, KilnRelease, canonical, fingerprint, integer


class TileRegister:
    """Temporal tables identify revisions by the release that wrote them."""

    def __init__(self, path):
        self.database = Path(path)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as cursor:
            cursor.execute('PRAGMA journal_mode = WAL')
            cursor.executescript('''
                CREATE TABLE IF NOT EXISTS notices(revision INTEGER PRIMARY KEY, opened INTEGER NOT NULL,
                    view_id INTEGER NOT NULL, notice TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS editions(view_id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS attributes(view_id INTEGER, name TEXT, contents TEXT NOT NULL,
                    PRIMARY KEY(view_id,name), FOREIGN KEY(view_id) REFERENCES editions(view_id));
                CREATE TABLE IF NOT EXISTS deliverables(token TEXT, viewer TEXT, content TEXT NOT NULL,
                    PRIMARY KEY(token,viewer));
                CREATE TABLE IF NOT EXISTS topics(viewer TEXT, dialog TEXT, revision INTEGER, permissions TEXT,
                    message INTEGER, subject TEXT, PRIMARY KEY(viewer,dialog));
                CREATE TABLE IF NOT EXISTS translation_orders(
                    order_id TEXT PRIMARY KEY,
                    payload_fingerprint TEXT NOT NULL,
                    batch_id TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    released INTEGER NOT NULL,
                    cursor INTEGER,
                    created_at INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS time_order ON notices(opened,revision);
                CREATE INDEX IF NOT EXISTS order_batch ON translation_orders(batch_id);
            ''')

    @contextmanager
    def connect(self):
        handle = sqlite3.connect(self.database,isolation_level=None,timeout=8)
        handle.execute('PRAGMA foreign_keys = ON')
        try:
            yield handle
        finally:
            handle.close()

    @contextmanager
    def session(self, write=False):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN DEFERRED')
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                db.commit()

    def head(self, db):
        return db.execute('SELECT revision,opened,view_id,notice FROM notices ORDER BY revision DESC LIMIT 1').fetchone()

    def document(self,db,view):
        checks = db.execute('SELECT fingerprint FROM editions WHERE view_id=?',(view,)).fetchone()
        if checks is None:
            raise InputError('unknown edition')
        contents = db.execute('SELECT name,contents FROM attributes WHERE view_id=?',(view,))
        return checks[0],{name:json.loads(body) for name,body in contents}

    @contextmanager
    def next_release(self, expected, starts):
        integer(expected,'expected release number')
        integer(starts,'release timestamp')
        with self.session(write=True) as db:
            previous = self.head(db)
            cursor = previous[0] if previous else 0
            if cursor != expected:
                raise RevisionConflict(f'expected cursor {expected}, current {cursor}')
            if previous and starts < previous[1]:
                raise InputError('new publication precedes current activation')
            yield db,cursor+1,previous

    def publish(self, expected, at, mutate):
        with self.next_release(expected,at) as (db,point,last):
            inherited = self.document(db,last[2])[1] if last else {}
            proposed = mutate(inherited)
            try:
                hashed = fingerprint(proposed)
                columns = [(point,name,canonical(body)) for name,body in proposed.items()]
            except (ValueError,TypeError) as error:
                raise InputError('publication attributes cannot be persisted') from error
            db.execute('INSERT INTO editions VALUES (?,?)',(point,hashed))
            db.executemany('INSERT INTO attributes VALUES (?,?,?)',columns)
            db.execute("INSERT INTO notices VALUES (?,?,?,'publish')",(point,at,point))
            return FiringSnapshot(KilnRelease(point,point,hashed),proposed)

    def rollback(self, expected, at, target):
        integer(target,'source revision',1)
        with self.next_release(expected,at) as (db,update,_):
            if target >= update:
                raise InputError('cannot select a future snapshot')
            digest, data = self.document(db,target)
            db.execute("INSERT INTO notices VALUES (?,?,?,'restore')",(update,at,target))
            return FiringSnapshot(KilnRelease(update,target,digest),data)

    def frame(self, as_of):
        with self.session() as db:
            notice = db.execute('''SELECT revision,view_id FROM notices WHERE opened<=?
                ORDER BY opened DESC,revision DESC LIMIT 1''',(as_of,)).fetchone()
            previous = self.head(db)
            serial = previous[0] if previous else 0
            if not notice:
                return FiringSnapshot(KilnRelease(0,0,fingerprint({})),{}),serial
            cursor,generation = notice
            sha,records = self.document(db,generation)
            return FiringSnapshot(KilnRelease(cursor,generation,sha),records),serial

    def status(self):
        with self.connect() as db:
            prior = self.head(db)
        keys = ('cursor','effective','generation','operation')
        return {'status':'ready'} | dict(zip(keys,prior or (0,None,0,None)))

    def timeline(self):
        with self.connect() as db:
            lookup = db.execute('SELECT revision,opened,view_id,notice FROM notices ORDER BY revision DESC LIMIT 50')
            return [dict(cursor=n,at=moment,generation=version,operation=reason) for n,moment,version,reason in lookup]

    def order_rows(self, order_ids):
        """Return stored revision-order verdicts keyed by order id (idempotency registry)."""
        ids = tuple(order_ids)
        if not ids:
            return {}
        placeholders = ','.join('?' for _ in ids)
        with self.connect() as db:
            rows = db.execute(
                f'''SELECT order_id,payload_fingerprint,batch_id,verdict,released,cursor,created_at
                    FROM translation_orders WHERE order_id IN ({placeholders})''', ids).fetchall()
        return {row[0]: {'order_id': row[0], 'payload_fingerprint': row[1], 'batch_id': row[2],
                         'verdict': row[3], 'released': bool(row[4]), 'cursor': row[5],
                         'created_at': row[6]} for row in rows}

    def publish_review(self, expected, at, batch_id, entries, mutate):
        """Atomically publish one review edition and register every adjudicated order.

        ``entries`` is a list of ``{'order_id','fingerprint','decision','released'}``;
        each decision dict is enriched with the new cursor before being persisted.
        ``mutate(inherited_state)`` builds the proposed edition state (usually via the
        publication assembler). The whole write — edition, attributes, notice and the
        order registry — commits in the same immediate transaction.
        """
        integer(expected, 'expected release number')
        integer(at, 'release timestamp')
        with self.next_release(expected, at) as (db, point, last):
            inherited = self.document(db, last[2])[1] if last else {}
            proposed = mutate(inherited)
            try:
                hashed = fingerprint(proposed)
                columns = [(point, name, canonical(body)) for name, body in proposed.items()]
            except (ValueError, TypeError) as error:
                raise InputError('publication attributes cannot be persisted') from error
            db.execute('INSERT INTO editions VALUES (?,?)', (point, hashed))
            db.executemany('INSERT INTO attributes VALUES (?,?,?)', columns)
            for entry in entries:
                decision = entry['decision']
                decision['cursor'] = point
                decision['batch_id'] = batch_id
                db.execute('INSERT INTO translation_orders VALUES (?,?,?,?,?,?,?)',
                           (entry['order_id'], entry['fingerprint'], batch_id,
                            canonical(decision), 1 if entry['released'] else 0, point, at))
            db.execute("INSERT INTO notices VALUES (?,?,?,'translation-review')", (point, at, point))
            return FiringSnapshot(KilnRelease(point, point, hashed), proposed), point

    def register_review_decisions(self, at, batch_id, entries):
        """Persist adjudicated orders when none are released (no new edition).

        Decisions are stamped with the current head cursor they were judged against.
        Returns that cursor.
        """
        integer(at, 'registration timestamp')
        with self.session(write=True) as db:
            head = self.head(db)
            cursor = head[0] if head else 0
            for entry in entries:
                decision = entry['decision']
                decision['cursor'] = cursor
                decision['batch_id'] = batch_id
                db.execute('INSERT INTO translation_orders VALUES (?,?,?,?,?,?,?)',
                           (entry['order_id'], entry['fingerprint'], batch_id,
                            canonical(decision), 1 if entry['released'] else 0, cursor, at))
            return cursor

    def find_record_history(self, record_id='', tile_ref=''):
        """Find the newest archived copy of a record across edition documents.

        Used to recognize a late deactivation (withdraw event) that removed the tile
        from the current state while earlier editions still carry it. Returns
        ``(raw_record, edition_view_id)`` or ``(None, None)``.
        """
        with self.connect() as db:
            views = [row[0] for row in db.execute('SELECT view_id FROM editions ORDER BY view_id DESC')]
            for view in views:
                row = db.execute("SELECT contents FROM attributes WHERE view_id=? AND name='records'",
                                 (view,)).fetchone()
                if row is None:
                    continue
                try:
                    records = json.loads(row[0])
                except json.JSONDecodeError:
                    continue
                for raw in records:
                    if not isinstance(raw, dict):
                        continue
                    meta = raw.get('meta') if isinstance(raw.get('meta'), dict) else {}
                    if (record_id and raw.get('id') == record_id) or \
                       (tile_ref and meta.get('tile_ref') == tile_ref):
                        return raw, view
        return None, None

    def contextual_hint(self, actor, session, turn, cursor, visibility):
        with self.connect() as db:
            latest = db.execute('SELECT revision,permissions,message,subject FROM topics WHERE viewer=? AND dialog=?',
                                (actor,session)).fetchone()
        if latest is None:
            return ''
        release, scope, ordinal, phrase = latest
        return phrase if release==cursor and scope==visibility and ordinal+1==turn else ''

    def record(self, actor, request, recipe_revision, reply, conversation=None):
        with self.session(write=True) as db:
            sql = 'SELECT content FROM deliverables WHERE token=? AND viewer=?'
            capture = db.execute(sql,(request,actor)).fetchone()
            if capture:
                return json.loads(capture[0])
            encoded = canonical(reply)
            db.execute('INSERT INTO deliverables VALUES (?,?,?)',(request,actor,encoded))
            head = self.head(db)
            if conversation is None or head is None or head[0]!=recipe_revision.cursor:
                return json.loads(encoded)
            session, turn, scope, anchor = conversation
            old = db.execute('SELECT revision,message FROM topics WHERE viewer=? AND dialog=?',(actor,session)).fetchone()
            if old is None or (recipe_revision.cursor,turn)>old:
                db.execute('REPLACE INTO topics VALUES (?,?,?,?,?,?)',(actor,session,recipe_revision.cursor,scope,turn,anchor))
            return json.loads(encoded)
