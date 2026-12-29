from flask import Blueprint, render_template, request, redirect, url_for, flash, session, jsonify, Response
from functools import wraps
from urllib.parse import urlparse
from security_policy import password_policy_error
import requests
from models import (
    db,
    User,
    ActivationCode,
    ActivationCodeRequest,
    PredictionRecord,
    SHARED_PREDICTION_USER_ID,
    SystemConfig,
    InviteCode,
    ZodiacSetting,
    ManualBetRecord,
    LotteryDraw,
    BacktestRun,
    UserNotification,
    personalized_predictions_enabled,
    PREDICTION_HIT_BASELINES,
    build_coverage_recommendation,
)
from datetime import datetime, timedelta, timezone
import csv
import json
import io
import threading
from collections import OrderedDict
from sqlalchemy import func, case, or_, and_
from retention_service import cleanup_expired_data

admin_bp = Blueprint('admin', __name__, url_prefix='/admin')

_retrain_learning_lock = threading.RLock()
_retrain_learning_status = {
    'status': 'idle',
    'regions': [],
    'current_region': '',
    'started_at': '',
    'finished_at': '',
    'errors': [],
    'message': '尚未启动重算任务',
}
_RETRAIN_LEARNING_STATUS_KEY = 'retrain_learning_status'


def _retrain_learning_status_label(status):
    return {
        'idle': '空闲',
        'running': '运行中',
        'completed': '已完成',
        'failed': '失败',
    }.get(str(status or '').strip(), str(status or '').strip() or '未知')


def _retrain_region_label(region):
    return {
        'hk': '香港',
        'macau': '澳门',
        'all': '全部',
    }.get(str(region or '').strip(), str(region or '').strip() or '-')


def _retrain_region_labels(regions):
    return [_retrain_region_label(region) for region in (regions or [])]


# 繁体/简体生肖对照（用于导入开奖数据）
ZODIAC_TRAD_TO_SIMP = {
    '鼠': '鼠', '牛': '牛', '虎': '虎', '兔': '兔', '龍': '龙', '蛇': '蛇',
    '馬': '马', '羊': '羊', '猴': '猴', '雞': '鸡', '狗': '狗', '豬': '猪',
}
_VALID_ZODIAC_VALUES = set(ZODIAC_TRAD_TO_SIMP.values())


def _lottery_draw_zodiac_complete(draw):
    """开奖记录的生肖是否完整（特码生肖及 raw_zodiac 7 项都非空）"""
    if not draw or not draw.special_number or not draw.special_zodiac or not draw.raw_zodiac:
        return False
    return all(bool(z.strip()) for z in draw.raw_zodiac.split(','))


def _complete_draw_zodiacs(normal_numbers, special_number, api_zodiacs, draw_date, year_cache):
    """补齐开奖记录的生肖：

    接口返回的生肖位置缺失/为空时，按该期开奖日期所在农历年的
    澳门号码生肖映射兜底（优先数据库设置，其次澳门接口，最后默认规则）。
    返回 (raw_zodiac_csv, special_zodiac)。
    """
    if api_zodiacs is None:
        api_zodiacs = []

    zodiac_year = ZodiacSetting.get_zodiac_year_for_date(str(draw_date or '').strip() or None)
    number_to_zodiac = year_cache.get(zodiac_year)
    if number_to_zodiac is None:
        settings_mapping = ZodiacSetting.get_all_settings_for_year(zodiac_year) or {}
        number_to_zodiac = {}
        for number in range(1, 50):
            number_to_zodiac[number] = (
                settings_mapping.get(number)
                or ZodiacSetting.get_default_zodiac_for_number(number, zodiac_year)
                or ''
            )
        year_cache[zodiac_year] = number_to_zodiac

    all_numbers = list(normal_numbers) + ([special_number] if special_number else [])
    zodiacs = []
    for index, num_str in enumerate(all_numbers):
        api_zodiac = str(api_zodiacs[index]).strip() if index < len(api_zodiacs) else ''
        api_zodiac = ZODIAC_TRAD_TO_SIMP.get(api_zodiac, api_zodiac)
        if api_zodiac in _VALID_ZODIAC_VALUES:
            zodiacs.append(api_zodiac)
            continue
        try:
            number = int(num_str)
        except (TypeError, ValueError):
            zodiacs.append('')
            continue
        zodiacs.append(number_to_zodiac.get(number, ''))

    raw_zodiac = ','.join(zodiacs)
    special_zodiac = zodiacs[-1] if special_number and zodiacs else ''
    return raw_zodiac, special_zodiac


def _set_retrain_learning_status(**updates):
    with _retrain_learning_lock:
        _retrain_learning_status.update(updates)
        _retrain_learning_status['status_label'] = _retrain_learning_status_label(
            _retrain_learning_status.get('status')
        )
        _retrain_learning_status['region_labels'] = _retrain_region_labels(
            _retrain_learning_status.get('regions')
        )
        _retrain_learning_status['current_region_label'] = _retrain_region_label(
            _retrain_learning_status.get('current_region')
        ) if _retrain_learning_status.get('current_region') else ''
        status_snapshot = dict(_retrain_learning_status)
    try:
        SystemConfig.set_config(
            _RETRAIN_LEARNING_STATUS_KEY,
            json.dumps(status_snapshot, ensure_ascii=False),
            '后台学习参数重算状态',
        )
    except Exception as exc:
        print(f"保存学习参数重算状态失败: {exc}")
    print(f"学习参数重算状态: {status_snapshot.get('status_label')} - {status_snapshot.get('message')}")
    return status_snapshot


def _get_retrain_learning_status():
    with _retrain_learning_lock:
        _retrain_learning_status['status_label'] = _retrain_learning_status_label(
            _retrain_learning_status.get('status')
        )
        status_snapshot = dict(_retrain_learning_status)
    if status_snapshot.get('status') != 'idle':
        return status_snapshot
    try:
        raw = SystemConfig.get_config(_RETRAIN_LEARNING_STATUS_KEY, '')
        if raw:
            stored = json.loads(raw)
            if isinstance(stored, dict):
                stored['status_label'] = _retrain_learning_status_label(stored.get('status'))
                stored['region_labels'] = _retrain_region_labels(stored.get('regions'))
                stored['current_region_label'] = _retrain_region_label(stored.get('current_region')) if stored.get('current_region') else ''
                return stored
    except Exception:
        pass
    return status_snapshot

DATA_EXPORT_MODELS = [
    ('users', User),
    ('activation_codes', ActivationCode),
    ('activation_code_requests', ActivationCodeRequest),
    ('prediction_records', PredictionRecord),
    ('backtest_runs', BacktestRun),
    ('invite_codes', InviteCode),
    ('system_configs', SystemConfig),
    ('zodiac_settings', ZodiacSetting),
    ('manual_bet_records', ManualBetRecord),
    ('lottery_draws', LotteryDraw),
]

DATA_EXPORT_LABELS = {
    'users': '用户',
    'activation_codes': '激活码',
    'activation_code_requests': '激活码申请',
    'prediction_records': '预测记录',
    'backtest_runs': '历史模拟记录',
    'invite_codes': '邀请码',
    'system_configs': '系统配置',
    'zodiac_settings': '生肖设置',
    'manual_bet_records': '下注记录',
    'lottery_draws': '开奖数据',
}

LEARNING_PANEL_TERM_LABELS = {
    'hot': '热门',
    'cold': '冷门',
    'trend': '走势',
    'balanced': '均衡',
    'hybrid': '综合',
    'ml': '机器学习',
    'ai': 'AI智能',
    'feedback': '反馈',
    'color': '波色',
    'normal': '平码',
    'overdue': '遗漏',
    'parity': '单双',
    'zodiac': '生肖',
}

PREDICTION_STRATEGY_LABELS = {
    'hot': '热门预测',
    'cold': '冷门预测',
    'trend': '走势预测',
    'balanced': '均衡预测',
    'hybrid': '综合预测',
    'ml': '机器学习预测',
    'ai': 'AI预测',
}

LEARNING_PANEL_TERM_LABELS['markov'] = '马尔科夫'
LEARNING_PANEL_TERM_LABELS['transition'] = '转移概率'
LEARNING_PANEL_TERM_LABELS['second_order'] = '二阶转移'
LEARNING_PANEL_TERM_LABELS['phase_transition'] = '阶段转移'
LEARNING_PANEL_TERM_LABELS['attribute_transition'] = '属性转移'
LEARNING_PANEL_TERM_LABELS['special_transition'] = '特码转移'
LEARNING_PANEL_TERM_LABELS['failure'] = '失误修正'
PREDICTION_STRATEGY_LABELS['markov'] = '马尔科夫预测'


def _actual_in_normal_expr():
    """SQL 条件：特码（actual_special_number）出现在普通号（normal_numbers）中。"""
    try:
        dialect = db.engine.dialect.name
    except Exception:
        dialect = ''
    if dialect in ('mysql', 'mariadb'):
        return func.find_in_set(
            PredictionRecord.actual_special_number,
            PredictionRecord.normal_numbers
        ) > 0

    actual_as_string = db.cast(PredictionRecord.actual_special_number, db.String)
    return or_(
        PredictionRecord.normal_numbers.contains(',' + actual_as_string + ','),
        PredictionRecord.normal_numbers.startswith(actual_as_string + ','),
        PredictionRecord.normal_numbers.endswith(',' + actual_as_string)
    )


def _zodiac_hit_expr():
    """SQL 条件：预测特码生肖与实际特码生肖一致（两边都非空）。"""
    return and_(
        PredictionRecord.special_zodiac.isnot(None),
        PredictionRecord.actual_special_zodiac.isnot(None),
        func.trim(PredictionRecord.special_zodiac) != '',
        func.trim(PredictionRecord.actual_special_zodiac) != '',
        func.trim(PredictionRecord.special_zodiac) == func.trim(PredictionRecord.actual_special_zodiac)
    )


def _normalize_visual_weights(weight_map):
    cleaned = OrderedDict()
    total = 0.0
    for label, value in (weight_map or {}).items():
        try:
            numeric = max(0.0, float(value))
        except Exception:
            numeric = 0.0
        cleaned[label] = numeric
        total += numeric

    if total <= 0:
        return []

    items = []
    for label, numeric in cleaned.items():
        percent = round((numeric / total) * 100, 1)
        value = f"{int(percent)}%" if float(percent).is_integer() else f"{percent}%"
        items.append({
            'key': label,
            'label': label,
            'value': value,
        })
    return items


def _build_ml_visual_weights(config):
    runtime_profile = str(config.get('primary_runtime_profile') or 'base').strip()
    feature_profile = str(config.get('primary_feature_profile') or 'full').strip()

    weight_map = OrderedDict([
        ('历史样本', 26),
        ('近期走势', 18),
        ('策略共识', 18),
        ('单双参考', 13),
        ('波色参考', 13),
        ('生肖参考', 12),
    ])

    if runtime_profile == 'recent_bias':
        weight_map['近期走势'] += 8
        weight_map['历史样本'] -= 4
        weight_map['策略共识'] -= 4
    elif runtime_profile == 'context_bias':
        weight_map['单双参考'] += 4
        weight_map['波色参考'] += 4
        weight_map['生肖参考'] += 4
        weight_map['历史样本'] -= 6
        weight_map['近期走势'] -= 3
        weight_map['策略共识'] -= 3
    elif runtime_profile == 'recency_trim':
        weight_map['近期走势'] += 6
        weight_map['历史样本'] -= 6
    elif runtime_profile == 'learned_feature_bias':
        weight_map['策略共识'] += 5
        weight_map['单双参考'] += 2
        weight_map['波色参考'] += 2
        weight_map['历史样本'] -= 5
        weight_map['近期走势'] -= 2
        weight_map['生肖参考'] -= 2

    if feature_profile == 'compact_attributes':
        weight_map['单双参考'] -= 3
        weight_map['波色参考'] -= 3
        weight_map['生肖参考'] -= 2
        weight_map['历史样本'] += 4
        weight_map['近期走势'] += 2
        weight_map['策略共识'] += 2
    elif feature_profile == 'compact_structure':
        weight_map['策略共识'] -= 4
        weight_map['近期走势'] -= 2
        weight_map['历史样本'] -= 1
        weight_map['单双参考'] += 2
        weight_map['波色参考'] += 2
        weight_map['生肖参考'] += 3
    elif feature_profile == 'compact_recency':
        weight_map['近期走势'] -= 6
        weight_map['历史样本'] += 4
        weight_map['策略共识'] += 2

    return _normalize_visual_weights(weight_map)


