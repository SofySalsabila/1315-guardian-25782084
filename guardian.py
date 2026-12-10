import csv
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import yaml
from netmiko import ConnectHandler

PLAYBOOK = "deploy_golden.yaml"
INVENTORY_FILE = "inventory.yaml"
STATE_FILE = "desired_state.yaml"
MAX_WORKERS = 7


def load_policy():
    with open(STATE_FILE, "r") as f:
        return yaml.safe_load(f)


def load_devices():
    with open(INVENTORY_FILE, "r") as f:
        inv = yaml.safe_load(f)

    all_vars = inv.get("all", {}).get("vars", {})
    username = all_vars.get("ansible_user", "sofy")
    password = all_vars.get("ansible_password", "sofy")
    secret = all_vars.get("ansible_become_password", password)

    devices = []
    children = inv.get("all", {}).get("children", {})
    for group_name, role in [("routers", "router"), ("switches", "switch")]:
        hosts = children.get(group_name, {}).get("hosts", {})
        for name, host_vars in hosts.items():
            devices.append({
                "name": name,
                "role": role,
                "netmiko": {
                    "device_type": "cisco_ios",
                    "host": host_vars["ansible_host"],
                    "username": username,
                    "password": password,
                    "secret": secret,
                    "timeout": 10,
                },
            })
    return devices


def check_hostname(conn, dev_name, xyz):
    expected = f"{dev_name}-{xyz}"
    prompt = conn.find_prompt().strip()
    actual_name = re.sub(r"[#>]$", "", prompt).strip()
    if actual_name == expected:
        return ("GS-01", "hostname", expected, actual_name, "COMPLIANT")
    return ("GS-01", "hostname", expected, f"renamed to {actual_name}", "DRIFT")


def check_syslog(conn, syslog_ip):
    expected = f"logging host {syslog_ip}"
    out = conn.send_command("show running-config | include ^logging host")
    if f"logging host {syslog_ip}" in out:
        return ("GS-02", "syslog", expected, "present", "COMPLIANT")
    return ("GS-02", "syslog", expected, "missing", "DRIFT")


def check_loopback(conn, lb_policy):
    lb_name = lb_policy["name"]
    exp_ip = lb_policy["ip"]
    exp_mask = lb_policy["mask"]
    exp_desc = lb_policy["description"]
    expected = "up + ip + description"

    out = conn.send_command(f"show running-config interface {lb_name}")
    if "Invalid input" in out or f"interface {lb_name}" not in out:
        return ("GS-03", lb_name, expected, "missing", "DRIFT")

    reasons = []
    if "\n shutdown" in out or "\r\n shutdown" in out:
        reasons.append("shutdown")
    if f"ip address {exp_ip} {exp_mask}" not in out:
        reasons.append("wrong ip")
    if f"description {exp_desc}" not in out:
        reasons.append("wrong description")

    if not reasons:
        return ("GS-03", lb_name, expected, "OK", "COMPLIANT")
    return ("GS-03", lb_name, expected, ", ".join(reasons), "DRIFT")


def check_vlan(conn, vlan_policy):
    vlan_id = str(vlan_policy["id"])
    exp_name = vlan_policy["name"]
    item = f"VLAN {vlan_id}"

    out = conn.send_command(f"show vlan id {vlan_id}")
    if "not found" in out.lower() or "invalid" in out.lower():
        return ("GS-04", item, exp_name, "missing", "DRIFT")

    for line in out.splitlines():
        parts = line.split()
        if parts and parts[0] == vlan_id:
            actual_name = parts[1] if len(parts) > 1 else "unknown"
            if actual_name == exp_name:
                return ("GS-04", item, exp_name, actual_name, "COMPLIANT")
            return ("GS-04", item, exp_name, f"renamed to {actual_name}", "DRIFT")

    return ("GS-04", item, exp_name, "missing", "DRIFT")


def poll_device(dev, policy):
    xyz = str(policy["npm_xyz"])
    syslog_ip = str(policy["syslog_server"])
    dev_name = dev["name"]

    try:
        with ConnectHandler(**dev["netmiko"]) as conn:
            conn.enable()
            checks = [
                check_hostname(conn, dev_name, xyz),
                check_syslog(conn, syslog_ip),
            ]
            if dev["role"] == "router":
                checks.append(check_loopback(conn, policy["router_policy"]["loopback"]))
            else:
                checks.append(check_vlan(conn, policy["switch_policy"]["critical_vlan"]))
        return dev_name, checks, None
    except Exception as e:
        return dev_name, [], str(e)


def poll_all(devices, policy):
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(poll_device, dev, policy) for dev in devices]
        return [f.result() for f in futures]


def main():
    policy = load_policy()
    devices = load_devices()
    xyz = str(policy["npm_xyz"])
    interval = int(policy["guardian"]["poll_interval"])
    csv_file = f"monitoring_log_{xyz}.csv"

    dev_names = ", ".join(d["name"] for d in devices)
    print(f"[GUARDIAN-{xyz}] monitoring {dev_names} every {interval}s")

    file_exists = os.path.isfile(csv_file) and os.path.getsize(csv_file) > 0
    with open(csv_file, "a", newline="") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow([
                "timestamp", "cycle", "device", "code",
                "item", "expected", "actual", "status", "action"
            ])

    cycle = 0
    try:
        while True:
            cycle += 1
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"\n[{now_str}] === cycle {cycle} ===")

            t0 = time.time()
            results = poll_all(devices, policy)
            elapsed = time.time() - t0

            with open(csv_file, "a", newline="") as f:
                writer = csv.writer(f)
                for dev_name, checks, err in results:
                    if err is not None:
                        print(f"  [UNREACHABLE] {dev_name}: {err}")
                        writer.writerow([
                            now_str, cycle, dev_name, "CONN",
                            "ssh", "reachable", "unreachable", "UNREACHABLE", "NONE"
                        ])
                        continue

                    for code, item, expected, actual, status in checks:
                        tag = "[OK]" if status == "COMPLIANT" else "[DRIFT]"
                        detail = "" if status == "COMPLIANT" else f": expected {expected}, actual {actual}"
                        print(f"  {tag:7} {dev_name:<5} {code} {item}{detail}")
                        writer.writerow([
                            now_str, cycle, dev_name, code,
                            item, expected, actual, status, "NONE"
                        ])

            print(f"  polled {len(devices)} devices in {elapsed:.1f}s")
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n[GUARDIAN] stopped by user.")


if __name__ == "__main__":
    main()
