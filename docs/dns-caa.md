# CAA records

A domain's record list has a CAA type next to A, CNAME, TXT and the others:
name (`@` for the domain itself), flag (`0`, or `128` for critical), tag
(`issue`, `issuewild` or `iodef`) and value (the certificate authority, for
example `letsencrypt.org`). The worker writes it as
`0 issue "letsencrypt.org"`, and `dworker dns-check` compares it like every
other record.

## Taking over records made by hand

Before desk knew the type, CAA records were added straight into PowerDNS with
`pdnsutil add-record`. The worker now manages CAA, which means: **a CAA record
the domain document does not list is deleted** the next time the zone is
rebuilt or its CAA records change. The documents have to learn the existing
records first.

Order matters. Do it in this order, once per installation:

1. **Deploy the pad with CAA support first.** An older pad does not know the
   `caa` list and drops it from a document on its next save; the worker would
   then delete the record.
2. **Import**, in the dns container of one nameserver (where the PowerDNS API
   is):

   ```bash
   ./dworker dns-import-powerdns          # reports, changes nothing
   ./dworker dns-import-powerdns --write  # writes the documents
   ```

   The first form prints one line per record a document lacks,
   `example.ch: CAA @ 0 issue letsencrypt.org`, and how many documents
   differ. The second adds those records to the `caa` list of each document;
   nothing is removed from a document. PowerDNS is only read. Running it again
   reports `0 documents`.
3. **Check** both nameservers against the documents:

   ```bash
   ./dworker dns-check
   ```

   A nameserver that lacks a record the other one had shows up as a CAA
   mismatch. `./dworker dns-rebuild-powerdns example.ch` on that nameserver
   writes it.

A new CAA record is added with `pdnsutil` no longer: enter it in the pad and
send an order.
