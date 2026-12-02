# JVMXRay Changelog

All notable changes to this project are documented in this file.

---

## [Unreleased]

### Java 25 Support (#77, 2026-11-27)

- **Byte Buddy 1.18.17** (was 1.14.17). Byte Buddy 1.14.17 supports up to Java 23. On Java 25 every JDK class failed to instrument (`Java 25 (69) is not supported`), so the agent recorded no IO, CONFIG, CRYPTO or SERIALIZATION events while the build and tests still passed.
- **Compile with `--release 17`**: `maven.compiler.release` replaces `source`/`target`, so the build also rejects Java 18+ APIs, not only newer bytecode. The agent still attaches to applications on Java 17 and later.
- **Upgrade procedure**: [java-upgrade.md](java-upgrade.md) lists the steps for updating the JDK or Byte Buddy, including the sensor event counts to check, since a passing `mvn verify` does not prove instrumentation works.

### Security

- **Logback 1.5.34** (#77): `logback-classic` and `logback-core` move together to 1.5.34, which fixes the three open `logback-core` alerts. SLF4J moves to 2.0.17, the version Logback 1.5.34 is built against.

### Dependencies

- **Jackson removed as a direct dependency** (#73, 2026-06-30): `XRCSVEncoder` builds its JSON view with Gson instead of Jackson. CSV output is unchanged. `jackson-databind`, `logback-jackson` and `logback-json-classic` are no longer declared in `pom.xml`.
- **XRCSVEncoder**: a throwable with a `null` message no longer crashes the encoder; the exception field is omitted instead.

### Documentation

- **New [quick-start.md](quick-start.md)**: build, attach the agent to a program, read events, and deploy to a server. Commands were run on JDK 25.
- **New [architecture.md](architecture.md)**: agent startup, sensor event flow, per-sensor state, configuration and CLI reference, Logback configurations for testing and deployment, centralized logging, writing a sensor, and known gaps.
- `prj-agent-log-samples.txt` renamed to `agent-log-samples.txt`. `prj-agent.md` and `prj-common.md` removed.
- Earlier documentation fixes (#65–#71): Turtle description in the Quick Start, corrected `jvmxray.home` default (`${user.dir}/.jvmxray`), sample messages for every sensor, README navigation links, `CHANGELOG.md` renamed to `CHANGES.md`, and a fixed Black Hat Arsenal badge.

### Known Issues

Found while writing [architecture.md](architecture.md#known-gaps); not yet fixed in code.

- **Six sensors break the monitored application.** Advice in `socket`, `crypto`, `sql`, `script`, `api` and `auth` calls `private` helper methods, so the instrumented JDK method throws `IllegalAccessError`. `crypto` breaks `KeyStore.load` and with it every TLS connection. Leave these sensors out of `agent.properties`; the Turtle integration test does not reach these methods, so the build passes.
- **The default `logback.xml` writes no event logs in a standalone application.** It names unrelocated `ch.qos.logback.*` classes. Seed `src/main/resources/agent-logback-shaded.xml2` as `config/logback.xml` before the first start.
- **The generated `agent.properties` sets `CID=unit-test`** and registers the six breaking sensors plus the inert `memory` and `thread` sensors. Seed your own before the first start.

---

## [0.0.1-alpha] - 2026-03-26

### Project Restructure

- **Single Maven project**: `prj-common`, `prj-agent` and `prj-mcp-client` are collapsed into one project with sources under `src/main/java`. Build output and Turtle test artifacts are under `target/` (logs and SQLite database in `target/test-jvmxray/`).
- **Removed**: the `prj-service-log`, `prj-service-rest` and `prj-service-ai` modules, the MCP client and its bundled MCP SDK JARs, the legacy shell scripts (`guid-generator`, `versions`, `webgoat-test`, `generate-api-key`), the `API_KEY` table, and the OWASP/CWE analysis code in `ConfigurationUtils`. Analysis belongs in downstream tooling, not the agent.
- **ETL pipeline**: `EventPromoter` and `EventPromoterCli` copy `STAGE0_EVENT` rows into `STAGE1_EVENT` and split their keypairs into rows. `scripts/etl-stage0-to-stage1.sh` wraps the CLI.
- **Hybrid test logging**: the Turtle integration test writes sensor events to per-family log files as well as SQLite.
- **CI**: the workflow builds the single project on JDK 17 only; the JDK 11 and JDK 21 jobs are removed.

### Event Correlation Infrastructure

- **scope_chain field**: MCC now automatically maintains a `scope_chain` field (e.g., `HTTP>SQL>FileIO`) showing the nested sensor activation path. This enables "security stacktrace" reconstruction — seeing exactly how an attack propagated through the application.
- **parent_scope field**: Each event now includes `parent_scope` identifying the immediate parent sensor scope, enabling event tree reconstruction.
- **scope_depth field**: Integer nesting level for anomaly detection. Normal requests nest 2-3 deep; depth 6+ warrants investigation.
- **Spanning scopes for ProcessSensor**: ProcessInterceptor now uses proper enter/exit spanning scopes. Downstream sensors triggered by process execution (FileIO, Network) inherit the Process trace_id.
- **Spanning scopes for CryptoSensor**: All 5 crypto sub-interceptors (Cipher, CipherInit, MessageDigest, KeyStore, SSL) converted from degenerate to spanning scopes.
- **MCCScope added to 24 interceptors**: APICall, Authentication, ScriptEngine, Configuration (8 sub-interceptors), Reflection (6 sub-interceptors), Serialization (6 sub-interceptors), and DataTransfer sensors now participate in correlation. Events on background threads are no longer orphaned.

### Sensor Metadata Enrichment

- **APICallInterceptor** (previously captured almost nothing):
  - Now extracts: `request_uri`, `request_method`, `request_host`, `request_scheme`, `request_port`, `uses_tls`, `content_type`
  - Response metadata: `response_status`, `status_class` (success/redirect/client_error/server_error), `response_time_ms`
  - Error tracking: `error_class`, `error_message`

- **AuthenticationInterceptor** (previously a single generic interceptor):
  - Split into 6 operation-specific interceptors for precise auth tracking:
    - `SessionSetAttributeInterceptor` — tracks session attribute writes with hashed session_id
    - `SessionGetAttributeInterceptor` — tracks session attribute reads
    - `SessionInvalidateInterceptor` — tracks session destruction
    - `LoginInterceptor` — tracks JAAS login with success/failure and failure reason
    - `AuthenticateInterceptor` — tracks Spring Security authentication with principal extraction
    - `PrincipalInterceptor` — tracks principal name queries
  - All interceptors capture `auth_action`, `auth_mechanism`, and `session_id` (hashed for privacy)

- **ScriptEngineInterceptor** (previously captured only script_provided flag):
  - Now extracts: `engine_name`, `script_language` from ScriptEngine factory
  - Script analysis: `script_length`, `script_hash` (SHA-256), `script_snippet` (first 200 chars)
  - Security classification: `suspicious_patterns` (detects Runtime.exec, ProcessBuilder, Class.forName, java.net, URLClassLoader, etc.), `risk_level` (HIGH/LOW)
  - Distinguishes `script_eval` vs `engine_lookup` operations

- **ProcessInterceptor** enriched with: `execution_time_ms`, `status` (started/failed), `error_class`, `error_message`

### Database Schema

- **TRACE_ID column**: Added dedicated `TRACE_ID` column to `STAGE0_EVENT` table across all database implementations (MySQL, SQLite, Cassandra). Extracted from event keypairs during INSERT for efficient correlation queries.
- **TRACE_ID index**: Added `idx_stage0_trace_id` index for fast trace-based lookups. Replaces the need to scan KEYPAIRS JSON blobs.

### Bug Fixes

- **Null `trace_id`** (#64): `LibSensor`, `MonitorSensor`, `AppInitSensor`, `UncaughtExceptionInterceptor`, and the Configuration and Serialization interceptors now enter an MCC scope before logging, so their events carry a `trace_id`. Memory and Thread sensors still have no scope; they are disabled.
- **BindInterceptor**: Fixed duplicate status field assignment bug where the second `put("status", ...)` overwrote the first. The success value was incorrectly set to `"accepted"` instead of `"bound"`.
- **Socket interceptors**: Added MCCScope correlation to Accept, Bind, and Close interceptors (previously only Connect had it).
- **AcceptInterceptor**: Now captures `remote_address`, `remote_port`, `is_loopback`, `is_private_ip`.
- **BindInterceptor**: Now captures `local_port` and `backlog`.
- **CloseInterceptor**: Now captures `connection_duration_ms`.

### Naming Standardization

- **LibSensor**: Renamed `jarPath` to `jar_path` (snake_case consistency). Renamed `method` to `load_type` (clearer semantics — values are "static" or "dynamic").
- **DataTransferInterceptor**: Removed raw `@Advice.Origin` method field that had no analytical value.
- **APICallInterceptor**: Removed raw `method` field, replaced `operation=api_call` with `operation=http_client_send`.
- **ScriptEngineInterceptor**: Removed raw `method` field, replaced generic `operation=script_execution` with specific `script_eval` or `engine_lookup`.

### Not Yet Implemented

- **MCC-to-MDC Bridge** (Plan C): Bridging MCC correlation context into Logback's MDC for structured logging via patterns and SocketAppender. Deferred pending investigation of shaded MDC class resolution and recursive logging safeguards.
- **New sensor candidates**: ClassLoaderSensor, DNSSensor, JNDISensor, JMXSensor (identified in planning, not yet implemented).

---

## [0.0.1-alpha] - 2025-10-07

### Minor Fixes
- Sensor metadata improvements
- AI service development in progress
- OWASP Dependency Check integration for 3rd party libraries

## [0.0.1-alpha] - 2025-09-18

### Major Update
- Structured security events compatible with AI analysis tools
- 15+ sensor types
- Multi-database support (SQLite/MySQL/Cassandra)
- Enhanced documentation suite
- Complete CI/CD pipeline

## [0.0.1-alpha] - 2025-04-23

### Platform Rearchitected
- Removed deprecated SecurityManager approach
- Moved to bytecode injection via ByteBuddy
- New sensor architecture

## [0.0.1-alpha] - 2025-02-20

### Improved Architecture
- Architecture documentation improvements
- Site docs forthcoming
