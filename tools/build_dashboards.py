"""Generates the Grafana dashboards in grafana/dashboards/*.json.

Dashboards are code: edit this file, run  python tools/build_dashboards.py,
restart grafana. Every panel's SQL lives here in one place.
"""
import json
import pathlib

OUT = pathlib.Path(__file__).resolve().parent.parent / "grafana" / "dashboards"
DS = {"type": "grafana-postgresql-datasource", "uid": "timescaledb"}
TF = "$__timeFrom()::timestamptz, $__timeTo()::timestamptz"

COND_COLORS = [("NO_DATA", "#8e8e8e"), ("PRODUCING", "green"), ("SETUP", "blue"),
               ("IDLE", "yellow"), ("STARVED", "orange"), ("BLOCKED", "purple"),
               ("FAULT", "red")]
CODE_MAPPING = [{"type": "value", "options": {
    str(i): {"text": name, "color": color, "index": i} for i, (name, color) in enumerate(COND_COLORS)}}]
TEXT_MAPPING = [{"type": "value", "options": {
    name: {"text": name, "color": color, "index": i} for i, (name, color) in enumerate(COND_COLORS)}}]
FIELD_COLORS = {"Producing": "green", "Setup": "blue", "Idle": "yellow", "Starved": "orange",
                "Blocked": "purple", "Fault": "red"}

ALL = []   # (dashboard file, panel title, sql) for testing


class Dash:
    def __init__(self, uid, title, description, time_from="now-24h", refresh="5m"):
        self.uid, self.title, self.description = uid, title, description
        self.time_from, self.refresh = time_from, refresh
        self.panels, self.y = [], 0

    def add(self, ptype, title, sql, w=24, h=8, x=0, fmt="table", desc="",
            field=None, options=None, overrides=None, newrow=True):
        if newrow and x == 0 and self.panels:
            self.y = max(p["gridPos"]["y"] + p["gridPos"]["h"] for p in self.panels)
        panel = {
            "id": len(self.panels) + 1, "type": ptype, "title": title, "description": desc,
            "gridPos": {"x": x, "y": self.y, "w": w, "h": h},
            "datasource": DS,
            "fieldConfig": {"defaults": field or {}, "overrides": overrides or []},
            "options": options or {},
        }
        if sql is not None:
            panel["targets"] = [{"refId": "A", "datasource": DS, "editorMode": "code",
                                 "format": fmt, "rawQuery": True, "rawSql": sql.strip()}]
            ALL.append((self.uid, title, sql.strip()))
        self.panels.append(panel)
        return panel

    def text(self, md, h=3):
        p = self.add("text", "", None, h=h, options={"mode": "markdown", "content": md})
        del p["datasource"]
        return p

    def write(self, filename):
        dash = {
            "uid": self.uid, "title": self.title, "description": self.description,
            "tags": ["Plant_A"], "timezone": "browser", "schemaVersion": 39,
            "editable": True, "refresh": self.refresh,
            "time": {"from": self.time_from, "to": "now"},
            "panels": self.panels,
        }
        (OUT / filename).write_text(json.dumps(dash, indent=2), encoding="utf-8")


def stat(unit="none", decimals=None, thresholds=None, color_mode="value"):
    field = {"unit": unit, "color": {"mode": "thresholds"},
             "thresholds": {"mode": "absolute",
                            "steps": thresholds or [{"color": "text", "value": None}]}}
    if decimals is not None:
        field["decimals"] = decimals
    return field, {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                   "colorMode": color_mode, "graphMode": "none", "textMode": "value_and_name",
                   "justifyMode": "center"}


def color_override(name, color):
    return {"matcher": {"id": "byName", "options": name},
            "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}]}


# =====================================================================
# 1. Shift leader - live
# =====================================================================
d = Dash("plant-a-live", "1 · Shift leader – live plant status",
         "What is running, what is stopped and why, right now.", "now-6h", "10s")

f, o = stat(decimals=0)
d.add("stat", "Assemblies produced today (since 00:00 UTC)", """
SELECT COALESCE(SUM(delta) FILTER (WHERE machine = 'AssemblyLine_1'), 0) AS "Line 1 · LH frame",
       COALESCE(SUM(delta) FILTER (WHERE machine = 'AssemblyLine_2'), 0) AS "Line 2 · RH frame",
       COALESCE(SUM(delta) FILTER (WHERE machine = 'AssemblyLine_3'), 0) AS "Line 3 · door panel"
FROM counter_sample
WHERE metric = 'Production.PartCounter' AND ts >= date_trunc('day', now())
""", w=12, h=5, field=f, options=o, desc="Sum of reset-safe counter deltas.")
f, o = stat("kwatt", 0)
d.add("stat", "Plant power now", """
SELECT value AS "Active power" FROM telemetry
WHERE machine = 'PowerMonitor' AND metric = 'Power.Active_kW' ORDER BY ts DESC LIMIT 1
""", w=4, h=5, x=12, field=f, options=o, newrow=False)
f, o = stat(decimals=0, thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}],
            color_mode="background")
