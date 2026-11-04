"""Non-activating, always-on-top task monitor for the Qt desktop UI."""

import re
import time

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QGraphicsDropShadowEffect, QGridLayout, QHBoxLayout,
    QLabel, QMenu, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)
from qfluentwidgets import FluentIcon, ToolButton, isDarkTheme, qconfig, themeColor

from ok.core.events import communicate
from ok.ui.qt.widget.UpdateConfigWidgetItem import value_to_string


class CompactTaskPanel(QWidget):
    def __init__(self, main_window):
        # A parented tool window would minimize along with its owner on Windows.
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.main_window = main_window
        self.executor = main_window.executor
        self._preferences = main_window.main_window_config
        self._persistent = bool(self._preferences.get('compact_panel_persistent', False))
        self._disposed = False
        self._positioned = False
        self._drag_offset = None
        self._last_task = None
        self._run = None
        self._result = ''
        self._elapsed = 0
        self._latest = self.tr('Waiting for task events')
        self._info_shape = None
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowTitle(self.tr('Task monitor'))
        self.setFixedWidth(324)
        font = QFont()
        font.setFamilies(['Microsoft YaHei UI', 'Segoe UI Variable', 'Segoe UI'])
        font.setPixelSize(12)
        font.setHintingPreference(QFont.PreferVerticalHinting)
        self.setFont(font)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 16)
        self.surface = QWidget(self)
        self.surface.setObjectName('compactSurface')
        outer.addWidget(self.surface)
        # The offscreen Qt backend can corrupt its backing store when a shadow
        # is combined with translucent, repeatedly resized tool windows.
        if QApplication.platformName() != 'offscreen':
            shadow = QGraphicsDropShadowEffect(self.surface)
            shadow.setBlurRadius(24)
            shadow.setOffset(0, 4)
            shadow.setColor(QColor(0, 0, 0, 48))
            self.surface.setGraphicsEffect(shadow)
        layout = QVBoxLayout(self.surface)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        header = QHBoxLayout()
        header.setSpacing(8)
        self.app_icon = QLabel()
        self.app_icon.setFixedSize(22, 22)
        self.app_icon.setAttribute(Qt.WA_TransparentForMouseEvents)
        header.addWidget(self.app_icon)
        self.task_label = self._label(header, self.tr('No running task'), 'taskName')
        self.task_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        header.setStretch(1, 1)
        controls = QHBoxLayout()
        controls.setSpacing(6)
        self.start_button = self._button(controls, FluentIcon.PLAY, self.tr('Start task'), self._toggle_task)
        self.stop_button = self._button(controls, QIcon(), self.tr('Stop task'), self._stop_clicked)
        self.pin_button = self._button(controls, FluentIcon.PIN, self.tr('Keep task monitor visible'))
        self.pin_button.setCheckable(True)
        self.pin_button.setChecked(self._persistent)
        self.pin_button.toggled.connect(self.set_persistent)
        self._button(controls, FluentIcon.FULL_SCREEN, self.tr('Return to main window'), main_window.bring_to_front)
        header.addLayout(controls)
        layout.addLayout(header)
        status_row = QHBoxLayout()
        self.status_label = self._label(status_row, self.tr('Idle'), 'statusBadge')
        status_row.addStretch()
        self.elapsed_label = self._label(status_row, '00:00', 'muted')
        layout.addLayout(status_row)

        self.info_area = QWidget(self.surface)
        self.info_grid = QGridLayout(self.info_area)
        self.info_grid.setContentsMargins(0, 0, 0, 0)
        self.info_grid.setVerticalSpacing(0)
        self.info_grid.setHorizontalSpacing(8)
        self.info_grid.setAlignment(Qt.AlignTop)
        self.info_scroll = QScrollArea(self.surface)
        self.info_scroll.setObjectName('infoScroll')
        self.info_scroll.setFrameShape(QScrollArea.NoFrame)
        self.info_scroll.setWidgetResizable(True)
        self.info_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.info_scroll.setFixedHeight(80)
        self.info_scroll.setWidget(self.info_area)
        self.info_rows = []
        self.info_placeholder = QLabel(self.tr('Waiting for task progress'), self.info_area)
        self.info_placeholder.setObjectName('muted')
        self.info_placeholder.setFixedHeight(20)
        self.info_grid.addWidget(self.info_placeholder, 0, 0)
        layout.addWidget(self.info_scroll)
        divider = QWidget(self.surface)
        divider.setObjectName('eventDivider')
        divider.setFixedHeight(1)
        layout.addWidget(divider)
        event_header = QHBoxLayout()
        self._label(event_header, self.tr('Latest event'), 'eventHeading')
        event_header.addStretch()
        self.event_time = self._label(event_header, '', 'muted')
        layout.addLayout(event_header)
        self.event_label = self._label(layout, self._latest, 'eventText')
        self.event_label.setFixedHeight(18)
        self.persistent_action = QAction(self.tr('Keep task monitor visible'), self)
        self.persistent_action.setCheckable(True)
        self.persistent_action.setChecked(self._persistent)
        self.persistent_action.toggled.connect(self.set_persistent)
        self._subscriptions = [
            (communicate.log, self._on_log), (communicate.task, self._on_task),
            (communicate.task_done, self._on_done), (communicate.notification, self._on_notification),
        ]
        for signal, callback in self._subscriptions:
            signal.connect(callback)
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.refresh)
        qconfig.themeChangedFinished.connect(self._apply_theme)
        qconfig.themeColorChanged.connect(self._apply_theme)
        self._apply_theme()
        main_window.installEventFilter(self)
        main_window.destroyed.connect(self.dispose)
        QApplication.instance().aboutToQuit.connect(self.dispose)
        QTimer.singleShot(0, self.sync_visibility)

    def _label(self, layout, text, name):
        label = QLabel(text)
        label.setObjectName(name)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(False)
        label.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout.addWidget(label)
        return label

    def _button(self, layout, icon, title, callback=None):
        button = ToolButton(icon, self.surface)
        button.setFixedSize(24, 26)
        button.setIconSize(QSize(13, 13))
        button.setToolTip(title)
        button.setAccessibleName(title)
        button.setCursor(Qt.PointingHandCursor)
        if callback:
            button.clicked.connect(callback)
        layout.addWidget(button)
        return button

    def set_persistent(self, checked):
        self._persistent = bool(checked)
        self._preferences['compact_panel_persistent'] = self._persistent
        for control in (self.pin_button, self.persistent_action):
            previous = control.blockSignals(True)
            control.setChecked(self._persistent)
            control.blockSignals(previous)
        self.sync_visibility()

    def _busy(self):
        controller = getattr(self.main_window.app, 'start_controller', None)
        return bool(getattr(controller, 'starting', False) or getattr(self.executor, 'exclusive_owner', None))

    def _toggle_task(self):
        if self._busy():
            return
        task = self.executor.current_task
        if task is None:
            self._start_clicked()
        elif getattr(task, 'enabled', False):
            if task.paused or self.executor.paused:
                if task.paused:
                    task.unpause()
                if self.executor.paused:
                    self.executor.start()
            else:
                task.pause()
        self.refresh()

    def _start_clicked(self):
        if self._busy() or self.executor.current_task is not None:
            return
        from ok.ui.qt.tasks.TaskCard import TaskCard
        if getattr(self, 'task_menu', None) is not None:
            self.task_menu.deleteLater()
        self.task_menu = QMenu(self)
        for card in self.main_window.findChildren(TaskCard):
            if card.onetime and getattr(card.task, 'visible', True):
                action = self.task_menu.addAction(self.main_window.app.tr(card.task.name))
                action.triggered.connect(lambda checked=False, card=card: self._start_card(card))
        if self.task_menu.isEmpty():
            self.task_menu.addAction(self.tr('Return to main window'), self.main_window.bring_to_front)
        self.task_menu.popup(self.start_button.mapToGlobal(QPoint(0, self.start_button.height())))

    def _start_card(self, card):
        from shiboken6 import isValid
        if self._busy() or (isinstance(card, QWidget) and not isValid(card)):
            return
        # Use the main UI's startup validation and first-run confirmation.
        if card.task.first_run_alert and not card.task.config.get('_first_run_alert'):
            self.main_window.bring_to_front()
        card.start_clicked()
        self.refresh()

    def _stop_clicked(self):
        task = self.executor.current_task
        if not self._busy() and task is not None and getattr(task, 'enabled', False):
            self.executor.stop_current_task()
        self.refresh()

    def _refresh_controls(self):
        task = self.executor.current_task
        enabled = task is not None and getattr(task, 'enabled', False)
        paused = enabled and (task.paused or self.executor.paused)
        self.start_button.setEnabled(not self._busy() and (task is None or enabled))
        title = self.tr('Pause task') if enabled and not paused else self.tr('Resume task') if paused else self.tr('Start task')
        self.start_button.setToolTip(title)
        self.start_button.setAccessibleName(title)
        icon = FluentIcon.PAUSE if enabled and not paused else FluentIcon.PLAY
        color = themeColor() if isDarkTheme() else themeColor().darker(120)
        self.start_button.setIcon(icon.icon(color=color))
        self.stop_button.setEnabled(enabled and not self._busy())

    def _apply_theme(self, *_args):
        if self._disposed:
            return
        dark = isDarkTheme()
        bg, fg, muted, border = ('#202020', '#ffffff', '#c5c5c5', '#454545') if dark else (
            '#ffffff', '#1a1a1a', '#616161', '#e5e5e5')
        accent = themeColor()
        text = accent if dark else accent.darker(120)
        line = f'rgba({accent.red()}, {accent.green()}, {accent.blue()}, 75)'
        tint = f'rgba({accent.red()}, {accent.green()}, {accent.blue()}, 30)'
        icon = getattr(self.main_window.app, 'icon', None)
        if not isinstance(icon, QIcon) or icon.isNull():
            icon = self.main_window.windowIcon()
        self.app_icon.setPixmap(icon.pixmap(22, 22))
        pixmap = QPixmap(26, 26)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor('#ffffff'))
        painter.drawRoundedRect(5, 5, 16, 16, 2, 2)
        painter.end()
        self.stop_button.setIcon(QIcon(pixmap))
        self.start_button.setStyleSheet(f'ToolButton {{ background: {tint}; border: none; border-radius: 4px; }}'
                                       f'ToolButton:hover {{ background: {line}; }}')
        self.stop_button.setStyleSheet(f'ToolButton {{ background: {accent.name()}; border: none; border-radius: 4px; }}'
                                      f'ToolButton:hover {{ background: {accent.darker(110).name()}; }}'
                                      'ToolButton:disabled { background: #999999; }')
        self.setStyleSheet(f'''
            QWidget#compactSurface {{ background: {bg}; border: 1px solid {border}; border-radius: 8px; }}
            QWidget#eventDivider {{ background: {line}; border: none; }}
            QScrollArea#infoScroll, QScrollArea#infoScroll > QWidget > QWidget {{ background: transparent; border: none; }}
            QLabel {{ color: {fg}; font-size: 12px; background: transparent; border: none; }}
            QLabel#muted {{ color: {muted}; font-size: 11px; }}
            QLabel#taskName {{ color: {text.name()}; font-size: 15px; font-weight: 600; }}
            QLabel#eventHeading {{ color: {text.name()}; font-size: 11px; }}
            QLabel#statusBadge {{ border-radius: 4px; padding: 2px 6px; font-size: 11px; }}
        ''')
        self.refresh()

    def eventFilter(self, obj, event):
        if obj is self.main_window and event.type() in (QEvent.WindowStateChange, QEvent.Show, QEvent.Hide):
            QTimer.singleShot(0, self.sync_visibility)
        return super().eventFilter(obj, event)

    def sync_visibility(self):
        if self._disposed:
            return
        exiting = self.main_window.exit_event and self.main_window.exit_event.is_set()
        if (self._persistent or self.main_window.isMinimized()) and not exiting:
            self.refresh()
            self.adjustSize()
            if not self._positioned:
                area = self.main_window.screen().availableGeometry()
                self.move(area.right() - self.width() - 20, area.top() + 60)
                self._positioned = True
            self._clamp_position(self.screen().availableGeometry())
            self.show()
            self.timer.start()
        else:
            self.hide()
            self.timer.stop()

    def _track(self, task):
        run = (id(task), getattr(task, 'start_time', 0))
        if run != self._run:
            self._run = run
            self._last_task = task
            self._result = ''
            self._elapsed = 0
            self._latest = self.tr('Task started')

    def _on_task(self, task):
        if not self._disposed and task is not None and task.running:
            self._track(task)

    def _on_done(self, task):
        if not self._disposed:
            self._track(task)
            self._finish('Completed', self.tr('Task completed'))

    def _finish(self, result, message):
        self._result = result
        self._elapsed = max(0, int(time.time() - self._last_task.start_time))
        self._latest = message

    def _on_notification(self, message, title=None, error=False, tray=False, show_tab=None, params=None, images=None):
        if self._disposed:
            return
        task = self.executor.current_task or self._last_task
        if task is None or title != task.name:
            return
        self._track(task)
        translated = self.main_window.app.tr(message)
        if params:
            try:
                translated = translated.format(**params)
            except (KeyError, ValueError, IndexError):
                pass
        self._latest = translated
        if error or message == 'Stopped':
            self._finish('Failed' if error else 'Stopped', translated)

    def _on_log(self, level, message):
        if self._disposed or level < 20:
            return
        task = self.executor.current_task
        if task is None:
            return
        source = getattr(getattr(task, 'logger', None), 'name', type(task).__name__) + ':'
        if source in message:
            self._track(task)
            self._latest = time.strftime('%H:%M:%S') + '  ' + message.split(source, 1)[1].strip()

    def _update_info(self, rows):
        two_columns = len(rows) > 4
        self.setFixedWidth(420 if two_columns else 324)
        per_column = max(4, (len(rows) + 1) // 2) if two_columns else 4
        while len(self.info_rows) < len(rows):
            row = QWidget(self.info_area)
            row.setFixedHeight(20)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            key_label = self._label(row_layout, '', 'muted')
            value_label = self._label(row_layout, '', 'details')
            value_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            row_layout.setStretch(1, 1)
            self.info_rows.append((row, key_label, value_label))
        if self._info_shape != len(rows):
            self._info_shape = len(rows)
            self.info_grid.setColumnStretch(0, 1)
            self.info_grid.setColumnStretch(1, 1 if two_columns else 0)
            for index, (row, _, _) in enumerate(self.info_rows):
                self.info_grid.removeWidget(row)
                row.setVisible(index < len(rows))
                if index < len(rows):
                    self.info_grid.addWidget(row, index % per_column, index // per_column)
        details = []
        for (key, value), (row, key_label, value_label) in zip(rows, self.info_rows):
            key = self.main_window.app.tr(str(key)).replace('\n', ' ')
            value = self.main_window.app.tr(value_to_string(value)).replace('\n', ' ')
            width = 62 if two_columns else 70
            key_label.setFixedWidth(width)
            row.layout().setSpacing(5 if two_columns else 8)
            key_label.setText(key_label.fontMetrics().elidedText(key, Qt.ElideRight, width))
            value_label.setText(value_label.fontMetrics().elidedText(value, Qt.ElideRight, 115 if two_columns else 194))
            row.setToolTip(f'{key}: {value}')
            details.append(f'{key}: {value}')
        self.info_placeholder.setVisible(not rows)
        self.info_area.setToolTip('\n'.join(details))

    def refresh(self):
        if self._disposed:
            return
        self._refresh_controls()
        task = self.executor.current_task
        if task is not None:
            self._track(task)
        displayed = task or self._last_task
        active = task is not None and not self._result
        if active:
            self._elapsed = max(0, int(time.time() - task.start_time))
        status = self._result or ('Paused' if active and (self.executor.paused or task.paused)
                                  else 'Running' if active else 'Idle')
        name = self.main_window.app.tr(displayed.name) if displayed else self.tr('No running task')
        self.task_label.setText(self.task_label.fontMetrics().elidedText(name, Qt.ElideRight, 100))
        self.task_label.setToolTip(name)
        self.status_label.setText('●  ' + self.tr(status))
        color = themeColor() if isDarkTheme() else themeColor().darker(120)
        special = {'Failed': '#ff99a4' if isDarkTheme() else '#c42b1c',
                   'Paused': '#fce100' if isDarkTheme() else '#9d5d00',
                   'Completed': '#6ccb5f' if isDarkTheme() else '#0f7b0f'}
        if status in special:
            color = QColor(special[status])
        self.status_label.setStyleSheet(f'color: {color.name()}; background: rgba({color.red()}, {color.green()}, {color.blue()}, 28);')
        minutes, seconds = divmod(self._elapsed, 60)
        self.elapsed_label.setText(self.tr('Elapsed') + f'  {minutes:02d}:{seconds:02d}')
        info = dict(getattr(displayed, 'info', {}))
        rows = [(k, v) for k, v in info.items() if k not in ('Log', 'Warning', 'Error')]
        rows.sort(key=lambda row: 0 if re.search(r'progress|current|进度|当前', str(row[0]), re.I) else 1)
        self._update_info(rows)
        self.adjustSize()
        timestamp = re.match(r'^(\d{2}:\d{2}:\d{2})\s+(.*)', self._latest, re.S)
        self.event_time.setText(timestamp[1] if timestamp else '')
        event_text = (timestamp[2] if timestamp else self._latest).replace('\n', ' ')
        self.event_label.setText(self.event_label.fontMetrics().elidedText(event_text, Qt.ElideRight, self.width() - 48))
        self.event_label.setToolTip(self._latest)
        if self._positioned:
            self._clamp_position(self.screen().availableGeometry())

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()

    def mouseReleaseEvent(self, event):
        self._drag_offset = None
        self._clamp_position(self.screen().availableGeometry())

    def _clamp_position(self, area):
        self.move(QPoint(max(area.left(), min(self.x(), area.right() - self.width() + 1)),
                         max(area.top(), min(self.y(), area.bottom() - self.height() + 1))))

    def dispose(self, *_args):
        if self._disposed:
            return
        self._disposed = True
        self.timer.stop()
        self.hide()
        from shiboken6 import isValid
        if isValid(self.main_window):
            self.main_window.removeEventFilter(self)
        for signal, callback in self._subscriptions:
            signal.disconnect(callback)
        qconfig.themeChangedFinished.disconnect(self._apply_theme)
        qconfig.themeColorChanged.disconnect(self._apply_theme)
        self.deleteLater()
