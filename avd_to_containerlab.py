#!/usr/bin/env python3
"""Build a containerlab (cEOS) topology from Arista AVD generated switch configs.

Reads the <hostname>.cfg files AVD produces, works out which switch ports are
cabled to which, and writes a containerlab topology file with one cEOS node
per switch and one link per cable.

The lab uses containerlab's default management network (172.20.20.0/24, with
the lab server on 172.20.20.1). Each switch is given the next free address in
that range, and a lab copy of its config is written to the clab_configs
folder with four changes so the switch is reachable on it:
  - an "interface Management0" in VRF MGMT with that address (Management0 is
    the management port cEOS has in containerlab)
  - entry 998 in the standard ACLs ACL_SSH and ACL_HTTPS permitting the lab
    server
  - "vrf instance MGMT", if the config did not already define it
  - eAPI ("management api http-commands") enabled over HTTPS in VRF MGMT, so
    tools such as ANTA and Ansible can reach the switch from the lab server
It also sets the CLI prompt to LAB_<hostname>, so a lab session cannot be
mistaken for a real switch, and shuts down the TerminAttr daemon, which has no
CloudVision to talk to in the lab, and removes the SNMP configuration, which
the lab does not need. It also adds a lab-only admin user, lab_admin, so the
lab server never needs a production login. The AVD configs themselves are
never modified.

Everything the lab needs is written into the clab_configs folder: the
topology file, the lab copies of the configs it uses as startup-configs, a
hosts_clab file listing the switch addresses in /etc/hosts format, an
anta_inventory.yml file listing them in the form ANTA reads, and an anta.env
file holding the lab_admin login. Copy that one folder to the lab
server and deploy from inside it.

Cabling is taken from the interface descriptions AVD generates, which name the
peer switch and peer port, for example:
    P2P_LINK_TO_DC1-SPINE1_Ethernet1      MLAG_PEER_dc1-leaf1b_Ethernet3
    P2P_dc1-spine1_Ethernet1              MLAG_dc1-leaf1b_Ethernet3

Only the Python standard library is used.

Example:
    cd intended/configs
    avd_to_containerlab.py --lab-name fabric-lab --ceos-image ceos:4.32.2F
    cd clab_configs
    sudo containerlab deploy -t fabric-lab.clab.yml
"""

import argparse
import ipaddress
import os
import re
import sys
from pathlib import Path

# --------------------------------------------------------------------------
# Patterns that pick the interesting lines out of an EOS config
# --------------------------------------------------------------------------

#   hostname dc1-leaf1a
HOSTNAME_PATTERN = re.compile(r"^hostname (?P<hostname>\S+)")

#   interface Ethernet1        interface Ethernet3/1
# Front-panel ports only: sub-interfaces, Port-Channels, Vlans, Loopbacks and
# Management ports do not match.
ETHERNET_INTERFACE_PATTERN = re.compile(r"^interface (?P<interface_name>Ethernet\d+(?:/\d+)*)$")

#   ip access-list standard ACL_SSH        ip access-list ACL_HTTPS
# The two ACLs AVD uses to limit who may reach the switch's SSH and HTTPS
# (eAPI) services. "standard" is captured because it changes the rule syntax.
MANAGEMENT_ACL_PATTERN = re.compile(
    r"^ip access-list (?P<standard>standard )?(?P<acl_name>ACL_SSH|ACL_HTTPS)\s*$")

#      description P2P_LINK_TO_DC1-SPINE1_Ethernet1
DESCRIPTION_PATTERN = re.compile(r"^\s+description (?P<description>.+)$")

# A description that ends in an interface name, e.g. "..._Ethernet3/1".
# Whatever comes before the interface is then checked for a switch hostname.
DESCRIPTION_PEER_INTERFACE_PATTERN = re.compile(
    r"^(?P<text_before_interface>.*?)[\s_:\-]*"
    r"(?:Ethernet|Eth|Et)(?P<port_numbers>\d+(?:/\d+)*)$",
    re.IGNORECASE,
)

# --------------------------------------------------------------------------
# Lab management settings
# --------------------------------------------------------------------------

# The management network containerlab creates when the topology file does not
# define one. The lab server takes the first address in it.
DEFAULT_MANAGEMENT_SUBNET = ipaddress.IPv4Network("172.20.20.0/24")

# The management port a cEOS container has (its eth0), and the VRF it goes in.
LAB_MANAGEMENT_INTERFACE = "Management0"
LAB_MANAGEMENT_VRF = "MGMT"

# The CLI prompt lab switches show, so a lab session cannot be mistaken for
# a real switch: LAB_dc1-leaf1a#. The % codes are filled in by EOS: %H is the
# hostname, %R the redundancy state, %v the routing-context VRF and %P the
# mode ending such as "#" or "(config)#". EOS's own default is "%H%R%v%P".
LAB_PROMPT = "LAB_%H%R%v%P"

