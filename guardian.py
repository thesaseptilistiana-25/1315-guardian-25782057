import csv

import os

import re

import time

from concurrent.futures import ThreadPoolExecutor

from datetime import datetime

import yaml

from netmiko import ConnectHandler


CSV_COLUMNS = [

    "timestamp",

    "cycle",

    "device",

    "code",

    "item",

    "expected",

    "actual",

    "status",

    "action",

]



def load_policy(path="desired_state.yaml"):

    with open(path, "r", encoding="utf-8") as f:

        return yaml.safe_load(f)



def load_devices(path="inventory.yaml"):

    with open(path, "r", encoding="utf-8") as f:

        data = yaml.safe_load(f)


    devices = []

    groups = data.get("all", {}).get("children", {})

    default_vars = data.get("all", {}).get("vars", {})


    for group_name, group_data in groups.items():

        if not isinstance(group_data, dict):

            continue

        hosts = group_data.get("hosts", {}) or {}

        group_vars = {**default_vars, **(group_data.get("vars", {}) or {})}


        for host_name, host_vars in hosts.items():

            hv = {**group_vars, **(host_vars or {})}

            base_name = host_name.split("-")[0].lower()

            role = "router" if base_name.startswith("r") else "switch"

            devices.append(

                {

                    "name": host_name,

                    "role": role,

                    "ip": hv["ansible_host"],

                    "netmiko": {

                        "device_type": "cisco_ios",

                        "host": hv["ansible_host"],

                        "username": hv["ansible_user"],

                        "password": str(hv["ansible_password"]),

                        "secret": str(

                            hv.get("ansible_become_pass", hv["ansible_password"])

                        ),

                    },

                }

            )

    return devices



def check_hostname(conn, expected_hostname):

    prompt = conn.find_prompt().strip()

    match = re.match(r"^([A-Za-z0-9_-]+)[>#]", prompt)

    actual = match.group(1) if match else prompt

    status = "COMPLIANT" if actual == expected_hostname else "DRIFT"

    actual_desc = actual if status == "COMPLIANT" else f"renamed to {actual}"

    return {

        "code": "GS-01",

        "item": "hostname",

        "expected": expected_hostname,

        "actual": actual_desc,

        "status": status,

    }



def check_syslog(conn, syslog_ip):

    expected = f"logging host {syslog_ip}"

    out = conn.send_command("show running-config | include ^logging host")

    lines = [line.strip() for line in out.splitlines() if line.strip()]

    found = any(line == expected or line.startswith(f"{expected} ") for line in lines)

    status = "COMPLIANT" if found else "DRIFT"

    return {

        "code": "GS-02",

        "item": "syslog",

        "expected": expected,

        "actual": expected if found else "missing",

        "status": status,

    }



def check_loopback(conn, lb_policy, xyz):

    lb_name = lb_policy["name"]

    lb_ip = lb_policy["ip"]

    expected_desc = lb_policy.get("description", f"PROTECTED_BY_GUARDIAN_{xyz}")

    expected = f"{lb_name} up, {lb_ip}/32, description {expected_desc}"


    intf_out = conn.send_command(f"show interfaces {lb_name}")

    cfg_out = conn.send_command(f"show running-config interface {lb_name}")


    if "Invalid input" in intf_out or not intf_out.strip():

        return {

            "code": "GS-03",

            "item": lb_name,

            "expected": expected,

            "actual": "missing",

            "status": "DRIFT",

        }


    is_up = ("line protocol is up" in intf_out.lower()) and (

        "administratively down" not in intf_out.lower()

    )

    has_ip = re.search(rf"\b{re.escape(lb_ip)}\b", intf_out) is not None

    desc_match = re.search(r"^\s*description\s+(.+)$", cfg_out, re.MULTILINE)

    actual_desc = desc_match.group(1).strip() if desc_match else ""

    has_desc = actual_desc == expected_desc


    if is_up and has_ip and has_desc:

        return {

            "code": "GS-03",

            "item": lb_name,

            "expected": expected,

            "actual": "OK",

            "status": "COMPLIANT",

        }


    reasons = []

    if not is_up:

        reasons.append("shutdown")

    if not has_ip:

        reasons.append("ip missing/mismatch")

    if not has_desc:

        reasons.append(f"description {actual_desc or 'missing'}")


    return {

        "code": "GS-03",

        "item": lb_name,

        "expected": expected,

        "actual": ", ".join(reasons),

        "status": "DRIFT",

    }



