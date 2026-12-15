import sys
import socket
import logging
import asyncio
import httpx
from desk.utils import ObjectDict, CouchDBClient, CouchDBClientAsync, AttributeDict
from desk.utils import decode_json, encode_json, get_doc
from desk.plugin.base import Updater, MergedDoc
from desk.plugin import dns

__version__ = '0.1'

DOC_TYPES = {
    'domain': dns
}
logging.basicConfig(
    format="%(asctime)s %(levelname)s:%(name)s: %(message)s",
    # commands print what they have to say; `dworker run -v` raises this to
    # INFO for the daemon (SettingsCommand.set_settings)
    level=logging.WARNING,
    datefmt="%H:%M:%S",
    stream=sys.stderr,
)
# json_diff (imported above, through desk.plugin.base) calls basicConfig with
# DEBUG at import, so the call above finds a handler in place and changes
# nothing. Set the level outright.
logging.getLogger().setLevel(logging.WARNING)
logger = logging.getLogger("areq")
logging.getLogger("chardet.charsetprober").disabled = True

class Worker(object):
    def __init__(self, settings, hostname=socket.getfqdn()):
        if isinstance(settings, dict):
            settings = ObjectDict(**settings)
        self.hostname = hostname
        self.settings = settings
        self.db_name = self.settings.couchdb_db
        self.db = CouchDBClient.db(settings.couchdb_uri, db_name=settings.couchdb_db)
        self.db_async = lambda: CouchDBClientAsync.db(settings.couchdb_uri, db_name=settings.couchdb_db)
        self.db_design = CouchDBClient.db_design(settings.couchdb_uri, db_name=settings.couchdb_db)
        self.provides = {}
        self._setup_worker()
        self.queue_kwargs = {
            'tasks_open': {
                'include_docs': 'true',
                'filter': f'{self.db_name}/tasks_open'
            }
        }

        self.logger = logging.getLogger(__name__)

    def _setup_worker(self):
        worker_result = self.db_design.get('_list/list_docs/worker', params=dict(
            include_docs='true', keys=f'["{self.hostname}"]'
        ))
        worker_result.raise_for_status()
        if worker_result:
            self.provides = worker_result.json()[0]['provides']

    def _process_tasks(self, tasks):
        provider_lookup = {
            service['name']: service_type
            for service_type, services in self.provides.items()
            for service in services
        }
        for seq in tasks:
            self.logger.info('ready for processing tasks')
            task_doc = AttributeDict(seq['doc'])
            if task_doc.provider in provider_lookup:
                self._run_tasks(task_id=task_doc._id, docs=task_doc.docs)

    def _error_text(self, error):
        """What the frontend shows for a failed task: the backend's own
        reason when it gave one, without the URL and status around it."""
        if isinstance(error, httpx.HTTPStatusError):
            try:
                return error.response.json()['error']
            except (ValueError, KeyError, TypeError):
                pass
        if isinstance(error, httpx.HTTPError):
            return str(error)
        return f"{type(error).__name__}: {error}"

    def _run_tasks(self, task_id, docs):
        errors = []
        for doc_id in docs:
            doc = get_doc(self.db.get(doc_id))
            name = f"{doc.domain} ({doc_id})" if 'domain' in doc else doc_id
            self.logger.info(f'do task {task_id}')
            try:
                was_successfull = self._do_task(doc)
            except Exception as error:
                # Whatever a task raises fails that task and nothing else:
                # the backend rejecting a change, or a document the code
                # cannot handle (a $ip_ variable the map does not have). Let
                # out, it would take down the _changes queue with it.
                self.logger.exception("task failed on %s: %s", doc_id, error)
                errors.append(f"{name}: {self._error_text(error)}")
            else:
                if not was_successfull:
                    errors.append(f"{name}: task failed")
        task_doc = get_doc(self.db.get(task_id))
        if errors:
            # the foreman copies the reason into the order, which is what
            # the frontend shows; the log alone reaches nobody
            task_doc.state = 'error'
            task_doc.text = "\n".join(errors)
            self.db.put(url=task_doc._id, content=encode_json(task_doc))
            self.logger.info(f'task error doc_id: {task_doc._id}')
        else:
            task_doc.state = 'done'
            self.db.put(url=task_doc._id, content=encode_json(task_doc))
            self.logger.info(f'task done doc_id: {task_doc._id}')

    def _do_task(self, doc):
        if doc.type in self.provides:
            for service_settings in self.provides[doc.type]:
                ServiceClass = None
                doc_type = doc.type
                backend = service_settings['backend']
                backend_class = backend.title()
                try:
                    ServiceClass = getattr(
                        getattr(DOC_TYPES[doc_type], backend),
                        backend_class
                    )
                except AttributeError:
                    self.logger.error(f"not found: {doc._id}")
                if ServiceClass:
                    with ServiceClass(self.settings) as service:
                        updater = Updater(self.db, doc, service)
                        return updater.do_task()
        else:
            self.logger.error("I doesn't provide the requested service")
            raise Exception("I doesn't provide the requested service")

    def _create_queue(self, item_function, run_once=False, queue_name=''):
        if run_once is True:
            def queue_once():
                items = self.db.view(queue_name, include_docs=True)
                if items:
                    item_function(items)
            return queue_once
        else:
            async def queue():
                items = self.db.view(queue_name, include_docs=True)
                if items:
                    item_function(items)

                params = dict(
                    feed='continuous', heartbeat=30000, since='now'
                )
                params.update(**self.queue_kwargs[queue_name])
                async with self.db_async() as client:
                    async with client.stream('GET', '_changes', params=params, timeout=None) as response: # _changes
                        async for line in response.aiter_lines():
                            line = line.strip()
                            if line and line.startswith('{') or line.startswith('['):
                                data = decode_json(line)
                                item_function([data])
            return queue

    def run(self):
        queue_tasks_open = self._create_queue(
            self._process_tasks, run_once=False, queue_name='tasks_open'
        )

        # get_event_loop() raises when there is no running loop since 3.14
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.create_task(queue_tasks_open())

        try:
            loop.run_forever()
        finally:
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    def run_once(self):
        queue_tasks_open = self._create_queue(
            self._process_tasks, run_once=True, queue_name='tasks_open'
        )
        queue_tasks_open()


