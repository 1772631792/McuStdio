"""发布 GitHub Release：python release.py

直接调用 GitHub API 上传 dist/ 产物（Mcu_Studio.exe、便携版 zip、OpenOCD.zip、
SHA256SUMS.txt），不依赖 gh CLI。代理默认取 HTTPS_PROXY，取不到时用本机
127.0.0.1:7897（Clash）；可用 --no-proxy 关闭。

令牌顺序：GH_TOKEN / GITHUB_TOKEN / MCUSTUDIO_TOKEN，最后回退到
git credential fill（只读取已保存凭据，不执行 git 操作）。

用法：
    python release.py --dry-run     # 只检查令牌、产物和连通性
    python release.py               # 创建 / 复用 v{版本} Release 并上传
    python release.py --version 2.5.7
    python release.py --tag v2.5.7
    python release.py --commit      # 先 git add/commit/push 当前改动
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
API = "https://api.github.com"
UPLOAD = "https://uploads.github.com"
DEFAULT_REPO = "1772631792/McuStdio"
DEFAULT_PROXY = "http://127.0.0.1:7897"
TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "MCUSTUDIO_TOKEN")


class ReleaseError(RuntimeError):
    pass


def read_version(override: str | None = None) -> str:
    if override:
        return override.lstrip("vV")
    init_file = ROOT / "mcu_studio" / "__init__.py"
    if init_file.is_file():
        match = re.search(r'__version__\s*=\s*"([0-9][^"]*)"', init_file.read_text(encoding="utf-8"))
        if match:
            return match.group(1)
    archives = sorted(DIST.glob("Mcu_Studio_Portable_v*.zip"))
    if not archives:
        raise ReleaseError("没有可用版本：用 --version 指定，或先打包")
    match = re.search(r"Mcu_Studio_Portable_v([0-9.]+)\.zip", archives[-1].name)
    if not match:
        raise ReleaseError(f"无法从 {archives[-1].name} 解析版本号")
    return match.group(1)


def collect_assets(version: str) -> list[Path]:
    assets = [
        DIST / "Mcu_Studio.exe",
        DIST / f"Mcu_Studio_Portable_v{version}.zip",
        ROOT / "runtime" / "OpenOCD.zip",
    ]
    missing = [str(path) for path in assets if not path.is_file()]
    if missing:
        raise ReleaseError(
            "缺少发布产物：\n  " + "\n  ".join(missing) + "\n"
            "请先运行 python build.py、python build_portable.py 并生成便携版 zip。"
        )
    return assets


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_checksums(assets: list[Path]) -> Path:
    sums_path = DIST / "SHA256SUMS.txt"
    sums_path.write_text(
        "".join(f"{sha256_of(path)}  {path.name}\n" for path in assets),
        encoding="ascii",
    )
    return sums_path


def sync_notes_hashes(version: str, assets: list[Path], *, write: bool) -> tuple[Path | None, str]:
    notes = ROOT / "docs" / "releases" / f"RELEASE_NOTES_V{version}.md"
    if not notes.is_file():
        return None, ""
    text = notes.read_text(encoding="utf-8")
    for path in assets:
        digest = sha256_of(path)
        pattern = re.compile(rf"(`{re.escape(path.name)}`:\s*`)[0-9A-Fa-f]*(`)")
        if pattern.search(text):
            text = pattern.sub(rf"\g<1>{digest}\g<2>", text)
    if "## SHA256" not in text:
        rows = "\n".join(f"- `{path.name}`: `{sha256_of(path)}`" for path in assets)
        text += f"\n\n## SHA256\n\n{rows}\n"
    if write:
        notes.write_text(text, encoding="utf-8", newline="\n")
    return notes, text


def release_body(version: str, notes_text: str, assets: list[Path]) -> str:
    rows = "\n".join(
        f"| `{path.name}` | {path.stat().st_size / (1024 * 1024):.1f} MB |"
        for path in assets
    )
    if notes_text.strip():
        body = notes_text.strip()
    else:
        body = f"**MCU Live Watch Studio V{version}** — Cortex-M 实时变量监视、在线调参、波形/FFT 与烧录工具。"
    if "### 下载" not in body:
        body += (
            "\n\n### 下载\n\n| 文件 | 大小 |\n| --- | --- |\n"
            + rows
            + "\n| `SHA256SUMS.txt` | 校验值 |\n"
        )
    return body


def find_token() -> tuple[str, str]:
    for name in TOKEN_ENV:
        value = os.environ.get(name, "").strip()
        if value:
            return value, name
    try:
        result = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError(f"读取 git 凭据失败：{exc}") from exc
    for line in result.stdout.splitlines():
        if line.startswith("password="):
            value = line.split("=", 1)[1].strip()
            if value:
                return value, "git credential"
    raise ReleaseError(
        "未找到 GitHub 令牌：设置 GH_TOKEN，或先在本机完成一次 GitHub 登录 / push。"
    )


def build_opener(proxy: str | None) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def request(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    token: str,
    payload: dict | bytes | None = None,
    content_type: str = "application/json",
    timeout: float = 600,
) -> tuple[int, dict | list]:
    if payload is None:
        body = None
    elif isinstance(payload, bytes):
        body = payload
    else:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "McuStudio-release")
    if body is not None:
        req.add_header("Content-Type", content_type)
    try:
        with opener.open(req, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise ReleaseError(f"{method} {url} -> HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise ReleaseError(f"{method} {url} 连接失败：{exc.reason}") from exc


def ensure_release(
    opener: urllib.request.OpenerDirector,
    repo: str,
    tag: str,
    title: str,
    body: str,
    token: str,
) -> dict:
    url = f"{API}/repos/{repo}/releases"
    payload = {
        "tag_name": tag,
        "target_commitish": "main",
        "name": title,
        "body": body,
        "draft": False,
        "prerelease": False,
    }
    try:
        _status, data = request(opener, "POST", url, token, payload)
        if isinstance(data, dict):
            print(f"已创建 Release：{data.get('html_url')}")
            return data
    except ReleaseError as exc:
        text = str(exc)
        if "HTTP 422" not in text or "already_exists" not in text:
            raise
    _status, data = request(opener, "GET", f"{API}/repos/{repo}/releases/tags/{tag}", token)
    if not isinstance(data, dict) or not data.get("id"):
        raise ReleaseError("读取已存在的 Release 失败")
    release_id = data["id"]
    _status, updated = request(
        opener,
        "PATCH",
        f"{API}/repos/{repo}/releases/{release_id}",
        token,
        {"name": title, "body": body},
    )
    if isinstance(updated, dict):
        print(f"Release {tag} 已存在，已更新说明 #{release_id}")
        return updated
    print(f"Release {tag} 已存在，复用 #{release_id}")
    return data


def delete_asset(
    opener: urllib.request.OpenerDirector,
    repo: str,
    release_id: int,
    name: str,
    token: str,
) -> None:
    _status, assets = request(
        opener, "GET", f"{API}/repos/{repo}/releases/{release_id}/assets", token
    )
    if not isinstance(assets, list):
        return
    for asset in assets:
        if asset.get("name") == name:
            request(opener, "DELETE", asset["url"], token)
            print(f"  覆盖旧附件 {name}")


def _curl_upload(
    curl: str, url: str, path: Path, token: str, proxy: str | None, timeout: float
) -> dict:
    with tempfile.NamedTemporaryFile("w", delete=False, suffix=".json") as handle:
        response_path = handle.name
    cmd = [
        curl, "-sS", "--fail-with-body", "-X", "POST",
        "-H", f"Authorization: Bearer {token}",
        "-H", "Accept: application/vnd.github+json",
        "-H", "X-GitHub-Api-Version: 2022-11-28",
        "-H", "Content-Type: application/octet-stream",
        "--data-binary", f"@{path}",
        "--max-time", str(int(timeout)),
        "-o", response_path,
        "-w", "%{http_code} %{speed_upload}",
        url,
    ]
    if proxy:
        cmd[1:1] = ["--proxy", proxy]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
        parts = result.stdout.strip().split()
        code = parts[0] if parts else ""
        speed = float(parts[1]) if len(parts) > 1 else 0.0
        if result.returncode != 0 or not code.startswith("2"):
            detail = Path(response_path).read_text("utf-8", "replace")[:300]
            raise ReleaseError(f"上传 {path.name} 失败：HTTP {code} {detail}")
        data = json.loads(Path(response_path).read_text("utf-8") or "{}")
        if speed:
            print(f"  curl 上传速度 {speed / 1024:.0f} KB/s")
        return data if isinstance(data, dict) else {}
    finally:
        try:
            os.remove(response_path)
        except OSError:
            pass


def upload_asset(
    opener: urllib.request.OpenerDirector,
    repo: str,
    release_id: int,
    path: Path,
    token: str,
    timeout: float = 600,
    proxy: str | None = None,
) -> dict:
    delete_asset(opener, repo, release_id, path.name, token)
    url = (
        f"{UPLOAD}/repos/{repo}/releases/{release_id}/assets?"
        + urllib.parse.urlencode({"name": path.name})
    )
    curl = shutil.which("curl")
    if curl:
        return _curl_upload(curl, url, path, token, proxy, timeout)
    _status, data = request(
        opener, "POST", url, token, path.read_bytes(), "application/octet-stream", timeout
    )
    if not isinstance(data, dict):
        raise ReleaseError(f"上传 {path.name} 返回异常")
    return data


def uploaded_names(
    opener: urllib.request.OpenerDirector, repo: str, release_id: int, token: str
) -> set[str]:
    _status, assets = request(
        opener, "GET", f"{API}/repos/{repo}/releases/{release_id}/assets", token
    )
    if not isinstance(assets, list):
        return set()
    return {asset.get("name") for asset in assets if asset.get("state") == "uploaded"}


def git_commit_push(version: str, message: str | None = None) -> None:
    def run(args: list[str]) -> None:
        result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True)
        output = (result.stdout + result.stderr).strip()
        if output:
            print(output)
        if result.returncode != 0:
            raise ReleaseError(f"{' '.join(args)} 失败（返回码 {result.returncode}）")

    run(["git", "add", "-A"])
    staged = subprocess.run(
        ["git", "diff", "--cached", "--quiet"], cwd=ROOT, capture_output=True
    )
    if staged.returncode == 0:
        print("没有需要提交的改动")
    else:
        run(["git", "commit", "-m", message or f"发布 V{version}"])
    run(["git", "push", "origin", "main"])


def git_tag_push(tag: str) -> None:
    exists = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
        cwd=ROOT, capture_output=True,
    )
    if exists.returncode != 0:
        result = subprocess.run(["git", "tag", tag], cwd=ROOT, capture_output=True, text=True)
        if result.returncode != 0:
            raise ReleaseError(f"git tag {tag} 失败：{result.stderr.strip()}")
        print(f"已创建本地标签 {tag}")
    result = subprocess.run(
        ["git", "push", "origin", tag], cwd=ROOT, capture_output=True, text=True
    )
    print((result.stdout + result.stderr).strip())
    if result.returncode != 0:
        raise ReleaseError(f"git push origin {tag} 失败")


def main() -> None:
    parser = argparse.ArgumentParser(description="发布 MCU Live Watch Studio GitHub Release")
    parser.add_argument("--version", help="版本号，默认读取 mcu_studio/__init__.py")
    parser.add_argument("--tag", help="Release tag，默认 v{版本}")
    parser.add_argument("--title", help="Release 标题，默认 MCU Live Watch Studio V{版本}")
    parser.add_argument("--notes", help="Markdown 发布说明路径，默认 docs/releases/RELEASE_NOTES_V{版本}.md")
    parser.add_argument("--repo", default=os.environ.get("MCUSTUDIO_REPO", DEFAULT_REPO))
    parser.add_argument("--proxy", default=os.environ.get("HTTPS_PROXY") or DEFAULT_PROXY)
    parser.add_argument("--no-proxy", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="只检查，不写文件、不创建 Release")
    parser.add_argument("--skip-existing", action="store_true", help="跳过已上传的同名附件")
    parser.add_argument("--commit", action="store_true", help="发布前 git add/commit/push 当前改动")
    parser.add_argument("--message", help="--commit 使用的提交信息，默认 发布 V{版本}")
    parser.add_argument("--timeout", type=float, default=1800, help="单个附件上传超时秒数")
    parser.add_argument("--retries", type=int, default=3, help="附件上传失败重试次数")
    args = parser.parse_args()

    proxy = None if args.no_proxy else args.proxy
    token, token_source = find_token()
    opener = build_opener(proxy)
    version = read_version(args.version)
    tag = args.tag or f"v{version}"
    title = args.title or f"MCU Live Watch Studio V{version}"
    assets = collect_assets(version)
    notes_path, notes_text = sync_notes_hashes(version, assets, write=False)
    if args.notes:
        notes_path = Path(args.notes)
        notes_text = notes_path.read_text(encoding="utf-8")

    print(f"仓库：{args.repo}")
    print(f"版本：{version}（tag {tag}）")
    print(f"代理：{proxy or '直连'}")
    print(f"令牌：来自 {token_source}（已隐藏）")
    for path in assets:
        print(f"附件：{path.name}  {path.stat().st_size / (1024 * 1024):.2f} MB  {sha256_of(path)}")
    if notes_path:
        print(f"发布说明：{notes_path.relative_to(ROOT)}")

    if not args.dry_run:
        if args.notes and notes_path:
            pass
        else:
            _path, _text = sync_notes_hashes(version, assets, write=True)
            notes_text = _text
        sums_path = write_checksums(assets)
        print(f"校验文件：{sums_path.relative_to(ROOT)}")
        upload_assets = assets + [sums_path]
        if args.commit:
            git_commit_push(version, args.message)
            git_tag_push(tag)
    else:
        upload_assets = assets

    _status, repo_info = request(opener, "GET", f"{API}/repos/{args.repo}", token)
    if not isinstance(repo_info, dict):
        raise ReleaseError("仓库信息读取失败")
    print(f"连通性：HTTP {_status} · {repo_info.get('full_name')}")

    if args.dry_run:
        print("dry-run：未写校验文件、未提交、未创建 Release，也未上传附件。")
        return

    body = release_body(version, notes_text, upload_assets)
    release = ensure_release(opener, args.repo, tag, title, body, token)
    release_id = int(release["id"])
    print(f"Release #{release_id} · {release.get('html_url')}")

    done = uploaded_names(opener, args.repo, release_id, token) if args.skip_existing else set()
    for path in upload_assets:
        if path.name in done:
            print(f"  跳过已上传 {path.name}")
            continue
        for attempt in range(1, max(1, args.retries) + 1):
            try:
                data = upload_asset(
                    opener, args.repo, release_id, path, token, args.timeout, proxy=proxy
                )
            except ReleaseError as exc:
                if attempt >= args.retries:
                    raise
                print(f"  {path.name} 上传失败（{str(exc)[:120]}），第 {attempt} 次重试…")
                time.sleep(3)
            else:
                print(f"  已上传 {path.name}（{data.get('size', 0) / (1024 * 1024):.1f} MB）")
                break

    print(f"\n完成：{release.get('html_url')}")
    print("提示：Release 附件由 GitHub 直接托管，不需要 git push 产物文件。")


if __name__ == "__main__":
    try:
        main()
    except ReleaseError as exc:
        print(f"发布失败：{exc}", file=sys.stderr)
        sys.exit(1)
