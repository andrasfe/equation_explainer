"""The native bridge: every command the page can send, answered by AppModel with a stub web view.

Needs PyGObject with GTK 4 / libadwaita / WebKitGTK 6.0 importable (as on the target machine); skipped otherwise.
No window and no web process are created: the stub records what would be sent to the page.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

app = pytest.importorskip("equation_explainer.app")
from gi.repository import GLib  # noqa: E402

from equation_explainer.pyrunner import PythonRunner  # noqa: E402
from equation_explainer.store import BoardStore  # noqa: E402

REPO = Path(__file__).resolve().parents[2]


class StubWeb:
    """Records calls instead of talking to WebKit; model is set by AppModel."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.chunks: dict[str, list[str]] = {}
        self.done: dict[str, dict] = {}
        self.failed: dict[str, str] = {}
        self.model = None
        self.web_root = REPO / "shared" / "web"
        self.webview = None

    def call(self, function, arg=None):
        self.calls.append((function, arg or {}))

    def command(self, name):
        self.call("EE.native.command", {"name": name})

    def enqueue_chunk(self, chat_id, content, reasoning):
        self.chunks.setdefault(chat_id, []).append(content)

    def finish_chat(self, chat_id, model, finish):
        self.done[chat_id] = {"model": model, "finish": finish}

    def fail_chat(self, chat_id, message):
        self.failed[chat_id] = message

    def call_async(self, body, callback):
        callback()