# The daemon that streams switch state to CloudVision. The lab has no
# CloudVision, so the daemon would only use memory and CPU retrying the
# connection; the lab configs shut it down.
LAB_SHUTDOWN_DAEMON_STANZA = "daemon TerminAttr"

# Start of every SNMP configuration line ("snmp-server community ...",
# "snmp-server host ...", "no snmp-server vrf default" and so on). The lab has
# nothing polling it or receiving traps, so the lab configs leave SNMP out.
SNMP_LINE_PREFIXES = ("snmp-server ", "no snmp-server ")

# The config section for eAPI, the HTTPS interface ANTA and Ansible use.
EAPI_STANZA = "management api http-commands"

# An eAPI "protocol https" line that names an SSL profile, for example
# "   protocol https ssl profile eAPI_SSL_Profile". The profile's certificate
# files exist on the real switches but not in the lab, and without them the
# HTTPS server never finishes starting. The lab configs drop the profile, so
# eAPI uses its built-in self-signed certificate.
EAPI_SSL_PROFILE_LINE_PATTERN = re.compile(r"^(?P<indent>\s+)protocol https ssl profile \S+\s*$")

# The most CPU one switch may use unless --cpu-limit says otherwise, in
# cores. cEOS uses a lot of CPU while it boots, and without a limit a large
# lab booting all at once can take every core on the lab server.
DEFAULT_CPU_LIMIT = 2

# The lab server cores the switches may run on unless --cpu-set says
# otherwise. The two highest cores are left out, so the server itself (SSH,
# Docker, containerlab) always has cores the switches cannot take.
#
# The range is for a 48-core lab server (cores 0 to 47): on a server with a
# different number of cores it must be changed with --cpu-set, because Docker
# refuses to start a container that asks for a core the server does not have.
#
# Core 0 is deliberately kept in the range. With the switches kept off core 0
# (a range of 1-47), cEOS came up without a working management address when
# it was tried on a real lab.
DEFAULT_CPU_SET = "0-45"

# The --cpu-set value that means "no restriction": the switches may run on
# every core.
CPU_SET_ALL_CORES = "all"

# How long after one switch starts the next one is started unless
# --startup-stagger says otherwise, in seconds. 0 starts every switch at
# once. A stagger spreads the boot load out: with a large lab, every switch
# booting at the same moment can leave the lab server unresponsive even with
# the CPU limit and the reserved cores.
DEFAULT_STARTUP_STAGGER_SECONDS = 0

# The admin user added to every lab config. It exists only in the lab copies,
# so tools on the lab server (ANTA, curl, SSH) log in with it and no
# production login has to be stored there.
LAB_ADMIN_USERNAME = "lab_admin"

# The lab_admin password unless the LAB_ADMIN_PASSWORD environment variable
# gives another. It is the same on every run, so a pipeline can rely on it.
#
# CHANGE THIS BEFORE USING THE SCRIPT ON YOUR OWN LAB. The value below is
# published with the script, so anyone can read it.
DEFAULT_LAB_ADMIN_PASSWORD = "MXjXbTX0dEXALHyIXfUE"

# The environment variable that overrides the password above. An environment
# variable is used, not a command line option, so the password does not show
# in the process list or the shell history.
LAB_ADMIN_PASSWORD_VARIABLE = "LAB_ADMIN_PASSWORD"

# A password may use letters, digits and these punctuation characters.
# Spaces, quotes and the like are refused because the password is written
# into an EOS config line and a shell file.
ALLOWED_PASSWORD_PATTERN = re.compile(r"[A-Za-z0-9_.@%+=:,-]+")

# The file the lab_admin login is written to, in the form ANTA's run script
# reads.
LOGIN_FILE_NAME = "anta.env"

# Sequence number of the ACL entry that lets the lab server in.
LAB_SERVER_ACL_SEQUENCE = 998

# Folder everything is written to: the topology file, the lab copies of the
# configs and the hosts file.
DEFAULT_OUTPUT_DIRECTORY = Path("clab_configs")

# Name of the hosts-format file listing each switch and its management IP.
HOSTS_FILE_NAME = "hosts_clab"

# The file listing the switches in the form the ANTA test tool reads.
ANTA_INVENTORY_FILE_NAME = "anta_inventory.yml"


# --------------------------------------------------------------------------
# Reading the AVD configs
# --------------------------------------------------------------------------

