from flask import Blueprint, render_template, request, redirect, url_for, flash, session, jsonify, abort
from models import db, User, ActivationCode, ActivationCodeRequest, SystemConfig, InviteCode
from werkzeug.security import generate_password_hash
import uuid
from datetime import datetime, timedelta, timezone
import hmac
import json
import secrets
import requests
from html import escape
from urllib.parse import urlencode
from notification_service import has_email_config, notify_admins, send_html_email
from rate_limiter import client_ip, rate_blocked, rate_record, rate_reset
from security_policy import (
    LOGIN_ACCOUNT_FAILURE_LIMIT,
    LOGIN_FAILURE_WINDOW_SECONDS,
    LOGIN_IP_FAILURE_LIMIT,
    password_policy_error,
)

auth_bp = Blueprint('auth', __name__)


def _is_config_enabled(key, default='false'):
    raw = str(SystemConfig.get_config(key, default)).strip().lower()
    return raw in {'true', '1', 'yes', 'on'}


def _has_smtp_config():
    return has_email_config()


def _email_verification_required():
    return _is_config_enabled('require_email_verification', 'false')


def _has_admin_account():
    return db.session.query(User.id).filter(User.is_admin.is_(True)).first() is not None


def _render_auth_template(template_name, **context):
    context.setdefault('require_email_verification', _email_verification_required())
    context.setdefault('admin_setup_required', not _has_admin_account())
    context.setdefault('turnstile_site_key', _turnstile_site_key())
    context.setdefault('github_login_enabled', _github_login_enabled())
    return render_template(template_name, **context)


def _turnstile_site_key():
    if not _is_config_enabled('enable_turnstile', 'false'):
        return ''
    site_key = str(SystemConfig.get_config('turnstile_site_key', '') or '').strip()
    secret_key = str(SystemConfig.get_config('turnstile_secret_key', '') or '').strip()
    return site_key if site_key and secret_key else ''


def _turnstile_enabled():
    return bool(_turnstile_site_key())


def _verify_turnstile_response(token):
    if not _turnstile_enabled():
        return True, ''
    if not token:
        return False, '请先完成人机验证'

    secret_key = str(SystemConfig.get_config('turnstile_secret_key', '') or '').strip()
    try:
        response = requests.post(
            'https://challenges.cloudflare.com/turnstile/v0/siteverify',
            data={
                'secret': secret_key,
                'response': token,
                'remoteip': request.headers.get('CF-Connecting-IP') or request.remote_addr or '',
            },
            timeout=8,
        )
        payload = response.json() if response.ok else {}
    except Exception as e:
        print(f'人机验证请求失败: {e}')
        return False, '人机验证暂时不可用，请稍后再试'

    if payload.get('success') is True:
        return True, ''
    return False, '人机验证失败，请刷新页面后重试'


def _github_oauth_config():
    if not _is_config_enabled('enable_github_login', 'false'):
        return {}
    client_id = str(SystemConfig.get_config('github_client_id', '') or '').strip()
    client_secret = str(SystemConfig.get_config('github_client_secret', '') or '').strip()
    if not client_id or not client_secret:
        return {}
    return {
        'client_id': client_id,
        'client_secret': client_secret,
    }


def _github_login_enabled():
    return bool(_github_oauth_config())


def _external_url(endpoint, **values):
    """
    生成站外绝对链接。

    - 后台配置了 site_base_url（站点对外地址）时，以它为准拼链接，
      这样定时任务、后台线程里发的邮件不会生成 http://127.0.0.1 之类
      内网地址；
    - 未配置时回退到 url_for(_external=True)，即按当前请求的主机名生成。
    """
    try:
        base = str(SystemConfig.get_config('site_base_url', '') or '').strip().rstrip('/')
        if base:
            relative = url_for(endpoint, **values)
            if relative.startswith('/'):
                return base + relative
            if relative.startswith('http://') or relative.startswith('https://'):
                # 理论不会走到；防御一下避免拼出双协议
                return relative
            return base + '/' + relative
    except Exception:
        pass
    return url_for(endpoint, _external=True, **values)


def _login_user_session(user):
    user.check_and_update_activation_status()
    user.last_login = datetime.now(timezone.utc).replace(tzinfo=None)
    user.login_count = (user.login_count or 0) + 1
    db.session.commit()

    # 登录成功后轮换 CSRF token，避免登录前会话里的 token 继续有效（会话固定/复用）
    session.pop('_csrf_token', None)
    session.pop('_mobile_csrf_token', None)
    session['_csrf_token'] = secrets.token_urlsafe(32)
    session['user_id'] = user.id
    session['username'] = user.username
    session['is_admin'] = user.is_admin
    session['is_active'] = user.is_active
    session.permanent = True


def _unique_github_username(login):
    base = ''.join(ch for ch in str(login or 'github').strip() if ch.isalnum() or ch in ('_', '-'))
    base = (base or 'github')[:70]
    candidate = base
    suffix = 1
    while User.query.filter_by(username=candidate).first():
        suffix += 1
        candidate = f"{base[:70]}_{suffix}"
    return candidate


