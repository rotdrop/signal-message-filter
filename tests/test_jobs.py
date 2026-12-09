import tempfile
import unittest
from pathlib import Path

from signal_message_filter.jobs import JobStore


class JobStoreTests(unittest.TestCase):
    def test_persists_and_reloads_jobs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "jobs.json")
            store = JobStore(path)
            store.put("job", {"uploaded": True})
            restored = JobStore(path)
            self.assertIn("job", restored)
            self.assertTrue(restored.jobs["job"]["uploaded"])


if __name__ == "__main__":
    unittest.main()