# Read one AVD .cfg file and return the switch hostname plus the description
# of every front-panel port: (hostname, {interface name: description}).
# If the file has no "hostname" line the file name is used instead.
def read_switch_config(config_path):
    hostname = config_path.stem
    description_by_interface = {}
    current_interface_name = None

    for config_line in config_path.read_text(encoding="utf-8", errors="replace").splitlines():
        hostname_match = HOSTNAME_PATTERN.match(config_line)
        if hostname_match:
            hostname = hostname_match.group("hostname")

        # A line with no indentation starts a new top-level block, so we are
        # either entering an Ethernet interface stanza or leaving one.
        if not config_line.startswith((" ", "\t")):
            interface_match = ETHERNET_INTERFACE_PATTERN.match(config_line)
            current_interface_name = (
                interface_match.group("interface_name") if interface_match else None)
            continue

        # An indented line inside an Ethernet stanza: keep its description.
        description_match = DESCRIPTION_PATTERN.match(config_line)
        if current_interface_name and description_match:
            description_by_interface[current_interface_name] = (
                description_match.group("description").strip())

    return hostname, description_by_interface


# --------------------------------------------------------------------------
# Working out the cabling
# --------------------------------------------------------------------------

# Sort key that orders numbers by value instead of alphabetically, so
# Ethernet10 comes after Ethernet9. Keeps the topology file in a stable,
# readable order from one run to the next.
def natural_sort_key(text):
    return [int(piece) if piece.isdigit() else piece.lower()
            for piece in re.split(r"(\d+)", text)]


# Work out which switch and port an interface description points at.
# The description must end with "<known hostname><separator><Ethernet port>".
# Returns (peer hostname, peer interface), or None when the description does
# not name a switch in this fabric (a server port, for example).
def find_peer_in_description(description, known_hostnames):
    description_match = DESCRIPTION_PEER_INTERFACE_PATTERN.match(description)
    if not description_match:
        return None
    text_before_interface = description_match.group("text_before_interface").lower()

    # Try the longest hostnames first so "dc1-leaf1" wins over a shorter
    # "leaf1". Case is ignored because AVD 4.x upper-cases the peer name.
    for hostname in sorted(known_hostnames, key=len, reverse=True):
        if not text_before_interface.endswith(hostname.lower()):
            continue
        # The hostname must not be the tail of a longer word: "leaf1" must
        # not match the end of "l2leaf1".
        text_before_hostname = text_before_interface[:-len(hostname)]
        if text_before_hostname[-1:].isalnum():
            continue
        return hostname, "Ethernet" + description_match.group("port_numbers")
    return None


# Work out every switch-to-switch cable in the fabric. Each cable is a pair of
# ends, and each end is (hostname, interface name). Both switches describe the
# same cable from opposite sides, so the two ends are sorted before storing to
# make sure the cable is only recorded once. A port that appears in two
# different cables is reported in `warnings` and the second cable is skipped.
def discover_links(descriptions_by_hostname, warnings):
    links = set()
    cabled_ports = set()

    for hostname in sorted(descriptions_by_hostname, key=natural_sort_key):
        description_by_interface = descriptions_by_hostname[hostname]
        for interface_name in sorted(description_by_interface, key=natural_sort_key):
            local_port = (hostname, interface_name)
            peer_port = find_peer_in_description(
                description_by_interface[interface_name], descriptions_by_hostname)
            if peer_port is None or peer_port[0] == hostname:
                continue

            link = tuple(sorted(
                [local_port, peer_port],
                key=lambda port: natural_sort_key(port[0]) + natural_sort_key(port[1])))
            if link in links:
                continue  # already recorded from the other switch's side
            if local_port in cabled_ports or peer_port in cabled_ports:
                warnings.append(
                    f"{hostname} {interface_name} points at {peer_port[0]} {peer_port[1]}, "
                    f"but one of those ports is already cabled elsewhere; skipped")
                continue
            links.add(link)
            cabled_ports.update(link)

    return sorted(links, key=lambda link: [natural_sort_key(text) for port in link for text in port])


# --------------------------------------------------------------------------
# Building the lab copy of a switch config
# --------------------------------------------------------------------------

# True when a config line starts a new top-level block (it is not indented).
def is_top_level_line(config_line):
    return not config_line.startswith((" ", "\t"))


