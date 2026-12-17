"""Persistence tests for the credential vault (Azure Blob workspace backend).

Hosted deployments keep the vault database in the workspace backend's blob
container so stored credentials survive redeploys; local deployments keep
the local file (covered by test_credential_vault.py and
test_credential_vault_factory.py).
"""
from __future__ import annotations

from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet

pytestmark = [pytest.mark.backend, pytest.mark.vault]

_KEY = Fernet.generate_key().decode()


class _FakeBlobClient:
    """In-memory stand-in for the vault blob."""

    def __init__(self):
        self.content = None
        self.fail_reads = False
        self.fail_writes = False

    def download_blob(self):
        from azure.core.exceptions import AzureError, ResourceNotFoundError

        if self.fail_reads:
            raise AzureError('storage unreachable')
        if self.content is None:
            raise ResourceNotFoundError('no vault blob')
        content = self.content

        class _Download:
            def readall(self):
                return content

        return _Download()

    def upload_blob(self, data, overwrite=False):
        from azure.core.exceptions import AzureError

        if self.fail_writes:
            raise AzureError('storage unreachable')
        self.content = data


class _Deployment:
    """One blob store plus a swappable replica home (the local disk)."""

    def __init__(self, tmp_path):
        self.blob = _FakeBlobClient()
        self.home = tmp_path / 'replica-1'
        self._tmp_path = tmp_path
        self._replicas = 1

    def redeploy(self):
        """A redeploy replaces the replica: fresh local disk, same blob store."""
        import data_formulator.auth.vault as vault_mod

        vault_mod._vault = None
        vault_mod._initialized = False
        self._replicas += 1
        self.home = self._tmp_path / f'replica-{self._replicas}'


@pytest.fixture
def blob_vault(monkeypatch, tmp_path):
    """Route the vault factory to a fake blob container on a fake replica."""
    import data_formulator.auth.vault as vault_mod

    deployment = _Deployment(tmp_path)
    container = Mock()
    container.get_blob_client.return_value = deployment.blob
    monkeypatch.setenv('CREDENTIAL_VAULT_KEY', _KEY)
    monkeypatch.delenv('CREDENTIAL_VAULT', raising=False)
    monkeypatch.delenv('DISABLE_DATABASE', raising=False)
    monkeypatch.setenv('WORKSPACE_BACKEND', 'azure_blob')
    monkeypatch.setattr(vault_mod, 'get_data_formulator_home', lambda: deployment.home)
    monkeypatch.setattr('data_formulator.workspace_factory._build_azure_container_client',
                        lambda cfg: container)
    vault_mod._vault = None
    vault_mod._initialized = False
    yield deployment
    vault_mod._vault = None
    vault_mod._initialized = False


def _get_vault():
    from data_formulator.auth.vault import get_credential_vault

    return get_credential_vault()


def test_blob_vault_round_trip_survives_redeploy(blob_vault):
    vault = _get_vault()
    vault.store('user:alice', 'superset', {'password': 'alice_pw'})
    vault.store('browser:uuid-123', 'openai', {'api_key': 'sk-test'})
    assert blob_vault.blob.content is not None

    blob_vault.redeploy()
    vault = _get_vault()
    assert vault.retrieve('user:alice', 'superset') == {'password': 'alice_pw'}
    assert vault.retrieve('browser:uuid-123', 'openai') == {'api_key': 'sk-test'}
    assert vault.list_sources('user:alice') == ['superset']
    assert vault.retrieve('user:bob', 'superset') is None


def test_blob_vault_delete_survives_redeploy(blob_vault):
    vault = _get_vault()
    vault.store('user:alice', 'superset', {'password': 'pw'})
    vault.delete('user:alice', 'superset')

    blob_vault.redeploy()
    vault = _get_vault()
    assert vault.retrieve('user:alice', 'superset') is None
    assert vault.list_sources('user:alice') == []


