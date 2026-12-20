"""Tests for the DNS update path.

`Updater._create_diff` turns two versions of a domain document into the
add/update/remove instructions the DNS backend replays against a live zone.
Nothing guarded it before, so these tests pin what it does today, on the real
fixture documents, ahead of the PowerDNS backend swap (M5) -- they have to keep
passing across that swap.
"""
import copy
import json
import logging
import os
import unittest
from unittest.mock import patch

import dns.dnssec
import dns.name
import dns.rdata
import dns.rdataclass
import dns.rdatatype
import dns.resolver
import httpx

from desk import Worker
from desk.plugin.base import Updater
from desk.plugin.dns.dnsbase import (
    DnsBase, DnsValidator, caa_content, caa_item, document_problems,
    from_fqdn, to_fqdn
)
from desk.plugin.dns.powerdns import Powerdns, txt_content, txt_value
from desk.utils import AttributeDict, CouchDBClient, ObjectDict

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures')


def fixture(name):
    with open(os.path.join(FIXTURES, f'couchdb-{name}.json')) as f:
        return json.load(f)


class StubResolver:
    """A dns.resolver.Resolver that answers from a dict.

    Keyed by (name, record type); anything not in it is NXDOMAIN, which is what
    a nameserver that never got the record would say.
    """

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.nameservers = []
        self.asked = []

    def resolve(self, name, record_type):
        self.asked.append((name, record_type))
        try:
            texts = self.answers[(name, record_type)]
        except KeyError:
            raise dns.resolver.NXDOMAIN(qnames=[name])
        return [
            dns.rdata.from_text(
                dns.rdataclass.IN, dns.rdatatype.from_text(record_type), text
            )
            for text in texts
        ]


