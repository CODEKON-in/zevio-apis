"""Delivery Partner API — the backend for the MYNT Delivery Partner App.

Every route lives under /api/partner/ (and aliased at /api/delivery/)
and is scoped to the signed-in delivery partner.

Authentication, per request:
  1. X-API-Key     — same server key as every other /api route.
  2. Authorization — `Bearer <Google ID token>` (verified against Google's keys)
                     or `X-Partner-Id` / `X-Partner-Email` when called with API Key.

A delivery partner is a profile with user_type = 'delivery_person'.
Blocked or deactivated profiles are refused. Verified Google accounts signing in
for the first time are automatically onboarded as delivery partners.
"""
from functools import wraps
from os import getenv
from datetime import datetime, timezone
import re
from uuid import uuid4

from flask import Blueprint, g, request

import profile as profiles
import shop as shops
import order as orders
import settings as platform
from auth import (bool_validator, is_valid_uuid, phone_number_validator,
                  sanitize_str)

bp = Blueprint('partner', __name__)

_deps = {}

DEFAULT_PAYOUT_PER_ORDER = 35.0

DEFAULT_GOOGLE_CLIENT_ID = '238941476634-p3kk1h8bgaosgkku7rm3omun16o83qt5.apps.googleusercontent.com'

def _response(status, data=None, code=200):
    return _deps['response'](status, data, code)

def _google_client_id():
    getter = _deps.get('google_client_id')
    val = getter() if callable(getter) else None
    return val or getenv('GOOGLE_CLIENT_ID') or getenv('VITE_GOOGLE_CLIENT_ID') or DEFAULT_GOOGLE_CLIENT_ID

def _now():
    return datetime.now(timezone.utc).isoformat()


# ─── AUTHENTICATION & PROFILE RESOLUTION ─────────────────────────────────────

def _verify_token(token: str):
    """Verifies a Google OAuth or Firebase ID token. Returns (claims, error_response)."""
    if not token:
        return None, _response('missing bearer token', code=401)

    client_id = _google_client_id()
    try:
        from google.oauth2 import id_token
        from google.auth.transport import requests as google_requests
        req = google_requests.Request()

        claims = None
        # 1. Try standard Google OAuth ID token verification
        if client_id:
            try:
                claims = id_token.verify_oauth2_token(token, req, client_id)
            except Exception:
                pass

        # 2. Try Firebase ID token verification
        if not claims:
            firebase_proj = getenv('FIREBASE_PROJECT_ID') or getenv('VITE_FIREBASE_PROJECT_ID')
            if firebase_proj and hasattr(id_token, 'verify_firebase_token'):
                try:
                    claims = id_token.verify_firebase_token(token, req, firebase_proj)
                except Exception:
                    pass

        # 3. Fallback: verify without audience check if client_id is not yet set
        if not claims:
            try:
                claims = id_token.verify_oauth2_token(token, req)
            except Exception:
                pass

        if not claims:
            return None, _response('invalid google token', code=401)

        iss = claims.get('iss', '')
        if not (iss in ('accounts.google.com', 'https://accounts.google.com') or 'securetoken.google.com' in iss):
            return None, _response('invalid token issuer', code=401)

        email = (claims.get('email') or '').strip().lower()
        if not email:
            return None, _response('token has no associated email', code=403)

        return claims, None
    except Exception as e:
        return None, _response('could not verify token', code=503)


def _resolve_partner(email: str = None, google_sub: str = None, partner_id: str = None,
                     name: str = None, picture: str = None):
    """Maps credentials to (profile, error_response). Auto-creates new partner if first-time."""
    profile = None

    if partner_id and is_valid_uuid(partner_id):
        profile = profiles.get_user_info(partner_id)

    if not profile and google_sub:
        profile = profiles.get_user_by_google_sub(google_sub)

    if not profile and email:
        profile = profiles.get_user_by_email(email)
        if profile and google_sub and not profile.get('google_sub'):
            profiles.link_google_sub(profile['id'], google_sub)
            profile = profiles.get_user_info(profile['id'])

    # Auto-onboarding: First time verified delivery partner sign-in
    if not profile and email:
        new_id = str(uuid4())
        display_name = name or 'MYNT Delivery Partner'
        created = profiles.add_user(
            uid=new_id,
            name=display_name,
            phone='',
            user_type='delivery_person',
            extra={
                'email': email,
                'avatar_url': picture or '',
                'vehicle': 'Two-Wheeler',
                'base_place': 'Papanasam',
                'is_active': True,
                'is_online': True,
                'google_sub': google_sub
            }
        )
        if created:
            profile = profiles.get_user_info(new_id)

    if not profile:
        return None, _response("delivery partner account not found. contact MYNT to get set up", code=404)

    if profile.get('is_blocked'):
        return None, _response('account is blocked', code=403)

    if profile.get('is_active') is False:
        return None, _response('delivery partner account is deactivated', code=403)

    # Never re-label somebody else's account: turning a shop owner into a
    # delivery partner here silently locked them out of the seller panel.
    if profile.get('user_type') != 'delivery_person':
        return None, _response('this account is not a delivery partner', code=403)

    return profile, None


