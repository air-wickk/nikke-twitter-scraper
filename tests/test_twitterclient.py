import json
import time
import unittest
from unittest.mock import Mock

from twitterclient import TwitterClient


def syndication_page(entry):
    data = {
        "props": {
            "pageProps": {
                "timeline": {
                    "entries": [entry],
                },
            },
        },
    }
    return (
        '<script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(data)}"
        "</script>"
    )


class SyndicationTimelineTests(unittest.TestCase):
    def test_parser_falls_back_to_entry_id_and_text(self):
        entry = {
            "type": "tweet",
            "entry_id": "tweet-2128415012146553025",
            "content": {
                "tweet": {
                    "text": "Timeline text",
                    "created_at": "Thu Dec 03 09:04:17 +0000 2026",
                },
            },
        }

        payloads = TwitterClient._parse_syndication_timeline(
            syndication_page(entry),
        )

        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0][0], "2128415012146553025")
        self.assertEqual(payloads[0][1]["full_text"], "Timeline text")

    def test_fetch_uses_syndication_endpoint_and_returns_bot_shape(self):
        entry = {
            "type": "tweet",
            "entry_id": "tweet-2128415012146553025",
            "content": {
                "tweet": {
                    "id_str": "2128415012146553025",
                    "text": "Timeline text",
                    "created_at": "Thu Dec 03 09:04:17 +0000 2026",
                },
            },
        }
        response = Mock(text=syndication_page(entry))
        client = TwitterClient()
        client.http.get = Mock(return_value=response)

        tweets = client._fetch_profile_tweets_sync("@NIKKE_en", limit=1)

        client.http.get.assert_called_once()
        self.assertIn(
            "https://syndication.twitter.com/srv/timeline-profile/"
            "screen-name/NIKKE_en?lang=en",
            client.http.get.call_args.args[0],
        )
        self.assertEqual(
            client.http.get.call_args.kwargs,
            {"timeout": 20},
        )
        self.assertEqual(tweets[0].id, "2128415012146553025")
        self.assertEqual(tweets[0].text, "Timeline text")
        self.assertEqual(tweets[0].author.username, "NIKKE_en")
        self.assertIsNotNone(tweets[0].created_on)

    def test_rate_limit_cooldown_uses_cache_without_requesting(self):
        client = TwitterClient()
        payload = {"full_text": "Cached tweet"}
        client._syndication_cache["NIKKE_en"] = [
            ("2128415012146553025", payload),
        ]
        client._syndication_retry_at["NIKKE_en"] = time.monotonic() + 60
        client.http.get = Mock()

        tweets = client._fetch_profile_tweets_sync("NIKKE_en", limit=1)

        client.http.get.assert_not_called()
        self.assertEqual(tweets[0].text, "Cached tweet")

    def test_retry_delay_backs_off_for_repeated_rate_limits(self):
        response = Mock(headers={})

        self.assertEqual(
            TwitterClient._syndication_retry_delay(response, 1),
            300,
        )
        self.assertEqual(
            TwitterClient._syndication_retry_delay(response, 2),
            600,
        )
        self.assertEqual(
            TwitterClient._syndication_retry_delay(response, 10),
            3600,
        )


if __name__ == "__main__":
    unittest.main()
