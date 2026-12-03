# What I learned about Plant_A

Data basis: **34.6 hours** of observed plant time between 18 Nov and 1 Dec 2026, collected in
fragments. The simulation restarted about 20 times when the laptop was switched off, and there
was one disk-full crash. 1.18 M telemetry values, 325 k events and 183 k counter samples
(1.69 M rows, 200 MB after compression). Source: `tools/findings_report.sql`, run after
`tools/cleanup_counters.sql`.
*MES* = the MaterialFlow_Controller, the plant's own manufacturing execution system.

---

## 1. "Which line is really our bottleneck, and why?" — Line 2, limited by its own faults

| Line | Parts/h (documented) | Faults | Time in FAULT | Recalculated OEE |
|---|---|---|---|---|
| Line 1 (LH frame) | 49.8 (52) | 96 | 8.8 % | 74.3 % |
| **Line 2 (RH frame)** | **41.3 (44)** | **107** | **10.6 %** | 73.4 % |
| Line 3 (door panel) | 60.9 (63) | 83 | 8.5 % | 74.7 % |

- Line 2 is the slowest line, the furthest below its target (94 % vs about 96 % for the others)
  and the most fault-prone machine in the plant: MTBF 0.26 h, about one fault every 16 minutes
  of production. Its top causes are "Belt tension low" (21) and "Motor temperature high –
  Drive 5" (18).
- **Material is not the bottleneck.** No assembly line was ever STARVED or BLOCKED, which
  confirms the documentation. The lines lose their time to **faults (8.5–10.6 %)** and to idle
  time between runs (about 10 %).
- **QC has spare capacity:** it was STARVED 8.7 % and IDLE 13 % of the time, so it waits for
  the lines, not the other way round.
- **What would help:** preventive maintenance on Line 2's belt and Drive 5 (a third of its
  faults). Halving Line 2's fault time would bring it roughly to its target of 44 parts/h.

## 2. "Why do I see a press standing still when nothing is broken?" — setup and idle

| Press | Producing | Setup | Idle | Fault | Starved / blocked |
|---|---|---|---|---|---|
| InjectionMolding_1 (clips) | 91.2 % | 2.4 % | 2.5 % | 3.9 % | 0 % |
| InjectionMolding_2 (dashboard covers) | 93.7 % | 2.0 % | 1.8 % | 2.4 % | 0 % |
| InjectionMolding_3 (intake manifolds) | 88.7 % | 3.3 % | 3.9 % | 4.1 % | 0 % |

- A press that stands still without a fault is either **changing the mould (SETUP)** or has
  **no job (IDLE)**. Together that is 4–7 % of the time, as much as its faults.
- The condition agent makes this visible: it turns the raw machine state into one condition, so
  the timeline on the live dashboard shows blue (setup) or yellow (idle) instead of just "not
  running".
- *Not confirmed:* the documented "IMM_1 is blocked ~23 % of the time". I measured 0 % BLOCKED.
  Every restart refills the buffers from zero, and the clip aisle probably never filled up in my
  fragmented runs.

## 3. "Can I trust the reject numbers?" — at the lines yes, overall no: machines show 35 % of the scrap

**Where machine and MES agree.** At every line, press and QC, the machine's part counter minus the
MES count equals the machine's own rejects. For example, Line 1: 1 715 − 1 675 = 40, and the
machine reports 39 rejects. The machine counts every part, the MES counts good parts. Line
rejects (100) and MES line scrap (100) match exactly, and so do QC fails (56 / 56).

**Where they do not:**

| Source | Scrap / rejects |
|---|---|
| All machines' own reject counters (lines 100 + presses 130 + QC 56 + CNC **0**) | **286** |
| Scrap booked by the MES (`Shipping.ScrapTotal`) | **808** |

- **CNCs scrap about 1 part in 4 and report zero rejects.** The MES booked 56 scrapped parts at
  CNC_1 (25 %) and 59 at CNC_2 (25 %). This matches their 58 and 61 faults: almost every fault
  during machining destroys the part, and the machine has no reject counter.
- **Presses:** InjectionMolding_1 reports 63 rejects, but the MES booked 400 scrapped parts
  (IMM_2: 37 vs 63, IMM_3: 30 vs 74). The extra scrap happens after the part has left the
  press, so the press never counts it.
- **QC:** fail rate **2.4 %** (documented 2.2 %). It inspected **44 %** of the assemblies
  (2 315 of 5 236, documented "about half"). About 2 900 assemblies were shipped uninspected; at
  the same fail rate, roughly **70 defective assemblies left the plant**.

## 4. The machines' own OEE is wrong, worst at the presses

| | Reported by machine | Recalculated from raw signals |
|---|---|---|
| InjectionMolding_1 | 99.8 % | **81.7 %** |
| InjectionMolding_2 | 99.9 % | **86.4 %** |
| InjectionMolding_3 | 99.9 % | **81.5 %** |
| Lines 1 / 2 / 3 | 71.4 / 68.2 / 73.3 % | 74.3 / 73.4 / 74.7 % |

- The presses ignore their own faults, setup and idle time: they were PRODUCING only 89–94 % of
  the time.
- After every restart, the machines' reported OEE starts near 5 % and climbs to about 93 %, so it
  is a running average since start-up, not a shift KPI. That is why the lines' reported value is
  *lower* than the recalculated one: the machine's own number is wrong in both directions.

