"""与操作nfo文件相关的功能"""
import os
import json
import tempfile

from lxml import etree
from lxml.etree import tostring, fromstring
from lxml.builder import E


from javsp.datatype import MovieInfo
from javsp.config import Cfg

# 由本程序管理的 NFO 元素；其余根节点元素在增量修改时视为未知节点并保留
NFO_MANAGED_TAGS = {
    'title', 'originaltitle', 'rating', 'plot', 'runtime', 'mpaa', 'uniqueid',
    'genre', 'tag', 'country', 'set', 'director', 'premiered', 'studio',
    'trailer', 'actor',
}
_NFO_FIELD_ALIASES = {
    'ori_title': 'originaltitle',
    'score': 'rating',
    'duration': 'runtime',
    'publish_date': 'premiered',
    'producer': 'studio',
    'preview_video': 'trailer',
}
_XML_DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>'


def parse_nfo_text(text):
    """解析 NFO 文本，返回根元素；XML 无效时抛出异常。"""
    from lxml.etree import XMLParser
    parser = XMLParser(remove_blank_text=False)
    root = fromstring((text or '').encode('utf-8'), parser=parser)
    if root.tag != 'movie':
        # 兼容旧文件中根节点不是 movie 的情况，但仍视为有效 XML
        return root
    return root


def read_nfo_fields(source):
    """读取 NFO 文本/路径中的已知字段（只读，不修改文件）。"""
    if isinstance(source, bytes):
        text = source.decode('utf-8', errors='replace')
    elif isinstance(source, os.PathLike):
        with open(source, 'rt', encoding='utf-8', errors='replace') as f:
            text = f.read()
    elif isinstance(source, str) and '<' not in source and os.path.isfile(source):
        with open(source, 'rt', encoding='utf-8', errors='replace') as f:
            text = f.read()
    else:
        text = source or ''
    root = parse_nfo_text(text)
    fields = {
        'title': None, 'ori_title': None, 'score': None, 'plot': None,
        'duration': None, 'director': None, 'producer': None, 'publisher': None,
        'publish_date': None, 'preview_video': None, 'serial': None,
        'dvdid': None, 'cid': None, 'genre': [], 'tag': [],
        'actress': [], 'actress_pics': {}, 'mpaa': None, 'country': None,
    }

    def _text(el):
        value = (el.text or '').strip()
        return value or None

    for child in root:
        tag = child.tag if isinstance(child.tag, str) else None
        if not tag:
            continue
        value = _text(child)
        if tag == 'title':
            fields['title'] = value
        elif tag == 'originaltitle':
            fields['ori_title'] = value
        elif tag == 'rating':
            fields['score'] = value
        elif tag == 'plot':
            fields['plot'] = value
        elif tag == 'runtime':
            fields['duration'] = value
        elif tag == 'director':
            fields['director'] = value
        elif tag == 'studio':
            fields['producer'] = value
        elif tag == 'premiered':
            fields['publish_date'] = value
        elif tag == 'trailer':
            fields['preview_video'] = value
        elif tag == 'mpaa':
            fields['mpaa'] = value
        elif tag == 'country':
            fields['country'] = value
        elif tag == 'set':
            name_el = child.find('name')
            if name_el is not None:
                fields['serial'] = _text(name_el)
        elif tag == 'genre':
            if value:
                fields['genre'].append(value)
        elif tag == 'tag':
            if value:
                fields['tag'].append(value)
        elif tag == 'uniqueid':
            id_type = (child.get('type') or '').strip().lower()
            if id_type == 'cid':
                fields['cid'] = value
            elif id_type in ('num', 'dvdid', ''):
                fields['dvdid'] = value
        elif tag == 'actor':
            name_el = child.find('name')
            if name_el is None:
                continue
            name = _text(name_el)
            if not name:
                continue
            fields['actress'].append(name)
            thumb_el = child.find('thumb')
            if thumb_el is not None and _text(thumb_el):
                fields['actress_pics'][name] = _text(thumb_el)
    return fields


