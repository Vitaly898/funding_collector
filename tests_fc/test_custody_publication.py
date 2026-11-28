"""Deterministic revocation at the KDF/publication boundary; synthetic keys only."""
import threading
from unittest.mock import patch
import pytest
from funding_collector.domain import Reject
from funding_collector.live_web_service import LiveService
from funding_collector.web_auth import Sessions
from tests_fc.test_supervised import config, PASSWORD, KEYS


@pytest.mark.parametrize('operation', ['prepare', 'setup'])
@pytest.mark.parametrize('revocation', ['logout', 'expiry', 'lock'])
def test_revocation_during_kdf_never_publishes_custody(tmp_path, operation, revocation):
    service = LiveService(tmp_path/'private')
    sessions = Sessions(service.stop, ttl=900)
    token, csrf = sessions.issue()
    service._authorization = lambda: sessions.validate(token) == csrf
    service._authorization_lock = sessions.lock
    if operation == 'setup':
        service.configure(config())
    entered = threading.Event()
    resume = threading.Event()
    revoked = threading.Event()
    outcomes = []

    def derive(*args):
        entered.set()
        assert resume.wait(5), 'KDF barrier timed out'
        return b'\x01'*32

    def save():
        try:
            if operation == 'prepare':
                service.prepare(0, 'lighter-core-mainnet', '123', 4, '01'*40, PASSWORD)
            else:
                service.setup(0, KEYS[0], PASSWORD)
        except Reject:
            outcomes.append('refused')
        else:
            outcomes.append('published')

    def revoke():
        if revocation == 'logout':
            sessions.revoke()
        elif revocation == 'expiry':
            sessions._expire(sessions.generation)
        else:
            service.stop()
        revoked.set()

    worker = threading.Thread(target=save)
    revoker = threading.Thread(target=revoke)
    try:
        with patch('funding_collector.keystore._derive', side_effect=derive):
            worker.start()
            assert entered.wait(5), 'did not reach KDF'
            revoker.start()
            assert revoked.wait(2), 'revocation blocked on KDF'
            resume.set()
            worker.join(5)
        assert not worker.is_alive()
        assert not (service.root/'vault-0'/'key.json').exists(), 'revoked KDF published custody'
        assert outcomes == ['refused']
        assert not service._operation.locked()
        assert not (service.root/'worker').exists()
        assert not service.status()['trading_enabled'] and not service.status()['running']
    finally:
        resume.set()
        if worker.ident: worker.join(5)
        if revoker.ident: revoker.join(5)
        sessions.close()
        service.close()


@pytest.mark.parametrize('operation', ['prepare', 'setup'])
@pytest.mark.parametrize('revocation', ['logout', 'expiry', 'lock'])
def test_http_wires_custody_publication_fence(tmp_path, operation, revocation):
    from funding_collector.live_web import make_server
    from funding_collector.web_auth import initialize_owner
    from tests_fc.test_live_web_http import login, request
    root = tmp_path/'private'
    initialize_owner(root, 'synthetic-owner-password')
    server = make_server(root, port=0)
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    entered, resume = threading.Event(), threading.Event()
    responses = []

    def derive(*args):
        entered.set()
        assert resume.wait(5), 'KDF barrier timed out'
        return b'\x01'*32

    saving = None
    try:
        cookie, csrf = login(server)
        if operation == 'setup':
            server.service.configure(config())
            payload = dict(leg=0, secret=KEYS[0], passphrase=PASSWORD)
        else:
            payload = dict(leg=0, deployment='lighter-core-mainnet', account='123',
                           api_key_index=4, secret='01'*40, passphrase=PASSWORD)
        def save():
            responses.append(request(server, '/api/live/'+operation, 'POST',
                                     payload, cookie, csrf, timeout=8))
        saving = threading.Thread(target=save)
        with patch('funding_collector.keystore._derive', side_effect=derive):
            saving.start()
            assert entered.wait(5), 'HTTP mutation never reached KDF'
            if revocation == 'expiry':
                server.sessions._expire(server.sessions.generation)
            else:
                endpoint = '/api/auth/logout' if revocation == 'logout' else '/api/live/lock'
                assert request(server, endpoint, 'POST', {}, cookie, csrf, timeout=2)[0] == 200
            resume.set()
            saving.join(5)
        assert not saving.is_alive()
        assert len(responses) == 1 and responses[0][0] == 400  # Reject maps to ValueError.
        assert responses[0][2] == {'error':'invalid_request'}
        assert not (root/'vault-0'/'key.json').exists()
        assert not (root/'worker').exists()
        assert not server.service._operation.locked()
        assert not server.service.status()['trading_enabled']
    finally:
        resume.set()
        if saving is not None and saving.ident:
            saving.join(5)
        server.shutdown()
        server.server_close()
        serving.join(3)
