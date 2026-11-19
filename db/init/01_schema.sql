-- =====================================================================
--  Plant_A  -  storage layer (architecture layer 6: Data Persistence)
--  Runs automatically the first time the timescaledb container starts.
-- =====================================================================
CREATE EXTENSION IF NOT EXISTS timescaledb;

-- ---------------------------------------------------------------------
-- Master data (plain relational table). Documented values come from
-- FACTORY_PROCESS.md so the data can be checked against the documentation.
-- ---------------------------------------------------------------------
CREATE TABLE machine (
    machine         TEXT PRIMARY KEY,
    machine_type    TEXT NOT NULL,
    segment         TEXT NOT NULL,
    line            TEXT NOT NULL,
    article         TEXT,
    output_metric   TEXT,             -- counter that counts produced units
    reject_metric   TEXT,             -- counter the machine uses for its own rejects
    ideal_cycle_s   DOUBLE PRECISION, -- documented nominal cycle time
    documented_pph  DOUBLE PRECISION, -- "observed output" claimed by the documentation
    is_production   BOOLEAN NOT NULL
);

INSERT INTO machine VALUES
 ('AssemblyLine_1','assembly_line','Body_Assembly','Line_1','BODY-FRAME-LH-001','Production.PartCounter','Production.RejectCounter',55,52,true),
 ('AssemblyLine_2','assembly_line','Body_Assembly','Line_2','BODY-FRAME-RH-001','Production.PartCounter','Production.RejectCounter',65,44,true),
 ('AssemblyLine_3','assembly_line','Body_Assembly','Line_3','DOOR-INNER-PANEL-A','Production.PartCounter','Production.RejectCounter',45,63,true),
 ('Robot_1_Welding','robot','Welding_Cell','Line_1','BODY-FRAME-LH-001','Status.CycleCount',NULL,NULL,56,true),
 ('Robot_2_PickPlace','robot','Assembly_Cell','Line_2','BODY-FRAME-RH-001','Status.CycleCount',NULL,NULL,NULL,true),
 ('CNC_Machine_1','cnc','Machining_Center','Machining_Cell_1','BRACKET-SUSP-FRONT-LH','Status.PartsCompleted',NULL,NULL,7.5,true),
 ('CNC_Machine_2','cnc','Machining_Center','Machining_Cell_2','HOUSING-GEARBOX-4SPD','Status.PartsCompleted',NULL,NULL,6.5,true),
 ('QualityStation','quality','Quality_Control','QC_Cell_1',NULL,'Results.TotalInspected','Results.TotalFailed',NULL,77,true),
 ('InjectionMolding_1','injection_molding','Plastics_Department','Plastics_Cell_1','CLIP-INTERIOR-PP-GY','Production.PartCounter','Production.RejectCounter',22,148,true),
 ('InjectionMolding_2','injection_molding','Plastics_Department','Plastics_Cell_2','COVER-DASHBOARD-ABS-BK','Production.PartCounter','Production.RejectCounter',38,87,true),
 ('InjectionMolding_3','injection_molding','Plastics_Department','Plastics_Cell_3','INTAKE-MANIFOLD-PA66-GF30','Production.PartCounter','Production.RejectCounter',58,55,true),
 ('AGV_Controller','agv','Logistics','Logistics_Floor',NULL,NULL,NULL,NULL,NULL,false),
 ('HVAC_System','hvac','Facilities','Building_Management',NULL,NULL,NULL,NULL,NULL,false),
 ('PowerMonitor','power','Utilities','Main_Distribution',NULL,NULL,NULL,NULL,NULL,false),
 ('Warehouse_PLC','warehouse','Warehouse','Warehouse_1',NULL,NULL,NULL,NULL,NULL,false),
 ('MaterialFlow_Controller','material_flow','Logistics','Logistics_Floor',NULL,NULL,NULL,NULL,NULL,false);

-- ---------------------------------------------------------------------
-- Data product 1: dp_state  -> events (one row per change)
-- states, faults, starved/blocked, derived condition, alarms, order changes
-- ---------------------------------------------------------------------
CREATE TABLE state_event (
    ts          TIMESTAMPTZ NOT NULL,
    machine     TEXT NOT NULL,
    segment     TEXT,
    line        TEXT,
    class       TEXT NOT NULL,       -- context | state | status | derived | alarm
    metric      TEXT NOT NULL,       -- e.g. Status.StateName, Condition
    value_text  TEXT,
    value_num   DOUBLE PRECISION,
    quality     TEXT,
    order_no    TEXT,                -- context added by the hydrator (Redis)
    article     TEXT
);
SELECT create_hypertable('state_event', 'ts', chunk_time_interval => INTERVAL '1 day');
CREATE INDEX ON state_event (machine, metric, ts DESC);
CREATE INDEX ON state_event (metric, ts DESC);

