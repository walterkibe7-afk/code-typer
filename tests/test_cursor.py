import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import cursor


class CursorTimingTests(unittest.TestCase):
    def test_drift_does_not_move_while_typing(self):
        stop = threading.Event()
        choreographer = cursor.Choreographer(
            job={"id": "test", "workspace": "test", "steps": [{}]},
            cfg={
                "drift_radius_px": 100,
                "pause_on_user_ms": 0,
                "idle_min_ms": 0,
                "idle_max_ms": 0,
            },
            status_file="unused",
            stop=stop,
        )
        choreographer.mouse = mock.Mock()
        choreographer.mouse.wait_until_idle.return_value = True
        choreographer.mouse.move_to.side_effect = lambda *args, **kwargs: stop.set()
        choreographer._status = mock.Mock(
            side_effect=[
                {"id": "test", "state": "typing", "step": 1, "done": 1},
                {"id": "test", "state": "done", "step": 1},
            ]
        )

        choreographer._drift(0)

        choreographer.mouse.move_to.assert_not_called()

    def test_ready_drift_finishes_before_acknowledgement(self):
        events = []
        stop = threading.Event()
        job = {"id": "test", "workspace": "test", "steps": [{}], "mouseSync": True}
        choreographer = cursor.Choreographer(
            job=job,
            cfg={
                "focus_click": False,
                "drift": True,
                "drift_radius_px": 100,
                "pause_on_user_ms": 0,
                "speed_px_per_second": 1000,
            },
            status_file="unused",
            stop=stop,
        )
        mouse = mock.Mock()
        mouse.wait_until_idle.return_value = True
        mouse.move_to.side_effect = lambda *args, **kwargs: events.append("move") or True
        status = {"id": "test", "state": "ready", "step": 1, "request": 0}
        choreographer._status = mock.Mock(return_value=status)
        def acknowledge(index, request):
            events.append("ack")
            stop.set()
        choreographer._acknowledge = mock.Mock(side_effect=acknowledge)
        window = cursor.Window(1, cursor.Rect(0, 0, 1000, 800))
        with (
            mock.patch.object(cursor, "find_window", return_value=window),
            mock.patch.object(cursor, "Mouse", return_value=mouse),
            mock.patch.object(cursor, "window_rect", return_value=window.rect),
            mock.patch.object(cursor, "_begin_precise_timing"),
            mock.patch.object(cursor, "_end_precise_timing"),
        ):
            choreographer._run()
        self.assertEqual(events, ["move", "ack"])

    def test_periodic_movement_is_acknowledged_after_it_finishes(self):
        events = []
        stop = threading.Event()
        job = {"id": "test", "workspace": "test", "steps": [{}], "mouseSync": True}
        choreographer = cursor.Choreographer(
            job=job,
            cfg={"focus_click": True, "drift": True, "drift_radius_px": 100,
                 "pause_on_user_ms": 0, "speed_px_per_second": 1000},
            status_file="unused", stop=stop,
        )
        mouse = mock.Mock()
        mouse.wait_until_idle.return_value = True
        mouse.move_to.side_effect = lambda *args, **kwargs: events.append("move") or True
        choreographer._status = mock.Mock(
            return_value={"id": "test", "state": "mouse", "step": 1, "request": 2}
        )
        def acknowledge(index, request):
            events.append(("ack", index, request))
            stop.set()
        choreographer._acknowledge = mock.Mock(side_effect=acknowledge)
        window = cursor.Window(1, cursor.Rect(0, 0, 1000, 800))
        with (
            mock.patch.object(cursor, "find_window", return_value=window),
            mock.patch.object(cursor, "Mouse", return_value=mouse),
            mock.patch.object(cursor, "window_rect", return_value=window.rect),
            mock.patch.object(cursor, "_begin_precise_timing"),
            mock.patch.object(cursor, "_end_precise_timing"),
        ):
            choreographer._run()
        self.assertEqual(events, ["move", ("ack", 0, 2)])
        mouse.click.assert_not_called()

    def test_missing_window_reports_an_error(self):
        stop = threading.Event()
        choreographer = cursor.Choreographer(
            job={"id": "test", "workspace": "test", "steps": [{}], "mouseSync": True},
            cfg={}, status_file="unused", stop=stop,
        )
        choreographer._status = mock.Mock(
            return_value={"id": "test", "state": "ready", "step": 1, "request": 0}
        )
        def acknowledge(index, request, error):
            self.assertEqual((index, request, error), (0, 0, "editor window not found"))
            stop.set()
        choreographer._acknowledge = mock.Mock(side_effect=acknowledge)
        with (
            mock.patch.object(cursor, "find_window", return_value=None),
            mock.patch.object(cursor, "_begin_precise_timing"),
            mock.patch.object(cursor, "_end_precise_timing"),
        ):
            choreographer._run()
        choreographer._acknowledge.assert_called_once()


    def test_acknowledgement_falls_back_when_atomic_replace_is_denied(self):
        with tempfile.TemporaryDirectory() as temporary:
            status_file = Path(temporary) / "status.json"
            choreographer = cursor.Choreographer(
                job={"id": "test", "workspace": "test", "steps": [{}]},
                cfg={},
                status_file=status_file,
                stop=threading.Event(),
            )
            with mock.patch.object(
                Path, "replace", side_effect=PermissionError(13, "Access is denied")
            ):
                choreographer._acknowledge(0, 7)
            payload = json.loads(
                (Path(temporary) / "mouse-ready.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                payload, {"id": "test", "step": 1, "request": 7, "error": None}
            )

    def test_mouse_action_failure_is_still_acknowledged(self):
        events = []
        stop = threading.Event()
        job = {"id": "test", "workspace": "test", "steps": [{}], "mouseSync": True}
        choreographer = cursor.Choreographer(
            job=job,
            cfg={
                "focus_click": True,
                "drift": True,
                "drift_radius_px": 100,
                "pause_on_user_ms": 0,
                "speed_px_per_second": 1000,
            },
            status_file="unused",
            stop=stop,
        )
        mouse = mock.Mock()
        mouse.wait_until_idle.return_value = True
        mouse.move_to.side_effect = PermissionError(13, "Access is denied")
        window = cursor.Window(1, cursor.Rect(0, 0, 1000, 800))
        choreographer._status = mock.Mock(
            return_value={"id": "test", "state": "ready", "step": 1, "request": 0}
        )

        def acknowledge(index, request):
            events.append((index, request))
            stop.set()

        choreographer._acknowledge = mock.Mock(side_effect=acknowledge)
        with (
            mock.patch.object(cursor, "find_window", return_value=window),
            mock.patch.object(cursor, "Mouse", return_value=mouse),
            mock.patch.object(cursor, "window_rect", return_value=window.rect),
            mock.patch.object(cursor, "_begin_precise_timing"),
            mock.patch.object(cursor, "_end_precise_timing"),
        ):
            choreographer._run()
        self.assertEqual(events, [(0, 0)])


if __name__ == "__main__":
    unittest.main()
