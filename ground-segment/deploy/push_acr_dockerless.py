"""Build and push a linux/amd64 Python OCI image directly to Azure Container Registry without Docker."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import zipfile
from typing import Any

import httpx


RUNTIME_PACKAGES = [
    "httpx>=0.27.0,<1.0.0",
    "websockets>=12.0,<15.0",
    "fastapi>=0.111.0,<1.0.0",
    "uvicorn>=0.30.0,<1.0.0",
    "pydantic>=2.7.0,<3.0.0",
    "psycopg[binary,pool]>=3.1.18,<4.0.0",
]

MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


def _parse_www_authenticate(header: str) -> tuple[str, dict[str, str]]:
    parts = header.strip().split(" ", 1)
    scheme = parts[0]
    params: dict[str, str] = {}
    if len(parts) > 1:
        for match in re.finditer(r'(\w+)="([^"]*)"', parts[1]):
            params[match.group(1)] = match.group(2)
    return scheme, params


class RegistryClient:
    """Minimal OCI / Docker Registry v2 HTTP client supporting Bearer token exchange."""

    def __init__(self, base_url: str, username: str = "", password: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self._tokens: dict[str, str] = {}
        self._http = httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0), follow_redirects=True)

    def close(self) -> None:
        self._http.close()

    def _auth_headers(self, scope_key: str) -> dict[str, str]:
        if scope_key in self._tokens:
            return {"Authorization": f"Bearer {self._tokens[scope_key]}"}
        if self.username and self.password:
            raw = f"{self.username}:{self.password}".encode("utf-8")
            return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
        return {}

    def request(
        self,
        method: str,
        url_or_path: str,
        *,
        scope_key: str = "default",
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        url = url_or_path if url_or_path.startswith("http") else f"{self.base_url}{url_or_path}"
        req_headers = dict(headers or {})
        req_headers.update(self._auth_headers(scope_key))
        resp = self._http.request(method, url, headers=req_headers, content=content)

        if resp.status_code == 401 and "www-authenticate" in resp.headers:
            scheme, params = _parse_www_authenticate(resp.headers["www-authenticate"])
            if scheme.lower() == "bearer" and "realm" in params:
                q: dict[str, str] = {}
                if "service" in params:
                    q["service"] = params["service"]
                if "scope" in params:
                    q["scope"] = params["scope"]
                token_url = f"{params['realm']}?{urllib.parse.urlencode(q)}"
                t_headers: dict[str, str] = {}
                if self.username and self.password:
                    raw = f"{self.username}:{self.password}".encode("utf-8")
                    t_headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
                t_resp = self._http.get(token_url, headers=t_headers)
                t_resp.raise_for_status()
                t_data = t_resp.json()
                token = t_data.get("access_token") or t_data.get("token")
                if token:
                    self._tokens[scope_key] = token
                    req_headers = dict(headers or {})
                    req_headers["Authorization"] = f"Bearer {token}"
                    resp = self._http.request(method, url, headers=req_headers, content=content)
        return resp

    def blob_exists(self, repo: str, digest: str) -> bool:
        resp = self.request("HEAD", f"/v2/{repo}/blobs/{digest}", scope_key=f"{repo}:push")
        return resp.status_code == 200

    def upload_blob(self, repo: str, data: bytes, digest: str) -> None:
        if self.blob_exists(repo, digest):
            return
        start = self.request("POST", f"/v2/{repo}/blobs/uploads/", scope_key=f"{repo}:push")
        start.raise_for_status()
        loc = start.headers["Location"]
        sep = "&" if "?" in loc else "?"
        put_url = f"{loc}{sep}digest={urllib.parse.quote(digest, safe='')}"
        put = self.request(
            "PUT",
            put_url,
            scope_key=f"{repo}:push",
            headers={"Content-Type": "application/octet-stream"},
            content=data,
        )
        put.raise_for_status()


def _download_linux_wheels(dest_dir: pathlib.Path) -> list[pathlib.Path]:
    pip_exe = pathlib.Path(sys.executable)
    cmd = [
        str(pip_exe),
        "-m",
        "pip",
        "download",
        "--disable-pip-version-check",
        "--dest",
        str(dest_dir),
        "--platform",
        "manylinux2014_x86_64",
        "--python-version",
        "3.12",
        "--implementation",
        "cp",
        "--abi",
        "cp312",
        "--only-binary=:all:",
        *RUNTIME_PACKAGES,
    ]
    res = subprocess.run(cmd, text=True, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(f"pip download failed:\n{res.stderr}\n{res.stdout}")
    return sorted(dest_dir.glob("*.whl"))


def _unpack_wheels_to_rootfs(wheels: list[pathlib.Path], rootfs: pathlib.Path) -> None:
    site_pkgs = rootfs / "usr" / "local" / "lib" / "python3.12" / "site-packages"
    bin_dir = rootfs / "usr" / "local" / "bin"
    site_pkgs.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)

    for whl in wheels:
        with zipfile.ZipFile(whl, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                parts = member.filename.split("/")
                # Handle PEP 427 .data directories if present
                if len(parts) >= 2 and parts[0].endswith(".data"):
                    section = parts[1]
                    rel = pathlib.Path(*parts[2:])
                    if section in ("purelib", "platlib"):
                        target = site_pkgs / rel
                    elif section == "scripts":
                        target = bin_dir / rel
                    else:
                        continue
                else:
                    target = site_pkgs / member.filename

                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(member))


def _build_app_layer(project_root: pathlib.Path) -> tuple[bytes, str, str]:
    """Return (compressed_tar_gz, compressed_digest, uncompressed_diff_id)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = pathlib.Path(tmp)
        wheels_dir = tmp_path / "wheels"
        rootfs = tmp_path / "rootfs"
        wheels_dir.mkdir()
        rootfs.mkdir()

        print("  -> Downloading manylinux_x86_64 cp312 wheels...", flush=True)
        wheels = _download_linux_wheels(wheels_dir)
        print(f"  -> Unpacking {len(wheels)} wheels into /usr/local/lib/python3.12/site-packages...", flush=True)
        _unpack_wheels_to_rootfs(wheels, rootfs)

        # Copy ground_segment package into /app/ground_segment
        src_pkg = project_root / "ground_segment"
        dst_pkg = rootfs / "app" / "ground_segment"
        dst_pkg.mkdir(parents=True, exist_ok=True)
        for item in sorted(src_pkg.rglob("*")):
            if "__pycache__" in item.parts or item.suffix in (".pyc", ".pyo"):
                continue
            rel = item.relative_to(src_pkg)
            target = dst_pkg / rel
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)

        # Shared stdlib wire rules: astrokit/astrokit -> /app/astrokit
        src_ak = project_root.parent / "astrokit" / "astrokit"
        for item in sorted(src_ak.rglob("*")):
            if "__pycache__" in item.parts or item.suffix in (".pyc", ".pyo") or item.is_dir():
                continue
            target = rootfs / "app" / "astrokit" / item.relative_to(src_ak)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)

        (rootfs / "data").mkdir(parents=True, exist_ok=True)

        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for fs_item in sorted(rootfs.rglob("*")):
                arcname = fs_item.relative_to(rootfs).as_posix()
                ti = tarfile.TarInfo(name=arcname)
                ti.uid = 0
                ti.gid = 0
                ti.uname = "root"
                ti.gname = "root"
                ti.mtime = 1735689600
                if fs_item.is_dir():
                    ti.type = tarfile.DIRTYPE
                    ti.mode = 0o755
                    tf.addfile(ti)
                else:
                    raw = fs_item.read_bytes()
                    ti.type = tarfile.REGTYPE
                    ti.size = len(raw)
                    ti.mode = 0o755 if (arcname.startswith("usr/local/bin/") or fs_item.suffix == ".so") else 0o644
                    tf.addfile(ti, io.BytesIO(raw))

        uncompressed = tar_buf.getvalue()
        diff_id = "sha256:" + hashlib.sha256(uncompressed).hexdigest()

        gz_buf = io.BytesIO()
        with gzip.GzipFile(fileobj=gz_buf, mode="wb", mtime=1735689600) as gz:
            gz.write(uncompressed)
        compressed = gz_buf.getvalue()
        comp_digest = "sha256:" + hashlib.sha256(compressed).hexdigest()
        return compressed, comp_digest, diff_id