class _Model(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"data":[{"id":"stub-model"}]}')

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        text = "slow " * 400 if "slow" in body["messages"][-1]["content"] else "**Key idea:** $x$"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for i in range(0, len(text), 5):
            self.wfile.write(b"data: " + json.dumps({"model": "stub-model", "choices": [{"delta": {"content": text[i:i + 5]}}]}).encode() + b"\n\n")
            self.wfile.flush()
            if "slow" in text:
                time.sleep(0.02)
        self.wfile.write(b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')


@pytest.fixture(scope="module")
def model_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/v1"
    srv.shutdown()


@pytest.fixture
def model(tmp_path, model_server, monkeypatch):
    env = tmp_path / "test.env"
    env.write_text(f"LLM_PROVIDER=custom\nLLM_BASE_URL={model_server}\nLEVELSET_PROVIDER=custom\n"
                   f"PYTHON_PATH={sys.executable}\nPYTHON_PACKAGES=\n")
    monkeypatch.setenv("EE_ENV_FILE", str(env))
    support = tmp_path / "data"
    store = BoardStore(support / "Boards")
    runner = PythonRunner(support, REPO / "shared" / "python")
    web = StubWeb()
    m = app.AppModel(web, store, runner, support, None, None)
    yield m
    m.shutdown()


def pump(seconds: float) -> None:
    """Run the GLib main loop briefly so on_main callbacks land."""
    ctx = GLib.MainContext.default()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        while ctx.iteration(False):
            pass
        time.sleep(0.01)


def test_ready_config_and_storage_commands(model):
    assert model.handle("ready", {}) == {"native": True, "platform": "linux"}

    cfg = model.handle("config", {})
    assert cfg["provider"] == "Custom" and cfg["model"] == "stub-model" and cfg["problems"] == []
    assert cfg["levelset"]["problems"] == [] and "diagram" not in cfg  # diagrams are drawn by the board's model
    assert cfg["python"] == sys.executable

    board = {"id": "b1", "title": "Grover", "createdAt": 1000, "updatedAt": 2000, "threads": {"root": {"cards": []}}}
    assert model.handle("saveBoard", {"id": "b1", "json": json.dumps(board)}) == {"ok": True}
    pump(0.2)
    assert [b.id for b in model.boards] == ["b1"]
    assert json.loads(model.handle("allBoards", {})["boards"][0])["id"] == "b1"

    assert model.handle("loadProfile", {}) == {"json": ""}
    model.handle("saveProfile", {"json": '{"overall":{"level":2}}'})
    assert model.handle("loadProfile", {})["json"] == '{"overall":{"level":2}}'
    assert oct(model.store.profile_path.stat().st_mode & 0o777) == "0o600"
    model.handle("saveNotes", {"json": '{"version":1,"notes":[]}'})
    assert model.handle("loadNotes", {})["json"] == '{"version":1,"notes":[]}'

    model.handle("current", {"id": "b1", "title": "Grover"})
    pump(0.2)
    assert model.current_id == "b1" and model.current_title == "Grover"
    assert model.handle("ready", {})["board"].startswith("{")  # the last board comes back on the next start

    assert model.handle("log", {"message": "hi"}) == {"ok": True}
    with pytest.raises(ValueError):
        model.handle("nope", {})


def test_deleted_boards_are_not_written_back(model):
    model.handle("saveBoard", {"id": "b2", "json": '{"id":"b2","title":"t","threads":{"root":{}}}'})
    model.delete("b2")
    assert not model.store.path("b2").exists()
    assert model.handle("saveBoard", {"id": "b2", "json": '{"id":"b2"}'}) == {"ok": False, "skipped": "deleted"}
    assert ("EE.native.deleted", {"id": "b2"}) in model.web.calls


def test_chat_streams_through_the_bridge(model):
    # an explanation and a diagram both go to the model the board uses
    for cid, purpose in (("c1", "explain"), ("d1", "diagram")):
        model.handle("chat", {"id": cid, "purpose": purpose, "messages": [{"role": "user", "content": "hi"}]})
        for _ in range(100):
            if cid in model.web.done:
                break
            time.sleep(0.05)
        assert "".join(model.web.chunks[cid]) == "**Key idea:** $x$"
        assert model.web.done[cid] == {"model": "stub-model", "finish": "stop"}


def test_chat_cancel_and_missing_key(model, tmp_path, monkeypatch):
    model.handle("chat", {"id": "c2", "purpose": "explain", "messages": [{"role": "user", "content": "slow"}]})
    time.sleep(0.1)
    model.handle("cancel", {"id": "c2"})
    time.sleep(0.3)
    assert "c2" not in model.web.done and "c2" not in model.web.failed  # the page already treats a cancel as done

    env = tmp_path / "nokey.env"
    env.write_text("LLM_PROVIDER=openrouter\n")
    monkeypatch.setenv("EE_ENV_FILE", str(env))
    model.handle("chat", {"id": "c3", "purpose": "explain", "messages": [{"role": "user", "content": "hi"}]})
    assert "OPENROUTER_API_KEY is missing" in model.web.failed["c3"]
    model.handle("chat", {"id": "c4", "purpose": "levelset", "messages": [{"role": "user", "content": "hi"}]})
    assert "level-set runs on OpenRouter" in model.web.failed["c4"]
    model.handle("chat", {"id": "c5", "purpose": "diagram", "messages": [{"role": "user", "content": "hi"}]})
    assert "OPENROUTER_API_KEY is missing" in model.web.failed["c5"]  # the board's model, like an explanation


def test_confidential_board_goes_to_lm_studio_or_nowhere(model, tmp_path, monkeypatch, model_server):
    # OpenRouter is the default and picked, with a key, but points nowhere: a request sent there would fail
    env = tmp_path / "both.env"
    env.write_text(f"LLM_PROVIDER=openrouter\nOPENROUTER_API_KEY=not-a-key\nOPENROUTER_BASE_URL=http://127.0.0.1:9/v1\n"
                   f"LMSTUDIO_BASE_URL={model_server}\nLEVELSET_PROVIDER=openrouter\n")
    monkeypatch.setenv("EE_ENV_FILE", str(env))
    picked = "openrouter|anthropic/claude-fable-5.1"
    cfg = model.handle("config", {"llm": picked, "local": True})
    assert (cfg["provider"], cfg["llm"], cfg["local"], cfg["problems"]) == ("LM Studio", "lmstudio|", True, [])
    assert model.handle("config", {"llm": picked})["provider"] == "OpenRouter"  # other boards keep the pick

    for cid, purpose in (("k1", "explain"), ("k2", "summary"), ("k3", "diagram")):
        model.handle("chat", {"id": cid, "purpose": purpose, "llm": picked, "local": True,
                              "messages": [{"role": "user", "content": "hi"}]})
        for _ in range(100):
            if cid in model.web.done or cid in model.web.failed:
                break
            time.sleep(0.05)
        assert model.web.done.get(cid) == {"model": "stub-model", "finish": "stop"}, model.web.failed.get(cid)
    # the level-set model is OpenRouter here, so a confidential request for it is refused before anything is sent
    model.handle("chat", {"id": "k4", "purpose": "levelset", "local": True, "messages": [{"role": "user", "content": "hi"}]})
    assert "confidential" in model.web.failed["k4"]


def test_source_picker_lists_models_and_switches_env(model, tmp_path, monkeypatch):
    src = model.handle("llmSources", {})
    assert src["current"]["provider"] == "custom" and [x["provider"] for x in src["sources"]] == ["openrouter", "lmstudio", "custom"]
    assert src["sources"][0]["hasKey"] is False and src["sources"][2]["configured"] is True
    assert src["envFile"].endswith("test.env")
    assert model.handle("listModels", {"provider": "custom"}) == {"models": ["stub-model"]}

    after = model.handle("setLLM", {"provider": "lmstudio", "model": "qwen-7b"})
    assert after["current"] == {"provider": "lmstudio", "model": "qwen-7b"}
    text = Path(src["envFile"]).read_text()
    assert "LLM_PROVIDER=lmstudio\n" in text and "LMSTUDIO_MODEL=qwen-7b\n" in text and "LLM_BASE_URL=" in text
    assert model.handle("config", {})["provider"] == "LM Studio"
    model.handle("setLLM", {"provider": "custom", "model": ""})  # back; an empty model drops the key
    assert "LLM_MODEL=" not in Path(src["envFile"]).read_text()
    with pytest.raises(ValueError):
        model.handle("setLLM", {"provider": "nope", "model": ""})


def test_python_command_runs_a_cell(model):
    r = model.handle("python", {"id": "r1", "code": "print('$$1+1=2$$')"})
    assert r["exitCode"] == 0 and r["stdout"] == "$$1+1=2$$\n" and r["interpreter"] == sys.executable


def test_selftest_events(model, tmp_path):
    model.self_test = app.SelfTestOptions(tmp_path / "st", keep_open=True, prompt=None)
    model.handle("selftest", {"event": "log", "message": "PASS x"})
    assert "PASS x" in (tmp_path / "st" / "log.txt").read_text()
    model.handle("saveBoard", {"id": "b9", "json": '{"id":"b9","threads":{"root":{}}}'})
    assert json.loads(model.handle("selftest", {"event": "reload", "id": "b9"})["board"])["id"] == "b9"
    model.handle("selftest", {"event": "finish", "report": '{"ok":true}'})
    assert (tmp_path / "st" / "report.json").read_text() == '{"ok":true}'


def test_dispatch_replies_on_the_main_thread(model):
    got = {}
    model.dispatch("loadNotes", {}, lambda result, error: got.update(result=result, error=error))
    pump(1.0)
    assert got == {"result": {"json": '{"version":1,"notes":[]}'}, "error": None} or got["error"] is None
    model.dispatch("bogus", {}, lambda result, error: got.update(result=result, error=error))
    pump(1.0)
    assert got["error"] == "Unknown command bogus"


def test_menu_and_shortcuts_parse():
    from gi.repository import Gio, Gtk
    application = app.EEApplication(None)
    menu = application.board_menu()
    assert menu.get_n_items() == 9
    application.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
    assert application.register(None)  # runs do_startup, which registers the actions
    named = {menu.get_item_link(i, "section").get_item_attribute_value(j, "action", None).get_string()
             for i in range(menu.get_n_items()) for j in range(menu.get_item_link(i, "section").get_n_items())}
    assert {"app.recap", "app.reader", "app.reader-next", "app.reader-prev", "app.confidential", "app.phone-link",
            "app.pane-in", "app.pane-out", "app.pane-reset", "app.zoom-in", "app.zoom-out", "app.zoom-reset"} <= named
    missing = [a for a in named if not application.lookup_action(a.removeprefix("app."))]
    assert not missing, missing  # every menu item does something
    assert {a for _, a in app.SHORTCUTS} <= {a.removeprefix("app.") for a in named}
    for accel, _ in app.SHORTCUTS:
        assert Gtk.ShortcutTrigger.parse_string(accel) is not None, accel
    assert app.rel_time(time.time() - 10) == "just now"
    assert app.rel_time(time.time() - 600) == "10 min ago"
    st, rest = app.parse_args(["--selftest", "/tmp/x", "--selftest-keep-open", "--selftest-prompt", "p", "--foo"])
    assert st.keep_open and st.prompt == "p" and rest == ["--foo"]


def test_phone_link_is_off_until_turned_on_and_remembers_it(model):
    model.remote._avahi = None  # noqa: SLF001 - not announced on the real network from a test
    assert model.remote_enabled is False
    assert model.handle("remoteStatus", {}) == {"clients": 0, "running": False}
    model.set_remote_enabled(True)
    for _ in range(200):
        if model.remote.running:
            break
        time.sleep(0.05)
    assert model.handle("remoteStatus", {}) == {"clients": 0, "running": True}
    assert json.loads((model.support / "state.json").read_text())["remoteEnabled"] is True
    assert model.handle("remoteSend", {"json": '{"type":"patch"}'}) == {"ok": True}  # nobody watching: nothing to do
    pump(0.2)
    assert ("EE.native.remote", {"clients": 0}) in model.web.calls  # the page learns how many phones watch
    model.set_remote_enabled(False)
    for _ in range(100):
        if not model.remote.running:
            break
        time.sleep(0.05)
    assert model.handle("remoteStatus", {})["running"] is False
    assert json.loads((model.support / "state.json").read_text())["remoteEnabled"] is False


def test_qr_code_is_drawn_from_python3_qrcode(monkeypatch):
    import types
    calls = {}

    class FakeQR:  # the slice of python3-qrcode's API the window uses
        def __init__(self, error_correction, border, box_size):
            calls["args"] = (error_correction, border, box_size)

        def add_data(self, text):
            calls["text"] = text

        def make(self, fit):
            calls["fit"] = fit

        def get_matrix(self):
            return [[(x + y) % 2 == 0 for x in range(25)] for y in range(25)]

    fake = types.ModuleType("qrcode")
    fake.QRCode = FakeQR
    fake.constants = types.SimpleNamespace(ERROR_CORRECT_M="M")
    monkeypatch.setitem(sys.modules, "qrcode", fake)
    tex = app.qr_texture("eeboard://pair?code=123456")
    assert calls == {"args": ("M", 4, 1), "text": "eeboard://pair?code=123456", "fit": True}
    assert tex.get_width() == tex.get_height() == 25 * 8  # whole pixels per module: 200 // 25 = 8
    png = tex.save_to_png_bytes().get_data()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    monkeypatch.setitem(sys.modules, "qrcode", None)  # not installed: no QR code, the window shows the code alone
    assert app.qr_texture("x") is None
