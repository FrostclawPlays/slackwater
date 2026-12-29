"""Run blocking work off the GUI thread and deliver the result back on it."""

import logging
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, Signal

log = logging.getLogger(__name__)


class Tasks(QObject):
    _done = Signal(object, object)

    def __init__(self, workers: int = 4, parent=None):
        super().__init__(parent)
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="slackwater")
        self._done.connect(self._deliver)

    def run(self, work, on_ok=None, on_error=None):
        def job():
            try:
                result = work()
            except Exception as exc:  # reported to the caller on the GUI thread
                log.debug("Background task failed", exc_info=True)
                self._done.emit(on_error, exc)
            else:
                self._done.emit(on_ok, result)

        self._pool.submit(job)

    def _deliver(self, callback, value):
        if callback:
            callback(value)

    def shutdown(self):
        self._pool.shutdown(wait=False, cancel_futures=True)
