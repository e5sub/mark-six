from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, has_request_context, jsonify, request, session, url_for
from markupsafe import escape
from sqlalchemy import desc

from models import ActivationCode, ActivationCodeRequest, SystemConfig, User, db
from notification_service import notify_user
from auth import _external_url


activation_code_bp = Blueprint('activation_code', __name__, url_prefix='/admin/activation_codes')
VALIDITY_TYPES = {'permanent', 'day', 'month', 'quarter', 'year'}
AUTO_APPROVE_CONFIG_KEY = 'auto_approve_activation_request'
AUTO_APPROVE_VALIDITY = 'quarter'
AUTO_APPROVE_NOTE = '自动审批通过'


def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'success': False, 'message': '需要管理员权限'}), 403
        # 与 admin.py 的 admin_required 保持一致：实时查库校验管理员身份，
        # 避免依赖会话中的 is_admin 快照（撤销管理员权限后仍可能残留访问权）。
        user = User.query.get(session['user_id'])
        if not user or not user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'}), 403
        return f(*args, **kwargs)

    return decorated_function


def _validity_label(value):
    labels = {
        'permanent': '永久',
        'day': '1天',
        'month': '1个月',
        'quarter': '3个月',
        'year': '1年',
    }
    return labels.get(value, value or '未知')


def _auto_approve_enabled():
    raw = str(SystemConfig.get_config(AUTO_APPROVE_CONFIG_KEY, 'false')).strip().lower()
    return raw in {'true', '1', 'yes', 'on'}


def _issue_code_for_request(request_record, validity_type, admin_note=''):
    """为申请单发放并使用激活码；返回 (ok, message, code, user)，不提交事务。"""
    if request_record.status not in {'pending', 'rejected'}:
        return False, '该申请当前不能再次发放', None, None
    if validity_type not in VALIDITY_TYPES:
        return False, '无效的发放类型', None, None

    user = User.query.get(request_record.user_id)
    if not user:
        return False, '申请用户不存在', None, None

    code = ActivationCode()
    code.code = ActivationCode.generate_code()
    code.set_validity(validity_type)
    db.session.add(code)
    # 先落库拿到 id：use_code() 的原子占位 UPDATE 依赖 code.id 匹配，
    # 未 flush 的新对象 id 为 None，会被误判为“激活码已被使用”。
    db.session.flush()

    request_record.status = 'issued'
    request_record.admin_note = admin_note
    request_record.issued_code = code.code
    request_record.issued_validity_type = validity_type
    request_record.processed_at = datetime.now()

    success, message = code.use_code(user)
    if not success:
        return False, message, None, user
    request_record.status = 'used'
    return True, '', code, user


def auto_approve_activation_request(request_record):
    """按系统开关自动审批激活申请，发放 3 个月激活码。"""
    if not _auto_approve_enabled() or request_record.status != 'pending':
        return False, None
    user = User.query.get(request_record.user_id)
    if not user or user.is_active:
        return False, None

    ok, message, code, user = _issue_code_for_request(
        request_record, AUTO_APPROVE_VALIDITY, AUTO_APPROVE_NOTE
    )
    if not ok:
        db.session.rollback()
        print(f'自动审批激活申请 {request_record.id} 失败: {message}')
        return False, None
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f'自动审批激活申请 {request_record.id} 提交失败: {e}')
        return False, None

    try:
        _send_activation_request_result_notification(
            user,
            request_record,
            'approved',
            validity_type=AUTO_APPROVE_VALIDITY,
            code=code.code,
            admin_note=AUTO_APPROVE_NOTE,
        )
    except Exception as e:
        print(f'自动审批激活申请 {request_record.id} 通知失败: {e}')

    if (
        has_request_context()
        and 'user_id' in session
        and session['user_id'] == request_record.user_id
    ):
        session['is_active'] = True
    return True, code.code


