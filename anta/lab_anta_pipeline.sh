#!/usr/bin/env bash
# Runs on the DEV AGENT, from the root of the AVD project.
#
# Builds the lab files and ANTA catalogs from the AVD output, pushes them to
# the lab server, redeploys the containerlab lab, runs the ANTA tests there
# and fetches the results into ./anta_results/.
#
# Exit code: 0 when every test passed, non-zero otherwise.
#
# Needs: key-based SSH to the lab server as the lab service account, and
# avd_to_containerlab.py (in the folder above this one).
set -euo pipefail

LAB_SERVER="${LAB_SERVER:-svc_labs@lab-server}"        # SSH login for the lab server
LAB_DIR="${LAB_DIR:-/opt/labs/fabric-lab}"             # lab folder on the lab server
LAB_NAME="${LAB_NAME:-fabric-lab}"                     # containerlab lab name
AVD_CONFIGS_DIR="${AVD_CONFIGS_DIR:-intended/configs}" # where AVD writes the .cfg files
AVD_CATALOGS_DIR="${AVD_CATALOGS_DIR:-intended/test_catalogs}"
VALIDATE_PLAYBOOK="${VALIDATE_PLAYBOOK:-validate.yml}" # playbook with save_catalog: true
CLAB_SCRIPT="${CLAB_SCRIPT:-avd_to_containerlab.py}"   # full path to avd_to_containerlab.py
CONVERGENCE_WAIT_SECONDS="${CONVERGENCE_WAIT_SECONDS:-180}"

LAB_FILES_DIR="$AVD_CONFIGS_DIR/clab_configs"

# 1. Lab topology, lab copies of the configs and the hosts file.
( cd "$AVD_CONFIGS_DIR" && python3 "$CLAB_SCRIPT" --lab-name "$LAB_NAME" )

# 2. ANTA catalogs. --check makes AVD write them without contacting a switch.
ansible-playbook "$VALIDATE_PLAYBOOK" --check

# 3. ANTA inventory: the lab address and name of each switch, from hosts_clab.
{
    echo "anta_inventory:"
    echo "  hosts:"
    grep -v '^#' "$LAB_FILES_DIR/hosts_clab" | awk '{print "    - host: "$1"\n      name: "$2}'
} > "$LAB_FILES_DIR/anta_inventory.yml"

# 4. Copy everything to the lab server. Old catalogs are removed first so a
#    switch deleted from the fabric does not leave its catalog behind.
ssh "$LAB_SERVER" "rm -rf $LAB_DIR/test_catalogs"
scp -q "$LAB_FILES_DIR"/* "$LAB_SERVER:$LAB_DIR/"
scp -qr "$AVD_CATALOGS_DIR" "$LAB_SERVER:$LAB_DIR/test_catalogs"

# 5. Redeploy the lab so the switches boot from the new configs.
ssh "$LAB_SERVER" "cd $LAB_DIR && sudo containerlab destroy -t $LAB_NAME.clab.yml --cleanup || true"
ssh "$LAB_SERVER" "cd $LAB_DIR && sudo containerlab deploy -t $LAB_NAME.clab.yml"

# 6. Wait until every switch answers on HTTPS (eAPI is up), then give BGP and
#    EVPN time to converge.
ssh "$LAB_SERVER" "for switch_ip in \$(grep -v '^#' $LAB_DIR/hosts_clab | awk '{print \$1}'); do
    until curl -sk -o /dev/null --max-time 5 https://\$switch_ip/; do sleep 10; done
done"
sleep "$CONVERGENCE_WAIT_SECONDS"

# 7. Run the tests. A failure must not stop the script: the results are
#    fetched either way.
tests_exit_code=0
ssh "$LAB_SERVER" "LAB_DIR=$LAB_DIR $LAB_DIR/run_anta.sh" || tests_exit_code=$?

# 8. Fetch the results.
rm -rf anta_results
scp -qr "$LAB_SERVER:$LAB_DIR/anta_results" .

exit "$tests_exit_code"
