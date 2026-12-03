#!/usr/bin/env python3
"""将 hermetic 单元测试按稳定轮询分片并行执行并合并覆盖率，缩短 CI 单测耗时。"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Sequence


def extract_collected_nodeids(stdout: str) -> list[str]:
    """从 `pytest --collect-only -q` 输出中提取合法测试节点 ID。"""
    nodeids: list[str] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or "::" not in line:
            continue
        file_part = line.split("::", 1)[0]
        if file_part.endswith(".py"):
            nodeids.append(line)
    return nodeids


def partition_nodeids(nodeids: Sequence[str], workers: int) -> list[list[str]]:
    """按固定间隔轮询切分节点，将同类 DB/迁移/纯单测均匀分布到每个分片。"""
    if workers < 1:
        raise ValueError(f"workers must be >= 1, got {workers}")
    if not nodeids:
        return []
    worker_count = min(workers, len(nodeids))
    shards = [list(nodeids[index::worker_count]) for index in range(worker_count)]
    total = sum(len(shard) for shard in shards)
    if total != len(nodeids):
        raise AssertionError(f"shard count mismatch: {total} != {len(nodeids)}")
    return shards


def collect_nodeids(*, marker: str, targets: Sequence[str]) -> list[str]:
    cmd = [sys.executable, "-m", "pytest", "--collect-only", "-q"]
    if marker:
        cmd.extend(["-m", marker])
    cmd.extend(targets)
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        if result.stdout:
            sys.stdout.write(result.stdout)
        if result.stderr:
            sys.stderr.write(result.stderr)
        raise SystemExit(result.returncode)
    nodeids = extract_collected_nodeids(result.stdout)
    if not nodeids:
        raise SystemExit("No pytest tests collected for parallel shard execution")
    return nodeids


def _build_shard_command(
    *,
    argsfile: Path,
    basetemp: Path,
    cache_dir: Path,
    marker: str,
    durations: int,
    timeout: int,
    coverage: bool,
) -> list[str]:
    if coverage:
        cmd = [sys.executable, "-m", "coverage", "run", "-m", "pytest"]
    else:
        cmd = [sys.executable, "-m", "pytest"]
    cmd.extend(["-q", f"--basetemp={basetemp}", "-o", f"cache_dir={cache_dir}"])
    if marker:
        cmd.extend(["-m", marker])
    if durations > 0:
        cmd.append(f"--durations={durations}")
    if timeout > 0:
        cmd.append(f"--timeout={timeout}")
    cmd.append(f"@{argsfile}")
    return cmd


def _cleanup_stale_coverage_files(cwd: Path) -> None:
    for path in [cwd / ".coverage", *cwd.glob(".coverage.shard*")]:
        if path.is_file():
            path.unlink()


def _combine_coverage(cwd: Path, shard_files: Sequence[Path]) -> int:
    existing = [str(path) for path in shard_files if path.is_file()]
    if not existing:
        sys.stderr.write("No shard coverage files were produced to combine.\n")
        return 1
    result = subprocess.run(
        [sys.executable, "-m", "coverage", "combine", *existing],
        cwd=cwd,
        check=False,
    )
    return int(result.returncode)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run pytest unit tests across parallel shards.")
    parser.add_argument("--workers", type=int, default=4, help="Number of parallel pytest shards.")
    parser.add_argument("-m", "--marker", default="not integration and not evidence", help="Pytest marker expression.")
    parser.add_argument("--durations", type=int, default=30, help="Passed through to pytest --durations.")
    parser.add_argument("--timeout", type=int, default=900, help="Passed through to pytest --timeout.")
    parser.add_argument("--coverage", action="store_true", help="Collect and combine coverage across shards.")
    parser.add_argument("--heartbeat-seconds", type=float, default=60.0, help="Progress log interval in seconds.")
    parser.add_argument("targets", nargs="*", help="Optional pytest file/directory targets.")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    cwd = Path.cwd()
    nodeids = collect_nodeids(marker=args.marker, targets=args.targets)
    shards = partition_nodeids(nodeids, args.workers)
    print(
        f"Collected {len(nodeids)} tests; running across {len(shards)} parallel shards "
        f"({', '.join(f'shard{idx}={len(shard)}' for idx, shard in enumerate(shards))}).",
        flush=True,
    )

    if args.coverage:
        _cleanup_stale_coverage_files(cwd)

    started_at = time.monotonic()
    shard_coverage_files: list[Path] = []
    exit_codes: dict[int, int] = {}
    finish_elapsed: dict[int, float] = {}

    with tempfile.TemporaryDirectory(prefix="pytest-parallel-shards-") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        processes: list[tuple[int, subprocess.Popen[str], Path]] = []
        log_handles = []
        try:
            for idx, shard_nodeids in enumerate(shards):
                argsfile = tmp_root / f"shard-{idx}.args"
                argsfile.write_text("\n".join(shard_nodeids) + "\n", encoding="utf-8")
                log_path = tmp_root / f"shard-{idx}.log"
                basetemp = tmp_root / f"basetemp-{idx}"
                cache_dir = tmp_root / f"cache-{idx}"

                env = os.environ.copy()
                env["PYTEST_XDIST_WORKER"] = f"shard{idx}"
                if args.coverage:
                    cov_file = cwd / f".coverage.shard{idx}"
                    shard_coverage_files.append(cov_file)
                    env["COVERAGE_FILE"] = str(cov_file)

                cmd = _build_shard_command(
                    argsfile=argsfile,
                    basetemp=basetemp,
                    cache_dir=cache_dir,
                    marker=args.marker,
                    durations=args.durations,
                    timeout=args.timeout,
                    coverage=args.coverage,
                )
                handle = log_path.open("w", encoding="utf-8")
                log_handles.append(handle)
                proc = subprocess.Popen(
                    cmd,
                    cwd=cwd,
                    env=env,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                processes.append((idx, proc, log_path))

            last_heartbeat = time.monotonic()
            while len(exit_codes) < len(processes):
                for idx, proc, _log_path in processes:
                    if idx in exit_codes:
                        continue
                    rc = proc.poll()
                    if rc is not None:
                        exit_codes[idx] = int(rc)
                        finish_elapsed[idx] = time.monotonic() - started_at
                        print(
                            f"[shard {idx}] finished with exit code {rc} in {finish_elapsed[idx]:.1f}s",
                            flush=True,
                        )
                if len(exit_codes) >= len(processes):
                    break
                now = time.monotonic()
                if args.heartbeat_seconds > 0 and now - last_heartbeat >= args.heartbeat_seconds:
                    running = [f"shard{idx}" for idx, _proc, _log_path in processes if idx not in exit_codes]
                    print(
                        f"Parallel pytest heartbeat ({now - started_at:.0f}s elapsed): "
                        f"{len(exit_codes)}/{len(processes)} done, still running: {', '.join(running)}",
                        flush=True,
                    )
                    last_heartbeat = now
                time.sleep(1.0)
        finally:
            for _idx, proc, _log_path in processes:
                if proc.poll() is None:
                    proc.terminate()
            for handle in log_handles:
                handle.close()

        for idx, _proc, log_path in processes:
            rc = exit_codes.get(idx, 1)
            elapsed = finish_elapsed.get(idx, time.monotonic() - started_at)
            print(f"\n========== Shard {idx} (exit={rc}, {elapsed:.1f}s) ==========", flush=True)
            sys.stdout.write(log_path.read_text(encoding="utf-8", errors="replace"))
            sys.stdout.flush()

    failed_shards = [idx for idx, rc in sorted(exit_codes.items()) if rc != 0]
    if args.coverage:
        combine_rc = _combine_coverage(cwd, shard_coverage_files)
        if combine_rc != 0:
            return combine_rc

    total_elapsed = time.monotonic() - started_at
    if failed_shards:
        print(
            f"\nParallel pytest failed in shards {failed_shards} after {total_elapsed:.1f}s.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    print(f"\nAll {len(shards)} parallel pytest shards passed in {total_elapsed:.1f}s.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
