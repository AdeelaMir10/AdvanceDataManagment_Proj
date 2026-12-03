# Plant_A Data Platform

**Adeela Shaheen Mir** · Advanced Data Management · FHV, winter semester 2026

**Repository:** https://github.com/AdeelaMir10/AdvanceDataManagment_Proj

From 16 OPC-UA machine servers to dashboards that answer the plant manager's questions.
Built on the architecture from the lecture: **OPC-UA → MQTT (Unified Namespace) → Redis →
Redpanda → TimescaleDB → Grafana**.

## In short

Plant_A has 16 machines that publish their data over OPC-UA, but nobody used it. This project
**collects** 641 of the 849 available values, **adds context** (which order and article was running),
**checks** the data for resets, gaps and stale values, **stores** it in TimescaleDB, and **shows** it on
**6 Grafana dashboards** for four roles: shift leader, plant manager, quality team and IT.

**Answers to the plant manager's questions** (34.6 h of data, 18 Nov – 1 Dec 2026; details in
[docs/FINDINGS.md](docs/FINDINGS.md)):

| Question | Answer | Dashboard |
|---|---|---|
| Which line is really our bottleneck, and why? | **Line 2**: 41.3 parts/h (target 44), most faults (107), never starved or blocked, so it is limited by its own faults | 2 |
| How much energy does one body frame cost? | About **2.8 kWh per assembly** on average, but energy follows the shift timetable, not production. One plant meter cannot give a per-frame cost; that needs sub-meters | 4 |
| Why does a press stand still when nothing is broken? | It is in **setup** (mould change) or **idle** (no job), 4–7 % of the time. Never blocked, although the docs say IMM_1 is blocked 23 % | 2 |
| Are the AGVs a fleet of four because we need four? | Probably not: on average **2.0 of 4** are busy and orders almost never wait. Test with 3 | 6 |
| Can I trust the reject numbers the machines report? | **No.** Lines and QC match the MES, but CNCs report 0 and the presses far too few. Overall the machines report **35 %** of the scrap (286 of 808) | 3 |

---

## 1. Quick start (Windows, Docker Desktop)

1. **Stop the lecture stack** if it is running. It uses the same ports (1883, 5432, 3000, 8080, 6379):
   ```powershell
   cd <your lecture folder>      # e.g. adm_07_10_2026
   docker compose down
   ```
