import csv
import os
import re
import subprocess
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
    actual_name = prompt.rstrip("#> ").strip()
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


def run_ansible(hosts):
    limit_str = ",".join(hosts)
    cmd = ["ansible-playbook", "-i", INVENTORY_FILE, PLAYBOOK, "--limit", limit_str]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        combined = (p.stdout or "") + "\n" + (p.stderr or "")
        if "PLAY RECAP" in combined:
            recap = "PLAY RECAP" + combined.split("PLAY RECAP")[-1].strip()
        else:
            recap = combined.strip()
        return p.returncode, recap
    except subprocess.TimeoutExpired:
        return -1, "TIMEOUT after 300s"


def append_report(report_file, text):
    with open(report_file, "a") as f:
        f.write(text)


def main():
    policy = load_policy()
    devices = load_devices()
    xyz = str(policy["npm_xyz"])
    interval = int(policy["guardian"]["poll_interval"])
    max_attempts = int(policy["guardian"]["max_heal_attempts"])
    csv_file = f"monitoring_log_{xyz}.csv"
    report_file = f"incident_report_{xyz}.md"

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
    incident_count = 0
    incident = None

    try:
        while True:
            cycle += 1
            now_dt = datetime.now()
            now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            time_only = now_dt.strftime("%H:%M:%S")
            print(f"\n[{now_str}] === cycle {cycle} ===")

            t0 = time.time()
            results = poll_all(devices, policy)
            elapsed = time.time() - t0

            drifted_rows = []
            drifted_devices = []
            any_unreachable = False

            for dev_name, checks, err in results:
                if err is not None:
                    any_unreachable = True
                    print(f"  [UNREACHABLE] {dev_name}: {err}")
                    continue

                for code, item, expected, actual, status in checks:
                    tag = "[OK]" if status == "COMPLIANT" else "[DRIFT]"
                    detail = "" if status == "COMPLIANT" else f": expected {expected}, actual {actual}"
                    print(f"  {tag:7} {dev_name:<5} {code} {item}{detail}")
                    if status == "DRIFT":
                        drifted_rows.append((dev_name, code, item, expected, actual))
                        if dev_name not in drifted_devices:
                            drifted_devices.append(dev_name)

            print(f"  polled {len(devices)} devices in {elapsed:.1f}s")

            # Auto-heal, escalation, and recovery verification
            drift_action = "NONE"
            recovered_keys = set()

            if drifted_rows:
                if incident is None:
                    incident_count += 1
                    incident = {
                        "id": incident_count,
                        "start_dt": now_dt,
                        "start_str": now_str,
                        "attempts": 0,
                        "escalated": False,
                        "drifted_keys": set(),
                    }
                    lines = [
                        f"\n## Incident #{incident['id']} detected {now_str}\n\n",
                        "| Device | Code | Item | Actual |\n",
                        "| :--- | :--- | :--- | :--- |\n",
                    ]
                    for d_dev, d_code, d_item, _, d_act in drifted_rows:
                        lines.append(f"| {d_dev} | {d_code} | {d_item} | {d_act} |\n")
                    append_report(report_file, "".join(lines))

                for d_dev, d_code, _, _, _ in drifted_rows:
                    incident["drifted_keys"].add((d_dev, d_code))

                if incident["attempts"] < max_attempts:
                    incident["attempts"] += 1
                    att = incident["attempts"]
                    limit_hosts = sorted(drifted_devices)
                    print(f"  [AUTO-HEAL] attempt {att}/{max_attempts}: {PLAYBOOK} --limit {','.join(limit_hosts)}")
                    rc, recap = run_ansible(limit_hosts)
                    print(recap)
                    append_report(
                        report_file,
                        f"\n### Remediation attempt {att}\n"
                        f"`--limit {','.join(limit_hosts)}` exit {rc}\n\n"
                        f"```text\n{recap}\n```\n",
                    )
                    drift_action = "TRIGGER_ANSIBLE"
                else:
                    print("  [ESCALATE] auto-heal limit reached, waiting for a human")
                    if not incident["escalated"]:
                        incident["escalated"] = True
                        append_report(
                            report_file,
                            f"\n### Escalation ({now_str})\n"
                            f"Still drifting after {max_attempts} remediation attempts.\n",
                        )
                    drift_action = "ESCALATE_HUMAN"

            elif incident is not None and not any_unreachable:
                ttr = int(round((now_dt - incident["start_dt"]).total_seconds()))
                print(f"  [RECOVERED] incident #{incident['id']} closed, time to recover {ttr}s")
                append_report(
                    report_file,
                    f"\n### Verified recovered ({time_only})\n"
                    f"Time to recover: {ttr} s after {incident['attempts']} attempt(s).\n",
                )
                recovered_keys = set(incident["drifted_keys"])
                incident = None

            # Write CSV rows with final action
            with open(csv_file, "a", newline="") as f:
                writer = csv.writer(f)
                for dev_name, checks, err in results:
                    if err is not None:
                        writer.writerow([
                            now_str, cycle, dev_name, "CONN",
                            "ssh", "reachable", "unreachable", "UNREACHABLE", "NONE"
                        ])
                        continue

                    for code, item, expected, actual, status in checks:
                        if status == "DRIFT":
                            row_action = drift_action
                        elif (dev_name, code) in recovered_keys:
                            row_action = "VERIFIED_RECOVERED"
                        else:
                            row_action = "NONE"

                        writer.writerow([
                            now_str, cycle, dev_name, code,
                            item, expected, actual, status, row_action
                        ])

            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n[GUARDIAN] stopped by user.")


if __name__ == "__main__":
    main()
