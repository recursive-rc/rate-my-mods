import argparse
import json
import logging
import random
import re
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Final, Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import dotenv
import requests
from requests import Session

logger = logging.getLogger(__name__)
logging.basicConfig(
    filename='main.log',
    format='%(asctime)s %(levelname)s: %(message)s',
    encoding='utf-8',
    level=logging.INFO,
)

API_URL: Final = "https://disqus.com/api/3.0/forums/listPosts.json"
FORUM: Final = "nusmods-prod"
SGT: Final = ZoneInfo("Asia/Singapore")

NUM_ATTEMPTS: Final = 5
DEFAULT_TIMEOUT: Final = 30  # TODO: add units

MAX_POST_LIMIT: Final = 100
# Set by Disqus API: https://disqus.com/api/docs/forums/listPosts/

COURSE_PATH: Final = re.compile(
    r"/(?:courses|modules)/([A-Z]{2,4}\d{4}[A-Z0-9]*)",
    re.IGNORECASE,
)
COURSE_CODE: Final = re.compile(r"^[A-Z]{2,4}\d{4}[A-Z0-9]*$")

env_vars = dotenv.dotenv_values(".env")

def parse_datetime(value: str) -> datetime:
    """Parse ISO 8601, assuming Singapore time if unspecified."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SGT)
    return dt.astimezone(timezone.utc)


def get_json(session: Session, params: dict) -> dict:
    """Call Disqus"""
    for attempt in range(NUM_ATTEMPTS):
        logger.info("Attempt no. %d to send GET to Disqus", attempt)
        try:
            response = session.get(
                API_URL, params=params, timeout=DEFAULT_TIMEOUT,
            )

            if response.status_code in (429, 500, 502, 503, 504):
                logger.error("GET response has error code %s", response.status_code)
                delay_seconds = min(2 ** attempt, 60) + random.normalvariate()
                retry_after = response.headers.get("Retry-After")
                if retry_after is not None and retry_after.isdigit():
                    delay_seconds = max(delay_seconds, int(retry_after))
                time.sleep(delay_seconds)
                continue

            response.raise_for_status()
            data = response.json()

            if data.get("code") != 0:
                logger.error("Error in API response with code %d",
                              data.get("code"))
                raise RuntimeError(f"Disqus error: {data}")

            return data

        except requests.RequestException:
            if attempt == NUM_ATTEMPTS - 1:  # last attempt
                raise  # re-raise exception
            logger.error("GET request resulted in RequestException")
            time.sleep(min(2 ** attempt, 60))

    logger.error("Max. attempts to DISQUS API made, all failed")
    raise RuntimeError("Disqus request failed after retries")


def extract_course(thread: Any) -> str | None:
    """Identify NUSMods course associated with a thread"""
    if not isinstance(thread, dict):
        logger.warning("Thread is not a dict")
        return None

    for field in ("link", "url"):
        url = thread.get(field) or ""
        match = COURSE_PATH.search(urlparse(url).path)
        if match:
            return match.group(1).upper()

    for identifier in thread.get("identifiers") or []:
        if isinstance(identifier, str):
            code = identifier.upper()
            if COURSE_CODE.fullmatch(code):
                return code

    logger.warning("Could not find course code from thread: %s", str(thread))
    return None


def fetch_reviews(
        api_key: str,
        since: datetime,
        courses: Iterable[str] | None = None,
        delay_seconds: float = 0.2,
) -> list:
    """
    Return reviews submitted on or after ``since``.

    If ``courses`` is ``None`` (default), will retrieve reviews from
    *all* courses.
    """
    selected_codes = (
        {code.upper() for code in courses}
        if courses is not None
        else None
    )
    def is_course_included(code: str) -> bool:
        return selected_codes is None or code in selected_codes

    session = requests.Session()
    cursor: str | None = None
    seen_cursors = set()
    seen_posts = set()
    reviews = []

    since_ts = int(since.timestamp()) - 1
    # minus one because `since` is inclusive

    has_old_posts = False

    while True:
        params = {
            "api_key": api_key,
            "forum": FORUM,
            #  "since": since_ts,  # Disqus API seems to ignore this
            "limit": MAX_POST_LIMIT,
            "order": "desc",
            "related": "thread",
            "include": "approved",
        }

        if cursor is not None:
            params["cursor"] = cursor

        data = get_json(session, params)
        posts = data.get("response", [])
        related = data.get("related") or {}
        threads = related.get("thread") or {}

        if isinstance(threads, list):
            threads = {
                str(thread["id"]): thread
                for thread in threads
                if isinstance(thread, dict) and "id" in thread
            }

        for post in posts:
            post_id = str(post["id"])
            if post_id in seen_posts:
                logger.warning("API returned previously seen post (id: %s)",
                               post_id)
                continue
            seen_posts.add(post_id)

            created = parse_datetime(post["createdAt"])
            if created < since:
                logger.warning(
                    "API returned review before `since` date "
                    "(post created at %s)",
                    created.isoformat()
                )
                has_old_posts = True
                break

            thread_ref = post.get("thread")
            if isinstance(thread_ref, dict):
                thread = thread_ref
            else:
                thread = threads.get(str(thread_ref), {})

            course = extract_course(thread)
            if course is None:
                continue

            if not is_course_included(course):
                continue

            author = post.get("author") or {}

            reviews.append({
                "course_code": course,
                "id": post_id,
                "created_at": created.isoformat(),
                "author": author.get("name"),
                "message": post.get("raw") or post.get("message"),
                "url": post.get("url"),
                "parent_id": post.get("parent"),
                "likes": post.get("likes", 0),
            })
            logger.debug(
                "Got new review created at %s for course %s ",
                created.isoformat(), course)

            if len(reviews) > 0 and len(reviews) % 20 == 0:
                logger.info("Gotten %d matching reviews", len(reviews))

        if has_old_posts:
            # Disqus API appears not to properly filter using `since` param
            break

        page = data.get("cursor") or {}
        next_cursor = page.get("next")
        if not page.get("hasNext") or not next_cursor:
            break
        if next_cursor in seen_cursors:
            raise RuntimeError("Disqus returned a repeated cursor")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
        time.sleep(delay_seconds)

    return sorted(
        reviews,
        key=lambda r: (r["created_at"], r["id"]),
        reverse=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch NUSMods reviews",
    )
    parser.add_argument(
        "--since",
        required=True,
        help="ISO 8601 date time (default: Singapore time zone)"
    )
    parser.add_argument(
        "--courses",
        nargs="+",
        default=None,
        help="Course codes (default: all courses)",
    )
    parser.add_argument(
        "--output",
        help="Output JSON filename (prints to stdout if not provided)"
    )
    args = parser.parse_args()

    api_key = env_vars.get("DISQUS_API_KEY")
    if not api_key:
        parser.error("Set the DISQUS_API_KEY variable in .env")

    since = parse_datetime(args.since)
    reviews = fetch_reviews(api_key, since, args.courses)

    result = json.dumps(reviews, ensure_ascii=False, indent=2)
    is_output_to_stdout = not bool(args.output)
    if args.output:
        try:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(result + "\n")
            logger.info("Saved %d reviews to %s", len(reviews), args.output)
        except OSError:
            logger.error("Error when writing to %s; printing to stdout instead")
            is_output_to_stdout = True
    if is_output_to_stdout:
        print(result)

if __name__ == '__main__':
    main()
