import httpx

from desk.command import SettingsCommand, SettingsCommandDb
from desk.utils import AttributeDict, get_map_doc
from desk.plugin.dns.dnsbase import DnsValidator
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

    def _delete_all(self):
        zones = self.pdns.get_domains()
        print(
            f"Delete all {len(zones)} zones from PowerDNS? Everything that is"
            " only in PowerDNS goes with them: DNSSEC keys, and records of"
            " types desk does not manage (CAA)."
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
            " (CAA) stay."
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
