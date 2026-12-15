import abc
import ipaddress
import re
from socket import gethostbyname
import dns.dnssec
import dns.exception
import dns.name
import dns.resolver

IP_ADDRESS = {4: ipaddress.IPv4Address, 6: ipaddress.IPv6Address}
# one or more "quoted strings", the way a TXT record is written in a zone file
QUOTED_STRINGS = re.compile(r'\s*"(?:[^"\\]|\\.)*"(?:\s+"(?:[^"\\]|\\.)*")*\s*')


class DnsValidator(object):
    """Ask the nameservers whether a zone really says what the document says.

    Used by `dworker dns-check`: the worker writes zones through the PowerDNS
    API, this reads them back over DNS, which is the only check that covers the
    whole path.
    """

    map_doc_id = 'map-ips'

    def __init__(self, doc, lookup=None, resolver=None, lookup_map=None,
                 unreachable=None, parent_resolver=None):
        self.doc = doc
        self.domain = doc['domain']
        self.resolver = resolver or dns.resolver.Resolver()
        # nameserver name -> address, for names the host cannot resolve itself
        self.lookup = lookup or {}
        # the `$ip_` map, so those values can be compared
        self.lookup_map = lookup_map or {}
        # nameservers that did not answer; dns-check hands the same set to
        # every zone's validator so each is waited for only once
        self.unreachable = set() if unreachable is None else unreachable
        self.valid = []
        # one line per record that does not match, for dns-check to print
        self.mismatches = []
        # worth saying, but not a failed check
        self.notes = []
        # asks the world, not the zone's own nameservers: for the DS at the
        # parent zone. Made on first use, only signed domains need it.
        self.parent_resolver = parent_resolver

    def _setup_resolver(self, ns):
        self.nameserver = ns
        # a nameserver without an override is looked up the normal way
        self.resolver.nameservers = [
            self.lookup.get(ns) or gethostbyname(ns)
        ]

    def _answers(self, name, record_type, answer_attr):
        """The values the nameserver returns, as strings.

        A record that is not there is not an error here -- it is an answer of
        nothing, which is what makes the comparison below report it invalid.
        A nameserver that does not have the zone at all answers REFUSED, which
        dnspython raises as NoNameservers; that is the same answer of nothing.
        """
        try:
            response = self.resolver.resolve(name, record_type)
        except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN,
                dns.resolver.NoNameservers):
            return []
        answers = []
        for answer in response:
            if record_type == 'TXT':
                # TXT rdata carries the strings a record was split into
                answers.append(
                    ''.join(part.decode() for part in answer.strings)
                )
            elif record_type in ('SRV', 'CAA'):
                # the whole record as one value: "priority weight port
                # target." and 'flag tag "value"'
                answers.append(answer.to_text())
            else:
                answers.append(str(getattr(answer, answer_attr)))
        return answers

    def _expected(self, item, item_key, record_type, is_fqdn):
        value = str(item[item_key])
        if record_type == 'TXT':
            value = txt_plain(value)
        if value.startswith('$ip_'):
            # a variable the map does not have stays as it is: it matches no
            # answer, so the zone is reported invalid instead of ending the run
            value = self.lookup_map.get(value, value)
        if is_fqdn and not value.endswith("."):
            # an MX host is already qualified; the rest name this zone
            zone = None if record_type == "MX" else self.domain
            value = f"{to_fqdn(value, zone)}."
        return value

    def _query_name(self, item, q_key):
        if q_key == 'domain':
            return self.domain
        if q_key in ('host', 'alias', 'name'):
            return to_fqdn(item[q_key], self.domain)
        return item[q_key]

    def _validate(self, record_type, item_key, q_key='domain',
                  answer_attr='address'):
        for item in self.doc.get(record_type.lower(), []):
            name = self._query_name(item, q_key)
            answers = self._answers(name, record_type, answer_attr)
            is_fqdn = any(answer.endswith(".") for answer in answers)
            expected = self._expected(item, item_key, record_type, is_fqdn)
            self.valid.append(expected in answers)
            if expected not in answers:
                self.mismatches.append(
                    f"{self.nameserver} {record_type} {name}: document has "
                    f"{expected!r}, nameserver answers {answers or 'nothing'}"
                )

    def _validate_srv(self):
        for item in self.doc.get('srv', []):
            name = srv_fqdn(item['name'], self.domain)
            target = item['targethost']
            if not target.endswith('.'):
                target = f'{target}.'
            expected = (
                f"{item['priority']} {item['weight']} {item['port']} {target}"
            )
            answers = self._answers(name, 'SRV', None)
            self.valid.append(expected in answers)
            if expected not in answers:
                self.mismatches.append(
                    f"{self.nameserver} SRV {name}: document has "
                    f"{expected!r}, nameserver answers {answers or 'nothing'}"
                )

    def _validate_caa(self):
        for item in self.doc.get('caa', []):
            name = to_fqdn(item['name'], self.domain)
            expected = caa_content(item)
            answers = self._answers(name, 'CAA', None)
            self.valid.append(expected in answers)
            if expected not in answers:
                self.mismatches.append(
                    f"{self.nameserver} CAA {name}: document has "
                    f"{expected!r}, nameserver answers {answers or 'nothing'}"
                )

    def _signing_keys(self, resolver):
        """The DS (SHA-256) of every key-signing DNSKEY the resolver gets."""
        try:
            response = resolver.resolve(self.domain, 'DNSKEY')
        except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN,
                dns.resolver.NoNameservers):
            return set()
        name = dns.name.from_text(self.domain)
        return {
            dns.dnssec.make_ds(name, key, 'SHA256').to_text()
            for key in response if key.flags & 1
        }

    def _document_ds(self):
        return {
            ds.lower() for ds in self.doc.get('dnssec_ds', [])
            if ds.split()[2] == '2'
        }

    def _validate_dnssec(self):
        """A signed domain: this nameserver signs, with the stored key."""
        if not self.doc.get('is_dnssec'):
            return
        served = self._signing_keys(self.resolver)
        expected = self._document_ds()
        if not served:
            self.valid.append(False)
            self.mismatches.append(
                f"{self.nameserver} DNSSEC: document has is_dnssec, "
                f"nameserver answers no DNSKEY"
            )
        elif expected and not expected & served:
            self.valid.append(False)
            self.mismatches.append(
                f"{self.nameserver} DNSSEC: nameserver signs with another "
                f"key than the document's DS {sorted(expected)}"
            )

    def _validate_parent_ds(self):
        """Is the DS at the registry, and is it this key's?

        No DS is not a failure -- the zone is signed, resolvers just do not
        validate it yet. A DS of another key is one: validating resolvers
        then refuse the whole domain.
        """
        expected = self._document_ds()
        if not self.doc.get('is_dnssec') or not expected:
            return
        if self.parent_resolver is None:
            self.parent_resolver = dns.resolver.Resolver()
        try:
            response = self.parent_resolver.resolve(self.domain, 'DS')
        except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
            self.notes.append(
                "DNSSEC: no DS at the parent zone, resolvers do not "
                f"validate. To register: {sorted(expected)}"
            )
            return
        except (dns.exception.DNSException, OSError) as error:
            self.notes.append(f"DNSSEC: DS at the parent not checked ({error})")
            return
        at_parent = {ds.to_text().lower() for ds in response}
        # the parent may hold another digest of the same key than SHA-256
        ours = {ds.lower() for ds in self.doc['dnssec_ds']}
        if not ours & at_parent:
            self.valid.append(False)
            self.mismatches.append(
                f"DNSSEC: the DS at the parent zone {sorted(at_parent)} is "
                f"not this key's {sorted(expected)}"
            )

    def _unreachable(self, ns, reason):
        self.unreachable.add(ns)
        self.valid.append(False)
        self.mismatches.append(f"{ns}: no answer from the nameserver ({reason})")

    def _checked(self):
        is_valid = all(self.valid)
        self.valid = []
        return is_valid

    def do_check(self):
        for problem in document_problems(self.doc, self.lookup_map):
            self.valid.append(False)
            self.mismatches.append(f"document: {problem}")
        self._validate_parent_ds()
        for ns in self.doc['nameservers']:
            if ns in self.unreachable:
                self._unreachable(ns, 'see above')
                continue
            # A nameserver that is down or whose name does not resolve is
            # reported once. It used to end the whole run with a traceback.
            try:
                self._setup_resolver(ns)
                self._validate('A', 'ip', q_key='host')
                self._validate('AAAA', 'ipv6', q_key='host')
                self._validate('MX', 'host', answer_attr='exchange')
                self._validate('MX', 'priority', answer_attr='preference')
                self._validate(
                    'CNAME', 'host', q_key='alias', answer_attr='target'
                )
                # the content of each TXT record, asked for at its own name
                self._validate('TXT', 'content', q_key='name')
                self._validate_srv()
                self._validate_caa()
                self._validate_dnssec()
            except dns.exception.Timeout:
                self._unreachable(ns, 'timeout')
            except OSError as error:
                self._unreachable(ns, error)
        return self._checked()