def _fetch_github_verified_email(access_token):
    headers = {
        'Authorization': f'Bearer {access_token}',
        'Accept': 'application/vnd.github+json',
        'User-Agent': 'mark-six-web',
    }
    user_response = requests.get('https://api.github.com/user', headers=headers, timeout=12)
    user_response.raise_for_status()
    profile = user_response.json() or {}

    email = str(profile.get('email') or '').strip().lower()
    if email:
        return profile, email

    email_response = requests.get('https://api.github.com/user/emails', headers=headers, timeout=12)
    email_response.raise_for_status()
    emails = email_response.json() or []
    primary = next((item for item in emails if item.get('primary') and item.get('verified') and item.get('email')), None)
    verified = primary or next((item for item in emails if item.get('verified') and item.get('email')), None)
    email = str((verified or {}).get('email') or '').strip().lower()
    return profile, email


def _mobile_github_state_key(state):
    return f"mobile_github_state_{state}"


def _mobile_github_login_key(token):
    return f"mobile_github_login_{token}"


def _pop_config_json(key):
    config = SystemConfig.query.filter_by(key=key).first()
    if not config:
        return None
    raw = config.value or ''
    db.session.delete(config)
    db.session.commit()
    try:
        return json.loads(raw)
    except Exception:
        return None


def _store_config_json(key, payload, description):
    SystemConfig.set_config(
        key,
        json.dumps(payload, ensure_ascii=False),
        description,
    )


def _github_mobile_html(title, message):
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{title}</title></head>"
        "<body style='font-family:system-ui,sans-serif;padding:24px;"
        "text-align:center;color:#111827'>"
        f"<h3>{title}</h3><p>{message}</p>"
        "</body></html>"
    )


def _resolve_github_login_user(profile, email):
    """
    用 GitHub OAuth 身份解析系统账号。

    仅接受两种路径：
      1) 该 github_id 已绑定过系统账号 → 直接登录；
      2) 邮箱与 github_id 均无归属 → 视为新用户（允许注册时）注册。
    通过邮箱匹配既有账号的一定不能自动绑定——邮箱只是注册时自述，未经过
    邮件验证的账号若凭"邮箱相同"就自动挂钩 GitHub，等于任何 GitHub 邮箱
    与某账号注册邮箱相同的人都可以接管该账号。
    """
    github_id = str(profile.get('id') or '').strip()
    github_login_name = str(profile.get('login') or '').strip()

    user = User.query.filter_by(github_id=github_id).first() if github_id else None
    if user:
        return user

    if email:
        existing = User.query.filter_by(email=email).first()
        if existing:
            raise ValueError(
                '该邮箱已注册本系统账号，请先用账号密码登录，'
                '然后在账号设置中完成 GitHub 绑定后再使用 GitHub 登录'
            )

    if not _is_config_enabled('allow_registration', 'true'):
        raise ValueError('该 GitHub 邮箱尚未绑定本系统账号，且当前不允许新用户注册')

    first_admin = not _has_admin_account()
    github_login_name = github_login_name or (email.split('@', 1)[0] if email else 'github')
    user = User(
        username=_unique_github_username(github_login_name),
        email=email,
        github_id=github_id or None,
        github_username=github_login_name,
        is_admin=first_admin,
    )
    user.set_password(secrets.token_urlsafe(32))
    user.extend_activation(7)
    user.is_active = True
    user.auto_prediction_enabled = True
    db.session.add(user)
    db.session.commit()
    _mark_email_verified(user)
    return user


def _handle_mobile_github_callback(config, state_payload):
    try:
        expires_at = datetime.fromisoformat((state_payload or {}).get('expires_at', ''))
    except Exception:
        expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
    if not state_payload or datetime.now(timezone.utc).replace(tzinfo=None) >= expires_at:
        return _github_mobile_html('登录失败', 'GitHub 登录状态已失效，请重试'), 400

    code = request.args.get('code', '')
    if not code:
        return _github_mobile_html('登录失败', 'GitHub 授权失败，请重试'), 400

    try:
        token_response = requests.post(
            'https://github.com/login/oauth/access_token',
            data={
                'client_id': config['client_id'],
                'client_secret': config['client_secret'],
                'code': code,
                'redirect_uri': _external_url('auth.github_callback'),
            },
            headers={'Accept': 'application/json'},
            timeout=12,
        )
        token_response.raise_for_status()
        token_payload = token_response.json() or {}
        access_token = str(token_payload.get('access_token') or '').strip()
        if not access_token:
            raise ValueError(token_payload.get('error_description') or 'missing access token')

        profile, email = _fetch_github_verified_email(access_token)
        if not email:
            raise ValueError('GitHub 账号没有可用的已验证邮箱')
        user = _resolve_github_login_user(profile, email)
    except Exception as e:
        print(f'GitHub 移动端回调失败: {e}')
        return _github_mobile_html('登录失败', 'GitHub 登录失败，请稍后重试'), 400

    login_token = secrets.token_urlsafe(32)
    _store_config_json(
        _mobile_github_login_key(login_token),
        {
            'user_id': user.id,
            'expires_at': (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5)).isoformat(),
        },
        'Mobile GitHub one-time login token',
    )
    return redirect(_external_url('mobile_api.api_github_success', token=login_token))


def _email_verification_status_key(user_id):
    return f"email_verified_{user_id}"


def _email_verification_token_key(user_id):
    return f"email_verify_token_{user_id}"