def test_local_mode_never_touches_the_store(monkeypatch, tmp_path):
    """Without the Azure Blob backend the vault is the plain local file."""
    import data_formulator.auth.vault as vault_mod

    def _forbidden(cfg):
        raise AssertionError('the container client must not be built in local mode')

    monkeypatch.setenv('CREDENTIAL_VAULT_KEY', _KEY)
    monkeypatch.delenv('WORKSPACE_BACKEND', raising=False)
    monkeypatch.setattr(vault_mod, 'get_data_formulator_home', lambda: tmp_path)
    monkeypatch.setattr('data_formulator.workspace_factory._build_azure_container_client', _forbidden)
    vault_mod._vault = None
    vault_mod._initialized = False

    vault = _get_vault()
    vault.store('user:alice', 'superset', {'password': 'pw'})
    assert vault.retrieve('user:alice', 'superset') == {'password': 'pw'}
    assert (tmp_path / 'credentials.db').exists()


def test_adoption_of_an_existing_local_database(blob_vault, tmp_path):
    """Credentials stored on local disk before the store existed are adopted."""
    from data_formulator.auth.vault.local_vault import LocalCredentialVault

    home = blob_vault.home
    home.mkdir(parents=True)
    legacy = LocalCredentialVault(home / 'credentials.db', _KEY)
    legacy.store('user:alice', 'superset', {'password': 'legacy_pw'})
    assert blob_vault.blob.content is None

    vault = _get_vault()
    assert vault.retrieve('user:alice', 'superset') == {'password': 'legacy_pw'}
    # The local database was seeded into the store, so it survives the disk.
    assert blob_vault.blob.content == (home / 'credentials.db').read_bytes()

    blob_vault.redeploy()
    assert _get_vault().retrieve('user:alice', 'superset') == {'password': 'legacy_pw'}


def test_local_file_wins_over_a_stale_stored_copy(tmp_path):
    """A process restart on the same replica keeps the newer local database."""
    from data_formulator.auth.vault.local_vault import BlobVaultFileStore, LocalCredentialVault

    blob = _FakeBlobClient()
    container = Mock()
    container.get_blob_client.return_value = blob

    stale = LocalCredentialVault(tmp_path / 'stale.db', _KEY)
    stale.store('user:alice', 'superset', {'password': 'stale'})
    blob.content = (tmp_path / 'stale.db').read_bytes()

    local = LocalCredentialVault(tmp_path / 'local.db', _KEY)
    local.store('user:alice', 'superset', {'password': 'current'})

    vault = LocalCredentialVault(tmp_path / 'local.db', _KEY, sync_store=BlobVaultFileStore(container))
    assert vault.retrieve('user:alice', 'superset') == {'password': 'current'}
    # The stored copy is healed to the local database.
    assert blob.content == (tmp_path / 'local.db').read_bytes()


def test_upload_failure_surfaces_and_the_next_mutation_heals(blob_vault):
    """A failed upload is raised, never silently swallowed.

    The credential is committed locally (and usable on this replica), the
    caller is told it will not survive a restart, and the next successful
    mutation uploads the whole database, healing the stored copy.
    """
    vault = _get_vault()
    blob_vault.blob.fail_writes = True
    with pytest.raises(OSError, match='will not survive a restart'):
        vault.store('user:alice', 'superset', {'password': 'pw'})
    assert vault.retrieve('user:alice', 'superset') == {'password': 'pw'}

    blob_vault.blob.fail_writes = False
    vault.store('user:alice', 'metabase', {'password': 'pw2'})
    blob_vault.redeploy()
    vault = _get_vault()
    assert vault.retrieve('user:alice', 'superset') == {'password': 'pw'}
    assert vault.retrieve('user:alice', 'metabase') == {'password': 'pw2'}


def test_unreachable_store_at_startup_fails_visibly(blob_vault):
    """No silent start from an empty vault when the store cannot be read."""
    blob_vault.blob.fail_reads = True
    with pytest.raises(OSError, match='persistent credential vault store is unavailable'):
        _get_vault()

    # The failure does not latch: once the store is back, the vault works.
    blob_vault.blob.fail_reads = False
    vault = _get_vault()
    vault.store('user:alice', 'superset', {'password': 'pw'})
    assert vault.retrieve('user:alice', 'superset') == {'password': 'pw'}
