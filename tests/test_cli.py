"""
tests/test_cli.py — Tests for the Murmurate Click CLI.

Uses Click's CliRunner for isolated, no-subprocess testing of every command.
The run command is not tested here since it requires a full async stack with
database, transports, and plugins — that belongs in integration tests.
"""

import click as _click
import pytest
from click.testing import CliRunner

from murmurate.cli import (
    _is_loopback_host,
    _require_token_for_nonloopback,
    cli,
)


@pytest.fixture
def runner():
    return CliRunner()


def test_cli_version(runner):
    """--version flag should print the package version and exit cleanly."""
    result = runner.invoke(cli, ["--version"])
    assert result.exit_code == 0
    assert "murmurate" in result.output.lower() or "0." in result.output


def test_cli_help(runner):
    """--help flag should describe the tool and list subcommands."""
    result = runner.invoke(cli, ["--help"])
    assert result.exit_code == 0
    assert "Murmurate" in result.output


def test_plugins_list(runner):
    """plugins list should enumerate all bundled plugins including duckduckgo and wikipedia."""
    result = runner.invoke(cli, ["plugins", "list"])
    assert result.exit_code == 0
    assert "duckduckgo" in result.output
    assert "wikipedia" in result.output


def test_plugins_info(runner):
    """plugins info <name> should print plugin details for a known plugin."""
    result = runner.invoke(cli, ["plugins", "info", "duckduckgo"])
    assert result.exit_code == 0
    assert "duckduckgo" in result.output


def test_plugins_info_not_found(runner):
    """plugins info for an unknown plugin should report it was not found."""
    result = runner.invoke(cli, ["plugins", "info", "nonexistent"])
    assert result.exit_code == 0
    assert "not found" in result.output


