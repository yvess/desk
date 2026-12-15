# DNSSEC

A domain is signed by setting `is_dnssec` on its document (the DNSSEC switch in
the pad's domain editor) and sending an order. Both nameservers then sign the
zone with the same key.

## How it works

- **One key per domain, in CouchDB.** Each nameserver has its own PowerDNS,
  and all the workers share is CouchDB, so a signed domain's key lives in a
  document of its own, `dnsseckey-<domain>`. The worker that comes first
  creates the key in its PowerDNS (one CSK, ECDSA P-256, algorithm 13) and
  stores it; the other imports it. A new or emptied nameserver gets it back
  from there on `./dworker dns-rebuild-powerdns`.
- **The key document holds the private key.** Anyone who can read the
  database can read it. The pad never loads it.
- **The DS records** are public. When the order is done, the foreman copies
  them onto the domain document (`dnssec_ds`), where the pad shows them. They
  have to be entered at the registrar by hand; use the SHA-256 one (digest
  type 2). Until then the zone is signed but resolvers do not validate it.
- **`is_dnssec` has three states.** `true` signs. `false` stops signing: both
  nameservers drop the key and the key document is deleted; switching on
  again makes a new key and a new DS. A document **without** the field is
  left as it is, so a writer that does not know the field cannot unsign a
  zone by dropping it.
- Records changed through the worker are re-signed by PowerDNS on their own;
  no `pdnsutil rectify-zone` is needed.

> **Remove the DS at the registrar before switching DNSSEC off or deleting a
> signed domain**, and wait until it is gone from the parent zone. A DS that
> points at a key the nameservers no longer have makes validating resolvers
> refuse the whole domain.

## Checking

`./dworker dns-check` reports for a signed domain:

- a nameserver that does not sign, or signs with another key than the stored
  one (a failed check);
- a DS at the parent zone that belongs to another key (a failed check);
- no DS at the parent zone (a note, with the DS to register).

## Taking over zones signed by hand

Zones signed with `pdnsutil secure-zone` before desk knew DNSSEC keep their
key, and with it the DS at the registrar. Run once, in the dns container of
one nameserver:

```bash
./dworker dns-import-powerdns          # reports, changes nothing
./dworker dns-import-powerdns --write
```

For each signed zone that has a domain document it stores the key in its key
document and sets `is_dnssec` and `dnssec_ds` on the domain document. The private
key is never printed. The same command takes over CAA records, see
[CAA records](dns-caa.md).

Until the import has run, such a zone is simply left alone: its document has
no `is_dnssec` field.
