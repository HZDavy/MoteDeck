"""GitHub release discovery and verified package download.

The desktop UI checks on request and once per day after startup. Downloads
remain user initiated; this module never embeds a GitHub credential or
launches a downloaded file. A release is eligible only when its
portable package and ``SHA256SUMS.txt`` agree on one internal application
version; repository tags are deliberately not used as application versions.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional


REPOSITORY_OWNER = "HZDavy"
REPOSITORY_NAME = "MoteDeck"
REPOSITORY_SLUG = f"{REPOSITORY_OWNER}/{REPOSITORY_NAME}"
RELEASES_PAGE_URL = f"https://github.com/{REPOSITORY_SLUG}/releases"
RELEASES_API_URL = (
    f"https://api.github.com/repos/{REPOSITORY_SLUG}/releases?per_page=30"
)
WEBSITE_URL = f"https://{REPOSITORY_OWNER.lower()}.github.io/{REPOSITORY_NAME}/"
WEBSITE_GUIDE_URL = f"{WEBSITE_URL}#guide"
AUTHOR_URL = f"https://github.com/{REPOSITORY_OWNER}"
LICENSE_URL = f"https://github.com/{REPOSITORY_SLUG}/blob/main/LICENSE.md"

NETWORK_TIMEOUT_SECONDS = 10.0
# 发布说明图片走 raw.githubusercontent.com，部分代理节点首次取图要十几秒。
RELEASE_IMAGE_TIMEOUT_SECONDS = 12.0
MAX_RELEASES_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_RELEASE_COUNT = 50
MAX_RELEASE_PAGES = 10
MAX_RELEASE_NOTES_CHARS = 12_000
MAX_MANIFEST_BYTES = 64 * 1024
MAX_PACKAGE_BYTES = 1024 * 1024 * 1024
DOWNLOAD_CHUNK_BYTES = 256 * 1024

_LOGGER = logging.getLogger(__name__)

_ALLOWED_NETWORK_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        # 发布说明里的图片会重定向到这些 GitHub 图片 CDN。
        "raw.githubusercontent.com",
        "user-images.githubusercontent.com",
        "private-user-images.githubusercontent.com",
        "camo.githubusercontent.com",
        "github-production-user-asset-6210df.s3.amazonaws.com",
    }
)
_VERSION_TEXT_PATTERN = (
    r"(?:0|[1-9][0-9]*)\."
    r"(?:0|[1-9][0-9]*)\."
    r"(?:0|[1-9][0-9]*)"
    r"(?:-candidate(?:\.(?:0|[1-9][0-9]*))?)?"
)
_VERSION_PATTERN = re.compile(
    r"^(?P<major>0|[1-9][0-9]*)\."
    r"(?P<minor>0|[1-9][0-9]*)\."
    r"(?P<patch>0|[1-9][0-9]*)"
    r"(?:-candidate(?:\.(?P<candidate>0|[1-9][0-9]*))?)?$"
)
_PORTABLE_PATTERN = re.compile(
    rf"^(?:MoteDeck|RemoteMicRC003)-(?P<version>{_VERSION_TEXT_PATTERN})-portable-unsigned\.zip$"
)
_CHINESE_PORTABLE_PATTERN = re.compile(
    rf"^MoteDeck(?:\+-Windows)?-(?P<version>{_VERSION_TEXT_PATTERN})-免安装\.zip$"
)
_SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
_MANIFEST_LINE_PATTERN = re.compile(
    r"^(?P<hash>[0-9a-f]{64})  (?P<name>[^\\/\r\n]+)$"
)
# 插件包资产：新发布约定带版本号（MoteDeck2Vokie-<版本>.zip），旧发布沿用固定名。
_PLUGIN_VERSIONED_PATTERN = re.compile(
    rf"^MoteDeck2Vokie-(?P<version>{_VERSION_TEXT_PATTERN})\.zip$"
)
_PLUGIN_FIXED_ASSET_NAME = "MoteDeck2Vokie.zip"
MAX_PLUGIN_PACKAGE_BYTES = 32 * 1024 * 1024

# 更新说明里允许加载的图片域名：GitHub 自带附件与图片 CDN。
# 其它域名的图片一律忽略，不在更新弹窗里发起网络请求。
RELEASE_IMAGE_HOSTS = frozenset(
    {
        "github.com",
        "raw.githubusercontent.com",
        "user-images.githubusercontent.com",
        "private-user-images.githubusercontent.com",
        "objects.githubusercontent.com",
        "camo.githubusercontent.com",
        "github-production-user-asset-6210df.s3.amazonaws.com",
    }
)
_MARKDOWN_IMAGE_PATTERN = re.compile(
    r"!\[[^\]]*\]\(\s*<?(?P<url>https://[^\s)>]+)>?(?:\s+\"[^\"]*\")?\s*\)"
)
_HTML_IMAGE_PATTERN = re.compile(
    r"<img\b[^>]*?\bsrc\s*=\s*(?P<quote>[\"'])(?P<url>https://[^\"']+)(?P=quote)[^>]*>",
    re.IGNORECASE,
)
_HEADING_LINE_PATTERN = re.compile(r"^\s{0,3}(?P<level>#{1,6})\s+(?P<text>.*?)\s*#*\s*$")
_BULLET_LINE_PATTERN = re.compile(r"^\s{0,6}[-*+]\s+(?P<text>.*\S)\s*$")
_ORDERED_LINE_PATTERN = re.compile(
    r"^\s{0,6}(?P<number>\d{1,3})[.)]\s+(?P<text>.*\S)\s*$"
)
# 安装器启动后等待其退出的清理线程：结束后删除安装包，失败时重试。
_INSTALLER_DELETE_RETRIES = 120
MAX_RELEASE_IMAGE_BYTES = 8 * 1024 * 1024


class ApplicationUpdateError(RuntimeError):
    """A sanitized, user-displayable update failure with a stable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = str(code)
        super().__init__(message)


class ApplicationUpdateCancelled(ApplicationUpdateError):
    def __init__(self) -> None:
        super().__init__("cancelled", "下载已取消。")


class UpdateCheckOutcome(Enum):
    UPDATE_AVAILABLE = "update_available"
    CURRENT = "current"
    LOCAL_NEWER = "local_newer"


class PackageKind(Enum):
    INSTALLER = "installer"
    PORTABLE = "portable"


@functools.total_ordering
@dataclass(frozen=True, eq=False)
class ApplicationVersion:
    text: str
    major: int
    minor: int
    patch: int
    candidate: Optional[int]

    @property
    def is_prerelease(self) -> bool:
        return self.candidate is not None

    @property
    def sort_key(self) -> tuple[int, int, int, int, int]:
        return (
            self.major,
            self.minor,
            self.patch,
            0 if self.is_prerelease else 1,
            self.candidate or 0,
        )

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, ApplicationVersion):
            return NotImplemented
        return self.sort_key < other.sort_key

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ApplicationVersion):
            return NotImplemented
        return self.sort_key == other.sort_key


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    size: int
    download_url: str
    github_sha256: Optional[str]


