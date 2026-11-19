# Plant_A Data Platform

From 16 OPC-UA machine servers to dashboards that answer the plant manager's questions.
Built on the architecture from the lecture: **OPC-UA → MQTT (Unified Namespace) → Redis →
Redpanda → TimescaleDB → Grafana**.

---

## 1. Quick start (Windows, Docker Desktop)

1. **Stop the lecture stack** if it is running. It uses the same ports (1883, 5432, 3000, 8080, 6379):
   ```powershell
   cd <your lecture folder>      # e.g. adm_07_10_2026
   docker compose down
   ```
2. **Load the simulation image** (only once; skip if `docker image ls machine_simulation` already lists it):
   ```powershell
   docker load -i machine_simulation.docker
   ```
3. **Start everything** from this folder:
   ```powershell
   cd plant-a-pipeline
   docker compose up -d --build
   ```
   The first start downloads images and takes 3–5 minutes. The simulation needs about 35 s
   before all 16 servers accept connections; the gateway retries on its own.
4. **Open Grafana:** <http://localhost:3000> (login `admin` / `admin`, then "Skip"). Dashboards are in
   the folder **Plant_A**. The live dashboard shows data after about 1 minute.
5. **Keep it running.** The simulation runs in real time: data you do not record is lost.
   Plug the laptop in, set *Windows Settings → System → Power → Screen and sleep → "Never"* while
   plugged in, and leave Docker Desktop open.

Useful commands:

| What | Command |
|---|---|
| Is everything up? | `docker compose ps` |
| Gateway log (connections, offline servers) | `docker compose logs -f gateway` |
| Hydrator log (counter resets, throughput) | `docker compose logs -f hydrator` |
| Findings report over all collected data | `docker compose exec timescaledb psql -U plant -d plant -f /tools/findings_report.sql > findings.txt` |
| Stop (data is kept) | `docker compose down` |
| Stop **and delete all data** | `docker compose down -v` |

Other UIs: Redpanda Console <http://localhost:8080> (data product topics),
RedisInsight <http://localhost:5540> (cache), PostgreSQL `localhost:5432` db `plant` / user `plant` / pw `plant`.

---

## 2. Architecture

The eight layers of the information-system architecture from Session 01, and what implements each:

```
 [1 Asset management]  config/plant.yaml  +  table machine (master data)
          │
 16 OPC-UA servers ──► [2 Connectivity] gateway ──► [3 Broker / UNS] Mosquitto
                                                      │        │          │
                         [8 Process logic] condition-agent ◄───┘          │
                         (derived Condition + alarms, published back) ──► │
                                                      │                   │
                              [4 Cache] Redis ◄── redis-bridge ◄──────────┘
                                   │ (order, article per machine)
                                   ▼
                        hydrator (context + counter deltas)
                                   │
                        [5 Event store] Redpanda: dp_state · dp_counter · dp_telemetry
                                   │
                        timescale-sink (Redpanda Connect)
                                   │
                        [6 Persistence] TimescaleDB: hypertables + continuous aggregates
                                   │
                        [7 Applications] Grafana: 5 provisioned dashboards
```

| Service | Technology | Why |
|---|---|---|
| `gateway` | Python, asyncua, paho | One generic, config-driven client for all 16 servers |
| `mqtt-broker` | Mosquitto 2 | UNS broker from Session 03. Persistence on, so queued QoS 1 messages survive a restart |
| `condition-agent` | Python | Derives *why* a machine is not producing (Section 6) |
| `redis` + `redis-bridge` | Redis 7 + Redpanda Connect | Cache = latest value of every topic, as in Session 04 |
| `hydrator` | Python | Adds order/article context and computes reset-safe counter deltas |
| `redpanda-0` | Redpanda | Event store. Decouples ingestion from the database: if the DB is down, nothing is lost |
| `timescale-sink` | Redpanda Connect | Consumer group → `sql_insert` into three hypertables, as in Session 06 |
| `timescaledb` | TimescaleDB (PG 17) | Time series + events + master data in one SQL database |
| `grafana` | Grafana | Dashboards provisioned from files, so they come up identically on every machine |

**Why Python for the hydrator instead of a Redpanda Connect mapping?** The counter logic (keep the
previous value, detect resets, re-baseline after a reconnect) is the most error-prone part of the
pipeline. In Python it can be tested against the live simulation, and it is easy to read in a
review. The simple, stateless steps (Redis bridge, database sink) stay in Redpanda Connect, as in
the lecture.

---

## 3. Getting the data out

### Which nodes? (849 available → 641 collected)
The gateway **browses** every server at connect time and keeps a node only if a rule in
`config/plant.yaml` selects it. Nothing is hard-coded by node id, so a changed address space does not
break the pipeline.

