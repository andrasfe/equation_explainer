"""The GTK4 / libadwaita shell: a window with the board list and a WebKitGTK view of the shared UI,
plus the JS <-> Python bridge (the same commands and callbacks as the macOS app).
"""
from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("WebKit", "6.0")
gi.require_version("JavaScriptCore", "6.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, JavaScriptCore, Pango, WebKit  # noqa: E402

from . import REPO_ROOT, __version__, resources_dir  # noqa: E402
from .config import AppConfig, LLMSettings, confidential_problem, env_values, load as load_config, parse_provider, resolve as resolve_config, support_dir, update_dotenv  # noqa: E402
from .llm import LLMClient, LLMError, StreamHandle  # noqa: E402
from .pyrunner import PythonRunner  # noqa: E402
from .remote_server import CommandError, RemoteProbe, RemoteServer  # noqa: E402
from .store import BoardStore, BoardSummary, write_private  # noqa: E402

APP_ID = "dev.equationexplainer.app"
SCHEME = "ee-app"
START_URL = f"{SCHEME}://board/index.html"
MIME = {"html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8",
        "png": "image/png", "svg": "image/svg+xml", "woff2": "font/woff2", "woff": "font/woff", "ttf": "font/ttf",
        "json": "application/json", "txt": "text/plain; charset=utf-8", "mjs": "text/javascript; charset=utf-8",
        "pdf": "application/pdf"}
DEBUG = bool(os.environ.get("EE_DEBUG"))


def log(msg: str) -> None:
    sys.stderr.write(f"[equation-explainer] {msg}\n")
    sys.stderr.flush()


def on_main(fn: Callable, *args) -> None:
    """Run fn(*args) on the GTK main loop (safe from any thread)."""
    def once() -> bool:
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - never let a callback kill the main loop
            log("error on the main thread:\n" + traceback.format_exc())
        return False
    GLib.idle_add(once)


@dataclass
class SelfTestOptions:
    out_dir: Path
    keep_open: bool
    prompt: Optional[str]
    pdf: Optional[str] = None


# ====================================================================== web view + bridge
class WebController:
    """Owns the WebKit view, serves the UI from ee-app://board/ and relays bridge messages."""

    def __init__(self, web_root: Path, data_dir: Path) -> None:
        self.web_root = web_root.resolve()
        self.model: Optional[AppModel] = None
        self._pending: dict[str, list[str]] = {}
        self._order: list[str] = []
        self._flush_scheduled = False
        self._lock = threading.Lock()

        check_web_sandbox()
        ctx = WebKit.WebContext.get_default()
        ctx.register_uri_scheme(SCHEME, self._serve)
        sec = ctx.get_security_manager()
        sec.register_uri_scheme_as_secure(SCHEME)
        sec.register_uri_scheme_as_cors_enabled(SCHEME)

        session = WebKit.NetworkSession.new(str(data_dir / "webkit" / "data"), str(data_dir / "webkit" / "cache"))
        ucm = WebKit.UserContentManager()
        ucm.register_script_message_handler_with_reply("ee", None)
        ucm.connect("script-message-with-reply-received::ee", self._on_message)

        settings = WebKit.Settings()
        settings.set_enable_developer_extras(True)
        settings.set_zoom_text_only(False)
        settings.set_enable_write_console_messages_to_stdout(DEBUG)
        settings.set_javascript_can_access_clipboard(True)

        self.webview = WebKit.WebView(web_context=ctx, network_session=session, user_content_manager=ucm, settings=settings)
        self.webview.set_vexpand(True)
        self.webview.set_hexpand(True)
        bg = Gdk.RGBA()
        bg.parse("#26190f")
        self.webview.set_background_color(bg)
        self.webview.connect("decide-policy", self._decide_policy)
        self.webview.connect("create", self._on_create)
        self.webview.connect("web-process-terminated", lambda *_: (log("web content process terminated; reloading"), self.load()))

    def load(self) -> None:
        self.webview.load_uri(START_URL)

    # ---- serving the bundled UI
    def _serve(self, request: WebKit.URISchemeRequest) -> None:
        path = request.get_path() or "/"
        if path in ("", "/"):
            path = "/index.html"
        try:
            if path.startswith("/papers/"):  # a PDF opened on a board, from Boards/papers
                paper = self.model.store.paper_path(path[len("/papers/"):]) if self.model else None
                if paper is None:
                    raise FileNotFoundError(path)
                file = paper
            else:
                file = (self.web_root / path.lstrip("/")).resolve()
                if not str(file).startswith(str(self.web_root) + os.sep):
                    raise FileNotFoundError(path)
            data = file.read_bytes()
        except (OSError, FileNotFoundError):
            request.finish_error(GLib.Error(f"not found: {path}", "g-io-error-quark", int(Gio.IOErrorEnum.NOT_FOUND)))
            return
        mime = MIME.get(file.suffix.lstrip(".").lower(), "application/octet-stream")
        stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(data))
        response = WebKit.URISchemeResponse.new(stream, len(data))
        response.set_content_type(mime)
        response.set_status(200, None)
        request.finish_with_response(response)

    # ---- JS -> Python
    def _on_message(self, ucm, value: JavaScriptCore.Value, reply: WebKit.ScriptMessageReply) -> bool:
        try:
            body = json.loads(value.to_json(0))
            cmd = body["cmd"]
            assert isinstance(cmd, str)
        except Exception:  # noqa: BLE001
            reply.return_error_message("Malformed message")
            return True
        model = self.model
        if model is None:
            reply.return_error_message("App is shutting down")
            return True

        # Acknowledge right away, inside the signal handler, and deliver the answer later through
        # EE.native.reply: a WebKitGTK reply object answered seconds later (a long Python run) reached
        # the page as `undefined`, while calls into the page always arrive.
        rid = body.get("_rid") if isinstance(body.get("_rid"), str) else uuid.uuid4().hex
        reply.return_value(JavaScriptCore.Value.new_from_json(value.get_context(), json.dumps({"__deferred": rid})))
        if DEBUG:
            log(f"bridge <- {cmd} ({rid[:8]})")

        def done(result: Any, error: Optional[str]) -> None:
            if DEBUG:
                log(f"bridge -> {cmd} ({rid[:8]}) {'error ' + error if error else 'ok'}")
            self.call("EE.native.reply", {"rid": rid, "result": result, "error": error})

        model.dispatch(cmd, body, done)
        return True

    # ---- Python -> JS
    def call(self, function: str, arg: Optional[dict] = None) -> None:
        """Call a page function with one JSON argument (main thread only)."""
        script = f"void {function}({json.dumps(arg or {})})"  # void: a returned promise is not a result WebKit can hand back

        def finished(view, result, _data=None) -> None:
            try:
                view.evaluate_javascript_finish(result)
            except GLib.Error as e:
                log(f"JS call {function} failed: {e.message}")

        self.webview.evaluate_javascript(script, -1, None, None, None, finished, None)

    def call_async(self, body: str, callback: Callable[[], None]) -> None:
        """Run an async function body in the page; callback when its promise settles."""
        def finished(view, result, _data=None) -> None:
            try:
                view.call_async_javascript_function_finish(result)
            except GLib.Error as e:
                log(f"async JS failed: {e.message}")
            callback()

        self.webview.call_async_javascript_function(body, -1, None, None, None, None, finished, None)

    def eval_json(self, body: str, timeout: float = 120) -> Any:
        """Run an async function body in the page from a worker thread and wait for what it returns, which the body
        hands back as a JSON string (JSON.stringify), so any value crosses intact. Raises RuntimeError on a JS error."""
        ev = threading.Event()
        box: dict[str, Any] = {}

        def finished(view, result, _data=None) -> None:
            try:
                v = view.call_async_javascript_function_finish(result)
                box["v"] = None if v is None or v.is_null() or v.is_undefined() else v.to_string()
            except GLib.Error as e:
                box["e"] = e.message
            ev.set()

        on_main(lambda: self.webview.call_async_javascript_function(body, -1, None, None, None, None, finished, None))
        if not ev.wait(timeout):
            raise TimeoutError("the page did not answer")
        if "e" in box:
            raise RuntimeError(box["e"])
        return json.loads(box["v"]) if box.get("v") else None

    def command(self, name: str) -> None:
        self.call("EE.native.command", {"name": name})

    def enqueue_chunk(self, chat_id: str, content: str, reasoning: str) -> None:
        """Tokens arrive fast from worker threads; batch them into ~30 ms frames (any thread)."""
        with self._lock:
            if chat_id not in self._pending:
                self._order.append(chat_id)
                self._pending[chat_id] = ["", ""]
            self._pending[chat_id][0] += content
            self._pending[chat_id][1] += reasoning
            if self._flush_scheduled:
                return
            self._flush_scheduled = True
        GLib.timeout_add(30, self._flush)

    def _flush(self) -> bool:
        with self._lock:
            self._flush_scheduled = False
            batch = [(i, self._pending[i]) for i in self._order]
            self._pending.clear()
            self._order.clear()
        for chat_id, (content, reasoning) in batch:
            self.call("EE.native.chunk", {"id": chat_id, "content": content, "reasoning": reasoning})
        return False

    def finish_chat(self, chat_id: str, model: Optional[str], finish: Optional[str]) -> None:
        on_main(lambda: (self._flush(), self.call("EE.native.done", {"id": chat_id, "model": model or "", "finish": finish or ""})))

    def fail_chat(self, chat_id: str, message: str) -> None:
        on_main(lambda: (self._flush(), self.call("EE.native.error", {"id": chat_id, "message": message})))

    def snapshot_png(self, callback: Callable[[Optional[bytes], Optional[str]], None]) -> None:
        def finished(view, result, _data=None) -> None:
            try:
                texture = view.get_snapshot_finish(result)
                callback(texture.save_to_png_bytes().get_data(), None)
            except GLib.Error as e:
                callback(None, e.message)

        self.webview.get_snapshot(WebKit.SnapshotRegion.VISIBLE, WebKit.SnapshotOptions.NONE, None, finished, None)

    # ---- navigation: keep the board in-app, send links to the browser
    def _decide_policy(self, view, decision, decision_type) -> bool:
        if decision_type not in (WebKit.PolicyDecisionType.NAVIGATION_ACTION, WebKit.PolicyDecisionType.NEW_WINDOW_ACTION):
            return False
        uri = decision.get_navigation_action().get_request().get_uri() or ""
        scheme = uri.split(":", 1)[0].lower()
        if scheme in (SCHEME, "about") and decision_type == WebKit.PolicyDecisionType.NAVIGATION_ACTION:
            decision.use()
        else:
            if scheme in ("http", "https", "mailto"):
                open_external(uri)
            decision.ignore()
        return True

    def _on_create(self, view, action):
        uri = action.get_request().get_uri() or ""
        if uri.split(":", 1)[0].lower() in ("http", "https"):
            open_external(uri)
        return None


