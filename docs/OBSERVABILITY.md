# Observability: structured logging, metrics, and audit events

Cairnmind's observability subsystem is **disabled by default** so single-user local installations incur zero runtime overhead, emit no telemetry files, and keep `GET /metrics` closed (`404`). Teams and organizations can enable individual channels (`logging`, `metrics`, `audit`) and select exact categories through `<data_dir>/config.json`.

## Configuration (`observability` in `config.json`)

```json
{
  "observability": {
    "logging": {
      "enabled": true,
      "format": "json",
      "level": "INFO",
      "sinks": ["stderr", "file"],
      "file_path": "",
      "max_bytes": 10485760,
      "backup_count": 5,
      "categories": ["http", "mcp", "store", "ask", "jobs", "egress", "backup_restore", "acts"]
    },
    "metrics": {
      "enabled": true,
      "prometheus": true,
      "groups": ["http", "mcp", "store", "retrieval", "llm", "jobs", "security", "backup_restore"],
      "max_label_series": 256,
      "otlp": {
        "enabled": true,
        "endpoint": "https://otlp.example.com/v1/metrics",
        "allow_remote": true,
        "credential_ref": "env:OTLP_BEARER_TOKEN",
        "export_interval_seconds": 30,
        "timeout_seconds": 5
      }
    },
    "audit": {
      "enabled": true,
      "sinks": ["file"],
      "file_path": "",
      "max_bytes": 10485760,
      "backup_count": 5,
      "categories": ["person_proof", "confirmation", "project_lifecycle", "backup_restore", "writer_takeover", "egress"]
    }
  }
}
```

Any omitted section stays disabled. `cairnmind doctor` reports configuration validation errors (for example invalid category names, relative log paths, symlinks, non-HTTPS remote OTLP endpoints, or raw tokens in `credential_ref`) in `environment_notes` without starting the service or crashing.

## 1. Structured logging (`text` | `json`)

- **Formats:** `"json"` (one JSON object per line with `ts`, `level`, `category`, `event`, `service: "cairnmind"`, and metadata fields) or `"text"`.
- **Sinks:** `"stderr"`, `"file"`, or both. When `"file"` is configured without `file_path`, logs are written to `<data_dir>/logs/cairnmind.jsonl`. Custom `file_path` values must be absolute paths, must not cross symbolic links, and use `0700`/`0600` private permissions (owner-only DACLs on Windows) with bounded rotation (`max_bytes`, `backup_count`).
- **Selectable categories (`categories` or `disabled_categories`):**
  - `http`, `mcp`, `store`, `index`, `extract`, `ask`, `jobs`, `egress`, `backup_restore`, `acts`.

## 2. Metrics (Prometheus `/metrics` and OpenTelemetry OTLP/HTTP JSON)

- **Prometheus scrape endpoint (`GET /metrics`):**
  - Requires the local service bearer token (`Authorization: Bearer <token>`), matching `/status`.
  - Returns `404` when `metrics.enabled` or `metrics.prometheus` is `false`.
  - Serves Prometheus text exposition format `0.0.4` containing only enabled `groups`.
- **OpenTelemetry OTLP/HTTP JSON export (`metrics.otlp`):**
  - Periodically pushes `ExportMetricsServiceRequest` JSON batches to `otlp.endpoint` over HTTPS (loopback addresses `127.0.0.1`, `localhost`, `::1` may use `http://`; non-loopback hosts require `https://` and `"allow_remote": true`, verified by `tls_verify()`).
  - Never embed secrets in URLs or `config.json`: pass `"credential_ref": "env:VARIABLE_NAME"` to send `Authorization: Bearer <value>`.
  - Export failures are non-fatal and never stall request handling or background workers.
- **Selectable groups (`groups` or `disabled_groups`) and bounded cardinality:**
  - `http`: `cairnmind_http_requests_total`, `cairnmind_http_request_duration_seconds`
  - `mcp`: `cairnmind_mcp_tool_calls_total`, `cairnmind_mcp_tool_duration_seconds`
  - `store`: `cairnmind_store_operations_total`
  - `retrieval`: `cairnmind_retrieval_queries_total`, `cairnmind_retrieval_duration_seconds`
  - `llm`: `cairnmind_llm_calls_total`, `cairnmind_llm_duration_seconds`
  - `jobs`: `cairnmind_jobs_total`, `cairnmind_jobs_queue_depth`
  - `security`: `cairnmind_security_events_total`
  - `backup_restore`: `cairnmind_backup_restore_total`, `cairnmind_backup_restore_duration_seconds`
  - Route labels use matched FastAPI route templates rather than raw identifiers, and each metric caps unique label-tuple series at `max_label_series` (default `256`), collapsing excess series into `"other"`.

## 3. Dedicated audit stream (`audit`)

- **Default sink:** `<data_dir>/logs/audit.jsonl` (private `0600` rotating JSONL with `schema_version: 1`, `event_id`, `ts`, `category`, `action`, `outcome`, `actor`, and metadata fields).
- **Selectable categories (`categories` or `disabled_categories`):**
  - `person_proof`: workspace proof verification passes and refusals on person-only routes.
  - `confirmation`: record reviews/disputes/releases/replacements, conflict resolutions, plan confirmations, impact verdicts, legacy group adoptions, and transcript record-kind acts.
  - `project_lifecycle`: project memory forget operations.
  - `backup_restore`: store backups and restores (`ok` / `failed`, `claims_downgraded`).
  - `writer_takeover`: single-writer takeover and repair events (short installation IDs, released job count; excludes free-form takeover notes).
  - `egress`: held sensitivity-class enforcement on `/ask` and hosted coding-agent tool reads (`coding_read`).

## Privacy guarantees

Operational logs, metrics, and audit records emit **metadata only** (IDs, durations, counts, status codes, categories):

- `privacy.sanitize_fields()` drops keys such as `content`, `text`, `body`, `prompt`, `question`, `quote`, `excerpt`, `raw`, `transcript`, `password`, `token`, `secret`, `api_key`, `authorization`, `cookie`, `credential`, `headers`, `source_text`, `answer`, `messages`, `diff`, `patch`, `payload`, `arguments`, `args`, and `note`.
- String values pass through `Masker` (redacting registered and well-known token/key patterns) and `safe_text` (stripping terminal control sequences and bounding length).
- Non-scalar nested payloads are dropped rather than serialized into logs or audit events.