def _build_ai_visual_weights(config):
    history_window = max(1, int(config.get('history_window') or 12))
    temperature = max(0.0, float(config.get('temperature') or 0.35))

    weight_map = OrderedDict([
        ('历史样本', 30),
        ('近期走势', 18),
        ('单双参考', 14),
        ('波色参考', 14),
        ('生肖参考', 10),
        ('策略共识', 14),
    ])

    if history_window >= 18:
        weight_map['历史样本'] += 6
        weight_map['策略共识'] += 2
        weight_map['近期走势'] -= 3
        weight_map['波色参考'] -= 2
        weight_map['生肖参考'] -= 1
        weight_map['单双参考'] -= 2
    elif history_window <= 8:
        weight_map['近期走势'] += 5
        weight_map['单双参考'] += 2
        weight_map['波色参考'] += 2
        weight_map['历史样本'] -= 5
        weight_map['策略共识'] -= 4

    if temperature <= 0.3:
        weight_map['策略共识'] += 4
        weight_map['历史样本'] += 2
        weight_map['近期走势'] -= 2
        weight_map['生肖参考'] -= 2
        weight_map['波色参考'] -= 1
        weight_map['单双参考'] -= 1
    elif temperature >= 0.7:
        weight_map['近期走势'] += 4
        weight_map['生肖参考'] += 2
        weight_map['波色参考'] += 2
        weight_map['历史样本'] -= 4
        weight_map['策略共识'] -= 4

    return _normalize_visual_weights(weight_map)


def _count_distinct_prediction_periods(query):
    return query.with_entities(
        PredictionRecord.region,
        PredictionRecord.period,
    ).distinct().count()


def _build_strategy_visual_weights(strategy, config):
    weights = config.get('weights') or {}
    if weights:
        if strategy == 'markov':
            visible_keys = (
                'transition',
                'special_transition',
                'feedback',
                'second_order',
                'phase_transition',
                'failure',
            )
            weights = OrderedDict(
                (key, weights[key])
                for key in visible_keys
                if key in weights
            )
        return [
            {
                'key': key,
                'label': LEARNING_PANEL_TERM_LABELS.get(key, key),
                'value': value
            }
            for key, value in sorted(weights.items())
        ]
    if strategy == 'ml':
        return _build_ml_visual_weights(config)
    if strategy == 'ai':
        return _build_ai_visual_weights(config)
    return []


def _serialize_model_row(instance):
    payload = {}
    for column in instance.__table__.columns:
        value = getattr(instance, column.name)
        if isinstance(value, datetime):
            payload[column.name] = value.isoformat()
        else:
            payload[column.name] = value
    return payload


def _parse_datetime_value(value):
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(f"无法解析时间字段: {value}")


def _deserialize_model_row(model, row):
    values = {}
    for column in model.__table__.columns:
        name = column.name
        if name not in row:
            continue
        value = row.get(name)
        if value is None:
            values[name] = None
            continue
        python_type = None
        try:
            python_type = column.type.python_type
        except Exception:
            python_type = None
        if python_type is datetime:
            values[name] = _parse_datetime_value(value)
        elif python_type is bool:
            if isinstance(value, str):
                values[name] = value.strip().lower() in ("1", "true", "yes", "y", "on")
            else:
                values[name] = bool(value)
        elif python_type is int:
            values[name] = int(value)
        elif python_type is float:
            values[name] = float(value)
        else:
            values[name] = value
    return model(**values)


def _build_data_export_payload():
    exported_at = datetime.now().isoformat()
    data = {}
    counts = {}
    for key, model in DATA_EXPORT_MODELS:
        rows = model.query.order_by(model.id.asc()).all()
        data[key] = [_serialize_model_row(row) for row in rows]
        counts[key] = len(data[key])
    return {
        "meta": {
            "exported_at": exported_at,
            "version": 1,
        },
        "counts": counts,
        "data": data,
    }


def _validate_import_payload(payload):
    if not isinstance(payload, dict):
        raise ValueError("导入文件格式不正确")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("导入文件缺少 data 节点")

    users = data.get("users") or []
    if not any(bool(item.get("is_admin")) for item in users):
        raise ValueError("导入数据里至少需要保留一个管理员账号")


def _clear_all_data():
    delete_order = [
        UserNotification,
        ManualBetRecord,
        PredictionRecord,
        ActivationCodeRequest,
        ActivationCode,
        InviteCode,
        LotteryDraw,
        ZodiacSetting,
        SystemConfig,
        BacktestRun,
        User,
    ]
    for model in delete_order:
        db.session.query(model).delete()


def _import_data_payload(payload, mode):
    _validate_import_payload(payload)
    data = payload["data"]
    imported_counts = {}

    if mode == "replace":
        _clear_all_data()

    for key, model in DATA_EXPORT_MODELS:
        rows = data.get(key) or []
        imported_counts[key] = len(rows)
        for row in rows:
            instance = _deserialize_model_row(model, row)
            db.session.merge(instance)

    db.session.commit()
    ZodiacSetting._macau_year_match_cache.clear()
    return imported_counts


def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        try:
            # 检查用户是否登录
            if 'user_id' not in session:
                flash('请先登录', 'error')
                return redirect(url_for('auth.login'))
            
            # 检查用户是否是管理员
            user = User.query.get(session['user_id'])
            if not user or not user.is_admin:
                flash('需要管理员权限才能访问此页面', 'error')
                return redirect(url_for('auth.login'))
            return f(*args, **kwargs)
        except Exception as e:
            flash(f'权限检查失败: {str(e)}', 'error')
            return redirect(url_for('auth.login'))
    return decorated_function


def _safe_redirect_back(default_endpoint):
    referrer = request.referrer or ''
    if referrer:
        parsed = urlparse(referrer)
        if not parsed.netloc or parsed.netloc == request.host:
            return redirect(referrer)
    return redirect(url_for(default_endpoint))


def _strategy_learning_panel_data():
    from app import _load_strategy_config, _get_strategy_label

    regions = [('hk', '香港'), ('macau', '澳门')]
    strategies = ['hot', 'cold', 'trend', 'balanced', 'hybrid', 'markov', 'ml', 'ai']
    panel = []

    for region_key, region_label in regions:
        items = []
        for strategy in strategies:
            config = _load_strategy_config(strategy, region_key)
            weight_items = _build_strategy_visual_weights(strategy, config)
            mix = config.get('mix') or {}
            mix_items = [
                {
                    'key': key,
                    'label': LEARNING_PANEL_TERM_LABELS.get(key, key),
                    'value': value
                }
                for key, value in mix.items()
            ]
            items.append({
                'key': strategy,
                'display_key': LEARNING_PANEL_TERM_LABELS.get(strategy, strategy),
                'label': _get_strategy_label(strategy),
                'updated_at': config.get('updated_at', ''),
                'last_accuracy': round(float(config.get('last_accuracy') or 0.0) * 100, 1),
                'last_total': int(config.get('last_total') or 0),
                'accuracy_delta': round(float(config.get('accuracy_delta') or 0.0) * 100, 1),
                'window': config.get('window'),
                'trend_window': config.get('trend_window'),
                'history_window': config.get('history_window'),
                'feature_window': config.get('feature_window'),
                'transition_decay': config.get('transition_decay'),
                'transition_min_samples': config.get('transition_min_samples'),
                'source_special_weight': config.get('source_special_weight'),
                'promotion_cooldown_hours': config.get('promotion_cooldown_hours'),
                'promotion_min_gain': config.get('promotion_min_gain'),
                'learning_adaptation_mode': config.get('learning_adaptation_mode', 'balanced'),
                'pool': config.get('pool'),
                'special_pool': config.get('special_pool'),
                'epochs': config.get('epochs'),
                'learning_rate': config.get('learning_rate'),
                'bucket_counts': config.get('bucket_counts') or [],
                'mix': mix,
                'mix_items': mix_items,
                'weights': weight_items,
            })
        panel.append({
            'region_key': region_key,
            'region_label': region_label,
            'items': items,
        })
    return panel

