import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from signal_message_filter.nextcloud import NextcloudClient


class NextcloudTests(unittest.TestCase):
    def test_file_id_sends_valid_propfind_xml(self):
        client = NextcloudClient("https://cloud.example", "bot", "password")
        response = (
            b'<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
            b'<d:response><d:propstat><d:prop><oc:fileid>42</oc:fileid></d:prop>'
            b'<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>'
            b'</d:multistatus>'
        )

        def request(method, url, data=None, headers=None):
            self.assertEqual(method, "PROPFIND")
            self.assertEqual(
                url, "https://cloud.example/remote.php/dav/files/bot/VoiceMessages/audio.mp3"
            )
            root = ET.fromstring(data)
            self.assertEqual(root.tag, "{DAV:}propfind")
            self.assertIsNotNone(
                root.find("{DAV:}prop/{http://owncloud.org/ns}fileid")
            )
            self.assertEqual(headers["Depth"], "0")
            self.assertEqual(headers["Content-Type"], "application/xml")
            return 207, response

        with patch.object(client, "_request", side_effect=request):
            self.assertEqual(client.file_id("VoiceMessages/audio.mp3"), 42)


if __name__ == "__main__":
    unittest.main()
