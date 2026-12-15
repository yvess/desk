import httpx

from desk.command import SettingsCommand, SettingsCommandDb
from desk.utils import AttributeDict, encode_json, get_map_doc
from desk.plugin.dns.dnsbase import (
    DnsValidator, caa_content, caa_item, dnssec_key_id, from_fqdn, to_fqdn
)
from desk.plugin.dns.powerdns import Powerdns
from desk.plugin.base import MergedDoc


class PowerdnsExportCommand(SettingsCommand):
    def setup_parser(self, subparsers, config_parser):
        export_powerdns_parser = subparsers.add_parser(
            'dns-export-powerdns',
            help="""converts powerdns data to plain text""",
            description="""Converts plain text dns data for diff from ldif plaintext"""
        )
        export_powerdns_parser.add_argument(
            *config_parser['args'], **config_parser['kwargs']
        )

        export_powerdns_parser.add_argument(
            "dest",
            help="dest of the plain text dns data file",
        )

        return export_powerdns_parser

    def run(self):
        pdns = Powerdns(self.settings)
        dest = self.settings.dest
        output = []

        domains = pdns.get_domains()

        for domain in domains:
            records = pdns.get_records(domain)
            for rtype in records:
                for record in records[rtype]:
                    entry = f"{domain} {rtype.upper()} {record[0]} {record[1]}\n"
                    output.append(entry)
        output.sort()
        with open(dest, 'w') as f:
            f.writelines(output)


class PowerdnsRebuildCommand(SettingsCommandDb):
    def setup_parser(self, subparsers, config_parser):
        rebuild_powerdns_parser = subparsers.add_parser(
            'dns-rebuild-powerdns',
            help="""rebuilds the dns entries for a domain""",
            description="""rebuilds the dns entries for a domain, or all domains"""
        )
        rebuild_powerdns_parser.add_argument(
            *config_parser['args'], **config_parser['kwargs']
        )

        rebuild_powerdns_parser.add_argument(
            "target", default=None, nargs="?",
            help="""name of the domain to process, or nothing for all
                 domains (asks first; zones are patched in place)""",
        )

        rebuild_powerdns_parser.add_argument(
            "-d", "--only-delete", dest="only_delete",
            action="store_true", default=False,
            help="""delete every zone and what is only in PowerDNS
                 (DNSSEC keys, CAA records), no rebuild; asks first"""
        )

        return rebuild_powerdns_parser

    def _rebuild(self, domain):
        # view rows are plain dicts; MergedDoc reads doc.template_id
        rows = self.db.view("domain_by_name", include_docs=True, key=domain)
        if not rows:
            raise LookupError(f"domain {domain} not found in {self.db.db_name}")
        doc = MergedDoc(self.db, AttributeDict(rows[0]['doc'])).doc
        self.pdns.doc = doc
        # create() syncs an existing zone rather than recreating it, so the
        # SOA serial keeps climbing instead of restarting
        self.pdns.create()
        # a rebuilt or new nameserver gets a signed domain's key back
        self.pdns.sync_dnssec(self.db)

    def _delete_all(self):
        zones = self.pdns.get_domains()
        print(
            f"Delete all {len(zones)} zones from PowerDNS? Everything that is"
            " only in PowerDNS goes with them: DNSSEC keys desk does not have,"
            " records no document lists, and types desk does not manage."
        )
        if input("yes/no: ").lower() != 'yes':
            return
        self.pdns.del_domains()
        print(f"{len(zones)} zones deleted")

    def _rebuild_all(self):
        domains = [row['key'] for row in self.db.view("domain_by_name")]
        zones = self.pdns.get_domains()
        print(
            f"Rebuild all {len(domains)} domains? Each zone is patched in"
            " place: DNSSEC keys and records of types desk does not manage"
            " stay. Other records the document does not list are deleted, CAA"
            " included."
        )
        if input("yes/no: ").lower() != 'yes':
            return
        failed = []
        for domain in domains:
            # one zone PowerDNS refuses must not stop the other eighty
            try:
                self._rebuild(domain)
            except (httpx.HTTPError, ValueError) as error:
                print(f"FAIL {domain}: {error}")
                failed.append(domain)
            else:
                print(f"ok   {domain}")
        # patching in place leaves these where they are; say so
        for zone in sorted(set(zones) - set(domains)):
            print(f"no document, zone left as it is: {zone}")
        print(f"{len(domains) - len(failed)}/{len(domains)} zones rebuilt")
        # worker.py turns a False into exit status 1
        return not failed

    def run(self):
        self.pdns = Powerdns(self.settings)
        if self.settings.only_delete and not self.settings.target:
            return self._delete_all()
        # a rebuild without the map would fail on the first `$ip_` value
        map_doc = get_map_doc(self.db, self.pdns.map_doc_id)
        if map_doc is None:
            raise LookupError(
                f"{self.pdns.map_doc_id} not found in {self.db.db_name}"
            )
        self.pdns.set_lookup_map(map_doc)

        if self.settings.target:
            self._rebuild(self.settings.target)
        else:
            return self._rebuild_all()