def unknown_nfo_nodes(root):
    """返回根节点下不属于本程序管理范围的未知节点 (tag, text)。"""
    unknown = []
    for child in root:
        tag = child.tag if isinstance(child.tag, str) else str(child.tag)
        if isinstance(child.tag, str) and child.tag not in NFO_MANAGED_TAGS:
            unknown.append((child.tag, (child.text or '').strip()))
    return unknown


def _set_scalar(root, tag, value):
    existing = root.find(tag)
    if value is None:
        if existing is not None:
            root.remove(existing)
        return False
    text = str(value)
    if existing is not None:
        if (existing.text or '') == text:
            return False
        existing.text = text
        return True
    el = E(tag)
    el.text = text
    root.append(el)
    return True


def _set_multi(root, tag, values):
    old_nodes = [child for child in root if isinstance(child.tag, str) and child.tag == tag]
    old_values = [(child.text or '').strip() for child in old_nodes]
    if values is None:
        new_values = []
    elif isinstance(values, str):
        new_values = [values] if values else []
    else:
        new_values = [str(v).strip() for v in values if str(v).strip()]
    if old_values == new_values:
        return False
    insert_at = None
    for child in old_nodes:
        idx = list(root).index(child)
        if insert_at is None:
            insert_at = idx
        root.remove(child)
    if insert_at is None:
        insert_at = len(root)
    for offset, value in enumerate(new_values):
        el = E(tag)
        el.text = value
        root.insert(insert_at + offset, el)
    return True


def _set_uniqueid(root, id_type, value, default=False):
    existing = None
    for child in root.findall('uniqueid'):
        if (child.get('type') or '').lower() == id_type:
            existing = child
            break
    if value is None:
        if existing is not None:
            root.remove(existing)
            return True
        return False
    text = str(value)
    if existing is not None:
        if (existing.text or '') == text:
            return False
        existing.text = text
        return True
    attrs = {'type': id_type}
    if default:
        attrs['default'] = 'true'
    el = E.uniqueid(text, **attrs)
    root.append(el)
    return True


def _set_set_name(root, value):
    existing = root.find('set')
    if value is None:
        if existing is not None:
            root.remove(existing)
            return True
        return False
    text = str(value)
    if existing is None:
        el = E.set(E.name(text))
        root.append(el)
        return True
    name_el = existing.find('name')
    if name_el is None:
        name_el = etree.SubElement(existing, 'name')
    if (name_el.text or '') == text:
        return False
    name_el.text = text
    return True


def _set_actors(root, names, thumbs=None, only_thumbs=False):
    names = [str(n).strip() for n in (names or []) if str(n).strip()]
    thumbs = dict(thumbs or {})

    def _update_actor_thumbs(actor, name):
        url = thumbs.get(name)
        if not url:
            return False
        thumb = actor.find('thumb')
        if thumb is None:
            thumb = etree.SubElement(actor, 'thumb')
            thumb.text = str(url)
            return True
        if (thumb.text or '') != str(url):
            thumb.text = str(url)
            return True
        return False

    changed = False
    actor_els = root.findall('actor')
    if only_thumbs:
        for actor in actor_els:
            name_el = actor.find('name')
            if name_el is None:
                continue
            name = (name_el.text or '').strip()
            if name and name in thumbs:
                if _update_actor_thumbs(actor, name):
                    changed = True
        return changed

    existing = {}
    for actor in actor_els:
        name_el = actor.find('name')
        if name_el is None:
            continue
        name = (name_el.text or '').strip()
        if name and name not in existing:
            existing[name] = actor
    wanted = set(names)
    # 移除未选中的演员节点（只移除 actor 根节点，不影响其他未知节点）
    for actor in actor_els:
        name_el = actor.find('name')
        name = (name_el.text or '').strip() if name_el is not None else ''
        if name not in wanted:
            root.remove(actor)
            changed = True
    insert_at = len(root)
    for name in names:
        actor = existing.get(name)
        if actor is None:
            actor = E.actor(E.name(name))
            root.insert(insert_at, actor)
            insert_at += 1
            changed = True
        else:
            name_el = actor.find('name')
            if name_el is None:
                name_el = etree.SubElement(actor, 'name')
            if (name_el.text or '') != name:
                name_el.text = name
                changed = True
        if _update_actor_thumbs(actor, name):
            changed = True
    return changed