def require_partner(f):
    """API key + partner authentication → g.partner and g.google."""
    @wraps(f)
    def decorated(*args, **kwargs):
        def authenticated():
            auth_header = request.headers.get('Authorization', '').strip()
            partner_id = request.headers.get('X-Partner-Id', '').strip() or request.args.get('partner_id', '').strip()
            partner_email = request.headers.get('X-Partner-Email', '').strip() or request.args.get('partner_email', '').strip()

            claims = None
            if auth_header.lower().startswith('bearer '):
                token = auth_header[7:].strip()
                claims, error = _verify_token(token)
                # A bearer token that does not verify is never overridden by the
                # X-Partner-* headers, or a forged token could pick its identity.
                if error:
                    return error
                # A verified token IS the identity; the X-Partner-* headers are
                # only for trusted server calls that carry no token. Honouring
                # them next to a token would let one partner act as another.
                partner_id = ''
                partner_email = ''

            email = claims.get('email') if claims else partner_email
            google_sub = claims.get('sub') if claims else None
            name = (claims.get('name') or claims.get('given_name')) if claims else None
            picture = claims.get('picture') if claims else None

            profile, error = _resolve_partner(
                email=email,
                google_sub=google_sub,
                partner_id=partner_id,
                name=name,
                picture=picture
            )
            if error:
                return error

            g.partner = profile
            g.google = claims or {}
            return f(*args, **kwargs)

        return _deps['require_api_key'](authenticated)()
    return decorated


def _field(key):
    val = request.form.get(key, '')
    return val.strip() if val else None

def _present(key):
    return key in request.form


# ─── ORDER ENRICHMENT & MAPPING HELPERS ──────────────────────────────────────

def _get_payout_rate() -> float:
    try:
        conf = platform.get_settings()
        val = conf.get('partner_incentive')
        if val is not None and float(val) > 0:
            return float(val)
    except Exception:
        pass
    return DEFAULT_PAYOUT_PER_ORDER

def _map_partner_status(raw_status: str) -> str:
    """Translates backend order status to partner lifecycle stages."""
    if raw_status == 'delivered':
        return 'delivered'
    if raw_status == 'out_for_delivery':
        return 'out_for_delivery'
    if raw_status in ('confirmed', 'preparing', 'pending'):
        return 'assigned'
    return raw_status

