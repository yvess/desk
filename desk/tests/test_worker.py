"""Regression tests for the daemon side: Worker queues and the Updater.

Both talk to CouchDB through a real `CouchDBClient`; only the HTTP transport
is stubbed. The DNS backend handed to the Updater is a plain recorder, the
same shape `desk/plugin/dns` backends have.
"""
import logging
import unittest

import httpx

from desk import Foreman, Worker
from desk.plugin.base import MergedDoc, Updater
from desk.plugin.dns.powerdns import Powerdns
from desk.utils import AttributeDict, CouchDBClient, ObjectDict, decode_json


def client(handler):
    return CouchDBClient.db(
        'http://cdb:5984', db_name='desk_drawer',
        transport=httpx.MockTransport(handler),
    )


class WorkerQueueTestCase(unittest.TestCase):
    """The startup read of a task queue view."""

    def queue_once(self, status, body):
        def handler(request):
            self.requests.append(request)
            return httpx.Response(status, json=body)

        self.requests = []
        self.processed = []
        worker = object.__new__(Worker)
        worker.db = client(handler)
        self.addCleanup(worker.db.close)
        return worker._create_queue(
            self.processed.append, run_once=True, queue_name='tasks_open'
        )

    def test_open_tasks_are_handed_to_the_item_function(self):
        rows = [{'id': 'task-1', 'doc': {'_id': 'task-1', 'provider': 'dns'}}]
        self.queue_once(200, {'rows': rows})()
        self.assertEqual(self.processed, [rows])
        self.assertEqual(
            self.requests[0].url.path,
            '/desk_drawer/_design/desk_drawer/_view/tasks_open',
        )
        self.assertEqual(self.requests[0].url.params['include_docs'], 'true')

    def test_a_missing_view_is_an_error_not_an_empty_queue(self):
        """get_rows() turned the error body into None, so an outdated design
        doc left the worker idling as if there were no open tasks."""
        queue = self.queue_once(
            404, {'error': 'not_found', 'reason': 'missing_named_view'}
        )
        with self.assertRaises(httpx.HTTPStatusError):
            queue()
        self.assertEqual(self.processed, [])


class RecorderService:
    """What the Updater needs from a DNS backend, recording what it gets."""

    map_doc_id = 'map-ips'

    def __init__(self):
        self.lookup_map = None
        self.docs = None

    def set_docs(self, doc, active_doc=None):
        self.docs = (doc, active_doc)

    def set_lookup_map(self, doc):
        self.lookup_map = doc['map']

    def create(self):
        return True

    update = delete = create


class UpdaterLookupMapTestCase(unittest.TestCase):
    """The map doc is optional, but a failing CouchDB is not."""

    def updater(self, map_response):
        def handler(request):
            return map_response

        self.service = RecorderService()
        doc = AttributeDict({
            '_id': 'domain-test-ch', 'type': 'domain', 'state': 'new',
            'domain': 'test.ch',
        })
        with client(handler) as db:
            return Updater(db, doc, self.service)

    def test_the_map_doc_is_handed_to_the_service(self):
        self.updater(httpx.Response(
            200, json={'_id': 'map-ips', 'map': {'$ip_web': '1.2.3.4'}}
        ))
        self.assertEqual(self.service.lookup_map, {'$ip_web': '1.2.3.4'})

    def test_a_missing_map_doc_is_tolerated(self):
        self.updater(httpx.Response(
            404, json={'error': 'not_found', 'reason': 'missing'}
        ))
        self.assertIsNone(self.service.lookup_map)
        self.assertIsNotNone(self.service.docs)

    def test_any_other_error_stops_the_task(self):
        """A 500 or 401 used to be skipped silently; the task then died later
        with AttributeError on the unset lookup_map."""
        with self.assertRaises(httpx.HTTPStatusError):
            self.updater(httpx.Response(500, json={'error': 'internal'}))


class ProcessTasksTestCase(unittest.TestCase):
    """A task is dispatched once, whatever the worker provides: the
    provider lookup is built before the loop over service types, not inside
    it.
    """

    def dispatches(self, provides):
        worker = object.__new__(Worker)
        worker.logger = logging.getLogger('desk.test')
        worker.provides = provides
        run = []
        worker._run_tasks = lambda task_id, docs: run.append(task_id)
        worker._process_tasks([
            {'doc': {'_id': 'task-1', 'provider': 'ns1', 'docs': ['d1']}}
        ])
        return run

    def test_one_service_type(self):
        self.assertEqual(
            self.dispatches({'domain': [{'name': 'ns1'}]}), ['task-1']
        )

    def test_more_service_types_still_dispatch_once(self):
        self.assertEqual(self.dispatches({
            'domain': [{'name': 'ns1'}],
            'mail': [{'name': 'mx1'}],
            'web': [{'name': 'w1'}],
        }), ['task-1'])

    def test_a_provider_this_worker_does_not_have_is_skipped(self):
        self.assertEqual(self.dispatches({'mail': [{'name': 'mx1'}]}), [])


