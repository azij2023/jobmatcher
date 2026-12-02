import io
import json
import datetime
import unittest
from contextlib import nullcontext
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from collectors.live_job_collector import fetch_live_unstop_jobs


class UnstopSearchTests(unittest.TestCase):
    def test_uses_publisher_description_eligibility_and_exact_url(self):
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        record = {
            'id': 123, 'title': 'Data Analyst', 'status': 'LIVE', 'regn_open': 1,
            'approved_date': now, 'end_date': None,
            'organisation': {'name': 'Example'},
            'seo_url': 'https://unstop.com/jobs/data-analyst-example-123',
            'details': '<p>Analyze data with SQL and Python.</p>',
            'locations': [{'city': 'Bangalore'}],
            'jobDetail': {'timing': 'full_time', 'min_experience': None, 'max_experience': 2},
            'filters': [{'file_name': 'fresher'}],
        }
        response_data = json.dumps({'data': {'data': [record]}}).encode('utf-8')
        with patch('collectors.live_job_collector.urllib.request.urlopen',
                   side_effect=lambda *args, **kwargs: nullcontext(io.BytesIO(response_data))):
            jobs = fetch_live_unstop_jobs()
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job['url'], record['seo_url'])
        self.assertEqual(job['location'], 'Bangalore')
        self.assertIn('Analyze data with SQL and Python.', job['raw_description'])
        self.assertIn('Fresher eligible (Unstop eligibility tag)', job['raw_description'])
        self.assertEqual(job['min_years_experience'], 0)
        self.assertEqual(job['experience_source'], 'publisher')
        self.assertEqual(job['posted_at_source'], 'approved_date')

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
