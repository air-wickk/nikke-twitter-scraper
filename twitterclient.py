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

# Public web bearer token and persisted GraphQL operations used by X's
# logged-out web client. These are the operation IDs from X's current
# web build; if X rotates them the client automatically falls back to
# FxTwitter and then to the public syndication timeline.
X_BEARER_TOKEN = (
    "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D"
    "1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)
X_GUEST_ACTIVATE_URL = "https://api.x.com/1.1/guest/activate.json"
X_USER_BY_SCREEN_NAME_URL = (
    "https://x.com/i/api/graphql/AMIBMjtxEEATh4z8V9GtRg/"
    "UserByScreenName"
)
X_USER_ORIGINALS_URL = (
    "https://x.com/i/api/graphql/Rf7jALCjMzGchW8lPvEIEw/"
    "UserOriginalsTimeline"
)
X_USER_FEATURES = {
    "profile_label_improvements_pcf_label_in_post_enabled": True,
    "responsive_web_profile_redirect_enabled": True,
    "rweb_tipjar_consumption_enabled": False,
    "verified_phone_label_enabled": False,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "hidden_profile_subscriptions_enabled": True,
    "highlights_tweets_tab_ui_enabled": True,
    "responsive_web_twitter_article_notes_tab_enabled": True,
    "subscriptions_feature_can_gift_premium": False,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "subscriptions_verification_info_is_identity_verified_enabled": True,
    "subscriptions_verification_info_verified_since_enabled": True,
}
X_TIMELINE_FEATURES = {
    "rweb_video_screen_enabled": False,
    "rweb_cashtags_enabled": True,
    "profile_label_improvements_pcf_label_in_post_enabled": True,
    "responsive_web_profile_redirect_enabled": True,
    "rweb_tipjar_consumption_enabled": False,
    "verified_phone_label_enabled": False,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "premium_content_api_read_enabled": False,
    "communities_web_enable_tweet_community_results_fetch": True,
    "c9s_tweet_anatomy_moderator_badge_enabled": True,
    "responsive_web_grok_analyze_button_fetch_trends_enabled": False,
    "responsive_web_grok_analyze_post_followups_enabled": True,
    "rweb_cashtags_composer_attachment_enabled": True,
    "responsive_web_jetfuel_frame": True,
    "rweb_sports_post_context_enabled": True,
    "x_elections_post_context_enabled": True,
    "responsive_web_grok_share_attachment_enabled": True,
    "responsive_web_grok_annotations_enabled": True,
    "articles_preview_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "rweb_conversational_replies_downvote_enabled": False,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "view_counts_everywhere_api_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "responsive_web_twitter_article_tweet_consumption_enabled": True,
    "content_disclosure_indicator_enabled": True,
    "content_disclosure_ai_generated_indicator_enabled": True,
    "responsive_web_grok_show_grok_translated_post": True,
    "responsive_web_grok_analysis_button_from_backend": True,
    "post_ctas_fetch_enabled": True,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "standardized_nudges_misinfo": True,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "longform_notetweets_rich_text_read_enabled": True,
    "longform_notetweets_inline_media_enabled": False,
    "responsive_web_nested_quote_preview_enabled": True,
    "responsive_web_grok_image_annotation_enabled": True,
    "responsive_web_grok_imagine_annotation_enabled": True,
    "responsive_web_made_on_x_label_enabled": False,
    "responsive_web_grok_community_note_auto_translation_is_enabled": True,
    "responsive_web_enhance_cards_enabled": False,
}
X_GRAPHQL_TIMEOUT = 20
FX_TWITTER_TIMEOUT = 20
FX_TWITTER_RETRY_DELAY = 0.4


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

        # Logged-out X GraphQL client (guest token + public bearer token).
        self.api_http = requests.Session()
        self.api_http.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 "
                    "(KHTML, like Gecko) "
                    "Chrome/140.0.0.0 Safari/537.36"
                ),
                "Authorization": f"Bearer {X_BEARER_TOKEN}",
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://x.com/",
                "Origin": "https://x.com",
                "x-twitter-active-user": "yes",
                "x-twitter-client-language": "en",
            }
        )
        self._guest_token = None
        self._user_id_cache = {}
        self._graphql_retry_at = {}
        self._graphql_failures = {}

        # Last successful timeline for each account, used only if every
        # source is unavailable on a poll.
        self._tweet_cache = {}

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
    # Logged-out X GraphQL timeline (primary, no account or sybil quota)
    # ================================================================

    @staticmethod
    def _normalize_username(username):
        return str(username or "").strip().lstrip("@")

    @staticmethod
    def _parse_created_at(value):
        if not isinstance(value, str) or not value:
            return None
        try:
            return datetime.strptime(
                value,
                "%a %b %d %H:%M:%S %z %Y",
            )
        except ValueError:
            return None

    def _ensure_guest_token(self, force_refresh=False):
        if self._guest_token and not force_refresh:
            return self._guest_token
        if time.monotonic() < self._graphql_retry_at.get("guest", 0):
            return None

        try:
            response = self.api_http.post(
                X_GUEST_ACTIVATE_URL,
                timeout=X_GRAPHQL_TIMEOUT,
            )
        except requests.RequestException as e:
            logger.warning("Could not activate X guest session: %s", e)
            return None

        if response.status_code == 429:
            delay = self._syndication_retry_delay(response, 1)
            self._graphql_retry_at["guest"] = time.monotonic() + delay
            logger.warning(
                "X guest activation is rate limited; waiting %s seconds",
                delay,
            )
            return None

        if response.status_code != 200:
            logger.warning(
                "X guest activation returned HTTP %s",
                response.status_code,
            )
            return None

        try:
            data = response.json()
            token = data.get("guest_token")
        except (AttributeError, TypeError, ValueError) as e:
            logger.warning("X guest activation returned invalid JSON: %s", e)
            return None

        if not isinstance(token, str) or not token:
            logger.warning("X guest activation response did not include a token")
            return None

        self._guest_token = token
        self.api_http.headers.update({"x-guest-token": token})
        return token

    def _graphql_get(self, url, params):
        for attempt in range(2):
            token = self._ensure_guest_token(force_refresh=attempt > 0)
            if not token:
                return None

            try:
                response = self.api_http.get(
                    url,
                    params=params,
                    timeout=X_GRAPHQL_TIMEOUT,
                )
            except requests.RequestException as e:
                logger.warning("X GraphQL request failed: %s", e)
                return None

            if response.status_code in (401, 403) and attempt == 0:
                logger.info("X guest token was rejected; refreshing")
                self._guest_token = None
                self.api_http.headers.pop("x-guest-token", None)
                continue

            return response

        return None

    def _apply_graphql_rate_limit(self, key, response):
        _, remaining, _ = self._parse_rate_limit_headers(response)
        if remaining is not None and remaining <= 0:
            delay = self._rate_limit_reset_delay(response) or 900
            self._graphql_retry_at[key] = time.monotonic() + delay
            logger.info(
                "X GraphQL rate limit reached for %s; waiting %s seconds "
                "for reset",
                key,
                delay,
            )
            return True
        return False

    def _set_graphql_429_cooldown(self, key, response):
        failures = self._graphql_failures.get(key, 0) + 1
        self._graphql_failures[key] = failures
        delay = self._syndication_retry_delay(response, failures)
        self._graphql_retry_at[key] = time.monotonic() + delay
        logger.warning(
            "X GraphQL %s is rate limited; retrying in %s seconds",
            key,
            delay,
        )
        return delay

    def _resolve_user_id_sync(self, username):
        cache_key = username.lower()
        cached = self._user_id_cache.get(cache_key)
        if cached:
            return cached

        if time.monotonic() < self._graphql_retry_at.get("user", 0):
            return None

        params = {
            "variables": json.dumps(
                {
                    "screen_name": username,
                    "withGrokTranslatedBio": True,
                }
            ),
            "features": json.dumps(X_USER_FEATURES),
            "fieldToggles": json.dumps(
                {
                    "withPayments": False,
                    "withAuxiliaryUserLabels": True,
                }
            ),
        }
        response = self._graphql_get(X_USER_BY_SCREEN_NAME_URL, params)
        if response is None:
            return None

        if response.status_code == 429:
            self._set_graphql_429_cooldown("user", response)
            return None

        if response.status_code != 200:
            logger.warning(
                "X UserByScreenName for @%s returned HTTP %s",
                username,
                response.status_code,
            )
            return None

        try:
            data = response.json()
        except ValueError as e:
            logger.warning("X UserByScreenName returned invalid JSON: %s", e)
            return None

        user = {}
        if isinstance(data, dict):
            data_node = data.get("data")
            if isinstance(data_node, dict):
                user_node = data_node.get("user")
                if isinstance(user_node, dict):
                    result = user_node.get("result")
                    if isinstance(result, dict):
                        user = result

        user_id = user.get("rest_id")
        if not user_id:
            legacy = user.get("legacy")
            if isinstance(legacy, dict):
                user_id = legacy.get("id_str")

        if not user_id:
            logger.warning("X UserByScreenName for @%s had no user id", username)
            return None

        self._user_id_cache[cache_key] = str(user_id)
        self._graphql_failures.pop("user", None)
        self._apply_graphql_rate_limit("user", response)
        return str(user_id)

    @classmethod
    def _iter_timeline_item_contents(cls, node, depth=0):
        if depth > 6 or not isinstance(node, dict):
            return

        direct_item = node.get("itemContent")
        if isinstance(direct_item, dict):
            yield direct_item

        content = node.get("content")
        if isinstance(content, dict):
            item_content = content.get("itemContent")
            if isinstance(item_content, dict):
                yield item_content

            items = content.get("items")
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    inner = item.get("item")
                    if isinstance(inner, dict):
                        yield from cls._iter_timeline_item_contents(
                            inner,
                            depth + 1,
                        )

        items = node.get("items")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    yield from cls._iter_timeline_item_contents(
                        item,
                        depth + 1,
                    )

    @classmethod
    def _parse_graphql_timeline(cls, data, username):
        if not isinstance(data, dict):
            return []

        result = {}
        data_node = data.get("data")
        if isinstance(data_node, dict):
            user_node = data_node.get("user")
            if isinstance(user_node, dict):
                candidate = user_node.get("result")
                if isinstance(candidate, dict):
                    result = candidate

        timeline = result.get("timeline")
        if not isinstance(timeline, dict):
            return []

        inner_timeline = timeline.get("timeline")
        if not isinstance(inner_timeline, dict):
            inner_timeline = timeline

        instructions = inner_timeline.get("instructions")
        if not isinstance(instructions, list):
            return []

        tweets = []
        seen_ids = set()

        for instruction in instructions:
            if not isinstance(instruction, dict):
                continue

            entries = instruction.get("entries")
            if not isinstance(entries, list):
                entries = []
            single_entry = instruction.get("entry")
            if isinstance(single_entry, dict):
                entries = list(entries) + [single_entry]

            for entry in entries:
                for item_content in cls._iter_timeline_item_contents(entry):
                    tweet_results = item_content.get("tweet_results")
                    if not isinstance(tweet_results, dict):
                        continue
                    tweet = tweet_results.get("result")
                    if not isinstance(tweet, dict):
                        continue
                    if tweet.get("__typename") == "TweetWithVisibilityResults":
                        tweet = tweet.get("tweet")
                    if not isinstance(tweet, dict):
                        continue

                    legacy = tweet.get("legacy")
                    if not isinstance(legacy, dict):
                        continue

                    tweet_id = str(
                        legacy.get("id_str") or tweet.get("rest_id") or ""
                    )
                    if (
                        not re.fullmatch(r"\d{18,20}", tweet_id)
                        or tweet_id in seen_ids
                    ):
                        continue
                    seen_ids.add(tweet_id)

                    text = legacy.get("full_text")
                    if not isinstance(text, str) or not text:
                        text = legacy.get("text")
                    if not isinstance(text, str):
                        text = ""

                    note_tweet = tweet.get("note_tweet")
                    if isinstance(note_tweet, dict):
                        note_results = note_tweet.get("note_tweet_results")
                        if isinstance(note_results, dict):
                            note_result = note_results.get("result")
                            if isinstance(note_result, dict):
                                note_text = note_result.get("text")
                                if (
                                    isinstance(note_text, str)
                                    and len(note_text) > len(text)
                                ):
                                    text = note_text

                    created_on = cls._parse_created_at(
                        legacy.get("created_at")
                    )
                    reply_id = legacy.get("in_reply_to_status_id_str")
                    is_reply = bool(
                        reply_id
                        or legacy.get("in_reply_to_user_id_str")
                        or legacy.get("in_reply_to_screen_name")
                    )

                    tweets.append(
                        SimpleNamespace(
                            id=tweet_id,
                            text=text,
                            full_text=text,
                            created_on=created_on,
                            created_at=created_on,
                            author=SimpleNamespace(username=username),
                            is_reply=is_reply,
                            in_reply_to_status_id=(
                                str(reply_id) if reply_id else None
                            ),
                            url=(
                                f"https://x.com/{username}/status/{tweet_id}"
                            ),
                        )
                    )

        tweets.sort(
            key=lambda tweet: (
                tweet.created_on is not None,
                (
                    tweet.created_on.timestamp()
                    if tweet.created_on is not None
                    else 0
                ),
                int(tweet.id),
            ),
            reverse=True,
        )
        return tweets

    def _fetch_graphql_tweets_sync(self, username, limit=5):
        username = self._normalize_username(username)
        if not username:
            return []
        if time.monotonic() < self._graphql_retry_at.get("originals", 0):
            return []

        user_id = self._resolve_user_id_sync(username)
        if not user_id:
            return []

        params = {
            "variables": json.dumps(
                {
                    "userId": user_id,
                    "count": max(20, limit),
                    "includePromotedContent": True,
                    "withQuickPromoteEligibilityTweetFields": True,
                    "withVoice": True,
                }
            ),
            "features": json.dumps(X_TIMELINE_FEATURES),
            "fieldToggles": json.dumps({"withArticlePlainText": False}),
        }
        response = self._graphql_get(X_USER_ORIGINALS_URL, params)
        if response is None:
            return []

        if response.status_code == 429:
            self._set_graphql_429_cooldown("originals", response)
            return []

        if response.status_code != 200:
            logger.warning(
                "X UserOriginalsTimeline for @%s returned HTTP %s",
                username,
                response.status_code,
            )
            return []

        try:
            data = response.json()
        except ValueError as e:
            logger.warning(
                "X UserOriginalsTimeline for @%s returned invalid JSON: %s",
                username,
                e,
            )
            return []

        tweets = self._parse_graphql_timeline(data, username)
        self._graphql_failures.pop("originals", None)
        self._apply_graphql_rate_limit("originals", response)

        if not tweets:
            logger.warning(
                "X UserOriginalsTimeline for @%s contained no tweets",
                username,
            )
            return []

        logger.info(
            "Fetched %s tweets for @%s from X guest GraphQL",
            len(tweets),
            username,
        )
        return tweets[:limit]

    # ================================================================
    # FxTwitter public API fallback
    # ================================================================

    @classmethod
    def _parse_fxtwitter_statuses(cls, data, username):
        if not isinstance(data, dict):
            return []

        results = data.get("results")
        if not isinstance(results, list):
            return []

        tweets = []
        seen_ids = set()

        for item in results:
            if not isinstance(item, dict):
                continue
            if item.get("type") not in (None, "status"):
                continue

            tweet_id = str(item.get("id") or "")
            if (
                not re.fullmatch(r"\d{18,20}", tweet_id)
                or tweet_id in seen_ids
            ):
                continue
            seen_ids.add(tweet_id)

            text = item.get("text")
            if not isinstance(text, str) or not text:
                text = item.get("raw_text")
            if not isinstance(text, str):
                text = ""

            created_on = None
            created_timestamp = item.get("created_timestamp")
            try:
                timestamp = float(created_timestamp)
                created_on = datetime.fromtimestamp(timestamp, tz=timezone.utc)
            except (TypeError, ValueError, OverflowError, OSError):
                created_on = cls._parse_created_at(item.get("created_at"))

            author = item.get("author")
            author_name = username
            if isinstance(author, dict):
                screen_name = author.get("screen_name")
                if isinstance(screen_name, str) and screen_name:
                    author_name = screen_name

            replying_to = item.get("replying_to")
            is_reply = bool(replying_to)
            reply_id = None
            if isinstance(replying_to, dict):
                reply_id = replying_to.get("status")

            tweets.append(
                SimpleNamespace(
                    id=tweet_id,
                    text=text,
                    full_text=text,
                    created_on=created_on,
                    created_at=created_on,
                    author=SimpleNamespace(username=author_name),
                    is_reply=is_reply,
                    in_reply_to_status_id=(
                        str(reply_id) if reply_id else None
                    ),
                    url=f"https://x.com/{author_name}/status/{tweet_id}",
                )
            )

        tweets.sort(
            key=lambda tweet: (
                tweet.created_on is not None,
                (
                    tweet.created_on.timestamp()
                    if tweet.created_on is not None
                    else 0
                ),
                int(tweet.id),
            ),
            reverse=True,
        )
        return tweets

    def _fetch_fxtwitter_timeline_sync(
        self,
        username,
        endpoint,
        limit,
        retries=3,
    ):
        username = self._normalize_username(username)
        if not username:
            return []
        count = max(5, min(limit * 3, 20))
        url = (
            "https://api.fxtwitter.com/2/profile/"
            f"{username}/{endpoint}?count={count}"
        )

        for attempt in range(retries):
            if attempt:
                time.sleep(FX_TWITTER_RETRY_DELAY * attempt)

            try:
                response = self.http.get(
                    url,
                    timeout=FX_TWITTER_TIMEOUT,
                )
            except requests.RequestException as e:
                logger.warning("FxTwitter %s request failed: %s", endpoint, e)
                continue

            if response.status_code == 429:
                logger.warning(
                    "FxTwitter %s for @%s is rate limited",
                    endpoint,
                    username,
                )
                return []

            if response.status_code == 200:
                try:
                    data = response.json()
                except ValueError as e:
                    logger.warning(
                        "FxTwitter %s for @%s returned invalid JSON: %s",
                        endpoint,
                        username,
                        e,
                    )
                    continue

                tweets = self._parse_fxtwitter_statuses(data, username)
                if tweets:
                    logger.info(
                        "Fetched %s tweets for @%s from FxTwitter %s",
                        len(tweets),
                        username,
                        endpoint,
                    )
                    return tweets[:limit]
                if isinstance(data, dict) and data.get("code") == 200:
                    return []

            if response.status_code in (404, 500, 502, 503, 504):
                logger.debug(
                    "FxTwitter %s for @%s returned HTTP %s (attempt %s/%s)",
                    endpoint,
                    username,
                    response.status_code,
                    attempt + 1,
                    retries,
                )
                continue

            logger.warning(
                "FxTwitter %s for @%s returned HTTP %s",
                endpoint,
                username,
                response.status_code,
            )
            return []

        logger.warning(
            "FxTwitter %s for @%s unavailable after %s attempts",
            endpoint,
            username,
            retries,
        )
        return []

    def _fetch_fxtwitter_tweets_sync(self, username, limit=5):
        return self._fetch_fxtwitter_timeline_sync(
            username,
            "statuses",
            limit,
            retries=3,
        )

    def _fetch_fxtwitter_media_tweets_sync(self, username, limit=5):
        return self._fetch_fxtwitter_timeline_sync(
            username,
            "media",
            limit,
            retries=2,
        )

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

    def _fetch_syndication_tweets_sync(self, username, limit=5):
        username = self._normalize_username(username)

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

    def _fetch_profile_tweets_sync(self, username, limit=5):
        """
        Fetch the newest tweets, preferring X's logged-out guest GraphQL
        original timeline (which is not subject to the syndication
        endpoint's 30-request quota). Fall back to FxTwitter and then
        syndication, and finally to the last good result if every source
        is temporarily unavailable.
        """
        username = self._normalize_username(username)
        if not username:
            return []

        cached = self._tweet_cache.get(username, [])
        sources = (
            ("X guest GraphQL", self._fetch_graphql_tweets_sync),
            ("FxTwitter statuses", self._fetch_fxtwitter_tweets_sync),
            ("FxTwitter media", self._fetch_fxtwitter_media_tweets_sync),
            ("X syndication", self._fetch_syndication_tweets_sync),
        )

        for source_name, fetcher in sources:
            try:
                tweets = fetcher(username, limit)
            except Exception as e:
                logger.warning(
                    "%s failed for @%s: %s",
                    source_name,
                    username,
                    e,
                )
                continue

            if tweets:
                self._tweet_cache[username] = tweets
                return tweets[:limit]

        return cached[:limit]

    async def get_user_tweets(self, username, limit=5):
        """
        Fetch the newest tweets from X's public timeline sources.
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