# Take the text of an AVD config and return the lab version of it, plus the
# names of any management ACLs that were not found:
#   (lab config text, [missing ACL names])
#
#   management_address: this switch's lab address with its prefix length,
#     e.g. IPv4Interface("172.20.20.2/24")
#   lab_server_ip: the lab server's address on the management network
#
# Eight changes are made:
#   1. ACL_SSH and ACL_HTTPS each get an entry 998 permitting the lab server,
#      so SSH and eAPI work from it. An existing entry 998 is replaced.
#   2. "vrf instance MGMT" is added if the config does not define it.
#   3. "interface Management0" is added in VRF MGMT with the lab address,
#      replacing any Management0 stanza already there. Other management
#      ports (Management1 and so on) are left exactly as they are.
#   4. The CLI prompt is set to LAB_<hostname>, replacing any "prompt" line
#      already there. The hostname itself is not changed.
#   5. "no shutdown" under "daemon TerminAttr" becomes "shutdown", so the
#      daemon does not run in the lab.
#   6. Every "snmp-server" line is removed, so SNMP is not configured.
#   7. eAPI is switched on over HTTPS in VRF MGMT. The lines are added at the
#      end of the config, where EOS merges them into any "management api
#      http-commands" section already there, so settings AVD wrote in it
#      (such as the ACL) are kept.
#   8. An SSL profile on eAPI's "protocol https" line is removed, because the
#      profile's certificate files are not present in the lab.
#   9. A lab-only admin user, lab_admin, is added with the given password.
#      The password is written in clear text ("secret 0"), which EOS hashes
#      when it loads the config; it is a lab-only login and the same password
#      is in the anta.env file next to the configs. The users already in the
#      config are left as they are.
def build_lab_config(config_text, management_address, lab_server_ip, lab_admin_password):
    lab_lines = []
    acl_names_found = set()
    vrf_is_defined = False
    current_acl_is_standard = None       # None when not inside one of the ACLs
    inside_old_lab_interface = False
    inside_shutdown_daemon = False
    inside_eapi_stanza = False
    just_removed_snmp_line = False
    acl_entry_prefix = re.compile(rf"^\s+{LAB_SERVER_ACL_SEQUENCE}\s")

    # The ACL entry for the lab server, in the syntax the ACL type needs.
    def lab_server_acl_entry(acl_is_standard):
        if acl_is_standard:
            return f"   {LAB_SERVER_ACL_SEQUENCE} permit host {lab_server_ip}"
        return f"   {LAB_SERVER_ACL_SEQUENCE} permit ip host {lab_server_ip} any"

    for config_line in config_text.splitlines():
        if is_top_level_line(config_line):
            # Leaving one of the ACLs: its new entry goes in as the last line.
            if current_acl_is_standard is not None:
                lab_lines.append(lab_server_acl_entry(current_acl_is_standard))
                current_acl_is_standard = None

            acl_match = MANAGEMENT_ACL_PATTERN.match(config_line)
            if acl_match:
                acl_names_found.add(acl_match.group("acl_name"))
                current_acl_is_standard = bool(acl_match.group("standard"))
            if config_line.strip() == f"vrf instance {LAB_MANAGEMENT_VRF}":
                vrf_is_defined = True
            inside_old_lab_interface = (
                config_line.strip() == f"interface {LAB_MANAGEMENT_INTERFACE}")
            inside_shutdown_daemon = (
                config_line.strip() == LAB_SHUTDOWN_DAEMON_STANZA)
            inside_eapi_stanza = config_line.strip() == EAPI_STANZA
            if inside_old_lab_interface:
                continue                 # dropped; a fresh stanza is added below
            if config_line.startswith("prompt "):
                continue                 # dropped; the lab prompt is added below
            if config_line.startswith(f"username {LAB_ADMIN_USERNAME} "):
                continue                 # dropped; the lab user is added below
            if config_line.startswith(SNMP_LINE_PREFIXES):
                just_removed_snmp_line = True
                continue                 # dropped; the lab has no SNMP
            # Removing the SNMP lines leaves the "!" separator that followed
            # them next to the one before them; keep only one.
            if just_removed_snmp_line:
                just_removed_snmp_line = False
                if config_line.strip() == "!" and lab_lines and lab_lines[-1].strip() == "!":
                    continue
        else:
            if inside_old_lab_interface:
                continue
            # An entry already using our sequence number is replaced.
            if current_acl_is_standard is not None and acl_entry_prefix.match(config_line):
                continue
            # The daemon is left configured but switched off.
            if inside_shutdown_daemon and config_line.strip() == "no shutdown":
                config_line = config_line.replace("no shutdown", "shutdown")
            # eAPI keeps HTTPS but loses the SSL profile it cannot load.
            if inside_eapi_stanza:
                ssl_profile_match = EAPI_SSL_PROFILE_LINE_PATTERN.match(config_line)
                if ssl_profile_match:
                    config_line = f"{ssl_profile_match.group('indent')}protocol https"
        lab_lines.append(config_line)

    # The config ended while still inside one of the ACLs.
    if current_acl_is_standard is not None:
        lab_lines.append(lab_server_acl_entry(current_acl_is_standard))

    # The prompt and the management stanza go at the very end of the config,
    # just before the closing "end" line, so the VRF the stanza uses is always
    # defined first.
    management_lines = [
        f"prompt {LAB_PROMPT}",
        "!",
        f"username {LAB_ADMIN_USERNAME} privilege 15 role network-admin "
        f"secret 0 {lab_admin_password}",
        "!",
    ]
    if not vrf_is_defined:
        management_lines += [f"vrf instance {LAB_MANAGEMENT_VRF}", "!"]
    management_lines += [
        f"interface {LAB_MANAGEMENT_INTERFACE}",
        "   description CONTAINERLAB_MANAGEMENT",
        f"   vrf {LAB_MANAGEMENT_VRF}",
        f"   ip address {management_address}",
        # EOS interfaces are enabled unless told otherwise, so this is the
        # default; it is stated so the port is certain to come up.
        "   no shutdown",
        "!",
        # eAPI, the HTTPS interface ANTA and Ansible use, has to be enabled in
        # the same VRF as the management port or it refuses connections.
        "management api http-commands",
        "   protocol https",
        "   no shutdown",
        "   !",
        f"   vrf {LAB_MANAGEMENT_VRF}",
        "      no shutdown",
        "!",
    ]
    end_line_positions = [
        position for position, lab_line in enumerate(lab_lines) if lab_line.strip() == "end"]
    if end_line_positions:
        insert_position = end_line_positions[-1]
        lab_lines[insert_position:insert_position] = management_lines
    else:
        lab_lines += ["!"] + management_lines + ["end"]

    missing_acl_names = sorted({"ACL_SSH", "ACL_HTTPS"} - acl_names_found)
    return "\n".join(lab_lines) + "\n", missing_acl_names


