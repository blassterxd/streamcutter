# -*- coding: utf-8 -*-
"""Фоновые задачи: управление очередью, пауза, приоритет, прогресс и журнал."""
from __future__ import annotations

import threading
import time
import traceback
import uuid
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple


class Job:
    """Одна задача нарезки (выполняется в фоновом потоке)."""

    def __init__(self, kind: str, params: dict, priority: int = 0):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.params = dict(params or {})
        self.status = "queued"          # queued | running | done | error | cancelled
        self.progress = 0
        self.stage = "В очереди"
        self.logs: List[dict] = []
        self.results: List[dict] = []
        self.error: Optional[str] = None
        self.created_at = time.time()
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None
        self.priority = int(priority or 0)
        self.paused = False
        self._pause_command = threading.Event()  # установлен — пауза запрошена
        self._resume_event = threading.Event()   # установлен — можно работать
        self._resume_event.set()
        self._cancel = threading.Event()
        self._lock = threading.Lock()

    # --- используется пайплайном ---
    def log(self, message, level: str = "info") -> None:
        level = level if level in ("info", "warn", "error", "debug", "success") else "info"
        now = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self.logs.append({"time": now, "level": level, "msg": str(message)})
            if len(self.logs) > 5000:
                del self.logs[:1000]

    def set_progress(self, pct: float, stage: Optional[str] = None) -> None:
        with self._lock:
            try:
                self.progress = max(0, min(100, int(round(float(pct)))))
            except (TypeError, ValueError):
                pass
            if stage:
                self.stage = str(stage)

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def cancel(self) -> None:
        if self.status in ("queued", "running"):
            self._cancel.set()
            self._resume_event.set()
            self.paused = False
            self.log("Отмена: остановлюсь после текущего шага…", "warn")

    def request_pause(self) -> None:
        self.paused = True
        self._resume_event.clear()

    def request_resume(self) -> None:
        self.paused = False
        self._resume_event.set()

    def wait_if_paused(self) -> bool:
        """Мягкая пауза: ждёт снятия паузы между шагами пайплайна.

        Возвращает False, если задачу отменили; True — можно продолжать.
        """
        while self.paused and not self.cancelled:
            self._resume_event.wait(0.2)
        return not self.cancelled

    # --- для API ---
    def to_dict(self, since: int = 0) -> dict:
        with self._lock:
            logs = self.logs[since:] if since > 0 else list(self.logs)
            return {
                "id": self.id,
                "kind": self.kind,
                "status": self.status,
                "progress": self.progress,
                "stage": self.stage,
                "error": self.error,
                "results": list(self.results),
                "logs": logs,
                "log_count": len(self.logs),
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "params": dict(self.params),
                "priority": self.priority,
                "paused": bool(self.paused),
            }

    def summary(self) -> dict:
        data = self.to_dict(1)
        data["logs"] = []
        return data


