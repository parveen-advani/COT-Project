"""Exercise the live RoomPulse demo using its HTTP API and a disposable database.

Run this file with the same Python interpreter you use for run.py. A running
dashboard can stay open because the test starts its own copy on separate ports.
"""
import csv
import io
import json
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from storage import DEVICE, Store


PROJECT = Path(__file__).resolve().parent


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def pass_check(label, detail):
    print(f"PASS  {label}: {detail}", flush=True)


def select_ports():
    # Hold the first socket until the second one has a distinct free port.
    with socket.socket() as http, socket.socket() as mqtt:
        http.bind(("127.0.0.1", 0))
        mqtt.bind(("127.0.0.1", 0))
        return http.getsockname()[1], mqtt.getsockname()[1]


class DemoClient:
    def __init__(self, port, process):
        self.base = f"http://127.0.0.1:{port}"
        self.process = process

    def fetch(self, path, payload=None):
        body = json.dumps(payload).encode() if payload is not None else None
        request = Request(self.base + path, data=body)
        if body is not None:
            request.add_header("Content-Type", "application/json")
        with urlopen(request, timeout=3) as response:
            return response.read().decode("utf-8")

    def post(self, path, payload):
        result = json.loads(self.fetch(path, payload))
        require(result.get("ok") is True, f"{path} was not accepted: {result}")

    def scenario(self, name):
        self.post("/api/scenario", {"scenario": name})

    def wait(self, description, predicate, timeout=18):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            require(self.process.poll() is None, "The test server exited unexpectedly.")
            try:
                state = json.loads(self.fetch("/api/state"))
            except HTTPError:
                raise
            except (ConnectionError, URLError):
                time.sleep(0.15)
                continue
            if predicate(state):
                return state
            time.sleep(0.15)
        raise RuntimeError(f"Timed out waiting for {description}.")

    def rows(self):
        return list(csv.DictReader(io.StringIO(self.fetch("/api/export.csv"))))


@contextmanager
def server(directory):
    http_port, mqtt_port = select_ports()
    log_path = directory / "server.log"
    command = [
        sys.executable, "-u", str(PROJECT / "run.py"),
        "--port", str(http_port), "--mqtt-port", str(mqtt_port),
        "--db", str(directory / "roompulse.sqlite3"),
    ]
    with log_path.open("w+", encoding="utf-8") as log:
        process = subprocess.Popen(command, cwd=PROJECT, stdout=log, stderr=subprocess.STDOUT)
        try:
            yield DemoClient(http_port, process)
        except Exception:
            log.flush()
            log.seek(0)
            detail = log.read().strip()
            if detail:
                print("Test server output:\n" + detail[-4000:], file=sys.stderr)
            raise
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def alerts(state, kind, status):
    return [a for a in state["alerts"] if a["kind"] == kind and a["status"] == status]


def check_incident_backlog(directory):
    with closing(Store(directory / "incident-history.sqlite3")) as store:
        store.report(store.desired())
        sample = {"device_id": DEVICE, "temperature": 35, "humidity": 48}
        store.record(sample)
        heat_id = store.snapshot()["alerts"][0]["id"]

        # Keep the room hot while humidity crosses its limit 65 separate times.
        humidity_ids = []
        for _ in range(65):
            store.record(dict(sample, humidity=82))
            humidity_ids.append(alerts(store.snapshot(), "humidity", "open")[0]["id"])
            store.record(sample)
        state = store.snapshot()
        incidents = state["alerts"]
        require(state["stats"]["open_alerts"] == 1 and incidents[0]["id"] == heat_id
                and incidents[0]["status"] == "open", "The active heat incident fell out of the log")
        resolved_ids = [alert["id"] for alert in alerts(state, "humidity", "resolved")]
        require(resolved_ids == humidity_ids[-60:][::-1] and len(incidents) == 61,
                "Expected the active incident followed by the 60 most recent recoveries")
        pass_check("Incident history", "the active heat event stayed visible after 65 humidity recoveries")


def check_environment_alarm(client, kind, field, limit_key):
    client.scenario(kind)
    opened = client.wait(f"{kind} alert", lambda s: alerts(s, kind, "open"))
    latest = opened["latest"]
    limit = opened["twin"]["desired"][limit_key]
    require(latest[field] > limit, f"{field} should exceed the {limit} demo limit")
    alert_id = alerts(opened, kind, "open")[0]["id"]
    count = opened["stats"]["samples"]
    steady = client.wait("two additional samples", lambda s: s["stats"]["samples"] >= count + 2)
    require([a["id"] for a in alerts(steady, kind, "open")] == [alert_id],
            f"Repeated {kind} samples should leave exactly one open event")
    client.scenario("normal")
    closed = client.wait(f"{kind} recovery", lambda s: any(
        a["id"] == alert_id and a["closed_at"] for a in alerts(s, kind, "resolved")
    ))
    require(not alerts(closed, kind, "open"), f"{kind} still has an open alert")
    unit = " C" if field == "temperature" else "% RH"
    pass_check(kind.title() + " event", f"{latest[field]}{unit} exceeded {limit}{unit}; "
               f"event {alert_id} stayed single for two more samples and then resolved")
    return alert_id


