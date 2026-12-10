"""Download and install application updates published on GitHub Releases."""

from __future__ import annotations

import hashlib
import os
import platform
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.request import Request, urlopen

RELEASES_PREFIX = "https://github.com/kristiangl/OpenArchSP/releases/download/"
USER_AGENT = "OpenArch-Swept-Paths-Updater"
_CHUNK = 256 * 1024


class UpdateCancelled(Exception):
    """Raised when the user cancels a download."""


@dataclass(frozen=True)
class UpdateAsset:
    name: str
    url: str
    size: int
    sha256: str | None


@dataclass(frozen=True)
class InstallPlan:
    """How this running copy can replace itself.

    ``kind`` is one of ``windows-installer``, ``macos-app``, ``appimage`` or
    ``manual``. ``target`` is the file or bundle being replaced, when known.
    """

    kind: str
    target: Path | None = None
    reason: str = ""


def platform_asset_pattern(system: str | None = None, machine: str | None = None) -> re.Pattern[str] | None:
    """Return a pattern matching this platform's release asset name."""
    system = system or sys.platform
    machine = (machine or platform.machine()).lower()
    if system == "win32":
        return re.compile(r"-Windows-x64-Setup\.exe$", re.IGNORECASE)
    if system == "darwin":
        arch = "ARM64" if machine in {"arm64", "aarch64"} else "X64"
        return re.compile(rf"-macOS-{arch}\.dmg$", re.IGNORECASE)
    if system.startswith("linux") and machine in {"x86_64", "amd64"}:
        return re.compile(r"-Linux-x86_64\.AppImage$", re.IGNORECASE)
    return None


