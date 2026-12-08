"""
crud_operations.py
------------------
All network logic for the automation tool: inventory loading, the Netmiko
connection manager, and the Create / Read / Update / Delete operations.

Every operation has the signature   func(conn, *args) -> str
and returns text that main.py prints to the user.

Rules from the project guidelines that are enforced here:
  * Credentials come from devices.yaml (nothing is hardcoded).
  * Connection errors are caught (timeout / authentication) and never crash the script.
  * Every Create, Update and Delete saves the config (save_config -> write memory).
  * Every Create, Update and Delete runs a show command afterwards to verify the change.
"""

import os
import re
import time
from datetime import datetime

import yaml
from netmiko import ConnectHandler
from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException, ReadTimeout

BACKUP_DIR = "backups"


class OperationError(Exception):
    """Raised when a device rejects a command or a safety check fails."""


# ---------------------------------------------------------------------------
# Inventory + connection manager
# ---------------------------------------------------------------------------
def load_inventory(path="devices.yaml"):
    """Read the device list from YAML. Accepts {'devices': [...]} or a bare list."""
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    devices = data.get("devices") if isinstance(data, dict) else data
    if not devices:
        raise ValueError("devices.yaml contains no devices.")

    required = ("name", "device_type", "host", "username", "password")
    for dev in devices:
        missing = [key for key in required if key not in dev]
        if missing:
            raise ValueError(f"Device entry {dev} is missing: {', '.join(missing)}")
    return devices


def connect(device):
    """Open an SSH session using the parameters stored in devices.yaml."""
    # 'name' and 'slow' are our own keys, not Netmiko parameters
    params = {key: value for key, value in device.items() if key not in ("name", "slow")}
    params.setdefault("conn_timeout", 20)
    conn = ConnectHandler(**params)
    if device.get("secret"):
        conn.enable()
    conn.label = device["name"]  # used for backup file names
    conn.slow = bool(device.get("slow", False))  # slow emulated node (see _push)
    return conn


def run_on_device(device, func, *args):
    """
    Connect to one device, run func(conn, *args), always disconnect.
    Returns {'name', 'ok', 'output'} and NEVER raises, so one bad device
    cannot stop the others.
    """
    name = device["name"]
    conn = None
    try:
        conn = connect(device)
        return {"name": name, "ok": True, "output": func(conn, *args)}
    except NetmikoTimeoutException:
        return _failed(name, f"Connection to {device['host']} timed out (device down or unreachable).")
    except NetmikoAuthenticationException:
        return _failed(name, "Authentication failed (check username / password / secret in devices.yaml).")
    except ReadTimeout:
        step = getattr(conn, "last_command", "logging in")
        if step.startswith("show"):
            note = "No change was made (this was a read-only command)."
        else:
            note = (
                "The change may have been applied but not saved. Check the device console "
                "(show running-config) and run 'write memory' if needed."
            )
        return _failed(name, f"The device stopped responding while running: {step}\n{note}")
    except OperationError as err:
        return _failed(name, str(err))
    except Exception as err:  # unexpected - still must not crash the tool
        return _failed(name, f"{type(err).__name__}: {err}")
    finally:
        if conn is not None:
            try:
                conn.disconnect()
            except Exception:
                pass


def _failed(name, message):
    return {"name": name, "ok": False, "output": message}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _show(conn, command, timeout=60):
    """Run a show command with a generous timeout and remember what we ran."""
    conn.last_command = command
    return conn.send_command(command, read_timeout=timeout)


def _save(conn):
    """
    Save to startup-config with 'write memory'. Uses send_command_timing so we
    do not depend on prompt matching, which is what stalls on slow switches.
    """
    conn.last_command = "write memory"
    out = conn.send_command_timing("write memory", read_timeout=90)
    if "confirm" in out.lower() or "destination filename" in out.lower():
        out += conn.send_command_timing("\n", read_timeout=90)
    return out


def _push(conn, commands):
    """Send config commands with send_config_set() and raise if IOS reports an error."""
    conn.last_command = "configuration commands"
    # Slow devices lose Netmiko's per-command echo check, so for those we send the
    # whole block at once (cmd_verify=False). Errors still appear in the output.
    out = conn.send_config_set(commands, read_timeout=90, cmd_verify=not getattr(conn, "slow", False))
    # IOS errors look like "% Invalid input detected ..." (percent + space).
    # Syslog lines such as "%LINK-5-CHANGED" have no space, so they are ignored.
    errors = [line.strip() for line in out.splitlines() if re.match(r"^%\s", line.strip())]
    if errors:
        raise OperationError("Device rejected the change: " + " | ".join(errors))


def _apply(conn, commands, verify_cmd, settle=0):
    """Push config -> save to startup-config -> run a show command to verify."""
    _push(conn, commands)
    _save(conn)  # write memory, so the change survives a reload
    if settle:
        time.sleep(settle)
    shown = _show(conn, verify_cmd).strip()
    return (
        "Change applied and saved to startup-config.\n"
        f"Verification  >  {verify_cmd}\n"
        f"{shown or '(no matching entries)'}"
    )


