#!/command/with-contenv sh

HOST_IP=$(hostname -i)
PDNS_DATA=${PDNS_DATA:-/var/services/powerdns}
PDNS_LOG=${PDNS_LOG:-/var/services/powerdns/log}
FQHOSTNAME=$(hostname)
PDNS_API_KEY=${PDNS_API_KEY:-desk}
mkdir -p "${PDNS_DATA}" "${PDNS_LOG}"

# /etc/desk/worker.conf is templated by worker-init, which has to finish before
# it registers the worker doc -- see the comment there.

# CONFIGURE PDNS
# Each file is filled in on its own placeholders. This used to hang on
# pdns.local.conf alone: with an operator's file mounted over that one, none of
# pdns.d was templated and pdns started on a literal -PDNS_DATA- path.
for conf in /etc/powerdns/pdns.d/*; do
    if grep -q -E -- '-(HOST_IP|HOSTNAME|PDNS_DATA|PDNS_API_KEY)-' "${conf}"; then
        echo "* configure pdns: ${conf}"
        sed -i \
            -e "s/-HOST_IP-/${HOST_IP}/" \
            -e "s/-HOSTNAME-/${FQHOSTNAME}/" \
            -e "s#-PDNS_DATA-#${PDNS_DATA}#" \
            -e "s#-PDNS_API_KEY-#${PDNS_API_KEY}#" \
            "${conf}"
    fi
done
# sed -i cannot replace a file that is itself a bind mount; stop here rather
# than let pdns start on a placeholder
if grep -l -E -- '-(HOST_IP|HOSTNAME|PDNS_DATA|PDNS_API_KEY)-' /etc/powerdns/pdns.d/*; then
    echo "! placeholders left in the files above, not starting pdns"
    exit 1
fi

# SETUP PDNS DATABASE
if [ ! -f "${PDNS_DATA}/pdns_${FQHOSTNAME}.sqlite3" ]; then
    echo "* create pdns database: ${PDNS_DATA}/pdns_${FQHOSTNAME}.sqlite3"
    sqlite3 "${PDNS_DATA}/pdns_${FQHOSTNAME}.sqlite3" < /etc/powerdns/powerdns-setup.sql
fi

# pdns_server drops to setuid=pdns and needs to write the zone database and its
# journal, so the data directory and everything in it has to belong to pdns
chown -R pdns:pdns "${PDNS_DATA}"
