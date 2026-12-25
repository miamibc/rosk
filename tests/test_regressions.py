"""Bugs found by reading the code on 2026-12-25; each test failed before its fix."""

import json
from datetime import date

import gkeepapi
import pytest

from rosk.core import quickparse
from rosk.store.repo import Repo
from rosk.sync import manager
from rosk.sync.http import HttpError
from rosk.sync.keep_sync import KeepSync
from rosk.sync.tasks_sync import TasksSync

from fake_google import FakeTasks


@pytest.fixture
def tasks(tmp_path):
    g = FakeTasks()
    work = g.add_list("Work")
    repo = Repo(tmp_path / "t.db")
    sync = TasksSync(repo.store, g)
    sync.sync()
    return g, repo, sync, repo.store.collection_by_remote("tasklist", work)["id"]


@pytest.fixture
def notes(tmp_path):
    keep = gkeepapi.Keep()
    keep.sync = lambda resync=False: None
    keep.dump = lambda: {}
    repo = Repo(tmp_path / "k.db")
    ks = KeepSync(repo.store, "me@example.com", "token", tmp_path / "state.json")
    ks.keep = keep
    return keep, repo, ks


def during_push(keep, action):
    """Runs `action` while the changes are on their way to Google (the second keep.sync)."""
    calls = []

    def sync(resync=False):
        calls.append(1)
        if len(calls) == 2:
            action()
    keep.sync = sync


# ---------- edits made while a sync is running ----------
def test_note_edited_while_it_is_being_sent(notes):
    keep, repo, ks = notes
    iid = repo.create_note(title="one")
    during_push(keep, lambda: repo.update(iid, title="two"))
    ks.sync()
    ks.sync()
    assert repo.item(iid)["title"] == "two"
    assert keep.get(repo.item(iid)["remote_id"]).title == "two"


def test_new_note_deleted_while_it_is_being_sent(notes):
    keep, repo, ks = notes
    iid = repo.create_note(title="oops")
    during_push(keep, lambda: repo.delete(iid))
    ks.sync()
    ks.sync()
    assert repo.notes() == []


def test_new_task_deleted_while_it_is_being_sent(tasks):
    g, repo, sync, work = tasks
    iid = repo.create_task("oops", collection_id=work)
    insert = g.insert_task

    def slow(*a, **kw):
        r = insert(*a, **kw)
        repo.delete(iid)
        return r
    g.insert_task = slow
    sync.sync()
    sync.sync()
    assert repo.tasks_in(work) == []


def test_new_task_moved_while_it_is_being_sent(tasks):
    g, repo, sync, work = tasks
    parent = repo.create_task("parent", collection_id=work)
    sync.sync()
    iid = repo.create_task("child", collection_id=work)
    insert = g.insert_task

    def slow(*a, **kw):
        r = insert(*a, **kw)
        repo.update(iid, parent_id=parent)
        return r
    g.insert_task = slow
    sync.sync()
    sync.sync()
    assert repo.item(iid)["parent_id"] == parent


# ---------- sync ----------
def test_edit_revives_a_change_google_rejected(tasks):
    g, repo, sync, work = tasks
    iid = repo.create_task("bad", collection_id=work)
    insert = g.insert_task

    def picky(lid, body, **kw):
        if body["title"] == "bad":
            raise HttpError(400, "invalid")
        return insert(lid, body, **kw)
    g.insert_task = picky
    for _ in range(6):
        sync.sync()
    repo.update(iid, title="good")
    sync.sync()
    assert repo.item(iid)["remote_id"] and repo.store.pending_count() == 0


def test_task_moved_to_another_list_on_the_phone(tmp_path):
    g = FakeTasks()
    first, second = g.add_list("A"), g.add_list("B")
    tid = g.add_task(second, "wanderer")
    repo = Repo(tmp_path / "m.db")
    sync = TasksSync(repo.store, g)
    sync.sync()
    listing = g.list_tasks
    g.tasks[tid]["_list"] = first
    # Google leaves a tombstone in the old list, which is pulled after the new one
    g.list_tasks = lambda lid, updated_min=None: (
        listing(lid, updated_min) if lid == first else [{**g.tasks[tid], "deleted": True}])
    sync.sync()
    assert [t["title"] for t in repo.store.items("kind='task'")] == ["wanderer"]


def test_keep_state_of_another_account_is_not_used(tmp_path, monkeypatch):
    repo = Repo(tmp_path / "s.db")
    states = []

    class Keep(gkeepapi.Keep):
        def authenticate(self, email, token, state=None, sync=True):
            states.append((email, state))

        def sync(self, resync=False):
            pass

        def dump(self):
            return {"of": "someone"}
    monkeypatch.setattr(gkeepapi, "Keep", Keep)
    for email in ("a@x", "a@x", "b@x"):
        KeepSync(repo.store, email, "t", tmp_path / "keep-state.json").sync()
    assert states == [("a@x", None), ("a@x", {"of": "someone"}), ("b@x", None)]


