"""Call-owned delegation. Only the worker gets a run slot, sandbox and tool permissions."""

from __future__ import annotations

import collections
from dataclasses import dataclass, field
import json
import re
import threading
import time

from chatd.ids import now_ms, ulid
from chatd.runs import Run
from chatd.tasks import render_result
from chatd.tools import ToolError


class Progress:
    """One speech budget across all workers in a call. Visual updates are independent."""

    def __init__(self):
        self.last = self.last_input = -float("inf")
        self.interval = 40
        self.playing = False
        self.pending = {}
        self.outbox = {}
        self.wake = threading.Event()
        self.sending = False

    def update(self, view, started, mode):
        tid = view["task_id"]
        self.pending.pop(tid, None)
        if mode == "quiet" or view["status"] in ("cancelled", "cancelling", "queued"):
            return
        title = view["title"][:60]
        if view.get("permission"):
            line = f"{title} needs your approval. Check the task card."
        elif view["finished"]:
            summary = re.split(r"(?<=[.!?])\s+", view["summary"], maxsplit=1)[0][:140]
            line = f"{title} is {view['status']}. {summary}"
        elif mode == "conversational" and view["step"]:
            line = f"{title} is on step {view['step']}."
        else:
            return
        self.pending[tid] = (started, line, bool(view.get("permission") or view["finished"]))

    def due(self, now, busy):
        if busy or self.playing or now - self.last_input < 2.5:
            return None
        for tid, (start, line, urgent) in sorted(self.pending.items(), key=lambda p: not p[1][2]):
            if not urgent:
                if now - start < 20 or now - self.last < self.interval:
                    continue
                if self.last != -float("inf"):
                    self.interval = min(180, self.interval * 1.5)
            del self.pending[tid]
            self.last = now
            return line
        return None


@dataclass(eq=False)
class CallOwner:
    """One independent slot per worker. No parent chat run to update or cancel."""

    conv: object
    id: str
    active = False
    user_message_id = None

    @property
    def slot_owner(self):
        return self


@dataclass
class Job:
    call: object
    message: str
    title: str
    model: str
    task_id: str = field(default_factory=ulid)
    started: float = field(default_factory=time.monotonic)
    status: str = "queued"
    step: int = 0
    summary: str = ""
    permission: dict | None = None
    finished: bool = False
    artifact: str = ""
    diff: str = ""
    worker: Run | None = None
    notes: list = field(default_factory=list)
    thread: threading.Thread | None = None
    elapsed: int | None = None

    def view(self, full=False):
        result = dict(task_id=self.task_id, title=self.title, model=self.model, status=self.status,
                      step=self.step, summary=self.summary, permission=self.permission,
                      finished=self.finished, elapsed_s=self.elapsed if self.finished else
                      int(time.monotonic() - self.started))
        if full and self.finished:
            result.update(artifact=self.artifact, diff=self.diff)
        return result