def _send_activation_request_result_notification(user, request_record, decision, validity_type=None, code=None, admin_note=''):
    if not user:
        return

    if decision == 'approved':
        title = '您的激活码申请已通过'
        content = '管理员已批准您的激活码申请，系统已为您发放激活码。'
        detail_parts = []
        if code:
            detail_parts.append(f'激活码：{code}')
        if validity_type:
            detail_parts.append(f'有效期：{_validity_label(validity_type)}')
        if admin_note:
            detail_parts.append(f'管理员备注：{admin_note}')
        if detail_parts:
            content = f'{content}\n' + '\n'.join(detail_parts)
        html_content = f"""
        <html>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
            <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
                <h2 style="color: #28a745;">您的激活码申请已通过</h2>
                <p>管理员已批准您的激活码申请，系统已为您发放激活码。</p>
                <p><strong>申请编号：</strong>{request_record.id}</p>
                {f'<p><strong>激活码：</strong>{escape(code)}</p>' if code else ''}
                {f'<p><strong>有效期：</strong>{escape(_validity_label(validity_type))}</p>' if validity_type else ''}
                {f'<p><strong>管理员备注：</strong>{escape(admin_note)}</p>' if admin_note else ''}
                <p>您可以前往系统查看相关通知。</p>
            </div>
        </body>
        </html>
        """
    else:
        title = '您的激活码申请已被拒绝'
        content = '管理员已拒绝您的激活码申请。'
        if admin_note:
            content = f'{content}\n管理员备注：{admin_note}'
        html_content = f"""
        <html>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
            <div style="max-width: 600px; margin: 0 auto; padding: 20px;">
                <h2 style="color: #dc3545;">您的激活码申请已被拒绝</h2>
                <p>管理员已拒绝您的激活码申请。</p>
                <p><strong>申请编号：</strong>{request_record.id}</p>
                {f'<p><strong>管理员备注：</strong>{escape(admin_note)}</p>' if admin_note else ''}
                <p>如有疑问，可以联系管理员进一步说明。</p>
            </div>
        </body>
        </html>
        """

    notify_user(
        user,
        title,
        content,
        html_content=html_content,
        event_type='activation_request_result',
        link_url=_external_url('user.notifications'),
        email_subject=title,
    )


@activation_code_bp.route('/generate', methods=['POST'])
@admin_required
def generate_activation_codes():
    try:
        data = request.get_json(silent=True) or {}
        count = int(data.get('count', 1))
        validity_type = str(data.get('validity_type', 'permanent') or 'permanent').strip()
        if validity_type not in VALIDITY_TYPES:
            return jsonify({'success': False, 'message': '无效的激活码类型'})

        if count < 1 or count > 100:
            return jsonify({'success': False, 'message': '生成数量必须在 1 到 100 之间'})

        generated_codes = []
        for _ in range(count):
            code = ActivationCode()
            code.code = ActivationCode.generate_code()
            code.set_validity(validity_type)
            db.session.add(code)
            generated_codes.append(code.code)

        db.session.commit()
        return jsonify({
            'success': True,
            'message': f'成功生成 {count} 个激活码',
            'codes': generated_codes,
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'生成失败：{str(e)}'})


@activation_code_bp.route('/list', methods=['GET'])
@admin_required
def list_activation_codes():
    try:
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 10, type=int)

        query = ActivationCode.query.order_by(desc(ActivationCode.created_at))
        total = query.count()
        codes = query.limit(per_page).offset((page - 1) * per_page).all()

        result = []
        for code in codes:
            user = User.query.filter_by(username=code.used_by).first() if code.used_by else None
            result.append({
                'id': code.id,
                'code': code.code,
                'is_used': code.is_used,
                'used_by': code.used_by,
                'created_at': code.created_at.strftime('%Y-%m-%d %H:%M:%S') if code.created_at else None,
                'used_at': code.used_at.strftime('%Y-%m-%d %H:%M:%S') if code.used_at else None,
                'validity_type': code.validity_type,
                'validity_label': _validity_label(code.validity_type),
                'expires_at': code.expires_at.strftime('%Y-%m-%d %H:%M:%S') if code.expires_at else None,
                'is_expired': code.is_expired(),
                'user_email': user.email if user else None,
            })

        return jsonify({
            'success': True,
            'data': result,
            'pagination': {
                'page': page,
                'per_page': per_page,
                'total': total,
                'pages': (total + per_page - 1) // per_page,
            },
        })
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取激活码列表失败：{str(e)}'})


