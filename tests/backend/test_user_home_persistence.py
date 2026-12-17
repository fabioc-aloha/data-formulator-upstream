"""Persistence tests for the per-user home (Azure Blob workspace backend).

Hosted deployments keep each user's home files (model endpoints, workflow
library, themes, connector state) in the workspace backend's blob container
so they survive redeploys; local deployments keep the local directory
(covered by the stores' own test suites).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.backend]

_IDENTITY = 'user:alice@example.com'

_REPORT = """
version: 1
name: Daily report
overview: A scheduled report
deliverables: [A report]
steps:
  - id: report
    description: Write a report
    instructions: Report the result
"""


class _FakeBlobClient:
    """In-memory stand-in for one blob, with etag preconditions."""

    def __init__(self, container: "_FakeContainer", name: str):
        self._container = container
        self._name = name

    def download_blob(self):
        from azure.core.exceptions import AzureError, ResourceNotFoundError

        if self._container.fail_reads:
            raise AzureError('storage unreachable')
        entry = self._container.blobs.get(self._name)
        if entry is None:
            raise ResourceNotFoundError('no such blob')
        content, etag = entry
        properties = SimpleNamespace(etag=etag)
        return SimpleNamespace(readall=lambda: content, properties=properties)

    def upload_blob(self, data, overwrite=False, etag=None, match_condition=None):
        from azure.core import MatchConditions
        from azure.core.exceptions import AzureError, ResourceModifiedError

        if self._container.fail_writes:
            raise AzureError('storage unreachable')
        current = self._container.blobs.get(self._name)
        if match_condition == MatchConditions.IfMissing and current is not None:
            raise ResourceModifiedError('the blob already exists')
        if match_condition == MatchConditions.IfNotModified and (current is None or etag != current[1]):
            raise ResourceModifiedError('etag mismatch')
        return {'etag': self._container.put(self._name, data)}

    def delete_blob(self, etag=None, match_condition=None):
        from azure.core import MatchConditions
        from azure.core.exceptions import AzureError, ResourceModifiedError, ResourceNotFoundError

        if self._container.fail_writes:
            raise AzureError('storage unreachable')
        current = self._container.blobs.get(self._name)
        if current is None:
            raise ResourceNotFoundError('no such blob')
        if match_condition == MatchConditions.IfNotModified and etag != current[1]:
            raise ResourceModifiedError('etag mismatch')
        del self._container.blobs[self._name]


class _FakeContainer:
    """In-memory stand-in for the workspace blob container."""

    def __init__(self):
        self.blobs: dict[str, tuple[bytes, str]] = {}
        self.fail_reads = False
        self.fail_writes = False
        self._etag_counter = 0

    def put(self, name: str, data: bytes) -> str:
        self._etag_counter += 1
        etag = f'etag-{self._etag_counter}'
        self.blobs[name] = (data, etag)
        return etag

    def get_blob_client(self, name: str) -> _FakeBlobClient:
        return _FakeBlobClient(self, name)

    def list_blobs(self, name_starts_with: str = ''):
        from azure.core.exceptions import AzureError

        if self.fail_reads:
            raise AzureError('storage unreachable')
        return [SimpleNamespace(name=name, etag=etag)
                for name, (_data, etag) in sorted(self.blobs.items())
                if name.startswith(name_starts_with)]


class _Deployment:
    """One blob container plus a swappable replica data home."""

    def __init__(self, tmp_path, monkeypatch):
        self.container = _FakeContainer()
        self._tmp_path = tmp_path
        self._monkeypatch = monkeypatch
        self._replicas = 0
        self.home = None
        self.redeploy()

    def redeploy(self):
        """A redeploy replaces the replica: fresh local disk, same store."""
        import data_formulator.datalake.user_home_sync as sync_mod

        sync_mod._syncs.clear()
        self._replicas += 1
        self.home = self._tmp_path / f'replica-{self._replicas}'
        self._monkeypatch.setenv('DATA_FORMULATOR_HOME', str(self.home))


@pytest.fixture
def blob_home(monkeypatch, tmp_path):
    """Route per-user homes to a fake blob container on a fake replica."""
    deployment = _Deployment(tmp_path, monkeypatch)
    monkeypatch.setenv('WORKSPACE_BACKEND', 'azure_blob')
    monkeypatch.setattr('data_formulator.workspace_factory._build_azure_container_client',
                        lambda cfg: deployment.container)
    yield deployment
    import data_formulator.datalake.user_home_sync as sync_mod

    sync_mod._syncs.clear()


def _user_home():
    from data_formulator.datalake.workspace import get_user_home

    return get_user_home(_IDENTITY)


def _blob_names(deployment) -> list[str]:
    return sorted(deployment.container.blobs)


def test_model_endpoints_survive_redeploy(blob_home):
    from data_formulator.routes import model_endpoints as endpoints

    entry = endpoints._sanitize_entry({'endpoint': 'openai', 'model': 'gpt-x'})
    path = endpoints._history_path(_IDENTITY)
    endpoints._write_history(path, [entry])
    assert any(name.endswith('home/model_endpoints.json') for name in _blob_names(blob_home))

    blob_home.redeploy()
    path = endpoints._history_path(_IDENTITY)
    assert endpoints._read_history(path) == [entry]


def test_workflow_save_and_delete_survive_redeploy(blob_home):
    from data_formulator.workflows.instances import WorkflowStore

    store = WorkflowStore(_user_home())
    store.save('report.yaml', _REPORT)
    assert any(name.endswith('home/workflows/report.yaml') for name in _blob_names(blob_home))

    blob_home.redeploy()
    store = WorkflowStore(_user_home())
    assert store.read('report.yaml') == _REPORT

    store.delete('report.yaml')
    assert not any(name.endswith('workflows/report.yaml') for name in _blob_names(blob_home))

    blob_home.redeploy()
    store = WorkflowStore(_user_home())
    with pytest.raises(FileNotFoundError):
        store.read('report.yaml')


def test_theme_round_trip_survives_redeploy(blob_home):
    from data_formulator.themes import ThemeStore

    store = ThemeStore(_user_home())
    store.save({'id': 'acme-report', 'label': 'Acme', 'extends': 'base'}, ['base'])
    assert any(name.endswith('home/themes/acme-report.json') for name in _blob_names(blob_home))

    blob_home.redeploy()
    store = ThemeStore(_user_home())
    assert store.get('acme-report')['label'] == 'Acme'

    assert store.delete('acme-report') is True
    blob_home.redeploy()
    assert ThemeStore(_user_home()).get('acme-report') is None


def test_connector_preferences_survive_redeploy(blob_home):
    from data_formulator.datalake.connector_preferences import (
        connector_is_enabled,
        set_connector_enabled,
    )

    set_connector_enabled(_user_home(), 'some-source', False)
    assert not connector_is_enabled(_user_home(), 'some-source')

    blob_home.redeploy()
    assert not connector_is_enabled(_user_home(), 'some-source')
    set_connector_enabled(_user_home(), 'some-source', True)

    blob_home.redeploy()
    assert connector_is_enabled(_user_home(), 'some-source')


def test_user_connector_specs_survive_redeploy(blob_home):
    from data_formulator.data_connector import (
        SourceSpec,
        _load_user_specs,
        _persist_user_connector,
        _remove_user_connector,
    )

    spec = SourceSpec(source_id='my-conn', loader_type='csv',
                      display_name='My Conn', source='user')
    _persist_user_connector(_IDENTITY, spec)
    assert any(name.endswith('home/connectors/my-conn.json') for name in _blob_names(blob_home))

    blob_home.redeploy()
    assert [item.source_id for item in _load_user_specs(_IDENTITY)] == ['my-conn']

    _remove_user_connector(_IDENTITY, 'my-conn')
    blob_home.redeploy()
    assert _load_user_specs(_IDENTITY) == []


def test_continuity_index_survives_redeploy(blob_home):
    from data_formulator.workflows.continuity import last_completed_run, record_completed_run

    record_completed_run(_IDENTITY, 'report.yaml', 'ws-1', 'run-1')
    assert any(name.endswith('home/workflow_last_runs.json') for name in _blob_names(blob_home))

    blob_home.redeploy()
    entry = last_completed_run(_IDENTITY, 'report.yaml')
    assert entry['workspace_id'] == 'ws-1'
    assert entry['run_id'] == 'run-1'


def test_local_mode_never_touches_the_store(monkeypatch, tmp_path):
    """Without the Azure Blob backend the home is the plain local directory."""
    from data_formulator.routes import model_endpoints as endpoints
    from data_formulator.themes import ThemeStore
    from data_formulator.workflows.instances import WorkflowStore

    def _forbidden(cfg):
        raise AssertionError('the container client must not be built in local mode')

    monkeypatch.delenv('WORKSPACE_BACKEND', raising=False)
    monkeypatch.setenv('DATA_FORMULATOR_HOME', str(tmp_path))
    monkeypatch.setattr('data_formulator.workspace_factory._build_azure_container_client',
                        _forbidden)

    home = _user_home()
    entry = endpoints._sanitize_entry({'endpoint': 'openai', 'model': 'gpt-x'})
    path = endpoints._history_path(_IDENTITY)
    endpoints._write_history(path, [entry])
    assert endpoints._read_history(path) == [entry]

    store = WorkflowStore(home)
    store.save('report.yaml', _REPORT)
    assert store.read('report.yaml') == _REPORT

    themes = ThemeStore(home)
    themes.save({'id': 'acme-report', 'label': 'Acme', 'extends': 'base'}, ['base'])
    assert themes.get('acme-report')['label'] == 'Acme'


def test_adoption_of_preexisting_local_state(blob_home, monkeypatch):
    """State stored on local disk before the store existed is adopted."""
    from data_formulator.routes import model_endpoints as endpoints

    monkeypatch.delenv('WORKSPACE_BACKEND')
    entry = endpoints._sanitize_entry({'endpoint': 'openai', 'model': 'gpt-x'})
    path = endpoints._history_path(_IDENTITY)
    endpoints._write_history(path, [entry])
    assert blob_home.container.blobs == {}

    monkeypatch.setenv('WORKSPACE_BACKEND', 'azure_blob')
    assert endpoints._read_history(endpoints._history_path(_IDENTITY)) == [entry]
    assert any(name.endswith('home/model_endpoints.json') for name in _blob_names(blob_home))

    blob_home.redeploy()
    assert endpoints._read_history(endpoints._history_path(_IDENTITY)) == [entry]


def test_upload_failure_surfaces_and_the_next_mutation_heals(blob_home):
    """A failed upload is raised, never silently swallowed.

    The file is written locally (and usable on this replica), the caller
    is told it will not survive a restart, and the next successful
    mutation uploads the current file, healing the stored copy.
    """
    from data_formulator.workflows.instances import WorkflowStore

    store = WorkflowStore(_user_home())
    blob_home.container.fail_writes = True
    with pytest.raises(OSError, match='will not survive a restart'):
        store.save('report.yaml', _REPORT)
    assert store.read('report.yaml') == _REPORT

    blob_home.container.fail_writes = False
    store.save('report.yaml', _REPORT)
    blob_home.redeploy()
    assert WorkflowStore(_user_home()).read('report.yaml') == _REPORT


def test_endpoint_upload_failure_surfaces(blob_home):
    from data_formulator.routes import model_endpoints as endpoints

    entry = endpoints._sanitize_entry({'endpoint': 'openai', 'model': 'gpt-x'})
    path = endpoints._history_path(_IDENTITY)
    blob_home.container.fail_writes = True
    with pytest.raises(OSError, match='will not survive a restart'):
        endpoints._write_history(path, [entry])
    assert endpoints._read_history(path) == [entry]


def test_replica_overlap_write_fails_visibly(blob_home, monkeypatch):
    """Replica B hydrated from the store; replica A then saves a newer
    file; B's next write loses the etag race and fails visibly instead
    of overwriting A's file."""
    from data_formulator.routes import model_endpoints as endpoints

    first = endpoints._sanitize_entry({'endpoint': 'openai', 'model': 'gpt-a'})
    second = endpoints._sanitize_entry({'endpoint': 'openai', 'model': 'gpt-b'})
    third = endpoints._sanitize_entry({'endpoint': 'openai', 'model': 'gpt-c'})

    home_a = blob_home.home
    path_a = endpoints._history_path(_IDENTITY)
    endpoints._write_history(path_a, [first])

    # Replica B: its own fresh disk, hydrated from A's stored copy.
    replica_b = blob_home._tmp_path / 'replica-b'
    monkeypatch.setenv('DATA_FORMULATOR_HOME', str(replica_b))
    path_b = endpoints._history_path(_IDENTITY)
    assert endpoints._read_history(path_b) == [first]

    monkeypatch.setenv('DATA_FORMULATOR_HOME', str(home_a))
    endpoints._write_history(path_a, [second])

    monkeypatch.setenv('DATA_FORMULATOR_HOME', str(replica_b))
    with pytest.raises(OSError, match='another replica'):
        endpoints._write_history(path_b, [third])

    # A's file is intact in the store.
    monkeypatch.setenv('DATA_FORMULATOR_HOME', str(home_a))
    blob_home.redeploy()
    assert endpoints._read_history(endpoints._history_path(_IDENTITY)) == [second]


