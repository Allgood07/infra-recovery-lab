#!/usr/bin/env python3
"""Local-only pilot: distinguish an intended Valkey RDB from a valid stale one."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid


# Same pinned image as main.tf; do not pull or remove images during a run.
IMAGE = "valkey/valkey:8.1.6-alpine@sha256:1cb6b20b70d927560cc4cc5397b5f045e74aa603ff7696274778880bb6fadc75"
RDB = "pilot.rdb"
KEY = "pilot:main"
AFTER = "after-backup"


class PilotError(Exception):
    pass


class ValueMismatch(PilotError):
    def __init__(self, expected, actual):
        self.expected = expected
        self.actual = actual
        super().__init__(f"VALUE_MISMATCH: expected {expected!r}, got {actual!r}")


def require(condition, message):
    if not condition:
        raise PilotError(message)


class Pilot:
    def __init__(self, context):
        self.context = context
        self.run = f"valkey-rdb-{uuid.uuid4().hex[:16]}"
        self.label = f"infra-recovery-lab.backup-pilot={self.run}"
        self.client = f"{self.run}-client"
        self.env = {k: v for k, v in os.environ.items() if k not in {"DOCKER_HOST", "DOCKER_CONTEXT"}}

    def docker(self, *args, data=None, timeout=20):
        try:
            proc = subprocess.run(
                ["docker", "--context", self.context, *args], input=data or b"",
                capture_output=True, timeout=timeout, env=self.env, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PilotError(f"docker {' '.join(args)}: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr + proc.stdout).decode(errors="replace").strip()
            raise PilotError(f"docker {' '.join(args)} exited {proc.returncode}: {detail}")
        # `docker logs` may relay both streams from the server.
        output = proc.stdout + proc.stderr if args[0] == "logs" else proc.stdout
        return output.decode()

    def preflight(self):
        endpoint = self.docker("context", "inspect", self.context, "--format", "{{.Endpoints.docker.Host}}").strip()
        require(endpoint.startswith("unix:///"), f"a local Unix-socket context is required, got {endpoint!r}")
        engine = self.docker("version", "--format", "{{.Server.Version}}").strip()
        image_id = self.docker("image", "inspect", IMAGE, "--format", "{{.Id}}").strip()
        print(f"Run {self.run}: context={self.context} endpoint={endpoint} Engine={engine} image={image_id}")

    def volume(self, suffix):
        name = f"{self.run}-{suffix}"
        self.docker("volume", "create", "--label", self.label, name)
        labels = json.loads(self.docker("volume", "inspect", name))[0]["Labels"] or {}
        key, value = self.label.split("=", 1)
        require(labels.get(key) == value, f"volume {name} is not owned by this run")
        return name

    @staticmethod
    def mount(volume):
        return f"type=volume,source={volume},target=/data,volume-nocopy"

    def start_server(self, suffix, volume, *, aof):
        name = f"{self.run}-{suffix}"
        self.docker(
            "run", "-d", "--pull=never", "--name", name, "--label", self.label,
            "--network", self.run, "--mount", self.mount(volume), "--log-driver", "local", IMAGE,
            "valkey-server", "--dir", "/data", "--dbfilename", RDB, "--save", "",
            "--protected-mode", "no", "--appendonly", "yes" if aof else "no",
            "--appendfsync", "always", "--appenddirname", "appendonlydir", "--appendfilename", "appendonly.aof",
        )
        mounts = json.loads(self.docker("inspect", "--format", "{{json .Mounts}}", name))
        actual = [(m["Type"], m.get("Name"), m["Destination"]) for m in mounts]
        # Exactly one named mount: in restores this also rules out the original volume.
        require(actual == [("volume", volume, "/data")], f"{name}: unexpected mounts {actual!r}")
        print(f"Mounts {name}: {actual!r}")
        return name, actual[0][1]

    def cli(self, server, *args, raw=False, timeout=20):
        # Each invocation launches a new valkey-cli process (and connection).
        out = self.docker(
            "exec", self.client, "valkey-cli", "-h", server, "-e", "--raw" if raw else "--json", *args,
            timeout=timeout,
        )
        if raw:
            return out.splitlines()
        try:
            return json.loads(out)
        except ValueError as exc:
            raise PilotError(f"{server}: invalid reply to {args[0]}: {out!r}") from exc

    def wait_ping(self, server):
        deadline = time.monotonic() + 30
        last = "no reply"
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                reply = self.cli(server, "PING", timeout=min(remaining, 3))
                if reply == "PONG":
                    return reply
                last = repr(reply)
            except PilotError as exc:
                last = str(exc)
            time.sleep(0.2)
        raise PilotError(f"{server}: no PONG before readiness deadline: {last}\n{self.docker('logs', server)}")

    def config(self, server, **expected):
        for name, value in expected.items():
            reply = self.cli(server, "CONFIG", "GET", name, raw=True)
            require(reply == [name, value], f"{server}: CONFIG GET {name} returned {reply!r}")

    def write_exact(self, server, key, value):
        require(self.cli(server, "SET", key, value) == "OK", f"source SET {key} not acknowledged")
        actual = self.cli(server, "GET", key)
        require(actual == value, f"source GET {key}: expected {value!r}, got {actual!r}")
        print(f"Source GET {key}={actual!r}")

    def snapshot(self, server, name, directory):
        path = directory / f"{name}.rdb"
        # SAVE is synchronous. Do not copy or send the next write until it returns OK.
        require(self.cli(server, "SAVE") == "OK", f"snapshot {name}: SAVE not acknowledged")
        self.docker("cp", f"{server}:/data/{RDB}", str(path))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        print(f"Snapshot {name}: SAVE=OK; /data/{RDB} -> {path.name}; sha256={digest}")
        return path, digest

    def restore(self, name, snapshot):
        path, digest = snapshot
        volume = self.volume(f"restore-{name.lower()}")
        seed = self.docker(
            "run", "--rm", "-i", "--pull=never", "--name", f"{volume}-seed", "--label", self.label,
            "--network", "none", "--mount", self.mount(volume), "--entrypoint", "sh", IMAGE, "-ec",
            f'cd /data; entries=$(ls -A); test -z "$entries"; cat > {RDB}; '
            f'entries=$(ls -A); test "$entries" = {RDB}; sha256sum {RDB}',
            data=path.read_bytes(),
        ).split()
        require(seed == [digest, RDB], f"snapshot {name}: seeded RDB digest differs: {seed!r}")
        print(f"Seed {name}: {volume} was empty; sole file /data/{RDB}; sha256={digest}")
        return self.start_server(f"restored-{name.lower()}", volume, aof=False)

    def check_restore(self, snapshot, server, volume, expected):
        ping = self.wait_ping(server)
        self.config(server, dir="/data", dbfilename=RDB, appendonly="no", save="")
        logs = self.docker("logs", server).splitlines()
        for evidence in ("Loading RDB produced by", "DB loaded from disk:"):
            line = next((line for line in logs if evidence in line), None)
            require(line is not None, f"snapshot {snapshot}: no startup log evidence for {evidence!r}")
            print(f"Load {snapshot} (/data/{RDB}, appendonly=no): {line}")
        actual = self.cli(server, "GET", KEY)
        after = self.cli(server, "GET", AFTER)
        print(f"Read {snapshot}: volume={volume}; PING={ping}; GET {KEY}={actual!r}; GET {AFTER}={after!r}")
        require(actual is not None, f"snapshot {snapshot}: {KEY} missing")
        require(after is None, f"snapshot {snapshot}: {AFTER} unexpectedly present: {after!r}")
        if actual != expected:
            raise ValueMismatch(expected, actual)

    def exercise(self, directory):
        # The oracle lives only in this Python process, not in either backup.
        v1, v2, v3, after = (f"{self.run}:{tag}" for tag in ("V1", "V2", "V3", "AFTER"))
        self.docker("network", "create", "--driver", "bridge", "--internal", "--label", self.label, self.run)
        self.docker(
            "run", "-d", "--pull=never", "--name", self.client, "--label", self.label,
            "--network", self.run, "--tmpfs", "/data", "--entrypoint", "sleep", IMAGE, "infinity",
        )
        source, volume = self.start_server("source", self.volume("source-data"), aof=True)
        ping = self.wait_ping(source)
        self.config(source, appendonly="yes", appendfsync="always", save="")
        print(f"Source: volume={volume}; PING={ping}; appendonly=yes; appendfsync=always; automatic SAVE disabled")
        self.write_exact(source, KEY, v1)
        a = self.snapshot(source, "A", directory)
        self.write_exact(source, KEY, v2)
        b = self.snapshot(source, "B", directory)
        require(a[1] != b[1], "snapshots A and B have identical digests")
        self.write_exact(source, KEY, v3)
        self.write_exact(source, AFTER, after)

        self.check_restore("B", *self.restore("B", b), expected=v2)
        print("B PASS: exact V2, no after-backup")
        try:
            self.check_restore("A", *self.restore("A", a), expected=v2)
        except ValueMismatch as exc:
            require((exc.expected, exc.actual) == (v2, v1), f"control: {exc}; not the required V2 vs V1")
            print(f"A EXPECTED FAIL: {exc}")
        else:
            raise PilotError("control unexpectedly matched V2")

    def cleanup(self):
        errors = []
        for kind, listing, remove in (
            ("containers", ("ps", "-aq", "--no-trunc"), ("rm", "-f")),
            ("network", ("network", "ls", "-q", "--no-trunc"), ("network", "rm")),
            ("volumes", ("volume", "ls", "-q"), ("volume", "rm")),
        ):
            try:
                args = (*listing, "--filter", f"label={self.label}")
                for resource in self.docker(*args).split():
                    self.docker(*remove, resource)
                remaining = self.docker(*args).split()
                require(not remaining, f"remaining {kind}: {remaining!r}")
            except PilotError as exc:
                errors.append(f"{kind}: {exc}")
        require(not errors, f"cleanup unconfirmed for {self.label}: {'; '.join(errors)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True, help="local Docker Unix-socket context")
    pilot = Pilot(parser.parse_args().context)
    try:
        pilot.preflight()
        try:
            with tempfile.TemporaryDirectory(prefix=f"{pilot.run}-") as tmp:
                directory = Path(tmp)
                pilot.exercise(directory)
        finally:
            pilot.cleanup()
            if "directory" in locals():
                require(not directory.exists(), f"temporary backups remain at {directory}")
                print(f"Cleanup OK: run containers, network, volumes and temporary backup directory absent ({directory})")
        print("Pilot PASS: B passed; A failed the same check specifically with V1 instead of V2")
    except (PilotError, OSError, KeyboardInterrupt) as exc:
        print(f"Pilot not proven: {exc or type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
