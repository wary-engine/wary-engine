"""Chromium (Chrome, Edge, Brave) Native Messaging host for autonomous Wary Chat Export.

Spawned by the browser when the Wary Chat Export Bridge MV3 extension connects to
the "dev.wary.chat_export" native messaging host.

Security invariants:
- Never reads or requests browser cookies or session tokens; only exported files
  and status summaries cross the stdio boundary.
- Listens strictly on 127.0.0.1 (ephemeral port), rejects any request carrying an
  Origin header, and requires a per-process 256-bit Bearer token stored in a
  user-local bridge descriptor file.
- Validates every output filename as a single leaf name inside the registered job
  destination directory, verifies SHA-256 + byte length against the browser's
  digest, and publishes files atomically via os.replace().
"""
from __future__ import annotations

import atexit
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import struct
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath
from typing import Any, BinaryIO

HOST_NAME = "dev.wary.chat_export"
HOST_VERSION = "1.0.0"
MAX_NATIVE_OUT_BYTES = 950_000  # Chrome Native Messaging host->extension cap is 1 MiB.


def default_state_dir() -> Path:
    env_dir = (os.environ.get("WARY_CHAT_EXPORT_STATE_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "wary-chat-export"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "wary-chat-export"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
    return base / "wary-chat-export"


def sanitize_leaf_filename(filename: Any) -> str:
    if not isinstance(filename, str) or not filename:
        raise ValueError("filename must be a non-empty string")
    if "\x00" in filename or "/" in filename or "\\" in filename or ":" in filename:
        raise ValueError(f"invalid filename characters: {filename!r}")
    if PureWindowsPath(filename).name != filename or filename in (".", ".."):
        raise ValueError(f"filename must be a plain leaf name: {filename!r}")
    if filename.startswith("."):
        raise ValueError(f"hidden/dot filename refused: {filename!r}")
    return filename


def _win_fs_path(path: Path) -> str:
    """Return an OS path string safe past Windows MAX_PATH (260 chars)."""
    s = str(path.resolve() if not path.is_absolute() else path)
    if sys.platform == "win32" and len(s) >= 248 and not s.startswith("\\\\?\\"):
        if s.startswith("\\\\"):
            return "\\\\?\\UNC\\" + s[2:]
        return "\\\\?\\" + s
    return s


def atomic_replace(src: Path, dst: Path, tries: int = 10) -> None:
    src_s = _win_fs_path(src)
    dst_s = _win_fs_path(dst)
    for i in range(tries):
        try:
            os.replace(src_s, dst_s)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.5)


def write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    data = json.dumps(payload, indent=2).encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    mode = 0o600
    fd = os.open(str(tmp), flags, mode)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    if sys.platform != "win32":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    atomic_replace(tmp, path)


def read_native_frame(stream: BinaryIO) -> dict[str, Any] | None:
    raw_len = stream.read(4)
    if not raw_len:
        return None
    if len(raw_len) < 4:
        raise EOFError("truncated native messaging length header")
    (length,) = struct.unpack("<I", raw_len)
    if length == 0:
        return {}
    if length > 64 * 1024 * 1024:
        raise ValueError(f"native messaging payload too large: {length}")
    buf = bytearray()
    while len(buf) < length:
        chunk = stream.read(length - len(buf))
        if not chunk:
            raise EOFError("truncated native messaging payload")
        buf.extend(chunk)
    return json.loads(buf.decode("utf-8"))


def write_native_frame(stream: BinaryIO, payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_NATIVE_OUT_BYTES:
        raise ValueError(f"outbound native message exceeds limit ({len(encoded)} bytes)")
    stream.write(struct.pack("<I", len(encoded)))
    stream.write(encoded)
    stream.flush()


def _detect_ancestor_browser() -> str | None:
    """Best-effort parent/ancestor process-name fallback for MV3 service workers (e.g. Brave)."""
    try:
        import psutil

        proc = psutil.Process(os.getpid())
        for ancestor in proc.parents()[:5]:
            name = (ancestor.name() or "").lower()
            if "brave" in name:
                return "brave"
            if "msedge" in name or "edge" in name:
                return "edge"
            if "chromium" in name:
                return "chromium"
            if "chrome" in name:
                return "chrome"
    except Exception:
        pass
    return None


def detect_browser_name(
    user_agent: str,
    *,
    browser_hint: str | None = None,
    browser_brands: list[str] | None = None,
    ancestor_browser: str | None = None,
) -> str:
    hint = (browser_hint or "").strip().lower()
    if hint in {"brave", "edge", "chrome", "chromium"}:
        return hint
    brands = [str(b).lower() for b in (browser_brands or []) if b]
    if any("brave" in b for b in brands):
        return "brave"
    if any("edge" in b for b in brands):
        return "edge"
    if ancestor_browser in {"brave", "edge", "chrome", "chromium"}:
        return ancestor_browser
    ua = user_agent or ""
    if "Edg/" in ua or "Edge/" in ua:
        return "edge"
    if "Brave" in ua:
        return "brave"
    if "Chrome/" in ua:
        return "chrome"
    return "chromium"


class BridgeHost:
    def __init__(
        self,
        in_stream: BinaryIO,
        out_stream: BinaryIO,
        *,
        state_dir: Path | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.in_stream = in_stream
        self.out_stream = out_stream
        self.state_dir = (state_dir or default_state_dir()).resolve()
        self.bridges_dir = self.state_dir / "bridges"
        self.token = secrets.token_hex(32)
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.logger = logger or logging.getLogger("wary.chat_export.bridge")

        self.write_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.stop_event = threading.Event()

        self.extension_id: str | None = None
        self.extension_version: str | None = None
        self.incognito_allowed: bool | None = None
        self.browser: str = "chromium"
        self.connected: bool = False

        self.pending_rpcs: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.transfers: dict[str, dict[str, Any]] = {}

        self.server: ThreadingHTTPServer | None = None
        self.port: int = 0
        self.descriptor_path: Path | None = None

    def send_native(self, msg: dict[str, Any]) -> None:
        with self.write_lock:
            write_native_frame(self.out_stream, msg)

    def register_job(self, job_id: str, dest_dir: Path) -> None:
        resolved = dest_dir.resolve()
        if resolved.exists() and resolved.is_symlink():
            raise ValueError("job destination must not be a symlink")
        resolved.mkdir(parents=True, exist_ok=True)
        with self.state_lock:
            self.jobs[job_id] = {
                "job_id": job_id,
                "dest_dir": resolved,
                "files_written": [],
                "bytes_written": 0,
                "last_progress": None,
                "done": False,
                "done_payload": None,
                "tab_closed": False,
                "error": None,
                "updated_at": time.time(),
            }

    def get_job_snapshot(self, job_id: str) -> dict[str, Any] | None:
        with self.state_lock:
            job = self.jobs.get(job_id)
            if not job:
                return None
            return {
                "job_id": job["job_id"],
                "dest_dir": str(job["dest_dir"]),
                "files_written_count": len(job["files_written"]),
                "files_written": list(job["files_written"]),
                "bytes_written": job["bytes_written"],
                "last_progress": job["last_progress"],
                "done": job["done"],
                "done_payload": job["done_payload"],
                "tab_closed": job["tab_closed"],
                "error": job["error"],
                "updated_at": job["updated_at"],
            }

    def rpc(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 120.0) -> dict[str, Any]:
        params = dict(params or {})
        dest_dir_raw = params.pop("dest_dir", None)
        job_id = params.get("job_id")
        if dest_dir_raw:
            if not job_id:
                job_id = uuid.uuid4().hex
                params["job_id"] = job_id
            self.register_job(job_id, Path(dest_dir_raw))

        req_id = uuid.uuid4().hex
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self.state_lock:
            self.pending_rpcs[req_id] = (ev, box)

        try:
            self.send_native({"type": "rpc", "req_id": req_id, "method": method, "params": params})
        except Exception as exc:
            with self.state_lock:
                self.pending_rpcs.pop(req_id, None)
            raise RuntimeError(f"failed sending rpc to extension: {exc}") from exc

        if not ev.wait(timeout):
            with self.state_lock:
                self.pending_rpcs.pop(req_id, None)
            raise TimeoutError(f"extension rpc timed out after {timeout:.0f}s ({method})")

        if not box.get("ok"):
            raise RuntimeError(box.get("error") or f"extension rpc failed ({method})")
        return {"ok": True, "job_id": job_id, "result": box.get("result")}

    def _cleanup_transfer(self, transfer_id: str) -> None:
        tx = self.transfers.pop(transfer_id, None)
        if not tx:
            return
        fh = tx.get("fh")
        if fh:
            try:
                fh.close()
            except OSError:
                pass
        part = tx.get("part_path")
        if part and part.exists():
            try:
                part.unlink()
            except OSError:
                pass

    def _handle_file_chunk(self, msg: dict[str, Any]) -> None:
        job_id = msg.get("job_id")
        transfer_id = msg.get("transfer_id")
        chunk_index = msg.get("chunk_index")
        total_chunks = msg.get("total_chunks")

        def ack(ok: bool, error: str | None = None) -> None:
            self.send_native({
                "type": "file_ack",
                "job_id": job_id,
                "transfer_id": transfer_id,
                "chunk_index": chunk_index,
                "ok": ok,
                "error": error,
            })

        try:
            with self.state_lock:
                job = self.jobs.get(job_id) if isinstance(job_id, str) else None
            if not job:
                raise ValueError(f"unregistered job_id: {job_id!r}")
            if not isinstance(transfer_id, str) or not transfer_id:
                raise ValueError("missing transfer_id")
            if not isinstance(chunk_index, int) or not isinstance(total_chunks, int) or total_chunks < 1 or chunk_index < 0 or chunk_index >= total_chunks:
                raise ValueError(f"invalid chunk indices: {chunk_index}/{total_chunks}")

            filename = sanitize_leaf_filename(msg.get("filename"))
            dest_dir: Path = job["dest_dir"]
            target = (dest_dir / filename).resolve()
            if target.parent != dest_dir or (target.exists() and target.is_symlink()):
                raise ValueError(f"refused target path: {filename!r}")

            raw = base64.b64decode(msg.get("b64") or "", validate=True)

            if chunk_index == 0:
                if transfer_id in self.transfers:
                    self._cleanup_transfer(transfer_id)
                safe_tx = "".join(c for c in transfer_id if c.isalnum() or c in "-_")[:48]
                part_path = dest_dir / f".tx-{safe_tx}.part"
                fh = open(_win_fs_path(part_path), "wb")
                self.transfers[transfer_id] = {
                    "job_id": job_id,
                    "filename": filename,
                    "target": target,
                    "part_path": part_path,
                    "fh": fh,
                    "hasher": hashlib.sha256(),
                    "written": 0,
                    "expected_index": 0,
                    "total_chunks": total_chunks,
                    "expected_size": msg.get("size"),
                    "expected_sha256": msg.get("sha256"),
                }

            tx = self.transfers.get(transfer_id)
            if not tx:
                raise ValueError(f"missing transfer state for {transfer_id!r} chunk {chunk_index}")
            if tx["expected_index"] != chunk_index:
                raise ValueError(f"out-of-order chunk {chunk_index}, expected {tx['expected_index']}")

            tx["fh"].write(raw)
            tx["hasher"].update(raw)
            tx["written"] += len(raw)
            tx["expected_index"] += 1

            if chunk_index == tx["total_chunks"] - 1:
                tx["fh"].flush()
                tx["fh"].close()
                tx["fh"] = None

                expected_size = tx["expected_size"]
                if isinstance(expected_size, int) and tx["written"] != expected_size:
                    raise ValueError(f"size mismatch for {filename}: got {tx['written']} expected {expected_size}")
                actual_sha = tx["hasher"].hexdigest()
                expected_sha = tx["expected_sha256"]
                if isinstance(expected_sha, str) and expected_sha and actual_sha != expected_sha.lower():
                    raise ValueError(f"sha256 mismatch for {filename}: got {actual_sha} expected {expected_sha}")

                atomic_replace(tx["part_path"], tx["target"])
                self.transfers.pop(transfer_id, None)
                with self.state_lock:
                    job["files_written"].append(filename)
                    job["bytes_written"] += tx["written"]
                    job["updated_at"] = time.time()

            ack(True)
        except Exception as exc:
            if isinstance(transfer_id, str):
                self._cleanup_transfer(transfer_id)
            self.logger.exception("file_chunk error")
            ack(False, str(exc))

    def _handle_native_message(self, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "hello":
            with self.state_lock:
                self.extension_id = msg.get("extension_id")
                self.extension_version = msg.get("version")
                raw_incognito = msg.get("incognito_allowed")
                self.incognito_allowed = raw_incognito if isinstance(raw_incognito, bool) else None
                self.browser = detect_browser_name(
                    str(msg.get("user_agent") or ""),
                    browser_hint=msg.get("browser_hint") if isinstance(msg.get("browser_hint"), str) else None,
                    browser_brands=msg.get("browser_brands") if isinstance(msg.get("browser_brands"), list) else None,
                    ancestor_browser=_detect_ancestor_browser(),
                )
                self.connected = True
            self._write_descriptor()
            return

        if mtype == "rpc_response":
            req_id = msg.get("req_id")
            with self.state_lock:
                waiter = self.pending_rpcs.pop(req_id, None)
            if waiter:
                ev, box = waiter
                box["ok"] = bool(msg.get("ok"))
                box["result"] = msg.get("result")
                box["error"] = msg.get("error")
                ev.set()
            return

        if mtype == "file_chunk":
            self._handle_file_chunk(msg)
            return

        if mtype == "progress":
            job_id = msg.get("job_id")
            with self.state_lock:
                job = self.jobs.get(job_id) if isinstance(job_id, str) else None
                if job:
                    job["last_progress"] = msg.get("status")
                    job["updated_at"] = time.time()
            return

        if mtype == "bulk_done":
            job_id = msg.get("job_id")
            with self.state_lock:
                job = self.jobs.get(job_id) if isinstance(job_id, str) else None
                if job:
                    job["done"] = True
                    job["done_payload"] = msg.get("payload")
                    job["updated_at"] = time.time()
            return

        if mtype == "job_tab_closed":
            job_id = msg.get("job_id")
            with self.state_lock:
                job = self.jobs.get(job_id) if isinstance(job_id, str) else None
                if job and not job["done"]:
                    job["tab_closed"] = True
                    job["error"] = "target browser tab was closed before export finished"
                    job["done"] = True
                    job["updated_at"] = time.time()
            return

    def _write_descriptor(self) -> None:
        if not self.port:
            return
        self.bridges_dir.mkdir(parents=True, exist_ok=True)
        path = self.bridges_dir / f"bridge-{os.getpid()}.json"
        with self.state_lock:
            payload = {
                "pid": os.getpid(),
                "host": "127.0.0.1",
                "port": self.port,
                "token": self.token,
                "browser": self.browser,
                "extension_id": self.extension_id,
                "extension_version": self.extension_version,
                "incognito_allowed": self.incognito_allowed,
                "host_version": HOST_VERSION,
                "started_at": self.started_at,
                "connected": self.connected,
            }
        write_private_json(path, payload)
        self.descriptor_path = path

    def _remove_descriptor(self) -> None:
        p = self.descriptor_path
        if p and p.exists():
            try:
                p.unlink()
            except OSError:
                pass
        self.descriptor_path = None

    def _build_http_server(self) -> ThreadingHTTPServer:
        host_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                host_ref.logger.debug("http: " + fmt, *args)

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _authorized(self) -> bool:
                if self.headers.get("Origin") is not None:
                    self._send_json(403, {"ok": False, "error": "browser cross-origin requests refused"})
                    return False
                auth = self.headers.get("Authorization") or ""
                if not auth.startswith("Bearer "):
                    self._send_json(401, {"ok": False, "error": "missing bearer token"})
                    return False
                supplied = auth[7:].strip()
                if not hmac.compare_digest(supplied, host_ref.token):
                    self._send_json(401, {"ok": False, "error": "invalid bearer token"})
                    return False
                return True

            def do_GET(self) -> None:
                if not self._authorized():
                    return
                if self.path == "/health":
                    with host_ref.state_lock:
                        info = {
                            "ok": True,
                            "pid": os.getpid(),
                            "browser": host_ref.browser,
                            "extension_id": host_ref.extension_id,
                            "extension_version": host_ref.extension_version,
                            "incognito_allowed": host_ref.incognito_allowed,
                            "host_version": HOST_VERSION,
                            "connected": host_ref.connected,
                            "active_jobs": [jid for jid, j in host_ref.jobs.items() if not j["done"]],
                        }
                    self._send_json(200, info)
                    return

                if self.path.startswith("/job/"):
                    job_id = self.path[len("/job/"):].split("?", 1)[0]
                    snap = host_ref.get_job_snapshot(job_id)
                    if snap is None:
                        self._send_json(404, {"ok": False, "error": f"unknown job: {job_id}"})
                        return
                    self._send_json(200, {"ok": True, "job": snap})
                    return

                self._send_json(404, {"ok": False, "error": "not found"})

            def do_POST(self) -> None:
                if not self._authorized():
                    return
                if self.path != "/rpc":
                    self._send_json(404, {"ok": False, "error": "not found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                    if length <= 0 or length > 8 * 1024 * 1024:
                        raise ValueError("invalid request body length")
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    method = body.get("method")
                    params = body.get("params") or {}
                    timeout = float(body.get("timeout", 120.0))
                    if not isinstance(method, str) or not method:
                        raise ValueError("missing rpc method")
                    res = host_ref.rpc(method, params, timeout=timeout)
                    self._send_json(200, res)
                except TimeoutError as exc:
                    self._send_json(504, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})

        class ReusableServer(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = False

        return ReusableServer(("127.0.0.1", 0), Handler)

    def start(self) -> None:
        self.server = self._build_http_server()
        self.port = int(self.server.server_address[1])
        self._write_descriptor()
        threading.Thread(target=self.server.serve_forever, name="bridge-http", daemon=True).start()

    def serve_stdio_forever(self) -> None:
        try:
            while not self.stop_event.is_set():
                msg = read_native_frame(self.in_stream)
                if msg is None:
                    break
                if msg:
                    self._handle_native_message(msg)
        except EOFError:
            pass
        except Exception:
            self.logger.exception("fatal error in native stdio loop")
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self.stop_event.set()
        for transfer_id in list(self.transfers):
            self._cleanup_transfer(transfer_id)
        with self.state_lock:
            for ev, box in self.pending_rpcs.values():
                box["ok"] = False
                box["error"] = "bridge host shutting down"
                ev.set()
            self.pending_rpcs.clear()
        with self.state_lock:
            srv = self.server
            self.server = None
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except OSError:
                pass
        self._remove_descriptor()


def _configure_binary_stdio() -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.setmode(sys.stdin.buffer.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.buffer.fileno(), os.O_BINARY)


def _parse_state_dir(argv: list[str]) -> Path:
    for idx, arg in enumerate(argv):
        if arg == "--state-dir" and idx + 1 < len(argv):
            return Path(argv[idx + 1]).resolve()
        if arg.startswith("--state-dir="):
            return Path(arg.split("=", 1)[1]).resolve()
    return default_state_dir()


def main(argv: list[str] | None = None) -> int:
    state_dir = _parse_state_dir(sys.argv[1:] if argv is None else argv)
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / "bridge_host.log"
    logging.basicConfig(
        filename=str(log_path),
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [pid=%(process)d] %(message)s",
    )
    logger = logging.getLogger("wary.chat_export.bridge")
    _configure_binary_stdio()

    host = BridgeHost(sys.stdin.buffer, sys.stdout.buffer, state_dir=state_dir, logger=logger)
    atexit.register(host.shutdown)
    host.start()
    logger.info("bridge host started on 127.0.0.1:%d", host.port)
    host.serve_stdio_forever()
    logger.info("bridge host exited cleanly")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
