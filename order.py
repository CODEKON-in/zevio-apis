from db import init_order_table, init_order_item_table, key_info as db_key_info
from uuid import uuid4
from secrets import token_hex
from datetime import datetime, timezone

order_table = init_order_table()
order_item_table = init_order_item_table()

VALID_STATUSES = ['pending', 'confirmed', 'preparing', 'out_for_delivery', 'delivered', 'cancelled']

# Each status stamps its own column, so every phone shows the same timeline
# instead of the time this particular device happened to see the change.
STATUS_TIMESTAMP = {
    'confirmed': 'confirmed_at',
    'preparing': 'preparing_at',
    'out_for_delivery': 'out_for_delivery_at',
    'delivered': 'delivered_at',
    'cancelled': 'cancelled_at',
}

def _new_uuid():
    return str(uuid4())

def _order_number():
    return 'ZV-' + token_hex(4).upper()

def _now():
    return datetime.now(timezone.utc).isoformat()

def _hydrate_order(row: dict) -> dict:
    """Derives effective lifecycle status from timeline timestamps when a
    database's `orders_status_check` constraint forces intermediate states
    ('preparing', 'out_for_delivery') to remain stored as 'confirmed'."""
    if not row:
        return row
    st = normalize_status(row.get('status'))
    if st in ('delivered', 'cancelled', 'completed', 'rejected'):
        return row
    if row.get('delivered_at'):
        return dict(row, status='delivered')
    if row.get('cancelled_at'):
        return dict(row, status='cancelled')
    if row.get('out_for_delivery_at') and st in ('pending', 'confirmed', 'preparing', 'processing', 'accepted', 'in_progress'):
        return dict(row, status='out_for_delivery')
    if row.get('preparing_at') and st == 'confirmed':
        return dict(row, status='preparing')
    return row


def _hydrate_list(rows, status: str = None) -> list:
    hydrated = [_hydrate_order(r) for r in (rows or [])]
    if status:
        target = normalize_status(status)
        hydrated = [r for r in hydrated if normalize_status(r.get('status')) == target]
    return hydrated


def _get_raw_order(order_id: str) -> dict:
    result = order_table.select('*').eq('id', order_id).execute()
    if result.data:
        return result.data[0]
    return None


def get_order(order_id: str) -> dict:
    return _hydrate_order(_get_raw_order(order_id))


def get_order_by_number(order_number: str) -> dict:
    result = order_table.select('*').eq('order_number', order_number).execute()
    if result.data:
        return _hydrate_order(result.data[0])
    return None


def get_orders_by_customer(customer_id: str, status: str = None) -> list:
    query = order_table.select('*').eq('customer_id', customer_id).order('created_at', desc=True)
    return _hydrate_list(query.execute().data, status)


def get_orders_by_shop(shop_id: str, status: str = None) -> list:
    try:
        query = order_table.select('*').eq('shop_id', shop_id).order('created_at', desc=True)
        return _hydrate_list(query.execute().data, status)
    except Exception:
        return []


def get_orders_by_partner(partner_id: str, status: str = None) -> list:
    query = (order_table.select('*')
             .eq('delivery_partner_id', partner_id)
             .order('created_at', desc=True))
    return _hydrate_list(query.execute().data, status)


def get_all_orders(status: str = None, date: str = None, limit: int = 1000) -> list:
    """Every order, newest first — the admin orders list and dashboard.

    `date` is 'YYYY-MM-DD' and selects that whole UTC day.
    """
    query = order_table.select('*').order('created_at', desc=True).limit(limit)
    if date:
        query = query.gte('created_at', date + 'T00:00:00+00:00') \
                     .lte('created_at', date + 'T23:59:59.999+00:00')
    return _hydrate_list(query.execute().data, status)