def check_vlan(conn, vlan_policy, xyz):

    vlan_id = int(vlan_policy["id"])

    expected_name = vlan_policy.get("name", f"GUARDIAN_{xyz}")

    expected = f"VLAN {vlan_id}, name {expected_name}"


    out = conn.send_command("show vlan brief")

    for line in out.splitlines():

        parts = line.split()

        if parts and parts[0] == str(vlan_id):

            actual_name = parts[1] if len(parts) > 1 else ""

            if actual_name == expected_name:

                return {

                    "code": "GS-04",

                    "item": f"VLAN {vlan_id}",

                    "expected": expected,

                    "actual": expected_name,

                    "status": "COMPLIANT",

                }

            return {

                "code": "GS-04",

                "item": f"VLAN {vlan_id}",

                "expected": expected,

                "actual": f"renamed to {actual_name or 'unknown'}",

                "status": "DRIFT",

            }


    return {

        "code": "GS-04",

        "item": f"VLAN {vlan_id}",

        "expected": expected,

        "actual": "missing",

        "status": "DRIFT",

    }



def poll_device(dev, policy):

    xyz = str(policy["npm_xyz"])

    syslog_ip = policy["syslog_server"]

    expected_hostname = (

        dev["name"] if dev["name"].endswith(f"-{xyz}") else f"{dev['name']}-{xyz}"

    )

    try:

        with ConnectHandler(**dev["netmiko"]) as conn:

            conn.enable()

            checks = [

                check_hostname(conn, expected_hostname),

                check_syslog(conn, syslog_ip),

            ]

            if dev["role"] == "router":

                checks.append(

                    check_loopback(conn, policy["router_policy"]["loopback"], xyz)

                )

            else:

                checks.append(

                    check_vlan(conn, policy["switch_policy"]["critical_vlan"], xyz)

                )

        return dev["name"], checks, None

    except Exception as exc:

        return dev["name"], [], str(exc)



def poll_all(devices, policy, max_workers=7):

    with ThreadPoolExecutor(max_workers=max_workers) as pool:

        futures = [pool.submit(poll_device, dev, policy) for dev in devices]

        return [f.result() for f in futures]



def init_csv(csv_path):

    file_exists = os.path.exists(csv_path) and os.path.getsize(csv_path) > 0

    if not file_exists:

        with open(csv_path, "w", newline="", encoding="utf-8") as f:

            writer = csv.writer(f)

            writer.writerow(CSV_COLUMNS)



def append_csv_rows(csv_path, rows):

    with open(csv_path, "a", newline="", encoding="utf-8") as f:

        writer = csv.writer(f)

        writer.writerows(rows)



def main():

    os.chdir("/home")

    policy = load_policy("desired_state.yaml")

    devices = load_devices("inventory.yaml")

    xyz = str(policy["npm_xyz"])

    poll_interval = int(policy.get("guardian", {}).get("poll_interval", 15))

    csv_path = f"monitoring_log_{xyz}.csv"


    init_csv(csv_path)

    names_str = ", ".join(d["name"] for d in devices)

    print(f"[GUARDIAN-{xyz}] monitoring {names_str} every {poll_interval}s")


    cycle = 0

    while True:

        cycle += 1

        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        print(f"[{ts}] === cycle {cycle} ===")

        t0 = time.monotonic()


        results = poll_all(devices, policy, max_workers=len(devices) or 7)

        elapsed = time.monotonic() - t0

        csv_rows = []


        for dev_name, checks, err in results:

            if err:

                print(f"[UNREACHABLE] {dev_name}: {err}")

                csv_rows.append(

                    [

                        ts,

                        cycle,

                        dev_name,

                        "CONN",

                        "ssh",

                        "reachable",

                        "unreachable",

                        "UNREACHABLE",

                        "NONE",

                    ]

                )

            else:

                for chk in checks:

                    tag = "[OK]" if chk["status"] == "COMPLIANT" else "[DRIFT]"

                    print(

                        f"{tag}  {dev_name:<11} {chk['code']} {chk['item']}"

                    )

                    csv_rows.append(

                        [

                            ts,

                            cycle,

                            dev_name,

                            chk["code"],

                            chk["item"],

                            chk["expected"],

                            chk["actual"],

                            chk["status"],

                            "NONE",

                        ]

                    )


        append_csv_rows(csv_path, csv_rows)

        print(f"polled {len(devices)} devices in {elapsed:.1f}s")

        time.sleep(poll_interval)



if __name__ == "__main__":

    main()