class PowerdnsImportCommand(SettingsCommandDb):
    """Take over what was entered into PowerDNS by hand.

    CAA records were added with pdnsutil before desk knew the type. Now that
    the worker manages CAA, a record the document does not list is deleted on
    the next rebuild of the zone, so the documents have to learn them first.

    Zones signed with `pdnsutil secure-zone` are taken over too: the domain
    document gets `is_dnssec` and the key is stored in its key document, so the
    worker keeps the key (and with it the DS at the registrar) instead of
    making a new one.

    Run once where the PowerDNS API is, in the dns container of one
    nameserver.
    """

    def setup_parser(self, subparsers, config_parser):
        import_parser = subparsers.add_parser(
            'dns-import-powerdns',
            help="""copy hand-made CAA records and DNSSEC keys from
                 PowerDNS into CouchDB""",
            description="""Reads the CAA records and the DNSSEC key of every
            zone that has a domain document and reports where CouchDB
            differs. Changes nothing unless --write is given."""
        )
        import_parser.add_argument(
            *config_parser['args'], **config_parser['kwargs']
        )
        import_parser.add_argument(
            "-w", "--write", dest="write",
            action="store_true", default=False,
            help="""write the records into the documents""",
        )
        return import_parser

    def _caa_in_zone(self, pdns, domain):
        zone = pdns._request('GET', f'/zones/{domain}.').json()
        items = [
            caa_item(
                from_fqdn(rrset['name'].rstrip('.'), domain),
                record['content'],
            )
            for rrset in zone['rrsets'] if rrset['type'] == 'CAA'
            for record in rrset['records']
        ]
        return sorted(items, key=lambda item: (item['name'], item['tag']))

    def _import_key(self, pdns, doc):
        """Store a signed zone's key, unless its key document is there.

        Returns the stored key's public part, which goes onto the domain
        document. Both nameservers end up with the stored key, so a different
        one in this PowerDNS is reported and not used. None for a domain that
        is being switched off and only waits for its order.
        """
        domain = doc['domain']
        keys_url = f'/zones/{domain}./cryptokeys'
        keys = pdns._request('GET', keys_url).json()
        key = pdns._request('GET', f"{keys_url}/{keys[0]['id']}").json()
        key_id = dnssec_key_id(domain)
        response = self.db.get(key_id)
        if response.status_code == 404:
            # the private key is not printed
            print(f"{domain}: DNSSEC key, DS {key['ds'][0]}")
            if self.settings.write:
                self.db.put(key_id, json={
                    '_id': key_id, 'type': 'dnssec_key', 'domain': domain,
                    'dnskey': key['dnskey'], 'ds': key['ds'],
                    'privatekey': key['privatekey'],
                }).raise_for_status()
        else:
            response.raise_for_status()
            stored = response.json()
            if doc.get('is_dnssec') is False:
                return None
            if stored['dnskey'] != key['dnskey']:
                print(
                    f"{domain}: this PowerDNS signs with another key than the"
                    " stored one; dns-rebuild-powerdns replaces it"
                )
            key = stored
        return {'dnssec_ds': key['ds'], 'dnssec_dnskey': key['dnskey']}

    def run(self):
        changed = 0
        with Powerdns(self.settings) as pdns:
            signed = {
                zone['name'].rstrip('.')
                for zone in pdns._request('GET', '/zones').json()
                if zone.get('dnssec')
            }
            zones = set(pdns.get_domains())
            for row in self.db.view("domain_by_name", include_docs=True):
                # the document as stored, not merged with its template: this
                # is written back
                doc = row['doc']
                domain = doc['domain']
                if domain not in zones:
                    continue
                # only added, never removed: the document may already hold
                # records that wait for their order
                known = {
                    (to_fqdn(item['name'], domain), caa_content(item))
                    for item in doc.get('caa', [])
                }
                missing = [
                    item for item in self._caa_in_zone(pdns, domain)
                    if (to_fqdn(item['name'], domain), caa_content(item))
                    not in known
                ]
                differs = bool(missing)
                for item in missing:
                    print(
                        f"{domain}: CAA {item['name']} {item['flag']} "
                        f"{item['tag']} {item['value']}"
                    )
                if missing:
                    doc['caa'] = doc.get('caa', []) + missing
                public = domain in signed and self._import_key(pdns, doc)
                if public:
                    signing = {'is_dnssec': True, **public}
                    if any(doc.get(key) != signing[key] for key in signing):
                        differs = True
                        print(f"{domain}: signed, document gets is_dnssec")
                        doc.update(signing)
                if not differs:
                    continue
                changed += 1
                if self.settings.write:
                    self.db.put(
                        url=doc['_id'], content=encode_json(doc)
                    ).raise_for_status()
        if self.settings.write:
            print(f"{changed} documents updated")
        else:
            print(f"{changed} documents differ; --write updates them")


