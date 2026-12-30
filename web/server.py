"""Web server for O'Reilly Ingest."""

import json
import os
import queue
import re
import tempfile
import threading
import traceback
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from core import Kernel, create_default_kernel
from plugins import ChunkConfig
import config


class DownloaderHandler(SimpleHTTPRequestHandler):
    """HTTP request handler for the downloader web interface."""

    kernel: Kernel = None
    download_progress: dict = {}
    _progress_lock = threading.Lock()
    _cookie_lock = threading.Lock()
    _download_jobs: dict = {}
    _download_queue = queue.Queue()

    @classmethod
    def _set_progress(cls, data: dict):
        """Thread-safe progress replacement."""
        with cls._progress_lock:
            cls.download_progress = data

    @classmethod
    def _update_progress(cls, **kwargs):
        """Thread-safe progress update."""
        with cls._progress_lock:
            cls.download_progress.update(kwargs)

    def __init__(self, *args, **kwargs):
        self.static_dir = Path(__file__).parent / "static"
        super().__init__(*args, directory=str(self.static_dir), **kwargs)

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache, must-revalidate")
        super().end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/health":
            self._send_json({"status": "ok"})
        elif path == "/api/status":
            self._handle_status()
        elif path == "/api/search":
            params = parse_qs(parsed.query)
            query = params.get("q", params.get("query", [""]))[0]
            language = params.get("language", [""])[0] or None
            self._handle_search(query, language)
        elif match := re.match(r"/api/book/([^/]+)/chapters$", path):
            self._handle_chapters_list(match.group(1))
        elif match := re.match(r"/api/book/([^/]+)/translations$", path):
            self._handle_book_translations(match.group(1))
        elif match := re.match(r"/api/book/([^/]+)$", path):
            self._handle_book_info(match.group(1))
        elif path == "/api/progress":
            params = parse_qs(parsed.query)
            self._handle_progress(params.get("job_id", [None])[0])
        elif path == "/api/settings":
            self._handle_get_settings()
        elif path == "/api/formats":
            self._handle_formats()
        else:
            super().do_GET()

    def do_OPTIONS(self):
        """Answer CORS preflight so browser clients can POST cookies/JSON."""
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_POST(self):
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8")
        data = json.loads(body) if body else {}

        if self.path == "/api/download":
            self._handle_download(data)
        elif self.path == "/api/cookies":
            self._handle_cookies(data)
        elif self.path == "/api/cancel":
            self._handle_cancel(data)
        elif self.path == "/api/reveal":
            self._handle_reveal(data)
        elif self.path == "/api/settings/output-dir":
            self._handle_set_output_dir(data)
        else:
            self._send_json({"error": "Not found"}, 404)

    def _handle_status(self):
        auth = self.kernel["auth"]
        status = auth.get_status()
        self._send_json(status)

    def _handle_search(self, query: str, language: str | None = None):
        if not query:
            self._send_json({"results": []})
            return

        book = self.kernel["book"]
        try:
            results = book.search(query, language=language)
            self._send_json({"results": results})
        except Exception as e:
            # Search needs a fresh (non-expired) session JWT; downloads by
            # ISBN/URL keep working even when it expires.
            self._send_json({"error": str(e)}, 400)

    def _handle_book_translations(self, book_id: str):
        """Return candidate editions of this book in other languages."""
        book = self.kernel["book"]
        try:
            translations = book.find_translations(book_id)
            self._send_json({"translations": translations})
        except Exception as e:
            self._send_json({"error": str(e)}, 400)

    def _handle_book_info(self, book_id: str):
        book = self.kernel["book"]
        try:
            info = book.fetch(book_id)
            self._send_json(info)
        except Exception as e:
            self._send_json({"error": str(e)}, 400)

    def _handle_chapters_list(self, book_id: str):
        """Return list of chapters for chapter selection UI."""
        chapters_plugin = self.kernel["chapters"]
        try:
            chapters = chapters_plugin.fetch_list(book_id)
            result = {
                "chapters": [
                    {
                        "index": i,
                        "title": ch.get("title", f"Chapter {i + 1}"),
                        "pages": ch.get("virtual_pages"),
                        "minutes": ch.get("minutes_required"),
                    }
                    for i, ch in enumerate(chapters)
                ],
                "total": len(chapters),
            }
            self._send_json(result)
        except Exception as e:
            self._send_json({"error": str(e)}, 400)

    def _handle_progress(self, job_id: str | None = None):
        with self._progress_lock:
            if job_id:
                progress = self._download_jobs.get(job_id)
                if progress is None:
                    self._send_json({"error": "Download job not found"}, 404)
                    return
                self._send_json(dict(progress))
            else:
                self._send_json(dict(self.download_progress))

    def _handle_get_settings(self):
        """Return current settings."""
        self._send_json(
            {
                "output_dir": str(config.OUTPUT_DIR),
            }
        )

    def _handle_formats(self):
        """Return available output formats for discovery.

        This endpoint allows any client (web, CLI, etc.) to discover
        supported formats, aliases, and which formats support chapter selection.
        """
        from plugins.downloader import DownloaderPlugin
        self._send_json(DownloaderPlugin.get_formats_info())

    def _handle_set_output_dir(self, data: dict):
        """Handle output directory selection - browse or direct path."""
        system_plugin = self.kernel["system"]
        output_plugin = self.kernel["output"]

        if data.get("browse"):
            # Open native folder picker dialog
            initial_dir = config.OUTPUT_DIR
            selected = system_plugin.show_folder_picker(initial_dir)
            if selected:
                self._send_json({"success": True, "path": str(selected)})
            else:
                self._send_json({"cancelled": True})
            return

        path_str = data.get("path", "").strip()

        if not path_str:
            self._send_json({"error": "path required"}, 400)
            return

        success, message, path = output_plugin.validate_dir(path_str)
        if not success:
            self._send_json({"error": message}, 400)
            return

        self._send_json({"success": True, "path": str(path)})

    def _handle_cookies(self, data: dict):
        """Save cookies from user input."""
        if not isinstance(data, dict) or not data:
            self._send_json({"error": "Invalid cookie data"}, 400)
            return

        temporary_path = None
        try:
            config.COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)
            with self._cookie_lock:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=config.COOKIES_FILE.parent,
                    prefix=".cookies-",
                    suffix=".tmp",
                    delete=False,
                ) as cookie_file:
                    temporary_path = Path(cookie_file.name)
                    json.dump(data, cookie_file, indent=2)
                    cookie_file.flush()
                    os.fsync(cookie_file.fileno())

                temporary_path.replace(config.COOKIES_FILE)
                temporary_path = None
                self.kernel.http.reload_cookies()
            self._send_json({"success": True})
        except Exception as e:
            if temporary_path and temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError as cleanup_error:
                    print(f"[cookies] Could not remove temporary file: {cleanup_error}")
            self._send_json({"error": str(e)}, 500)

    def _handle_cancel(self, data: dict):
        """Request cancellation of a queued or active download."""
        job_id = data.get("job_id")
        with self._progress_lock:
            job = self._download_jobs.get(job_id) if job_id else None
            if job and job.get("status") not in ("completed", "error", "cancelled"):
                job["cancel_requested"] = True
                if job.get("status") == "queued":
                    job.update({"status": "cancelled", "message": "Download cancelled"})
                if self.download_progress.get("job_id") == job_id:
                    self.download_progress = dict(job)
                self._send_json({"success": True, "message": "Cancel requested"})
            elif not job_id:
                active_ids = [
                    queued_id
                    for queued_id, queued_job in self._download_jobs.items()
                    if queued_job.get("status") not in (
                        "queued", "completed", "error", "cancelled"
                    )
                ]
                if active_ids:
                    self._download_jobs[active_ids[-1]]["cancel_requested"] = True
                    self._send_json({"success": True, "message": "Cancel requested"})
                else:
                    self._send_json({"success": False, "message": "No active download"})
            else:
                self._send_json({"success": False, "message": "No active download"})

    def _handle_reveal(self, data: dict):
        """Open file manager and select the specified file."""
        path_str = data.get("path", "")
        if not path_str:
            self._send_json({"error": "path required"}, 400)
            return

        path = Path(path_str).resolve()

        if not path.exists():
            self._send_json({"error": "Path does not exist"}, 404)
            return

        system_plugin = self.kernel["system"]
        success = system_plugin.reveal_in_file_manager(path)

        if success:
            self._send_json({"success": True})
        else:
            self._send_json({"error": "Failed to reveal file"}, 500)

    def _handle_download(self, data: dict):
        """Start a book download."""
        book_id = data.get("book_id")
        output_format = data.get("format", "epub")
        print(f"[DEBUG] Received format from request: '{output_format}' (raw data: {data.get('format')})")
        selected_chapters = data.get("chapters")
        output_dir_str = data.get("output_dir")
        chunking_opts = data.get("chunking", {})
        skip_images = data.get("skip_images", False)

        if not book_id:
            self._send_json({"error": "book_id required"}, 400)
            return

        # Parse chunking config
        chunk_config = None
        if chunking_opts:
            chunk_size = chunking_opts.get("chunk_size", 4000)
            overlap = chunking_opts.get("overlap", 200)
            chunk_config = ChunkConfig(
                chunk_size=chunk_size,
                overlap=overlap,
                respect_boundaries=True,
            )

        # Validate output directory
        output_plugin = self.kernel["output"]
        if output_dir_str:
            success, message, output_dir = output_plugin.validate_dir(output_dir_str)
            if not success:
                self._send_json({"error": message}, 400)
                return
        else:
            output_dir = output_plugin.get_default_dir()

        # Parse formats using plugin (single source of truth)
        from plugins.downloader import DownloaderPlugin
        formats = DownloaderPlugin.parse_formats(output_format)
        job_id = uuid.uuid4().hex
        job = {
            "job_id": job_id,
            "status": "queued",
            "book_id": book_id,
            "percentage": 0,
            "message": "Waiting in download queue",
            "cancel_requested": False,
        }
        with self._progress_lock:
            self._download_jobs[job_id] = job
            self.download_progress = dict(job)
        self._download_queue.put(
            {
                "job_id": job_id,
                "book_id": book_id,
                "output_dir": output_dir,
                "formats": formats,
                "selected_chapters": selected_chapters,
                "skip_images": skip_images,
                "chunk_config": chunk_config,
            }
        )
        self._send_json({"status": "queued", "book_id": book_id, "job_id": job_id})

    @classmethod
    def _set_job_progress(cls, job_id: str, data: dict):
        with cls._progress_lock:
            job = cls._download_jobs[job_id]
            job.update(data)
            job["job_id"] = job_id
            cls.download_progress = dict(job)

    @classmethod
    def _is_cancel_requested(cls, job_id: str) -> bool:
        with cls._progress_lock:
            return cls._download_jobs[job_id]["cancel_requested"]

    @classmethod
    def _run_download_queue(cls):
        """Run one download at a time so all jobs safely share the cookie session."""
        while True:
            task = cls._download_queue.get()
            job_id = task["job_id"]
            try:
                with cls._progress_lock:
                    job = cls._download_jobs[job_id]
                    if job["status"] == "cancelled":
                        continue
                    job.update({"status": "starting", "message": "Starting download"})
                    cls.download_progress = dict(job)

                downloader = cls.kernel["downloader"]
                result = downloader.download(
                    book_id=task["book_id"],
                    output_dir=task["output_dir"],
                    formats=task["formats"],
                    selected_chapters=task["selected_chapters"],
                    skip_images=task["skip_images"],
                    chunk_config=task["chunk_config"],
                    progress_callback=lambda progress: cls._set_job_progress(
                        job_id,
                        {
                            "status": progress.status,
                            "book_id": progress.book_id,
                            "percentage": progress.percentage,
                            "message": progress.message,
                            "eta_seconds": progress.eta_seconds,
                            "current_chapter": progress.current_chapter,
                            "total_chapters": progress.total_chapters,
                            "chapter_title": progress.chapter_title,
                        },
                    ),
                    cancel_check=lambda: cls._is_cancel_requested(job_id),
                )
                cls._set_job_progress(
                    job_id,
                    {
                        "status": "completed",
                        "book_id": result.book_id,
                        "title": result.title,
                        "percentage": 100,
                        **result.files,
                    },
                )
            except Exception as error:
                traceback.print_exc()
                error_msg = str(error)
                status = "cancelled" if "cancelled" in error_msg.lower() else "error"
                cls._set_job_progress(job_id, {"status": status, "error": error_msg})
            finally:
                cls._download_queue.task_done()

    def _send_json(self, data: dict, status: int = 200):
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            self.log_message("%s", "Client disconnected before response was sent")

    def log_message(self, format, *args):
        print(f"[HTTP] {args[0]}")


def create_server(host: str = "localhost", port: int = 8000) -> ThreadingHTTPServer:
    """Create and configure the HTTP server.

    Uses a threading server so a single slow or stalled client (or a long
    download) cannot block status/progress/cookie requests.
    """
    kernel = create_default_kernel()
    DownloaderHandler.kernel = kernel
    DownloaderHandler._download_jobs = {}
    DownloaderHandler._download_queue = queue.Queue()
    DownloaderHandler.download_progress = {}
    threading.Thread(
        target=DownloaderHandler._run_download_queue,
        daemon=True,
        name="download-queue",
    ).start()

    server = ThreadingHTTPServer((host, port), DownloaderHandler)
    return server


def run_server(host: str = "localhost", port: int = 8000):
    """Start the HTTP server."""
    server = create_server(host, port)
    print(f"Server running at http://{host}:{port}")
    server.serve_forever()
