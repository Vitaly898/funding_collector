"""Reusable connections survive restarts and resolve by identity, not leg number."""
import time
from decimal import Decimal

import pytest

from funding_collector.domain import Reject
from tests_fc.stepwise_sdk_probe import configuration
from tests_fc.test_natgas_execution import service
from tests_fc.test_supervised import PASSWORD


def test_catalog_mixed_legacy_new_and_reordered_execution(tmp_path):
    root = tmp_path / 'service'
    config, keys = configuration(tmp_path, 'lighter-core-mainnet', 'lighter-rh-mainnet')
    primary, hedge = config['legs']
    for leg in config['legs']:
        leg.update(symbol='NATGAS', max_quantity='10')
    config['intent'] = dict(id='catalog', side='buy', quantity='10', stepwise=dict(
        mode='DN_PRIVATE_INDEPENDENT_V1', total_target='10', per_order_step='10'))
    app = service(root)
    def prepare(slot, leg, key):
        i = leg['identity']
        app.prepare(slot, i['deployment'], i['account'], i['api_key_index'], key, PASSWORD)
    try:
        # Both legacy slots are occupied; select the old first key for leg two.
        prepare(0, hedge, keys[1])
        app.prepare(1, 'lighter-core-mainnet', '456', 4, '06'*40, PASSWORD)
        prepare(None, primary, keys[0])
        with pytest.raises(Reject):
            prepare(None, primary, keys[0])
        app.configure(config)
    finally:
        app.close()
    app = service(root)
    try:
        status = app.status()
        assert len(status['connection_catalog']) == 3
        assert status['connections'] == [primary['identity'], hedge['identity']]
        assert all(v['automatic_ready'] for v in status['vaults'])
        app.launch('catalog', True, authority_id='a'*64, epoch=app._epoch)
        app.prepare(None, 'lighter-rh-mainnet', '789', 4, '07'*40, PASSWORD)
        deadline = time.monotonic() + 30
        while app.status()['running'] and time.monotonic() < deadline:
            time.sleep(.05)
        status = app.status()
        assert len(status['connection_catalog']) == 4
        assert status['state']['status'] == 'COMPLETED_CONFIRMED'
        assert Decimal(status['state']['hedge_filled']) == 10
    finally:
        app.close()


def test_update_and_delete_remove_encrypted_credentials_without_touching_nonce_history(tmp_path):
    from funding_collector import connection_catalog
    from funding_collector.live import Identity
    from funding_collector.live_web_service import LiveService
    from funding_collector.managed_custody import ManagedCustody

    root = tmp_path / 'service'
    app = LiveService(root)
    venue = 'lighter-rh-mainnet'
    try:
        original = app.prepare(1, venue, '123', 5, '04'*40, PASSWORD)['connection_catalog'][0]
        history = root / 'nonce-history'
        history.mkdir(mode=0o700)
        ledger = history / 'untouched'
        ledger.write_bytes(b'nonce journal')

        updated = app.update_connection(original, venue, '123', 5, '05'*40, PASSWORD,
                                        authority_id='a'*64, epoch=app._epoch)['connection_catalog']
        assert len(updated) == 1 and updated[0]['signer'] != original['signer']
        assert connection_catalog.locate(root, Identity(**original)) is None
        assert not (root / 'vault-1' / 'key.json').exists()
        assert not (root / 'managed-custody' / 'slot-1.json').exists()
        path, slot = connection_catalog.locate(root, Identity(**updated[0]))

        new_password = 'new-encryption-password'
        app.update_connection(updated[0], venue, '123', 5, '05'*40, new_password,
                              authority_id='a'*64, epoch=app._epoch)
        assert ManagedCustody(path).password(slot) == new_password
        status = app.delete_connection(updated[0], True, authority_id='a'*64, epoch=app._epoch)
        assert status['connection_catalog'] == []
        assert not path.exists()
        assert ledger.read_bytes() == b'nonce journal'
    finally:
        app.close()


def test_connections_bound_to_a_saved_strategy_cannot_be_changed(tmp_path):
    from funding_collector.live_web_service import LiveService

    config, keys = configuration(tmp_path, 'lighter-core-mainnet', 'lighter-rh-mainnet')
    root = tmp_path / 'service'
    app = LiveService(root)
    connection = config['legs'][1]['identity']
    try:
        app.prepare(None, connection['deployment'], connection['account'], connection['api_key_index'],
                    keys[1], PASSWORD)
        app.configure(config)
        with pytest.raises(Reject, match='connection_in_use'):
            app.delete_connection(connection, True, authority_id='a'*64, epoch=app._epoch)
        with pytest.raises(Reject, match='connection_in_use'):
            app.update_connection(connection, connection['deployment'], connection['account'],
                                  connection['api_key_index'], '06'*40, PASSWORD,
                                  authority_id='a'*64, epoch=app._epoch)
        assert app.status()['connection_catalog'] == [connection]
    finally:
        app.close()


def test_interrupted_legacy_replacement_finishes_on_restart(tmp_path, monkeypatch):
    from funding_collector import connection_catalog
    from funding_collector.live_web_service import LiveService

    root = tmp_path / 'service'
    app = LiveService(root)
    venue = 'lighter-rh-mainnet'
    original = app.prepare(1, venue, '123', 5, '04'*40, PASSWORD)['connection_catalog'][0]
    move = connection_catalog._move

    def interrupted(source, target):
        move(source, target)
        if target.name == 'previous':
            raise OSError('interrupted after detaching old vault')

    try:
        monkeypatch.setattr(connection_catalog, '_move', interrupted)
        with pytest.raises(OSError):
            app.update_connection(original, venue, '123', 5, '05'*40, PASSWORD,
                                  authority_id='a'*64, epoch=app._epoch)
    finally:
        app.close()
    monkeypatch.setattr(connection_catalog, '_move', move)
    app = LiveService(root)
    try:
        catalog = app.status()['connection_catalog']
        assert len(catalog) == 1 and catalog[0]['signer'] != original['signer']
        assert not (root / 'managed-custody' / 'slot-1.json').exists()
        assert not (root / connection_catalog.PENDING).exists()
    finally:
        app.close()
