"""Resolve end of racing from live final-race headers and confirmed results (JST).
No estimated result, calendar-shape assumption beyond the official venue roster
and annual race-count policy, or fixed evening clock authorizes today's history.
"""
import datetime as dt
import time

JST = dt.timezone(dt.timedelta(hours=9))
POST_GRACE = dt.timedelta(minutes=10)
POLL_INTERVAL = dt.timedelta(minutes=5)
MAX_ROUNDS = 8


class SettlementPending(RuntimeError):
    """Scheduled end or public final result not demonstrated."""
    def __init__(self, message, next_at=None):
        super().__init__(message)
        self.next_at = next_at


def now():
    return dt.datetime.now(JST)


def access_limited(exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    msg = str(exc).lower()
    return status in (403, 429) or any(x in msg for x in
        ("http 403", "http 429", "アクセスを制限", "アクセスが集中", "access denied", "captcha"))


def final_posts(day):
    """One actual last race per venue, including turf/obstacles, never odds.
    Fail closed if any scheduled venue's last race cannot be validated.
    """
    import race_services as races
    from annual_policy import race_count
    from collect_t10_odds import post_time
    posts = {}
    with races.mobile_browser_session() as http:
        venues, _ = races.mobile_schedule_venues(day, http)
        if not venues or len({v for v, _, _ in venues}) != len(venues):
            raise SettlementPending("開催場の最終競走を特定できません")
        for venue, kai, meet_day in venues:
            n = race_count(day, venue)
            rid = f"{day.year:04d}{races.TRIO_VENUE_CODES[venue]}{kai:02d}{meet_day:02d}{n:02d}"
            url = f"https://race.netkeiba.com/race/shutuba.html?race_id={rid}"
            page = races.mobile_get_soup(url, session=http, tries=1)
            races.mobile_validate_race_page(page, rid, day)
            start = post_time(day, page)
            if start.date() != day or start.utcoffset() != dt.timedelta(hours=9):
                raise SettlementPending("最終競走時刻不一致")
            posts[rid] = (venue, start)
    return posts


def verify_final(day, posts=None):
    """Re-read live post times and verify the actual last result at every venue.
    A successful return is only readiness to fetch dirt results, not proof that
    every dirt runner/payout or history pointer is complete.
    """
    import race_services as races
    day = dt.date.fromisoformat(str(day))
    if day != now().date():
        raise ValueError("当日最終競走確認の開催日不一致")
    posts = final_posts(day) if posts is None else posts
    if not posts:
        raise SettlementPending("最終競走の予定未確認")
    ready = max(post for _, post in posts.values()) + POST_GRACE
    if now() < ready:
        raise SettlementPending(f"最終競走後の確認待ち {ready:%H:%M} JST", ready)
    for rid, (venue, post) in sorted(posts.items()):
        try:
            races.result_get_final_confirmation(day, venue, rid, post)
        except Exception as e:
            if access_limited(e):
                raise
            raise SettlementPending(f"最終競走の確定結果未確認 {rid}: {type(e).__name__}") from e
    print(f"DAY_FINAL_RESULTS_VERIFIED {day} venues={len(posts)} last={max(p for _, p in posts.values()):%H:%M}", flush=True)
    return posts


def wait_for_final(day):
    """Bounded retries, re-read any changed post time; stop on provider limits."""
    day = dt.date.fromisoformat(str(day))
    last_error = None
    for i in range(MAX_ROUNDS):
        try:
            return verify_final(day)
        except Exception as e:
            if access_limited(e):
                raise
            last_error = e
            if i + 1 == MAX_ROUNDS:
                break
            current = now()
            if current.date() != day:
                break
            due = max(current + POLL_INTERVAL, getattr(e, "next_at", None) or current)
            if due.date() != day:
                break
            print(f"最終競走確定待ち {day} {type(e).__name__} 次回={due:%H:%M} JST", flush=True)
            time.sleep(max(0, (due - now()).total_seconds()))
    raise SettlementPending(f"最終競走未確認・次回再試行 {day}") from last_error
