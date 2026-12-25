from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import posixpath
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Sequence


def default_sandbox_image() -> str:
    chosen = os.environ.get("ONECODE_SANDBOX_IMAGE", "").strip()
    return chosen or "python:3.12-slim"


@dataclass(frozen=True)
class SandboxConfig:
    workspace: Path
    image: str = field(default_factory=default_sandbox_image)
    network: str = "none"
    memory: str = "512m"
    cpus: str = "1"
    timeout_seconds: int = 60
    pids_limit: int = 256
    read_only: bool = True
    tmpfs: str = "/tmp:rw,noexec,nosuid,size=64m"
    workdir: str = "/workspace"
    workspace_read_only: bool = False

    def __post_init__(self) -> None:
        resolved = self.workspace.expanduser().resolve()
        if not resolved.exists() or not resolved.is_dir():
            raise ValueError(f"sandbox workspace does not exist: {resolved}")
        object.__setattr__(self, "workspace", resolved)
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, int) or self.timeout_seconds <= 0:
            raise ValueError("sandbox timeout_seconds must be positive")
        if isinstance(self.pids_limit, bool) or not isinstance(self.pids_limit, int) or self.pids_limit <= 0:
            raise ValueError("sandbox pids_limit must be positive")
        if not isinstance(self.workdir, str) or not self.workdir.strip() or not self.workdir.startswith("/"):
            raise ValueError("sandbox workdir must be an absolute posix path starting with /")
        norm_workdir = posixpath.normpath(self.workdir.strip())
        if not (norm_workdir == "/workspace" or norm_workdir.startswith("/workspace/")):
            raise ValueError("sandbox workdir must be within /workspace")
        object.__setattr__(self, "workdir", norm_workdir)


def _sensitive_sandbox_mounts(workspace: Path) -> list[str]:
    from onecode.kernel.path_guard import PathGuard

    sensitive_dirs, sensitive_files = PathGuard.find_sensitive_paths(
        workspace, exclude_repo_control_dirs=True, max_matches=128
    )
    dir_set = {d.as_posix() for d in sensitive_dirs}
    for fixed_dir in (".ssh", ".aws", ".gnupg"):
        if (workspace / fixed_dir).is_dir():
            dir_set.add(fixed_dir)
    file_set = {f.as_posix() for f in sensitive_files}
    for fixed_env in (".env", ".env.local", ".env.production", ".env.staging"):
        if (workspace / fixed_env).is_file():
            file_set.add(fixed_env)

    mounts: list[str] = []
    for rel_file in sorted(file_set):
        if any(ch in rel_file for ch in (",", ":", "\n", "\r")):
            raise ValueError(f"unsafe character in sandbox mount target: {rel_file}")
        mounts.extend(["--mount", f"type=bind,src=/dev/null,dst=/workspace/{rel_file},readonly"])
    for rel_dir in sorted(dir_set):
        if any(ch in rel_dir for ch in (",", ":", "\n", "\r")):
            raise ValueError(f"unsafe character in sandbox mount target: {rel_dir}")
        mounts.extend(["--mount", f"type=tmpfs,dst=/workspace/{rel_dir},tmpfs-size=1k,ro"])
    return mounts


def build_docker_command(config: SandboxConfig, command: Sequence[str], name: str | None = None) -> list[str]:
    if not command:
        raise ValueError("sandbox command must not be empty")
    docker_command = [
        "docker",
        "run",
        "--rm",
    ]
    if name:
        docker_command.extend(["--name", name])
    docker_command.extend([
        "--network",
        config.network,
        "--memory",
        config.memory,
        "--cpus",
        config.cpus,
        "--pids-limit",
        str(config.pids_limit),
        "--cap-drop",
        "ALL",
        "--tmpfs",
        config.tmpfs,
        "--env",
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "--env",
        "PYTHONSAFEPATH=1",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
        "--env",
        "GIT_CONFIG_COUNT=1",
        "--env",
        "GIT_CONFIG_KEY_0=safe.directory",
        "--env",
        "GIT_CONFIG_VALUE_0=/workspace",
        "--env",
        "_ONECODE_GUARD_WORKSPACE=/workspace",
        "--env",
        f"PYTHONPATH={_container_pythonpath(config)}",
    ])
    if ":" in config.workspace.as_posix():
        raise ValueError("sandbox workspace path must not contain ':'")
    if config.read_only:
        docker_command.append("--read-only")
    ws_mount_suffix = ",readonly" if config.workspace_read_only else ""
    mounts = [
        "--mount",
        f"type=bind,src={config.workspace.as_posix()},dst=/workspace{ws_mount_suffix}",
    ]
    for protected_name in (".git", ".github", ".onecode", "tests"):
        source = config.workspace / protected_name
        if source.is_dir():
            mounts.extend(
                [
                    "--mount",
                    f"type=bind,src={source.as_posix()},dst=/workspace/{protected_name},readonly",
                ]
            )
    mounts.extend(_sensitive_sandbox_mounts(config.workspace))
    return [
        *docker_command,
        "--security-opt",
        "no-new-privileges",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        *mounts,
        "--workdir",
        config.workdir,
        config.image,
        *command,
    ]


