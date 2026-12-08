"""
main.py
-------
Web interface (Flask) for the network automation tool.

  * Serves templates/index.html
  * Exposes a small JSON API that the page calls
  * Runs the chosen CRUD operation on one, several or all devices IN PARALLEL
  * Delete operations require an explicit confirmation from the page

Run:   python main.py
Open:  http://127.0.0.1:5000

Needs: crud_operations.py, devices.yaml, templates/index.html in the same folder.
"""

import ipaddress
import re
import sys
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, jsonify, render_template, request

import crud_operations as crud

app = Flask(__name__)

try:
    INVENTORY = crud.load_inventory("devices.yaml")
except Exception as err:  # missing file, bad YAML, missing keys ...
    print(f"Could not load devices.yaml: {err}")
    sys.exit(1)

DEVICES_BY_NAME = {dev["name"]: dev for dev in INVENTORY}


# ---------------------------------------------------------------------------
# Input validation. Each helper returns a clean value or raises ValueError
# with a message that is shown to the user in the web page.
# ---------------------------------------------------------------------------
def _get(params, key, label):
    value = str(params.get(key, "")).strip()
    if not value:
        raise ValueError(f"{label} is required.")
    return value


def _int(params, key, label, low, high):
    value = _get(params, key, label)
    if not value.isdigit() or not low <= int(value) <= high:
        raise ValueError(f"{label} must be a number between {low} and {high}.")
    return int(value)


def _ip_mask(params, key, label):
    """'10.1.1.1/24' or '10.1.1.1 255.255.255.0'  ->  (ip, mask)"""
    value = _get(params, key, label).replace(" ", "/")
    try:
        iface = ipaddress.IPv4Interface(value)
    except ValueError:
        raise ValueError(f"{label} is invalid. Example: 10.1.1.1/24")
    return str(iface.ip), str(iface.netmask)


def _network(params, key, label):
    value = _get(params, key, label).replace(" ", "/")
    try:
        net = ipaddress.IPv4Network(value, strict=True)
    except ValueError:
        raise ValueError(f"{label} is invalid (host bits must be 0). Example: 10.20.0.0/16")
    return str(net.network_address), str(net.netmask)


def _ipv4(params, key, label):
    value = _get(params, key, label)
    try:
        return str(ipaddress.IPv4Address(value))
    except ValueError:
        raise ValueError(f"{label} is not a valid IPv4 address.")


def _interface(params):
    value = _get(params, "interface", "Interface").replace(" ", "")
    if not re.fullmatch(r"[A-Za-z]+\d+(/\d+)*(\.\d+)?", value):
        raise ValueError("Interface name is invalid (examples: fa0/0, Vlan1).")
    return value


def _username(params, key="username", label="Username"):
    value = _get(params, key, label)
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+", value):
        raise ValueError(f"{label}: letters, digits, _ . - only.")
    return value


# --- one builder per operation: params dict -> tuple of args after `conn` ---
def b_create_loopback(p):
    number = _int(p, "number", "Loopback number", 0, 2147483647)
    ip, mask = _ip_mask(p, "ip", "IP / prefix")
    return (number, ip, mask)


def b_create_route(p):
    network, mask = _network(p, "network", "Network / prefix")
    return (network, mask, _ipv4(p, "next_hop", "Next-hop IP"))


def b_create_user(p):
    username = _username(p)
    password = _get(p, "password", "Password")
    if re.search(r"\s", password):
        raise ValueError("Password cannot contain spaces.")
    privilege = _int(p, "privilege", "Privilege level", 0, 15)
    return (username, password, privilege)


def b_none(p):
    return ()


def b_update_ip(p):
    interface = _interface(p)
    ip, mask = _ip_mask(p, "ip", "New IP / prefix")
    return (interface, ip, mask)


def b_update_description(p):
    interface = _interface(p)
    description = _get(p, "description", "Description")
    if len(description) > 200:
        raise ValueError("Description is too long (max 200 characters).")
    return (interface, description)


def b_update_state(p):
    interface = _interface(p)
    state = _get(p, "state", "State")
    if state not in ("up", "down"):
        raise ValueError("State must be shutdown or no shutdown.")
    return (interface, state)


def b_delete_loopback(p):
    return (_int(p, "number", "Loopback number", 0, 2147483647),)


def b_delete_route(p):
    network, mask = _network(p, "network", "Network / prefix")
    return (network, mask, _ipv4(p, "next_hop", "Next-hop IP"))


def b_delete_user(p):
    return (_username(p),)


# ---------------------------------------------------------------------------
# Operation registry: the web page builds its forms from this list.
# ---------------------------------------------------------------------------
IFACE = {"name": "interface", "label": "Interface", "placeholder": "fa0/0  or  Vlan1"}