class DnsCheckCommand(SettingsCommandDb):
    """Read the zones back over DNS and compare them with CouchDB.

    The worker writes zones through the PowerDNS API; this asks the nameservers
    the documents name whether they actually answer with what the document
    says. It is the only check that covers the whole path, and it is what the
    old integration suite used to assert.
    """

    def setup_parser(self, subparsers, config_parser):
        check_parser = subparsers.add_parser(
            'dns-check',
            help="""check the nameservers against the domain documents""",
            description="""Queries every nameserver a domain names and reports
            whether the answers match the document."""
        )
        check_parser.add_argument(
            *config_parser['args'], **config_parser['kwargs']
        )
        check_parser.add_argument(
            "target", default=None, nargs="?",
            help="name of the domain to check, or nothing for all domains",
        )
        check_parser.add_argument(
            "-n", "--nameserver", dest="nameservers",
            action="append", default=[], metavar="NAME=ADDRESS",
            help="""resolve a nameserver name to this address instead of
                 looking it up (repeatable)""",
        )
        return check_parser

    def run(self):
        lookup = dict(
            entry.split('=', 1) for entry in self.settings.nameservers
        )
        map_doc = get_map_doc(self.db, DnsValidator.map_doc_id)
        lookup_map = map_doc['map'] if map_doc is not None else {}

        domains = [self.settings.target] if self.settings.target else [
            row['key'] for row in self.db.view("domain_by_name")
        ]
        failed = []
        unreachable = set()
        for domain in domains:
            rows = self.db.view(
                "domain_by_name", include_docs=True, key=domain
            )
            if not rows:
                raise LookupError(
                    f"domain {domain} not found in {self.db.db_name}"
                )
            doc = MergedDoc(self.db, AttributeDict(rows[0]['doc'])).doc
            validator = DnsValidator(
                doc, lookup=lookup, lookup_map=lookup_map,
                unreachable=unreachable,
            )
            valid = validator.do_check()
            print(f"{'ok  ' if valid else 'FAIL'} {domain}")
            for mismatch in validator.mismatches:
                print(f"     {mismatch}")
            for note in validator.notes:
                print(f"     note: {note}")
            if not valid:
                failed.append(domain)
        print(f"{len(domains) - len(failed)}/{len(domains)} zones match")
        orphans = []
        # Only where the PowerDNS API is configured, which is on the
        # nameserver itself: DNS cannot list the zones a server holds. A
        # domain deleted in desk whose zone stayed is found this way.
        if (not self.settings.target
                and getattr(self.settings, 'powerdns_api_url', None)):
            with Powerdns(self.settings) as pdns:
                orphans = sorted(set(pdns.get_domains()) - set(domains))
            for zone in orphans:
                print(f"FAIL {zone}: zone in this PowerDNS, no active document")
        # worker.py turns a False into exit status 1
        return not failed and not orphans