class DnsValidatorTestCase(unittest.TestCase):
    """`dworker dns-check` reads a zone back over DNS to confirm it landed."""

    DOC = {
        'domain': 'test',
        'nameservers': ['ns1.localhost'],
        'a': [{'host': 'www', 'ip': '172.17.1.20'},
              {'host': '@', 'ip': '172.17.1.30'}],
        'cname': [{'alias': 'blog', 'host': 'www'}],
        'mx': [{'host': 'mx1.test', 'priority': '10'}],
        'txt': [{'name': '@', 'content': 'v=spf1 -all'}],
    }
    ANSWERS = {
        ('www.test', 'A'): ['172.17.1.20'],
        ('test', 'A'): ['172.17.1.30'],
        ('blog.test', 'CNAME'): ['www.test.'],
        ('test', 'MX'): ['10 mx1.test.'],
        ('test', 'TXT'): ['"v=spf1 -all"'],
    }

    def validator(self, doc=None, answers=None):
        resolver = StubResolver(
            self.ANSWERS if answers is None else answers
        )
        validator = DnsValidator(
            doc or self.DOC, lookup={'ns1.localhost': '127.0.0.1'},
            resolver=resolver,
        )
        self.resolver = resolver
        return validator

    def test_a_zone_that_matches_the_document_is_valid(self):
        self.assertTrue(self.validator().do_check())

    def test_it_points_the_resolver_at_the_documents_nameserver(self):
        self.validator().do_check()

        self.assertEqual(self.resolver.nameservers, ['127.0.0.1'])

    def test_a_wrong_address_is_invalid(self):
        answers = {**self.ANSWERS, ('www.test', 'A'): ['172.17.1.99']}

        self.assertFalse(self.validator(answers=answers).do_check())

    def test_a_wrong_address_is_named_with_both_values(self):
        answers = {**self.ANSWERS, ('www.test', 'A'): ['172.17.1.99']}
        validator = self.validator(answers=answers)

        validator.do_check()

        self.assertEqual(validator.mismatches, [
            "ns1.localhost A www.test: document has '172.17.1.20', "
            "nameserver answers ['172.17.1.99']"
        ])

    def test_a_missing_record_is_invalid_not_an_error(self):
        """A nameserver that never got the record answers NXDOMAIN."""
        answers = {
            k: v for k, v in self.ANSWERS.items() if k != ('www.test', 'A')
        }

        self.assertFalse(self.validator(answers=answers).do_check())

    def test_a_refused_zone_is_invalid_not_an_error(self):
        """A nameserver without the zone answers REFUSED, which dnspython
        raises as NoNameservers.
        """
        validator = self.validator()

        def refuse(name, record_type):
            raise dns.resolver.NoNameservers()
        self.resolver.resolve = refuse

        self.assertFalse(validator.do_check())

    def test_txt_content_is_compared_at_the_records_own_name(self):
        """Each TXT record is asked for at its own name and compared on the
        joined strings of the rdata.
        """
        self.validator().do_check()

        self.assertIn(('test', 'TXT'), self.resolver.asked)

    def test_a_wrong_txt_body_is_invalid(self):
        answers = {**self.ANSWERS, ('test', 'TXT'): ['"v=spf1 ~all"']}

        self.assertFalse(self.validator(answers=answers).do_check())

    def test_a_txt_value_the_document_holds_quoted_matches_its_text(self):
        """Documents written for the old backend carry the quotes."""
        doc = dict(self.DOC, txt=[{'name': '@', 'content': '"v=spf1 -all"'}])

        self.assertTrue(self.validator(doc=doc).do_check())

    def test_a_map_variable_is_resolved_before_comparing(self):
        doc = dict(self.DOC, a=[{'host': 'www', 'ip': '$ip_web1'}])
        resolver = StubResolver(self.ANSWERS)
        validator = DnsValidator(
            doc, lookup={'ns1.localhost': '127.0.0.1'}, resolver=resolver,
            lookup_map={'$ip_web1': '172.17.1.20'},
        )

        self.assertTrue(validator.do_check())

    def test_a_map_variable_the_map_lacks_is_invalid_not_an_error(self):
        doc = dict(self.DOC, a=[{'host': 'www', 'ip': '$ip_gone'}])
        validator = DnsValidator(
            doc, lookup={'ns1.localhost': '127.0.0.1'},
            resolver=StubResolver(self.ANSWERS),
            lookup_map={'$ip_web1': '172.17.1.20'},
        )

        self.assertFalse(validator.do_check())

    SRV_DOC = {
        'domain': 'test', 'nameservers': ['ns1.localhost'],
        'srv': [{
            'name': '_sip._tcp.test', 'priority': 10, 'weight': 5,
            'port': 5060, 'targethost': 'sip.test',
        }],
    }

    def test_an_srv_record_is_compared(self):
        """SRV was not looked at; two broken ones went unreported."""
        answers = {('_sip._tcp.test', 'SRV'): ['10 5 5060 sip.test.']}

        self.assertTrue(
            self.validator(doc=self.SRV_DOC, answers=answers).do_check()
        )

    def test_an_srv_name_without_the_zone_is_asked_for_inside_it(self):
        doc = dict(self.SRV_DOC, srv=[
            dict(self.SRV_DOC['srv'][0], name='_sip._tcp')
        ])
        answers = {('_sip._tcp.test', 'SRV'): ['10 5 5060 sip.test.']}

        self.assertTrue(self.validator(doc=doc, answers=answers).do_check())

    def test_a_missing_srv_record_is_named(self):
        validator = self.validator(doc=self.SRV_DOC, answers={})

        self.assertFalse(validator.do_check())
        self.assertEqual(validator.mismatches, [
            "ns1.localhost SRV _sip._tcp.test: document has "
            "'10 5 5060 sip.test.', nameserver answers nothing"
        ])

    CAA_DOC = {
        'domain': 'test', 'nameservers': ['ns1.localhost'],
        'caa': [{'name': '@', 'flag': 0, 'tag': 'issue',
                 'value': 'letsencrypt.org'}],
    }

    def test_a_caa_record_is_compared(self):
        answers = {('test', 'CAA'): ['0 issue "letsencrypt.org"']}

        self.assertTrue(
            self.validator(doc=self.CAA_DOC, answers=answers).do_check()
        )

    def test_a_caa_record_with_another_issuer_is_named(self):
        answers = {('test', 'CAA'): ['0 issue "other-ca.example"']}
        validator = self.validator(doc=self.CAA_DOC, answers=answers)

        self.assertFalse(validator.do_check())
        self.assertEqual(validator.mismatches, [
            "ns1.localhost CAA test: document has "
            "'0 issue \"letsencrypt.org\"', nameserver answers "
            "['0 issue \"other-ca.example\"']"
        ])

    # a made-up key: 64 bytes of P-256 public key, base64
    DNSKEY = ('257 3 13 AQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyAh'
              'IiMkJSYnKCkqKywtLi8wMTIzNDU2Nzg5Ojs8PT4/QA==')

    def signed(self, ns_keys, parent_ds, domain='test', **doc):
        """A signed domain checked against its nameserver and its parent."""
        doc = {'domain': domain, 'nameservers': ['ns1.localhost'],
               'is_dnssec': True, **doc}
        answers = {(domain, 'DNSKEY'): ns_keys} if ns_keys else {}
        parent = StubResolver(
            {(domain, 'DS'): parent_ds} if parent_ds else {}
        )
        validator = DnsValidator(
            doc, lookup={'ns1.localhost': '127.0.0.1'},
            resolver=StubResolver(answers), parent_resolver=parent,
        )
        self.ds = dns.dnssec.make_ds(
            dns.name.from_text(domain),
            dns.rdata.from_text('IN', 'DNSKEY', self.DNSKEY), 'SHA256',
        ).to_text()
        return validator

    def test_a_signed_domain_with_its_key_and_ds_is_valid(self):
        validator = self.signed([self.DNSKEY], None)
        validator.doc['dnssec_ds'] = [self.ds]
        validator.parent_resolver.answers = {('test', 'DS'): [self.ds]}

        self.assertTrue(validator.do_check())
        self.assertEqual(validator.notes, [])

    def test_a_signed_domain_the_nameserver_does_not_sign(self):
        validator = self.signed([], None)

        self.assertFalse(validator.do_check())
        self.assertEqual(validator.mismatches, [
            'ns1.localhost DNSSEC: document has is_dnssec, nameserver answers '
            'no DNSKEY'
        ])

    def test_a_nameserver_signing_with_another_key(self):
        validator = self.signed([self.DNSKEY], None)
        validator.doc['dnssec_ds'] = ['1 13 2 ' + '00' * 32]
        validator.parent_resolver.answers = {
            ('test', 'DS'): ['1 13 2 ' + '00' * 32]
        }

        self.assertFalse(validator.do_check())
        self.assertIn('another key', validator.mismatches[0])

    def test_no_ds_at_the_parent_is_a_note_not_a_failure(self):
        """The zone is signed, resolvers just do not validate it yet."""
        validator = self.signed([self.DNSKEY], None)
        validator.doc['dnssec_ds'] = [self.ds]

        self.assertTrue(validator.do_check())
        self.assertIn('no DS at the parent zone', validator.notes[0])

    def test_a_ds_of_another_key_at_the_parent_fails(self):
        """Validating resolvers refuse the whole domain then."""
        validator = self.signed([self.DNSKEY], None)
        validator.doc['dnssec_ds'] = [self.ds]
        validator.parent_resolver.answers = {
            ('test', 'DS'): ['1 13 2 ' + '00' * 32]
        }

        self.assertFalse(validator.do_check())
        self.assertIn('DS at the parent zone', validator.mismatches[0])

    def test_another_digest_of_the_same_key_at_the_parent_is_fine(self):
        sha384 = '1 13 4 ' + 'ab' * 48
        validator = self.signed([self.DNSKEY], None)
        validator.doc['dnssec_ds'] = [self.ds, sha384]
        validator.parent_resolver.answers = {('test', 'DS'): [sha384]}

        self.assertTrue(validator.do_check())

    def test_a_nameserver_that_does_not_answer_is_reported_once(self):
        """A timeout used to end the whole run with a traceback."""
        validator = self.validator()

        def timeout(name, record_type):
            self.resolver.asked.append((name, record_type))
            raise dns.resolver.LifetimeTimeout(timeout=5, errors=[])
        self.resolver.resolve = timeout

        self.assertFalse(validator.do_check())
        self.assertEqual(
            validator.mismatches,
            ['ns1.localhost: no answer from the nameserver (timeout)'],
        )
        self.assertEqual(len(self.resolver.asked), 1)

    def test_an_unreachable_nameserver_is_not_asked_again(self):
        """dns-check shares the set between the zones' validators."""
        resolver = StubResolver(self.ANSWERS)
        validator = DnsValidator(
            self.DOC, lookup={'ns1.localhost': '127.0.0.1'},
            resolver=resolver, unreachable={'ns1.localhost'},
        )

        self.assertFalse(validator.do_check())
        self.assertEqual(resolver.asked, [])
        self.assertEqual(len(validator.mismatches), 1)

    def test_a_nameserver_name_that_does_not_resolve_is_reported(self):
        doc = dict(self.DOC, nameservers=['ns9.localhost'])
        validator = self.validator(doc=doc)
        with patch(
            'desk.plugin.dns.dnsbase.gethostbyname',
            side_effect=OSError('Name or service not known'),
        ):
            self.assertFalse(validator.do_check())

        self.assertEqual(validator.mismatches, [
            'ns9.localhost: no answer from the nameserver '
            '(Name or service not known)'
        ])

    def test_a_nameserver_without_an_override_is_looked_up(self):
        """`-n` overrides one nameserver; the others still resolve."""
        doc = dict(self.DOC, nameservers=['ns1.localhost', 'ns2.localhost'])
        validator = self.validator(doc=doc)
        with patch(
            'desk.plugin.dns.dnsbase.gethostbyname', return_value='10.0.0.2'
        ) as gethostbyname:
            validator.do_check()

        gethostbyname.assert_called_once_with('ns2.localhost')
        self.assertEqual(self.resolver.nameservers, ['10.0.0.2'])

    def test_a_plain_dict_document_is_read(self):
        """MergedDoc hands over a plain dict when there is no template."""
        doc = {'domain': 'test', 'nameservers': ['ns1.localhost'],
               'a': [{'host': 'www', 'ip': '172.17.1.20'}]}

        self.assertTrue(self.validator(doc=doc).do_check())


