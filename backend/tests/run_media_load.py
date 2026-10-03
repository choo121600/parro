"""Opt-in, loopback-only LiveKit transport load probe; requires official `lk` CLI."""

from __future__ import annotations

import argparse
import asyncio
import gc
import ipaddress
import json
import os
import re
import signal
import subprocess
import uuid
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

if __package__:
    from .rtc_probe_publisher import tone
else:
    from rtc_probe_publisher import tone

from app.media.live import LiveKitPublisher


ROOM_COUNT = 3
DEFAULT_SUBSCRIBERS = 150
MAX_SUBSCRIBERS = 150
DEFAULT_DURATION_SECONDS = 20
MAX_DURATION_SECONDS = 20
DEFAULT_NUM_PER_SECOND = 25
MAX_NUM_PER_SECOND = 150
MAX_CLI_STDOUT_BYTES = 16 * 1024 * 1024
MAX_CLI_RSS_BYTES = 1536 * 1024 * 1024
CLI_STARTUP_ALLOWANCE_SECONDS = 15
RUN_ALLOWANCE_SECONDS = 30
CLI_STOP_GRACE_SECONDS = 5
CLI_KILL_WAIT_SECONDS = 5
PUBLISHER_CLOSE_TIMEOUT_SECONDS = 6

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_SUBSCRIBER_LABEL = re.compile(r"Sub\s+(\d+)", re.IGNORECASE)
_TRACK_PAIR = re.compile(r"(\d+)\s*/\s*(\d+)")
_BITRATE = re.compile(r"^\s*([\d,]+(?:\.\d+)?)\s*(bps|kbps|mbps)\b", re.IGNORECASE)
_PACKET_LOSS = re.compile(r"^\s*([\d,]+)\s*\(\s*(\d+(?:\.\d+)?)\s*%\s*\)\s*$")


class LoadConfigError(ValueError):
    """The explicit local load-test configuration is unsafe or out of bounds."""


class CliReportError(ValueError):
    """The official CLI output did not prove the requested media receipts."""


@dataclass(frozen=True)
class LoadConfig:
    cli_path: str
    url: str
    api_key: str
    api_secret: str
    subscribers: int = DEFAULT_SUBSCRIBERS
    duration_seconds: int = DEFAULT_DURATION_SECONDS
    num_per_second: int = DEFAULT_NUM_PER_SECOND


@dataclass(frozen=True)
class SubscriberReceipt:
    subscriber_id: int
    audio_tracks: int
    video_tracks: int
    received_bitrate: str
    received_bitrate_bps: float
    packet_loss: int
    packet_loss_percent: float


@dataclass(frozen=True)
class TotalReceipt:
    audio_tracks: int
    video_tracks: int
    received_bitrate: str
    received_bitrate_bps: float
    packet_loss: int
    packet_loss_percent: float


def is_loopback_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if parsed.scheme not in ("ws", "wss") or not host or parsed.username or parsed.password:
            return False
        if parsed.query or parsed.fragment:
            return False
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            return False
        if host.lower().rstrip(".") == "localhost":
            return True
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_config(
    *,
    run: bool,
    cli_path: str | None,
    url: str | None,
    subscribers: int,
    duration_seconds: int,
    num_per_second: int,
    environment: Mapping[str, str] | None = None,
) -> LoadConfig:
    if not run:
        raise LoadConfigError("refusing to run without the explicit --run flag")
    env = os.environ if environment is None else environment
    api_key = env.get("LIVEKIT_API_KEY", "")
    api_secret = env.get("LIVEKIT_API_SECRET", "")
    if not api_key or not api_secret:
        raise LoadConfigError("LiveKit credentials LIVEKIT_API_KEY and LIVEKIT_API_SECRET must be set in the environment")
    if not url or not is_loopback_url(url):
        raise LoadConfigError("--url must be a loopback ws:// or wss:// LiveKit address")
    if not cli_path:
        raise LoadConfigError("an explicit --lk-cli path is required")
    binary = Path(cli_path).expanduser().resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise LoadConfigError("--lk-cli must name an executable file")
    if isinstance(subscribers, bool) or not 1 <= subscribers <= MAX_SUBSCRIBERS:
        raise LoadConfigError(f"--subscribers must be between 1 and {MAX_SUBSCRIBERS}")
    if isinstance(duration_seconds, bool) or not 5 <= duration_seconds <= MAX_DURATION_SECONDS:
        raise LoadConfigError(f"--duration must be between 5 and {MAX_DURATION_SECONDS} seconds")
    if isinstance(num_per_second, bool) or not 1 <= num_per_second <= MAX_NUM_PER_SECOND:
        raise LoadConfigError(f"--num-per-second must be between 1 and {MAX_NUM_PER_SECOND}")
    return LoadConfig(
        cli_path=str(binary),
        url=url,
        api_key=api_key,
        api_secret=api_secret,
        subscribers=subscribers,
        duration_seconds=duration_seconds,
        num_per_second=num_per_second,
    )


