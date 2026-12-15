# Upgrading a Python 2 installation to the Python 3 version

This is the operator's path from an installation running the `master` branch
(Python 2, CouchDB 1.6.1, PowerDNS 4.x-era) to the `main` branch (Python 3.14,
CouchDB 3.5.2, PowerDNS 5.1).

It is a **migration, not an in-place upgrade**: the CouchDB data files cannot be
upgraded across 1.x → 3.x, so the new database is filled by replication from the
old one, on the same node, before the old one is switched off.

The steps are in the order they are run, and every command block can be pasted
as it is once the variables of step 0 are set. They were run this way against a
production installation; the notes marked **Pitfall** are the things that went
wrong there or would have.

- [The installation this is written for](#the-installation-this-is-written-for)
- [Steps](#steps) — 0 to 12
- [Reference: what changed](#reference-what-changed)
- [Reference: porting the compose files](#reference-porting-the-compose-files)
- [Command-line changes](#command-line-changes)
- [Known gaps](#known-gaps)

---

## The installation this is written for

A docker swarm with two stacks, deployed with `docker stack deploy` from a base
file and a deploy file:

| | primary node | secondary node |
|---|---|---|
| stack | `desk` | `desk-dnsb` |
| services | `cdb`, `foreman`, `dnsa`, `nginx` | `dnsb` |
| reaches CouchDB | by service name | over the primary stack's `cdb` overlay network |

Each node has a deployment directory with this layout:

```
docker-compose.yml           # images, mounts
docker-compose.deploy.yml    # passwords, ports, placement
src/                         # checkout of this repository, mounted at /opt/app
var/                         # data: var/couchdb, var/powerdns, var/worker
conf/worker_foreman.conf     # primary node only
etc_prod/                    # this host's config overrides
```

A single-host `docker compose` installation follows the same steps: read
`docker compose exec <service>` for `docker exec $(docker ps -q -f name=...)`
and `docker compose up -d` for `docker stack deploy`.

**Which shell.** Every `docker ...` command needs access to the docker daemon;
everything else writes files in the deployment directory. If those are two
different users on your nodes (they are under user-namespace remapping, where
the owner of the bind-mounted files is the remapped root), keep one shell for
each. The blocks say **docker** or **files**. Bind mounts in `docker run` are
written with absolute paths on purpose: a relative path makes docker create an
empty directory wherever the shell happens to be.

---

## Steps

### 0. Before you start

- A maintenance window. DNS keeps answering throughout, except for a minute per
  nameserver while its PowerDNS is replaced, and the two are done one after the
  other. The workers and the web frontend are down from step 2 until the end.
- Snapshot or back up the deployment directory on both nodes. With ZFS:

```bash
zfs snapshot tank/docker/desk@pre-python3         # primary node
zfs snapshot tank/docker/desk-dnsb@pre-python3    # secondary node
```

- The new code is pushed, and both nodes can fetch `main`.

Set these once per shell on the **primary node**, in the docker shell and in the
files shell. Everything below pastes unchanged after that.

```bash
export DESK=/srv/desk               # deployment directory
export STACK=desk                   # stack name
export NS1=ns1.example.ch           # hostname of the dnsa service
export CDBUSER=admin                # CouchDB admin, same on old and new
read -rs -p "CouchDB admin password: " CDBPASS; echo
export A="$CDBUSER:$CDBPASS"
export OLD=http://127.0.0.1:5984    # the old CouchDB, published on the node
export NEW=http://127.0.0.1:5985    # temporary port for the new one
export W='%{http_code}\n'
```

And on the **secondary node**:

```bash
export DESK=/srv/desk-dnsb
export STACK=desk-dnsb
export NS2=ns2.example.ch           # hostname of the dnsb service
```

`$OLD` assumes the old `cdb` service publishes 5984 on the node. If it does not,
publish it for the duration of the migration.

### 1. Secondary node — stop the worker

Only the worker stops. PowerDNS keeps running and the nameserver keeps
answering from its database. The worker has to go first: it writes to CouchDB,
and once the primary node is cut over the name `cdb` leads it to a CouchDB 3.x
it cannot talk to.

**docker**

```bash
docker exec $(docker ps -q -f name=${STACK}_dnsb) \
  s6-svc -d /var/run/s6/services/worker
docker exec $(docker ps -q -f name=${STACK}_dnsb) ps \
  | grep -E "dworker|pdns_server"
```

The check shows a `pdns_server` line and no `dworker` line. The worker stays
down until step 9.

### 2. Primary node — stop all writes

**docker**

```bash
docker service scale ${STACK}_nginx=0
docker exec $(docker ps -q -f name=${STACK}_foreman) \
  s6-svc -d /var/run/s6/services/worker
docker exec $(docker ps -q -f name=${STACK}_dnsa) \
  s6-svc -d /var/run/s6/services/worker
```

Check:

```bash
docker service ls | grep ${STACK}_
docker exec $(docker ps -q -f name=${STACK}_foreman) ps | grep dworker
docker exec $(docker ps -q -f name=${STACK}_dnsa) ps \
  | grep -E "dworker|pdns_server"
dig +short @127.0.0.1 example.ch SOA
```

`nginx` is at `0/0`, there is no `dworker` in either container, `pdns_server`
runs, and the nameserver answers. Note the serial; it must be the same at the
end. Nothing writes to CouchDB from here on, so one replication is enough.

### 3. Primary node — switch the checkout to `main`

The old containers mount `src`, but with the workers stopped nothing reads it.
The built frontend under `desk_pad/Build` is ignored by git and stays.

**files**

```bash
cd $DESK/src
git fetch
git checkout main
git log -1 --oneline
cd ..
```

### 4. Primary node — install the new design document on the old CouchDB

CouchDB 3.x validates map functions when a design document is written. The
`master` design document uses `for each (x in list)`, which 1.6 accepted and
3.5 rejects, so replication would abort on it:

```
{"error":"doc_write_failed","reason":"compilation_error ... Unexpected identifier"}
```

The `main` design document is valid in both, and has the same views plus four
new ones. Install it on the **old** server first, from the new worker image:

**docker**

```bash
docker run --rm --entrypoint "" \
  --add-host cdb:host-gateway \
  -v $DESK/src:/opt/app \
  -v $DESK/conf/worker_foreman.conf:/etc/desk/old.conf:ro \
  -e PYTHONPATH=/opt/app -w /opt/app/desk \
  yvess/desk-worker:0.5.0 \
  ./dworker install-db -c /etc/desk/old.conf
echo "exit code: $?"
```

- `--entrypoint ""` skips the image's init, which would otherwise register a
  new worker document in the production database.
- `--add-host cdb:host-gateway` makes the `cdb` in the existing
  `worker_foreman.conf` resolve to the node, where the old CouchDB is published.
  A stack's overlay networks are not attachable, so a one-off container cannot
  simply join them.

It logs its HTTP requests and ends with `PUT ... 201 Created` and exit code 0.

Check, and note the document count — the replication has to match it:

```bash
V=$OLD/desk_drawer/_design/desk_drawer/_view
curl -s -u "$A" $OLD/desk_drawer; echo
curl -s -m 900 -u "$A" -o /dev/null -w "$W" "$V/tasks_done?limit=1"
curl -s -u "$A" -o /dev/null -w "$W" "$V/inspector_items?limit=1"
```

The first line carries `doc_count` and `doc_del_count`. Both views return `200`;
the first request rebuilds the whole view index on the old server and can take
minutes. `tasks_done` only exists in the new design document, so its `200`
proves the document is in place.

### 5. Primary node — start CouchDB 3.5.2 beside the old one and replicate

The new server runs as a temporary container with its own data directory,
reachable only on `127.0.0.1:5985`. The stack's new `cdb` service mounts the
same directory in step 8.

> **Pitfall.** The old server keeps its files in `var/couchdb`. The new one
> needs a directory of its own — `var/couchdb3` here — or it starts on top of
> the 1.6 files.

**files** — the data directory and this host's copy of the CouchDB config:

```bash
cd $DESK
mkdir var/couchdb3
mkdir -p etc_prod/couchdb/local.d
cp src/desk/docker/cdb/local.d/desk.ini etc_prod/couchdb/local.d/
```

**docker**

```bash
docker run -d --name cdb3 \
  --add-host old:host-gateway \
  -p 127.0.0.1:5985:5984 \
  -e COUCHDB_USER=$CDBUSER \
  -e COUCHDB_PASSWORD="$CDBPASS" \
  -v $DESK/var/couchdb3:/opt/couchdb/data \
  -v $DESK/etc_prod/couchdb/local.d/desk.ini:/opt/couchdb/etc/local.d/desk.ini \
  couchdb:3.5.2
```

Check, after about ten seconds:

```bash
docker ps -f name=cdb3
curl -s -u "$A" $NEW/; echo
curl -s -u "$A" $NEW/_all_dbs; echo
curl -s -o /dev/null -w "$W" $NEW/_up
```

Version `3.5.2`, the databases `["_replicator","_users"]`, and `401` for the
unauthenticated request (`require_valid_user` from `desk.ini`). If the container
is gone, `docker logs cdb3` says why.

Turn off session authentication in the new server's replicator — 3.x tries
cookie auth first, and 1.6's `_session` closes the connection on it even when
credentials are supplied:

```bash
curl -s -u "$A" -X PUT -d '"couch_replicator_auth_noop"' \
  $NEW/_node/_local/_config/replicator/auth_plugins; echo
```

It answers with the previous value, `""`. The setting lives in the temporary
container and disappears with it.

Replicate. The request goes into a private file so that the password never
appears on a command line; both URLs are from the new container's point of
view:

```bash
umask 077
P='{"url":"%s","auth":{"basic":{"username":"%s","password":"%s"}}}'
printf "{\"create_target\":true,\"source\":$P,\"target\":$P}\n" \
  http://old:5984/desk_drawer "$CDBUSER" "$CDBPASS" \
  http://127.0.0.1:5984/desk_drawer "$CDBUSER" "$CDBPASS" \
  > /tmp/rep.json
python3 -m json.tool /tmp/rep.json > /dev/null && echo valid
curl -s -m 900 -u "$A" -H 'Content-Type: application/json' \
  -d @/tmp/rep.json $NEW/_replicate; echo
rm /tmp/rep.json
curl -s -u "$A" $NEW/desk_drawer; echo
```

The answer is `{"ok":true,...}` with `"doc_write_failures":0`, and the last line
has the `doc_count` and `doc_del_count` of step 4. `docs_written` can be a little
higher than their sum: documents with a conflicting revision count once per
revision.

Check the views on the new server, and look at what else the old one holds:

```bash
NV=$NEW/desk_drawer/_design/desk_drawer/_view
curl -s -m 900 -u "$A" -o /dev/null -w "$W" "$NV/tasks_done?limit=1"
curl -s -u "$A" -o /dev/null -w "$W" "$NV/inspector_items?limit=1"
curl -s -u "$A" $OLD/_all_dbs; echo
curl -s -u "$A" $OLD/_users/_all_docs; echo
```

`200` twice — all views of a design document share one index, so two requests
cover every map function. The last line lists the browser logins. Copy each
`org.couchdb.user:...` document; do **not** copy `_users/_design/_auth`, 3.x
ships its own. With one user named `inspector`:

```bash
umask 077
I=org.couchdb.user:inspector
printf "{\"doc_ids\":[\"$I\"],\"source\":$P,\"target\":$P}\n" \
  http://old:5984/_users "$CDBUSER" "$CDBPASS" \
  http://127.0.0.1:5984/_users "$CDBUSER" "$CDBPASS" \
  > /tmp/rep.json
curl -s -m 60 -u "$A" -H 'Content-Type: application/json' \
  -d @/tmp/rep.json $NEW/_replicate; echo
rm /tmp/rep.json
curl -s -u "$A" $NEW/_users/_all_docs; echo
```

`"docs_written":1`, and the user is listed with the same revision as on the old
server.

Last, the database's permissions. CouchDB 3.x creates a database for admins
only, where 1.6 let every valid user in, so a non-admin login gets 403 on
everything until it is named as a member:

```bash
curl -s -u "$A" $NEW/desk_drawer/_security; echo
D='"admins":{"names":[],"roles":["_admin"]}'
M='"members":{"names":["inspector"],"roles":["_admin"]}'
curl -s -u "$A" -X PUT -d "{$D,$M}" $NEW/desk_drawer/_security; echo
```

The first line shows the default, `{"members":{"roles":["_admin"]},...}`; the
`PUT` answers `{"ok":true}`. If the old database had a `_security` object of
its own (`curl $OLD/desk_drawer/_security`), carry that over instead.

### 6. Primary node — bring the documents to the current version

`dworker migrate` stamps `version = 1` on every document and rewrites the two
types that changed shape: `@ip_` map variables become `$ip_`, and TXT entries
move from `txt` to `content`. It leaves document *state* alone, so it does not
queue every zone for rebuilding. The old server is not touched.

The one-off container shares the network of `cdb3` and needs a config pointing
at `127.0.0.1`:

**files**

```bash
cd $DESK
sed 's/@cdb:5984/@127.0.0.1:5984/' conf/worker_foreman.conf \
  > conf/worker_migrate.conf
grep -c '@127.0.0.1:5984' conf/worker_migrate.conf
```

It prints `1`.

**docker**

```bash
docker run --rm --entrypoint "" \
  --network container:cdb3 \
  -v $DESK/src:/opt/app \
  -v $DESK/conf/worker_migrate.conf:/etc/desk/m.conf:ro \
  -e PYTHONPATH=/opt/app -w /opt/app/desk \
  yvess/desk-worker:0.5.0 \
  ./dworker migrate -c /etc/desk/m.conf > /tmp/migrate.log 2>&1
echo "exit code: $?"
grep -c '^updating to: 1' /tmp/migrate.log
grep -ci traceback /tmp/migrate.log
curl -s -u "$A" "$NV/version?key=0"; echo
```

Exit code `0`, no traceback, and `"rows":[]` for `key=0`: no document is left at
version 0. The count of updated documents can be lower than the document count;
documents that already carried a version are skipped.

### 7. Primary node — the new compose files and configs

Nothing running changes in this step. Port your two compose files as described
in [Reference: porting the compose files](#reference-porting-the-compose-files),
which has a complete pair to start from, and put them in place of the old ones.

**files** — the PowerDNS override, under a new name:

```bash
cd $DESK
cp etc_prod/dnsa/etc/powerdns/pdns.d/pdns.local.conf \
  etc_prod/dnsa/etc/powerdns/pdns.d/pdns.prod.conf
cat etc_prod/dnsa/etc/powerdns/pdns.d/pdns.prod.conf
```

> **Pitfall.** Do not mount your own file over the image's
> `pdns.d/pdns.local.conf`. `pdns-init` fills in the database path and the API
> key only while that file still carries its placeholders; with yours mounted
> over it, it skips all of `pdns.d`, and PowerDNS starts with a literal
> `-PDNS_DATA-/pdns_-HOSTNAME-.sqlite3` and no API key. A file with another name
> that sorts later, like `pdns.prod.conf`, overrides single settings and leaves
> the templating alone.

Two mounts from the old stack go away entirely: a `cont-init.d/10-pdns-check`
script (the old image's s6 v2 init; `pdns-init` does that job now) and any file
that sets `local-ipv6` (the setting was removed, and PowerDNS 5.0 refuses to
start on an unknown setting).

A new secret, the PowerDNS API key, goes into the deploy file next to the
CouchDB password. Each nameserver can have its own:

```bash
openssl rand -hex 16
```

Check the merged result before deploying anything:

**docker**

```bash
cd $DESK
docker stack config -c docker-compose.yml -c docker-compose.deploy.yml \
  | grep -c 'image:'
```

### 8. Primary node — cut over

From the second block until the deploy, this node's nameserver does not answer;
the other one does. The old CouchDB stops too; its data in `var/couchdb` stays.

**docker** — remove the temporary CouchDB (its data stays in `var/couchdb3`) and
stop the old services:

```bash
docker stop cdb3
docker rm cdb3
docker service scale ${STACK}_foreman=0 ${STACK}_dnsa=0 ${STACK}_cdb=0
docker service ls | grep ${STACK}_
```

All services show `0/0`; CouchDB can take ten seconds to get there.

**docker** — back up the PowerDNS database and upgrade its schema with the
`sqlite3` and the SQL script from the new image:

```bash
F=/data/pdns_$NS1.sqlite3
S=/etc/powerdns/powerdns-upgrade-4.x-to-5.0.sql
docker run --rm --entrypoint "" \
  -v $DESK/var/powerdns:/data \
  yvess/desk-dns:0.6.0-pdns5.1.7 \
  sh -c "cp $F $F.bak && sqlite3 $F < $S && echo upgraded"
```

It ends with `upgraded`. Without this PowerDNS 5.0 crash-loops on
`no such column: domains.catalog`. The script also gives every existing zone an
`SOA-EDIT-API = DEFAULT` row, without which its serial would never move again —
see the [PowerDNS runbook](runbook-powerdns-4.x-to-5.0.md) for what it changes.

**docker** — quote the TXT records the old worker wrote without quotes. The
script comes from the checkout, mounted at `/opt/app`:

```bash
Q=/opt/app/desk/docker/dns/etc/powerdns/powerdns-quote-txt.sql
docker run --rm --entrypoint "" \
  -v $DESK/var/powerdns:/data \
  -v $DESK/src:/opt/app \
  yvess/desk-dns:0.6.0-pdns5.1.7 \
  sh -c "sqlite3 $F < $Q && echo quoted"
```

> **Pitfall.** This one is easy to skip, because nothing looks wrong without
> it: PowerDNS 5.0 still answers DNS queries for an unquoted TXT record. Its
> API, however, answers 500 for the whole zone (`Data field in DNS should start
> with quote`), and the worker reads a zone through the API before every
> change — so every zone with such a record can no longer be updated. The
> per-zone check below is what catches it.

**docker** — deploy:

```bash
cd $DESK
docker stack deploy -c docker-compose.yml \
  -c docker-compose.deploy.yml $STACK
```

Check, after about a minute:

```bash
docker service ls | grep ${STACK}_
docker stack ps $STACK --format '{{.Name}} {{.CurrentState}} {{.Error}}'
curl -s -u "$A" $OLD/desk_drawer; echo
dig +short @127.0.0.1 example.ch SOA
C=$(docker ps -q -f name=${STACK}_dnsa)
Z=http://127.0.0.1:8081/api/v1/servers/localhost/zones
docker exec $C sh -c \
  "curl -s -H \"X-API-Key: \$PDNS_API_KEY\" $Z" | grep -o '"id"' | wc -l
```

- `cdb`, `dnsa` and `foreman` are `1/1` on the new images.
- The database line has the document count of step 4, now on the normal port.
- The SOA has the serial of step 2.
- The last number is the number of zones: the worker's path into PowerDNS, the
  HTTP API with the new key, works.

Then read every zone through the API. It prints the zones the API cannot
read, so it must print nothing:

```bash
docker exec $C sh -c "curl -s -H \"X-API-Key: \$PDNS_API_KEY\" $Z" \
  | tr ',' '\n' | grep '"id"' | cut -d'"' -f4 > /tmp/zones.txt
for z in $(cat /tmp/zones.txt); do
  docker exec $C sh -c "curl -s -o /dev/null -w '%{http_code} $z\n' \
    -H \"X-API-Key: \$PDNS_API_KEY\" $Z/$z"
done | grep -v '^200'
```

The logs are in `var/powerdns/log/pdns.$NS1.log` and `var/worker/log/`. PowerDNS
logs `UDP server bound to ...:53`; each worker logs three or four `200 OK`
requests and then waits on its `_changes` feeds.

> **Expected change.** `dig` now shows the SOA contact as
> `hostmaster\@example.ch.` for zones the old worker wrote. It stored the
> address with an `@`; the old PowerDNS turned that into a dot when answering,
> 5.0 escapes it. Resolution is not affected, and the new worker writes
> `hostmaster.example.ch.` whenever it next updates a zone.

### 9. Secondary node — the same for `dnsb`

**files** — checkout, and the PowerDNS override:

```bash
cd $DESK/src
git fetch
git checkout main
git log -1 --oneline
cd ..
cp etc_prod/dnsb/etc/powerdns/pdns.d/pdns.local.conf \
  etc_prod/dnsb/etc/powerdns/pdns.d/pdns.prod.conf
```

Put the ported compose pair in place (the reference section has one for this
node too), with the CouchDB password and this node's own API key.

**docker** — stop, upgrade the schema, deploy:

```bash
docker service scale ${STACK}_dnsb=0
F=/data/pdns_$NS2.sqlite3
S=/etc/powerdns/powerdns-upgrade-4.x-to-5.0.sql
docker run --rm --entrypoint "" \
  -v $DESK/var/powerdns:/data \
  yvess/desk-dns:0.6.0-pdns5.1.7 \
  sh -c "cp $F $F.bak && sqlite3 $F < $S && echo upgraded"
Q=/opt/app/desk/docker/dns/etc/powerdns/powerdns-quote-txt.sql
docker run --rm --entrypoint "" \
  -v $DESK/var/powerdns:/data \
  -v $DESK/src:/opt/app \
  yvess/desk-dns:0.6.0-pdns5.1.7 \
  sh -c "sqlite3 $F < $Q && echo quoted"
cd $DESK
docker stack deploy -c docker-compose.yml \
  -c docker-compose.deploy.yml $STACK
```

Check, after about twenty seconds, and then run the per-zone API check of
step 8 with `${STACK}_dnsb`:

```bash
docker service ls | grep ${STACK}_
dig +short @127.0.0.1 example.ch SOA
C=$(docker ps -q -f name=${STACK}_dnsb)
Z=http://127.0.0.1:8081/api/v1/servers/localhost/zones
docker exec $C sh -c \
  "curl -s -H \"X-API-Key: \$PDNS_API_KEY\" $Z" | grep -o '"id"' | wc -l
```

`1/1`, the same serial, the same number of zones as on the primary node. The
worker's log in `var/worker/log/$NS2.log` shows it reading its worker document
from the CouchDB on the primary node.

### 10. Check every zone on both nameservers

**docker**, primary node:

```bash
docker exec $(docker ps -q -f name=${STACK}_foreman) \
  ./dworker dns-check > /tmp/dns-check.log 2>&1
grep -c '^ok' /tmp/dns-check.log
grep -A8 '^FAIL' /tmp/dns-check.log | grep -v '^ok\|^INFO\|^DEBUG'
grep 'zones match\|Traceback' /tmp/dns-check.log
```

`dns-check` asks every nameserver a domain document names and compares the
answers with the document. It covers the whole path — document → worker →
PowerDNS → what a resolver gets. A failing zone lists its records:

```
FAIL example.ch
     ns1.example.ch. A www.example.ch: document has '$ip_web9', nameserver answers ['192.0.2.7']
```

This is the first time the documents are compared with DNS at all, so expect
it to find old inconsistencies that have nothing to do with the upgrade. A
failure that is identical on both nameservers is one of those: a variable the
IP map no longer has, a name with a stray space, a name with both an A and a
CNAME. Fix them afterwards by editing the domain; the worker rewrites the zone
when the document is saved. `./dworker dns-check <domain>` rechecks one zone.

> **Pitfall.** The foreman reaches the nameservers at the addresses in its
> `extra_hosts`. Make sure they are the current public addresses — a stale one
> makes every zone look wrong on that nameserver.

> **`./dworker dns-rebuild-powerdns --only-delete` deletes every zone**, and
> with them what is only in the PowerDNS database: DNSSEC keys, CAA records,
> zones added by hand. Without that flag the command patches in place — one
> zone when given a domain, all of them (after asking) when not — and leaves
> such data alone, as a normal update does. It has to run where the PowerDNS
> API is, in the dns container. There, `./dworker dns-check` also lists zones
> PowerDNS holds that have no active document.

### 11. Frontend

CouchDB 3.x no longer serves the pad or the `_rewrite` routes, so nginx does
both. Two things change for the browser: the API moved under `/api/...`, and
the pad is served at `/` instead of `/_desk_pad/`.

> **Pitfall.** A frontend build from before the `/api` change calls
> `/orders/...` at the root and cannot work against the new stack. Build it
> from `main`.

On the machine with the Cappuccino toolchain:

```bash
cd desk_pad
rm -Rf Build && jake clobber && jake deploy
grep -c '/api/orders' \
  Build/Deployment/desk_pad/Browser.environment/desk_pad.sj
rsync -av --delete --exclude=.DS_Store Build/Deployment/desk_pad/ \
  <primary node>:<deployment directory>/src/desk_pad/Build/Deployment/desk_pad/
```

The `grep` prints a number above `0`.

**files**, primary node — the route rules. `desk_proxy.inc` and
`desk_changes.inc` are used as they are; `desk.conf` carries the rules, and its
`server {` header is the part you adapt (server name, logs, your own includes
and authentication):

```bash
cd $DESK
cp src/desk/docker/capi/conf.d/desk_proxy.inc \
  src/desk/docker/capi/conf.d/desk_changes.inc \
  etc_prod/nginx/conf.d/
cp src/desk/docker/capi/conf.d/desk.conf \
  etc_prod/nginx/conf.d/desk.conf
```

Remove the old server config from `etc_prod/nginx/conf.d/`: it proxied
everything to CouchDB. The config expects the build at `/opt/app/desk_pad`, so
the nginx service mounts it there (see the reference section), and `replicas`
goes back to `1`.

`_session` and `_users` are proxied through as well; without them the browser
cannot log in against `require_valid_user`. If nginx does HTTP basic auth
itself, the browser's `Authorization` header reaches CouchDB too, so the nginx
users have to exist in CouchDB with the same password.

**docker**

```bash
cd $DESK
docker stack deploy -c docker-compose.yml \
  -c docker-compose.deploy.yml $STACK
docker service ls | grep ${STACK}_nginx
```

Then, in the browser: log in, open a domain, add a record under a name the
zone does not use yet, and save. The order goes through the foreman to both DNS
workers; afterwards

```bash
dig +short @<ns1 address> <domain> SOA
dig +short @<ns2 address> <domain> SOA
```

show a higher serial on both nameservers.

If the order stays open, the reason is in the DNS workers' logs
(`var/worker/log/<nameserver>.log`). PowerDNS now rejects a change the old
worker would have written straight into the database, and says why:

```
ERROR:_do_task:task failed on domain-...: 422 for PATCH .../zones/example.ch.:
{"error": "RRset test.example.ch. IN TXT: Conflicts with pre-existing RRset"}
```

That one is a record added under a name that already has a CNAME. The whole
update is refused, so the zone is unchanged; correct the document and save
again.

### 12. Clean up

Once the installation has run for a while:

- `conf/worker_migrate.conf` on the primary node — it holds the password.
- `var/couchdb` (the 1.6 files) and the `pdns_*.sqlite3.bak` files.
- The old images: `yvess/couchdb:1.6.1a`, the old `desk-dns` and `desk-worker`.
- The old PowerDNS log under `var/powerdns/log/`, which can be very large.
- The snapshots of step 0.

Going back before that point means: remove the new stacks, restore the snapshot
on each node, and deploy the old compose files.

---

## Reference: what changed

| | master | main |
|---|---|---|
| Python | 2.7, `couchdbkit` + `restkit` | **3.14**, `httpx` (9 direct deps) |
| CouchDB | 1.6.1 (custom `yvess/couchdb` image) | **3.5.2**, official image |
| PowerDNS | 4.x-era, worker writes its **sqlite file directly** | **5.1.7**, worker uses the **HTTP API** |
| `desk_pad` | served by CouchDB (`httpd_global_handlers` + vhost `_rewrite`) | served by **nginx**, API under `/api/...` |
| Compose | list-style environment, `links:` | mappings, service DNS, healthchecks |
| Build | two `Makefile`s, `etc.tar.gz` | `desk/taskfile.sh` |
| Images | alpine 3.14/3.16, s6-overlay 3.0 | alpine 3.24 (worker) / 3.25 (dns), s6-overlay 3.2.3.2 |

**`worker.conf`.** The DNS workers' config is written by the image from the
environment, so there is nothing to edit by hand; this is what it turns into.
A hand-maintained file has to follow:

```ini
# master
[powerdns]
backend = sqlite
db      = /var/services/powerdns/pdns_ns1.example.ch.sqlite3
name    = ns1.example.ch
primary = ns1.example.ch

# main -- the worker talks to the API instead
[powerdns]
api_url = http://127.0.0.1:8081
api_key = <PDNS_API_KEY>
```

`name` and `primary` are gone: the SOA primary comes from the domain's template
document, and the worker's own name from `[worker] dns = powerdns:<host>`, which
is unchanged. `[couchdb] uri` must carry credentials — CouchDB 3.x has no admin
party. The foreman's sections (`[worker]`, `[todoyu]`, `[invoice]`,
`[service_*]`) are unchanged, so its mounted `worker_foreman.conf` stays as it
is.

**PowerDNS settings.** The image's `pdns.conf` enables the API on the loopback
interface (`webserver=yes`, `webserver-address=127.0.0.1`, `api=yes`); the
worker runs in the same container. Do **not** set `SOA-EDIT-API` in a config
file: it is per-zone metadata, not a setting, and 5.0 refuses to start on an
unknown setting.

**Services inside the containers** are supervised by s6-overlay v3. Each is
opt-in through `START_WORKER` / `START_PDNS`. Stopping a worker by hand is
`s6-rc -d change worker` now, not `s6-svc -d /var/run/s6/services/worker`.

---

## Reference: porting the compose files

`desk/docker-compose.yml` in the repository is the development stack and the
reference for the service definitions. This section is the same thing as a
production pair for a swarm, with what changed against the old files.

**`cdb`**

| | master | main |
|---|---|---|
| image | `yvess/couchdb:1.6.1a` | `couchdb:3.5.2` |
| admin | `COUCHDB_ADMIN` / `COUCHDB_ADMINPASS` | `COUCHDB_USER` / `COUCHDB_PASSWORD` |
| config | `COUCHDB_LOCAL_HTTPD`, `..._HTTPD_GLOBAL_HANDLERS`, `..._VHOSTS`, `VHOST_COUCHDB` | a mounted `local.d/desk.ini` |
| data | under the shared `./var` mount | `./var/couchdb3:/opt/couchdb/data` |
| health | — | a healthcheck |

The `COUCHDB_LOCAL_*` variables have no equivalent: they configured
`httpd_global_handlers` and the `_rewrite` vhost, machinery CouchDB 3.x removed.
That job moves to nginx.

**`dnsa` / `dnsb` / `foreman`**

- Images `yvess/desk-dns:0.6.0-pdns5.1.7` and `yvess/desk-worker:0.5.0`. They are
  independent of each other, so a PowerDNS update rebuilds only `desk-dns` (see
  the PowerDNS runbook, *Updating PowerDNS itself*).
- New environment: `COUCHDB_HOST` / `COUCHDB_PORT` replace the link name,
  `working_dir: /opt/app/desk`, and `PDNS_API_KEY` on the DNS services, which
  the init scripts write into both `pdns.d/pdns.local.conf` and `worker.conf`.
- `DNS_PRIMARY` and `links:` are gone.
- The `hostname` of a DNS service names its database file
  (`pdns_<hostname>.sqlite3`) and its worker (`powerdns:<hostname>`). It has to
  match the `nameservers` in the domain templates, or a task's provider matches
  no worker and orders stall at `new_created_tasks`.
- Publish DNS on both protocols. A bare `"53:53"` is TCP only.

**What a stack deploy does not accept.** `depends_on` with `condition:` is
rejected (`depends_on: must be a list`); swarm does not order services anyway,
and the workers wait for CouchDB themselves. That and every dev-only setting
live in `desk/docker-compose.override.yml`, which `docker compose` loads on a
dev host and a stack deploy never reads.

### Primary node

`docker-compose.yml`:

```yaml
services:
  cdb:
    image: couchdb:3.5.2
    hostname: cdb
    environment:
      TERM: xterm-256color
    volumes:
      # couchdb3, not couchdb: ./var/couchdb still holds the 1.6.1 files
      - ./var/couchdb3:/opt/couchdb/data
      # not :ro -- the image's entrypoint chowns everything under
      # /opt/couchdb under `set -e`, and a read-only mount makes it exit 1
      # with no log output
      - ./etc_prod/couchdb/local.d/desk.ini:/opt/couchdb/etc/local.d/desk.ini
    healthcheck:
      # has to authenticate: require_valid_user makes even /_up return 401
      test: ["CMD-SHELL", "curl -fsS -u \"$$COUCHDB_USER:$$COUCHDB_PASSWORD\" http://localhost:5984/_up"]
      interval: 3s
      timeout: 3s
      retries: 20

  dnsa:
    image: yvess/desk-dns:0.6.0-pdns5.1.7
    hostname: ns1.example.ch
    environment:
      TERM: xterm-256color
      PYTHONPATH: /opt/app
      COUCHDB_HOST: cdb
      COUCHDB_PORT: "5984"
    volumes:
      - ./src/:/opt/app/
      - ./var:/var/services
    working_dir: /opt/app/desk

  foreman:
    image: yvess/desk-worker:0.5.0
    hostname: foreman
    environment:
      TERM: xterm-256color
      PYTHONPATH: /opt/app
      COUCHDB_HOST: cdb
      COUCHDB_PORT: "5984"
    volumes:
      - ./src/:/opt/app/
      - ./var:/var/services
      - ./conf/worker_foreman.conf:/etc/desk/worker.conf
    working_dir: /opt/app/desk

  nginx:
    image: nginx:1.30-alpine
```

`docker-compose.deploy.yml`:

```yaml
services:
  cdb:
    environment:
      COUCHDB_USER: admin
      COUCHDB_PASSWORD: <couchdb password>
    networks:
      default: {}
      cdb: {}
    deploy:
      mode: replicated
      replicas: 1
      placement:
        constraints: [node.labels.service-desk == YES]

  dnsa:
    environment:
      START_WORKER: "YES"
      START_PDNS: "YES"
      COUCHDB_ADMIN: admin
      COUCHDB_ADMINPASS: <couchdb password>
      PDNS_API_KEY: <api key of this nameserver>
    volumes:
      - ./etc_prod/dnsa/etc/powerdns/pdns.d/pdns.prod.conf:/etc/powerdns/pdns.d/pdns.prod.conf
    networks:
      default: {}
    ports:
      - target: 53
        published: 53
        protocol: tcp
        mode: host
      - target: 53
        published: 53
        protocol: udp
        mode: host
    deploy:
      mode: replicated
      replicas: 1
      placement:
        constraints: [node.labels.service-desk == YES]

  foreman:
    environment:
      COUCHDB_ADMIN: admin
      COUCHDB_ADMINPASS: <couchdb password>
      START_WORKER: "YES"
    networks:
      default: {}
    extra_hosts:
      # where dns-check asks: the public addresses of the nameservers
      - "ns1.example.ch:<public address of the primary node>"
      - "ns2.example.ch:<public address of the secondary node>"
    deploy:
      mode: replicated
      replicas: 1
      placement:
        constraints: [node.labels.service-desk == YES]

  nginx:
    volumes:
      - ./etc_prod/nginx/conf.d:/etc/nginx/conf.d
      - ./src/desk_pad/Build/Deployment/desk_pad:/opt/app/desk_pad:ro
    networks:
      default: {}
    deploy:
      mode: replicated
      # 0 until step 11
      replicas: 0
      placement:
        constraints: [node.labels.service-desk == YES]

networks:
  default:
  cdb:
```

`pdns.prod.conf` holds only what differs from the image, for example
`local-address=0.0.0.0` where the container has several interfaces.

### Secondary node

`docker-compose.yml`:

```yaml
services:
  dnsb:
    image: yvess/desk-dns:0.6.0-pdns5.1.7
    hostname: ns2.example.ch
    environment:
      TERM: xterm-256color
      PYTHONPATH: /opt/app
      # the cdb service of the primary stack, over its cdb network
      COUCHDB_HOST: cdb
      COUCHDB_PORT: "5984"
    volumes:
      - ./src/:/opt/app/
      - ./var:/var/services
    working_dir: /opt/app/desk
```

`docker-compose.deploy.yml`:

```yaml
services:
  dnsb:
    environment:
      START_WORKER: "YES"
      START_PDNS: "YES"
      COUCHDB_ADMIN: admin
      COUCHDB_ADMINPASS: <couchdb password>
      PDNS_API_KEY: <api key of this nameserver>
    volumes:
      - ./etc_prod/dnsb/etc/powerdns/pdns.d/pdns.prod.conf:/etc/powerdns/pdns.d/pdns.prod.conf
    networks:
      default: {}
      desk_cdb: {}
    ports:
      - target: 53
        published: 53
        protocol: tcp
        mode: host
      - target: 53
        published: 53
        protocol: udp
        mode: host
    deploy:
      mode: replicated
      replicas: 1
      placement:
        constraints: [node.labels.service-desk_dnsb == YES]

networks:
  desk_cdb:
    external: true
  default:
```

---

## Command-line changes

| master | main |
|---|---|
| `dworker dns-export-powerdns <db> <dest>` | `dworker dns-export-powerdns <dest>` |
| `dworker dns-rebuild-powerdns <db> [target]` | `dworker dns-rebuild-powerdns [target]` |
| — | `dworker dns-check [domain] [-n NAME=ADDRESS]` |

Both PowerDNS commands lost the sqlite-path argument; they read `[powerdns]
api_url` / `api_key` from the config file instead.

`invoices-create` and `invoices-qrbill` are only registered when
`WORKER_TYPE=foreman` is set in the environment — that has not changed, but it
surprises people running the commands by hand. The worker image sets it.

## Known gaps

- **The frontend (`desk_pad`) was deliberately not part of this round.** It is
  served and can log in, and its API calls moved under `/api`, but the
  Cappuccino application itself was not revisited.
- `_list`, `_show`, `_update` and design-document `rewrites` are deprecated in
  CouchDB 3.x and **removed in 4.x**. Three places still use them. Not a problem
  for 3.5.2; it is what a future 4.x move has to deal with first.
- PowerDNS logs `Security Update Mandatory` when the packaged version has an
  open advisory. Updating it is an alpine bump of the dns image alone — see
  *Updating PowerDNS itself* in the [PowerDNS runbook](runbook-powerdns-4.x-to-5.0.md).