# Build the text of the hosts_clab file: one "address  hostname" line per
# switch, in the same format as /etc/hosts.
def render_hosts_file(lab_name, management_ip_by_hostname):
    hosts_lines = [
        "# Generated by avd_to_containerlab.py - do not edit, regenerate instead.",
        f'# Management addresses of the switches in containerlab lab "{lab_name}".',
    ]
    for hostname, management_ip in management_ip_by_hostname.items():
        hosts_lines.append(f"{str(management_ip):<15} {hostname}")
    return "\n".join(hosts_lines) + "\n"


# Build the text of the ANTA inventory file: the lab management address and
# the name of each switch, so ANTA on the lab server knows where to connect.
# The name is the switch's hostname, which is what "anta nrfu --device" and
# the per-switch catalog file names use.
def render_anta_inventory(lab_name, management_ip_by_hostname):
    inventory_lines = [
        "# Generated by avd_to_containerlab.py - do not edit, regenerate instead.",
        f'# The switches in containerlab lab "{lab_name}", for ANTA.',
        "anta_inventory:",
        "  hosts:",
    ]
    for hostname, management_ip in management_ip_by_hostname.items():
        inventory_lines += [
            f'    - host: "{management_ip}"',
            f'      name: "{hostname}"',
        ]
    return "\n".join(inventory_lines) + "\n"


# --------------------------------------------------------------------------
# Writing the containerlab topology
# --------------------------------------------------------------------------

# Translate an EOS port name into the Linux interface name containerlab
# creates inside the cEOS container: Ethernet1 -> eth1, Ethernet3/1 -> eth3_1.
# cEOS turns the underscore back into a slash when it boots.
def eos_interface_to_container_interface(eos_interface_name):
    return eos_interface_name.replace("Ethernet", "eth").replace("/", "_")


# Build the text of the containerlab topology file: one cEOS node per switch
# and one link per cable. The YAML is written by hand so the script needs no
# third-party packages.
#   nodes: a list of (hostname, startup-config path, mgmt-ipv4)
#   management_subnet: the management range, stated in a comment at the top
#   management_network: Docker network name, or None for containerlab's own
#   write_management_block: False leaves the mgmt block out, so containerlab
#     uses its default network; True writes one (a non-default range or name
#     was asked for on the command line).
#
#   cpu_set: the server cores the switches may run on, e.g. "4-47", or None
#     to let them use every core
#   cpu_limit: the most CPU one switch may use, in cores, e.g. 2; None or 0
#     for no limit
#   startup_stagger_seconds: how long after one switch starts the next one is
#     started, in the order of nodes; 0 starts them all at once
def render_topology_yaml(lab_name, ceos_image, nodes, links, management_subnet,
                         management_network, write_management_block,
                         cpu_set=None, cpu_limit=None, startup_stagger_seconds=0):
    lab_server_ip = next(management_subnet.hosts())
    range_description = "set below" if write_management_block else "containerlab default"
    yaml_lines = [
        "# Generated by avd_to_containerlab.py - do not edit, regenerate instead.",
        f"# Management range: {management_subnet} ({range_description}). "
        f"The lab server is {lab_server_ip}.",
        f'name: "{lab_name}"',
        "",
    ]
    if write_management_block:
        yaml_lines.append("mgmt:")
        if management_network:
            yaml_lines.append(f'  network: "{management_network}"')
        yaml_lines += [f'  ipv4-subnet: "{management_subnet}"', ""]
    yaml_lines += [
        "topology:",
        "  kinds:",
        "    ceos:",
        f'      image: "{ceos_image}"',
    ]
    # Both settings apply to every cEOS node. They stop the switches, which
    # all boot at once, from taking every core and making the server
    # unresponsive.
    if cpu_set:
        yaml_lines.append(f'      cpu-set: "{cpu_set}"')
    if cpu_limit:
        yaml_lines.append(f"      cpu: {cpu_limit:g}")
    yaml_lines += ["", "  nodes:"]
    for node_number, (hostname, startup_config, management_ipv4) in enumerate(nodes):
        yaml_lines += [
            f'    "{hostname}":',
            "      kind: ceos",
            f'      startup-config: "{startup_config}"',
            f'      mgmt-ipv4: "{management_ipv4}"',
        ]
        # containerlab waits this many seconds before it starts the node. The
        # first switch has no delay, and each one after it waits one stagger
        # longer than the one before.
        startup_delay_seconds = node_number * startup_stagger_seconds
        if startup_delay_seconds:
            yaml_lines.append(f"      startup-delay: {startup_delay_seconds}")

    yaml_lines += ["", "  links:" if links else "  links: []"]
    for (first_hostname, first_interface), (second_hostname, second_interface) in links:
        yaml_lines.append(
            f'    - endpoints: ["{first_hostname}:'
            f'{eos_interface_to_container_interface(first_interface)}", '
            f'"{second_hostname}:{eos_interface_to_container_interface(second_interface)}"]')
    return "\n".join(yaml_lines) + "\n"


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

