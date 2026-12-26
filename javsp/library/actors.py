"""演员中心数据与批量更名预览（C08）。

- 稳定 actor_id 由规范身份生成；同名但不同来源/证据不会自动合并，别名允许歧义。
- 从既有别名表、中文词典、作品元数据与人工补充记录导入，建立演员、别名、头像、
  credits（作品关系）与锁定标记。
- 显示名修改只影响选中的关系与 NFO，不自动改目录名；目录改名单独预览并明确确认。
- 修改通过计划记录备份与前后状态，可撤销并保持锁定值/关系一致。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
import unicodedata
from pathlib import Path

from javsp.core import plan as plan_mod
from javsp.library.fileid import normalize_path, sha256_file
from javsp.library.index import list_items
from javsp.nfo import _atomic_write_text, parse_nfo_text
from lxml import etree

logger = logging.getLogger('javsp.library.actors')

_NFO_XML_DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>'


class ActorRegistryError(RuntimeError):
    pass


class ActorNotFoundError(ActorRegistryError):
    pass


class ActorRenameConflictError(ActorRegistryError):
    pass


def _now(clock=None):
    if clock is None:
        return int(time.time())
    return int(clock()) if callable(clock) else int(clock)


def normalize_actor_name(name) -> str:
    if name is None:
        return ''
    text = unicodedata.normalize('NFKC', str(name)).strip()
    return re.sub(r'\s+', ' ', text).casefold()


def actor_id_for(name, discriminator='') -> str:
    norm = normalize_actor_name(name)
    raw = f'{norm}|{discriminator or ""}'
    return 'ac-' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]


def _data_path(name):
    return Path(__file__).resolve().parents[2] / 'data' / name


def _load_json_data(name):
    path = _data_path(name)
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return {}


def load_alias_groups(extra_alias_groups=None):
    """返回 alias -> set(fixed_names) 与 fixed -> aliases 的索引。"""
    raw = {}
    builtin = _load_json_data('actress_alias.json')
    if isinstance(builtin, dict):
        for fixed, aliases in builtin.items():
            raw[str(fixed)] = [str(a) for a in (aliases or []) if str(a).strip()]
    for fixed, aliases in (extra_alias_groups or {}).items():
        raw.setdefault(str(fixed), [])
        for alias in aliases or []:
            if str(alias).strip() and str(alias) not in raw[str(fixed)]:
                raw[str(fixed)].append(str(alias))
    alias_to_fixed = {}
    for fixed, aliases in raw.items():
        all_names = set(aliases or []) | {fixed}
        for alias in all_names:
            alias_to_fixed.setdefault(normalize_actor_name(alias), set()).add(fixed)
    return raw, alias_to_fixed


def load_curated_zh(extra_zh=None):
    data = {}
    builtin = _load_json_data('actress_zh_extra.json')
    if isinstance(builtin, dict):
        data.update({str(k): str(v) for k, v in builtin.items() if str(k).strip() and str(v).strip()})
    for key, value in (extra_zh or {}).items():
        if str(key).strip() and str(value).strip():
            data[str(key)] = str(value)
    return data


def _row_actor(row):
    item = dict(row)
    item['locked'] = bool(item.get('locked'))
    return item


def get_actor(db, actor_id):
    row = db.connection().execute('SELECT * FROM actors WHERE actor_id = ?', (actor_id,)).fetchone()
    return _row_actor(row) if row is not None else None


def list_actor_aliases(db, actor_id=None):
    conn = db.connection()
    if actor_id is None:
        rows = conn.execute('SELECT * FROM actor_aliases ORDER BY actor_id, alias').fetchall()
    else:
        rows = conn.execute(
            'SELECT * FROM actor_aliases WHERE actor_id = ? ORDER BY alias', (actor_id,)).fetchall()
    return [dict(row) for row in rows]


def list_credits(db, actor_id=None, item_id=None):
    sql = 'SELECT * FROM credits'
    clauses = []
    params = []
    if actor_id is not None:
        clauses.append('actor_id = ?')
        params.append(actor_id)
    if item_id is not None:
        clauses.append('item_id = ?')
        params.append(item_id)
    if clauses:
        sql += ' WHERE ' + ' AND '.join(clauses)
    sql += ' ORDER BY item_id, position, actor_id'
    result = []
    for row in db.connection().execute(sql, params).fetchall():
        item = dict(row)
        item['locked'] = bool(item.get('locked'))
        result.append(item)
    return result


def list_actors(db, include_aliases=True, include_credits=True):
    rows = db.connection().execute(
        'SELECT * FROM actors ORDER BY display_name, actor_id').fetchall()
    result = []
    for row in rows:
        item = _row_actor(row)
        if include_aliases:
            item['aliases'] = list_actor_aliases(db, item['actor_id'])
        if include_credits:
            item['credits'] = list_credits(db, actor_id=item['actor_id'])
        result.append(item)
    return result


def _actor_exists(conn, actor_id):
    return conn.execute('SELECT 1 FROM actors WHERE actor_id = ?', (actor_id,)).fetchone() is not None


def _insert_aliases(conn, actor_id, aliases, now, source='import'):
    for alias in aliases or []:
        alias_text = str(alias).strip()
        if not alias_text:
            continue
        norm = normalize_actor_name(alias_text)
        if not norm:
            continue
        alias_id = 'al-' + hashlib.sha256(
            f'{actor_id}|{norm}|{alias_text}'.encode('utf-8')).hexdigest()[:16]
        conn.execute(
            'INSERT OR IGNORE INTO actor_aliases '
            '(alias_id, actor_id, alias, normalized_alias, source, created_at) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (alias_id, actor_id, alias_text, norm, source, now))


def _find_actor_candidates(conn, name):
    norm = normalize_actor_name(name)
    if not norm:
        return []
    rows = conn.execute(
        'SELECT DISTINCT a.* FROM actors a '
        'LEFT JOIN actor_aliases al ON al.actor_id = a.actor_id '
        'WHERE lower(a.display_name) = ? OR lower(COALESCE(a.original_name, \'\')) = ? '
        'OR al.normalized_alias = ? ORDER BY a.created_at, a.actor_id',
        (norm, norm, norm)).fetchall()
    return [_row_actor(row) for row in rows]


def create_actor(db, name, *, display_name=None, original_name=None, thumb_url=None,
                 aliases=None, locked=False, source='manual', discriminator=None,
                 clock=None):
    """显式创建演员；可按 discriminator 保留同名不同人。"""
    now = _now(clock)
    display = str(display_name or name or '').strip()
    original = str(original_name or name or '').strip()
    if not display and not original:
        raise ActorRegistryError('演员名不能为空')
    discriminator = '' if discriminator is None else str(discriminator)
    actor_id = actor_id_for(original or display, discriminator)
    with db.write() as conn:
        existing = _actor_exists(conn, actor_id)
        if not existing:
            conn.execute(
                'INSERT INTO actors (actor_id, display_name, original_name, thumb_url, '
                'locked, source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (actor_id, display, original, thumb_url, 1 if locked else 0, source, now, now))
            alias_values = list(aliases or [])
            if original:
                alias_values.append(original)
            if display:
                alias_values.append(display)
            _insert_aliases(conn, actor_id, alias_values, now, source=source)
        else:
            if locked:
                conn.execute('UPDATE actors SET locked = 1, updated_at = ? WHERE actor_id = ?',
                             (now, actor_id))
            if thumb_url:
                conn.execute(
                    'UPDATE actors SET thumb_url = COALESCE(NULLIF(thumb_url, \'\'), ?), '
                    'updated_at = ? WHERE actor_id = ?', (thumb_url, now, actor_id))
    return get_actor(db, actor_id)


def _ensure_actor_in_conn(conn, name, *, thumb_url=None, aliases=None, zh_map=None,
                          alias_to_fixed=None, source='import', now=None):
    """导入时按证据查找或创建演员；歧义别名不自动合并。"""
    now = now or _now()
    name_text = str(name or '').strip()
    if not name_text:
        return None
    candidates = _find_actor_candidates(conn, name_text)
    if len(candidates) > 1 and thumb_url:
        same_thumb = [c for c in candidates if c.get('thumb_url') == thumb_url]
        if len(same_thumb) == 1:
            return same_thumb[0]['actor_id']
    if len(candidates) == 1:
        actor = candidates[0]
        if thumb_url and not actor.get('thumb_url') and not actor.get('locked'):
            conn.execute(
                'UPDATE actors SET thumb_url = ?, updated_at = ? WHERE actor_id = ?',
                (thumb_url, now, actor['actor_id']))
        if aliases:
            _insert_aliases(conn, actor['actor_id'], aliases, now, source=source)
        return actor['actor_id']
    # 0 个候选，或多个歧义候选：新建独立演员（不合并同名不同人）
    display = (zh_map or {}).get(name_text, name_text)
    aliases_all = set(aliases or [])
    if name_text:
        aliases_all.add(name_text)
    if display:
        aliases_all.add(display)
    discriminator = ''
    if len(candidates) > 1 or candidates:
        discriminator = hashlib.sha256(
            f'{thumb_url or ""}|{source}|{len(candidates)}'.encode('utf-8')).hexdigest()[:8]
        source = source if source != 'import' else 'ambiguous'
    actor_id = actor_id_for(name_text, discriminator)
    if _actor_exists(conn, actor_id):
        return actor_id
    conn.execute(
        'INSERT INTO actors (actor_id, display_name, original_name, thumb_url, locked, '
        'source, created_at, updated_at) VALUES (?, ?, ?, ?, 0, ?, ?, ?)',
        (actor_id, display, name_text, thumb_url, source, now, now))
    _insert_aliases(conn, actor_id, aliases_all, now, source=source)
    return actor_id


def import_actor_records(db, records, *, alias_groups=None, zh_map=None, clock=None,
                         source='import'):
    """导入人工/外部演员记录列表并建立作品关系（无作品时仅建演员与别名）。

    record 字段：item_id(可选)、name、display_name(可选)、original_name(可选)、
    thumb_url(可选)、aliases(可选)、position(可选)、role(默认 actress)、locked(可选)。
    """
    now = _now(clock)
    raw_groups, alias_to_fixed = load_alias_groups(alias_groups)
    curated = load_curated_zh(zh_map)
    written = []
    with db.write() as conn:
        for record in records or []:
            if not isinstance(record, dict):
                continue
            raw_name = str(record.get('name') or record.get('original_name') or '').strip()
            if not raw_name:
                continue
            fixed_set = alias_to_fixed.get(normalize_actor_name(raw_name), set())
            aliases = set(record.get('aliases') or [])
            if fixed_set:
                for fixed in fixed_set:
                    aliases.update(raw_groups.get(fixed, []))
                    aliases.add(fixed)
            thumb = record.get('thumb_url')
            actor_id = _ensure_actor_in_conn(
                conn, raw_name, thumb_url=thumb, aliases=aliases, zh_map=curated,
                alias_to_fixed=alias_to_fixed, source=source, now=now)
            if not actor_id:
                continue
            if record.get('display_name') or record.get('original_name') or record.get('locked'):
                # 显式记录可补充显示名/原名，不覆盖已锁定值
                row = conn.execute('SELECT * FROM actors WHERE actor_id = ?', (actor_id,)).fetchone()
                if row is not None and not row['locked']:
                    updates = {}
                    if record.get('display_name'):
                        updates['display_name'] = str(record['display_name']).strip()
                    if record.get('original_name'):
                        updates['original_name'] = str(record['original_name']).strip()
                    if record.get('locked'):
                        updates['locked'] = 1
                    if record.get('thumb_url'):
                        updates['thumb_url'] = record['thumb_url']
                    if updates:
                        sets = ', '.join(f'{k} = ?' for k in updates)
                        conn.execute(
                            f'UPDATE actors SET {sets}, updated_at = ? WHERE actor_id = ?',
                            (*updates.values(), now, actor_id))
            item_id = record.get('item_id')
            if item_id:
                position = int(record.get('position', 0) or 0)
                role = str(record.get('role') or 'actress')
                actor_row = conn.execute(
                    'SELECT * FROM actors WHERE actor_id = ?', (actor_id,)).fetchone()
                display = actor_row['display_name'] if actor_row else raw_name
                existing = conn.execute(
                    'SELECT * FROM credits WHERE item_id = ? AND actor_id = ? AND role = ?',
                    (item_id, actor_id, role)).fetchone()
                if existing is not None and existing['locked']:
                    display = existing['display_name_snapshot'] or display
                conn.execute(
                    'INSERT INTO credits (item_id, actor_id, role, position, '
                    'display_name_snapshot, locked, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) '
                    'ON CONFLICT(item_id, actor_id, role) DO UPDATE SET '
                    'position = excluded.position, '
                    'display_name_snapshot = CASE WHEN credits.locked = 1 '
                    'THEN credits.display_name_snapshot ELSE excluded.display_name_snapshot END, '
                    'updated_at = excluded.updated_at',
                    (item_id, actor_id, role, position, display,
                     1 if record.get('locked') else 0, now))
            written.append(actor_id)
    return written


def import_actor_registry(db, root=None, cfg=None, *, items=None, alias_groups=None,
                          zh_map=None, clock=None):
    """从索引条目与别名/中文词典导入演员中心数据。"""
    now = _now(clock)
    if items is None:
        items = list_items(db, root=root) if root else list_items(db)
    records = []
    for item in items:
        metadata = item.get('metadata') or {}
        actress = metadata.get('actress') or []
        if isinstance(actress, str):
            actress = [actress]
        pics = metadata.get('actress_pics') or {}
        if not isinstance(pics, dict):
            pics = {}
        for position, name in enumerate(actress):
            if not str(name).strip():
                continue
            records.append({
                'item_id': item.get('item_id'),
                'name': str(name),
                'thumb_url': pics.get(name),
                'position': position,
                'role': 'actress',
            })
    return import_actor_records(
        db, records, alias_groups=alias_groups, zh_map=zh_map, clock=now, source='library')


def set_actor_lock(db, actor_id, locked=True, now=None):
    now = _now(now)
    with db.write() as conn:
        cur = conn.execute(
            'UPDATE actors SET locked = ?, updated_at = ? WHERE actor_id = ?',
            (1 if locked else 0, now, actor_id))
        if cur.rowcount == 0:
            raise ActorNotFoundError(f'演员不存在: {actor_id}')
    return get_actor(db, actor_id)


def set_credit_lock(db, item_id, actor_id, locked=True, role='actress', now=None):
    now = _now(now)
    with db.write() as conn:
        cur = conn.execute(
            'UPDATE credits SET locked = ?, updated_at = ? '
            'WHERE item_id = ? AND actor_id = ? AND role = ?',
            (1 if locked else 0, now, item_id, actor_id, role))
        if cur.rowcount == 0:
            raise ActorRegistryError('作品关系不存在')
    return [c for c in list_credits(db, actor_id=actor_id, item_id=item_id) if c['role'] == role][0]


def preview_merge_actors(db, target_actor_id, source_actor_ids):
    target = get_actor(db, target_actor_id)
    sources = [get_actor(db, sid) for sid in source_actor_ids or []]
    missing = [sid for sid, actor in zip(source_actor_ids or [], sources) if actor is None]
    if target is None or missing:
        raise ActorNotFoundError(f'待合并演员不存在: target={target_actor_id}, missing={missing}')
    affected_items = set()
    collisions = []
    for source in sources:
        if source['actor_id'] == target_actor_id:
            continue
        for credit in list_credits(db, actor_id=source['actor_id']):
            affected_items.add(credit['item_id'])
            existing = db.connection().execute(
                'SELECT 1 FROM credits WHERE item_id = ? AND actor_id = ? AND role = ?',
                (credit['item_id'], target_actor_id, credit['role'])).fetchone()
            if existing is not None:
                collisions.append({'item_id': credit['item_id'], 'role': credit['role']})
    return {
        'ok': True,
        'target': target,
        'sources': [s for s in sources if s and s['actor_id'] != target_actor_id],
        'affected_items': sorted(affected_items),
        'collisions': collisions,
        'requires_confirmation': True,
    }


def merge_actors(db, target_actor_id, source_actor_ids, *, confirm=False, now=None):
    """显式合并演员（需 confirm=True）；不自动合并，移动关系与别名后移除被合并记录。"""
    preview = preview_merge_actors(db, target_actor_id, source_actor_ids)
    if not confirm:
        preview['confirmed'] = False
        return preview
    now = _now(now)
    target = preview['target']
    source_ids = [s['actor_id'] for s in preview['sources']]
    with db.write() as conn:
        target_row = conn.execute(
            'SELECT * FROM actors WHERE actor_id = ?', (target_actor_id,)).fetchone()
        for source_id in source_ids:
            source_row = conn.execute(
                'SELECT * FROM actors WHERE actor_id = ?', (source_id,)).fetchone()
            if source_row is None:
                continue
            # 移动别名
            for alias in conn.execute(
                    'SELECT * FROM actor_aliases WHERE actor_id = ?', (source_id,)).fetchall():
                new_alias_id = 'al-' + hashlib.sha256(
                    f'{target_actor_id}|{alias["normalized_alias"]}|{alias["alias"]}'.encode('utf-8')
                ).hexdigest()[:16]
                conn.execute(
                    'INSERT OR IGNORE INTO actor_aliases (alias_id, actor_id, alias, '
                    'normalized_alias, source, created_at) VALUES (?, ?, ?, ?, ?, ?)',
                    (new_alias_id, target_actor_id, alias['alias'], alias['normalized_alias'],
                     'merge:' + source_id, now))
            for credit in conn.execute(
                    'SELECT * FROM credits WHERE actor_id = ?', (source_id,)).fetchall():
                existing = conn.execute(
                    'SELECT * FROM credits WHERE item_id = ? AND actor_id = ? AND role = ?',
                    (credit['item_id'], target_actor_id, credit['role'])).fetchone()
                if existing is None:
                    conn.execute(
                        'UPDATE credits SET actor_id = ?, updated_at = ? '
                        'WHERE item_id = ? AND actor_id = ? AND role = ?',
                        (target_actor_id, now, credit['item_id'], source_id, credit['role']))
                else:
                    # 已存在同一作品关系：保留锁定/较早位置
                    conn.execute(
                        'UPDATE credits SET position = MIN(position, ?), '
                        'locked = MAX(locked, ?), updated_at = ? '
                        'WHERE item_id = ? AND actor_id = ? AND role = ?',
                        (credit['position'], credit['locked'], now,
                         credit['item_id'], target_actor_id, credit['role']))
            if not target_row['thumb_url'] and source_row['thumb_url']:
                conn.execute('UPDATE actors SET thumb_url = ? WHERE actor_id = ?',
                             (source_row['thumb_url'], target_actor_id))
            conn.execute('DELETE FROM actors WHERE actor_id = ?', (source_id,))
    preview['confirmed'] = True
    preview['target'] = get_actor(db, target_actor_id)
    return preview


def split_actor(db, actor_id, item_ids, *, new_name=None, new_display_name=None,
                confirm=False, now=None):
    """将选中作品的 credits 拆到新演员；需 confirm=True 才写入。"""
    actor = get_actor(db, actor_id)
    if actor is None:
        raise ActorNotFoundError(f'演员不存在: {actor_id}')
    item_ids = [str(i) for i in (item_ids or [])]
    could_move = [c for c in list_credits(db, actor_id=actor_id) if c['item_id'] in item_ids]
    affected_items = sorted({c['item_id'] for c in could_move})
    preview = {
        'ok': True,
        'source': actor,
        'item_ids': affected_items,
        'credits': could_move,
        'new_name': new_name or actor['display_name'],
        'requires_confirmation': True,
        'confirmed': False,
    }
    if not confirm:
        return preview
    now = _now(now)
    split_identity = new_name or actor['original_name'] or actor['display_name']
    new_actor_id = actor_id_for(split_identity, f'split|{actor_id}|{",".join(affected_items)}')
    with db.write() as conn:
        conn.execute(
            'INSERT OR IGNORE INTO actors (actor_id, display_name, original_name, thumb_url, '
            'locked, source, created_at, updated_at) VALUES (?, ?, ?, ?, 0, ?, ?, ?)',
            (new_actor_id, new_display_name or new_name or actor['display_name'],
             split_identity, actor.get('thumb_url'), f'split:{actor_id}', now, now))
        _insert_aliases(conn, new_actor_id,
                        [new_name, new_display_name, split_identity], now, source='split')
        for credit in could_move:
            if credit.get('locked'):
                # 锁定关系不静默迁移，留待明确处理
                continue
            conn.execute(
                'UPDATE credits SET actor_id = ?, updated_at = ? '
                'WHERE item_id = ? AND actor_id = ? AND role = ?',
                (new_actor_id, now, credit['item_id'], actor_id, credit['role']))
    preview['confirmed'] = True
    preview['new_actor'] = get_actor(db, new_actor_id)
    preview['new_actor_id'] = new_actor_id
    return preview


# ---------- 显示名修改（仅关系与 NFO），目录改名独立确认 ----------

def _replace_actor_name_in_nfo(nfo_path, old_name, new_name):
    """只替换匹配的 <actor><name> 文本，保留未知 XML 节点与其余内容。"""
    if not nfo_path or not os.path.isfile(nfo_path):
        return False
    try:
        original_text = Path(nfo_path).read_text(encoding='utf-8')
        root = parse_nfo_text(original_text)
    except Exception:
        return False
    changed = False
    for actor in root.findall('actor'):
        name_el = actor.find('name')
        if name_el is None:
            continue
        if (name_el.text or '').strip() == str(old_name).strip():
            name_el.text = str(new_name)
            changed = True
    if not changed:
        return False
    out = etree.tostring(root, encoding='unicode', pretty_print=True, doctype=_NFO_XML_DECL)
    etree.fromstring(out.encode('utf-8'))
    _atomic_write_text(nfo_path, out)
    return True


def preview_actor_display_rename(db, actor_id, new_display_name, item_ids=None):
    actor = get_actor(db, actor_id)
    if actor is None:
        raise ActorNotFoundError(f'演员不存在: {actor_id}')
    new_name = str(new_display_name or '').strip()
    if not new_name:
        raise ActorRegistryError('新显示名不能为空')
    credits = list_credits(db, actor_id=actor_id)
    if item_ids is not None:
        allowed = {str(i) for i in item_ids}
        credits = [c for c in credits if c['item_id'] in allowed]
    items_by_id = {item['item_id']: item for item in list_items(db)}
    affected = []
    nfo_updates = []
    for credit in credits:
        item = items_by_id.get(credit['item_id']) or {}
        nfo_path = item.get('nfo_file')
        affected.append({
            'item_id': credit['item_id'],
            'role': credit['role'],
            'old_display_name': credit.get('display_name_snapshot') or actor['display_name'],
            'new_display_name': new_name,
            'locked': bool(credit.get('locked')),
            'position': credit.get('position', 0),
        })
        if nfo_path:
            nfo_updates.append({
                'item_id': credit['item_id'],
                'nfo_file': normalize_path(nfo_path),
                'old_name': credit.get('display_name_snapshot') or actor['display_name'],
                'new_name': new_name,
            })
    return {
        'ok': True,
        'kind': 'actor_display_rename',
        'actor_id': actor_id,
        'old_display_name': actor['display_name'],
        'new_display_name': new_name,
        'affected_items': sorted({c['item_id'] for c in credits}),
        'credits': affected,
        'nfo_updates': nfo_updates,
        'directory_renames_required': False,
        'requires_confirmation': True,
    }


def rename_actor_display(db, actor_id, new_display_name, item_ids=None, *, apply=False,
                         state_dir=None, clock=None, nfo_updater=None):
    """预览/应用演员显示名修改；仅更新选中关系与 NFO，不自动改目录名。

    应用的变更写入 plans 表（kind='actor_rename'），并保存 NFO 前置备份供撤销。
    """
    now = _now(clock)
    preview = preview_actor_display_rename(db, actor_id, new_display_name, item_ids=item_ids)
    if not apply:
        preview['applied'] = False
        return preview
    plan_id = plan_mod.new_plan_id('ar')
    updates = preview['nfo_updates']
    state_path = Path(state_dir) if state_dir is not None else Path(db.path).parent
    backup_dir = state_path / 'backups' / 'actors' / plan_id
    nfo_records = []
    for index, update in enumerate(updates):
        path = update['nfo_file']
        backup_path = None
        before_sha = None
        if os.path.isfile(path):
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = str(backup_dir / f'{index:03d}_{os.path.basename(path)}')
            Path(backup_path).write_bytes(Path(path).read_bytes())
            before_sha = sha256_file(path)
        backup_sha = None
        if backup_path:
            backup_sha = sha256_file(backup_path)
        nfo_records.append({
            'item_id': update['item_id'],
            'nfo_file': path,
            'backup_path': backup_path,
            'before_sha256': before_sha,
            'backup_sha256': backup_sha,
            'old_name': update['old_name'],
            'new_name': update['new_name'],
            'index': index,
            'changed': False,
            'after_sha256': None,
        })
    plan = {
        'plan_id': plan_id,
        'kind': 'actor_rename',
        'root': '',
        'status': 'ready',
        'created_at': now,
        'updated_at': now,
        'actions': [],
        'summary': {'actor_id': actor_id, 'affected_items': len(preview['affected_items'])},
        'actor_rename': {
            'actor_id': actor_id,
            'old_display_name': preview['old_display_name'],
            'new_display_name': preview['new_display_name'],
            'credits': preview['credits'],
            'nfo': nfo_records,
        },
    }
    plan_mod.save_plan(db, plan, kind='actor_rename', now=now)
    old_name = preview['old_display_name']
    new_name = preview['new_display_name']
    try:
        with db.write() as conn:
            conn.execute(
                'UPDATE actors SET display_name = ?, updated_at = ? WHERE actor_id = ?',
                (new_name, now, actor_id))
            affected_pairs = {(c['item_id'], c['role']) for c in preview['credits']}
            for item_id, role in affected_pairs:
                conn.execute(
                    'UPDATE credits SET display_name_snapshot = ?, updated_at = ? '
                    'WHERE actor_id = ? AND item_id = ? AND role = ?',
                    (new_name, now, actor_id, item_id, role))
        for record in nfo_records:
            if nfo_updater is not None:
                changed = nfo_updater(record['nfo_file'], old_name, new_name)
            else:
                changed = _replace_actor_name_in_nfo(
                    record['nfo_file'], record['old_name'], new_name)
            record['changed'] = bool(changed)
            if os.path.isfile(record['nfo_file']):
                record['after_sha256'] = sha256_file(record['nfo_file'])
        plan['actor_rename']['nfo'] = nfo_records
        plan_mod.save_plan(db, plan, kind='actor_rename', now=now)
        plan_mod.update_plan_status(
            db, plan_id, 'applied',
            result={'ok': True, 'actor_id': actor_id, 'new_display_name': new_name,
                    'affected_items': preview['affected_items'],
                    'nfo_updated': sum(1 for r in nfo_records if r.get('changed'))},
            applied_at=now, now=now)
    except Exception:
        # 失败时尽量恢复已写 NFO 与演员状态
        for record in nfo_records:
            if record.get('backup_path') and os.path.isfile(record['backup_path']):
                try:
                    Path(record['nfo_file']).write_bytes(Path(record['backup_path']).read_bytes())
                except OSError:
                    pass
        with db.write() as conn:
            conn.execute('UPDATE actors SET display_name = ?, updated_at = ? WHERE actor_id = ?',
                         (old_name, now, actor_id))
            for credit in preview['credits']:
                conn.execute(
                    'UPDATE credits SET display_name_snapshot = ?, updated_at = ? '
                    'WHERE actor_id = ? AND item_id = ? AND role = ?',
                    (credit['old_display_name'], now, actor_id,
                     credit['item_id'], credit['role']))
        plan_mod.update_plan_status(db, plan_id, 'failed',
                                    result={'ok': False, 'actor_id': actor_id}, now=now)
        raise
    return {
        'ok': True,
        'applied': True,
        'plan_id': plan_id,
        'actor_id': actor_id,
        'old_display_name': old_name,
        'new_display_name': new_name,
        'affected_items': preview['affected_items'],
        'nfo_updated': sum(1 for r in nfo_records if r.get('changed')),
        'directory_renames_required': False,
    }


def _atomic_write_bytes(path, content: bytes):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.javsp_tmp_', dir=str(target.parent))
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(content)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise


def _validate_actor_undo_batch(db, data):
    """一次性核对整批 NFO 现状、备份摘要及演员/关系仍对应本次修改。"""
    actor_id = data.get('actor_id')
    old_name = data.get('old_display_name')
    new_name = data.get('new_display_name')
    conflicts = []
    actor = get_actor(db, actor_id)
    if actor is None:
        conflicts.append({'type': 'actor_missing', 'actor_id': actor_id,
                          'reason': '演员记录不存在或已被合并'})
    elif actor.get('display_name') != new_name:
        conflicts.append({
            'type': 'actor_changed', 'actor_id': actor_id,
            'expected': new_name, 'actual': actor.get('display_name'),
            'reason': '演员显示名在本次修改后又发生变化',
        })
    conn = db.connection()
    for credit in data.get('credits') or []:
        row = conn.execute(
            'SELECT * FROM credits WHERE item_id = ? AND actor_id = ? AND role = ?',
            (credit.get('item_id'), actor_id, credit.get('role'))).fetchone()
        if row is None:
            conflicts.append({
                'type': 'credit_missing', 'item_id': credit.get('item_id'),
                'role': credit.get('role'), 'reason': '作品关系已不存在',
            })
        elif row['display_name_snapshot'] != new_name:
            conflicts.append({
                'type': 'credit_changed', 'item_id': credit.get('item_id'),
                'role': credit.get('role'), 'expected': new_name,
                'actual': row['display_name_snapshot'],
                'reason': '作品关系的显示名快照在本次修改后又发生变化',
            })
    for record in data.get('nfo') or []:
        path = record.get('nfo_file')
        # 旧版计划没有持久化写后/备份摘要，证据不全时拒绝修改现状
        if 'after_sha256' not in record or 'changed' not in record:
            conflicts.append({
                'type': 'evidence_missing', 'path': path,
                'reason': '计划缺少写后文件摘要，无法确认 NFO 现状',
            })
            continue
        before_sha = record.get('before_sha256')
        after_sha = record.get('after_sha256')
        backup = record.get('backup_path')
        if before_sha is not None:
            if not backup or not os.path.isfile(backup):
                conflicts.append({
                    'type': 'backup_missing', 'path': path, 'backup_path': backup,
                    'reason': 'NFO 前置备份丢失，无法安全撤销',
                })
            else:
                try:
                    backup_sha = sha256_file(backup)
                except OSError:
                    backup_sha = None
                expected_backup_sha = record.get('backup_sha256') or before_sha
                if backup_sha != before_sha or backup_sha != expected_backup_sha:
                    conflicts.append({
                        'type': 'backup_corrupt', 'path': path, 'backup_path': backup,
                        'reason': 'NFO 前置备份摘要不匹配（备份损坏或被改写）',
                    })
        elif backup:
            conflicts.append({
                'type': 'evidence_missing', 'path': path, 'backup_path': backup,
                'reason': '无前置摘要却存在备份路径，证据不一致',
            })
        if path and os.path.isfile(path):
            try:
                current_sha = sha256_file(path)
            except OSError:
                current_sha = None
            if after_sha is None or current_sha != after_sha:
                conflicts.append({
                    'type': 'nfo_changed', 'path': path,
                    'expected': after_sha, 'actual': current_sha,
                    'reason': 'NFO 在本次修改后已被外部编辑',
                })
        elif after_sha is not None:
            conflicts.append({
                'type': 'nfo_missing', 'path': path,
                'expected': after_sha, 'actual': None,
                'reason': 'NFO 在本次修改后缺失',
            })
    return conflicts


def undo_actor_display_rename(db, plan_id, *, clock=None):
    """撤销演员显示名修改：恢复演员、选中关系与 NFO；锁定值保持不变。

    撤销前整批核验文件现状、备份摘要与演员/关系；任一项异常整批拒绝，
    不修改任何文件或数据库，旧计划证据不全时同样拒绝。
    """
    now = _now(clock)
    plan = plan_mod.load_plan(db, plan_id)
    data = plan.get('actor_rename') or {}
    if not data:
        raise ActorRegistryError(f'不是演员显示名计划: {plan_id}')
    if plan.get('status') == 'undone':
        return {'ok': True, 'already_undone': True, 'plan_id': plan_id}
    if plan.get('status') not in ('applied', 'partial'):
        raise ActorRenameConflictError(f'计划状态不可撤销: {plan.get("status")}')
    actor_id = data['actor_id']
    old_name = data['old_display_name']
    conflicts = _validate_actor_undo_batch(db, data)
    if conflicts:
        first = conflicts[0]
        raise ActorRenameConflictError(
            f'撤销前校验失败，整批拒绝并保留现状（{first.get("type")}: '
            f'{first.get("path") or first.get("actor_id") or first.get("item_id")}，'
            f'共 {len(conflicts)} 项）')
    restores = []
    restored = []
    try:
        for record in data.get('nfo') or []:
            backup = record.get('backup_path')
            path = record.get('nfo_file')
            before_sha = record.get('before_sha256')
            if not backup or before_sha is None:
                continue
            content = Path(backup).read_bytes()
            if hashlib.sha256(content).hexdigest() != before_sha:
                raise ActorRenameConflictError(f'NFO 前置备份摘要不匹配: {backup}')
            restores.append((normalize_path(path), content))
        for path, content in restores:
            current = Path(path).read_bytes() if os.path.isfile(path) else None
            _atomic_write_bytes(path, content)
            restored.append((path, current))
        with db.write() as conn:
            conn.execute('UPDATE actors SET display_name = ?, updated_at = ? WHERE actor_id = ?',
                         (old_name, now, actor_id))
            for credit in data.get('credits') or []:
                conn.execute(
                    'UPDATE credits SET display_name_snapshot = ?, updated_at = ? '
                    'WHERE actor_id = ? AND item_id = ? AND role = ?',
                    (credit['old_display_name'], now, actor_id,
                     credit['item_id'], credit['role']))
    except ActorRenameConflictError:
        for path, previous in reversed(restored):
            try:
                if previous is None:
                    if os.path.isfile(path):
                        os.remove(path)
                else:
                    _atomic_write_bytes(path, previous)
            except OSError:
                pass
        raise
    except BaseException:
        for path, previous in reversed(restored):
            try:
                if previous is None:
                    if os.path.isfile(path):
                        os.remove(path)
                else:
                    _atomic_write_bytes(path, previous)
            except OSError:
                pass
        raise
    plan_mod.update_plan_status(
        db, plan_id, 'undone',
        result={'ok': True, 'actor_id': actor_id, 'restored_display_name': old_name},
        now=now)
    return {
        'ok': True,
        'plan_id': plan_id,
        'actor_id': actor_id,
        'restored_display_name': old_name,
        'restored_credits': len(data.get('credits') or []),
        'restored_nfo': sum(1 for r in data.get('nfo') or [] if r.get('backup_path')),
    }


def preview_actor_directory_renames(db, actor_id, root, cfg=None):
    """预览演员文件夹改名（仅预览，需单独确认；不会被显示名修改自动触发）。"""
    from javsp.library import naming as naming_mod
    actor = get_actor(db, actor_id)
    if actor is None:
        raise ActorNotFoundError(f'演员不存在: {actor_id}')
    old_name = actor['display_name']
    credits = list_credits(db, actor_id=actor_id)
    items_by_id = {item['item_id']: item for item in list_items(db, root=root)}
    changes = []
    seen_items = set()
    for credit in credits:
        if credit['item_id'] in seen_items:
            continue
        seen_items.add(credit['item_id'])
        item = items_by_id.get(credit['item_id'])
        if not item or not item.get('dir_path'):
            continue
        current_dir = normalize_path(item['dir_path'])
        parent = os.path.dirname(current_dir)
        if os.path.basename(parent) != old_name:
            continue
        changes.append({
            'item_id': item['item_id'],
            'from': parent,
            'to': os.path.join(os.path.dirname(parent), actor['display_name']),
        })
    return {
        'ok': True,
        'actor_id': actor_id,
        'actor_name': old_name,
        'changes': changes,
        'requires_separate_confirmation': True,
        'applied': False,
    }


def apply_actor_directory_renames(db, actor_id, root, new_name=None, *, confirm=False,
                                  clock=None):
    """应用演员目录改名；必须 confirm=True，且与显示名修改分开确认。"""
    actor = get_actor(db, actor_id)
    if actor is None:
        raise ActorNotFoundError(f'演员不存在: {actor_id}')
    target_name = str(new_name or actor['display_name']).strip()
    preview = preview_actor_directory_renames(db, actor_id, root)
    if not confirm:
        preview['confirmed'] = False
        return preview
    now = _now(clock)
    applied = []
    for change in preview['changes']:
        src = change['from']
        dst = os.path.join(os.path.dirname(src), target_name)
        if not os.path.isdir(src) or os.path.exists(dst):
            raise ActorRenameConflictError(f'目录改名冲突: {src} -> {dst}')
        os.rename(src, dst)
        applied.append({'item_id': change['item_id'], 'from': src, 'to': dst})
    with db.write() as conn:
        for entry in applied:
            item_id = entry['item_id']
            src_prefix = normalize_path(entry['from'])
            dst_prefix = normalize_path(entry['to'])
            parts = conn.execute(
                'SELECT part_id, path, rel_path FROM parts WHERE item_id = ?', (item_id,)).fetchall()
            for part in parts:
                old_path = part['path']
                new_path = old_path
                if old_path and path_key(old_path).startswith(path_key(src_prefix) + os.sep):
                    new_path = normalize_path(dst_prefix + old_path[len(src_prefix):])
                rel = part['rel_path']
                if rel and path_key(rel).startswith(path_key(os.path.basename(src_prefix)) + os.sep):
                    rel = os.path.basename(dst_prefix) + rel[len(os.path.basename(src_prefix)):]
                conn.execute(
                    'UPDATE parts SET path = ?, rel_path = ?, updated_at = ? WHERE part_id = ?',
                    (new_path, rel, now, part['part_id']))
            items = conn.execute(
                'SELECT item_id, dir_path, nfo_file, poster_file, fanart_file, json_file '
                'FROM items WHERE item_id = ?', (item_id,)).fetchall()
            for item_row in items:
                values = {}
                for col in ('dir_path', 'nfo_file', 'poster_file', 'fanart_file', 'json_file'):
                    value = item_row[col]
                    if value and path_key(value).startswith(path_key(src_prefix) + os.sep):
                        values[col] = normalize_path(dst_prefix + value[len(src_prefix):])
                if values:
                    sets = ', '.join(f'{col} = ?' for col in values)
                    conn.execute(
                        f'UPDATE items SET {sets}, updated_at = ? WHERE item_id = ?',
                        (*values.values(), now, item_id))
    return {'ok': True, 'confirmed': True, 'actor_id': actor_id, 'applied': applied}
