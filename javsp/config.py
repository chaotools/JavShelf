from argparse import ArgumentParser, RawTextHelpFormatter
from enum import Enum
from typing import Dict, List, Literal, TypeAlias, Union
from confz import BaseConfig, CLArgSource, EnvSource, FileSource
from pydantic import ByteSize, Field, NonNegativeInt, PositiveInt
from pydantic_extra_types.pendulum_dt import Duration
from pydantic_core import Url
from pathlib import Path

from javshelf import __version__
from javsp.lib import resource_path

class Storage(BaseConfig):
    state_dir: Path | None = None
    cache_enabled: bool = False
    cache_max_mib: NonNegativeInt = 2048
    cache_refresh: bool = False

class TranslationRuntime(BaseConfig):
    max_inflight: PositiveInt = 1
    idle_minutes: NonNegativeInt = 10
    glossary_revision: str = '1'
    model_version: str = ''

class Maintenance(BaseConfig):
    backup_retention_days: NonNegativeInt = 14
    min_free_mib: NonNegativeInt = 256

class Scanner(BaseConfig):
    ignored_id_pattern: List[str]
    input_directory: Path | None = None
    filename_extensions: List[str]
    ignored_folder_name_pattern: List[str]
    minimum_size: ByteSize
    skip_nfo_dir: bool
    manual: bool
    only_ids: List[str] = Field(default_factory=list)

class CrawlerID(str, Enum):
    airav = 'airav'
    avsox = 'avsox'
    avwiki = 'avwiki'
    dl_getchu = 'dl_getchu'
    fanza = 'fanza'
    fc2 = 'fc2'
    fc2fan = 'fc2fan'
    fc2ppvdb = 'fc2ppvdb'
    gyutto = 'gyutto'
    jav321 = 'jav321'
    javbus = 'javbus'
    javdb = 'javdb'
    javlib = 'javlib'
    javmenu = 'javmenu'
    mgstage = 'mgstage'
    njav = 'njav'
    prestige = 'prestige'
    arzon = 'arzon'
    arzon_iv = 'arzon_iv'

class Network(BaseConfig):
    proxy_server: Url | None
    retry: NonNegativeInt = 3
    timeout: Duration
    proxy_free: Dict[CrawlerID, Url]

class CrawlerSelect(BaseConfig):
    def items(self) -> List[tuple[str, list[CrawlerID]]]:
        return [
            ('normal', self.normal),
            ('fc2', self.fc2),
            ('cid', self.cid),
            ('getchu', self.getchu),
            ('gyutto', self.gyutto),
        ]

    def __getitem__(self, index) -> list[CrawlerID]:
        match index:
            case 'normal':
                return self.normal
            case 'fc2':
                return self.fc2
            case 'cid':
                return self.cid
            case 'getchu':
                return self.getchu
            case 'gyutto':
                return self.gyutto
        raise Exception("Unknown crawler type")

    normal: list[CrawlerID]
    fc2: list[CrawlerID]
    cid: list[CrawlerID]
    getchu: list[CrawlerID]
    gyutto: list[CrawlerID]

class MovieInfoField(str, Enum):
    dvdid = 'dvdid'
    cid = 'cid'
    url = 'url'
    plot = 'plot'
    cover = 'cover'
    big_cover = 'big_cover'
    genre = 'genre'
    genre_id = 'genre_id'
    genre_norm = 'genre_norm'
    score = 'score'
    title = 'title'
    ori_title = 'ori_title'
    magnet = 'magnet'
    serial = 'serial'
    actress = 'actress'
    actress_pics = 'actress_pics'
    director = 'director'
    duration = 'duration'
    producer = 'producer'
    publisher = 'publisher'
    uncensored = 'uncensored'
    publish_date = 'publish_date'
    preview_pics = 'preview_pics'
    preview_video = 'preview_video'

class UseJavDBCover(str, Enum):
    yes = "yes"
    no = "no"
    fallback = "fallback"

class Crawler(BaseConfig):
    selection: CrawlerSelect
    strategy: Literal['fast', 'balanced', 'full'] = 'full'
    required_keys: list[MovieInfoField]
    hardworking: bool
    respect_site_avid: bool
    fc2fan_local_path: Path | None
    sleep_after_scraping: Duration
    use_javdb_cover: UseJavDBCover
    normalize_actress_name: bool

class MovieDefault(BaseConfig):
    title: str
    actress: str
    series: str
    director: str
    producer: str
    publisher: str

class PathSummarize(BaseConfig):
    output_folder_pattern: str
    basename_pattern: str
    length_maximum: PositiveInt
    length_by_byte: bool
    max_actress_count: PositiveInt = 10
    hard_link: bool
    # 命名模板：default 保持既有规则；jellyfin 可选按父目录名前缀构造视频名（C10）
    naming_profile: Literal['default', 'jellyfin'] = 'default'

class TitleSummarize(BaseConfig):
    remove_trailing_actor_name: bool

class NFOSummarize(BaseConfig):
    basename_pattern: str
    title_pattern: str
    custom_genres_fields: list[str]
    custom_tags_fields: list[str]

class ExtraFanartSummarize(BaseConfig):
    enabled: bool
    scrap_interval: Duration
    only_missing: bool = False

class SlimefaceEngine(BaseConfig):
    name: Literal['slimeface']

class CoverCrop(BaseConfig):
  engine: SlimefaceEngine | None
  on_id_pattern: list[str]

class CoverSummarize(BaseConfig):
    basename_pattern: str
    highres: bool
    add_label: bool
    crop: CoverCrop

