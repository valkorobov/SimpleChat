"""Lifecycle and placement checks for one disposable PostgreSQL I/O benchmark."""

import asyncio
import fcntl
import hashlib
import json
import os
import platform
import re
import signal
import stat
import subprocess
from contextlib import asynccontextmanager, contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from time import monotonic_ns, time

import host_guard
import topology
from pilot_setup import CLEANUP_BUDGET
from read_metrics import inspect

MOUNTS = {
    "db": ("/var/lib/postgresql", "pgdata"),
    "kafka": ("/var/lib/kafka/data", "kafka-data"),
    "redis": ("/data", "redis-data"),
}
# The space for a fresh stack is additional to the permanent safety reserve.
RESERVE_BYTES = 2 * 1024**3
RESERVE_INODES = 16384


@contextmanager
def lock(path=Path("/tmp/simplechat-storage-load.lock")):
    # Never unlink the inode while a second coordinator may have opened it.
    fd = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError("Unexpected load lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("A storage benchmark is already running") from exc
        yield
    finally:
        os.close(fd)


async def run_compose(stack, args):
    # A cancelled to_thread(subprocess.run, ...) can leave 'up' running while
    # cleanup is trying to remove its containers. Stop the CLI and its plugin.
    command = [*stack.command, *args]
    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=stack.backend,
        env=stack.env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await proc.communicate()
    except asyncio.CancelledError:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.communicate(), timeout=12)
                except TimeoutError:
                    os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
        raise
    return subprocess.CompletedProcess(command, proc.returncode, out, err)


def verify_project(stack):
    if (
        not re.fullmatch(r"sc-load-[0-9a-f]{16}", stack.name)
        or stack.env.get("COMPOSE_PROJECT_NAME") != stack.name
        or stack.command[stack.command.index("-p") + 1] != stack.name
        or stack.command[stack.command.index("--env-file") + 1] != os.devnull
    ):
        raise RuntimeError("Expected disposable project and isolated environment")


def expected_mounts(mode):
    return MOUNTS | {
        role: ("/var/lib/postgresql", topology.volume(role)) for role in topology.instances(mode)
    }


def verify_config(name, config, mode=None):
    # Never save the rendered config. Only the exact project may own resources.
    if config["name"] != name:
        raise RuntimeError("Unexpected Compose project")
    for section in ("volumes", "networks"):
        for key, spec in config[section].items():
            if spec.get("external") or spec["name"] != f"{name}_{key}":
                raise RuntimeError("Non-disposable resource in the test project")
            if section == "volumes" and (
                spec.get("driver_opts") or spec.get("driver", "local") != "local"
            ):
                raise RuntimeError("Expected plain local volumes")
    required = expected_mounts(mode)
    if not required.keys() <= config["services"].keys():
        raise RuntimeError("Missing benchmark data service")
    for role, service in config["services"].items():
        if any(port.get("host_ip") != "127.0.0.1" for port in service.get("ports", ())):
            raise RuntimeError("Non-loopback benchmark port")
        if role in required:
            target, volume = required[role]
            mounts = [v for v in service["volumes"] if Path(v["target"]).is_relative_to(target)]
            if (
                len(mounts) != 1
                or mounts[0]["target"] != target
                or mounts[0]["type"] != "volume"
                or mounts[0]["source"] != volume
                or volume not in config["volumes"]
            ):
                raise RuntimeError("Unexpected benchmark data volume")


def devices(root):
    # Read the kernel mount table, even when the Docker data directory itself
    # is not searchable by the current account. Never export mount paths.
    def rows(tool, fields, key):
        data = subprocess.check_output([tool, "--list", "--json", "--output", fields], timeout=10)
        return json.loads(data)[key]

    mounts = rows("findmnt", "TARGET,FSTYPE,MAJ:MIN,VFS-OPTIONS", "filesystems")
    blocks = rows("lsblk", "MAJ:MIN,KNAME,PKNAME,TYPE,TRAN", "blockdevices")
    return [placement(path, mounts, blocks) for path in (root, root / "volumes")]


def placement(path, mounts, blocks):
    row = max(
        (m for m in mounts if m["target"] and path.is_relative_to(m["target"])),
        key=lambda m: len(m["target"]),
    )
    dev = next((b for b in blocks if b["maj:min"] == row["maj:min"]), None)
    if not dev:
        raise RuntimeError("Unknown backing device for Docker")
    parent = next((b for b in blocks if b["kname"] == dev.get("pkname")), dev)
    if parent["type"] != "disk":
        raise RuntimeError("Expected a single physical disk")
    return Path(row["target"]), {
        "device": dev["kname"],
        "physical": parent["kname"],
        "transport": parent.get("tran"),
        "major_minor": row["maj:min"],
        "filesystem": row["fstype"],
        "options": row["vfs-options"].split(","),
    }


