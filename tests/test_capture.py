import csv
import sys
import time

import pytest

from hamster_hoarding.config import CameraSettings, Settings, load_settings
from hamster_hoarding.service import CaptureService
from hamster_hoarding.storage import Session


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux device paths")
def test_detection_deduplicates_device_aliases(tmp_path, monkeypatch):
    from hamster_hoarding.cameras import detect

    video1 = tmp_path / "video1"
    video2 = tmp_path / "video2"
    video1.touch()
    video2.touch()
    by_path = tmp_path / "by-path"
    by_path.mkdir()
    (by_path / "usb-a-video-index0").symlink_to(video1)
    (by_path / "usbv2-a-video-index0").symlink_to(video1)
    (by_path / "usb-b-video-index0").symlink_to(video2)
    (by_path / "usb-a-video-index1").symlink_to(video1)
    monkeypatch.setattr(detect, "Path", lambda _: by_path)

    assert detect.candidate_devices() == [
        str(by_path / "usb-a-video-index0"),
        str(by_path / "usb-b-video-index0"),
    ]


def test_default_config_loads():
    settings = load_settings()
    assert [c.name for c in settings.cameras] == ["cam1", "cam2", "cam3", "cam4"]
    assert settings.cameras[0].metadata["animal_id"] == "H01"


def test_metadata_in_filename_and_csv(tmp_path):
    settings = Settings(
        output_dir=str(tmp_path),
        warmup_seconds=0,
        metadata_fields=["animal_id", "cage"],
        filename_fields=["animal_id"],
        cameras=[CameraSettings(name="cam1", device="mock", metadata={"animal_id": "H 07"})],
    )
    service = CaptureService(settings)
    service.open_cameras()
    try:
        service.new_session("m")
        service.capture_all()
    finally:
        service.close_cameras()
    (image,) = (tmp_path / "m" / "cam1").glob("*.jpg")
    assert image.name.startswith("cam1_H-07_")
    (row,) = csv.DictReader((tmp_path / "m" / "captures.csv").open())
    assert row["animal_id"] == "H 07" and row["cage"] == ""


def test_rotate_swaps_dimensions():
    from hamster_hoarding.cameras.camera import create_camera

    cam = create_camera(CameraSettings(name="r", device="mock", rotate=90))
    cam.start()
    try:
        frame = cam.wait_for_frame()
    finally:
        cam.stop()
    h, w = frame.image.shape[:2]
    assert (h, w) == (640, 480)


def test_pause_skips_scheduled_captures(tmp_path):
    settings = Settings(
        output_dir=str(tmp_path),
        warmup_seconds=0,
        interval_minutes=0.02,
        cameras=[CameraSettings(name="cam1", device="mock")],
    )
    service = CaptureService(settings)
    service.open_cameras()
    service.new_session("p")
    try:
        service.start_schedule()
        time.sleep(1.5)
        service.pause()
        time.sleep(0.5)
        count = len(list((tmp_path / "p" / "cam1").glob("*.jpg")))
        time.sleep(2.5)  # > 2 intervals while paused
        assert len(list((tmp_path / "p" / "cam1").glob("*.jpg"))) == count
        service.resume()
        time.sleep(1.5)
        assert len(list((tmp_path / "p" / "cam1").glob("*.jpg"))) > count
    finally:
        service.shutdown()


def test_settings_roundtrip_and_startup_choice(tmp_path, monkeypatch):
    from hamster_hoarding import config

    last = tmp_path / "last_used.yaml"
    monkeypatch.setattr(config, "LAST_USED_CONFIG", last)
    base = load_settings()

    # no saved file, or saved without the flag -> base config
    assert config.resolve_startup_settings(config.DEFAULT_CONFIG)[1] == config.DEFAULT_CONFIG
    base.cameras[0].rotate = 180
    base.last_session = "s1"
    config.save_settings(base, last)
    assert config.resolve_startup_settings(config.DEFAULT_CONFIG)[1] == config.DEFAULT_CONFIG

    base.load_last_saved = True
    config.save_settings(base, last)
    restored, path = config.resolve_startup_settings(config.DEFAULT_CONFIG)
    assert path == last
    assert restored == base

    last.write_text("not: [valid")  # corrupt file falls back instead of crashing
    assert config.resolve_startup_settings(config.DEFAULT_CONFIG)[1] == config.DEFAULT_CONFIG