d.add("stat", "Machines in FAULT", """
SELECT COUNT(*) AS "in fault" FROM current_condition WHERE condition = 'FAULT'
""", w=4, h=5, x=16, field=f, options=o, newrow=False)
f, o = stat("s", 0, [{"color": "green", "value": None}, {"color": "orange", "value": 90},
                      {"color": "red", "value": 180}], "background")
d.add("stat", "Oldest data (worst machine)", """
SELECT MAX(seconds_ago) AS "seconds since last value" FROM dq_freshness
""", w=4, h=5, x=20, field=f, options=o, newrow=False,
      desc="Green < 90 s (quiet machines send a heartbeat every 60 s). If this turns red, a server or the pipeline is down: see the Data Quality dashboard.")

d.add("state-timeline", "Machine condition: green producing · blue setup · yellow idle · orange starved · purple blocked · red fault · grey no data", """
WITH ev AS (
  SELECT ts, machine, value_num,
         LEAD(ts) OVER (PARTITION BY machine ORDER BY ts) AS next_ts
  FROM state_event
  WHERE class = 'derived' AND metric = 'Condition' AND $__timeFilter(ts))
SELECT ts AS time, machine AS metric, value_num AS value FROM ev
UNION ALL
-- no event for > 90 s (heartbeat is 60 s) = pipeline or laptop was off: draw NO DATA
SELECT ts + INTERVAL '90 seconds', machine, 0 FROM ev
WHERE (next_ts IS NULL AND ts + INTERVAL '90 seconds' < now())
   OR next_ts - ts > INTERVAL '90 seconds'
ORDER BY 1
""", h=11, fmt="time_series",
      field={"mappings": CODE_MAPPING, "color": {"mode": "thresholds"},
             # colour by threshold on the numeric code (0..6): works even where Grafana
             # ignores the colour of a value mapping
             "thresholds": {"mode": "absolute", "steps": [
                 {"color": color, "value": None if i == 0 else i}
                 for i, (_, color) in enumerate(COND_COLORS)]},
             "min": 0, "max": 6,
             "custom": {"fillOpacity": 85, "lineWidth": 0, "spanNulls": True}},
      options={"showValue": "never", "mergeValues": True, "rowHeight": 0.85, "alignValue": "left",
               "legend": {"showLegend": False}},
      desc="PRODUCING green · SETUP blue (heating, tool change) · IDLE yellow · STARVED orange "
           "(waiting for material = upstream problem) · BLOCKED purple (output full = downstream "
           "problem) · FAULT red · NO DATA grey.")

d.add("table", "Current condition per machine", """
WITH ev AS (
  SELECT machine, value_text, ts,
         LAG(value_text) OVER (PARTITION BY machine ORDER BY ts) AS prev
  FROM state_event
  WHERE class = 'derived' AND metric = 'Condition' AND ts > now() - INTERVAL '1 day'),
since AS (
  SELECT DISTINCT ON (machine) machine, ts FROM ev
  WHERE prev IS DISTINCT FROM value_text ORDER BY machine, ts DESC)
SELECT c.machine AS "Machine", c.condition AS "Condition",
       ROUND(EXTRACT(EPOCH FROM now() - s.ts) / 60) AS "Minutes in condition",
       c.order_no AS "Order", c.article AS "Article"
FROM current_condition c LEFT JOIN since s USING (machine)
ORDER BY c.machine
""", w=12, h=11, field={"mappings": TEXT_MAPPING},
      overrides=[{"matcher": {"id": "byName", "options": "Condition"},
                  "properties": [{"id": "custom.cellOptions", "value": {"type": "color-background"}}]}])