def test_hydration_divergence_fails_visibly(blob_home, monkeypatch):
    """A local file whose bytes differ from the stored copy, with no
    provenance tying them together, refuses to start from either side."""
    import json

    from data_formulator.routes import model_endpoints as endpoints

    entry = endpoints._sanitize_entry({'endpoint': 'openai', 'model': 'gpt-a'})
    endpoints._write_history(endpoints._history_path(_IDENTITY), [entry])

    # Another disk holding a different local copy of the same home.
    replica_b = blob_home._tmp_path / 'replica-b'
    monkeypatch.setenv('DATA_FORMULATOR_HOME', str(replica_b))
    home_b = _user_home()
    home_b.mkdir(parents=True)
    other = endpoints._sanitize_entry({'endpoint': 'openai', 'model': 'gpt-other'})
    (home_b / 'model_endpoints.json').write_text(json.dumps([other]), encoding='utf-8')

    with pytest.raises(OSError, match='did not sync'):
        endpoints._history_path(_IDENTITY)


def test_unreachable_store_with_no_local_state_fails_visibly(blob_home):
    """No silent start from an empty home when the store cannot be read,
    and the failure does not latch: once the store is back, reads work."""
    from data_formulator.routes import model_endpoints as endpoints

    blob_home.container.fail_reads = True
    with pytest.raises(OSError, match='user home store is unavailable'):
        endpoints._history_path(_IDENTITY)

    blob_home.container.fail_reads = False
    entry = endpoints._sanitize_entry({'endpoint': 'openai', 'model': 'gpt-x'})
    path = endpoints._history_path(_IDENTITY)
    endpoints._write_history(path, [entry])
    assert endpoints._read_history(path) == [entry]


def test_local_state_present_store_unreachable_starts_from_local(blob_home):
    """With local state on disk, an unreachable store at hydration is
    logged, not fatal: the local files stay authoritative for this
    process (the first guarded upload would surface any divergence)."""
    import data_formulator.datalake.user_home_sync as sync_mod
    from data_formulator.routes import model_endpoints as endpoints

    entry = endpoints._sanitize_entry({'endpoint': 'openai', 'model': 'gpt-x'})
    path = endpoints._history_path(_IDENTITY)
    endpoints._write_history(path, [entry])

    # Same replica, new process: the registry resets, the disk stays.
    sync_mod._syncs.clear()
    blob_home.container.fail_reads = True
    assert endpoints._read_history(endpoints._history_path(_IDENTITY)) == [entry]