def patch_nfo_text(text, changes=None, actor_thumb_updates=None):
    """增量修改 NFO 文本，保留未知 XML 节点。

    changes 使用元数据字段名：title、ori_title、score、plot、duration、
    director、producer、publish_date、preview_video、serial、dvdid、cid、
    genre/genre_norm、tag、actress。title 应传入最终要写入 <title> 的文本。
    返回 (新文本, 是否变化, 变化字段列表)。
    """
    parsed_existing = bool((text or '').strip())
    root = parse_nfo_text(text) if parsed_existing else E.movie()
    changed_fields = []
    changed = False
    changes = dict(changes or {})
    for raw_key, value in changes.items():
        if raw_key == 'genre_norm':
            key = 'genre'
        elif raw_key in ('tag', 'tags'):
            key = 'tag'
        elif raw_key in ('actress', 'actors'):
            key = 'actress'
        else:
            key = _NFO_FIELD_ALIASES.get(raw_key, raw_key)
        if key in ('title', 'originaltitle', 'rating', 'plot', 'runtime',
                   'director', 'premiered', 'trailer', 'mpaa', 'country'):
            did = _set_scalar(root, key, value)
        elif key == 'studio':
            did = _set_scalar(root, 'studio', value)
        elif key == 'genre':
            did = _set_multi(root, 'genre', value)
        elif key == 'tag':
            did = _set_multi(root, 'tag', value)
        elif key == 'dvdid':
            did = _set_uniqueid(root, 'num', value, default=True)
        elif key == 'cid':
            did = _set_uniqueid(root, 'cid', value)
        elif key == 'serial':
            did = _set_set_name(root, value)
        elif key == 'actress':
            did = _set_actors(root, value)
        elif key == 'publisher':
            # NFO 规范没有直接对应 publisher 的节点，跳过而不破坏未知节点
            did = False
        else:
            # 未知字段不写入 NFO
            did = False
        if did:
            changed = True
            changed_fields.append(raw_key)
    if actor_thumb_updates:
        if _set_actors(root, None, thumbs=actor_thumb_updates, only_thumbs=True):
            changed = True
            changed_fields.append('actress_pics')
    if not changed:
        return text, False, []
    out = tostring(root, encoding='unicode', pretty_print=True, doctype=_XML_DECL)
    fromstring(out.encode('utf-8'))
    return out, True, changed_fields