d.add("table", "Active alarms", """
SELECT machine AS "Machine", alarm AS "Alarm", ts AS "Raised at" FROM active_alarms ORDER BY ts DESC
""", w=12, h=4, x=12, newrow=False,
      desc="LongFault = in FAULT > 3 min (call maintenance). DataOffline = no OPC-UA data > 2 min.")
p = d.add("table", "Faults in the selected time range", """
SELECT ts AS "Time", machine AS "Machine", value_text AS "Fault message", order_no AS "Order"
FROM state_event
WHERE metric = 'Status.FaultMessage' AND COALESCE(value_text, '') <> '' AND $__timeFilter(ts)
ORDER BY ts DESC LIMIT 100
""", w=12, h=7, x=12, newrow=False)
p["gridPos"]["y"] += 4

GAP = {"insertNulls": 180000, "spanNulls": False}   # no data for > 3 min = break the line
for title, pattern, desc in [
        ("Clips waiting in front of each line", "CLIP",
         "Plastic clips from InjectionMolding_1 in the line-side buffer (units)."),
        ("Steel / panel blanks waiting in front of each line", "BLANK",
         "Metal blanks from the warehouse in the line-side buffer (units). If this hits 0, "
         "the line becomes STARVED.")]:
    d.add("timeseries", title, f"""
SELECT time_bucket('1 minute', ts) AS time,
       split_part(replace(metric, 'Stations.', ''), '.', 1) AS metric, AVG(value) AS value
FROM telemetry
WHERE machine = 'MaterialFlow_Controller' AND metric ~ '^Stations\\.AssemblyLine_\\d\\.Input\\.'
  AND metric LIKE '%{pattern}%' AND $__timeFilter(ts)
GROUP BY 1, 2 ORDER BY 1
""", w=8, h=8, x=0 if pattern == "CLIP" else 8, fmt="time_series", newrow=(pattern == "CLIP"),
          desc=desc, field={"min": 0, "custom": dict(GAP)})
d.add("timeseries", "Assemblies per hour", """
SELECT bucket AS time, machine AS metric, SUM(produced) AS value
FROM counter_1h
WHERE metric = 'Production.PartCounter' AND machine LIKE 'AssemblyLine_%' AND $__timeFilter(bucket)
GROUP BY 1, 2 ORDER BY 1
""", w=8, h=8, x=16, fmt="time_series", newrow=False,
      field={"custom": {"drawStyle": "bars", "fillOpacity": 60, "barAlignment": -1}},
      desc="Machine counters. Note: AssemblyLine_2's own counter over-counts by ~50 % compared "
           "with the MES (see Quality dashboard).")
d.write("01_shift_leader_live.json")

# =====================================================================
# 2. Plant manager - performance & bottleneck
# =====================================================================
d = Dash("plant-a-performance", "2 · Plant manager – OEE & bottleneck",
         "Real OEE recalculated from raw signals, compared with the OEE the machines report.")
d.text("**How to read this.** *Availability* = time PRODUCING ÷ observed time (hours without data are "
       "excluded). *Performance* = parts × documented ideal cycle ÷ time producing (empty when the "
       "documentation gives no fixed cycle). *Quality* = (parts − own rejects) ÷ parts. "
       "**STARVED** = waiting for material → the problem is *upstream*. **BLOCKED** = output buffer "
       "full → the problem is *downstream*.", h=3)
d.add("barchart", "Recalculated OEE vs OEE reported by the machine", f"""
SELECT machine, ROUND((100 * oee)::numeric, 1) AS "OEE recalculated",
       ROUND((100 * reported_oee)::numeric, 1) AS "OEE reported by machine"
FROM oee({TF}) WHERE oee IS NOT NULL OR reported_oee IS NOT NULL ORDER BY machine
""", w=12, h=9, field={"unit": "percent", "min": 0},
      options={"xField": "machine", "orientation": "horizontal", "showValue": "auto",
               "legend": {"showLegend": True, "placement": "bottom", "displayMode": "list"}},
      overrides=[color_override("OEE recalculated", "blue"),
                 color_override("OEE reported by machine", "#8e8e8e")])