def container_argv(command: Sequence[str]) -> list[str]:
    """Run Python with the interpreter that exists inside the image."""
    if not command:
        return []
    argv = [str(part) for part in command]
    if _host_python(argv[0]):
        argv[0] = "python3"
    return argv


def _host_python(executable: str) -> bool:
    if "/" not in executable and "\\" not in executable:
        return Path(executable).name in {"python", "python3"}
    try:
        resolved = Path(executable).resolve()
    except OSError:
        return False
    if resolved == Path(sys.executable).resolve():
        return True
    for candidate in ("python3", "python"):
        found = shutil.which(candidate)
        if found and resolved == Path(found).resolve():
            return True
    return False


def architectures_match(image_arch: str, host_machine: str) -> bool:
    return _normalized_architecture(image_arch) == _normalized_architecture(host_machine)


def _normalized_architecture(value: str) -> str:
    lowered = value.strip().lower()
    if lowered in {"x86_64", "amd64"}:
        return "amd64"
    if lowered in {"aarch64", "arm64", "arm64v8"}:
        return "arm64"
    return lowered


_IMAGE_ARCH: dict[str, str | None] = {}


def image_platform_mismatch(image: str) -> bool:
    arch = _image_architecture(image)
    if arch is None:
        return False
    return not architectures_match(arch, platform.machine())


def runnable_sandbox_image(image: str) -> str:
    """Use a local native sibling when the requested tag cannot run on this host."""
    if not image_platform_mismatch(image):
        return image
    host = _normalized_architecture(platform.machine())
    if host not in {"amd64", "arm64"}:
        return image
    candidate = f"{image}-{host}"
    arch = _image_architecture(candidate)
    if arch and architectures_match(arch, platform.machine()):
        return candidate
    return image


def with_runnable_image(config: SandboxConfig) -> SandboxConfig:
    image = runnable_sandbox_image(config.image)
    if image == config.image:
        return config
    return replace(config, image=image)


def timeout_seconds_for(timeout_ms: int | None) -> int | None:
    """Convert a verifier millisecond budget into the sandbox's whole seconds.

    Returns ``None`` when no budget was configured, so callers can keep the
    sandbox default instead of inventing one. A sub-second budget rounds up to
    one second: the sandbox measures in whole seconds and a zero budget would
    mean "no time at all" rather than "a very short time".
    """
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
        return None
    return max(1, math.ceil(timeout_ms / 1000))


def with_timeout_budget(config: SandboxConfig, timeout_ms: int | None) -> SandboxConfig:
    """Apply an explicit verifier budget, keeping the sandbox default when unset."""
    seconds = timeout_seconds_for(timeout_ms)
    if seconds is None or seconds == config.timeout_seconds:
        return config
    return replace(config, timeout_seconds=seconds)


def _image_architecture(image: str) -> str | None:
    if image in _IMAGE_ARCH:
        return _IMAGE_ARCH[image]
    if shutil.which("docker") is None:
        _IMAGE_ARCH[image] = None
        return None
    try:
        completed = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Architecture}}", image],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        _IMAGE_ARCH[image] = None
        return None
    raw = completed.stdout.strip().lower() if completed.returncode == 0 and completed.stdout.strip() else ""
    arch = _normalized_architecture(raw) if raw in {"x86_64", "amd64", "aarch64", "arm64", "arm64v8"} else None
    _IMAGE_ARCH[image] = arch
    return arch


