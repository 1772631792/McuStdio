"""Single physical J-Link session ownership for high-speed sampling.

The fast sampler child owns the only open J-Link connection while it runs.
The window keeps its logical ``jlink_native_instance`` object, but its native
handle is closed during child ownership and reopened lazily only inside a
parent operation scope (`with jlink_lock:`).  Parent scopes pause the child,
wait until it has released the probe, run the parent operation, then close the
parent handle again and let the child restart.  Every transition happens under
one gate lock; the child reports pause acknowledgement through Events checked
by its IPC receive loop.
"""

from __future__ import annotations

import threading
import time


class _SessionLock:
    """RLock-compatible lock that turns outer parent entries into handoffs."""

    def __init__(self, session):
        self._session = session
        self._raw = threading.RLock()
        self._local = threading.local()

    def __enter__(self):
        self._raw.acquire()
        depth = getattr(self._local, "depth", 0)
        if depth == 0:
            try:
                self._session._enter_parent_scope()
            except Exception:
                self._raw.release()
                raise
        self._local.depth = depth + 1
        return self

    def __exit__(self, exc_type, exc, tb):
        depth = max(0, getattr(self._local, "depth", 1) - 1)
        self._local.depth = depth
        try:
            if depth == 0:
                self._session._exit_parent_scope()
        finally:
            self._raw.release()
        return False

    # Compatibility helpers used by a few legacy call sites.
    def acquire(self, blocking=True, timeout=-1):
        if timeout is not None and timeout >= 0:
            acquired = self._raw.acquire(blocking=blocking, timeout=timeout)
        else:
            acquired = self._raw.acquire(blocking=blocking)
        if acquired:
            self._local.depth = getattr(self._local, "depth", 0) + 1
        return acquired

    def release(self):
        depth = getattr(self._local, "depth", 0)
        if depth <= 0:
            raise RuntimeError("release unlocked lock")
        depth -= 1
        self._local.depth = depth
        if depth == 0:
            try:
                self._session._exit_parent_scope()
            finally:
                self._raw.release()
        else:
            self._raw.release()

    def _is_owned(self):
        return self._raw._is_owned() if hasattr(self._raw, "_is_owned") else False


