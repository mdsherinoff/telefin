import asyncio
import contextlib
import json
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

import db
from db import Database
from events import EventBus
from tests.factories import make_config
from tests.test_web_escape import APP_JS, _extract
from webapp import create_app


def _node(names: list[str], body: str):
    # Runs real functions from app.js with a stub `state`, printing the
    # JSON value of the final expression.
    source = APP_JS.read_text()
    helpers = "\n".join(_extract(source, n) for n in names)
    script = f"""
const PAGE_SIZE = 50;
const HISTORY_CHUNK = 200;
const state = {{ items: new Map(), selected: new Set(), queue: {{}}, stats: null }};
{helpers}
console.log(JSON.stringify((() => {{ {body} }})()));
"""
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
class TestDashboardLogic:
    def test_pager_counts_server_total_not_just_loaded_rows(self):
        result = _node(["pagerTotal"], """
            return [pagerTotal(200, 950, false), pagerTotal(200, null, false),
                    pagerTotal(12, 950, true), pagerTotal(210, 205, false)];
        """)
        assert result == [950, 200, 12, 210]

    def test_pages_beyond_loaded_rows_are_fetched(self):
        result = _node(["pageWindow"], """
            const loaded = { all: 200, failed: 37 };
            return [pageWindow("all", 4, loaded, false),
                    pageWindow("all", 5, loaded, false),
                    pageWindow("all", 19, loaded, false),
                    pageWindow("failed", 1, loaded, false),
                    pageWindow("all", 9, loaded, true),
                    pageWindow("active", 3, loaded, false)];
        """)
        assert result == [
            {"start": 150, "fetch": False},
            {"start": 200, "fetch": True},
            {"start": 900, "fetch": True},
            {"start": 0, "fetch": False},
            {"start": 400, "fetch": False},
            {"start": 100, "fetch": False},
        ]

    def test_deleted_event_removes_row_from_other_tabs(self):
        result = _node(["applyEvent"], """
            state.items.set(1, { id: 1, status: "failed" });
            state.items.set(2, { id: 2, status: "failed" });
            state.selected.add(1);
            const redraw = applyEvent({ type: "deleted", id: 1 });
            return [redraw, [...state.items.keys()], [...state.selected]];
        """)
        assert result == ["all", [2], []]

    def test_status_and_progress_events(self):
        result = _node(["applyEvent"], """
            const a = applyEvent({ type: "status", download: { id: 5, status: "downloading", size: 0 } });
            const b = applyEvent({ type: "progress", id: 5, downloaded: 10, size: 100, speed: 3 });
            const c = applyEvent({ type: "progress", id: 99, downloaded: 1, size: 1, speed: 1 });
            return [a, b, c, state.items.get(5)];
        """)
        assert result == [
            "all", "progress", "",
            {"id": 5, "status": "downloading", "size": 100, "downloaded": 10, "speed": 3},
        ]

    def test_reconnect_triggers_a_full_refresh(self):
        # The onopen handler reloads everything when it isn't the first
        # connection, since events sent while disconnected were lost.
        source = APP_JS.read_text()
        onopen = source[source.index("ws.onopen"):source.index("ws.onclose")]
        assert "if (wasConnected) refresh();" in onopen


class TestDownloadsApi:
    def _client(self, tmp_path, count=5):
        async def setup():
            database = Database(str(tmp_path / "t.db"))
            await database.connect()
            for n in range(count):
                await database.create_download(
                    filename=f"{n}.mkv", safe_filename=f"{n}.mkv", media_type="movie",
                    dest_path=f"/x/{n}.mkv", sender_id=1, chat_id=1, message_id=n,
                    status=db.STATUS_FAILED,
                )
            await database.close()

        asyncio.run(setup())

        class Queue:
            def forget(self, download_id):
                pass

        bus = EventBus()
        events = bus.subscribe()
        database = Database(str(tmp_path / "t.db"))
        app = create_app(make_config(), database, bus, Queue())

        @contextlib.asynccontextmanager
        async def lifespan(_app):
            await database.connect()
            yield
            await database.close()

        app.router.lifespan_context = lifespan

        return app, events

    def test_limit_is_bounded_both_ways_and_offset_pages(self, tmp_path):
        app, _ = self._client(tmp_path)
        with TestClient(app) as client:
            assert client.get("/api/downloads?limit=0").status_code == 422
            assert client.get("/api/downloads?limit=-5").status_code == 422
            assert client.get("/api/downloads?limit=501").status_code == 422
            assert client.get("/api/downloads?offset=-1").status_code == 422

            first = client.get("/api/downloads?filter=failed&limit=2").json()
            second = client.get("/api/downloads?filter=failed&limit=2&offset=2").json()
            stats = client.get("/api/stats").json()

        assert [r["id"] for r in first] == [5, 4]
        assert [r["id"] for r in second] == [3, 2]
        assert stats["total"] == 5

    def test_delete_is_broadcast(self, tmp_path):
        app, events = self._client(tmp_path)
        with TestClient(app) as client:
            assert client.delete("/api/downloads/3").status_code == 200

        assert events.get_nowait() == {"type": "deleted", "id": 3}