d.add("barchart", "Where does the time go? (share of observed time)", f"""
SELECT machine, producing_pct AS "Producing", setup_pct AS "Setup", idle_pct AS "Idle",
       starved_pct AS "Starved", blocked_pct AS "Blocked", fault_pct AS "Fault"
FROM oee({TF}) ORDER BY producing_pct
""", w=12, h=9, x=12, newrow=False, field={"unit": "percent", "min": 0, "max": 100},
      options={"xField": "machine", "orientation": "horizontal", "stacking": "normal",
               "showValue": "never",
               "legend": {"showLegend": True, "placement": "bottom", "displayMode": "list"}},
      overrides=[color_override(k, v) for k, v in FIELD_COLORS.items()],
      desc="Sorted: the machine with the least producing time is at the top.")
d.add("table", "OEE breakdown per machine", f"""
SELECT machine AS "Machine", line AS "Line",
       availability AS "Availability", performance AS "Performance", quality AS "Quality",
       oee AS "OEE (recalc.)", reported_oee AS "OEE (machine)",
       parts AS "Parts", parts_per_h AS "Parts/h observed", documented_pph AS "Parts/h documented",
       planned_h AS "Observed h", no_data_h AS "No-data h"
FROM oee({TF}) ORDER BY machine
""", h=9, field={"decimals": 1},
      overrides=[{"matcher": {"id": "byRegexp", "options": "Availability|Performance|Quality|OEE.*"},
                  "properties": [{"id": "unit", "value": "percentunit"},
                                 {"id": "custom.cellOptions",
                                  "value": {"type": "color-text"}},
                                 {"id": "thresholds", "value": {"mode": "absolute", "steps": [
                                     {"color": "red", "value": None}, {"color": "orange", "value": 0.6},
                                     {"color": "green", "value": 0.85}, {"color": "purple", "value": 1.01}]}}]}],
      desc="Purple = above 100 %: the machine is faster than its documented ideal cycle, so the "
           "documentation (or the machine's counter) is wrong.")
d.add("timeseries", "OEE per hour – assembly lines (solid = recalculated, dashed = machine)", f"""
SELECT hour AS time, machine || ' recalculated' AS metric, 100 * oee AS value
FROM oee_hourly({TF}) WHERE machine LIKE 'AssemblyLine_%'
UNION ALL
SELECT hour, machine || ' machine', 100 * reported_oee
FROM oee_hourly({TF}) WHERE machine LIKE 'AssemblyLine_%'
ORDER BY 1
""", w=12, h=9, fmt="time_series", field={"unit": "percent", "min": 0},
      overrides=[{"matcher": {"id": "byRegexp", "options": ".* machine"},
                  "properties": [{"id": "custom.lineStyle",
                                  "value": {"fill": "dash", "dash": [10, 10]}}]}])
d.add("table", "Maintenance: faults, MTTR, MTBF", f"""
SELECT machine AS "Machine", faults AS "Faults", fault_min AS "Fault minutes",
       mttr_min AS "MTTR (min)", mtbf_h AS "MTBF (producing h)", last_fault_message AS "Last fault"
FROM fault_stats({TF})
""", w=12, h=9, x=12, newrow=False, field={"decimals": 1})
d.write("02_plant_manager_oee.json")

# =====================================================================
# 3. Quality - can we trust the reject numbers?
# =====================================================================
d = Dash("plant-a-quality", "3 · Quality – can we trust the reject numbers?",
         "Every source of produced / inspected / rejected / scrapped quantities side by side.")
d.text("Rejects are counted in **four places**: the machine's own RejectCounter, the MES "
       "(MaterialFlow `Scrapped`), the QC station (`TotalFailed`) and plant-wide scrap "
       "(`Shipping.ScrapTotal`). QC only inspects a **sample** of the assemblies, so its fail rate is an "
       "estimate, not a count.", h=3)