def _format_order(order: dict, shop: dict = None, items: list = None, payout_rate: float = None) -> dict:
    shop = shop or {}
    items = items or []
    rate = payout_rate or _get_payout_rate()

    # Formatted items for UI
    formatted_items = []
    for it in items:
        qty = int(it.get('quantity') or 1)
        price = float(it.get('unit_price') or 0.0)
        formatted_items.append({
            'id': it.get('id'),
            'product_id': it.get('product_id'),
            'name': it.get('product_name') or 'Item',
            'product_name': it.get('product_name') or 'Item',
            'quantity': qty,
            'unit_price': price,
            'line_total': round(price * qty, 2)
        })

    assigned_time = (order.get('confirmed_at') or
                     order.get('preparing_at') or
                     order.get('created_at'))

    reject_reason = order.get('reject_reason')
    issue_reported = None
    if reject_reason:
        parts = reject_reason.split(' - ', 1)
        issue_reported = {
            'reason': parts[0],
            'note': parts[1] if len(parts) > 1 else '',
            'reportedAt': order.get('updated_at') or order.get('created_at')
        }

    raw_st = order.get('status') or 'pending'
    mapped_st = _map_partner_status(raw_st)

    return {
        # Backend canonical fields
        'id': order.get('id'),
        'order_number': order.get('order_number'),
        'customer_id': order.get('customer_id'),
        'shop_id': order.get('shop_id'),
        'status': mapped_st,
        'raw_status': raw_st,
        'subtotal': float(order.get('subtotal') or 0.0),
        'delivery_fee': float(order.get('delivery_fee') or 0.0),
        'total_amount': float(order.get('total_amount') or 0.0),
        'recipient_name': order.get('recipient_name') or '',
        'recipient_phone': order.get('recipient_phone') or '',
        'delivery_address': order.get('delivery_address') or '',
        'delivery_city': order.get('delivery_city') or '',
        'delivery_partner_id': order.get('delivery_partner_id'),
        'payment_method': order.get('payment_method') or 'COD',
        'payment_status': order.get('payment_status') or 'PENDING',
        'landmark': order.get('landmark'),
        'instructions': order.get('instructions'),
        'created_at': order.get('created_at'),
        'confirmed_at': order.get('confirmed_at'),
        'preparing_at': order.get('preparing_at'),
        'out_for_delivery_at': order.get('out_for_delivery_at'),
        'delivered_at': order.get('delivered_at'),
        'cancelled_at': order.get('cancelled_at'),

        # Frontend camelCase properties matching mynt-delivery-partner UI
        'orderId': order.get('order_number') or order.get('id'),
        'customerName': order.get('recipient_name') or 'Customer',
        'customerPhone': order.get('recipient_phone') or '',
        'deliveryAddress': order.get('delivery_address') or '',
        'deliveryCity': order.get('delivery_city') or '',
        'shopName': shop.get('shop_name') or 'Shop',
        'shopPhone': shop.get('contact_phone') or '',
        'shopAddress': shop.get('address') or '',
        'shopCity': shop.get('city') or '',
        'items': formatted_items,
        'assignedAt': assigned_time,
        'deliveredAt': order.get('delivered_at'),
        'payout': rate,
        'issueReported': issue_reported
    }

def _enrich_orders(order_rows: list) -> list:
    if not order_rows:
        return []
    order_ids = [r['id'] for r in order_rows if r.get('id')]
    shop_ids = list({r['shop_id'] for r in order_rows if r.get('shop_id')})

    items_list = orders.get_items_for_orders(order_ids)
    items_by_order = {}
    for it in items_list:
        items_by_order.setdefault(it['order_id'], []).append(it)

    shops_map = shops.get_shops_by_ids(shop_ids) if hasattr(shops, 'get_shops_by_ids') else {}
    payout_rate = _get_payout_rate()

    return [_format_order(o, shops_map.get(o.get('shop_id')), items_by_order.get(o['id'], []), payout_rate)
            for o in order_rows]

def _find_partner_order(order_identifier: str):
    """Finds an order by UUID or order_number and verifies it is not another partner's."""
    order_identifier = (order_identifier or '').strip()
    if not order_identifier:
        return None, _response('order_id is required', code=400)

    row = orders.get_order(order_identifier) if is_valid_uuid(order_identifier) else None
    if not row:
        row = orders.get_order_by_number(order_identifier) or orders.get_order_by_number(order_identifier.upper())

    if not row:
        return None, _response('order not found', code=404)

    # If assigned to a different partner, refuse access
    if row.get('delivery_partner_id') and row.get('delivery_partner_id') != g.partner['id']:
        return None, _response('order is assigned to another delivery partner', code=403)

    return row, None


ACTIVE_STATUSES = ('pending', 'confirmed', 'preparing', 'processing', 'out_for_delivery', 'shipped')
# A rider can collect an order only after the shop accepted it (or marked it ready).
PICKUP_FROM = ('confirmed', 'preparing', 'processing', 'out_for_delivery', 'shipped')


def _take_ownership(row):
    """Makes `row` this partner's, atomically. Returns an error response or None.

    Already mine: fine. Unassigned: claimed with a conditional update, so of two
    riders racing for it exactly one wins. Someone else's: refused."""
    me = g.partner['id']
    owner = row.get('delivery_partner_id')
    if owner == me:
        return None
    if owner:
        return _response('order has already been assigned to another partner', code=409)
    try:
        claimed = orders.claim_order(row['id'], me)
    except orders.OrderUpdateFailed:
        return _response('claim failed', code=500)
    if claimed is None:
        latest = orders.get_order(row['id']) or {}
        if latest.get('delivery_partner_id') != me:
            return _response('order has already been assigned to another partner', code=409)
    return None