def space(mount, device, *, initial=False, stack=None):
    st = mount.stat()
    if f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}" != device:
        raise host_guard.safety_stop(stack, "device_changed", "Docker backing device changed")
    fs = os.statvfs(mount)
    size = fs.f_bavail * fs.f_frsize
    factor = 2 if initial else 1
    if size < RESERVE_BYTES * factor or fs.f_favail < RESERVE_INODES * factor:
        raise host_guard.safety_stop(
            stack,
            "space",
            "Insufficient free blocks or inodes for isolated stack",
            bytes=size,
            inodes=fs.f_favail,
        )
    return {"bytes": size, "inodes": fs.f_favail}


def io_errors(devices, sysfs=Path("/sys")):
    """Some SD controllers expose no error count. Never interpret this as zero."""

    def counter(path):
        try:
            return int(path.read_text().strip(), 0)
        except (OSError, ValueError):
            return None

    return {
        dev: {
            "ext4": counter(sysfs / "fs/ext4" / info["device"] / "errors_count")
            if info["filesystem"] == "ext4"
            else None,
            "disk": counter(sysfs / "class/block" / info["physical"] / "device/ioerr_cnt"),
        }
        for dev, info in devices.items()
    }


RESOURCES = {
    "container": ("ps", "-aq"),
    "volume": ("volume", "ls", "-q"),
    "network": ("network", "ls", "-q"),
}


async def preflight(stack, guarded):
    verify_project(stack)
    if stack.env.get("SSH_CONNECTION") and not guarded:
        raise RuntimeError("Remote storage profiling requires reference checks")
    endpoint = stack.env.get("DOCKER_HOST")
    if not endpoint or stack.env.get("DOCKER_CONTEXT"):
        endpoint = await inspect(
            stack, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
        )
    if not endpoint.startswith("unix://"):
        raise RuntimeError("Storage profiling requires local Docker")
    for command in RESOURCES.values():
        if await inspect(stack, *command, "--filter", "name=sc-load-"):
            raise RuntimeError("Another disposable project exists on host")
    if getattr(stack, "setup", None) and await project_images(stack, "sc-load-*"):
        raise RuntimeError("An earlier load project left image tags on this host")
    stack.storage_meta = meta = {"guarded": guarded, "cleaned": False, "cpu_count": os.cpu_count()}
    if getattr(stack, "setup", None):
        meta.update(created=False, cleaned=True)
    stack.reference_state = await host_guard.state(stack) if guarded else None
    filesystems = {}
    if guarded:
        if platform.system() != "Linux":
            raise RuntimeError("Expected Linux storage host")
        stack.docker_root = Path(await inspect(stack, "info", "--format", "{{.DockerRootDir}}"))
        if not stack.docker_root.is_absolute():
            raise RuntimeError("Unknown Docker data root")
        info = await asyncio.to_thread(devices, stack.docker_root)
        meta["docker"], meta["volumes"] = [item for _, item in info]
        for mount, item in info:
            filesystems[item["major_minor"]] = mount
        meta["space_before"] = {
            dev: space(path, dev, initial=True, stack=stack) for dev, path in filesystems.items()
        }
        meta["os"] = platform.release()
        try:
            release = platform.freedesktop_os_release()
        except OSError:
            release = {}
        meta["distribution"] = {"id": release.get("ID"), "version": release.get("VERSION_ID")}
        meta["host_before"] = await asyncio.to_thread(host_guard.host_status)
        meta["host_before"].setdefault("pi_throttled_flags", None)
        meta["reference"] = {
            "running": len(stack.reference_state),
            "healthy": sum(row.endswith(" healthy") for row in stack.reference_state),
        }
    config = json.loads(await stack.compose("config", "--format", "json"))
    mode = getattr(stack, "storage_topology", None)
    verify_config(stack.name, config, mode)
    if mode:
        topology.verify_routes(stack, config["services"])
        meta["topology"] = mode
    return filesystems


async def project_images(stack, pattern):
    return await inspect(stack, "image", "ls", "-q", "--filter", "reference=" + pattern)


async def startup_times(stack):
    """Map container timestamps to the host clock without exporting names or IDs."""
    fmt = (
        '{{index .Config.Labels "com.docker.compose.service"}} '
        "{{.State.StartedAt}} {{.State.FinishedAt}}"
    )
    ids = (await stack.compose("ps", "-aq")).split()
    if not ids:
        raise RuntimeError("Missing pilot containers")
    rows = await inspect(stack, "inspect", "--format", fmt, *ids)
    offset = monotonic_ns() // 1000 - round(time() * 1e6)
    services = {}
    for row in rows.splitlines():
        role, started, finished = row.split()
        if started.startswith("0001-") or not re.fullmatch("[a-z0-9-]+", role):
            continue
        start = datetime.fromisoformat(started)
        timing = services[role] = {"start_us": round(start.timestamp() * 1e6) + offset}
        if not finished.startswith("0001-"):
            timing["duration_s"] = (datetime.fromisoformat(finished) - start).total_seconds()
    stack.setup.data["containers"] = services