def test_a_store_that_does_not_open_does_not_hang_the_sync(tmp_path, monkeypatch):
    m = manager.SyncManager(Repo(tmp_path / "h.db"))

    def broken(_path):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(manager, "Store", broken)
    got = []
    monkeypatch.setattr(manager.GLib, "idle_add", lambda fn, *a: got.append(a))
    m._run({manager.KEEP})
    assert got and got[0][0] == manager.ERROR


# ---------- operations ----------
def test_converting_to_a_note_keeps_details_and_subtasks(notes):
    _keep, repo, ks = notes
    iid = repo.create_task("trip", body="passport!")
    repo.create_task("tickets", parent_id=iid)
    new = repo.convert(iid)
    ks.sync()
    ks.sync()
    assert [e["text"] for e in json.loads(repo.item(new)["checklist_json"])] == ["passport!", "tickets"]


def test_move_between_neighbours(tasks):
    g, repo, _sync, work = tasks
    for i, title in enumerate("abcd"):
        repo.store.insert_item(kind="task", title=title, collection_id=work, position=f"{i:020d}",
                               created_at=f"2026-01-0{i + 1}")

    def order():
        return "".join(t["title"] for t in repo.tasks_in(work))
    ids = {t["title"]: t["id"] for t in repo.tasks_in(work)}
    repo.move(ids["d"], after_id=ids["a"], before_id=ids["b"])
    assert order() == "adbc"
    repo.move(ids["c"], after_id=ids["a"], before_id=ids["d"])
    assert order() == "acdb"
    repo.move(ids["b"], before_id=ids["a"])
    repo.move(ids["d"], before_id=ids["b"])
    assert order() == "dbac"
    repo.create_task("n", collection_id=work)
    assert order() == "ndbac"


def test_clearing_completed_spares_open_subtasks(tasks):
    _g, repo, _sync, work = tasks
    top = repo.create_task("top", collection_id=work)
    repo.set_done(top)
    repo.create_task("still to do", parent_id=top)
    repo.clear_completed()
    assert {t["title"] for t in repo.store.items("kind='task'")} == {"top", "still to do"}


def test_undo_of_done_reopens_the_subtasks_it_closed(tasks):
    _g, repo, _sync, work = tasks
    top = repo.create_task("top", collection_id=work)
    a = repo.create_task("a", parent_id=top)
    b = repo.create_task("b", parent_id=top)
    repo.set_done(a)
    closed = repo.set_done(top)
    for iid in closed:
        repo.set_done(iid, False)
    assert [repo.item(x)["status"] for x in (top, a, b)] == ["open", "done", "open"]


# ---------- quick capture ----------
@pytest.mark.parametrize("text", ["separate 3 files", "декларация 3", "купить марки 5 штук",
                                  "3 marketing emails", "5 декоративных ваз", "october8"])
def test_ordinary_words_are_not_months(text):
    assert quickparse.parse(text, today=date(2026, 12, 25)).due is None


@pytest.mark.parametrize("text, day", [
    ("5 сент", (2027, 9, 5)), ("5 сентября", (2027, 9, 5)), ("may 3", (2027, 5, 3)),
    ("3 мая", (2027, 5, 3)), ("Sept 3", (2027, 9, 3)), ("31 дек", (2026, 12, 31)),
    ("jan 5", (2027, 1, 5)), ("2 августа", (2027, 8, 2))])
def test_months_still_work(text, day):
    assert quickparse.parse(text, today=date(2026, 12, 25)).due == date(*day)


def test_in_a_month_keeps_the_day():
    assert quickparse.parse("x через месяц", today=date(2026, 12, 30)).due == date(2027, 1, 30)
    assert quickparse.parse("x in 1 month", today=date(2027, 1, 31)).due == date(2027, 2, 28)


@pytest.mark.parametrize("text", ["через 99999999999 дней", "in 999999 months", "in 99999999 weeks"])
def test_absurd_dates_do_not_crash(text):
    assert quickparse.parse(text).due is None


def test_label_renamed_while_it_is_being_sent(notes):
    keep, repo, ks = notes
    cid = repo.create_collection("label", "one")
    during_push(keep, lambda: repo.rename_collection(cid, "two"))
    ks.sync()
    ks.sync()
    assert [l.name for l in keep.labels()] == ["two"] == [c["title"] for c in repo.labels()]


def test_list_renamed_while_it_is_being_sent(tasks):
    g, repo, sync, _work = tasks
    cid = repo.create_collection("tasklist", "one")
    insert = g.insert_tasklist

    def slow(title):
        r = insert(title)
        repo.rename_collection(cid, "two")
        return r
    g.insert_tasklist = slow
    sync.sync()
    sync.sync()
    assert repo.store.collection(cid)["title"] == "two"
    assert "two" in [x["title"] for x in g.lists.values()]