def dnssec_key_id(domain):
    """The document that holds a signed domain's key, for both nameservers."""
    return f'dnsseckey-{domain}'


def caa_content(item):
    """A CAA record as PowerDNS and dnspython write it: 0 issue "ca.example"."""
    value = str(item['value']).replace('\\', '\\\\').replace('"', '\\"')
    return f"{item['flag']} {item['tag']} \"{value}\""


def caa_item(name, content):
    """The inverse: master-file CAA content as a document entry."""
    flag, tag, value = content.split(' ', 2)
    return {
        'name': name, 'flag': int(flag), 'tag': tag,
        'value': txt_value(value) if value.startswith('"') else value,
    }


def txt_value(content):
    """The text of quoted TXT content: join the strings, drop the escapes."""
    strings = re.findall(r'"((?:[^"\\]|\\.)*)"', content)
    return ''.join(re.sub(r'\\(.)', r'\1', string) for string in strings)


def txt_plain(value):
    """A document's TXT value as the text it stands for.

    Documents hold both forms: the bare text, and the same text already
    written as quoted strings (`"v=spf1 -all"`, or a DKIM key pre-split into
    `"..." "..."`), which is how it had to be entered while the worker wrote
    the value into the PowerDNS database as it was.
    """
    if QUOTED_STRINGS.fullmatch(value):
        return txt_value(value)
    return value


