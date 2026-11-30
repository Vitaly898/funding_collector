"""Deterministic configure/revocation races; synthetic approvals, loopback only."""
import copy
from dataclasses import asdict
import threading
import time

import pytest

from funding_collector.domain import Reject
from funding_collector.entry_cost_policy import SIDECAR, materialize, persist_approval
from funding_collector.live_web_service import LiveService
from funding_collector.web_auth import Sessions
from tests_fc.test_server_entry_policy import auto_config


def approved_config(service):
    """Install a real approval from explicitly synthetic fee observations, no SDK."""
    from funding_collector.keystore import _binding
    config = auto_config()
    config['legs'][0]['identity'] = asdict(_binding('lighter-rh-mainnet', '124', 4, '04'*40))
    service.configure(config)
    sources = [dict(source='lighter.accountLimits', identity=asdict(spec.identity),
                    symbol=spec.symbol, asset_id=spec.asset_id, product='linear_perpetual',
                    unit='bps', maker_fee_bps='0.25', taker_fee_bps='3',
                    tier='synthetic', observed_at=time.time()) for spec in service._config.specs]
    service._config = materialize(service._config, config, sources)
    persist_approval(service.root, service._config.auto_cost)
    service._checked = True
    return config


def publication(service):
    sidecar = service.root/SIDECAR
    return dict(config=(service.root/'config.json').read_bytes(),
                sidecar=sidecar.read_bytes() if sidecar.exists() else None,
                memory=service._config)


@pytest.mark.parametrize('revocation', ['logout', 'lock'])
def test_configure_revoked_after_validation_never_publishes(tmp_path, monkeypatch, revocation):
    from funding_collector import supervised
    service = LiveService(tmp_path/'private')
    sessions = Sessions(service.stop)
    token, csrf = sessions.issue()
    service._authorization_lock = sessions.lock
    service._authorization = lambda: sessions.validate(token) == csrf
    config = approved_config(service)
    before = publication(service)
    changed = copy.deepcopy(config)
    changed['intent']['id'] = 'must-not-publish'
    entered, resume, revoked = threading.Event(), threading.Event(), threading.Event()
    outcomes, errors = [], []
    original = supervised.load_config

    def delayed(path, root):
        parsed = original(path, root)
        entered.set()
        assert resume.wait(5), 'validation barrier timed out'
        return parsed

    def configure():
        try:
            service.configure(changed)
        except Reject:
            outcomes.append('refused')
        except BaseException as error:
            errors.append(error)
        else:
            outcomes.append('published')

    def revoke():
        if revocation == 'logout':
            sessions.revoke_if(token)
        else:
            service.stop()
        revoked.set()

    worker = threading.Thread(target=configure, daemon=True)
    revoker = threading.Thread(target=revoke, daemon=True)
    try:
        monkeypatch.setattr(supervised, 'load_config', delayed)
        worker.start()
        assert entered.wait(5), 'configure never reached validation boundary'
        revoker.start()
        assert revoked.wait(2), 'revocation blocked on validation'
        resume.set()
        worker.join(5)
        assert not worker.is_alive() and not errors, errors
        assert publication(service) == before, 'revoked configure changed published state'
        assert outcomes == ['refused']
        assert not (service.root/'config.pending').exists()
        assert not (service.root/'worker').exists()
        assert not service._operation.locked()
        assert not service.status()['checked']
    finally:
        resume.set()
        if worker.ident:
            worker.join(5)
        if revoker.ident:
            revoker.join(5)
        sessions.close()
        service.close()


@pytest.mark.parametrize('boundary', ['http', 'service'])
@pytest.mark.parametrize('revocation', ['logout', 'lock'])
def test_http_configure_keeps_original_epoch_through_validation(tmp_path, monkeypatch, boundary, revocation):
    from funding_collector import entry_cost_policy, supervised
    from funding_collector.live_web import make_server
    from funding_collector.web_auth import initialize_owner
    from tests_fc.test_live_web_http import login, request
    root = tmp_path/'private'
    initialize_owner(root, 'synthetic-owner-password')
    server = make_server(root, port=0)
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    entered, resume = threading.Event(), threading.Event()
    responses, errors = [], []
    saving = None
    try:
        cookie, csrf = login(server)
        config = approved_config(server.service)
        before = publication(server.service)
        changed = copy.deepcopy(config)
        changed['intent']['id'] = 'revoked-http-config'
        module = entry_cost_policy if boundary == 'http' else supervised
        name = 'quantity_plan' if boundary == 'http' else 'load_config'
        original = getattr(module, name)

        def delayed(*args, **kwargs):
            result = original(*args, **kwargs)
            entered.set()
            assert resume.wait(5), 'HTTP validation barrier timed out'
            return result

        def configure():
            try:
                responses.append(request(server, '/api/live/configure', 'POST',
                                         {'config': changed}, cookie, csrf, timeout=8))
            except BaseException as error:
                errors.append(error)

        monkeypatch.setattr(module, name, delayed)
        saving = threading.Thread(target=configure, daemon=True)
        saving.start()
        assert entered.wait(5), 'HTTP configure did not reach validation'
        endpoint = '/api/auth/logout' if revocation == 'logout' else '/api/live/lock'
        assert request(server, endpoint, 'POST', {}, cookie, csrf, timeout=2)[0] == 200
        resume.set()
        saving.join(5)
        assert not saving.is_alive() and not errors, errors
        assert publication(server.service) == before, 'revoked HTTP configure changed published state'
        assert len(responses) == 1 and 400 <= responses[0][0] < 500
        assert not (root/'config.pending').exists()
        assert not (root/'worker').exists()
        assert not server.service._operation.locked()
        assert not server.service.status()['checked']
    finally:
        resume.set()
        if saving is not None and saving.ident:
            saving.join(5)
        server.shutdown()
        server.server_close()
        serving.join(3)