@admin_bp.route('/dashboard')
@admin_required
def dashboard():
    try:
        # 获取统计数据
        now = datetime.now()
        week_ago = now - timedelta(days=7)
        expiring_cutoff = now + timedelta(days=3)

        total_users = User.query.count()
        active_users = User.query.filter_by(is_active=True).count()
        inactive_users = total_users - active_users
        total_codes = ActivationCode.query.count()
        used_codes = ActivationCode.query.filter_by(is_used=True).count()
        unused_codes = total_codes - used_codes
        total_predictions = _count_distinct_prediction_periods(PredictionRecord.query)
        recent_signups_7d = User.query.filter(User.created_at >= week_ago).count()
        recent_predictions_7d = _count_distinct_prediction_periods(
            PredictionRecord.query.filter(PredictionRecord.created_at >= week_ago)
        )
        pending_predictions = PredictionRecord.query.filter(
            (PredictionRecord.is_result_updated.is_(False)) | (PredictionRecord.is_result_updated.is_(None))
        ).count()
        expiring_users_count = User.query.filter(
            User.is_active.is_(True),
            User.activation_expires_at.isnot(None),
            User.activation_expires_at >= now,
            User.activation_expires_at <= expiring_cutoff
        ).count()
        expired_active_users = User.query.filter(
            User.is_active.is_(True),
            User.activation_expires_at.isnot(None),
            User.activation_expires_at < now
        ).count()
        
        # 命中率统计全部下推到 SQL 聚合，避免把整表记录拉进 Python 逐条比较
        def _accuracy_stats(strategy=None):
            resolved_condition = and_(
                PredictionRecord.is_result_updated.is_(True),
                PredictionRecord.special_number.isnot(None),
                PredictionRecord.actual_special_number.isnot(None),
            )
            hit_condition = and_(
                resolved_condition,
                func.trim(PredictionRecord.special_number) == func.trim(PredictionRecord.actual_special_number),
            )
            top6_condition = and_(resolved_condition, _actual_in_normal_expr())
            zodiac_condition = and_(resolved_condition, _zodiac_hit_expr())
            query = db.session.query(
                func.count(PredictionRecord.id),
                func.sum(case((hit_condition, 1), else_=0)),
                func.sum(case((top6_condition, 1), else_=0)),
                func.sum(case((zodiac_condition, 1), else_=0)),
            ).filter(resolved_condition)
            if strategy:
                query = query.filter(PredictionRecord.strategy == strategy)
            total_count, top1_count, top6_count, zodiac_count = query.one()
            total_count = int(total_count or 0)
            top1_count = int(top1_count or 0)
            top6_count = int(top6_count or 0)
            zodiac_count = int(zodiac_count or 0)

            def _rate(count):
                return round(count / total_count * 100, 1) if total_count > 0 else 0.0

            return {
                'total': total_count,
                'top1': _rate(top1_count),
                'top6': _rate(top6_count),
                'zodiac': _rate(zodiac_count),
                'coverage': _rate(top1_count + top6_count),
            }

        accuracy_breakdown = _accuracy_stats()
        avg_accuracy = accuracy_breakdown['top1']
        balanced_accuracy = _accuracy_stats('balanced')['top1']
        ai_accuracy = _accuracy_stats('ai')['top1']
        
        total_invite_codes = InviteCode.query.count()
        used_invite_codes = InviteCode.query.filter_by(is_used=True).count()
        unused_invite_codes = total_invite_codes - used_invite_codes
        actionable_cards = [
            {
                'title': '待开奖预测',
                'value': pending_predictions,
                'hint': '优先检查开奖同步和结果回填',
                'url': url_for('admin.predictions'),
                'tone': 'warning',
            },
            {
                'title': '3天内到期用户',
                'value': expiring_users_count,
                'hint': '适合主动提醒续费或重新激活',
                'url': url_for('admin.users'),
                'tone': 'danger' if expiring_users_count else 'success',
            },
            {
                'title': '失效但仍激活',
                'value': expired_active_users,
                'hint': '大于 0 时建议尽快核查账号状态',
                'url': url_for('admin.users'),
                'tone': 'danger' if expired_active_users else 'success',
            },
            {
                'title': '未使用邀请码',
                'value': unused_invite_codes,
                'hint': '可直接用于拉新或补充库存',
                'url': url_for('admin.invite_codes'),
                'tone': 'info',
            },
        ]
        total_invites = User.query.filter(User.invited_by.isnot(None)).count()
        
        invite_stats = {
            'total_invite_codes': total_invite_codes,
            'used_invite_codes': used_invite_codes,
            'unused_invite_codes': unused_invite_codes,
            'total_invites': total_invites
        }
        
        stats = {
            'total_users': total_users,
            'active_users': active_users,
            'inactive_users': inactive_users,
            'total_codes': total_codes,
            'used_codes': used_codes,
            'unused_codes': unused_codes,
            'total_predictions': total_predictions,
            'avg_accuracy': avg_accuracy,
            'balanced_accuracy': balanced_accuracy,
            'ai_accuracy': ai_accuracy,
            'accuracy_breakdown': accuracy_breakdown,
            'hit_baselines': PREDICTION_HIT_BASELINES,
            'recent_signups_7d': recent_signups_7d,
            'recent_predictions_7d': recent_predictions_7d,
            'pending_predictions': pending_predictions,
            'expiring_users_count': expiring_users_count,
            'expired_active_users': expired_active_users,
            'total_invite_codes': total_invite_codes,
            'used_invite_codes': used_invite_codes,
            'unused_invite_codes': unused_invite_codes,
            'actionable_cards': actionable_cards,
            'invite_stats': invite_stats
        }
        
        return render_template('admin/dashboard.html', stats=stats)
    except Exception as e:
        flash(f'加载控制台数据失败: {str(e)}', 'error')
        return render_template('admin/dashboard.html', stats={
            'total_users': 0,
            'active_users': 0,
            'inactive_users': 0,
            'total_codes': 0,
            'used_codes': 0,
            'unused_codes': 0,
            'total_predictions': 0,
            'avg_accuracy': 0.0,
            'balanced_accuracy': 0.0,
            'ai_accuracy': 0.0,
            'accuracy_breakdown': {'total': 0, 'top1': 0.0, 'top6': 0.0, 'zodiac': 0.0, 'coverage': 0.0},
            'hit_baselines': PREDICTION_HIT_BASELINES,
            'recent_signups_7d': 0,
            'recent_predictions_7d': 0,
            'pending_predictions': 0,
            'expiring_users_count': 0,
            'expired_active_users': 0,
            'total_invite_codes': 0,
            'used_invite_codes': 0,
            'unused_invite_codes': 0,
            'actionable_cards': [],
            'invite_stats': {
                'total_invite_codes': 0,
                'used_invite_codes': 0,
                'unused_invite_codes': 0,
                'total_invites': 0
            }
        })


@admin_bp.route('/data_transfer')
@admin_required
def data_transfer():
    summary = []
    for key, model in DATA_EXPORT_MODELS:
        try:
            count = model.query.count()
        except Exception:
            count = 0
        summary.append({
            'key': key,
            'label': DATA_EXPORT_LABELS.get(key, key),
            'count': count,
        })
    return render_template('admin/data_transfer.html', summary=summary)


@admin_bp.route('/system_logs')
@admin_required
def system_logs():
    from app import get_system_log_file_path, get_system_logs

    limit = request.args.get('limit', 200, type=int)
    logs = get_system_logs(limit=limit)
    return render_template(
        'admin/system_logs.html',
        logs=logs,
        log_limit=limit,
        log_file_path=get_system_log_file_path(),
    )


@admin_bp.route('/system_logs/data')
@admin_required
def system_logs_data():
    from app import get_system_logs

    limit = request.args.get('limit', 200, type=int)
    logs = get_system_logs(limit=limit)
    return jsonify({
        'success': True,
        'logs': logs,
        'count': len(logs),
    })


@admin_bp.route('/system_logs/clear', methods=['POST'])
@admin_required
def clear_system_logs_view():
    from app import clear_system_logs

    clear_system_logs()
    return jsonify({
        'success': True,
        'message': '系统日志已清空'
    })


@admin_bp.route('/data_transfer/export')
@admin_required
def export_all_data():
    try:
        payload = _build_data_export_payload()
        exported_at = datetime.now().strftime('%Y%m%d_%H%M%S')
        return Response(
            json.dumps(payload, ensure_ascii=False, indent=2),
            mimetype='application/json',
            headers={
                'Content-Disposition': f'attachment; filename=mark_six_backup_{exported_at}.json'
            }
        )
    except Exception as e:
        flash(f'导出全部数据失败: {str(e)}', 'error')
        return redirect(url_for('admin.data_transfer'))


@admin_bp.route('/data_transfer/import', methods=['POST'])
@admin_required
def import_all_data():
    try:
        upload = request.files.get('file')
        if not upload or not upload.filename:
            flash('请选择要导入的 JSON 备份文件', 'error')
            return redirect(url_for('admin.data_transfer'))

        payload = json.load(upload.stream)
        mode = str(request.form.get('import_mode') or 'merge').strip().lower()
        if mode not in ('merge', 'replace'):
            mode = 'merge'

        imported_counts = _import_data_payload(payload, mode)
        flash(
            f"全部数据导入成功，模式：{'覆盖现有数据' if mode == 'replace' else '按主键合并'}。",
            'success'
        )
        flash(
            "；".join(f"{key} {count} 条" for key, count in imported_counts.items()),
            'success'
        )
    except Exception as e:
        db.session.rollback()
        flash(f'导入全部数据失败: {str(e)}', 'error')
    return redirect(url_for('admin.data_transfer'))


@admin_bp.route('/macau_draw_import')
@admin_required
def macau_draw_import_page():
    """澳门开奖数据导入页面"""
    from datetime import datetime, timedelta
    current_year = datetime.now().year
    # 可导入的年份范围
    available_years = list(range(current_year - 10, current_year + 2))
    
    return render_template('admin/macau_draw_import.html', 
                         current_year=current_year,
                         available_years=available_years)


@admin_bp.route('/macau_draw_import/collect', methods=['POST'])
@admin_required
def macau_draw_import():
    """澳门开奖数据按年份导入"""
    try:
        year = request.form.get('year', type=int)
        if not year or year < 2000 or year > 2100:
            flash('年份不正确，请选择有效的年份。', 'error')
            return redirect(url_for('admin.macau_draw_import_page'))
        
        # 从API获取澳门开奖数据
        MACAU_API_URL_TEMPLATE = "https://api.macaumarksix.com/history/macaujc2/y/{year}"
        url = MACAU_API_URL_TEMPLATE.format(year=year)
        
        response = requests.get(url, timeout=15)
        response.raise_for_status()
        api_data = response.json()
        
        if not api_data or not api_data.get("data"):
            flash(f'澳门API未返回 {year} 年的数据，请检查网络连接或稍后重试。', 'warning')
            return redirect(url_for('admin.macau_draw_import_page'))
        
        records = api_data.get("data", [])
        if not records:
            flash(f'未获取到 {year} 年的澳门开奖数据。', 'warning')
            return redirect(url_for('admin.macau_draw_import_page'))
        
        # 处理并保存数据
        created_count = 0
        updated_count = 0
        skipped_count = 0
        
        zodiac_year_cache = {}  # 农历年 -> 号码生肖映射（澳门兜底口径），整次导入复用
        force_overwrite = str(request.form.get('force_overwrite', '') or '') == '1'
        
        for record in records:
            try:
                draw_id = LotteryDraw.normalize_draw_id(
                    record.get('expect'), record.get('openTime')
                )
                if not draw_id:
                    continue

                # 期号与所选年份必须一致（例如 2024101 属于 2024 年），
                # 否则丢弃，避免数据源年份错位把其他年度的开奖导入进来
                if not draw_id.startswith(str(year)):
                    skipped_count += 1
                    continue
                
                # 提取号码
                raw_numbers = str(record.get('openCode', '')).split(',')
                normal_numbers = [f"{int(n):02d}" for n in raw_numbers[:6] if n and int(n) >= 1 and int(n) <= 49]
                special_number = f"{int(raw_numbers[6]):02d}" if len(raw_numbers) > 6 and int(raw_numbers[6]) >= 1 and int(raw_numbers[6]) <= 49 else ''
                
                if not normal_numbers or not special_number:
                    continue
                
                # 提取生肖（接口缺失的号码按农历年澳门生肖兜底）
                raw_zodiacs_trad = str(record.get('zodiac', '')).split(',')
                
                # 提取波色
                raw_wave = str(record.get('wave', ''))
                
                # 提取日期
                draw_date = str(record.get('openTime', '')).strip()
                raw_zodiac, special_zodiac = _complete_draw_zodiacs(
                    normal_numbers, special_number, raw_zodiacs_trad, draw_date, zodiac_year_cache
                )
                
                # 检查是否已存在
                existing = LotteryDraw.query.filter_by(region='macau', draw_id=draw_id).first()
                
                if existing:
                    # 未勾选强制覆盖时，仅在生肖缺失时更新
                    if force_overwrite or not _lottery_draw_zodiac_complete(existing):
                        existing.normal_numbers = ','.join(normal_numbers)
                        existing.special_number = special_number
                        existing.special_zodiac = special_zodiac
                        existing.raw_zodiac = raw_zodiac
                        existing.raw_wave = raw_wave
                        if draw_date:
                            existing.draw_date = draw_date
                        updated_count += 1
                else:
                    # 创建新记录
                    new_draw = LotteryDraw(
                        region='macau',
                        draw_id=draw_id,
                        draw_date=draw_date,
                        normal_numbers=','.join(normal_numbers),
                        special_number=special_number,
                        special_zodiac=special_zodiac,
                        raw_zodiac=raw_zodiac,
                        raw_wave=raw_wave,
                    )
                    db.session.add(new_draw)
                    created_count += 1
            except Exception as e:
                print(f"处理澳门开奖记录失败: {e}")
                continue
        
        db.session.commit()
        ZodiacSetting._macau_year_match_cache.clear()
        
        flash(
            f'澳门开奖数据 {year} 年导入完成：新增 {created_count} 期，更新 {updated_count} 期，'
            f'跳过 {skipped_count} 条（期号与所选年份不符），共计 {len(records)} 期。',
            'success'
        )
    except requests.exceptions.RequestException as e:
        flash(f'网络请求失败: {str(e)}，请检查网络连接', 'error')
    except Exception as e:
        db.session.rollback()
        flash(f'澳门开奖数据导入失败: {str(e)}', 'error')
    
    return redirect(url_for('admin.macau_draw_import_page'))


@admin_bp.route('/hk_draw_import')
@admin_required
def hk_draw_import_page():
    """香港开奖数据导入页面"""
    from datetime import datetime, timedelta
    current_year = datetime.now().year
    # 可导入的年份范围
    available_years = list(range(current_year - 10, current_year + 2))

    return render_template('admin/hk_draw_import.html',
                         current_year=current_year,
                         available_years=available_years)


