from __future__ import annotations

import asyncio
import json
import subprocess
from time import monotonic, time
from typing import TYPE_CHECKING

from anyio import Lock, to_thread

from nyanpasu.environment import process_env
from nyanpasu.redaction import redact
from nyanpasu.transcript.models import AgyQuota

if TYPE_CHECKING:
    from nyanpasu.config import NyanpasuConfig, ProcessConfig


class AgyQuotaReader:
    """Read account limits on demand, independently of task history and token costs."""

    def __init__(self, config: NyanpasuConfig):
        self.config = config
        self._sources: list[tuple[ProcessConfig, list[str]]] = []
        for name, backend in config.backends.items():
            if backend.driver != "agy":
                continue
            # Model defaults can differ for aliases of the same CLI account.
            for process, names in self._sources:
                if process == backend.process:
                    names.append(name)
                    break
            else:
                self._sources.append((backend.process, [name]))
        self._lock = Lock()
        self._expires = 0.0
        self._cached: list[AgyQuota] = []

    async def read(self) -> list[AgyQuota]:
        async with self._lock:
            if monotonic() >= self._expires:
                results = await asyncio.gather(
                    *(to_thread.run_sync(self._query, process, names) for process, names in self._sources)
                )
                self._cached = [result for result in results if result is not None]
                self._expires = monotonic() + 60
            return self._cached

    def _query(self, process: ProcessConfig, names: list[str]) -> AgyQuota | None:
        cwd = self.config.state_dir
        try:
            result = subprocess.run(
                [*process.command, "usage", "--json"],
                cwd=cwd,
                env=process_env(process, cwd=cwd, backend="agy"),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=True,
            )
            data = json.loads(result.stdout)
            if data["status"] == "SUCCESS":
                groups = data["command"]["data"]["groups"]
                if groups:
                    return AgyQuota(backends=names, checked_at=time(), groups=redact(groups))
        except FileNotFoundError:
            # The built-in backend is optional when no backend list was configured.
            if "backends" not in self.config.model_fields_set:
                return None
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            # Never expose CLI diagnostics, login prompts, or raw account data.
            pass
        return AgyQuota(backends=names, checked_at=time(), groups=None)