# Check a --cpu-set value: a comma-separated list of core numbers and ranges,
# such as "4-47" or "0,2,8-15", or the word "all" for no restriction. Returns
# the list (None for "all"), or raises the error argparse turns into a usage
# message.
def cpu_set_argument(text):
    if text == CPU_SET_ALL_CORES:
        return None
    if not re.fullmatch(r"\d+(-\d+)?(,\d+(-\d+)?)*", text):
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a list of cores; use a form such as 4-47 or 0,2,8-15, "
            f"or {CPU_SET_ALL_CORES} for every core")
    return text


# Check a --cpu-limit value: a number of cores such as 2 or 1.5, or 0 for no
# limit.
def cpu_limit_argument(text):
    try:
        cpu_limit = float(text)
    except ValueError:
        cpu_limit = -1
    if cpu_limit < 0:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a number of cores; use a form such as 2 or 1.5, or 0 for no limit")
    return cpu_limit


# Work out the lab_admin password: the one in the LAB_ADMIN_PASSWORD
# environment variable when it is set, otherwise the default at the top of
# this file. Returns (password, True if it is the default). Raises ValueError
# when the password cannot be written safely into the lab files.
def choose_lab_admin_password():
    password_from_environment = os.environ.get(LAB_ADMIN_PASSWORD_VARIABLE)
    if password_from_environment is None:
        lab_admin_password, password_source = (
            DEFAULT_LAB_ADMIN_PASSWORD, "DEFAULT_LAB_ADMIN_PASSWORD in the script")
    else:
        lab_admin_password, password_source = (
            password_from_environment, f"the {LAB_ADMIN_PASSWORD_VARIABLE} environment variable")
    if not ALLOWED_PASSWORD_PATTERN.fullmatch(lab_admin_password):
        raise ValueError(
            f"the password in {password_source} is empty or has a character that is not "
            f"allowed; use letters, digits and _ . @ % + = : , - only")
    return lab_admin_password, password_from_environment is None


# Write the lab_admin login to a file only the owner can read, in the form
# run_anta.sh loads. An existing file is replaced, because a file left by an
# earlier run holds a password the new configs no longer use.
def write_login_file(login_path, lab_admin_password):
    login_path.unlink(missing_ok=True)
    file_descriptor = os.open(login_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(file_descriptor, "w", encoding="utf-8") as login_file:
        login_file.write(
            "# Generated by avd_to_containerlab.py - the lab-only login in the lab configs.\n"
            f"ANTA_USERNAME={LAB_ADMIN_USERNAME}\n"
            f"ANTA_PASSWORD='{lab_admin_password}'\n")


# Check a --startup-stagger value: a whole number of seconds, or 0 to start
# every switch at once.
def startup_stagger_argument(text):
    if not text.isdigit():
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a whole number of seconds; use a form such as 15, "
            f"or 0 to start every switch at once")
    return int(text)


# Describe a number of seconds the way a person would say it: "45s", "4m 45s",
# "1h 2m".
def describe_duration(total_seconds):
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s" if seconds else f"{minutes}m"
    return f"{seconds}s"


