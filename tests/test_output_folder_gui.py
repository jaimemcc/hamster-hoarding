import csv
import time

import pytest

from hamster_hoarding.config import CameraSettings, Settings, load_settings


@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from hamster_hoarding.gui import main_window

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(main_window, "LAST_USED_CONFIG", tmp_path / "last_used.yaml")
    settings = Settings(
        output_dir=str(tmp_path / "original"),
        live_preview=False,
        load_last_saved=True,
        warmup_seconds=0,
        cameras=[CameraSettings(name="cam1", device="mock")],
    )
    win = main_window.MainWindow(settings)
    yield win, app
    win.close()


def wait_for_capture(win, app):
    deadline = time.monotonic() + 10
    while not win.capture_btn.isEnabled() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert win.capture_btn.isEnabled()


def test_choose_folder_and_keep_sessions_separate(window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    from hamster_hoarding.gui.main_window import MainWindow

    win, app = window
    win.session_edit.setText("experiment")
    win.note_edit.setText("old location")
    win.add_note()
    old_session = win.service.session
    chosen = tmp_path / "new folder"
    chosen.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(chosen))

    win.choose_output_folder()
    assert win.settings.output_dir == str(chosen)
    assert win.output_label.text() == str(chosen)
    assert win.service.session is None
    assert win.settings.last_session is None
    assert not win.resume_session_btn.isEnabled()
    assert old_session.root == tmp_path / "original" / "experiment"

    win.note_edit.setText("added food")
    win.add_note()
    win.capture_now()
    assert not win.output_btn.isEnabled()
    wait_for_capture(win, app)
    assert win.output_btn.isEnabled()
    root = chosen / "experiment"
    assert list((root / "cam1").glob("*.jpg"))
    with (root / "notes.csv").open(encoding="utf-8", newline="") as f:
        assert [row["note"] for row in csv.DictReader(f)] == ["added food"]
    win._save_state()
    restored = load_settings(tmp_path / "last_used.yaml")
    assert restored.output_dir == str(chosen)
    assert restored.last_session == "experiment"
    restarted = MainWindow(restored)
    try:
        assert restarted.output_label.text() == str(chosen)
        assert restarted.resume_session_btn.isEnabled()
        restarted.resume_last_session()
        assert restarted.service.session.root == root
        assert len(restarted.tiles["cam1"].history) == 1
    finally:
        restarted.close()


def test_cancel_same_folder_and_schedule_protect_active_session(window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    win, app = window
    win.session_edit.setText("existing")
    win.add_note()  # blank notes do not create a session
    win._ensure_session()
    session = win.service.session
    session.root.parent.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: "")
    win.choose_output_folder()
    assert win.service.session is session
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory", lambda *args: str(session.root.parent.resolve())
    )
    win.choose_output_folder()
    assert win.service.session is session
    assert win.settings.last_session == "existing"

    win.start_schedule()
    assert not win.output_btn.isEnabled()
    win.toggle_pause()
    assert not win.output_btn.isEnabled()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(tmp_path))
    win.choose_output_folder()
    assert win.service.session is session
    win.stop_schedule()
    app.processEvents()
    assert win.output_btn.isEnabled()


def wait_for_preview(win, app):
    deadline = time.monotonic() + 10
    while any(not tile.live_check.isEnabled() for tile in win.tiles.values()):
        assert time.monotonic() < deadline
        app.processEvents()
        time.sleep(0.01)


def test_preview_selection_and_captures(window, tmp_path):
    from hamster_hoarding.gui.main_window import MainWindow

    _, app = window
    settings = Settings(
        output_dir=str(tmp_path),
        warmup_seconds=0,
        cameras=[CameraSettings(name=f"cam{i}", device="mock") for i in (1, 2)],
    )
    win = MainWindow(settings)
    try:
        first, second = win.tiles["cam1"], win.tiles["cam2"]
        assert first.live_check.isChecked() and not second.live_check.isChecked()
        assert set(win.service.cameras) == {"cam1"}

        second.live_check.setChecked(True)
        wait_for_preview(win, app)
        assert not first.live_check.isChecked() and second.live_check.isChecked()
        assert set(win.service.cameras) == {"cam2"}
        win.capture_now()
        wait_for_capture(win, app)
        assert len(first.history) == len(second.history) == 1
        assert first.history_label.text().startswith("1/1")
        assert second.history_label.text().startswith("live")
        assert set(win.service.cameras) == {"cam2"}

        win._save_state()
        restored = load_settings(tmp_path / "last_used.yaml")
        assert restored.live_preview and restored.preview_camera == "cam2"
        restarted = MainWindow(restored)
        try:
            assert restarted.tiles["cam2"].live_check.isChecked()
            assert set(restarted.service.cameras) == {"cam2"}
        finally:
            restarted.close()
        second.live_check.setChecked(False)
        wait_for_preview(win, app)
        assert not win.service.cameras
        assert second.history_label.text().startswith("1/1")
        win._save_state()
        assert not load_settings(tmp_path / "last_used.yaml").live_preview
    finally:
        win.close()