d.add("table", "Reconciliation (selected time range)", f"""
SELECT step AS "Step", source AS "Source", quantity AS "Quantity"
FROM reject_reconciliation({TF}) ORDER BY sort
""", w=12, h=10, field={"decimals": 0})
f, o = stat("percent", 1)
d.add("stat", "Inspection coverage (inspected ÷ produced)", f"""
WITH r AS (SELECT * FROM reject_reconciliation({TF}))
SELECT 100 * (SELECT quantity FROM r WHERE sort = 5) / NULLIF((SELECT quantity FROM r WHERE sort = 1), 0)
       AS "coverage"
""", w=6, h=5, x=12, field=f, options=o, newrow=False)
d.add("stat", "QC fail rate (of inspected)", f"""
WITH r AS (SELECT * FROM reject_reconciliation({TF}))
SELECT 100 * (SELECT quantity FROM r WHERE sort = 7) / NULLIF((SELECT quantity FROM r WHERE sort = 5), 0)
       AS "fail rate"
""", w=6, h=5, x=18, field=f, options=o, newrow=False, desc="Documentation claims 2.2 %.")
p = d.add("stat", "Line reject rate (machines' own counter)", f"""
WITH r AS (SELECT * FROM reject_reconciliation({TF}))
SELECT 100 * (SELECT quantity FROM r WHERE sort = 3) / NULLIF((SELECT quantity FROM r WHERE sort = 1), 0)
       AS "line rejects"
""", w=6, h=5, x=12, field=f, options=o, newrow=False)
p["gridPos"]["y"] += 5
p = d.add("stat", "Estimated scrap not caught (uninspected × QC fail rate)", f"""
WITH r AS (SELECT * FROM reject_reconciliation({TF}))
SELECT ((SELECT quantity FROM r WHERE sort = 1) - (SELECT quantity FROM r WHERE sort = 5))
       * (SELECT quantity FROM r WHERE sort = 7) / NULLIF((SELECT quantity FROM r WHERE sort = 5), 0)
       AS "assemblies"
""", w=6, h=5, x=18, field=stat("none", 0)[0], options=o, newrow=False,
      desc="Uninspected assemblies are shipped. If they fail at the same rate as the inspected "
           "sample, this many bad parts left the plant.")
p["gridPos"]["y"] += 5
d.add("table", "Does each machine count the same as the MES?", f"""
SELECT machine AS "Machine", machine_count AS "Machine counter", mes_count AS "MES (MaterialFlow)",
       difference AS "Difference", machine_rejects AS "Machine rejects",
       mes_scrapped AS "MES scrapped", counter_resets AS "Counter resets"
FROM counter_agreement({TF})
""", h=8, field={"decimals": 0})
d.add("timeseries", "QC measurements – deviation from nominal (mm)", """
SELECT ts AS time, split_part(metric, '.', 2) AS metric,
       value - CASE split_part(metric, '.', 2) WHEN 'Length' THEN 150 WHEN 'Width' THEN 80
                    WHEN 'Height' THEN 30 WHEN 'BoreDia' THEN 12 ELSE 0 END AS value
FROM telemetry
WHERE machine = 'QualityStation' AND metric LIKE 'Measurements.%.Value_mm' AND $__timeFilter(ts)
ORDER BY 1
""", w=12, h=9, fmt="time_series",
      field={"unit": "lengthmm", "custom": {"drawStyle": "points", "pointSize": 4}})
d.add("table", "Measurement statistics (frozen / implausible values?)", f"""
SELECT measurement AS "Measurement", samples AS "Samples", distinct_values AS "Distinct values",
       mean AS "Mean", stddev AS "Std dev", pct_identical_to_previous AS "% same as previous"
FROM dq_qc_measurements({TF})
""", w=12, h=9, x=12, newrow=False, field={"decimals": 4})
d.add("barchart", "Defect types logged by QC", """
SELECT value_text AS defect, COUNT(*) AS "logged"
FROM state_event
WHERE machine = 'QualityStation' AND metric = 'Results.LastDefectType'
  AND COALESCE(value_text, '') <> '' AND $__timeFilter(ts)
GROUP BY 1 ORDER BY 2 DESC
""", w=12, h=8, options={"xField": "defect", "orientation": "horizontal", "showValue": "auto",
                         "legend": {"showLegend": False}},
      desc="Counted from changes of LastDefectType. Two identical defects in a row produce no "
           "change, so this undercounts. Compare with TotalFailed in the reconciliation.")
d.write("03_quality_reject_trust.json")

# =====================================================================
# 4. Energy
# =====================================================================
d = Dash("plant-a-energy", "4 · Energy – what does one assembly cost?",
         "Only one plant-level meter exists, so energy per part is an estimate.")
d.text("Plant_A has **one** power meter. *All-in* = plant kWh ÷ assemblies. *Marginal* = slope of a "
       "regression of hourly kWh on hourly assemblies (what one extra part costs). *Base load* = the "
       "intercept (kW drawn even with zero output). R² shows how much of the energy is explained by "
       "production at all.", h=3)