class DocumentProblemsTest(unittest.TestCase):
    """Documents PowerDNS refuses as a whole.

    Rebuilding every zone turned up three such documents whose zones
    `dns-check` had passed: each record was answered, so nothing was said.
    """

    def problems(self, **records):
        return document_problems({'domain': 'test.ch', **records})

    def test_a_clean_document_has_none(self):
        self.assertEqual(self.problems(
            a=[{'host': '@', 'ip': '1.2.3.4'}, {'host': 'www', 'ip': '1.2.3.4'}],
            cname=[{'alias': 'blog', 'host': 'www'}],
            mx=[{'host': 'mx1.test.ch', 'priority': 10}],
            txt=[{'name': '@', 'content': 'v=spf1 a mx -all'}],
            srv=[{'name': '_sip._tcp', 'targethost': 'sip.test.ch',
                  'priority': 1, 'weight': 1, 'port': 5060}],
        ), [])

    def test_a_name_with_a_cname_and_another_record(self):
        self.assertEqual(self.problems(
            a=[{'host': 'gal', 'ip': '1.2.3.4'}],
            cname=[{'alias': 'gal', 'host': 'www'}],
        ), ['CNAME gal.test.ch: the name also has other records (A)'])

    def test_two_cnames_at_one_name(self):
        self.assertEqual(self.problems(cname=[
            {'alias': 'gal', 'host': 'www'}, {'alias': 'gal', 'host': 'web'},
        ]), ['CNAME gal.test.ch: the name also has other records (CNAME)'])

    def test_a_cname_at_the_zone_itself(self):
        self.assertEqual(
            self.problems(cname=[{'alias': '@', 'host': 'www'}]),
            ['CNAME test.ch: not allowed at the zone itself'],
        )

    def test_the_same_record_twice(self):
        self.assertEqual(self.problems(a=[
            {'host': 'www', 'ip': '1.2.3.4'}, {'host': 'www', 'ip': '1.2.3.4'},
        ]), ["A www.test.ch: '1.2.3.4' is there twice"])

    def test_a_variable_that_doubles_a_literal_address(self):
        doc = {'domain': 'test.ch', 'a': [
            {'host': 'www', 'ip': '1.2.3.4'}, {'host': 'www', 'ip': '$ip_web'},
        ]}
        self.assertEqual(
            document_problems(doc, {'$ip_web': '1.2.3.4'}),
            ["A www.test.ch: '1.2.3.4' is there twice"],
        )

    def test_a_name_outside_the_zone(self):
        self.assertEqual(
            self.problems(cname=[{'alias': 'other.ch.', 'host': 'www'}]),
            ['CNAME other.ch: name is outside the zone'],
        )

    def test_a_space_in_a_name_or_target_but_not_in_txt_content(self):
        self.assertEqual(self.problems(
            cname=[{'alias': 'www', 'host': ' web.test.ch.'}],
            txt=[{'name': '@', 'content': 'v=spf1 a mx -all'}],
        ), ['CNAME www.test.ch: a space in the name or value'])

    def test_a_caa_record_is_not_a_problem_but_doubled_it_is(self):
        caa = {'name': '@', 'flag': 0, 'tag': 'issue', 'value': 'ca.example'}
        self.assertEqual(self.problems(caa=[caa]), [])
        self.assertEqual(
            self.problems(caa=[caa, dict(caa)]),
            ["CAA test.ch: '0 issue \"ca.example\"' is there twice"],
        )

    def test_records_that_differ_only_in_their_numbers_are_not_doubled(self):
        srv = {'name': '_sip._tcp', 'targethost': 'sip.test.ch',
               'priority': 1, 'weight': 1, 'port': 5060}
        mx = {'host': 'mx1.test.ch', 'priority': 10}
        self.assertEqual(self.problems(
            srv=[srv, {**srv, 'port': 5061}], mx=[mx, {**mx, 'priority': 20}],
        ), [])
        self.assertEqual(
            self.problems(mx=[mx, {**mx, 'host': 'mx1.test.ch.'}]),
            ["MX test.ch: '10 mx1.test.ch' is there twice"],
        )

    def test_a_number_that_is_none(self):
        """An empty CAA flag used to end the whole dns-check run."""
        self.assertEqual(self.problems(
            caa=[{'name': '@', 'flag': '', 'tag': 'issue', 'value': 'ca.ex'}],
            mx=[{'host': 'mx1.test.ch', 'priority': None}],
        ), [
            'MX test.ch: priority None is not a valid number',
            "CAA test.ch: flag '' is not a valid number",
        ])

    def test_an_address_of_the_wrong_kind(self):
        self.assertEqual(self.problems(
            a=[{'host': 'www', 'ip': '1.2.3.400'}],
            aaaa=[{'host': 'www', 'ipv6': '1.2.3.4'},
                  {'host': 'web', 'ipv6': '2001:db8::1'}],
        ), [
            "A www.test.ch: '1.2.3.400' is not an IPv4 address",
            "AAAA www.test.ch: '1.2.3.4' is not an IPv6 address",
        ])

    def test_a_variable_the_map_does_not_have(self):
        self.assertEqual(
            self.problems(a=[{'host': 'www', 'ip': '$ip_gone'}]),
            ['A www.test.ch: unknown variable $ip_gone'],
        )

    def test_a_txt_value_once_bare_and_once_quoted(self):
        self.assertEqual(self.problems(txt=[
            {'name': '@', 'content': 'v=spf1 -all'},
            {'name': '@', 'content': '"v=spf1 -all"'},
        ]), ["TXT test.ch: 'v=spf1 -all' is there twice"])

    def test_dns_check_survives_a_caa_flag_that_is_no_number(self):
        doc = {
            'domain': 'test', 'nameservers': ['ns1.localhost'],
            'caa': [{'name': '@', 'flag': '', 'tag': 'issue',
                     'value': 'ca.example'}],
        }
        validator = DnsValidator(
            doc, lookup={'ns1.localhost': '127.0.0.1'},
            resolver=StubResolver(),
        )

        self.assertFalse(validator.do_check())

    def test_dns_check_reports_them_without_asking_the_nameserver(self):
        doc = {
            'domain': 'test', 'nameservers': [],
            'a': [{'host': 'gal', 'ip': '1.2.3.4'}],
            'cname': [{'alias': 'gal', 'host': 'www'}],
        }
        validator = DnsValidator(doc, resolver=StubResolver())

        self.assertFalse(validator.do_check())
        self.assertEqual(validator.mismatches, [
            'document: CNAME gal.test: the name also has other records (A)'
        ])


class CaaContentTest(unittest.TestCase):
    def test_a_document_entry_becomes_master_file_content(self):
        item = {'name': '@', 'flag': '0', 'tag': 'issue',
                'value': 'letsencrypt.org'}
        self.assertEqual(caa_content(item), '0 issue "letsencrypt.org"')

    def test_content_from_powerdns_becomes_a_document_entry(self):
        self.assertEqual(
            caa_item('@', '0 issuewild "ca.example; account=1"'),
            {'name': '@', 'flag': 0, 'tag': 'issuewild',
             'value': 'ca.example; account=1'},
        )

    def test_the_pair_round_trips(self):
        item = {'name': 'sub', 'flag': 128, 'tag': 'iodef',
                'value': 'mailto:security@example.ch'}
        self.assertEqual(caa_item('sub', caa_content(item)), item)