@admin_bp.route('/hk_draw_import/collect', methods=['POST'])
@admin_required
def hk_draw_import():
    """香港开奖数据按年份导入（官方 HKJC 数据优先，第三方源补齐历史）"""
    try:
        year = request.form.get('year', type=int)
        if not year or year < 2000 or year > 2100:
            flash('年份不正确，请选择有效的年份。', 'error')
            return redirect(url_for('admin.hk_draw_import_page'))

        from app import _hkjc_graph_post, _normalize_hkjc_draw_record, _hkjc_number_color

        # 汇总结果：draw_id -> (normal_numbers 升序, special_number, draw_date, api_zodiacs, sno_zodiac)
        merged_draws = {}
        source_flags = {}  # draw_id -> '官方HKJC' / '第三方源'

        # 1) 官方 HKJC 数据优先（号码顺序与官网一致、期号 2026107 格式，无生肖字段）
        try:
            data = _hkjc_graph_post(
                "marksixResult",
                {"lastNDraw": None, "startDate": None, "endDate": None, "drawType": "All"},
            )
            official_draws = []
            for record in ((data or {}).get("lotteryDraws") or []):
                if str(record.get("status", "")).lower() != "result":
                    continue
                item = _normalize_hkjc_draw_record(record)
                if item and item.get("id") and str(item["id"]).startswith(str(year)):
                    official_draws.append(item)
            # 官方返回的 drawnNo 即官网展示顺序（升序），直接采用
            for item in official_draws:
                draw_id = item["id"]
                merged_draws[draw_id] = {
                    "normal_numbers": list(item.get("no") or []),
                    "special": item.get("sno") or "",
                    "date": item.get("date") or "",
                    "api_zodiacs": [],  # 官方无生肖，全部以兜底逻辑补齐
                    "sno_zodiac": "",
                }
                source_flags[draw_id] = "official HKJC"
        except Exception as e:
            print(f"官方香港接口拉取失败: {e}")

        # 2) 第三方补充源：官方接口仅提供最近约 60 期，历史期由第三方补齐
        try:
            response = requests.get(
                "https://api.macaumarksix.com/history/hkjc/y/{year}".format(year=year),
                timeout=30,
            )
            response.raise_for_status()
            api_data = response.json()
        except requests.exceptions.RequestException as e:
            api_data = None
            print(f"香港历史数据源拉取失败: {e}")

        if not merged_draws and (not api_data or not api_data.get("data")):
            if not merged_draws:
                flash(f'未获取到 {year} 年的香港开奖数据，请检查网络连接或稍后重试。', 'warning')
                return redirect(url_for('admin.hk_draw_import_page'))

        records = (api_data or {}).get("data", []) or []

        # 处理并保存数据
        created_count = 0
        updated_count = 0
        skipped_count = 0

        zodiac_year_cache = {}  # 农历年 -> 号码生肖映射（澳门兜底口径），整次导入复用
        force_overwrite = str(request.form.get('force_overwrite', '') or '') == '1'

        # 3) 第三方补充源的处理：号码按官网展示顺序（升序）排序，使与官方接口一致
        merged_ids = set(merged_draws.keys())
        for record in records:
            try:
                draw_id = LotteryDraw.normalize_draw_id(
                    record.get('expect'), record.get('openTime')
                )
                if not draw_id:
                    continue
                if not draw_id.startswith(str(year)):
                    skipped_count += 1
                    continue
                if draw_id in merged_ids:
                    # 官方已有该期，不再重复处理
                    continue

                raw_numbers = str(record.get('openCode', '')).split(',')
                try:
                    raw_nums = [int(n) for n in raw_numbers if str(n).strip()]
                except ValueError:
                    continue
                if len(raw_nums) < 7:
                    continue
                if not all(1 <= n <= 49 for n in raw_nums[:7]):
                    continue

                # 普通6个 + 特码；普通号码按升序（与官方官网展示一致），生肖跟着号码重排
                zodiac_parts = str(record.get('zodiac', '')).split(',')
                normal_pairs = sorted(
                    (raw_nums[i], zodiac_parts[i] if i < len(zodiac_parts) else '')
                    for i in range(6)
                )
                normal_numbers = [f"{n:02d}" for n, _ in normal_pairs]
                special = f"{raw_nums[6]:02d}"
                api_zodiacs = [z for _, z in normal_pairs]
                sno_zodiac = zodiac_parts[6] if len(zodiac_parts) > 6 else ''

                merged_draws[draw_id] = {
                    "normal_numbers": normal_numbers,
                    "special": special,
                    "date": str(record.get('openTime', '')).strip(),
                    "api_zodiacs": api_zodiacs,
                    "sno_zodiac": sno_zodiac,
                }
                source_flags[draw_id] = "third_party"
            except Exception as e:
                print(f"处理香港历史记录 {record.get('expect')} 失败: {e}")
                continue

        # 4) 统一保存
        for draw_id, entry in merged_draws.items():
            try:
                normal_numbers = entry["normal_numbers"]
                special_number = entry["special"]
                draw_date = entry.get("date") or ""
                if not normal_numbers or not special_number:
                    continue

                raw_zodiac, special_zodiac = _complete_draw_zodiacs(
                    normal_numbers, special_number, entry.get("api_zodiacs") or [], draw_date, zodiac_year_cache
                )
                if not special_zodiac and entry.get("sno_zodiac"):
                    special_zodiac = ZODIAC_TRAD_TO_SIMP.get(entry["sno_zodiac"], entry["sno_zodiac"])

                # 波色：按号码统一重算（红蓝绿球表），不依赖数据源自带顺序
                raw_wave = ",".join(
                    _hkjc_number_color(n) for n in normal_numbers + [special_number]
                )

                existing = LotteryDraw.query.filter_by(region='hk', draw_id=draw_id).first()
                if existing:
                    if force_overwrite or not _lottery_draw_zodiac_complete(existing):
                        existing.normal_numbers = ','.join(normal_numbers)
                        existing.special_number = special_number
                        existing.special_zodiac = special_zodiac or existing.special_zodiac or ''
                        existing.raw_zodiac = raw_zodiac
                        existing.raw_wave = raw_wave
                        if draw_date:
                            existing.draw_date = draw_date
                        updated_count += 1
                else:
                    new_draw = LotteryDraw(
                        region='hk',
                        draw_id=draw_id,
                        draw_date=draw_date,
                        normal_numbers=','.join(normal_numbers),
                        special_number=special_number,
                        special_zodiac=special_zodiac,
                        raw_zodiac=raw_zodiac,
                        raw_wave=raw_wave,
                    )
                    db.session.add(new_draw)
                    created_count += 1
            except Exception as e:
                print(f"保存香港开奖号码记录失败: {e}")
                continue

        db.session.commit()

        official_count = sum(1 for f in source_flags.values() if f == "official HKJC")
        flash(
            f'香港开奖数据 {year} 年导入完成：新增 {created_count} 期，更新 {updated_count} 期，'
            f'跳过 {skipped_count} 条（期号与所选年份不符），共计 {len(merged_draws)} 期'
            f'（其中官方接口 {official_count} 期）。',
            'success'
        )
    except requests.exceptions.RequestException as e:
        flash(f'网络请求失败: {str(e)}，请检查网络连接', 'error')
    except Exception as e:
        flash(f'香港开奖数据导入失败: {str(e)}', 'error')

    return redirect(url_for('admin.hk_draw_import_page'))


@admin_bp.route('/hk_draw_import/fix_zodiac', methods=['POST'])
@admin_required
def hk_draw_import_fix_zodiac():
    """扫描全部香港开奖记录，对生肖缺失/不完整的记录按农历年澳门生肖兜底补齐。

    只补齐缺失部分，已有的完整生肖不覆盖；不涉及导入数据源。
    """
    try:
        draws = LotteryDraw.query.filter_by(region='hk').all()
        zodiac_year_cache = {}
        fixed_count = 0
        complete_count = 0
        skip_count = 0
        for draw in draws:
            try:
                if _lottery_draw_zodiac_complete(draw):
                    complete_count += 1
                    continue
                normal_numbers = [n.strip() for n in str(draw.normal_numbers or '').split(',') if str(n).strip()]
                special_number = str(draw.special_number or '').strip()
                if not normal_numbers or not special_number:
                    skip_count += 1
                    continue

                # 已有生肖保留（api_zodiacs 位置对齐），缺失部分按农历年兜底
                existing_zodiacs = [z.strip() for z in str(draw.raw_zodiac or '').split(',')]
                raw_zodiac, special_zodiac = _complete_draw_zodiacs(
                    normal_numbers, special_number, existing_zodiacs,
                    draw.draw_date or '', zodiac_year_cache,
                )
                if not raw_zodiac:
                    skip_count += 1
                    continue

                draw.raw_zodiac = raw_zodiac
                if special_zodiac:
                    draw.special_zodiac = special_zodiac
                fixed_count += 1
            except Exception as e:
                print(f"补齐香港缺失生肖失败 {draw.draw_id}: {e}")
                skip_count += 1
                continue

        db.session.commit()
        flash(
            f'香港缺失生肖补齐完成：修复 {fixed_count} 期，原本完整 {complete_count} 期，'
            f'跳过 {skip_count} 期（无号码或处理失败）。',
            'success'
        )
        print(f"[香港数据源] 缺失生肖补齐完成: 修复 {fixed_count}, 原本完整 {complete_count}, 跳过 {skip_count}")
    except Exception as e:
        db.session.rollback()
        flash(f'香港缺失生肖补齐失败: {str(e)}', 'error')

    return redirect(url_for('admin.hk_draw_import_page'))


@admin_bp.route('/users')
@admin_required
def users():
    try:
        page = request.args.get('page', 1, type=int)
        search_query = request.args.get('search', '')
        
        # 构建查询
        query = User.query
        
        # 如果有搜索关键词，添加搜索条件
        if search_query:
            search_term = f"%{search_query}%"
            query = query.filter(
                (User.username.like(search_term)) | 
                (User.email.like(search_term))
            )
        
        # 分页
        users = query.paginate(
            page=page, per_page=20, error_out=False
        )
        
        admin_count = User.query.filter(User.is_admin.is_(True)).count()
        return render_template('admin/users.html', users=users, search_query=search_query, admin_count=admin_count)
    except Exception as e:
        flash(f'加载用户数据失败: {str(e)}', 'error')
        # 创建空的分页对象
        # 创建空的分页对象
        class EmptyPagination:
            def __init__(self):
                self.items = []
                self.page = 1
                self.per_page = 20
                self.total = 0
                self.pages = 0
                self.has_prev = False
                self.has_next = False
                self.prev_num = None
                self.next_num = None
        
        empty_users = EmptyPagination()
        return render_template('admin/users.html', users=empty_users, admin_count=0)