def _loopback_exists(conn, number):
    out = _show(conn, "show ip interface brief")
    return any(line.startswith(f"Loopback{number} ") for line in out.splitlines())


def _existing_users(conn):
    out = _show(conn, "show running-config | include ^username")
    users = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "username":
            users.append(parts[1])
    return users


def _guard_management_interface(conn, interface, action):
    """Refuse to touch the interface our own SSH session is using."""
    out = _show(conn, f"show ip interface {interface}")
    if f"Internet address is {conn.host}/" in out:
        raise OperationError(
            f"{interface} carries the management IP {conn.host}. "
            f"Blocked: {action} would cut the SSH session."
        )


# ---------------------------------------------------------------------------
# CREATE  (send_config_set)
# ---------------------------------------------------------------------------
def create_loopback(conn, number, ip, mask):
    """Create a new Loopback interface with an IP address."""
    if _loopback_exists(conn, number):
        raise OperationError(f"Loopback{number} already exists. Use the Update menu to change it.")
    commands = [
        f"interface Loopback{number}",
        f"ip address {ip} {mask}",
        "no shutdown",
    ]
    return _apply(conn, commands, "show ip interface brief | include Loopback")


def create_static_route(conn, network, mask, next_hop):
    """Create a new static route."""
    commands = [f"ip route {network} {mask} {next_hop}"]
    return _apply(conn, commands, "show running-config | include ^ip route")


def create_user(conn, username, password, privilege):
    """Create a local user account (stored as a secret / hash)."""
    commands = [f"username {username} privilege {privilege} secret {password}"]
    return _apply(conn, commands, "show running-config | include ^username")


# ---------------------------------------------------------------------------
# READ  (send_command)
# ---------------------------------------------------------------------------
def read_interfaces(conn):
    """Interface status table."""
    return _show(conn, "show ip interface brief")


def read_routing_table(conn):
    """Active routing table (falls back to the VLAN database on Layer-2 switches)."""
    out = _show(conn, "show ip route")
    if re.search(r"^%\s", out.strip(), re.MULTILINE):
        vlans = _show(conn, "show vlan brief")
        return "(No routing table on this device - showing VLAN database instead)\n" + vlans
    return out


def backup_config(conn):
    """Save the full running-config to backups/<device>_<timestamp>.txt"""
    config = _show(conn, "show running-config", timeout=90)
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(BACKUP_DIR, f"{conn.label}_{stamp}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(config)
    return f"Running-config backed up ({len(config.splitlines())} lines)\nFile: {path}"


# ---------------------------------------------------------------------------
# UPDATE  (send_config_set)
# ---------------------------------------------------------------------------
def update_ip(conn, interface, ip, mask):
    """Change the IP address / subnet mask of an existing interface."""
    _guard_management_interface(conn, interface, "changing its IP")
    commands = [f"interface {interface}", f"ip address {ip} {mask}"]
    return _apply(
        conn, commands,
        f"show ip interface {interface} | include line protocol|Internet address",
    )


def update_description(conn, interface, description):
    """Change an interface description."""
    commands = [f"interface {interface}", f"description {description}"]
    return _apply(
        conn, commands,
        f"show interfaces {interface} | include line protocol|Description",
    )


def set_interface_state(conn, interface, state):
    """state = 'down' (shutdown) or 'up' (no shutdown)."""
    if state == "down":
        _guard_management_interface(conn, interface, "shutting it down")
        command = "shutdown"
    else:
        command = "no shutdown"
    commands = [f"interface {interface}", command]
    # small pause: Dynamips needs a moment before the line protocol changes
    return _apply(conn, commands, f"show interfaces {interface} | include line protocol", settle=2)


# ---------------------------------------------------------------------------
# DELETE  (send_config_set)
# ---------------------------------------------------------------------------
def delete_loopback(conn, number):
    """Remove a Loopback interface."""
    if not _loopback_exists(conn, number):
        raise OperationError(f"Loopback{number} does not exist on this device.")
    return _apply(conn, [f"no interface Loopback{number}"], "show ip interface brief | include Loopback")


def delete_static_route(conn, network, mask, next_hop):
    """Remove a specific static route."""
    commands = [f"no ip route {network} {mask} {next_hop}"]
    return _apply(conn, commands, "show running-config | include ^ip route")


def delete_user(conn, username):
    """Remove a local user (never the account this tool is logged in with)."""
    if username == conn.username:
        raise OperationError(f"'{username}' is the account this tool is logged in with. Blocked.")
    if username not in _existing_users(conn):
        raise OperationError(f"User '{username}' does not exist on this device.")
    return _apply(conn, [f"no username {username}"], "show running-config | include ^username")