class FqdnTestCase(unittest.TestCase):
    """`to_fqdn`/`from_fqdn` are the one place the `@` and trailing-dot
    cases are decided, for every record type.
    """

    def test_to_fqdn(self):
        cases = [
            # (name, domain, expected)
            ('www', 'test', 'www.test'),
            ('a.b', 'test', 'a.b.test'),
            # `@` is the zone apex
            ('@', 'test', 'test'),
            # a trailing dot means the name is already absolute
            ('www.', 'test', 'www'),
            ('mail.other.ch.', 'test', 'mail.other.ch'),
            # no domain to qualify with: the name stands as it is
            ('ns1.test', None, 'ns1.test'),
            ('ns1.test.', None, 'ns1.test'),
            ('@', None, '@'),
        ]
        for name, domain, expected in cases:
            with self.subTest(name=name, domain=domain):
                self.assertEqual(to_fqdn(name, domain), expected)

    def test_from_fqdn(self):
        cases = [
            ('www.test', 'test', 'www'),
            ('mx1.test', 'test', 'mx1'),
            # the zone apex comes back as `@`
            ('test', 'test', '@'),
            # a name outside the zone keeps its dot
            ('other.ch.', 'test', 'other.ch.'),
            # the root itself has no name
            ('.', 'test', ''),
        ]
        for name, domain, expected in cases:
            with self.subTest(name=name, domain=domain):
                self.assertEqual(from_fqdn(name, domain), expected)

    def test_the_pair_round_trips(self):
        for name in ('www', 'a.b', '@'):
            with self.subTest(name=name):
                self.assertEqual(
                    from_fqdn(to_fqdn(name, 'test'), 'test'), name
                )


class RecordingDns(DnsBase):
    """A DnsBase that only carries `structure` -- the diff needs nothing else."""

    def set_domain(self, domain):
        pass

    def create(self):
        pass

    def update(self, record=None):
        pass

    def delete(self, record=None):
        pass

    def add_domain(self, domain=None):
        pass

    def del_domain(self, domain=None):
        pass

    def add_record(self, key, value, rtype='A', ttl=86400, priority='NULL'):
        pass

    def update_record(self, key, value, rtype='A', ttl=86400, priority='NULL'):
        pass

    def del_record(self, key, value, rtype='A', ttl=86400, priority='NULL'):
        pass

    def del_records(self, rtype, domain=None):
        pass

    def get_domains(self):
        pass

    def get_records(self, domain=None):
        pass


class DiffFixture:
    """Diffs the `dns-test` fixture against a mutated copy of itself.

    The active (pre-change) document is served the way CouchDB serves it: as the
    attachment named after `active_rev` that the foreman writes when a document
    goes active.
    """

    ACTIVE_REV = '1-active'

    def diff(self, mutate):
        old = fixture('dns-test')
        new = copy.deepcopy(old)
        mutate(new)
        docs = {
            'template-email': fixture('template-dns'),
            'map-ips': fixture('map-ips'),
            f'dns-test/{self.ACTIVE_REV}': old,
        }

        def handler(request):
            key = request.url.path.split('/desk_drawer/', 1)[1]
            return httpx.Response(200, json=docs[key])

        db = CouchDBClient.db(
            'http://cdb:5984', db_name='desk_drawer',
            transport=httpx.MockTransport(handler),
        )
        self.addCleanup(db.close)
        doc = AttributeDict(
            dict(new, state='changed', active_rev=self.ACTIVE_REV)
        )
        return Updater(db, doc, RecordingDns())._create_diff()

    @staticmethod
    def set_ip(doc, host, ip):
        for record in doc['a']:
            if record['host'] == host:
                record['ip'] = ip


class DomainDiffTest(DiffFixture, unittest.TestCase):
    """What the diff does with the record shapes the frontend actually sends."""

    def test_a_changed_value_is_an_update_looked_up_by_key(self):
        diff = self.diff(lambda d: self.set_ip(d, 'www', '172.17.1.21'))

        self.assertEqual(diff['update']['a'], [
            {'host': 'www', 'ip': '172.17.1.21', 'lookup': 'key'},
        ])
        self.assertEqual(diff['append'], {})

    def test_a_changed_key_is_an_update_looked_up_by_value(self):
        diff = self.diff(
            lambda d: d['cname'].__setitem__(0, {'alias': 'weblog', 'host': 'www'})
        )

        self.assertEqual(diff['update']['cname'], [
            {'alias': 'weblog', 'host': 'www', 'lookup': 'value'},
        ])

    def test_a_new_entry_of_an_existing_type_is_appended(self):
        diff = self.diff(
            lambda d: d['a'].append({'host': 'shop', 'ip': '172.17.1.40'})
        )

        self.assertEqual(diff['append']['a'], [
            {'host': 'shop', 'ip': '172.17.1.40'},
        ])
        self.assertEqual(diff['update'], {})

    def test_removing_an_entry_also_reports_the_shifted_tail(self):
        """json_diff compares lists by position, not identity.

        Dropping `blog2` (index 5 of 7) makes every later entry line up against
        its predecessor, so the diff names the *last* entry as removed and the
        rest as updated. The end state is still right: `Powerdns.update` treats
        any rtype in `update` as "delete them all and recreate from the new
        document", which happens after the remove.
        """
        diff = self.diff(
            lambda d: d.__setitem__(
                'a', [a for a in d['a'] if a['host'] != 'blog2']
            )
        )

        self.assertEqual(diff['remove']['a'], [
            {'host': '@', 'ip': '172.17.1.30'},
        ])
        self.assertEqual(
            [entry['lookup'] for entry in diff['update']['a']], ['id']
        )

    def test_emptying_a_type_removes_each_of_its_entries(self):
        diff = self.diff(lambda d: d.__setitem__('cname', []))

        self.assertEqual(diff['remove']['cname'], [
            {'alias': 'blog', 'host': 'www'},
            {'alias': 'new', 'host': 'www'},
        ])


class WholeRecordTypeDiffTest(DiffFixture, unittest.TestCase):
    """A record type appearing or disappearing entirely.

    json_diff reports those at the top level rather than under `_update`, and
    `_create_diff` only read `_update` -- so adding a domain's first TXT record,
    an SPF or DKIM entry, produced an empty diff: the zone was never touched and
    the task was still marked done.
    """

    def test_a_brand_new_record_type_is_appended(self):
        diff = self.diff(
            lambda d: d.__setitem__(
                'txt', [{'name': '@', 'content': 'v=spf1 -all'}]
            )
        )

        self.assertEqual(
            diff['append']['txt'], [{'name': '@', 'content': 'v=spf1 -all'}]
        )

    def test_dropping_a_record_types_key_removes_its_entries(self):
        diff = self.diff(lambda d: d.pop('cname'))

        self.assertEqual(diff['remove']['cname'], [
            {'alias': 'blog', 'host': 'www'},
            {'alias': 'new', 'host': 'www'},
        ])

    def test_the_backend_writes_the_new_type(self):
        """The diff has to reach PowerDNS, not just be computed."""
        diff = self.diff(
            lambda d: d.__setitem__(
                'txt', [{'name': '@', 'content': 'v=spf1 -all'}]
            )
        )
        api = PowerdnsApiStub()
        doc = dict(merged_domain(), txt=[
            {'name': '@', 'content': 'v=spf1 -all'}
        ])
        with api.backend(doc=doc, diff=diff) as pdns:
            pdns.update()

        rrsets = api.sent('PATCH')[0]['rrsets']
        self.assertIn({
            'name': 'test.', 'type': 'TXT', 'ttl': 3600,
            'changetype': 'REPLACE',
            'records': [{'content': '"v=spf1 -all"', 'disabled': False}],
        }, rrsets)
        # SOA and NS ride along on every update; nothing else does
        self.assertEqual({r['type'] for r in rrsets}, {'SOA', 'NS', 'TXT'})