def place_order(customer_id: str, shop_id: str, subtotal: float,
                delivery_fee: float, discount_amount: float, total_amount: float,
                recipient_name: str, recipient_phone: str,
                delivery_address: str, delivery_city: str,
                delivery_postal_code: str, items: list,
                extra: dict = None) -> dict:
    """Creates the order and all its line items. Nothing is left half-saved:
    if the items fail, the order row is removed again."""
    order_id = _new_uuid()
    order_number = _order_number()

    row = {
        'id': order_id,
        'customer_id': customer_id,
        'shop_id': shop_id,
        'order_number': order_number,
        'status': 'pending',
        'subtotal': subtotal,
        'delivery_fee': delivery_fee,
        'discount_amount': discount_amount,
        'total_amount': total_amount,
        'recipient_name': recipient_name,
        'recipient_phone': recipient_phone,
        'delivery_address': delivery_address,
        'delivery_city': delivery_city,
        'delivery_postal_code': delivery_postal_code,
    }
    for key, value in (extra or {}).items():
        if value is not None:
            row[key] = value

    try:
        order_table.insert(row).execute()
    except Exception:
        return None

    try:
        # One insert for every line, so a bad item cannot leave a half order.
        order_item_table.insert([{
            'id': _new_uuid(),
            'order_id': order_id,
            'product_id': item.get('product_id'),
            'product_name': item['product_name'],
            'unit_price': float(item['unit_price']),
            'quantity': int(item['quantity']),
            'line_total': round(float(item['unit_price']) * int(item['quantity']), 2),
        } for item in items]).execute()
    except Exception:
        try:
            order_table.delete().eq('id', order_id).execute()
        except Exception:
            pass
        return None

    return {'order_id': order_id, 'order_number': order_number}

# When a database's `orders_status_check` constraint uses a narrower vocabulary
# (e.g. allows only 'pending', 'confirmed', 'delivered', 'cancelled'), fall back
# automatically on SQLSTATE 23514 and persist the exact lifecycle step in the
# matching timestamp column (`preparing_at`, `out_for_delivery_at`), which
# `_hydrate_order` turns back into the full lifecycle status on read.
STATUS_CONSTRAINT_FALLBACKS = {
    'preparing': ('confirmed', 'processing', 'accepted', 'in_progress'),
    'confirmed': ('preparing', 'accepted', 'processing'),
    'out_for_delivery': ('dispatched', 'in_transit', 'shipped', 'ready', 'on_the_way', 'confirmed'),
    'delivered': ('completed',),
    'cancelled': ('rejected',),
}

EQUIVALENT_STATUSES = {
    'preparing': ('preparing', 'confirmed', 'processing', 'accepted', 'in_progress'),
    'confirmed': ('confirmed', 'preparing', 'accepted', 'processing'),
    'out_for_delivery': ('out_for_delivery', 'dispatched', 'in_transit', 'shipped', 'ready', 'on_the_way'),
    'delivered': ('delivered', 'completed'),
    'cancelled': ('cancelled', 'rejected'),
}


def is_equivalent_status(actual, target) -> bool:
    a = normalize_status(actual)
    t = normalize_status(target)
    return a == t or a in EQUIVALENT_STATUSES.get(t, ())


def update_order_status(order_id: str, status: str, reject_reason: str = None) -> bool:
    candidate_statuses = [status]
    for alt in STATUS_CONSTRAINT_FALLBACKS.get(status, ()):
        if alt not in candidate_statuses:
            candidate_statuses.append(alt)

    for target_status in candidate_statuses:
        data = {'status': target_status}
        stamp = STATUS_TIMESTAMP.get(status)
        alt_stamp = STATUS_TIMESTAMP.get(target_status)
        if status == 'cancelled' and reject_reason:
            data['reject_reason'] = reject_reason
        # Cash is collected on delivery.
        if status == 'delivered':
            data['payment_status'] = 'PAID'

        payloads = []
        ts_payload = dict(data)
        now = _now()
        if stamp:
            ts_payload[stamp] = now
        if alt_stamp and alt_stamp != stamp:
            ts_payload[alt_stamp] = now
        if len(ts_payload) > len(data):
            payloads.append(ts_payload)
        payloads.append(dict(data))
        if len(data) > 1:
            payloads.append({'status': target_status})

        constraint_rejected = False
        for payload in payloads:
            try:
                res = order_table.update(payload).eq('id', order_id).execute()
                if res.data:
                    return True
            except Exception as e:
                msg = str(e)
                if '23514' in msg or 'orders_status_check' in msg:
                    constraint_rejected = True
                    break

        if not constraint_rejected:
            # Fallback: order_id provided as order_number instead of UUID
            try:
                res = order_table.update({'status': target_status}).eq('order_number', order_id).execute()
                if res.data:
                    return True
            except Exception:
                pass
    return False