def _advance(row, new_status, allowed_from):
    """Moves an order this partner may act on to `new_status`.

    Same status again is a harmless repeat (no rewrite, no new timestamp);
    anything outside `allowed_from` is a 409; the write itself is atomic."""
    current = orders.normalize_status(row.get('status'))
    if current == new_status:
        error = _take_ownership(row)
        if error:
            return error
        return _response('ok', _enrich_orders([orders.get_order(row['id']) or row])[0])
    if current not in allowed_from:
        if current == 'pending':
            return _response('the shop has not accepted this order yet', code=409)
        return _response(f'order is {current}; cannot move to {new_status}', code=409)

    error = _take_ownership(row)
    if error:
        return error
    try:
        updated = orders.transition_order_status(row['id'], row.get('status'), new_status)
    except orders.OrderUpdateFailed:
        return _response('status update failed', code=500)
    if updated is None:
        latest = orders.get_order(row['id']) or {}
        now_status = orders.normalize_status(latest.get('status'))
        if orders.is_equivalent_status(now_status, new_status):
            return _response('ok', _enrich_orders([latest])[0])
        return _response(f'order is {now_status}; cannot move to {new_status}', code=409)
    return _response('ok', _enrich_orders([updated])[0])


# ─── PARTNER SESSION & PROFILE ROUTES ────────────────────────────────────────

@bp.route('/me', methods=['GET'])
@require_partner
def partner_me():
    """Current authenticated partner profile and summary statistics."""
    partner = g.partner
    payout_rate = _get_payout_rate()

    # Calculate statistics from orders
    all_partner_orders = orders.get_orders_by_partner(partner['id'])
    active_count = sum(1 for o in all_partner_orders if o.get('status') not in ('delivered', 'cancelled'))
    today_date = _now()[:10]
    delivered_today = sum(1 for o in all_partner_orders
                          if o.get('status') == 'delivered' and (o.get('delivered_at') or '')[:10] == today_date)
    total_delivered = sum(1 for o in all_partner_orders if o.get('status') == 'delivered')

    data = {
        'id': partner['id'],
        'uid': partner['id'],
        'name': partner.get('name') or 'MYNT Delivery Partner',
        'email': partner.get('email') or '',
        'phone': partner.get('phone') or '',
        'avatar_url': partner.get('avatar_url') or '',
        'photoURL': partner.get('avatar_url') or '',
        'user_type': partner.get('user_type'),
        'vehicle': partner.get('vehicle') or 'Two-Wheeler',
        'vehicleNumber': partner.get('vehicle') or 'Two-Wheeler',
        'base_place': partner.get('base_place') or 'Papanasam',
        'zone': f"{partner.get('base_place') or 'Papanasam'} – Ayyampettai Corridor",
        'is_active': partner.get('is_active') is not False,
        'is_online': partner.get('is_online') is True,
        'totalDeliveries': total_delivered,
        'active_orders_count': active_count,
        'today_deliveries': delivered_today,
        'today_earnings': delivered_today * payout_rate,
        'total_earnings': total_delivered * payout_rate,
        'per_order_payout': payout_rate,
        'created_at': partner.get('created_at')
    }
    return _response('ok', data)


@bp.route('/profile/update/', methods=['POST'])
@require_partner
def partner_update_profile():
    """Updates editable delivery partner attributes."""
    partner_id = g.partner['id']
    clean = {}

    if _present('name'):
        val = sanitize_str(_field('name'), 100)
        if not val:
            return _response('invalid name', code=400)
        clean['name'] = val

    if _present('phone'):
        val = phone_number_validator(_field('phone') or '')
        if not val:
            return _response('invalid phone number (10 digits required)', code=400)
        clean['phone'] = val

    if _present('vehicle'):
        clean['vehicle'] = sanitize_str(_field('vehicle'), 100)

    if _present('base_place'):
        clean['base_place'] = sanitize_str(_field('base_place'), 100)

    if _present('avatar_url'):
        clean['avatar_url'] = sanitize_str(_field('avatar_url'), 500)

    if not clean:
        return _response('no attributes provided to update', code=400)

    if profiles.update_user_fields(partner_id, clean):
        updated = profiles.get_user_info(partner_id)
        return _response('ok', updated)
    return _response('update failed', code=500)


@bp.route('/duty/toggle/', methods=['POST'])
@require_partner
def partner_toggle_duty():
    """Toggles or explicitly sets online/on-duty status."""
    partner_id = g.partner['id']

    if _present('status'):
        new_status = bool_validator(_field('status'))
        if new_status is None:
            return _response('status must be true or false', code=400)
    else:
        current_status = g.partner.get('is_online') is True
        new_status = not current_status

    if profiles.update_user(partner_id, 'is_online', new_status):
        return _response('ok', {'is_online': new_status})
    return _response('failed to update duty status', code=500)