def interpreter_missing(returncode: int | None, stderr: str) -> bool:
    if returncode != 127:
        return False
    for line in stderr.lower().splitlines():
        if "exec:" not in line:
            continue
        if "executable file not found" not in line and "no such file or directory" not in line:
            continue
        if 'exec: "python3"' in line or 'exec: "python"' in line:
            return True
    return False


def workspace_container_name(workspace: Path) -> str:
    digest = hashlib.sha256(workspace.resolve().as_posix().encode("utf-8")).hexdigest()[:16]
    return f"onecode-{digest}"


def _expected_mount_fingerprint(config: SandboxConfig) -> str:
    command = build_docker_command(config, ["true"])
    mounts = sorted(
        command[idx + 1]
        for idx in range(len(command) - 1)
        if command[idx] == "--mount"
    )
    return hashlib.sha256("\n".join(mounts).encode("utf-8")).hexdigest()


def build_container_create(config: SandboxConfig) -> list[str]:
    command = build_docker_command(config, ["sleep", "infinity"])
    name = workspace_container_name(config.workspace)
    run_at = command.index("run")
    mount_sha = _expected_mount_fingerprint(config)
    return ["docker", "create", "--name", name, "--label", f"onecode.mount_sha256={mount_sha}", *command[run_at + 2 :]]


def build_container_exec(config: SandboxConfig, command: Sequence[str]) -> list[str]:
    if not command:
        raise ValueError("sandbox command must not be empty")
    return [
        "docker",
        "exec",
        "-w",
        config.workdir,
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-e",
        "GIT_CONFIG_COUNT=1",
        "-e",
        "GIT_CONFIG_KEY_0=safe.directory",
        "-e",
        "GIT_CONFIG_VALUE_0=/workspace",
        "-e",
        "PYTHONSAFEPATH=1",
        "-e",
        "_ONECODE_GUARD_WORKSPACE=/workspace",
        "-e",
        f"PYTHONPATH={_container_pythonpath(config)}",
        workspace_container_name(config.workspace),
        *command,
    ]


def _container_pythonpath(config: SandboxConfig) -> str:
    """Map declared workspace import directories; never forward host outsiders."""
    roots = ["/workspace", "/workspace/tests"]
    cwd = config.workspace / Path(config.workdir).relative_to("/workspace")
    for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep):
        if not entry:
            continue
        try:
            candidate = (cwd / entry).resolve()
            if not candidate.is_relative_to(config.workspace) or not candidate.is_dir():
                continue
            mapped = (Path("/workspace") / candidate.relative_to(config.workspace)).as_posix()
            if mapped not in roots:
                roots.append(mapped)
        except (OSError, RuntimeError):
            continue
    return ":".join(roots)


_CONTAINER_LOCKS: dict[str, threading.Lock] = {}
_CONTAINER_LOCKS_GUARD = threading.Lock()


def _container_lock(name: str) -> threading.Lock:
    with _CONTAINER_LOCKS_GUARD:
        lock = _CONTAINER_LOCKS.get(name)
        if lock is None:
            lock = threading.Lock()
            _CONTAINER_LOCKS[name] = lock
        return lock