def _table_cells(line: str) -> list[str] | None:
    line = _ANSI_ESCAPE.sub("", line).strip()
    if "│" in line:
        cells = [cell.strip() for cell in line.split("│")]
    elif "|" in line:
        cells = [cell.strip() for cell in line.split("|")]
    else:
        return None
    while cells and not cells[0]:
        cells.pop(0)
    while cells and not cells[-1]:
        cells.pop()
    return cells


def _parse_tracks(cells: list[str]) -> tuple[int, int, int]:
    if len(cells) < 5:
        raise CliReportError("subscriber summary row is missing track, bitrate, loss, or error columns")
    tracks = _TRACK_PAIR.fullmatch(cells[1])
    if tracks is None:
        raise CliReportError(f"invalid track receipt {cells[1]!r}")
    bitrate = _BITRATE.match(cells[2])
    if bitrate is None:
        raise CliReportError(f"invalid received bitrate {cells[2]!r}")
    value = Decimal(bitrate.group(1).replace(",", ""))
    multiplier = {"bps": 1, "kbps": 1_000, "mbps": 1_000_000}[bitrate.group(2).lower()]
    bitrate_bps = float(value * multiplier)
    if bitrate_bps <= 0:
        raise CliReportError("subscriber received zero media bitrate")
    if _PACKET_LOSS.fullmatch(cells[3]) is None:
        raise CliReportError("summary row is missing CLI packet-loss data")
    return int(tracks.group(1)), int(tracks.group(2)), bitrate_bps


def _packet_loss(cells: list[str]) -> tuple[int, float]:
    if len(cells) >= 4:
        loss = _PACKET_LOSS.fullmatch(cells[3])
        if loss:
            return int(loss.group(1).replace(",", "")), float(loss.group(2))
    raise CliReportError("summary row is missing CLI packet-loss data")


def _is_subscriber_summary_header(cells: list[str]) -> bool:
    normalized = [" ".join(cell.lower().split()) for cell in cells]
    return normalized[:5] == ["tester", "tracks", "bitrate", "total pkt. loss", "error"]


def _require_no_cli_error(cells: list[str], subject: str) -> None:
    if len(cells) < 5:
        error = "missing"
    elif subject == "Total":
        if cells[4] == "0":
            return
        error = cells[4]
    elif cells[4] == "-":
        return
    else:
        error = cells[4] if len(cells) >= 5 else "missing"
    raise CliReportError(f"{subject} CLI error field is not empty: {error!r}")


def _receipt(cells: list[str], subscriber_id: int | None = None) -> SubscriberReceipt | TotalReceipt:
    subject = f"Sub {subscriber_id}" if subscriber_id is not None else "Total"
    _require_no_cli_error(cells, subject)
    audio_tracks, video_tracks, bitrate_bps = _parse_tracks(cells)
    if subscriber_id is not None and (audio_tracks != 2 or video_tracks != 0):
        raise CliReportError(
            f"Sub {subscriber_id} received {audio_tracks} audio/{video_tracks} video tracks; expected 2/0"
        )
    loss, loss_percent = _packet_loss(cells)
    bitrate_text = cells[2].strip()
    if subscriber_id is None:
        return TotalReceipt(audio_tracks, video_tracks, bitrate_text, bitrate_bps, loss, loss_percent)
    return SubscriberReceipt(subscriber_id, audio_tracks, video_tracks, bitrate_text, bitrate_bps, loss, loss_percent)


