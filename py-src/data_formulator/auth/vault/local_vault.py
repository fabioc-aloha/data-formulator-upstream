# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""SQLite + Fernet encrypted credential vault.

Storage location: ``DATA_FORMULATOR_HOME/credentials.db``

Generate a Fernet key::

    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

Hosted deployments whose workspace backend is Azure Blob pass a
:class:`BlobVaultFileStore`: the SQLite file stays the working store, but
its durable copy lives in the workspace blob container, because the
container's local disk does not survive a redeploy or replica replacement
(the same defect the site-wide configuration persistence fixed for
``configuration.json``). See :class:`LocalCredentialVault` for the sync
contract.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet

from .base import CredentialVault

logger = logging.getLogger(__name__)


# ── Persistent store (hosted deployments) ────────────────────────────
#
# The vault database lives on the container's own filesystem, so in a
# hosted deployment every redeploy or replica replacement silently wipes
# every stored credential (user model keys, shared-connection secrets).
# When the workspace backend is Azure Blob - the backend whose whole
# purpose is persistence across replicas - the database's durable copy
# lives in the same container instead, under the blob name
# 'credentials.db' (one site-wide vault database, mirroring the single
# local file and the 'configuration.json' blob beside it). Local and
# desktop deployments keep the local file alone and never touch the store.

_VAULT_BLOB_NAME = 'credentials.db'


class BlobVaultFileStore:
    """Reads and writes the vault database file as one blob.

    Azure failures surface as OSError, so a caller can never mistake a
    failed sync for a persisted credential.
    """

    def __init__(self, container_client, blob_name: str = _VAULT_BLOB_NAME):
        self._blob = container_client.get_blob_client(blob_name)

    def download(self) -> bytes | None:
        """Return the stored database bytes, or None when no blob exists."""
        from azure.core.exceptions import AzureError, ResourceNotFoundError

        try:
            return self._blob.download_blob().readall()
        except ResourceNotFoundError:
            return None
        except AzureError as exc:
            raise OSError(f'The persistent credential vault store is unavailable: {exc}') from exc

    def upload(self, data: bytes) -> None:
        """Replace the stored database with *data*."""
        from azure.core.exceptions import AzureError

        try:
            self._blob.upload_blob(data, overwrite=True)
        except AzureError as exc:
            raise OSError(f'Could not save the credential vault to the persistent store: {exc}') from exc


