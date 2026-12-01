"""The reusable extractor keeps frame timing and releases video resources."""

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import download_model
from app.keypoints import extract, video
from app.keypoints.pose import NAMES
from app.keypoints.video import MAX_FRAMES, VideoError, VideoTooLongError
from tests.fakes import FakeFfmpeg


class FakeCapture:
    def __init__(
        self, frames: list[np.ndarray], frame_count: int | None = None
    ) -> None:
        self.frames = iter(frames)
        # What the file says it holds; by default, the frames given.
        self.frame_count = len(frames) if frame_count is None else frame_count
        self.released = False

    def get(self, property_id: int) -> int:
        if property_id == extract.cv2.CAP_PROP_FRAME_WIDTH:
            return 640
        if property_id == extract.cv2.CAP_PROP_FRAME_COUNT:
            return self.frame_count
        return 480

    def read(self) -> tuple[bool, np.ndarray | None]:
        frame = next(self.frames, None)
        return frame is not None, frame

    def release(self) -> None:
        self.released = True


class FakeLandmarker:
    def __enter__(self) -> "FakeLandmarker":
        return self

    def __exit__(self, *args: object) -> None:
        pass


def test_extract_returns_frames_without_writing_an_overlay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = FakeCapture([np.zeros((480, 640, 3), dtype=np.uint8)] * 2)
    timestamps = []
    monkeypatch.setattr(extract, "normalize", lambda source, target: None)
    monkeypatch.setattr(extract.cv2, "VideoCapture", lambda path: capture)
    monkeypatch.setattr(extract, "create_landmarker", lambda model: FakeLandmarker())

    def fake_detect(landmarker: FakeLandmarker, image: np.ndarray, time: int) -> object:
        timestamps.append(time)
        return SimpleNamespace(pose_landmarks=[])

    monkeypatch.setattr(extract, "detect", fake_detect)
    data = extract.extract_keypoints(Path("private-phone.mov"), Path("pose.task"))

    assert timestamps == [0, 67]
    assert data["video"] == {"width": 640, "height": 480, "fps": 15.0, "frame_count": 2}
    assert [frame["index"] for frame in data["frames"]] == [0, 1]
    assert [frame["landmarks"] for frame in data["frames"]] == [None, None]
    assert "private-phone" not in str(data)
    assert capture.released


def test_extract_releases_capture_after_detection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = FakeCapture([np.zeros((480, 640, 3), dtype=np.uint8)])
    monkeypatch.setattr(extract, "normalize", lambda source, target: None)
    monkeypatch.setattr(extract.cv2, "VideoCapture", lambda path: capture)
    monkeypatch.setattr(extract, "create_landmarker", lambda model: FakeLandmarker())

    def fail(*args: object) -> None:
        raise RuntimeError("pose failed")

    monkeypatch.setattr(extract, "detect", fail)
    with pytest.raises(RuntimeError, match="pose failed"):
        extract.extract_keypoints(Path("phone.mp4"), Path("pose.task"))
    assert capture.released


def test_extract_rejects_a_video_without_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = FakeCapture([])
    monkeypatch.setattr(extract, "normalize", lambda source, target: None)
    monkeypatch.setattr(extract.cv2, "VideoCapture", lambda path: capture)
    monkeypatch.setattr(extract, "create_landmarker", lambda model: FakeLandmarker())
    with pytest.raises(VideoError, match="no readable frames"):
        extract.extract_keypoints(Path("phone.mp4"), Path("pose.task"))
    assert capture.released


def test_a_too_long_video_fails_before_pose_detection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    capture = FakeCapture([frame], frame_count=1802)  # 2 minutes and 2 frames
    detected = []
    monkeypatch.setattr(extract, "normalize", lambda source, target: None)
    monkeypatch.setattr(extract.cv2, "VideoCapture", lambda path: capture)
    monkeypatch.setattr(extract, "create_landmarker", lambda model: FakeLandmarker())
    monkeypatch.setattr(extract, "detect", lambda *args: detected.append(args))

    with pytest.raises(VideoTooLongError):
        extract.extract_keypoints(Path("phone.mp4"), Path("pose.task"))

    assert detected == []
    assert capture.released


def test_a_video_one_frame_over_2_minutes_is_analyzed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ffmpeg can make one frame more than the video's own length.
    assert MAX_FRAMES == 1801
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    capture = FakeCapture([frame], frame_count=1801)
    monkeypatch.setattr(extract, "normalize", lambda source, target: None)
    monkeypatch.setattr(extract.cv2, "VideoCapture", lambda path: capture)
    monkeypatch.setattr(extract, "create_landmarker", lambda model: FakeLandmarker())
    monkeypatch.setattr(
        extract, "detect", lambda *args: SimpleNamespace(pose_landmarks=[])
    )

    data = extract.extract_keypoints(Path("phone.mp4"), Path("pose.task"))

    assert data["video"]["frame_count"] == 1


def standing_at(x: float, height: float) -> list[SimpleNamespace]:
    """A person centered at (x, 0.5), `height` tall: two corner points."""
    top = SimpleNamespace(x=x - 0.05, y=0.5 - height / 2, visibility=1, presence=1)
    bottom = SimpleNamespace(x=x + 0.05, y=0.5 + height / 2, visibility=1, presence=1)
    return [top] + [bottom] * (len(NAMES) - 1)


