\timing on
DROP TABLE IF EXISTS hv;
CREATE TABLE hv (LIKE votes_src INCLUDING DEFAULTS) WITH (fillfactor = 90);
INSERT INTO hv SELECT * FROM votes_src ORDER BY id;
ALTER TABLE hv ADD PRIMARY KEY (id), ADD CONSTRAINT hv_uk UNIQUE (voter_id, author_id, permlink_id);
CHECKPOINT;
SET maintenance_work_mem = :'mwm';
SET max_parallel_maintenance_workers = :workers;
\echo === index build
CREATE INDEX hv_order ON hv (post_id, voter_id);
\echo === cluster
CLUSTER hv USING hv_order;
\echo === vacuum
VACUUM (FREEZE, ANALYZE) hv;
\echo === checkpoint
CHECKPOINT;
