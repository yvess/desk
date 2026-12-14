-- Quote the TXT records the Python 2 worker wrote without quotes.
--
-- PowerDNS 5.0 still answers DNS queries for an unquoted TXT record, but its
-- HTTP API answers 500 for the whole zone:
--
--   HTTP ISE for "/api/v1/servers/localhost/zones/example.ch.": ... Data field
--   in DNS should start with quote (") at position 0 of 'v=spf1 ...
--
-- and the worker reads a zone through the API before every change, so no zone
-- with such a record can be updated any more.
--
-- Run once per nameserver, with pdns stopped, after the schema upgrade
-- (docs/upgrade-master-to-python3.md, steps 8 and 9). Running it again changes
-- nothing: it only touches content that does not start with a quote.
--
-- A TXT string holds at most 255 characters, so longer content is split. Four
-- strings cover 1020 characters. Content with a quote or backslash inside
-- would need escaping first; check before running:
--
--   SELECT count(*), max(length(content)) FROM records
--    WHERE type = 'TXT' AND content NOT LIKE '"%';
--   SELECT count(*) FROM records
--    WHERE type = 'TXT' AND content NOT LIKE '"%'
--      AND (content LIKE '%"%' OR content LIKE '%\%');

UPDATE records SET content =
    '"' || substr(content, 1, 255) || '"'
    || CASE WHEN length(content) > 255
            THEN ' "' || substr(content, 256, 255) || '"' ELSE '' END
    || CASE WHEN length(content) > 510
            THEN ' "' || substr(content, 511, 255) || '"' ELSE '' END
    || CASE WHEN length(content) > 765
            THEN ' "' || substr(content, 766, 255) || '"' ELSE '' END
  WHERE type = 'TXT' AND content NOT LIKE '"%';
