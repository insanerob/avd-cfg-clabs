#!/usr/bin/env bash
# Runs on the LAB SERVER.
#
# Runs each switch's AVD-generated ANTA catalog against the containerlab lab
# and saves one JSON results file per switch in anta_results/.
#
# Exit code: 0 when every switch passed, 1 when any switch had a failure.
#
# ANTA runs directly on the lab server, from its own Python virtual
# environment, so the tests come from the lab server's own management address
# (172.20.20.1 by default). That is the address the lab configs already
# permit in ACL_HTTPS.
set -u

# Folder holding the lab files: anta_inventory.yml, anta.env, test_catalogs/.
LAB_DIR="${LAB_DIR:-/opt/labs/fabric-lab}"

# The anta command inside the virtual environment it was installed into.
ANTA_COMMAND="${ANTA_COMMAND:-/opt/labs/anta-venv/bin/anta}"

cd "$LAB_DIR" || exit 2

# anta.env holds ANTA_USERNAME and ANTA_PASSWORD, so the password never
# appears on a command line. "set -a" exports everything the file sets.
set -a
. ./anta.env
set +a

rm -rf anta_results && mkdir anta_results

any_switch_failed=0
for catalog_file in test_catalogs/*-catalog.yml; do
    # Catalog files are named <hostname>-catalog.yml; each belongs to one switch.
    switch_name=$(basename "$catalog_file" -catalog.yml)
    echo "== $switch_name"

    "$ANTA_COMMAND" nrfu --inventory anta_inventory.yml --catalog "$catalog_file" \
        --device "$switch_name" \
        json -o "anta_results/$switch_name.json" || any_switch_failed=1
done

exit $any_switch_failed
