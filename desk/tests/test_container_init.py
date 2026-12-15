"""Tests for the s6 init scripts and the SQL the dns image ships.

The init scripts are shell, so the checks on them are static: they read the
scripts and the config templates out of desk/docker/. The SQL is run, against
an in-memory database with the old schema.
"""
import os
import re
import sqlite3
import unittest

DOCKER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'docker'
)
WORKER_INIT = os.path.join(
    DOCKER, 'worker/etc/s6-overlay/s6-rc.d/worker-init/init.sh'
)
WORKER_CONFS = (
    os.path.join(DOCKER, 'worker/etc/desk/worker.conf'),
    os.path.join(DOCKER, 'dns/etc/desk/worker.conf'),
)
PLACEHOLDER = re.compile(r'-[A-Z_]+-')
PDNS_INIT = os.path.join(
    DOCKER, 'dns/etc/s6-overlay/s6-rc.d/pdns-init/init.sh'
)
PDNS_D = os.path.join(DOCKER, 'dns/etc/powerdns/pdns.d')
PDNS_UPGRADE_SQL = os.path.join(
    DOCKER, 'dns/etc/powerdns/powerdns-upgrade-4.x-to-5.0.sql'
)


def substitution(placeholder):
    """A sed `s` command for the placeholder, with either usual delimiter."""
    return re.compile(r's([#/])' + re.escape(placeholder) + r'\1')


def read(path):
    with open(path) as f:
        return f.read()


class WorkerConfTemplatingTest(unittest.TestCase):
    """Every worker.conf placeholder is filled in before `install-worker` runs.

    The dns image's worker.conf carries `[worker] dns = powerdns:-HOSTNAME-`,
    and `install-worker` copies that value into the worker doc's `provides`.
    A placeholder still standing at that point is registered verbatim, and the
    worker then matches no task's provider: every dns task sits in state "new".
    """

    def placeholders_in_the_configs(self):
        found = set()
        for path in WORKER_CONFS:
            found.update(PLACEHOLDER.findall(read(path)))
        return found

    def test_the_configs_still_use_placeholders(self):
        # guards the two tests below against silently passing on an empty set
        self.assertIn('-HOSTNAME-', self.placeholders_in_the_configs())

    def test_worker_init_substitutes_every_placeholder(self):
        script = read(WORKER_INIT)

        missing = sorted(
            p for p in self.placeholders_in_the_configs()
            if not substitution(p).search(script)
        )

        self.assertEqual(missing, [])

    def test_the_substitutions_happen_before_install_worker(self):
        lines = read(WORKER_INIT).splitlines()
        install = next(
            i for i, line in enumerate(lines)
            if 'dworker install-worker' in line
        )

        for placeholder in sorted(self.placeholders_in_the_configs()):
            sed = next(
                i for i, line in enumerate(lines)
                if substitution(placeholder).search(line)
            )
            self.assertLess(
                sed, install,
                f'{placeholder} is substituted after install-worker runs'
            )


class PdnsConfTemplatingTest(unittest.TestCase):
    """Each pdns.d file is filled in on its own placeholders.

    The whole step used to depend on pdns.local.conf still carrying
    `HOST_IP`. An operator who mounted their own file over that one got no
    templating at all: pdns started with a literal
    `-PDNS_DATA-/pdns_-HOSTNAME-.sqlite3` and no API key.
    """

    def placeholders_in_pdns_d(self):
        found = set()
        for name in os.listdir(PDNS_D):
            found.update(PLACEHOLDER.findall(read(os.path.join(PDNS_D, name))))
        return found

    def test_the_configs_still_use_placeholders(self):
        self.assertIn('-PDNS_DATA-', self.placeholders_in_pdns_d())

    def test_pdns_init_substitutes_every_placeholder(self):
        script = read(PDNS_INIT)
        missing = sorted(
            p for p in self.placeholders_in_pdns_d()
            if not substitution(p).search(script)
        )
        self.assertEqual(missing, [])

    def test_the_templating_does_not_hang_on_one_file(self):
        script = read(PDNS_INIT)
        self.assertNotRegex(script, r'if grep[^\n]*pdns\.local\.conf')
        self.assertIn('for conf in /etc/powerdns/pdns.d/*', script)

    def test_a_placeholder_left_standing_stops_the_start(self):
        """Every placeholder the configs use is in the final check."""
        check = next(
            line for line in read(PDNS_INIT).splitlines()
            if line.startswith('if grep -l')
        )
        for placeholder in self.placeholders_in_pdns_d():
            self.assertIn(placeholder.strip('-'), check)
        self.assertIn('exit 1', read(PDNS_INIT))


class PdnsUpgradeSqlTest(unittest.TestCase):
    """The 4.x -> 5.0 script, run on a database with the old schema."""

    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE domains (id INTEGER PRIMARY KEY, name VARCHAR(255));
            CREATE TABLE cryptokeys (id INTEGER PRIMARY KEY);
            CREATE TABLE comments (
                domain_id INTEGER, name VARCHAR(255), type VARCHAR(10));
            CREATE TABLE domainmetadata (
                id INTEGER PRIMARY KEY, domain_id INTEGER,
                kind VARCHAR(32), content TEXT);
            CREATE TABLE records (
                id INTEGER PRIMARY KEY, domain_id INTEGER, name VARCHAR(255),
                type VARCHAR(10), content VARCHAR(65535),
                ordername VARCHAR(255));
            INSERT INTO domains VALUES (1, 'test.ch');
        """)

    def upgraded(self, records):
        self.db.executemany(
            "INSERT INTO records (domain_id, name, type, content)"
            " VALUES (1, 'test.ch', ?, ?)", records,
        )
        self.db.executescript(read(PDNS_UPGRADE_SQL))
        return [row[0] for row in self.db.execute(
            'SELECT content FROM records ORDER BY id'
        )]

    def test_an_unquoted_txt_record_is_quoted(self):
        """This was a second script, and nothing looked wrong when it was
        left out -- until the API answered 500 for the zone."""
        self.assertEqual(
            self.upgraded([('TXT', 'v=spf1 -all')]), ['"v=spf1 -all"']
        )

    def test_a_long_txt_record_is_split_into_255_character_strings(self):
        content, = self.upgraded([('TXT', 'a' * 255 + 'b' * 45)])
        self.assertEqual(content, f'"{"a" * 255}" "{"b" * 45}"')

    def test_quoted_txt_and_other_types_are_left_alone(self):
        records = [('TXT', '"v=spf1 -all"'), ('A', '1.2.3.4')]
        self.assertEqual(
            self.upgraded(records), ['"v=spf1 -all"', '1.2.3.4']
        )

    def test_every_zone_gets_soa_edit_api(self):
        self.upgraded([])
        self.assertEqual(
            self.db.execute(
                'SELECT domain_id, kind, content FROM domainmetadata'
            ).fetchall(),
            [(1, 'SOA-EDIT-API', 'DEFAULT')],
        )


if __name__ == '__main__':
    unittest.main()