class FakeCouch:
    """Documents by id behind the HTTP boundary; GET and PUT only."""

    def __init__(self, docs):
        self.docs = {doc['_id']: doc for doc in docs}
        self.design_puts = []
        # ids of documents CouchDB answers 500 for
        self.failing = ()

    def handler(self, request):
        doc_id = request.url.path.removeprefix('/desk_drawer/')
        if doc_id in self.failing:
            return httpx.Response(500, json={'error': 'internal'})
        if request.method == 'PUT':
            if doc_id.startswith('_design/'):
                self.design_puts.append(doc_id)
            else:
                self.docs[doc_id] = decode_json(request.content)
            return httpx.Response(201, json={'ok': True})
        if doc_id in self.docs:
            return httpx.Response(200, json=self.docs[doc_id])
        return httpx.Response(
            404, json={'error': 'not_found', 'reason': 'missing'}
        )


class FailedTaskTestCase(unittest.TestCase):
    """A change the backend rejects has to reach the order, because the
    order is what the frontend shows. It used to end in the worker's log:
    the task went to `error` without the reason, the foreman only looked at
    `done` tasks, and the order stayed at `new_created_tasks` for good.
    """

    reason = 'RRset test.ch. IN TXT: Conflicts with pre-existing RRset'

    def daemon(self, cls, docs):
        self.couch = FakeCouch(docs)
        daemon = object.__new__(cls)
        daemon.logger = logging.getLogger('desk.test')
        daemon.db = client(self.couch.handler)
        daemon.db_design = CouchDBClient.db_design(
            'http://cdb:5984', db_name='desk_drawer',
            transport=httpx.MockTransport(self.couch.handler),
        )
        self.addCleanup(daemon.db.close)
        self.addCleanup(daemon.db_design.close)
        return daemon

    def order(self, **extra):
        return {
            '_id': 'order-1', 'type': 'order', 'state': 'new_created_tasks',
            'providers': {'ns1': ['domain-test-ch'], 'ns2': ['domain-test-ch']},
            **extra,
        }

    def task(self, provider, state, **extra):
        return {
            '_id': f'task-{provider}', 'type': 'task', 'state': state,
            'order_id': 'order-1', 'provider': provider,
            'docs': ['domain-test-ch'], **extra,
        }

    def domain(self):
        return {
            '_id': 'domain-test-ch', '_rev': '2-b', 'type': 'domain',
            'state': 'changed', 'domain': 'test.ch',
        }

    def test_the_worker_stores_the_reason_on_the_task(self):
        """The backend's own words, without the URL and status around them."""
        worker = self.daemon(Worker, [self.task('ns1', 'new'), self.domain()])

        def rejected(doc):
            request = httpx.Request('PATCH', 'http://ns1:8081/zones/test.ch.')
            raise httpx.HTTPStatusError(
                '422 for PATCH ...', request=request,
                response=httpx.Response(
                    422, request=request, json={'error': self.reason}
                ),
            )

        worker._do_task = rejected
        worker._run_tasks(task_id='task-ns1', docs=['domain-test-ch'])
        task = self.couch.docs['task-ns1']
        self.assertEqual(task['state'], 'error')
        self.assertEqual(
            task['text'], f'test.ch (domain-test-ch): {self.reason}'
        )

    def test_an_error_without_a_reason_keeps_its_message(self):
        worker = self.daemon(Worker, [self.task('ns1', 'new'), self.domain()])

        def unreachable(doc):
            raise httpx.ConnectError('connection refused')

        worker._do_task = unreachable
        worker._run_tasks(task_id='task-ns1', docs=['domain-test-ch'])
        self.assertEqual(
            self.couch.docs['task-ns1']['text'],
            'test.ch (domain-test-ch): connection refused',
        )

    def test_any_exception_fails_the_task_not_the_worker(self):
        """A $ip_ variable the map no longer has raised KeyError, which was
        not caught: it escaped through the _changes queue and the worker
        stopped processing anything."""
        worker = self.daemon(Worker, [self.task('ns1', 'new'), self.domain()])

        def unknown_variable(doc):
            raise ValueError('unknown variable $ip_gone')

        worker._do_task = unknown_variable
        worker._run_tasks(task_id='task-ns1', docs=['domain-test-ch'])
        task = self.couch.docs['task-ns1']
        self.assertEqual(task['state'], 'error')
        self.assertEqual(
            task['text'],
            'test.ch (domain-test-ch): '
            'ValueError: unknown variable $ip_gone',
        )

    def test_a_successful_task_is_done_and_has_no_text(self):
        worker = self.daemon(Worker, [self.task('ns1', 'new'), self.domain()])
        worker._do_task = lambda doc: True
        worker._run_tasks(task_id='task-ns1', docs=['domain-test-ch'])
        task = self.couch.docs['task-ns1']
        self.assertEqual(task['state'], 'done')
        self.assertNotIn('text', task)

    def test_the_foreman_waits_for_every_provider(self):
        failed = self.task('ns1', 'error', text=self.reason)
        foreman = self.daemon(Foreman, [self.order(), failed, self.domain()])
        foreman._update_order([{'doc': failed}])
        self.assertEqual(self.couch.docs['task-ns1']['state'], 'error_checked')
        self.assertEqual(
            self.couch.docs['order-1']['state'], 'new_created_tasks'
        )

    def test_a_failed_task_turns_the_order_into_an_error(self):
        """One nameserver refused, the other applied: the text names both."""
        failed = self.task('ns1', 'error', text=self.reason)
        done = self.task('ns2', 'done')
        foreman = self.daemon(
            Foreman, [self.order(), failed, done, self.domain()]
        )
        foreman._update_order([{'doc': failed}])
        foreman._update_order([{'doc': done}])
        order = self.couch.docs['order-1']
        self.assertEqual(order['state'], 'error')
        self.assertEqual(order['text'].splitlines()[:2], [
            f'ns1: failed: {self.reason}',
            'ns2: applied',
        ])
        # the document is not marked active, the next order sends it again
        self.assertEqual(self.couch.design_puts, [])
        self.assertEqual(self.couch.docs['domain-test-ch']['state'], 'changed')

    def test_an_order_with_only_done_tasks_still_completes(self):
        done1, done2 = self.task('ns1', 'done'), self.task('ns2', 'done')
        foreman = self.daemon(
            Foreman, [self.order(), done1, done2, self.domain()]
        )
        foreman._update_order([{'doc': done1}])
        foreman._update_order([{'doc': done2}])
        order = self.couch.docs['order-1']
        self.assertEqual(order['state'], 'done')
        self.assertNotIn('text', order)
        self.assertIn(
            '_design/desk_drawer/_update/set-state/domain-test-ch',
            self.couch.design_puts,
        )

    def test_an_order_completes_when_the_dnssec_part_fails(self):
        done1, done2 = self.task('ns1', 'done'), self.task('ns2', 'done')
        domain = {**self.domain(), 'is_dnssec': True}
        foreman = self.daemon(Foreman, [self.order(), done1, done2, domain])
        self.couch.failing = ('dnsseckey-test.ch',)
        foreman._update_order([{'doc': done1}])
        foreman._update_order([{'doc': done2}])

        self.assertEqual(self.couch.docs['order-1']['state'], 'done')


