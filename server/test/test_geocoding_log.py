"""The geocoding request log must not contain the API key (CodeQL py/clear-text-logging-sensitive-data)."""
import os
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools_server"))

from services.geocoding import geocode_location  # noqa: E402

KEY = "k-123-not-a-real-key"


class _Response:
    def raise_for_status(self):
        return None

    def json(self):
        return [{"lat": "1.5", "lon": "2.5", "display_name": "Somewhere"}]


class _Client:
    def __init__(self):
        self.urls = []

    def get(self, url, headers=None):
        self.urls.append(url)
        return _Response()


class GeocodingLog(unittest.TestCase):
    def test_key_is_sent_but_not_logged(self):
        client = _Client()
        with self.assertLogs("tools.geocoding", level="INFO") as logs:
            result = geocode_location(client, "Seattle", "https://geo.example/json?address={location}&key={api_key}", "ua", KEY)
        self.assertEqual((result.lat, result.lon), (1.5, 2.5))
        self.assertIn(KEY, client.urls[0])
        self.assertNotIn(KEY, "\n".join(logs.output))
        self.assertIn("key=***", "\n".join(logs.output))

    def test_url_without_key_placeholder_is_logged_as_is(self):
        client = _Client()
        with self.assertLogs("tools.geocoding", level="INFO") as logs:
            geocode_location(client, "Seattle", "https://geo.example/search?q={location}", "ua")
        self.assertIn("https://geo.example/search?q=Seattle", "\n".join(logs.output))


class HttpClientLogLevel(unittest.TestCase):
    def test_httpx_request_lines_are_off(self):
        """httpx logs full request URLs (with key= and appid=) at INFO; the tools server turns that off."""
        import logging

        import app

        with unittest.mock.patch.dict(os.environ, {"LOG_LEVEL": "DEBUG"}):
            app._setup_logging()
        for name in ("httpx", "httpcore"):
            self.assertFalse(logging.getLogger(name).isEnabledFor(logging.INFO), name)


if __name__ == "__main__":
    unittest.main()
