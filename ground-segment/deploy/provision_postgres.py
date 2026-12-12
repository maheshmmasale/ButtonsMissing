"""Provision Azure Database for PostgreSQL Flexible Server in hack-rg using credentials from .env."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request


ENV_PATH = pathlib.Path(__file__).resolve().parent.parent / ".env"


def load_env(path: pathlib.Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        raise RuntimeError(f"Missing {path}")
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        data[k.strip()] = v
    return data


def save_env_key(path: pathlib.Path, key: str, value: str) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    updated = False
    out: list[str] = []
    for line in lines:
        if line.strip().startswith(f"{key}="):
            out.append(f"{key}={value}")
            updated = True
        else:
            out.append(line)
    if not updated:
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def run_az(args: list[str]) -> subprocess.CompletedProcess[str]:
    az_bin = shutil.which("az.cmd") or shutil.which("az") or "az"
    return subprocess.run([az_bin, *args], text=True, capture_output=True)


def get_public_ip() -> str:
    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=5) as resp:
            return resp.read().decode("utf-8").strip()
    except Exception:
        return ""


def main() -> int:
    env = load_env(ENV_PATH)
    rg = os.getenv("AZURE_RESOURCE_GROUP", "hack-rg")
    server = env["PG_SERVER_NAME"]
    admin_user = env["PG_ADMIN_USER"]
    admin_pass = env["PG_ADMIN_PASSWORD"]
    db_name = env.get("PG_DB_NAME", "spacerace")

    # Determine region (override via PG_LOCATION if westus3 has quota restrictions)
    location = os.getenv("PG_LOCATION") or env.get("PG_LOCATION", "")
    if not location:
        rg_res = run_az(["group", "show", "-n", rg, "--query", "location", "-o", "tsv"])
        if rg_res.returncode != 0:
            sys.stderr.write(f"Failed to query resource group {rg}:\n{rg_res.stderr}\n")
            return 1
        location = rg_res.stdout.strip()

    print(f"[1/4] Checking if PostgreSQL server '{server}' already exists in '{rg}' ({location})...", flush=True)
    show_res = run_az(["postgres", "flexible-server", "show", "-g", rg, "-n", server, "-o", "json"])
    needs_create = show_res.returncode != 0
    if not needs_create:
        info = json.loads(show_res.stdout)
        if str(info.get("state", "")).lower() in ("dropping", "failed"):
            server = server + "b"
            save_env_key(ENV_PATH, "PG_SERVER_NAME", server)
            needs_create = True
        else:
            print(f"      Server already exists (state={info.get('state')}, location={info.get('location')}).", flush=True)

    if needs_create:
        candidate_skus = [
            ("Burstable", "Standard_B2als_v2"),
            ("Burstable", "Standard_B2ats_v2"),
            ("Burstable", "Standard_B2s"),
            ("GeneralPurpose", "Standard_D2as_v5"),
            ("GeneralPurpose", "Standard_D2s_v5"),
        ]

        created = False
        for tier, sku in candidate_skus:
            print(f"[1/4] Provisioning PostgreSQL Flexible Server '{server}' in '{location}' ({tier} / {sku}, PG 16)...", flush=True)
            create_res = run_az(
                [
                    "postgres",
                    "flexible-server",
                    "create",
                    "--resource-group",
                    rg,
                    "--name",
                    server,
                    "--location",
                    location,
                    "--admin-user",
                    admin_user,
                    "--admin-password",
                    admin_pass,
                    "--sku-name",
                    sku,
                    "--tier",
                    tier,
                    "--storage-size",
                    "32",
                    "--version",
                    "16",
                    "--public-access",
                    "0.0.0.0",
                    "--yes",
                    "-o",
                    "json",
                ]
            )
            if create_res.returncode == 0:
                print(f"      Created '{server}' in '{location}' with SKU '{sku}'!", flush=True)
                save_env_key(ENV_PATH, "PG_LOCATION", location)
                save_env_key(ENV_PATH, "PG_SKU", sku)
                created = True
                break

            err = create_res.stderr or create_res.stdout
            print(f"      SKU '{sku}' failed:\n{err}", flush=True)
            if "SkuNotAvailable" in err or "ProvisioningDisabled" in err or "Capacity" in err:
                print("      Trying next candidate SKU...", flush=True)
                continue
            return 1

        else:
            sys.stderr.write(f"Could not provision PostgreSQL Flexible Server in '{location}' with any candidate SKU.\n")
            return 1

    print("[2/4] Configuring firewall rules (Azure services + current venue IP)...", flush=True)
    run_az(
        [
            "postgres",
            "flexible-server",
            "firewall-rule",
            "create",
            "--resource-group",
            rg,
            "--server-name",
            server,
            "--name",
            "AllowAzureServices",
            "--start-ip-address",
            "0.0.0.0",
            "--end-ip-address",
            "0.0.0.0",
        ]
    )
    pub_ip = get_public_ip()
    if pub_ip and "." in pub_ip:
        octets = pub_ip.split(".")
        start_ip = f"{octets[0]}.{octets[1]}.{octets[2]}.0"
        end_ip = f"{octets[0]}.{octets[1]}.{octets[2]}.255"
        fw_res = run_az(
            [
                "postgres",
                "flexible-server",
                "firewall-rule",
                "create",
                "--resource-group",
                rg,
                "--server-name",
                server,
                "--name",
                "AllowHackathonVenue",
                "--start-ip-address",
                start_ip,
                "--end-ip-address",
                end_ip,
            ]
        )
        if fw_res.returncode == 0:
            print(f"      Allowed venue public subnet: {start_ip} - {end_ip}", flush=True)
        else:
            sys.stderr.write(f"Firewall rule warning: {fw_res.stderr}\n")

    print(f"[3/4] Ensuring database '{db_name}' exists...", flush=True)
    db_res = run_az(
        [
            "postgres",
            "flexible-server",
            "db",
            "create",
            "--resource-group",
            rg,
            "--server-name",
            server,
            "--name",
            db_name,
        ]
    )
    if db_res.returncode != 0 and "already exists" not in (db_res.stderr + db_res.stdout).lower():
        sys.stderr.write(f"Warning/error creating db: {db_res.stderr}\n")

    encoded_pass = urllib.parse.quote(admin_pass, safe="")
    fqdn = f"{server}.postgres.database.azure.com"
    db_url = f"postgresql://{admin_user}:{encoded_pass}@{fqdn}:5432/{db_name}?sslmode=require"
    save_env_key(ENV_PATH, "DATABASE_URL", db_url)
    print(f"[4/4] Saved DATABASE_URL to .env (host={fqdn}, db={db_name}).", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
