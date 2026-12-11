# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Books added to a shelf must follow the shelf sort the user has chosen (#1209).

The OPDS shelf feed (/opds/shelf/<id>) lists books by ``book_shelf_link.order``.
New entries used to get ``max(order) + 1`` and the stored sort (e.g. "newest added
first") was only applied when the shelf was opened in the web UI, so OPDS clients
that sync incrementally from the top of the feed (KOReader) never saw new books.

These tests run the real shelf routes against real SQLite databases (a copy of
``empty_library/metadata.db`` and a fresh ``app.db``), then read the shelf in the
order the OPDS feed uses. The routes are called through ``inspect.unwrap`` to skip
the login decorator; the current user is patched in.
"""

import inspect
import json
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from flask import Blueprint, Flask
from flask_babel import Babel

import cps.shelf as shelf_module
from cps import db, ub

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
BOOK_TITLES = ["Alpha", "Bravo", "Charlie"]


def _create_library(library_dir):
    shutil.copytree(REPO / "empty_library", library_dir)
    con = sqlite3.connect(library_dir / "metadata.db")
    # Functions used by the books insert trigger; calibre provides them at runtime.
    con.create_function("title_sort", 1, lambda title: title)
    con.create_function("uuid4", 0, lambda: str(uuid4()))
    book_ids = {}
    for title in BOOK_TITLES:
        cur = con.execute("INSERT INTO books (title, path) VALUES (?, ?)", (title, title))
        book_ids[title] = cur.lastrowid
    con.commit()
    con.close()
    return book_ids


@pytest.fixture
def shelf_env(tmp_path, monkeypatch):
    library_dir = tmp_path / "library"
    book_ids = _create_library(library_dir)
    app_db = tmp_path / "app.db"

    # Keep module-level database state restorable for other tests in the same worker.
    monkeypatch.setattr(ub, "session", None)
    monkeypatch.setattr(ub, "app_DB_path", None)
    monkeypatch.setattr(ub, "searched_ids", {})
    monkeypatch.setattr(db.CalibreDB, "engine", None)
    monkeypatch.setattr(db.CalibreDB, "session_factory", None)
    monkeypatch.setattr(db.CalibreDB, "config", None)
    monkeypatch.setattr(db.CalibreDB, "_init", False)
    monkeypatch.setattr(db.Books, "_has_isbn_column", getattr(db.Books, "_has_isbn_column", None), raising=False)
    monkeypatch.setattr(shelf_module.calibre_db, "session", None)
    # Skips WAL and the KOReader checksum tables, neither is needed here.
    monkeypatch.setenv("NETWORK_SHARE_MODE", "true")
    # Shelf activity logging writes to /config/cwa.db; keep the test self-contained.
    monkeypatch.setitem(sys.modules, "scripts.cwa_db",
                        SimpleNamespace(CWA_DB=lambda: SimpleNamespace(log_activity=lambda **kwargs: None)))

    ub.init_db(str(app_db))
    db.CalibreDB.setup_db(str(library_dir), str(app_db))
    shelf_module.calibre_db.init_session()

    user = ub.session.query(ub.User).filter(ub.User.name == "admin").one()
    shelf = ub.Shelf(name="Reader", is_public=0, user_id=user.id)
    ub.session.add(shelf)
    ub.session.commit()
    monkeypatch.setattr(shelf_module, "current_user", user)

    app = Flask(__name__)
    app.secret_key = "test"
    Babel(app)  # search_to_shelf flashes translated messages
    web = Blueprint("web", __name__)
    web.add_url_rule("/", "index", lambda: "")
    app.register_blueprint(web)

    yield SimpleNamespace(app=app, user=user, shelf_id=shelf.id, books=book_ids, app_db=app_db)

    db.CalibreDB.dispose()
    if db.CalibreDB.engine is not None:
        db.CalibreDB.engine.dispose()
    ub.session.close()
    ub.session.bind.dispose()


def _set_shelf_sort(env, sort_param, manual_mode=None):
    env.user.view_settings = {"shelf": {"stored": sort_param, "man": manual_mode}}
    ub.session.commit()


def _feed_order(env):
    """Titles in the order the OPDS shelf feed lists them (BookShelf.order ascending)."""
    links = ub.session.query(ub.BookShelf).filter(ub.BookShelf.shelf == env.shelf_id) \
        .order_by(ub.BookShelf.order.asc()).all()
    titles = {book_id: title for title, book_id in env.books.items()}
    return [titles[link.book_id] for link in links]


def _seed_shelf(env, titles_in_order):
    """Put books on the shelf with explicit order; the first title is the oldest addition."""
    shelf = ub.session.query(ub.Shelf).filter(ub.Shelf.id == env.shelf_id).one()
    start = datetime.now(timezone.utc) - timedelta(days=1)
    for index, title in enumerate(titles_in_order):
        # Append through the relationship like the routes do; the before_flush hook needs ub_shelf.
        shelf.books.append(ub.BookShelf(shelf=env.shelf_id, book_id=env.books[title], order=index,
                                        date_added=start + timedelta(minutes=index)))
    ub.session.commit()


def _add_one(env, title):
    with env.app.test_request_context(method="POST", headers={"X-Requested-With": "XMLHttpRequest"}):
        result = inspect.unwrap(shelf_module.add_to_shelf)(env.shelf_id, env.books[title])
    assert result == ("", 204)


def _add_selected(env, titles):
    payload = {"shelf_id": env.shelf_id, "book_ids": [env.books[t] for t in titles]}
    with env.app.test_request_context(method="POST", data=json.dumps(payload),
                                      content_type="application/json"):
        response, status = inspect.unwrap(shelf_module.add_selected_to_shelf)()
    assert status == 200, response.get_json()


def _add_search_results(env, titles):
    ub.searched_ids[env.user.id] = [env.books[t] for t in titles]
    with env.app.test_request_context(method="POST"):
        inspect.unwrap(shelf_module.search_to_shelf)(env.shelf_id)


class TestSingleAdd:
    def test_newest_first_puts_new_book_on_top(self, shelf_env):
        _set_shelf_sort(shelf_env, "shelfnew")

        _add_one(shelf_env, "Alpha")
        _add_one(shelf_env, "Bravo")

        assert _feed_order(shelf_env) == ["Bravo", "Alpha"]

    def test_title_sort_is_applied_on_add(self, shelf_env):
        _set_shelf_sort(shelf_env, "zyx")
        _seed_shelf(shelf_env, ["Alpha", "Charlie"])

        _add_one(shelf_env, "Bravo")

        assert _feed_order(shelf_env) == ["Charlie", "Bravo", "Alpha"]

    def test_without_stored_sort_new_book_is_appended(self, shelf_env):
        # Manual order that "newest added first" would change: Alpha was added last.
        _seed_shelf(shelf_env, ["Charlie", "Alpha"])

        _add_one(shelf_env, "Bravo")

        assert _feed_order(shelf_env) == ["Charlie", "Alpha", "Bravo"]

    def test_manual_order_mode_keeps_existing_order(self, shelf_env):
        # With the "manual order" toggle on, the web UI does not re-sort either.
        _set_shelf_sort(shelf_env, "shelfnew", manual_mode="on")
        _seed_shelf(shelf_env, ["Charlie", "Alpha"])

        _add_one(shelf_env, "Bravo")

        assert _feed_order(shelf_env) == ["Charlie", "Alpha", "Bravo"]


class TestBulkAdd:
    def test_add_selected_puts_new_books_on_top(self, shelf_env):
        _set_shelf_sort(shelf_env, "shelfnew")
        _seed_shelf(shelf_env, ["Alpha"])

        _add_selected(shelf_env, ["Bravo", "Charlie"])

        order = _feed_order(shelf_env)
        assert sorted(order[:2]) == ["Bravo", "Charlie"]
        assert order[2] == "Alpha"

    def test_search_results_put_new_books_on_top(self, shelf_env):
        _set_shelf_sort(shelf_env, "shelfnew")
        _seed_shelf(shelf_env, ["Alpha"])

        _add_search_results(shelf_env, ["Bravo"])

        assert _feed_order(shelf_env) == ["Bravo", "Alpha"]


class TestSortFailure:
    def test_failed_resort_keeps_book_and_session_usable(self, shelf_env):
        _set_shelf_sort(shelf_env, "shelfnew")
        _seed_shelf(shelf_env, ["Alpha"])
        # Make every order update fail with a constraint error, which ub.session_commit does not catch.
        con = sqlite3.connect(shelf_env.app_db)
        con.execute("CREATE TRIGGER block_order BEFORE UPDATE OF \"order\" ON book_shelf_link "
                    "BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        con.commit()
        con.close()

        _add_one(shelf_env, "Bravo")

        # The book is on the shelf (appended, as before the fix) and the shared session still works.
        assert _feed_order(shelf_env) == ["Alpha", "Bravo"]