SANDBOX_HELP = """WebKit cannot start its web-process sandbox on this machine: bubblewrap (bwrap) is not allowed to
create a user namespace, so the board would crash the moment it loads. This happens on Ubuntu 24.04 when
kernel.apparmor_restrict_unprivileged_userns=1 and no AppArmor profile grants bwrap user namespaces.
Fix it system-wide (one of):
  sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0     (and persist it in /etc/sysctl.d/)
  or install an AppArmor profile for /usr/bin/bwrap that allows userns
Then start Equation Explainer again; `make run` (linux/scripts/setup.sh) checks this and prints the exact command.
(WebKitGTK also documents an environment switch to run without its sandbox; set it yourself if you accept
that for a page that only talks to the model server.)"""


def bwrap_works() -> bool:
    """Can bubblewrap (WebKit's web-process sandbox) create a user namespace here?"""
    import shutil
    import subprocess
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return False
    try:
        r = subprocess.run([bwrap, "--unshare-user", "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev", "true"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def check_web_sandbox() -> None:
    """Stop with a readable message instead of WebKit's abort when its sandbox cannot start."""
    if os.environ.get("EE_SKIP_SANDBOX_CHECK") or bwrap_works():
        return
    if any(k.startswith("WEBKIT_") and "SANDBOX" in k for k in os.environ):
        return  # the user chose how WebKit should handle it
    log(SANDBOX_HELP)
    sys.exit(2)


def open_external(uri: str) -> None:
    try:
        Gio.AppInfo.launch_default_for_uri(uri, None)
    except GLib.Error as e:
        log(f"could not open {uri}: {e.message}")


# ====================================================================== the model: state + bridge commands
class AppRemoteHost:
    """What the phone link needs from the app: the page (snapshot, commands) and the boards. Called from the link's
    threads; everything that touches GTK or the page is done on the main loop."""

    def __init__(self, model: "AppModel") -> None:
        self.model = model

    def snapshot(self) -> Optional[str]:
        return self.model.web.eval_json("return JSON.stringify(EE.remote ? EE.remote.snapshot() : null);", 20)

    def page_command(self, name: str, args: dict) -> dict:
        c = json.dumps({"name": name, "args": args})
        r = self.model.web.eval_json(
            f"const c = {c};\n"
            "try { return JSON.stringify({ ok: await EE.remote.handle(c) }); }\n"
            "catch (e) { return JSON.stringify({ error: (e && e.message) || String(e) }); }")
        if not isinstance(r, dict) or "error" in r:
            raise CommandError((r or {}).get("error") if isinstance(r, dict) else "The page did not answer.")
        return r.get("ok") if isinstance(r.get("ok"), dict) else {"ok": True}

    def boards(self) -> dict:
        m = self.model
        return m._on_main_wait(lambda: {  # noqa: SLF001
            "boards": [{"id": b.id, "title": b.title, "updatedAt": b.updated_at * 1000, "confidential": b.confidential} for b in m.boards],
            "current": m.current_id or ""})

    def open_board(self, board_id: str) -> bool:
        m = self.model
        if not any(b.id == board_id for b in m.boards):
            raise CommandError("No such board.")
        on_main(m.open, board_id)
        for _ in range(40):
            if m.current_id == board_id:
                return True
            time.sleep(0.05)
        return m.current_id == board_id

    def new_board(self) -> None:
        on_main(self.model.new_board)

    def paper_path(self, file: str) -> Optional[Path]:
        return self.model.store.paper_path(file)

    def changed(self) -> None:
        on_main(self.model.remote_changed)


class AppModel:
    def __init__(self, web: WebController, store: BoardStore, runner: PythonRunner, support: Path,
                 project_root: Optional[str], self_test: Optional[SelfTestOptions]) -> None:
        self.web = web
        self.store = store
        self.runner = runner
        self.support = support
        self.project_root = project_root
        self.self_test = self_test
        self.window: Optional[MainWindow] = None
        self.boards: list[BoardSummary] = store.list()
        self.current_id: Optional[str] = None
        self.current_title = "Equation Explainer"
        self._chats: dict[str, StreamHandle] = {}
        self._deleted: set[str] = set()
        self._pool = ThreadPoolExecutor(max_workers=12, thread_name_prefix="bridge")
        self._state_path = support / "state.json"
        web.model = self
        # the phone link: off until turned on (a self test turns it on itself, and never remembers it). EE_REMOTE=1
        # (development): on for this run, never remembered, the pairing code printed to stderr
        dev = os.environ.get("EE_REMOTE") == "1"
        self._remote_persist = self_test is None and not dev
        self.remote = RemoteServer(support, web.web_root, AppRemoteHost(self))
        self.remote_enabled = dev or (self._remote_persist and self._state().get("remoteEnabled") is True)
        self.phone_window: Optional["PhoneLinkWindow"] = None
        self._probe: Optional[RemoteProbe] = None
        if self.remote_enabled:
            threading.Thread(target=self.remote.start, name="phone-link-start", daemon=True).start()

    @property
    def config(self) -> AppConfig:
        return load_config(self.project_root)

    # ---- small persistent state (the last board)
    def _state(self) -> dict:
        try:
            return json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _set_state(self, key: str, value: Any) -> None:
        s = self._state()
        s[key] = value
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps(s), encoding="utf-8")
        except OSError as e:
            log(f"could not write state: {e}")

    # ---- sidebar actions (main thread)
    def open(self, board_id: str) -> None:
        if board_id == self.current_id:
            return
        try:
            data = self.store.load(board_id)
            self.web.call("EE.native.openBoard", {"json": data.decode("utf-8")})
        except Exception as e:  # noqa: BLE001
            log(f"open board failed: {e}")
            self.refresh_boards()

    def new_board(self) -> None:
        self.web.call("EE.native.newBoard")

    # ---- the phone link
    def set_remote_enabled(self, on: bool) -> None:
        """Turn the phone link on or off (any thread); the certificate and the network work happen off the main loop."""
        if on == self.remote_enabled:
            return
        self.remote_enabled = on
        if self._remote_persist:
            self._set_state("remoteEnabled", on)
        threading.Thread(target=self.remote.start if on else self.remote.stop, name="phone-link-toggle", daemon=True).start()
        on_main(self.remote_changed)

    def remote_changed(self) -> None:
        """Phones came or went, a phone paired, or the link started or stopped (main thread)."""
        self.web.call("EE.native.remote", {"clients": self.remote.clients})
        if self.phone_window:
            self.phone_window.refresh()

    def open_phone_link(self) -> None:
        if self.phone_window is None:
            app = self.window.get_application() if self.window else None
            self.phone_window = PhoneLinkWindow(app, self)
        self.phone_window.present()

    def refresh_boards(self) -> None:
        self.boards = self.store.list()
        if self.window:
            self.window.show_boards()

    def rename(self, board_id: str, title: str) -> None:
        t = title.strip()
        if not t:
            return
        try:
            self.store.rename(board_id, t)
        except Exception as e:  # noqa: BLE001
            log(f"rename failed: {e}")
            return
        self.web.call("EE.native.renamed", {"id": board_id, "title": t})
        if board_id == self.current_id:
            self.current_title = t
            if self.window:
                self.window.set_board_title(t)
        self.refresh_boards()

    def delete(self, board_id: str) -> None:
        self._deleted.add(board_id)
        try:
            self.store.delete(board_id)
        except Exception as e:  # noqa: BLE001
            log(f"delete failed: {e}")
        self.web.call("EE.native.deleted", {"id": board_id})
        self.refresh_boards()

    def env_target(self) -> Path:
        cfg = self.config
        if cfg.env_file:
            return cfg.env_file
        # No .env yet: create one next to the project (or in the data folder) from the example.
        target = Path(self.project_root) / ".env" if self.project_root else self.support / ".env"
        example = Path(self.project_root) / ".env.example" if self.project_root else None
        text = "LLM_PROVIDER=lmstudio\nLMSTUDIO_BASE_URL=http://localhost:1234/v1\n"
        if example and example.exists():
            text = example.read_text(encoding="utf-8")
        try:
            target.write_text(text, encoding="utf-8")
        except OSError as e:
            log(f"could not create {target}: {e}")
        return target

    def open_env(self) -> None:
        launch_file(self.env_target(), self.window)

    def llm_sources(self) -> dict:
        """What the source picker shows: the active source and every source as .env configures it."""
        values, env_file = env_values(self.project_root)
        current = resolve_config(values, env_file).llm
        sources = []
        for provider in ("openrouter", "lmstudio", "custom"):
            llm = resolve_config({**values, "LLM_PROVIDER": provider}, env_file).llm
            get = lambda k: (values.get(k) or "").strip() or None  # noqa: E731
            model_key = {"openrouter": "OPENROUTER_MODEL", "lmstudio": "LMSTUDIO_MODEL"}.get(provider, "LLM_MODEL")
            sources.append({"provider": provider, "name": llm.display_name, "baseURL": llm.base_url,
                            "model": get(model_key) or "", "defaultModel": llm.model or "",
                            "hasKey": llm.api_key is not None,
                            "configured": provider != "custom" or get("LLM_BASE_URL") is not None})
        return {"current": {"provider": current.provider, "model": current.model or ""},
                "envFile": str(env_file) if env_file else "", "sources": sources}

    def reveal_boards_folder(self) -> None:
        launch_file(self.store.dir, self.window)

    def reveal(self, board_id: str) -> None:
        try:
            Gtk.FileLauncher.new(Gio.File.new_for_path(str(self.store.path(board_id)))).open_containing_folder(self.window, None, None)
        except Exception as e:  # noqa: BLE001
            log(f"reveal failed: {e}")

    def zoom(self, direction: str, level: Optional[float] = None) -> float:
        v = self.web.webview
        z = v.get_zoom_level()
        if level is not None:
            z = level
        elif direction == "in":
            z = z + 0.1
        elif direction == "out":
            z = z - 0.1
        else:
            z = 1.0
        z = round(min(3.0, max(0.5, z)), 2)
        v.set_zoom_level(z)
        self.web.call("EE.native.zoomChanged", {"zoom": z})
        return z

    def flush_then(self, callback: Callable[[], None], timeout: float = 1.5) -> None:
        """Ask the page to write every board it holds, then call back (never later than the timeout)."""
        done = {"v": False}

        def finish() -> None:
            if not done["v"]:
                done["v"] = True
                callback()

        self.web.call_async("await EE.native.flush();", finish)
        GLib.timeout_add(int(timeout * 1000), lambda: (finish(), False)[1])

    def shutdown(self) -> None:
        for h in list(self._chats.values()):
            h.cancel()
        if self._probe:
            self._probe.close()
        self.remote.stop()
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ---- bridge
    def dispatch(self, cmd: str, body: dict, done: Callable[[Any, Optional[str]], None]) -> None:
        """Run a bridge command on a worker thread; reply on the main thread."""
        def work() -> None:
            try:
                result = self.handle(cmd, body)
                on_main(done, result, None)
            except Exception as e:  # noqa: BLE001
                if DEBUG:
                    log(f"{cmd} failed:\n{traceback.format_exc()}")
                on_main(done, None, str(e) or e.__class__.__name__)

        try:
            self._pool.submit(work)
        except RuntimeError:
            done(None, "App is shutting down")

    def _on_main_wait(self, fn: Callable[[], Any], timeout: float = 30) -> Any:
        """Run fn on the main thread from a worker and wait for its result."""
        ev = threading.Event()
        box: dict[str, Any] = {}

        def run() -> None:
            try:
                box["r"] = fn()
            except Exception as e:  # noqa: BLE001
                box["e"] = e
            ev.set()

        on_main(run)
        if not ev.wait(timeout):
            raise TimeoutError("the main thread did not answer")
        if "e" in box:
            raise box["e"]
        return box.get("r")

    def handle(self, cmd: str, body: dict) -> Any:  # noqa: C901 - one switch, like the Swift version
        def s(k: str) -> str:
            v = body.get(k)
            return v if isinstance(v, str) else ""

        if cmd == "ready":
            reply: dict[str, Any] = {"native": True, "platform": "linux"}
            if self.self_test is None:
                last = self._state().get("lastBoardId")
                if isinstance(last, str):
                    try:
                        reply["board"] = self.store.load(last).decode("utf-8")
                    except Exception:  # noqa: BLE001
                        pass
            else:
                st = self.self_test
                opts = {k: v for k, v in (("prompt", st.prompt), ("pdf", st.pdf)) if v}
                GLib.timeout_add(1000, lambda: (self.web.call("EE.selfTest", opts), False)[1])
            return reply

        if cmd == "config":
            cfg = self.config
            # the model picked in the top bar (body "llm"), or LLM_PROVIDER's; a confidential board (body "local") only ever LM Studio
            local = body.get("local") is True
            choice = cfg.local_choice(s("llm")) if local else cfg.choice(s("llm"))
            llm = choice.settings
            problems = list(cfg.problems if choice.id == cfg.choices[0].id else choice.problems)
            if local and confidential_problem(llm):
                problems.append(confidential_problem(llm))
            model = llm.model or "auto"
            if llm.provider != "openrouter" or llm.api_key is not None:
                try:
                    model = LLMClient(llm).resolve_model()
                except Exception as e:  # noqa: BLE001
                    problems.append(str(e))
            python = cfg.python.interpreter or str(self.runner.venv_python)
            return {"provider": llm.display_name, "model": model, "baseURL": llm.base_url,
                    "llm": choice.id, "local": local, "choices": [{"id": c.id, "provider": c.settings.display_name, "model": c.settings.model or "",
                                                   "problems": c.problems} for c in cfg.choices],
                    "envFile": str(cfg.env_file) if cfg.env_file else "", "problems": problems, "python": python,
                    "packages": " ".join(cfg.python.packages),
                    "levelset": {"provider": cfg.level_set.display_name, "model": cfg.level_set.model or "auto",
                                 "problems": cfg.level_set_problems}}

        if cmd == "chat":
            raw = body.get("messages") or []
            messages = [{"role": m.get("role") if isinstance(m.get("role"), str) else "user",
                         "content": m.get("content") if isinstance(m.get("content"), str) else ""}
                        for m in raw if isinstance(m, dict)]
            self.start_chat(s("id"), messages, s("purpose"), s("llm"), body.get("local") is True, body.get("noThink") is True)
            return {"ok": True}

        if cmd == "allBoards":
            return {"boards": self.store.all_json()}

        if cmd == "loadProfile":
            return {"json": read_text_or_empty(self.store.profile_path)}

        if cmd == "saveProfile":
            write_private(s("json").encode("utf-8"), self.store.profile_path)
            return {"ok": True}

        if cmd == "loadNotes":
            return {"json": read_text_or_empty(self.store.notes_path)}

        if cmd == "saveNotes":
            write_private(s("json").encode("utf-8"), self.store.notes_path)
            return {"ok": True}

        if cmd == "cancel":
            h = self._chats.pop(s("id"), None)
            if h:
                h.cancel()
            self.runner.cancel(s("id"))
            return {"ok": True}

        if cmd == "python":
            settings = self.config.python
            result = self.runner.run(s("id"), s("code"), settings,
                                     lambda text: on_main(self.web.call, "EE.native.pyStatus", {"text": text}))
            return result.to_dict()

        if cmd == "saveBoard":
            board_id = s("id")
            if board_id in self._deleted:
                return {"ok": False, "skipped": "deleted"}
            summary = self.store.save(board_id, s("json").encode("utf-8"))
            if summary:
                on_main(self.upsert, summary)
            return {"ok": True}

        if cmd == "current":
            board_id, title = s("id"), s("title")

            def apply() -> None:
                self.current_id = board_id
                self.current_title = title or "New board"
                for b in self.boards:
                    if b.id == board_id and title:
                        b.title = title
                if self.window:
                    self.window.set_board_title(self.current_title)
                    self.window.select(board_id if any(b.id == board_id for b in self.boards) else None)
                if self.self_test is None:
                    self._set_state("lastBoardId", board_id)

            on_main(apply)
            return {"ok": True}

        if cmd == "zoom":
            level = body.get("level")
            level = float(level) if isinstance(level, (int, float)) and not isinstance(level, bool) else None
            return {"zoom": self._on_main_wait(lambda: self.zoom(s("dir") or "reset", level))}

        if cmd == "remoteSend":  # the board's state or a patch, for the paired phones watching
            self.remote.broadcast(s("json"))
            return {"ok": True}

        if cmd == "remoteStatus":
            return {"clients": self.remote.clients, "running": self.remote.running}

        if cmd == "llmSources":  # the picker under the status button: every source .env knows about
            return self.llm_sources()

        if cmd == "listModels":
            provider = parse_provider(s("provider"))
            if provider is None:
                raise ValueError("Unknown provider")
            values, _ = env_values(self.project_root)
            settings = resolve_config({**values, "LLM_PROVIDER": provider}, None).llm
            return {"models": LLMClient(settings).list_models()}

        if cmd == "setLLM":  # switch source/model for explanations: written to .env, which is re-read per request
            provider = parse_provider(s("provider"))
            if provider is None:
                raise ValueError("Unknown provider")
            key = {"openrouter": "OPENROUTER_MODEL", "lmstudio": "LMSTUDIO_MODEL"}.get(provider, "LLM_MODEL")
            model = s("model").strip()
            update_dotenv(self.env_target(), {"LLM_PROVIDER": provider, key: model or None})
            return self.llm_sources()

        if cmd == "copy":
            text = s("text")
            self._on_main_wait(lambda: Gdk.Display.get_default().get_clipboard().set(text))
            return {"ok": True}

        if cmd == "openEnv":
            on_main(self.open_env)
            return {"ok": True}

        if cmd == "log":
            log("[board] " + s("message"))
            return {"ok": True}

        if cmd == "importPdf":
            # bytes dropped on the board, a path (self test), or else the open dialog
            data = body.get("data")
            if isinstance(data, str) and data:
                return self.store.import_paper(base64.b64decode(data), s("name") or "paper.pdf")
            if s("path"):
                p = Path(os.path.expanduser(s("path")))
                if p.suffix.lower() != ".pdf":
                    raise ValueError(f"Not a PDF: {p.name}")
                return self.store.import_paper_file(p)
            picked = self._pick_pdf()
            return self.store.import_paper_file(picked) if picked else {"cancelled": True}

        if cmd == "selftest":
            return self.handle_self_test(body)

        raise ValueError(f"Unknown command {cmd}")

    def _pick_pdf(self) -> Optional[Path]:
        """The open dialog for a PDF (from a worker thread: the dialog runs on the main loop, this waits for it)."""
        ev = threading.Event()
        box: dict[str, Optional[Path]] = {}

        def start() -> None:
            try:
                dlg = Gtk.FileDialog(title="Choose a paper to read on the board", modal=True)
                f = Gtk.FileFilter()
                f.set_name("PDF papers")
                f.add_mime_type("application/pdf")
                f.add_suffix("pdf")
                filters = Gio.ListStore.new(Gtk.FileFilter)
                filters.append(f)
                dlg.set_filters(filters)
                dlg.set_default_filter(f)

                def done(d, res) -> None:
                    try:
                        gf = d.open_finish(res)
                        box["p"] = Path(gf.get_path()) if gf is not None and gf.get_path() else None
                    except GLib.Error:  # dismissed
                        box["p"] = None
                    ev.set()

                dlg.open(self.window, None, done)
            except Exception:  # noqa: BLE001
                log("open dialog failed:\n" + traceback.format_exc())
                ev.set()

        on_main(start)
        ev.wait()  # as long as the person takes to choose
        return box.get("p")

    def upsert(self, summary: BoardSummary) -> None:
        for i, b in enumerate(self.boards):
            if b.id == summary.id:
                self.boards[i] = summary
                break
        else:
            self.boards.append(summary)
        self.boards.sort(key=lambda b: b.updated_at, reverse=True)
        if summary.id == self.current_id:
            self.current_title = summary.title
        if self.window:
            self.window.show_boards()
            if summary.id == self.current_id:
                self.window.set_board_title(summary.title)
                self.window.select(summary.id)

    # ---- chat streaming
    def start_chat(self, chat_id: str, messages: list[dict], purpose: str, llm: str = "", local: bool = False,
                   no_think: bool = False) -> None:
        """local: the request comes from a confidential board, so it may only go to LM Studio.
        no_think: ask for the answer without reasoning (the page's second try after a reply that was only scratch work)."""
        cfg = self.config
        # the level-set has its own model; everything else (explanations, summaries, diagrams) uses the one picked in the top bar
        if purpose == "levelset":
            settings, problems = cfg.level_set, list(cfg.level_set_problems)
        else:
            settings = (cfg.local_choice(llm) if local else cfg.choice(llm)).settings
            problems = ([f"OPENROUTER_API_KEY is missing. Add it to {cfg.env_file or '.env'} or set LLM_PROVIDER=lmstudio."]
                        if settings.provider == "openrouter" and settings.api_key is None else [])
        # the last word on a confidential board: nothing but LM Studio, whatever the page asked for
        if local and confidential_problem(settings):
            problems.insert(0, confidential_problem(settings))
        if problems:
            self.web.fail_chat(chat_id, problems[0])
            return
        client = LLMClient(settings)
        handle = StreamHandle()
        self._chats[chat_id] = handle

        def run() -> None:
            model: Optional[str] = None
            finish: Optional[str] = None
            got = {"content": 0, "reasoning": 0}
            try:
                for d in client.stream(messages, handle, no_think):
                    if handle.cancelled.is_set():
                        break
                    if d.model:
                        model = d.model
                    if d.finish_reason:
                        finish = d.finish_reason
                    if d.content or d.reasoning:
                        got["content"] += len(d.content)
                        got["reasoning"] += len(d.reasoning)
                        self.web.enqueue_chunk(chat_id, d.content, d.reasoning)
                if not handle.cancelled.is_set():
                    self.web.finish_chat(chat_id, model, finish)
                if DEBUG:
                    log(f"chat {chat_id} ({purpose}) finished: model={model} finish={finish} content={got['content']} reasoning={got['reasoning']}")
                    if not got["content"]:  # keep the request that produced no answer, to look at
                        dump = self.support / "debug" / f"empty-{chat_id}.json"
                        dump.parent.mkdir(parents=True, exist_ok=True)
                        dump.write_text(json.dumps({"purpose": purpose, "model": model, "finish": finish, "settings": vars(settings),
                                                    "messages": messages, "reasoning_chars": got["reasoning"]}, indent=1, default=str))
            except Exception as e:  # noqa: BLE001
                if not handle.cancelled.is_set():
                    self.web.fail_chat(chat_id, describe(e, settings))
            finally:
                self._chats.pop(chat_id, None)

        threading.Thread(target=run, name=f"chat-{chat_id}", daemon=True).start()

    # ---- self test
    def remote_probe(self, action: str, body: dict) -> Any:
        if action == "start":
            self.set_remote_enabled(True)
            for _ in range(400):  # the first start makes the certificate
                if self.remote.port or self.remote.problem:
                    break
                time.sleep(0.05)
            if not self.remote.port:
                raise RuntimeError(self.remote.problem or "The phone link did not start.")
            p = RemoteProbe(self.remote.port, self.remote.fingerprint)
            self._probe = p
            r = p.pair(self.remote.code)
            p.open()
            r["port"] = self.remote.port
            r["pairingURL"] = self.remote.pairing_url or ""
            return r
        if action == "cmd":
            if not self._probe:
                raise RuntimeError("Not started.")
            status, obj = self._probe.request("POST", "v1/cmd", {"name": str(body.get("name") or ""),
                                                                  "args": body.get("args") if isinstance(body.get("args"), dict) else {}})
            return {"status": status, "result": obj}
        if action == "events":
            return {"events": self._probe.take() if self._probe else [], "clients": self.remote.clients}
        if action == "stop":
            if self._probe:
                self._probe.close()
            self._probe = None
            for d in self.remote.devices:  # only the probe's own pairing
                if d.name == "self test":
                    self.remote.forget(d.id)
            self.set_remote_enabled(False)
            return {"ok": True}
        raise ValueError(f"Unknown probe action {action}")

    def handle_self_test(self, body: dict) -> Any:
        event = body.get("event") if isinstance(body.get("event"), str) else ""
        out = self.self_test.out_dir if self.self_test else Path(GLib.get_tmp_dir()) / "ee-selftest"
        out.mkdir(parents=True, exist_ok=True)
        if event == "log":
            line = f"{datetime.now(timezone.utc).isoformat()} {body.get('message', '')}\n"
            with open(out / "log.txt", "a", encoding="utf-8") as fh:
                fh.write(line)
            sys.stderr.write("[selftest] " + line)
            sys.stderr.flush()
            return {"ok": True}
        if event == "snapshot":
            name = "".join(c for c in str(body.get("name") or "snap") if c.isalnum() or c in "-_")
            time.sleep(0.25)
            box: dict[str, Any] = {}
            ev = threading.Event()

            def got(png: Optional[bytes], err: Optional[str]) -> None:
                box["png"], box["err"] = png, err
                ev.set()

            on_main(self.web.snapshot_png, got)
            if not ev.wait(20) or box.get("err"):
                raise RuntimeError(box.get("err") or "snapshot timed out")
            (out / f"{name}.png").write_bytes(box["png"])
            return {"ok": True}
        if event == "reload":
            return {"board": self.store.load(str(body.get("id") or "")).decode("utf-8")}
        if event == "remoteProbe":  # act as a paired phone over loopback
            return self.remote_probe(str(body.get("action") or ""), body)
        if event == "finish":
            (out / "report.json").write_text(str(body.get("report") or "{}"), encoding="utf-8")
            if self.self_test and not self.self_test.keep_open:
                def close_window() -> bool:
                    if DEBUG:
                        log(f"self test finished; closing the window ({self.window!r})")
                    if self.window:
                        self.window.close()
                    return False
                GLib.timeout_add(1000, close_window)
            return {"ok": True}
        return {"ok": True}


def describe(error: Exception, settings: LLMSettings) -> str:
    if isinstance(error, LLMError):
        return str(error)
    return str(error) or error.__class__.__name__


def read_text_or_empty(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def launch_file(path: Path, window: Optional[Gtk.Window]) -> None:
    def done(launcher, result, _data=None) -> None:
        try:
            launcher.launch_finish(result)
        except GLib.Error as e:
            log(f"could not open {path}: {e.message}")

    Gtk.FileLauncher.new(Gio.File.new_for_path(str(path))).launch(window, None, done, None)


def rel_time(ts: float) -> str:
    d = time.time() - ts
    if d < 60:
        return "just now"
    if d < 3600:
        return f"{round(d / 60)} min ago"
    if d < 86400:
        return f"{round(d / 3600)} h ago"
    return datetime.fromtimestamp(ts).strftime("%x")


# ====================================================================== the window
CSS = """
.ee-qr { background: white; border-radius: 8px; padding: 8px; }
.ee-sidebar { background-color: #1f2823; }
.ee-sidebar list { background: transparent; }
.ee-sidebar row { padding: 6px 10px; border-radius: 8px; margin: 1px 6px; }
.ee-sidebar row:selected { background-color: rgba(246, 224, 138, 0.16); }
.ee-board-title { font-size: 14px; }
.ee-board-meta { font-size: 11px; opacity: 0.65; }
.ee-side-count { color: #f6e08a; opacity: 0.85; }
.ee-empty { opacity: 0.6; font-style: italic; padding: 12px; }
"""

SHORTCUTS = [  # (accelerator, app action)
    ("<Control>n", "new-board"), ("<Control>o", "open-pdf"), ("<Control>bracketleft", "close-last"), ("<Control><Shift>BackSpace", "close-all"),
    ("<Control><Shift>m", "map"), ("<Control><Shift>s", "summary"), ("<Control><Shift>k", "lessons"), ("<Control><Shift>r", "recap"),
    ("<Control><Shift>p", "reader"), ("<Control><Alt>bracketright", "reader-next"), ("<Control><Alt>bracketleft", "reader-prev"),
    ("<Control><Alt>p", "confidential"), ("<Control><Alt>i", "phone-link"),
    ("<Control><Alt>m", "matrix"), ("<Control>l", "focus"),
    ("<Control><Shift>l", "levelset"), ("<Control><Alt>l", "profile"), ("<Control>equal", "pane-in"), ("<Control>plus", "pane-in"),
    ("<Control>minus", "pane-out"), ("<Control>0", "pane-reset"), ("<Control><Alt>equal", "zoom-in"), ("<Control><Alt>plus", "zoom-in"),
    ("<Control><Alt>minus", "zoom-out"), ("<Control><Alt>0", "zoom-reset"), ("<Control>q", "quit"), ("<Control>w", "quit"),
]


class BoardRow(Gtk.ListBoxRow):
    def __init__(self, board: BoardSummary) -> None:
        super().__init__()
        self.board_id = board.id
        self.board = board
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.title = Gtk.Label(xalign=0, wrap=True, lines=2, ellipsize=3)  # Pango.EllipsizeMode.END
        self.title.add_css_class("ee-board-title")
        self.meta = Gtk.Label(xalign=0, use_markup=True)
        self.meta.add_css_class("ee-board-meta")
        box.append(self.title)
        box.append(self.meta)
        self.set_child(box)
        self.update(board)

    def update(self, board: BoardSummary) -> None:
        self.board = board
        self.title.set_text(("🔒 " if board.confidential else "") + board.title)
        n = board.branch_count
        meta = GLib.markup_escape_text(rel_time(board.updated_at))
        if n:
            meta += f' · <span class="ee-side-count">{n} side question{"" if n == 1 else "s"}</span>'
            meta = meta.replace('<span class="ee-side-count">', '<span foreground="#f6e08a">')
        self.meta.set_markup(meta)


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: "EEApplication", model: AppModel) -> None:
        super().__init__(application=app, title="Equation Explainer", default_width=1480, default_height=940)
        self.model = model
        self._rows: dict[str, BoardRow] = {}
        self._selecting = False
        self._closing = False
        self.set_size_request(960, 620)
        model.window = self

        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        # ---- sidebar
        self.search = Gtk.SearchEntry(placeholder_text="Search boards")
        self.search.connect("search-changed", lambda *_: self.listbox.invalidate_filter())
        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.listbox.add_css_class("navigation-sidebar")
        self.listbox.set_filter_func(self._filter)
        self.listbox.connect("row-selected", self._on_row_selected)
        self.empty = Gtk.Label(label="Nothing written yet.", xalign=0)
        self.empty.add_css_class("ee-empty")
        scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        lists = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        lists.append(self.empty)
        lists.append(self.listbox)
        scroller.set_child(lists)
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        side.add_css_class("ee-sidebar")
        search_box = Gtk.Box(margin_start=8, margin_end=8, margin_top=6, margin_bottom=6)
        self.search.set_hexpand(True)
        search_box.append(self.search)
        side.append(search_box)
        side.append(scroller)
        side_header = Adw.HeaderBar()
        side_header.set_title_widget(Adw.WindowTitle(title="Boards"))
        new_btn = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="New board (Ctrl+N)")
        new_btn.connect("clicked", lambda *_: model.new_board())
        side_header.pack_start(new_btn)
        side_view = Adw.ToolbarView()
        side_view.add_top_bar(side_header)
        side_view.set_content(side)

        # ---- content
        self.title_widget = Adw.WindowTitle(title="Equation Explainer")
        header = Adw.HeaderBar()
        header.set_title_widget(self.title_widget)
        toggle = Gtk.ToggleButton(icon_name="sidebar-show-symbolic", tooltip_text="Show or hide the board list")
        toggle.set_active(True)
        header.pack_start(toggle)
        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic", tooltip_text="Board menu")
        menu_btn.set_menu_model(app.board_menu())
        header.pack_end(menu_btn)
        content = Adw.ToolbarView()
        content.add_top_bar(header)
        content.set_content(model.web.webview)

        split = Adw.OverlaySplitView()
        split.set_sidebar(side_view)
        split.set_content(content)
        split.set_min_sidebar_width(200)
        split.set_max_sidebar_width(380)
        split.set_sidebar_width_fraction(0.18)
        toggle.bind_property("active", split, "show-sidebar", 0)
        self.set_content(split)

        # ---- shortcuts: handled before the web view sees the keys
        sc = Gtk.ShortcutController()
        sc.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        for accel, action in SHORTCUTS:
            trigger = Gtk.ShortcutTrigger.parse_string(accel)
            if trigger is not None:
                sc.add_shortcut(Gtk.Shortcut.new(trigger, Gtk.NamedAction.new(f"app.{action}")))
        self.add_controller(sc)

        # ---- per-board actions (context menu)
        for name, fn in (("rename-board", self._rename_dialog), ("reveal-board", model.reveal), ("trash-board", self._trash_dialog)):
            act = Gio.SimpleAction.new(name, GLib.VariantType.new("s"))
            act.connect("activate", lambda a, v, fn=fn: fn(v.get_string()))
            self.add_action(act)

        self.connect("close-request", self._on_close_request)
        self.show_boards()
        GLib.timeout_add_seconds(60, self._refresh_times)

    # ---- board list
    def show_boards(self) -> None:
        boards = self.model.boards
        wanted = {b.id for b in boards}
        for bid in list(self._rows):
            if bid not in wanted:
                self.listbox.remove(self._rows.pop(bid))
        for i, b in enumerate(boards):
            row = self._rows.get(b.id)
            if row is None:
                row = BoardRow(b)
                self._attach_context_menu(row)
                self._rows[b.id] = row
                self.listbox.insert(row, i)
            else:
                row.update(b)
                if row.get_index() != i:
                    self.listbox.remove(row)
                    self.listbox.insert(row, i)
        self.empty.set_visible(not boards)
        self.listbox.invalidate_filter()

    def _refresh_times(self) -> bool:
        for row in self._rows.values():
            row.update(row.board)
        return True

    def _filter(self, row: Gtk.ListBoxRow) -> bool:
        q = self.search.get_text().strip().lower()
        return not q or q in row.board.title.lower()

    def select(self, board_id: Optional[str]) -> None:
        self._selecting = True
        try:
            row = self._rows.get(board_id) if board_id else None
            if row is None:
                self.listbox.unselect_all()
            elif self.listbox.get_selected_row() is not row:
                self.listbox.select_row(row)
        finally:
            self._selecting = False

    def _on_row_selected(self, listbox, row) -> None:
        if self._selecting or row is None:
            return
        self.model.open(row.board_id)

    def set_board_title(self, title: str) -> None:
        self.title_widget.set_title(title or "Equation Explainer")
        self.set_title(f"{title} — Equation Explainer" if title else "Equation Explainer")

    def _attach_context_menu(self, row: BoardRow) -> None:
        gesture = Gtk.GestureClick(button=3)

        def pressed(g, n, x, y) -> None:
            menu = Gio.Menu()
            for label, action in (("Rename…", "win.rename-board"), ("Show in Files", "win.reveal-board")):
                item = Gio.MenuItem.new(label, None)
                item.set_action_and_target_value(action, GLib.Variant("s", row.board_id))
                menu.append_item(item)
            section = Gio.Menu()
            item = Gio.MenuItem.new("Move to Trash…", None)
            item.set_action_and_target_value("win.trash-board", GLib.Variant("s", row.board_id))
            section.append_item(item)
            menu.append_section(None, section)
            pop = Gtk.PopoverMenu.new_from_model(menu)
            pop.set_parent(row)
            pop.set_has_arrow(False)
            pop.set_pointing_to(Gdk.Rectangle(x=int(x), y=int(y), width=1, height=1))
            pop.connect("closed", lambda p: GLib.idle_add(lambda: (p.unparent(), False)[1]))
            pop.popup()

        gesture.connect("pressed", pressed)
        row.add_controller(gesture)

    def _rename_dialog(self, board_id: str) -> None:
        row = self._rows.get(board_id)
        if not row:
            return
        dialog = Adw.AlertDialog(heading="Rename board")
        entry = Gtk.Entry(text=row.board.title, activates_default=True)
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("rename", "Rename")
        dialog.set_response_appearance("rename", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("rename")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda d, r: self.model.rename(board_id, entry.get_text()) if r == "rename" else None)
        dialog.present(self)
        entry.grab_focus()

    def _trash_dialog(self, board_id: str) -> None:
        row = self._rows.get(board_id)
        if not row:
            return
        dialog = Adw.AlertDialog(heading=f"Move “{row.board.title}” to the trash?",
                                 body="The board and all of its side questions go to the trash. You can restore the file from there.")
        dialog.add_response("cancel", "Keep it")
        dialog.add_response("trash", "Move to Trash")
        dialog.set_response_appearance("trash", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda d, r: self.model.delete(board_id) if r == "trash" else None)
        dialog.present(self)

    # ---- quitting: give the page a moment to write half-streamed answers
    def _on_close_request(self, *_) -> bool:
        if self._closing:
            return False
        self._closing = True
        if DEBUG:
            log("close requested; flushing the boards")
        self.model.flush_then(self._finish_close)
        return True

    def _finish_close(self) -> None:
        if DEBUG:
            log("boards flushed; destroying the window")
        self.model.shutdown()
        self.destroy()