def exercise(directory):
    with server(directory) as client:
        online = client.wait("initial telemetry and twin acknowledgement", lambda s:
                             s["device"]["online"] and s["latest"] and
                             s["twin"]["desired"] == s["twin"]["reported"])
        require(online["scenario"] == "normal", "Expected Normal at first launch")
        require(online["stats"]["open_alerts"] == 0, "Normal startup raised an alert")
        require(online["history"][-1]["id"] == online["latest"]["id"], "History and latest disagree")
        first = online["latest"]
        pass_check("Normal telemetry", f"{online['device']['id']} sample {first['id']}, "
                   f"{first['temperature']} C, {first['humidity']}% RH")

        heat_id = check_environment_alarm(client, "heat", "temperature", "temperature_limit")
        humid_id = check_environment_alarm(client, "humidity", "humidity", "humidity_limit")

        client.scenario("offline")
        silent = client.wait("stale node and offline event", lambda s:
                             not s["device"]["online"] and alerts(s, "offline", "open"),
                             timeout=max(18, online["stale_seconds"] + 10))
        sample_count = silent["stats"]["samples"]
        time.sleep(silent["interval_seconds"] + 0.3)
        still = client.wait("offline state", lambda s: not s["device"]["online"])
        require(still["stats"]["samples"] == sample_count, "Rows appeared while the node was offline")
        require(still["latest"] == silent["latest"], "Latest reading changed during outage")
        require(len(alerts(still, "offline", "open")) == 1, "Expected one offline event")
        offline_id = alerts(still, "offline", "open")[0]["id"]
        pass_check("Offline event", f"event {offline_id} open after stale timeout "
                   f"({silent['stale_seconds']} s); row count held at {sample_count}")

        prior = still["twin"]["reported"]
        target = {"temperature_limit": 34, "humidity_limit": 74}
        client.post("/api/twin", target)
        pending = client.wait("new desired configuration", lambda s:
                              all(s["twin"]["desired"][key] == val for key, val in target.items()))
        desired = pending["twin"]["desired"]
        require(desired["version"] > prior["version"], "Desired version did not advance")
        require(pending["twin"]["reported"] == prior, "Offline device acknowledged an update")
        pass_check("Offline twin update", f"desired v{desired['version']} at 34 C / 74% RH, "
                   f"reported remained v{prior['version']}")

        client.scenario("normal")
        recovered = client.wait("reconnection, resolved event and twin acknowledgement", lambda s:
                                s["device"]["online"] and s["stats"]["samples"] > sample_count and
                                s["twin"]["reported"] == desired and
                                any(a["id"] == offline_id and a["closed_at"]
                                    for a in alerts(s, "offline", "resolved")))
        require(recovered["stats"]["open_alerts"] == 0, "An alert remains open after recovery")
        pass_check("Reconnection", f"telemetry resumed and device acknowledged v{desired['version']}")

        rows = client.rows()
        ids = {int(row["id"]) for row in rows}
        require(len(ids) == len(rows), "Duplicate sample IDs in export")
        require(len(rows) >= recovered["stats"]["samples"], "Export omitted samples")
        row = next(r for r in rows if int(r["id"]) == first["id"])
        require(row["timestamp"] == first["timestamp"] and
                float(row["temperature"]) == first["temperature"] and
                float(row["humidity"]) == first["humidity"], "Export values differ from live telemetry")
        pass_check("CSV export", f"{len(rows)} distinct rows; first row matched the live API")

    with server(directory) as client:
        restarted = client.wait("restart and twin acknowledgement", lambda s:
                                s["device"]["online"] and s["twin"]["reported"] == desired)
        require(restarted["twin"]["desired"] == desired, "Restart lost saved limits")
        require(ids.issubset({int(r["id"]) for r in client.rows()}), "Restart lost recorded samples")
        closed_ids = {a["id"] for a in restarted["alerts"] if a["status"] == "resolved"}
        require({heat_id, humid_id, offline_id}.issubset(closed_ids), "Restart lost the event log")
        pass_check("Persistence", f"after restart, {len(ids)} original sample IDs, "
                   f"three resolved events and configuration v{desired['version']} were available")

        client.post("/api/twin", {"temperature_limit": 40, "humidity_limit": 74})
        client.wait("higher temperature limit acknowledgement", lambda s:
                    s["twin"]["reported"] and s["twin"]["reported"]["temperature_limit"] == 40)
        client.scenario("heat")
        warm = client.wait("heat challenge below revised limit", lambda s:
                           s["latest"] and s["latest"]["temperature"] > 30)
        second = client.wait("a second warm sample", lambda s:
                             s["stats"]["samples"] > warm["stats"]["samples"])
        require(30 < second["latest"]["temperature"] < 40, "Expected a reading between both limits")
        require(not alerts(second, "heat", "open"), "Alarm rule used the old temperature limit")
        pass_check("Revised alert rule", f"{second['latest']['temperature']} C stayed below the "
                   "acknowledged 40 C limit; no heat event opened")


def main():
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="roompulse-verify-") as path:
        check_incident_backlog(Path(path))
        exercise(Path(path))
    print(f"All demo checks passed in {time.monotonic() - started:.1f} seconds.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError, StopIteration) as error:
        print(f"FAIL  {error}", file=sys.stderr)
        sys.exit(1)