def run_in_reused_sandbox(config: SandboxConfig, command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    config = with_runnable_image(config)
    name = workspace_container_name(config.workspace)
    with _container_lock(name):
        return _run_in_reused_sandbox(config, command, name)


def _container_image_differs(name: str, image: str) -> bool:
    inspected = subprocess.run(
        ["docker", "inspect", "-f", "{{.Config.Image}}", name],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if inspected.returncode != 0:
        return False
    return inspected.stdout.strip() != image


def _container_mounts_differ(name: str, mount_sha: str) -> bool:
    inspected = subprocess.run(
        ["docker", "inspect", "-f", '{{index .Config.Labels "onecode.mount_sha256"}}', name],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if inspected.returncode != 0:
        return False
    actual = inspected.stdout.strip()
    if actual == "true":
        return False
    return actual != mount_sha


def _container_spec_differs(name: str, image: str, mount_sha: str) -> bool:
    return _container_image_differs(name, image) or _container_mounts_differ(name, mount_sha)


def _ensure_reused_container(config: SandboxConfig, name: str) -> subprocess.CompletedProcess[str] | None:
    """Start the workspace container, replacing it when the image or mounts changed."""
    inspected = subprocess.run(["docker", "inspect", name], capture_output=True, text=True, timeout=10, check=False)
    if inspected.returncode != 0 and "cannot connect to the docker daemon" in inspected.stderr.lower():
        return inspected
    needs_create = inspected.returncode != 0
    if inspected.returncode == 0 and _container_spec_differs(name, config.image, _expected_mount_fingerprint(config)):
        removed = subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True, timeout=30, check=False)
        if removed.returncode != 0:
            return removed
        needs_create = True
    if needs_create:
        created = subprocess.run(build_container_create(config), capture_output=True, text=True, timeout=30, check=False)
        if created.returncode != 0:
            return created
        started = subprocess.run(["docker", "start", name], capture_output=True, text=True, timeout=30, check=False)
        if started.returncode != 0:
            return started
        return None
    state = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", name],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if state.returncode != 0 or state.stdout.strip() != "true":
        started = subprocess.run(["docker", "start", name], capture_output=True, text=True, timeout=30, check=False)
        if started.returncode != 0:
            return started
    return None


def _run_in_reused_sandbox(
    config: SandboxConfig,
    command: Sequence[str],
    name: str,
) -> subprocess.CompletedProcess[str]:
    ready = _ensure_reused_container(config, name)
    if ready is not None:
        return ready
    try:
        res = subprocess.run(
            build_container_exec(config, command),
            capture_output=True,
            text=True,
            timeout=config.timeout_seconds,
            check=False,
        )
        if res.returncode != 0 and "possible container breakout detected" in (res.stdout + res.stderr):
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True, check=False)
            created = subprocess.run(build_container_create(config), capture_output=True, text=True, timeout=30, check=False)
            if created.returncode == 0:
                subprocess.run(["docker", "start", name], capture_output=True, text=True, timeout=30, check=False)
                return subprocess.run(
                    build_container_exec(config, command),
                    capture_output=True,
                    text=True,
                    timeout=config.timeout_seconds,
                    check=False,
                )
        return res
    except subprocess.TimeoutExpired as exc:
        killed = subprocess.run(["docker", "restart", "-t", "1", name], capture_output=True, text=True, check=False)
        if killed.returncode != 0 and "No such container" not in killed.stderr and "is not running" not in killed.stderr:
            raise RuntimeError(f"failed to restart container after timeout: {killed.stderr}") from exc
        raise


def run_in_sandbox(config: SandboxConfig, command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    config = with_runnable_image(config)
    import secrets
    name = f"onecode_ephemeral_{secrets.token_hex(8)}"
    try:
        return subprocess.run(
            build_docker_command(config, command, name=name),
            text=True,
            capture_output=True,
            timeout=config.timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        killed = subprocess.run(["docker", "kill", name], capture_output=True, text=True, check=False)
        if killed.returncode != 0 and "is not running" not in killed.stderr and "No such container" not in killed.stderr:
            raise RuntimeError(f"failed to kill container after timeout: {killed.stderr}") from exc
        raise


def run_sandbox_smoke(
    config: SandboxConfig,
    report_path: Path | None = None,
) -> dict[str, object]:
    if shutil.which("docker") is None:
        result: dict[str, object] = {
            "status": "blocked",
            "reason": "docker_not_found",
            "workspace": str(config.workspace),
            "image": config.image,
        }
        write_sandbox_smoke_report(report_path, result)
        return result

    import secrets
    from onecode.kernel.path_guard import PathGuard, PathGuardError

    nonce = secrets.token_hex(8)
    marker_name = f".onecode-sandbox-smoke-{nonce}.tmp"
    expected_marker = f"ok-{nonce}\n"
    marker = config.workspace / marker_name
    command = [
        "python",
        "-c",
        (
            f"from pathlib import Path; "
            f"Path({marker_name!r}).write_text({expected_marker!r}); "
            f"print(Path('/workspace').exists())"
        ),
    ]
    try:
        completed = run_in_sandbox(config, command)
        marker_ok = False
        try:
            with PathGuard.open_contained(marker, config.workspace) as handle:
                marker_ok = handle.read(len(expected_marker) + 16).decode("utf-8", errors="replace") == expected_marker
        except (OSError, PathGuardError):
            marker_ok = False
        passed = completed.returncode == 0 and marker_ok
        stderr_tail = (completed.stderr or "")[-4096:]
        stdout_tail = (completed.stdout or "")[-4096:]
        if not passed and _docker_daemon_unavailable(stderr_tail):
            result = {
                "status": "blocked",
                "reason": "docker_daemon_unavailable",
                "workspace": str(config.workspace),
                "image": config.image,
                "exit_code": completed.returncode,
                "stdout_tail": stdout_tail,
                "stderr_tail": stderr_tail,
                "marker_path": str(marker),
            }
            write_sandbox_smoke_report(report_path, result)
            return result

        reason = None
        if not passed:
            if completed.returncode == 0 and "True" in (completed.stdout or "") and not marker_ok:
                reason = "sandbox_mount_not_propagated"
            else:
                reason = "sandbox_smoke_failed"
        result = {
            "status": "completed" if passed else "failed",
            "reason": reason,
            "workspace": str(config.workspace),
            "image": config.image,
            "exit_code": completed.returncode,
            "stdout_tail": stdout_tail,
            "stderr_tail": stderr_tail,
            "marker_path": str(marker),
        }
        write_sandbox_smoke_report(report_path, result)
        return result
    finally:
        try:
            if marker.is_file() or marker.is_symlink():
                marker.unlink()
        except OSError:
            pass


def _docker_daemon_unavailable(stderr: str) -> bool:
    lowered = stderr.lower()
    return (
        "cannot connect to the docker daemon" in lowered
        or "is the docker daemon running" in lowered
        or "failed to connect to the docker api" in lowered
        or "permission denied while trying to connect to the docker api" in lowered
    )


def probe_sandbox_availability(timeout_seconds: int = 5) -> tuple[str, str] | None:
    """Probe Docker daemon availability before starting a model loop requiring a sandbox.

    Calls ``subprocess.run(["docker", "info"], ...)`` directly so test harnesses
    that patch ``onecode.kernel.sandbox.subprocess.run`` intercept the probe.
    """
    try:
        completed = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except FileNotFoundError:
        return ("sandbox_required", "Sandbox required but docker CLI was not found.")
    except subprocess.TimeoutExpired:
        return ("sandbox_required", f"Sandbox required but docker info timed out after {timeout_seconds}s.")
    except OSError as exc:
        return ("sandbox_required", f"Sandbox required but docker info failed: {exc}")
    if completed.returncode != 0:
        detail = ((completed.stderr or "") + "\n" + (completed.stdout or "")).strip()
        if _docker_daemon_unavailable(detail) or not detail:
            return ("sandbox_required", "Sandbox required but Docker daemon is unavailable.")
        return ("sandbox_required", detail)
    return None


# Daemon refusals that mean the isolation layer could not be provisioned at all.
# The container VM only shares selected host paths (e.g. Colima mounts
# ``/private/tmp`` and ``$HOME`` but not ``$TMPDIR`` -> ``/var/folders`` on macOS),
# so a workspace outside those paths fails before any workspace code runs.
# Image resolution failures belong here too: no container ever started, so no
# workspace code ran and the fault is the registry/cache, not the repository.
_DOCKER_PROVISION_FAILURE_MARKERS = (
    # bind mount refused
    "invalid mount config",
    "bind source path does not exist",
    "error while creating mount source path",
    "mounts denied",
    "is not shared from the host",
    "oci runtime create failed",
    # image missing or unresolvable
    "unable to find image",
    "failed to resolve reference",
    "manifest unknown",
    "pull access denied",
    "repository does not exist",
    "no such image",
    "error pulling image",
)


def docker_sandbox_unavailable(stderr: str) -> bool:
    """Return True when Docker could not provide the sandbox at all.

    Covers a missing daemon, a refused bind mount, and an image the daemon could
    not resolve. All three are environment faults: reporting them as a failed
    verification would blame the workspace for a host configuration problem and
    produce identical machine codes to a genuine test regression.
    """
    if _docker_daemon_unavailable(stderr):
        return True
    lowered = stderr.lower()
    return any(marker in lowered for marker in _DOCKER_PROVISION_FAILURE_MARKERS)


def write_sandbox_smoke_report(path: Path | None, result: dict[str, object]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