def container_info(stack, lines):
    mounts = {}
    images = {}
    required = expected_mounts(getattr(stack, "storage_topology", None))
    for line in lines.splitlines():
        project, role, image, ports, volumes = line.split("\t")
        if project != stack.name or role in images:
            raise RuntimeError("Unexpected project or duplicate service")
        images[role] = image
        for bindings in (json.loads(ports) or {}).values():
            if any(binding["HostIp"] != "127.0.0.1" for binding in bindings or ()):
                raise RuntimeError("Unexpected address on test project")
        if role not in required:
            continue
        target, suffix = required[role]
        data = [m for m in json.loads(volumes) if Path(m["Destination"]).is_relative_to(target)]
        name = f"{stack.name}_{suffix}"
        if (
            len(data) != 1
            or data[0]["Destination"] != target
            or data[0]["Type"] != "volume"
            or data[0]["Name"] != name
            or not data[0]["RW"]
        ):
            raise RuntimeError("Unexpected data mount")
        if stack.reference_state is not None:
            expected = stack.docker_root / "volumes" / name / "_data"
            if Path(data[0]["Source"]) != expected:
                raise RuntimeError("Unexpected volume location")
        mounts[role] = target
    if mounts.keys() != required.keys():
        raise RuntimeError("Missing test cluster data mounts")
    return {"images": images, "mounts": mounts}


async def postgres_paths(stack, service, db):
    path = await db.fetchval("SHOW data_directory")
    if not re.fullmatch(r"/var/lib/postgresql/(?:18/)?(?:data|docker)", path):
        raise RuntimeError("Expected PostgreSQL 18 data directory inside the project volume")
    resolved = await stack.compose(
        "exec", "-T", service, "sh", "-ec", 'readlink -f "$PGDATA"; readlink -f "$PGDATA/pg_wal"'
    )
    if resolved.splitlines() != [path, path + "/pg_wal"]:
        raise RuntimeError("Unexpected PostgreSQL data or WAL placement")
    return {
        "data_directory": path,
        "wal": path + "/pg_wal",
        "postgres_version": await db.fetchval("SHOW server_version"),
    }


async def verify_containers(stack, db):
    ids = await stack.compose("ps", "--status", "running", "-q")
    fmt = (
        '{{index .Config.Labels "com.docker.compose.project"}}\t'
        '{{index .Config.Labels "com.docker.compose.service"}}\t'
        "{{.Image}}\t{{json .NetworkSettings.Ports}}\t{{json .Mounts}}"
    )
    meta = stack.storage_meta
    meta.update(
        container_info(stack, await inspect(stack, "inspect", "--format", fmt, *ids.split()))
    )
    if getattr(stack, "storage_topology", None):
        if len({meta["images"][service] for service in stack.pg_owners}) != 1:
            raise RuntimeError("Different PostgreSQL images")
        # Compose may assign a fresh manifest ID (build attestations) while
        # retaining identical executable layers. Save both fingerprints.
        ids_by_role = meta["images"]
        rows = await inspect(
            stack,
            "image",
            "inspect",
            "--format",
            "{{json .RootFS.Layers}}",
            *ids_by_role.values(),
        )
        meta["rootfs_sha256"] = {}
        for role, line in zip(ids_by_role, rows.splitlines(), strict=True):
            layers = json.loads(line)
            if not layers or not all(re.fullmatch("sha256:[a-f0-9]{64}", x) for x in layers):
                raise RuntimeError("Missing image layer digests")
            meta["rootfs_sha256"][role] = hashlib.sha256(line.encode()).hexdigest()
        routes = await inspect(
            stack,
            "inspect",
            "--type",
            "container",
            "--format",
            topology.INSPECT_ROUTES,
            *ids.split(),
        )
        topology.verify_live_routes(stack, routes)
        instance_meta = await topology.verify_instances(stack)
        for service, owners in stack.pg_owners.items():
            path_info = await postgres_paths(stack, service, stack.databases[owners[0]])
            instance_meta[service].update(path_info)
            if service == "db":
                meta.update(path_info)
        meta["instances"] = instance_meta
    else:
        meta.update(await postgres_paths(stack, "db", db))
    meta["binary_sha256"] = {}
    for role in (
        "chat-write",
        "chat-read",
        "file-delivery",
        "session",
        "notifications",
        "media",
        "profile",
        "inbox",
        "presence",
        "realtime",
    ):
        if role in meta["images"]:
            digest = await stack.compose("exec", "-T", role, "sha256sum", "/usr/local/bin/" + role)
            if not re.fullmatch(r"[a-f0-9]{64}", digest.split()[0]):
                raise RuntimeError("Missing benchmark binary fingerprint")
            meta["binary_sha256"][role] = digest.split()[0]