def _atomic_write_text(path, text, encoding='utf-8'):
    """先写同目录临时文件，写入完成后替换目标，避免中断破坏旧文件"""
    directory = os.path.dirname(os.path.abspath(path)) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix='.javsp_tmp_', dir=directory)
    os.close(fd)
    try:
        with open(tmp_path, 'wt', encoding=encoding) as f:
            f.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def write_nfo(info: MovieInfo, nfo_file):
    """将存储了影片信息的'info'写入到nfo文件中"""
    # NFO spec: https://kodi.wiki/view/NFO_files/Movies
    nfo = E.movie()
    dic = info.get_info_dic()

    if getattr(info, 'nfo_title', None):
        nfo.append(E.title(info.nfo_title))
    else:
        nfo.append(E.title(info.title))

    # 仅在标题被处理过时'ori_title'字段才会有值
    if info.ori_title:
        nfo.append(E.originaltitle(info.ori_title))

    # Kodi的文档中评分支持多个来源，但经测试，添加了多个评分时Kodi也只显示了第一个评分
    if info.score:
        nfo.append(E.rating(info.score))

    # 目前没有合适的字段用于outline（一行简短的介绍），力求不在nfo中写入冗余的信息，因此不添加outline标签
    # 而且无论是Kodi还是Jellyfin中都没有找到实际显示outline的位置；tagline倒是都有发现

    if info.plot:
        nfo.append(E.plot(info.plot))

    # 目前没有合适的字段用于tagline（一行简短的介绍）

    # 并不是每个数据源都有影片的时长信息（例如airav）
    if info.duration:
        nfo.append(E.runtime(info.duration))

    # thumb字段可以用来为不同的aspect强制指定图片文件名
    # 例如可以将'NoPoster.jpg'指定给'ABC-123.mp4'，而不必按照poster文件名的常规命名规则来
    # 但是Emby不支持此特性，Jellyfin的文档和社区都比较弱，没找到相关说明，推测多半也不支持

    # fanart通常也是通过给fanart图片命名来匹配
    nfo.append(E.mpaa('NC-17'))     # 分级

    # 将DVD ID和CID写入到uniqueid字段
    if info.dvdid:
        nfo.append(E.uniqueid(info.dvdid, type='num', default='true'))
    if info.cid:
        nfo.append(E.uniqueid(info.cid, type='cid'))

    # 选择要写入的genre数据源字段：将[]作为后备结果，以确保genre结果为None时后续不会抛出异常
    for genre_item in (info.genre_norm, info.genre, []):
        if genre_item:
            break

    genre = genre_item.copy()
    # 添加自定义分类
    for genre_new in Cfg().summarizer.nfo.custom_genres_fields:
        genre.append(genre_new.format(**dic))
    # 分类去重（保持原有顺序）
    genre = list(dict.fromkeys(genre))
    # 写入genre分类：优先使用genre_norm。在Jellyfin上，只有genre可以直接跳转，tag不可以
    # 也同时写入tag。TODO: 还没有研究tag和genre在Kodi上的区别
    for i in genre:
        nfo.append(E.genre(i))

    tags = []
    # 添加自定义tag
    for tag_new in Cfg().summarizer.nfo.custom_tags_fields:
            tags.append(tag_new.format(**dic))
    # 去重（保持原有顺序）
    tags = list(dict.fromkeys(tags))
    # 写入tag
    for i in tags:
        nfo.append(E.tag(i))

    # Kodi上的country字段没说必须使用国家的代码（比如JP），所以目前暂定直接使用国家名
    nfo.append(E.country('日本'))

    if info.serial:
        # 部分影片有系列。set字段支持overview作为介绍，但是目前没发现有地方可以获取到系列的介绍
        nfo.append(E.set(E.name(info.serial)))

    if info.director:
        nfo.append(E.director(info.director))

    # 发行日期。文档中关于'year'字段的说明: Do not use. Use <premiered> instead
    if info.publish_date:
        nfo.append(E.premiered(info.publish_date))

    # 原文是 Production studio: 因此这里写入的是影片制作商
    if info.producer:
        nfo.append(E.studio(info.producer))

    # trailer 预告片
    if info.preview_video:
        nfo.append(E.trailer(info.preview_video))

    # TODO: fileinfo 字段，看起来可以给定字幕语言和类型，留待开发

    # 写入演员名。Kodi支持用thumb显示演员头像，如果能获取到演员头像也一并写入
    if info.actress:
        for i in info.actress:
            if (info.actress_pics) and (i in info.actress_pics):
                nfo.append(E.actor(E.name(i), E.thumb(info.actress_pics[i])))
            else:
                nfo.append(E.actor(E.name(i)))

    content = tostring(nfo, encoding='unicode', pretty_print=True,
                       doctype='<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>')
    fromstring(content.encode('utf-8'))  # 校验生成的 XML 可以正常解析
    _atomic_write_text(nfo_file, content)


def write_movie_json(movie, json_file):
    """将合并后的完整字段以及各站点原始数据写入 JSON 侧车文件（原子写入）"""
    info = movie.info
    data = {}
    for key, value in vars(info).items():
        if key in ('title_break', 'ori_title_break'):
            continue
        data[key] = value
    sources = getattr(movie, 'crawler_sources', None)
    if sources:
        data['sources'] = sources
    directory = os.path.dirname(os.path.abspath(json_file)) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix='.javsp_tmp_', suffix='.json', dir=directory)
    os.close(fd)
    try:
        with open(tmp_path, 'wt', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2, default=str)
        with open(tmp_path, 'rt', encoding='utf-8') as f:
            json.load(f)
        os.replace(tmp_path, json_file)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


if __name__ == "__main__":
    import pretty_errors
    pretty_errors.configure(display_link=True)
    info = MovieInfo(from_file=R'unittest\data\IPX-177 (javbus).json')
    write_nfo(info)