| Class | Examples | Subscription | Why |
|---|---|---|---|
| `context` | MasterData, OrderData, program, setpoints | fast, retained | Gives every event its meaning (order, article) |
| `state` | StateName, FaultActive/Code/Message, Starved, Blocked, AGV task | fast (500 ms, queue 20) | Every change matters; transitions can be shorter than 500 ms |
| `counter` | PartCounter, RejectCounter, TotalInspected, Energy.Total_kWh | fast | Cumulative; deltas computed downstream |
| `telemetry` | temperatures, pressures, power, buffers, battery | **slow (10 s)** | Trends, not individual values, are needed |
| `telemetry` (fast) | QC measurements | fast | One value per inspected part; each one is a measurement |
| **skipped** | robot joint angles, TCP position, CNC axes, 132 warehouse shelf fills, robot specs | – | They change every 0.5 s and answer none of our questions |

**What if we took everything?** Kinematic values change on every 0.5 s update. Taking all 849 nodes
at full rate gives tens of millions of rows per day, mostly robot positions. Our selection produces
about **0.95 million rows/day** (measured: ~270k state events, ~100k counter samples, ~580k
telemetry values).

### Adding a machine
Add **one line** under `servers:` in `config/plant.yaml` (name, port, type, segment, line) and run
`docker compose restart gateway`. If it is a new machine *type*, add rules for its node names.

### Unified Namespace
```
uns-v1/<plant>/<segment>/<line>/<machine>/<class>/<metric>
uns-v1/Plant_A/Body_Assembly/Line_1/AssemblyLine_1/counter/Production.PartCounter
```
The depth is fixed at 7 levels, so wildcards stay simple: `uns-v1/+/+/+/+/state/+` = all states of
the plant. The payload is `{"value", "ts" (OPC source timestamp), "quality" (OPC status code)}`.

### When a server is unreachable
| Duration | Behaviour |
|---|---|
| seconds–minutes | Gateway retries with exponential backoff (1, 2, 4 … 30 s), re-browses and re-subscribes. It publishes `…/status/connection = offline`, then `online`. paho buffers QoS 1 messages if only MQTT is down. |
| > 2 minutes | condition-agent raises `alarm/DataOffline`. Condition becomes `NO_DATA`, which is **excluded** from OEE time instead of being counted as downtime. |
| hours | Values during the gap are lost (OPC-UA has no history here). The gap is visible on the Data Quality dashboard. Counters are **re-baselined** on reconnect, so the gap never shows up as fake production. |
| gateway process dies | MQTT Last Will publishes `gateway/status/connection = offline` |
| database down | Redpanda keeps the data products. The sink's consumer group resumes from its last offset. |
| hydrator down | Persistent MQTT session (QoS 1): the broker queues messages until it returns. |

---

## 4. Storing the data

| Kind of data | Where | Table |
|---|---|---|
| Master data | relational table | `machine` (type, line, article, documented cycle & output) |
| Live context | Redis hash | `machine:<name>` (latest value of every metric) |
| Events | hypertable | `state_event`: one row per change, with order + article |
| Counters | hypertable | `counter_sample`: raw value **+ delta + reset flag** |
| Time series | hypertable, compressed after 1 day | `telemetry` |
| KPIs | continuous aggregates | `telemetry_1h`, `counter_1h`, `counter_1d` (real-time, refreshed every 5 / 30 min) |

**Retention:** raw telemetry is kept 30 days; events and counters 1 year; hourly and daily aggregates
forever. One year is therefore roughly 135 M event and counter rows plus about 17 M telemetry rows in
the rolling window. Full resolution is only kept where an individual value has meaning (state
changes, counters, QC measurements).

**Context:** the hydrator stamps every state event and counter sample with the machine's current
`order_no` and `article` from Redis. A fault, a part or a reject is therefore always linked to
machine, time and order.

---

## 5. Data quality: what we check and how it is shown

| Problem | Handling | Visible in |
|---|---|---|
| Counter resets (simulation restart re-seeds counters at random values, up **or** down) | Delta = 0 and `reset = true` on a backward step, a jump > 1000, or the first value after a reconnect | DQ dashboard: "Counter resets" |
| Gaps | condition `NO_DATA`, 60 s heartbeat, 90 s maximum interval | DQ: "Rows ingested per minute", "Hours without data" |
| Stale data | `dq_freshness` view (seconds since the last value per machine) | Live: "Oldest data"; DQ: "Freshness" |
| Bad OPC quality | status code stored with every value | DQ: "Bad quality status" |
| Machine vs MES disagreement | `counter_agreement()` | Quality dashboard |
| Docs vs data | `dq_docs_vs_data()` | DQ dashboard |
| Frozen / implausible measurements | `dq_qc_measurements()` | Quality dashboard |

---

## 6. Data products and analytics

**Machine condition** (condition-agent). A machine's own state does not say *why* it stands still,
so we derive one condition per production machine. The first matching rule wins:

