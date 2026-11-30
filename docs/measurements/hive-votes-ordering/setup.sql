DROP TABLE IF EXISTS votes_src;
CREATE TABLE votes_src (
    id BIGSERIAL PRIMARY KEY,
    post_id INTEGER NOT NULL, voter_id INTEGER NOT NULL, author_id INTEGER NOT NULL, permlink_id INTEGER NOT NULL,
    weight NUMERIC NOT NULL DEFAULT 0, rshares BIGINT NOT NULL DEFAULT 0, vote_percent INTEGER NOT NULL DEFAULT 0,
    last_update TIMESTAMP NOT NULL DEFAULT '1970-01-01', num_changes INTEGER NOT NULL DEFAULT 0,
    block_num INTEGER NOT NULL, is_effective BOOLEAN NOT NULL DEFAULT FALSE, UNIQUE (voter_id, author_id, permlink_id)
) WITH (fillfactor = 90);
-- Block order: vote i lands in block i/20 on a post created up to ~a week of posts earlier.
INSERT INTO votes_src (post_id, voter_id, author_id, permlink_id, weight, rshares, vote_percent, last_update, block_num, is_effective)
SELECT p, v, p % 500000, p, (i % 1000)::numeric * 12345, i * 7, 10000, '2016-06-01'::timestamp + i * interval '150 ms', i / 20, TRUE
FROM (
  SELECT i, greatest(1, i / 40 - (hashint8(i) & 32767)) AS p, (hashint8(i * 31) & 2147483647) % 2000000 AS v
  FROM generate_series(1, :rows) i
) s
ON CONFLICT DO NOTHING;
