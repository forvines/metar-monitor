#!/usr/bin/env python3
"""Regression tests for AviationWeather.gov API requests."""

import io
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from metar_api_client import APIRequestFailed, METARAPIClient


class TestMETARAPIClient(unittest.TestCase):
    def setUp(self):
        self.client = METARAPIClient(max_retries=3, base_delay=0, jitter=0)

    @patch.object(METARAPIClient, "_make_request")
    def test_taf_request_does_not_send_metar_only_hours(self, request):
        tafs = [{"icaoId": "KSEA", "rawTAF": "TAF KSEA"}]
        request.return_value = tafs

        self.assertEqual(
            self.client.fetch_taf_data(["KSEA", "KTCM"], hours=12), tafs
        )
        request.assert_called_once_with(
            "https://aviationweather.gov/api/data/taf"
            "?ids=KSEA,KTCM&format=json"
        )

    @patch.object(METARAPIClient, "_make_request")
    def test_metar_request_still_sends_hours(self, request):
        request.return_value = [{"icaoId": "KSEA"}]

        self.client.fetch_metar_data(["KSEA"], hours=2)

        request.assert_called_once_with(
            "https://aviationweather.gov/api/data/metar"
            "?ids=KSEA&format=json&hours=2"
        )

    @patch("metar_api_client.time.sleep")
    @patch("metar_api_client.urllib.request.urlopen")
    def test_http_400_reports_error_and_does_not_retry(self, urlopen, sleep):
        urlopen.side_effect = HTTPError(
            "https://aviationweather.gov/api/data/taf",
            400,
            "Bad Request",
            {},
            io.BytesIO(b"Invalid parameter: hours"),
        )

        with self.assertRaises(APIRequestFailed) as error:
            self.client._make_request(
                "https://aviationweather.gov/api/data/taf?ids=KSEA"
            )

        self.assertIn("HTTP 400", str(error.exception))
        self.assertIn("Invalid parameter: hours", str(error.exception))
        urlopen.assert_called_once()
        sleep.assert_not_called()

    @patch("metar_api_client.time.sleep")
    @patch("metar_api_client.urllib.request.urlopen")
    def test_http_503_is_retried(self, urlopen, sleep):
        failed = HTTPError(
            "https://aviationweather.gov/api/data/taf",
            503,
            "Service Unavailable",
            {},
            io.BytesIO(b"Temporary failure"),
        )
        successful = Mock(status=200)
        successful.read.return_value = b'[{"icaoId": "KSEA"}]'
        urlopen.side_effect = [failed, successful]

        result = self.client._make_request(
            "https://aviationweather.gov/api/data/taf?ids=KSEA"
        )

        self.assertEqual(result, [{"icaoId": "KSEA"}])
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once()

    @patch("metar_api_client.urllib.request.urlopen")
    def test_http_204_returns_empty_list(self, urlopen):
        response = Mock(status=204)
        response.read.return_value = b""
        urlopen.return_value = response

        self.assertEqual(
            self.client._make_request(
                "https://aviationweather.gov/api/data/taf?ids=KSEA"
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()