def _is_email_verified(user):
    if not user or getattr(user, 'is_admin', False):
        return True
    status = str(
        SystemConfig.get_config(_email_verification_status_key(user.id), 'verified')
    ).strip().lower()
    return status in {'verified', 'true', '1', 'yes', 'on'}


def _mark_email_verification_pending(user):
    SystemConfig.set_config(
        _email_verification_status_key(user.id),
        'pending',
        f'Email verification status for user {user.id}'
    )


def _mark_email_verified(user):
    SystemConfig.set_config(
        _email_verification_status_key(user.id),
        'verified',
        f'Email verification status for user {user.id}'
    )
    token_config = SystemConfig.query.filter_by(
        key=_email_verification_token_key(user.id)
    ).first()
    if token_config:
        db.session.delete(token_config)
        db.session.commit()


def _create_email_verification_token(user, ttl_hours=24):
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=ttl_hours)
    payload = f"{token}|{expires_at.isoformat()}|{user.email}"
    SystemConfig.set_config(
        _email_verification_token_key(user.id),
        payload,
        f'Email verification token for user {user.id}'
    )
    return token


def _resolve_email_verification_user(token):
    for config in SystemConfig.query.filter(SystemConfig.key.like('email_verify_token_%')).all():
        try:
            stored_token, expires_str, email = (config.value or '').split('|', 2)
            expires_at = datetime.fromisoformat(expires_str)
            if stored_token != token or datetime.now(timezone.utc).replace(tzinfo=None) >= expires_at:
                continue
            user_id = int(config.key.replace('email_verify_token_', ''))
            user = User.query.get(user_id)
            if user and str(user.email or '').strip().lower() == str(email or '').strip().lower():
                return user
        except Exception:
            continue
    return None


def _send_html_email(email, subject, html_body):
    send_html_email(email, subject, html_body)


def _get_admin_notification_emails():
    raw_emails = str(
        SystemConfig.get_config('activation_request_notify_emails', '')
    ).strip()
    recipients = []

    if raw_emails:
        normalized = raw_emails.replace(';', ',')
        for chunk in normalized.replace(';', ',').split(','):
            email = chunk.strip()
            if email and email not in recipients:
                recipients.append(email)

    if recipients:
        return recipients

    admin_users = User.query.filter(
        User.is_admin.is_(True),
        User.email.isnot(None),
        User.email != ''
    ).all()
    for admin in admin_users:
        email = str(admin.email or '').strip()
        if email and email not in recipients:
            recipients.append(email)
    return recipients


def send_activation_request_notification(request_record):
    recipients = _get_admin_notification_emails()

    site_name = SystemConfig.get_config('site_name', 'AI数据分析预测系统')
    admin_url = _external_url('admin.activation_codes')
    created_at = getattr(request_record, 'created_at', None)
    created_at_text = (
        created_at.strftime('%Y-%m-%d %H:%M:%S UTC')
        if created_at else
        datetime.now(timezone.utc).replace(tzinfo=None).strftime('%Y-%m-%d %H:%M:%S UTC')
    )
    request_note = (getattr(request_record, 'request_note', '') or '').strip() or '无'
    # 用户可控字段写入 HTML 正文前必须转义，否则可借申请备注注入任意标签/脚本。
    request_note_html = escape(request_note)
    username_html = escape(str(getattr(request_record, 'username', '') or ''))
    email_html = escape(str(getattr(request_record, 'email', '') or ''))
    subject = f'{site_name} - 新的激活码申请'
    text_body = (
        f"新的激活码申请\n"
        f"申请编号: {request_record.id}\n"
        f"用户名: {request_record.username}\n"
        f"邮箱: {request_record.email}\n"
        f"状态: {request_record.status}\n"
        f"申请时间: {created_at_text}\n"
        f"备注: {request_note}\n"
        f"{admin_url}"
    )
    html_body = f"""
    <html>
    <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
        <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
            <h2 style="color: #28a745;">收到新的激活码申请</h2>
            <p>有用户刚刚提交了激活码申请，请尽快处理。</p>
            <table style="width: 100%; border-collapse: collapse; margin: 20px 0;">
                <tr><td style="padding: 8px; border: 1px solid #eee; width: 140px;"><strong>申请编号</strong></td><td style="padding: 8px; border: 1px solid #eee;">{request_record.id}</td></tr>
                <tr><td style="padding: 8px; border: 1px solid #eee;"><strong>用户名</strong></td><td style="padding: 8px; border: 1px solid #eee;">{username_html}</td></tr>
                <tr><td style="padding: 8px; border: 1px solid #eee;"><strong>邮箱</strong></td><td style="padding: 8px; border: 1px solid #eee;">{email_html}</td></tr>
                <tr><td style="padding: 8px; border: 1px solid #eee;"><strong>状态</strong></td><td style="padding: 8px; border: 1px solid #eee;">{escape(str(request_record.status or ""))}</td></tr>
                <tr><td style="padding: 8px; border: 1px solid #eee;"><strong>申请时间</strong></td><td style="padding: 8px; border: 1px solid #eee;">{created_at_text}</td></tr>
                <tr><td style="padding: 8px; border: 1px solid #eee;"><strong>备注</strong></td><td style="padding: 8px; border: 1px solid #eee; white-space: pre-wrap;">{request_note_html}</td></tr>
            </table>
            <div style="margin: 30px 0; text-align: center;">
                <a href="{escape(admin_url)}"
                   style="background: #28a745; color: white; text-decoration: none; padding: 12px 24px; border-radius: 6px; display: inline-block;">
                    打开后台管理界面
                </a>
            </div>
            <p style="color: #999; font-size: 12px; text-align: center;">
                此邮件由 {escape(site_name)} 自动发送，请勿回复。
            </p>
        </div>
    </body>
    </html>
    """

    notify_admins(
        subject,
        text_body,
        html_content=html_body,
        event_type='activation_request',
        link_url=admin_url,
        email_recipients=recipients,
    )
    return True