def test_resume_session_keeps_data_and_adds_new_columns(tmp_path):
    cams = [CameraSettings(name="cam1", device="mock", metadata={"animal_id": "H1"})]
    first = Settings(
        output_dir=str(tmp_path), warmup_seconds=0, metadata_fields=["animal_id"], cameras=cams
    )
    service = CaptureService(first)
    service.open_cameras()
    service.new_session("s")
    service.capture_all()
    service.close_cameras()

    second = Settings(
        output_dir=str(tmp_path),
        warmup_seconds=0,
        metadata_fields=["animal_id", "condition"],
        cameras=[CameraSettings(name="cam1", device="mock", metadata={"condition": "drug"})],
    )
    service = CaptureService(second)
    service.open_cameras()
    service.new_session("s")  # same name -> resume
    time.sleep(1.1)  # distinct timestamp for the file name
    service.capture_all()
    service.close_cameras()

    rows = list(csv.DictReader((tmp_path / "s" / "captures.csv").open()))
    assert len(rows) == 2
    assert rows[0]["animal_id"] == "H1" and rows[0]["condition"] == ""
    assert rows[1]["condition"] == "drug"


def test_capture_without_streaming_opens_one_camera_at_a_time(tmp_path, monkeypatch):
    from hamster_hoarding import service as service_module

    open_now, peak, opened = set(), [0], []
    real_create = service_module.create_camera

    def tracking_create(cs):
        cam = real_create(cs)
        start, stop = cam.start, cam.stop

        def tracked_start():
            start()
            open_now.add(cs.name)
            opened.append(cs.name)
            peak[0] = max(peak[0], len(open_now))

        def tracked_stop():
            stop()
            open_now.discard(cs.name)

        cam.start, cam.stop = tracked_start, tracked_stop
        return cam

    monkeypatch.setattr(service_module, "create_camera", tracking_create)
    settings = Settings(
        output_dir=str(tmp_path),
        warmup_seconds=0,
        live_preview=False,
        cameras=[CameraSettings(name=f"cam{i}", device="mock") for i in (1, 2, 3)],
    )
    service = CaptureService(settings)  # note: open_cameras() never called
    service.new_session("od")
    results = service.capture_all()

    assert all(r.error is None for r in results)
    assert opened == ["cam1", "cam2", "cam3"]
    assert peak[0] == 1 and not open_now and not service.cameras
    session = service.session
    assert [len(session.images(f"cam{i}")) for i in (1, 2, 3)] == [1, 1, 1]


def test_capture_all_works_while_streaming(tmp_path):
    settings = Settings(
        output_dir=str(tmp_path),
        warmup_seconds=0,
        cameras=[CameraSettings(name="cam1", device="mock")],
    )
    service = CaptureService(settings)
    service.open_cameras()
    try:
        service.new_session("live")
        assert service.capture_all()[0].error is None
        assert "cam1" in service.cameras  # stream left running
    finally:
        service.shutdown()


