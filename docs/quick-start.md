# JVMXRay Quick Start

Build the agent, attach it to a Java program, and read security events within a few minutes. Then deploy the same setup to a server.

Every command here was run on JDK 25 against `target/jvmxray-0.0.1-agent.jar` (2026-12-01). For how the agent works, see [architecture.md](architecture.md).

## Requirements

| Requirement | Version | Check |
|---|---|---|
| JDK (build and run) | 17 or later | `java -version` |
| Apache Maven | 3.x | `mvn -version` |
| Git | any | `git --version` |

The agent's bytecode targets Java 17, so it attaches to applications running on Java 17 or later. It works on a new JDK only when the bundled Byte Buddy supports that JDK's class-file version; see [java-upgrade.md](java-upgrade.md). It needs no external service.

## 1. Build

```bash
git clone https://github.com/spoofzu/jvmxray.git
cd jvmxray
mvn clean install
```

The build compiles the code, runs the unit tests, and runs a short integration test (Turtle) under the agent. The file you need is:

```text
target/jvmxray-0.0.1-agent.jar    # the agent; also holds the command-line tools
```

## 2. Create a JVMXRay home

The agent keeps its configuration and logs under a home directory. Create it and seed two files before the first start.

```bash
export JVMXRAY_HOME=$HOME/jvmxray-demo          # any writable directory
mkdir -p $JVMXRAY_HOME/jvmxray/agent/config
cp src/main/resources/agent-logback-shaded.xml2 $JVMXRAY_HOME/jvmxray/agent/config/logback.xml
```

Use `agent-logback-shaded.xml2`. The agent's default `logback.xml` names Logback classes that do not exist inside the agent JAR, so on its own it writes no event logs ([Known gaps](architecture.md#known-gaps)). The shaded template writes one log file per sensor family.

Then create `$JVMXRAY_HOME/jvmxray/agent/config/agent.properties`:

```properties
# Identity, stamped on every event
AID=quickstart-01
CID=dev

# Sensors that load. A sensor without a line is not loaded.
jvmxray.sensor.fileio=org.jvmxray.agent.sensor.io.FileIOSensor
jvmxray.sensor.process=org.jvmxray.agent.sensor.system.ProcessSensor
jvmxray.sensor.serialization=org.jvmxray.agent.sensor.serialization.SerializationSensor
jvmxray.sensor.configuration=org.jvmxray.agent.sensor.configuration.ConfigurationSensor
jvmxray.sensor.uncaughtexception=org.jvmxray.agent.sensor.uncaughtexception.UncaughtExceptionSensor
jvmxray.sensor.http=org.jvmxray.agent.sensor.http.HttpSensor
jvmxray.sensor.lib=org.jvmxray.agent.sensor.system.LibSensor
jvmxray.sensor.appinit=org.jvmxray.agent.sensor.system.AppInitSensor
jvmxray.sensor.monitor=org.jvmxray.agent.sensor.monitor.MonitorSensor

# Not loaded: these currently break the application (IllegalAccessError).
#jvmxray.sensor.socket=org.jvmxray.agent.sensor.net.SocketSensor
#jvmxray.sensor.crypto=org.jvmxray.agent.sensor.crypto.CryptoSensor
#jvmxray.sensor.sql=org.jvmxray.agent.sensor.sql.SQLSensor
#jvmxray.sensor.script=org.jvmxray.agent.sensor.script.ScriptEngineSensor
#jvmxray.sensor.api=org.jvmxray.agent.sensor.api.APICallSensor
#jvmxray.sensor.auth=org.jvmxray.agent.sensor.auth.AuthenticationSensor

# File I/O: report Create, Update and Delete
jvmxray.agent.sensor.fileio.captures=CUD
```

