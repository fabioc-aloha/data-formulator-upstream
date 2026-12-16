# Plan: Microsoft Fabric and Qualtrics Connectors

> **Status**: Plan only. No code yet.
> **Scope**: Two new `ExternalDataLoader` implementations under `py-src/data_formulator/data_loader/`, following the loader contract in dev-guide 3 and the security posture established by the BUG_FINDINGS fixes (findings 1, 2, 8, 9, 10): user-supplied hosts are metadata-checked on every request hop, credentials are per-user, and nothing selects credentials out of the server's own configuration outside local mode.

---

## 1. Microsoft Fabric

Semantic models are already reachable through the Power BI loader ("Power BI / Fabric semantic models"). The gap is Lakehouse and Warehouse data. Three implementation options were considered, ranked:

### Option 1 (recommended): SQL analytics endpoint

Every Warehouse, and every Lakehouse through its SQL analytics endpoint, exposes a T-SQL (TDS) endpoint. A Fabric loader is then mostly the existing SQL Server loader's machinery with an Entra access token in place of a username/password.

- **Coverage**: Warehouses in full; Lakehouse tables (the SQL endpoint is read-only, which matches Data Formulator's import model).
- **Security**: queries run under the caller's Fabric identity and the SQL endpoint enforces row- and column-level security. Nothing is bypassed.
- **Auth**: Entra ID only. Reuse the token patterns already in the Kusto and Power BI loaders (azure-identity). Parameters: workspace name or ID, item name or ID (or a full SQL endpoint host), with the host derived from those rather than free-typed, so the host-parameter surface stays minimal.
- **Effort**: smallest of the three. One loader file, registry entry, auth guide, tests with a mocked driver.

### Option 2 (phase 2): OneLake file access

Read Delta and Parquet directly from OneLake (ADLS Gen2-compatible APIs), reusing the Azure Blob loader's PyArrow filesystem pattern.

- **Coverage**: Lakehouse Files area and raw Delta tables, including data the SQL endpoint does not surface.
- **Trade-offs**: faster bulk reads for very large tables, but it bypasses the SQL endpoint's security layer (access is governed by OneLake data access roles instead), needs Delta log handling, and carries a heavier dependency story. Justified only after Option 1 proves the demand.
- **Ranking note**: this is a complement to Option 1, not a substitute; it is ranked second because its governance story is weaker even though its raw-read performance is better.

### Option 3 (component, not a standalone option): Fabric REST API

The REST API browses workspaces, items, and table metadata, but offers no general-purpose data query path for Warehouse or Lakehouse tables. Both options above need it (or the SQL endpoint's own catalog views) for `list_tables()`. Ranked third because it cannot stand alone as a connector.

### Phasing

1. Option 1 loader with Entra auth, catalog via SQL endpoint views, `fetch_data_as_arrow` over the driver.
2. Adversarial security review against the findings checklist (host params, credential handling, redirect behavior) before any PR.
3. Option 2 only on demonstrated need.

### Open questions

- Driver: reuse `mssql-python` (the SQL Server loader's driver) with an access-token connection string, or introduce `pyodbc`? Reuse is preferred unless the token plumbing proves awkward.
- Addressing: accept a full endpoint host (a host parameter, with the metadata checks that now come with one) or derive it from workspace and item IDs through the REST API (smaller surface, one more API dependency)?

---

## 2. Qualtrics

A read-only connector that lists a brand's surveys as tables and imports survey responses as Arrow tables, for the survey-analysis workflow Data Formulator is used for in GCX. The API facts below come from a first-party-only research pass (December 2026) maintained in the private reference repo `fabioc-aloha/qualtrics-xm-api-reference`; consult it before implementing rather than re-deriving API behavior.

### API shape (verified against Qualtrics documentation)

- **Base URL is datacenter-specific**: `https://{datacenter_id}.qualtrics.com/API/v3/`. The datacenter is a user-supplied host parameter, so it goes through the same metadata checking as every other loader host, and the connector should validate it looks like a datacenter ID (short alphanumeric), not accept an arbitrary URL.
- **Auth, production**: OAuth 2.0 Client Credentials. Bearer tokens last 1 hour, scopes must be set explicitly on the token request, and token calls must go to the datacenter where the client was created (a wrong-datacenter call returns 401, error code `DCD_7`). The simpler `X-API-TOKEN` header is documented by Qualtrics as not suggested for production; support it as a secondary auth path for parity with other loaders' API-key paths, with OAuth primary.
- **Response export is a 3-step async flow**: create the export (`POST /surveys/{surveyId}/export-responses`, inner format CSV/TSV/JSON/NDJSON/XML/SPSS inside a ZIP by default), poll progress, then download the file. Downloads must go to the API user's own datacenter URL; downloading through another datacenter's proxy URL fails. The loader's `fetch_data_as_arrow` maps to this flow (JSON or NDJSON inner format parses most directly into Arrow).
- **Pagination**: follow `nextPage` until null; page size at most 100 recommended, 500 maximum.
- **Rate limits**: 3,000 requests/minute per brand. The export flow is naturally gentle; catalog listing must paginate within the cap.
- **Deprecation watch**: the legacy Response Exports API is removed 1 April 2027; build only on the current export-responses flow.

### Loader mapping

- `list_params()`: `datacenter` (connection tier), `client_id` + `client_secret` (OAuth, sensitive) or `api_token` (sensitive, secondary path).
- `auth_paths()`: `oauth_client_credentials` (default), `api_token`.
- `list_tables()`: surveys visible to the credential (`GET /surveys`, paginated), one table per survey; the table is that survey's responses.
- `get_metadata()`: the survey's question schema (from the survey definition) mapped to columns, so previews are typed before any export runs.
- `fetch_data_as_arrow()`: run the 3-step export with JSON/NDJSON inner format, unzip in memory, parse to Arrow, honoring the workspace row limits (`MAX_IMPORT_ROWS`) and progress reporting, since large exports are slow.
- `QUERY_EXECUTION`: `remote_file_scan` is the closest existing mode (the export produces a file the server then reads).

### Security notes

- Credentials are the user's own Qualtrics credentials, stored through the per-user vault like other loaders; no server-side credential selection (findings 2 and 9).
- The export download URL is Qualtrics-issued and time-limited; follow it through the safe redirect helper so the download hop is metadata-checked like every other hop (findings 1 and 10).
- Response data is survey PII by default in most real deployments: the auth guide must say plainly that imported responses land in the user's workspace as parquet, and previews should respect the existing row-bounding helpers.

### Open questions

- One table per survey (responses) is the v1 shape; should XM Directory contacts be a second table family in v1 or a follow-up?
- Export polling timeout and cancellation behavior for very large surveys (hundreds of thousands of responses) needs a decision: cap by date range parameters on the export request?

---

## 3. Sequencing

1. Fabric Option 1 (smaller, reuses the most).
2. Qualtrics (self-contained; the research base already exists).
3. Fabric Option 2 only if Lakehouse file access is demanded after Option 1 lands.

Each connector ships as its own branch with tests and an adversarial review pass, and can be prototyped as a plugin loader before being proposed as a built-in.
