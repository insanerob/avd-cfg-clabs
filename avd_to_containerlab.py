#!/usr/bin/env python3
"""Build a containerlab (cEOS) topology from Arista AVD generated switch configs.

Reads the <hostname>.cfg files AVD produces, works out which switch ports are
cabled to which, and writes a containerlab topology file with one cEOS node
per switch and one link per cable. Each node is pointed at its own .cfg file
as its startup-config, and is given the management IP address found in that
config (mgmt-ipv4), so the lab boots with the AVD configs already applied.

Run it from the folder that holds the configs so the topology file is written
next to them; containerlab resolves startup-config paths relative to the
topology file.

Cabling is taken from the interface descriptions AVD generates, which name the
peer switch and peer port, for example:
    P2P_LINK_TO_DC1-SPINE1_Ethernet1      MLAG_PEER_dc1-leaf1b_Ethernet3
    P2P_dc1-spine1_Ethernet1              MLAG_dc1-leaf1b_Ethernet3

Only the Python standard library is used.

Example:
    cd intended/configs
    avd_to_containerlab.py --lab-name fabric-lab --ceos-image ceos:4.32.2F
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

#   interface Management1      interface Management0
MANAGEMENT_INTERFACE_PATTERN = re.compile(r"^interface (?P<interface_name>Management\d+(?:/\d+)*)$")

#      ip address 172.16.1.11/24
# The primary address only: "ip address ... secondary" does not match.
IPV4_ADDRESS_PATTERN = re.compile(r"^\s+ip address (?P<address>\d+\.\d+\.\d+\.\d+/\d+)\s*$")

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
# Reading the AVD configs
# --------------------------------------------------------------------------

# Read one AVD .cfg file and return three things:
#   - the switch hostname (the file name is used if there is no "hostname" line)
#   - the description of every front-panel port: {interface name: description}
#   - the management port and its address: (interface name, IPv4Interface),
#     or None when no Management interface has an IPv4 address. If there are
#     several, the first one in the file wins.
def read_switch_config(config_path):
    hostname = config_path.stem
    description_by_interface = {}
    management = None
    current_interface_name = None
    current_management_name = None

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
            management_match = MANAGEMENT_INTERFACE_PATTERN.match(config_line)
            current_management_name = (
                management_match.group("interface_name") if management_match else None)
            continue

        # An indented line inside a Management stanza: keep its IP address.
        address_match = IPV4_ADDRESS_PATTERN.match(config_line)
        if current_management_name and address_match and management is None:
            try:
                management = (current_management_name,
                              ipaddress.IPv4Interface(address_match.group("address")))
            except ValueError:
                pass  # not a valid address; treat as if it was not there

        # An indented line inside an Ethernet stanza: keep its description.
        description_match = DESCRIPTION_PATTERN.match(config_line)
        if current_interface_name and description_match:
            description_by_interface[current_interface_name] = (
                description_match.group("description").strip())

    return hostname, description_by_interface, management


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
#   nodes: a list of (hostname, startup-config path, mgmt-ipv4 or None)
#   management_subnet: the subnet the mgmt-ipv4 addresses live in, or None.
#     containerlab only accepts a mgmt-ipv4 that is inside its management
#     network, so that network is defined here to match the switch configs.
def render_topology_yaml(lab_name, ceos_image, nodes, links, management_subnet):
    yaml_lines = [
        "# Generated by avd_to_containerlab.py - do not edit, regenerate instead.",
        f'name: "{lab_name}"',
        "",
    ]
    if management_subnet is not None:
        yaml_lines += [
            "mgmt:",
            f'  network: "{lab_name}-mgmt"',
            f'  ipv4-subnet: "{management_subnet}"',
            "",
        ]
    yaml_lines += [
        "topology:",
        "  kinds:",
        "    ceos:",
        f'      image: "{ceos_image}"',
        "",
        "  nodes:",
    ]
    for hostname, startup_config, management_ipv4 in nodes:
        yaml_lines += [
            f'    "{hostname}":',
            "      kind: ceos",
            f'      startup-config: "{startup_config}"',
        ]
        if management_ipv4 is not None:
            yaml_lines.append(f'      mgmt-ipv4: "{management_ipv4}"')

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

# Read the configs, work out the cabling, write the topology file and print a
# short summary. Returns the process exit code (0 = success).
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
        "--topology-file", type=Path,
        help="where to write the topology (default: ./<lab-name>.clab.yml)")
    arguments = argument_parser.parse_args()
    topology_path = arguments.topology_file or Path(f"{arguments.lab_name}.clab.yml")

    # Step 1: read every .cfg file in the configs directory.
    descriptions_by_hostname = {}
    config_path_by_hostname = {}
    management_by_hostname = {}
    for config_path in sorted(arguments.configs_directory.glob("*.cfg")):
        hostname, description_by_interface, management = read_switch_config(config_path)
        if hostname in descriptions_by_hostname:
            print(f"error: more than one config has hostname {hostname!r}", file=sys.stderr)
            return 1
        descriptions_by_hostname[hostname] = description_by_interface
        config_path_by_hostname[hostname] = config_path
        management_by_hostname[hostname] = management
    if not descriptions_by_hostname:
        print(f"error: no .cfg files found in {arguments.configs_directory}", file=sys.stderr)
        return 1

    # Step 2: work out the cabling between the switches.
    warnings = []
    links = discover_links(descriptions_by_hostname, warnings)

    # Step 3: work out the management network. Every switch keeps the
    # management IP from its config, whatever subnet it is in. containerlab
    # puts all nodes on one management network and only accepts a mgmt-ipv4
    # inside it, so that network is made just wide enough to hold them all:
    # start from one switch's subnet and widen it until every IP fits.
    hostnames = sorted(descriptions_by_hostname, key=natural_sort_key)
    management_addresses = [
        management[1] for management in management_by_hostname.values() if management is not None]
    management_subnet = management_addresses[0].network if management_addresses else None
    while management_subnet is not None and not all(
            address.ip in management_subnet for address in management_addresses):
        management_subnet = management_subnet.supernet()

    # containerlab resolves startup-config relative to the topology file, so
    # write each config path relative to the folder the topology goes in.
    topology_directory = topology_path.resolve().parent
    nodes = []
    hostname_by_management_ip = {}
    for hostname in hostnames:
        startup_config = Path(os.path.relpath(
            config_path_by_hostname[hostname].resolve(), topology_directory)).as_posix()
        management_ipv4 = None
        management = management_by_hostname[hostname]
        if management is None:
            warnings.append(f"{hostname} has no Management interface IP address; "
                            f"containerlab will pick its management IP")
        elif management[1].ip in hostname_by_management_ip:
            warnings.append(f"{hostname} management IP {management[1].ip} is already used by "
                            f"{hostname_by_management_ip[management[1].ip]}; "
                            f"containerlab will pick its management IP")
        else:
            management_interface_name, management_address = management
            management_ipv4 = management_address.ip
            hostname_by_management_ip[management_ipv4] = hostname
            # The first address in the subnet is taken by the container
            # bridge on the lab host, so a switch cannot have it as well.
            if management_ipv4 == next(management_subnet.hosts(), None):
                warnings.append(f"{hostname} management IP {management_ipv4} is the first address "
                                f"in {management_subnet}, which containerlab gives to the lab host")
            # cEOS in containerlab calls its management port Management0.
            if management_interface_name != "Management0":
                warnings.append(f"{hostname} config uses {management_interface_name}, but cEOS in "
                                f"containerlab has Management0; check management access")
        nodes.append((hostname, startup_config, management_ipv4))

    # Management IPs from unrelated ranges need a very wide network to hold
    # them, which the container runtime may refuse or which may swallow
    # addresses the lab host needs to reach for real.
    if management_subnet is not None and management_subnet.prefixlen < 16:
        warnings.append(f"the management IPs are far apart, so the lab management network is "
                        f"{management_subnet}; check that is acceptable on the lab host")

    # Step 4: write the containerlab topology file.
    topology_path.write_text(
        render_topology_yaml(arguments.lab_name, arguments.ceos_image, nodes, links,
                             management_subnet if hostname_by_management_ip else None),
        encoding="utf-8")

    # Step 5: summarise. A switch with no links at all is worth a look, as it
    # usually means its descriptions were not in a recognised format.
    print(f"switches : {len(hostnames)}")
    print(f"links    : {len(links)}")
    print(f"mgmt IPs : {len(hostname_by_management_ip)}"
          + (f" in {management_subnet}" if hostname_by_management_ip else ""))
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
