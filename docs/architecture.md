# JVMXRay Architecture

JVMXRay is a Java agent that uses Byte Buddy to inject sensors into JDK and framework methods at runtime. Each sensor turns a security-relevant call (file access, socket connect, `Runtime.exec`, `Cipher.getInstance`, deserialization, ...) into a structured key=value event and hands it to an isolated Logback context, so the events can go wherever Logback can send them. This document explains how the agent starts, how an event travels from an application call to a log sink, how to configure and deploy it, and where the rough edges are.

Audience: developers and operators who want to run JVMXRay against real applications, route its events into a logging pipeline, or extend it with new sensors. To get running first, follow [quick-start.md](quick-start.md).

> **Before deploying:** in the current code, six of the default sensors (`socket`, `crypto`, `sql`, `script`, `api`, `auth`) can throw `IllegalAccessError` into the monitored application. `crypto` alone breaks every TLS connection. Use the sensor registry in [quick-start.md](quick-start.md#2-create-a-jvmxray-home) until they are fixed. Details are in [Known gaps](#known-gaps).

Facts in this document were checked against the source and against runs of `target/jvmxray-0.0.1-agent.jar` on JDK 25 (2026-12-01). Examples that could not be run end to end are marked as untested.

## Contents

1. [Features and benefits](#features-and-benefits)
2. [Goals and non-goals](#goals-and-non-goals)
3. [Requirements](#requirements)
4. [Getting started](#getting-started)
5. [High-level architecture](#high-level-architecture)
6. [Agent initialization](#agent-initialization)
7. [Sensor event flow](#sensor-event-flow)
8. [Sensors](#sensors)
9. [What to capture](#what-to-capture)
10. [Key distinctions](#key-distinctions)
11. [Packages](#packages)
12. [Important classes](#important-classes)
13. [Command-line and configuration reference](#command-line-and-configuration-reference)
14. [Event format](#event-format)
15. [Logback configurations](#logback-configurations)
16. [Integrating with centralized logging](#integrating-with-centralized-logging)
17. [Using JVMXRay in the data center](#using-jvmxray-in-the-data-center)
18. [Using JVMXRay with Otto](#using-jvmxray-with-otto)
19. [Extending JVMXRay: writing a sensor](#extending-jvmxray-writing-a-sensor)
20. [Operational concerns](#operational-concerns)
21. [Known gaps](#known-gaps)
22. [Technology stack](#technology-stack)

## Features and benefits

| Feature | What it gives you |
|---|---|
| Attach with `-javaagent` | No source changes, no recompilation, no library added to the application. Bytecode targets Java 17, so it attaches to Java 17 and later, provided Byte Buddy supports the JDK ([java-upgrade.md](java-upgrade.md)). |
| 19 sensors | File I/O, sockets, HTTP (servlet), outbound `HttpClient`, SQL, process execution, crypto, serialization (Java, Jackson, Gson, XStream), configuration access, authentication, script engines, JAR inventory, JVM health, uncaught exceptions, startup context, reflection. The state of each, including which currently break applications, is in [Sensors](#sensors). |
| Structured events | Every event is a set of key=value pairs under a stable logger namespace such as `org.jvmxray.events.crypto.digest`. Machines and LLMs parse them without regexes over prose. |
| Built-in risk hints | Sensors add fields such as `weak_algorithm`, `risk_level`, `is_sensitive`, `dangerous_class` and `suspicious_patterns`. JVMXRay reports; your SIEM or AI tooling decides. |
| Correlation | `trace_id`, `scope_chain`, `parent_scope` and `scope_depth` link nested sensor activity on a thread. A chain like `HTTP>Serialization>Reflection>Process` reads as an attack path. |
| Code location | `caller=com.example.Foo:42` names the first application frame on the stack, so an event points to a line of code. |
| Fleet identity | `AID` (agent instance) and `CID` (configuration/environment) are stamped on every event. |
| Logback output | Any Logback appender works: rolling files, JSON lines, syslog, sockets, SQLite. Turn a sensor's output up, down or off per environment by editing `logback.xml`. |
| Isolation | Logback and SLF4J are relocated to `agent.shadow.*` inside the agent JAR, and the agent runs its own `LoggerContext`, so it does not collide with the application's logging. |

JVMXRay is a source of evidence about what a Java process does. It is not an analysis engine and it does not block anything.

## Goals and non-goals

Goals:

- Observe security-relevant runtime behavior of unmodified Java applications.
- Emit events in a form that existing log pipelines and AI tools can consume.
- Let operators choose verbosity and destinations with standard Logback configuration.

Non-goals:

- Blocking or enforcing policy (JVMXRay is not a RASP).
- Detection logic or alerting. Those belong in the SIEM or in AI tooling downstream.
- A bundled event store for production. The SQLite, MySQL and Cassandra pieces exist for testing and demos.

## Requirements

| Need | Detail |
|---|---|
| JDK to run the monitored application | 17 or later. The agent's bytecode is Java 17 (`maven.compiler.release`). Byte Buddy must recognize the JDK's class-file version, or instrumentation records nothing; see [java-upgrade.md](java-upgrade.md). |
| JDK and Maven to build | JDK 17 or later, Apache Maven 3. |
| Disk | A writable home directory for `config/` and `logs/`. Log volume depends on the sensors and levels you enable. |
| Network | None. The agent talks to no external service; Logback appenders you configure may. |
| Application changes | None. The agent attaches with `-javaagent` or `JAVA_TOOL_OPTIONS`. |

## Getting started

[quick-start.md](quick-start.md) is the tested path from build to first events and on to a server deployment. This section summarizes it and explains why each step exists.

### 1. Build

```bash
git clone https://github.com/spoofzu/jvmxray.git
cd jvmxray
mvn clean install
```

The build produces two JARs:

```text
target/jvmxray-0.0.1-agent.jar   # shaded agent: attach this with -javaagent; also runs the CLI tools
target/jvmxray-0.0.1.jar         # thin JAR without dependencies
```

During `integration-test`, Maven runs the Turtle program under the agent and leaves logs in `target/test-jvmxray/agent/logs/` and a SQLite database in `target/test-jvmxray/common/data/jvmxray-test.db`.

### 2. Seed a working `logback.xml`

The agent JAR relocates Logback to `agent.shadow.logback.*`. A `logback.xml` for the agent must name appender classes by their relocated names. The default file the agent writes on first start uses the unrelocated `ch.qos.logback.*` names and produces no event logs in a standalone application (see [Known gaps](#known-gaps)). Seed the shaded template before the first start:

```bash
JVMXRAY_HOME=/opt/jvmxray            # any writable directory
mkdir -p $JVMXRAY_HOME/jvmxray/agent/config
cp src/main/resources/agent-logback-shaded.xml2 $JVMXRAY_HOME/jvmxray/agent/config/logback.xml
```

The agent copies its default only when `logback.xml` does not exist, so your file is kept.

### 3. Seed `agent.properties`

`agent.properties` holds the instance identity (`AID`, `CID`) and the sensor registry. On first start the agent generates one with `CID=unit-test` and 18 sensors registered, six of which currently break applications ([Known gaps](#known-gaps)). Seed your own before the first start; [quick-start.md](quick-start.md#2-create-a-jvmxray-home) has a working file. When the file exists and is not empty, the agent adds no defaults, and a sensor without a line is not loaded. See [`agent.properties`](#agentproperties).

### 4. Attach to an application

```bash
java -Djvmxray.home=$JVMXRAY_HOME \
     -javaagent:/path/to/jvmxray/target/jvmxray-0.0.1-agent.jar \
     -jar yourapp.jar
```

To attach without touching a launch script, use the standard JVM variable:

```bash
export JAVA_TOOL_OPTIONS="-Djvmxray.home=$JVMXRAY_HOME -javaagent:/path/to/jvmxray-0.0.1-agent.jar"
```

### 5. Read the events

Logs are in `$JVMXRAY_HOME/jvmxray/agent/logs/`, one file per sensor family. The quick start's `Hello.java`, which writes a file and runs `echo`, produced among others:

```text
2026-12-01 18:02:54 |  INFO | o.j.events.system.process | args=hi, caller=Hello:8, trace_id=t7zgjcb73hbbzsxyfq5lbxw8, execution_time_ms=6, parent_scope=none, AID=quickstart-01, operation=EXECUTE, scope_depth=1, command=echo, scope_chain=Process, status=started, CID=dev
```

`caller=Hello:8` is the line that started the process. `agent-PLATFORM.log` holds the agent's own diagnostics: sensors loaded, classes transformed and transformation errors.

For production, set `AID` to a value unique per instance (`payments-api-01`) and `CID` to the environment (`production`).

## High-level architecture

```mermaid
flowchart LR
    App["Application code"] -->|"calls JDK / framework API"| Target["Instrumented class<br/>e.g. java.lang.ProcessBuilder"]
    Target -->|"inlined @Advice"| Int["Sensor interceptor"]
    Int -->|"namespace, level, key=value map"| LP["LogProxy<br/>+ caller, + MCC context"]
    LP -->|"+ AID, CID"| AL["AgentLogger"]
    AL -->|"SLF4J call on isolated LoggerContext"| LB["Agent Logback<br/>config/logback.xml"]
    LB -->|"files, JSON, syslog, SQLite"| Sink[("Log sinks / SIEM")]
```

Three pieces carry the design:

- **Sensors** decide what to watch. Injectable sensors declare target classes and methods; Byte Buddy inlines their interceptor code into those methods. Standalone sensors run their own threads (JVM health, JAR inventory) or fire once (startup context).
- **`LogProxy` / `AgentLogger`** turn a sensor's map into an event. `LogProxy` is reachable from code injected into JDK classes; it adds the calling application frame and the thread's correlation context. `AgentLogger` adds `AID`/`CID` and writes through the agent's private Logback context.
- **Logback configuration** decides where events go and at what verbosity. Loading a sensor (`agent.properties`) and emitting its events (`logback.xml`) are separate switches.

## Agent initialization

```mermaid
sequenceDiagram
    autonumber
    participant JVM
    participant BS as AgentBootstrap
    participant AG as jvmxrayagent
    participant INIT as AgentInitializer
    participant LOG as AgentLogger / LogProxy
    participant SU as SensorUtils
    participant S as Sensors
    participant BB as Byte Buddy AgentBuilder

    JVM->>BS: premain(agentArgs, Instrumentation)
    BS->>BS: new URLClassLoader(agent JAR, parent = system loader)
    BS->>AG: start(agentArgs, inst) via reflection
    AG->>INIT: getInstance()
    INIT->>INIT: setupDirectories(): resolve jvmxray.home / jvmxray.test.home, create agent/config and agent/logs
    INIT->>INIT: copyResources(): write default logback.xml if missing
    INIT->>INIT: initializeProperties(): load agent.properties, write defaults if new or empty
    INIT->>INIT: initializeLogging(): isolated LoggerContext + Joran (logback.agent.configurationFile or config/logback.xml)
    AG->>LOG: AgentLogger.configure(properties), LogProxy.getInstance()
    AG->>SU: injectClasses(MCC, MCCScope, GUID) into bootstrap loader
    AG->>AG: ModuleOpener.openModulesForAgent(inst)
    AG->>SU: loadSensors(properties, "jvmxray.sensor.")
    SU->>S: Class.forName(fqcn).getDeclaredConstructor(String).newInstance(suffix)
    AG->>AG: drop every sensor whose getIdentity() is duplicated
    AG->>S: initialize(properties, agentArgs, inst)
    AG->>S: inject() on each InjectableSensor
    AG->>SU: injectClasses(union of inject() results) into bootstrap loader
    AG->>S: configure() returns Transform[]
    AG->>BB: type(is(target)).transform(Advice.to(interceptor).on(named + takesArguments))
    BB->>JVM: installOn(inst) with REDEFINITION (already-loaded classes are redefined too)
    AG->>JVM: addShutdownHook(jvmxrayagent::shutdown)
    BS-->>JVM: premain returns, application main() runs
```

Notes on the sequence:

1. **Agent classes vs injected classes.** `AgentBootstrap` (`Premain-Class` in the manifest) creates a `URLClassLoader` over the agent JAR and calls `jvmxrayagent.start` through it. `-javaagent` also puts the agent JAR on the system class path, and `URLClassLoader` delegates to its parent first, so the agent's classes are defined by the system loader (`-Xlog:class+load=debug` on JDK 25 shows `jvmxrayagent`, `AgentInitializer` and the sensors loaded by `AppClassLoader`). Advice code, however, is inlined into JDK classes such as `java.io.File`, which only see the bootstrap classloader. That is why sensors list helper classes in `inject()`: `SensorUtils.injectClasses` copies their bytecode into the bootstrap loader with Byte Buddy's `ClassInjector.UsingInstrumentation`. See [Classloaders](#classloaders).
2. **Home directory.** `jvmxray.test.home` uses `{test.home}/agent/`; `jvmxray.home` uses `{home}/jvmxray/agent/`; with neither set the agent uses `${project.basedir or user.dir}/.jvmxray/jvmxray/agent/`. Setting both is an error. In test mode the agent rewrites `logback.xml` on every start.
3. **The initialization order is fixed.** Properties and logging must exist before `LogProxy` is used; the code marks this block "don't modify".
4. **One `AgentBuilder` for all sensors.** It ignores `org.jvmxray.agent*`, `java.util.concurrent*`, Logback/SLF4J (relocated and not), `org.jvmxray.platform.shared.log*` and `org.jvmxray.platform.shared.util*` so the agent does not instrument its own logging path. `disableClassFormatChanges()` plus `REDEFINITION` means advice is limited to what redefinition allows: no new fields or methods on JDK classes.
5. **Failures are contained.** A sensor that fails to load, initialize or transform is logged to `agent-PLATFORM.log` and skipped; `premain` catches everything, so the application still starts.

On shutdown the hook calls each sensor's `shutdown()` and `LogProxy.shutdown()`, and a second hook stops the isolated `LoggerContext` to flush appenders.

### Classloaders

```mermaid
flowchart TB
    subgraph BOOT["Bootstrap loader"]
        JDK["JDK classes<br/>java.io.File, ProcessBuilder, ...<br/>with inlined advice"]
        INJ["Injected copies<br/>MCC, MCCScope, GUID<br/>+ union of every sensor's inject()"]
    end
    subgraph SYS["System loader (application class path)"]
        APP["Application classes"]
        AGT["Agent JAR, added by -javaagent<br/>jvmxrayagent, sensors, LogProxy,<br/>agent.shadow.logback"]
    end
    URL["URLClassLoader over the agent JAR<br/>created by AgentBootstrap"]
    APP -->|"calls"| JDK
    JDK -->|"advice resolves classes here only"| INJ
    AGT -->|"SensorUtils.injectClasses<br/>bytecode copy at startup"| INJ
    URL -->|"parent-first delegation"| AGT
```

A class in the injected set exists twice: once in the system loader, used by the agent's startup code, and once in the bootstrap loader, used by advice. The two copies are different classes with separate static state. On JDK 25, `-Xlog:class+load=debug` shows `org.jvmxray.platform.shared.util.MCC` defined first by `AppClassLoader` and then by `bootstrap`.

## Sensor event flow

```mermaid
flowchart TD
    A["App calls ProcessBuilder.start()"] --> B["@OnMethodEnter: MCCScope.enter: scope Process<br/>first scope on thread: new trace_id"]
    B --> C["Original method body runs"]
    C --> D["@OnMethodExit(onThrowable): shouldCapture('E')"]
    D -->|"SensorGuard busy on this thread,<br/>or op not in captures"| X["skip"]
    D -->|"capture"| E["Build map: operation, command, args,<br/>execution_time_ms, status / error_class"]
    E --> F["LogProxy.logMessage(namespace, INFO, map)<br/>+ caller, + MCC (trace_id, scope_chain, ...)"]
    F --> G["AgentLogger.logEvent: + AID, + CID"]
    G --> H["logger(org.jvmxray.events.system.process).info(k=v, ...)"]
    H --> I{"logback.xml: logger level<br/>and appender-refs"}
    I --> J[("agent-SYSTEM-events.log, JSON, syslog, SQLite ...")]
    X --> K["finally: MCCScope.exit: scope Process<br/>last scope on thread: context cleared"]
    J --> K
```

Step by step, using the process sensor (`ProcessInterceptor.ProcessBuilderStart`):

1. Byte Buddy has inlined the interceptor's `@Advice.OnMethodEnter` and `@Advice.OnMethodExit` methods into `ProcessBuilder.start()`.
2. On entry, `MCCScope.enter("Process")` calls `MCC.enterScope`. If this is the first scope on the thread, MCC clears the context and generates a `trace_id`; otherwise the new scope inherits the existing one. MCC sets `scope_depth`, `parent_scope` and `scope_chain`.
3. On exit, `shouldCapture('E')` runs inside `AbstractSensor.executeSafely`, which consults the thread-local `SensorGuard` so sensors do not report the agent's own work, and checks the `jvmxray.agent.sensor.process.captures` flags.
4. The interceptor builds a `Map<String,String>` and calls `LogProxy.logMessage`. `LogProxy` adds `caller` (first stack frame outside `java.`, `javax.`, `sun.`, `jdk.`, `net.bytebuddy` and `org.jvmxray`) and merges MCC fields without overwriting sensor fields.
5. `AgentLogger.logEvent` adds `AID` and `CID` from `agent.properties` and logs the map, formatted as `key=value, key=value`, on the logger named after the sensor's namespace.
6. Logback applies the level and appenders configured for that namespace.
7. `MCCScope.exit("Process")` pops the scope in a `finally` block. When the last scope on the thread exits, MCC removes the thread's context, which keeps pooled threads from leaking correlation data into the next request.

Correlation across nested sensors on the same thread:

```text
trace_id=ABC, scope_chain=HTTP,             scope_depth=1, parent_scope=none
trace_id=ABC, scope_chain=HTTP>SQL,         scope_depth=2, parent_scope=HTTP
trace_id=ABC, scope_chain=HTTP>SQL>FileIO,  scope_depth=3, parent_scope=SQL
```

Correlation is per thread. Work handed to another thread starts a new `trace_id` unless code calls `MCC.wrap(...)` or `MCC.captureContext()`/`restoreContext()`. MCC also runs a defensive TTL cleanup (`-Dorg.jvmxray.agent.mcc.ttl.seconds`, default 300) for scopes a buggy sensor never closed; the `mcc_ttl_cleanups` counter in monitor events should stay at 0.

## Sensors

Each sensor is one class under `org.jvmxray.agent.sensor`, registered in `agent.properties` by a `jvmxray.sensor.<suffix>` line. The **State** column comes from a probe program run on JDK 25 (2026-12-01) that exercised each sensor's targets with the agent attached. "Breaks app" means the instrumented JDK method threw `IllegalAccessError` into the application ([Known gaps](#known-gaps)); "not exercised" means the probe did not reach the target. The list below the table gives each sensor's instrumented methods, namespaces and state details.

| Suffix | Watches | Fields worth alerting on | State |
|---|---|---|---|
| `fileio` | File create, read, write, delete, copy, move, symlink, permission and owner changes | `is_sensitive`, `world_writable`, `new_permissions`, `new_owner`, `target_path`, `bytes_written` | Works |
| `process` | Process starts | `command`, `args`, `working_dir`, `caller` | Works |
| `serialization` | Java serialization; Jackson, Gson and XStream deserialization | `dangerous_class`, `deserialized_class`, `polymorphic_deserialization`, `dangerous_class_reference`, `xxe_risk`, `risk_level` | Partly works |
| `configuration` | System properties, environment variables, properties files, preferences | `critical_security_modification`, `sensitive_property_modification`, `credential_env_access`, `bulk_env_access` | Works; noisy |
| `uncaughtexception` | Uncaught exceptions | `exception_type`, `exception_location`, `stack_trace`, `incident_id` | Works |
| `http` | Servlet requests and responses | `path_traversal_attempt`, `sql_injection_pattern`, `xss_pattern`, `command_injection_pattern`, `suspicious_user_agent`, `security_headers_missing` | Not exercised |
| `lib` | JARs on the classpath and loaded later | `jar_path`, `sha256`, `groupId`, `artifactId`, `version`, `load_type` | Works |
| `appinit` | Startup context | `process_command`, `user_name`, `is_redacted` | Works |
| `monitor` | JVM and agent health | `agent_health_status`, `LogDiscardCount`, `mcc_ttl_cleanups` | Works |
| `socket` | Socket connect, bind, accept, close | `dst`, `is_private_ip`, `ssl_protocol_deprecated`, `ssl_cipher_weak`, `ssl_certificate_expired` | **Breaks app** |
| `crypto` | Ciphers, digests, keystores, SSL cipher suites | `algorithm`, `weak_algorithm`, `weak_key_length`, `risk_level` | **Breaks app** |
| `sql` | JDBC prepared statements | `sql_text`, `is_parameterized`, `sql_operation_type`, `db_user`, `error_message` | **Breaks app** |
| `script` | Script engine lookup, evaluation, compilation | `suspicious_patterns`, `script_snippet`, `script_hash` | **Breaks app** |
| `api` | Outbound `HttpClient` requests | `request_uri`, `request_host`, `uses_tls`, `response_status` | Not exercised |
| `auth` | Sessions, JAAS and Spring Security logins | `auth_action`, `auth_mechanism`, `auth_success`, `principal_name` | Not exercised |
| `reflection` | Reflective class loading, invocation and field access | `command_execution`, `credential_access`, `security_manager_modification`, `suspicious_class` | Not registered |
| `data` | `InputStream` reads | `bytes_transferred` | Logger `OFF` |
| `memory` | Nothing | none | Inert |
| `thread` | Nothing | none | Inert |

Instrumented methods, event namespaces (after `org.jvmxray.events.`) and state details for each sensor:

- **`fileio`** → `io.fileio`. `File.delete`, `createNewFile`, `renameTo`; `Files.createFile`, `write`, `readString`, `readAllBytes`, `delete`, `copy`, `move`, `createSymbolicLink`, `setPosixFilePermissions`, `setOwner`; `FileInputStream` and `FileOutputStream` open, read, write, close. `is_sensitive` means the path matches `jvmxray.io.monitor.patterns`; `target_path` is set for symlinks.
- **`process`** → `system.process`. `ProcessBuilder.start()` and the six `Runtime.exec` overloads. One `Runtime.exec` can log several events, since `exec` delegates to `ProcessBuilder.start`.
- **`serialization`** → `serialization.deserialize`, `.resolve`, `.serialize`, `.json`, `.gson`, `.xml`. `ObjectInputStream.readObject` and `resolveClass`, `ObjectOutputStream.writeObject`; Jackson `ObjectMapper.readValue(String, Class)`; Gson `Gson.fromJson(String, Class)`; XStream `XStream.fromXML(String)`. `dangerous_class` names known gadget classes. Java serialization works. Gson fails to transform (`Advice$Thrown` error in `agent-PLATFORM.log`). Jackson and XStream were not exercised.
- **`configuration`** → `config.property`, `.environment`, `.file`, `.preferences`. `System.getProperty`, `setProperty`, `getenv`; `Properties.load`, `loadFromXML`, `store`; `Preferences.get`, `put`. `critical_security_modification` means `java.security.manager` or `java.security.policy` was set. Noisy: every property and variable read at startup is logged.
- **`uncaughtexception`** → `system.uncaughtexception`. `Thread.dispatchUncaughtException`. Events also carry JVM memory and thread state.
- **`http`** → `http.request`, `http.response`. `HttpServlet.service(request, response)` for the servlet API found at startup: Jakarta, then javax, then Spring `DispatcherServlet`. All headers are logged at `DEBUG`. Transforms `javax.servlet.http.HttpServlet`; not exercised in a servlet container. See [What to capture](#what-to-capture) for Jakarta.
- **`lib`** → `system.lib`. Standalone: classpath JARs at startup, then new JARs every 60 s. `load_type` is `static` or `dynamic`.
- **`appinit`** → `system.settings`. Standalone, once at startup: JVM, OS, process, user, environment and system properties. Values of secret-looking names are masked.
- **`monitor`** → `monitor`. Standalone, every 60 s: heap, threads, GC, deadlocks, agent health.
- **`socket`** → `net.socket.connect`, `.bind`, `.accept`, `.close`. `Socket.connect(SocketAddress, int)`, `Socket.close()`, `ServerSocket.bind(SocketAddress, int)`, `ServerSocket.accept()`. Breaks the application on `Socket.connect`.
- **`crypto`** → `crypto.cipher`, `.cipher_init`, `.digest`, `.keystore`, `.ssl`. `Cipher.getInstance(String)`, `Cipher.init(int, Key)`, `MessageDigest.getInstance(String)`, `KeyStore.load(InputStream, char[])`, `SSLSocket.setEnabledCipherSuites`. Breaks the application on `KeyStore.load`, so every TLS connection fails. `Cipher` and `MessageDigest` events are produced.
- **`sql`** → `sql.query`. `execute`, `executeQuery`, `executeUpdate`, `executeBatch` on every `PreparedStatement` implementation; `Connection.prepareStatement`; `Statement.close`. Breaks the application on `PreparedStatement.executeQuery`.
- **`script`** → `script.execution`. `ScriptEngineManager.getEngineByName` and `getEngineByExtension`; `ScriptEngine.eval`; `Compilable.compile`. `suspicious_patterns` flags content such as `Runtime.exec`, `ProcessBuilder` and `Class.forName`. Breaks the application on `ScriptEngineManager.getEngineByName`.
- **`api`** → `api.call`. `java.net.http.HttpClient.send`. Not exercised; its advice calls a private helper, the same defect as `socket`.
- **`auth`** → `auth.session`. `javax.servlet.http.HttpSession` attribute and invalidate calls, JAAS `LoginContext.login()`, Spring Security `AuthenticationManager.authenticate`, `Principal.getName()`. Not exercised; two interceptors call private helpers, the same defect as `socket`.
- **`reflection`** → `reflection.*`. `Class.forName`, `Method.invoke`, `Constructor.newInstance`, `Field.get`, `set`, `setAccessible`, `AccessibleObject.setAccessible`. Not registered by default; not exercised.
- **`data`** → `data.transfer`. `InputStream.read(byte[])`. The logger is `OFF` in the shipped configurations.
- **`memory`**, **`thread`** → no events. `configure()` returns no transforms (recursive-logging issue).

The Maven build does not catch the breaking sensors: its Turtle workload never calls `Socket.connect`, `KeyStore.load`, a JDBC statement or a script engine under the agent. `API`, `AUTH`, `HTTP`, `NET`, `SCRIPT` and `SQL` logs are empty after every build ([java-upgrade.md](java-upgrade.md), step 4).

### Turning sensors on and off

Three independent switches, from coarse to fine:

| Switch | Where | Effect |
|---|---|---|
| `jvmxray.sensor.<suffix>=<class>` | `agent.properties` | Present: the sensor loads and instruments its targets. Absent or commented out with `#`: nothing is loaded and there is no overhead. Needs a restart. |
| `jvmxray.agent.sensor.<x>.enabled=false` | `agent.properties` | Sensor loads but `configure()` returns no transforms. Read by `api`, `auth`, `configuration`, `crypto`, `data`, `reflection`, `script`, `serialization` and `thread` only. Needs a restart. |
| `<logger name="org.jvmxray.events.<family>" level="..."/>` | `logback.xml` | Instrumentation stays in place; only output changes. `OFF` silences, `INFO` is normal, `DEBUG` adds verbose fields (HTTP headers, full crash state). |

Finer filters: `jvmxray.agent.sensor.fileio.captures` (`C`, `R`, `U`, `D`) and `jvmxray.agent.sensor.process.captures` (`E`) choose operations; `jvmxray.io.monitor.patterns` and `jvmxray.io.ignore.patterns` choose paths. See [`agent.properties`](#agentproperties).

## What to capture

JVMXRay is most useful when you keep the events that are rare in a healthy service and meaningful when they appear. Volume runs the other way: in the quick-start run of `Hello.java`, 110 of 115 events were `system.settings` and `config.property` startup context ([chart](quick-start.md#3-see-events)). In rough order of signal:

| Event | Namespace | Why it matters |
|---|---|---|
| Any process start from a service that has no reason to start one | `system.process` | The usual end of remote code execution. Baseline per service; alert on the first unexpected `command`. |
| Deserialization of a known gadget class | `serialization.*` with `dangerous_class` or `dangerous_class_reference` | Direct evidence of a deserialization exploit attempt. |
| Security-relevant property change | `config.property` with `critical_security_modification=true` | Code setting `java.security.manager` or `java.security.policy` at runtime. |
| JAR loaded after startup | `system.lib` with `load_type=dynamic` | Plugins, downloaded code or an attacker's payload. `sha256` identifies it. |
| Sensitive file write, permission or owner change | `io.fileio` with `is_sensitive=true`, `world_writable=true`, `new_owner` | Credential theft, persistence, tampering. |
| Script evaluation with dangerous content | `script.execution` with `suspicious_patterns` | Expression and template injection that reaches a script engine. Needs the `script` fix. |
| Weak algorithms and protocols | `crypto.*` with `weak_algorithm`, `weak_key_length`; `net.socket.connect` with `ssl_protocol_deprecated` | Compliance and migration inventory, with `caller` pointing at the code. Needs the `crypto` and `socket` fixes. |
| Request-level attack patterns | `http.request` with `path_traversal_attempt`, `sql_injection_pattern`, `command_injection_pattern` | Correlate with the deeper events on the same `trace_id`. |

### Third-party libraries the sensors know about

Most targets are JDK classes, which every application uses. Sensors also name these third-party classes:

| Library | Class and method | Sensor |
|---|---|---|
| Jackson | `com.fasterxml.jackson.databind.ObjectMapper.readValue(String, Class)` | `serialization` |
| Gson | `com.google.gson.Gson.fromJson(String, Class)` | `serialization` (fails to transform today) |
| XStream | `com.thoughtworks.xstream.XStream.fromXML(String)` | `serialization` |
| Servlet API | `jakarta.servlet.http.HttpServlet` or `javax.servlet.http.HttpServlet`, `service(request, response)` | `http` |
| Spring MVC | `org.springframework.web.servlet.DispatcherServlet` (fallback when no full servlet API is found) | `http` |
| Spring Security | `org.springframework.security.authentication.AuthenticationManager.authenticate` | `auth` |
| Any JDBC driver | Every class implementing `java.sql.PreparedStatement`, `Connection` or `Statement` | `sql` |

The `serialization` sensor flags 31 gadget classes by name (`SerializationUtils`), among them Commons Collections `InvokerTransformer` and `ChainedTransformer`, `TemplatesImpl`, `JdbcRowSetImpl`, Spring `ObjectFactory`, Commons BeanUtils `BeanComparator`, Groovy `MethodClosure`, C3P0 `WrapperConnectionPoolDataSource` and `BadAttributeValueExpException`. The `lib` sensor covers every library indirectly: its `groupId`, `artifactId`, `version` and `sha256` fields are a runtime inventory you can match against vulnerability advisories.

**How library classes are found.** A sensor resolves a third-party class once, at startup, with `Class.forName` through the agent's classloader, whose parent is the system classloader. If the class does not resolve, the sensor skips that target silently. Two consequences:

- The agent JAR bundles the `javax.servlet` API, Jackson and Gson, so those always resolve. XStream, Spring and Jakarta resolve only when they are on the JVM classpath at startup.
- The HTTP sensor tries Jakarta first. In a Spring Boot fat JAR or an application server, Jakarta lives in the application's own classloader and is not visible at startup, so the sensor falls back to the bundled `javax` API. Jakarta applications (Spring Boot 3, Tomcat 10 and later) then produce no HTTP events.
<!-- TODO: verify HTTP and serialization events in a real servlet container and a Spring Boot fat JAR. -->

### Gaps worth a custom sensor

These are common security-relevant calls no sensor covers today. Each is a candidate for [writing a sensor](#extending-jvmxray-writing-a-sensor):

- JNDI lookups (`javax.naming.InitialContext.lookup`), the Log4Shell path.
- Outbound connections over NIO (`SocketChannel`), used by `java.net.http.HttpClient`, Netty and most async clients. The `socket` sensor covers only `java.net.Socket`.
- Apache HttpClient and OkHttp requests.
- XML parser configuration (`DocumentBuilderFactory`, `SAXParserFactory`) for XXE exposure.
- Jakarta `HttpSession` (the `auth` sensor names only `javax.servlet.http.HttpSession`).

## Key distinctions

**Injectable vs standalone sensors.** Injectable sensors (`InjectableSensor`) observe specific methods and fire when application code calls them: HTTP, file I/O, sockets, SQL, process, crypto, serialization, configuration, authentication, script, API call, reflection, uncaught exception, data transfer, memory, thread. Standalone sensors (`Sensor` only) observe the JVM from outside and run on their own schedule: `MonitorSensor` (every 60 s), `LibSensor` (classpath at start, then polling for new JARs), `AppInitSensor` (once at start). Injectable events carry a meaningful `caller`; standalone events usually show `caller=unknown:0`.

**Loading vs emitting.** A `jvmxray.sensor.<suffix>` line in `agent.properties` loads the sensor and instruments its targets, which costs CPU whether or not anything is logged. The logger level in `logback.xml` decides whether its events are written. To remove a sensor's overhead, remove its property line; to silence it, set its logger to `OFF`.

**Relocated vs unrelocated Logback.** Inside the agent JAR, Logback is `agent.shadow.logback.*`. Configuration for the agent's context must use those names (JVMXRay's own appenders, such as `org.jvmxray.agent.log.appender.ShadedSQLiteAppender`, keep their names). The application's own Logback, if any, is untouched and configured separately.

**Static vs dynamic JARs.** `LibSensor` reports each classpath JAR once at startup (`load_type=static`) and then polls loaded classes for JARs it has not seen (`load_type=dynamic`). Polling defaults to 60 s; change it with the agent argument `lib.interval=<seconds>`. A JAR loaded and unloaded between polls is not reported.

**Production vs test home.** `-Djvmxray.home` is for real deployments and adds a `jvmxray/` level. `-Djvmxray.test.home` is what the Maven build uses: no extra level, and `logback.xml` is overwritten on every start.

## Packages

All source is under `src/main/java/org/jvmxray/`. One Maven module produces both JARs.

| Package | Role |
|---|---|
| `agent.bootstrap` | `AgentBootstrap`, the manifest `Premain-Class`; creates the isolated classloader. |
| `agent.bin` | `jvmxrayagent`, the real agent: sensor loading, bootstrap injection, Byte Buddy installation, shutdown. |
| `agent.init` | `AgentInitializer`: home directories, default resources, `agent.properties`, isolated Logback context. |
| `agent.proxy` | `LogProxy` (entry point for sensor code), `AgentLogger` (writes to Logback), `ManagementProxy` (JMX data for crash reports). |
| `agent.sensor` | Sensor contracts: `Sensor`, `InjectableSensor`, `AbstractSensor`, `Transform`, `MethodSpec`. |
| `agent.sensor.<family>` | One package per sensor family (`api`, `auth`, `configuration`, `crypto`, `data`, `http`, `io`, `memory`, `monitor`, `net`, `reflection`, `script`, `serialization`, `sql`, `system`, `thread`, `uncaughtexception`), each with a `*Sensor`, its `*Interceptor` advice classes and helpers. |
| `agent.guard` | `SensorGuard`, the thread-local re-entrancy guard. |
| `agent.util`, `agent.util.sensor` | `SensorUtils` (loading, bootstrap injection), `ModuleOpener`, `StatsRegistry`, `JarMetadataExtractor`, `ServletDetector`, `RequestContextHolder`. |
| `agent.log.appender` | `ShadedSQLiteAppender`, a Logback appender that writes `STAGE0_EVENT` rows to SQLite from inside the agent. |
| `platform.shared.util` | `MCC` and `MCCScope` (correlation context), `GUID`. Injected into the bootstrap loader. |
| `platform.shared.property` | `PropertyBase`, `AgentProperties`, `ComponentProperties`: comment-preserving properties files. |
| `platform.shared.init` | `ComponentInitializer`, `CommonInitializer`: home setup for the non-agent tools and tests. |
| `platform.shared.schema` | Database schemas (`SQLiteSchema`, `MySQLSchema`, `CassandraSchema`), `EventParser`, `EventPromoter`. |
| `platform.shared.log.logback` | Appenders for the common side (`SQLiteAppender`, `CassandraAppender`) and codec helpers. |
| `platform.shared.bin` | CLI tools: `SchemaManager`, `EventPromoterCli`, `VersionTool`, `GuidGenerator`. |
| `platform.shared.test` | `TurtleTestExecutor`, which launches the Turtle program under the agent for integration tests. |

Tests are under `src/test/java/org/jvmxray/shared/integration/`: `TurtleTest.java` (Failsafe entry point) and `turtle/TurtleIntegrationTest.java` (the workload).

## Important classes

| Class | Why it matters |
|---|---|
| `org.jvmxray.agent.bootstrap.AgentBootstrap` | JVM entry point. Loads `jvmxrayagent` in its own `URLClassLoader` and delegates to `start`. |
| `org.jvmxray.agent.bin.jvmxrayagent` | Orchestrates startup (see the sequence above). Holds the single Byte Buddy `AgentBuilder` and its ignore list. |
| `org.jvmxray.agent.init.AgentInitializer` | Singleton that resolves the home directory, writes default `logback.xml` and `agent.properties`, and builds the `JVMXRayAgent-Isolated` `LoggerContext`. Sensors read configuration through `AgentInitializer.getInstance().getProperties()`. |
| `org.jvmxray.agent.util.sensor.SensorUtils` | `loadSensors` reads `jvmxray.sensor.*` and instantiates each class with its `(String suffix)` constructor. `injectClasses` pushes bytecode into the bootstrap loader. |
| `org.jvmxray.agent.sensor.Sensor` / `InjectableSensor` | The contracts: `getIdentity`, `getDisplayName`, `initialize`, `shutdown`; plus `inject` and `configure` for injectable sensors. |
| `org.jvmxray.agent.sensor.AbstractSensor` | Base class; supplies `executeSafely(BooleanSupplier)`, which wraps work in `SensorGuard`. |
| `org.jvmxray.agent.sensor.Transform`, `MethodSpec` | `new Transform(targetClass, interceptorClass, new MethodSpec("name", paramTypes...))`. An empty parameter list matches only the zero-argument overload. |
| `org.jvmxray.agent.proxy.LogProxy` | The only logging API sensors use. Adds `caller` and MCC context; `logPlatformError` sends sensor failures to `org.jvmxray.agent.platform`. |
| `org.jvmxray.agent.proxy.AgentLogger` | Adds `AID`/`CID`, formats the map and writes to the namespace logger. Has `BUFFERED`, `SYSTEM` and `LOGBACK` modes; `LOGBACK` is hard-coded. |
| `org.jvmxray.platform.shared.util.MCC` | Thread-local correlation context, scope stack, TTL cleanup, `wrap` helpers for executors. |
| `org.jvmxray.platform.shared.util.MCCScope` | Reflection-based `enter`/`exit` facade that advice code calls. |
| `org.jvmxray.agent.guard.SensorGuard` | Thread-local flag that stops a sensor from reporting activity caused by another sensor. |
| `org.jvmxray.agent.util.ModuleOpener` | Uses `Instrumentation.redefineModule` so sensors can reflect into JDK and framework modules without `--add-opens`. |
| `org.jvmxray.agent.log.appender.ShadedSQLiteAppender` | Async, batched SQLite writer for the agent context; creates `STAGE0_EVENT` if missing. |

## Command-line and configuration reference

### JVM options

| Option | Effect | Default |
|---|---|---|
| `-javaagent:<path>/jvmxray-0.0.1-agent.jar[=<args>]` | Attaches the agent. `<args>` is a comma-separated string passed to every sensor's `initialize`. | — |
| `-Djvmxray.home=<dir>` | Deployment home. Files go under `<dir>/jvmxray/agent/{config,logs}`. | `${project.basedir or user.dir}/.jvmxray` |
| `-Djvmxray.test.home=<dir>` | Test home, used by the Maven build. Files go under `<dir>/agent/`; `logback.xml` is rewritten each start. Mutually exclusive with `jvmxray.home`. | unset |
| `-Djvmxray.agent.logs=<dir>` | Overrides the log directory (exposed to `logback.xml` as `${jvmxray.agent.logs}`). | `<home>/agent/logs` |
| `-Djvmxray.agent.config=<dir>` | Overrides the directory searched for `logback.xml` (exposed as `${jvmxray.agent.config}`). `agent.properties` is still read from `<home>/agent/config`. | `<home>/agent/config` |
| `-Dlogback.agent.configurationFile=<file>` | Uses this file instead of `config/logback.xml` for the agent's Logback context. | unset |
| `-Dorg.jvmxray.agent.mcc.ttl.seconds=<n>` | Idle time after which MCC force-cleans a thread's leaked scope. | `300` |
| `-Dnet.bytebuddy.experimental=true` | Byte Buddy option for a JDK newer than Byte Buddy supports. Stopgap only; see [java-upgrade.md](java-upgrade.md). | unset |

Agent arguments: only `lib.interval=<seconds>` (the `LibSensor` polling interval) is parsed today.

```bash
java -javaagent:target/jvmxray-0.0.1-agent.jar=lib.interval=30 -Djvmxray.home=/opt/jvmxray -jar app.jar
```

### `agent.properties`

Location: `<home>/jvmxray/agent/config/agent.properties` (production) or `<test.home>/agent/config/agent.properties`. Created with defaults on first start; never overwritten afterwards. Lines are limited to 1024 characters and the file to 1 MB.

| Key | Meaning | Default written on first start |
|---|---|---|
| `AID` | Agent instance ID on every event. Set one per host, container or service instance. | random UUID |
| `CID` | Configuration/environment ID on every event. | `unit-test` |
| `jvmxray.sensor.<suffix>=<fqcn>` | Registers a sensor. The suffix becomes its display name. Comment out (`#`) to unload. | 18 sensors; `reflection` commented out |
| `jvmxray.agent.sensor.fileio.captures` | File operations to report: `C`reate, `R`ead, `U`pdate, `D`elete. | `CUD` |
| `jvmxray.io.threshold.bytes.read` / `.write` | Minimum bytes before an ordinary file's aggregate read/write stats are logged. | `10485760` (read by the interceptor when absent) |
| `jvmxray.io.monitor.patterns` | Regex for sensitive paths that are always logged. | `(?i).*(password\|credential\|secret\|token\|key\|auth\|private).*` |
| `jvmxray.io.ignore.patterns` | Regex for paths never logged (temp, cache, swap). | see `FileIOInterceptor` |
| `jvmxray.agent.sensor.process.captures` | Process operations to report (`E` = execute). | `E` (read by the interceptor when absent) |
| `monitor.interval` | Written by default but not read; `MonitorSensor` uses a fixed 60 s. | `60000` |
| `org.jvmxray.agent.logproxy.buffer.size`, `.flush.interval`, `.overflow.strategy` | Buffer settings for `AgentLogger`'s `BUFFERED` mode. No effect while the mode is hard-coded to `LOGBACK`. | `10000`, `10`, `wait` |
| `log.message.encoding` | Written by default; not read by current code. | `true` |

Default sensor registry (suffix → class, all under `org.jvmxray.agent.sensor`):

| Suffix | Class | Event namespace(s) | Kind |
|---|---|---|---|
| `http` | `http.HttpSensor` | `org.jvmxray.events.http.request`, `.response` | injectable |
| `fileio` | `io.FileIOSensor` | `org.jvmxray.events.io.fileio` | injectable |
| `sql` | `sql.SQLSensor` | `org.jvmxray.events.sql.query` | injectable |
| `socket` | `net.SocketSensor` | `org.jvmxray.events.net.socket.{bind,connect,accept,close}` | injectable |
| `api` | `api.APICallSensor` | `org.jvmxray.events.api.*` | injectable |
| `process` | `system.ProcessSensor` | `org.jvmxray.events.system.process` | injectable |
| `crypto` | `crypto.CryptoSensor` | `org.jvmxray.events.crypto.*` | injectable |
| `serialization` | `serialization.SerializationSensor` | `org.jvmxray.events.serialization.*` | injectable |
| `configuration` | `configuration.ConfigurationSensor` | `org.jvmxray.events.config.*` | injectable |
| `auth` | `auth.AuthenticationSensor` | `org.jvmxray.events.auth.*` | injectable |
| `script` | `script.ScriptEngineSensor` | `org.jvmxray.events.script.*` | injectable |
| `uncaughtexception` | `uncaughtexception.UncaughtExceptionSensor` | `org.jvmxray.events.system.uncaughtexception` | injectable |
| `reflection` | `reflection.ReflectionSensor` | `org.jvmxray.events.reflection.*` | injectable, commented out |
| `data` | `data.DataTransferSensor` | `org.jvmxray.events.data.*` | injectable, logger `OFF` in shipped configs |
| `memory` | `memory.MemorySensor` | `org.jvmxray.events.memory` | injectable, instruments nothing (recursive-logging issue) |
| `thread` | `thread.ThreadSensor` | `org.jvmxray.events.thread` | injectable, instruments nothing (recursive-logging issue) |
| `monitor` | `monitor.MonitorSensor` | `org.jvmxray.events.monitor` | standalone, every 60 s |
| `lib` | `system.LibSensor` | `org.jvmxray.events.system.lib` | standalone |
| `appinit` | `system.AppInitSensor` | `org.jvmxray.events.system.settings` | standalone, once |

When trimming the registry, keep `fileio`. `FileIOSensor` is the only sensor that injects `AbstractSensor` and `SensorGuard` into the bootstrap loader, and interceptors that call `AbstractSensor.executeSafely` (the process sensor, for one) record nothing without it. A registry of only `crypto` and `process` produced crypto events and no process events; adding `fileio` restored them.

### Command-line tools

All tools run from the shaded agent JAR, which contains their dependencies.

```bash
J=target/jvmxray-0.0.1-agent.jar
```

**`SchemaManager`** creates, validates or drops the event tables.

```bash
java -cp $J org.jvmxray.platform.shared.bin.SchemaManager --create-schema \
     --database-type sqlite --connection-url jdbc:sqlite:/opt/jvmxray/jvmxray/agent/data/jvmxray-events.db
```

| Option | Meaning |
|---|---|
| `--create-schema`, `--validate-schema`, `--drop-schema` | Action. `--drop-schema` destroys data. |
| `--database-type <cassandra\|mysql\|sqlite>` | Required. |
| `--connection-url <url>` | JDBC URL for MySQL and SQLite. |
| `--host`, `--port`, `--datacenter`, `--replication` | Cassandra connection and keyspace replication (default 1). |
| `--username`, `--password`, `--database-name` | Credentials; database or keyspace name. |
| `--help` | Usage with examples. |

**`EventPromoterCli`** copies `STAGE0_EVENT` rows into `STAGE1_EVENT` and splits their JSON `KEYPAIRS` into one `STAGE1_EVENT_KEYPAIR` row per field. It takes one optional argument, a SQLite path or `jdbc:sqlite:` URL; without one it searches `<home>/agent/data/jvmxray-events.db`, then the test database. The STAGE1 tables must exist: run `SchemaManager --create-schema` first.

```bash
java -cp $J org.jvmxray.platform.shared.bin.EventPromoterCli /opt/jvmxray/jvmxray/agent/data/jvmxray-events.db
```

`scripts/etl-stage0-to-stage1.sh [db]` runs the same class from a source checkout (it builds the classpath with Maven).

**`VersionTool`** prints the build metadata of a JAR (version, git commit, build time, agent manifest entries).

```bash
java -cp $J org.jvmxray.platform.shared.bin.VersionTool --target $J
```

**`GuidGenerator`** prints identifiers for `AID` values or new sensor identities: `-s/--standard` (default, uppercase RFC 4122), `-c/--compact` (Base36), `-r/--short` (8 characters), `-n/--count <n>`, `-h/--help`.

```bash
java -cp $J org.jvmxray.platform.shared.bin.GuidGenerator
```

**`TurtleIntegrationTest`** (test classpath) is the workload the build runs under the agent: `-d/--duration <seconds>` (default 30), `-i/--intensity low|medium|high` (default `medium`), `-v/--verbose`, `-help`. `TurtleTest` runs it for 1 second at `medium`.

## Event format

An event is one Logback logging event:

- **Logger name** = sensor namespace, such as `org.jvmxray.events.system.process`. Route and filter on it.
- **Level** = the sensor's choice, mostly `INFO`; some sensors add fields only when the logger is at `DEBUG` (HTTP headers, full crash diagnostics), and SQL and script failures use `ERROR`.
- **Message** = the sensor's fields as `key=value` pairs joined by `", "`, in no fixed order.

Fields present on most events:

| Field | Source | Example |
|---|---|---|
| `AID`, `CID` | `agent.properties` via `AgentLogger` | `AID=payments-api-01`, `CID=production` |
| `caller` | `LogProxy` stack walk | `com.example.OrderService:127`, or `unknown:0` |
| `trace_id`, `scope_chain`, `parent_scope`, `scope_depth` | `MCC` | `scope_chain=HTTP>SQL` |
| `operation`, `status`, `risk_level`, ... | the sensor | see [Sensors](#sensors) |

Values are not escaped. A value can contain `", "` (command lines, class paths), so a naive split on commas can mis-parse long fields. Parse known keys explicitly when accuracy matters, or use the SQLite path, which stores fields as JSON.

## Logback configurations

Every example below uses relocated class names (`agent.shadow.logback.*`) and was loaded by the agent on JDK 25 unless marked otherwise. Use one by copying it to `<home>/jvmxray/agent/config/logback.xml` before first start, or point to it with `-Dlogback.agent.configurationFile=/path/to/file.xml`. `${jvmxray.agent.logs}` and `${jvmxray.agent.config}` are set by the agent.

When a configuration seems to do nothing, add `debug="true"` to `<configuration>`; Logback then prints its status, including class-not-found and appender errors, to the console.

### Developer console

Events on stderr while you run an app or tests locally. Startup noise (every property and environment variable read) is switched off.

```xml
<configuration>
  <appender name="CONSOLE" class="agent.shadow.logback.core.ConsoleAppender">
    <target>System.err</target>
    <encoder>
      <pattern>[jvmxray] %-5level %logger{0}: %msg%n</pattern>
    </encoder>
  </appender>

  <!-- All sensor events at INFO; DEBUG adds verbose fields (HTTP headers, crash dumps). -->
  <logger name="org.jvmxray.events" level="INFO" additivity="false">
    <appender-ref ref="CONSOLE" />
  </logger>
  <!-- Too noisy for a terminal: every System.getProperty() and env var at startup. -->
  <logger name="org.jvmxray.events.config" level="OFF" />
  <logger name="org.jvmxray.events.system.settings" level="OFF" />
  <logger name="org.jvmxray.events.data" level="OFF" />

  <!-- Agent's own diagnostics: errors only. -->
  <logger name="org.jvmxray" level="ERROR" additivity="false">
    <appender-ref ref="CONSOLE" />
  </logger>
  <root level="OFF" />
</configuration>
```

Output:

```text
[jvmxray] INFO  digest: trace_id=bsx8745bbvmkw18ivhihs65c6, digest_class=..., weak_algorithm=true, scope_depth=1, risk_level=CRITICAL, caller=Hello:8, ...
[jvmxray] INFO  process: args=hi, caller=Hello:10, trace_id=30owa37uxs2iq0cvv34w7kw64, execution_time_ms=6, ..., command=echo, scope_chain=Process, status=started, ...
```

### SQLite for ad hoc SQL (testing)

Writes every event into a local database you can query with `sqlite3`. `ShadedSQLiteAppender` creates `STAGE0_EVENT` on first use and stores each event's fields as JSON in `KEYPAIRS`.

```xml
<configuration>
  <appender name="DATABASE" class="org.jvmxray.agent.log.appender.ShadedSQLiteAppender">
    <databasePath>${jvmxray.agent.logs}/../data/jvmxray-events.db</databasePath>
    <batchSize>50</batchSize>
    <flushIntervalMs>2000</flushIntervalMs>
    <queueSize>5000</queueSize>
  </appender>
  <logger name="org.jvmxray.events" level="INFO" additivity="false">
    <appender-ref ref="DATABASE" />
  </logger>
  <logger name="org.jvmxray.events.data" level="OFF" />
  <root level="OFF" />
</configuration>
```

```bash
DB=/opt/jvmxray/jvmxray/agent/data/jvmxray-events.db
sqlite3 $DB "SELECT NAMESPACE, COUNT(*) FROM STAGE0_EVENT GROUP BY NAMESPACE ORDER BY 2 DESC;"
sqlite3 $DB "SELECT json_extract(KEYPAIRS,'$.algorithm'), json_extract(KEYPAIRS,'$.caller')
             FROM STAGE0_EVENT WHERE json_extract(KEYPAIRS,'$.weak_algorithm')='true';"
```

For one row per field, create the full schema and promote (see [Command-line tools](#command-line-tools)):

```bash
java -cp $J org.jvmxray.platform.shared.bin.SchemaManager --create-schema --database-type sqlite --connection-url jdbc:sqlite:$DB
java -cp $J org.jvmxray.platform.shared.bin.EventPromoterCli $DB
```

Expect HikariCP to print its configuration at `DEBUG` on the console when this appender starts.

### JSON lines for log shippers (deployment)

One JSON object per line, compressed daily and size-capped, written through an `AsyncAppender` that never blocks application threads. This is the simplest robust way into Elastic, OpenSearch, Splunk, Datadog or Loki: let the host's log shipper tail the file.

```xml
<configuration>
  <property name="LOG_HOME" value="${jvmxray.agent.logs}" />
  <appender name="JSON" class="agent.shadow.logback.core.rolling.RollingFileAppender">
    <file>${LOG_HOME}/jvmxray-events.jsonl</file>
    <rollingPolicy class="agent.shadow.logback.core.rolling.SizeAndTimeBasedRollingPolicy">
      <fileNamePattern>${LOG_HOME}/jvmxray-events.%d{yyyy-MM-dd}.%i.jsonl.gz</fileNamePattern>
      <maxFileSize>100MB</maxFileSize>
      <maxHistory>7</maxHistory>
      <totalSizeCap>2GB</totalSizeCap>
    </rollingPolicy>
    <encoder class="agent.shadow.logback.classic.encoder.JsonEncoder">
      <withMDC>false</withMDC>
      <withArguments>false</withArguments>
      <withContext>false</withContext>
    </encoder>
  </appender>
  <appender name="ASYNC_JSON" class="agent.shadow.logback.classic.AsyncAppender">
    <queueSize>8192</queueSize>
    <discardingThreshold>0</discardingThreshold>
    <neverBlock>true</neverBlock>
    <appender-ref ref="JSON" />
  </appender>
  <logger name="org.jvmxray.events" level="INFO" additivity="false">
    <appender-ref ref="ASYNC_JSON" />
  </logger>
  <logger name="org.jvmxray.events.data" level="OFF" />
  <root level="OFF" />
</configuration>
```

A line looks like this (trimmed); the sensor fields are inside `message`:

```json
{"sequenceNumber":0,"timestamp":1796139414588,"nanoseconds":588453000,"level":"INFO","threadName":"jvmxray.monitor-1","loggerName":"org.jvmxray.events.monitor","message":"GCCount=0, ThreadNew=0, ..., AID=D59C2DDC-..., CID=unit-test, agent_health_status=healthy, ..."}
```

`neverBlock=true` trades completeness for latency: under a burst that fills the queue, events are dropped rather than slowing the application. Set it to `false` where losing events is worse than slowing requests.

### Everything plus a watch file

Keeps a complete daily log and copies high-signal namespaces (process launches, deserialization, script evaluation, crypto) to a short file that is easy to tail or alert on. Child loggers keep `additivity="true"`, so their events also reach the parent's `ALL` appender.

```xml
<configuration>
  <property name="LOG_HOME" value="${jvmxray.agent.logs}" />
  <property name="FMT" value="%d{ISO8601} | %-5level | %logger | %msg%n" />

  <appender name="ALL" class="agent.shadow.logback.core.rolling.RollingFileAppender">
    <file>${LOG_HOME}/jvmxray-all.log</file>
    <rollingPolicy class="agent.shadow.logback.core.rolling.TimeBasedRollingPolicy">
      <fileNamePattern>${LOG_HOME}/jvmxray-all.%d{yyyy-MM-dd}.log.gz</fileNamePattern>
      <maxHistory>14</maxHistory>
    </rollingPolicy>
    <encoder><pattern>${FMT}</pattern></encoder>
  </appender>

  <appender name="WATCH" class="agent.shadow.logback.core.FileAppender">
    <file>${LOG_HOME}/jvmxray-watch.log</file>
    <encoder><pattern>${FMT}</pattern></encoder>
  </appender>

  <logger name="org.jvmxray.events" level="INFO" additivity="false">
    <appender-ref ref="ALL" />
  </logger>
  <logger name="org.jvmxray.events.data" level="OFF" />

  <!-- High-signal namespaces: also copied to the watch file (additivity=true). -->
  <logger name="org.jvmxray.events.system.process" level="INFO"><appender-ref ref="WATCH" /></logger>
  <logger name="org.jvmxray.events.serialization"  level="INFO"><appender-ref ref="WATCH" /></logger>
  <logger name="org.jvmxray.events.script"         level="INFO"><appender-ref ref="WATCH" /></logger>
  <logger name="org.jvmxray.events.crypto"         level="INFO"><appender-ref ref="WATCH" /></logger>

  <logger name="org.jvmxray" level="WARN" additivity="false">
    <appender-ref ref="ALL" />
  </logger>
  <root level="OFF" />
</configuration>
```

### Syslog to a collector (deployment)

Sends events over UDP syslog to rsyslog, syslog-ng or a SIEM's syslog input. Startup inventory is switched off to keep the stream small. The configuration loads cleanly; delivery was not tested because the test sandbox blocks UDP sockets.

```xml
<configuration>
  <appender name="SYSLOG" class="agent.shadow.logback.classic.net.SyslogAppender">
    <syslogHost>syslog.example.internal</syslogHost>
    <port>514</port>
    <facility>AUTH</facility>
    <suffixPattern>jvmxray[%thread]: %logger %msg</suffixPattern>
  </appender>
  <logger name="org.jvmxray.events" level="INFO" additivity="false">
    <appender-ref ref="SYSLOG" />
  </logger>
  <logger name="org.jvmxray.events.config" level="OFF" />
  <logger name="org.jvmxray.events.system.settings" level="OFF" />
  <logger name="org.jvmxray.events.data" level="OFF" />
  <root level="OFF" />
</configuration>
```

UDP syslog is lossy and limits message size; long events (command lines, class paths) can be truncated by the receiver. For anything beyond a pilot, prefer the JSON-lines file with a local shipper.

### The shipped templates

| File | Use |
|---|---|
| `src/main/resources/agent-logback-shaded.xml2` | One rolling file per sensor family plus `agent-PLATFORM.log`. Relocated names; works standalone. Start here. |
| `src/main/resources/agent-logback-production.xml2` | Same layout with unrelocated names and a commented-out `SocketAppender`. This is the file the agent copies by default; it only works when unrelocated Logback is on the application classpath. |
| `src/test/resources/agent-db-logback-test.xml` | What Turtle uses: per-family files plus `ShadedSQLiteAppender`. |

## Integrating with centralized logging

Choose the transport by what your pipeline already runs.

| Pattern | How | Notes |
|---|---|---|
| File + shipper (recommended) | JSON-lines config above; Filebeat, Fluent Bit, Vector, Splunk Universal Forwarder or the Datadog Agent tails the file. | Survives collector outages through the file buffer; no network code inside the monitored JVM. |
| Syslog | `SyslogAppender` to rsyslog/syslog-ng, which forwards to the SIEM. | Fits existing syslog estates. UDP only in this appender. |
| Logback socket | `agent.shadow.logback.classic.net.SocketAppender` or `SSLSocketAppender` to a Logback receiver. | Sends serialized Java objects; only for a Logback-based receiver you control. |
| Third-party appender (Kafka, Logstash TCP, cloud SDKs) | Add the dependency to `pom.xml` and rebuild, so the shade plugin relocates its Logback references into `agent.shadow.logback`. | A third-party appender JAR dropped on the classpath is compiled against `ch.qos.logback` and cannot attach to the agent's relocated context. |

### Parsing the fields

The pipeline receives the sensor fields inside the message text. Split them into structured fields at ingest.

Filebeat input for the JSON-lines file (untested starting point):

```yaml
filebeat.inputs:
  - type: filestream
    id: jvmxray
    paths:
      - /opt/jvmxray/jvmxray/agent/logs/jvmxray-events.jsonl
    parsers:
      - ndjson:
          target: "jvmxray"
```

Elasticsearch ingest processor to expand the key=value message (untested starting point):

```json
{ "kv": { "field": "jvmxray.message", "field_split": ", ", "value_split": "=", "target_field": "jvmxray.event", "ignore_failure": true } }
```

Whatever the tool, index or tag on `loggerName`, `AID`, `CID` and `trace_id` first. They answer which sensor, which instance, which environment and which request chain.

### Fleet hygiene

- Set a unique `AID` per instance and a `CID` per environment before rollout. The default `CID=unit-test` mislabels production data.
- Ship `agent-PLATFORM.log` (or the `org.jvmxray` logger) too, at `WARN` or above. It tells you when a sensor failed to load or a class failed to transform.
- Treat the events as sensitive. They contain file paths, command lines, SQL text, user names, environment variables and system properties. `AppInitSensor` masks values whose names look secret, but redaction is name-based. Apply the same access controls and retention as for application logs, and review before sending events to external AI services.

## Using JVMXRay in the data center

### Rollout patterns

- **VMs and bare metal.** Install the agent JAR and a seeded `config/` directory with configuration management. Add `-Djvmxray.home=... -javaagent:...` to the service's JVM options, or set `JAVA_TOOL_OPTIONS` in the service unit.
- **Containers.** Copy the agent JAR into the image (or mount it), set `JAVA_TOOL_OPTIONS`, and point `jvmxray.home` at a volume. Generate `agent.properties` in the entrypoint so `AID` can carry the pod or container name, since the agent reads `AID` only from that file.
- **Kubernetes.** An init container copies the JAR and configuration into an `emptyDir`; the application container gets `JAVA_TOOL_OPTIONS`; a node-level shipper (Fluent Bit, Vector, Filebeat) collects `jvmxray-events.jsonl` from the volume.
- **Stage it.** Start in a test or staging environment, then canary a few production instances. Compare latency and CPU with and without the agent on your workload before a wide rollout; the project publishes no overhead benchmarks.

### What to do with the events

| Idea | Sensors | How |
|---|---|---|
| Runtime SBOM | `lib` | Every JAR actually loaded, with SHA-256 and Maven coordinates. Answer "which services load `log4j-core` 2.14 right now?" from evidence rather than build manifests, including plugins loaded at runtime. |
| Egress map and firewall policy | `socket`, `api` (both need fixes first; see [Known gaps](#known-gaps)) | Collect `connect` destinations per `AID` for a week, then turn them into network policy or service-mesh allowlists. New destinations after that are worth a look. |
| Crypto inventory | `crypto` (needs a fix first) | Find MD5, SHA-1, DES and short keys with the line of code (`caller`) that uses them. Feeds FIPS, PCI and post-quantum migration plans. |
| Process-spawn baseline | `process` | Most services never start a process. Alert on the first `org.jvmxray.events.system.process` event from a service that has no baseline. |
| Deserialization and script abuse | `serialization`, `script`, `reflection` | `dangerous_class`, `suspicious_patterns` and chains such as `...>Serialization>Reflection>Process` mark likely exploitation. |
| Secrets and config access | `fileio`, `configuration` | `is_sensitive=true` file events and reads of security-relevant system properties show which code touches credentials. |
| Behavioral diff in CI | all | Run integration tests under the agent on every build. Diff the set of outbound hosts, loaded JARs, spawned commands and weak algorithms against the previous release; fail or flag the build on new entries. |
| Incident forensics | all | Pull every event with one `trace_id`, or one `AID` over a time window, to rebuild what an instance did. Keep `jvmxray-*` logs at least as long as access logs. |
| JVM health context | `monitor`, `uncaughtexception` | Heap, threads, GC, deadlocks and crash diagnostics next to the security events from the same instance and minute. |

## Using JVMXRay with Otto

Otto is an AI coding harness: it reads the repository, runs builds and programs through its `Shell` tool (inside a sandbox), loads skills such as `/review` and `/security-review`, and runs sub-agents. Static review says what code might do; JVMXRay says what it did. Together they make reviews evidence-based.

**Evidence-backed security review.** Run the application's tests under the agent with the developer-console or JSON configuration, then ask for a review that uses the events:

```text
/security-review
Then read /opt/jvmxray/jvmxray/agent/logs/jvmxray-events.jsonl from the test run. For each finding,
say whether a JVMXRay event shows that code path executing (match `caller=Class:line`), and list
any HIGH or CRITICAL events that no finding explains.
```

The `caller` field turns an event into a file and line, so Otto can open the code behind `risk_level=CRITICAL, caller=Hello:8` directly.

**Reviewing a change to JVMXRay itself.** This repository's `CLAUDE.md` tells AI assistants that a passing `mvn verify` does not prove instrumentation works and points to the sensor-count procedure in [java-upgrade.md](java-upgrade.md). Otto loads that file, so `/review` of a Byte Buddy or JDK update can be followed by "run the java-upgrade procedure and report the sensor counts". `/goal` keeps Otto working until a condition holds:

```text
/goal CONFIG, CRYPTO, IO and SERIALIZATION logs in target/test-jvmxray/agent/logs are non-empty after mvn clean verify on JDK 17, 21 and 25
```

**Behavioral diff between branches.** Ask Otto to build `master` and a feature branch, run the same workload under the agent for each, and compare the sets of `loggerName`, outbound `dst` values, `jar_path`/`sha256` and `command` values. A new outbound host or a new JAR in a pull request is a review comment that static diff tools miss.

**Soak-test triage.** While a long test runs, `/loop` re-sends a prompt on an interval:

```text
/loop 10m Summarize new events in /opt/jvmxray/jvmxray/agent/logs/jvmxray-watch.log since your last check. Flag new commands, new dangerous classes and new callers.
```

**Large logs.** Hand bulk log analysis to a sub-agent (for example the read-only `Explore` agent) so the main conversation keeps only the summary.

**Seeing the harness itself.** JVMXRay also shows what an AI harness does to a JVM it launches. In this repository's own test run under Otto, `AppInitSensor` recorded the sandbox's injected environment (`HTTPS_PROXY`, `http_proxy`, `OTTO_SANDBOX_ID`). Otto's own egress audit (`OttoLogs` with type `egress`) shows the harness side of the same network activity.

Keep the privacy note above in mind: event logs carry environment variables and paths, and an AI reviewer sends what it reads to its model provider.

## Extending JVMXRay: writing a sensor

Sensors are the extension point. Every shipped sensor extends `AbstractSensor`; injectable ones also implement `InjectableSensor`:

```mermaid
classDiagram
    direction LR
    class Sensor {
        <<interface>>
        +getIdentity() String
        +getDisplayName() String
        +initialize(AgentProperties, String agentArgs, Instrumentation)
        +shutdown()
    }
    class InjectableSensor {
        <<interface>>
        +inject() Class[]
        +configure() Transform[]
    }
    class AbstractSensor {
        <<abstract>>
        #AbstractSensor(String propertySuffix)
        +executeSafely(BooleanSupplier)$ boolean
    }
    class Transform {
        +Transform(Class target, Class interceptor, MethodSpec...)
    }
    class MethodSpec {
        +MethodSpec(String methodName, Class... parameterTypes)
    }
    Sensor <|-- InjectableSensor
    Sensor <|.. AbstractSensor
    AbstractSensor <|-- MonitorSensor : standalone
    AbstractSensor <|-- ProcessSensor : injectable
    InjectableSensor <|.. ProcessSensor
    InjectableSensor ..> Transform : configure() returns
    Transform o-- MethodSpec
```

The contract in brief:

1. Extend `AbstractSensor` and provide a public constructor taking the property suffix: `public MySensor(String propertySuffix) { super(propertySuffix); }`. `SensorUtils` calls exactly this constructor.
2. Return a hard-coded GUID from `getIdentity()` (`GuidGenerator` prints one). Two sensors with the same identity are both dropped at startup.
3. For method interception, implement `InjectableSensor` (imports omitted):

```java
public class MyProcessSensor extends AbstractSensor implements InjectableSensor {
    public MyProcessSensor(String propertySuffix) { super(propertySuffix); }

    @Override public String getIdentity() { return "00000000-0000-0000-0000-000000000000"; } // use GuidGenerator

    @Override public Class<?>[] inject() {
        // Everything the advice touches must be visible from the bootstrap loader.
        return new Class<?>[] { Sensor.class, InjectableSensor.class, LogProxy.class,
                                AbstractSensor.class, SensorGuard.class, MyInterceptor.class };
    }

    @Override public Transform[] configure() {
        return new Transform[] {
            new Transform(ProcessBuilder.class, MyInterceptor.class, new MethodSpec("start"))
        };
    }
}

public class MyInterceptor {
    public static final String NAMESPACE = "org.jvmxray.events.custom.process";

    @Advice.OnMethodEnter
    public static void enter() { MCCScope.enter("MyProcess"); }

    @Advice.OnMethodExit(onThrowable = Throwable.class)
    public static void exit(@Advice.This ProcessBuilder pb) {
        try {
            Map<String, String> m = new HashMap<>();
            m.put("command", String.join(" ", pb.command()));
            LogProxy.getInstance().logMessage(NAMESPACE, "INFO", m);
        } catch (Throwable ignored) {
            // never let advice throw into the application
        } finally {
            MCCScope.exit("MyProcess");
        }
    }
}
```

4. Register it in `agent.properties`:

   ```properties
   jvmxray.sensor.myprocess=com.example.MyProcessSensor
   ```

   Its events go to the nearest configured ancestor logger of its namespace (`org.jvmxray.events` in the examples above); add a `<logger name="org.jvmxray.events.custom">` to route them separately.
5. Put the classes where the agent's classloader finds them: inside the agent JAR (add them to this project), or on the JVM classpath, since the agent's `URLClassLoader` delegates to the system classloader. `inject()` reads their bytecode through that loader. The example above, compiled with `javac -cp target/jvmxray-0.0.1-agent.jar` and loaded from `-cp`, produced `org.jvmxray.events.custom.process` events with `caller` and `trace_id` filled in.

Rules that keep the target application safe:

- Advice methods are `static` and get inlined; they cannot use instance state of the interceptor class.
- Advice may call only `public` methods of public classes. Inlined code runs inside the target class, so a call to a `private` helper throws `IllegalAccessError` in the application ([Known gaps](#known-gaps)).
- Never let an exception escape advice. Catch `Throwable`.
- Pair `MCCScope.enter`/`exit` in a `finally`.
- Wrap any work that could trigger another sensor (files, sockets, reflection) in `AbstractSensor.executeSafely`, or the sensors will report each other.
- Instrumentation can only add advice to existing methods (`disableClassFormatChanges` with `REDEFINITION`).
- After a change, verify with event counts, not only with `mvn verify` ([java-upgrade.md](java-upgrade.md), step 4).

## Operational concerns

- **Startup.** On JDK 25 the test program's agent startup redefined 29 already-loaded classes in one batch. Startup prints a banner and progress lines on stdout/stderr; that output is not configurable.
- **Steady-state cost.** Every call to an instrumented method runs advice, and each emitted event does a stack walk for `caller`, a reflective MCC read and a synchronous Logback call on the application thread. `LogProxy.logMessage` is `synchronized`, so heavy event volume serializes across threads. Use `AsyncAppender`, keep noisy namespaces (`config`, `system.settings`, `data`) off in production, and leave `reflection` disabled unless you need it.
- **Health signals.** `monitor` events every 60 s carry `agent_health_status`, `LogDiscardCount`, `mcc_active_contexts` and `mcc_ttl_cleanups`. `agent-PLATFORM.log` (or the `org.jvmxray` logger) records sensor loading, `Transformed <class>` lines and `Error transforming` lines.
- **Expected transformation errors** (Byte Buddy 1.18.17): `Error transforming com.google.gson.Gson: Usage of interface net.bytebuddy.asm.Advice$Thrown is not allowed ...`, and load failures for some HikariCP and SQLite prepared-statement classes. Others are new and worth investigating.
- **JDK upgrades.** Byte Buddy must recognize the JDK's class-file version or instrumentation silently records nothing. Follow [java-upgrade.md](java-upgrade.md).
- **Failure isolation.** Sensor load, initialize and transform failures are logged and skipped; `premain` catches all exceptions so the application starts even when the agent cannot.

## Known gaps

Found while preparing this document (2026-12-01). Each is a code issue, documented here rather than changed.

| Gap | Effect | Workaround |
|---|---|---|
| Advice in six sensors (`socket`, `crypto`, `sql`, `script`, `api`, `auth`) calls `private static` helpers of the interceptor class; see [private helpers in advice](#private-helpers-in-advice). | The instrumented method throws `IllegalAccessError` into the application. The build passes, because the Turtle integration test does not reach these methods. | Leave these sensors out of `agent.properties` ([quick-start.md](quick-start.md#2-create-a-jvmxray-home)). |
| HTTP sensor picks one servlet API at startup, from what the agent's classloader sees; the agent JAR bundles `javax.servlet`. `auth` names only `javax.servlet.http.HttpSession`. | Jakarta applications in their own classloader (Spring Boot 3, Tomcat 10+) are probably not instrumented. Not tested in a container. | None. |
| `MemorySensor` and `ThreadSensor` return no transforms. | Registered by default; they cost a class load and produce nothing. | Remove their lines. |
| Default agent `logback.xml` uses unrelocated `ch.qos.logback.*` class names (`AgentInitializer.copyResources` copies `agent-logback-production.xml2`). | Standalone, the agent writes no event logs. The Maven integration test passes because its classpath carries unrelocated Logback and the thin `jvmxray-0.0.1.jar`, which the agent's parent-first classloader picks up. | Seed `agent-logback-shaded.xml2` (or any config with `agent.shadow.logback.*` names) as `config/logback.xml`, or pass `-Dlogback.agent.configurationFile`. |
| First-start `agent.properties` is generated in code with `CID=unit-test` and registers 18 sensors, including the six above that break applications and the inert `memory` and `thread`. `src/main/resources/agent.properties` is not used. | Production events are labelled `unit-test`, and the application can fail on its first TLS, socket, JDBC or script-engine call. | Seed `agent.properties` before first start. |
| `FileIOSensor` is the only sensor that injects `AbstractSensor`/`SensorGuard` into the bootstrap loader. | Without `fileio`, sensors whose advice calls `executeSafely` (process, at least) emit nothing. | Keep `fileio` registered. |
| `AgentLogger` mode is hard-coded to `LOGBACK`. | `org.jvmxray.agent.logproxy.buffer.*` settings have no effect; events are written on the calling thread. | Use Logback's `AsyncAppender`. |
| `monitor.interval` is not read. | Monitor events are fixed at 60 s. | None. |
| `java -jar target/jvmxray-0.0.1.jar` fails with `NoClassDefFoundError: org/apache/commons/cli/ParseException`. | The thin JAR's `Main-Class` (`VersionTool`) has no dependencies on its classpath. | `java -cp target/jvmxray-0.0.1-agent.jar org.jvmxray.platform.shared.bin.VersionTool --target <jar>`. |
| `ShadedSQLiteAppender` creates only `STAGE0_EVENT`. | `EventPromoterCli` fails with `no such table: STAGE1_EVENT`. | Run `SchemaManager --create-schema` on the database first. |
| Event messages are `key=value` pairs joined by `", "` with no escaping. | Values containing `", "` are ambiguous to generic key-value parsers. | Parse known keys, or use the SQLite JSON `KEYPAIRS`. |

### Private helpers in advice

Byte Buddy inlines advice into the target class, which may not call another class's private methods. These advice methods call `private static` helpers:

- `socket`: `ConnectInterceptor.isAgentInternalConnection`
- `crypto`: `KeyStoreInterceptor.extractFilePath`
- `sql`: `SQLInterceptor.isAgentInternalOperation`
- `script`: `ScriptEngineInterceptor.isScriptEngine` and others
- `api`: `APICallInterceptor.invokeMethod`
- `auth`: `AuthenticateInterceptor.getPrincipalName` and `getHashedSessionId`

Observed on JDK 25, the following methods threw `IllegalAccessError`: `Socket.connect`, `KeyStore.load` (so `SSLContext.getDefault()` and every TLS client fail), `PreparedStatement.executeQuery` and `ScriptEngineManager.getEngineByName`. `api` and `auth` were not exercised.

The fix is to make the helpers `public`, or to move them to a public utility class that `inject()` lists.

## Technology stack

From `pom.xml`:

| Layer | Choice | Version |
|---|---|---|
| Language / bytecode level | Java (`maven.compiler.release`) | 17; runs on 17 and later, tested here on 25 |
| Instrumentation | Byte Buddy, Byte Buddy Agent | 1.18.17 |
| Logging | Logback Classic/Core, SLF4J API (relocated to `agent.shadow.*` in the agent JAR) | 1.5.34, 2.0.17 |
| JSON | Gson | 2.10.1 |
| Servlet API (HTTP sensor) | `javax.servlet-api` | 4.0.1 |
| Storage (testing/demo) | SQLite JDBC, MySQL Connector/J, DataStax Java driver, HikariCP | 3.50.3.0, 8.2.0, 4.13.0, 5.0.1 |
| CLI parsing | Commons CLI | 1.5.0 |
| Tests | JUnit 4 (Surefire unit tests, Failsafe `TurtleTest`) | 4.13.1 |
| Packaging | Maven Shade (agent JAR, classifier `agent`) | 3.6.1 |

Related documents: [quick-start.md](quick-start.md), [java-upgrade.md](java-upgrade.md), [CHANGES.md](CHANGES.md).

