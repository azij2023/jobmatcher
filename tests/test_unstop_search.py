import io
import json
import unittest
from contextlib import nullcontext
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from collectors.live_job_collector import fetch_live_unstop_jobs


class UnstopSearchTests(unittest.TestCase):
    def test_searches_cover_additional_analytics_roles(self):
        requests = []
        response_data = json.dumps({"data": {"data": []}}).encode("utf-8")

        def open_feed(request, timeout):
            requests.append(request.full_url)
            return nullcontext(io.BytesIO(response_data))

        with patch("collectors.live_job_collector.urllib.request.urlopen", side_effect=open_feed):
            self.assertEqual(fetch_live_unstop_jobs(), [])

        searches = {
            (parse_qs(urlsplit(url).query)["opportunity"][0],
             parse_qs(urlsplit(url).query)["searchTerm"][0])
            for url in requests
        }
        self.assertTrue({
            ("jobs", "business analyst"),
            ("jobs", "marketing analyst"),
            ("jobs", "operations analyst"),
            ("jobs", "people analytics"),
            ("jobs", "financial analyst"),
            ("jobs", "supply chain analyst"),
            ("internships", "business analyst"),
            ("internships", "marketing analyst"),
            ("internships", "operations analyst"),
            ("internships", "people analytics"),
            ("internships", "financial analyst"),
            ("internships", "supply chain analyst"),
        }.issubset(searches))


if __name__ == "__main__":
    unittest.main()