class LocalCredentialVault(CredentialVault):
    """Fernet-encrypted credentials backed by a local SQLite database.

    With *sync_store* (hosted Azure Blob deployments), the local file is a
    working copy of the database held in the store:

    - At startup, when a stored database exists and the local file does
      not, the stored copy is downloaded before the database is opened -
      the normal case after a redeploy or replica replacement.
    - When the store holds no database but a local file exists (a
      deployment that stored credentials before the store existed), the
      local database is adopted: uploaded once, best-effort with a logged
      warning, and authoritative for this process either way.
    - When both exist (a process restart on the same replica), the local
      file wins - every mutation is uploaded after it commits, so the
      local file is at least as new as the stored copy - and it is
      re-uploaded to heal a stored copy left behind by a failed upload.
    - After every mutation (store / delete) the database file is uploaded
      back. An upload failure raises OSError: the credential is committed
      locally and usable for this replica's lifetime, but the caller is
      told the save failed rather than believing it persisted - it will
      not survive a restart, and the error says so.
    - An unreachable store at startup raises OSError instead of starting
      from an empty vault: a later upload from that empty vault would
      silently overwrite the real stored database.

    The sync assumes a single replica (the hosted deployment runs at most
    one): two replicas mutating concurrently would each upload their own
    copy of the file, last writer wins. This is the same assumption the
    configuration persistence documents for its in-process read cache.
    """

    def __init__(self, db_path: str | Path, encryption_key: str,
                 sync_store: BlobVaultFileStore | None = None) -> None:
        self._db_path = str(db_path)
        self._fernet = Fernet(
            encryption_key.encode() if isinstance(encryption_key, str) else encryption_key,
        )
        self._sync_store = sync_store
        self._sync_lock = threading.RLock()
        if sync_store is not None:
            with self._sync_lock:
                self._restore_from_store()
                self._init_db()
                self._adopt_local_database()
        else:
            self._init_db()

    # ── Blob sync ────────────────────────────────────────────────────

    def _restore_from_store(self) -> None:
        """Download the stored database when the local file is absent.

        A store that cannot be reached raises OSError (from the store)
        rather than letting the vault start empty; see the class docstring.
        """
        if Path(self._db_path).exists():
            return
        data = self._sync_store.download()
        if data is None:
            return
        path = Path(self._db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write beside the target and rename, so a crash mid-download can
        # never leave a truncated database at the real path.
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.', suffix='.tmp')
        try:
            with os.fdopen(descriptor, 'wb') as handle:
                handle.write(data)
            os.replace(temporary, path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        logger.info('Restored the credential vault database from the persistent store.')

    def _adopt_local_database(self) -> None:
        """Seed the store from the local database, best-effort.

        Runs when the store held no database at startup (first run under
        this scheme) or when the local file won over the stored copy; the
        local database is authoritative for this process either way, and a
        failed seeding is retried by the next mutation's upload.
        """
        try:
            stored = self._sync_store.download()
        except OSError as exc:
            logger.warning('Could not check the persistent credential vault store: %s', exc)
            return
        local_bytes = Path(self._db_path).read_bytes()
        if stored == local_bytes:
            return
        try:
            self._sync_store.upload(local_bytes)
            logger.info('Adopted the local credential vault database into the persistent store.')
        except OSError as exc:
            logger.warning('Could not seed the persistent credential vault store '
                           'from the local database: %s', exc)

    def _upload_to_store(self) -> None:
        """Upload the database after a mutation; failure is raised, never hidden."""
        try:
            self._sync_store.upload(Path(self._db_path).read_bytes())
        except OSError as exc:
            raise OSError(
                f'{exc} The change is stored on this replica only and will not '
                'survive a restart.'
            ) from exc

    def _init_db(self) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS credentials (
                    user_id      TEXT NOT NULL,
                    source_key   TEXT NOT NULL,
                    encrypted_data BLOB NOT NULL,
                    updated_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (user_id, source_key)
                )
            """)

    # ------------------------------------------------------------------

    def store(self, user_id: str, source_key: str, credentials: dict) -> None:
        encrypted = self._fernet.encrypt(json.dumps(credentials).encode("utf-8"))
        if self._sync_store is None:
            self._store_row(user_id, source_key, encrypted)
        else:
            with self._sync_lock:
                self._store_row(user_id, source_key, encrypted)
                self._upload_to_store()
        logger.debug("Stored credentials for %s / %s", user_id[:16], source_key)

    def _store_row(self, user_id: str, source_key: str, encrypted: bytes) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO credentials "
                "(user_id, source_key, encrypted_data, updated_at) "
                "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                (user_id, source_key, encrypted),
            )

    def retrieve(self, user_id: str, source_key: str) -> Optional[dict]:
        with sqlite3.connect(self._db_path) as conn:
            row = conn.execute(
                "SELECT encrypted_data FROM credentials "
                "WHERE user_id = ? AND source_key = ?",
                (user_id, source_key),
            ).fetchone()
        if not row:
            return None
        try:
            decrypted = self._fernet.decrypt(row[0])
            return json.loads(decrypted.decode("utf-8"))
        except Exception as exc:
            logger.warning(
                "Failed to decrypt credentials for %s / %s: %s",
                user_id[:16], source_key, exc,
            )
            return None

    def delete(self, user_id: str, source_key: str) -> None:
        if self._sync_store is None:
            self._delete_row(user_id, source_key)
        else:
            with self._sync_lock:
                self._delete_row(user_id, source_key)
                self._upload_to_store()

    def _delete_row(self, user_id: str, source_key: str) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute(
                "DELETE FROM credentials WHERE user_id = ? AND source_key = ?",
                (user_id, source_key),
            )

    def list_sources(self, user_id: str) -> list[str]:
        with sqlite3.connect(self._db_path) as conn:
            rows = conn.execute(
                "SELECT source_key FROM credentials WHERE user_id = ?",
                (user_id,),
            ).fetchall()
        return [r[0] for r in rows]