# ====================================================================== the application
# ====================================================================== the phone link window
def qr_texture(text: str) -> Optional[Gdk.Texture]:
    """The QR code for the pairing link, drawn crisp (whole pixels per module); None without python3-qrcode."""
    try:
        import qrcode  # noqa: PLC0415 - optional: Ubuntu's python3-qrcode
    except ImportError:
        return None
    q = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=4, box_size=1)
    q.add_data(text)
    q.make(fit=True)
    m = q.get_matrix()  # rows of booleans, quiet zone included
    n = len(m)
    scale = max(2, 200 // n)
    size = n * scale
    rows = bytearray()
    for row in m:
        line = b"".join((b"\x00\x00\x00" if cell else b"\xff\xff\xff") * scale for cell in row)
        rows += line * scale
    return Gdk.MemoryTexture.new(size, size, Gdk.MemoryFormat.R8G8B8, GLib.Bytes.new(bytes(rows)), size * 3)


class PhoneLinkWindow(Adw.Window):
    """Board > Phone Link...: turn the link on, pair a phone by scanning the QR code with its camera, see and forget phones.
    Mirrors macos/Sources/EquationExplainer/PhoneLinkView.swift."""

    def __init__(self, app: Optional[Gtk.Application], model: AppModel) -> None:
        super().__init__(title="Phone Link", resizable=False)
        if app:
            self.set_application(app)
        if model.window:
            self.set_transient_for(model.window)
        self.model = model
        self.set_default_size(580, -1)
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin_top=12, margin_bottom=20,
                           margin_start=20, margin_end=20)
        view.set_content(self.box)
        self.set_content(view)
        self._tick = GLib.timeout_add_seconds(30, self._on_tick)
        self.connect("close-request", self._on_close)
        self.refresh()

    def _on_tick(self) -> bool:
        self.refresh()
        return True

    def _on_close(self, *_a) -> bool:
        GLib.source_remove(self._tick)
        self.model.phone_window = None
        return False

    @staticmethod
    def _label(text: str, *classes: str, selectable: bool = False, wrap: bool = True) -> Gtk.Label:
        lab = Gtk.Label(label=text, xalign=0, wrap=wrap, selectable=selectable)
        lab.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        for c in classes:
            lab.add_css_class(c)
        return lab

    def refresh(self) -> None:  # noqa: C901 - the whole window, top to bottom
        r = self.model.remote
        while (child := self.box.get_first_child()) is not None:
            self.box.remove(child)

        top = Gtk.Box(spacing=12)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        text.append(self._label("Let my phone use this board", "heading"))
        text.append(self._label("Only phones on this computer's Wi-Fi or local network can connect, over an encrypted link, "
                                "and only once paired.", "caption", "dim-label"))
        top.append(text)
        sw = Gtk.Switch(active=self.model.remote_enabled, valign=Gtk.Align.CENTER)
        sw.connect("notify::active", lambda w, _p: self.model.set_remote_enabled(w.get_active()))
        top.append(sw)
        self.box.append(top)

        if r.problem:
            self.box.append(self._label("⚠ " + r.problem, "warning"))

        url = r.pairing_url if self.model.remote_enabled and r.running else None
        if url:
            r.refresh_code()
            url = r.pairing_url
            row = Gtk.Box(spacing=20)
            texture = qr_texture(url)
            if texture:
                frame = Gtk.Box(css_classes=["ee-qr"])
                pic = Gtk.Picture.new_for_paintable(texture)
                pic.set_can_shrink(False)
                frame.append(pic)
                row.append(frame)
            steps = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True)
            steps.append(self._label("Pair a phone", "heading"))
            steps.append(self._label("1. Install the Blackboard app on the phone (see ios/README.md)."))
            if texture:
                steps.append(self._label("2. Point the phone's Camera at this code and tap the link."))
                steps.append(self._label("Or, in the app, pick this computer and type the code:", "dim-label"))
            else:
                steps.append(self._label("2. In the app, pick this computer and type the code:"))
            code_row = Gtk.Box(spacing=10)
            code_row.append(self._label(r.code, "title-1", "monospace", selectable=True, wrap=False))
            new = Gtk.Button(label="New Code", valign=Gtk.Align.CENTER)
            new.connect("clicked", lambda *_: r.new_code())
            code_row.append(new)
            steps.append(code_row)
            steps.append(self._label("The code works once and lasts 10 minutes.", "caption", "dim-label"))
            if not texture:
                steps.append(self._label("For a QR code to scan instead, install python3-qrcode (make run offers to).",
                                         "caption", "dim-label"))
            row.append(steps)
            self.box.append(row)
            info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            info.append(self._label(f"{r.computer_name} · {r.local_host_name} · port {r.port}", "caption", "dim-label", selectable=True))
            if r.addresses:
                info.append(self._label(f"In Safari instead: https://{r.addresses[0]}:{r.port}/m (accept the certificate warning once)",
                                        "caption", "dim-label", selectable=True))
            info.append(self._label(f"Certificate {r.fingerprint[:16]}…", "caption", "monospace", "dim-label", selectable=True))
            self.box.append(info)
            n = r.clients
            self.box.append(self._label("No phone connected" if n == 0 else "1 phone connected" if n == 1 else f"{n} phones connected",
                                        "success" if n else "dim-label"))
        elif self.model.remote_enabled and not r.problem:
            starting = Gtk.Box(spacing=8)
            starting.append(Gtk.Spinner(spinning=True))
            starting.append(self._label("Starting…", "dim-label"))
            self.box.append(starting)

        self.box.append(Gtk.Separator())
        self.box.append(self._label("Paired phones", "heading"))
        if not r.devices:
            self.box.append(self._label("None yet.", "dim-label"))
        for d in r.devices:
            row = Gtk.Box(spacing=10)
            row.append(Gtk.Image.new_from_icon_name("phone-symbolic"))
            who = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            who.append(self._label(d.name))
            seen = "paired " + rel_time(d.pairedAt.timestamp())
            if d.lastSeen:
                seen += " · seen " + rel_time(d.lastSeen.timestamp())
            who.append(self._label(seen, "caption", "dim-label"))
            row.append(who)
            forget = Gtk.Button(label="Forget", valign=Gtk.Align.CENTER)
            forget.connect("clicked", lambda _b, i=d.id: r.forget(i))
            row.append(forget)
            self.box.append(row)