# Read the configs, work out the cabling, write the lab configs, the topology
# file and the hosts file, and print a short summary. Returns the process exit code (0 = success).
def main():
    argument_parser = argparse.ArgumentParser(
        description="Generate a containerlab cEOS topology from Arista AVD switch configs.")
    argument_parser.add_argument(
        "--configs-directory", type=Path, default=Path("."),
        help="directory of AVD generated .cfg files (default: the current directory)")
    argument_parser.add_argument(
        "--lab-name", default="fabric-lab",
        help="containerlab lab name (default: fabric-lab)")
    argument_parser.add_argument(
        "--ceos-image", default="ceos:latest",
        help="cEOS container image as imported into docker/podman (default: ceos:latest)")
    argument_parser.add_argument(
        "--output-directory", type=Path, default=DEFAULT_OUTPUT_DIRECTORY,
        help=f"folder to write <lab-name>.clab.yml, the lab configs, "
             f"{HOSTS_FILE_NAME} and the other lab files into "
             f"(default: ./{DEFAULT_OUTPUT_DIRECTORY})")
    argument_parser.add_argument(
        "--mgmt-subnet", type=ipaddress.IPv4Network,
        help=f"management range to give the switches addresses from "
             f"(default: {DEFAULT_MANAGEMENT_SUBNET}, the containerlab default; "
             f"any other value adds a mgmt block to the topology)")
    argument_parser.add_argument(
        "--mgmt-network",
        help="Docker network name for the lab management network "
             "(default: not set, containerlab uses its own; setting it adds a "
             "mgmt block to the topology)")
    argument_parser.add_argument(
        "--cpu-set", type=cpu_set_argument, default=DEFAULT_CPU_SET,
        help=f"lab server cores the switches may run on; the cores left out "
             f"stay free for the server itself. Use {CPU_SET_ALL_CORES} for "
             f"every core. Keep core 0 in the list: cEOS lost its management "
             f"address without it (default: {DEFAULT_CPU_SET}, which reserves "
             f"cores 46 and 47 on a 48-core server; change it if the lab "
             f"server has a different number of cores)")
    argument_parser.add_argument(
        "--cpu-limit", type=cpu_limit_argument, default=DEFAULT_CPU_LIMIT,
        help=f"most CPU one switch may use, in cores; 0 means no limit "
             f"(default: {DEFAULT_CPU_LIMIT})")
    argument_parser.add_argument(
        "--startup-stagger", type=startup_stagger_argument,
        default=DEFAULT_STARTUP_STAGGER_SECONDS, metavar="SECONDS",
        help=f"seconds between one switch starting and the next, so they do "
             f"not all boot at once, such as 15; 0 starts them all together "
             f"(default: {DEFAULT_STARTUP_STAGGER_SECONDS})")
    arguments = argument_parser.parse_args()
    output_directory = arguments.output_directory
    topology_path = output_directory / f"{arguments.lab_name}.clab.yml"

    # Step 1: read every .cfg file in the configs directory.
    descriptions_by_hostname = {}
    config_path_by_hostname = {}
    for config_path in sorted(arguments.configs_directory.glob("*.cfg")):
        hostname, description_by_interface = read_switch_config(config_path)
        if hostname in descriptions_by_hostname:
            print(f"error: more than one config has hostname {hostname!r}", file=sys.stderr)
            return 1
        descriptions_by_hostname[hostname] = description_by_interface
        config_path_by_hostname[hostname] = config_path
    if not descriptions_by_hostname:
        print(f"error: no .cfg files found in {arguments.configs_directory}", file=sys.stderr)
        return 1

    # Step 2: work out the cabling between the switches.
    warnings = []
    links = discover_links(descriptions_by_hostname, warnings)

    # Step 3: give every switch a management address. The lab server has the
    # first address in the range, so the switches take the ones after it, in
    # hostname order (the same switch gets the same address on every run
    # unless switches are added or removed).
    hostnames = sorted(descriptions_by_hostname, key=natural_sort_key)
    management_subnet = arguments.mgmt_subnet or DEFAULT_MANAGEMENT_SUBNET
    available_addresses = list(management_subnet.hosts())
    if len(hostnames) > len(available_addresses) - 1:
        print(f"error: {management_subnet} has room for {max(len(available_addresses) - 1, 0)} "
              f"switches but there are {len(hostnames)}; use a larger --mgmt-subnet",
              file=sys.stderr)
        return 1
    lab_server_ip = available_addresses[0]
    management_ip_by_hostname = dict(zip(hostnames, available_addresses[1:]))

    # Step 4: write the lab copy of each config into the output folder. The
    # AVD configs themselves are not touched, so the output folder must not be
    # the folder they are read from.
    if output_directory.resolve() == arguments.configs_directory.resolve():
        print(f"error: the output folder {output_directory} is the folder the AVD configs are "
              f"read from, and they would be overwritten; choose a different "
              f"--output-directory", file=sys.stderr)
        return 1
    try:
        lab_admin_password, password_is_default = choose_lab_admin_password()
    except ValueError as password_error:
        print(f"error: {password_error}", file=sys.stderr)
        return 1
    output_directory.mkdir(parents=True, exist_ok=True)
    nodes = []
    hostnames_missing_acl = {}
    for hostname in hostnames:
        config_path = config_path_by_hostname[hostname]
        management_address = ipaddress.IPv4Interface(
            f"{management_ip_by_hostname[hostname]}/{management_subnet.prefixlen}")
        lab_config_text, missing_acl_names = build_lab_config(
            config_path.read_text(encoding="utf-8", errors="replace"),
            management_address, lab_server_ip, lab_admin_password)
        (output_directory / config_path.name).write_text(lab_config_text, encoding="utf-8")
        for acl_name in missing_acl_names:
            hostnames_missing_acl.setdefault(acl_name, []).append(hostname)
        # containerlab resolves startup-config relative to the topology file,
        # which is in the same folder, so the file name alone is enough.
        nodes.append((hostname, config_path.name, management_ip_by_hostname[hostname]))
    for acl_name, hostnames_without_it in sorted(hostnames_missing_acl.items()):
        warnings.append(f"{acl_name} not found, so no lab server entry was added, in: "
                        + ", ".join(hostnames_without_it))

    # Step 5: write the containerlab topology file and the hosts file. A mgmt
    # block is only needed when the range or network name is not the default.
    write_management_block = bool(arguments.mgmt_subnet or arguments.mgmt_network)
    topology_path.write_text(
        render_topology_yaml(arguments.lab_name, arguments.ceos_image, nodes, links,
                             management_subnet, arguments.mgmt_network, write_management_block,
                             cpu_set=arguments.cpu_set, cpu_limit=arguments.cpu_limit,
                             startup_stagger_seconds=arguments.startup_stagger),
        encoding="utf-8")
    hosts_path = output_directory / HOSTS_FILE_NAME
    hosts_path.write_text(
        render_hosts_file(arguments.lab_name, management_ip_by_hostname), encoding="utf-8")
    anta_inventory_path = output_directory / ANTA_INVENTORY_FILE_NAME
    anta_inventory_path.write_text(
        render_anta_inventory(arguments.lab_name, management_ip_by_hostname), encoding="utf-8")
    login_path = output_directory / LOGIN_FILE_NAME
    write_login_file(login_path, lab_admin_password)

    # Step 6: summarise. A switch with no links at all is worth a look, as it
    # usually means its descriptions were not in a recognised format.
    print(f"switches : {len(hostnames)}")
    print(f"links    : {len(links)}")
    print(f"mgmt     : {management_subnet}, lab server {lab_server_ip}, switches "
          f"{management_ip_by_hostname[hostnames[0]]} - {management_ip_by_hostname[hostnames[-1]]}")
    # State the CPU settings written to the topology file, and the option
    # that changes each, so a default that does not suit the lab server is
    # noticed here and not when the deploy fails.
    if arguments.cpu_set:
        print(f"cores    : switches run on lab server cores {arguments.cpu_set} "
              f"(change with --cpu-set)")
    else:
        print("cores    : switches run on every lab server core (change with --cpu-set)")
    if arguments.cpu_limit:
        print(f"cpu limit: each switch may use at most {arguments.cpu_limit:g} cores "
              f"(change with --cpu-limit)")
    else:
        print("cpu limit: none, each switch may use as much CPU as it wants "
              "(change with --cpu-limit)")
    # The deploy takes at least as long as the last switch's delay, so state
    # it: with many switches it is the largest part of the deploy time.
    last_startup_delay_seconds = (len(hostnames) - 1) * arguments.startup_stagger
    if last_startup_delay_seconds:
        print(f"stagger  : switches start {arguments.startup_stagger} seconds apart, the last "
              f"one {describe_duration(last_startup_delay_seconds)} after the first "
              f"(change with --startup-stagger)")
    elif arguments.startup_stagger:
        print("stagger  : only one switch, so nothing to stagger")
    else:
        print("stagger  : none, every switch starts at once (change with --startup-stagger)")
    password_source = ("the default password in the script" if password_is_default
                       else f"the password from {LAB_ADMIN_PASSWORD_VARIABLE}")
    print(f"lab login: user {LAB_ADMIN_USERNAME} added to every switch with {password_source}, "
          f"written to {login_path}")
    print(f"configs  : {output_directory}/*.cfg")
    print(f"hosts    : {hosts_path}")
    print(f"anta     : {anta_inventory_path}")
    print(f"topology : {topology_path}")
    linked_hostnames = {port[0] for link in links for port in link}
    for hostname in hostnames:
        if hostname not in linked_hostnames:
            warnings.append(f"{hostname} has no links to any other switch")
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return 0


# Only run when executed as a script, not when imported.
if __name__ == "__main__":
    sys.exit(main())
