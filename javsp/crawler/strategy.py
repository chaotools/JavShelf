"""抓取策略与站点选择（A06）。

- full：精细模式，沿用现有可用站点集合并发抓取（默认）。
- balanced：按编号类型先取少量主要站点，再按缺少的简介、演员、封面、评分等字段补抓。
- fast：极速模式，先取主要站点的必要字段，缺失时再补抓；封面属于必要字段时保留补抓机会。
- 站点选择参考本地近期成功率、字段贡献和耗时；样本不足时使用配置的静态先后顺序，
  不把单次最快返回当作最高质量。配置未启用的站点不会被调度。
- 各阶段共享整部影片的截止时间，补抓不会重置总超时。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import threading

logger = logging.getLogger('javsp.crawler.strategy')

STRATEGIES = ('fast', 'balanced', 'full')
DEFAULT_STRATEGY = 'full'
MIN_METRIC_SAMPLES = 3
METRIC_WINDOW = 20
FAST_PRIMARY_COUNT = 1
BALANCED_PRIMARY_COUNT = 2
BALANCED_OPTIONAL_FIELDS = ('plot', 'actress', 'cover', 'score')
TRACKED_FIELDS = (
    'title', 'cover', 'plot', 'actress', 'score', 'genre',
    'actress_pics', 'preview_pics',
)

# 静态字段贡献表：仅在本地样本不足时用于挑选补抓站点
SITE_FIELD_CAPABILITIES = {
    'airav': frozenset({'title', 'cover', 'actress', 'plot', 'genre', 'preview_pics'}),
    'arzon': frozenset({'title', 'cover', 'actress', 'plot', 'genre', 'serial', 'preview_pics'}),
    'arzon_iv': frozenset({'title', 'cover', 'actress', 'plot', 'genre'}),
    'avsox': frozenset({'title', 'cover', 'actress', 'plot', 'genre', 'serial', 'preview_pics'}),
    'avwiki': frozenset({'title', 'cover'}),
    'dl_getchu': frozenset({'title', 'cover', 'actress', 'plot', 'genre', 'preview_pics'}),
    'fanza': frozenset({'title', 'cover', 'actress', 'plot', 'score', 'genre', 'serial', 'preview_pics'}),
    'fc2': frozenset({'title', 'cover', 'score', 'genre', 'preview_pics'}),
    'fc2fan': frozenset({'title', 'cover', 'actress', 'score', 'genre'}),
    'fc2ppvdb': frozenset({'title', 'cover', 'actress', 'genre', 'preview_pics'}),
    'gyutto': frozenset({'title', 'cover', 'actress', 'plot', 'genre', 'preview_pics'}),
    'jav321': frozenset({'title', 'cover', 'actress', 'actress_pics', 'plot', 'score',
                         'genre', 'serial', 'preview_pics'}),
    'javbus': frozenset({'title', 'cover', 'actress', 'actress_pics', 'genre',
                         'serial', 'preview_pics'}),
    'javdb': frozenset({'title', 'cover', 'actress', 'genre', 'score',
                        'serial', 'preview_pics'}),
    'javlib': frozenset({'title', 'cover', 'actress', 'genre', 'score'}),
    'javmenu': frozenset({'title', 'cover', 'actress', 'genre', 'serial', 'preview_pics'}),
    'mgstage': frozenset({'title', 'cover', 'actress', 'plot', 'score', 'genre',
                          'serial', 'preview_pics'}),
    'njav': frozenset({'title', 'cover', 'actress', 'plot', 'genre',
                       'serial', 'preview_pics'}),
    'prestige': frozenset({'title', 'cover', 'actress', 'plot', 'genre',
                           'serial', 'preview_pics'}),
}


@dataclass(frozen=True)
class CrawlPlan:
    strategy: str
    order: tuple
    primary: tuple
    supplemental: tuple


def normalize_strategy(strategy) -> str:
    value = str(strategy or DEFAULT_STRATEGY).strip().lower()
    return value if value in STRATEGIES else DEFAULT_STRATEGY


def build_plan(sites, strategy=DEFAULT_STRATEGY, *, metrics=None, id_type='normal') -> CrawlPlan:
    """根据策略、编号类型和本地近期指标生成抓取计划。

    非普通编号（fc2/cid/getchu/gyutto）默认精细模式；配置未包含的站点不会进入计划。
    """
    order = []
    for site in sites:
        name = getattr(site, 'value', str(site))
        if name not in order:
            order.append(name)
    effective = normalize_strategy(strategy)
    if id_type != 'normal':
        effective = 'full'
    if not order:
        return CrawlPlan(effective, (), (), ())
    if effective == 'full':
        ranked = tuple(order)
        return CrawlPlan('full', ranked, ranked, ())
    if metrics is not None:
        ranked_list = metrics.rank_sites(order)
    else:
        ranked_list = order
    primary_count = FAST_PRIMARY_COUNT if effective == 'fast' else BALANCED_PRIMARY_COUNT
    primary_count = max(1, min(primary_count, len(ranked_list)))
    ranked = tuple(ranked_list)
    return CrawlPlan(
        effective,
        ranked,
        ranked[:primary_count],
        ranked[primary_count:],
    )


class SiteMetrics:
    """本地近期站点表现（成功率、字段贡献、耗时），用于均衡/极速站点选择。"""

    def __init__(self, window=METRIC_WINDOW, min_samples=MIN_METRIC_SAMPLES):
        self.window = int(window)
        self.min_samples = int(min_samples)
        self._lock = threading.RLock()
        self._records = {}
        self._cache = {}
        self._supplements = {}

    def record(self, site, outcome, elapsed_ms=None, fields=None):
        entry = {
            'outcome': str(outcome),
            'elapsed_ms': None if elapsed_ms is None else float(elapsed_ms),
            'fields': tuple(sorted(str(f) for f in (fields or ()))),
        }
        with self._lock:
            queue = self._records.setdefault(str(site), deque(maxlen=self.window))
            queue.append(entry)

    def record_cache(self, site, hit: bool):
        with self._lock:
            counts = self._cache.setdefault(str(site), {'hit': 0, 'miss': 0})
            counts['hit' if hit else 'miss'] += 1

    def record_supplement(self, site):
        with self._lock:
            site = str(site)
            self._supplements[site] = self._supplements.get(site, 0) + 1

    def clear(self):
        with self._lock:
            self._records.clear()
            self._cache.clear()
            self._supplements.clear()

    def sample_count(self, site) -> int:
        with self._lock:
            return len(self._records.get(str(site), ()))

    def _records_for(self, site):
        with self._lock:
            return list(self._records.get(str(site), ()))

    def has_enough_samples(self, sites) -> bool:
        sites = list(sites)
        return bool(sites) and all(self.sample_count(s) >= self.min_samples for s in sites)

    def success_rate(self, site) -> float:
        rows = self._records_for(site)
        if not rows:
            return 0.0
        return sum(1 for row in rows if row['outcome'] == 'success') / len(rows)

    def field_contribution(self, site) -> float:
        rows = [row for row in self._records_for(site) if row['outcome'] == 'success']
        if not rows:
            return 0.0
        tracked = set(TRACKED_FIELDS)
        return sum(len(set(row['fields']) & tracked) for row in rows) / len(rows)

    def avg_elapsed_ms(self, site) -> float:
        values = [row['elapsed_ms'] for row in self._records_for(site)
                  if row['elapsed_ms'] is not None]
        if not values:
            return 0.0
        return sum(values) / len(values)

    def observed_fields(self, site) -> set:
        if self.sample_count(site) < self.min_samples:
            return set()
        fields = set()
        for row in self._records_for(site):
            if row['outcome'] == 'success':
                fields.update(row['fields'])
        return fields

    def site_summary(self) -> dict:
        """返回按站点汇总的耗时、命中、补抓和字段贡献。"""
        with self._lock:
            sites = set(self._records) | set(self._cache) | set(self._supplements)
            cache = {site: dict(counts) for site, counts in self._cache.items()}
            supplements = dict(self._supplements)
        summary = {}
        for site in sorted(sites):
            rows = self._records_for(site)
            cached = cache.get(site, {'hit': 0, 'miss': 0})
            fields = set()
            for row in rows:
                if row['outcome'] == 'success':
                    fields.update(row['fields'])
            tracked = sorted(fields & set(TRACKED_FIELDS))
            summary[site] = {
                'samples': len(rows),
                'success_rate': round(self.success_rate(site), 4),
                'avg_elapsed_ms': round(self.avg_elapsed_ms(site), 3),
                'field_contribution': len(tracked),
                'fields': tracked,
                'cache_hits': int(cached.get('hit', 0)),
                'cache_misses': int(cached.get('miss', 0)),
                'supplements': int(supplements.get(site, 0)),
            }
        return summary

    def log_site_summary(self, target_logger=None):
        summary = self.site_summary()
        if not summary:
            return
        target_logger = target_logger or logger
        parts = []
        for site, info in summary.items():
            parts.append(
                f"{site}（成功{info['success_rate']:.0%}，均耗时{info['avg_elapsed_ms']:.1f}ms，"
                f"字段{info['field_contribution']}，补抓{info['supplements']}，"
                f"缓存命中{info['cache_hits']}/未命中{info['cache_misses']}）"
            )
        target_logger.info('站点汇总: ' + '；'.join(parts))

    def rank_sites(self, sites):
        """样本不足时保持静态顺序；样本足够时按成功率、字段贡献、耗时排序。"""
        sites = [str(site) for site in sites]
        if len(sites) <= 1 or not self.has_enough_samples(sites):
            return list(sites)
        static_index = {site: index for index, site in enumerate(sites)}
        return sorted(sites, key=lambda site: (
            -self.success_rate(site),
            -self.field_contribution(site),
            self.avg_elapsed_ms(site),
            static_index[site],
        ))

    def field_coverage(self, site, missing_fields) -> int:
        missing = {str(field) for field in missing_fields if field}
        if not missing:
            return 0
        site = str(site)
        caps = SITE_FIELD_CAPABILITIES.get(site)
        if caps is None:
            # 未知站点不臆断字段能力，视为可能提供全部字段
            return len(missing)
        covered = set(caps) | self.observed_fields(site)
        return len(covered & missing)

    def order_supplemental(self, candidates, missing_fields, static_order=None):
        candidates = [str(site) for site in candidates]
        if not candidates or not missing_fields:
            return ()
        static = {str(site): index for index, site in enumerate(static_order or candidates)}

        def static_index(site):
            return static.get(site, len(static))

        eligible = [site for site in candidates if self.field_coverage(site, missing_fields) > 0]
        if not eligible:
            return ()
        if not self.has_enough_samples(eligible):
            return tuple(sorted(eligible, key=static_index))
        return tuple(sorted(eligible, key=lambda site: (
            -self.field_coverage(site, missing_fields),
            -self.success_rate(site),
            self.avg_elapsed_ms(site),
            static_index(site),
        )))


def _static_eligible(site, missing):
    caps = SITE_FIELD_CAPABILITIES.get(site)
    return caps is None or bool(caps & missing)


def select_supplemental(candidates, missing_fields, metrics=None, static_order=None,
                        max_sites=None, fallback_all=False):
    """按缺少字段挑选补充站点：样本不足用静态顺序，样本足够用字段贡献与近期表现。

    fallback_all=True 用于必填字段：静态能力表不完整时，仍按配置顺序尝试剩余站点。
    """
    missing = {str(field) for field in missing_fields if field}
    remaining = [str(site) for site in candidates]
    selected = []
    order_index = {str(site): index for index, site in enumerate(static_order or candidates)}
    while remaining and missing:
        if max_sites is not None and len(selected) >= max_sites:
            break
        if metrics is not None:
            ranked = list(metrics.order_supplemental(remaining, missing, static_order))
        else:
            ranked = [site for site in remaining if _static_eligible(site, missing)]
        if not ranked and fallback_all:
            ranked = sorted(remaining, key=lambda site: order_index.get(site, len(order_index)))
        if not ranked:
            break
        pick = ranked[0]
        selected.append(pick)
        remaining.remove(pick)
        caps = SITE_FIELD_CAPABILITIES.get(pick)
        if caps is None:
            if fallback_all:
                continue
            break
        covered = set(caps)
        if metrics is not None:
            covered |= metrics.observed_fields(pick)
        changed = bool(covered & missing)
        missing -= covered
        if fallback_all and not changed:
            # 站点能力未知/不覆盖该必填字段时仍继续尝试其余站点
            continue
    return tuple(selected)


_global_metrics = SiteMetrics()


def global_metrics() -> SiteMetrics:
    return _global_metrics


def reset_metrics():
    _global_metrics.clear()


def record_crawl_outcome(site, outcome, elapsed_ms=None, fields=None):
    _global_metrics.record(site, outcome, elapsed_ms=elapsed_ms, fields=fields)


def log_site_summary(target_logger=None):
    _global_metrics.log_site_summary(target_logger)
