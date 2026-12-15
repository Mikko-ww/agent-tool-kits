#!/usr/bin/env bash
set -euo pipefail

if ! command -v uv >/dev/null 2>&1; then
  echo "未找到 uv。请先安装 uv：https://docs.astral.sh/uv/getting-started/installation/" >&2
  exit 1
fi

TOKEN="${ATKITS_GITHUB_TOKEN:-${GITHUB_TOKEN:-${GH_TOKEN:-}}}"
if [[ -z "$TOKEN" ]]; then
  echo "缺少 GitHub token。请设置 ATKITS_GITHUB_TOKEN、GITHUB_TOKEN 或 GH_TOKEN。" >&2
  exit 1
fi

REPO="${ATKITS_REGISTRY_REPO:-Mikko-ww/agent-tool-kits}"

WHEEL=""
trap 'rm -f "${WHEEL:-}"' EXIT

WHEEL="$(python3 - "$TOKEN" "$REPO" <<'PY'
import hashlib
import json
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

token = sys.argv[1]
repo = sys.argv[2]


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if request is None:
            return None
        if urlsplit(req.full_url).netloc != urlsplit(newurl).netloc:
            for header_map in (request.headers, request.unredirected_hdrs):
                header_map.pop("Authorization", None)
        return request


opener = urllib.request.build_opener(_SafeRedirectHandler)
headers = {
    "Authorization": f"Bearer {token}",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "atkits-installer",
}

cli_releases = []
page = 1
while True:
    url = f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(request, timeout=30) as response:
            releases = json.load(response)
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"无法读取 GitHub Releases：HTTP {exc.code}") from exc
    if not releases:
        break
    for release in releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        tag = release.get("tag_name", "")
        if not tag.startswith("cli-v"):
            continue
        ver = tag.removeprefix("cli-v")
        if re.fullmatch(r"\d+(?:\.\d+)*", ver):
            cli_releases.append((ver, release))
    if len(releases) < 100:
        break
    page += 1

if not cli_releases:
    raise SystemExit("没有找到稳定版 CLI Release")


def version_key(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))


version, release = max(cli_releases, key=lambda item: version_key(item[0]))
assets = release.get("assets", [])
wheel_asset = next((asset for asset in assets if asset.get("name", "").endswith(".whl")), None)
if wheel_asset is None:
    raise SystemExit(f"Release {release.get('tag_name')} 没有 wheel 资产")

asset_id = wheel_asset["id"]
asset_url = f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}"
request = urllib.request.Request(
    asset_url,
    headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/octet-stream",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "atkits-installer",
    },
)
digest = wheel_asset.get("sha256") or wheel_asset.get("digest")
if isinstance(digest, str) and digest.startswith("sha256:"):
    digest = digest.removeprefix("sha256:")
if not isinstance(digest, str) or not digest:
    raise SystemExit("GitHub Release 资产缺少 sha256/digest，拒绝安装")

destination = None
try:
    with opener.open(request, timeout=60) as response:
        with tempfile.NamedTemporaryFile(
            prefix=f"atkits-{version}-", suffix=".whl", delete=False
        ) as file_handle:
            destination = Path(file_handle.name)
            shutil.copyfileobj(response, file_handle, length=64 * 1024)
except urllib.error.HTTPError as exc:
    if destination is not None:
        destination.unlink(missing_ok=True)
    raise SystemExit(f"无法下载 CLI wheel：HTTP {exc.code}") from exc
except Exception:
    if destination is not None:
        destination.unlink(missing_ok=True)
    raise

hasher = hashlib.sha256()
with destination.open("rb") as file_handle:
    for chunk in iter(lambda: file_handle.read(1024 * 1024), b""):
        hasher.update(chunk)
actual_hash = hasher.hexdigest()
if actual_hash != digest:
    destination.unlink(missing_ok=True)
    raise SystemExit(
        f"CLI wheel 校验失败：expected {digest}, got {actual_hash}"
    )

print(destination)
PY
)"

uv tool install --force "$WHEEL"
atkits --version