class OrderUpdateFailed(Exception):
    """The database rejected an order update (as opposed to 'no row matched')."""


def normalize_status(status) -> str:
    """Stored status as the lifecycle sees it: trimmed, lower-case, and a missing
    status counts as a brand-new ('pending') order."""
    if not isinstance(status, str) or not status.strip():
        return 'pending'
    return status.strip().lower()


def transition_order_status(order_id: str, expected_status, new_status: str,
                            reject_reason: str = None):
    """Atomic compare-and-set: moves the order to `new_status` ONLY if its stored
    status is still `expected_status` (the value the caller just read).

    The check and the write are ONE database statement, so two simultaneous
    requests (a double tap, or the shop and a rider acting together) cannot both
    succeed. Returns the updated (hydrated) row, or None when the order changed
    meanwhile. Raises OrderUpdateFailed when the database itself fails.
    """
    raw = _get_raw_order(order_id)
    if not raw:
        return None
    raw_expected = raw.get('status')
    if (normalize_status(_hydrate_order(raw).get('status')) != normalize_status(expected_status)
            and raw_expected != expected_status):
        return None

    candidate_statuses = [new_status]
    for alt in STATUS_CONSTRAINT_FALLBACKS.get(new_status, ()):
        if alt not in candidate_statuses:
            candidate_statuses.append(alt)

    last_error = None
    succeeded_without_error = False
    for target_status in candidate_statuses:
        data = {'status': target_status}
        stamp = STATUS_TIMESTAMP.get(new_status)
        alt_stamp = STATUS_TIMESTAMP.get(target_status)
        if new_status == 'cancelled' and reject_reason:
            data['reject_reason'] = reject_reason
        if new_status == 'delivered':
            data['payment_status'] = 'PAID'

        attempts = []
        ts_payload = dict(data)
        now = _now()
        if stamp:
            ts_payload[stamp] = now
        if alt_stamp and alt_stamp != stamp:
            ts_payload[alt_stamp] = now
        if len(ts_payload) > len(data):
            attempts.append(ts_payload)
        # Only fall back to bare status without timestamp if target_status itself
        # distinguishes the transition (never overwrite confirmed -> confirmed without out_for_delivery_at).
        if target_status != raw_expected or target_status == new_status:
            attempts.append(dict(data))
            if len(data) > 1:
                attempts.append({'status': target_status})

        constraint_rejected = False
        for payload in attempts:
            try:
                query = order_table.update(payload).eq('id', order_id)
                if raw_expected is None:
                    query = query.is_('status', 'null')
                else:
                    query = query.eq('status', raw_expected)
                result = query.execute()
                if result.data:
                    return _hydrate_order(result.data[0])
                succeeded_without_error = True
                # Verify whether the row actually updated in the database:
                row = get_order(order_id)
                if row and is_equivalent_status(row.get('status'), new_status):
                    return row
                break
            except Exception as e:  # noqa: BLE001 - retried without optional columns, then reported
                last_error = e
                msg = str(e)
                if '23514' in msg or 'orders_status_check' in msg:
                    constraint_rejected = True
                    break

        if succeeded_without_error:
            break
        if not constraint_rejected:
            break

    if not succeeded_without_error and last_error is not None:
        raise OrderUpdateFailed(str(last_error))

    # No exception occurred, yet result.data was empty. Check current row:
    latest_raw = _get_raw_order(order_id)
    if latest_raw and latest_raw.get('status') == raw_expected:
        raise OrderUpdateFailed(
            f"database updated 0 rows (status stayed {latest_raw.get('status')}; "
            f"check Supabase RLS/permissions; key={db_key_info()})"
        )
    return None