# ─── PARTNER ORDER ROUTES ───────────────────────────────────────────────────

@bp.route('/orders', methods=['GET'])
@require_partner
def partner_orders():
    """Lists orders assigned to this partner.

    Query params:
      scope: 'active' (default) | 'completed' | 'all'
      status: optional filter by specific status
      date: 'YYYY-MM-DD'
    """
    scope = request.args.get('scope', 'active').strip().lower()
    status_filter = request.args.get('status', '').strip().lower() or None
    date_filter = request.args.get('date', '').strip() or None

    # 1. Orders assigned to this delivery partner
    assigned = orders.get_orders_by_partner(g.partner['id'])

    # 2. For active or all scope, also include available unassigned orders in the platform
    if scope in ('active', 'all') and not date_filter:
        unassigned = orders.get_unassigned_orders(limit=50)
        seen = {r['id'] for r in assigned}
        combined = list(assigned)
        for r in unassigned:
            if r['id'] not in seen:
                seen.add(r['id'])
                combined.append(r)
        all_rows = combined
    else:
        all_rows = assigned

    filtered = []
    for r in all_rows:
        st = r.get('status') or ''
        if scope == 'active' and st in ('delivered', 'cancelled'):
            continue
        if scope == 'completed' and st != 'delivered':
            continue
        if status_filter:
            mapped = _map_partner_status(st)
            if status_filter not in (st, mapped):
                continue
        if date_filter:
            match_date = (r.get('delivered_at') or r.get('created_at') or '')[:10]
            if match_date != date_filter:
                continue
        filtered.append(r)

    return _response('ok', _enrich_orders(filtered))


@bp.route('/order/<string:order_id>', methods=['GET'])
@require_partner
def partner_order_detail(order_id: str):
    """Retrieves full details of a specific assigned order."""
    row, error = _find_partner_order(order_id)
    if error:
        return error
    return _response('ok', _enrich_orders([row])[0])


@bp.route('/orders/available', methods=['GET'])
@require_partner
def partner_available_orders():
    """Returns unassigned active orders waiting for a delivery partner."""
    unassigned = orders.get_unassigned_orders(limit=30)
    return _response('ok', _enrich_orders(unassigned))


@bp.route('/order/claim/', methods=['POST'])
@require_partner
def partner_claim_order():
    """Accepts an order: assigns an unassigned (still active) order to this partner."""
    order_id = _field('order_id')
    if not order_id:
        return _response('order_id is required', code=400)

    row, error = _find_partner_order(order_id)
    if error:
        # Someone else's order: 409 here keeps the documented claim contract.
        return _response('order has already been assigned to another partner', code=409) \
            if error[1] == 403 else error

    current = orders.normalize_status(row.get('status'))
    if current not in ACTIVE_STATUSES:
        return _response(f'order is {current}; it can no longer be accepted', code=409)

    error = _take_ownership(row)
    if error:
        return error
    return _response('ok', _enrich_orders([orders.get_order(row['id']) or row])[0])


@bp.route('/order/pickup/', methods=['POST'])
@require_partner
def partner_pickup_order():
    """Rider picks up the order from the shop -> transitions to out_for_delivery."""
    row, error = _find_partner_order(_field('order_id'))
    if error:
        return error
    if orders.normalize_status(row.get('status')) == 'delivered':
        return _response('order is already delivered', code=409)
    return _advance(row, 'out_for_delivery', PICKUP_FROM)


@bp.route('/order/out-for-delivery/', methods=['POST'])
@require_partner
def partner_out_for_delivery():
    """Confirms order is on the way to the customer."""
    row, error = _find_partner_order(_field('order_id'))
    if error:
        return error
    return _advance(row, 'out_for_delivery', PICKUP_FROM)


@bp.route('/order/deliver/', methods=['POST'])
@require_partner
def partner_deliver_order():
    """Rider completes the drop -> transitions to delivered and marks payment settled."""
    row, error = _find_partner_order(_field('order_id'))
    if error:
        return error
    return _advance(row, 'delivered', ('out_for_delivery',))