class DnssecSettleTestCase(unittest.TestCase):
    """When an order is done the foreman shows the DS on the domain document,
    or removes the key document of a domain that is no longer signed."""

    KEY = {'_id': 'dnsseckey-test.ch', '_rev': '1-k', 'type': 'dnssec_key',
           'dnskey': '257 3 13 public', 'ds': ['1 13 2 abc'],
           'privatekey': 'private'}

    def settle(self, domain, next_state='active', key=True, docs=None,
               conflicts=0):
        MergedDoc.cache = {}
        self.requests = []
        docs = {**({'dnsseckey-test.ch': self.KEY} if key else {}),
                **(docs or {})}
        refused = iter([409] * conflicts)

        def handler(request):
            doc_id = request.url.path.removeprefix('/desk_drawer/')
            self.requests.append((request.method, doc_id, request))
            if request.method == 'GET' and doc_id not in docs:
                return httpx.Response(404, json={'error': 'not_found'})
            if request.method == 'GET':
                return httpx.Response(200, json=docs[doc_id])
            if request.method == 'PUT' and next(refused, None):
                return httpx.Response(409, json={'error': 'conflict'})
            return httpx.Response(200, json={'ok': True})

        foreman = object.__new__(Foreman)
        foreman.db = client(handler)
        self.addCleanup(foreman.db.close)
        doc = AttributeDict({
            '_id': 'domain-test-ch', 'type': 'domain', 'domain': 'test.ch',
            **domain,
        })
        foreman._settle_dnssec(doc, next_state)

    def written(self, method):
        return [
            (doc_id, decode_json(request.content) if request.content else None)
            for verb, doc_id, request in self.requests if verb == method
        ]

    def test_the_ds_of_a_signed_domain_is_put_on_its_document(self):
        self.settle({'is_dnssec': True})

        (doc_id, doc), = self.written('PUT')
        self.assertEqual(doc_id, 'domain-test-ch')
        self.assertEqual(doc['dnssec_ds'], ['1 13 2 abc'])
        self.assertEqual(doc['dnssec_dnskey'], '257 3 13 public')
        self.assertNotIn('privatekey', doc)
        self.assertEqual(self.written('DELETE'), [])

    def test_a_document_that_already_shows_it_is_not_written(self):
        self.settle({'is_dnssec': True, 'dnssec_ds': ['1 13 2 abc'],
                     'dnssec_dnskey': '257 3 13 public'})

        self.assertEqual(self.written('PUT'), [])

    def test_a_document_signed_before_the_public_key_was_shown_gets_it(self):
        self.settle({'is_dnssec': True, 'dnssec_ds': ['1 13 2 abc']})

        (_, doc), = self.written('PUT')
        self.assertEqual(doc['dnssec_dnskey'], '257 3 13 public')

    def test_switched_off_deletes_the_key_document_and_the_ds(self):
        self.settle({'is_dnssec': False, 'dnssec_ds': ['1 13 2 abc'],
                     'dnssec_dnskey': '257 3 13 public'})

        self.assertEqual(
            [doc_id for doc_id, _ in self.written('DELETE')],
            ['dnsseckey-test.ch'],
        )
        (_, doc), = self.written('PUT')
        self.assertNotIn('dnssec_ds', doc)
        self.assertNotIn('dnssec_dnskey', doc)

    def test_a_deleted_domain_loses_its_key_document(self):
        self.settle({'is_dnssec': True}, next_state='deleted')

        self.assertEqual(len(self.written('DELETE')), 1)

    def test_a_save_in_the_pad_at_the_same_moment_is_kept(self):
        """The 409 used to end the foreman's queue, the order stayed open."""
        saved = {'_id': 'domain-test-ch', '_rev': '9-pad', 'type': 'domain',
                 'domain': 'test.ch', 'is_dnssec': True, 'ttl': '600'}
        self.settle(
            {'is_dnssec': True}, docs={'domain-test-ch': saved}, conflicts=1
        )

        _, (_, doc) = self.written('PUT')
        self.assertEqual(doc['_rev'], '9-pad')
        self.assertEqual(doc['ttl'], '600')
        self.assertEqual(doc['dnssec_ds'], ['1 13 2 abc'])

    def test_switched_off_wins_over_the_template(self):
        template = {'_id': 'template-1', 'is_dnssec': True}
        self.settle({'is_dnssec': False, 'template_id': 'template-1'},
                    docs={'template-1': template})

        self.assertEqual(len(self.written('DELETE')), 1)

    def test_a_domain_signed_by_its_template_shows_the_ds(self):
        template = {'_id': 'template-1', 'is_dnssec': True}
        self.settle({'template_id': 'template-1'},
                    docs={'template-1': template})

        (_, doc), = self.written('PUT')
        self.assertEqual(doc['dnssec_ds'], ['1 13 2 abc'])

    def test_a_document_without_the_field_is_left_alone(self):
        """Dropped by a writer that does not know it: nothing was asked."""
        self.settle({'dnssec_ds': ['1 13 2 abc']})

        self.assertEqual(self.requests, [])