def send_verification_email(user, token):
    site_name = SystemConfig.get_config('site_name', 'AI数据分析预测系统')
    verify_url = _external_url('auth.verify_email', token=token)
    subject = f'{site_name} - 邮箱验证'
    html_body = f"""
    <html>
    <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
        <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
            <h2 style="color: #667eea;">验证您的邮箱</h2>
            <p>亲爱的 {escape(user.username)}：</p>
            <p>请点击下面的按钮完成邮箱验证，验证通过后即可正常登录使用系统。</p>
            <div style="text-align: center; margin: 30px 0;">
                <a href="{verify_url}"
                   style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                          color: white;
                          padding: 12px 30px;
                          text-decoration: none;
                          border-radius: 25px;
                          display: inline-block;">
                    立即验证邮箱
                </a>
            </div>
            <p>如果按钮无法点击，请复制以下链接到浏览器打开：</p>
            <p style="word-break: break-all; background: #f5f5f5; padding: 10px; border-radius: 5px;">
                {verify_url}
            </p>
            <p style="color: #666; font-size: 14px;">
                此链接将在 24 小时后失效。如非本人操作，请忽略此邮件。
            </p>
        </div>
    </body>
    </html>
    """
    _send_html_email(user.email, subject, html_body)


def _email_change_token_key(user_id):
    return f"email_change_token_{user_id}"


def _clear_email_change_token(user_id):
    pending = SystemConfig.query.filter_by(
        key=_email_change_token_key(user_id)
    ).first()
    if pending:
        db.session.delete(pending)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()


def _create_email_change_token(user, new_email, ttl_hours=24):
    """为换绑邮箱生成一次性令牌。value 存 token|expires|new_email。"""
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=ttl_hours)
    payload = f"{token}|{expires_at.isoformat()}|{new_email}"
    SystemConfig.set_config(
        _email_change_token_key(user.id),
        payload,
        f'Email change token for user {user.id}',
    )
    return token


def _resolve_email_change_user(token):
    """根据换绑令牌解析目标用户与新邮箱；无效/过期返回 (None, None)。"""
    for cfg in SystemConfig.query.filter(SystemConfig.key.like('email_change_token_%')).all():
        try:
            stored_token, expires_str, new_email = (cfg.value or '').split('|', 2)
            expires_at = datetime.fromisoformat(expires_str)
            if stored_token != token or datetime.now(timezone.utc).replace(tzinfo=None) >= expires_at:
                continue
            user_id = int(cfg.key.replace('email_change_token_', ''))
            user = User.query.get(user_id)
            if user:
                return user, new_email
        except Exception:
            continue
    return None, None


def send_email_change_verification(user, new_email, token):
    site_name = SystemConfig.get_config('site_name', 'AI数据分析预测系统')
    verify_url = _external_url('auth.verify_email_change', token=token)
    subject = f'{site_name} - 邮箱更换确认'
    html_body = f"""
    <html>
    <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
        <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
            <h2 style="color: #667eea;">确认更换邮箱</h2>
            <p>亲爱的 {escape(user.username)}：</p>
            <p>您正在将账号邮箱更换为：<strong>{escape(new_email)}</strong></p>
            <p>请点击下面的按钮完成确认，确认后新邮箱才会生效。</p>
            <div style="text-align: center; margin: 30px 0;">
                <a href="{verify_url}"
                   style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                          color: white;
                          padding: 12px 30px;
                          text-decoration: none;
                          border-radius: 25px;
                          display: inline-block;">
                    确认更换邮箱
                </a>
            </div>
            <p>如果按钮无法点击，请复制以下链接到浏览器打开：</p>
            <p style="word-break: break-all; background: #f5f5f5; padding: 10px; border-radius: 5px;">
                {verify_url}
            </p>
            <p style="color: #666; font-size: 14px;">
                此链接将在 24 小时后失效。如非本人操作，请忽略此邮件。
            </p>
        </div>
    </body>
    </html>
    """
    _send_html_email(new_email, subject, html_body)


@auth_bp.route('/verify_email_change/<token>')
def verify_email_change(token):
    user, new_email = _resolve_email_change_user(token)
    if not user or not new_email:
        flash('邮箱更换链接无效或已过期，请重新申请', 'error')
        return redirect(url_for('user.dashboard'))

    # 新邮箱可能在此期间被他人注册
    existing = User.query.filter_by(email=new_email).first()
    if existing and existing.id != user.id:
        flash('该邮箱已被其他用户使用，更换失败', 'error')
        return redirect(url_for('user.dashboard'))

    user.email = new_email
    _mark_email_verified(user)
    db.session.commit()

    pending = SystemConfig.query.filter_by(
        key=_email_change_token_key(user.id)
    ).first()
    if pending:
        db.session.delete(pending)
        db.session.commit()

    flash('邮箱更换成功', 'success')
    return redirect(url_for('user.dashboard'))