for i, (col, title, unit, dec) in enumerate([
        ("kwh", "Plant energy", "kwatth", 0),
        ("kwh_per_assembly_all_in", "kWh per assembly (all-in)", "kwatth", 2),
        ("kwh_per_assembly_marginal", "kWh per extra assembly (marginal)", "kwatth", 2),
        ("base_load_kw", "Base load (zero output)", "kwatt", 0),
        ("r2", "R² energy ~ output", "none", 2),
        ("hvac_share", "HVAC compressor share", "percentunit", 1)]):
    f, o = stat(unit, dec)
    d.add("stat", title, f'SELECT {col} AS "{title}" FROM energy_summary({TF})',
          w=4, h=5, x=4 * i, field=f, options=o, newrow=(i == 0))
d.add("timeseries", "Energy and output per hour", f"""
SELECT hour AS time, kwh AS "Plant energy (kWh)", assemblies AS "Assemblies"
FROM energy_hourly({TF}) ORDER BY 1
""", w=16, h=9, fmt="time_series",
      field={"custom": {"drawStyle": "bars", "fillOpacity": 50}},
      overrides=[{"matcher": {"id": "byName", "options": "Assemblies"},
                  "properties": [{"id": "custom.axisPlacement", "value": "right"},
                                 {"id": "custom.drawStyle", "value": "line"},
                                 {"id": "custom.lineWidth", "value": 2}]}])
d.add("table", "Energy by shift", f"""
SELECT shift AS "Shift", hours AS "Hours", kwh AS "kWh", avg_kw AS "Avg kW",
       assemblies AS "Assemblies", kwh_per_assembly AS "kWh / assembly"
FROM energy_by_shift({TF})
""", w=8, h=9, x=16, newrow=False, field={"decimals": 1})
d.add("timeseries", "Plant power vs HVAC compressor (5 min average)", """
SELECT time_bucket('5 minutes', ts) AS time,
       AVG(value) FILTER (WHERE machine = 'PowerMonitor' AND metric = 'Power.Active_kW') AS "Plant kW",
       AVG(value) FILTER (WHERE machine = 'HVAC_System' AND metric = 'Compressor.Power_kW') AS "HVAC compressor kW"
FROM telemetry
WHERE machine IN ('PowerMonitor', 'HVAC_System') AND metric IN ('Power.Active_kW', 'Compressor.Power_kW')
  AND $__timeFilter(ts)
GROUP BY 1 ORDER BY 1
""", h=8, fmt="time_series", field={"unit": "kwatt", "custom": dict(GAP)})
d.write("04_energy.json")

# =====================================================================
# 5. Data quality & pipeline health
# =====================================================================
d = Dash("plant-a-dq", "5 · Data quality & pipeline health",
         "Can the numbers on the other dashboards be trusted right now?", "now-24h", "30s")
d.add("table", "Freshness per machine", """
SELECT machine AS "Machine", machine_type AS "Type", connection AS "OPC-UA connection",
       last_seen AS "Last value", seconds_ago AS "Seconds ago"
FROM dq_freshness ORDER BY seconds_ago DESC NULLS FIRST
""", w=12, h=10,
      overrides=[{"matcher": {"id": "byName", "options": "Seconds ago"},
                  "properties": [{"id": "decimals", "value": 0},
                                 {"id": "custom.cellOptions", "value": {"type": "color-background"}},
                                 {"id": "thresholds", "value": {"mode": "absolute", "steps": [
                                     {"color": "green", "value": None}, {"color": "orange", "value": 90},
                                     {"color": "red", "value": 180}]}}]}])
d.add("timeseries", "Rows ingested per minute (gaps = data lost)", """
SELECT time_bucket('1 minute', ts) AS time, 'telemetry' AS metric, COUNT(*)::float8 AS value
FROM telemetry WHERE $__timeFilter(ts) GROUP BY 1
UNION ALL
SELECT time_bucket('1 minute', ts), 'state events', COUNT(*) FROM state_event WHERE $__timeFilter(ts) GROUP BY 1
UNION ALL
SELECT time_bucket('1 minute', ts), 'counters', COUNT(*) FROM counter_sample WHERE $__timeFilter(ts) GROUP BY 1
ORDER BY 1
""", w=12, h=10, x=12, newrow=False, fmt="time_series",
      field={"custom": dict(GAP)})