class Foreman(Worker):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.queue_kwargs['orders_open'] = {
            'include_docs': 'true', 'filter': f'{self.db_name}/orders_open'
        }
        self.queue_kwargs['tasks_done'] = {
            'include_docs': 'true', 'filter': f'{self.db_name}/tasks_done'
        }

    def _process_orders(self, orders):
        self.logger.info("ready for processing orders")
        if not isinstance(orders, list):
            orders = [orders]
        for seq in orders:
            providers, docs = {}, []
            already_processed_orders = []
            items = self.db.view('new_by_editor', include_docs=True)
            order_doc = AttributeDict(seq['doc'])
            for item in map(AttributeDict, items):
                if item.doc._id not in already_processed_orders:
                    doc = MergedDoc(self.db, item.doc, cache_key=order_doc._id).doc
                    get_providers = getattr(
                        DOC_TYPES[doc.type], 'get_providers'
                    )
                    doc_providers = get_providers(doc)
                    for provider in doc_providers:
                        if provider in providers:
                            providers[provider].append(item.doc._id)
                        else:
                            providers[provider] = [item.doc._id]
                        providers[provider].sort()
                    docs.append(item.doc._id)

            order_doc.providers = providers
            if self._create_tasks(providers=providers, order_id=order_doc._id):
                order_doc.state = 'new_created_tasks'
            if order_doc.state == 'new':
                if providers:
                    order_doc.state = 'error'
                else:
                    order_doc.state = 'done'
                    order_doc.text = 'empty order'
            already_processed_orders.append(order_doc._id)
            self.db.put(url=order_doc._id, content=encode_json(order_doc))

    def _create_tasks(self, providers=None, order_id=None):
        created = False
        for provider in providers:
            task_id = f"task-{provider}-{self.db.get('../_uuids').json()['uuids'][0]}"
            self.logger.info(f"create task {task_id}")
            doc = AttributeDict(
                _id=task_id,
                type="task",
                state="new",
                order_id=order_id,
                docs=providers[provider],
                provider=provider
            )
            self.db.put(url=doc._id, content=encode_json(doc))
            created = True
        return created

    def _update_order(self, tasks):  # tasks_done changes filter: done and error
        for task in tasks:
            task_doc = AttributeDict(task['doc'])
            order_doc = get_doc(self.db.get(task_doc.order_id))
            if 'error' in order_doc and order_doc.error == 'not_found' and order_doc.reason == 'deleted':
                task_doc.state = 'done_checked' # order deleted, disable task
                self.db.put(url=task_doc._id, content=encode_json(task_doc))
                continue
            if 'providers_done' not in order_doc:
                order_doc.providers_done = []
            if 'providers_failed' not in order_doc:
                order_doc.providers_failed = {}
            providers = list(order_doc.providers.keys())
            providers_done = order_doc.providers_done
            providers_failed = order_doc.providers_failed
            if task_doc.state == 'error':
                providers_failed[task_doc.provider] = task_doc.get('text', '')
                task_doc.state = 'error_checked'
            else:
                providers_done.append(task_doc.provider)
                task_doc.state = 'done_checked'
            self.db.put(url=task_doc._id, content=encode_json(task_doc))
            order_doc._rev = self.db.put(url=order_doc._id, content=encode_json(order_doc)).rev
            self.logger.info(
                f'updating order for task {task_doc._id}, state: {order_doc.state}'
            )
            # the order is settled once every provider has answered, so a
            # partial failure is reported once, with both sides in the text
            if sorted(providers) != sorted(providers_done + list(providers_failed)):
                continue
            if providers_failed:
                # The documents stay as they are: still new/changed/delete,
                # active_rev at the last good revision. The next order sends
                # them again.
                order_doc.state = 'error'
                order_doc.text = "\n".join(
                    [f"{p}: failed: {providers_failed[p]}" for p in sorted(providers_failed)]
                    + [f"{p}: applied" for p in sorted(providers_done)]
                    + ["Nothing was marked active. Correct the document"
                       " and send a new order."]
                )
                self.db.put(url=order_doc._id, content=encode_json(order_doc))
                self.logger.info(f'order state: {order_doc.state}')
            else:
                order_doc.state = 'done'
                update_docs_id = []
                [update_docs_id.extend(v) for v in order_doc.providers.values()]
                update_docs_id = list(set(update_docs_id))
                for doc_id in update_docs_id:
                    doc = get_doc(self.db.get(doc_id))
                    state = doc.state
                    next_state = 'undefined'
                    if state == 'new':
                        next_state = 'active'
                    if state == 'changed':
                        next_state = 'active'
                    if state == 'delete':
                        next_state = 'deleted'

                    if doc.get('type') == 'domain':
                        try:
                            self._settle_dnssec(doc, next_state)
                        except httpx.HTTPError:
                            # the zones are done; what is missing comes with
                            # the domain's next order. Let out, it would take
                            # down the _changes queue and leave the order open
                            self.logger.exception(
                                'DNSSEC not settled on %s', doc_id
                            )

                    # update state
                    self.db_design.put(
                        url=f'_update/set-state/{doc_id}', params=dict(state=next_state)
                    )
                    if next_state == 'active':
                        # save attachment of active doc
                        active_doc = get_doc(self.db.get(doc_id))
                        active_rev = active_doc._rev
                        self.db.put(
                            url=f'{active_doc._id}/{active_rev}',
                            content=encode_json(active_doc),
                            params=dict(rev=active_rev)
                        )
                        self.db_design.put(
                            url=f'_update/set-active-rev/{doc_id}',
                            params=dict(active_rev=active_rev)
                        )
                self.db.put(url=order_doc._id, content=encode_json(order_doc))
                self.logger.info(f'order state: {order_doc.state}')

    def _settle_dnssec(self, doc, next_state):
        """After both nameservers are done: show the DS, or forget the key.

        The workers store a signed domain's key in a document of its own.
        Its DS records and public key are what the registrar asks for (.eu
        wants the key too), so they are copied onto the domain document, where
        the pad shows them. A domain that is no longer signed, or gone, loses
        them and the key document.
        Without a `is_dnssec` field nothing was asked for and nothing is done.
        """
        # the workers sign what document and template say together
        is_dnssec = MergedDoc(self.db, doc).doc.get('is_dnssec')
        if is_dnssec is None and next_state != 'deleted':
            return
        key_id = dns.dnssec_key_id(doc.domain)
        response = self.db.get(key_id)
        if response.status_code == 404:
            key_doc = None
        else:
            response.raise_for_status()
            key_doc = response.json()
        signed = bool(is_dnssec) and next_state != 'deleted'
        public = {}
        if signed and key_doc:
            public = {
                'dnssec_ds': key_doc['ds'], 'dnssec_dnskey': key_doc['dnskey']
            }

        self._show_key(doc, public)
        if key_doc and not signed:
            self.db.delete(
                key_id, params=dict(rev=key_doc['_rev'])
            ).raise_for_status()

    def _show_key(self, doc, public):
        """Write the key's public part onto the domain document.

        The pad may save the document at the same moment. CouchDB then refuses
        this write, and it is made again on top of what the pad saved.
        """
        fields = ('dnssec_ds', 'dnssec_dnskey')
        for _ in range(5):
            if {key: doc[key] for key in fields if key in doc} == public:
                return
            for field in fields:
                doc.pop(field, None)
            doc.update(public)
            response = self.db.put(url=doc._id, content=encode_json(doc))
            if response.status_code != 409:
                break
            doc = get_doc(self.db.get(doc._id))
        response.raise_for_status()

    def run(self):
        queue_tasks_open = self._create_queue(
            self._process_tasks, run_once=False, queue_name='tasks_open'
        )
        queue_orders_open = self._create_queue(
            self._process_orders, run_once=False, queue_name='orders_open'
        )
        queue_tasks_done = self._create_queue(
            self._update_order, run_once=False, queue_name='tasks_done'
        )

        # get_event_loop() raises when there is no running loop since 3.14
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.create_task(queue_tasks_open())
        loop.create_task(queue_orders_open())
        loop.create_task(queue_tasks_done())

        try:
            loop.run_forever()
        finally:
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    def run_once(self):
        queue_orders_open = self._create_queue(
            self._process_orders, run_once=True, queue_name='orders_open'
        )
        queue_orders_open()

        queue_tasks_open = self._create_queue(
            self._process_tasks, run_once=True, queue_name='tasks_open'
        )
        queue_tasks_open()

        queue_tasks_done = self._create_queue(
            self._update_order, run_once=True, queue_name='tasks_done'
        )
        queue_tasks_done()