def parse_final_cli_report(text: str, requested_subscribers: int) -> dict[str, object]:
    """Read the final Subscriber summaries table; ignore per-track detail rows."""
    lines = text.splitlines()
    headers: list[int] = []
    for line_number, line in enumerate(lines):
        cells = _table_cells(line)
        if cells and _is_subscriber_summary_header(cells):
            headers.append(line_number)
    if not headers:
        raise CliReportError("official CLI output has no Subscriber summaries header")

    header_line = headers[-1]
    final_total_line: int | None = None
    total_cells: list[str] | None = None
    final_rows: dict[int, list[str]] = {}
    for line_number in range(header_line + 1, len(lines)):
        cells = _table_cells(lines[line_number])
        if not cells:
            continue
        if cells[0].lower() == "total":
            final_total_line, total_cells = line_number, cells
            break
        match = _SUBSCRIBER_LABEL.fullmatch(cells[0])
        if match is None:
            continue
        subscriber_id = int(match.group(1))
        if subscriber_id in final_rows:
            raise CliReportError(f"duplicate subscriber receipt for Sub {subscriber_id} in final Subscriber summaries")
        final_rows[subscriber_id] = cells
    if final_total_line is None or total_cells is None:
        raise CliReportError("final Subscriber summaries table has no Total row")

    if len(final_rows) != requested_subscribers:
        raise CliReportError(
            f"CLI reported {len(final_rows)} unique subscriber receipts in final Subscriber summaries; "
            f"expected {requested_subscribers}"
        )
    expected_ids = set(range(requested_subscribers))
    if set(final_rows) != expected_ids:
        raise CliReportError(
            f"final Subscriber summaries IDs must be 0..{requested_subscribers - 1}; got {sorted(final_rows)}"
        )

    receipts: list[SubscriberReceipt] = []
    for subscriber_id, cells in sorted(final_rows.items()):
        parsed = _receipt(cells, subscriber_id)
        assert isinstance(parsed, SubscriberReceipt)
        receipts.append(parsed)
    total = _receipt(total_cells)
    assert isinstance(total, TotalReceipt)
    expected_audio_tracks = requested_subscribers * 2
    if total.audio_tracks != expected_audio_tracks or total.video_tracks != 0:
        raise CliReportError(
            f"final Total row reports {total.audio_tracks}/{total.video_tracks} tracks; "
            f"expected {expected_audio_tracks}/0"
        )
    subscriber_packet_loss = sum(receipt.packet_loss for receipt in receipts)
    if total.packet_loss != subscriber_packet_loss:
        raise CliReportError(
            f"final Total packet loss {total.packet_loss} does not match subscriber sum {subscriber_packet_loss}"
        )
    return {
        "requested_subscribers": requested_subscribers,
        "subscriber_receipts": len(receipts),
        "audio_track_subscriptions": sum(receipt.audio_tracks for receipt in receipts),
        "subscribers": [asdict(receipt) for receipt in receipts],
        "total": asdict(total),
    }


def new_room_ids() -> list[str]:
    return [uuid.uuid4().hex for _ in range(ROOM_COUNT)]


