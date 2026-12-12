"""End-to-end Dockerless Azure Container Apps deployer for hack-rg using .env credentials."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys

from provision_postgres import ENV_PATH, load_env
from push_acr_dockerless import build_and_push


def run_az(args: list[str]) -> subprocess.CompletedProcess[str]:
    az_bin = shutil.which("az.cmd") or shutil.which("az") or "az"
    return subprocess.run([az_bin, *args], text=True, capture_output=True)


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else "deploy"
    tag = sys.argv[2] if len(sys.argv) > 2 else "v1"

    run_az(["config", "set", "extension.use_dynamic_install=yes_without_prompt"])

    env = load_env(ENV_PATH)
    rg = os.getenv("AZURE_RESOURCE_GROUP", "hack-rg")
    acr_name = env["ACR_NAME"]
    env_name = os.getenv("ACA_ENV_NAME", "cae-ground-segment")
    app_name = os.getenv("ACA_APP_NAME", "ground-segment")

    rg_res = run_az(["group", "show", "-n", rg, "--query", "location", "-o", "tsv"])
    if rg_res.returncode != 0:
        sys.stderr.write(f"Failed to query {rg}:\n{rg_res.stderr}\n")
        return 1
    location = rg_res.stdout.strip()

    if action == "update-secrets":
        print(f"==> Updating Container App secrets & env vars on '{app_name}'...", flush=True)
        secrets = [
            f"spacerace-token={env.get('SPACERACE_API_TOKEN') or 'placeholder'}",
            f"anthropic-key={env.get('ANTHROPIC_API_KEY') or 'placeholder'}",
            f"durable-key={env.get('DURABLE_API_KEY') or 'placeholder'}",
            f"database-url={env.get('DATABASE_URL') or 'placeholder'}",
            f"internal-api-key={env.get('INTERNAL_API_KEY') or 'placeholder'}",
        ]
        s_res = run_az(["containerapp", "secret", "set", "-g", rg, "-n", app_name, "--secrets", *secrets])
        if s_res.returncode != 0:
            sys.stderr.write(s_res.stderr)
            return 1

        env_vars = [
            f"SPACERACE_API_URL={env.get('SPACERACE_API_URL') or ''}",
            "SPACERACE_API_TOKEN=secretref:spacerace-token",
            "ANTHROPIC_API_KEY=secretref:anthropic-key",
            "DURABLE_API_KEY=secretref:durable-key",
        ]
        if env.get("DATABASE_URL"):
            env_vars.append("DATABASE_URL=secretref:database-url")
        if env.get("INTERNAL_API_KEY"):
            env_vars.append("INTERNAL_API_KEY=secretref:internal-api-key")

        u_res = run_az(["containerapp", "update", "-g", rg, "-n", app_name, "--set-env-vars", *env_vars])
        if u_res.returncode != 0:
            sys.stderr.write(u_res.stderr)
            return 1
        fqdn = run_az(["containerapp", "show", "-g", rg, "-n", app_name, "--query", "properties.configuration.ingress.fqdn", "-o", "tsv"]).stdout.strip()
        print(f"SUCCESS: https://{fqdn}/status", flush=True)
        return 0

    # 1. Ensure ACR exists
    print(f"==> Ensuring ACR '{acr_name}' exists in '{rg}' ({location})...", flush=True)
    if run_az(["acr", "show", "-g", rg, "-n", acr_name]).returncode != 0:
        c_acr = run_az(["acr", "create", "-g", rg, "-n", acr_name, "-l", location, "--sku", "Basic", "--admin-enabled", "true"])
        if c_acr.returncode != 0:
            sys.stderr.write(f"Failed creating ACR:\n{c_acr.stderr}\n")
            return 1
    else:
        run_az(["acr", "update", "-g", rg, "-n", acr_name, "--admin-enabled", "true"])

    login_server = run_az(["acr", "show", "-g", rg, "-n", acr_name, "--query", "loginServer", "-o", "tsv"]).stdout.strip()
    cred_json = json.loads(run_az(["acr", "credential", "show", "-g", rg, "-n", acr_name, "-o", "json"]).stdout)
    acr_user = cred_json["username"]
    acr_pass = cred_json["passwords"][0]["value"]

    # 2. Build & push Dockerlessly straight to ACR!
    full_image = build_and_push(login_server, acr_user, acr_pass, app_name, tag)

    if action == "redeploy":
        print(f"==> Updating Container App '{app_name}' image to {full_image}...", flush=True)
        r_res = run_az(["containerapp", "update", "-g", rg, "-n", app_name, "--image", full_image])
        if r_res.returncode != 0:
            sys.stderr.write(r_res.stderr)
            return 1
        fqdn = run_az(["containerapp", "show", "-g", rg, "-n", app_name, "--query", "properties.configuration.ingress.fqdn", "-o", "tsv"]).stdout.strip()
        print(f"SUCCESS: https://{fqdn}/status", flush=True)
        return 0

    # 3. Ensure Container Apps Environment exists
    print(f"==> Ensuring Container Apps Environment '{env_name}' exists in '{rg}'...", flush=True)
    if run_az(["containerapp", "env", "show", "-g", rg, "-n", env_name]).returncode != 0:
        e_res = run_az(["containerapp", "env", "create", "-g", rg, "-n", env_name, "-l", location])
        if e_res.returncode != 0:
            sys.stderr.write(f"Failed creating Container Apps Environment:\n{e_res.stderr}\n")
            return 1

    # 4. Create or update Container App (--min-replicas 1 --max-replicas 1)
    secrets = [
        f"spacerace-token={env.get('SPACERACE_API_TOKEN') or 'placeholder'}",
        f"anthropic-key={env.get('ANTHROPIC_API_KEY') or 'placeholder'}",
        f"durable-key={env.get('DURABLE_API_KEY') or 'placeholder'}",
        f"database-url={env.get('DATABASE_URL') or 'placeholder'}",
        f"internal-api-key={env.get('INTERNAL_API_KEY') or 'placeholder'}",
    ]
    env_vars = [
        f"SPACERACE_API_URL={env.get('SPACERACE_API_URL') or ''}",
        "SPACERACE_API_TOKEN=secretref:spacerace-token",
        "ANTHROPIC_API_KEY=secretref:anthropic-key",
        "DURABLE_API_KEY=secretref:durable-key",
    ]
    if env.get("DATABASE_URL"):
        env_vars.append("DATABASE_URL=secretref:database-url")
    if env.get("INTERNAL_API_KEY"):
        env_vars.append("INTERNAL_API_KEY=secretref:internal-api-key")

    print(f"==> Deploying Container App '{app_name}' (--min-replicas 1 --max-replicas 1)...", flush=True)
    app_res = run_az(
        [
            "containerapp",
            "create",
            "-g",
            rg,
            "-n",
            app_name,
            "--environment",
            env_name,
            "--image",
            full_image,
            "--registry-server",
            login_server,
            "--registry-username",
            acr_user,
            "--registry-password",
            acr_pass,
            "--min-replicas",
            "1",
            "--max-replicas",
            "1",
            "--cpu",
            "1.0",
            "--memory",
            "2.0Gi",
            "--ingress",
            "external",
            "--target-port",
            "8080",
            "--secrets",
            *secrets,
            "--env-vars",
            *env_vars,
        ]
    )
    if app_res.returncode != 0:
        sys.stderr.write(f"Failed creating Container App:\n{app_res.stderr}\n")
        return 1

    fqdn = run_az(["containerapp", "show", "-g", rg, "-n", app_name, "--query", "properties.configuration.ingress.fqdn", "-o", "tsv"]).stdout.strip()
    print(f"SUCCESS: https://{fqdn}/status", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
