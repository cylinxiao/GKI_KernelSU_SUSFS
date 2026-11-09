#!/usr/bin/env python3
"""取得 KPM 修补用的 kptools 和 kpimg，按 config.KPM_ASSETS 里固定的 sha256 校验。

优先用仓库里自带的那份（.github/workflows/kpm/<版本>/），不用联网：上游 release 直链曾
整段时间返回 504，编完十几分钟的内核卡在这一步。仓库里的缺失或校验不过时才下载：
先走 GitHub API，失败再用 release 直链。sha256 对不上的内容（比如 504 错误网页）一律不保存。

用法: python3 kpm_tools.py <保存目录>    只下载（用于更新仓库里那份）
"""
import hashlib
import http.client
import json
import logging
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).parent))

from config import KPM_ASSETS, KPM_PATCH_BASE_URL, KPM_PATCH_REPO, KPM_PATCH_TAG  # noqa: E402

logger = logging.getLogger(__name__)

API_RELEASE_URL = f"https://api.github.com/repos/{KPM_PATCH_REPO}/releases/tags/{KPM_PATCH_TAG}"
VENDORED_DIR = Path(__file__).resolve().parent.parent / "kpm" / KPM_PATCH_TAG
ATTEMPTS = 4
RETRY_DELAY = 20
TIMEOUT = 120
USER_AGENT = "gki-kpm-tools"
NET_ERRORS = (OSError, http.client.HTTPException, ValueError)

Fetch = Callable[[urllib.request.Request], bytes]


def http_get(req: urllib.request.Request) -> bytes:
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def _request(url: str, accept: str, token: Optional[str]) -> urllib.request.Request:
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": USER_AGENT})
    if token:
        # 不随重定向转发：资产最终在带签名的存储地址上，令牌既不该发过去，多带了也会被拒
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    return req


def _api_asset_urls(fetch: Fetch, token: Optional[str]) -> dict:
    release = json.loads(fetch(_request(API_RELEASE_URL, "application/vnd.github+json", token)))
    return {a["name"]: a["url"] for a in release.get("assets", [])}


def _candidates(asset: str, fetch: Fetch, token: Optional[str], cache: dict) -> list:
    if "api" not in cache:
        try:
            cache["api"] = _api_asset_urls(fetch, token)
        except (*NET_ERRORS, KeyError, TypeError, AttributeError) as e:  # 后几种: 返回的 JSON 结构不对
            logger.warning("查询 %s 的 release 失败: %s", KPM_PATCH_TAG, e)
    urls = []
    api_url = cache.get("api", {}).get(asset)
    if api_url:
        urls.append(("API", _request(api_url, "application/octet-stream", token)))
    urls.append(("release 直链", _request(f"{KPM_PATCH_BASE_URL}/{asset}", "*/*", None)))
    return urls


def _download(asset: str, digest: str, fetch: Fetch, token: Optional[str],
              sleep: Callable[[float], None], cache: dict) -> bytes:
    for attempt in range(ATTEMPTS):
        if attempt:
            sleep(RETRY_DELAY)
        errors = []
        for label, req in _candidates(asset, fetch, token, cache):
            try:
                data = fetch(req)
            except NET_ERRORS as e:
                errors.append(f"{label}: {e}")
                continue
            actual = hashlib.sha256(data).hexdigest()
            if actual == digest:
                logger.info("已下载 %s（%s，%d 字节，sha256 一致）", asset, label, len(data))
                return data
            head = data[:60].decode("ascii", errors="replace")
            errors.append(f"{label}: sha256 不符（{len(data)} 字节，开头 {head!r}）")
        logger.warning("第 %d/%d 轮下载 %s 失败: %s", attempt + 1, ATTEMPTS, asset, "；".join(errors))
    raise RuntimeError(f"下载 {asset} 失败（试了 {ATTEMPTS} 轮），最后一轮: {'；'.join(errors)}")


def _verified(path: Path, digest: str) -> bool:
    return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest


def _save(dest: Path, name: str, data: bytes) -> Path:
    fd, tmp = tempfile.mkstemp(dir=dest, prefix=f".{name}-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o755)
        target = dest / name
        os.replace(tmp, target)
        return target
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def fetch_kpm_tools(dest: Path, token: Optional[str] = None, fetch: Fetch = http_get,
                    sleep: Callable[[float], None] = time.sleep, assets: Optional[dict] = None) -> dict:
    """确保 dest 里有校验通过的 kptools 和 kpimg，返回 {本地文件名: 路径}。"""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    cache: dict = {}
    paths = {}
    for name, (asset, digest) in (assets or KPM_ASSETS).items():
        target = dest / name
        if _verified(target, digest):
            paths[name] = target
            continue
        paths[name] = _save(dest, name, _download(asset, digest, fetch, token, sleep, cache))
    return paths


def vendored_tools(directory: Path, assets: Optional[dict] = None) -> Optional[dict]:
    """仓库自带的文件都在且 sha256 一致时返回 {本地文件名: 路径}，否则 None。"""
    paths = {name: Path(directory) / name for name in (assets or KPM_ASSETS)}
    ok = all(_verified(paths[name], digest) for name, (_asset, digest) in (assets or KPM_ASSETS).items())
    return paths if ok else None


def ensure_kpm_tools(cache_dir: Path, vendored: Path = VENDORED_DIR, token: Optional[str] = None,
                     fetch: Fetch = http_get, sleep: Callable[[float], None] = time.sleep,
                     assets: Optional[dict] = None) -> dict:
    """优先用仓库自带的那份；缺失或校验不过时下载到 cache_dir。"""
    paths = vendored_tools(vendored, assets)
    if paths:
        logger.info("用仓库自带的 KPM 工具: %s（sha256 一致）", vendored)
        return paths
    logger.warning("仓库里没有可用的 KPM 工具（%s），改为下载", vendored)
    return fetch_kpm_tools(cache_dir, token=token, fetch=fetch, sleep=sleep, assets=assets)


def main(argv: Optional[list] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        logger.error("用法: kpm_tools.py <保存目录>")
        return 2
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    try:
        paths = fetch_kpm_tools(Path(args[0]), token=token)
    except (RuntimeError, OSError) as e:
        logger.error("%s", e)
        return 1
    for name, path in paths.items():
        logger.info("%s: %s", name, path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
