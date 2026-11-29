"""Start RoomPulse with 'python run.py'. Only the Python standard library is used."""

import argparse
import csv
import io
import json
import mimetypes
import shutil
import sqlite3
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from local_mqtt import LOOPBACK, LocalBroker
from pipeline import Pipeline
from storage import Store

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True


class Dashboard(BaseHTTPRequestHandler):
    server_version = "RoomPulse/1.0"

    def log_message(self, fmt, *args):
        # Polling is intentionally quiet. Actual server failures are still logged.
        if args and str(args[0])[:1] in ("4", "5"):
            super().log_message(fmt, *args)

    def local_host(self):
        port = self.server.server_address[1]
        host = self.headers.get("Host", "").lower()
        names = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            names.update(("127.0.0.1", "localhost"))
        return host in names

    def response_headers(self, status, size, mime, attachment=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if attachment:
            self.send_header("Content-Disposition", f'attachment; filename="{attachment}"')
        self.end_headers()

    def reply(self, status, data, mime):
        self.response_headers(status, len(data), mime)
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, status, value):
        self.reply(status, json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def export_csv(self):
        # Small downloads stay in memory. Larger snapshots spill to a temporary
        # file, so a slow download never ties up the telemetry database.
        with tempfile.SpooledTemporaryFile(max_size=1024 * 1024) as content:
            with io.TextIOWrapper(content, encoding="utf-8", newline="") as output:
                try:
                    writer = csv.writer(output)
                    writer.writerow(("id", "timestamp", "temperature", "humidity"))
                    for rows in self.server.store.export_batches():
                        writer.writerows(rows)
                    output.flush()
                    size = content.tell()
                    content.seek(0)
                except (OSError, sqlite3.Error):
                    return self.send_json(500, {"error": "Could not prepare the readings export"})
                self.response_headers(200, size, "text/csv; charset=utf-8", "roompulse-telemetry.csv")
                try:
                    shutil.copyfileobj(content, self.wfile, length=64 * 1024)
                except ConnectionError:
                    pass

    def do_GET(self):
        if not self.local_host():
            return self.send_json(403, {"error": "Use the local RoomPulse address"})
        path = urlsplit(self.path).path
        store = self.server.store
        if path == "/api/state":
            return self.send_json(200, store.snapshot())
        if path == "/api/export.csv":
            return self.export_csv()
        if path.startswith("/api/"):
            return self.send_json(404, {"error": "Unknown API route"})
        name = unquote(path[len("/static/"):] if path.startswith("/static/") else path.lstrip("/"))
        try:
            asset = (STATIC / (name or "index.html")).resolve()
            asset.relative_to(STATIC)
            content = asset.read_bytes() if asset.is_file() else None
        except (OSError, RuntimeError, ValueError):
            content = None
        if content is None:
            return self.send_json(404, {"error": "File not found"})
        mime = mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
        if asset.suffix == ".js":
            mime = "application/javascript"
        self.reply(200, content, mime)

    def do_POST(self):
        if not self.local_host():
            return self.send_json(403, {"error": "Use the local RoomPulse address"})
        origin = self.headers.get("Origin")
        if origin and origin.lower() != "http://" + self.headers["Host"].lower():
            return self.send_json(403, {"error": "Use the RoomPulse dashboard origin"})
        path = urlsplit(self.path).path
        if path not in ("/api/scenario", "/api/twin"):
            return self.send_json(404, {"error": "Unknown API route"})
        if self.headers.get_content_type() != "application/json":
            return self.send_json(415, {"error": "Use application/json"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 8192:
                raise ValueError("Request body must contain 1 to 8192 bytes")
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("Expected a JSON object")
            if path == "/api/scenario":
                self.server.store.set_scenario(body.get("scenario"))
            else:
                self.server.store.change_desired(body)
                self.server.pipeline.desired_changed.set()
        except (ValueError, RecursionError) as exc:
            return self.send_json(400, {"error": str(exc)})
        self.send_json(200, {"ok": True})


def port_number(value):
    port = int(value)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("Choose a port from 0 to 65535")
    return port


def main():
    parser = argparse.ArgumentParser(description="Run the RoomPulse virtual climate lab")
    parser.add_argument("--port", type=port_number, default=8765, help="local dashboard HTTP port")
    parser.add_argument("--mqtt-port", type=port_number, default=18883, help="local MQTT TCP port")
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "roompulse.sqlite3",
                        help="SQLite file; parent folders are created automatically")
    args = parser.parse_args()
    store = None
    broker = None
    http = None
    pipeline = None
    broker_worker = None
    try:
        # Claim both ports before starting workers or creating a database.
        broker = LocalBroker(args.mqtt_port)
        http = DashboardServer((LOOPBACK, args.port), Dashboard)
        args.db.parent.mkdir(parents=True, exist_ok=True)
        store = Store(args.db)
        broker_worker = threading.Thread(target=broker.serve_forever, daemon=True)
        broker_worker.start()
        pipeline = Pipeline(store, broker.server_address[1])
        http.store, http.pipeline = store, pipeline
        pipeline.start()
        print(f"RoomPulse dashboard: http://{LOOPBACK}:{http.server_port}", flush=True)
        print(f"MQTT broker: {LOOPBACK}:{broker.server_address[1]}  |  database: {args.db}", flush=True)
        print("Press Ctrl+C to stop.", flush=True)
        http.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping RoomPulse.", flush=True)
    except (OSError, sqlite3.Error) as exc:
        print(f"RoomPulse could not start: {exc}", file=sys.stderr)
        return 1
    finally:
        if http:
            http.server_close()
        if pipeline:
            pipeline.close()
        if broker:
            if broker_worker:
                broker.shutdown()
                broker.close_peers()
            broker.server_close()
        if store:
            store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
