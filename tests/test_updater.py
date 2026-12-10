import hashlib
import io
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from openarchsp import updater

BASE = "https://github.com/kristiangl/OpenArchSP/releases/download/v9.9.9/"
RELEASE = {
    "tag_name": "v9.9.9",
    "assets": [
        {"name": f"OpenArch-Swept-Paths-9.9.9-{suffix}", "browser_download_url": BASE + f"OpenArch-Swept-Paths-9.9.9-{suffix}",
         "size": 10, "digest": "sha256:" + "a" * 64}
        for suffix in ("Linux-x86_64.AppImage", "macOS-ARM64.dmg", "macOS-X64.dmg", "Windows-x64-Setup.exe")
    ],
}


class _Response(io.BytesIO):
    headers = {}


class AssetSelectionTests(unittest.TestCase):
    def test_selects_installer_for_each_platform(self):
        cases = {
            ("win32", "AMD64"): "Windows-x64-Setup.exe",
            ("darwin", "arm64"): "macOS-ARM64.dmg",
            ("darwin", "x86_64"): "macOS-X64.dmg",
            ("linux", "x86_64"): "Linux-x86_64.AppImage",
        }
        for (system, machine), suffix in cases.items():
            asset = updater.select_asset(RELEASE, system, machine)
            self.assertTrue(asset.name.endswith(suffix), (system, machine, asset))
            self.assertEqual(asset.sha256, "a" * 64)

    def test_rejects_unsupported_platform_and_foreign_urls(self):
        self.assertIsNone(updater.select_asset(RELEASE, "linux", "aarch64"))
        foreign = {"assets": [dict(RELEASE["assets"][0], browser_download_url="https://example.com/x.AppImage")]}
        self.assertIsNone(updater.select_asset(foreign, "linux", "x86_64"))


class InstallPlanTests(unittest.TestCase):
    def test_source_checkout_is_manual(self):
        self.assertEqual(updater.install_plan(frozen=False).kind, "manual")

    def test_linux_needs_appimage(self):
        self.assertEqual(updater.install_plan(frozen=True, system="linux", environ={}).kind, "manual")
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "OpenArch.AppImage"
            plan = updater.install_plan(frozen=True, system="linux", environ={"APPIMAGE": str(target)})
            self.assertEqual((plan.kind, plan.target), ("appimage", target))

    def test_macos_finds_bundle(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder).resolve() / "OpenArch Swept Paths.app"
            executable = bundle / "Contents" / "MacOS" / "OpenArchSweptPaths"
            plan = updater.install_plan(frozen=True, system="darwin", executable=str(executable))
            self.assertEqual((plan.kind, plan.target), ("macos-app", bundle))

    def test_windows_uses_installer(self):
        self.assertEqual(updater.install_plan(frozen=True, system="win32").kind, "windows-installer")


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)

    def _asset(self, data, digest=None):
        return updater.UpdateAsset("app.AppImage", BASE + "app.AppImage", len(data),
                                   digest or hashlib.sha256(data).hexdigest())

    def test_downloads_and_verifies(self):
        data = os.urandom(600_000)
        seen = []
        path = updater.download_asset(self._asset(data), self.folder / "app.AppImage",
                                      progress=lambda r, t: seen.append((r, t)), opener=lambda *a, **k: _Response(data))
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(seen[-1], (len(data), len(data)))

    def test_checksum_mismatch_leaves_nothing(self):
        with self.assertRaises(ValueError):
            updater.download_asset(self._asset(b"payload", "0" * 64), self.folder / "app.AppImage",
                                   opener=lambda *a, **k: _Response(b"payload"))
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_cancel_removes_partial_file(self):
        with self.assertRaises(updater.UpdateCancelled):
            updater.download_asset(self._asset(b"payload"), self.folder / "app.AppImage",
                                   cancelled=lambda: True, opener=lambda *a, **k: _Response(b"payload"))
        self.assertEqual(list(self.folder.iterdir()), [])

    @unittest.skipIf(sys.platform == "win32", "AppImage replacement is Linux-only")
    def test_appimage_is_replaced_in_place(self):
        target = self.folder / "OpenArch.AppImage"
        target.write_bytes(b"old")
        downloaded = self.folder / "new.AppImage"
        downloaded.write_bytes(b"new")
        launch = updater.prepare_install(updater.InstallPlan("appimage", target), downloaded)
        self.assertTrue(callable(launch))
        self.assertEqual(target.read_bytes(), b"new")
        self.assertTrue(target.stat().st_mode & stat.S_IXUSR)
        self.assertFalse(downloaded.exists())


class WindowUpdateFlowTests(unittest.TestCase):
    def test_download_and_install_from_update_dialog(self):
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication, QMessageBox
        from openarchsp.app import MainWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            target = folder / "OpenArch.AppImage"
            target.write_bytes(b"old")
            data = os.urandom(300_000)
            name = "OpenArch-Swept-Paths-9.9.9-Linux-x86_64.AppImage"
            release = {"tag_name": "v9.9.9", "html_url": "https://github.com/kristiangl/OpenArchSP/releases/tag/v9.9.9",
                       "assets": [{"name": name, "browser_download_url": BASE + name, "size": len(data),
                                   "digest": "sha256:" + hashlib.sha256(data).hexdigest()}]}
            prefs = QSettings(str(folder / "settings.ini"), QSettings.Format.IniFormat)
            prompts = []
            with patch("openarchsp.app.QSettings", return_value=prefs), \
                 patch.object(updater, "urlopen", lambda *a, **k: _Response(data)), \
                 patch.object(updater, "install_plan", lambda: updater.InstallPlan("appimage", target)), \
                 patch.object(QMessageBox, "exec", lambda self: prompts.append([b.text() for b in self.buttons()])), \
                 patch.object(QMessageBox, "clickedButton", lambda self: self.buttons()[0]), \
                 patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No), \
                 patch.object(QMessageBox, "warning", side_effect=AssertionError("unexpected warning")):
                window = MainWindow()
                window._update_check_finished(release, "")
                window.update_pool.waitForDone(10_000)
                app.processEvents()
                window.close()
            self.assertIn("Download and install", prompts[0])
            self.assertEqual(target.read_bytes(), data)
            self.assertIsNone(window._pending_install)


if __name__ == "__main__":
    unittest.main()