Without this file the agent writes its own on first start. That default loads the six commented-out sensors. In the current code they throw `IllegalAccessError` into the application: `SocketSensor` breaks `Socket.connect`, and `CryptoSensor` breaks `KeyStore.load`, which takes down every TLS connection. Leave them out until they are fixed ([Known gaps](architecture.md#known-gaps)).

## 3. See events

Save this as `Hello.java`. It writes a file, deletes it, and starts a process:

```java
import java.nio.file.*;

public class Hello {
    public static void main(String[] args) throws Exception {
        Path p = Path.of("hello.txt");
        Files.writeString(p, "hello");
        Files.delete(p);
        new ProcessBuilder("echo", "hi").inheritIO().start().waitFor();
    }
}
```

Run it with the agent. The Java launcher runs a single source file directly:

```bash
java -Djvmxray.home=$JVMXRAY_HOME \
     -javaagent:target/jvmxray-0.0.1-agent.jar \
     Hello.java
```

The agent prints a startup banner and progress lines, then the program prints `hi`. Read the events:

```bash
cd $JVMXRAY_HOME/jvmxray/agent/logs
grep -h -E 'events.io.fileio|events.system.process' agent-IO-events.log agent-SYSTEM-events.log
```

```text
2026-12-01 18:02:54 |  INFO | o.j.events.system.process | args=hi, caller=Hello:8, trace_id=t7zgjcb73hbbzsxyfq5lbxw8, execution_time_ms=6, parent_scope=none, AID=quickstart-01, operation=EXECUTE, scope_depth=1, command=echo, scope_chain=Process, status=started, CID=dev
```

`caller=Hello:8` is the source line that started the process. `AID` and `CID` come from `agent.properties`. The other files show what any Java program does at startup:

| File | Contents |
|---|---|
| `agent-SYSTEM-events.log` | JVM and OS context, environment variables (secret-looking values redacted), and every JAR on the classpath with its SHA-256 |
| `agent-CONFIG-events.log` | System properties and environment variables the program read |
| `agent-IO-events.log` | Files created, written and deleted |
| `agent-MONITOR-events.log` | Heap, threads, GC and agent health, every 60 seconds |
| `agent-PLATFORM.log` | The agent's own diagnostics: sensors loaded, classes transformed, errors |

Most of what you see is that startup context, not `Hello` itself. One run on JDK 25 (2026-12-02) wrote 115 events. Three of them (the file write, the delete and the process start) record what `Hello` did; the rest are startup context, one classpath JAR and one monitor sample:

<img src="images/quick-start-event-volume.png" width="672" alt="Events per namespace from one run of Hello.java: system.settings 79, config.property 31, io.fileio 2, system.process 1, system.lib 1, monitor 1">

<details><summary>Chart source</summary>

```chart
{"type": "bar", "data": {"categories": ["system.settings", "config.property", "io.fileio", "system.process", "system.lib", "monitor"], "values": [79, 31, 2, 1, 1, 1]}, "options": {"title": "Events from one run of Hello.java (115 total)", "xLabel": "Namespace (org.jvmxray.events.*)", "yLabel": "Events"}, "caption": "JDK 25, quick-start agent.properties and agent-logback-shaded.xml2, 2026-12-02."}
```

</details>

The share shrinks in a long-running service, since the startup burst happens once per JVM. To keep it out of a terminal or a SIEM, set `org.jvmxray.events.config` and `org.jvmxray.events.system.settings` to `OFF` (see [Turn a sensor up, down or off](#turn-a-sensor-up-down-or-off)).

If the event files stay empty, check `agent-PLATFORM.log` and confirm that `logback.xml` came from `agent-logback-shaded.xml2`.

## 4. Attach to your application

Add the same two options to the application's JVM command line:

```bash
java -Djvmxray.home=$JVMXRAY_HOME \
     -javaagent:/path/to/jvmxray-0.0.1-agent.jar \
     -jar yourapp.jar
```

If you cannot edit the launch command (a service script, a container entrypoint, an application server), set the standard JVM variable instead. Every JVM started from that environment picks it up:

```bash
export JAVA_TOOL_OPTIONS="-Djvmxray.home=/opt/jvmxray -javaagent:/opt/jvmxray/jvmxray-0.0.1-agent.jar"
```

HTTP request events cover `javax.servlet` applications. The agent JAR bundles the `javax` servlet API, so unless `jakarta.servlet` is on the JVM classpath at startup, the HTTP sensor instruments `javax.servlet.http.HttpServlet` and Jakarta applications (Spring Boot 3, Tomcat 10 and later) produce no HTTP events ([Sensors](architecture.md#sensors)).

## 5. Deploy to a server

The production layout is the same home directory, installed by your configuration management or image build.

1. **Install the files.**

   ```text
   /opt/jvmxray/
     jvmxray-0.0.1-agent.jar
     jvmxray/agent/config/logback.xml        # seeded, as in step 2
     jvmxray/agent/config/agent.properties   # seeded, as in step 2
     jvmxray/agent/logs/                     # created by the agent
   ```

   The service user needs write access to `jvmxray/agent/`. The agent never overwrites an existing `logback.xml` or `agent.properties`.

2. **Name the instance.** Set `AID` to a value unique per host or container (`payments-api-01`) and `CID` to the environment (`production`). Every event carries both, so a central log store can tell instances apart.

3. **Pick the output.** For a log shipper (Filebeat, Fluent Bit, Vector, Splunk Universal Forwarder, Datadog Agent), replace `logback.xml` with the [JSON-lines configuration](architecture.md#json-lines-for-log-shippers-deployment): one compressed, size-capped file, written without blocking application threads. Then have the shipper tail `jvmxray-events.jsonl`. For other destinations, see [Integrating with centralized logging](architecture.md#integrating-with-centralized-logging).

4. **Attach the agent** with `-javaagent` or `JAVA_TOOL_OPTIONS`, as in step 4.

5. **Check it.** After a restart, `agent-PLATFORM.log` lists each loaded sensor (`loadSensors: Loaded sensor ...`), and the console shows `jvmxray.premain(): Agent premain initialization complete. Agent active.`

6. **Roll out gradually.** Start in staging, then a few production instances. Compare latency and CPU with and without the agent on your own workload; the project publishes no overhead figures.

Treat the event logs as sensitive. They contain file paths, command lines, user names, environment variable names and system properties.

## Turn a sensor up, down or off

| To | Do this |
|---|---|
| Remove a sensor and its overhead | Comment out its `jvmxray.sensor.<name>` line in `agent.properties` and restart. |
| Keep it loaded but silence it | Set its logger to `OFF` in `logback.xml`, for example `<logger name="org.jvmxray.events.config" level="OFF" />`. |
| Get more detail | Set the logger to `DEBUG`. HTTP adds request and response headers; uncaught exceptions add the full stack and JVM state. |

## Next steps

- [architecture.md](architecture.md): how the agent starts, what each sensor watches, Logback configurations for testing and deployment, centralized logging, and known gaps.
