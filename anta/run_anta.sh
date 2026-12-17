#!/usr/bin/env bash
# Runs on the LAB SERVER.
#
# Runs each switch's ANTA catalog against the containerlab lab
# and saves one JSON results file per switch in anta_results/.
#
# Exit code: 0 when every switch passed, 1 when any switch had a failure,
# 2 when the tests could not be run at all.
#
# The last thing the script does, however it ends, is write the file
# anta_results/anta_finished. Whatever started the run can wait for that file
# to know the results are complete. It holds the exit code and the time.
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

# Starting a run removes the old results, including the old anta_finished
# file, so the file only ever means "this run has finished".
rm -rf anta_results && mkdir anta_results || exit 2

# Write the anta_finished file as the script exits, whatever the reason:
# every switch tested, or an error part way through.
write_finished_file() {
    exit_code=$?
    {
        echo "exit_code=$exit_code"
        echo "finished=$(date '+%Y-%m-%d %H:%M:%S %Z')"
    } > anta_results/anta_finished
}
trap write_finished_file EXIT

# Catalog files are named after the switch they belong to: <hostname>.yml or
# <hostname>.yaml, or <hostname>-catalog.yml as AVD writes them.
shopt -s nullglob
catalog_files=(test_catalogs/*.yml test_catalogs/*.yaml)
shopt -u nullglob
if [ ${#catalog_files[@]} -eq 0 ]; then
    echo "error: no .yml or .yaml catalog files found in $LAB_DIR/test_catalogs" >&2
    exit 2
fi

any_switch_failed=0
for catalog_file in "${catalog_files[@]}"; do
    # Take the switch name from the file name: drop the folder, the
    # extension, and the "-catalog" ending if there is one.
    switch_name=$(basename "$catalog_file")
    switch_name=${switch_name%.yml}
    switch_name=${switch_name%.yaml}
    switch_name=${switch_name%-catalog}
    echo "== $switch_name"

    "$ANTA_COMMAND" nrfu --inventory anta_inventory.yml --catalog "$catalog_file" \
        --device "$switch_name" \
        json -o "anta_results/$switch_name.json" || any_switch_failed=1
done

exit $any_switch_failed