@admin_bp.route('/user/<int:user_id>/edit', methods=['GET', 'POST'])
@admin_required
def edit_user(user_id):
    try:
        user = User.query.get_or_404(user_id)
        
        if request.method == 'POST':
            # 获取表单数据
            new_username = request.form.get('username')
            new_email = request.form.get('email')
            new_password = request.form.get('new_password')
            is_active = 'is_active' in request.form
            is_admin = 'is_admin' in request.form

            # 保存原始用户名，用于判断是否是admin账号
            original_username = user.username

            # 对于admin账号，强制保持激活状态
            if original_username == 'admin':
                is_active = True

            # 防止停用admin账号
            if original_username == 'admin' and not is_active:
                flash('不能停用admin账号', 'error')
                return render_template('admin/edit_user.html', user=user)

            if not new_username or not new_email:
                flash('用户名和邮箱不能为空', 'error')
                return render_template('admin/edit_user.html', user=user)

            # 修改用户名/邮箱时检查唯一性，避免事务提交时触发数据库异常
            conflict = User.query.filter(
                (User.username == new_username) | (User.email == new_email),
                User.id != user.id,
            ).first()
            if conflict:
                flash('用户名或邮箱已被其他用户使用', 'error')
                return render_template('admin/edit_user.html', user=user)

            # 新密码必须与注册、重置密码、后台改密保持同一套 8-128 位策略
            if new_password:
                password_error = password_policy_error(new_password)
                if password_error:
                    flash(password_error, 'error')
                    return render_template('admin/edit_user.html', user=user)

            # 防止移除最后一个管理员权限导致系统无人可管理
            if user.is_admin and not is_admin:
                admin_count = User.query.filter(User.is_admin.is_(True)).count()
                if admin_count <= 1:
                    flash('至少保留一个管理员账号，不能移除最后一个管理员权限', 'error')
                    return render_template('admin/edit_user.html', user=user)

            # 更新用户信息
            user.username = new_username
            user.email = new_email

            # 如果由未激活状态变为激活状态，默认开启预测
            if is_active and not user.is_active:
                user.auto_prediction_enabled = True
            user.is_active = is_active

            # 如果是admin账号，保持管理员权限
            if original_username == 'admin':
                user.is_admin = True
            else:
                user.is_admin = is_admin

            # 如果提供了新密码，则更新密码
            if new_password:
                user.set_password(new_password)
            
            # 处理激活过期时间
            activation_expires_at = request.form.get('activation_expires_at')
            if activation_expires_at:
                try:
                    user.activation_expires_at = datetime.strptime(activation_expires_at, '%Y-%m-%dT%H:%M')
                except ValueError:
                    flash('激活过期时间格式无效', 'error')
                    return render_template('admin/edit_user.html', user=user)
            else:
                # 如果用户是激活状态，则设置为永久有效期，否则不设置有效期
                if user.is_active:
                    user.activation_expires_at = None
                else:
                    # 未激活用户不应该有有效期
                    user.activation_expires_at = None
            
            try:
                db.session.commit()
                flash('用户信息更新成功', 'success')
                return redirect(url_for('admin.users'))
            except Exception as e:
                db.session.rollback()
                flash(f'更新失败: {str(e)}', 'error')
        
        return render_template('admin/edit_user.html', user=user)
    except Exception as e:
        flash(f'编辑用户失败: {str(e)}', 'error')
        return redirect(url_for('admin.users'))