@dataclass(frozen=True)
class ApplicationRelease:
    version: ApplicationVersion
    release_url: str
    notes: str
    installer: Optional[ReleaseAsset]
    portable: Optional[ReleaseAsset]
    # 校验清单是可选的；缺失时只依赖 GitHub 返回的文件摘要（如果有）。
    manifest: Optional[ReleaseAsset]

    def package_for(self, kind: PackageKind) -> ReleaseAsset:
        if kind is PackageKind.INSTALLER and self.installer is not None:
            return self.installer
        if self.portable is not None:
            return self.portable
        if self.installer is not None:
            return self.installer
        raise ApplicationUpdateError(
            "invalid_release", "GitHub 更新包信息不完整。"
        )


@dataclass(frozen=True)
class ApplicationUpdateCheck:
    outcome: UpdateCheckOutcome
    current_version: ApplicationVersion
    release: ApplicationRelease


@dataclass(frozen=True)
class ApplicationUpdateDownload:
    release: ApplicationRelease
    package_kind: PackageKind
    path: Path
    reused_existing_file: bool


def claim_daily_update_check(cache_directory: Path, *, today: date | None = None) -> bool:
    """Persist the attempt before networking, including failed/offline attempts.

    The desktop single-instance owner calls this from its update worker. This
    disposable stamp is not user configuration and is not a download asset.
    """
    day = (today or date.today()).isoformat()
    stamp = Path(cache_directory) / "last-automatic-check.txt"
    temporary = None
    try:
        if stamp.is_file() and stamp.read_text(encoding="ascii").strip() == day:
            return False
        stamp.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=stamp.parent,
                                         prefix=".update-check-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(day)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, stamp)
        return True
    except (OSError, UnicodeError):
        # If we cannot remember the attempt, do not repeatedly check at startup.
        _LOGGER.debug("Automatic update check stamp unavailable", exc_info=True)
        return False
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_update_to_desktop(
    download: ApplicationUpdateDownload,
    desktop_directory: Path,
    *,
    cancel_event: Any = None,
) -> ApplicationUpdateDownload:
    """Publish a verified cache file without ever replacing desktop contents.

    A private staging directory on the destination volume supports redirected
    desktops/cross-volume copies. Only a fully copied, checked package gets its
    final name; failed exports retain the verified cache for a later retry.
    """
    desktop = Path(desktop_directory)
    source = download.path
    try:
        if not desktop.is_dir():
            _raise("desktop_unavailable", "无法访问桌面，更新包保留在下载缓存中，请稍后重试。")
        expected = _sha256_file(source, cancel_event)
        with tempfile.TemporaryDirectory(prefix=".remote-mic-update-", dir=desktop) as staging:
            staged = Path(staging) / source.name
            with source.open("rb") as incoming, staged.open("xb") as outgoing:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise ApplicationUpdateCancelled()
                    chunk = incoming.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    outgoing.write(chunk)
                outgoing.flush()
                os.fsync(outgoing.fileno())
            if _sha256_file(staged, cancel_event) != expected:
                _raise("desktop_copy_failed", "保存到桌面时校验失败，更新包保留在下载缓存中。")
            for index in range(1000):
                target = desktop / (source.name if index == 0 else
                                    f"{source.stem} ({index}){source.suffix}")
                if cancel_event is not None and cancel_event.is_set():
                    raise ApplicationUpdateCancelled()
                if target.exists() or target.is_symlink():
                    if (not target.is_symlink() and target.is_file()
                            and target.stat().st_size == staged.stat().st_size
                            and _sha256_file(target, cancel_event) == expected):
                        return ApplicationUpdateDownload(
                            download.release, download.package_kind, target, True)
                    continue
                try:
                    if os.name == "nt":
                        # Windows rename is atomic and refuses an existing target.
                        staged.rename(target)
                    else:
                        os.link(staged, target)
                except FileExistsError:
                    continue
                return ApplicationUpdateDownload(
                    download.release, download.package_kind, target, False)
            _raise("desktop_name_conflict", "桌面同名更新包过多，请整理后重试。")
    except ApplicationUpdateError:
        raise
    except OSError as exc:
        raise ApplicationUpdateError(
            "desktop_unavailable", "无法保存到桌面，更新包保留在下载缓存中，请检查桌面权限或可用空间后重试。"
        ) from exc


def parse_application_version(value: str) -> ApplicationVersion:
    text = str(value).strip()
    match = _VERSION_PATTERN.fullmatch(text)
    if match is None:
        raise ValueError(f"unsupported application version: {text!r}")
    candidate_group = match.group("candidate")
    has_candidate_suffix = "-candidate" in text
    return ApplicationVersion(
        text=text,
        major=int(match.group("major")),
        minor=int(match.group("minor")),
        patch=int(match.group("patch")),
        candidate=(
            int(candidate_group)
            if candidate_group is not None
            else 0
            if has_candidate_suffix
            else None
        ),
    )


def _normalize_release_notes_markdown(text: str) -> str:
    """把发布说明收拾成适合弹窗宽度显示的 Markdown。

    Qt 的 Markdown 渲染会把 # 标题放大到 2 倍字号，列表整体右移约 40px，
    弹窗里显得很乱，因此：
    - 标题统一降为加粗行；
    - 无序列表改成「• 内容」的普通段落，用行尾两空格保留换行，左对齐；
    - 有序列表转义序号，避免再被识别成缩进列表。
    """
    lines: list[str] = []
    for line in text.splitlines():
        heading = _HEADING_LINE_PATTERN.match(line)
        if heading is not None:
            title = heading.group("text").strip()
            lines.append(f"**{title}**" if title else "")
            continue
        bullet = _BULLET_LINE_PATTERN.match(line)
        if bullet is not None:
            lines.append(f"• {bullet.group('text').strip()}  ")
            continue
        ordered = _ORDERED_LINE_PATTERN.match(line)
        if ordered is not None:
            lines.append(
                f"{ordered.group('number')}\\. {ordered.group('text').strip()}  "
            )
            continue
        lines.append(line.rstrip())
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def split_release_notes(notes: object) -> tuple[str, str]:
    """Split one release body into (image URL, notes without that image).

    GitHub release notes may embed a screenshot through markdown or raw HTML;
    the update dialog shows the first one above the text. Images hosted outside
    GitHub's own asset/CDN domains are ignored instead of being fetched.
    """
    text = str(notes or "")
    for pattern in (_MARKDOWN_IMAGE_PATTERN, _HTML_IMAGE_PATTERN):
        for match in pattern.finditer(text):
            url = match.group("url").strip()
            try:
                _require_https_host(url, RELEASE_IMAGE_HOSTS)
            except ApplicationUpdateError:
                continue
            cleaned = (text[:match.start()] + text[match.end():])
            # 图片独占一个 HTML 段落后会留下空标签，一并收起。
            cleaned = re.sub(r"<p>\s*</p>", "", cleaned, flags=re.IGNORECASE)
            return url, _normalize_release_notes_markdown(cleaned)
    return "", _normalize_release_notes_markdown(text)


_BOLD_ONLY_LINE_PATTERN = re.compile(r"\*\*(.+)\*\*")
_INLINE_CODE_PATTERN = re.compile(r"`([^`]+)`")
_INLINE_LINK_PATTERN = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_INLINE_BOLD_PATTERN = re.compile(r"\*\*(.+?)\*\*")


