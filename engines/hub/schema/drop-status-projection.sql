-- Offline rollback for the Hub v51 latest-status projection.
BEGIN IMMEDIATE;
DROP TRIGGER IF EXISTS fleet_latest_status_insert;
DROP TRIGGER IF EXISTS fleet_latest_status_update;
DROP TRIGGER IF EXISTS fleet_latest_status_delete;
DROP TABLE IF EXISTS fleet_latest_status;
DROP INDEX IF EXISTS events_status_winner;
COMMIT;