def test_exclusive_preview_pauses_for_sequential_capture(tmp_path, monkeypatch):
    from hamster_hoarding import service as service_module

    active = set()
    opened = []
    real_create = service_module.create_camera

    def tracking_create(cs):
        cam = real_create(cs)
        start, stop = cam.start, cam.stop

        def tracked_start():
            assert not active
            start()
            active.add(cs.name)
            opened.append(cs.name)

        def tracked_stop():
            stop()
            active.remove(cs.name)

        cam.start, cam.stop = tracked_start, tracked_stop
        return cam

    monkeypatch.setattr(service_module, "create_camera", tracking_create)
    settings = Settings(
        output_dir=str(tmp_path),
        warmup_seconds=0,
        cameras=[CameraSettings(name=f"cam{i}", device="mock") for i in (1, 2, 3)],
    )
    service = CaptureService(settings)
    try:
        assert service.set_preview_camera("cam1") is None
        assert service.set_preview_camera("cam2") is None
        service.new_session("sequential")
        assert all(result.error is None for result in service.capture_all())
        assert opened == ["cam1", "cam2", "cam1", "cam2", "cam3", "cam2"]
        assert active == {"cam2"}
        assert set(service.cameras) == {"cam2"}
    finally:
        service.shutdown()
    assert not active


def test_preview_restart_failure_is_reported(tmp_path, monkeypatch):
    from hamster_hoarding import service as service_module

    real_create = service_module.create_camera
    created = []

    def failing_restart(cs):
        cam = real_create(cs)
        if not created:
            start = cam.start
            attempts = 0

            def start_once():
                nonlocal attempts
                attempts += 1
                if attempts > 1:
                    raise RuntimeError("restart failed")
                start()

            cam.start = start_once
        created.append(cam)
        return cam

    monkeypatch.setattr(service_module, "create_camera", failing_restart)
    settings = Settings(
        output_dir=str(tmp_path),
        warmup_seconds=0,
        cameras=[CameraSettings(name="cam1", device="mock")],
    )
    service = CaptureService(settings)
    errors = []
    service.on_preview_error = lambda name, error: errors.append((name, error))
    try:
        assert service.set_preview_camera("cam1") is None
        assert service.capture_all()[0].error is None
        assert errors == [("cam1", "restart failed")]
        assert not service.cameras
    finally:
        service.shutdown()


def test_scheduled_capture_with_exclusive_preview(tmp_path):
    import threading

    settings = Settings(
        output_dir=str(tmp_path),
        warmup_seconds=0,
        interval_minutes=10,
        cameras=[CameraSettings(name=f"cam{i}", device="mock") for i in (1, 2)],
    )
    service = CaptureService(settings)
    completed = threading.Event()
    captured = []

    def on_results(results):
        captured.extend(results)
        completed.set()

    service.on_results = on_results
    try:
        assert service.set_preview_camera("cam1") is None
        service.new_session("scheduled")
        service.start_schedule()
        assert completed.wait(10)
        assert [result.camera for result in captured] == ["cam1", "cam2"]
        assert all(result.error is None for result in captured)
        assert set(service.cameras) == {"cam1"}
    finally:
        service.shutdown()


def test_notes_are_timestamped_and_appended(tmp_path):
    settings = Settings(output_dir=str(tmp_path), cameras=[])
    session = Session(settings, "n")
    session.start()
    session.add_note("added food, cage 2")
    session.add_note("Schedule stopped", kind="event")
    rows = list(csv.DictReader(session.notes_path.open(encoding="utf-8")))
    assert [r["kind"] for r in rows] == ["note", "event"]
    assert rows[0]["note"] == "added food, cage 2"
    assert rows[0]["timestamp"][:4].isdigit() and "T" in rows[0]["timestamp"]


def test_capture_layout_and_log(tmp_path):
    settings = Settings(
        output_dir=str(tmp_path),
        warmup_seconds=0,
        cameras=[CameraSettings(name=f"cam{i}", device="mock") for i in (1, 2)],
    )
    service = CaptureService(settings)
    assert service.open_cameras() == {}
    try:
        service.new_session("test")
        results = service.capture_all()
    finally:
        service.close_cameras()

    assert all(r.error is None for r in results)
    root = tmp_path / "test"
    for cam in ("cam1", "cam2"):
        files = list((root / cam).glob(f"{cam}_*.jpg"))
        assert len(files) == 1
    rows = list(csv.DictReader((root / "captures.csv").open()))
    assert {r["camera"] for r in rows} == {"cam1", "cam2"}
    assert (root / "session.json").exists()
