import pytest

from every_travel import cli, smoke
from every_travel.providers.gateway import ProviderGateway
from every_travel.providers.mock import MockProvider


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch):
    # Never read the developer's real .env during tests.
    monkeypatch.setattr(cli, "load_dotenv", lambda *a, **k: False)
    monkeypatch.setattr(smoke, "load_dotenv", lambda *a, **k: False)


def test_mock_only_by_default():
    providers, notes = cli.build_providers(use_duffel=False, allow_live=False)
    assert len(providers) == 1 and isinstance(providers[0], MockProvider) and notes == []


def test_duffel_without_token_falls_back_to_mock(monkeypatch):
    monkeypatch.delenv("DUFFEL_ACCESS_TOKEN", raising=False)
    providers, notes = cli.build_providers(use_duffel=True, allow_live=False)
    assert [type(p) for p in providers] == [MockProvider]
    assert providers[0].include_flights and "not set" in notes[0]


def test_duffel_live_token_refused_without_flag(monkeypatch):
    monkeypatch.setenv("DUFFEL_ACCESS_TOKEN", "duffel_live_abc")
    with pytest.raises(cli.ConfigError, match="--allow-live"):
        cli.build_providers(use_duffel=True, allow_live=False)


def test_duffel_test_token_wires_gateway(monkeypatch):
    monkeypatch.setenv("DUFFEL_ACCESS_TOKEN", "duffel_test_abc")
    providers, notes = cli.build_providers(use_duffel=True, allow_live=False)
    mock, gateway = providers
    assert isinstance(mock, MockProvider) and not mock.include_flights
    assert isinstance(gateway, ProviderGateway) and gateway.name == "duffel"
    assert gateway.max_calls == cli.DUFFEL_MAX_CALLS
    assert "test mode" in notes[0]


def test_cli_duffel_flag_without_token_still_runs(monkeypatch, capsys):
    monkeypatch.delenv("DUFFEL_ACCESS_TOKEN", raising=False)
    assert cli.main(["PAR", "CAS", "2027-01-15", "--duffel"]) == 0
    out = capsys.readouterr().out
    assert "using mock flights" in out and "[cheapest]" in out


def test_smoke_skips_without_token(monkeypatch, capsys):
    monkeypatch.delenv("DUFFEL_ACCESS_TOKEN", raising=False)
    assert smoke.main([]) == 0
    assert "SKIPPED" in capsys.readouterr().out


def test_smoke_refuses_live_token(monkeypatch):
    monkeypatch.setenv("DUFFEL_ACCESS_TOKEN", "duffel_live_abc")
    assert smoke.main([]) == 2


def test_cli_modes_and_ride_limit(capsys):
    assert cli.main(["PAR", "CAS", "2027-01-15", "--max-legs", "1"]) == 0
    options = [line for line in capsys.readouterr().out.splitlines() if line.startswith("* ")]
    assert options == ["* PAR -> CAS by flight: 175 EUR, 3h00  [balanced, cheapest, fastest]"]
    assert cli.main(["PAR", "CAS", "2027-01-15", "--modes", "train,bus"]) == 0
    assert "No route found" in capsys.readouterr().out  # the mock only reaches CAS by air
    assert cli.main(["PAR", "CAS", "2027-01-15", "--modes", "boat"]) == 2
    assert "--modes takes" in capsys.readouterr().err
