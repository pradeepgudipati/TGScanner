"""Unit tests for GUI auto-repeat handling of worker exit codes.

Regression coverage: the TOI worker exits 2 when a scan succeeds but finds
nothing (find_toi.py / api_server.py contract: 0=found, 2=no match,
1=error). The GUI must treat that as retryable, not as a fatal failure,
or auto-repeat stops after the first attempt.
"""

from __future__ import annotations

import threading
import unittest
from unittest.mock import MagicMock

from toi_gui import TOIFinderGUI, classify_attempt


class ClassifyAttemptTests(unittest.TestCase):
    def test_found(self) -> None:
        self.assertEqual(classify_attempt(True, 0), "found")

    def test_toi_no_match_exit_2_is_retryable(self) -> None:
        self.assertEqual(classify_attempt(False, 2), "no_match")

    def test_magazine_no_match_exit_0_is_retryable(self) -> None:
        # find_magazine.py returns 0 even when it finds nothing.
        self.assertEqual(classify_attempt(False, 0), "no_match")

    def test_worker_error_exit_1_is_fatal(self) -> None:
        self.assertEqual(classify_attempt(False, 1), "error")

    def test_other_nonzero_is_fatal(self) -> None:
        self.assertEqual(classify_attempt(False, 3), "error")


def _make_gui(attempt_results, loop_enabled):
    """Build a TOIFinderGUI without __init__, with a scripted worker."""
    gui = TOIFinderGUI.__new__(TOIFinderGUI)
    gui._search_lock = threading.Lock()
    gui._search_generation = 0
    gui.stop_search_flag = False
    gui.process = None
    gui._loop_requested = loop_enabled
    gui.loop_interval = 0.01

    gui.search_mode_menu = MagicMock()
    gui.search_mode_menu.get.return_value = "TOI Search"
    gui.ai_entry = MagicMock()
    gui.ai_entry.get.return_value = ""
    gui.search_button = MagicMock()
    gui.stop_btn = MagicMock()
    gui.status_label = MagicMock()

    outputs: list[str] = []
    gui.append_output = outputs.append  # type: ignore[method-assign]
    gui.play_alert_sound = lambda: None  # type: ignore[method-assign]
    gui._wait_interruptible = lambda seconds, generation: True  # type: ignore[method-assign]

    root = MagicMock()

    def after(_delay, fn, *args, **kwargs):
        fn(*args, **kwargs)

    root.after.side_effect = after
    gui.root = root

    calls: list = []

    def fake_attempt(generation, cmd, work_dir):
        result = attempt_results[min(len(calls), len(attempt_results) - 1)]
        calls.append(result)
        return result

    gui._run_single_attempt = fake_attempt  # type: ignore[method-assign]
    return gui, calls, outputs


class AutoRepeatLoopTests(unittest.TestCase):
    def test_retries_on_no_match_exit_2_until_found(self) -> None:
        gui, calls, outputs = _make_gui([(False, 2), (False, 2), (True, 0)], True)
        gui.run_search(0)
        self.assertEqual(len(calls), 3)
        self.assertTrue(any("File found" in line for line in outputs))

    def test_stops_immediately_on_worker_error(self) -> None:
        gui, calls, outputs = _make_gui([(False, 1), (True, 0)], True)
        gui.run_search(0)
        self.assertEqual(len(calls), 1)
        self.assertTrue(any("Search failed" in line for line in outputs))

    def test_no_match_without_loop_reports_no_matches(self) -> None:
        gui, calls, _outputs = _make_gui([(False, 2), (True, 0)], False)
        gui.run_search(0)
        self.assertEqual(len(calls), 1)
        statuses = [
            c.kwargs.get("text", "") for c in gui.status_label.configure.call_args_list
        ]
        self.assertIn("✗ No matches found", statuses)


if __name__ == "__main__":
    unittest.main()
