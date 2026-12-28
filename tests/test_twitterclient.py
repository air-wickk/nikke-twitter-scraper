import json
import unittest
from unittest.mock import Mock, patch

from requests import HTTPError

from twitterclient import TwitterClient


def syndication_page(entry):
    entries = entry if isinstance(entry, list) else [entry]
    data = {
        "props": {
            "pageProps": {
                "timeline": {
                    "entries": entries,
                },
            },
        },
    }
    return (
        '<script id="__NEXT_DATA__">'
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

        tweets = client._fetch_syndication_tweets_sync("@NIKKE_en", limit=1)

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

    def test_rate_limit_uses_retry_after_and_skips_requests_during_cooldown(self):
        client = TwitterClient()
        response = Mock(status_code=429, headers={})
        response.raise_for_status.side_effect = HTTPError(response=response)
        client.http.get = Mock(return_value=response)

        tweets = client._fetch_syndication_tweets_sync("NIKKE_en", limit=1)

        self.assertEqual(tweets, [])
        client.http.get.assert_called_once()
        self.assertEqual(client._syndication_failures["NIKKE_en"], 1)

        tweets = client._fetch_syndication_tweets_sync("NIKKE_en", limit=1)

        self.assertEqual(tweets, [])
        client.http.get.assert_called_once()

    def test_retry_delay_honors_header_and_backs_off_without_one(self):
        response_with_header = Mock(headers={"Retry-After": "120"})
        response_without_header = Mock(headers={})

        self.assertEqual(
            TwitterClient._syndication_retry_delay(response_with_header, 1),
            120,
        )
        self.assertEqual(
            TwitterClient._syndication_retry_delay(response_without_header, 1),
            900,
        )
        self.assertEqual(
            TwitterClient._syndication_retry_delay(response_without_header, 2),
            1800,
        )

    def test_retry_delay_prefers_rate_limit_reset_over_default_backoff(self):
        response = Mock(
            headers={
                "Date": "Mon, 28 Dec 2026 22:47:38 GMT",
                "x-rate-limit-reset": "1798498832",
            }
        )

        self.assertEqual(
            TwitterClient._syndication_retry_delay(response, 1),
            775,
        )

    def test_exhausted_quota_skips_requests_and_returns_cache_until_reset(self):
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
        response = Mock(
            text=syndication_page(entry),
            headers={
                "Date": "Mon, 28 Dec 2026 22:47:38 GMT",
                "x-rate-limit-limit": "30",
                "x-rate-limit-remaining": "0",
                "x-rate-limit-reset": "1798498832",
            },
        )
        response.raise_for_status = Mock()
        client = TwitterClient()
        client.http.get = Mock(return_value=response)

        tweets = client._fetch_syndication_tweets_sync("NIKKE_en", limit=1)
        cached_tweets = client._fetch_syndication_tweets_sync(
            "NIKKE_en",
            limit=1,
        )

        client.http.get.assert_called_once()
        self.assertEqual(tweets[0].id, "2128415012146553025")
        self.assertEqual(cached_tweets[0].id, "2128415012146553025")

    def test_rate_limit_429_uses_reset_header_and_falls_back_to_cache(self):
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
        ok_response = Mock(text=syndication_page(entry), headers={})
        ok_response.raise_for_status = Mock()
        limited_response = Mock(
            status_code=429,
            headers={
                "Date": "Mon, 28 Dec 2026 22:47:38 GMT",
                "x-rate-limit-reset": "1798498832",
            },
        )
        limited_response.raise_for_status.side_effect = HTTPError(
            response=limited_response
        )
        client = TwitterClient()
        client.http.get = Mock(side_effect=[ok_response, limited_response])

        first = client._fetch_syndication_tweets_sync("NIKKE_en", limit=1)
        second = client._fetch_syndication_tweets_sync("NIKKE_en", limit=1)

        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertEqual(client._syndication_failures["NIKKE_en"], 1)

    def test_fetch_returns_newest_tweets_when_timeline_starts_with_old_entries(self):
        def entry(tweet_id, created_at, text):
            return {
                "type": "tweet",
                "entry_id": f"tweet-{tweet_id}",
                "content": {
                    "tweet": {
                        "id_str": tweet_id,
                        "text": text,
                        "created_at": created_at,
                    },
                },
            }

        entries = [
            entry(
                "1904107446312030389",
                "Mon Mar 24 09:46:06 +0000 2025",
                "Old pinned tweet",
            ),
            entry(
                "2128415012146553025",
                "Thu Dec 03 09:04:17 +0000 2026",
                "Newest tweet",
            ),
            entry(
                "2128000000000000000",
                "Wed Dec 02 09:04:17 +0000 2026",
                "Previous tweet",
            ),
        ]
        response = Mock(text=syndication_page(entries), headers={})
        response.raise_for_status = Mock()
        client = TwitterClient()
        client.http.get = Mock(return_value=response)

        tweets = client._fetch_syndication_tweets_sync("NIKKE_en", limit=2)

        self.assertEqual(
            [tweet.id for tweet in tweets],
            ["2128415012146553025", "2128000000000000000"],
        )
        self.assertEqual(
            [tweet.text for tweet in tweets],
            ["Newest tweet", "Previous tweet"],
        )


def graphql_tweet_entry(
    tweet_id,
    created_at,
    text,
    reply_to=None,
    note_text=None,
):
    legacy = {
        "id_str": tweet_id,
        "created_at": created_at,
        "full_text": text,
    }
    if reply_to:
        legacy["in_reply_to_status_id_str"] = reply_to
    tweet = {
        "__typename": "Tweet",
        "rest_id": tweet_id,
        "legacy": legacy,
    }
    if note_text:
        tweet["note_tweet"] = {
            "note_tweet_results": {
                "result": {
                    "text": note_text,
                },
            },
        }
    return {
        "entryId": f"tweet-{tweet_id}",
        "content": {
            "entryType": "TimelineTimelineItem",
            "itemContent": {
                "tweet_results": {
                    "result": tweet,
                },
            },
        },
    }


def graphql_timeline_response(entries):
    return {
        "data": {
            "user": {
                "result": {
                    "timeline": {
                        "timeline": {
                            "instructions": [
                                {
                                    "type": "TimelineAddEntries",
                                    "entries": entries,
                                },
                            ],
                        },
                    },
                },
            },
        },
    }


class GuestGraphqlTimelineTests(unittest.TestCase):
    def test_fetch_parses_newest_original_tweets_and_note_text(self):
        response = Mock(status_code=200, headers={})
        response.json.return_value = graphql_timeline_response(
            [
                graphql_tweet_entry(
                    "2128000000000000000",
                    "Wed Dec 02 09:04:17 +0000 2026",
                    "Older tweet",
                ),
                graphql_tweet_entry(
                    "2128415012146553025",
                    "Thu Dec 03 09:04:17 +0000 2026",
                    "Short text",
                    note_text="Long note text",
                ),
                graphql_tweet_entry(
                    "2128415012999999999",
                    "Thu Dec 03 09:05:17 +0000 2026",
                    "Self thread reply",
                    reply_to="2128415012146553025",
                ),
            ]
        )
        client = TwitterClient()
        client._guest_token = "guest-token"
        client._user_id_cache["nikke_en"] = "1469206149564362752"
        client.api_http.get = Mock(return_value=response)

        tweets = client._fetch_graphql_tweets_sync("@NIKKE_en", limit=2)

        client.api_http.get.assert_called_once()
        call = client.api_http.get.call_args
        self.assertIn("UserOriginalsTimeline", call.args[0])
        self.assertEqual(tweets[0].id, "2128415012999999999")
        self.assertTrue(tweets[0].is_reply)
        self.assertEqual(tweets[1].id, "2128415012146553025")
        self.assertEqual(tweets[1].text, "Long note text")
        self.assertEqual(tweets[1].author.username, "NIKKE_en")
        self.assertIsNotNone(tweets[1].created_on)

    def test_guest_token_is_activated_and_user_id_cached(self):
        token_response = Mock(status_code=200)
        token_response.json.return_value = {"guest_token": "gt-123"}
        user_response = Mock(status_code=200, headers={})
        user_response.json.return_value = {
            "data": {
                "user": {
                    "result": {
                        "rest_id": "1469206149564362752",
                    },
                },
            },
        }
        client = TwitterClient()
        client.api_http.post = Mock(return_value=token_response)
        client.api_http.get = Mock(return_value=user_response)

        first = client._resolve_user_id_sync("NIKKE_en")
        second = client._resolve_user_id_sync("NIKKE_en")

        self.assertEqual(first, "1469206149564362752")
        self.assertEqual(second, "1469206149564362752")
        self.assertEqual(client._guest_token, "gt-123")
        self.assertEqual(client.api_http.headers["x-guest-token"], "gt-123")
        client.api_http.get.assert_called_once()

    def test_graphql_429_sets_cooldown_and_skips_next_request(self):
        response = Mock(
            status_code=429,
            headers={"Retry-After": "120"},
        )
        client = TwitterClient()
        client._guest_token = "guest-token"
        client._user_id_cache["nikke_en"] = "1469206149564362752"
        client.api_http.get = Mock(return_value=response)

        first = client._fetch_graphql_tweets_sync("NIKKE_en", limit=1)
        second = client._fetch_graphql_tweets_sync("NIKKE_en", limit=1)

        self.assertEqual(first, [])
        self.assertEqual(second, [])
        client.api_http.get.assert_called_once()
        self.assertIn("originals", client._graphql_retry_at)


class FxTwitterAndFallbackTests(unittest.TestCase):
    def test_fxtwitter_retries_server_error_and_parses_replies(self):
        failed = Mock(status_code=500, headers={})
        ok = Mock(status_code=200, headers={})
        ok.json.return_value = {
            "code": 200,
            "results": [
                {
                    "type": "status",
                    "id": "2128415012000000000",
                    "text": "Thread reply",
                    "created_timestamp": 1798448300,
                    "author": {"screen_name": "NIKKE_en"},
                    "replying_to": {
                        "screen_name": "NIKKE_en",
                        "status": "2128415012146553025",
                    },
                },
                {
                    "type": "status",
                    "id": "2128415012146553025",
                    "text": "Newest tweet",
                    "created_timestamp": 1798448404,
                    "author": {"screen_name": "NIKKE_en"},
                    "replying_to": None,
                },
            ],
        }
        client = TwitterClient()
        client.http.get = Mock(side_effect=[failed, ok])

        with patch("twitterclient.time.sleep") as sleep:
            tweets = client._fetch_fxtwitter_tweets_sync("NIKKE_en", limit=2)

        self.assertEqual(
            [tweet.id for tweet in tweets],
            ["2128415012146553025", "2128415012000000000"],
        )
        self.assertFalse(tweets[0].is_reply)
        self.assertTrue(tweets[1].is_reply)
        self.assertEqual(tweets[0].author.username, "NIKKE_en")
        self.assertEqual(tweets[1].in_reply_to_status_id, "2128415012146553025")
        self.assertEqual(client.http.get.call_count, 2)
        sleep.assert_called_once()

    def test_primary_graphql_result_short_circuits_fallbacks(self):
        primary = [
            Mock(
                id="2128415012146553025",
                text="Primary tweet",
                created_on=None,
                author=Mock(username="NIKKE_en"),
                is_reply=False,
            )
        ]
        client = TwitterClient()
        client._fetch_graphql_tweets_sync = Mock(return_value=primary)
        client._fetch_fxtwitter_tweets_sync = Mock(return_value=[])
        client._fetch_fxtwitter_media_tweets_sync = Mock(return_value=[])
        client._fetch_syndication_tweets_sync = Mock(return_value=[])

        tweets = client._fetch_profile_tweets_sync("NIKKE_en", limit=1)

        self.assertEqual(tweets, primary)
        client._fetch_fxtwitter_tweets_sync.assert_not_called()
        client._fetch_syndication_tweets_sync.assert_not_called()
        self.assertEqual(client._tweet_cache["NIKKE_en"], primary)

    def test_falls_back_to_syndication_then_last_good_cache(self):
        entry = {
            "type": "tweet",
            "entry_id": "tweet-2128415012146553025",
            "content": {
                "tweet": {
                    "id_str": "2128415012146553025",
                    "text": "Syndication fallback",
                    "created_at": "Thu Dec 03 09:04:17 +0000 2026",
                },
            },
        }
        response = Mock(text=syndication_page(entry), headers={})
        response.raise_for_status = Mock()
        client = TwitterClient()
        client._fetch_graphql_tweets_sync = Mock(return_value=[])
        client._fetch_fxtwitter_tweets_sync = Mock(return_value=[])
        client._fetch_fxtwitter_media_tweets_sync = Mock(return_value=[])
        client.http.get = Mock(return_value=response)

        tweets = client._fetch_profile_tweets_sync("NIKKE_en", limit=1)

        self.assertEqual(tweets[0].id, "2128415012146553025")
        self.assertEqual(tweets[0].text, "Syndication fallback")
        self.assertEqual(tweets[0].author.username, "NIKKE_en")

        # If every source fails on the next poll, the last good tweet is
        # returned instead of an empty list.
        client._fetch_syndication_tweets_sync = Mock(return_value=[])
        cached = client._fetch_profile_tweets_sync("NIKKE_en", limit=1)
        self.assertEqual(cached[0].id, "2128415012146553025")


if __name__ == "__main__":
    unittest.main()