def test_preview_open_failure_leaves_other_cameras_available(window, tmp_path, monkeypatch):
    from hamster_hoarding import service as service_module
    from hamster_hoarding.gui.main_window import MainWindow

    _, app = window
    real_create = service_module.create_camera

    def create_camera(cs):
        cam = real_create(cs)
        if cs.name == "cam2":
            def fail():
                raise RuntimeError("camera unavailable")

            cam.start = fail
        return cam

    monkeypatch.setattr(service_module, "create_camera", create_camera)
    win = MainWindow(Settings(cameras=[
        CameraSettings(name="cam1", device="mock"),
        CameraSettings(name="cam2", device="mock"),
    ]))
    try:
        win.tiles["cam2"].live_check.setChecked(True)
        wait_for_preview(win, app)
        assert not any(tile.live_check.isChecked() for tile in win.tiles.values())
        assert not win.service.cameras
        assert "camera unavailable" in win.tiles["cam2"].image.text()
        assert "camera unavailable" in win.log.toPlainText()
        win.tiles["cam1"].live_check.setChecked(True)
        wait_for_preview(win, app)
        assert set(win.service.cameras) == {"cam1"}
    finally:
        win.close()


def test_fullscreen_live_preview_updates_and_exits(window, tmp_path, monkeypatch):
    import numpy as np
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from hamster_hoarding.cameras.camera import Frame
    from hamster_hoarding.gui.main_window import MainWindow

    _, app = window
    win = MainWindow(Settings(
        output_dir=str(tmp_path),
        warmup_seconds=0.5,
        cameras=[CameraSettings(name=f"cam{i}", device="mock") for i in (1, 2)],
    ))
    try:
        first, second = win.tiles["cam1"], win.tiles["cam2"]
        assert first.fullscreen_btn.isEnabled()
        assert not second.fullscreen_btn.isEnabled()
        image = np.zeros((600, 800, 3), dtype=np.uint8)
        image[:, :] = (0, 0, 255)
        cam = win.service.cameras["cam1"]
        monkeypatch.setattr(cam, "latest", lambda: Frame(image, time.time()))
        first.browse_index = 0  # full screen must follow live even while browsing history
        first.fullscreen_btn.click()
        app.processEvents()
        win._refresh_previews()
        dialog = win.fullscreen_preview
        assert dialog.isFullScreen()
        pixmap = dialog.image.pixmap()
        assert pixmap.width() / pixmap.devicePixelRatio() > first.image.width()
        assert pixmap.toImage().pixelColor(10, 10).red() == 255

        image[:, :] = (255, 0, 0)
        win._refresh_previews()
        assert dialog.image.pixmap().toImage().pixelColor(10, 10).blue() == 255

        win.capture_now()
        deadline = time.monotonic() + 10
        while "paused during capture" not in dialog.status.text():
            assert time.monotonic() < deadline
            app.processEvents()
            time.sleep(0.01)
        wait_for_capture(win, app)
        win._refresh_previews()
        assert dialog.isVisible()
        assert dialog.status.text() == "cam1: live preview"

        QTest.keyClick(dialog, Qt.Key_Escape)
        assert not dialog.isVisible()
        assert set(win.service.cameras) == {"cam1"}

        first.fullscreen_btn.click()
        second.live_check.setChecked(True)
        wait_for_preview(win, app)
        assert not dialog.isVisible()
        assert not first.fullscreen_btn.isEnabled()
        assert second.fullscreen_btn.isEnabled()
        second.live_check.setChecked(False)
        wait_for_preview(win, app)
        assert not second.fullscreen_btn.isEnabled()
    finally:
        win.close()