class UpdaterDnssecTestCase(unittest.TestCase):
    """The updater hands the backend the database for the key."""

    def run_task(self, state):
        service = RecorderService()
        service.synced = []
        service.sync_dnssec = service.synced.append
        service.set_diff = lambda diff: None
        service.structure = []
        doc = AttributeDict({
            '_id': 'domain-test-ch', 'type': 'domain', 'state': state,
            'domain': 'test.ch',
        })
        with client(lambda request: httpx.Response(
            200, json={'_id': 'map-ips', 'map': {}}
        )) as db:
            updater = Updater(db, doc, service)
            updater.do_task()
            return service.synced, db

    def test_a_changed_domain_has_its_key_synchronised(self):
        synced, db = self.run_task('changed')
        self.assertEqual(synced, [db])

    def test_a_deleted_domain_has_not(self):
        """The zone is gone, and its keys with it."""
        synced, _ = self.run_task('delete')
        self.assertEqual(synced, [])


class DnsBaseLookupMapTestCase(unittest.TestCase):
    def test_a_backend_starts_with_an_empty_lookup_map(self):
        # a $ip_ value then fails with KeyError naming it, not AttributeError
        settings = ObjectDict(
            powerdns_api_url='http://ns1:8081', powerdns_api_key='devkey'
        )
        with Powerdns(settings) as pdns:
            self.assertEqual(pdns.lookup_map, {})
            with self.assertRaises(KeyError):
                pdns.lookup_map['$ip_web']


if __name__ == '__main__':
    unittest.main()