class PowerdnsApiStub:
    """A PowerDNS HTTP API that records what was sent to it.

    `zone` is what a GET of the zone answers, so a REPLACE can be checked
    against records that are already there.
    """

    def __init__(self, zone=None, zones=()):
        self.requests = []
        self.zone = zone or {'rrsets': []}
        self.zones = list(zones)

    def handler(self, request):
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body))
        if request.method == 'GET' and request.url.path.endswith('/zones'):
            return httpx.Response(
                200, json=[{'name': name} for name in self.zones]
            )
        if request.method == 'GET':
            return httpx.Response(200, json=self.zone)
        if request.method == 'POST':
            return httpx.Response(201, json={'name': 'test.'})
        return httpx.Response(204)

    def backend(self, doc=None, diff=None):
        pdns = Powerdns(
            ObjectDict(
                powerdns_api_url='http://ns1:8081', powerdns_api_key='devkey'
            ),
            transport=httpx.MockTransport(self.handler),
        )
        pdns.lookup_map = {
            key.replace('@ip_', '$ip_'): value
            for key, value in fixture('map-ips')['map'].items()
        }
        if doc is not None:
            pdns.set_docs(doc)
        if diff is not None:
            pdns.set_diff(diff)
        return pdns

    def sent(self, method):
        return [body for verb, _, body in self.requests if verb == method]


def merged_domain():
    """The domain document as the worker sees it: fixture + its template.

    The fixtures are pre-migration documents, so the `@ip_` map variables are
    converted the way `to0001` converts them -- a live database has `$ip_`.
    """
    doc = fixture('dns-test')
    doc.update({
        k: v for k, v in fixture('template-dns').items()
        if k not in doc and not k.startswith('_') and k != 'type'
    })
    for record in doc['a']:
        record['ip'] = record['ip'].replace('@ip_', '$ip_')
    return doc


class PowerdnsCreateTest(unittest.TestCase):
    """create() POSTs the whole zone in one request."""

    def setUp(self):
        self.api = PowerdnsApiStub()
        with self.api.backend(doc=merged_domain()) as pdns:
            self.created = pdns.create()
        self.body = self.api.sent('POST')[0]
        self.rrsets = {
            (r['name'], r['type']): [x['content'] for x in r['records']]
            for r in self.body['rrsets']
        }

    def test_it_creates_one_native_zone(self):
        self.assertTrue(self.created)
        self.assertEqual(len(self.api.sent('POST')), 1)
        self.assertEqual(self.body['name'], 'test.')
        self.assertEqual(self.body['kind'], 'Native')

    def test_names_are_absolute(self):
        for name, _ in self.rrsets:
            self.assertTrue(name.endswith('.'), name)

    def test_the_soa_serial_is_left_to_powerdns(self):
        soa = self.rrsets[('test.', 'SOA')][0]

        self.assertEqual(soa.split()[2], '1')

    def test_the_soa_mailbox_is_a_domain_name(self):
        """`dsnmaster@test` in the document is not valid SOA content.

        The API rejects it with 422; the sqlite backend wrote it through and
        PowerDNS served an escaped `dsnmaster\\@test.`
        """
        soa = self.rrsets[('test.', 'SOA')][0]

        self.assertTrue(
            soa.startswith('ns1.localhost. dsnmaster.test. 1 '), soa
        )

    def test_a_records_use_the_host_as_the_name(self):
        self.assertEqual(self.rrsets[('www.test.', 'A')], ['172.17.1.20'])

    def test_the_root_a_record_is_the_zone_apex(self):
        self.assertEqual(self.rrsets[('test.', 'A')], ['172.17.1.30'])

    def test_a_map_variable_is_resolved(self):
        self.assertEqual(self.rrsets[('blog2.test.', 'A')], ['172.17.1.10'])

    def test_an_srv_name_without_the_zone_gets_it(self):
        """Written as it stood, the record landed outside the zone, and
        PowerDNS 5 then refused every later change to that zone."""
        doc = merged_domain()
        doc['srv'] = [
            {'name': '_sip._tcp', 'priority': 10, 'weight': 5,
             'port': 5060, 'targethost': 'sip.test.tt'},
            {'name': f"_xmpp._tcp.{doc['domain']}", 'priority': 10,
             'weight': 5, 'port': 5222, 'targethost': 'xmpp.test.tt'},
        ]
        api = PowerdnsApiStub()
        with api.backend(doc) as pdns:
            pdns.create()
        names = {
            rrset['name'] for rrset in api.sent('POST')[0]['rrsets']
            if rrset['type'] == 'SRV'
        }
        self.assertEqual(names, {
            f"_sip._tcp.{doc['domain']}.", f"_xmpp._tcp.{doc['domain']}.",
        })

    def test_a_caa_record_is_written(self):
        doc = merged_domain()
        doc['caa'] = [{'name': '@', 'flag': 0, 'tag': 'issue',
                       'value': 'letsencrypt.org'}]
        api = PowerdnsApiStub()
        with api.backend(doc) as pdns:
            pdns.create()
        caa = [
            rrset for rrset in api.sent('POST')[0]['rrsets']
            if rrset['type'] == 'CAA'
        ]
        self.assertEqual(len(caa), 1)
        self.assertEqual(caa[0]['name'], f"{doc['domain']}.")
        self.assertEqual(
            [record['content'] for record in caa[0]['records']],
            ['0 issue "letsencrypt.org"'],
        )

    def test_cname_targets_are_absolute(self):
        self.assertEqual(self.rrsets[('blog.test.', 'CNAME')], ['www.test.'])

    def test_mx_records_share_the_apex_and_carry_the_priority(self):
        self.assertEqual(
            self.rrsets[('test.', 'MX')], ['10 mx1.test.', '20 mx2.test.']
        )

    def test_nameservers_become_the_ns_rrset(self):
        self.assertEqual(self.rrsets[('test.', 'NS')], ['ns1.localhost.'])


class PowerdnsFqdnEdgeCaseTest(unittest.TestCase):
    """The `@` and trailing-dot cases, at the RRsets the backend builds."""

    def rrsets(self, **records):
        doc = dict(merged_domain(), **records)
        api = PowerdnsApiStub()
        with api.backend(doc=doc) as pdns:
            pdns.create()
        return {
            (r['name'], r['type']): [x['content'] for x in r['records']]
            for r in api.sent('POST')[0]['rrsets']
        }

    def test_a_cname_alias_of_at_is_the_zone_apex(self):
        rrsets = self.rrsets(cname=[{'alias': '@', 'host': 'www'}])

        self.assertEqual(rrsets[('test.', 'CNAME')], ['www.test.'])
        self.assertNotIn(('@.test.', 'CNAME'), rrsets)

    def test_an_a_host_with_a_trailing_dot_is_absolute(self):
        rrsets = self.rrsets(a=[{'host': 'www.', 'ip': '172.17.1.20'}])

        self.assertEqual(rrsets[('www.', 'A')], ['172.17.1.20'])
        self.assertNotIn(('www..test.', 'A'), rrsets)


