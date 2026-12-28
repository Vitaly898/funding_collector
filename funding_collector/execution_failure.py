"""Bounded diagnostic metadata, never execution authority or outcome proof.

Only known Reject literals, network error types, and typed SDK HTTP statuses
are classified. Exception text is never logged. A stage is an observation point, not proof that
reservation rolled back, nor permission to retry.
"""
from contextlib import contextmanager
import sys
from .domain import Reject

STAGES = frozenset(('preflight_authority','market_validation','client_mapping',
    'stream_tracking','nonce_request','after_nonce_authority','reservation',
    'amount_encoding','initial_snapshot','account_fees','adapter_submit','rpc_transport',
    'order_observation','order_status_request','order_status_validation','fills_request',
    'fills_validation','status_proof_validation','fill_proof_validation','worker_runtime',
    'lighter_active_orders','lighter_inactive_orders','lighter_trade_history','positions_request','registration','hedge_book_request'))
CODES = frozenset(('unclassified','pricegate_refused','metadata_changed','budget_refused',
    'pairedproof_refused','duplicate_reserved','nonce_refused','unresolved_reservation',
    'book_stale','authority_expired','api_refused','rpc_unavailable','maker_quote_moved',
    'observation_proof_refused','observation_identity_refused','observation_history_refused','entropy_agent_name_mismatch',
    'read_timeout','read_connection','read_rate_limited','read_server_error','ack_lookup_pending',
    'read_not_found','read_invalid_response'))
LITERALS = {
    'foreign EVEDEX order':'observation_identity_refused',
    'unknown EVEDEX order state':'read_invalid_response',
    'exit spread no longer available':'maker_quote_moved',
    'maker quote no longer meets fresh hedge bound':'maker_quote_moved',
    'post-only limit crosses book':'maker_quote_moved',
    'stale book or clock moved backwards':'book_stale',
    'EXECUTION_DISABLED: explicit local runtime arm required':'authority_expired',
    'runtime authorization expired':'authority_expired',
    'Core response not successful; no inference of empty data':'api_refused',
    'fresh after-cost entry edge outside grant':'pricegate_refused',
    'market metadata changed; review scope again':'metadata_changed',
    'countervenue metadata identity changed':'metadata_changed',
    'durable aggregate quantity/notional/order budget exceeded':'budget_refused',
    'full step exceeds per-order quantity/notional grant':'budget_refused',
    'full step exceeds remaining aggregate grant':'budget_refused',
    'child has no authenticated full-fill proof':'pairedproof_refused',
    'child lacks exact authenticated full-fill proof':'pairedproof_refused',
    'nonsequential or ambiguous paired reservations':'pairedproof_refused',
    'unresolved or mismatched paired reservation':'pairedproof_refused',
    'counter grant journal unavailable; no maker':'pairedproof_refused',
    'counter immutable grant mismatch':'pairedproof_refused',
    'counter journal scope mismatch':'pairedproof_refused',
    'client id already reserved; reconcile, never blind resubmit':'duplicate_reserved',
    'nonce reused/regressed; reconcile before signing':'nonce_refused',
    'invalid explicit nonce':'nonce_refused',
    'status outside reserved child scope':'observation_proof_refused',
    'changed authoritative order identity/history':'observation_proof_refused',
    'fills require one authenticated reserved order status':'observation_proof_refused',
    'invalidated fill history':'observation_proof_refused',
    'duplicate/missing trade ID':'observation_proof_refused',
    'trade history lost/changed':'observation_proof_refused',
    'trade time changed':'observation_proof_refused',
    'trade reused across children':'observation_proof_refused',
    'trade overfill':'observation_proof_refused',
    'status/trade conservation mismatch':'observation_proof_refused',
    'order status lacks authoritative order id':'observation_identity_refused',
    'ambiguous Core client order index':'observation_identity_refused',
    'Core order account/market mismatch':'observation_identity_refused',
    'Core fill market/account/order mismatch':'observation_identity_refused',
    'invalid fee/fill identity':'observation_identity_refused',
    'Core fee data missing':'observation_history_refused',
    'duplicate Core trade ids':'observation_history_refused',
    'fill history lost/changed; reconcile manually':'observation_history_refused',
    'fill execution time changed; reconcile manually':'observation_history_refused',
    'confirmed order overfill; no automatic flatten':'observation_history_refused',
    'unsupported fee':'observation_history_refused',
    'repeating history cursor; reconciliation incomplete':'observation_history_refused',
    'history page bound exceeded; no complete fill claim':'observation_history_refused',
    'unresolved signer outcome blocks new IDs; reconcile first':'unresolved_reservation',
}