def test_the_patient_is_followed_through_a_gap_and_a_passer_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patient = standing_at(0.3, height=0.5)
    passer_by = standing_at(0.8, height=0.9)  # larger: nearer the camera
    # 2 seconds of the patient alone, longer than FORGET_PATIENT_SECONDS, so their
    # last position must keep moving forward with them.
    results = [[patient]] * 30
    results.append([])  # the patient is lost for a frame
    results.append([passer_by, patient])  # MediaPipe lists the passer-by first
    capture = FakeCapture([np.zeros((480, 640, 3), dtype=np.uint8)] * len(results))
    monkeypatch.setattr(extract, "normalize", lambda source, target: None)
    monkeypatch.setattr(extract.cv2, "VideoCapture", lambda path: capture)
    monkeypatch.setattr(extract, "create_landmarker", lambda model: FakeLandmarker())
    monkeypatch.setattr(
        extract,
        "detect",
        lambda landmarker, image, time: SimpleNamespace(
            pose_landmarks=results[round(time * 15 / 1000)]
        ),
    )

    frames = extract.extract_keypoints(Path("phone.mp4"), Path("p.task"))["frames"]

    assert [frame["people"] for frame in frames] == [1] * 30 + [0, 2]
    assert frames[-1]["landmarks"] == frames[0]["landmarks"]


def test_after_a_long_gap_the_largest_person_is_the_patient_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # After 13 frames (0.87 seconds) out of sight, the patient's old position no
    # longer counts, so the larger person is taken, as at the start of a video.
    patient = standing_at(0.3, height=0.5)
    larger = standing_at(0.8, height=0.9)
    results = [[patient]] + [[]] * 12 + [[patient, larger]]
    capture = FakeCapture([np.zeros((480, 640, 3), dtype=np.uint8)] * 14)
    monkeypatch.setattr(extract, "normalize", lambda source, target: None)
    monkeypatch.setattr(extract.cv2, "VideoCapture", lambda path: capture)
    monkeypatch.setattr(extract, "create_landmarker", lambda model: FakeLandmarker())
    monkeypatch.setattr(
        extract,
        "detect",
        lambda landmarker, image, time: SimpleNamespace(
            pose_landmarks=results[round(time * 15 / 1000)]
        ),
    )

    frames = extract.extract_keypoints(Path("phone.mp4"), Path("p.task"))["frames"]

    assert frames[0]["landmarks"]["nose"][0] == 0.25  # the patient
    assert frames[-1]["landmarks"]["nose"][0] == 0.75  # the larger person


def use_fakes(
    monkeypatch: pytest.MonkeyPatch, capture: FakeCapture, ffmpeg: FakeFfmpeg
) -> None:
    """Fake normalization, decoding, the model, and the overlay's ffmpeg."""
    monkeypatch.setattr(extract, "normalize", lambda source, target: None)
    monkeypatch.setattr(extract.cv2, "VideoCapture", lambda path: capture)
    monkeypatch.setattr(extract, "create_landmarker", lambda model: FakeLandmarker())
    monkeypatch.setattr(video.subprocess, "Popen", lambda *args, **kwargs: ffmpeg)


def test_overlay_cannot_hide_an_empty_video(monkeypatch: pytest.MonkeyPatch) -> None:
    ffmpeg = FakeFfmpeg(exit_code=1)  # an overlay with no frames fails to encode
    use_fakes(monkeypatch, FakeCapture([]), ffmpeg)
    with pytest.raises(VideoError, match="no readable frames"):
        extract.extract_keypoints(Path("phone.mp4"), Path("m.task"), Path("o.mp4"))
    assert ffmpeg.killed


def test_overlay_cannot_hide_a_detection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    capture = FakeCapture([np.zeros((480, 640, 3), dtype=np.uint8)])
    ffmpeg = FakeFfmpeg(exit_code=1)
    use_fakes(monkeypatch, capture, ffmpeg)

    def fail(*args: object) -> None:
        raise RuntimeError("pose failed")

    monkeypatch.setattr(extract, "detect", fail)
    with pytest.raises(RuntimeError, match="pose failed"):
        extract.extract_keypoints(Path("phone.mp4"), Path("m.task"), Path("o.mp4"))
    assert ffmpeg.killed and capture.released


def test_overlay_gets_every_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    capture = FakeCapture([np.zeros((480, 640, 3), dtype=np.uint8)] * 3)
    ffmpeg = FakeFfmpeg()
    use_fakes(monkeypatch, capture, ffmpeg)
    monkeypatch.setattr(
        extract, "detect", lambda *args: SimpleNamespace(pose_landmarks=[])
    )
    data = extract.extract_keypoints(Path("phone.mp4"), Path("m.task"), Path("o.mp4"))
    assert data["video"]["frame_count"] == 3
    assert len(ffmpeg.stdin.data) == 3 * 480 * 640 * 3
    assert not ffmpeg.killed


def test_a_missing_model_fails_before_any_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    normalized = []
    monkeypatch.setattr(extract, "normalize", lambda *args: normalized.append(args))

    def no_model(model: Path) -> None:
        raise FileNotFoundError(model)

    monkeypatch.setattr(extract, "create_landmarker", no_model)
    with pytest.raises(FileNotFoundError):
        extract.extract_keypoints(Path("phone.mp4"), Path("missing.task"))
    assert normalized == []


def test_the_model_is_downloaded_where_the_extractor_looks() -> None:
    assert download_model.MODEL_PATH == extract.DEFAULT_MODEL
    assert extract.DEFAULT_MODEL.parent.parent == Path(download_model.__file__).parent
