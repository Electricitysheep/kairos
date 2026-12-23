"""AssetFeed provider: daily social mentions and sentiment index per asset.

API reference:
https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=kairos
"""

from __future__ import annotations

import os

import httpx
import pandas as pd

from kairos.data.providers.base import DataProviderError


class AssetFeedProvider:
    """Daily mention counts and sentiment index from AssetFeed.

    This is not a ``DataProvider``: that interface returns OHLCV prices and AssetFeed
    has none. Do not feed these series to the backtester as prices.

    Token format is "class:identifier", e.g. "crypto:bitcoin", "stock:AAPL",
    "etf:SPY", "forex:EUR-USD". Requires an API key (ASSETFEED_API_KEY env var).
    """

    BASE_URL = "https://api.assetfeed.com/api/v2"
    ASSET_CLASSES = ("crypto", "stock", "etf", "forex", "commodity")

    def __init__(self, api_key: str = ""):
        self.api_key = api_key or os.environ.get("ASSETFEED_API_KEY", "")

    async def fetch_sentiment(self, token: str, days: int = 7) -> pd.DataFrame:
        """Fetch daily mentions and sentiment index for one asset.

        Args:
            token: Asset as "class:identifier".
            days: Length of the window, a value the API accepts (3, 7, 14, 30, ...).

        Returns:
            DataFrame indexed by date (UTC) with columns mentions and sentiment_index
            (0 = very bearish, 100 = very bullish). The index is NaN on a day with too
            few posts to tell, which is not a zero. The latest date can be a couple of
            days behind today.

        Raises:
            DataProviderError: Bad token, no key, request failure or no data.
        """
        asset_class, _, identifier = token.partition(":")
        if asset_class not in self.ASSET_CLASSES or not identifier:
            raise DataProviderError(
                f"Expected class:identifier with class one of {', '.join(self.ASSET_CLASSES)}, got: {token}"
            )
        if not self.api_key:
            raise DataProviderError("AssetFeed API key required. Set ASSETFEED_API_KEY environment variable.")

        columns: dict[str, pd.Series] = {}
        reason = ""
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {self.api_key}"}) as client:
            for kind, column in (("mentions", "mentions"), ("index", "sentiment_index")):
                params: dict[str, str | int] = {
                    "class": asset_class,
                    "identifier": identifier,
                    "kind": kind,
                    "days": days,
                }
                try:
                    r = await client.get(f"{self.BASE_URL}/get_chart_data", params=params, timeout=30)
                except httpx.HTTPError as e:
                    raise DataProviderError(f"AssetFeed request failed: {e}") from e

                if r.status_code == 422:  # the asset has no data of this kind
                    reason = self._error_message(r)
                    continue
                if r.status_code == 401:
                    raise DataProviderError("AssetFeed rejected the API key")
                if r.status_code == 403:
                    raise DataProviderError(f"AssetFeed refused the request (403): {self._error_message(r)}")
                if r.status_code == 429:
                    raise DataProviderError("AssetFeed request limit reached, try again later")
                if r.status_code >= 400:
                    raise DataProviderError(f"AssetFeed API error ({r.status_code}): {self._error_message(r)}")

                try:
                    series = r.json()["data"]["series"]
                    columns[column] = pd.Series(
                        [point["value"] for point in series],
                        index=pd.to_datetime([point["date"] for point in series]),
                        dtype="float64",
                    )
                except (ValueError, KeyError, TypeError, OverflowError) as e:
                    raise DataProviderError(f"Unexpected AssetFeed response for {token}") from e

        df = pd.DataFrame(columns, columns=["mentions", "sentiment_index"], dtype="float64").sort_index()
        if df.empty:
            raise DataProviderError(f"No AssetFeed data for {token}" + (f": {reason}" if reason else ""))
        df.index.name = "date"
        return df

    @staticmethod
    def _error_message(response: httpx.Response) -> str:
        try:
            return str(response.json()["error"]["message"])
        except (ValueError, KeyError, TypeError):
            return ""

    async def health_check(self) -> bool:
        return bool(self.api_key)