class PowerdnsCreateOnExistingZoneTest(unittest.TestCase):
    """A zone that is already there is patched into shape, not refused.

    PowerDNS answers a second POST of the same zone with 409, so a task retried
    after a partial failure could never succeed otherwise.
    """

    def setUp(self):
        zone = {'rrsets': [
            {'name': 'stale.test.', 'type': 'A', 'ttl': 3600,
             'records': [{'content': '10.0.0.9', 'disabled': False}]},
        ]}
        self.api = PowerdnsApiStub(zone=zone, zones=['test.'])
        with self.api.backend(doc=merged_domain()) as pdns:
            self.created = pdns.create()

    def test_it_patches_instead_of_posting(self):
        self.assertTrue(self.created)
        self.assertEqual(self.api.sent('POST'), [])
        self.assertEqual(len(self.api.sent('PATCH')), 1)

    def test_records_the_document_no_longer_has_are_deleted(self):
        rrsets = self.api.sent('PATCH')[0]['rrsets']

        self.assertIn(
            {'name': 'stale.test.', 'type': 'A', 'changetype': 'DELETE'},
            rrsets,
        )

    def test_a_caa_record_the_document_does_not_list_is_deleted(self):
        """CAA is a managed type now. Records made by hand with pdnsutil
        have to be imported into the documents (dns-import-powerdns) before
        a zone is rebuilt, or they go."""
        zone = {'rrsets': [
            {'name': 'test.', 'type': 'CAA', 'ttl': 3600,
             'records': [{'content': '0 issue "letsencrypt.org"'}]},
        ]}
        api = PowerdnsApiStub(zone=zone, zones=['test.'])
        with api.backend(doc=merged_domain()) as pdns:
            pdns.create()

        self.assertIn(
            {'name': 'test.', 'type': 'CAA', 'changetype': 'DELETE'},
            api.sent('PATCH')[0]['rrsets'],
        )

    def test_the_zones_serial_is_kept(self):
        zone = {'rrsets': [
            {'name': 'test.', 'type': 'SOA', 'ttl': 3600,
             'records': [{'content':
                          'ns1.localhost. dsnmaster.test. 2026090205 '
                          '3600 3600 3600 3600'}]},
        ]}
        api = PowerdnsApiStub(zone=zone, zones=['test.'])
        with api.backend(doc=merged_domain()) as pdns:
            pdns.create()

        soa = [r for r in api.sent('PATCH')[0]['rrsets']
               if r['type'] == 'SOA'][0]
        self.assertEqual(soa['records'][0]['content'].split()[2], '2026090205')


class PowerdnsUpdateTest(unittest.TestCase):
    """update() replaces whole RRsets for the record types the diff touched.

    The SOA and NS RRsets go along every time: the diff only covers the
    record types in `structure`, so a changed refresh, hostmaster, nameserver
    or TTL would otherwise never reach the zone.
    """

    def rrsets_for(self, diff, zone=None, doc=None):
        api = PowerdnsApiStub(zone=zone)
        with api.backend(doc=doc or merged_domain(), diff=diff) as pdns:
            pdns.update()
        self.api = api
        return api.sent('PATCH')[0]['rrsets'] if api.sent('PATCH') else []

    def record_types(self, rrsets):
        return {r['type'] for r in rrsets} - {'SOA', 'NS'}

    def test_it_replaces_every_rrset_of_the_changed_type(self):
        rrsets = self.rrsets_for({
            'update': {'a': [{'host': 'www', 'ip': '172.17.1.21'}]},
            'append': {}, 'remove': {},
        })

        self.assertTrue(all(r['changetype'] == 'REPLACE' for r in rrsets))
        self.assertEqual(self.record_types(rrsets), {'A'})

    def test_a_new_caa_record_reaches_the_zone(self):
        caa = {'name': '@', 'flag': 0, 'tag': 'issue', 'value': 'ca.example'}
        doc = dict(merged_domain(), caa=[caa])
        rrsets = self.rrsets_for(
            {'update': {}, 'remove': {}, 'append': {'caa': [caa]}}, doc=doc,
        )

        self.assertEqual(self.record_types(rrsets), {'CAA'})
        content = [
            record['content'] for rrset in rrsets if rrset['type'] == 'CAA'
            for record in rrset['records']
        ]
        self.assertEqual(content, ['0 issue "ca.example"'])

    def test_it_leaves_untouched_types_alone(self):
        rrsets = self.rrsets_for({
            'update': {}, 'remove': {},
            'append': {'cname': [{'alias': 'shop', 'host': 'www'}]},
        })

        self.assertEqual(self.record_types(rrsets), {'CNAME'})

    def test_it_reads_the_zone_once(self):
        self.rrsets_for({
            'update': {'a': [{'host': 'www', 'ip': '172.17.1.21'}]},
            'append': {'cname': [{'alias': 'shop', 'host': 'www'}]},
            'remove': {'txt': [{'name': '@', 'content': 'x'}]},
        })

        self.assertEqual(
            [verb for verb, _, _ in self.api.requests], ['GET', 'PATCH']
        )

    def test_a_name_the_type_no_longer_covers_is_deleted(self):
        """REPLACE only reaches names the document still has."""
        zone = {'rrsets': [
            {'name': 'gone.test.', 'type': 'A', 'ttl': 3600,
             'records': [{'content': '10.0.0.9', 'disabled': False}]},
        ]}
        rrsets = self.rrsets_for(
            {'update': {'a': []}, 'append': {}, 'remove': {}}, zone=zone
        )

        deleted = [r for r in rrsets if r['changetype'] == 'DELETE']
        self.assertEqual(
            deleted, [{'name': 'gone.test.', 'type': 'A',
                       'changetype': 'DELETE'}]
        )

    def test_a_changed_soa_field_reaches_the_zone(self):
        """The old backend rewrote the SOA from the document on every update;
        the diff never carries soa_* fields, so this has to be unconditional.
        """
        doc = merged_domain()
        doc['soa_refresh'] = 7200
        rrsets = self.rrsets_for(
            {'update': {}, 'append': {}, 'remove': {}}, doc=doc
        )

        soa = [r for r in rrsets if r['type'] == 'SOA'][0]
        self.assertEqual(soa['changetype'], 'REPLACE')
        self.assertEqual(
            soa['records'][0]['content'].split()[3:], ['7200'] + ['3600'] * 3
        )

    def test_changed_nameservers_reach_the_zone(self):
        doc = merged_domain()
        doc['nameservers'] = ['ns1.localhost', 'ns2.localhost']
        rrsets = self.rrsets_for(
            {'update': {}, 'append': {}, 'remove': {}}, doc=doc
        )

        ns = [r for r in rrsets if r['type'] == 'NS'][0]
        self.assertEqual(
            [x['content'] for x in ns['records']],
            ['ns1.localhost.', 'ns2.localhost.'],
        )

    def test_the_current_serial_is_handed_back_for_powerdns_to_bump(self):
        """DEFAULT soa-edit-api bumps what it is given; handing it `1` would
        restart the serial at today's 01, below what secondaries have seen.
        """
        zone = {'rrsets': [
            {'name': 'test.', 'type': 'SOA', 'ttl': 3600,
             'records': [{'content':
                          'ns1.localhost. dsnmaster.test. 2026090205 '
                          '3600 3600 3600 3600'}]},
        ]}
        rrsets = self.rrsets_for(
            {'update': {}, 'append': {}, 'remove': {}}, zone=zone
        )

        soa = [r for r in rrsets if r['type'] == 'SOA'][0]
        self.assertEqual(soa['records'][0]['content'].split()[2], '2026090205')

    def test_without_a_diff_it_does_nothing(self):
        api = PowerdnsApiStub()
        with api.backend(doc=merged_domain()) as pdns:
            self.assertFalse(pdns.update())
        self.assertEqual(api.requests, [])