class EEApplication(Adw.Application):
    def __init__(self, self_test: Optional[SelfTestOptions]) -> None:
        flags = Gio.ApplicationFlags.NON_UNIQUE if self_test else Gio.ApplicationFlags.DEFAULT_FLAGS
        super().__init__(application_id=APP_ID, flags=flags)
        self.self_test = self_test
        self.model: Optional[AppModel] = None
        self.window: Optional[MainWindow] = None

    def board_menu(self) -> Gio.Menu:
        menu = Gio.Menu()
        sections = [
            [("New Board", "new-board"), ("Open PDF Paper…", "open-pdf")],
            [("Close Side Question", "close-last"), ("Back to the Original", "close-all"), ("Board Map", "map"), ("Board Summary", "summary"),
             ("Lessons Learned", "lessons"), ("Recap", "recap")],
            [("Read the Paper Passage by Passage", "reader"), ("Next Passage", "reader-next"), ("Previous Passage", "reader-prev")],
            [("Insert Matrix…", "matrix"), ("Write on the Board", "focus")],
            [("Level-Set Now", "levelset"), ("Where I Stand & My Notes", "profile")],
            [("Confidential Board (LM Studio Only)", "confidential"), ("Phone Link…", "phone-link"), ("Model & Runtime…", "config"), ("Open .env", "open-env"), ("Reveal Boards Folder", "reveal-boards")],
            [("Larger Text in This Pane", "pane-in"), ("Smaller Text in This Pane", "pane-out"), ("Default Size for This Pane", "pane-reset")],
            [("Zoom Window In", "zoom-in"), ("Zoom Window Out", "zoom-out"), ("Window at Actual Size", "zoom-reset")],
            [("Quit", "quit")],
        ]
        for items in sections:
            section = Gio.Menu()
            for label, action in items:
                section.append(label, f"app.{action}")
            menu.append_section(None, section)
        return menu

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        icons = Path(__file__).resolve().parent.parent / "data" / "icons"
        if icons.exists():
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(str(icons))

        def act(name: str, fn: Callable[[], None]) -> None:
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_: fn())
            self.add_action(a)

        m = lambda: self.model  # noqa: E731
        cmd = lambda name: (lambda: m() and m().web.command(name))  # noqa: E731
        act("new-board", lambda: m() and m().new_board())
        for name, page in (("close-last", "closeLast"), ("close-all", "closeAll"), ("map", "toggleMap"), ("summary", "summary"),
                           ("matrix", "insertMatrix"), ("focus", "focus"), ("levelset", "levelset"), ("profile", "profile"),
                           ("config", "config"), ("open-pdf", "openPdf"), ("lessons", "lessons"),
                           ("recap", "recap"), ("reader", "reader"), ("reader-next", "readerNext"), ("reader-prev", "readerPrev"),
                           ("confidential", "confidential"), ("pane-in", "paneIn"), ("pane-out", "paneOut"), ("pane-reset", "paneReset")):
            act(name, cmd(page))
        act("open-env", lambda: m() and m().open_env())
        act("phone-link", lambda: m() and m().open_phone_link())
        act("reveal-boards", lambda: m() and m().reveal_boards_folder())
        act("zoom-in", lambda: m() and m().zoom("in"))
        act("zoom-out", lambda: m() and m().zoom("out"))
        act("zoom-reset", lambda: m() and m().zoom("reset"))
        act("quit", lambda: self.window.close() if self.window else self.quit())
        accels: dict[str, list[str]] = {}
        for accel, action in SHORTCUTS:
            accels.setdefault(action, []).append(accel)
        for action, keys in accels.items():
            self.set_accels_for_action(f"app.{action}", keys)

    def do_activate(self) -> None:
        if self.window:
            self.window.present()
            return
        resources = resources_dir()
        support = support_dir()
        support.mkdir(parents=True, exist_ok=True)
        boards_env = os.environ.get("EE_BOARDS_DIR")
        boards_dir = Path(os.path.expanduser(boards_env)) if boards_env else support / "Boards"
        store = BoardStore(boards_dir)
        runner = PythonRunner(support, resources / "python")
        web = WebController(resources / "web", support)
        project_root = str(REPO_ROOT) if (REPO_ROOT / ".env.example").exists() else None
        self.model = AppModel(web, store, runner, support, project_root, self.self_test)
        self.window = MainWindow(self, self.model)
        self.window.set_icon_name("equation-explainer")
        self.window.present()
        web.load()