async def cleanup(stack):
    verify_project(stack)
    # Even on partial startup, don't let Compose remove resources with
    # matching names but the wrong project label.
    for kind, command in RESOURCES.items():
        ids = (await inspect(stack, *command, "--filter", "name=" + stack.name)).split()
        if ids:
            labels = ".Config.Labels" if kind == "container" else ".Labels"
            fmt = "{{index " + labels + ' "com.docker.compose.project"}}'
            values = await inspect(stack, "inspect", "--type", kind, "--format", fmt, *ids)
            if values.splitlines() != [stack.name] * len(ids):
                raise RuntimeError("Refusing to delete resources with unexpected project labels")
    await stack.compose("down", "--volumes", "--rmi", "local")
    label = "label=com.docker.compose.project=" + stack.name
    for command in RESOURCES.values():
        if await inspect(stack, *command, "--filter", label):
            raise RuntimeError("Disposable project resources remain after cleanup")
    if pilot := getattr(stack, "media_pilot", None):
        await pilot.remove_tags(stack)
    if (getattr(stack, "setup", None) or pilot) and await project_images(stack, stack.name + "-*"):
        raise RuntimeError("Disposable project image tags remain after cleanup")
    stack.storage_meta["cleaned"] = True


async def bounded_cleanup(stack):
    try:
        async with asyncio.timeout(CLEANUP_BUDGET):
            await cleanup(stack)
    except Exception as exc:
        stack.storage_meta["cleanup_error"] = type(exc).__name__
        raise host_guard.safety_stop(stack, "cleanup", "Cannot confirm cleanup") from exc


@asynccontextmanager
async def project(stack, guarded):
    """Cover creation, seeding, queue drain and teardown with the same baseline."""
    with lock():
        async with asyncio.timeout(60):
            filesystems = await preflight(stack, guarded)
        meta = stack.storage_meta
        setup = getattr(stack, "setup", None)
        if guarded:
            disks = {meta[key]["major_minor"]: meta[key] for key in ("docker", "volumes")}
            meta["errors_before"] = io_errors(disks)

        async def sample():
            try:
                meta["space_after"] = {
                    dev: space(path, dev, stack=stack) for dev, path in filesystems.items()
                }
            except OSError as exc:
                raise host_guard.safety_stop(
                    stack, "space_observation", "Lost storage mount"
                ) from exc
            meta["errors_after"] = io_errors(disks)
            for dev, counters in meta["errors_after"].items():
                for key, value in counters.items():
                    before = meta["errors_before"][dev][key]
                    if before is not None and value is None:
                        raise host_guard.safety_stop(
                            stack, "io_observation", "Lost storage I/O counter"
                        )
                    if before is not None and value != before:
                        raise host_guard.safety_stop(
                            stack, "io", "Storage I/O error counter changed"
                        )

        try:
            async with (
                host_guard.protect(stack, stack.reference_state, resources=sample),
                setup.monitor(stack) if setup else nullcontext(),
            ):
                if setup and setup.preflight:
                    yield
                    return
                if setup:
                    meta.update(created=True, cleaned=False)
                try:
                    yield
                except BaseException:
                    if setup:
                        from remote_load import abort_traffic

                        abort_traffic()
                        setup.data.setdefault("interrupted_at", setup.current)
                    raise
                finally:
                    # Monitoring can itself fail while taking a stage boundary.
                    # It must never prevent removal of the disposable project.
                    task = asyncio.create_task(bounded_cleanup(stack))
                    try:
                        if setup:
                            setup.stage("cleanup")
                        await asyncio.shield(task)
                    except BaseException:
                        # Health, I/O and SSH can cancel the owner independently.
                        # Keep the bounded removal alive through repeated cancellation.
                        while not task.done():
                            try:
                                await asyncio.shield(task)
                            except asyncio.CancelledError:
                                continue
                        task.result()
                        raise
        finally:
            if guarded:
                meta["host_after"] = await asyncio.to_thread(host_guard.host_status)
                meta["host_after"].setdefault("pi_throttled_flags", None)
                try:
                    await sample()
                finally:
                    meta["reference_unchanged"] = False
                    if await host_guard.state(stack) != stack.reference_state:
                        raise host_guard.safety_stop(
                            stack,
                            "reference_changed",
                            "Working installation changed during benchmark",
                        )
                    meta["reference_unchanged"] = True
