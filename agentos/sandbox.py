"""
Per-session sandboxes: where an agent's shell commands run.

One throwaway sandbox per session, deleted with it. /workspace is empty
scratch space; each granted repo is mounted at its mount path (e.g. /repo,
read-only for git-read), so shell and workspace tools see the same paths. Git metadata and
credentials stay outside (see sessions._clone_repos), so nothing in the sandbox
can read a token or plant a git hook that later runs on the host.

Backends (AGENTOS_SANDBOX): docker (preferred), bwrap (fallback), off, or
auto = the first that works.
- docker: non-root (host uid), all capabilities dropped, no-new-privileges,
  read-only root with a writable /tmp, CPU / memory / process limits, network
  only for "open" environments.
- bwrap: Linux namespaces; sees only the host's /usr and a few /etc files plus
  its own folders. ponytail: no CPU / memory / process limits in bwrap mode
  (timeouts only); use docker where that matters.
"""
from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import tempfile
from typing import Any

OUTPUT_CAP = 20_000          # chars of stdout / stderr kept per command (tail)
_READ_CAP = 2_000_000        # bytes read per stream before discarding the rest
_detected: str | None = None


class SandboxError(RuntimeError):
    pass


async def _proc(*args: str, timeout: float, env: dict | None = None) -> tuple[int, str, str, bool]:
    """(exit code, stdout, stderr, timed out) with bounded output."""
    p = await asyncio.create_subprocess_exec(
        *args, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)

    async def read(stream) -> bytes:
        buf = bytearray()
        while chunk := await stream.read(65536):
            if len(buf) < _READ_CAP:
                buf += chunk
        return bytes(buf)

    try:
        out, err = await asyncio.wait_for(asyncio.gather(read(p.stdout), read(p.stderr)), timeout)
        await p.wait()
        timed_out = False
    except asyncio.TimeoutError:
        try:
            os.killpg(p.pid, 9)
        except ProcessLookupError:
            pass
        await p.wait()
        out, err, timed_out = b"", b"", True

    def tail(b: bytes) -> str:
        s = b.decode(errors="replace")
        return s if len(s) <= OUTPUT_CAP else "…(output truncated)\n" + s[-OUTPUT_CAP:]
    return p.returncode, tail(out), tail(err), timed_out


def _docker(config: Any) -> list[str]:
    return shlex.split(config.docker)


async def detect(config: Any) -> str:
    """The sandbox backend to use: docker, bwrap or off (cached)."""
    global _detected
    if _detected is None:
        want = config.sandbox
        _detected = "off"
        if want in ("auto", "docker"):
            try:
                rc, *_ = await _proc(*_docker(config), "version", "--format", "{{.Server.Version}}", timeout=10)
                if rc == 0:
                    _detected = "docker"
            except OSError:
                pass
        if _detected == "off" and want in ("auto", "bwrap") and shutil.which("bwrap"):
            rc, *_ = await _proc("bwrap", "--ro-bind", "/", "/", "--unshare-all", "true", timeout=10)
            if rc == 0:
                _detected = "bwrap"
    return _detected


Bind = tuple[str, str, bool]  # (host dir, path in sandbox, read-only)

# Repo mount paths that would shadow the sandbox's own system folders.
RESERVED = {"bin", "boot", "dev", "etc", "lib", "lib64", "proc", "root", "run", "sbin", "sys", "tmp", "usr",
            "var", "workspace"}


async def open_sandbox(config: Any, session_id: str, work_dir: str, binds: list[Bind],
                       network: bool, env: dict[str, str]) -> "Sandbox | None":
    """work_dir: host folder mounted at /workspace."""
    kind = await detect(config)
    if kind == "docker":
        return await DockerSandbox.start(config, session_id, work_dir, binds, network, env)
    if kind == "bwrap":
        return BwrapSandbox(config, session_id, work_dir, binds, network, env)
    return None


async def cleanup_stale(config: Any) -> int:
    """At boot: remove sandbox containers left by a crashed server."""
    if await detect(config) != "docker":
        return 0
    rc, out, _, _ = await _proc(*_docker(config), "ps", "-aq", "--filter", "label=agentos.session", timeout=30)
    ids = out.split()
    if rc == 0 and ids:
        await _proc(*_docker(config), "rm", "-f", *ids, timeout=60)
    return len(ids)


class Sandbox:
    kind = "off"
    network: bool = False

    async def run(self, command: str, timeout: float) -> dict:
        raise NotImplementedError

    async def close(self) -> None:
        pass

    @staticmethod
    def _result(rc: int, out: str, err: str, timed_out: bool, timeout: float) -> dict:
        if timed_out:
            err = (err + f"\n[killed: exceeded {timeout:.0f}s]").strip()
        return {"exitCode": None if timed_out else rc, "stdout": out, "stderr": err, "timedOut": timed_out}