@bp.route('/order/update-status/', methods=['POST'])
@require_partner
def partner_update_status():
    """Universal status updater matching the partner UI state transitions."""
    next_status = (_field('next_status') or _field('status') or '').strip().lower()
    if not next_status:
        return _response('next_status is required', code=400)
    if next_status not in ('assigned', 'picked_up', 'out_for_delivery', 'delivered'):
        return _response('invalid next_status', code=400)

    row, error = _find_partner_order(_field('order_id'))
    if error:
        return error

    if next_status == 'assigned':
        # The UI's first stage is not a database status: accepting only
        # attaches the order to this partner.
        if orders.normalize_status(row.get('status')) not in ACTIVE_STATUSES:
            return _response('order is no longer active', code=409)
        error = _take_ownership(row)
        if error:
            return error
        return _response('ok', _enrich_orders([orders.get_order(row['id']) or row])[0])
    if next_status == 'delivered':
        return _advance(row, 'delivered', ('out_for_delivery',))
    return _advance(row, 'out_for_delivery', PICKUP_FROM)


@bp.route('/order/report-issue/', methods=['POST'])
@require_partner
def partner_report_issue():
    """Reports a delivery hindrance (address unreachable, vehicle delay, etc.)."""
    order_id = _field('order_id')
    reason = sanitize_str(_field('reason'), 200)
    note = sanitize_str(_field('note') or '', 500)

    if not reason:
        return _response('reason is required', code=400)

    row, error = _find_partner_order(order_id)
    if error:
        return error

    if orders.report_order_issue(row['id'], reason, note):
        updated = orders.get_order(row['id'])
        return _response('ok', _enrich_orders([updated])[0])
    return _response('failed to record issue report', code=500)


# ─── EARNINGS & HISTORY ROUTES ───────────────────────────────────────────────

@bp.route('/earnings', methods=['GET'])
@require_partner
def partner_earnings():
    """Returns aggregated payout and delivery performance data."""
    partner_id = g.partner['id']
    rate = _get_payout_rate()
    all_rows = orders.get_orders_by_partner(partner_id, status='delivered')

    now = datetime.now(timezone.utc)
    today_iso = now.date().isoformat()
    # ISO week start (Monday)
    week_start = now.date().fromordinal(now.date().toordinal() - now.date().weekday()).isoformat()

    today_orders = []
    week_orders = []
    for r in all_rows:
        del_date = (r.get('delivered_at') or '')[:10]
        if del_date == today_iso:
            today_orders.append(r)
        if del_date >= week_start:
            week_orders.append(r)

    enriched_recent = _enrich_orders(all_rows[:20])

    payouts_ledger = []
    for o in enriched_recent:
        payouts_ledger.append({
            'orderId': o['orderId'],
            'deliveredAt': o['deliveredAt'],
            'customerName': o['customerName'],
            'shopName': o['shopName'],
            'payout': rate
        })

    return _response('ok', {
        'todayCount': len(today_orders),
        'todayEarnings': len(today_orders) * rate,
        'weekCount': len(week_orders),
        'weekEarnings': len(week_orders) * rate,
        'totalCount': len(all_rows),
        'totalEarnings': len(all_rows) * rate,
        'perOrderRate': rate,
        'recentPayouts': payouts_ledger
    })


@bp.route('/history', methods=['GET'])
@require_partner
def partner_history():
    """Returns completed delivery orders, filterable by time period."""
    range_filter = request.args.get('range', 'all').strip().lower()
    partner_id = g.partner['id']
    all_rows = orders.get_orders_by_partner(partner_id, status='delivered')

    now = datetime.now(timezone.utc)
    today_iso = now.date().isoformat()
    week_start = now.date().fromordinal(now.date().toordinal() - now.date().weekday()).isoformat()

    filtered = []
    for r in all_rows:
        del_date = (r.get('delivered_at') or '')[:10]
        if range_filter == 'today' and del_date != today_iso:
            continue
        if range_filter == 'week' and del_date < week_start:
            continue
        filtered.append(r)

    return _response('ok', _enrich_orders(filtered))


# ─── BLUEPRINT REGISTRATION ──────────────────────────────────────────────────

def register(app, *, response, require_api_key, google_client_id):
    """Hooks the partner routes into the Flask app. Called from main.py."""
    _deps['response'] = response
    _deps['require_api_key'] = require_api_key
    _deps['google_client_id'] = google_client_id

    app.register_blueprint(bp, url_prefix='/api/partner')
    # Also register all partner routes under /api/delivery as an alias
    app.register_blueprint(bp, url_prefix='/api/delivery', name='delivery')