class TxtContentTest(unittest.TestCase):
    """TXT content is quoted master-file syntax: escapes and 255-byte strings."""

    def test_quotes_and_backslashes_are_escaped(self):
        self.assertEqual(
            txt_content('say "hi" c:\\temp'), '"say \\"hi\\" c:\\\\temp"'
        )

    def test_a_long_value_is_split_into_255_byte_strings(self):
        """A DKIM key does not fit one <character-string>."""
        content = txt_content('k' * 300)

        strings = content.split('" "')
        self.assertEqual([len(x.strip('"')) for x in strings], [255, 45])

    def test_an_empty_value_is_one_empty_string(self):
        self.assertEqual(txt_content(''), '""')

    def test_a_value_already_quoted_is_not_quoted_twice(self):
        """The old backend stored the value as it was, so documents carry
        the quotes; escaping them again would publish them as part of the
        record and break the SPF or DKIM entry.
        """
        self.assertEqual(txt_content('"v=spf1 -all"'), '"v=spf1 -all"')

    def test_a_value_already_split_into_strings_is_rejoined(self):
        """A DKIM key entered as `"..." "..."` is one text, split at 255."""
        content = txt_content('"' + 'k' * 200 + '" "' + 'k' * 100 + '"')

        strings = content.split('" "')
        self.assertEqual([len(x.strip('"')) for x in strings], [255, 45])

    def test_quotes_inside_a_bare_value_are_still_escaped(self):
        self.assertEqual(txt_content('a "b" c'), '"a \\"b\\" c"')

    def test_the_export_reverses_it(self):
        for value in ('v=spf1 -all', 'say "hi" c:\\temp', 'k' * 300, ''):
            self.assertEqual(txt_value(txt_content(value)), value)

    def test_the_backend_writes_the_escaped_form(self):
        doc = merged_domain()
        doc['txt'] = [{'name': '@', 'content': 'o\'brien says "hi"'}]
        api = PowerdnsApiStub()
        with api.backend(doc=doc) as pdns:
            pdns.create()

        txt = [r for r in api.sent('POST')[0]['rrsets']
               if r['type'] == 'TXT'][0]
        self.assertEqual(
            txt['records'][0]['content'], '"o\'brien says \\"hi\\""'
        )


class PowerdnsZoneTest(unittest.TestCase):
    def test_delete_removes_the_zone(self):
        api = PowerdnsApiStub()
        with api.backend(doc=merged_domain()) as pdns:
            self.assertTrue(pdns.delete())

        self.assertEqual(
            [(verb, path) for verb, path, _ in api.requests],
            [('DELETE', '/api/v1/servers/localhost/zones/test.')],
        )

    def test_get_domains_strips_the_root_dot(self):
        api = PowerdnsApiStub(zones=['test.'])
        with api.backend() as pdns:
            self.assertEqual(pdns.get_domains(), ['test'])

    def test_an_error_status_raises(self):
        """The sqlite backend logged failures and carried on."""
        def failing(request):
            return httpx.Response(422, json={'error': 'bad record'})

        pdns = Powerdns(
            ObjectDict(
                powerdns_api_url='http://ns1:8081', powerdns_api_key='devkey'
            ),
            transport=httpx.MockTransport(failing),
        )
        pdns.set_docs(merged_domain())
        pdns.lookup_map = {'$ip_web1': '172.17.1.10'}
        with pdns, self.assertRaises(httpx.HTTPStatusError) as raised:
            pdns.create()
        # the reason PowerDNS gave ends up in the worker log through this
        self.assertIn('bad record', str(raised.exception))

    def test_a_variable_the_map_lacks_is_named_in_the_error(self):
        """It was a bare KeyError; the text now reaches the frontend."""
        api = PowerdnsApiStub()
        doc = merged_domain()
        doc['a'][0]['ip'] = '$ip_gone'
        with api.backend() as pdns:
            pdns.set_docs(doc)
            pdns.lookup_map = {'$ip_web1': '172.17.1.10'}
            with self.assertRaisesRegex(ValueError, r'unknown variable \$ip_gone'):
                pdns.create()

    def test_the_api_key_is_sent(self):
        api = PowerdnsApiStub()
        with api.backend() as pdns:
            self.assertEqual(pdns.api.headers['X-API-Key'], 'devkey')


class PowerdnsExportTest(unittest.TestCase):
    """get_records feeds dns-export-powerdns, so its shape has to stay put."""

    def records(self):
        zone = {'rrsets': [
            {'name': 'test.', 'type': 'SOA', 'ttl': 3600,
             'records': [{'content': 'ns1.localhost. hm.test. 1 1 1 1 1'}]},
            {'name': 'test.', 'type': 'NS', 'ttl': 3600,
             'records': [{'content': 'ns1.localhost.'}]},
            {'name': 'www.test.', 'type': 'A', 'ttl': 3600,
             'records': [{'content': '172.17.1.20'}]},
            {'name': 'test.', 'type': 'MX', 'ttl': 3600,
             'records': [{'content': '10 mx1.test.'},
                         {'content': '20 mx2.test.'}]},
            {'name': 'blog.test.', 'type': 'CNAME', 'ttl': 3600,
             'records': [{'content': 'www.test.'}]},
            {'name': 'test.', 'type': 'TXT', 'ttl': 3600,
             'records': [{'content': '"v=spf1 -all"'},
                         {'content': '"p=abc" "def"'}]},
        ]}
        api = PowerdnsApiStub(zone=zone)
        with api.backend() as pdns:
            return pdns.get_records('test')

    def test_the_soa_is_not_exported(self):
        self.assertNotIn('soa', self.records())

    def test_names_come_back_relative_to_the_zone(self):
        records = self.records()

        self.assertEqual(records['a'], [('www', '172.17.1.20')])
        self.assertEqual(records['cname'], [('blog', 'www')])

    def test_mx_priority_is_not_part_of_the_exported_value(self):
        self.assertEqual(
            self.records()['mx'], [('@', 'mx1'), ('@', 'mx2')]
        )

    def test_txt_content_is_unquoted(self):
        """The trailing dot is what the sqlite backend produced too.

        `from_fqdn` is applied to every value type except A/AAAA, and on a
        TXT body it just appends a dot. Kept as it was so the export of a zone
        can be diffed across the backend swap; it only affects this text dump,
        not what is served.
        """
        self.assertEqual(
            self.records()['txt'], [('@', 'p=abcdef.'), ('@', 'v=spf1 -all.')]
        )


class KeyApiStub:
    """The cryptokeys part of the PowerDNS API, with keys it remembers.

    A created key is numbered; an imported one comes back with the DNSKEY
    its private key stands for (here: the text after `private-`).
    """

    def __init__(self, keys=()):
        self.keys = [dict(key) for key in keys]
        self.requests = []
        self.next_id = 10

    def handler(self, request):
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.requests.append((request.method, path.split('/zones/')[1], body))
        if path.endswith('/rectify'):
            return httpx.Response(200, json={'result': 'Rectified'})
        if request.method == 'GET' and path.endswith('/cryptokeys'):
            return httpx.Response(200, json=[
                {k: v for k, v in key.items() if k != 'privatekey'}
                for key in self.keys
            ])
        if request.method == 'GET':
            key_id = int(path.rsplit('/', 1)[1])
            return httpx.Response(
                200, json=next(k for k in self.keys if k['id'] == key_id)
            )
        if request.method == 'POST':
            name = body['content'][len('private-'):] if 'content' in body \
                else f'made{self.next_id}'
            key = key_fixture(name, key_id=self.next_id)
            self.next_id += 1
            self.keys.append(key)
            return httpx.Response(201, json=key)
        key_id = int(path.rsplit('/', 1)[1])
        self.keys = [k for k in self.keys if k['id'] != key_id]
        return httpx.Response(204)

    def calls(self, method):
        return [path for verb, path, _ in self.requests if verb == method]


