import datetime
import io
import json
import unittest
from unittest.mock import patch

from collectors.live_job_collector import fetch_live_himalayas_jobs, fetch_live_remotive_jobs


class KeylessSourceTests(unittest.TestCase):
    def test_himalayas_search_includes_india_eligible_worldwide_role(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        posted = int((now - datetime.timedelta(hours=1)).timestamp())
        expires = int((now + datetime.timedelta(days=10)).timestamp())
        record = {
            "guid": "himalayas-role-1",
            "title": "Junior Data Analyst",
            "companyName": "Example Ltd",
            "locationRestrictions": [],
            "description": "Freshers welcome. 0 years experience required.",
            "applicationLink": "https://himalayas.app/companies/example/jobs/junior-data-analyst",
            "pubDate": posted,
            "expiryDate": expires,
        }
        payload = json.dumps({"jobs": [record]}).encode()
        with patch("collectors.live_job_collector.urllib.request.urlopen", side_effect=lambda *_args, **_kwargs: io.BytesIO(payload)) as request:
            jobs = fetch_live_himalayas_jobs(max_pages=1)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["posted_at_source"], "updated_at")
        self.assertEqual(jobs[0]["location"], "Remote (Worldwide)")
        self.assertTrue(all("/jobs/api/search?" in call.args[0].full_url for call in request.call_args_list))
        self.assertTrue(all("country=IN" in call.args[0].full_url for call in request.call_args_list))

    def test_remotive_does_not_invent_date_for_undated_role(self):
        payload = json.dumps({"jobs": [{
            "url": "https://remotive.com/remote-jobs/example",
            "title": "Data Analyst",
            "company_name": "Example Ltd",
            "candidate_required_location": "Worldwide",
            "description": "Freshers welcome. 0 years experience required.",
        }]}).encode()
        with patch("collectors.live_job_collector.urllib.request.urlopen", side_effect=lambda *_args, **_kwargs: io.BytesIO(payload)):
            self.assertEqual(fetch_live_remotive_jobs(), [])


if __name__ == "__main__":
    unittest.main()
