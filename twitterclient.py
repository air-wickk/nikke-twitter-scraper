import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from types import SimpleNamespace

import requests
from dotenv import load_dotenv

import tweety_compat
from tweety import TwitterAsync

load_dotenv()

logger = logging.getLogger(__name__)


class TwitterClient:
    def __init__(self):
        self.username = os.getenv("LOGIN_USERNAME")
        self.email = os.getenv("LOGIN_EMAIL")
        self.password = os.getenv("LOGIN_PASSWORD")
        self.session_dir = "session"
        self.client = TwitterAsync(self.session_dir)
        self.logged_in = False

        # Keep a separate session for public profile timeline requests.
        self.http = requests.Session()
        self._syndication_retry_at = {}
        self._syndication_failures = {}
        self._syndication_cache = {}

        self.http.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 "
                    "(KHTML, like Gecko) "
                    "Chrome/140.0.0.0 Safari/537.36"
                ),
                "Accept": (
                    "text/html,application/xhtml+xml,"
                    "application/xml;q=0.9,*/*;q=0.8"
                ),
                "Accept-Language": "en-US,en;q=0.9",
                # The syndication endpoint is meant to be requested from
                # an embed; sending its expected Referer keeps it happy.
                "Referer": "https://platform.twitter.com/",
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
            }
        )

    async def login(self):
        if self.logged_in:
            return

        try:
            await self.client.connect()
            self.logged_in = True
            logger.info("Connected to Tweety using the existing session")
        except Exception as e:
            logger.warning("Existing Tweety session failed: %s", e)

            if not self.username or not self.password:
                logger.warning(
                    "LOGIN_USERNAME or LOGIN_PASSWORD is not configured"
                )
                self.logged_in = False
                return

            try:
                await self.client.sign_in(self.username, self.password)
                self.logged_in = True
                logger.info("Signed in to Tweety")
            except Exception as sign_in_error:
                logger.error("Tweety sign-in failed: %s", sign_in_error)
                self.logged_in = False

    async def search_tweet(self, query, limit=1):
        await self.login()
        if not self.logged_in:
            return []

        try:
            return await self.client.asyncsearch_tweet(
                query,
                product="Latest",
                count=limit,
            )
        except Exception as e:
            logger.error("Error searching tweets: %s", e)
            return []

    async def like_tweet(self, tweet):
        await self.login()
        if not self.logged_in:
            return

        try:
            await self.client.favorite_tweet(tweet.id)
        except Exception as e:
            logger.error("Error liking tweet: %s", e)

    async def bookmark_tweet(self, tweet):
        await self.login()
        if not self.logged_in:
            return

        try:
            await self.client.bookmark_tweet(tweet.id)
        except Exception as e:
            logger.error("Error bookmarking tweet: %s", e)

    async def get_notifications(self):
        await self.login()
        if not self.logged_in:
            return []

        try:
            return await self.client.get_notifications("Mentions")
        except Exception as e:
            logger.error("Error fetching notifications: %s", e)
            return []

    # ================================================================
    # X syndication timeline parsing
    # ================================================================

    # Subtrees that belong to quoted tweets, reply threads, or user
    # objects rather than the tweet being displayed on the timeline.
    _SKIP_LAYERS = ("quoted", "quotet", "ancestor", "core", "user")

    @staticmethod
    def _parse_syndication_timeline(html):
        """Decode tweets embedded in X's public syndication page."""
        match = re.search(
            r'<script\b(?=[^>]*\bid=["\']__NEXT_DATA__["\'])'
            r'[^>]*>(.*?)</script>',
            html,
            re.DOTALL | re.IGNORECASE,
        )

        if not match:
            logger.warning("X syndication response has no timeline JSON")
            return []

        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            logger.warning("Could not decode X syndication timeline JSON")
            return []

        if not isinstance(data, dict):
            logger.warning("X syndication timeline JSON has an invalid shape")
            return []

        props = data.get("props", {})
        page_props = (
            props.get("pageProps", {})
            if isinstance(props, dict)
            else {}
        )
        timeline = (
            page_props.get("timeline", {})
            if isinstance(page_props, dict)
            else {}
        )
        if not isinstance(timeline, dict):
            logger.warning("X syndication JSON has no timeline data")
            return []

        entries = timeline.get("entries", [])
        if not isinstance(entries, list):
            logger.warning("X syndication timeline entries have an invalid shape")
            return []

        payloads = []
        seen_ids = set()

        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") != "tweet":
                continue

            content = entry.get("content", {})
            tweet = content.get("tweet") if isinstance(content, dict) else None

            if not isinstance(tweet, dict):
                continue

            tweet_id = str(tweet.get("id_str") or "")
            if not re.fullmatch(r'\d{18,20}', tweet_id):
                entry_id = str(entry.get("entry_id") or "")
                match = re.fullmatch(r'tweet-(\d{18,20})', entry_id)
                tweet_id = match.group(1) if match else ""

            if not re.fullmatch(r'\d{18,20}', tweet_id):
                continue

            text = tweet.get("full_text")
            if not isinstance(text, str) or not text:
                text = tweet.get("text")
            tweet = {
                **tweet,
                "full_text": text if isinstance(text, str) else "",
            }

            if tweet_id not in seen_ids:
                seen_ids.add(tweet_id)
                payloads.append((tweet_id, tweet))

        return payloads

    @staticmethod
    def _parse_rate_limit_headers(response):
        headers = getattr(response, "headers", None) or {}

        def parse_int(name):
            try:
                return int(float(headers.get(name)))
            except (AttributeError, TypeError, ValueError, OverflowError):
                return None

        return (
            parse_int("x-rate-limit-limit"),
            parse_int("x-rate-limit-remaining"),
            parse_int("x-rate-limit-reset"),
        )

    @staticmethod
    def _rate_limit_reset_delay(response):
        headers = getattr(response, "headers", None) or {}
        try:
            reset = float(headers.get("x-rate-limit-reset"))
        except (AttributeError, TypeError, ValueError, OverflowError):
            return None

        if reset > 1e11:
            reset /= 1000.0

        # Prefer the server's own clock from the Date header so client
        # clock skew cannot make the computed wait wildly wrong.
        now = time.time()
        try:
            date_header = headers.get("Date")
            if date_header:
                server_time = parsedate_to_datetime(str(date_header))
                if server_time.tzinfo is None:
                    server_time = server_time.replace(tzinfo=timezone.utc)
                now = server_time.timestamp()
        except (AttributeError, TypeError, ValueError, OverflowError):
            pass

        return max(1, int(reset - now) + 1)

    @staticmethod
    def _syndication_retry_delay(response, failure_count):
        headers = getattr(response, "headers", None) or {}
        retry_after = headers.get("Retry-After")
        if retry_after:
            try:
                return max(1, int(float(retry_after)))
            except (OverflowError, ValueError):
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    delay = int(
                        (retry_at - datetime.now(timezone.utc)).total_seconds()
                    )
                    return max(1, delay)
                except (TypeError, ValueError, OverflowError):
                    pass

        reset_delay = TwitterClient._rate_limit_reset_delay(response)
        if reset_delay is not None:
            return reset_delay

        exponent = min(max(failure_count - 1, 0), 5)
        return min(900 * (2 ** exponent), 21600)

    @classmethod
    def _find_tweet_is_reply(cls, node, depth=0):
        """
        True when the tweet payload contains its own in_reply_to
        metadata (meaning it replying to anyone, including the
        author replying to themselves).
        """

        if depth > 64:
            return False

        if isinstance(node, dict):
            for key, value in node.items():
                lowered = key.lower()
                if any(
                    hint in lowered
                    for hint in cls._SKIP_LAYERS
                ):
                    continue

                if (
                    ("in_reply_to" in lowered or "in-reply-to" in lowered)
                    and value
                ):
                    if isinstance(value, (str, int)):
                        return True
                    if isinstance(value, (dict, list)):
                        return True

                if isinstance(value, (dict, list)):
                    if cls._find_tweet_is_reply(value, depth + 1):
                        return True

        elif isinstance(node, list):
            for item in node:
                if cls._find_tweet_is_reply(item, depth + 1):
                    return True

        return False

    @classmethod
    def _find_tweet_created_at(cls, node, depth=0):
        if depth > 64:
            return None

        if isinstance(node, dict):
            raw = node.get("created_at_ms")

            try:
                timestamp_ms = int(str(raw))
            except (TypeError, ValueError):
                timestamp_ms = None

            if timestamp_ms is not None:
                return timestamp_ms

            created_at = node.get("created_at")
            if isinstance(created_at, str):
                try:
                    created_on = datetime.strptime(
                        created_at,
                        "%a %b %d %H:%M:%S %z %Y",
                    )
                    return int(created_on.timestamp() * 1000)
                except ValueError:
                    pass

            for key, value in node.items():
                lowered = key.lower()
                if any(
                    hint in lowered
                    for hint in cls._SKIP_LAYERS
                ):
                    continue

                found = cls._find_tweet_created_at(value, depth + 1)
                if found is not None:
                    return found

        elif isinstance(node, list):
            for item in node:
                found = cls._find_tweet_created_at(item, depth + 1)
                if found is not None:
                    return found

        return None

    def _fetch_profile_tweets_sync(self, username, limit=5):
        username = (
            str(username)
            .strip()
            .lstrip("@")
        )

        if not username:
            return []

        syndication_url = (
            "https://syndication.twitter.com/srv/timeline-profile/"
            f"screen-name/{username}?lang=en"
        )
        cached_payloads = self._syndication_cache.get(username, [])
        retry_at = self._syndication_retry_at.get(username, 0)
        if time.monotonic() < retry_at:
            payloads = cached_payloads
        else:
            try:
                response = self.http.get(
                    syndication_url,
                    timeout=20,
                )
                response.raise_for_status()
            except requests.RequestException as e:
                error_response = getattr(e, "response", None)
                if (
                    error_response is not None
                    and error_response.status_code == 429
                ):
                    failure_count = (
                        self._syndication_failures.get(username, 0) + 1
                    )
                    self._syndication_failures[username] = failure_count
                    delay = self._syndication_retry_delay(
                        error_response,
                        failure_count,
                    )
                    self._syndication_retry_at[username] = (
                        time.monotonic() + delay
                    )
                    logger.warning(
                        "X syndication timeline @%s is rate limited; "
                        "retrying in %s seconds",
                        username,
                        delay,
                    )
                else:
                    logger.error(
                        "Could not fetch X timeline @%s: %s",
                        username,
                        e,
                    )
                payloads = cached_payloads
            else:
                html = response.text
                logger.info(
                    "Fetched X timeline @%s (%s bytes)",
                    username,
                    len(html),
                )

                payloads = self._parse_syndication_timeline(html)
                logger.info(
                    "X profile @%s has %s timeline entries",
                    username,
                    len(payloads),
                )
                if payloads:
                    self._syndication_cache[username] = payloads
                else:
                    payloads = cached_payloads

                self._syndication_failures.pop(username, None)

                limit_total, remaining, _ = (
                    self._parse_rate_limit_headers(response)
                )
                if remaining is not None and remaining <= 0:
                    delay = self._rate_limit_reset_delay(response) or 900
                    self._syndication_retry_at[username] = (
                        time.monotonic() + delay
                    )
                    logger.info(
                        "X syndication rate limit reached (%s/%s); "
                        "waiting %s seconds for reset",
                        remaining,
                        limit_total,
                        delay,
                    )
                else:
                    self._syndication_retry_at.pop(username, None)

        # The timeline can list pinned tweets first or otherwise be out of
        # chronological order, so always process the newest tweets first.
        def payload_sort_key(item):
            timestamp_ms = self._find_tweet_created_at(item[1])
            return (
                timestamp_ms is not None,
                timestamp_ms if timestamp_ms is not None else 0,
            )

        payloads = sorted(payloads, key=payload_sort_key, reverse=True)

        results = []
        for tweet_id, payload in payloads:
            if len(results) >= limit:
                break

            text = payload.get("full_text") or payload.get("text") or ""
            if not isinstance(text, str):
                text = ""

            timestamp_ms = self._find_tweet_created_at(payload)
            created_on = (
                datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc)
                if timestamp_ms is not None
                else None
            )
            is_reply = self._find_tweet_is_reply(payload)

            tweet = SimpleNamespace(
                id=tweet_id,
                text=text,
                full_text=text,
                created_on=created_on,
                created_at=created_on,
                author=SimpleNamespace(username=username),
                is_reply=is_reply,
                in_reply_to_status_id=None,
                url=f"https://x.com/{username}/status/{tweet_id}",
            )
            results.append(tweet)
            logger.info(
                "X TWEET: %s | %s | %s",
                tweet_id,
                created_on,
                text[:120].replace("\n", " "),
            )

        return results

    async def get_user_tweets(self, username, limit=5):
        """
        Fetch the newest tweets from X's public syndication timeline.
        """

        try:
            return await asyncio.to_thread(
                self._fetch_profile_tweets_sync,
                username,
                limit,
            )

        except Exception as e:
            logger.exception(
                "Error fetching @%s: %s",
                username,
                e,
            )
            return []
