"""Rosk must not flood Google when something is wrong. No test here uses the real network."""

import http.server
import threading
import time

import gkeepapi
import pytest
from gi.repository import GLib

from rosk.store.repo import Repo
from rosk.sync import backoff, http as rosk_http, keep_sync, manager
from rosk.sync.backoff import Backoff
from rosk.sync.http import HttpError
from rosk.sync.tasks_sync import TasksSync

ALL = {manager.KEEP, manager.TASKS, manager.LISTS}


@pytest.fixture
def clock(monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    return now


@pytest.fixture
def mgr(tmp_path, clock):
    m = manager.SyncManager(Repo(tmp_path / "m.db"))
    m._idle_seconds = lambda: 0
    m.locked = False
    yield m
    for src in (m._timer, m._periodic):
        if src:
            GLib.source_remove(src)


def simulate(m, clock, minutes, error):
    """Runs the minute heartbeat; every started sync fails. Returns the minutes of the tries."""
    tries = []
    for minute in range(minutes):
        m._heartbeat()
        if m._timer:
            GLib.source_remove(m._timer)
            m._timer = None
            parts = m._choose_parts()
            if parts:
                tries.append(minute)
                m._finished(manager.ERROR, "x", False, parts, {manager.SERVICE[p]: error for p in parts})
        clock[0] += 60
    return tries


@pytest.mark.parametrize("status, most", [(0, 105), (500, 32), (429, 8)])
def test_a_day_of_failures_makes_few_requests(mgr, clock, status, most):
    tries = simulate(mgr, clock, 24 * 60, HttpError(status, "x"))
    assert 3 <= len(tries) <= 2 * most  # Keep and Tasks pause separately (it was 1440 before)


def test_local_changes_do_not_break_the_pause(mgr, clock):
    mgr._finished(manager.ERROR, "x", False, ALL, {s: HttpError(503, "x") for s in ("keep", "tasks")})
    mgr.repo.quick_add("a task")
    mgr.repo.quick_add("n: a note")
    assert mgr._choose_parts() == set()
    clock[0] += 80
    assert mgr._choose_parts() == ALL


def test_one_service_does_not_stop_the_other(mgr):
    mgr._finished(manager.IDLE, "", False, ALL, {manager.KEEP: HttpError(429, "x")})
    mgr._force = True
    assert mgr._choose_parts() == {manager.TASKS, manager.LISTS}


def test_refresh_skips_a_pause_but_not_googles(mgr):
    mgr._finished(manager.ERROR, "x", False, ALL,
                  {manager.KEEP: HttpError(429, "x"), manager.TASKS: HttpError(503, "x")})
    mgr.now()
    assert mgr._choose_parts() == {manager.TASKS, manager.LISTS}


def test_rejected_change_does_not_speed_up_polling(mgr):
    mgr._finished(manager.ERROR, "rejected", False, ALL, {})
    assert mgr.due_parts() == set()


def test_network_back_shortens_only_offline_pauses(clock):
    off, limited = Backoff(), Backoff()
    for _ in range(5):
        off.failed(HttpError(0, "x"))
    limited.failed(HttpError(429, "x"))
    off.reconnected(), limited.reconnected()
    assert off.waiting()  # not at once: the network may be flapping
    clock[0] += backoff.RECONNECT_GAP + 1
    assert not off.waiting() and limited.waiting()


def test_retry_after_is_respected(clock):
    b = Backoff()
    assert b.failed(HttpError(503, "x", retry_after=7200)) == 7200
    b.skip()
    assert b.waiting()
    assert rosk_http.parse_retry_after("120") == 120
    assert rosk_http.parse_retry_after("nonsense") is None
    assert HttpError(403, "x", '{"reason": "rateLimitExceeded"}').retryable
    assert not HttpError(403, "x", '{"reason": "forbidden"}').retryable


def test_quota_error_stops_the_push(tmp_path):
    repo = Repo(tmp_path / "q.db")
    for i in range(5):
        repo.quick_add(f"task {i}")
    calls = []

    class Client:
        def insert_tasklist(self, title):
            calls.append(title)
            raise HttpError(403, "x", "quotaExceeded")
    with pytest.raises(HttpError):
        TasksSync(repo.store, Client()).push()
    assert len(calls) == 1 and not repo.store.failed_ops()  # and no change is blamed for it


@pytest.fixture
def server():
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path == "/slow":
                time.sleep(1)
            self.send_response(429)
            self.send_header("Retry-After", "77")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", hits
    srv.shutdown()


def test_gkeepapi_does_not_loop_on_429(server, monkeypatch):
    url, hits = server
    keep = gkeepapi.Keep()
    keep_sync.guard_http(keep)
    api = keep._keep_api
    api._session.mount("http://", api._session.get_adapter("https://x"))  # the guard, without TLS
    api._auth = type("Auth", (), {"getAuthToken": lambda self: "t"})()
    with pytest.raises(HttpError) as e:
        api.send(url=url + "/x", method="GET")
    assert (e.value.status, e.value.retry_after, len(hits)) == (429, 77, 1)
    monkeypatch.setattr(keep_sync, "HTTP_TIMEOUT", 0.2)
    with pytest.raises(OSError) as e:  # a silent server does not hang the sync
        api.send(url=url + "/slow", method="GET")
    assert backoff.as_http_error(e.value).status == 0


def test_token_requests_are_guarded():
    import gpsoauth
    keep_sync.guard_http(gkeepapi.Keep())
    assert gpsoauth.AuthHTTPAdapter.guarded
    assert gpsoauth._perform_auth_request.__globals__["AuthHTTPAdapter"].guarded
