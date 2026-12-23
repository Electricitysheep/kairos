"""Tests for the AssetFeed provider and the `kairos sentiment` command."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pandas as pd
import pytest
from typer.testing import CliRunner

from kairos.cli.app import app
from kairos.data.providers.assetfeed import AssetFeedProvider
from kairos.data.providers.base import DataProviderError

# Seven days ending the day before yesterday: AssetFeed data is not same-day.
DAYS = [(date.today() - timedelta(days=offset)).isoformat() for offset in range(8, 1, -1)]
MENTIONS = [120, 135, 128, 60, 0, 150, 142]
INDEX = [55, 58, None, 47, 49, 0, 61]


def _response(kind: str, values: list, status_code: int = 200) -> httpx.Response:
    body = {
        "success": True,
        "data": {
            "asset": {"class": "crypto", "identifier": "bitcoin", "name": "Bitcoin"},
            "kind": kind,
            "days": 7,
            "series": [{"date": d, "value": v} for d, v in zip(DAYS, values)],
        },
        "meta": None,
    }
    return httpx.Response(status_code, json=body)


def _error(status_code: int, message: str = "no data") -> httpx.Response:
    return httpx.Response(status_code, json={"success": False, "error": {"message": message}})


def _patch_client(*responses):
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.get = AsyncMock(side_effect=list(responses))
    return patch("kairos.data.providers.assetfeed.httpx.AsyncClient", return_value=client), client


def _fetch(*responses, token="crypto:bitcoin"):
    patcher, client = _patch_client(*responses)
    with patcher:
        df = asyncio.run(AssetFeedProvider(api_key="test-key").fetch_sentiment(token))
    return df, client


def test_returns_seven_days_and_asks_for_no_more():
    df, client = _fetch(_response("mentions", MENTIONS), _response("index", INDEX))

    assert list(df.columns) == ["mentions", "sentiment_index"]
    assert list(df.index) == list(pd.to_datetime(DAYS))
    assert df["mentions"].iloc[-1] == 142
    assert df["sentiment_index"].iloc[-1] == 61

    params = [call.kwargs["params"] for call in client.get.call_args_list]
    assert [p["kind"] for p in params] == ["mentions", "index"]
    assert all(p["days"] == 7 and p["class"] == "crypto" and p["identifier"] == "bitcoin" for p in params)
    assert client.get.call_args_list[0].args[0].endswith("/get_chart_data")


def test_sends_key_from_environment(monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "env-key")
    patcher, client = _patch_client(_response("mentions", MENTIONS), _response("index", INDEX))
    with patcher as factory:
        asyncio.run(AssetFeedProvider().fetch_sentiment("stock:AAPL"))
    assert factory.call_args.kwargs["headers"] == {"Authorization": "Bearer env-key"}


def test_null_index_stays_missing_and_zero_stays_zero():
    df, _ = _fetch(_response("mentions", MENTIONS), _response("index", INDEX))

    assert df["mentions"].iloc[4] == 0
    assert pd.isna(df["sentiment_index"].iloc[2])
    assert df["sentiment_index"].iloc[5] == 0


def test_one_kind_without_data_leaves_its_column_empty():
    df, _ = _fetch(_response("mentions", MENTIONS), _error(422))

    assert len(df) == 7
    assert df["sentiment_index"].isna().all()


def test_no_data_for_either_kind_raises_with_reason():
    with pytest.raises(DataProviderError, match="not tracked"):
        _fetch(_error(422, "not tracked"), _error(422, "not tracked"))


@pytest.mark.parametrize("status, message", [(401, "rejected"), (429, "limit"), (500, "500")])
def test_http_errors_are_wrapped(status, message):
    with pytest.raises(DataProviderError, match=message):
        _fetch(_error(status))


def test_network_error_is_wrapped():
    with pytest.raises(DataProviderError, match="request failed"):
        _fetch(httpx.ConnectError("boom"))


def test_unexpected_body_is_wrapped():
    with pytest.raises(DataProviderError, match="Unexpected"):
        _fetch(httpx.Response(200, text="<html></html>"))


def test_number_too_large_for_a_float_is_wrapped():
    huge = _response("mentions", [10**400] + MENTIONS[1:])
    with pytest.raises(DataProviderError, match="Unexpected"):
        _fetch(huge)


def test_refused_request_shows_the_reason_not_a_key_error():
    with pytest.raises(DataProviderError, match=r"refused the request \(403\): window too long"):
        _fetch(_error(403, "window too long"))


def test_coin_ticker_is_sent_as_typed():
    _, client = _fetch(
        _response("mentions", MENTIONS), _response("index", INDEX), token="crypto:BTC"
    )
    assert client.get.call_args_list[0].kwargs["params"]["identifier"] == "BTC"


@pytest.mark.parametrize("token", ["bitcoin", "bond:x", "stock:"])
def test_token_must_name_a_known_class(token):
    with pytest.raises(DataProviderError, match="class:identifier"):
        _fetch(token=token)


def test_missing_key_raises(monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)
    with pytest.raises(DataProviderError, match="ASSETFEED_API_KEY"):
        asyncio.run(AssetFeedProvider().fetch_sentiment("crypto:bitcoin"))


def test_health_check_reflects_api_key(monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)
    assert asyncio.run(AssetFeedProvider(api_key="k").health_check()) is True
    assert asyncio.run(AssetFeedProvider().health_check()) is False


def test_cli_prints_the_days_with_blank_cells(monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "env-key")
    patcher, _ = _patch_client(_response("mentions", MENTIONS), _response("index", INDEX))
    with patcher:
        result = CliRunner().invoke(app, ["sentiment", "crypto:bitcoin"])

    assert result.exit_code == 0, result.output
    rows = {line.split()[1]: line.split()[3:-1:2] for line in result.output.splitlines() if DAYS[0][:4] in line[:8]}
    assert rows[DAYS[2]] == ["128", "-"]
    assert rows[DAYS[4]] == ["0", "49"]
    assert rows[DAYS[5]] == ["150", "0"]


def test_cli_reports_errors(monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)
    result = CliRunner().invoke(app, ["sentiment", "crypto:bitcoin"])

    assert result.exit_code == 1
    assert "ASSETFEED_API_KEY" in result.output