def parse_args(argv: list[str]) -> tuple[Optional[SelfTestOptions], list[str]]:
    """Our own flags; everything else goes to GTK."""
    rest: list[str] = []
    out_dir = None
    keep_open = False
    prompt = None
    pdf = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--selftest" and i + 1 < len(argv):
            out_dir = Path(os.path.expanduser(argv[i + 1]))
            i += 2
            continue
        if a == "--selftest-keep-open":
            keep_open = True
        elif a == "--selftest-prompt" and i + 1 < len(argv):
            prompt = argv[i + 1]
            i += 2
            continue
        elif a == "--selftest-pdf" and i + 1 < len(argv):
            pdf = os.path.expanduser(argv[i + 1])
            i += 2
            continue
        elif a in ("--version", "-V"):
            print(f"Equation Explainer {__version__}")
            sys.exit(0)
        elif a in ("--help", "-h"):
            print("usage: equation-explainer [--selftest DIR [--selftest-keep-open] [--selftest-prompt TEXT] [--selftest-pdf FILE]]\n"
                  "Environment: EE_ENV_FILE, EE_DATA_DIR, EE_BOARDS_DIR, EE_RESOURCES, EE_DEBUG")
            sys.exit(0)
        else:
            rest.append(a)
        i += 1
    self_test = None
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        self_test = SelfTestOptions(out_dir, keep_open, prompt, pdf)
    return self_test, rest


def main(argv: Optional[list[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    GLib.set_prgname("equation-explainer")
    GLib.set_application_name("Equation Explainer")
    self_test, rest = parse_args(argv)
    app = EEApplication(self_test)
    return app.run([sys.argv[0], *rest])