ACTIONS = {
    # ---------------- CREATE ----------------
    "create_loopback": {
        "category": "create", "label": "Create Loopback",
        "description": "Create a new Loopback interface with an IP address.",
        "fields": [
            {"name": "number", "label": "Loopback number", "placeholder": "1"},
            {"name": "ip", "label": "IP / prefix", "placeholder": "10.1.1.1/24"},
        ],
        "build": b_create_loopback, "func": crud.create_loopback,
    },
    "create_route": {
        "category": "create", "label": "Create Static Route",
        "description": "Add a new static route.",
        "fields": [
            {"name": "network", "label": "Network / prefix", "placeholder": "10.20.0.0/16"},
            {"name": "next_hop", "label": "Next-hop IP", "placeholder": "192.168.56.12"},
        ],
        "build": b_create_route, "func": crud.create_static_route,
    },
    "create_user": {
        "category": "create", "label": "Create Admin User",
        "description": "Create a new local user account.",
        "fields": [
            {"name": "username", "label": "Username", "placeholder": "netops"},
            {"name": "password", "label": "Password", "placeholder": "no spaces"},
            {"name": "privilege", "label": "Privilege (0-15)", "placeholder": "15", "value": "15"},
        ],
        "build": b_create_user, "func": crud.create_user,
    },
    # ---------------- READ ----------------
    "read_interfaces": {
        "category": "read", "label": "Interface Status",
        "description": "Runs  show ip interface brief.",
        "fields": [], "build": b_none, "func": crud.read_interfaces,
    },
    "read_routes": {
        "category": "read", "label": "Routing Table / VLANs",
        "description": "Runs  show ip route  (shows the VLAN database on Layer-2 switches).",
        "fields": [], "build": b_none, "func": crud.read_routing_table,
    },
    "read_backup": {
        "category": "read", "label": "Backup Running-Config",
        "description": "Saves the full running-config to backups/<device>_<timestamp>.txt.",
        "fields": [], "build": b_none, "func": crud.backup_config,
    },
    # ---------------- UPDATE ----------------
    "update_ip": {
        "category": "update", "label": "Change Interface IP",
        "description": "Change the IP address and mask of an existing interface.",
        "fields": [IFACE, {"name": "ip", "label": "New IP / prefix", "placeholder": "10.1.1.2/24"}],
        "build": b_update_ip, "func": crud.update_ip,
    },
    "update_description": {
        "category": "update", "label": "Change Description",
        "description": "Change the description of an interface.",
        "fields": [IFACE, {"name": "description", "label": "New description", "placeholder": "Uplink to S1"}],
        "build": b_update_description, "func": crud.update_description,
    },
    "update_state": {
        "category": "update", "label": "Shutdown / No Shutdown",
        "description": "Administratively disable or enable an interface.",
        "fields": [
            IFACE,
            {"name": "state", "label": "State", "type": "select",
             "options": [{"value": "down", "text": "shutdown"}, {"value": "up", "text": "no shutdown"}]},
        ],
        "build": b_update_state, "func": crud.set_interface_state,
    },
    # ---------------- DELETE ----------------
    "delete_loopback": {
        "category": "delete", "label": "Delete Loopback", "destructive": True,
        "description": "Remove a Loopback interface.",
        "fields": [{"name": "number", "label": "Loopback number", "placeholder": "1"}],
        "build": b_delete_loopback, "func": crud.delete_loopback,
    },
    "delete_route": {
        "category": "delete", "label": "Delete Static Route", "destructive": True,
        "description": "Remove a specific static route.",
        "fields": [
            {"name": "network", "label": "Network / prefix", "placeholder": "10.20.0.0/16"},
            {"name": "next_hop", "label": "Next-hop IP", "placeholder": "192.168.56.12"},
        ],
        "build": b_delete_route, "func": crud.delete_static_route,
    },
    "delete_user": {
        "category": "delete", "label": "Delete User", "destructive": True,
        "description": "Remove a local user account (never the account this tool logs in with).",
        "fields": [{"name": "username", "label": "Username", "placeholder": "netops"}],
        "build": b_delete_user, "func": crud.delete_user,
    },
}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/devices")
def api_devices():
    # Never send passwords to the browser.
    return jsonify([
        {"name": d["name"], "host": d["host"], "device_type": d["device_type"]}
        for d in INVENTORY
    ])


@app.route("/api/actions")
def api_actions():
    public = {}
    for key, action in ACTIONS.items():
        public[key] = {k: v for k, v in action.items() if k not in ("build", "func")}
        public[key].setdefault("destructive", False)
    return jsonify(public)


@app.route("/api/run", methods=["POST"])
def api_run():
    body = request.get_json(silent=True) or {}
    action = ACTIONS.get(body.get("action"))
    names = body.get("targets") or []
    params = body.get("params") or {}

    if action is None:
        return jsonify({"error": "Unknown operation."}), 400
    if not names or any(n not in DEVICES_BY_NAME for n in names):
        return jsonify({"error": "Select at least one valid device."}), 400
    if action.get("destructive") and body.get("confirm") is not True:
        return jsonify({"error": "Delete operations must be confirmed."}), 400

    results = {}
    jobs = {}
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        for name in names:
            try:
                args = action["build"](params.get(name, {}))
            except ValueError as err:  # bad input: report it, don't connect
                results[name] = {"name": name, "ok": False, "output": str(err)}
                continue
            jobs[name] = pool.submit(crud.run_on_device, DEVICES_BY_NAME[name], action["func"], *args)
        for name, future in jobs.items():
            results[name] = future.result()

    return jsonify({"action": action["label"], "results": [results[n] for n in names]})


if __name__ == "__main__":
    # debug stays off so the reloader doesn't start the tool twice
    app.run(host="127.0.0.1", port=5000, debug=False)