@auth_bp.route('/register', methods=['GET', 'POST'])
def register():
    if not _is_config_enabled('allow_registration', 'true'):
        flash('当前已关闭新用户注册，如需开通请联系管理员', 'error')
        return redirect(url_for('auth.login'))

    if request.method == 'POST':
        first_admin = not _has_admin_account()
        username = request.form.get('username')
        email = request.form.get('email')
        password = request.form.get('password')
        confirm_password = request.form.get('confirm_password')
        invite_code = request.form.get('invite_code', '').strip()
        require_email_verification = _email_verification_required()
        turnstile_ok, turnstile_message = _verify_turnstile_response(
            request.form.get('cf-turnstile-response', '')
        )
        if not turnstile_ok:
            flash(turnstile_message, 'error')
            return _render_auth_template('auth/register.html')
        
        # 验证输入
        if not all([username, email, password, confirm_password]):
            flash('所有字段都是必填的', 'error')
            return _render_auth_template('auth/register.html')
        
        if password != confirm_password:
            flash('两次输入的密码不一致', 'error')
            return _render_auth_template('auth/register.html')
        
        password_error = password_policy_error(password)
        if password_error:
            flash(password_error, 'error')
            return _render_auth_template('auth/register.html')
        
        # 检查用户名和邮箱是否已存在
        if User.query.filter_by(username=username).first():
            flash('用户名已存在', 'error')
            return _render_auth_template('auth/register.html')
        
        if User.query.filter_by(email=email).first():
            flash('邮箱已被注册', 'error')
            return _render_auth_template('auth/register.html')

        if require_email_verification and not _has_smtp_config():
            flash('当前已开启邮箱验证，但邮件服务未配置完成，请联系管理员', 'error')
            return _render_auth_template('auth/register.html')
        
        # 首个注册用户自动成为管理员
        user = User(username=username, email=email, is_admin=first_admin)
        user.set_password(password)
        
        db.session.add(user)
        db.session.flush()  # 获取用户 ID，但暂不提交事务
        
        # 处理邀请码
        invite_success = False
        if invite_code:
            try:
                invite_record = InviteCode.query.filter_by(code=invite_code).first()
                if invite_record:
                    success, message = invite_record.use_invite_code(user)
                    if success:
                        invite_success = True
                        flash(f'注册成功，{message}', 'success')
                    else:
                        flash(f'邀请码错误：{message}', 'error')
                        db.session.rollback()
                        return _render_auth_template('auth/register.html')
                else:
                    flash('邀请码无效', 'error')
                    db.session.rollback()
                    return _render_auth_template('auth/register.html')
            except Exception as e:
                print(f"邀请码处理错误: {e}")
                flash('邀请码处理时出现错误，请稍后重试', 'error')
                db.session.rollback()
                return _render_auth_template('auth/register.html')
        
        if first_admin or not invite_code:
            user.extend_activation(7)
            user.is_active = True
            user.auto_prediction_enabled = True

        db.session.commit()

        if first_admin:
            flash('注册成功，您已成为首个管理员账号', 'success')
        elif require_email_verification:
            try:
                _mark_email_verification_pending(user)
                verification_token = _create_email_verification_token(user)
                send_verification_email(user, verification_token)
                flash('注册成功，请先到邮箱完成验证后再登录', 'success')
            except Exception as e:
                flash(f'注册成功，但验证邮件发送失败：{str(e)}', 'warning')
        elif not invite_success:
            flash('注册成功，账号已自动激活 7 天。', 'success')
        
        return redirect(url_for('auth.login'))
    
    return _render_auth_template('auth/register.html')

@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username_or_email = request.form.get('username')
        password = request.form.get('password')
        turnstile_ok, turnstile_message = _verify_turnstile_response(
            request.form.get('cf-turnstile-response', '')
        )
        if not turnstile_ok:
            flash(turnstile_message, 'error')
            return _render_auth_template('auth/login.html')
        
        if not username_or_email or not password:
            flash('请输入用户名/邮箱和密码', 'error')
            return _render_auth_template('auth/login.html')

        # 登录防爆破：账号维度 + 来源 IP 维度双计数，只有失败才记账。
        account_key = f"login:account:{username_or_email.strip().lower()}"
        ip_key = f"login:ip:{client_ip()}"
        if rate_blocked(ip_key, LOGIN_IP_FAILURE_LIMIT, LOGIN_FAILURE_WINDOW_SECONDS):
            flash('当前网络登录尝试过于频繁，请 15 分钟后再试', 'error')
            return _render_auth_template('auth/login.html')
        
        # 支持用户名或邮箱登录
        user = User.query.filter((User.username == username_or_email) | 
                                (User.email == username_or_email)).first()
        password_ok = bool(user and user.check_password(password))
        
        if password_ok:
            # 密码正确始终放行：账号维度的失败计数只影响「错误密码」的响应，
            # 否则攻击者可用错误密码把真实用户锁在门外（锁定型 DoS）。
            rate_reset(account_key)
            if _email_verification_required() and not _is_email_verified(user):
                try:
                    verification_token = _create_email_verification_token(user)
                    send_verification_email(user, verification_token)
                    flash('您的邮箱还未验证，验证邮件已重新发送，请查收后再登录', 'warning')
                except Exception as e:
                    flash(f'您的邮箱还未验证，且补发验证邮件失败：{str(e)}', 'error')
                return _render_auth_template('auth/login.html')

            _login_user_session(user)
            
            if user.is_admin:
                return redirect(url_for('admin.dashboard'))
            else:
                return redirect(url_for('user.dashboard'))
        else:
            account_locked = rate_blocked(
                account_key, LOGIN_ACCOUNT_FAILURE_LIMIT, LOGIN_FAILURE_WINDOW_SECONDS
            )
            rate_record(account_key, LOGIN_FAILURE_WINDOW_SECONDS)
            rate_record(ip_key, LOGIN_FAILURE_WINDOW_SECONDS)
            if account_locked:
                flash('该账号登录失败次数过多，请 15 分钟后再试，或使用“忘记密码”重置密码', 'error')
            else:
                flash('用户名、邮箱或密码错误', 'error')
    
    return _render_auth_template('auth/login.html')


