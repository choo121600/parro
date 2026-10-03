"""Unit tests for the opt-in local media-load runner (no LiveKit connection)."""

from __future__ import annotations

import asyncio
import signal

import pytest

from tests.run_media_load import (
    CliReportError,
    LoadConfigError,
    close_publishers,
    is_loopback_url,
    new_room_ids,
    parse_final_cli_report,
    stop_cli_process,
    validate_config,
)


def _table(rows: list[str]) -> str:
    return "\n".join(f"│ {row} │" for row in rows)


def _subscriber_row(
    subscriber_id: int,
    tracks: str = "2/0",
    bitrate: str = "96.9kbps",
    loss: str = "0 (0%)",
    error: str = "-",
) -> str:
    return f"Sub {subscriber_id} │ {tracks} │ {bitrate} │ {loss} │ {error}"


def _summary(rows: list[str], total: str) -> str:
    track_details = "Track loading:\n" + _table([
        "Tester │ Track │ Kind │ Pkts. │ Bitrate │ Pkt. Loss",
        "Sub 0 │ TR_A │ audio │ 173 │ 27.1kbps │ 0 (0%)",
        "Sub 0 │ TR_B │ audio │ 172 │ 24.2kbps │ 0 (0%)",
    ])
    subscriber_summaries = "Subscriber summaries:\n" + _table([
        "Tester │ Tracks │ Bitrate │ Total Pkt. Loss │ Error",
        *rows,
        total,
    ])
    return f"{track_details}\n{subscriber_summaries}"


def _cli_output(rows: list[str], total: str) -> str:
    return _summary(rows, total)


def test_parse_final_cli_table_validates_every_go_subscriber_receipt():
    report = parse_final_cli_report(
        _cli_output(
            [_subscriber_row(0), _subscriber_row(1, bitrate="1.2mbps", loss="2 (0.1%)")],
            "Total │ 4/0 │ 1.3mbps │ 2 (0.1%) │ 0",
        ),
        requested_subscribers=2,
    )

    assert report["subscriber_receipts"] == 2
    assert report["audio_track_subscriptions"] == 4
    subscribers = report["subscribers"]
    assert subscribers[0]["received_bitrate_bps"] == 96_900
    assert subscribers[1]["packet_loss"] == 2
    assert report["total"]["packet_loss_percent"] == 0.1


def test_parse_final_cli_table_rejects_missing_subscriber_receipts():
    output = _cli_output([_subscriber_row(0)], "Total │ 2/0 │ 96.9kbps │ 0 (0%) │ 0")
    with pytest.raises(CliReportError, match="1 unique subscriber receipts in final Subscriber summaries; expected 2"):
        parse_final_cli_report(output, requested_subscribers=2)


def test_parse_final_cli_table_requires_summary_header_not_track_detail():
    output = "Track loading:\n" + _table([
        "Tester │ Track │ Kind │ Pkts. │ Bitrate │ Pkt. Loss",
        "Sub 0 │ TR_A │ audio │ 173 │ 27.1kbps │ 0 (0%)",
        "Sub 0 │ TR_B │ audio │ 172 │ 24.2kbps │ 0 (0%)",
        "Total │ 2 │ 50kbps │ 0 (0%) │ -",
    ])
    with pytest.raises(CliReportError, match="no Subscriber summaries header"):
        parse_final_cli_report(output, requested_subscribers=1)


def test_parse_final_cli_table_does_not_inherit_old_receipt_for_missing_client():
    output = _summary([_subscriber_row(0), _subscriber_row(1)], "Total │ 4/0 │ 193.8kbps │ 0 (0%) │ 0")
    output += "\n" + _cli_output([_subscriber_row(0)], "Total │ 2/0 │ 96.9kbps │ 0 (0%) │ 0")
    with pytest.raises(CliReportError, match="1 unique subscriber receipts in final Subscriber summaries; expected 2"):
        parse_final_cli_report(output, requested_subscribers=2)


def test_parse_final_cli_table_rejects_duplicate_subscriber_ids():
    output = _summary(
        [_subscriber_row(0), _subscriber_row(0), _subscriber_row(1)],
        "Total │ 6/0 │ 290.7kbps │ 0 (0%) │ 0",
    )
    with pytest.raises(CliReportError, match="duplicate subscriber receipt for Sub 0 in final Subscriber summaries"):
        parse_final_cli_report(output, requested_subscribers=2)


def test_parse_final_cli_table_requires_subscriber_ids_starting_at_zero():
    output = _summary(
        [_subscriber_row(1), _subscriber_row(2)],
        "Total │ 4/0 │ 193.8kbps │ 0 (0%) │ 0",
    )
    with pytest.raises(CliReportError, match=r"IDs must be 0\.\.1"):
        parse_final_cli_report(output, requested_subscribers=2)


@pytest.mark.parametrize(
    ("total_tracks", "total_loss", "message"),
    [("3/0", "0 (0%)", "expected 4/0"), ("4/0", "2 (0.1%)", "does not match subscriber sum")],
)
def test_parse_final_cli_table_reconciles_total_tracks_and_packet_loss(total_tracks, total_loss, message):
    output = _summary(
        [_subscriber_row(0, loss="1 (0.1%)"), _subscriber_row(1)],
        f"Total │ {total_tracks} │ 193.8kbps │ {total_loss} │ 0",
    )
    with pytest.raises(CliReportError, match=message):
        parse_final_cli_report(output, requested_subscribers=2)


