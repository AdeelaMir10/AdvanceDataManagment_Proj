-- =====================================================================
--  Findings report: run on Friday/Saturday against everything collected.
--  docker compose exec timescaledb psql -U plant -d plant -f /tools/findings_report.sql > findings.txt
-- =====================================================================
\pset pager off
\pset null '-'
\set from '(SELECT MIN(ts) FROM state_event)'
\set to   'now()'

\echo '=== 0. How much data do we have? ==='
SELECT MIN(ts) AS first_value, MAX(ts) AS last_value,
       ROUND(EXTRACT(EPOCH FROM MAX(ts) - MIN(ts)) / 3600.0, 1) AS hours,
       (SELECT COUNT(*) FROM telemetry) AS telemetry_rows,
       (SELECT COUNT(*) FROM state_event) AS state_rows,
       (SELECT COUNT(*) FROM counter_sample) AS counter_rows,
       pg_size_pretty(pg_database_size('plant')) AS db_size
FROM state_event;

\echo '=== 1. OEE recalculated vs reported, and where the time goes ==='
SELECT machine, ROUND(availability::numeric, 3) AS a, ROUND(performance::numeric, 3) AS p,
       ROUND(quality::numeric, 4) AS q, ROUND(oee::numeric, 3) AS oee,
       ROUND(reported_oee::numeric, 3) AS reported, parts, rejects,
       ROUND(parts_per_h::numeric, 1) AS pph, documented_pph AS doc_pph,
       ROUND(producing_pct::numeric, 1) AS prod, ROUND(setup_pct::numeric, 1) AS setup,
       ROUND(idle_pct::numeric, 1) AS idle, ROUND(starved_pct::numeric, 1) AS starved,
       ROUND(blocked_pct::numeric, 1) AS blocked, ROUND(fault_pct::numeric, 1) AS fault,
       ROUND(no_data_h::numeric, 1) AS no_data_h
FROM oee(:from, :to);

\echo '=== 2. Faults, MTTR, MTBF ==='
SELECT machine, faults, ROUND(mttr_min::numeric, 2) AS mttr_min, ROUND(mtbf_h::numeric, 2) AS mtbf_h,
       last_fault_message FROM fault_stats(:from, :to);
SELECT machine, value_text AS fault_message, COUNT(*) AS occurrences
FROM state_event WHERE metric = 'Status.FaultMessage' AND COALESCE(value_text, '') <> ''
GROUP BY 1, 2 ORDER BY 1, 3 DESC;

\echo '=== 3. Reject reconciliation ==='
SELECT * FROM reject_reconciliation(:from, :to) ORDER BY sort;
SELECT * FROM counter_agreement(:from, :to);

\echo '=== 4. Energy ==='
SELECT ROUND(kwh::numeric) AS kwh, assemblies, ROUND(kwh_per_assembly_all_in::numeric, 2) AS all_in,
       ROUND(kwh_per_assembly_marginal::numeric, 2) AS marginal, ROUND(base_load_kw::numeric) AS base_kw,
       ROUND(r2::numeric, 3) AS r2, ROUND(min_hour_kw::numeric) AS min_hour_kw,
       ROUND(hvac_share::numeric, 3) AS hvac_share, hours
FROM energy_summary(:from, :to);
SELECT * FROM energy_by_shift(:from, :to);
\echo '--- average plant power by hour of day (UTC) ---'
SELECT EXTRACT(HOUR FROM bucket) AS hour_utc, ROUND(AVG(avg_value)::numeric) AS avg_kw
FROM telemetry_1h WHERE machine = 'PowerMonitor' AND metric = 'Power.Active_kW'
GROUP BY 1 ORDER BY 1;
\echo '--- assemblies by hour of day (UTC): does production follow the shift plan at all? ---'
SELECT EXTRACT(HOUR FROM bucket) AS hour_utc, ROUND(AVG(s)::numeric, 1) AS avg_assemblies
FROM (SELECT bucket, SUM(produced) AS s FROM counter_1h
      WHERE machine LIKE 'AssemblyLine_%' AND metric = 'Production.PartCounter' GROUP BY 1) x
GROUP BY 1 ORDER BY 1;

\echo '=== 5. Documentation vs data ==='
SELECT machine, documented_pph, ROUND(observed_pph::numeric, 1) AS observed_pph,
       ROUND(deviation_pct::numeric, 1) AS deviation_pct, ideal_cycle_s,
       ROUND(observed_cycle_s::numeric, 1) AS observed_cycle_s
FROM dq_docs_vs_data(:from, :to);
\echo '--- robot cycles vs line parts (docs: Line_1 ~56 robot cycles/h vs ~52 parts/h) ---'
SELECT o.line, SUM(o.parts) FILTER (WHERE o.machine LIKE 'Robot%') AS robot_cycles,
       SUM(o.parts) FILTER (WHERE o.machine LIKE 'Assembly%') AS line_parts
FROM oee(:from, :to) o WHERE o.line IN ('Line_1', 'Line_2') GROUP BY 1;

\echo '=== 6. Data quality ==='
SELECT machine, metric, COUNT(*) AS resets FROM counter_sample WHERE reset GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 30;
SELECT * FROM dq_qc_measurements(:from, :to);
SELECT machine, metric, quality, COUNT(*) FROM telemetry WHERE quality <> 'Good' GROUP BY 1, 2, 3;

\echo '=== 7. Logistics: AGV status share (docs: fleet ~50 % busy) ==='
WITH ev AS (
  SELECT machine, metric, value_num, ts,
         LEAST(LEAD(ts) OVER (PARTITION BY metric ORDER BY ts), ts + INTERVAL '10 minutes') AS next_ts
  FROM state_event WHERE machine = 'AGV_Controller' AND metric ~ '^AGV_\d+\.Status$')
SELECT metric AS agv, value_num AS status_code,
       ROUND((100 * SUM(EXTRACT(EPOCH FROM next_ts - ts)) /
             SUM(SUM(EXTRACT(EPOCH FROM next_ts - ts))) OVER (PARTITION BY metric))::numeric, 1) AS pct_time
FROM ev WHERE next_ts IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 2;
SELECT ROUND(AVG(avg_value)::numeric, 1) AS avg_lead_time_s, ROUND(MAX(max_value)::numeric, 1) AS max_lead_time_s
FROM telemetry_1h WHERE machine = 'MaterialFlow_Controller' AND metric = 'Orders.AvgLeadTime_s';
SELECT ROUND(AVG(avg_value)::numeric, 2) AS avg_open_orders, MAX(max_value) AS max_open_orders
FROM telemetry_1h WHERE machine = 'MaterialFlow_Controller' AND metric = 'Orders.Open';
