"""Request-local presentation; never mutate global template filters in a request."""
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from fastapi.templating import Jinja2Templates
from web.i18n import get_language_from_request
from lib.settings import settings
from lib.market_calendar import completed_session
from lib.listing import near, score
from lib.strategies import all_plugins, plugin_metadata

templates = Jinja2Templates(directory=str(Path(__file__).parent / 'templates'))
templates.env.filters['price'] = lambda v: '—' if v is None else f'${v:,.2f}'
templates.env.filters['number'] = lambda v: '—' if v is None else f'{v:,.2f}' if isinstance(v, (int, float)) else v
templates.env.filters['pct'] = lambda v: '—' if v is None else f'{v:+.2f}%'

NAMES = {p.strategy_id: (p.name_en, p.name_zh) for p in all_plugins()}
STATUS = {
    'ok': ('Available', '可用'),
    'pending': ('Pending update', '待更新'),
    'insufficient_data': ('Insufficient data', '数据不足'),
    'stale': ('Stale', '过期'),
    'failed': ('Failed', '失败'),
    'queued': ('Queued', '排队中'),
    'running': ('Running', '运行中'),
    'published': ('Published', '已发布'),
    'sent': ('Sent', '已投递'),
    'partial': ('Partially delivered', '部分投递'),
    'unknown': ('Delivery uncertain', '投递结果未知'),
    'retryable': ('Waiting to retry', '等待重试'),
    'blocked': ('Needs configuration', '需配置'),
    'sending': ('Sending', '发送中'),
    'resolved': ('Resolved without resend', '已处理，未重发'),
}


def context(request):
    lang = get_language_from_request(request)

    def t(en, zh):
        return zh if lang == 'zh' else en

    def label(key):
        return t(*STATUS.get(key, (key or '—', key or '—')))

    def regime_label(key):
        values = {
            'bullish': ('Bullish', '偏多'),
            'bearish': ('Bearish', '偏空'),
            'neutral': ('Neutral', '中性'),
            'caution': ('Caution', '谨慎'),
            'cautious': ('Caution', '谨慎'),
            'risk_on': ('Risk on', '风险偏好'),
            'risk_off': ('Risk off', '风险回避'),
        }
        return t(*values.get(key, (key, key))) if key else t('Unavailable: required inputs missing', '不可用：必要输入缺失')

    def group_label(key):
        values = {
            'moving_averages': ('Moving averages', '移动均线'),
            'momentum': ('Momentum', '动量'),
            'support_resistance': ('Support and resistance', '支撑与阻力'),
            'fibonacci': ('Fibonacci levels', '斐波那契水平'),
            'volume_price': ('Price and volume', '量价观察'),
        }
        return t(*values.get(key, (key, key)))

    def local_time(value):
        return (
            datetime.fromisoformat(value.replace('Z', '+00:00'))
            .astimezone(ZoneInfo(settings().display_timezone))
            .strftime('%Y-%m-%d %H:%M %Z')
            if value else '—'
        )

    from web.formatting import METRICS, metric_label as format_metric
    metric_label = lambda key: format_metric(key, t)

    from lib.symbols import default_watchlist_symbols
    from lib.volume_display import describe

    meta = plugin_metadata()
    active_names = {m['id']: t(m['name_en'], m['name_zh']) for m in meta}
    # Build both by-key lookup dict (condition_map) and ordered list (condition_names) for compatibility.
    condition_map = {
        m['id']: {c['key']: t(c['en'], c['zh']) for c in m['conditions']}
        for m in meta
    }
    condition_names = {
        m['id']: [t(c['en'], c['zh']) for c in m['conditions']]
        for m in meta
    }
    # Include fallback condition specs for any disabled plugin whose historical results may still be viewed.
    for plugin in all_plugins():
        if plugin.strategy_id not in condition_map:
            specs = plugin.condition_specs(plugin.default_params)
            condition_map[plugin.strategy_id] = {s.key: t(s.label_en, s.label_zh) for s in specs}
            condition_names[plugin.strategy_id] = [t(s.label_en, s.label_zh) for s in specs]

    strategies_meta = [
        {
            'id': m['id'],
            'name': t(m['name_en'], m['name_zh']),
            'short_label': m['short_label'],
            'preset': m['preset'],
            'rule_version': m['rule_version'],
            'parameter_id': m['parameter_id'],
            'conditions': {c['key']: t(c['en'], c['zh']) for c in m['conditions']},
        }
        for m in meta
    ]

    return dict(
        volume_view=describe,
        default_watchlist=default_watchlist_symbols(),
        lang=lang,
        t=t,
        status_label=label,
        near=near,
        strategy_score=score,
        names=active_names,
        strategies_meta=strategies_meta,
        condition_map=condition_map,
        condition_names=condition_names,
        local_time=local_time,
        expected_date=completed_session(),
        regime_label=regime_label,
        group_label=group_label,
        display_timezone=settings().display_timezone,
        metric_label=metric_label,
        metric_labels={key: t(*value) for key, value in METRICS.items()},
    )


def render(request, template, data=None):
    return templates.TemplateResponse(request=request, name=template, context={**context(request), **(data or {})})