@activation_code_bp.route('/requests', methods=['GET'])
@admin_required
def list_activation_code_requests():
    try:
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 10, type=int)
        status = str(request.args.get('status', '') or '').strip()
        days = request.args.get('days', type=int)

        query = ActivationCodeRequest.query.order_by(
            ActivationCodeRequest.status.asc(),
            ActivationCodeRequest.created_at.desc(),
        )
        if status == 'history':
            query = query.filter(ActivationCodeRequest.status != 'pending')
        elif status:
            query = query.filter_by(status=status)

        if days and days > 0:
            cutoff = datetime.now() - timedelta(days=days)
            query = query.filter(ActivationCodeRequest.created_at >= cutoff)

        total = query.count()
        rows = query.limit(per_page).offset((page - 1) * per_page).all()

        return jsonify({
            'success': True,
            'data': [item.to_dict() for item in rows],
            'pagination': {
                'page': page,
                'per_page': per_page,
                'total': total,
                'pages': (total + per_page - 1) // per_page,
            },
        })
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取申请记录失败：{str(e)}'})


@activation_code_bp.route('/requests/<int:request_id>/issue', methods=['POST'])
@admin_required
def issue_activation_code_request(request_id):
    try:
        payload = request.get_json(silent=True) or {}
        validity_type = str(payload.get('validity_type', 'month') or 'month').strip()
        admin_note = str(payload.get('admin_note', '') or '').strip()

        request_record = ActivationCodeRequest.query.get_or_404(request_id)
        ok, message, code, user = _issue_code_for_request(
            request_record, validity_type, admin_note
        )
        if not ok:
            db.session.rollback()
            return jsonify({'success': False, 'message': message})

        db.session.commit()
        _send_activation_request_result_notification(
            user,
            request_record,
            'approved',
            validity_type=validity_type,
            code=code.code,
            admin_note=admin_note,
        )
        return jsonify({
            'success': True,
            'message': '激活码发放成功，用户已自动激活',
            'code': code.code,
            'validity_label': _validity_label(validity_type),
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'发放失败：{str(e)}'})


@activation_code_bp.route('/requests/<int:request_id>/reject', methods=['POST'])
@admin_required
def reject_activation_code_request(request_id):
    try:
        payload = request.get_json(silent=True) or {}
        admin_note = str(payload.get('admin_note', '') or '').strip()

        request_record = ActivationCodeRequest.query.get_or_404(request_id)
        if request_record.status not in {'pending', 'issued'}:
            return jsonify({'success': False, 'message': '该申请当前不能驳回'})

        applicant = User.query.get(request_record.user_id)
        request_record.status = 'rejected'
        request_record.admin_note = admin_note
        request_record.processed_at = datetime.now()
        db.session.commit()
        _send_activation_request_result_notification(
            applicant,
            request_record,
            'rejected',
            admin_note=admin_note,
        )
        return jsonify({'success': True, 'message': '申请已驳回'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'驳回失败：{str(e)}'})


@activation_code_bp.route('/<code>/delete', methods=['DELETE'])
@admin_required
def delete_activation_code(code):
    try:
        activation_code = ActivationCode.query.filter_by(code=code).first()
        if not activation_code:
            return jsonify({'success': False, 'message': '激活码不存在'})

        if activation_code.is_used:
            return jsonify({'success': False, 'message': '已使用的激活码不能删除'})

        db.session.delete(activation_code)
        db.session.commit()
        return jsonify({'success': True, 'message': '激活码删除成功'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'删除失败：{str(e)}'})