d.add("table", "Counter resets detected (restart of a machine or the simulation)", f"""
SELECT ts AS "Time", machine AS "Machine", metric AS "Counter", new_value AS "Restarted at value"
FROM dq_counter_resets({TF})
""", w=12, h=8, desc="A reset is a step backwards or a jump > 1000. The delta of that sample is set "
                     "to 0, so daily totals are not distorted.")
d.add("table", "Documentation vs data", f"""
SELECT machine AS "Machine", documented_pph AS "Documented parts/h", observed_pph AS "Observed parts/h",
       deviation_pct AS "Deviation %", ideal_cycle_s AS "Documented cycle s",
       observed_cycle_s AS "Observed s per part while producing"
FROM dq_docs_vs_data({TF})
""", w=12, h=8, x=12, newrow=False, field={"decimals": 1})
d.add("timeseries", "Machine-reported OEE (raw) – note the ramp after every restart", """
SELECT time_bucket('1 minute', ts) AS time, machine AS metric, AVG(value) AS value
FROM telemetry
WHERE metric = 'Production.OEE_pct' AND $__timeFilter(ts)
GROUP BY 1, 2 ORDER BY 1
""", w=12, h=8, fmt="time_series", field={"unit": "percent", "custom": dict(GAP)},
      desc="If the reported OEE starts near 0 after a restart and climbs slowly, it is a running "
           "average since start-up, not a per-shift KPI.")
d.add("timeseries", "Energy counters: machine 'Today' vs our reset-safe sum", """
SELECT time_bucket('1 minute', ts) AS time, 'Energy.Today_kWh (machine)' AS metric, AVG(value) AS value
FROM telemetry WHERE machine = 'PowerMonitor' AND metric = 'Energy.Today_kWh' AND $__timeFilter(ts)
GROUP BY 1
ORDER BY 1
""", w=12, h=8, x=12, newrow=False, fmt="time_series", field={"unit": "kwatth"},
      desc="Today_kWh should only reset at midnight. Drops at other times = the meter's own "
           "'today' counter is not trustworthy.")
d.add("barchart", "Hours without data per machine (selected range)", f"""
SELECT machine, no_data_h AS "hours without data" FROM oee({TF}) ORDER BY no_data_h DESC
""", w=12, h=8, field={"decimals": 2},
      options={"xField": "machine", "orientation": "horizontal", "showValue": "auto",
               "legend": {"showLegend": False}})
d.add("table", "OPC-UA values with bad quality status", """
SELECT machine AS "Machine", metric AS "Metric", quality AS "Status", COUNT(*) AS "Samples"
FROM (SELECT machine, metric, quality FROM telemetry WHERE quality <> 'Good' AND $__timeFilter(ts)
      UNION ALL
      SELECT machine, metric, quality FROM state_event WHERE quality <> 'Good' AND $__timeFilter(ts)) q
GROUP BY 1, 2, 3 ORDER BY 4 DESC LIMIT 50
""", w=12, h=8, x=12, newrow=False)
d.write("05_data_quality.json")

# =====================================================================
# 6. Logistics - do we need 4 AGVs?
# =====================================================================
d = Dash("plant-a-logistics", "6 · Logistics – do we need 4 AGVs?",
         "How busy the AGV fleet is and whether transport orders have to wait.")
d.text("AGV status codes follow the documented order: 0 IDLE · 1 MOVING · 2 WAITING (loading / "
       "unloading) · 3 CHARGING · 4 FAULT. An AGV is *busy* when it is not IDLE. **Open orders** = "
       "transport orders waiting for a free AGV: if this is almost always 0, the fleet is larger "
       "than needed.", h=3)
AGV_EV = """WITH ev AS (
  SELECT split_part(metric, '.', 1) AS agv, value_num AS code, ts,
         LEAST(LEAD(ts) OVER (PARTITION BY metric ORDER BY ts),
               ts + INTERVAL '10 minutes', $__timeTo()::timestamptz) AS next_ts
  FROM state_event
  WHERE machine = 'AGV_Controller' AND metric ~ '^AGV_\\d+\\.Status$' AND $__timeFilter(ts)),
d AS (SELECT agv, code, EXTRACT(EPOCH FROM next_ts - ts) AS s FROM ev WHERE next_ts > ts)
"""
f, o = stat(decimals=1)
d.add("stat", "AGVs busy on average (of 4)", AGV_EV + """
SELECT SUM(s) FILTER (WHERE code <> 0) / NULLIF(SUM(s) / COUNT(DISTINCT agv), 0) AS "busy AGVs" FROM d
""", w=6, h=5, field=f, options=o,
      desc="Sum of the busy shares of all AGVs. 2.0 means: on average two AGVs work, two wait.")
