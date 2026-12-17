# ANTA tests on the containerlab lab

Runs the ANTA tests that Arista AVD generates against a containerlab (cEOS)
copy of the fabric, driven from a dev agent over SSH.

The dev agent builds the lab files and the test catalogs, pushes them to the
lab server, redeploys the lab, runs the tests there and fetches the results.
Nothing from AVD or Ansible is installed on the lab server; ANTA runs there
directly, from its own Python virtual environment.

| File | Runs on | What it does |
|---|---|---|
| `lab_anta_pipeline.sh` | dev agent | The whole run: build, push, deploy, test, fetch results |
| `run_anta.sh` | lab server | Runs each switch's catalog and writes the results |

`run_anta.sh` runs every catalog file in `test_catalogs/` against the switch
the file is named after: `dc1-leaf1a.yml`, `dc1-leaf1a.yaml` and
`dc1-leaf1a-catalog.yml` (the name AVD uses) all belong to switch
`dc1-leaf1a`. The name must match the switch's hostname in
`anta_inventory.yml`.

Neither script has been run end to end yet. Check the option names and the
image tag against your AVD and ANTA versions on the first run.

## How it fits together

```
dev agent                                   lab server (/opt/labs/fabric-lab)
---------                                   ---------------------------------
AVD configs
  -> avd_to_containerlab.py  -> clab_configs/ ----scp---->  *.cfg, *.clab.yml, hosts_clab,
                                                             anta_inventory.yml, anta.env
  -> eos_validate_state      -> test_catalogs/ ---scp---->  test_catalogs/
                                                             containerlab deploy
                                                             run_anta.sh (ANTA)
anta_results/  <----------------------------------scp-----  anta_results/
```

The lab files come from [`avd_to_containerlab.py`](../README.md) in the
folder above this one.

## Part 1: install ANTA on the lab server (once)

These steps are for Red Hat Enterprise Linux 9. They assume the lab server
already runs containerlab labs from
`/opt/labs/fabric-lab`, and that a service account (`svc_labs` here) logs in
by SSH key from the dev agent and can run `sudo containerlab`.

ANTA is installed into its own Python virtual environment, so it does not
touch the server's system Python packages.

1. **Find the ANTA version to match.** On the dev agent:

   ```
   pip show anta | grep Version
   ```

   The lab server must use the same version AVD generated the catalogs with.
   Test names and inputs change between releases, and a catalog from a
   different version may fail to load.

2. **Check Python on the lab server.** Red Hat Enterprise Linux 9 ships with
   Python 3.9, which is what these steps use:

   ```
   cat /etc/redhat-release
   python3.9 --version
   ```

   Nothing else needs installing for it: on Red Hat the `venv` module is part
   of the Python package, and the virtual environment gets its own copy of
   `pip`. A plain `pip` command at the shell prompt is not needed and may not
   exist.

   Leave the system Python as it is. `dnf` and other Red Hat tools depend on
   it, so do not replace it or change what `python3` points to.

3. **Create the virtual environment and install ANTA**, as an admin:

   ```
   sudo python3.9 -m venv /opt/labs/anta-venv
   sudo /opt/labs/anta-venv/bin/pip install --upgrade pip
   sudo /opt/labs/anta-venv/bin/pip install "anta[cli]==<version>"
   ```

   `[cli]` adds the `anta` command. On old ANTA releases the command is part
   of the base package and `pip` warns that the extra does not exist; that
   warning is harmless.

   If something goes wrong:

   | Problem | Fix |
   |---|---|
   | `venv` fails with an `ensurepip` error, or `/opt/labs/anta-venv/bin/pip` is missing | `sudo dnf install python3-pip`, delete `/opt/labs/anta-venv`, and run the `venv` command again |
   | `pip install` says the ANTA version needs a newer Python (`Requires-Python`) | Install one alongside the system Python with `sudo dnf install python3.11 python3.11-pip`, delete `/opt/labs/anta-venv`, and repeat this step with `python3.11` in place of `python3.9` |
   | `pip install` fails with connection errors | The server cannot reach PyPI. Use your internal mirror (`pip install --index-url <mirror-url> ...`) or the offline install below |

   **Offline install.** On a machine with internet access that runs the same
   Red Hat release and Python version, download the packages, copy the folder
   over and install from it:

   ```
   pip download "anta[cli]==<version>" -d anta-packages
   scp -r anta-packages <admin>@lab-server:/tmp/
   sudo /opt/labs/anta-venv/bin/pip install --no-index --find-links /tmp/anta-packages "anta[cli]==<version>"
   ```

4. **Check it runs**, as the service account:

   ```
   sudo -u svc_labs /opt/labs/anta-venv/bin/anta --version
   ```

5. **The switch login needs no setup.** `avd_to_containerlab.py` adds a
   lab-only admin user, `lab_admin`, to every lab config and writes its login
   to `anta.env` in `clab_configs`. That file is copied to the lab folder
   with the configs, and `run_anta.sh` reads it:

   ```
   ANTA_USERNAME=lab_admin
   ANTA_PASSWORD='<password>'
   ```

   No production login is stored on the lab server. The password is the
   one set in `avd_to_containerlab.py` (change the published default before
   using it), or in the `LAB_ADMIN_PASSWORD` environment variable when the
   script runs. After copying, check only the service account can read it:

   ```
   chmod 600 /opt/labs/fabric-lab/anta.env
   ```