def _escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _inline_markdown_to_html(text: str) -> str:
    escaped = _escape_html(text)
    escaped = _INLINE_CODE_PATTERN.sub(
        r"<span style=\"font-family:'Cascadia Mono'\">\1</span>", escaped
    )
    escaped = _INLINE_LINK_PATTERN.sub(r'<a href="\2">\1</a>', escaped)
    return _INLINE_BOLD_PATTERN.sub(r"<b>\1</b>", escaped)


def render_release_notes_html(notes: object) -> str:
    """把发布说明渲染成带段距的简单 HTML，供弹窗以 RichText 显示。

    Markdown 在 Qt 里所有段落间距都是 0，列表还有约 40px 缩进，弹窗里显得很挤；
    HTML 能直接控制标题/列表的上下间距，段落统一左对齐。
    """
    _image_url, markdown = split_release_notes(notes)
    blocks = re.split(r"\n\s*\n", markdown.strip())
    parts: list[str] = []
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if len(lines) == 1:
            heading = _BOLD_ONLY_LINE_PATTERN.fullmatch(lines[0])
            if heading is not None:
                parts.append(
                    '<p style="margin:14px 0 5px 0; font-size:14px">'
                    f"<b>{_inline_markdown_to_html(heading.group(1))}</b></p>"
                )
                continue
        for line in lines:
            parts.append(
                f'<p style="margin:0 0 5px 0">{_inline_markdown_to_html(line)}</p>'
            )
    return "".join(parts)


def _image_extension(data: bytes) -> Optional[str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"BM"):
        return ".bmp"
    return None


_RELEASE_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")


def release_image_light_url(url: str) -> str:
    """发布说明横幅的浅色版本地址：同目录同名加 -light，例如 0.4.8-light.png。"""
    try:
        parsed = urllib.parse.urlsplit(str(url))
    except ValueError:
        return ""
    path = parsed.path
    lower_path = path.lower()
    if not lower_path.endswith(_RELEASE_IMAGE_SUFFIXES):
        return ""
    root, extension = path.rsplit(".", 1)
    if root.lower().endswith("-light"):
        return ""
    return urllib.parse.urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            f"{root}-light.{extension}",
            parsed.query,
            parsed.fragment,
        )
    )


def _github_contents_url_for_raw_image(url: str) -> str:
    """把本仓库的 raw 图片地址换成走 api.github.com 的等价地址，作为备用下载通道。"""
    try:
        parsed = urllib.parse.urlsplit(str(url))
    except ValueError:
        return ""
    if (parsed.hostname or "").lower() != "raw.githubusercontent.com":
        return ""
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 4:
        return ""
    owner, repository, branch = parts[0], parts[1], parts[2]
    if f"{owner}/{repository}".lower() != REPOSITORY_SLUG.lower():
        return ""
    path = "/".join(parts[3:])
    return (
        f"https://api.github.com/repos/{owner}/{repository}/contents/{path}"
        f"?ref={urllib.parse.quote(branch)}"
    )


def fetch_release_image(
    url: str,
    cache_directory: Path,
    *,
    opener: Optional[Callable[..., Any]] = None,
    timeout: float = RELEASE_IMAGE_TIMEOUT_SECONDS,
) -> Optional[Path]:
    """下载发布说明里的截图到本地缓存，供弹窗直接读取。

    QML 里的 Image 走 Qt 自己的网络栈（代理、重定向处理都可能和环境不同），
    实测容易加载失败；复用已经可用的 urllib 下载更稳，成功后直接给本地路径。
    失败时返回 None，弹窗只是不显示图片。
    """
    try:
        _require_https_host(url, RELEASE_IMAGE_HOSTS)
    except ApplicationUpdateError:
        return None
    if opener is None:
        opener = _default_open
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    try:
        cache_directory.mkdir(parents=True, exist_ok=True)
        for existing in cache_directory.glob(f"{digest}.*"):
            if existing.is_file() and existing.stat().st_size > 0:
                return existing
        api_url = _github_contents_url_for_raw_image(url)
        if api_url:
            try:
                # raw.githubusercontent.com 有 CDN 缓存，覆盖同名图片后可能继续返回旧图；
                # API 通道直接读当前提交，优先走它，失败再退回 raw。
                data = _fetch_bytes(
                    api_url,
                    accept="application/vnd.github.raw",
                    allowed_final_hosts=frozenset({"api.github.com"}),
                    maximum_bytes=MAX_RELEASE_IMAGE_BYTES,
                    opener=opener,
                    timeout=timeout,
                )
            except ApplicationUpdateError as exc:
                if exc.code in {"unsafe_url", "source_unavailable"}:
                    raise
                data = _fetch_bytes(
                    url,
                    accept="image/*",
                    allowed_final_hosts=RELEASE_IMAGE_HOSTS,
                    maximum_bytes=MAX_RELEASE_IMAGE_BYTES,
                    opener=opener,
                    timeout=timeout,
                )
        else:
            data = _fetch_bytes(
                url,
                accept="image/*",
                allowed_final_hosts=RELEASE_IMAGE_HOSTS,
                maximum_bytes=MAX_RELEASE_IMAGE_BYTES,
                opener=opener,
                timeout=timeout,
            )
        extension = _image_extension(data)
        if extension is None:
            return None
        destination = cache_directory / f"{digest}{extension}"
        temp = destination.with_name(destination.name + ".part")
        temp.write_bytes(data)
        os.replace(temp, destination)
        return destination
    except (ApplicationUpdateError, OSError):
        _LOGGER.debug("release image download failed", exc_info=True)
        return None


def format_file_size(size: int) -> str:
    value = max(0, int(size))
    if value < 1024:
        return f"{value} B"
    units = ("KB", "MB", "GB")
    scaled = float(value)
    for unit in units:
        scaled /= 1024.0
        if scaled < 1024.0 or unit == units[-1]:
            return f"{scaled:.1f} {unit}"
    return f"{value} B"


