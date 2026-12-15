-- gsqlite3 schema upgrade, PowerDNS 4.x -> 5.0.
--
-- An existing zone database keeps working across a pdns package upgrade only if
-- its schema is upgraded too. Without this, pdns 5.0 refuses to start:
--
--   PDNSException while filling the zone cache: Database error trying to
--   retrieve all domains: ... no such column: domains.catalog
--
-- Run once, with pdns stopped, in place after backing the database up
-- (docs/runbook-powerdns-4.x-to-5.0.md has the full procedure):
--   cp /var/services/powerdns/pdns_<host>.sqlite3{,.bak}
--   sqlite3 /var/services/powerdns/pdns_<host>.sqlite3 < powerdns-upgrade-4.x-to-5.0.sql
--
-- Run it once. SQLite has no ADD COLUMN IF NOT EXISTS, so a second run reports
--   duplicate column name: options
-- and carries on through the rest, which is harmless -- that message is how you
-- can tell the database was already upgraded.
--
-- It also quotes the TXT records the Python 2 worker wrote without quotes (at
-- the end of this file). Content with a quote or backslash inside would need
-- escaping first; check before running:
--
--   SELECT count(*) FROM records
--    WHERE type = 'TXT' AND content NOT LIKE '"%'
--      AND (content LIKE '%"%' OR content LIKE '%\%');
--
-- Not touched: records.change_date, which 5.0 no longer reads. An extra column
-- costs nothing, and dropping it would rewrite the whole table.

ALTER TABLE domains ADD COLUMN options VARCHAR(65535) DEFAULT NULL;
ALTER TABLE domains ADD COLUMN catalog VARCHAR(255) DEFAULT NULL;
ALTER TABLE cryptokeys ADD COLUMN published BOOL DEFAULT 1;

-- 5.0 renamed the record and comment indexes and made them multi-column
DROP INDEX IF EXISTS rec_name_index;
DROP INDEX IF EXISTS nametype_index;
DROP INDEX IF EXISTS domain_id;
DROP INDEX IF EXISTS orderindex;
DROP INDEX IF EXISTS comments_domain_id_index;
DROP INDEX IF EXISTS comments_nametype_index;

CREATE INDEX IF NOT EXISTS catalog_idx ON domains(catalog);
CREATE INDEX IF NOT EXISTS records_lookup_idx ON records(name, type);
CREATE INDEX IF NOT EXISTS records_lookup_id_idx ON records(domain_id, name, type);
CREATE INDEX IF NOT EXISTS records_order_idx ON records(domain_id, ordername);
CREATE INDEX IF NOT EXISTS comments_idx ON comments(domain_id, name, type);

-- Zones the HTTP API creates are given SOA-EDIT-API=DEFAULT, which is what
-- makes PowerDNS bump the serial on every change. Zones that predate the API
-- carry no metadata at all, so their serial would stay frozen and secondaries
-- would never see an update -- the worker stopped maintaining serials itself
-- when it moved off direct database access.
INSERT INTO domainmetadata (domain_id, kind, content)
  SELECT id, 'SOA-EDIT-API', 'DEFAULT' FROM domains
  WHERE id NOT IN (
    SELECT domain_id FROM domainmetadata WHERE kind = 'SOA-EDIT-API'
  );

-- Quote the TXT records the Python 2 worker wrote without quotes.
--
-- PowerDNS 5.0 still answers DNS queries for an unquoted TXT record, but its
-- HTTP API answers 500 for the whole zone:
--
--   HTTP ISE for "/api/v1/servers/localhost/zones/example.ch.": ... Data field
--   in DNS should start with quote (") at position 0 of 'v=spf1 ...
--
-- and the worker reads a zone through the API before every change, so no zone
-- with such a record could be updated any more. This was a file of its own,
-- and easy to leave out because nothing looks wrong without it.
--
-- A TXT string holds at most 255 characters, so longer content is split. Four
-- strings cover 1020 characters. A second run changes nothing: only content
-- that does not start with a quote is touched.
UPDATE records SET content =
    '"' || substr(content, 1, 255) || '"'
    || CASE WHEN length(content) > 255
            THEN ' "' || substr(content, 256, 255) || '"' ELSE '' END
    || CASE WHEN length(content) > 510
            THEN ' "' || substr(content, 511, 255) || '"' ELSE '' END
    || CASE WHEN length(content) > 765
            THEN ' "' || substr(content, 766, 255) || '"' ELSE '' END
  WHERE type = 'TXT' AND content NOT LIKE '"%';