def test_personas_list_empty(runner, tmp_path):
    """personas list should report no personas when the directory is empty."""
    result = runner.invoke(cli, ["personas", "list", "--config-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "No personas" in result.output


def test_personas_add(runner, tmp_path):
    """personas add should create a JSON file for the new persona."""
    result = runner.invoke(
        cli,
        ["personas", "add", "tester", "-s", "cooking", "-s", "travel", "--config-dir", str(tmp_path)],
    )
    assert result.exit_code == 0
    assert "Created persona" in result.output
    # Verify the persona file was written to the personas subdirectory
    assert (tmp_path / "personas" / "tester.json").exists()


def test_personas_list_after_add(runner, tmp_path):
    """personas list should show a persona that was previously added."""
    # Add first
    runner.invoke(
        cli,
        ["personas", "add", "alice", "-s", "history", "-s", "science", "--config-dir", str(tmp_path)],
    )
    # Then list
    result = runner.invoke(cli, ["personas", "list", "--config-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "alice" in result.output


def test_status_not_running(runner, tmp_path):
    """status should report daemon is not running when no PID file exists."""
    result = runner.invoke(cli, ["status", "--config-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "not running" in result.output


def test_status_running(runner, tmp_path):
    """status should report the PID when a PID file is present."""
    pid_file = tmp_path / "murmurate.pid"
    pid_file.write_text("12345")
    result = runner.invoke(cli, ["status", "--config-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "12345" in result.output


def test_stop_command_not_running(runner, tmp_path):
    """stop command should report daemon not running when no PID file exists."""
    result = runner.invoke(cli, ["stop", "--config-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "not running" in result.output.lower()


def test_stop_command_with_stale_pid(runner, tmp_path):
    """stop command should handle a stale PID file gracefully."""
    pid_file = tmp_path / "murmurate.pid"
    # Use a PID that almost certainly doesn't exist
    pid_file.write_text("999999999")
    result = runner.invoke(cli, ["stop", "--config-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "not running" in result.output.lower()


def test_history_command_no_db(runner, tmp_path):
    """history command should report no history when database doesn't exist."""
    result = runner.invoke(cli, ["history", "--config-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "No session history" in result.output


def test_history_command_with_n(runner, tmp_path):
    """history -n should accept a custom count and exit cleanly."""
    result = runner.invoke(cli, ["history", "-n", "20", "--config-dir", str(tmp_path)])
    assert result.exit_code == 0


def test_stats_command_no_db(runner, tmp_path):
    """stats command should report no data when database doesn't exist."""
    result = runner.invoke(cli, ["stats", "--config-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "No session data" in result.output


def test_stats_command_with_days(runner, tmp_path):
    """stats -d should accept a custom number of days and exit cleanly."""
    result = runner.invoke(cli, ["stats", "-d", "30", "--config-dir", str(tmp_path)])
    assert result.exit_code == 0


def test_start_command_help(runner):
    """start --help should describe the daemon foreground mode."""
    result = runner.invoke(cli, ["start", "--help"])
    assert result.exit_code == 0
    assert "daemon" in result.output.lower() or "launchd" in result.output.lower()


def test_install_daemon_help(runner):
    """install-daemon --help should describe service installation."""
    result = runner.invoke(cli, ["install-daemon", "--help"])
    assert result.exit_code == 0
    assert "daemon" in result.output.lower()


def test_uninstall_daemon_help(runner):
    """uninstall-daemon --help should describe service removal."""
    result = runner.invoke(cli, ["uninstall-daemon", "--help"])
    assert result.exit_code == 0


# ---------------------------------------------------------------------------
# Bind-address / token safety guard (security: refuse unauthenticated non-loopback bind)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host,expected",
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("localhost", True),
        ("LocalHost", True),
        ("", True),
        (None, True),
        ("0.0.0.0", False),
        ("::", False),
        ("192.168.1.50", False),
        ("100.64.0.1", False),
    ],
)
def test_is_loopback_host(host, expected):
    assert _is_loopback_host(host) is expected


def test_guard_allows_loopback_without_token():
    # Loopback bind with no token is the safe default — must not raise.
    _require_token_for_nonloopback("127.0.0.1", None)
    _require_token_for_nonloopback("localhost", "")
    _require_token_for_nonloopback(None, None)


def test_guard_allows_nonloopback_with_token():
    # Non-loopback bind is permitted only when a token is supplied.
    _require_token_for_nonloopback("0.0.0.0", "s3cret-token")
    _require_token_for_nonloopback("192.168.1.50", "s3cret-token")


def test_guard_rejects_nonloopback_without_token():
    with pytest.raises(_click.ClickException):
        _require_token_for_nonloopback("0.0.0.0", None)
    with pytest.raises(_click.ClickException):
        _require_token_for_nonloopback("0.0.0.0", "")
    with pytest.raises(_click.ClickException):
        _require_token_for_nonloopback("192.168.1.50", None)


def test_api_command_refuses_unauthenticated_wildcard_bind(runner):
    """`murmurate api --host 0.0.0.0` with no token must fail closed before binding."""
    result = runner.invoke(cli, ["api", "--host", "0.0.0.0"])
    assert result.exit_code != 0
    assert "without an auth token" in result.output


def test_start_api_refuses_unauthenticated_wildcard_bind(runner):
    """`murmurate start --api --api-host 0.0.0.0` with no token must fail closed."""
    result = runner.invoke(cli, ["start", "--api", "--api-host", "0.0.0.0"])
    assert result.exit_code != 0
    assert "without an auth token" in result.output


# ---------------------------------------------------------------------------
# Auto-generated token on loopback (security fix: the API must never run
# with no auth at all, even on the loopback default — see api/auth.py)
# ---------------------------------------------------------------------------


def test_start_api_loopback_auto_generates_token(runner, tmp_path, monkeypatch):
    """`murmurate start --api` with no --api-token on the loopback default
    must auto-generate and persist a token rather than running with none."""
    monkeypatch.setattr(
        "murmurate.cli.asyncio.run", lambda coro: coro.close()
    )

    result = runner.invoke(cli, ["start", "--api", "--config-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output

    token_file = tmp_path / "api_token"
    assert token_file.exists()
    assert token_file.read_text().strip()


def test_api_command_loopback_auto_generates_token(runner, tmp_path, monkeypatch):
    """`murmurate api` with no --api-token on the loopback default must
    auto-generate and persist a token rather than running with none."""
    monkeypatch.setattr(
        "murmurate.cli.asyncio.run", lambda coro: coro.close()
    )

    result = runner.invoke(cli, ["api", "--config-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output

    token_file = tmp_path / "api_token"
    assert token_file.exists()
    assert token_file.read_text().strip()


def test_start_api_loopback_respects_explicit_token(runner, tmp_path, monkeypatch):
    """An explicit --api-token must be used as-is, not overridden by
    auto-generation, and no token file should be written in that case."""
    monkeypatch.setattr(
        "murmurate.cli.asyncio.run", lambda coro: coro.close()
    )

    result = runner.invoke(
        cli,
        [
            "start",
            "--api",
            "--config-dir", str(tmp_path),
            "--api-token", "operator-supplied-token",
        ],
    )
    assert result.exit_code == 0, result.output
    assert not (tmp_path / "api_token").exists()


def test_start_api_wildcard_bind_does_not_auto_generate_token(runner, tmp_path):
    """A non-loopback bind with no explicit token must still fail closed —
    auto-generation is deliberately scoped to the loopback default only, so
    a LAN-exposed listener is never silently provisioned with a token the
    operator didn't ask for."""
    result = runner.invoke(
        cli,
        ["start", "--api", "--api-host", "0.0.0.0", "--config-dir", str(tmp_path)],
    )
    assert result.exit_code != 0
    assert not (tmp_path / "api_token").exists()


def test_run_refuses_when_daemon_pid_file_is_live(runner, tmp_path, monkeypatch):
    """A foreground `run` must not start while the daemon is running (doubles the rate)."""
    called = []
    monkeypatch.setattr("murmurate.cli.asyncio.run", lambda coro: (called.append(1), coro.close()))
    monkeypatch.setattr(
        "murmurate.daemon.lifecycle.check_already_running", lambda pid_file: True
    )
    result = runner.invoke(cli, ["run", "-n", "1", "--config-dir", str(tmp_path)])
    assert result.exit_code == 1
    assert "already running" in result.output
    assert not called