def validate_failure(value):
    if (type(value) is dict and set(value)=={'stage','code'}
            and type(value['stage']) is str and value['stage'] in STAGES
            and type(value['code']) is str and value['code'] in CODES):
        return dict(stage=value['stage'],code=value['code'])
    return None


def validate_submit_ack(value):
    """Submit is acknowledgement only; fills require authenticated reconciliation.

    All production adapters return no fill quantity here. Order IDs are unsigned
    64-bit SDK IDs (also accepted as ASCII decimal JSON strings); Lighter uses
    a nonzero 48-bit client index instead. No foreign text crosses this boundary.
    """
    invalid = (type(value) is not dict)
    if not invalid:
        invalid = (not set(value) <= {'status','filled_base','order_id','client_order_index'}
                   or type(value.get('status')) is not str
                   or value['status'] not in ('ACK_ONLY','UNKNOWN','REJECTED')
                   or value.get('filled_base') is not None)
    if not invalid and 'order_id' in value:
        oid = value['order_id']
        invalid = not ((type(oid) is int and 0 <= oid < 2**64)
                       or (type(oid) is str and 1 <= len(oid) <= 20
                           and all('0' <= c <= '9' for c in oid) and int(oid) < 2**64))
    if not invalid and 'client_order_index' in value:
        index = value['client_order_index']
        invalid = not (type(index) is int and 1 <= index < 2**48)
    if invalid:
        raise ExecutionRefusal('rpc_transport','rpc_unavailable')
    return dict(value)


class ExecutionRefusal(Reject):
    def __init__(self, stage, code='unclassified'):
        diagnostic=validate_failure(dict(stage=stage,code=code))
        if diagnostic is None:raise ValueError('invalid diagnostic tokens')
        self.diagnostic=diagnostic
        super().__init__('execution_refused')


def exception_failure(error):
    try:
        return validate_failure(error.diagnostic) if type(error) is ExecutionRefusal else None
    except Exception:
        # Diagnostic metadata must not obscure the stage or block terminal save.
        return None


READ_STAGES = {'order_status': ('order_status_request','lighter_active_orders','lighter_inactive_orders'),
               'fills': ('fills_request','lighter_trade_history'), 'positions': ('positions_request',)}
TRANSIENT_READ_CODES = ('read_timeout','read_connection','read_rate_limited','read_server_error')


def retryable_order_read(method, failure):
    """Only acknowledged RPC refusals before validation, never a lost RPC or a write."""
    if not failure:
        return False
    stage = failure['stage']
    return (stage in READ_STAGES.get(method, ())
            and (failure['code'] in TRANSIENT_READ_CODES or
                 (method in ('order_status','fills') and failure['code']=='ack_lookup_pending') or
                 (stage.startswith('lighter_') and failure['code'] == 'unclassified')))


class VenueReadError(Reject):
    """Sanitized exchange GET failure. Never grants authority to repeat a write."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _read_error_code(error):
    # Only inspect status on known SDK exceptions; never log messages or payloads.
    requests = sys.modules.get('requests.exceptions')
    aiohttp = sys.modules.get('aiohttp.client_exceptions')
    hl = sys.modules.get('hyperliquid.utils.error')
    lighter = sys.modules.get('lighter.exceptions')
    if isinstance(error, VenueReadError):
        return error.code
    if isinstance(error, TimeoutError) or (requests and isinstance(error, requests.Timeout)):
        return 'read_timeout'
    if (isinstance(error, ConnectionError) or (requests and isinstance(error, requests.ConnectionError))
            or (aiohttp and isinstance(error, aiohttp.ClientConnectionError))):
        return 'read_connection'
    if hl and isinstance(error, (hl.ClientError, hl.ServerError)):
        status = error.status_code
    elif lighter and isinstance(error, lighter.ApiException):
        status = error.status
    else:
        return 'unclassified'
    if status == 429:
        return 'read_rate_limited'
    return 'read_server_error' if type(status) is int and 500 <= status < 600 else 'api_refused'


@contextmanager
def refusal_stage(stage):
    try:
        yield
    except Exception as error:
        diagnostic=exception_failure(error)
        if diagnostic is not None:
            raise ExecutionRefusal(**diagnostic) from None
        code='unclassified'
        if type(error) is Reject and len(error.args)==1 and type(error.args[0]) is str:
            code=LITERALS.get(error.args[0],code)
        elif any(stage in stages for stages in READ_STAGES.values()):
            code = _read_error_code(error)
        raise ExecutionRefusal(stage,code) from None