@pytest.mark.parametrize(
    ("tracks", "bitrate", "message"),
    [("1/0", "96.9kbps", "expected 2/0"), ("2/0", "0kbps", "zero media bitrate")],
)
def test_parse_final_cli_table_rejects_missing_or_zero_media(tracks, bitrate, message):
    output = _summary(
        [_subscriber_row(0, tracks=tracks, bitrate=bitrate)],
        "Total │ 2/0 │ 96.9kbps │ 0 (0%) │ 0",
    )
    with pytest.raises(CliReportError, match=message):
        parse_final_cli_report(output, requested_subscribers=1)


def test_parse_final_cli_table_rejects_subscriber_and_total_error_fields():
    with pytest.raises(CliReportError, match="Sub 0 CLI error field is not empty"):
        parse_final_cli_report(
            _summary([_subscriber_row(0, error="decode failed")], "Total │ 2/0 │ 96.9kbps │ 0 (0%) │ 0"),
            requested_subscribers=1,
        )
    with pytest.raises(CliReportError, match="Total CLI error field is not empty"):
        parse_final_cli_report(
            _summary([_subscriber_row(0)], "Total │ 2/0 │ 96.9kbps │ 0 (0%) │ summary failed"),
            requested_subscribers=1,
        )


@pytest.mark.parametrize("url", ["ws://localhost:43780", "wss://127.0.0.7:443", "ws://[::1]:43780"])
def test_loopback_url_accepts_only_local_addresses(url):
    assert is_loopback_url(url)


@pytest.mark.parametrize(
    "url",
    ["", "ws://example.com:43780", "wss://8.8.8.8", "ws://127.0.0.1:99999", "ws://user:pass@localhost:43780"],
)
def test_loopback_url_rejects_remote_or_malformed_addresses(url):
    assert not is_loopback_url(url)


def test_new_room_ids_are_exactly_three_unique_uuid_values():
    rooms = new_room_ids()
    assert len(rooms) == 3
    assert len(set(rooms)) == 3
    assert all(len(room) == 32 and all(char in "0123456789abcdef" for char in room) for room in rooms)


def test_configuration_requires_opt_in_loopback_credentials_and_bounded_load(tmp_path):
    cli = tmp_path / "lk"
    cli.write_text("executable fixture")
    cli.chmod(0o755)
    environment = {"LIVEKIT_API_KEY": "devkey", "LIVEKIT_API_SECRET": "secret"}
    config = validate_config(
        run=True,
        cli_path=str(cli),
        url="ws://localhost:43780",
        subscribers=10,
        duration_seconds=5,
        num_per_second=10,
        environment=environment,
    )
    assert config.subscribers == 10
    assert config.duration_seconds == 5

    with pytest.raises(LoadConfigError, match="--run"):
        validate_config(
            run=False, cli_path=str(cli), url="ws://localhost:43780", subscribers=10,
            duration_seconds=5, num_per_second=10, environment=environment,
        )
    with pytest.raises(LoadConfigError, match="credentials"):
        validate_config(
            run=True, cli_path=str(cli), url="ws://localhost:43780", subscribers=10,
            duration_seconds=5, num_per_second=10, environment={},
        )
    for field, value in (("subscribers", 151), ("duration_seconds", 21), ("num_per_second", 0)):
        values = {"subscribers": 10, "duration_seconds": 5, "num_per_second": 10}
        values[field] = value
        with pytest.raises(LoadConfigError):
            validate_config(
                run=True, cli_path=str(cli), url="ws://localhost:43780", environment=environment, **values,
            )


class _FakeCliProcess:
    def __init__(self, pid: int):
        self.pid = pid
        self.returncode = None
        self.exited = asyncio.Event()

    async def wait(self):
        await self.exited.wait()
        return self.returncode


@pytest.mark.asyncio
async def test_cli_cleanup_gracefully_stops_process_group_with_fake():
    process = _FakeCliProcess(123)
    signals = []
    group = {123}

    def send_group(pgid, signum):
        signals.append(signum)
        if signum == signal.SIGTERM:
            process.returncode = 0
            process.exited.set()
            group.discard(pgid)

    await stop_cli_process(process, grace_seconds=0.1, signal_group=send_group, group_exists=lambda pid: pid in group)
    assert signals == [signal.SIGTERM]
    assert process.returncode == 0


@pytest.mark.asyncio
async def test_cli_cleanup_does_not_probe_or_signal_an_already_exited_process():
    process = _FakeCliProcess(789)
    process.returncode = 0

    def forbidden(*_args):
        raise AssertionError("must not inspect or signal a process group after its CLI exited")

    await stop_cli_process(process, signal_group=forbidden, group_exists=forbidden)


@pytest.mark.asyncio
async def test_cli_cleanup_escalates_to_sigkill_when_graceful_stop_stalls():
    process = _FakeCliProcess(456)
    signals = []
    group = {456}

    def send_group(pgid, signum):
        signals.append(signum)
        if signum == signal.SIGKILL:
            process.returncode = -signal.SIGKILL
            process.exited.set()
            group.discard(pgid)

    await stop_cli_process(
        process,
        grace_seconds=0.01,
        kill_wait_seconds=0.1,
        signal_group=send_group,
        group_exists=lambda pid: pid in group,
        sleep=asyncio.sleep,
    )
    assert signals == [signal.SIGTERM, signal.SIGKILL]
    assert process.returncode == -signal.SIGKILL


@pytest.mark.asyncio
async def test_publisher_cleanup_closes_each_fake_and_continues_after_error():
    closed = []

    class FakePublisher:
        def __init__(self, name, fails=False):
            self.name = name
            self.fails = fails

        async def close(self):
            closed.append(self.name)
            if self.fails:
                raise RuntimeError("fixture failure")

    errors = await close_publishers([FakePublisher("one", fails=True), FakePublisher("two")], [])
    assert closed == ["one", "two"]
    assert errors == ["RuntimeError"]