class FanartSummarize(BaseConfig):
    basename_pattern: str

class Summarizer(BaseConfig):
    default: MovieDefault
    censor_options_representation: list[str]
    title: TitleSummarize
    move_files: bool = True
    path: PathSummarize
    nfo: NFOSummarize
    cover: CoverSummarize
    fanart: FanartSummarize
    extra_fanarts: ExtraFanartSummarize

class BaiduTranslateEngine(BaseConfig):
    name: Literal['baidu']
    app_id: str
    api_key: str

class BingTranslateEngine(BaseConfig):
    name: Literal['bing']
    api_key: str

class ClaudeTranslateEngine(BaseConfig):
    name: Literal['claude']
    api_key: str

class OpenAITranslateEngine(BaseConfig):
    name: Literal['openai']
    url: Url
    api_key: str
    model: str

class SakuraTranslateEngine(BaseConfig):
    name: Literal['sakura']
    url: Url
    model: str

class GoogleTranslateEngine(BaseConfig):
    name: Literal['google']

TranslateEngine: TypeAlias = Union[
        BaiduTranslateEngine,
        BingTranslateEngine,
        ClaudeTranslateEngine,
        OpenAITranslateEngine,
        SakuraTranslateEngine,
        GoogleTranslateEngine,
        None]

class TranslateField(BaseConfig):
    title: bool
    plot: bool
    actress: bool = False

class Translator(BaseConfig):
    engine: TranslateEngine = Field(..., discriminator='name')
    fields: TranslateField

class Other(BaseConfig):
    interactive: bool
    check_update: bool
    auto_update: bool
    workers: PositiveInt = 3
    update_actor_thumbs: bool = False
    # 每站点并发请求上限（0 表示沿用现有按影片并发，不额外限制）
    max_site_concurrency: NonNegativeInt = 0

def _build_cli_parser():
    parser = ArgumentParser(prog='JavShelf', description='汇总多站点数据的AV元数据刮削器', formatter_class=RawTextHelpFormatter)
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    parser.add_argument('-c', '--config', help='使用指定的配置文件')
    parser.add_argument('--action', choices=['health', 'plan', 'apply', 'history', 'resume', 'undo-plan'],
                        help='维护动作：体检/生成预览计划/应用计划/查看历史/断点续作/撤销计划')
    parser.add_argument('--plan-id', dest='plan_id', help='受控计划 ID（apply/resume/undo-plan 使用）')
    parser.add_argument('--run-id', dest='run_id', help='指定运行 ID（恢复时使用）')
    parser.add_argument('--only', dest='only', help='选择动作/字段：fanart、thumbs、fields:title、retranslate:plot、poster、cover、nfo、rename 等（逗号分隔）')
    parser.add_argument('--fields', dest='fields', help='指定字段列表（逗号分隔）')
    parser.add_argument('--item-id', dest='item_ids', action='append', default=[],
                        help='仅处理指定库内目标 ID（可重复指定）')
    parser.add_argument('--mode', choices=['fast', 'deep'], default=None, help='体检模式：fast 快速 / deep 深度')
    parser.add_argument('--deep', action='store_true', help='等同于 --mode deep')
    parser.add_argument('--json', dest='json_output', action='store_true', help='输出 JSON（便于脚本/测试）')
    parser.add_argument('--dry-run', dest='dry_run', action='store_true', help='撤销预览，不修改媒体文件')
    parser.add_argument('--allow-protected', dest='allow_protected', action='store_true',
                        help='允许覆盖首次接管时受保护的非空值（人工锁定值仍保留）')
    parser.add_argument('--limit', type=int, default=50, help='历史记录显示条数')
    return parser


def get_cli_args(argv=None):
    args, _ = _build_cli_parser().parse_known_args(argv)
    return args


def get_config_source():
    args = get_cli_args()
    sources = []
    if args.config is None:
        args.config = resource_path('config.yml')
    sources.append(FileSource(file=args.config))
    sources.append(EnvSource(prefix='JAVSP_', allow_all=True))
    sources.append(EnvSource(prefix='JAVSHELF_', allow_all=True))
    sources.append(CLArgSource(prefix='o'))
    return sources

class Cfg(BaseConfig):
    scanner: Scanner
    network: Network
    crawler: Crawler
    summarizer: Summarizer
    translator: Translator
    other: Other
    storage: Storage = Field(default_factory=Storage)
    translation_runtime: TranslationRuntime = Field(default_factory=TranslationRuntime)
    maintenance: Maintenance = Field(default_factory=Maintenance)
    CONFIG_SOURCES=get_config_source()


# 任务级配置绑定：普通路径仍返回全局单例；显式任务上下文可绑定不可变配置，
# 避免同一进程交替执行不同库根时互相读到对方的配置状态。
import contextvars as _contextvars

_CfgClass = Cfg
_active_cfg_var = _contextvars.ContextVar('javsp_active_cfg', default=None)


class _CfgProxy:
    def __call__(self, *args, **kwargs):
        if not args and not kwargs:
            active = _active_cfg_var.get()
            if active is not None:
                return active
        return _CfgClass(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(_CfgClass, name)

    def __repr__(self):
        return repr(_CfgClass)


Cfg = _CfgProxy()


def bind_config(cfg):
    """在 contextvars 中设置当前配置覆盖，返回 token 供 reset。"""
    return _active_cfg_var.set(cfg)


def reset_config(token):
    _active_cfg_var.reset(token)


def active_config_override():
    return _active_cfg_var.get()