def _merge_env(existing: list[str], updates: dict[str, str]) -> list[str]:
    env_map: dict[str, str] = {}
    order: list[str] = []
    for entry in existing:
        if "=" in entry:
            k, v = entry.split("=", 1)
            env_map[k] = v
            if k not in order:
                order.append(k)
    for k, v in updates.items():
        env_map[k] = v
        if k not in order:
            order.append(k)
    return [f"{k}={env_map[k]}" for k in order]


def build_and_push(acr_login_server: str, acr_user: str, acr_password: str, repo: str, tag: str) -> str:
    project_root = pathlib.Path(__file__).resolve().parent.parent
    hub = RegistryClient("https://registry-1.docker.io")
    acr = RegistryClient(f"https://{acr_login_server}", username=acr_user, password=acr_password)

    try:
        print("[1/5] Resolving python:3.12-slim (linux/amd64) from Docker Hub...", flush=True)
        idx_resp = hub.request(
            "GET",
            "/v2/library/python/manifests/3.12-slim",
            scope_key="python:pull",
            headers={"Accept": MANIFEST_ACCEPT},
        )
        idx_resp.raise_for_status()
        idx_json = idx_resp.json()

        if "manifests" in idx_json:
            amd64_entry = next(
                m
                for m in idx_json["manifests"]
                if m.get("platform", {}).get("os") == "linux"
                and m.get("platform", {}).get("architecture") == "amd64"
            )
            m_resp = hub.request(
                "GET",
                f"/v2/library/python/manifests/{amd64_entry['digest']}",
                scope_key="python:pull",
                headers={"Accept": MANIFEST_ACCEPT},
            )
            m_resp.raise_for_status()
            base_manifest = m_resp.json()
        else:
            base_manifest = idx_json

        manifest_media_type = base_manifest.get("mediaType", "application/vnd.oci.image.manifest.v1+json")
        is_oci = "oci" in manifest_media_type
        layer_media_type = (
            "application/vnd.oci.image.layer.v1.tar+gzip"
            if is_oci
            else "application/vnd.docker.image.rootfs.diff.tar.gzip"
        )
        config_media_type = base_manifest["config"].get(
            "mediaType",
            "application/vnd.oci.image.config.v1+json"
            if is_oci
            else "application/vnd.docker.container.image.v1+json",
        )

        cfg_digest = base_manifest["config"]["digest"]
        cfg_resp = hub.request("GET", f"/v2/library/python/blobs/{cfg_digest}", scope_key="python:pull")
        cfg_resp.raise_for_status()
        config_obj: dict[str, Any] = cfg_resp.json()

        print("[2/5] Building linux/amd64 application & wheels layer locally (no Docker daemon)...", flush=True)
        app_layer_bytes, app_layer_digest, app_diff_id = _build_app_layer(project_root)
        print(f"  -> Built app layer ({len(app_layer_bytes) / (1024 * 1024):.1f} MiB, {app_layer_digest[:19]}...)", flush=True)

        print(f"[3/5] Syncing {len(base_manifest['layers'])} base layers to {acr_login_server}/{repo}...", flush=True)
        for idx, layer in enumerate(base_manifest["layers"], start=1):
            ldigest = layer["digest"]
            if acr.blob_exists(repo, ldigest):
                print(f"  -> Base layer {idx}/{len(base_manifest['layers'])} already cached in ACR", flush=True)
                continue
            print(f"  -> Copying base layer {idx}/{len(base_manifest['layers'])} ({layer.get('size', 0) / (1024 * 1024):.1f} MiB)...", flush=True)
            b_resp = hub.request("GET", f"/v2/library/python/blobs/{ldigest}", scope_key="python:pull")
            b_resp.raise_for_status()
            acr.upload_blob(repo, b_resp.content, ldigest)

        print("[4/5] Uploading application layer & OCI image config...", flush=True)
        acr.upload_blob(repo, app_layer_bytes, app_layer_digest)

        config_obj.setdefault("rootfs", {"type": "layers", "diff_ids": []})["diff_ids"].append(app_diff_id)
        ccfg = config_obj.setdefault("config", {})
        ccfg["WorkingDir"] = "/app"
        ccfg["Env"] = _merge_env(
            ccfg.get("Env") or [],
            {
                "PYTHONUNBUFFERED": "1",
                "PYTHONPATH": "/app",
                "HOST": "0.0.0.0",
                "PORT": "8080",
                "DB_PATH": "/data/ground_segment.db",
                "SSL_CERT_FILE": "/usr/local/lib/python3.12/site-packages/certifi/cacert.pem",
                "PGSSLROOTCERT": "/usr/local/lib/python3.12/site-packages/certifi/cacert.pem",
            },
        )
        ccfg["ExposedPorts"] = {"8080/tcp": {}}
        ccfg["Cmd"] = ["python3", "-m", "ground_segment.supervisor"]

        new_cfg_bytes = json.dumps(config_obj, separators=(",", ":")).encode("utf-8")
        new_cfg_digest = "sha256:" + hashlib.sha256(new_cfg_bytes).hexdigest()
        acr.upload_blob(repo, new_cfg_bytes, new_cfg_digest)

        new_manifest = {
            "schemaVersion": 2,
            "mediaType": manifest_media_type,
            "config": {
                "mediaType": config_media_type,
                "size": len(new_cfg_bytes),
                "digest": new_cfg_digest,
            },
            "layers": [
                *base_manifest["layers"],
                {
                    "mediaType": layer_media_type,
                    "size": len(app_layer_bytes),
                    "digest": app_layer_digest,
                },
            ],
        }
        manifest_bytes = json.dumps(new_manifest, indent=2).encode("utf-8")

        print(f"[5/5] Pushing manifest {acr_login_server}/{repo}:{tag}...", flush=True)
        put_m = acr.request(
            "PUT",
            f"/v2/{repo}/manifests/{tag}",
            scope_key=f"{repo}:push",
            headers={"Content-Type": manifest_media_type},
            content=manifest_bytes,
        )
        put_m.raise_for_status()
        full_ref = f"{acr_login_server}/{repo}:{tag}"
        print(f"SUCCESS: Pushed {full_ref}", flush=True)
        return full_ref
    finally:
        hub.close()
        acr.close()


if __name__ == "__main__":
    server = os.environ["ACR_LOGIN_SERVER"]
    user = os.environ["ACR_USERNAME"]
    pwd = os.environ["ACR_PASSWORD"]
    repo_name = os.environ.get("ACR_REPO", "ground-segment")
    image_tag = os.environ.get("IMAGE_TAG", "v1")
    build_and_push(server, user, pwd, repo_name, image_tag)
