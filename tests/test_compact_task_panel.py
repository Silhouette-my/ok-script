"""Qt monitor lifecycle and controls, without starting capture or game tasks."""
import os
import gc
import time
import unittest
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import Theme, setTheme

from ok.core.events import communicate
from ok.ui.qt.widget.CompactTaskPanel import CompactTaskPanel


class TestCompactTaskPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.main = QWidget()
        self.main.main_window_config = {}
        self.main.exit_event = Event()
        self.main.app = SimpleNamespace(tr=str, start_controller=SimpleNamespace(starting=False))
        self.task = SimpleNamespace(name='Daily', start_time=time.time() - 65,
                                    running=True, enabled=True, paused=False,
                                    logger=SimpleNamespace(name='DailyTask'), info={'current progress': '4 / 6'})
        self.task.pause = Mock(side_effect=lambda: setattr(self.task, 'paused', True))
        self.task.unpause = Mock(side_effect=lambda: setattr(self.task, 'paused', False))
        self.main.executor = SimpleNamespace(current_task=None, paused=False, exclusive_owner=None,
            start=Mock(side_effect=lambda: setattr(self.main.executor, 'paused', False)),
            stop_current_task=Mock(side_effect=lambda: setattr(self.task, 'enabled', False)))
        self.main.bring_to_front = Mock(side_effect=self.main.showNormal)
        self.panel = CompactTaskPanel(self.main)
        self.main.show()
        self.pump()

    def pump(self):
        self.app.processEvents()
        self.app.processEvents()

    def tearDown(self):
        self.panel.dispose()
        self.main.close()
        self.main.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        # Drop Python wrappers before qfluentwidgets refreshes its weak style
        # registry in a subsequent theme test.
        self.panel = None
        self.main = None
        gc.collect()

    def run_task(self):
        self.main.executor.current_task = self.task
        communicate.task.emit(self.task)
        self.panel.refresh()

    def test_minimize_restore_and_persistent_preference(self):
        self.assertFalse(self.panel.isVisible())
        self.main.showMinimized()
        self.pump()
        self.assertTrue(self.panel.isVisible())
        self.main.showNormal()
        self.pump()
        self.assertFalse(self.panel.isVisible())
        self.panel.pin_button.click()
        self.assertTrue(self.panel.isVisible())
        self.assertTrue(self.main.main_window_config['compact_panel_persistent'])
        self.assertTrue(self.panel.persistent_action.isChecked())
        self.panel.persistent_action.setChecked(False)
        self.assertFalse(self.panel.isVisible())
        self.assertFalse(self.panel.timer.isActive())
        self.assertFalse(self.panel.pin_button.isChecked())

    def test_pause_resume_stop_and_exclusive_owner(self):
        self.run_task()
        self.panel.start_button.click()
        self.assertTrue(self.task.paused)
        self.assertIn('Paused', self.panel.status_label.text())
        self.main.executor.paused = True
        self.panel.start_button.click()
        self.assertFalse(self.task.paused)
        self.assertFalse(self.main.executor.paused)
        self.main.executor.exclusive_owner = 'mcp'
        self.panel.refresh()
        self.assertFalse(self.panel.start_button.isEnabled())
        self.assertFalse(self.panel.stop_button.isEnabled())
        self.panel._stop_clicked()
        self.main.executor.stop_current_task.assert_not_called()
        self.main.executor.exclusive_owner = None
        self.panel.refresh()
        self.panel.stop_button.click()
        self.main.executor.stop_current_task.assert_called_once()

    def test_start_uses_card_and_does_not_duplicate_startup(self):
        card = SimpleNamespace(task=SimpleNamespace(first_run_alert=None), start_clicked=Mock())
        self.panel._start_card(card)
        card.start_clicked.assert_called_once()
        self.main.app.start_controller.starting = True
        self.panel._start_card(card)
        card.start_clicked.assert_called_once()

    def test_first_run_confirmation_is_visible(self):
        card = SimpleNamespace(task=SimpleNamespace(first_run_alert='Confirm', config={}), start_clicked=Mock())
        self.panel._start_card(card)
        self.main.bring_to_front.assert_called_once()
        card.start_clicked.assert_called_once()

    def test_task_events_completion_error_and_new_run(self):
        self.run_task()
        communicate.log.emit(20, 'DailyTask:claim rewards')
        communicate.log.emit(20, 'Capture:background log')
        self.panel.refresh()
        self.assertIn('claim rewards', self.panel.event_label.text())
        communicate.task_done.emit(self.task)
        self.main.executor.current_task = None
        self.panel.refresh()
        self.assertIn('Completed', self.panel.status_label.text())
        elapsed = self.panel._elapsed
        self.panel.refresh()
        self.assertEqual(elapsed, self.panel._elapsed)
        self.task.start_time = time.time()
        self.run_task()
        self.assertIn('Running', self.panel.status_label.text())
        communicate.notification.emit('Capture failed', self.task.name, True)
        self.main.executor.current_task = None
        self.panel.refresh()
        self.assertIn('Failed', self.panel.status_label.text())
        self.assertEqual('Capture failed', self.panel.event_label.text())

    def test_four_row_layout_columns_overflow_and_collapse(self):
        self.run_task()
        self.main.showMinimized()
        self.pump()
        for count in (4, 5, 8, 9, 1, 0):
            self.task.info = {f'key{i}': f'value{i}' for i in range(count)}
            self.panel.refresh()
            self.pump()
            self.assertEqual(80, self.panel.info_scroll.height())
            self.assertEqual(420 if count > 4 else 324, self.panel.width())
            visible = [row for row, _, _ in self.panel.info_rows if not row.isHidden()]
            self.assertEqual(count, len(visible))
            self.assertTrue(all(row.height() == 20 for row in visible))
            if count == 8:
                index = self.panel.info_grid.indexOf(self.panel.info_rows[4][0])
                self.assertEqual((0, 1), self.panel.info_grid.getItemPosition(index)[:2])
            self.assertEqual(count > 8, self.panel.info_scroll.verticalScrollBar().maximum() > 0)

    def test_theme_change_and_cleanup(self):
        self.run_task()
        setTheme(Theme.DARK)
        self.pump()
        self.assertFalse(self.panel.stop_button.icon().isNull())
        setTheme(Theme.LIGHT)
        self.panel.dispose()
        self.assertFalse(self.panel.timer.isActive())
        for signal, callback in self.panel._subscriptions:
            self.assertNotIn(callback, signal._subscribers)
        # Queued event callbacks must be safe after disposal.
        self.panel._on_log(20, 'DailyTask:late log')
        self.panel.sync_visibility()
        self.assertFalse(self.panel.isVisible())


if __name__ == '__main__':
    unittest.main()
