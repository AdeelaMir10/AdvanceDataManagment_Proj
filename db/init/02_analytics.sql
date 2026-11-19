-- =====================================================================
--  Plant_A  -  analytics layer: turns data products into information.
--  Every function takes a time window, so Grafana can call e.g.
--     SELECT * FROM oee($__timeFrom()::timestamptz, $__timeTo()::timestamptz)
-- =====================================================================

-- ---------------------------------------------------------------------
-- Time per machine per condition (PRODUCING, FAULT, STARVED, ...).
-- Condition events arrive on every change plus a 60 s heartbeat. An interval
-- ends at the next event but never later than 90 s after it: if the pipeline
-- was down, the uncovered time becomes NO_DATA instead of a fake interval.
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION condition_seconds(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (machine TEXT, condition TEXT, seconds DOUBLE PRECISION)
LANGUAGE sql STABLE AS $$
WITH win AS (SELECT t_from AS a, LEAST(t_to, now()) AS b),
ev AS (
    SELECT e.machine, e.value_text AS condition, e.ts,
           LEAD(e.ts) OVER (PARTITION BY e.machine ORDER BY e.ts) AS next_ts
    FROM state_event e, win
    WHERE e.class = 'derived' AND e.metric = 'Condition'
      AND e.ts >= win.a - INTERVAL '90 seconds' AND e.ts < win.b
),
iv AS (
    SELECT ev.machine, ev.condition,
           GREATEST(ev.ts, win.a) AS s,
           LEAST(COALESCE(ev.next_ts, win.b), ev.ts + INTERVAL '90 seconds', win.b) AS e
    FROM ev, win
),
covered AS (
    SELECT iv.machine, iv.condition, SUM(EXTRACT(EPOCH FROM iv.e - iv.s))::float8 AS seconds
    FROM iv WHERE iv.e > iv.s GROUP BY 1, 2
),
gaps AS (   -- whatever is not covered by any interval is NO_DATA
    SELECT m.machine, 'NO_DATA'::text AS condition,
           GREATEST(EXTRACT(EPOCH FROM win.b - win.a)
                    - COALESCE((SELECT SUM(c.seconds) FROM covered c WHERE c.machine = m.machine), 0), 0)::float8
             AS uncovered
    FROM machine m, win WHERE m.is_production
)
SELECT * FROM covered WHERE covered.condition <> 'NO_DATA'
UNION ALL
SELECT g.machine, g.condition, g.uncovered + COALESCE((SELECT c.seconds FROM covered c
        WHERE c.machine = g.machine AND c.condition = 'NO_DATA'), 0)
FROM gaps g
$$;

-- ---------------------------------------------------------------------
-- Sum of counter deltas per machine + metric in a window (reset-safe).
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION counter_sum(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (machine TEXT, metric TEXT, produced DOUBLE PRECISION, resets BIGINT)
LANGUAGE sql STABLE AS $$
    SELECT c.machine, c.metric, SUM(c.delta), SUM(c.reset::int)
    FROM counter_sample c
    WHERE c.ts >= t_from AND c.ts < t_to
    GROUP BY 1, 2
$$;

-- ---------------------------------------------------------------------
-- OEE recalculated from raw signals, next to the OEE the machine reports.
--   planned time = observed time (NO_DATA excluded, plant runs 24/7)
--   availability = PRODUCING / planned
--   performance  = parts * ideal cycle / PRODUCING   (NULL if no ideal cycle)
--   quality      = (parts - rejects) / parts
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION oee(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (
    machine TEXT, line TEXT, planned_h DOUBLE PRECISION,
    availability DOUBLE PRECISION, performance DOUBLE PRECISION, quality DOUBLE PRECISION,
    oee DOUBLE PRECISION, reported_oee DOUBLE PRECISION,
    parts DOUBLE PRECISION, rejects DOUBLE PRECISION, parts_per_h DOUBLE PRECISION,
    documented_pph DOUBLE PRECISION,
    producing_pct DOUBLE PRECISION, setup_pct DOUBLE PRECISION, idle_pct DOUBLE PRECISION,
    starved_pct DOUBLE PRECISION, blocked_pct DOUBLE PRECISION, fault_pct DOUBLE PRECISION,
    no_data_h DOUBLE PRECISION)
LANGUAGE sql STABLE AS $$
WITH c AS (
    SELECT cs.machine,
           SUM(cs.seconds) FILTER (WHERE cs.condition <> 'NO_DATA') AS planned,
           SUM(cs.seconds) FILTER (WHERE cs.condition = 'PRODUCING') AS producing,
           SUM(cs.seconds) FILTER (WHERE cs.condition = 'SETUP')     AS setup,
           SUM(cs.seconds) FILTER (WHERE cs.condition = 'IDLE')      AS idle,
           SUM(cs.seconds) FILTER (WHERE cs.condition = 'STARVED')   AS starved,
           SUM(cs.seconds) FILTER (WHERE cs.condition = 'BLOCKED')   AS blocked,
           SUM(cs.seconds) FILTER (WHERE cs.condition = 'FAULT')     AS fault,
           SUM(cs.seconds) FILTER (WHERE cs.condition = 'NO_DATA')   AS no_data
    FROM condition_seconds(t_from, t_to) cs GROUP BY cs.machine
),
k AS (
    SELECT m.machine,
           SUM(s.produced) FILTER (WHERE s.metric = m.output_metric) AS parts,
           SUM(s.produced) FILTER (WHERE s.metric = m.reject_metric) AS rejects
    FROM machine m JOIN counter_sum(t_from, t_to) s ON s.machine = m.machine
    GROUP BY m.machine
),
rep AS (
    SELECT t.machine, AVG(t.value) AS reported
    FROM telemetry t
    WHERE t.metric = 'Production.OEE_pct' AND t.ts >= t_from AND t.ts < t_to
    GROUP BY t.machine
),
x AS (
    SELECT m.machine, m.line, m.ideal_cycle_s, m.documented_pph,
           c.planned, c.producing, c.setup, c.idle, c.starved, c.blocked, c.fault, c.no_data,
           COALESCE(k.parts, 0) AS parts, COALESCE(k.rejects, 0) AS rejects, rep.reported
    FROM machine m
    LEFT JOIN c   ON c.machine = m.machine
    LEFT JOIN k   ON k.machine = m.machine
    LEFT JOIN rep ON rep.machine = m.machine
    WHERE m.is_production
),
y AS (
    SELECT x.*,
           x.producing / NULLIF(x.planned, 0)                              AS a,
           x.parts * x.ideal_cycle_s / NULLIF(x.producing, 0)              AS p,
           CASE WHEN x.parts > 0 THEN (x.parts - x.rejects) / x.parts END  AS q
    FROM x
)
SELECT y.machine, y.line, y.planned / 3600.0,
       y.a, y.p, y.q, y.a * y.p * y.q, y.reported / 100.0,
       y.parts, y.rejects, y.parts / NULLIF(y.planned / 3600.0, 0), y.documented_pph,
       100 * y.producing / NULLIF(y.planned, 0), 100 * y.setup / NULLIF(y.planned, 0),
       100 * y.idle / NULLIF(y.planned, 0),      100 * y.starved / NULLIF(y.planned, 0),
       100 * y.blocked / NULLIF(y.planned, 0),   100 * y.fault / NULLIF(y.planned, 0),
       y.no_data / 3600.0
FROM y
ORDER BY y.machine
$$;

-- OEE per hour (for trend charts)
CREATE OR REPLACE FUNCTION oee_hourly(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (hour TIMESTAMPTZ, machine TEXT, availability DOUBLE PRECISION,
               oee DOUBLE PRECISION, reported_oee DOUBLE PRECISION, parts DOUBLE PRECISION)
LANGUAGE sql STABLE AS $$
    SELECT h, o.machine, o.availability, o.oee, o.reported_oee, o.parts
    FROM generate_series(date_trunc('hour', t_from), LEAST(t_to, now()), INTERVAL '1 hour') AS h,
         LATERAL oee(h, h + INTERVAL '1 hour') o
$$;

-- ---------------------------------------------------------------------
-- Maintenance: number of faults, MTTR, MTBF per machine, from conditions.
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION fault_stats(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (machine TEXT, faults BIGINT, fault_min DOUBLE PRECISION,
               mttr_min DOUBLE PRECISION, mtbf_h DOUBLE PRECISION, last_fault_message TEXT)
LANGUAGE sql STABLE AS $$
WITH ev AS (
    SELECT e.machine, e.value_text AS cond,
           LAG(e.value_text) OVER (PARTITION BY e.machine ORDER BY e.ts) AS prev
    FROM state_event e
    WHERE e.class = 'derived' AND e.metric = 'Condition' AND e.ts >= t_from AND e.ts < t_to
),
starts AS (SELECT ev.machine, COUNT(*) AS n FROM ev
           WHERE ev.cond = 'FAULT' AND ev.prev IS DISTINCT FROM 'FAULT' GROUP BY 1),
t AS (SELECT cs.machine,
             SUM(cs.seconds) FILTER (WHERE cs.condition = 'FAULT') AS fault_s,
             SUM(cs.seconds) FILTER (WHERE cs.condition = 'PRODUCING') AS prod_s
      FROM condition_seconds(t_from, t_to) cs GROUP BY 1),
msg AS (SELECT DISTINCT ON (e.machine) e.machine, e.value_text
        FROM state_event e
        WHERE e.metric = 'Status.FaultMessage' AND COALESCE(e.value_text, '') <> ''
          AND e.ts >= t_from AND e.ts < t_to
        ORDER BY e.machine, e.ts DESC)
SELECT t.machine, COALESCE(s.n, 0), COALESCE(t.fault_s, 0) / 60.0,
       t.fault_s / 60.0 / NULLIF(s.n, 0),
       t.prod_s / 3600.0 / NULLIF(s.n, 0),
       msg.value_text
FROM t LEFT JOIN starts s ON s.machine = t.machine LEFT JOIN msg ON msg.machine = t.machine
ORDER BY 2 DESC, 1
$$;

-- ---------------------------------------------------------------------
-- Quality: can we trust the reject numbers?  Puts every source of
-- "produced / inspected / rejected / scrapped" side by side.
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION reject_reconciliation(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (sort INT, step TEXT, source TEXT, quantity DOUBLE PRECISION)
LANGUAGE sql STABLE AS $$
WITH s AS (SELECT * FROM counter_sum(t_from, t_to))
SELECT * FROM (VALUES
 (1, 'Assemblies produced',  'Assembly lines (PartCounter)',
     (SELECT SUM(produced) FROM s WHERE machine LIKE 'AssemblyLine_%' AND metric = 'Production.PartCounter')),
 (2, 'Assemblies produced',  'MaterialFlow (CyclesCompleted)',
     (SELECT SUM(produced) FROM s WHERE machine = 'MaterialFlow_Controller' AND metric ~ '^Stations\.AssemblyLine_\d\.CyclesCompleted$')),
 (3, 'Rejected at the line', 'Assembly lines (RejectCounter)',
     (SELECT SUM(produced) FROM s WHERE machine LIKE 'AssemblyLine_%' AND metric = 'Production.RejectCounter')),
 (4, 'Rejected at the line', 'MaterialFlow (Scrapped)',
     (SELECT SUM(produced) FROM s WHERE machine = 'MaterialFlow_Controller' AND metric ~ '^Stations\.AssemblyLine_\d\.Scrapped$')),
 (5, 'Inspected at QC',      'QualityStation (TotalInspected)',
     (SELECT SUM(produced) FROM s WHERE machine = 'QualityStation' AND metric = 'Results.TotalInspected')),
 (6, 'Inspected at QC',      'MaterialFlow (QC CyclesCompleted)',
     (SELECT SUM(produced) FROM s WHERE machine = 'MaterialFlow_Controller' AND metric = 'Stations.QualityStation.CyclesCompleted')),
 (7, 'Failed at QC',         'QualityStation (TotalFailed)',
     (SELECT SUM(produced) FROM s WHERE machine = 'QualityStation' AND metric = 'Results.TotalFailed')),
 (8, 'Failed at QC',         'MaterialFlow (QC Scrapped)',
     (SELECT SUM(produced) FROM s WHERE machine = 'MaterialFlow_Controller' AND metric = 'Stations.QualityStation.Scrapped')),
 (9, 'Scrap booked plant-wide', 'MaterialFlow (Shipping.ScrapTotal)',
     (SELECT SUM(produced) FROM s WHERE machine = 'MaterialFlow_Controller' AND metric = 'Shipping.ScrapTotal')),
 (10,'Scrap booked plant-wide', 'Sum of all station Scrapped',
     (SELECT SUM(produced) FROM s WHERE machine = 'MaterialFlow_Controller' AND metric ~ '\.Scrapped$'))
) v(sort, step, source, quantity)
$$;

-- Does each machine count the same output as the MES (MaterialFlow) does?
CREATE OR REPLACE FUNCTION counter_agreement(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (machine TEXT, machine_count DOUBLE PRECISION, mes_count DOUBLE PRECISION,
               difference DOUBLE PRECISION, machine_rejects DOUBLE PRECISION,
               mes_scrapped DOUBLE PRECISION, counter_resets BIGINT)
LANGUAGE sql STABLE AS $$
WITH s AS (SELECT * FROM counter_sum(t_from, t_to))
SELECT m.machine,
       (SELECT SUM(produced) FROM s WHERE s.machine = m.machine AND s.metric = m.output_metric),
       (SELECT SUM(produced) FROM s WHERE s.machine = 'MaterialFlow_Controller'
                                    AND s.metric = 'Stations.' || m.machine || '.CyclesCompleted'),
       (SELECT SUM(produced) FROM s WHERE s.machine = m.machine AND s.metric = m.output_metric)
     - (SELECT SUM(produced) FROM s WHERE s.machine = 'MaterialFlow_Controller'
                                    AND s.metric = 'Stations.' || m.machine || '.CyclesCompleted'),
       (SELECT SUM(produced) FROM s WHERE s.machine = m.machine AND s.metric = m.reject_metric),
       (SELECT SUM(produced) FROM s WHERE s.machine = 'MaterialFlow_Controller'
                                    AND s.metric = 'Stations.' || m.machine || '.Scrapped'),
       (SELECT SUM(resets) FROM s WHERE s.machine = m.machine)
FROM machine m WHERE m.is_production
ORDER BY m.machine
$$;

-- ---------------------------------------------------------------------
-- Energy: there is ONE plant meter. Per-part energy is therefore estimated:
--   all-in       = plant kWh / assemblies
--   marginal     = slope of hourly kWh vs hourly assemblies (regression)
--   base load    = intercept of that regression (kWh/h with zero output)
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION energy_hourly(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (hour TIMESTAMPTZ, kwh DOUBLE PRECISION, avg_kw DOUBLE PRECISION,
               assemblies DOUBLE PRECISION, all_parts DOUBLE PRECISION,
               hvac_kw DOUBLE PRECISION, shift TEXT)
LANGUAGE sql STABLE AS $$
SELECT h.bucket,
       h.kwh,
       (SELECT avg_value FROM telemetry_1h t WHERE t.bucket = h.bucket
           AND t.machine = 'PowerMonitor' AND t.metric = 'Power.Active_kW'),
       (SELECT SUM(produced) FROM counter_1h c WHERE c.bucket = h.bucket
           AND c.machine LIKE 'AssemblyLine_%' AND c.metric = 'Production.PartCounter'),
       (SELECT SUM(c.produced) FROM counter_1h c JOIN machine m
           ON m.machine = c.machine AND c.metric = m.output_metric
         WHERE c.bucket = h.bucket AND m.machine_type IN ('assembly_line','cnc','injection_molding')),
       (SELECT avg_value FROM telemetry_1h t WHERE t.bucket = h.bucket
           AND t.machine = 'HVAC_System' AND t.metric = 'Compressor.Power_kW'),
       (SELECT e.value_text FROM state_event e WHERE e.machine = 'PowerMonitor'
           AND e.metric = 'Mains.ShiftStatus' AND e.ts <= h.bucket + INTERVAL '59 minutes'
         ORDER BY e.ts DESC LIMIT 1)
FROM (SELECT bucket, SUM(produced) AS kwh FROM counter_1h
      WHERE machine = 'PowerMonitor' AND metric = 'Energy.Total_kWh'
        AND bucket >= date_trunc('hour', t_from) AND bucket < t_to
      GROUP BY bucket) h
ORDER BY 1
$$;

CREATE OR REPLACE FUNCTION energy_summary(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (kwh DOUBLE PRECISION, assemblies DOUBLE PRECISION,
               kwh_per_assembly_all_in DOUBLE PRECISION,
               kwh_per_assembly_marginal DOUBLE PRECISION,
               base_load_kw DOUBLE PRECISION, r2 DOUBLE PRECISION,
               min_hour_kw DOUBLE PRECISION, hvac_share DOUBLE PRECISION, hours BIGINT)
LANGUAGE sql STABLE AS $$
SELECT SUM(kwh), SUM(assemblies), SUM(kwh) / NULLIF(SUM(assemblies), 0),
       regr_slope(kwh, assemblies), regr_intercept(kwh, assemblies), regr_r2(kwh, assemblies),
       MIN(avg_kw), AVG(hvac_kw) / NULLIF(AVG(avg_kw), 0), COUNT(*)
FROM energy_hourly(t_from, t_to)
WHERE kwh IS NOT NULL AND assemblies IS NOT NULL
$$;

CREATE OR REPLACE FUNCTION energy_by_shift(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (shift TEXT, hours BIGINT, kwh DOUBLE PRECISION, avg_kw DOUBLE PRECISION,
               assemblies DOUBLE PRECISION, kwh_per_assembly DOUBLE PRECISION)
LANGUAGE sql STABLE AS $$
SELECT COALESCE(shift, 'unknown'), COUNT(*), SUM(kwh), AVG(avg_kw), SUM(assemblies),
       SUM(kwh) / NULLIF(SUM(assemblies), 0)
FROM energy_hourly(t_from, t_to) GROUP BY 1 ORDER BY 3 DESC
$$;

-- ---------------------------------------------------------------------
-- Data quality
-- ---------------------------------------------------------------------
-- When did we last hear from each machine, and is its gateway connection up?
CREATE OR REPLACE VIEW dq_freshness AS
SELECT m.machine, m.machine_type,
       GREATEST(
         (SELECT MAX(ts) FROM state_event e WHERE e.machine = m.machine AND e.ts > now() - INTERVAL '1 day'),
         (SELECT MAX(ts) FROM telemetry   t WHERE t.machine = m.machine AND t.ts > now() - INTERVAL '1 day'),
         (SELECT MAX(ts) FROM counter_sample c WHERE c.machine = m.machine AND c.ts > now() - INTERVAL '1 day')
       ) AS last_seen,
       EXTRACT(EPOCH FROM now() - GREATEST(
         (SELECT MAX(ts) FROM state_event e WHERE e.machine = m.machine AND e.ts > now() - INTERVAL '1 day'),
         (SELECT MAX(ts) FROM telemetry   t WHERE t.machine = m.machine AND t.ts > now() - INTERVAL '1 day'),
         (SELECT MAX(ts) FROM counter_sample c WHERE c.machine = m.machine AND c.ts > now() - INTERVAL '1 day')
       )) AS seconds_ago,
       (SELECT value_text FROM state_event e WHERE e.machine = m.machine AND e.metric = 'connection'
         ORDER BY ts DESC LIMIT 1) AS connection
FROM machine m;

-- Counter resets detected by the hydrator
CREATE OR REPLACE FUNCTION dq_counter_resets(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (ts TIMESTAMPTZ, machine TEXT, metric TEXT, new_value DOUBLE PRECISION)
LANGUAGE sql STABLE AS $$
    SELECT c.ts, c.machine, c.metric, c.value FROM counter_sample c
    WHERE c.reset AND c.ts >= t_from AND c.ts < t_to ORDER BY c.ts DESC
$$;

-- QC measurements: are they real measurements or frozen nominal values?
CREATE OR REPLACE FUNCTION dq_qc_measurements(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (measurement TEXT, samples BIGINT, distinct_values BIGINT,
               mean DOUBLE PRECISION, stddev DOUBLE PRECISION, pct_identical_to_previous DOUBLE PRECISION)
LANGUAGE sql STABLE AS $$
WITH t AS (
    SELECT metric, value, LAG(value) OVER (PARTITION BY metric ORDER BY ts) AS prev
    FROM telemetry
    WHERE machine = 'QualityStation' AND metric LIKE 'Measurements.%' AND ts >= t_from AND ts < t_to
)
SELECT split_part(metric, '.', 2), COUNT(*), COUNT(DISTINCT value), AVG(value), STDDEV(value),
       100.0 * AVG((value = prev)::int)
FROM t GROUP BY 1 ORDER BY 1
$$;

-- Documentation vs data, one row per production machine
CREATE OR REPLACE FUNCTION dq_docs_vs_data(t_from TIMESTAMPTZ, t_to TIMESTAMPTZ)
RETURNS TABLE (machine TEXT, documented_pph DOUBLE PRECISION, observed_pph DOUBLE PRECISION,
               deviation_pct DOUBLE PRECISION, ideal_cycle_s DOUBLE PRECISION,
               observed_cycle_s DOUBLE PRECISION)
LANGUAGE sql STABLE AS $$
SELECT o.machine, o.documented_pph, o.parts_per_h,
       100 * (o.parts_per_h - o.documented_pph) / NULLIF(o.documented_pph, 0),
       m.ideal_cycle_s,
       o.producing_pct / 100.0 * o.planned_h * 3600 / NULLIF(o.parts, 0)
FROM oee(t_from, t_to) o JOIN machine m USING (machine)
$$;

-- Current condition of every production machine (live view)
CREATE OR REPLACE VIEW current_condition AS
SELECT DISTINCT ON (machine) machine, value_text AS condition, value_num AS code, ts,
       order_no, article
FROM state_event
WHERE class = 'derived' AND metric = 'Condition' AND ts > now() - INTERVAL '1 day'
ORDER BY machine, ts DESC;

-- Active alarms
CREATE OR REPLACE VIEW active_alarms AS
SELECT * FROM (
    SELECT DISTINCT ON (machine, metric) machine, metric AS alarm, value_text, ts
    FROM state_event WHERE class = 'alarm' AND ts > now() - INTERVAL '7 days'
    ORDER BY machine, metric, ts DESC) a
WHERE value_text = 'true';

GRANT SELECT ON ALL TABLES IN SCHEMA public TO pipeline;