def _process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def stop_cli_process(
    process,
    *,
    grace_seconds: float = CLI_STOP_GRACE_SECONDS,
    kill_wait_seconds: float = CLI_KILL_WAIT_SECONDS,
    signal_group=os.killpg,
    group_exists=_process_group_exists,
    sleep=asyncio.sleep,
) -> None:
    """Stop one CLI process group; SIGKILL and reap it if graceful exit stalls."""
    pid = process.pid
    if pid is None or process.returncode is not None:
        return
    try:
        signal_group(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass

    loop = asyncio.get_running_loop()
    deadline = loop.time() + grace_seconds
    if process.returncode is None:
        try:
            await asyncio.wait_for(process.wait(), timeout=max(0.01, grace_seconds))
        except asyncio.TimeoutError:
            pass
    while group_exists(pid) and loop.time() < deadline:
        await sleep(min(0.1, max(0, deadline - loop.time())))
    if group_exists(pid):
        try:
            signal_group(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await asyncio.wait_for(process.wait(), timeout=kill_wait_seconds)
        kill_deadline = loop.time() + kill_wait_seconds
        while group_exists(pid) and loop.time() < kill_deadline:
            await sleep(min(0.1, max(0, kill_deadline - loop.time())))
        if group_exists(pid):
            raise RuntimeError(f"could not reap CLI process group {pid}")
    elif process.returncode is None:
        await asyncio.wait_for(process.wait(), timeout=kill_wait_seconds)


@dataclass
class CliRun:
    room: str
    command: list[str]
    process: asyncio.subprocess.Process
    stdout: str = ""
    returncode: int | None = None
    stdout_truncated: bool = False


async def _read_cli_stdout(state: CliRun) -> str:
    assert state.process.stdout is not None
    captured = bytearray()
    try:
        while True:
            chunk = await state.process.stdout.read(64 * 1024)
            if not chunk:
                return captured.decode("utf-8", errors="replace")
            remaining = MAX_CLI_STDOUT_BYTES - len(captured)
            if len(chunk) > remaining:
                captured.extend(chunk[:max(0, remaining)])
                state.stdout_truncated = True
                raise RuntimeError(f"{state.room} CLI stdout exceeded the {MAX_CLI_STDOUT_BYTES}-byte bound")
            captured.extend(chunk)
    finally:
        state.stdout = captured.decode("utf-8", errors="replace")


async def collect_cli(state: CliRun, timeout_seconds: float) -> tuple[int, str]:
    stdout_task = asyncio.create_task(_read_cli_stdout(state))
    wait_task = asyncio.create_task(state.process.wait())
    try:
        done, _ = await asyncio.wait(
            {stdout_task, wait_task}, timeout=timeout_seconds, return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            raise TimeoutError(f"{state.room} lk load-test exceeded {timeout_seconds:g}s")
        if stdout_task in done:
            stdout_task.result()
        state.returncode = await asyncio.wait_for(wait_task, timeout=5)
        state.stdout = await asyncio.wait_for(stdout_task, timeout=5)
        return state.returncode, state.stdout
    except BaseException:
        await stop_cli_process(state.process)
        raise
    finally:
        for task in (stdout_task, wait_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(stdout_task, wait_task, return_exceptions=True)


def read_combined_cli_rss(pids: list[int]) -> int:
    if not pids:
        return 0
    result = subprocess.run(
        ["ps", "-o", "pid=,rss=", "-p", ",".join(str(pid) for pid in pids)],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode != 0:
        raise RuntimeError("could not sample owned lk CLI RSS with ps")
    rss_kib = 0
    seen: set[int] = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) == 2:
            pid, rss = int(fields[0]), int(fields[1])
            if pid in pids:
                seen.add(pid)
                rss_kib += rss
    return rss_kib * 1024


async def sample_local_livekit_stats() -> dict[str, object]:
    try:
        process = await asyncio.create_subprocess_exec(
            "docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as error:
        return {"available": False, "reason": f"docker stats unavailable ({type(error).__name__})"}
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=5)
    except asyncio.TimeoutError:
        process.kill()
        try:
            await asyncio.wait_for(process.wait(), timeout=1)
        except asyncio.TimeoutError:
            return {"available": False, "reason": "docker stats process could not be reaped after timeout"}
        return {"available": False, "reason": "docker stats timed out after 5s"}
    if process.returncode != 0:
        return {
            "available": False,
            "reason": "docker stats failed",
            "details": stderr.decode("utf-8", errors="replace")[-1_000:],
        }
    rows = [line for line in stdout.decode("utf-8", errors="replace").splitlines() if "livekit" in line.lower()]
    if not rows:
        return {"available": False, "reason": "no running Docker container name contains 'livekit'"}
    return {"available": True, "sample": "\n".join(rows)}


async def _publish_loop(publisher: LiveKitPublisher, en_pcm: bytes, ko_pcm: bytes) -> None:
    async def allowed() -> bool:
        return True

    while True:
        await asyncio.gather(
            publisher.publish("en", en_pcm, allowed),
            publisher.publish("ko", ko_pcm, allowed),
        )


async def close_publishers(publishers: list[LiveKitPublisher], producer_tasks: list[asyncio.Task]) -> list[str]:
    for task in producer_tasks:
        if not task.done():
            task.cancel()
    errors: list[str] = []
    for publisher in publishers:
        try:
            await asyncio.wait_for(publisher.close(), timeout=PUBLISHER_CLOSE_TIMEOUT_SECONDS)
        except Exception as error:
            errors.append(type(error).__name__)
    if producer_tasks:
        try:
            await asyncio.wait_for(
                asyncio.gather(*producer_tasks, return_exceptions=True),
                timeout=PUBLISHER_CLOSE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            errors.append("publisher producer shutdown timeout")
    gc.collect()
    return errors


def _build_cli_command(config: LoadConfig, room: str) -> list[str]:
    return [
        config.cli_path,
        "load-test",
        "--url", config.url,
        "--room", room,
        "--duration", f"{config.duration_seconds}s",
        "--subscribers", str(config.subscribers),
        "--num-per-second", str(config.num_per_second),
    ]


async def run_load(config: LoadConfig) -> tuple[dict[str, object], int]:
    room_ids = new_room_ids()
    room_names = [f"parro-{room_id}" for room_id in room_ids]
    report: dict[str, object] = {
        "status": "failed",
        "evidence_scope": "Official lk Go SDK subscribers receive native LiveKitPublisher media; not browser, physical-device, provider, or full-app acceptance.",
        "cli_path": config.cli_path,
        "url": config.url,
        "duration_seconds": config.duration_seconds,
        "native_publishers": len(room_names),
        "publisher_sample_rate_hz": 24_000,
        "publisher_channels": 1,
        "native_tracks_per_room": ["parro-en (440 Hz)", "parro-ko (880 Hz)"],
        "subscribers_per_room_requested": config.subscribers,
        "subscribers_total_requested": ROOM_COUNT * config.subscribers,
        "audio_track_subscriptions_requested": ROOM_COUNT * config.subscribers * 2,
        "rooms": [],
        "livekit_docker_stats": {"available": False, "reason": "not sampled"},
    }
    room_reports = [
        {
            "room": room_name,
            "subscribers_requested": config.subscribers,
            "cli_command": _build_cli_command(config, room_name),
            "cli_stdout": "",
            "cli_stdout_truncated": False,
            "cli_exit_code": None,
            "receipt": None,
        }
        for room_name in room_names
    ]
    report["rooms"] = room_reports

    publishers: list[LiveKitPublisher] = []
    producer_tasks: list[asyncio.Task] = []
    cli_runs: list[CliRun] = []
    cli_tasks: dict[asyncio.Task, tuple[int, dict[str, object]]] = {}
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, shutdown.set)
            installed_signals.append(sig)
        except (NotImplementedError, RuntimeError):
            pass

    child_env = os.environ.copy()
    child_env["LIVEKIT_URL"] = config.url
    child_env["LIVEKIT_API_KEY"] = config.api_key
    child_env["LIVEKIT_API_SECRET"] = config.api_secret
    for provider_key in ("OPENAI_API_KEY", "GEMINI_API_KEY"):
        child_env.pop(provider_key, None)
    backend = Path(__file__).resolve().parents[1]
    en_pcm = tone(440)
    ko_pcm = tone(880)
    failure: str | None = None

    try:
        publishers = [LiveKitPublisher(config.url, config.api_key, config.api_secret, room_id) for room_id in room_ids]
        start_results = await asyncio.wait_for(
            asyncio.gather(*(publisher.start() for publisher in publishers), return_exceptions=True), timeout=16,
        )
        start_errors = [result for result in start_results if isinstance(result, BaseException)]
        if start_errors:
            raise RuntimeError(f"native publisher startup failed: {type(start_errors[0]).__name__}")
        if shutdown.is_set():
            raise RuntimeError("load test interrupted by SIGINT/SIGTERM")

        async def publish_pair(publisher: LiveKitPublisher) -> None:
            async def allowed() -> bool:
                return True

            await asyncio.gather(
                publisher.publish("en", en_pcm, allowed),
                publisher.publish("ko", ko_pcm, allowed),
            )

        initial_results = await asyncio.wait_for(
            asyncio.gather(*(publish_pair(publisher) for publisher in publishers), return_exceptions=True), timeout=10,
        )
        initial_errors = [result for result in initial_results if isinstance(result, BaseException)]
        if initial_errors:
            raise RuntimeError(f"native publisher first media send failed: {type(initial_errors[0]).__name__}")
        if shutdown.is_set():
            raise RuntimeError("load test interrupted by SIGINT/SIGTERM")
        producer_tasks = [asyncio.create_task(_publish_loop(publisher, en_pcm, ko_pcm)) for publisher in publishers]

        ramp_seconds = (config.subscribers + config.num_per_second - 1) // config.num_per_second
        cli_timeout = config.duration_seconds + ramp_seconds + CLI_STARTUP_ALLOWANCE_SECONDS
        for room_name, room_report in zip(room_names, room_reports, strict=True):
            if shutdown.is_set():
                raise RuntimeError("load test interrupted by SIGINT/SIGTERM")
            command = _build_cli_command(config, room_name)
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=backend,
                env=child_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=None,
                start_new_session=(os.name == "posix"),
            )
            state = CliRun(room_name, command, process)
            cli_runs.append(state)
            task = asyncio.create_task(collect_cli(state, cli_timeout))
            cli_tasks[task] = (len(cli_runs) - 1, room_report)

        report["livekit_docker_stats"] = await sample_local_livekit_stats()
        deadline = loop.time() + config.duration_seconds + ramp_seconds + RUN_ALLOWANCE_SECONDS
        pending = set(cli_tasks)
        peak_cli_rss_bytes = 0
        while pending:
            if shutdown.is_set():
                raise RuntimeError("load test interrupted by SIGINT/SIGTERM")
            for task in producer_tasks:
                if task.done():
                    task.result()
                    raise RuntimeError("native publisher stopped unexpectedly")
            if loop.time() >= deadline:
                raise TimeoutError("overall load-test deadline exceeded")
            pids = [state.process.pid for state in cli_runs if state.process.returncode is None and state.process.pid is not None]
            rss_bytes = await asyncio.to_thread(read_combined_cli_rss, pids)
            peak_cli_rss_bytes = max(peak_cli_rss_bytes, rss_bytes)
            report["lk_cli_peak_rss_bytes"] = peak_cli_rss_bytes
            if rss_bytes > MAX_CLI_RSS_BYTES:
                raise RuntimeError(
                    f"owned lk CLI RSS exceeded the 1.5 GiB aggregate limit ({rss_bytes} bytes)"
                )
            done, pending = await asyncio.wait(pending, timeout=0.5, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                index, room_report = cli_tasks[task]
                state = cli_runs[index]
                returncode, stdout = task.result()
                room_report["cli_stdout"] = stdout
                room_report["cli_exit_code"] = returncode
                room_report["cli_stdout_truncated"] = state.stdout_truncated
                if returncode != 0:
                    raise RuntimeError(f"{state.room} lk load-test exited with status {returncode}")
                room_report["receipt"] = parse_final_cli_report(stdout, config.subscribers)

        report["status"] = "passed"
    except Exception as error:
        failure = f"{type(error).__name__}: {error}"
        report["error"] = failure
    finally:
        cleanup_errors: list[str] = []
        stop_results = await asyncio.gather(
            *(stop_cli_process(state.process) for state in cli_runs),
            return_exceptions=True,
        )
        for state, result in zip(cli_runs, stop_results, strict=True):
            if isinstance(result, BaseException):
                cleanup_errors.append(f"lk {state.room}: {type(result).__name__}")
            if state.returncode is None:
                state.returncode = state.process.returncode
        for task, (index, room_report) in cli_tasks.items():
            if not task.done():
                task.cancel()
            result = await asyncio.gather(task, return_exceptions=True)
            state = cli_runs[index]
            room_report["cli_stdout"] = state.stdout
            room_report["cli_stdout_truncated"] = state.stdout_truncated
            room_report["cli_exit_code"] = state.returncode
            if result and isinstance(result[0], BaseException) and not failure:
                failure = f"{type(result[0]).__name__}: {result[0]}"
        publisher_errors = await close_publishers(publishers, producer_tasks)
        cleanup_errors.extend(f"publisher: {error}" for error in publisher_errors)
        report["cli_processes_completed"] = sum(state.returncode == 0 for state in cli_runs)
        report["subscriber_receipts_total"] = sum(
            room_report["receipt"]["subscriber_receipts"]
            for room_report in room_reports
            if room_report["receipt"] is not None
        )
        report["audio_track_subscriptions_received"] = sum(
            room_report["receipt"]["audio_track_subscriptions"]
            for room_report in room_reports
            if room_report["receipt"] is not None
        )
        del en_pcm, ko_pcm
        gc.collect()
        report["cleanup_errors"] = cleanup_errors
        if cleanup_errors:
            report["status"] = "failed"
            failure = "; ".join(filter(None, (failure, "cleanup errors: " + ", ".join(cleanup_errors))))
        for sig in installed_signals:
            loop.remove_signal_handler(sig)

    if failure:
        report["status"] = "failed"
        report["error"] = failure
        return report, 1
    return report, 0


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="required opt-in; never connects without it")
    parser.add_argument("--lk-cli", help="explicit path to checksum-verified official lk binary")
    parser.add_argument("--url", help="local ws:// or wss:// LiveKit URL; remote hosts are rejected")
    parser.add_argument("--subscribers", type=int, default=DEFAULT_SUBSCRIBERS)
    parser.add_argument("--duration", type=int, default=DEFAULT_DURATION_SECONDS, help="seconds (5–20)")
    parser.add_argument("--num-per-second", type=int, default=DEFAULT_NUM_PER_SECOND)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _argument_parser()
    args = parser.parse_args(argv)
    try:
        config = validate_config(
            run=args.run,
            cli_path=args.lk_cli,
            url=args.url,
            subscribers=args.subscribers,
            duration_seconds=args.duration,
            num_per_second=args.num_per_second,
        )
    except LoadConfigError as error:
        parser.error(str(error))
    report, exit_code = asyncio.run(run_load(config))
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