class JobManager:
    """Очередь с одним воркером: поддерживает паузу ожидающих и приоритет."""

    def __init__(self) -> None:
        self._jobs: Dict[str, Job] = {}
        self._order: List[str] = []
        self._pending: List[Tuple[str, Callable[[Job], object]]] = []
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._worker: Optional[threading.Thread] = None

    def _ensure_worker(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._worker_loop, daemon=True, name="job-worker")
            self._worker.start()

    def _worker_loop(self) -> None:
        while True:
            job_id = None
            runner = None
            with self._cond:
                while True:
                    if not self._pending:
                        self._cond.wait()
                        continue
                    # Отменённые ожидающие задачи убираем из очереди.
                    for item in list(self._pending):
                        jid = item[0]
                        job = self._jobs.get(jid)
                        if job is None or (job.status == "queued" and job.cancelled):
                            self._pending.remove(item)
                            if job is not None:
                                job.status = "cancelled"
                                job.stage = "Отменено"
                                job.finished_at = time.time()
                    available = []
                    for item in self._pending:
                        job = self._jobs.get(item[0])
                        if job is not None and job.status == "queued" and not job.paused and not job.cancelled:
                            available.append(item)
                    if not available:
                        # Все ожидающие на паузе — ждём resume/новую задачу.
                        self._cond.wait(timeout=0.5)
                        continue
                    # Высокий приоритет — раньше; при равенстве сохраняется FIFO.
                    chosen = min(
                        available,
                        key=lambda it: (
                            -int(self._jobs[it[0]].priority or 0),
                            self._order.index(it[0]) if it[0] in self._order else 10 ** 9,
                        ),
                    )
                    self._pending.remove(chosen)
                    job_id, runner = chosen
                    break
            job = self.get(job_id)
            if job is None or runner is None:
                continue
            try:
                self._run(job, runner)
            finally:
                pass

    def create(self, kind: str, params: dict, runner: Callable[[Job], object], priority: int = 0) -> Job:
        job = Job(kind, params, priority=priority)
        with self._cond:
            self._jobs[job.id] = job
            self._order.append(job.id)
            # храним в памяти не больше 40 последних задач
            while len(self._order) > 40:
                old = self._order.pop(0)
                self._pending = [it for it in self._pending if it[0] != old]
                self._jobs.pop(old, None)
            self._ensure_worker()
            self._pending.append((job.id, runner))
            self._cond.notify_all()
        return job

    def pause(self, job_id: str) -> bool:
        with self._cond:
            job = self._jobs.get(job_id)
            if not job or job.status not in ("queued", "running") or job.paused:
                return False
            job.request_pause()
            if job.status == "queued":
                job.stage = "На паузе"
                job.log("Задача поставлена на паузу (ожидает запуска)", "info")
            else:
                job.log("Пауза: остановлюсь после текущего шага…", "warn")
            self._cond.notify_all()
            return True

    def resume(self, job_id: str) -> bool:
        with self._cond:
            job = self._jobs.get(job_id)
            if not job or job.status not in ("queued", "running") or not job.paused:
                return False
            job.request_resume()
            if job.status == "queued":
                job.stage = "В очереди"
            job.log("Задача снята с паузы", "info")
            self._cond.notify_all()
            return True

    def set_priority(self, job_id: str, priority: int) -> bool:
        with self._cond:
            job = self._jobs.get(job_id)
            if not job or job.status != "queued":
                return False
            try:
                job.priority = max(-10, min(10, int(priority)))
            except (TypeError, ValueError):
                return False
            job.log(f"Приоритет задачи изменён: {job.priority:+d}", "debug")
            self._cond.notify_all()
            return True

    def _run(self, job: Job, runner: Callable[[Job], object]) -> None:
        job.status = "running"
        job.started_at = time.time()
        job.set_progress(2, "Запуск")
        try:
            results = runner(job)
            job.results = list(results or [])
            if job.cancelled:
                job.status = "cancelled"
                job.stage = "Отменено"
            else:
                job.status = "done"
                job.set_progress(100, "Готово")
                job.log(f"Задача завершена. Готово клипов: {len(job.results)}", "success")
        except Exception as e:  # noqa: BLE001
            if job.cancelled:
                job.status = "cancelled"
                job.stage = "Отменено"
            else:
                job.status = "error"
                job.stage = "Ошибка"
                job.error = str(e)
                job.log(f"Ошибка: {e}", "error")
                for line in traceback.format_exc().splitlines()[-6:]:
                    job.log(line, "debug")
        finally:
            job.finished_at = time.time()
            if job.status not in ("done", "error", "cancelled"):
                job.status = "error"
                job.error = job.error or "Неизвестное завершение задачи"

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self) -> List[dict]:
        with self._lock:
            jobs = [self._jobs[jid] for jid in reversed(self._order) if jid in self._jobs]
        return [j.summary() for j in jobs]

    def cancel(self, job_id: str) -> bool:
        with self._cond:
            job = self._jobs.get(job_id)
            if not job or job.status not in ("queued", "running"):
                return False
            job.cancel()
            if job.status == "queued":
                # Ожидающую задачу снимаем сразу, не дожидаясь окончания текущей.
                job.status = "cancelled"
                job.stage = "Отменено"
                job.finished_at = time.time()
                job.paused = False
                job._resume_event.set()
                self._pending = [it for it in self._pending if it[0] != job_id]
                job.log("Задача отменена и убрана из очереди", "warn")
            else:
                job.stage = "Отмена запрошена…"
            self._cond.notify_all()
            return True


manager = JobManager()