6. **Install `run_anta.sh`:**

   ```
   scp run_anta.sh svc_labs@lab-server:/opt/labs/fabric-lab/
   ssh svc_labs@lab-server chmod 750 /opt/labs/fabric-lab/run_anta.sh
   ```

7. **Check one switch answers** before the first full run, from the lab
   server with the lab deployed:

   ```
   cd /opt/labs/fabric-lab && . ./anta.env
   curl -sk -u "$ANTA_USERNAME:$ANTA_PASSWORD" https://172.20.20.2/command-api \
     -d '{"jsonrpc":"2.0","method":"runCmds","params":{"version":1,"cmds":["show version"]},"id":1}'
   ```

   A JSON reply with the EOS version means ANTA will be able to connect.

## Part 2: set up the dev agent (once)

1. **Have AVD save the catalogs.** Create `validate.yml` in the AVD project:

   ```yaml
   - name: Generate ANTA catalogs
     hosts: FABRIC
     gather_facts: false
     tasks:
       - ansible.builtin.import_role:
           name: arista.avd.eos_validate_state
         vars:
           save_catalog: true
   ```

   Run with `--check`, it writes `intended/test_catalogs/<hostname>-catalog.yml`
   for each switch without connecting to any of them.

2. **Copy `lab_anta_pipeline.sh` into the AVD project** and set its values,
   either by editing the defaults at the top or with environment variables:

   | Variable | Default | Meaning |
   |---|---|---|
   | `LAB_SERVER` | `svc_labs@lab-server` | SSH login for the lab server |
   | `LAB_DIR` | `/opt/labs/fabric-lab` | Lab folder on the lab server |
   | `LAB_NAME` | `fabric-lab` | containerlab lab name |
   | `AVD_CONFIGS_DIR` | `intended/configs` | Where AVD writes the `.cfg` files |
   | `AVD_CATALOGS_DIR` | `intended/test_catalogs` | Where AVD writes the catalogs |
   | `VALIDATE_PLAYBOOK` | `validate.yml` | The playbook from step 1 |
   | `CLAB_SCRIPT` | `avd_to_containerlab.py` | Full path to `avd_to_containerlab.py` |
   | `CONVERGENCE_WAIT_SECONDS` | `180` | Wait after boot before testing |

## Part 3: each run

After AVD has built the configs, run from the root of the AVD project:

```
./lab_anta_pipeline.sh
```

It does these steps in order:

| Step | Where | What |
|---|---|---|
| 1 | dev agent | `avd_to_containerlab.py` writes the lab files to `clab_configs/`, including `anta_inventory.yml` and `anta.env` |
| 2 | dev agent | AVD writes the ANTA catalogs |
| 3 | dev agent to server | Lab files and catalogs are copied across |
| 4 | server | The lab is destroyed and redeployed |
| 5 | server | Wait until every switch answers on HTTPS, then for convergence |
| 6 | server | `run_anta.sh` runs every switch's catalog |
| 7 | server to dev agent | `anta_results/` is fetched |

The exit code is 0 when every test passed and non-zero otherwise, so a
pipeline job can pass or fail on it. The results are fetched either way.

The lab is left running afterwards so failures can be looked at. Tear it down
with:

```
ssh svc_labs@lab-server "cd /opt/labs/fabric-lab && sudo containerlab destroy -t fabric-lab.clab.yml --cleanup"
```

## Results

`anta_results/<hostname>.json` holds one entry per test, each with a `result`
of `success`, `failure`, `error` or `skipped`, and the failure messages.

The last thing `run_anta.sh` does is write `anta_results/anta_finished`, so
whatever started the run can wait for that file before fetching the results.
It is written however the script ends, including on an error, and is removed
when the next run starts. It holds the script's exit code and the time:

```
exit_code=1
finished=2026-12-17 14:02:11 GMT
```

`exit_code` is 0 when every switch passed, 1 when any test failed, and 2
when the tests could not be run at all.

For a readable report per switch instead, change `json -o ...json` in
`run_anta.sh` to `md-report --md-output ...md`.

## Things to adjust on the first run

- **Convergence wait.** 180 seconds is a guess for BGP and EVPN to settle
  after boot. If tests fail on the first run but pass when `run_anta.sh` is
  run again by hand, raise `CONVERGENCE_WAIT_SECONDS`.
- **Tests that always fail in a lab.** NTP, and interfaces AVD expects up that
  are not cabled in the lab (server ports, the real management port). Use the
  role's `skip_tests` variable in `validate.yml` to leave them out, so the
  exit code means something.
- **Access from the lab server.** ANTA runs on the lab server itself, so the
  tests come from its management address (172.20.20.1 by default). The lab
  configs already permit that as entry 998 in `ACL_HTTPS`, so no further ACL
  change is needed. eAPI (`management api http-commands`) must be
  enabled in VRF `MGMT`, which AVD normally configures.
- **`--device`.** `run_anta.sh` picks the switch with `anta nrfu --device`. If
  your ANTA version does not have that option, use a one-switch inventory
  file per run instead.