def to_fqdn(name, domain=None):
    """Qualify a record name inside its zone.

    A trailing dot means the name is already absolute -- the stored form drops
    it. `@` is the zone apex. Anything else gets the domain appended, if there
    is one to append.
    """
    if name.endswith('.'):
        return name[:-1]
    if name == '@':
        return domain or name
    if domain:
        return f'{name}.{domain}'
    return name


def srv_fqdn(name, domain):
    """An SRV name inside its zone, whichever way the document spells it.

    Documents hold both `_sip._tcp.example.ch` and plain `_sip._tcp`. The
    short form used to be written as it stood, which put the record outside
    the zone.
    """
    name = name.rstrip('.')
    if name == domain or name.endswith(f'.{domain}'):
        return name
    return f'{name}.{domain}'


def is_number(value, maximum):
    try:
        return 0 <= int(value) <= maximum
    except (TypeError, ValueError):
        return False


def document_problems(doc, lookup_map=None):
    """What the worker or PowerDNS would refuse in a domain document, one line
    each.

    A zone can answer every record of such a document and still be out of
    reach: the next change of the record type is rejected as a whole. Checked
    here, without asking anyone, so `dns-check` names them beforehand. The pad
    applies the same rules on save: `problems...` in desk_pad/DMDomain.j.
    """
    domain = doc['domain']
    lookup_map = lookup_map or {}
    problems = []
    # (type, absolute name, value, the numbers in front of the value)
    records = []
    for item in doc.get('a', []):
        records.append(('A', to_fqdn(item['host'], domain), item['ip'], {}))
    for item in doc.get('aaaa', []):
        records.append(
            ('AAAA', to_fqdn(item['host'], domain), item['ipv6'], {})
        )
    for item in doc.get('cname', []):
        records.append(
            ('CNAME', to_fqdn(item['alias'], domain), item['host'], {})
        )
    for item in doc.get('mx', []):
        records.append(
            ('MX', domain, item['host'], {'priority': item.get('priority')})
        )
    for item in doc.get('txt', []):
        records.append((
            'TXT', to_fqdn(item['name'], domain),
            txt_plain(str(item['content'])), {}
        ))
    for item in doc.get('srv', []):
        records.append((
            'SRV', srv_fqdn(item['name'], domain), item['targethost'],
            {key: item.get(key) for key in ('priority', 'weight', 'port')}
        ))
    for item in doc.get('caa', []):
        records.append((
            'CAA', to_fqdn(item['name'], domain),
            f"{item['tag']} \"{item['value']}\"", {'flag': item.get('flag')}
        ))

    seen = set()
    for rtype, name, value, numbers in records:
        value = str(value)
        if ' ' in name or (rtype not in ('TXT', 'CAA') and ' ' in value):
            problems.append(f"{rtype} {name}: a space in the name or value")
        if name != domain and not name.endswith(f'.{domain}'):
            problems.append(f"{rtype} {name}: name is outside the zone")
        if rtype in ('A', 'AAAA'):
            # a variable counts as the address it stands for, so it can
            # double a literal one
            address = lookup_map.get(value, value)
            version = 4 if rtype == 'A' else 6
            try:
                value = str(IP_ADDRESS[version](address))
            except ValueError:
                problems.append(
                    f"{rtype} {name}: unknown variable {value}"
                    if address.startswith('$ip_') else
                    f"{rtype} {name}: {address!r} is not an IPv{version}"
                    " address"
                )
        elif rtype in ('MX', 'SRV', 'CNAME'):
            # the worker writes the host absolute, with or without the dot
            value = value.rstrip('.')
        for key, number in numbers.items():
            if not is_number(number, 255 if key == 'flag' else 65535):
                problems.append(
                    f"{rtype} {name}: {key} {number!r} is not a valid number"
                )
        content = ' '.join([*map(str, numbers.values()), value])
        if (rtype, name, content) in seen:
            problems.append(f"{rtype} {name}: {content!r} is there twice")
        seen.add((rtype, name, content))

    types_at = {}
    for rtype, name, *_ in records:
        types_at.setdefault(name, []).append(rtype)
    for name, types in types_at.items():
        if 'CNAME' not in types:
            continue
        if name == domain:
            problems.append(f"CNAME {name}: not allowed at the zone itself")
        elif len(types) > 1:
            others = ', '.join(sorted(set(types) - {'CNAME'}) or ['CNAME'])
            problems.append(
                f"CNAME {name}: the name also has other records ({others})"
            )
    return problems