def select_asset(release: dict, system: str | None = None, machine: str | None = None) -> UpdateAsset | None:
    """Pick the installer for this platform from a GitHub release payload."""
    pattern = platform_asset_pattern(system, machine)
    if pattern is None:
        return None
    for asset in release.get("assets") or ():
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if not pattern.search(name) or not url.startswith(RELEASES_PREFIX):
            continue
        digest = str(asset.get("digest") or "")
        sha256 = digest.removeprefix("sha256:").lower() if digest.startswith("sha256:") else None
        if sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", sha256):
            sha256 = None
        try:
            size = int(asset.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        return UpdateAsset(name=name, url=url, size=size, sha256=sha256)
    return None


def _macos_bundle(executable: Path) -> Path | None:
    for parent in executable.parents:
        if parent.suffix == ".app":
            return parent
    return None


def install_plan(
    *,
    frozen: bool | None = None,
    system: str | None = None,
    executable: str | None = None,
    environ: dict[str, str] | None = None,
) -> InstallPlan:
    """Work out whether this copy of the app can install an update itself."""
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    system = system or sys.platform
    environ = os.environ if environ is None else environ
    executable_path = Path(executable or sys.executable)
    if not frozen:
        return InstallPlan("manual", reason="This copy is running from source, so it cannot update itself.")
    if system == "win32":
        return InstallPlan("windows-installer", executable_path.parent)
    if system == "darwin":
        bundle = _macos_bundle(executable_path.resolve())
        if bundle is None:
            return InstallPlan("manual", reason="The application bundle could not be located.")
        if "/AppTranslocation/" in str(bundle):
            return InstallPlan(
                "manual",
                reason="macOS is running this app from a temporary location. Move it to Applications first.",
            )
        if not os.access(bundle.parent, os.W_OK):
            return InstallPlan("manual", bundle, f"You do not have permission to replace the app in {bundle.parent}.")
        return InstallPlan("macos-app", bundle)
    if system.startswith("linux"):
        appimage = environ.get("APPIMAGE")
        if not appimage:
            return InstallPlan("manual", reason="Automatic updates are only available for the AppImage build.")
        target = Path(appimage)
        if not os.access(target.parent, os.W_OK):
            return InstallPlan("manual", target, f"You do not have permission to write to {target.parent}.")
        return InstallPlan("appimage", target)
    return InstallPlan("manual", reason="Automatic updates are not available on this platform.")


def download_asset(
    asset: UpdateAsset,
    destination: Path,
    progress: Callable[[int, int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    opener: Callable | None = None,
) -> Path:
    """Download ``asset`` to ``destination`` and verify its size and SHA-256 digest."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    digest = hashlib.sha256()
    received = 0
    request = Request(asset.url, headers={"User-Agent": USER_AGENT, "Accept": "application/octet-stream"})
    try:
        with (opener or urlopen)(request, timeout=30) as response, open(partial, "wb") as output:
            total = asset.size or int(response.headers.get("Content-Length") or 0)
            while True:
                if cancelled is not None and cancelled():
                    raise UpdateCancelled()
                chunk = response.read(_CHUNK)
                if not chunk:
                    break
                output.write(chunk)
                digest.update(chunk)
                received += len(chunk)
                if progress is not None:
                    progress(received, total)
        if asset.size and received != asset.size:
            raise ValueError(f"The download was incomplete ({received} of {asset.size} bytes).")
        if asset.sha256 and digest.hexdigest() != asset.sha256:
            raise ValueError("The downloaded file did not match the checksum published on GitHub.")
        os.replace(partial, destination)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return destination


def download_directory(plan: InstallPlan) -> Path:
    """Where a downloaded update should be stored before it is installed."""
    if plan.kind == "appimage" and plan.target is not None:
        # Same filesystem as the target so the final rename is atomic.
        return plan.target.parent
    return Path(tempfile.mkdtemp(prefix="openarchsp-update-"))


_MACOS_SCRIPT = """#!/bin/sh
pid="$1"; dmg="$2"; target="$3"
while kill -0 "$pid" 2>/dev/null; do sleep 0.5; done
mount="$(mktemp -d)" || exit 1
hdiutil attach -nobrowse -readonly -noautoopen -mountpoint "$mount" "$dmg" || exit 1
app="$(find "$mount" -maxdepth 1 -name '*.app' -print | head -n 1)"
staging="$target.update"
status=1
if [ -n "$app" ]; then
  rm -rf "$staging"
  if ditto "$app" "$staging"; then
    rm -rf "$target" && mv "$staging" "$target" && status=0
  fi
  rm -rf "$staging"
fi
hdiutil detach "$mount" -quiet || hdiutil detach "$mount" -force -quiet
rmdir "$mount" 2>/dev/null
xattr -dr com.apple.quarantine "$target" 2>/dev/null
rm -f "$dmg"
open "$target"
exit $status
"""


def prepare_install(plan: InstallPlan, downloaded: Path) -> Callable[[], None]:
    """Stage the update and return the action to run once the app has closed.

    The AppImage is swapped in immediately (the running process keeps the old
    inode). The Windows installer and macOS bundle copy run after this process exits.
    """
    if plan.kind == "windows-installer":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        command = [str(downloaded), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"]
        return lambda: subprocess.Popen(command, creationflags=flags, close_fds=True)

    if plan.kind == "macos-app" and plan.target is not None:
        script = downloaded.with_name("install-update.sh")
        script.write_text(_MACOS_SCRIPT, encoding="utf-8")
        script.chmod(0o700)
        command = ["/bin/sh", str(script), str(os.getpid()), str(downloaded), str(plan.target)]
        return lambda: subprocess.Popen(
            command, start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
        )

    if plan.kind == "appimage" and plan.target is not None:
        downloaded.chmod(downloaded.stat().st_mode | 0o755)
        os.replace(downloaded, plan.target)
        target = str(plan.target)
        return lambda: subprocess.Popen(
            [target], start_new_session=True, stdin=subprocess.DEVNULL, close_fds=True,
        )

    raise ValueError(f"Cannot install automatically: {plan.reason or plan.kind}")