@auth_bp.route('/github/login')
def github_login():
    config = _github_oauth_config()
    if not config:
        flash('GitHub 登录尚未配置', 'error')
        return redirect(url_for('auth.login'))

    state = secrets.token_urlsafe(24)
    session['github_oauth_state'] = state
    session['github_oauth_mode'] = 'login'
    query = urlencode({
        'client_id': config['client_id'],
        'redirect_uri': _external_url('auth.github_callback'),
        'scope': 'read:user user:email',
        'state': state,
        'allow_signup': 'true',
    })
    return redirect(f'https://github.com/login/oauth/authorize?{query}')


@auth_bp.route('/github/bind')
def github_bind():
    config = _github_oauth_config()
    if not config:
        flash('GitHub 登录尚未配置', 'error')
        return redirect(url_for('user.dashboard'))
    if 'user_id' not in session:
        flash('请先登录后再绑定 GitHub', 'error')
        return redirect(url_for('auth.login'))

    state = secrets.token_urlsafe(24)
    session['github_oauth_state'] = state
    session['github_oauth_mode'] = 'bind'
    query = urlencode({
        'client_id': config['client_id'],
        'redirect_uri': _external_url('auth.github_callback'),
        'scope': 'read:user user:email',
        'state': state,
        'allow_signup': 'true',
    })
    return redirect(f'https://github.com/login/oauth/authorize?{query}')


@auth_bp.route('/github/callback')
def github_callback():
    config = _github_oauth_config()
    if not config:
        flash('GitHub 登录尚未配置', 'error')
        return redirect(url_for('auth.login'))

    state = request.args.get('state', '')
    mobile_state_payload = _pop_config_json(_mobile_github_state_key(state))
    if mobile_state_payload is not None:
        return _handle_mobile_github_callback(config, mobile_state_payload)

    expected_state = session.pop('github_oauth_state', '')
    oauth_mode = session.pop('github_oauth_mode', 'login')
    if not state or not expected_state or not secrets.compare_digest(state, expected_state):
        flash('GitHub 登录状态已失效，请重试', 'error')
        return redirect(url_for('auth.login'))

    code = request.args.get('code', '')
    if not code:
        flash('GitHub 授权失败，请重试', 'error')
        return redirect(url_for('auth.login'))

    try:
        token_response = requests.post(
            'https://github.com/login/oauth/access_token',
            data={
                'client_id': config['client_id'],
                'client_secret': config['client_secret'],
                'code': code,
                'redirect_uri': _external_url('auth.github_callback'),
            },
            headers={'Accept': 'application/json'},
            timeout=12,
        )
        token_response.raise_for_status()
        token_payload = token_response.json() or {}
        access_token = str(token_payload.get('access_token') or '').strip()
        if not access_token:
            raise ValueError(token_payload.get('error_description') or 'missing access token')

        profile, email = _fetch_github_verified_email(access_token)
    except Exception as e:
        print(f'GitHub 回调失败: {e}')
        flash('GitHub 登录失败，请稍后重试', 'error')
        return redirect(url_for('auth.login'))

    if not email:
        flash('GitHub 账号没有可用的已验证邮箱，无法登录', 'error')
        return redirect(url_for('auth.login'))

    github_id = str(profile.get('id') or '').strip()
    github_login_name = str(profile.get('login') or '').strip()

    if oauth_mode == 'bind':
        current_user_id = session.get('user_id')
        current_user = User.query.get(current_user_id) if current_user_id else None
        if not current_user:
            flash('登录状态已失效，请重新登录后再绑定 GitHub', 'error')
            return redirect(url_for('auth.login'))
        if not github_id:
            flash('GitHub 账号信息不完整，绑定失败', 'error')
            return redirect(url_for('user.dashboard'))
        existing_user = User.query.filter(
            User.github_id == github_id,
            User.id != current_user.id,
        ).first()
        if existing_user:
            flash('这个 GitHub 账号已经绑定到其他用户', 'error')
            return redirect(url_for('user.dashboard'))

        current_user.github_id = github_id
        current_user.github_username = github_login_name
        db.session.commit()
        flash('GitHub 账号绑定成功', 'success')
        return redirect(url_for('user.dashboard'))

    # 与 _resolve_github_login_user 相同的安全策略：
    # 未绑定 GitHub 且邮箱已注册的既有账号绝不自动绑定——
    # 邮箱相同不能作为账号归属凭证，否则任何 GitHub 邮箱与某注册
    # 邮箱相同的人都能接管该账号。
    user = User.query.filter_by(github_id=github_id).first() if github_id else None
    if user:
        if _email_verification_required() and not _is_email_verified(user):
            _mark_email_verified(user)
        _login_user_session(user)
        if user.is_admin:
            return redirect(url_for('admin.dashboard'))
        return redirect(url_for('user.dashboard'))

    existing_by_email = User.query.filter_by(email=email).first() if email else None
    if existing_by_email:
        flash(
            '该邮箱已注册本系统账号，请先用账号密码登录，'
            '然后在账号设置中完成 GitHub 绑定后再使用 GitHub 登录',
            'error',
        )
        return redirect(url_for('auth.login'))

    if not _is_config_enabled('allow_registration', 'true'):
        flash('该 GitHub 邮箱尚未绑定本系统账号，且当前不允许新用户注册', 'error')
        return redirect(url_for('auth.login'))

    first_admin = not _has_admin_account()
    github_login_name = github_login_name or email.split('@', 1)[0]
    user = User(
        username=_unique_github_username(github_login_name),
        email=email,
        github_id=github_id or None,
        github_username=github_login_name,
        is_admin=first_admin,
    )
    user.set_password(secrets.token_urlsafe(32))
    user.extend_activation(7)
    user.is_active = True
    user.auto_prediction_enabled = True
    db.session.add(user)
    db.session.commit()
    _mark_email_verified(user)

    _login_user_session(user)
    if user.is_admin:
        return redirect(url_for('admin.dashboard'))
    return redirect(url_for('user.dashboard'))