@admin_bp.route('/users/add', methods=['POST'])
@admin_required
def add_user():
    """添加新用户"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'message': '无效的数据格式'})

        username = data.get('username', '').strip()
        email = data.get('email', '').strip()
        password = data.get('password', '')
        is_admin = data.get('is_admin', False)

        # 验证输入
        if not username:
            return jsonify({'success': False, 'message': '用户名不能为空'})
        if not email:
            return jsonify({'success': False, 'message': '邮箱不能为空'})
        if not password:
            return jsonify({'success': False, 'message': '密码不能为空'})
        password_error = password_policy_error(password)
        if password_error:
            return jsonify({'success': False, 'message': password_error})

        # 检查用户名是否已存在
        if User.query.filter_by(username=username).first():
            return jsonify({'success': False, 'message': '用户名已存在'})

        # 检查邮箱是否已存在
        if User.query.filter_by(email=email).first():
            return jsonify({'success': False, 'message': '邮箱已被使用'})

        # 创建新用户
        user = User(username=username, email=email, is_active=True, is_admin=is_admin)
        user.set_password(password)

        db.session.add(user)
        db.session.commit()

        return jsonify({'success': True, 'message': '用户添加成功'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})

@admin_bp.route('/users/<int:user_id>/activate', methods=['POST'])
@admin_required
def activate_user(user_id):
    try:
        user = User.query.get_or_404(user_id)
        user.is_active = True
        user.auto_prediction_enabled = True
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})

@admin_bp.route('/users/<int:user_id>/deactivate', methods=['POST'])
@admin_required
def deactivate_user(user_id):
    try:
        user = User.query.get_or_404(user_id)
        
        # 防止停用admin账号
        if user.username == 'admin':
            return jsonify({'success': False, 'message': '不能停用admin账号'})
        
        user.is_active = False
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})

@admin_bp.route('/users/<int:user_id>/reset_password', methods=['POST'])
@admin_required
def reset_user_password(user_id):
    try:
        user = User.query.get_or_404(user_id)
        data = request.get_json()
        
        if not data or 'new_password' not in data:
            return jsonify({'success': False, 'message': '缺少新密码参数'})
        
        new_password = data['new_password']
        if not new_password:
            return jsonify({'success': False, 'message': '新密码不能为空'})
        password_error = password_policy_error(new_password)
        if password_error:
            return jsonify({'success': False, 'message': password_error})
        
        user.set_password(new_password)
        db.session.commit()
        return jsonify({'success': True, 'message': '密码重置成功'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})

@admin_bp.route('/users/<int:user_id>/delete', methods=['DELETE'])
@admin_required
def delete_user(user_id):
    try:
        user = User.query.get_or_404(user_id)
        
        if user.is_admin:
            admin_count = User.query.filter(User.is_admin.is_(True)).count()
            if admin_count <= 1:
                return jsonify({
                    'success': False,
                    'message': '至少保留一个管理员账号，不能删除最后一个管理员'
                }), 400

        user_config_keys = [
            f'reset_token_{user.id}',
            f'email_verified_{user.id}',
            f'email_verify_token_{user.id}',
        ]
        deleted_counts = {
            'predictions': PredictionRecord.query.filter_by(user_id=user.id).delete(synchronize_session=False),
            'manual_bets': ManualBetRecord.query.filter_by(user_id=user.id).delete(synchronize_session=False),
            'notifications': UserNotification.query.filter_by(user_id=user.id).delete(synchronize_session=False),
            'activation_requests': ActivationCodeRequest.query.filter_by(user_id=user.id).delete(synchronize_session=False),
            'user_configs': SystemConfig.query.filter(
                or_(
                    SystemConfig.key.in_(user_config_keys),
                    SystemConfig.key.like(f'user_notify_{user.id}_%'),
                )
            ).delete(synchronize_session=False),
        }
        db.session.delete(user)
        db.session.commit()
        return jsonify({
            'success': True,
            'message': '用户删除成功',
            'deleted_counts': deleted_counts
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'删除用户失败: {str(e)}'}), 500

@admin_bp.route('/activation_codes')
@admin_required
def activation_codes():
    """激活码管理页面 - 使用AJAX加载数据"""
    try:
        # 不再在这里加载数据，而是通过JavaScript从API获取
        return render_template('admin/activation_codes.html', now=datetime.now(timezone.utc).replace(tzinfo=None))
    except Exception as e:
        flash(f'加载激活码页面失败: {str(e)}', 'error')
        return redirect(url_for('admin.dashboard'))

# 删除generate_codes函数，因为已经在activation_code_routes.py中实现

SYSTEM_CONFIG_DEFAULTS = {
    'ai_api_key': '',
    'ai_api_url': 'https://api.deepseek.com/v1/chat/completions',
    'ai_model': 'deepseek-chat',
    'smtp_server': '',
    'smtp_port': '587',
    'smtp_username': '',
    'smtp_password': '',
    'smtp_use_tls': 'true',
    'smtp_use_ssl': '',
    'activation_request_notify_emails': '',
    'auto_approve_activation_request': 'false',
    'notify_email_enabled': 'true',
    'site_name': 'AI数据分析预测系统',
    'site_description': '',
    'seo_title': '彩研所 - 香港澳门彩票数据分析与智能预测',
    'seo_description': '彩研所提供香港、澳门彩票开奖记录、生肖号码、波色单双、历史走势和智能预测分析，帮助用户快速查看开奖数据并辅助选号研究，仅供数据分析参考。',
    'invite_daily_limit': '3',
    'invite_code_validity_days': '7',
    'prediction_record_retention_days': '365',
    'user_notification_retention_days': '30',
    'backtest_runs_retention_days': '90',
    'macau_collected_data_retention_days': '365',
    'system_name': 'AI数据分析预测系统',
    'system_description': '',
    'allow_registration': 'true',
    'require_email_verification': 'false',
    'enable_turnstile': 'false',
    'turnstile_site_key': '',
    'turnstile_secret_key': '',
    'enable_github_login': 'false',
    'github_client_id': '',
    'github_client_secret': '',
    'site_base_url': '',
    'android_app_download_url': '',
    'enable_personalized_predictions': 'false',
    'auto_optimize_enabled': 'false',
    'auto_optimize_level': 'balanced',
    'auto_optimize_min_gain': '0.6',
    'adsense_enabled': 'false',
    'adsense_client_id': '',
    'adsense_adsense_txt': '',
}

# 表单里以复选框呈现的开关：未勾选时浏览器根本不会提交该字段，
# 必须按“存在即 true”处理，否则回退到默认值会让开关永远关不掉。
BOOLEAN_CONFIG_KEYS = frozenset({
    'auto_approve_activation_request',
    'notify_email_enabled',
    'allow_registration',
    'require_email_verification',
    'enable_turnstile',
    'enable_github_login',
    'enable_personalized_predictions',
    'auto_optimize_enabled',
    'adsense_enabled',
    'smtp_use_tls',
})

@admin_bp.route('/system_config', methods=['GET', 'POST'])
@admin_required
def system_config():
    try:
        if request.method == 'POST':
            configs = {}
            for key, default in SYSTEM_CONFIG_DEFAULTS.items():
                if key in BOOLEAN_CONFIG_KEYS:
                    configs[key] = 'true' if request.form.get(key) else 'false'
                else:
                    configs[key] = request.form.get(key, default)

            retention_keys = (
                'prediction_record_retention_days',
                'user_notification_retention_days',
                'backtest_runs_retention_days',
                'macau_collected_data_retention_days',
            )
            try:
                for key in retention_keys:
                    days = int(configs[key])
                    if not 0 <= days <= 365:
                        raise ValueError
                    configs[key] = str(days)
            except (TypeError, ValueError):
                flash('数据保留天数必须是 0 到 365 之间的整数（0 表示永久保留）', 'error')
                return redirect(url_for('admin.system_config'))

            try:
                for key, value in configs.items():
                    SystemConfig.set_config(key, value)
                deleted_counts = cleanup_expired_data()
                deleted_total = sum(deleted_counts.values())
                message = '系统配置更新成功'
                if deleted_total:
                    message += f'，已清理 {deleted_total} 条过期数据'
                flash(message, 'success')
            except Exception as e:
                db.session.rollback()
                flash(f'配置更新失败: {str(e)}', 'error')

            return redirect(url_for('admin.system_config'))

        configs = {
            key: SystemConfig.get_config(key, default)
            for key, default in SYSTEM_CONFIG_DEFAULTS.items()
        }

        return render_template(
            'admin/system_config.html',
            configs=configs,
        )
    except Exception as e:
        flash(f'加载系统配置失败: {str(e)}', 'error')
        return render_template(
            'admin/system_config.html',
            configs=SYSTEM_CONFIG_DEFAULTS,
        )


@admin_bp.route('/strategy_params')
@admin_required
def strategy_params():
    try:
        return render_template(
            'admin/strategy_params.html',
            learning_panel=_strategy_learning_panel_data(),
        )
    except Exception as e:
        flash(f'加载策略参数失败: {str(e)}', 'error')
        return render_template(
            'admin/strategy_params.html',
            learning_panel=[],
        )

@admin_bp.route('/system_config/save', methods=['POST'])
@admin_required
def save_system_config():
    try:
        data = request.get_json(silent=True)
        if not data:
            return jsonify({'success': False, 'message': '无效的数据格式'})

        for key, value in data.items():
            SystemConfig.set_config(key, value)

        return jsonify({'success': True, 'message': '配置保存成功'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

@admin_bp.route('/system_config/retrain_learning', methods=['POST'])
@admin_required
def retrain_learning_configs():
    try:
        from app import app, db, update_strategy_configs

        payload = request.get_json(silent=True) or {}
        region = (payload.get('region') or 'all').strip()
        targets = ['hk', 'macau'] if region in ('', 'all') else [region]
        allowed = {'hk', 'macau'}
        targets = [item for item in targets if item in allowed]
        if not targets:
            return jsonify({'success': False, 'message': '无效的地区参数'})

        with _retrain_learning_lock:
            if _retrain_learning_status.get('status') == 'running':
                return jsonify({
                    'success': True,
                    'message': '已有学习参数重算任务正在运行',
                    'status': _get_retrain_learning_status(),
                    'learning_panel': _strategy_learning_panel_data(),
                })
        _set_retrain_learning_status(
            status='running',
            regions=list(targets),
            current_region='',
            started_at=datetime.now().isoformat(timespec='seconds'),
            finished_at='',
            errors=[],
            message=f"正在重算 {', '.join(_retrain_region_labels(targets))} 的学习参数",
        )

        def run_retrain(region_targets):
            with app.app_context():
                errors = []
                for item in region_targets:
                    _set_retrain_learning_status(
                        status='running',
                        current_region=item,
                        message=f"正在重算 {_retrain_region_label(item)} 的学习参数",
                    )
                    try:
                        update_strategy_configs(item)
                    except Exception as exc:
                        error_text = f"{_retrain_region_label(item)}: {exc}"
                        errors.append(error_text)
                        print(f"后台重算学习参数失败 {error_text}")
                        db.session.rollback()
                _set_retrain_learning_status(
                    status='failed' if errors else 'completed',
                    current_region='',
                    finished_at=datetime.now().isoformat(timespec='seconds'),
                    errors=errors,
                    message=(
                        f"学习参数重算完成：{', '.join(_retrain_region_labels(region_targets))}"
                        if not errors else
                        f"学习参数重算完成，但有失败：{'; '.join(errors[:3])}"
                    ),
                )

        threading.Thread(
            target=run_retrain,
            args=(list(targets),),
            name=f"strategy-retrain-{'-'.join(targets)}",
            daemon=True,
        ).start()

        status_snapshot = _get_retrain_learning_status()

        return jsonify({
            'success': True,
            'message': f"已开始后台重算 {', '.join(_retrain_region_labels(targets))} 的学习参数，请稍后刷新查看结果",
            'status': status_snapshot,
            'learning_panel': _strategy_learning_panel_data(),
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route('/system_config/retrain_learning/status', methods=['GET'])
@admin_required
def retrain_learning_status():
    status_snapshot = _get_retrain_learning_status()
    return jsonify({
        'success': True,
        'status': status_snapshot,
    })

@admin_bp.route('/predictions')
@admin_required
def predictions():
    try:
        page = request.args.get('page', 1, type=int)
        user_query = request.args.get('user', '').strip()
        region_filter = request.args.get('region', '').strip()
        strategy_filter = request.args.get('strategy', '').strip()
        period_filter = request.args.get('period', '').strip()

        filters = []
        # 非差异化预测时，共享预测记录（哨兵 user_id）属于所有用户，按用户筛选时一并显示
        personalized_enabled = personalized_predictions_enabled()
        if user_query:
            if user_query.isdigit():
                user_id_value = int(user_query)
                if personalized_enabled:
                    filters.append(PredictionRecord.user_id == user_id_value)
                else:
                    filters.append(or_(
                        PredictionRecord.user_id == user_id_value,
                        PredictionRecord.user_id == SHARED_PREDICTION_USER_ID,
                    ))
            else:
                search_term = f"%{user_query}%"
                user_ids = User.query.filter(
                    (User.username.like(search_term)) | (User.email.like(search_term))
                ).with_entities(User.id)
                if personalized_enabled:
                    filters.append(PredictionRecord.user_id.in_(user_ids))
                else:
                    filters.append(or_(
                        PredictionRecord.user_id.in_(user_ids),
                        PredictionRecord.user_id == SHARED_PREDICTION_USER_ID,
                    ))

        if region_filter:
            filters.append(PredictionRecord.region == region_filter)

        if strategy_filter:
            filters.append(PredictionRecord.strategy == strategy_filter)

        if period_filter:
            filters.append(PredictionRecord.period.contains(period_filter))

        groups_query = db.session.query(
            PredictionRecord.region.label('region'),
            PredictionRecord.period.label('period'),
            func.max(PredictionRecord.created_at).label('latest_created_at'),
            func.count(PredictionRecord.id).label('record_count'),
            func.count(func.distinct(PredictionRecord.user_id)).label('user_count')
        )
        if filters:
            groups_query = groups_query.filter(*filters)

        predictions = groups_query.group_by(
            PredictionRecord.region,
            PredictionRecord.period
        ).order_by(
            func.max(PredictionRecord.created_at).desc()
        ).paginate(
            page=page, per_page=10, error_out=False
        )

        group_keys = [(item.region, item.period) for item in predictions.items]

        page_records = []
        if group_keys:
            group_conditions = [
                ((PredictionRecord.region == region) & (PredictionRecord.period == period))
                for region, period in group_keys
            ]
            page_query = PredictionRecord.query.filter(or_(*group_conditions))
            if filters:
                page_query = page_query.filter(*filters)
            page_records = page_query.order_by(
                PredictionRecord.created_at.desc(),
                PredictionRecord.id.desc()
            ).all()

        regions = {
            item.region
            for item in predictions.items
            if item.region
        }

        prediction_summary_cards = []
        for region in regions:
            # 用 SQL 按“期”聚合，避免把整个地区的历史记录全部拉进 Python
            resolved_condition = (
                (PredictionRecord.is_result_updated.is_(True))
                & (PredictionRecord.special_number.isnot(None))
                & (PredictionRecord.actual_special_number.isnot(None))
            )
            # 特码落在 6 个普通号内（“六码覆盖”），与特码命中互斥
            actual_in_normal_condition = resolved_condition & _actual_in_normal_expr()
            zodiac_match_condition = resolved_condition & _zodiac_hit_expr()

            history_query = db.session.query(
                PredictionRecord.period.label('period'),
                func.min(PredictionRecord.created_at).label('period_created_at'),
                func.min(PredictionRecord.id).label('period_first_id'),
                func.max(case((resolved_condition, 1), else_=0)).label('period_has_result'),
                func.max(case(
                    (
                        resolved_condition
                        & (func.trim(PredictionRecord.special_number) == func.trim(PredictionRecord.actual_special_number)),
                        1,
                    ),
                    else_=0,
                )).label('period_is_hit'),
                func.max(case((actual_in_normal_condition, 1), else_=0)).label('period_top6_hit'),
                func.max(case((zodiac_match_condition, 1), else_=0)).label('period_zodiac_hit'),
            ).filter(PredictionRecord.region == region)
            if filters:
                history_query = history_query.filter(*filters)
            history_rows = history_query.group_by(PredictionRecord.period).order_by(
                func.min(PredictionRecord.created_at).asc(),
                func.min(PredictionRecord.id).asc()
            ).all()

            total_special_hits = 0
            total_top6_hits = 0
            total_zodiac_hits = 0
            consecutive_special_misses = 0
            consecutive_special_hits = 0
            max_consecutive_special_hits = 0
            max_consecutive_special_misses = 0
            resolved_periods = 0

            for row in history_rows:
                if not row.period_has_result:
                    continue
                resolved_periods += 1
                if row.period_top6_hit:
                    total_top6_hits += 1
                if row.period_zodiac_hit:
                    total_zodiac_hits += 1
                if row.period_is_hit:
                    total_special_hits += 1
                    consecutive_special_hits += 1
                    consecutive_special_misses = 0
                    if consecutive_special_hits > max_consecutive_special_hits:
                        max_consecutive_special_hits = consecutive_special_hits
                else:
                    consecutive_special_hits = 0
                    consecutive_special_misses += 1
                    if consecutive_special_misses > max_consecutive_special_misses:
                        max_consecutive_special_misses = consecutive_special_misses

            def _period_rate(count):
                return round(count / resolved_periods * 100, 1) if resolved_periods else 0.0

            prediction_summary_cards.append({
                'region': region,
                'region_label': '香港' if region == 'hk' else '澳门' if region == 'macau' else region,
                'hit_periods': total_special_hits,
                'miss_streak': consecutive_special_misses,
                'max_hit_streak': max_consecutive_special_hits,
                'max_miss_streak': max_consecutive_special_misses,
                'resolved_periods': resolved_periods,
                # 多级命中口径：特码 1/49、六码 6/49、生肖约 1/12、七码 7/49
                'top1_rate': _period_rate(total_special_hits),
                'top6_rate': _period_rate(total_top6_hits),
                'zodiac_rate': _period_rate(total_zodiac_hits),
                'coverage_rate': _period_rate(total_special_hits + total_top6_hits),
                'baseline': PREDICTION_HIT_BASELINES,
            })

        prediction_summary_cards.sort(
            key=lambda item: 0 if item['region'] == 'hk' else 1 if item['region'] == 'macau' else 2
        )
        
        # 生肖解析：每页按年加载一次“设置+默认规则”映射，只做展示计算，
        # 不再逐条查库/写库（历史缺失数据的持久化补齐由后台任务负责）
        zodiac_maps = {}

        def _resolve_zodiac(number, year):
            try:
                num = int(number)
            except (TypeError, ValueError):
                return ''

            year_map = zodiac_maps.get(year)
            if year_map is None:
                year_map = {}
                for setting in ZodiacSetting.query.filter_by(year=year).all():
                    for n in (setting.numbers or '').split(','):
                        try:
                            year_map[int(n)] = setting.zodiac
                        except (TypeError, ValueError):
                            continue
                zodiac_maps[year] = year_map

            zodiac = year_map.get(num)
            if zodiac:
                return zodiac
            return ZodiacSetting.get_default_zodiac_for_number(num, year) or ''

        # 为预测记录添加用户名
        strategy_order = {
            'hot': 1,
            'cold': 2,
            'trend': 3,
            'hybrid': 4,
            'balanced': 5,
            'markov': 6,
            'ml': 7,
            'ai': 8,
        }
        
        personalized_enabled = personalized_predictions_enabled()

        for pred in page_records:
            if personalized_enabled:
                if pred.user_id == SHARED_PREDICTION_USER_ID:
                    pred.username = '共享预测'
                elif pred.user_id:
                    user = User.query.get(pred.user_id)
                    pred.username = user.username if user else '已删除用户'
                else:
                    pred.username = '未知用户'
            else:
                pred.username = ''

            pred.strategy_label = PREDICTION_STRATEGY_LABELS.get(pred.strategy, pred.strategy)
            pred.strategy_sort = strategy_order.get(pred.strategy, 99)

            pred.display_special_zodiac = (pred.special_zodiac or '').strip()
            if not pred.display_special_zodiac and pred.special_number:
                pred.display_special_zodiac = _resolve_zodiac(
                    pred.special_number,
                    ZodiacSetting.get_zodiac_year_for_date(pred.created_at or datetime.now()),
                )

            pred.display_actual_special_zodiac = (pred.actual_special_zodiac or '').strip()
            if not pred.display_actual_special_zodiac and pred.actual_special_number:
                pred.display_actual_special_zodiac = _resolve_zodiac(
                    pred.actual_special_number,
                    ZodiacSetting.get_zodiac_year_for_date(pred.created_at or datetime.now()),
                )

            normal_numbers = [
                value.strip()
                for value in str(pred.normal_numbers or '').split(',')
                if value.strip()
            ]
            pred.normal_numbers_list = normal_numbers
            actual_special = str(pred.actual_special_number or '').strip()
            pred.is_special_hit = bool(
                pred.is_result_updated
                and actual_special
                and str(pred.special_number or '').strip() == actual_special
            )
            pred.is_normal_number_hit = bool(
                pred.is_result_updated
                and actual_special
                and not pred.is_special_hit
                and actual_special in normal_numbers
            )
            pred.is_zodiac_hit = bool(
                pred.is_result_updated
                and actual_special
                and not pred.is_special_hit
                and not pred.is_normal_number_hit
                and pred.display_special_zodiac
                and pred.display_actual_special_zodiac
                and pred.display_special_zodiac == pred.display_actual_special_zodiac
            )
            if pred.is_special_hit:
                pred.result_label = '特码命中'
                pred.result_class = 'hit'
            elif pred.is_normal_number_hit:
                pred.result_label = '平码命中'
                pred.result_class = 'partial'
            elif pred.is_zodiac_hit:
                pred.result_label = '生肖命中'
                pred.result_class = 'partial'
            elif pred.is_result_updated:
                pred.result_label = '未命中'
                pred.result_class = 'miss'
            else:
                pred.result_label = '待开奖'
                pred.result_class = 'pending'

        prediction_groups_map = OrderedDict()
        group_meta_map = {
            f"{item.region}-{item.period}": item
            for item in predictions.items
        }

        for pred in page_records:
            group_key = f"{pred.region}-{pred.period}"
            if group_key not in prediction_groups_map:
                group_meta = group_meta_map.get(group_key)
                prediction_groups_map[group_key] = {
                    'key': group_key,
                    'region': pred.region,
                    'period': pred.period,
                    'actual_special_number': pred.actual_special_number,
                    'display_actual_special_zodiac': pred.display_actual_special_zodiac,
                    'created_at': getattr(group_meta, 'latest_created_at', None) or pred.created_at,
                    'record_count': int(getattr(group_meta, 'record_count', 0) or 0),
                    'user_count': int(getattr(group_meta, 'user_count', 0) or 0),
                    'items': [],
                    '_items_by_signature': {},
                    '_seen_strategies': set(),
                    '_seen_prediction_signatures': set(),
                    '_users': set(),
                }

            group = prediction_groups_map[group_key]

            prediction_signature = (
                str(pred.strategy or '').strip(),
                str(pred.special_number or '').strip(),
                ','.join(pred.normal_numbers_list),
            )
            if prediction_signature in group['_seen_prediction_signatures']:
                existing_item = group['_items_by_signature'].get(prediction_signature)
                if existing_item:
                    existing_item.merged_record_ids.append(pred.id)
                    if pred.username and pred.username not in existing_item.merged_usernames:
                        existing_item.merged_usernames.append(pred.username)
                    existing_item.merged_user_count = len(existing_item.merged_usernames)
                continue
            group['_seen_prediction_signatures'].add(prediction_signature)
            
            if not personalized_enabled:
                if pred.strategy in group['_seen_strategies']:
                    continue
                group['_seen_strategies'].add(pred.strategy)

            if pred.actual_special_number and not group['actual_special_number']:
                group['actual_special_number'] = pred.actual_special_number
            if pred.display_actual_special_zodiac and not group['display_actual_special_zodiac']:
                group['display_actual_special_zodiac'] = pred.display_actual_special_zodiac
            if pred.created_at and (group['created_at'] is None or pred.created_at > group['created_at']):
                group['created_at'] = pred.created_at
            if pred.username:
                group['_users'].add(pred.username)
            pred.merged_record_ids = [pred.id]
            pred.merged_usernames = [pred.username] if pred.username else []
            pred.merged_user_count = len(pred.merged_usernames)
            group['items'].append(pred)
            group['_items_by_signature'][prediction_signature] = pred

        for group in prediction_groups_map.values():
            group['items'].sort(
                key=lambda item: (
                    item.username or '',
                    item.strategy_sort,
                    -(item.id or 0)
                )
            )
            for i, item in enumerate(group['items']):
                item.is_first_in_group = (i == 0)
                item.group_rowspan = len(group['items'])
            group['hit_count'] = sum(1 for item in group['items'] if item.is_special_hit)
            group['partial_count'] = sum(1 for item in group['items'] if item.is_normal_number_hit or item.is_zodiac_hit)
            group['pending_count'] = sum(1 for item in group['items'] if not item.is_result_updated)
            group['miss_count'] = sum(1 for item in group['items'] if item.is_result_updated and item.result_class == 'miss')
            group['strategy_count'] = len(group['items'])
            # 综合覆盖：本期各策略号码合并去重后的覆盖号码数与覆盖概率
            group['coverage'] = build_coverage_recommendation(group['items'])
            group['usernames'] = sorted(group['_users'])
            group['top_usernames'] = group['usernames'][:3]
            group['more_user_count'] = max(0, len(group['usernames']) - len(group['top_usernames']))
            if group['actual_special_number']:
                group['group_result_class'] = 'hit' if group['hit_count'] > 0 else 'miss'
                group['group_result_label'] = '本期有策略命中特码' if group['hit_count'] > 0 else '本期未命中特码'
            else:
                group['group_result_class'] = 'pending'
                group['group_result_label'] = '待开奖'
            del group['_users']
            del group['_items_by_signature']
            del group['_seen_prediction_signatures']

        prediction_groups = [
            prediction_groups_map[f"{region}-{period}"]
            for region, period in group_keys
            if f"{region}-{period}" in prediction_groups_map
        ]

        return render_template(
            'admin/predictions.html',
            predictions=predictions,
            prediction_groups=prediction_groups,
            prediction_summary_cards=prediction_summary_cards,
            user_query=user_query,
            region_filter=region_filter,
            strategy_filter=strategy_filter,
            period_filter=period_filter,
        )
    except Exception as e:
        flash(f'加载预测记录失败: {str(e)}', 'error')
        # 创建空的分页对象
        class EmptyPagination:
            def __init__(self):
                self.items = []
                self.page = 1
                self.per_page = 20
                self.total = 0
                self.pages = 0
                self.has_prev = False
                self.has_next = False
                self.prev_num = None
                self.next_num = None
        
        empty_predictions = EmptyPagination()
        return render_template(
            'admin/predictions.html',
            predictions=empty_predictions,
            prediction_groups=[],
            prediction_summary_cards=[],
            user_query='',
            region_filter='',
            strategy_filter='',
            period_filter='',
        )

@admin_bp.route('/bets')
@admin_required
def bets():
    try:
        page = request.args.get('page', 1, type=int)
        user_query = request.args.get('user', '').strip()
        region = request.args.get('region', '').strip()
        period = request.args.get('period', '').strip()
        status = request.args.get('status', '').strip()
        start_date = request.args.get('start_date', '').strip()
        end_date = request.args.get('end_date', '').strip()

        query = ManualBetRecord.query
        filters = []

        if user_query:
            if user_query.isdigit():
                filters.append(ManualBetRecord.user_id == int(user_query))
            else:
                search_term = f"%{user_query}%"
                user_ids = User.query.filter(
                    (User.username.like(search_term)) | (User.email.like(search_term))
                ).with_entities(User.id)
                filters.append(ManualBetRecord.user_id.in_(user_ids))

        if region:
            filters.append(ManualBetRecord.region == region)

        if period:
            filters.append(ManualBetRecord.period.contains(period))

        if start_date:
            try:
                start_date_obj = datetime.strptime(start_date, '%Y-%m-%d')
                filters.append(ManualBetRecord.created_at >= start_date_obj)
            except ValueError:
                flash('开始日期格式不正确', 'error')

        if end_date:
            try:
                end_date_obj = datetime.strptime(end_date, '%Y-%m-%d')
                end_date_obj = end_date_obj.replace(hour=23, minute=59, second=59)
                filters.append(ManualBetRecord.created_at <= end_date_obj)
            except ValueError:
                flash('结束日期格式不正确', 'error')

        if status:
            if status == 'pending':
                filters.append(ManualBetRecord.total_profit.is_(None))
            elif status == 'settled':
                filters.append(ManualBetRecord.total_profit.isnot(None))
            elif status == 'win':
                filters.append(ManualBetRecord.total_profit > 0)
            elif status == 'lose':
                filters.append(ManualBetRecord.total_profit < 0)
            elif status == 'draw':
                filters.append(ManualBetRecord.total_profit == 0)

        if filters:
            query = query.filter(*filters)

        stats_row = db.session.query(
            func.count(ManualBetRecord.id),
            func.sum(ManualBetRecord.total_stake),
            func.sum(ManualBetRecord.total_profit),
            func.sum(case((ManualBetRecord.total_profit > 0, 1), else_=0)),
            func.sum(case((ManualBetRecord.total_profit < 0, 1), else_=0)),
            func.sum(case((ManualBetRecord.total_profit == 0, 1), else_=0)),
            func.sum(case((ManualBetRecord.total_profit.is_(None), 1), else_=0))
        )
        if filters:
            stats_row = stats_row.filter(*filters)

        stats = stats_row.one()

        bets = query.order_by(ManualBetRecord.created_at.desc()).paginate(
            page=page, per_page=20, error_out=False
        )

        user_ids = {record.user_id for record in bets.items}
        user_map = {}
        if user_ids:
            users = User.query.filter(User.id.in_(user_ids)).all()
            user_map = {user.id: user.username for user in users}

        summary = {
            'total': stats[0] or 0,
            'total_stake': stats[1] or 0,
            'total_profit': stats[2] or 0,
            'win_count': stats[3] or 0,
            'lose_count': stats[4] or 0,
            'draw_count': stats[5] or 0,
            'pending_count': stats[6] or 0
        }

        return render_template(
            'admin/bets.html',
            bets=bets,
            user_map=user_map,
            summary=summary,
            user_query=user_query,
            region=region,
            period=period,
            status=status,
            start_date=start_date,
            end_date=end_date
        )
    except Exception as e:
        flash(f'加载下注记录失败: {str(e)}', 'error')
        class EmptyPagination:
            def __init__(self):
                self.items = []
                self.page = 1
                self.per_page = 20
                self.total = 0
                self.pages = 0
                self.has_prev = False
                self.has_next = False
                self.prev_num = None
                self.next_num = None

        empty_bets = EmptyPagination()
        return render_template(
            'admin/bets.html',
            bets=empty_bets,
            user_map={},
            summary={
                'total': 0,
                'total_stake': 0,
                'total_profit': 0,
                'win_count': 0,
                'lose_count': 0,
                'draw_count': 0,
                'pending_count': 0
            },
            user_query=user_query,
            region=region,
            period=period,
            status=status,
            start_date=start_date,
            end_date=end_date
        )

@admin_bp.route('/bets/<int:bet_id>/delete', methods=['POST'])
@admin_required
def delete_bet(bet_id):
    try:
        record = ManualBetRecord.query.get(bet_id)
        if not record:
            flash('下注记录不存在', 'error')
            return _safe_redirect_back('admin.bets')
        db.session.delete(record)
        db.session.commit()
        flash('下注记录删除成功', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'删除下注记录失败: {str(e)}', 'error')
    return _safe_redirect_back('admin.bets')

@admin_bp.route('/prediction/<int:prediction_id>/delete', methods=['POST'])
@admin_required
def delete_prediction(prediction_id):
    try:
        prediction = PredictionRecord.query.get_or_404(prediction_id)
        duplicate_predictions = PredictionRecord.query.filter(
            PredictionRecord.region == prediction.region,
            PredictionRecord.period == prediction.period,
            PredictionRecord.strategy == prediction.strategy,
            PredictionRecord.special_number == prediction.special_number,
            PredictionRecord.normal_numbers == prediction.normal_numbers,
        ).all()
        deleted_count = 0
        for item in duplicate_predictions:
            db.session.delete(item)
            deleted_count += 1
        db.session.commit()
        flash('预测记录删除成功', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'删除预测记录失败: {str(e)}', 'error')
    
    return redirect(url_for('admin.predictions'))

@admin_bp.route('/predictions/delete_batch', methods=['POST'])
@admin_required
def delete_predictions_batch():
    try:
        prediction_ids = request.form.getlist('prediction_ids')
        if not prediction_ids:
            flash('请选择要删除的预测记录', 'error')
            return redirect(url_for('admin.predictions'))
        
        signature_filters = set()
        for pred_id in prediction_ids:
            prediction = PredictionRecord.query.get(int(pred_id))
            if prediction:
                signature_filters.add((
                    prediction.region,
                    prediction.period,
                    prediction.strategy,
                    prediction.special_number,
                    prediction.normal_numbers,
                ))

        deleted_count = 0
        for region, period, strategy, special_number, normal_numbers in signature_filters:
            matched_predictions = PredictionRecord.query.filter(
                PredictionRecord.region == region,
                PredictionRecord.period == period,
                PredictionRecord.strategy == strategy,
                PredictionRecord.special_number == special_number,
                PredictionRecord.normal_numbers == normal_numbers,
            ).all()
            for prediction in matched_predictions:
                db.session.delete(prediction)
                deleted_count += 1
        
        db.session.commit()
        flash(f'成功删除 {deleted_count} 条预测记录', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'批量删除失败: {str(e)}', 'error')
    
    return redirect(url_for('admin.predictions'))

@admin_bp.route('/predictions/clear_all', methods=['POST'])
@admin_required
def clear_all_predictions():
    try:
        count = PredictionRecord.query.count()
        PredictionRecord.query.delete()
        db.session.commit()
        flash(f'成功清空所有预测记录，共删除 {count} 条记录', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'清空预测记录失败: {str(e)}', 'error')
    
    return redirect(url_for('admin.predictions'))

@admin_bp.route('/export_users')
@admin_required
def export_users():
    try:
        users = User.query.all()
        
        output = io.StringIO()
        writer = csv.writer(output)
        
        # 写入标题行
        writer.writerow(['ID', '用户名', '邮箱', '是否激活', '是否管理员', '注册时间', '激活过期时间'])
        
        # 写入数据行
        for user in users:
            writer.writerow([
                user.id,
                user.username,
                user.email,
                '是' if user.is_active else '否',
                '是' if user.is_admin else '否',
                user.created_at.strftime('%Y-%m-%d %H:%M:%S') if user.created_at else '',
                user.activation_expires_at.strftime('%Y-%m-%d %H:%M:%S') if user.activation_expires_at else '永久'
            ])
        
        output.seek(0)
        
        from flask import Response
        return Response(
            output.getvalue(),
            mimetype='text/csv',
            headers={'Content-Disposition': 'attachment; filename=users.csv'}
        )
    except Exception as e:
        flash(f'导出用户数据失败: {str(e)}', 'error')
        return redirect(url_for('admin.users'))

@admin_bp.route('/import_users', methods=['GET', 'POST'])
@admin_required
def import_users():
    if request.method == 'POST':
        try:
            if 'file' not in request.files:
                flash('请选择文件', 'error')
                return redirect(url_for('admin.import_users'))
            
            file = request.files['file']
            if file.filename == '':
                flash('请选择文件', 'error')
                return redirect(url_for('admin.import_users'))
            
            if not file.filename.endswith('.csv'):
                flash('请上传CSV文件', 'error')
                return redirect(url_for('admin.import_users'))
            
            # 读取CSV文件
            stream = io.StringIO(file.stream.read().decode("UTF8"), newline=None)
            csv_input = csv.reader(stream)
            
            # 跳过标题行
            next(csv_input)
            
            imported_count = 0
            for row in csv_input:
                if len(row) >= 3:  # 至少需要用户名、邮箱、密码
                    username, email, password = row[0], row[1], row[2]
                    
                    # 检查用户是否已存在
                    if not User.query.filter_by(username=username).first():
                        user = User(username=username, email=email)
                        user.set_password(password)
                        db.session.add(user)
                        imported_count += 1
            
            db.session.commit()
            flash(f'成功导入 {imported_count} 个用户', 'success')
            return redirect(url_for('admin.users'))
            
        except Exception as e:
            db.session.rollback()
            flash(f'导入用户失败: {str(e)}', 'error')
    
    return render_template('admin/import_users.html')

# 邀请码管理路由
@admin_bp.route('/invite_codes')
@admin_required
def invite_codes():
    try:
        page = request.args.get('page', 1, type=int)
        codes = InviteCode.query.order_by(InviteCode.created_at.desc()).paginate(
            page=page, per_page=20, error_out=False
        )
        return render_template('admin/invite_codes.html', codes=codes)
    except Exception as e:
        flash(f'加载邀请码数据失败: {str(e)}', 'error')
        class EmptyPagination:
            def __init__(self):
                self.items = []
                self.page = 1
                self.per_page = 20
                self.total = 0
                self.pages = 0
                self.has_prev = False
                self.has_next = False
                self.prev_num = None
                self.next_num = None
        
        empty_codes = EmptyPagination()
        return render_template('admin/invite_codes.html', codes=empty_codes)

@admin_bp.route('/generate_invite_codes', methods=['POST'])
@admin_required
def generate_invite_codes():
    try:
        count = int(request.form.get('count', 1))
        expires_days = request.form.get('expires_days', '')
        
        if count < 1 or count > 50:
            flash('生成数量必须在1-50之间', 'error')
            return redirect(url_for('admin.invite_codes'))
        
        # 获取当前管理员用户名
        admin_user = User.query.get(session['user_id'])
        admin_username = admin_user.username if admin_user else 'admin'
        
        generated_codes = []
        for _ in range(count):
            code = InviteCode()
            code.code = InviteCode.generate_code()
            code.created_by = admin_username
            
            # 设置过期时间
            if expires_days and expires_days.isdigit():
                days = int(expires_days)
                if days > 0:
                    code.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=days)
            
            db.session.add(code)
            generated_codes.append(code.code)
        
        db.session.commit()
        flash(f'成功生成 {count} 个邀请码', 'success')
        
    except Exception as e:
        flash(f'生成邀请码失败: {str(e)}', 'error')
    
    return redirect(url_for('admin.invite_codes'))

@admin_bp.route('/invite_code/<int:code_id>/delete', methods=['POST'])
@admin_required
def delete_invite_code(code_id):
    try:
        code = InviteCode.query.get_or_404(code_id)
        db.session.delete(code)
        db.session.commit()
        flash('邀请码删除成功', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'删除邀请码失败: {str(e)}', 'error')
    
    return redirect(url_for('admin.invite_codes'))

@admin_bp.route('/user_invites')
@admin_required
def user_invites():
    """查看用户邀请关系"""
    try:
        page = request.args.get('page', 1, type=int)
        
        # 查询所有通过邀请码注册的用户
        invited_users = User.query.filter(User.invited_by.isnot(None)).order_by(User.created_at.desc()).paginate(
            page=page, per_page=20, error_out=False
        )
        
        # 统计邀请数据
        invite_stats = {}
        for user in User.query.filter(User.invited_by.isnot(None)).all():
            inviter = user.invited_by
            if inviter not in invite_stats:
                invite_stats[inviter] = {
                    'total_invites': 0,
                    'active_invites': 0
                }
            invite_stats[inviter]['total_invites'] += 1
            if user.is_active:
                invite_stats[inviter]['active_invites'] += 1
        
        return render_template('admin/user_invites.html', 
                             invited_users=invited_users, 
                             invite_stats=invite_stats,
                             stats={'invite_stats': invite_stats})
    except Exception as e:
        flash(f'加载邀请数据失败: {str(e)}', 'error')
        class EmptyPagination:
            def __init__(self):
                self.items = []
                self.page = 1
                self.per_page = 20
                self.total = 0
                self.pages = 0
                self.has_prev = False
                self.has_next = False
                self.prev_num = None
                self.next_num = None
        
        empty_users = EmptyPagination()
        return render_template('admin/user_invites.html', 
                             invited_users=empty_users, 
                             invite_stats={},
                             stats={'invite_stats': {}})

# 生肖设置相关路由
@admin_bp.route('/zodiac_settings')
@admin_required
def zodiac_settings():
    """生肖号码对照表页面"""
    try:
        # 获取当前年份（按农历新年切换）
        zodiac_year = ZodiacSetting.get_zodiac_year_for_date(datetime.now())
        current_year = request.args.get('year', zodiac_year, type=int)
        
        # 获取当前年份的生肖对照表
        zodiac_table = ZodiacSetting.get_zodiac_table_for_year(current_year)
        
        # 获取当前年份的生肖设置（用于编辑表单）
        zodiac_settings = ZodiacSetting.get_zodiac_settings(current_year)
        
        return render_template('admin/zodiac_settings.html', 
                              current_year=current_year,
                              zodiac_table=zodiac_table,
                              zodiac_settings=zodiac_settings)
    except Exception as e:
        flash(f'加载生肖对照表失败: {str(e)}', 'error')
        return render_template('admin/zodiac_settings.html', 
                              current_year=datetime.now().year,
                              zodiac_table={},
                              zodiac_settings={})

@admin_bp.route('/zodiac_settings/save', methods=['POST'])
@admin_required
def save_zodiac_settings():
    """保存生肖号码设置"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'message': '无效的数据格式'})
        
        year = data.get('year')
        settings = data.get('settings')
        
        if not year or not settings:
            return jsonify({'success': False, 'message': '缺少必要参数'})
        
        # 验证年份
        try:
            year = int(year)
            if year < 2020 or year > 2050:
                return jsonify({'success': False, 'message': '年份必须在2020-2050之间'})
        except ValueError:
            return jsonify({'success': False, 'message': '无效的年份格式'})
        
        # 验证设置数据
        if not isinstance(settings, dict):
            return jsonify({'success': False, 'message': '设置数据格式错误'})
        
        # 验证生肖名称
        valid_zodiacs = ["鼠", "牛", "虎", "兔", "龙", "蛇", "马", "羊", "猴", "鸡", "狗", "猪"]
        for zodiac in settings.keys():
            if zodiac not in valid_zodiacs:
                return jsonify({'success': False, 'message': f'无效的生肖名称: {zodiac}'})
        
        # 验证号码范围和重复性
        all_numbers = set()
        for zodiac, numbers_str in settings.items():
            if not numbers_str or not numbers_str.strip():
                continue
                
            try:
                numbers = [int(n.strip()) for n in numbers_str.split(',') if n.strip()]
                for num in numbers:
                    if num < 1 or num > 49:
                        return jsonify({'success': False, 'message': f'号码必须在1-49之间: {num}'})
                    if num in all_numbers:
                        return jsonify({'success': False, 'message': f'号码重复: {num}'})
                    all_numbers.add(num)
            except ValueError:
                return jsonify({'success': False, 'message': f'{zodiac}的号码格式错误'})
        
        # 保存设置
        success, message = ZodiacSetting.batch_update_settings(year, settings)
        
        if success:
            return jsonify({'success': True, 'message': message})
        else:
            return jsonify({'success': False, 'message': message})
            
    except Exception as e:
        return jsonify({'success': False, 'message': f'保存失败: {str(e)}'})

@admin_bp.route('/zodiac_settings/reset', methods=['POST'])
@admin_required
def reset_zodiac_settings():
    """重置生肖设置为默认值"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'message': '无效的数据格式'})
        
        year = data.get('year')
        if not year:
            return jsonify({'success': False, 'message': '缺少年份参数'})
        
        try:
            year = int(year)
        except ValueError:
            return jsonify({'success': False, 'message': '无效的年份格式'})
        
        # 删除该年份的所有自定义设置，系统将自动使用默认规则
        ZodiacSetting.query.filter_by(year=year).delete()
        db.session.commit()
        
        return jsonify({'success': True, 'message': '生肖设置已重置为默认值'})
        
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'重置失败: {str(e)}'})
