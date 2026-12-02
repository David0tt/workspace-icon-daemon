from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import mock_open, patch

from workspace_icon_daemon.desktop_entries import DesktopEntryIndex


class DesktopEntryTests(TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def write_entry(self, relative_path: str, fields: str) -> Path:
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"[Desktop Entry]\n{fields}", encoding="utf-8")
        return path

    def test_prefers_desktop_id_and_skips_ambiguous_fallbacks(self) -> None:
        self.write_entry("system/one/App.desktop", "Exec=shared\nStartupWMClass=Common\n")
        self.write_entry("system/two.desktop", "Exec=shared\nStartupWMClass=common\n")
        self.write_entry("user/one-App.desktop", "Exec=local\nStartupWMClass=Common\n")
        self.write_entry("system/three.desktop", "Exec=shared\n")
        index = DesktopEntryIndex([self.root / "user", self.root / "system"])

        self.assertEqual(index.resolve(("one-App",)), "one-App")
        self.assertEqual(index.resolve(("Common",)), "one-App")
        self.assertEqual(index.resolve(("local",)), "one-App")
        self.assertEqual(index.resolve(("COMMON", "local")), "one-App")
        self.assertIsNone(index.resolve(("COMMON",)))
        self.assertIsNone(index.resolve(("shared",)))

    def test_package_payload_identifies_wrapper_launched_app(self) -> None:
        launcher = self.write_entry("launcher.desktop", "Exec=/usr/bin/launcher %U\n")
        self.write_entry("runtime.desktop", "Exec=/usr/bin/runtime\n")
        self.write_entry("other.desktop", "Exec=/usr/bin/other\n")
        runtime = Path("/usr/lib/runtime/runtime")
        payload = Path("/usr/lib/wrapped-app/payload")
        for separator in ("\0", " "):
            cmdline = f"{runtime}{separator}--runtime-option{separator}{payload}\0"
            with (
                self.subTest(separator=separator),
                patch("workspace_icon_daemon.desktop_entries.shutil.which",
                      return_value="/usr/bin/pacman"),
                patch("workspace_icon_daemon.desktop_entries.subprocess.run") as run,
            ):
                index = DesktopEntryIndex([self.root])
                run.side_effect = [
                    SimpleNamespace(stdout="wrapped-app\n"),
                    SimpleNamespace(stdout=f"{launcher}\n"),
                ]
                with (
                    patch.object(Path, "readlink", return_value=runtime),
                    patch.object(Path, "open", mock_open(read_data=cmdline.encode())),
                ):
                    self.assertEqual(index.resolve(("com.example.wrapped",), pid=42), "launcher")
                    self.assertEqual(index.resolve(("com.example.wrapped",), pid=42), "launcher")
                self.assertEqual(run.call_count, 2)