def claim_order(order_id: str, partner_id: str):
    """Atomically gives an UNASSIGNED order to `partner_id`. Returns the updated
    row, or None if somebody else got it first. Raises OrderUpdateFailed on a
    database error."""
    try:
        result = (order_table.update({'delivery_partner_id': partner_id})
                  .eq('id', order_id).is_('delivery_partner_id', 'null').execute())
        if result.data:
            return _hydrate_order(result.data[0])
        row = get_order(order_id)
        if row and str(row.get('delivery_partner_id')) == str(partner_id):
            return row
        return None
    except Exception as e:  # noqa: BLE001
        raise OrderUpdateFailed(str(e))


def cancel_order(order_id: str, reject_reason: str = None) -> bool:
    return update_order_status(order_id, 'cancelled', reject_reason)

def assign_partner(order_id: str, partner_id: str) -> bool:
    """Admin assigns or (partner_id = None) unassigns a delivery partner."""
    try:
        order_table.update({'delivery_partner_id': partner_id}).eq('id', order_id).execute()
        return True
    except Exception:
        return False

def get_unassigned_orders(limit: int = 50) -> list:
    """Active orders waiting for delivery partner assignment."""
    active_statuses = ['pending', 'confirmed', 'preparing', 'out_for_delivery']
    try:
        query = (order_table.select('*')
                 .is_('delivery_partner_id', 'null')
                 .in_('status', active_statuses)
                 .order('created_at', desc=True)
                 .limit(limit))
        res = query.execute().data
        if res is not None:
            return _hydrate_list(res)
    except Exception:
        pass
    # Resilient fallback if PostgREST .is_ syntax differs across Supabase versions
    try:
        query = (order_table.select('*')
                 .in_('status', active_statuses)
                 .order('created_at', desc=True)
                 .limit(limit))
        rows = query.execute().data or []
        return _hydrate_list([r for r in rows if not r.get('delivery_partner_id')])
    except Exception:
        return []

def report_order_issue(order_id: str, reason: str, note: str = None) -> bool:
    """Stores delivery partner issue report on the order."""
    try:
        val = f"{reason} - {note}" if note else reason
        order_table.update({'reject_reason': val}).eq('id', order_id).execute()
        return True
    except Exception:
        return False

def mark_order_paid(order_id: str) -> bool:
    try:
        order_table.update({'payment_status': 'PAID'}).eq('id', order_id).execute()
        return True
    except Exception:
        return False

def delete_order(order_id: str) -> bool:
    try:
        order_item_table.delete().eq('order_id', order_id).execute()
        order_table.delete().eq('id', order_id).execute()
        return True
    except Exception:
        return False

def get_order_items(order_id: str) -> list:
    result = order_item_table.select('*').eq('order_id', order_id).execute()
    return result.data

def get_items_for_orders(order_ids: list) -> list:
    """Line items for many orders in one call, so a long list does not need
    one request per order."""
    if not order_ids:
        return []
    result = order_item_table.select('*').in_('order_id', order_ids).execute()
    return result.data

def add_order_item(order_id: str, product_id: str, product_name: str,
                   unit_price: float, quantity: int) -> bool:
    try:
        order_item_table.insert({
            'id': _new_uuid(),
            'order_id': order_id,
            'product_id': product_id,
            'product_name': product_name,
            'unit_price': unit_price,
            'quantity': quantity,
            'line_total': round(unit_price * quantity, 2),
        }).execute()
        return True
    except Exception:
        return False

def delete_order_item(item_id: str) -> bool:
    try:
        order_item_table.delete().eq('id', item_id).execute()
        return True
    except Exception:
        return False