@auth_bp.route('/setup-admin', methods=['GET', 'POST'])
def setup_admin():
    abort(404)

@auth_bp.route('/logout')
def logout():
    session.clear()
    flash('已成功退出登录', 'success')
    return redirect(url_for('auth.login'))


@auth_bp.route('/verify_email/<token>')
def verify_email(token):
    user = _resolve_email_verification_user(token)
    if not user:
        flash('邮箱验证链接无效或已过期，请重新登录后获取新的验证邮件', 'error')
        return redirect(url_for('auth.login'))

    _mark_email_verified(user)
    flash('邮箱验证成功，现在可以正常登录了', 'success')
    return redirect(url_for('auth.login'))

@auth_bp.route('/activate', methods=['GET', 'POST'])
def activate():
    if 'user_id' not in session:
        flash('请先登录', 'error')
        return redirect(url_for('auth.login'))
    
    user = User.query.get(session['user_id'])
    if not user:
        session.clear()
        flash('登录状态已失效，请重新登录', 'error')
        return redirect(url_for('auth.login'))

    def _render_activate_page():
        requests = ActivationCodeRequest.query.filter_by(user_id=user.id).order_by(
            ActivationCodeRequest.created_at.desc()
        ).limit(10).all()
        has_pending_request = any(item.status == 'pending' for item in requests)
        return render_template(
            'auth/activate.html',
            activation_requests=requests,
            has_pending_request=has_pending_request,
        )

    if user.is_active:
        flash('您的账号已经激活', 'info')
        return redirect(url_for('user.dashboard'))
    
    if request.method == 'POST':
        activation_code = request.form.get('activation_code')
        
        if not activation_code:
            flash('请输入激活码', 'error')
            return _render_activate_page()
        
        # 只检查管理员生成的激活码
        code_record = ActivationCode.query.filter_by(code=activation_code).first()
        if code_record:
            # 使用激活码验证方法，传入用户对象
            success, message = code_record.use_code(user)
            if success:
                db.session.commit()
                session['is_active'] = True
                flash('账号激活成功，现在可以使用全部功能了。', 'success')
                return redirect(url_for('user.dashboard'))
            else:
                flash(message, 'error')
                return _render_activate_page()
        
        flash('激活码无效或已被使用', 'error')

    return _render_activate_page()


@auth_bp.route('/request_activation_code', methods=['POST'])
def request_activation_code():
    if 'user_id' not in session:
        flash('请先登录', 'error')
        return redirect(url_for('auth.login'))

    user = User.query.get(session['user_id'])
    if not user:
        flash('用户不存在', 'error')
        return redirect(url_for('auth.login'))

    if user.is_active:
        flash('账号已激活，无需申请激活码', 'info')
        return redirect(url_for('user.dashboard'))

    pending_request = ActivationCodeRequest.query.filter_by(
        user_id=user.id,
        status='pending'
    ).first()
    if pending_request:
        flash('您已有待处理的激活码申请，请等待管理员发放', 'info')
        return redirect(url_for('auth.activate'))

    request_note = (request.form.get('request_note') or '').strip()
    request_record = ActivationCodeRequest(
        user_id=user.id,
        username=user.username,
        email=user.email,
        request_note=request_note,
        status='pending',
    )
    db.session.add(request_record)
    db.session.commit()

    auto_approved = False
    try:
        from activation_code_routes import auto_approve_activation_request
        auto_approved, _ = auto_approve_activation_request(request_record)
    except Exception as e:
        print(f"Failed to auto approve activation request: {e}")
    if auto_approved:
        session['is_active'] = True
        flash('申请已自动通过，账号已激活 3 个月。', 'success')
        return redirect(url_for('user.dashboard'))

    try:
        send_activation_request_notification(request_record)
    except Exception as e:
        print(f"Failed to send activation request admin notification: {e}")

    flash('激活码申请已提交，管理员处理后会显示在本页', 'success')
    return redirect(url_for('auth.activate'))

