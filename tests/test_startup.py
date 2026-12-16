import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from PIL import Image

from workspace_icon_daemon.daemon import (
    DEFAULT_BASE_FONT_PATH,
    PLACEHOLDER_CODEPOINT,
    PLACEHOLDER_ICON_PATH,
    ProgramIconMap,
    WorkspaceIconDaemon,
    main,
)
from workspace_icon_daemon.platform import Compositor, FontInstaller


class StartupTests(TestCase):
    def setUp(self) -> None:
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.icon = self.root / "app.png"
        Image.new("RGBA", (32, 32), "blue").save(self.icon)
        mapping = ProgramIconMap(self.root / "map.yaml")
        mapping.add_program("app", self.icon)
        mapping.save()
        self.connection = Mock()
        self.connection.get_tree.return_value.workspaces.return_value = []
        self.connection.get_tree.return_value.leaves.return_value = []
        self.daemon = WorkspaceIconDaemon(
            self.connection,
            Compositor.SWAY,
            FontInstaller(self.root / "fonts"),
            program_icon_map_path=mapping.filepath,
            font_output_path=self.root / "cached.ttf",
        )
        self.daemon.create_icon_font(
            mapping,
            DEFAULT_BASE_FONT_PATH,
            self.daemon.font_output_path,
            self.daemon.font_family_name,
        )
        self.destination = self.root / "fonts" / "cached.ttf"
        self.destination.parent.mkdir()
        shutil.copy2(self.daemon.font_output_path, self.destination)

    def test_discovery_upgrades_old_missing_icons(self) -> None:
        mapping = self.daemon.program_icon_map
        _, old_codepoint = mapping.add_program("old-placeholder", PLACEHOLDER_ICON_PATH)
        mapping.add_program("old-missing", None)
        applications = self.root / "applications"
        applications.mkdir()
        for name in ("old-placeholder", "old-missing"):
            (applications / f"{name}.desktop").write_text(
                f"[Desktop Entry]\nIcon={self.icon}\n", encoding="utf-8"
            )
        with patch.object(self.daemon, "_desktop_application_paths", return_value=[applications]):
            self.assertTrue(self.daemon.discover_installed_programs())
            self.assertFalse(self.daemon.discover_installed_programs())
        saved = ProgramIconMap(mapping.filepath)
        self.assertEqual(saved.get_icon_path("old-placeholder"), self.icon)
        self.assertEqual(saved.get_unicode_id("old-placeholder"), old_codepoint)
        self.assertEqual(saved.get_icon_path("old-missing"), self.icon)
        self.assertIsNotNone(saved.get_unicode_id("old-missing"))

    def test_second_startup_uses_preinstalled_font_without_rebuilding(self) -> None:
        with patch.object(
            self.daemon, "discover_installed_programs", return_value=False
        ), patch.object(self.daemon, "create_icon_font") as build, patch.object(
            self.daemon, "install_icon_font"
        ) as install:
            self.daemon.run()

        build.assert_not_called()
        install.assert_not_called()
        self.connection.main.assert_called_once()
        self.assertEqual(self.daemon._active_unicode_id("app"), 0xE001)

    def test_first_startup_builds_notifies_and_exits_without_renaming(self) -> None:
        self.destination.unlink()
        with patch.object(
            self.daemon, "discover_installed_programs", return_value=False
        ), patch.object(self.daemon, "install_icon_font") as install, patch.object(
            self.daemon, "notify"
        ) as notify:
            self.daemon.run()

        install.assert_called_once()
        notify.assert_called_once()
        self.connection.main.assert_not_called()
        self.connection.command.assert_not_called()

    def test_new_program_is_installed_but_uses_loaded_placeholder(self) -> None:
        applications = self.root / "applications"
        applications.mkdir()
        desktop_paths = patch.object(
            self.daemon, "_desktop_application_paths", return_value=[applications]
        )
        desktop_paths.start()
        self.addCleanup(desktop_paths.stop)
        self.assertTrue(self.daemon.ensure_startup_font())

        (applications / "new-app.desktop").write_text(
            f"[Desktop Entry]\nIcon={self.icon}\n", encoding="utf-8"
        )

        workspace = Mock(num=1, name="1")
        window = SimpleNamespace(
            id=42,
            app_id="new-app",
            window_class=None,
            rect=SimpleNamespace(x=0, y=0),
        )
        workspace.leaves.return_value = [window]
        self.connection.get_tree.return_value.workspaces.return_value = [workspace]
        self.connection.get_tree.return_value.leaves.return_value = [window]

        with patch.object(self.daemon, "install_icon_font") as install, patch.object(
            self.daemon, "notify"
        ) as notify:
            self.daemon.on_window_event(
                self.connection, SimpleNamespace(change="new", container=window)
            )

        install.assert_called_once()
        notify.assert_called_once()
        self.assertEqual(
            self.daemon._active_unicode_id("new-app"), PLACEHOLDER_CODEPOINT
        )
        self.assertNotEqual(
            self.daemon.program_icon_map.get_unicode_id("new-app"),
            PLACEHOLDER_CODEPOINT,
    PLACEHOLDER_ICON_PATH,
        )

    def test_startup_class_and_executable_share_the_prebuilt_icon(self) -> None:
        applications = self.root / "applications"
        applications.mkdir()
        desktop = applications / "org.example.App.desktop"
        desktop.write_text(
            "[Desktop Entry]\nIcon=example\nStartupWMClass=ExampleClass\nExec=example-gui %U\n",
            encoding="utf-8",
        )
        empty_map = ProgramIconMap(self.root / "desktop-map.yaml")
        self.daemon.program_icon_map = empty_map

        with patch.object(
            self.daemon, "_desktop_application_paths", return_value=[applications]
        ), patch.object(
            self.daemon, "_installed_icon_index", return_value={"example": self.icon}
        ):
            self.assertTrue(self.daemon.discover_installed_programs())

        self.assertIsNotNone(empty_map.get_unicode_id("org.example.App"))
        self.assertIsNone(empty_map.get_unicode_id("ExampleClass"))
        for app_id in ("ExampleClass", "exampleclass", "example-gui"):
            self.assertEqual(
                self.daemon._get_window_name(
                    SimpleNamespace(app_id=app_id), Compositor.SWAY, self.daemon._desktop_entries
                ),
                "org.example.App",
            )

    def test_bulk_index_preserves_old_application_icon_precedence(self) -> None:
        preferred_svg = self.root / "hicolor" / "scalable" / "apps"
        preferred_png = self.root / "hicolor" / "128x128" / "apps"
        fallback = self.root / "char-white" / "apps" / "16"
        for directory in (preferred_svg, preferred_png, fallback):
            directory.mkdir(parents=True)

        color_png = preferred_png / "example.png"
        color_png.write_bytes(b"color")
        monochrome_svg = fallback / "example.svg"
        monochrome_svg.write_text("<svg/>", encoding="utf-8")

        def preferred(extension: str) -> list[Path]:
            return [preferred_svg] if extension == "svg" else [preferred_png]

        with patch.object(
            WorkspaceIconDaemon,
            "_preferred_icon_search_paths",
            side_effect=preferred,
        ), patch.object(
            WorkspaceIconDaemon, "_icon_search_roots", return_value=[fallback]
        ):
            icon_index = self.daemon._installed_icon_index()

        self.assertEqual(icon_index["example"], color_png)

    def test_user_icon_overrides_same_named_system_icon(self) -> None:
        user_data = self.root / "user-share"
        system_data = self.root / "system-share"
        user_icons = user_data / "icons" / "hicolor" / "scalable" / "apps"
        system_icons = system_data / "icons" / "hicolor" / "scalable" / "apps"
        user_icons.mkdir(parents=True)
        system_icons.mkdir(parents=True)
        user_icon = user_icons / "example.svg"
        user_icon.write_text("<svg id='user'/>", encoding="utf-8")
        (system_icons / "example.svg").write_text(
            "<svg id='system'/>", encoding="utf-8"
        )

        with patch.dict(
            "os.environ",
            {
                "XDG_DATA_HOME": str(user_data),
                "XDG_DATA_DIRS": str(system_data),
            },
        ):
            icon_index = self.daemon._installed_icon_index()

        self.assertEqual(icon_index["example"], user_icon)

    def test_preferred_icon_paths_follow_xdg_data_directory_order(self) -> None:
        user_data = self.root / "user-share"
        first_system_data = self.root / "first-system-share"
        second_system_data = self.root / "second-system-share"

        with patch.dict(
            "os.environ",
            {
                "XDG_DATA_HOME": str(user_data),
                "XDG_DATA_DIRS": (
                    f"{first_system_data}:{second_system_data}:{first_system_data}"
                ),
            },
        ):
            paths = WorkspaceIconDaemon._preferred_icon_search_paths("svg")

        scalable_suffix = Path("icons/hicolor/scalable/apps")
        scalable_paths = [
            path for path in paths if path.parts[-4:] == scalable_suffix.parts
        ]
        self.assertEqual(
            scalable_paths,
            [
                user_data / scalable_suffix,
                first_system_data / scalable_suffix,
                second_system_data / scalable_suffix,
            ],
        )

    def test_png_precedence_prefers_128_over_larger_and_smaller_icons(self) -> None:
        directories = {
            size: self.root / "hicolor" / f"{size}x{size}" / "apps"
            for size in (16, 128, 512)
        }
        for size, directory in directories.items():
            directory.mkdir(parents=True)
            (directory / "example.png").write_bytes(str(size).encode())

        ordered = [directories[size] for size in (128, 512, 16)]

        def preferred(extension: str) -> list[Path]:
            return [] if extension == "svg" else ordered

        with patch.object(
            WorkspaceIconDaemon,
            "_preferred_icon_search_paths",
            side_effect=preferred,
        ), patch.object(WorkspaceIconDaemon, "_icon_search_roots", return_value=[]):
            icon_index = self.daemon._installed_icon_index()

        self.assertEqual(icon_index["example"], directories[128] / "example.png")

    def test_normal_startup_stops_previous_daemon_before_writing_pid(self) -> None:
        args = SimpleNamespace(
            compositor="sway",
            program_icon_map=self.root / "map.yaml",
            base_font=DEFAULT_BASE_FONT_PATH,
            font_output=self.root / "cached.ttf",
            font_family_name="WorkspaceIconDaemon",
            unique_icons="numbers_subscript",
            no_placeholder_icon=False,
            workspace_icons=True,
            workspace_labels=None,
            titlebar_icons=True,
            reset=False,
            reset_and_rebuild=False,
            verbose=False,
        )
        calls = Mock()
        daemon = Mock()
        daemon.font_installer.fonts_dir = self.root / "fonts"

        with patch(
            "workspace_icon_daemon.daemon.parse_arguments", return_value=args
        ), patch("workspace_icon_daemon.daemon.i3ipc.Connection"), patch(
            "workspace_icon_daemon.daemon.WorkspaceIconDaemon", return_value=daemon
        ), patch(
            "workspace_icon_daemon.daemon.signal.signal"
        ), patch(
            "workspace_icon_daemon.daemon.stop_running_daemon",
            wraps=lambda path: calls.stop(path),
        ), patch(
            "workspace_icon_daemon.daemon.write_pid_file",
            wraps=lambda path: calls.write(path),
        ), patch(
            "workspace_icon_daemon.daemon.remove_own_pid_file"
        ):
            main()

        pid_path = args.font_output.parent / "daemon.pid"
        self.assertEqual(calls.mock_calls, [call.stop(pid_path), call.write(pid_path)])
        daemon.run.assert_called_once_with()