class JLinkSession:
    """Coordinate parent reconnectable link and the sampling child owner."""

    def __init__(self, window=None, config=None):
        self.window = window
        self.config = config
        self.lock = _SessionLock(self)
        self.parent_burst_grace_s = 0.30
        self._gate = threading.RLock()
        self._grace_timer = None
        self._grace_token = 0
        self._parent_burst_active = False
        self._grace_worker = None
        self._grace_generation = -1
        self._worker = None
        self.generation = 0
        self._parent_depth = 0
        self._bypass = threading.local()
        self._pause_requested = False
        self._child_running = False
        self.child_paused = threading.Event()
        self.resume_event = threading.Event()
        self.resume_event.set()
        self._last_owner_error = ""

    # ---- window/link helpers -------------------------------------------------
    def bind_window(self, window):
        self.window = window
        self.config = getattr(window, "config", self.config)

    def _link(self):
        return getattr(self.window, "jlink_native_instance", None) if self.window is not None else None

    def _link_opened(self, link):
        try:
            opened = getattr(link, "opened", None)
            if callable(opened):
                return bool(opened())
        except Exception:
            pass
        # Fake/legacy links may not expose opened(); assume usable.
        return True

    def _close_parent_link(self):
        link = self._link()
        if link is None:
            return
        try:
            if self._link_opened(link):
                link.close()
        except Exception:
            pass

    def _open_parent_link(self):
        link = self._link()
        if link is None:
            return None
        try:
            if self._link_opened(link):
                return link
        except Exception:
            pass
        if not hasattr(link, "open"):
            return link
        # Do not resurrect a link while the window is disconnected/suspended.
        if getattr(self.window, "backend_suspended", False):
            return None
        config = self.config or getattr(self.window, "config", None)
        if config is None:
            return None
        speed = 4000
        try:
            from .core import jlink_connect_speed_khz
            speed = int(jlink_connect_speed_khz(config))
        except Exception:
            pass
        device = (
            str(getattr(config, "jlink_connect_device", "") or "")
            or str(getattr(config, "jlink_device", "") or "")
        )
        try:
            import pylink
            link.open()
            link.set_tif(pylink.enums.JLinkInterfaces.SWD)
            link.connect(device, speed=speed)
            return link
        except Exception as exc:
            self._last_owner_error = str(exc)
            try:
                link.close()
            except Exception:
                pass
            return None

    # ---- parent operation scopes --------------------------------------------
    def _cancel_grace_locked(self):
        timer = self._grace_timer
        self._grace_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        self._grace_token += 1

    def _finish_parent_burst(self, token):
        with self._gate:
            if token != self._grace_token:
                return
            if (self._parent_depth > 0 or not self._parent_burst_active):
                return
            worker = self._worker
            if (worker is None or not worker.isRunning()
                    or worker is not self._grace_worker
                    or self.generation != self._grace_generation):
                return
            self._grace_timer = None
            self._parent_burst_active = False
            self._close_parent_link()
            self._pause_requested = False
            self.resume_event.set()

    def _enter_parent_scope(self):
        if getattr(self._bypass, "active", False):
            self._parent_depth += 1
            return
        deadline = time.monotonic() + 3.5
        with self._gate:
            self._cancel_grace_locked()
            worker = self._worker
            # Continuous slider writes / repeated reads stay within one
            # parent burst: the child is already paused, no reconnect needed.
            if (worker is not None and worker.isRunning()
                    and self._parent_burst_active
                    and not self._child_running):
                self._parent_depth += 1
                return
            self._parent_burst_active = False
            if worker is not None and worker.isRunning():
                self.child_paused.clear()
                self.resume_event.clear()
                self._pause_requested = True
            else:
                self.resume_event.clear()
        if worker is not None and worker.isRunning():
            while not self.child_paused.wait(0.05):
                if time.monotonic() >= deadline:
                    # The child must not keep the probe while a parent
                    # operation is waiting.  Force stop as a last resort.
                    try:
                        worker.terminate_sampler_child()
                    except Exception:
                        pass
                    break
                if not worker.isRunning():
                    break
        with self._gate:
            link = self._link()
            if link is not None and not getattr(self.window, "backend_suspended", False):
                self._open_parent_link()
            self._parent_depth += 1

    def _exit_parent_scope(self):
        if getattr(self._bypass, "active", False):
            self._parent_depth = max(0, self._parent_depth - 1)
            return
        with self._gate:
            self._parent_depth = max(0, self._parent_depth - 1)
            if self._parent_depth > 0:
                return
            worker = self._worker
            if worker is not None and worker.isRunning() and self._pause_requested:
                grace = max(0.0, float(getattr(self, "parent_burst_grace_s", 0.0) or 0.0))
                if grace > 0.0:
                    self._parent_burst_active = True
                    self._grace_worker = worker
                    self._grace_generation = self.generation
                    self._grace_token += 1
                    token = self._grace_token
                    timer = threading.Timer(grace, self._finish_parent_burst, args=(token,))
                    timer.daemon = True
                    self._grace_timer = timer
                    timer.start()
                    return
                self._parent_burst_active = False
                self._close_parent_link()
                self._pause_requested = False
                self.resume_event.set()
            else:
                self._parent_burst_active = False

    # ---- sampling worker lifecycle ------------------------------------------
    def register_sampling_worker(self, worker):
        with self._gate:
            self._worker = worker
            self.generation += 1
            self._pause_requested = False
            self._child_running = False
            self.resume_event.set()
            self.child_paused.clear()
            return self.generation

    def unregister_sampling_worker(self, worker):
        with self._gate:
            if self._worker is worker:
                self._cancel_grace_locked()
                self._worker = None
                self._pause_requested = False
                self._child_running = False
                if self._parent_burst_active and self._parent_depth == 0:
                    self._close_parent_link()
                self._parent_burst_active = False
                self.resume_event.set()
                self.child_paused.set()

    def pause_requested(self, worker, generation=None):
        with self._gate:
            return (
                self._worker is worker
                and (generation is None or self.generation == generation)
                and self._pause_requested
            )

    def acquire_child_session(self, worker, generation):
        """Wait for in-flight parent operations and close parent handle."""
        with self._gate:
            if self._worker is not worker or self.generation != generation:
                return False
            self._cancel_grace_locked()
            self._parent_burst_active = False
            self._close_parent_link()
            self._child_running = True
            self._pause_requested = False
            self.child_paused.clear()
            self.resume_event.clear()
            return True

    def child_ended(self, worker, generation):
        with self._gate:
            if self._worker is worker and self.generation == generation:
                self._child_running = False

    def notify_child_paused(self, worker, generation):
        with self._gate:
            if self._worker is worker and self.generation == generation:
                self._child_running = False
                self.child_paused.set()
            self._pause_requested = True

    def wait_resume(self, worker, generation, should_run):
        while should_run() and self._worker is worker and self.generation == generation:
            if self.resume_event.wait(0.05):
                with self._gate:
                    self.resume_event.clear()
                    self.child_paused.clear()
                return should_run()
        return False

    def worker_parent_scope(self, worker, generation):
        """Context for the sampling worker itself (layout scans) to use parent link."""
        return _WorkerParentScope(self, worker, generation)


class _WorkerParentScope:
    def __init__(self, session, worker, generation):
        self.session = session
        self.worker = worker
        self.generation = generation

    def __enter__(self):
        s = self.session
        # Serialize against parent operations and open the parent handle.
        s.lock._raw.acquire()
        s._bypass.active = True
        try:
            with s._gate:
                s._open_parent_link()
                s._parent_depth += 1
            return s._link()
        except Exception:
            s._bypass.active = False
            s.lock._raw.release()
            raise

    def __exit__(self, exc_type, exc, tb):
        s = self.session
        try:
            with s._gate:
                s._close_parent_link()
                s._parent_depth = max(0, s._parent_depth - 1)
                s._pause_requested = False
                s.resume_event.set()
        finally:
            s._bypass.active = False
            try:
                s.lock._raw.release()
            except RuntimeError:
                pass
        return False