f, o = stat("s", 0)
d.add("stat", "Average transport lead time", """
SELECT AVG(value) AS "lead time" FROM telemetry
WHERE machine = 'MaterialFlow_Controller' AND metric = 'Orders.AvgLeadTime_s' AND $__timeFilter(ts)
""", w=6, h=5, x=6, field=f, options=o, newrow=False, desc="Documentation: ~75 s.")
f, o = stat(decimals=2)
d.add("stat", "Open orders waiting (average)", """
SELECT AVG(value) AS "avg open" FROM telemetry
WHERE machine = 'MaterialFlow_Controller' AND metric = 'Orders.Open' AND $__timeFilter(ts)
""", w=6, h=5, x=12, field=f, options=o, newrow=False)
f, o = stat(decimals=0)
d.add("stat", "Open orders waiting (maximum)", """
SELECT MAX(value) AS "max open" FROM telemetry
WHERE machine = 'MaterialFlow_Controller' AND metric = 'Orders.Open' AND $__timeFilter(ts)
""", w=6, h=5, x=18, field=f, options=o, newrow=False)
d.add("barchart", "Where does each AGV's time go?", AGV_EV + """
SELECT agv,
       100 * SUM(s) FILTER (WHERE code = 1) / SUM(s) AS "Moving",
       100 * SUM(s) FILTER (WHERE code = 2) / SUM(s) AS "Waiting",
       100 * SUM(s) FILTER (WHERE code = 3) / SUM(s) AS "Charging",
       100 * SUM(s) FILTER (WHERE code = 4) / SUM(s) AS "Fault",
       100 * SUM(s) FILTER (WHERE code = 0) / SUM(s) AS "Idle"
FROM d GROUP BY agv ORDER BY agv
""", w=12, h=9, field={"unit": "percent", "min": 0, "max": 100},
      options={"xField": "agv", "orientation": "horizontal", "stacking": "normal",
               "showValue": "never",
               "legend": {"showLegend": True, "placement": "bottom", "displayMode": "list"}},
      overrides=[color_override("Moving", "green"), color_override("Waiting", "blue"),
                 color_override("Charging", "purple"), color_override("Fault", "red"),
                 color_override("Idle", "yellow")],
      desc="If the last AGV is idle most of the time, the fleet could be smaller.")
d.add("timeseries", "Transport orders waiting for an AGV", """
SELECT time_bucket('5 minutes', ts) AS time, MAX(value) AS "open orders (max per 5 min)"
FROM telemetry
WHERE machine = 'MaterialFlow_Controller' AND metric = 'Orders.Open' AND $__timeFilter(ts)
GROUP BY 1 ORDER BY 1
""", w=12, h=9, x=12, newrow=False, fmt="time_series",
      field={"min": 0, "custom": {"drawStyle": "bars", "fillOpacity": 60, **GAP}})
d.add("timeseries", "Battery level per AGV", """
SELECT time_bucket('1 minute', ts) AS time, split_part(metric, '.', 1) AS metric, AVG(value) AS value
FROM telemetry
WHERE machine = 'AGV_Controller' AND metric ~ '^AGV_\\d+\\.Battery_pct$' AND $__timeFilter(ts)
GROUP BY 1, 2 ORDER BY 1
""", w=12, h=8, fmt="time_series", field={"unit": "percent", "min": 0, "max": 100, "custom": dict(GAP)})
d.add("timeseries", "Transport lead time (s)", """
SELECT time_bucket('5 minutes', ts) AS time, AVG(value) AS "avg lead time"
FROM telemetry
WHERE machine = 'MaterialFlow_Controller' AND metric = 'Orders.AvgLeadTime_s' AND $__timeFilter(ts)
GROUP BY 1 ORDER BY 1
""", w=12, h=8, x=12, newrow=False, fmt="time_series", field={"unit": "s", "custom": dict(GAP)})
d.write("06_logistics_agv.json")

if __name__ == "__main__":
    print(f"wrote dashboards to {OUT}")
    json.dump([{"uid": u, "title": t, "sql": s} for u, t, s in ALL],
              open(OUT.parent.parent / "tools" / "panel_queries.json", "w"), indent=1)