-- ---------------------------------------------------------------------
-- Data product 2: dp_counter -> cumulative counters with reset-safe deltas
-- ---------------------------------------------------------------------
CREATE TABLE counter_sample (
    ts          TIMESTAMPTZ NOT NULL,
    machine     TEXT NOT NULL,
    segment     TEXT,
    line        TEXT,
    metric      TEXT NOT NULL,       -- e.g. Production.PartCounter
    value       DOUBLE PRECISION,    -- raw counter value as reported
    delta       DOUBLE PRECISION,    -- increase since previous sample (0 on reset)
    reset       BOOLEAN,             -- true = counter jumped backwards / implausibly
    quality     TEXT,
    order_no    TEXT,
    article     TEXT
);
SELECT create_hypertable('counter_sample', 'ts', chunk_time_interval => INTERVAL '1 day');
CREATE INDEX ON counter_sample (machine, metric, ts DESC);

-- ---------------------------------------------------------------------
-- Data product 3: dp_telemetry -> analog values (10 s resolution)
-- ---------------------------------------------------------------------
CREATE TABLE telemetry (
    ts          TIMESTAMPTZ NOT NULL,
    machine     TEXT NOT NULL,
    metric      TEXT NOT NULL,
    value       DOUBLE PRECISION,
    quality     TEXT
);
SELECT create_hypertable('telemetry', 'ts', chunk_time_interval => INTERVAL '1 day');
CREATE INDEX ON telemetry (machine, metric, ts DESC);

-- ---------------------------------------------------------------------
-- Compression + retention
--   telemetry raw: compressed after 1 day, deleted after 30 days
--   events + counters raw: kept 1 year (small)
--   hourly / daily aggregates: kept forever
-- ---------------------------------------------------------------------
-- Policies are wrapped so that an API difference between TimescaleDB versions
-- only produces a WARNING in the log instead of aborting the whole init script.
DO $$ BEGIN
  ALTER TABLE telemetry SET (timescaledb.compress, timescaledb.compress_segmentby = 'machine, metric');
  PERFORM add_compression_policy('telemetry', INTERVAL '1 day');
EXCEPTION WHEN OTHERS THEN RAISE WARNING 'compression not enabled: %', SQLERRM; END $$;
DO $$ BEGIN
  PERFORM add_retention_policy('telemetry', INTERVAL '30 days');
  PERFORM add_retention_policy('state_event', INTERVAL '365 days');
  PERFORM add_retention_policy('counter_sample', INTERVAL '365 days');
EXCEPTION WHEN OTHERS THEN RAISE WARNING 'retention not enabled: %', SQLERRM; END $$;

-- ---------------------------------------------------------------------
-- Continuous aggregates (materialized_only = false -> the current,
-- not-yet-materialized hour is computed on the fly, so live dashboards work)
-- ---------------------------------------------------------------------
CREATE MATERIALIZED VIEW telemetry_1h
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT time_bucket(INTERVAL '1 hour', ts) AS bucket, machine, metric,
       AVG(value) AS avg_value, MIN(value) AS min_value, MAX(value) AS max_value,
       COUNT(*)   AS samples
FROM telemetry
GROUP BY bucket, machine, metric
WITH NO DATA;
DO $$ BEGIN
  PERFORM add_continuous_aggregate_policy('telemetry_1h',
    start_offset => INTERVAL '3 days', end_offset => INTERVAL '1 minute',
    schedule_interval => INTERVAL '5 minutes');
EXCEPTION WHEN OTHERS THEN RAISE WARNING 'refresh policy not added: %', SQLERRM; END $$;

CREATE MATERIALIZED VIEW counter_1h
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT time_bucket(INTERVAL '1 hour', ts) AS bucket, machine, metric, order_no, article,
       SUM(delta)              AS produced,
       SUM(reset::int)         AS resets,
       MAX(value)              AS last_raw,
       COUNT(*)                AS samples
FROM counter_sample
GROUP BY bucket, machine, metric, order_no, article
WITH NO DATA;
DO $$ BEGIN
  PERFORM add_continuous_aggregate_policy('counter_1h',
    start_offset => INTERVAL '3 days', end_offset => INTERVAL '1 minute',
    schedule_interval => INTERVAL '5 minutes');
EXCEPTION WHEN OTHERS THEN RAISE WARNING 'refresh policy not added: %', SQLERRM; END $$;

CREATE MATERIALIZED VIEW counter_1d
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT time_bucket(INTERVAL '1 day', ts) AS bucket, machine, metric, order_no, article,
       SUM(delta)      AS produced,
       SUM(reset::int) AS resets,
       COUNT(*)        AS samples
FROM counter_sample
GROUP BY bucket, machine, metric, order_no, article
WITH NO DATA;
DO $$ BEGIN
  PERFORM add_continuous_aggregate_policy('counter_1d',
    start_offset => INTERVAL '30 days', end_offset => INTERVAL '1 minute',
    schedule_interval => INTERVAL '30 minutes');
EXCEPTION WHEN OTHERS THEN RAISE WARNING 'refresh policy not added: %', SQLERRM; END $$;

-- Sink user (same pattern as the lecture: a separate login for the pipeline)
CREATE ROLE pipeline LOGIN PASSWORD 'pipeline';
GRANT INSERT, SELECT ON state_event, counter_sample, telemetry TO pipeline;
