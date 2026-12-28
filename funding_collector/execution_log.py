"""Parent-only bounded JSON operational events, always best effort."""
import hashlib
import json
import logging
import time
from .execution_failure import validate_failure


def emit_failure(event, failure, *, deployment=None, task=None, step=None, method=None):
    try:
        diagnostic = validate_failure(failure)
        if type(event) is not str or event not in ('signer_submit_refused', 'signer_observation_refused', 'worker_terminal') or diagnostic is None:
            return
        from .live import DEPLOYMENTS
        venue = deployment if type(deployment) is str and deployment in DEPLOYMENTS else 'unavailable'
        reference = hashlib.sha256(task.encode()).hexdigest() if type(task) is str and len(task) <= 80 else None
        index = step if type(step) is int and 0 <= step < 10000 else None
        record = dict(timestamp=time.time(), event=event, stage=diagnostic['stage'],
                       reason_code=diagnostic['code'], method=(method if type(method) is str and method in ('submit','order_status','fills','positions') else 'order_status' if diagnostic['stage'] in ('order_status_request','order_status_validation',
                          'status_proof_validation','lighter_active_orders','lighter_inactive_orders')
                          else 'fills' if diagnostic['stage'] in ('fills_request','fills_validation',
                          'fill_proof_validation','lighter_trade_history') else 'submit' if diagnostic['stage'] in
                          ('preflight_authority','market_validation','client_mapping','stream_tracking','nonce_request',
                           'after_nonce_authority','reservation','amount_encoding','initial_snapshot','account_fees','adapter_submit')
                          else None), deployment=venue,
                      task_ref=reference, step=index)
        logging.getLogger('funding_collector.execution').warning(json.dumps(record, separators=(',', ':')))
    except Exception:
        # Metadata and broken handlers must never prevent durable ATTENTION.
        pass


def configure_execution_logging():
    """Only called by the parent serve entry point; leave root/SDK untouched."""
    logger = logging.getLogger('funding_collector.execution')
    if not any(getattr(h, '_execution_json', False) for h in logger.handlers):
        handler = logging.StreamHandler()
        handler._execution_json = True
        handler.setFormatter(logging.Formatter('%(message)s'))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def emit_unknown_lookup(state, leg, deployment):
    """Keep actual order/account identifiers in the scoped local worker journal."""
    try:
        order = state['orders'][leg]
        observation = order['last_lookup']
        record = dict(timestamp=observation['at'], event='order_lookup_miss',
                      task_ref=hashlib.sha256(state['intent']['id'].encode()).hexdigest(),
                      step=state.get('step'), leg=leg, deployment=deployment,
                      method='orderStatus', lookup_key=observation['key'], reason_code='unknownOid',
                      has_ack_order_id=order.get('order_id') is not None,
                      since_ack_ms=observation['since_ack_ms'], duration_ms=observation['duration_ms'])
        logging.getLogger('funding_collector.execution').warning(json.dumps(record,separators=(',',':')))
    except Exception:
        pass


def emit_read_backoff(state, venue, failure, attempts, *, retry_at=None):
    """Correlate a read outage and its recovery without logging payloads or IDs."""
    try:
        if validate_failure(failure) is None:
            return
        now = time.time()
        record = dict(timestamp=now, event='read_recovered' if retry_at is None else 'read_retry_scheduled',
                      deployment=venue.identity.deployment, stage=failure['stage'], reason_code=failure['code'],
                      task_ref=hashlib.sha256(state['intent']['id'].encode()).hexdigest(),
                      phase=state['phase'], step=state['children'][-1]['step'] if state['children'] else None,
                      attempts=attempts)
        if retry_at is not None:
            record['retry_in_seconds'] = max(0, round(retry_at - now))
        logging.getLogger('funding_collector.execution').info(json.dumps(record, separators=(',', ':')))
    except Exception:
        pass


def emit_entry_check(task, step, reason, spread_bps, minimum_bps, maker_spread=None):
    try:
        record = dict(timestamp=time.time(), event='entry_spread_check', stage='entry',
                      task_ref=hashlib.sha256(task.encode()).hexdigest(), step=step,
                      reason_code=reason, spread_bps=None if spread_bps is None else str(spread_bps),
                       minimum_bps=str(minimum_bps))
        if maker_spread is not None:
            record['maker_spread_bps'] = str(maker_spread)
        logging.getLogger('funding_collector.execution').info(json.dumps(record, separators=(',', ':')))
    except Exception:
        pass


LIFECYCLE = {
    'preflight_started': ('preflight', 'started', False),
    'preflight_succeeded': ('preflight', 'succeeded', False),
    'preflight_refused': ('preflight', 'operation_refused', True),
    'launch_accepted': ('launch', 'accepted', False),
    'start_refused': ('launch', 'operation_refused', True),
    'worker_started': ('worker_runtime', 'started', False),
    'worker_finished': ('worker_runtime', 'terminal', False),
    'worker_failed': ('worker_runtime', 'operation_refused', True),
    'execution_revoked': ('revocation', 'revoked', False),
}


def emit_lifecycle(event):
    try:
        if type(event) is not str or event not in LIFECYCLE:return
        stage, code, failed = LIFECYCLE[event]
        record = dict(timestamp=time.time(), event=event, stage=stage, reason_code=code,
                      method=None, deployment='unavailable', task_ref=None, step=None)
        logger = logging.getLogger('funding_collector.execution')
        logger.log(logging.WARNING if failed else logging.INFO, json.dumps(record, separators=(',', ':')))
    except Exception:pass


def lifecycle(started=None, succeeded=None, refused=None):
    """Observe transitions without changing return values or exception semantics."""
    from functools import wraps
    def decorate(function):
        @wraps(function)
        def observed(*args, **kwargs):
            emit_lifecycle(started)
            try:
                result = function(*args, **kwargs)
            except Exception:
                emit_lifecycle(refused)
                raise
            emit_lifecycle(succeeded)
            return result
        return observed
    return decorate