2. **Load the simulation image** provided with the case study (only once; skip if
   `docker image ls machine_simulation` already lists it):
   ```powershell
   docker load -i machine_simulationdocker.sec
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
                        [7 Applications] Grafana: 6 provisioned dashboards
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
| `grafana` | Grafana | 6 dashboards provisioned from files, so they come up identically on every machine |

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
| **skipped** | robot joint angles, TCP position, CNC axes, 132 warehouse shelf fills, robot specs | – | They change every 0.5 s and answer none of the plant's questions |

**What if I took everything?** Kinematic values change on every 0.5 s update. Taking all 849 nodes
at full rate gives tens of millions of rows per day, mostly robot positions. My selection produces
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

### Data products (Redpanda topics)

The hydrator publishes three data products. Every message is JSON, keyed by machine, and carries
the same base fields: `ts`, `machine`, `segment`, `line`, `metric`, `quality` (OPC-UA status).

| Topic | Contains | Extra fields | Stored in |
|---|---|---|---|
| `dp_state` | discrete events: states, faults, starved/blocked, derived conditions, alarms, context | `class`, `value_text`, `value_num`, `order_no`, `article` | `state_event` |
| `dp_counter` | cumulative counters (parts, rejects, energy, trips…) | `value`, **`delta`**, **`reset`**, `order_no`, `article` | `counter_sample` |
| `dp_telemetry` | analog values (temperatures, pressures, power, buffers, battery, QC measurements) | `value` | `telemetry` |

Consumers never have to handle counter resets or look up the order themselves: `delta` is already
reset-safe, and every event and counter sample knows which order was running. The topics can be
replayed (consumer group `timescale-sink`, `start_from_oldest`), so the database can be rebuilt
from Redpanda.

---

## 5. Data quality: what I check and how it is shown

| Problem | Handling | Visible in |
|---|---|---|
| Counter resets (simulation restart re-seeds counters at random values, up **or** down) | Delta = 0 and `reset = true` on a backward step, a jump > 20 for part/cycle/trip counters (> 300 for others), or the first value after a reconnect. `tools/cleanup_counters.sql` repairs older data | DQ dashboard: "Counter resets" |
| Gaps | condition `NO_DATA`, 60 s heartbeat, 90 s maximum interval | DQ: "Rows ingested per minute", "Hours without data" |
| Stale data | `dq_freshness` view (seconds since the last value per machine) | Live: "Oldest data"; DQ: "Freshness" |
| Bad OPC quality | status code stored with every value | DQ: "Bad quality status" |
| Machine vs MES disagreement | `counter_agreement()` | Quality dashboard |
| Docs vs data | `dq_docs_vs_data()` | DQ dashboard |
| Frozen / implausible measurements | `dq_qc_measurements()` | Quality dashboard |

---

## 6. Data products and analytics

**Machine condition** (condition-agent). A machine's own state does not say *why* it stands still,
so I derive one condition per production machine. The first matching rule wins:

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

Open Grafana at <http://localhost:3000> → **Dashboards → Plant_A**. Every dashboard has its question
as its title, a short "how to read this" text at the top, and a description on each non-obvious
panel (ⓘ icon).

**Colours are the same everywhere:** 🟩 green producing · 🟦 blue setup · 🟨 yellow idle ·
🟧 orange starved (waiting for material) · 🟪 purple blocked (output full) · 🟥 red fault ·
⬜ grey no data. Charts break their lines where data is missing (laptop off) instead of drawing fake
lines across the gap.

### 1 · Shift leader – live plant status
**For:** the shift leader on the floor · **Refresh:** 10 s · **Best range:** last 6 h
**Question:** What is running, what is stopped, and why?

| Panel | What it shows |
|---|---|
| Assemblies produced today | Parts per line since 00:00 UTC (ignores the time range) |
| Plant power now | Current kW: about 800 in the day shift, about 130 at night |
| Machines in FAULT | How many machines are broken right now (red if > 0) |
| Oldest data | Seconds since the slowest machine sent a value: green < 90 s, orange < 3 min, red = offline |
| Machine condition | One coloured stripe per machine over time, from the condition agent |
| Current condition per machine | Current condition, minutes in it, order and article |
| Active alarms | `LongFault` and `DataOffline` (see Alerts below) |
| Faults in the selected range | Every fault with the machine's own message, e.g. "Belt tension low" |
| Clips / blanks waiting | Material buffers in front of each line; 0 means the line will starve |
| Assemblies per hour | Output rhythm per line |

### 2 · Plant manager – OEE & bottleneck
**For:** the plant manager · **Refresh:** 5 min · **Best range:** last 7 days
**Question:** How well do the machines really work, and which one limits the plant?

| Panel | What it shows |
|---|---|
| Recalculated vs reported OEE | Blue = OEE recalculated from raw states and counters, grey = the machine's own value |
| Where does the time go? | Share of time per condition, per machine (green, blue, yellow, orange, purple, red) |
| OEE breakdown per machine | Availability, performance, quality, OEE, parts, parts/h vs documented |
| OEE per hour | Hourly OEE of the lines (solid = recalculated, dashed = machine), hours with ≥ 30 min data only |
| Maintenance | Faults, fault minutes, MTTR, MTBF and the last fault per machine |

**In my data:** the presses report 99.9 % but are 82–86 %. No line is ever starved or blocked;
Line 2 has the most faults and the lowest output, so it is the bottleneck. Presses that stop without
a fault show blue (setup) or yellow (idle).

### 3 · Quality – can we trust the reject numbers?
**For:** quality team and plant manager · **Refresh:** 5 min · **Best range:** last 7 days
**Question:** Do the machines report all their bad parts?

| Panel | What it shows |
|---|---|
| Reconciliation | The same quantity from two sources (machine counter vs MES), side by side |
| Inspection coverage | Share of assemblies the QC station inspects |
| QC fail rate | Share of inspected assemblies that fail |
| Line reject rate | The lines' own reject share |
| Estimated scrap not caught | Uninspected assemblies × QC fail rate |
| Does each machine count the same as the MES? | Per machine: count, MES count, difference, own rejects, MES scrapped, counter resets |
| QC measurements | Deviation from the nominal size, in µm |
| Measurement statistics | Samples, distinct values, std dev, % identical to previous (frozen-sensor check) |
| Defect types | Defects logged by QC, by type |

**In my data:** machine count − MES count = the machine's own rejects, so lines and QC are honest.
But the CNCs report no rejects (the MES scrapped about 57 each) and IMM_1 reports 63 while the MES
scrapped 400. QC inspects only 44 %.

### 4 · Energy
**For:** the plant manager · **Refresh:** 5 min · **Best range:** last 7 days
**Question:** What does one assembly cost in energy?

| Panel | What it shows |
|---|---|
| Plant energy | Total kWh in the range |
| kWh per assembly (all-in) | Plant kWh ÷ assemblies |
| kWh per extra assembly (marginal) | Slope of hourly kWh on hourly assemblies; only meaningful if R² is high |
| Lowest hourly load | The quietest hour measured (base load) |
| R² energy ~ output | How much of the energy is explained by production (0–1) |
| HVAC compressor share | Share of the plant load used by HVAC |
| Energy and output per hour | Blue bars = kWh, orange line = assemblies |
| Energy by shift | Hours, kWh, average kW, assemblies and kWh per assembly per shift |
| Plant power vs HVAC | 5-minute average power over time |

**In my data:** R² = 0.45. The night shift makes as many assemblies per hour as the day shift at one
sixth of the power, so energy follows the timetable, not production.

### 5 · Data quality & pipeline health
**For:** me / IT / maintenance · **Refresh:** 30 s · **Best range:** last 24 h
**Question:** Can I trust the data right now?

| Panel | What it shows |
|---|---|
| Freshness per machine | All 16 servers: connection status and seconds since the last value |
| Rows ingested per minute | Counters, state events and telemetry arriving; gaps = data lost |
| Counter resets detected | Every counter restart the hydrator caught, with the value it restarted at |
| Documentation vs data | Documented vs observed parts/h and cycle time, with deviation % |
| Machine-reported OEE (raw) | The machines' own OEE; it ramps up again after every restart |
| Energy counters | The machine's "Today" counter (resets on restart) vs the reset-safe sum |
| Hours without data | NO_DATA hours per machine in the range |
| Bad OPC-UA quality | Values that arrived with a bad status code ("No data" = none) |

### 6 · Logistics – do we need 4 AGVs?
**For:** logistics and plant manager · **Refresh:** 5 min · **Best range:** last 7 days
**Question:** Is the AGV fleet the right size?

| Panel | What it shows |
|---|---|
| AGVs busy on average | Average number of AGVs that are not idle |
| Average transport lead time | Time from transport order to delivery |
| Open orders waiting (average / maximum) | Transport orders waiting for a free AGV |
| Where does each AGV's time go? | Moving, waiting (loading/unloading), charging, fault, idle |
| Transport orders waiting | Waiting orders over time |
| Battery level per AGV | Charge over time |
| Transport lead time | Lead time over time |

**In my data:** 2.0 of 4 busy, 76 s lead time, 0.25 orders waiting on average (max 5). AGV_04 is
idle 60 % of the time.

### Alerts (and how I avoid alarm fatigue)
Only two alarms, both **actionable** and **delayed**:
- `LongFault`: a machine has been in FAULT for more than **3 minutes**. Normal faults clear in 1–3
  min, so short faults do not page anyone. → maintenance.
- `DataOffline`: an OPC-UA server has been unreachable for more than **2 minutes**. → IT.

Alarms are UNS events (`…/alarm/<name>`, retained) and are shown on the live dashboard. I
deliberately do **not** alarm on every fault, every starved state or every threshold.

---

## 8. What I left out, and what I would do next

- **AGV fleet sizing:** dashboard 6 shows that on average only about 2 of the 4 AGVs are busy. To
  decide on 3 AGVs I would test with 3 or do a queueing analysis of the transport orders.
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
grafana/                    provisioning + 6 dashboards (generated by tools/build_dashboards.py)
tools/                      findings_report.sql, browse_nodes.py, build_dashboards.py
docs/FINDINGS.md            what I learned about Plant_A (final numbers, 34.6 h of data)
```

## 10. Troubleshooting
- **Port already allocated:** another stack (the lecture one) is still running → `docker compose down` there.
- **Grafana panels say "No data":** wait 1–2 minutes; check `docker compose logs timescale-sink`.
- **Gateway shows servers offline right after start:** normal for about 35 s while the simulation boots.
- **Changed the SQL in `db/init`?** It runs only on an empty database:
  `docker compose down -v` (**deletes data**), then `docker compose up -d`.
