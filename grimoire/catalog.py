"""Private SQLite index. The source images are only opened for reading."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from uuid import uuid4

from PIL import Image
from .metadata import EXTENSIONS, MAX_BYTES, inspect, search_term
from .prompts import extract_artists
from .variants import StyleIndex


KEY = re.compile(r'[a-f0-9]{64}\Z')
PAGE_SIZE = 24
GALLERY_PAGE_SIZES = (PAGE_SIZE, 48, 72, 96)
NAI_VERSIONS = ('NAI 4.5', 'NAI 5')
STYLE_PREFIX = {'NAI 4.5': 'NAI4.5画师串', 'NAI 5': 'NA5 画师串'}
NAI_MODEL = re.compile(
    r'^(?:novelai|nai)(?:[\s_-]*diffusion)?[\s_-]*v?[\s_-]*(4[._-]5|5)(?![\d.])',
    re.IGNORECASE,
)
ALIASES = {
    '逆光': 'backlighting', '轮廓光': 'rim lighting', '雨': 'rain',
    '夜景': 'night', '水彩': 'watercolor', '长发': 'long hair',
    '蓝眼睛': 'blue eyes', '风景': 'landscape', '樱花': 'cherry blossoms',
}

SCHEMA = '''
CREATE TABLE IF NOT EXISTS preferences (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS assets (
    digest TEXT PRIMARY KEY, model TEXT, tool TEXT, width INTEGER, height INTEGER,
    positive TEXT, negative TEXT, raw_positive TEXT, characters TEXT, parameters TEXT,
    style_key TEXT, artist_text TEXT, has_prompt INTEGER, reference INTEGER
);
CREATE INDEX IF NOT EXISTS asset_style ON assets(style_key, model);
CREATE TABLE IF NOT EXISTS files (
    root TEXT NOT NULL, name TEXT NOT NULL, digest TEXT NOT NULL REFERENCES assets(digest),
    size INTEGER, mtime INTEGER, present INTEGER,
    PRIMARY KEY(root, name)
);
CREATE INDEX IF NOT EXISTS file_digest ON files(root, digest, present);
CREATE TABLE IF NOT EXISTS edits (
    kind TEXT NOT NULL, key TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '', favorite INTEGER NOT NULL DEFAULT 0,
    cover TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(kind, key)
);
CREATE TABLE IF NOT EXISTS trash (
    kind TEXT NOT NULL CHECK (kind IN ('image', 'style')),
    key TEXT NOT NULL, removed INTEGER NOT NULL,
    PRIMARY KEY(kind, key)
);
CREATE TABLE IF NOT EXISTS style_numbers (
    style TEXT NOT NULL,
    version TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    PRIMARY KEY(style, version),
    UNIQUE(version, ordinal)
);
CREATE TABLE IF NOT EXISTS style_aliases (
    style TEXT NOT NULL, version TEXT NOT NULL, entry TEXT NOT NULL UNIQUE,
    PRIMARY KEY(style, version)
);
CREATE TABLE IF NOT EXISTS style_groups (
    entry TEXT PRIMARY KEY, cluster TEXT NOT NULL
);
'''

NUMBER_UNNAMED_STYLES = '''
WITH observed AS (
    SELECT style_key, nai_version(model, tool) AS version, MIN(rowid) AS first_seen
    FROM assets WHERE style_key!='' GROUP BY style_key, version
), existing AS (
    SELECT version, MAX(ordinal) AS last FROM style_numbers GROUP BY version
)
INSERT INTO style_numbers (style, version, ordinal)
SELECT o.style_key, o.version,
       COALESCE(e.last, 0) + ROW_NUMBER() OVER (PARTITION BY o.version ORDER BY o.first_seen, o.style_key)
FROM observed o LEFT JOIN existing e USING(version)
WHERE NOT EXISTS (SELECT 1 FROM style_numbers n WHERE n.style=o.style_key AND n.version=o.version)
'''

LIBRARY = '''
WITH locations AS (
    SELECT digest, MAX(present) AS present, MAX(mtime) AS changed
    FROM files WHERE root=? GROUP BY digest
), library AS (
    SELECT assets.*, locations.present, locations.changed,
           COALESCE(sa.entry,assets.style_key) AS style_id,
           nai_version(assets.model, assets.tool) AS model_version,
           ti.removed AS image_removed, ts.removed AS style_removed
    FROM locations JOIN assets USING(digest)
    LEFT JOIN style_aliases sa ON sa.style=assets.style_key AND sa.version=nai_version(assets.model,assets.tool)
    LEFT JOIN trash ti ON ti.kind='image' AND ti.key=assets.digest
    LEFT JOIN trash ts ON ts.kind='style' AND ts.key=COALESCE(sa.entry,assets.style_key)
)
'''

CARD = '''digest, model, model_version, tool, width, height, SUBSTR(positive,1,160) AS excerpt,
          has_prompt, present, changed, style_id AS style_key'''
ORDER = 'present DESC, changed DESC, digest'
COVER_ORDER = '''present DESC, (digest=COALESCE(e.cover,'')) DESC, reference ASC,
                 (width*height) DESC, digest'''


def nai_version(model, tool):
    if tool != 'NovelAI' or not model:
        return ''
    match = NAI_MODEL.match(model)
    return 'NAI ' + match[1].replace('-', '.').replace('_', '.') if match else ''


def style_name(version, ordinal):
    return f"{STYLE_PREFIX.get(version, 'NAI 画师串')} {ordinal:02d}" if ordinal is not None else ''


def local_dir(value):
    if not isinstance(value, str) or len(value) > 2000:
        raise ValueError('请输入有效的文件夹路径')
    value = value.strip().strip('"')
    if not value:
        return ''
    path = Path(value)
    if not path.is_absolute():
        raise ValueError('请填写完整的文件夹路径')
    result = path.resolve(strict=True)
    if not result.is_dir():
        raise ValueError('此路径不是文件夹')
    return str(result)


def default_source(known_originals):
    if not known_originals or not known_originals.is_dir():
        return dict(originals='', previews='', thumbnails='')
    siblings = known_originals.parent
    return {
        'originals': str(known_originals),
        **{name: str(siblings / name) if (siblings / name).is_dir() else ''
           for name in ('previews', 'thumbnails')},
    }


def conditions(query, fields):
    checks, values = [], []
    for term in filter(None, map(search_term, re.split('[,，]', query[:500]))):
        exclude = term.startswith('-')
        word = term[1:].strip() if exclude else term
        if not word:
            continue
        keyword = ALIASES.get(word, word)
        checks.append(('NOT ' if exclude else '') + f'(instr(fold({fields}), ?) > 0 OR instr(fold({fields}), ?) > 0)')
        values.extend((word, keyword))
    return checks, values


def where(clauses):
    return ' WHERE ' + ' AND '.join(clauses) if clauses else ''


def assign_model_ids(connection, style=None, *, legacy=False):
    """Only a second model needs an alias. Keep exact hashes and ordinals intact."""
    rows = connection.execute('''
        SELECT n.style, n.version FROM style_numbers n
        LEFT JOIN style_aliases a USING(style, version)
        WHERE a.entry IS NULL AND (? IS NULL OR n.style=?)
        AND EXISTS (SELECT 1 FROM style_numbers first
                    WHERE first.style=n.style AND first.rowid<n.rowid)
        ''', (style, style)).fetchall()
    for original, version in rows:
        entry = uuid4().hex + uuid4().hex
        connection.execute('INSERT INTO style_aliases VALUES (?,?,?)', (original, version, entry))
        if legacy:
            # Previous releases shared edit/trash state across models.
            connection.execute('''INSERT INTO edits
                SELECT kind, ?, title, notes, favorite, cover FROM edits WHERE kind='style' AND key=?''',
                (entry, original))
            connection.execute('''INSERT INTO trash
                SELECT kind, ?, removed FROM trash WHERE kind='style' AND key=?''', (entry, original))


def repair_artist_numbers(connection):
    """One-time, index-only repair. Never replace an existing recipe or rescan media."""
    flag = 'artist_numeric_suffix_v1'
    if connection.execute('SELECT 1 FROM preferences WHERE name=?', (flag,)).fetchone():
        return False
    rows = connection.execute('''SELECT digest, positive FROM assets
        WHERE tool='NovelAI' AND style_key='' AND positive LIKE '%artist:%' AND instr(positive,'::')>0''').fetchall()
    for digest, positive in rows:
        key, expression = extract_artists(positive)
        if key:
            connection.execute("UPDATE assets SET style_key=?,artist_text=? WHERE digest=? AND style_key=''",
                               (key, expression, digest))
    connection.execute('INSERT INTO preferences VALUES (?,?)', (flag, '1'))
    return True


class Catalog:
    def __init__(self, location, known_originals=None, *, fixed_source=None, source_marker=''):
        self.location = location
        self.fixed_source = fixed_source
        self.source_marker = source_marker
        self.location.parent.mkdir(parents=True, exist_ok=True)
        self.default = default_source(known_originals)
        self.lock = threading.Lock()
        self.style_lock = threading.Lock()
        self.style_cache = None
        self.progress = {'phase': 'idle'}
        with self.db() as connection:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.executescript(SCHEMA)
            connection.execute('BEGIN IMMEDIATE')
            legacy = repair_artist_numbers(connection)
            connection.execute(NUMBER_UNNAMED_STYLES)
            assign_model_ids(connection, legacy=legacy)

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.location, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.create_function('fold', 1, search_term, deterministic=True)
        connection.create_function('nai_version', 2, nai_version, deterministic=True)
        connection.create_function('style_name', 2, style_name, deterministic=True)
        connection.execute('PRAGMA foreign_keys=ON')
        try:
            with connection:
                yield connection
        finally:
            if connection.total_changes:
                with self.style_lock:
                    self.style_cache = None
            connection.close()

    def get_source(self, connection):
        if self.fixed_source is not None:
            return self.fixed_source.copy()
        value = connection.execute("SELECT value FROM preferences WHERE name='source'").fetchone()
        return json.loads(value['value']) if value else self.default.copy()

    def source(self):
        with self.db() as connection:
            return self.get_source(connection)

    def source_available(self, root):
        return bool(root and Path(root).is_dir() and (
            not self.source_marker or (Path(root) / self.source_marker).is_file()
        ))

    def save_source(self, data):
        if self.fixed_source is not None:
            raise PermissionError('这个实例的图片目录由部署配置管理')
        with self.lock:
            if self.progress['phase'] == 'running':
                raise RuntimeError('请等这趟扫描结束后再修改图片目录')
            source = {name: local_dir(data.get(name, '')) for name in self.default}
            if not source['originals']:
                raise ValueError('请填写原图目录')
            with self.db() as connection:
                connection.execute("INSERT OR REPLACE INTO preferences VALUES ('source', ?)",
                                   (json.dumps(source, ensure_ascii=False),))
            self.progress = {'phase': 'idle'}
            return source

    def state(self):
        with self.lock:
            progress = self.progress.copy()
        with self.db() as connection:
            source = self.get_source(connection)
            root = source['originals']
            result = connection.execute(LIBRARY + '''
                SELECT COUNT(*) AS images,
                       COALESCE(SUM(has_prompt),0) AS with_prompt,
                       COALESCE(SUM(1-present),0) AS unavailable FROM library WHERE image_removed IS NULL
                ''', (root,)).fetchone()
            counts = dict(result, styles=len(self._style_index(connection).groups))
        return {'source': source, 'progress': progress, 'models': list(NAI_VERSIONS), 'counts': counts,
                'gallery_page_sizes': GALLERY_PAGE_SIZES, 'source_available': self.source_available(root),
                'source_locked': self.fixed_source is not None}

    def start_scan(self):
        with self.lock:
            if self.progress['phase'] == 'running':
                return self.progress.copy()
            root = self.source()['originals']
            if not self.source_available(root):
                raise ValueError('原图目录不可用，请检查图片目录或磁盘挂载')
            self.progress = dict(phase='running', seen=0, added=0, indexed=0, skipped=0, failed=0, missing=0)
            threading.Thread(target=self.scan, args=(root,), name='grimoire-scan', daemon=True).start()
            return self.progress.copy()

    def scan(self, root):
        base = Path(root)
        counters = dict(seen=0, added=0, indexed=0, skipped=0, failed=0, missing=0)
        seen = set()

        def report(phase, **extra):
            with self.lock:
                self.progress = {'phase': phase, **counters, **extra}

        def walk_error(exc):
            raise exc

        try:
            status = base.stat()
            with self.db() as connection:
                cached = {r['name']: r for r in connection.execute(
                    'SELECT * FROM files WHERE root=?', (root,))}
                known = {r['digest'] for r in connection.execute(
                    'SELECT DISTINCT digest FROM files WHERE root=?', (root,))}
                for current, dirs, names in os.walk(base, followlinks=False, onerror=walk_error):
                    folder = Path(current)
                    dirs[:] = [name for name in dirs if not name.startswith('.') and
                               not (folder / name).is_symlink() and not (folder / name).is_junction()]
                    for name in names:
                        path = folder / name
                        if name.startswith('.') or path.suffix.lower() not in EXTENSIONS or path.is_symlink():
                            continue
                        relative = path.relative_to(base).as_posix()
                        seen.add(relative)
                        counters['seen'] += 1
                        old = cached.get(relative)
                        try:
                            before = path.stat()
                            if old and old['present'] and (old['mtime'], old['size']) == (before.st_mtime_ns, before.st_size):
                                counters['skipped'] += 1
                                continue
                            if not path.is_file() or before.st_size > MAX_BYTES:
                                raise ValueError('Unsupported file')
                            asset = inspect(path)
                            after = path.stat()
                            if (before.st_mtime_ns, before.st_size, before.st_ino) != (after.st_mtime_ns, after.st_size, after.st_ino):
                                raise ValueError('Source changed while reading')
                        except (OSError, ValueError, OverflowError, TypeError, SyntaxError,
                                Image.DecompressionBombWarning, Image.DecompressionBombError):
                            counters['failed'] += 1
                            if old:
                                with connection:
                                    connection.execute('UPDATE files SET present=0 WHERE root=? AND name=?', (root, relative))
                        else:
                            digest = asset['digest']
                            columns = ','.join(asset)
                            placeholders = ','.join('?' for _ in asset)
                            with connection:
                                connection.execute(f'INSERT OR IGNORE INTO assets ({columns}) VALUES ({placeholders})', tuple(asset.values()))
                                if asset['style_key']:
                                    version = nai_version(asset['model'], asset['tool'])
                                    numbered = connection.execute('''
                                        INSERT OR IGNORE INTO style_numbers (style, version, ordinal)
                                        SELECT ?, ?, COALESCE(MAX(ordinal), 0) + 1 FROM style_numbers WHERE version=?
                                        ''', (asset['style_key'], version, version))
                                    if numbered.rowcount:
                                        assign_model_ids(connection, asset['style_key'])
                                connection.execute('INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,1)',
                                                   (root, relative, digest, after.st_size, after.st_mtime_ns))
                            counters['added'] += digest not in known
                            counters['indexed'] += 1
                            known.add(digest)
                        report('running')

                current = base.stat()
                if (status.st_dev, status.st_ino) != (current.st_dev, current.st_ino) or not self.source_available(root):
                    raise OSError('Source changed during scan')
                missing = [(root, name) for name, item in cached.items() if name not in seen and item['present']]
                with connection:
                    connection.executemany('UPDATE files SET present=0 WHERE root=? AND name=?', missing)
                counters['missing'] = len(missing)
        except (OSError, sqlite3.Error):
            report('error', message='扫描中断。请检查图片目录或磁盘是否可用，再试一次。')
        except Exception:
            report('error', message='扫描中断。已完成的索引已保存，可再次扫描。')
            raise
        else:
            report('done')

    def images(self, query='', model='', mode='', page=1, style='', in_trash=False, page_size=PAGE_SIZE):
        if style or in_trash or page_size not in GALLERY_PAGE_SIZES:
            page_size = PAGE_SIZE
        with self.db() as connection:
            args = [self.get_source(connection)['originals']]
            clauses, terms = conditions(query, "positive||' '||negative||' '||characters||' '||model||' '||artist_text||' '||COALESCE(e.title,'')||' '||COALESCE(e.notes,'')")
            clauses.append('image_removed IS NOT NULL' if in_trash else 'image_removed IS NULL')
            args.extend(terms)
            if model:
                clauses.append('model_version=?' if model in NAI_VERSIONS else 'model=?')
                args.append(model)
            if mode == 'favorite':
                clauses.append('e.favorite=1')
            if mode == 'pending':
                clauses.append('has_prompt=0')
            if style:
                clauses.append('style_id=?')
                args.append(style)
            body = " FROM library LEFT JOIN edits e ON e.kind='image' AND e.key=digest" + where(clauses)
            count = connection.execute(LIBRARY + 'SELECT COUNT(*)' + body, args).fetchone()[0]
            page = min(page, max(1, (count + page_size - 1) // page_size))
            order = 'image_removed DESC, digest' if in_trash else ORDER
            rows = connection.execute(LIBRARY + f'''SELECT {CARD}, COALESCE(e.title,'') AS title,
                COALESCE(e.favorite,0) AS favorite''' + body + f' ORDER BY {order} LIMIT ? OFFSET ?',
                (*args, page_size, (page - 1) * page_size))
            return self.page(rows, count, page, page_size)

    def _style_rows(self, connection, root, *, trash=False):
        visible = 'style_removed IS NOT NULL' if trash else 'image_removed IS NULL AND style_removed IS NULL'
        # Only one recipe and one cover per exact version leave SQLite.
        return connection.execute(LIBRARY + f'''
            , ranked AS (
                SELECT style_id, digest, present, changed, style_removed, model_version,
                       ROW_NUMBER() OVER (PARTITION BY style_id ORDER BY {COVER_ORDER}) AS rank,
                       COUNT(*) OVER (PARTITION BY style_id) AS matches,
                       MAX(changed) OVER (PARTITION BY style_id) AS last_seen
                FROM library LEFT JOIN edits e ON e.kind='style' AND e.key=style_id
                WHERE style_key!='' AND {visible}
            )
            SELECT digest, model, model_version, tool, width, height, present, changed, style_id AS style_key,
                   artist_text, style_removed, positive, assets.style_key AS original_key,
                   COALESCE(e.cover,'') AS pinned, n.ordinal AS style_ordinal,
                   style_name(model_version,n.ordinal) AS default_title, g.cluster,
                   COALESCE(e.title,'') AS title, COALESCE(e.notes,'') AS notes, COALESCE(e.favorite,0) AS favorite,
                   matches, matches AS model_matches, last_seen
            FROM ranked JOIN assets USING(digest)
            LEFT JOIN edits e ON e.kind='style' AND e.key=style_id
            LEFT JOIN style_numbers n ON n.style=assets.style_key AND n.version=model_version
            LEFT JOIN style_groups g ON g.entry=style_id
            WHERE rank=1 ORDER BY style_removed DESC, model_version, n.ordinal, style_id
            ''', (root,))

    def _style_index(self, connection):
        root = self.get_source(connection)['originals']
        with self.style_lock:
            if self.style_cache is None or self.style_cache[0] != root:
                self.style_cache = root, StyleIndex(self._style_rows(connection, root))
            return self.style_cache[1]

    def styles(self, query='', model='', mode='', page=1, style='', in_trash=False):
        with self.db() as connection:
            if in_trash:
                root = self.get_source(connection)['originals']
                rows = [{k: r[k] for k in ('style_key', 'digest', 'present', 'title', 'default_title', 'artist_text')}
                        for r in self._style_rows(connection, root, trash=True)]
            else:
                index = self._style_index(connection)
                if style:
                    result = index.detail(style, model)
                    return dict(result, items=[result['entry']], total=1, page=1, page_size=PAGE_SIZE)
                rows = list(index.select(query, model, mode, ALIASES))
        count = len(rows)
        page = min(page, max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE))
        return self.page(rows[(page - 1) * PAGE_SIZE:page * PAGE_SIZE], count, page)

    def change_group(self, action, key, other=None):
        if action not in ('merge', 'split', 'auto') or not isinstance(key, str) or not KEY.fullmatch(key):
            raise ValueError('画师串操作无效')
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            index = self._style_index(connection)
            if key not in index.rows:
                raise LookupError('画师串未入典')
            group = index.group_of[key]
            if action == 'auto':
                connection.executemany('DELETE FROM style_groups WHERE entry=?', [(k,) for k in group])
            else:
                if action == 'merge':
                    if (not isinstance(other, str) or other not in index.rows
                            or index.group_of[other][0] not in index.related.get(group[0], {})):
                        raise ValueError('请选择另一组同模型的相似画师串')
                    members = group + index.group_of[other]
                else:
                    if len(group) == 1:
                        raise ValueError('这条画师串已经单独展示')
                    members = (key,)
                cluster = uuid4().hex
                connection.executemany('INSERT OR REPLACE INTO style_groups VALUES (?,?)',
                                       [(k, cluster) for k in members])
        return {'ok': True}

    @staticmethod
    def page(rows, count, page, page_size=PAGE_SIZE):
        return {'items': list(map(dict, rows)), 'total': count, 'page': page, 'page_size': page_size}

    def image(self, digest):
        with self.db() as connection:
            row = connection.execute(LIBRARY + '''
                SELECT library.*, COALESCE(e.title,'') AS title, COALESCE(e.notes,'') AS notes,
                       COALESCE(e.favorite,0) AS favorite
                FROM library LEFT JOIN edits e ON e.kind='image' AND e.key=digest
                WHERE digest=? AND image_removed IS NULL
                ''', (self.get_source(connection)['originals'], digest)).fetchone()
        if not row:
            raise LookupError('图片未入典')
        result = dict(row)
        result['style_key'] = result.pop('style_id')
        for field in ('characters', 'parameters'):
            result[field] = json.loads(result[field])
        return result

    def set_trash(self, kind, key, trashed):
        if kind not in ('image', 'style') or not isinstance(key, str) or not KEY.fullmatch(key):
            raise ValueError('词条标识无效')
        if type(trashed) is not bool:
            raise ValueError('请选择删除或恢复')
        field = 'digest' if kind == 'image' else 'style_id'
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            root = self.get_source(connection)['originals']
            if not connection.execute(LIBRARY + f'SELECT 1 FROM library WHERE {field}=? LIMIT 1', (root, key)).fetchone():
                raise LookupError('词条未入典')
            if trashed:
                connection.execute('INSERT OR IGNORE INTO trash VALUES (?,?,?)', (kind, key, time.time_ns()))
            else:
                connection.execute('DELETE FROM trash WHERE kind=? AND key=?', (kind, key))
        return {'trashed': trashed}

    def update_edit(self, kind, key, values):
        if kind not in ('image', 'style') or not KEY.fullmatch(key):
            raise ValueError('词条标识无效')
        with self.db() as connection:
            root = self.get_source(connection)['originals']
            field = 'digest' if kind == 'image' else 'style_id'
            if not connection.execute(LIBRARY + f'SELECT 1 FROM library WHERE {field}=? LIMIT 1', (root, key)).fetchone():
                raise LookupError('词条未入典')
            current = connection.execute('SELECT * FROM edits WHERE kind=? AND key=?', (kind, key)).fetchone()
            edit = dict(current) if current else dict(title='', notes='', favorite=0, cover='')
            for name, limit in (('title', 100), ('notes', 4000)):
                if name in values:
                    if not isinstance(values[name], str):
                        raise ValueError('请输入文字')
                    edit[name] = values[name].strip()[:limit]
            if 'favorite' in values:
                edit['favorite'] = int(bool(values['favorite']))
            if 'cover' in values and kind == 'style':
                cover = values['cover']
                if not isinstance(cover, str) or (cover and (not KEY.fullmatch(cover) or not connection.execute(
                    LIBRARY + 'SELECT 1 FROM library WHERE digest=? AND style_id=? AND present=1 AND image_removed IS NULL',
                    (root, cover, key)
                ).fetchone())):
                    raise ValueError('这张图片暂时无法设为封面')
                edit['cover'] = cover
            connection.execute('INSERT OR REPLACE INTO edits VALUES (?,?,?,?,?,?)',
                               (kind, key, edit['title'], edit['notes'], edit['favorite'], edit['cover']))
            return {name: edit[name] for name in ('title', 'notes', 'favorite', 'cover')}

    def paths(self, digest):
        with self.db() as connection:
            sources = self.get_source(connection)
            root = sources['originals']
            rows = connection.execute('''
                SELECT name, mtime, size FROM files WHERE root=? AND digest=? AND present=1 ORDER BY name
                ''', (root, digest)).fetchall()
        base = Path(root)
        for row in rows:
            candidate = base / row['name']
            try:
                actual = candidate.resolve(strict=True)
                stat = actual.stat()
                if actual == candidate and actual.is_relative_to(base) and actual.is_file() and (
                        row['mtime'], row['size']) == (stat.st_mtime_ns, stat.st_size):
                    return sources, actual
            except OSError:
                continue
        raise LookupError('原图暂不可用，请检查目录或重新扫描')