def from_fqdn(name, domain):
    """The inverse of to_fqdn: a name in `domain` as the document spells it."""
    name, matched_domain, remainder = name.partition(f'.{domain}')
    if name == domain:
        return "@"
    if not matched_domain and not name.endswith('.'):
        name = f'{name}.'
    if name == ".":
        return ""
    return name


def get_providers(doc):
    provider_key = 'nameservers'
    nameservers = [to_fqdn(provider) for provider in doc[provider_key]]
    return nameservers


class DnsBase(object, metaclass=abc.ABCMeta):
    # filled by set_lookup_map(); empty until then so a $ip_ lookup fails
    # with a KeyError naming the value instead of an AttributeError
    lookup_map = {}
    # set_diff() is only called for a 'changed' document that has an active
    # revision to compare against; update() has to cope with the other case
    diff = None
    structure = [
        {
            'name': 'a',
            'key_id': 'host',
            'key_trans': to_fqdn,
            'value_id': 'ip',
        },
        {
            'name': 'aaaa',
            'key_id': 'host',
            'key_trans': to_fqdn,
            'value_id': 'ipv6',
        },
        {
            'name': 'cname',
            'key_id': 'alias',
            'key_trans': to_fqdn,
            'value_id': 'host',
            'value_trans': to_fqdn
        },
        {
            'name': 'mx',
            'key_id': 'host',
            'value_id': 'host,priority'
        },
        {
            'name': 'txt',
            'key_id': 'name',
            'key_trans': to_fqdn,
            'value_id': 'content',
        },
        {
            'name': 'srv',
            'key_id': 'name',
            'key_trans': srv_fqdn,
            'value_id': 'priority,weight,port,targethost'
        },
        {
            'name': 'caa',
            'key_id': 'name',
            'key_trans': to_fqdn,
            'value_id': 'flag,tag,value'
        }
    ]
    map_doc_id = 'map-ips'

    @abc.abstractmethod
    def set_domain(self, domain):
        """Set the current domain."""

    @abc.abstractmethod
    def create(self):
        """Create the dns record."""

    @abc.abstractmethod
    def update(self, record):
        """Update the dns record."""

    @abc.abstractmethod
    def delete(self, record):
        """delete the dns record."""

    @abc.abstractmethod
    def add_domain(self, domain):
        """add new domain"""

    @abc.abstractmethod
    def del_domain(self, domain):
        """del domain"""

    @abc.abstractmethod
    def get_domains(self):
        """get all domain names"""

    @abc.abstractmethod
    def get_records(self, domain=None):
        """get all records"""

    def set_docs(self, doc, active_doc=None):
        """sets the doc to use"""
        self.doc = doc
        self.active_doc = active_doc

    def set_diff(self, diff):
        """sets the json diff to use"""
        self.diff = diff

    def set_lookup_map(self, doc):
        self.lookup_map = doc['map']

    def get_ttl(self, doc):
        if 'ttl' in doc:
            return doc['ttl']
        if 'soa_default_ttl' in doc:
            return doc['soa_default_ttl']
        return 86400
