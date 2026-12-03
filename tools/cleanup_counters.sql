-- =====================================================================
--  One-time cleanup of counter data collected before the stricter
--  reset rule (hydrator, 24 Nov 2026). Safe to run more than once.
--  docker compose exec timescaledb psql -U plant -d plant -f /tools/cleanup_counters.sql
--
--  Why: a disk-full crash on 21 Nov 2026 (12:01-12:29 UTC) let counter jumps
--  through the old "jump > 1000" rule (e.g. AssemblyLine_2 PartCounter +360,
--  CNC_Machine_1 PartsCompleted +385), and the restart replayed 13 counter
--  messages per machine that had already been stored (at-least-once delivery).
-- =====================================================================
\echo '--- before ---'
SELECT COUNT(*) AS suspicious_unit_jumps FROM counter_sample
WHERE delta > 20 AND metric ~ '(PartCounter|RejectCounter|CycleCount|PartsCompleted|TotalInspected|TotalFailed|CyclesCompleted|Scrapped|ScrapTotal|TripsCompleted|TotalTrips|FaultCount|PicksCompleted|PickErrors|CompletedTotal)$';

-- 1. Same rule as the hydrator now applies: unit counters may grow by at most 20
--    per sample, all other counters by at most 300 (a truck ships ~150 at once).
UPDATE counter_sample SET delta = 0, reset = true
WHERE delta > 20
  AND metric ~ '(PartCounter|RejectCounter|CycleCount|PartsCompleted|TotalInspected|TotalFailed|CyclesCompleted|Scrapped|ScrapTotal|TripsCompleted|TotalTrips|FaultCount|PicksCompleted|PickErrors|CompletedTotal)$';
UPDATE counter_sample SET delta = 0, reset = true WHERE delta > 300;

-- 2. Remove rows stored twice (same machine, metric, timestamp and value).
DELETE FROM counter_sample a USING counter_sample b
WHERE a.ctid > b.ctid AND a.ts = b.ts AND a.machine = b.machine
  AND a.metric = b.metric AND a.value = b.value;

-- 3. Recompute the hourly and daily aggregates from the cleaned data.
CALL refresh_continuous_aggregate('counter_1h', NULL, NULL);
CALL refresh_continuous_aggregate('counter_1d', NULL, NULL);

\echo '--- after: machine counters vs MES ---'
SELECT * FROM counter_agreement((SELECT MIN(ts) FROM counter_sample), now());