def _path_is_link_like(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(os.path, "isjunction", None)
        return bool(is_junction is not None and is_junction(path))
    except OSError:
        return True


def _owned_download_names(version: ApplicationVersion) -> frozenset[str]:
    installer = f"MoteDeckSetup-{version.text}-unsigned.exe"
    legacy_installer = f"RemoteMicRC003Setup-{version.text}-unsigned.exe"
    portable = f"MoteDeck-{version.text}-portable-unsigned.zip"
    legacy_portable = f"RemoteMicRC003-{version.text}-portable-unsigned.zip"
    chinese_portable = f"MoteDeck-{version.text}-免安装.zip"
    legacy_chinese_portable = f"MiOpention+-Windows-{version.text}-免安装.zip"
    return frozenset(
        {
            installer,
            f"{installer}.part",
            legacy_installer,
            f"{legacy_installer}.part",
            portable,
            f"{portable}.part",
            legacy_portable,
            f"{legacy_portable}.part",
            chinese_portable,
            f"{chinese_portable}.part",
            legacy_chinese_portable,
            f"{legacy_chinese_portable}.part",
        }
    )


def cleanup_obsolete_update_downloads(
    update_root: Path,
    through_version: ApplicationVersion | str,
    *,
    include_current: bool = True,
) -> int:
    """Remove only obsolete package-cache directories owned by the updater."""

    threshold = (
        through_version
        if isinstance(through_version, ApplicationVersion)
        else parse_application_version(str(through_version))
    )
    root = Path(update_root)
    try:
        if _path_is_link_like(root) or not root.exists():
            return 0
        if not root.is_dir():
            _LOGGER.warning("update cleanup skipped non-directory root: %s", root)
            return 0
        candidates = list(root.iterdir())
    except OSError as exc:
        _LOGGER.warning("update cleanup could not inspect %s: %s", root, exc)
        return 0

    removed = 0
    for candidate in candidates:
        try:
            version = parse_application_version(candidate.name)
        except ValueError:
            continue
        if version > threshold or (not include_current and version == threshold):
            continue
        try:
            if _path_is_link_like(candidate) or not candidate.is_dir():
                continue
            entries = list(candidate.iterdir())
            allowed_names = _owned_download_names(version)
            if any(
                _path_is_link_like(entry)
                or not entry.is_file()
                or entry.name not in allowed_names
                for entry in entries
            ):
                _LOGGER.warning(
                    "update cleanup preserved directory with unknown content: %s",
                    candidate,
                )
                continue
            for entry in entries:
                entry.unlink()
            candidate.rmdir()
        except OSError as exc:
            _LOGGER.warning(
                "update cleanup could not remove %s: %s", candidate, exc
            )
            continue
        removed += 1
    return removed


def _raise(code: str, message: str) -> None:
    raise ApplicationUpdateError(code, message)


def _require_https_host(url: str, allowed_hosts: frozenset[str]) -> str:
    try:
        parsed = urllib.parse.urlsplit(str(url))
        port = parsed.port
    except (TypeError, ValueError):
        _raise("unsafe_url", "更新地址无效，已停止操作。")
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme.lower() != "https"
        or host not in allowed_hosts
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        _raise("unsafe_url", "更新地址不属于允许的 GitHub 来源，已停止操作。")
    return host


def _validate_release_page_url(url: str) -> str:
    _require_https_host(url, frozenset({"github.com"}))
    parsed = urllib.parse.urlsplit(url)
    prefix = f"/{REPOSITORY_SLUG}/releases/"
    if not parsed.path.startswith(prefix) or parsed.query or parsed.fragment:
        _raise("invalid_release", "GitHub 发布页信息不完整，无法安全检查更新。")
    return url


def _validate_asset_download_url(url: str) -> str:
    _require_https_host(url, frozenset({"github.com"}))
    parsed = urllib.parse.urlsplit(url)
    prefix = f"/{REPOSITORY_SLUG}/releases/download/"
    if not parsed.path.startswith(prefix) or parsed.query or parsed.fragment:
        _raise("invalid_release", "GitHub 更新包地址不符合项目发布规则。")
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        _require_https_host(target, _ALLOWED_NETWORK_HOSTS)
        return super().redirect_request(req, fp, code, msg, headers, target)


_SAFE_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _default_open(request: urllib.request.Request, *, timeout: float):
    return _SAFE_OPENER.open(request, timeout=timeout)


def _request(
    url: str, accept: str, extra_headers: Optional[dict[str, str]] = None
) -> urllib.request.Request:
    headers = {
        "Accept": accept,
        "User-Agent": "MoteDeck-Updater",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if extra_headers:
        headers.update(extra_headers)
    return urllib.request.Request(url, headers=headers, method="GET")


def _rate_limit_message(exc: urllib.error.HTTPError) -> str:
    headers = getattr(exc, "headers", None)
    raw = headers.get("X-RateLimit-Reset") if headers is not None else None
    try:
        reset = int(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        reset = None
    if reset is not None and reset > time.time():
        when = time.strftime("%H:%M", time.localtime(reset))
        return (
            f"GitHub 暂时限制了检查或下载次数，请在 {when} 后重试，"
            "或打开发布页查看。"
        )
    return "GitHub 暂时限制了检查或下载次数，请稍后再试，或打开发布页查看。"


def _translate_open_error(exc: Exception) -> ApplicationUpdateError:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in {403, 429}:
            return ApplicationUpdateError("rate_limited", _rate_limit_message(exc))
        if exc.code == 404:
            return ApplicationUpdateError(
                "source_unavailable", "GitHub 更新源暂时不可用，请打开发布页确认。"
            )
        if 500 <= exc.code <= 599:
            return ApplicationUpdateError(
                "service_unavailable", "GitHub 服务暂时不可用，请稍后重试。"
            )
        return ApplicationUpdateError(
            "http_error", f"GitHub 请求失败（HTTP {exc.code}），请稍后重试。"
        )
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return ApplicationUpdateError("timeout", "连接 GitHub 超时，请检查网络后重试。")
    if isinstance(exc, urllib.error.URLError):
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            return ApplicationUpdateError(
                "timeout", "连接 GitHub 超时，请检查网络后重试。"
            )
        return ApplicationUpdateError(
            "network_unavailable", "无法连接 GitHub，请检查网络后重试。"
        )
    if isinstance(exc, OSError):
        return ApplicationUpdateError(
            "network_unavailable", "无法连接 GitHub，请检查网络后重试。"
        )
    return ApplicationUpdateError("unexpected", "更新请求失败，请稍后重试。")


def _response_status(response: Any) -> int:
    status = getattr(response, "status", None)
    if status is None:
        getter = getattr(response, "getcode", None)
        status = getter() if getter is not None else 200
    return int(status)


def _response_url(response: Any, fallback: str) -> str:
    getter = getattr(response, "geturl", None)
    return str(getter() if getter is not None else fallback)


def _content_length(response: Any) -> Optional[int]:
    headers = getattr(response, "headers", None)
    raw = headers.get("Content-Length") if headers is not None else None
    if raw in (None, ""):
        return None
    try:
        length = int(raw)
    except (TypeError, ValueError):
        _raise("invalid_response", "GitHub 返回了无效的文件大小。")
    if length < 0:
        _raise("invalid_response", "GitHub 返回了无效的文件大小。")
    return length


def _open_response(
    request: urllib.request.Request,
    *,
    opener: Callable[..., Any],
    timeout: float,
    allow_not_modified: bool = False,
):
    try:
        return opener(request, timeout=timeout)
    except ApplicationUpdateError:
        raise
    except Exception as exc:
        # 条件请求命中缓存时 urllib 会以 HTTPError(304) 形式抛出。
        if (
            allow_not_modified
            and isinstance(exc, urllib.error.HTTPError)
            and exc.code == 304
        ):
            return exc
        translated = _translate_open_error(exc)
        if isinstance(exc, urllib.error.HTTPError):
            try:
                exc.close()
            except Exception:
                pass
        raise translated from exc


def _read_limited_response(
    response: Any,
    *,
    request_url: str,
    allowed_final_hosts: frozenset[str],
    maximum_bytes: int,
    cancel_event: Any = None,
    deadline: Optional[float] = None,
) -> bytes:
    if _response_status(response) != 200:
        _raise("http_error", "GitHub 请求未成功，请稍后重试。")
    _require_https_host(_response_url(response, request_url), allowed_final_hosts)
    declared_length = _content_length(response)
    if declared_length is not None and declared_length > maximum_bytes:
        _raise("response_too_large", "GitHub 返回的数据过大，已停止操作。")
    chunks: list[bytes] = []
    received = 0
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise ApplicationUpdateCancelled()
        if deadline is not None and time.monotonic() >= deadline:
            _raise("timeout", "GitHub 请求超时，请稍后重试。")
        try:
            chunk = response.read(min(DOWNLOAD_CHUNK_BYTES, maximum_bytes + 1))
        except Exception as exc:
            raise _translate_open_error(exc) from exc
        if deadline is not None and time.monotonic() >= deadline:
            _raise("timeout", "GitHub 请求超时，请稍后重试。")
        if not chunk:
            break
        received += len(chunk)
        if received > maximum_bytes:
            _raise("response_too_large", "GitHub 返回的数据过大，已停止操作。")
        chunks.append(bytes(chunk))
    if declared_length is not None and received != declared_length:
        _raise("incomplete_response", "GitHub 返回的数据不完整，请重试。")
    return b"".join(chunks)


def _close_response(response: Any) -> None:
    close = getattr(response, "close", None)
    if close is not None:
        close()


def _fetch_bytes(
    url: str,
    *,
    accept: str,
    allowed_final_hosts: frozenset[str],
    maximum_bytes: int,
    opener: Callable[..., Any],
    timeout: float,
    cancel_event: Any = None,
) -> bytes:
    request = _request(url, accept)
    response = _open_response(request, opener=opener, timeout=timeout)
    try:
        return _read_limited_response(
            response,
            request_url=url,
            allowed_final_hosts=allowed_final_hosts,
            maximum_bytes=maximum_bytes,
            cancel_event=cancel_event,
        )
    finally:
        _close_response(response)


def _parse_github_digest(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not value.lower().startswith("sha256:"):
        _raise("invalid_release", "GitHub 更新包摘要格式无效。")
    digest = value.split(":", 1)[1].lower()
    if _SHA256_PATTERN.fullmatch(digest) is None:
        _raise("invalid_release", "GitHub 更新包摘要格式无效。")
    return digest


def _parse_asset(item: Any, expected_name: str, maximum_size: int) -> ReleaseAsset:
    if not isinstance(item, dict) or item.get("name") != expected_name:
        _raise("invalid_release", "GitHub 更新包信息不完整。")
    size = item.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or not (0 < size <= maximum_size):
        _raise("invalid_release", "GitHub 更新包大小无效。")
    if item.get("state") != "uploaded":
        _raise("invalid_release", "GitHub 更新包尚未上传完成。")
    download_url = item.get("browser_download_url")
    if not isinstance(download_url, str):
        _raise("invalid_release", "GitHub 更新包地址缺失。")
    _validate_asset_download_url(download_url)
    return ReleaseAsset(
        name=expected_name,
        size=size,
        download_url=download_url,
        github_sha256=_parse_github_digest(item.get("digest")),
    )


def _is_installer_name(name: str) -> bool:
    """只要文件名以 MoteDeckSetup 开头并以 .exe 结尾，就是安装包。"""

    lowered = str(name).casefold()
    return lowered.startswith("motedecksetup") and lowered.endswith(".exe")


def _release_version(tag: object) -> Optional[ApplicationVersion]:
    """发布 Tag 是版本号的首选来源（允许 v 前缀）。"""
    if not isinstance(tag, str):
        return None
    text = tag.strip()
    if text[:1] in ("v", "V"):
        text = text[1:].strip()
    try:
        return parse_application_version(text)
    except ValueError:
        return None


def _version_from_package_name(name: str) -> Optional[ApplicationVersion]:
    match = re.search(rf"(?P<version>{_VERSION_TEXT_PATTERN})", str(name))
    if match is None:
        return None
    try:
        return parse_application_version(match.group("version"))
    except ValueError:
        return None


def _named_package_versions(
    installer_matches: list[tuple[Any, str]],
    portable_matches: list[tuple[Any, re.Match[str]]],
) -> list[ApplicationVersion]:
    """文件名里能解析出的版本；解析不出的安装包名不算冲突。"""

    by_key: dict[tuple[int, int, int, int, int], ApplicationVersion] = {}
    for _asset_item, name in installer_matches:
        parsed = _version_from_package_name(name)
        if parsed is not None:
            by_key.setdefault(parsed.sort_key, parsed)
    for _asset_item, match in portable_matches:
        parsed = parse_application_version(match.group("version"))
        by_key.setdefault(parsed.sort_key, parsed)
    return list(by_key.values())


def _parse_release(
    item: Any,
) -> tuple[Optional[ApplicationRelease], bool, Optional[ApplicationVersion]]:
    if not isinstance(item, dict):
        _raise("invalid_response", "GitHub 返回了无法识别的发布信息。")
    draft = item.get("draft")
    prerelease = item.get("prerelease")
    assets = item.get("assets")
    if not isinstance(draft, bool) or not isinstance(prerelease, bool) or not isinstance(assets, list):
        _raise("invalid_response", "GitHub 返回了不完整的发布信息。")
    if draft:
        return None, False, None

    installer_matches: list[tuple[Any, str]] = []
    portable_matches: list[tuple[Any, re.Match[str]]] = []
    manifest_matches: list[Any] = []
    for asset in assets:
        if not isinstance(asset, dict):
            _raise("invalid_response", "GitHub 返回了无法识别的更新包信息。")
        name = asset.get("name")
        if not isinstance(name, str):
            continue
        if _is_installer_name(name):
            installer_matches.append((asset, name))
        portable_match = (
            _PORTABLE_PATTERN.fullmatch(name)
            or _CHINESE_PORTABLE_PATTERN.fullmatch(name)
        )
        if portable_match is not None:
            portable_matches.append((asset, portable_match))
        if name == "SHA256SUMS.txt":
            manifest_matches.append(asset)

    recognized = bool(installer_matches or portable_matches)
    if not recognized:
        return None, False, None
    version = _release_version(item.get("tag_name"))
    if version is None:
        named_versions = _named_package_versions(installer_matches, portable_matches)
        version = max(named_versions) if named_versions else None
    version_hint = version
    if (
        len(installer_matches) > 1
        or len(portable_matches) > 1
        or len(manifest_matches) > 1
    ):
        return None, True, version_hint
    if version is None:
        return None, True, None
    # 更新只认 MoteDeckSetup 安装包；旧发布里只有便携包时按不完整处理，
    # 避免悄悄退回更旧的安装包。
    if not installer_matches:
        return None, True, version_hint

    named_versions = _named_package_versions(installer_matches, portable_matches)
    if len(named_versions) > 1:
        return None, True, version_hint
    if prerelease != version.is_prerelease:
        return None, True, version

    release_url = item.get("html_url")
    if not isinstance(release_url, str):
        return None, True, version
    try:
        _validate_release_page_url(release_url)
        # 只要求一个 MoteDeckSetup 安装包；校验清单是可选的，
        # 便携包继续兼容旧发布，但新版更新只取安装器。
        installer = (
            _parse_asset(
                installer_matches[0][0],
                installer_matches[0][1],
                MAX_PACKAGE_BYTES,
            )
            if installer_matches else None
        )
        portable = (
            _parse_asset(
                portable_matches[0][0],
                portable_matches[0][0]["name"],
                MAX_PACKAGE_BYTES,
            )
            if portable_matches else None
        )
        manifest = (
            _parse_asset(manifest_matches[0], "SHA256SUMS.txt", MAX_MANIFEST_BYTES)
            if manifest_matches else None
        )
    except ApplicationUpdateError:
        return None, True, version

    raw_notes = item.get("body")
    if raw_notes is None:
        notes = ""
    elif isinstance(raw_notes, str):
        notes = raw_notes.strip()
    else:
        return None, True, version
    if len(notes) > MAX_RELEASE_NOTES_CHARS:
        notes = notes[:MAX_RELEASE_NOTES_CHARS].rstrip() + "\n\n（更新说明过长，已截断）"
    return (
        ApplicationRelease(
            version=version,
            release_url=release_url,
            notes=notes,
            installer=installer,
            portable=portable,
            manifest=manifest,
        ),
        True,
        version,
    )


def _select_release(
    payload: Any, current: ApplicationVersion, *, maximum_count: int = MAX_RELEASE_COUNT
) -> ApplicationRelease:
    if not isinstance(payload, list) or len(payload) > maximum_count:
        _raise("invalid_response", "GitHub 返回了无法识别的发布列表。")
    releases: list[ApplicationRelease] = []
    recognized_invalid = False
    invalid_versions: list[ApplicationVersion] = []
    seen_versions: set[tuple[int, int, int, int, int]] = set()
    for item in payload:
        release, recognized, version_hint = _parse_release(item)
        if release is None:
            eligible_invalid = bool(
                recognized
                and version_hint is not None
                and (current.is_prerelease or not version_hint.is_prerelease)
            )
            recognized_invalid = recognized_invalid or eligible_invalid
            if eligible_invalid:
                invalid_versions.append(version_hint)
            continue
        if not current.is_prerelease and release.version.is_prerelease:
            continue
        if release.version.sort_key in seen_versions:
            _raise("duplicate_release", "GitHub 上存在重复的应用版本，无法安全选择更新包。")
        seen_versions.add(release.version.sort_key)
        releases.append(release)
    if not releases:
        if recognized_invalid:
            _raise("invalid_release", "GitHub 上的 Windows 更新包不完整，请打开发布页确认。")
        _raise("no_release", "GitHub 上暂未找到可用于 Windows 的完整更新包。")
    selected = max(releases, key=lambda release: release.version.sort_key)
    if invalid_versions:
        newest_invalid = max(invalid_versions)
        if newest_invalid >= current and newest_invalid >= selected.version:
            _raise(
                "invalid_release",
                "GitHub 上的最新 Windows 更新包尚未上传完整，请稍后重试。",
            )
    return selected


def _next_release_page(response: Any, page: int, repository_path: str) -> tuple[Optional[str], str]:
    headers = getattr(response, "headers", {})
    link = headers.get("Link", headers.get("link", ""))
    if not link:
        return None, repository_path
    if not isinstance(link, str):
        _raise("invalid_response", "GitHub 返回了无法识别的发布分页信息。")
    next_urls = []
    for entry in link.split(","):
        match = re.fullmatch(r'\s*<([^<>]+)>\s*((?:;[^,]*)?)\s*', entry)
        if match is None:
            _raise("invalid_response", "GitHub 返回了无法识别的发布分页信息。")
        relations = re.findall(r';\s*rel\s*=\s*(?:"([^"]+)"|([^;\s]+))', match[2])
        if any("next" in (quoted or plain).split() for quoted, plain in relations):
            next_urls.append(match[1])
    if not next_urls:
        return None, repository_path
    if len(next_urls) != 1:
        _raise("invalid_response", "GitHub 返回了重复的发布分页信息。")
    url = next_urls[0]
    _require_https_host(url, frozenset({"api.github.com"}))
    parsed = urllib.parse.urlsplit(url)
    # GitHub's Link header can use the repository's numeric API path. Accept
    # that identity from the first trusted response, then keep it fixed.
    if page == 1 and re.fullmatch(r"/repositories/[1-9][0-9]*/releases", parsed.path):
        repository_path = parsed.path
    parameters = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if (
        parsed.fragment
        or parsed.path.casefold() != repository_path.casefold()
        or set(parameters) - {"page", "per_page"}
        or parameters.get("page") != [str(page + 1)]
        or parameters.get("per_page", ["30"]) != ["30"]
    ):
        _raise("invalid_response", "GitHub 返回了不安全或不连续的发布分页信息。")
    return url, repository_path


def _load_release_list_cache(
    cache_path: Optional[Path],
) -> tuple[list[Any], dict[str, str]]:
    """读取发布列表缓存；返回 (上次完整列表, 条件请求头)。"""

    if cache_path is None:
        return [], {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], {}
    if not isinstance(data, dict):
        return [], {}
    payload = data.get("payload")
    if not isinstance(payload, list):
        return [], {}
    headers: dict[str, str] = {}
    etag = data.get("etag")
    modified = data.get("last_modified")
    if isinstance(etag, str) and etag:
        headers["If-None-Match"] = etag
    if isinstance(modified, str) and modified:
        headers["If-Modified-Since"] = modified
    return payload, headers


def _save_release_list_cache(
    cache_path: Optional[Path],
    etag: str,
    modified: str,
    payload: list[Any],
) -> None:
    if cache_path is None or not (etag or modified):
        return
    data = {"payload": payload, "etag": etag, "last_modified": modified}
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temp = cache_path.with_name(cache_path.name + ".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, cache_path)
    except OSError:
        _LOGGER.debug("release list cache write failed", exc_info=True)


def _remote_cache_headers(response: Any) -> tuple[str, str]:
    headers = getattr(response, "headers", None)
    etag = headers.get("ETag") if headers is not None else None
    modified = headers.get("Last-Modified") if headers is not None else None
    return (
        etag if isinstance(etag, str) else "",
        modified if isinstance(modified, str) else "",
    )


def _fetch_release_list(
    *, opener: Callable[..., Any], timeout: float, cache_path: Optional[Path] = None
) -> list[Any]:
    cached_payload, cache_headers = _load_release_list_cache(cache_path)
    url: Optional[str] = RELEASES_API_URL
    repository_path = urllib.parse.urlsplit(RELEASES_API_URL).path
    deadline = time.monotonic() + timeout
    received = 0
    payload: list[Any] = []
    identities: dict[int, tuple[int, int]] = {}
    cache_etag = ""
    cache_modified = ""
    for page in range(1, MAX_RELEASE_PAGES + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _raise("timeout", "GitHub 请求超时，请稍后重试。")
        _require_https_host(url, frozenset({"api.github.com"}))
        response = _open_response(
            _request(
                url,
                "application/vnd.github+json",
                cache_headers if page == 1 else None,
            ),
            opener=opener, timeout=timeout if page == 1 else min(timeout, remaining),
            allow_not_modified=page == 1,
        )
        try:
            if page == 1 and _response_status(response) == 304:
                # 条件请求命中缓存：304 不计入 GitHub 速率限制。
                if cached_payload:
                    return cached_payload
                _raise("invalid_response", "GitHub 返回了无法识别的更新信息。")
            raw = _read_limited_response(
                response, request_url=url, allowed_final_hosts=frozenset({"api.github.com"}),
                maximum_bytes=MAX_RELEASES_RESPONSE_BYTES - received, deadline=deadline,
            )
            received += len(raw)
            try:
                items = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ApplicationUpdateError(
                    "invalid_response", "GitHub 返回了无法识别的更新信息。"
                ) from exc
            if not isinstance(items, list) or len(items) > MAX_RELEASE_COUNT:
                _raise("invalid_response", "GitHub 返回了无法识别的发布列表。")
            # A release published while pages are being read can shift an
            # existing item onto the next page. Only identical release IDs
            # are merged; distinct releases sharing a version still fail.
            for item in items:
                identity = item.get("id") if isinstance(item, dict) else None
                if isinstance(identity, int) and not isinstance(identity, bool) and identity > 0:
                    if identity in identities and identities[identity][1] < page:
                        payload[identities[identity][0]] = item
                        continue
                    identities[identity] = (len(payload), page)
                payload.append(item)
            if page == 1:
                cache_etag, cache_modified = _remote_cache_headers(response)
            url, repository_path = _next_release_page(response, page, repository_path)
        finally:
            _close_response(response)
        if url is None:
            _save_release_list_cache(
                cache_path, cache_etag, cache_modified, payload
            )
            return payload
    _raise("invalid_response", "GitHub 发布列表超过检查上限，请打开发布页确认。")


def check_for_update(
    current_version: str,
    *,
    opener: Callable[..., Any] = _default_open,
    timeout: float = NETWORK_TIMEOUT_SECONDS,
    cache_path: Optional[Path] = None,
) -> ApplicationUpdateCheck:
    try:
        current = parse_application_version(current_version)
    except ValueError as exc:
        raise ApplicationUpdateError(
            "invalid_local_version", "当前程序版本无法识别，不能安全比较更新。"
        ) from exc
    payload = _fetch_release_list(
        opener=opener, timeout=timeout, cache_path=cache_path
    )
    release = _select_release(payload, current, maximum_count=MAX_RELEASE_COUNT * MAX_RELEASE_PAGES)
    if release.version > current:
        outcome = UpdateCheckOutcome.UPDATE_AVAILABLE
    elif release.version == current:
        outcome = UpdateCheckOutcome.CURRENT
    else:
        outcome = UpdateCheckOutcome.LOCAL_NEWER
    return ApplicationUpdateCheck(outcome, current, release)


@dataclass(frozen=True)
class PluginDownloadResolution:
    download_url: str
    version_text: str  # 旧固定名资产没有版本号，此时为空字符串。


def resolve_latest_plugin_download(
    *,
    opener: Callable[..., Any] = _default_open,
    timeout: float = NETWORK_TIMEOUT_SECONDS,
) -> PluginDownloadResolution:
    """在发布列表里找最新的 Vokie 插件包资产（带校验过的下载地址）。

    与本体检查更新共用发布列表请求，但插件包命名独立于本体安装包，
    不能复用 _parse_release。按发布列表从新到旧扫描，跳过草稿发布；
    同一发布优先取带版本号的资产名，只有旧固定名时也接受。
    """
    payload = _fetch_release_list(opener=opener, timeout=timeout)
    for item in payload:
        if not isinstance(item, dict) or item.get("draft") is not False:
            # 草稿或字段异常的发布不参与扫描。
            continue
        assets = item.get("assets")
        if not isinstance(assets, list):
            continue
        versioned: list[tuple[dict, str, str]] = []  # (资产, 资产名, 版本号)
        legacy: list[tuple[dict, str]] = []  # (资产, 资产名)
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = asset.get("name")
            if not isinstance(name, str):
                continue
            match = _PLUGIN_VERSIONED_PATTERN.fullmatch(name)
            if match is not None:
                versioned.append((asset, name, match.group("version")))
            elif name == _PLUGIN_FIXED_ASSET_NAME:
                legacy.append((asset, name))
        if versioned:
            asset, name, version_text = versioned[0]
        elif legacy:
            asset, name = legacy[0]
            version_text = ""
        else:
            continue
        try:
            parsed = _parse_asset(asset, name, MAX_PLUGIN_PACKAGE_BYTES)
        except ApplicationUpdateError:
            # 资产尚未上传完成或信息异常时跳过该发布，继续找更早的发布。
            continue
        return PluginDownloadResolution(parsed.download_url, version_text)
    raise ApplicationUpdateError("plugin_unavailable", "GitHub 发布列表中暂无插件包。")


def _verify_bytes_digest(data: bytes, expected: Optional[str]) -> None:
    if expected is None:
        return
    if hashlib.sha256(data).hexdigest() != expected:
        _raise("digest_mismatch", "GitHub 文件摘要校验失败，已停止操作。")


def _parse_manifest(data: bytes, release: ApplicationRelease) -> dict[str, str]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ApplicationUpdateError(
            "invalid_manifest", "SHA256SUMS.txt 不是有效的 UTF-8 清单。"
        ) from exc
    lines = text.splitlines()
    expected_names = {
        asset.name
        for asset in (release.installer, release.portable)
        if asset is not None
    }
    if not expected_names:
        _raise("invalid_manifest", "发布中没有可用的更新包。")
    if len(lines) != len(expected_names):
        _raise("invalid_manifest", "SHA256SUMS.txt 的文件数量不符合发布规则。")
    entries: dict[str, str] = {}
    for line in lines:
        match = _MANIFEST_LINE_PATTERN.fullmatch(line)
        if match is None or match.group("name") in entries:
            _raise("invalid_manifest", "SHA256SUMS.txt 的内容格式无效。")
        entries[match.group("name")] = match.group("hash")
    if set(entries) != expected_names:
        _raise("invalid_manifest", "SHA256SUMS.txt 与本次发布的更新包不一致。")
    return entries


def _sha256_file(path: Path, cancel_event: Any = None) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise ApplicationUpdateCancelled()
                chunk = stream.read(DOWNLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
    except ApplicationUpdateError:
        raise
    except OSError as exc:
        raise ApplicationUpdateError(
            "file_unavailable", "无法读取已有更新包，请检查目录权限。"
        ) from exc
    return digest.hexdigest()


def _remove_partial(path: Path) -> None:
    try:
        if path.exists() or path.is_symlink():
            if path.is_dir() and not path.is_symlink():
                _raise("invalid_destination", "更新临时路径不是文件，无法继续下载。")
            path.unlink()
    except ApplicationUpdateError:
        raise
    except OSError as exc:
        raise ApplicationUpdateError(
            "file_cleanup_failed", "无法清理未完成的更新包，请检查目录权限。"
        ) from exc


def _existing_file_is_valid(
    path: Path,
    asset: ReleaseAsset,
    expected_sha256: Optional[str],
    cancel_event: Any,
) -> bool:
    if not path.exists():
        return False
    if path.is_symlink() or not path.is_file():
        _raise("invalid_destination", "更新包目标路径不是普通文件。")
    try:
        if path.stat().st_size != asset.size:
            return False
    except OSError as exc:
        raise ApplicationUpdateError(
            "file_unavailable", "无法检查已有更新包，请检查目录权限。"
        ) from exc
    actual = _sha256_file(path, cancel_event)
    if expected_sha256 is not None and actual != expected_sha256:
        return False
    return asset.github_sha256 is None or actual == asset.github_sha256


def _download_asset(
    asset: ReleaseAsset,
    part_path: Path,
    *,
    expected_sha256: Optional[str],
    opener: Callable[..., Any],
    timeout: float,
    cancel_event: Any,
    progress_callback: Optional[Callable[[int, int], None]],
) -> None:
    request = _request(asset.download_url, "application/octet-stream")
    response = _open_response(request, opener=opener, timeout=timeout)
    received = 0
    digest = hashlib.sha256()
    try:
        if _response_status(response) != 200:
            _raise("http_error", "GitHub 更新包下载失败，请稍后重试。")
        _require_https_host(
            _response_url(response, asset.download_url), _ALLOWED_NETWORK_HOSTS
        )
        declared_length = _content_length(response)
        if declared_length is not None and declared_length != asset.size:
            _raise("size_mismatch", "GitHub 更新包大小与发布信息不一致。")
        if progress_callback is not None:
            progress_callback(0, asset.size)
        try:
            with part_path.open("xb") as stream:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise ApplicationUpdateCancelled()
                    try:
                        chunk = response.read(DOWNLOAD_CHUNK_BYTES)
                    except Exception as exc:
                        raise _translate_open_error(exc) from exc
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > asset.size or received > MAX_PACKAGE_BYTES:
                        _raise("size_mismatch", "下载的更新包大小超过发布信息。")
                    stream.write(chunk)
                    digest.update(chunk)
                    if progress_callback is not None:
                        progress_callback(received, asset.size)
                stream.flush()
                os.fsync(stream.fileno())
        except ApplicationUpdateError:
            raise
        except OSError as exc:
            raise ApplicationUpdateError(
                "file_write_failed", "无法保存更新包，请检查磁盘空间或目录权限。"
            ) from exc
    finally:
        _close_response(response)
    if received != asset.size:
        _raise("incomplete_download", "更新包下载不完整，临时文件已清理。")
    actual_sha256 = digest.hexdigest()
    if expected_sha256 is not None and actual_sha256 != expected_sha256:
        _raise("checksum_mismatch", "更新包 SHA-256 校验失败，临时文件已清理。")
    if asset.github_sha256 is not None and actual_sha256 != asset.github_sha256:
        _raise("digest_mismatch", "更新包与 GitHub 摘要不一致，临时文件已清理。")


def download_update_package(
    release: ApplicationRelease,
    package_kind: PackageKind | str,
    destination_directory: Path,
    *,
    opener: Callable[..., Any] = _default_open,
    timeout: float = NETWORK_TIMEOUT_SECONDS,
    cancel_event: Any = None,
    progress_callback: Optional[Callable[[int, int], None]] = None,
) -> ApplicationUpdateDownload:
    try:
        kind = (
            package_kind
            if isinstance(package_kind, PackageKind)
            else PackageKind(str(package_kind))
        )
    except ValueError as exc:
        raise ApplicationUpdateError(
            "invalid_package_kind", "无法识别要下载的更新包类型。"
        ) from exc
    if cancel_event is not None and cancel_event.is_set():
        raise ApplicationUpdateCancelled()
    asset = release.package_for(kind)
    kind = (
        PackageKind.INSTALLER
        if asset is release.installer
        else PackageKind.PORTABLE
    )
    expected_sha256: Optional[str] = None
    if release.manifest is not None:
        manifest_data = _fetch_bytes(
            release.manifest.download_url,
            accept="application/octet-stream",
            allowed_final_hosts=_ALLOWED_NETWORK_HOSTS,
            maximum_bytes=MAX_MANIFEST_BYTES,
            opener=opener,
            timeout=timeout,
            cancel_event=cancel_event,
        )
        if len(manifest_data) != release.manifest.size:
            _raise("size_mismatch", "SHA256SUMS.txt 大小与发布信息不一致。")
        _verify_bytes_digest(manifest_data, release.manifest.github_sha256)
        expected_sha256 = _parse_manifest(manifest_data, release)[asset.name]

    directory = Path(destination_directory)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ApplicationUpdateError(
            "directory_unavailable", "无法创建更新下载目录，请检查目录权限。"
        ) from exc
    if not directory.is_dir():
        _raise("invalid_destination", "更新下载位置不是文件夹。")
    final_path = directory / asset.name
    part_path = directory / f"{asset.name}.part"
    _remove_partial(part_path)

    if _existing_file_is_valid(
        final_path, asset, expected_sha256, cancel_event
    ):
        if progress_callback is not None:
            progress_callback(asset.size, asset.size)
        return ApplicationUpdateDownload(release, kind, final_path, True)

    try:
        _download_asset(
            asset,
            part_path,
            expected_sha256=expected_sha256,
            opener=opener,
            timeout=timeout,
            cancel_event=cancel_event,
            progress_callback=progress_callback,
        )
        try:
            os.replace(part_path, final_path)
        except OSError as exc:
            raise ApplicationUpdateError(
                "file_replace_failed", "更新包已校验，但无法写入最终文件名。"
            ) from exc
    except Exception:
        _remove_partial(part_path)
        raise
    return ApplicationUpdateDownload(release, kind, final_path, False)


def launch_installer(path: Path) -> None:
    """Run one verified installer, then delete it once the wizard exits.

    The installer is per-user (``PrivilegesRequired=lowest``), so it starts
    like any other program without an elevation request, and the returned
    process handle lets a cleanup thread delete the package after the user
    finishes (or cancels) the wizard.
    """
    source = Path(path)
    if os.name != "nt":
        _raise("unsupported_platform", "当前系统不支持自动运行安装程序。")
    if not source.is_file():
        _raise("installer_unavailable", "更新包不存在，请重新下载。")

    try:
        process = subprocess.Popen(
            [str(source)],
            cwd=str(source.parent),
            close_fds=True,
        )
    except OSError as exc:
        raise ApplicationUpdateError(
            "installer_launch_failed", "无法启动安装程序，更新包已保留。"
        ) from exc
    _remove_after_process(process, source)


def _remove_after_process(process: Any, source: Path) -> None:
    """Wait for the installer process, then remove the package it used."""

    def worker() -> None:
        try:
            process.wait()
        except Exception:  # noqa: BLE001 - cleanup is best effort
            _LOGGER.debug("installer wait failed", exc_info=True)
        for _attempt in range(_INSTALLER_DELETE_RETRIES):
            try:
                source.unlink()
                break
            except FileNotFoundError:
                break
            except OSError:
                # 安装向导刚退出时文件仍可能被占用，稍后再试。
                time.sleep(1)
        try:
            source.parent.rmdir()
        except OSError:
            pass

    threading.Thread(
        target=worker, name="motedeck-installer-cleanup", daemon=True
    ).start()
