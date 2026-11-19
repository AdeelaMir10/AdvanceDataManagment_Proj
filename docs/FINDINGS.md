# What we learned about Plant_A

Status: **preliminary**. These findings come from about 1.5 hours of test runs on 18 Nov, including
two deliberate simulation restarts. Findings marked ⏳ need the multi-day data from the running system
before we present numbers. Confirm each with `tools/findings_report.sql`.

## A. The machines' own numbers cannot be taken at face value

**A1. The reported OEE is a running average since start-up, not a shift KPI.**
After a simulation start, AssemblyLine_1 reported **5.4 %** OEE and climbed to **93.3 %** within
4.5 minutes, while the line was running normally the whole time (AssemblyLine_3: 4.6 % → 91.4 %).
A KPI that depends on when the machine was last restarted cannot be compared between shifts.
→ Dashboard 5, "Machine-reported OEE (raw)".

**A2. The injection molding machines report ~100 % OEE.** IMM_1 showed **99.82 %** while it was still
heating, and IMM_1–3 reported 99.8–100 % throughout. Our recalculation, which counts heating and
waiting as lost time, gave 34–80 % in the same short windows. ⏳ Confirm on multi-day data:
recalculated vs reported per press.

**A3. Counters are re-seeded at random on every restart, up *and* down.**
Examples from one restart: IMM_1 PartCounter 26 372 → 8 739, IMM_3 17 354 → **35 673**, QC
TotalInspected 2 662 → 4 402, plant Energy.Total_kWh 278 821 → 236 361.
- A "max − min" daily report would be wrong in both directions.
- Our first test run used the naive rule ("only a step backwards is a reset"). It booked
  **696 door panels in 20 minutes**, 37 × the documented rate, plus 58 phantom line rejects and 45
  phantom QC fails, all from one restart.
- Fix: a step backwards, a jump > 1000, or the first value after a reconnect is a new baseline
  (delta 0, `reset = true`). With this rule the same kind of restart produced zero phantom parts,
  and the machine and MES counters agreed exactly.

**A4. The power meter's `Energy.Today_kWh` is not a daily counter.** It restarts with the
simulation, not at midnight (3.7 kWh at 08:56 right after a start). Daily energy must come from
reset-safe deltas of `Total_kWh`.

## B. Quality: what the reject numbers really cover

**B1. The CNC machines have no reject counter at all.** When CNC_Machine_2 faulted
("Door interlock fault"), the MES (MaterialFlow `Stations.CNC_Machine_2.Scrapped`) booked **1
scrapped part**. The machine itself has no node that reports it. Machine-reported reject numbers
miss machining scrap entirely.

**B2. QC inspects far less than "about half".** ⏳ In our short runs QC inspected 2 of 8 and 5 of 9
assemblies, and QC was **STARVED 47–73 %** of the time. Assemblies are sent to QC only when an output
container is full (push clearance), not when QC has capacity. So the documented 77 parts/h
inspection capacity is not the limit; the logistics rule is. Every uninspected assembly is shipped
without inspection. Dashboard 3 estimates how many bad parts left the plant at the QC fail rate.

**B3. Counting defect types by "LastDefectType" changes undercounts.** Two identical defects in a
row produce no data change. Defect statistics must be checked against `TotalFailed`.

## C. Documentation vs data

**C1. The process overview diagram is wrong about machining.** FACTORY_PROCESS.md draws Machining
feeding Body Assembly. The MES shows the assembly lines' only inputs are blanks and clips
(`Stations.AssemblyLine_x.Input.STEEL-BLANK | PANEL-BLANK | CLIP-INTERIOR-PP-GY`). CNC parts go
straight to staging, as the text of the same document says.

**C2. CNC_Machine_2 publishes its rotary A axis as `Axes/A_mm`.** A rotary axis is measured in
degrees, so the unit in the node name is wrong.

**C3. ⏳ Throughput vs documentation.** First windows: assembly lines 31–62 parts/h (documented
44–63), IMMs at 55–90 % of the documented output, QC 25–40 /h (documented 77). Needs 24 h+ to be fair
(batches, mold changes, faults).

**C4. ⏳ Robot vs line.** The docs say Robot_1 does ~56 cycles/h vs ~52 line parts/h, "not
synchronised". First window: Robot_1 4 cycles vs AssemblyLine_1 2 parts. Check whether the gap is
systematic.

**C5. ⏳ IMM_1 "4-cavity mold" vs counter.** PartCounter and MES CyclesCompleted both rose by 1 per
shot. Either the counter counts shots, not clips, or the mold is single-cavity.

## D. To investigate with the multi-day data (sections in `findings_report.sql`)
- Section 1: which machine has the lowest PRODUCING share, and is it starved (upstream) or blocked
  (downstream)? Docs claim IMM_1 is blocked ~23 % of the time and assembly lines are never starved.
- Section 4: is energy driven by production (R² high) or by the shift timetable (R² low)? The docs
  describe a shift-based load profile (850 kW day, 130 kW night, 85 kW weekend). If production does
  not follow the same schedule, "energy per part" is mostly base load.
- Section 7: AGV busy share and order lead time vs the documented ~50 % and ~75 s.