class CallTasks:
    """A FIFO shared by calls, including workers kept after hang-up."""

    def __init__(self, svc, capacity=2):
        self.svc = svc
        self.capacity = capacity
        self.lock = threading.RLock()
        self.active = {}
        self.queue = collections.deque()

    def delegate(self, call, message, task_id=None, title=None):
        message = message.strip()
        model = call.preferences.get("background_model")
        if not message or not model or not call.preferences.get("delegation_enabled"):
            raise ToolError("A message and enabled background model are required.")
        with self.lock:
            if call.ended:
                raise ToolError("Call ended.")
            job = call.jobs.get(task_id)
            if job and job.status == "running" and (job.worker is None or job.worker.active):
                note = (time.strftime("%H:%M"), message)
                if job.worker is None:
                    job.notes.append(note)
                else:
                    with job.worker.conv.lock:
                        job.worker.notes.append(note)
                return {"status": "steered", "task_id": task_id}
            if len(self.queue) >= 16:
                raise ToolError("Background queue is full. Try again later.")
            job = Job(call, message, (" ".join((title or message).split()) or message)[:100], model)
            call.jobs[job.task_id] = job
            self.queue.append(job)
            self._dispatch()
            self._publish(job)
            return dict(task_id=job.task_id, model=model, title=job.title,
                        status="started" if job.status == "running" else "queued")

    def _dispatch(self):
        while self.queue and len(self.active) < self.capacity:
            job = self.queue.popleft()
            self.active[job.task_id] = job
            job.status = "running"
            job.thread = threading.Thread(target=self._run, args=(job,), daemon=True,
                                          name=f"call-task-{job.task_id[-6:]}")
            job.thread.start()

    def status(self, call, task_id=None, full=False):
        with self.lock:
            if task_id:
                job = call.jobs.get(task_id)
                if not job:
                    raise ToolError("Unknown task in this call.")
                return job.view(full)
            return [j.view(full) for j in call.jobs.values()]

    def _publish(self, job, changed=True):
        # Coalesce elapsed ticks behind a slow socket. Never write to it under the queue lock.
        call = job.call
        if call.ended:
            return
        progress = call.progress
        view = job.view(True)
        progress.outbox[job.task_id] = {"type": "task.done" if job.finished else "task.update",
                                        "task": view}
        if changed and call.tts_available:
            progress.update(view, job.started, call.preferences["progress_mode"])
        progress.wake.set()
        if not progress.sending:
            progress.sending = True
            threading.Thread(target=self._notify, args=(call,), daemon=True,
                             name="call-progress").start()

    def _notify(self, call):
        progress = call.progress
        while True:
            with self.lock:
                if call.ended or not (progress.outbox or progress.pending):
                    progress.sending = False
                    return
                events = list(progress.outbox.values())
                progress.outbox.clear()
                progress.wake.clear()
                with call.lock:
                    busy = bool(call._inflight_turns or call._mic_buf or call.state != "listening")
                    line = progress.due(time.monotonic(), busy)
                    if line and call.tts_available:
                        call._speak_task(line)
            for event in events:
                call._send_json(event)
            progress.wake.wait(.5)

    def _refresh(self, job, worker):
        with worker.conv.lock:
            permission = next(({"id": p["id"], "summary": p["permission"]["summary"]}
                               for p in (worker.conv.live or {}).get("parts", [])
                               if p.get("permission") and p["id"] in worker.waiting), None)
            state = worker.step, worker.now[:200], permission
        with self.lock:
            if job.status == "running":
                changed = state != (job.step, job.summary, job.permission)
                job.step, job.summary, job.permission = state
                self._publish(job, changed)

    def _run(self, job):
        svc, call = self.svc, job.call
        cid = call.conversation_id
        parent = None
        status, summary = "failed", "The worker could not start."
        try:
            # Independent parent for Run.slot_owner and task events. Never install on chat.run.
            parent = CallOwner(svc.conv(cid), call.id)
            settings = dict(svc.settings_of(cid), model=job.model)
            row = svc._new_task(parent, {"id": job.task_id}, job.title, job.message,
                                "Report the result and any checks or remaining issues.", settings,
                                task_id=job.task_id)
            conv = svc.conv(row["task_conversation_id"])
            user = svc._row(conv.id)["head_id"]

            def attach(worker):
                # Stop or steer may arrive while taking the before snapshot.
                with self.lock:
                    worker.call_worker = True
                    job.worker = worker
                    worker.notes.extend(job.notes)
                    if job.status == "cancelling":
                        worker.stop("cancel")

            with conv.lock:
                worker = svc._start_run(conv, user, None, parent=parent, task=row,
                                        before_start=attach)
            while worker.thread.is_alive():
                self._refresh(job, worker)
                worker.thread.join(1)
            row = svc.task_row(job.task_id)
            status = row["status"] if row["status"] != "running" else "failed"
            report = json.loads(row["report"] or "{}")
            summary = (report.get("summary") or row["error"] or "")[:220]
            job.step = row["steps"]
            job.artifact = render_result(row)[1]
            job.diff = svc.snaps.patch_text(cid, job.task_id)
        except Exception as exc:
            svc.log(f"[call-task] {job.task_id} {type(exc).__name__}")
            if job.worker and job.worker.active:
                job.worker.stop("cancel")
                if job.worker.thread:
                    job.worker.thread.join()
            svc.store.run("UPDATE tasks SET status='failed', ended=?, error=? "
                          "WHERE id=? AND status='running'", (now_ms(), summary, job.task_id))
        finally:
            if parent:
                svc.slots.release_if(parent)
            with self.lock:
                self.active.pop(job.task_id, None)
                if job.status == "cancelling" and status != "done":
                    status = "cancelled"
                self._finish(job, status, summary)
                self._dispatch()

    def _finish(self, job, status, summary):
        job.status, job.summary, job.permission = status, summary, None
        job.finished, job.elapsed, job.worker = True, int(time.monotonic() - job.started), None
        self._publish(job)
        recent = [j for j in job.call.jobs.values() if j.finished]
        for old in recent[:-8]:
            job.call.jobs.pop(old.task_id)
            job.call.progress.pending.pop(old.task_id, None)

    def cancel(self, call, task_id):
        with self.lock:
            job = call.jobs.get(task_id)
            if not job:
                raise ToolError("Unknown task in this call.")
            if job.status == "queued":
                self.queue.remove(job)
                self._finish(job, "cancelled", "")
            elif not job.finished:
                job.status = "cancelling"
                job.permission = None
                if job.worker:
                    job.worker.stop("cancel")
                self._publish(job)
            return job.view()

    def reply(self, call, prompt_id, decision):
        with self.lock:
            for job in self.active.values():
                if job.call is call and job.worker and prompt_id in job.worker.waiting:
                    self.svc.answer_permission(job.worker.conv.id, prompt_id,
                                               {"decision": "once" if decision == "allow" else "deny"})
                    return

    def permission(self, cid, prompt_id):
        with self.lock:
            for job in self.active.values():
                if job.call.conversation_id == cid and job.worker:
                    wait = job.worker.waiting.get(prompt_id)
                    if wait:
                        return wait
            return None

    def close(self, call, keep):
        with self.lock:
            call.progress.pending.clear()
            call.progress.outbox.clear()
            call.progress.wake.set()
            if not keep:
                for job in list(call.jobs.values()):
                    if not job.finished:
                        self.cancel(call, job.task_id)

    def stop(self, cid=None):
        with self.lock:
            jobs = [j for j in [*self.queue, *self.active.values()]
                    if cid is None or j.call.conversation_id == cid]
            for job in jobs:
                self.cancel(job.call, job.task_id)
        for job in jobs:
            if job.thread:
                job.thread.join(5)
