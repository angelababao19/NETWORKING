import yaml
from netmiko import ConnectHandler
from netmiko.exceptions import NetmikoTimeoutException, NetmikoAuthenticationException

with open("devices.yaml") as f:
    devices = yaml.safe_load(f)["devices"]

for dev in devices:
    params = {k: v for k, v in dev.items() if k != "name"}
    try:
        conn = ConnectHandler(**params)
        conn.enable()
        print(f"--- {dev['name']} ---")
        print(conn.send_command("show ip interface brief"))
        conn.disconnect()
    except NetmikoTimeoutException:
        print(f"{dev['name']}: connection timed out")
    except NetmikoAuthenticationException:
        print(f"{dev['name']}: authentication failed")