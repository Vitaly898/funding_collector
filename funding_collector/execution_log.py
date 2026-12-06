"""Parent-only bounded JSON operational events, always best effort."""
import hashlib
import json
import logging
import time
from .execution_failure import validate_failure


def emit_failure(event, failure, *, deployment=None, task=None, step=None):
    try:
        diagnostic = validate_failure(failure)
        if type(event) is not str or event not in ('signer_submit_refused', 'worker_terminal') or diagnostic is None:
            return
        from .live import DEPLOYMENTS
        venue = deployment if type(deployment) is str and deployment in DEPLOYMENTS else 'unavailable'
        reference = hashlib.sha256(task.encode()).hexdigest() if type(task) is str and len(task) <= 80 else None
        index = step if type(step) is int and 0 <= step < 10000 else None
        record = dict(timestamp=time.time(), event=event, stage=diagnostic['stage'],
                      reason_code=diagnostic['code'], method='submit', deployment=venue,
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