class DockerSandbox(Sandbox):
    kind = "docker"

    def __init__(self, config: Any, cid: str, network: bool) -> None:
        self._config, self._cid, self.network = config, cid, network

    @classmethod
    async def start(cls, config: Any, session_id: str, work_dir: str, binds: list[Bind],
                    network: bool, env: dict[str, str]) -> "DockerSandbox":
        args = [*_docker(config), "run", "-d", "--name", f"agentos-{session_id[:12]}",
                "--label", f"agentos.session={session_id}",
                "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--read-only",
                "--tmpfs", "/tmp:rw,exec,nosuid,size=2g",
                "--pids-limit", "512", "--cpus", str(config.sandbox_cpus), "--memory", config.sandbox_memory,
                "--network", "bridge" if network else "none",
                "-v", f"{work_dir}:/workspace", "-w", "/workspace"]
        for host, path, ro in binds:
            args += ["-v", f"{host}:{path}" + (":ro" if ro else "")]
        # Secrets go through an env file (0600, deleted right after), never the command line.
        fd, env_file = tempfile.mkstemp(prefix=".env-", dir=config.work_dir)  # not /tmp: snap docker can't see it
        try:
            with os.fdopen(fd, "w") as f:
                f.writelines(f"{k}={v}\n" for k, v in env.items() if "\n" not in v)
            args += ["--env-file", env_file, config.sandbox_image, "sleep", "infinity"]
            rc, out, err, _ = await _proc(*args, timeout=300)  # may pull the image
        finally:
            os.unlink(env_file)
        if rc != 0:
            raise SandboxError(f"docker sandbox failed to start: {err.strip()[-500:]}")
        return cls(config, out.strip(), network)

    async def run(self, command: str, timeout: float) -> dict:
        rc, out, err, timed_out = await _proc(
            *_docker(self._config), "exec", "-w", "/workspace", self._cid,
            "timeout", "-k", "5", str(int(timeout)), "sh", "-c", command, timeout=timeout + 30)
        if rc == 124 and not timed_out:  # coreutils timeout fired inside the container
            timed_out = True
        return self._result(rc, out, err, timed_out, timeout)

    async def close(self) -> None:
        await _proc(*_docker(self._config), "rm", "-f", self._cid, timeout=60)


class BwrapSandbox(Sandbox):
    kind = "bwrap"
    _ETC = ("ssl", "ca-certificates", "resolv.conf", "hosts", "nsswitch.conf", "alternatives", "passwd", "group")

    def __init__(self, config: Any, session_id: str, work_dir: str, binds: list[Bind],
                 network: bool, env: dict[str, str]) -> None:
        self._tmp = work_dir.rstrip("/") + ".tmp"   # persistent /tmp for this session, outside /workspace
        os.makedirs(os.path.join(self._tmp, "home"), exist_ok=True)
        self.network = network
        args = [shutil.which("bwrap") or "bwrap", "--die-with-parent", "--new-session", "--unshare-all"]
        if network:
            args.append("--share-net")
        args += ["--ro-bind", "/usr", "/usr", "--proc", "/proc", "--dev", "/dev",
                 "--bind", self._tmp, "/tmp", "--bind", work_dir, "/workspace"]
        for d in ("bin", "lib", "lib64", "sbin"):
            if os.path.islink(f"/{d}"):
                args += ["--symlink", os.readlink(f"/{d}"), f"/{d}"]
            elif os.path.isdir(f"/{d}"):
                args += ["--ro-bind", f"/{d}", f"/{d}"]
        for name in self._ETC:
            if os.path.exists(f"/etc/{name}"):
                args += ["--ro-bind", f"/etc/{name}", f"/etc/{name}"]
        for host, path, ro in binds:
            args += ["--ro-bind" if ro else "--bind", host, path]
        args += ["--remount-ro", "/",  # root (a tmpfs) read-only; /workspace, /tmp and repos stay as bound
                 "--chdir", "/workspace", "--clearenv",
                 "--setenv", "PATH", "/tmp/home/.local/bin:/usr/local/bin:/usr/bin:/bin",
                 "--setenv", "HOME", "/tmp/home", "--setenv", "PIP_USER", "1",
                 "--setenv", "PIP_BREAK_SYSTEM_PACKAGES", "1", "--setenv", "LANG", "C.UTF-8"]
        for k, v in {"GIT_AUTHOR_NAME": "AgentOS", "GIT_AUTHOR_EMAIL": "agentos@local",
                     "GIT_COMMITTER_NAME": "AgentOS", "GIT_COMMITTER_EMAIL": "agentos@local", **env}.items():
            args += ["--setenv", k, v]
        self._args = args

    async def run(self, command: str, timeout: float) -> dict:
        # Arguments (incl. env values) are passed via argv to bwrap only, never through a shell.
        rc, out, err, timed_out = await _proc(*self._args, "sh", "-c", command, timeout=timeout, env={})
        return self._result(rc, out, err, timed_out, timeout)

    async def close(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)