`NO_DATA` (server offline) → `FAULT` → `PRODUCING` (RUNNING, PROGRAM_RUNNING, INJECTING, INSPECTING, …)
→ `STARVED` (waiting for material = upstream problem) → `BLOCKED` (output full = downstream problem)
→ `SETUP` (HEATING, READY, TOOL_CHANGE) → `IDLE`.

**Recalculated OEE** (`oee(from, to)`)
- Availability = PRODUCING time ÷ observed time (NO_DATA excluded; the plant runs 24/7)
- Performance = parts × documented ideal cycle ÷ PRODUCING time. It is left empty for CNCs, robots
  and QC, because the documentation gives no fixed cycle.
- Quality = (parts − own rejects) ÷ parts
- Shown next to the machine's own `OEE_pct`.

**Other functions** (all take a time window, all used by the dashboards):

| Function | Answers |
|---|---|
| `condition_seconds` | Where does the time go, per machine? |
| `oee_hourly` | OEE trend per hour |
| `fault_stats` | Faults, MTTR and MTBF per machine |
| `reject_reconciliation`, `counter_agreement` | Can we trust the reject numbers? |
| `energy_hourly`, `energy_summary`, `energy_by_shift` | Energy per assembly (all-in and marginal), base load, by shift |
| `dq_*` | Data quality checks |

Run `tools/findings_report.sql` to print all of them over the full collected period.

---

## 7. Dashboards

| # | Dashboard | For | Refresh | Questions |
|---|---|---|---|---|
| 1 | Shift leader – live | shift leader on the floor | 10 s | What runs, what is stopped and why, faults now, output today, buffers |
| 2 | Plant manager – OEE & bottleneck | plant manager | 5 min | Real vs reported OEE, where time goes, starved/blocked, MTTR/MTBF |
| 3 | Quality – reject trust | quality / plant manager | 5 min | Do the four reject sources agree? How much is inspected? Measurement trends |
| 4 | Energy | plant manager | 5 min | kWh per assembly, base load, by shift, HVAC share |
| 5 | Data quality & pipeline health | us / IT / maintenance | 30 s | Is the data trustworthy right now? |

Colours are consistent across dashboards: green producing, blue setup, yellow idle, orange starved,
purple blocked, red fault, grey no data. Every non-obvious panel has a description (ⓘ icon).

### Alerts (and how we avoid alarm fatigue)
Only two alarms, both **actionable** and **delayed**:
- `LongFault`: a machine has been in FAULT for more than **3 minutes**. Normal faults clear in 1–3
  min, so short faults do not page anyone. → maintenance.
- `DataOffline`: an OPC-UA server has been unreachable for more than **2 minutes**. → IT / us.

Alarms are UNS events (`…/alarm/<name>`, retained) and are shown on the live dashboard. We
deliberately do **not** alarm on every fault, every starved state or every threshold.

---

## 8. What we left out, and what we would do next

- **AGV fleet sizing:** status and trips are collected (`findings_report.sql` section 7 has a first
  look). A simulation of 3 vs 5 AGVs would need queueing analysis on transport orders.
- **Predictive maintenance:** tool wear, filter pressure, motor and servo temperatures are stored at
  10 s. Next step: trend them before each FAULT event to find early-warning thresholds.
- **Per-machine energy:** needs sub-meters; today only allocation is possible.
- **Grafana alert routing** (email/Teams) instead of on-dashboard alarms.
- **Asset catalog in the database** (as in the 11/11 generator) with a UI, instead of a YAML file.
- **Schema registry** for the data products (Redpanda supports it) to version the message formats.
- **Security:** MQTT and OPC-UA run without authentication or encryption, which is acceptable only in
  a lab.

---

## 9. Repository layout
```
docker-compose.yml          the whole system
config/plant.yaml           asset catalog: servers + node selection rules
agents/                     gateway.py, condition_agent.py, hydrator.py (one Docker image)
pipelines/                  redis_bridge.yaml, timescale_sink.yaml (Redpanda Connect)
db/init/                    01_schema.sql (tables, hypertables, aggregates), 02_analytics.sql
grafana/                    provisioning + 5 dashboards (generated by tools/build_dashboards.py)
tools/                      findings_report.sql, browse_nodes.py, build_dashboards.py
docs/FINDINGS.md            what we learned about Plant_A
```

## 10. Troubleshooting
- **Port already allocated:** another stack (the lecture one) is still running → `docker compose down` there.
- **Grafana panels say "No data":** wait 1–2 minutes; check `docker compose logs timescale-sink`.
- **Gateway shows servers offline right after start:** normal for about 35 s while the simulation boots.
- **Changed the SQL in `db/init`?** It runs only on an empty database:
  `docker compose down -v` (**deletes data**), then `docker compose up -d`.