@auth_bp.route('/forgot_password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        email = request.form.get('email')
        turnstile_ok, turnstile_message = _verify_turnstile_response(
            request.form.get('cf-turnstile-response', '')
        )
        if not turnstile_ok:
            flash(turnstile_message, 'error')
            return _render_auth_template('auth/forgot_password.html')
        
        if not email:
            flash('请输入邮箱地址', 'error')
            return _render_auth_template('auth/forgot_password.html')
        
        # 与移动端保持一致：无论邮箱是否注册都返回相同提示，避免账号邮箱被枚举
        generic_message = '如果该邮箱已注册，重置密码链接将发送到邮箱'
        user = User.query.filter_by(email=email).first()
        if not user:
            flash(generic_message, 'success')
            return redirect(url_for('auth.login'))

        # 生成重置令牌
        reset_token = secrets.token_urlsafe(32)

        # 将令牌存储到系统配置中，设置 1 小时过期
        token_key = f"reset_token_{user.id}"
        token_data = f"{reset_token}|{(datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)).isoformat()}"
        SystemConfig.set_config(token_key, token_data, "密码重置令牌")

        # 发送邮件；无论 SMTP 是否配置成功都返回相同提示，避免响应差异泄露邮箱是否存在
        try:
            send_reset_email(user.email, user.username, reset_token)
        except Exception as e:
            print(f'密码重置邮件发送失败: {e}')
        flash(generic_message, 'success')
        return redirect(url_for('auth.login'))
    
    return _render_auth_template('auth/forgot_password.html')

@auth_bp.route('/reset_password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    # 验证令牌
    user = None
    for config in SystemConfig.query.filter(SystemConfig.key.like('reset_token_%')).all():
        try:
            stored_token, expires_str = config.value.split('|')
            expires_at = datetime.fromisoformat(expires_str)
            
            if hmac.compare_digest(str(stored_token), str(token)) and datetime.now(timezone.utc).replace(tzinfo=None) < expires_at:
                user_id = int(config.key.replace('reset_token_', ''))
                user = User.query.get(user_id)
                break
        except:
            continue
    
    if not user:
        flash('重置链接无效或已过期', 'error')
        return redirect(url_for('auth.forgot_password'))
    
    if request.method == 'POST':
        password = request.form.get('password')
        confirm_password = request.form.get('confirm_password')
        
        if not password or not confirm_password:
            flash('请填写所有字段', 'error')
            return render_template('auth/reset_password.html')
        
        if password != confirm_password:
            flash('两次输入的密码不一致', 'error')
            return render_template('auth/reset_password.html')
        
        password_error = password_policy_error(password)
        if password_error:
            flash(password_error, 'error')
            return render_template('auth/reset_password.html')
        
        # 更新密码
        user.set_password(password)
        db.session.commit()
        
        # 删除重置令牌
        token_key = f"reset_token_{user.id}"
        config = SystemConfig.query.filter_by(key=token_key).first()
        if config:
            db.session.delete(config)
            db.session.commit()
        
        flash('密码重置成功，请使用新密码登录', 'success')
        return redirect(url_for('auth.login'))
    
    return render_template('auth/reset_password.html')

def send_reset_email(email, username, token):
    """发送密码重置邮件"""
    site_name = SystemConfig.get_config('site_name', 'AI数据分析预测系统')

    reset_url = _external_url('auth.reset_password', token=token)
    subject = f'{site_name} - 密码重置'
    html_body = f"""
    <html>
    <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
        <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
            <h2 style="color: #667eea;">密码重置请求</h2>
            <p>亲爱的 {escape(username)}：</p>
            <p>您正在重置 {escape(site_name)} 的密码。请点击下面的链接设置新密码：</p>
            <div style="text-align: center; margin: 30px 0;">
                <a href="{reset_url}" 
                   style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); 
                          color: white; 
                          padding: 12px 30px; 
                          text-decoration: none; 
                          border-radius: 25px; 
                          display: inline-block;">
                    重置密码
                </a>
            </div>
            <p>如果按钮无法点击，请复制以下链接到浏览器地址栏：</p>
            <p style="word-break: break-all; background: #f5f5f5; padding: 10px; border-radius: 5px;">
                {reset_url}
            </p>
            <p style="color: #666; font-size: 14px;">
                此链接将在 1 小时后过期。如果您没有请求重置密码，请忽略此邮件。
            </p>
            <hr style="border: none; border-top: 1px solid #eee; margin: 30px 0;">
            <p style="color: #999; font-size: 12px; text-align: center;">
                {escape(site_name)} 自动发送，请勿回复此邮件
            </p>
        </div>
    </body>
    </html>
    """
    
    _send_html_email(email, subject, html_body)
