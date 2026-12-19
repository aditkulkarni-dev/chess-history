import math
import os
import shutil
from dataclasses import dataclass
from pathlib import Path


def resources():
    cpus = len(os.sched_getaffinity(0))
    available = next(
        int(line.split()[1]) // 1024
        for line in Path("/proc/meminfo").read_text().splitlines()
        if line.startswith("MemAvailable:")
    )
    root = Path("/sys/fs/cgroup")
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        if line.startswith("0::"):
            group = root / line[3:].lstrip("/")
            while group.is_relative_to(root):
                cpu = group / "cpu.max"
                if cpu.exists():
                    quota, period = cpu.read_text().split()
                    if quota != "max":
                        cpus = min(cpus, max(1, int(quota) // int(period)))
                mem = group / "memory.max"
                if mem.exists() and (maximum := mem.read_text().strip()) != "max":
                    used = int((group / "memory.current").read_text())
                    available = min(available, max(0, (int(maximum) - used) // (1024**2)))
                group = group.parent
    return cpus, available


@dataclass(frozen=True)
class Config:
    workers: int = 2
    threads: int = 1
    hash_mb: int = 64
    depth: int = 16
    seconds: float = 0
    engine: str = ""

    def validate(self):
        if min(self.workers, self.threads, self.hash_mb) < 1:
            raise ValueError("Workers, threads and hash MiB must be positive")
        if self.depth < 0 or self.depth > 245 or self.seconds < 0 or not math.isfinite(self.seconds):
            raise ValueError("Use depth 0–245 and a finite, nonnegative time limit")
        if not (self.depth or self.seconds):
            raise ValueError("Set a depth or a per-position time limit")
        cpus, available = resources()
        if self.workers * self.threads > cpus:
            raise ValueError(f"Requested more than the {cpus} available logical CPUs")
        estimate = self.workers * (self.hash_mb + 256 + 16 * self.threads)
        if estimate > 0.65 * available:
            raise ValueError(f"Estimated {estimate} MiB exceeds 65% of {available} MiB available RAM")
        return self

    def executable(self):
        candidates = (
            [self.engine]
            if self.engine
            else [
                shutil.which("stockfish"),
                "/usr/games/stockfish",
                Path(__file__).resolve().parents[1] / ".local/bin/stockfish",
            ]
        )
        for value in candidates:
            if value and (found := shutil.which(str(Path(value).expanduser()))):
                return str(Path(found).resolve())
        raise ValueError(
            "Stockfish executable unavailable. Install stockfish or set config --engine PATH."
        )