def key_fixture(name, key_id=1):
    return {
        'id': key_id, 'dnskey': f'257 3 13 {name}', 'ds': [f'1 13 2 {name}'],
        'privatekey': f'private-{name}',
    }


class KeyCouch:
    """The key document's home: GET, PUT (409 when told to) and nothing else."""

    def __init__(self, key_doc=None, taken_by=None):
        self.key_doc = key_doc
        # what another nameserver stores between this one's GET and PUT
        self.taken_by = taken_by
        self.puts = []

    def handler(self, request):
        if request.method == 'PUT':
            self.puts.append(json.loads(request.content))
            if self.taken_by:
                self.key_doc, self.taken_by = self.taken_by, None
                return httpx.Response(409, json={'error': 'conflict'})
            self.key_doc = self.puts[-1]
            return httpx.Response(201, json={'ok': True})
        if self.key_doc is None:
            return httpx.Response(404, json={'error': 'not_found'})
        return httpx.Response(200, json=self.key_doc)


class PowerdnsDnssecTest(unittest.TestCase):
    """Both nameservers sign with one key, which lives in CouchDB."""

    def sync(self, dnssec, keys=(), key_doc=None, taken_by=None):
        self.api = KeyApiStub(keys)
        self.couch = KeyCouch(key_doc, taken_by)
        db = CouchDBClient.db(
            'http://cdb:5984', db_name='desk_drawer',
            transport=httpx.MockTransport(self.couch.handler),
        )
        self.addCleanup(db.close)
        pdns = Powerdns(
            ObjectDict(
                powerdns_api_url='http://ns1:8081', powerdns_api_key='devkey'
            ),
            transport=httpx.MockTransport(self.api.handler),
        )
        doc = {'domain': 'test.ch'}
        if dnssec is not None:
            doc['is_dnssec'] = dnssec
        pdns.set_docs(doc)
        with pdns:
            pdns.sync_dnssec(db)

    def dnskeys(self):
        return [key['dnskey'] for key in self.api.keys]

    def test_the_first_nameserver_makes_the_key_and_stores_it(self):
        self.sync(dnssec=True)

        self.assertEqual(self.dnskeys(), ['257 3 13 made10'])
        stored, = self.couch.puts
        self.assertEqual(stored['_id'], 'dnsseckey-test.ch')
        self.assertEqual(stored['privatekey'], 'private-made10')
        self.assertEqual(stored['ds'], ['1 13 2 made10'])
        self.assertIn('test.ch./rectify', self.api.calls('PUT'))

    def test_the_second_nameserver_imports_the_stored_key(self):
        self.sync(dnssec=True, key_doc=key_fixture('stored'))

        self.assertEqual(self.dnskeys(), ['257 3 13 stored'])
        self.assertEqual(self.couch.puts, [])

    def test_losing_the_race_drops_the_own_key_for_the_stored_one(self):
        """Both workers start at once; CouchDB lets one PUT through."""
        self.sync(dnssec=True, taken_by=key_fixture('other'))

        self.assertEqual(self.dnskeys(), ['257 3 13 other'])

    def test_a_zone_signed_by_hand_keeps_its_key(self):
        """A new key would make the DS at the registrar wrong."""
        self.sync(dnssec=True, keys=[key_fixture('byhand')])

        self.assertEqual(self.dnskeys(), ['257 3 13 byhand'])
        self.assertEqual(self.api.calls('POST'), [])
        self.assertEqual(self.couch.puts[0]['privatekey'], 'private-byhand')

    def test_a_zone_already_in_step_is_left_alone(self):
        self.sync(
            dnssec=True, keys=[key_fixture('same')],
            key_doc=key_fixture('same'),
        )

        self.assertEqual(self.api.calls('POST'), [])
        self.assertEqual(self.api.calls('DELETE'), [])

    def test_a_wrong_key_is_replaced_by_the_stored_one(self):
        self.sync(
            dnssec=True, keys=[key_fixture('wrong')],
            key_doc=key_fixture('stored'),
        )

        self.assertEqual(self.dnskeys(), ['257 3 13 stored'])

    def test_switched_off_removes_the_key_desk_stored(self):
        self.sync(
            dnssec=False, keys=[key_fixture('stored')],
            key_doc=key_fixture('stored'),
        )

        self.assertEqual(self.api.keys, [])

    def test_a_key_made_by_hand_is_not_removed(self):
        """No key document: desk did not sign this zone. An installation that
        has not run dns-import-powerdns yet must not lose its keys."""
        self.sync(dnssec=False, keys=[key_fixture('byhand')])

        self.assertEqual(self.dnskeys(), ['257 3 13 byhand'])
        self.assertEqual(self.api.calls('DELETE'), [])


    def test_without_the_field_a_signed_zone_is_left_alone(self):
        """An older pad drops fields it does not know. Losing `is_dnssec` that
        way must not unsign a zone whose DS is at the registrar."""
        self.sync(
            dnssec=None, keys=[key_fixture('stored')],
            key_doc=key_fixture('stored'),
        )

        self.assertEqual(self.dnskeys(), ['257 3 13 stored'])
        self.assertEqual(self.api.requests, [])


class WorkerBackendFailureTest(unittest.TestCase):
    """A rejected DNS change fails the task; it does not kill the worker.

    The sqlite backend logged every failure and returned normally, so a task
    was marked `done` whether or not the zone had been written. The API backend
    raises instead -- which, unguarded, escapes through the `_changes` queue
    coroutine and stops the worker processing anything further.
    """

    def test_an_unreachable_backend_marks_the_task_failed(self):
        doc = dict(
            merged_domain(), _id='domain-test-ch', state='new', type='domain'
        )
        docs = {
            'map-ips': {'_id': 'map-ips', 'map': {'$ip_web1': '172.17.1.10'}},
            'domain-test-ch': doc,
            'task-1': {'_id': 'task-1', 'type': 'task', 'state': 'new'},
        }
        saved = []

        def couch(request):
            if request.method == 'PUT':
                saved.append(json.loads(request.content))
                return httpx.Response(201, json={'ok': True})
            return httpx.Response(200, json=docs[request.url.path.split('/')[-1]])

        worker = object.__new__(Worker)
        worker.logger = logging.getLogger('desk.test')
        worker.provides = {'domain': [{'backend': 'powerdns', 'name': 'ns1'}]}
        worker.db = CouchDBClient.db(
            'http://cdb:5984', db_name='desk_drawer',
            transport=httpx.MockTransport(couch),
        )
        self.addCleanup(worker.db.close)
        # port 9 is discard: nothing listens, so the API call cannot connect
        worker.settings = ObjectDict(
            powerdns_api_url='http://127.0.0.1:9', powerdns_api_key='devkey'
        )

        with self.assertLogs('desk.test', level='ERROR') as logged:
            worker._run_tasks(task_id='task-1', docs=['domain-test-ch'])

        self.assertIn('task failed on', logged.output[0])
        self.assertEqual(saved[0]['state'], 'error')
        self.assertIn('(domain-test-ch): ', saved[0]['text'])


if __name__ == '__main__':
    unittest.main()