## 5. Maintenance

| Machine | Faults | MTTR | Top cause |
|---|---|---|---|
| AssemblyLine_2 | 107 | 2.0 min | Belt tension low (21) |
| AssemblyLine_1 | 96 | 1.9 min | **Safety gate open (25 = 26 %)** |
| AssemblyLine_3 | 83 | 2.1 min | Conveyor jam – station overload (15) |
| Robot_2_PickPlace | 80 | 1.0 min | Safety zone violation (15) |
| QualityStation | 18 | 1.1 min | Vision calibration lost (18) |

- "Safety gate open" is the most common fault on the assembly lines (50 of 286). It is a process
  or operator issue, not a broken machine, so it is cheap to address.
- MTTR is about 2 minutes everywhere, so the `LongFault` alarm triggers only after 3 minutes and
  normal faults page nobody.

## 6. "How much energy does one body frame cost?" — the meter cannot tell us

| Shift | Avg power | Assemblies per hour | kWh per assembly |
|---|---|---|---|
| Day | 809 kW | 91 | 5.0 |
| Afternoon | 675 kW | 95 | 4.3 |
| Night | 131 kW | **91** | 0.85 |
| Weekend | 89 kW | 77 | 0.55 |

- Energy follows the **shift timetable**, not production: the night shift makes as many
  assemblies per hour as the day shift at one sixth of the power.
- A regression of hourly energy on hourly output gives R² = 0.45 and a negative intercept
  (−54 kW), so a linear "kWh per part" model does not fit. The quietest hour measured was 83 kW.
- All-in average: **2.8 kWh per assembly** (14.6 MWh for 5 236 assemblies). HVAC is about 9 % of
  the plant load.
- **Recommendation:** "energy per body frame" needs sub-meters per line. One plant meter that
  follows a timetable cannot answer it.

## 7. "Are our AGVs a fleet of four because we need four?" — probably not

- The AGVs are not idle **59 / 53 / 45 / 40 %** of the time (AGV_01 to AGV_04), so on average
  **2.0 of 4** are working. This matches the documented ~50 %.
- Orders wait almost never: 0.25 open on average, at most 5. Average lead time is 76 s
  (documented 75 s), maximum 147 s.
- **Hypothesis:** 3 AGVs (about 66 % utilisation) would cope; 5 would not help. Test with 3
  before deciding, because of the short peaks with up to 5 waiting orders.
- *Assumption:* AGV status code 0 = IDLE.

## 8. Documentation vs data

| Documentation says | Data shows |
|---|---|
| Lines 52 / 44 / 63 parts/h | 49.8 / 41.3 / 60.9 (−3 to −6 %) ✓ |
| Presses 148 / 87 / 55 parts/h | 135.5 / 82.9 / 51.5 (−5 to −9 %) ✓ |
| CNC 7.5 / 6.5 parts/h | 6.5 / 6.8 (−13 % / +5 %) |
| QC 77 parts/h, inspects about half, fail rate 2.2 % | 66.9 parts/h (limited by supply), 44 %, 2.4 % ✓ |
| AGV fleet ~50 % busy, lead time ~75 s | 50 %, 76 s ✓ |
| Robot_1 does slightly more cycles than Line 1 | 1 819 vs 1 715 ✓ |
| Assembly lines never starved | 0 % ✓ |
| IMM_1 blocked ~23 % | 0 %, not reproducible in short runs |
| Process diagram: machining feeds assembly | ✗ the MES shows the lines' only inputs are blanks and clips |
| CNC_2 rotary A axis | ✗ published as `A_mm` (a rotary axis is in degrees) |
| Plant power 850 / 130 / 85 kW by shift | ✓, but independent of actual production (Section 6) |

## 9. Data quality lessons and corrections

1. **Counters restart at random values.** Each simulation restart re-seeds every counter, up or
   down (up to 52 resets per counter in this data). A naive rule that only treated a step
   backwards as a reset booked **696 phantom door panels in 20 minutes** in my first test.
2. **A crash can still create fake production.**
   - On 21 Nov, a disk-full crash let counter jumps through the old "> 1000" rule (+360 at
     AssemblyLine_2, +385 at CNC_Machine_1). The restart also replayed **595 counter rows**
     that were already stored, because Kafka delivers at least once.
   - I found it because my own hourly OEE showed **1200 %** for one hour.
   - Before the cleanup, this looked like a finding: "Line 2 over-counts by 52 %". It was not a
     machine problem but a pipeline problem, and I **withdrew it**.
   - Fix: part, cycle and trip counters may grow by at most 20 per sample (300 for others);
     `tools/cleanup_counters.sql` repaired the stored data.
3. **QC coverage:** a first 20-minute window suggested QC inspects "far less than half". With
   more data it is 44 %, as documented.
4. **The QC measurements are real:** 9 300+ samples per dimension, only about 4 % identical to the
   previous value, no frozen sensor. No value ever arrived with a bad OPC-UA status.

## 10. Limitations
- 34.6 h of data in fragments. Long-term effects (blocked presses, tool-wear trends, weekly
  patterns) need an uninterrupted run of at least 48 h.
- The scrap comparison treats the MES as the reference. That is plausible, because it agrees
  exactly with the lines and QC, but it is not proven for the presses.
