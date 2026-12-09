"""Cloud Run Job for race-specific odds at the scheduled T−10 minute (JST)."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import heapq
import time

import drive_db_store as store
import race_services as races

MINUTE = dt.timedelta(minutes=1)
LEAD = 10 * MINUTE


def now():
    return dt.datetime.now(races.TRIO_JST)


def post_time(day, page):
    # The post time comes only from the race header, never from results or odds.
    import re
    import unicodedata
    header = unicodedata.normalize("NFKC", races.mobile_visible_text(page.select_one(".RaceData01")))
    match = re.search(r"(\d{1,2}):(\d{2})\s*発走|発走\s*(\d{1,2}):(\d{2})", header)
    if match is None:
        raise ValueError("発走時刻未確認")
    hour, minute = (int(value) for value in match.groups() if value is not None)
    return dt.datetime.combine(day, dt.time(hour, minute), tzinfo=races.TRIO_JST)


def get_dirt_post(day, race_id, http):
    url = f"https://race.netkeiba.com/race/shutuba.html?race_id={race_id}"
    page = races.mobile_get_soup(url, session=http, tries=1)
    races.mobile_validate_race_page(page, race_id, day)
    surface, _, _ = races.mobile_race_surface(page)
    if surface == "不明":
        raise ValueError("コース区分未確認")
    return post_time(day, page) if surface == "ダート" else None


def fetch_market(fetch, race_id):
    values, provider = fetch(race_id)
    observed = now()
    combinations = {"-".join(map(str, key)) if isinstance(key, tuple) else str(key): value
                    for key, value in values.items()}
    return observed, dict(observed=observed.isoformat(), provider=provider,
                          timing="発走前取得", combinations=combinations)


def capture(day, expected, race_id):
    with races.mobile_browser_session() as http:
        start = get_dirt_post(day, race_id, http)
    if start is None:
        return None, None
    due = start - LEAD
    if now() < due:
        return (due, race_id), None
    if now() >= due + MINUTE:
        print(f"対象時刻経過 {race_id} 予定={expected:%H:%M} 再確認={due:%H:%M}", flush=True)
        return None, None
    with ThreadPoolExecutor(max_workers=2) as pool:
        win_job = pool.submit(fetch_market, races.win_fetch_race, race_id)
        trio_job = pool.submit(fetch_market, races.trio_fetch_race, race_id)
        win_at, win = win_job.result()
        trio_at, trio = trio_job.result()
    if not all(due <= stamp < due + MINUTE for stamp in (win_at, trio_at)):
        print(f"10分前の取得枠を超過 {race_id}", flush=True)
        return None, None
    return None, dict(race_id=race_id, race_date=day.isoformat(), scheduled_post=start.isoformat(),
                      target_at=due.isoformat(), win=win, trio=trio)


def archive(records):
    if records:
        count = store.write_records("integrated_t10_odds", records.values(), overwrite=False)
        print(f"Drive競走DBへの新規保存 {count}レース", flush=True)


def run(day, archive_only=False):
    bucket = store.setting("ODDS_STAGING_BUCKET")
    if not bucket:
        raise RuntimeError("ODDS_STAGING_BUCKET を設定してください")
    with store._session() as session, store.bucket_lock(session, bucket, f"locks/t10-{day}"):
        records = store.load_t10_stage(session, bucket, day)
        if archive_only:
            archive(records)
            return
        with races.mobile_browser_session() as http:
            ids, log = races.mobile_discover_race_ids(day, http, 1, 12)
            if not ids:
                raise RuntimeError("開催レースID未確認 " + " / ".join(log))
            queue = []
            for race_id in ids:
                if race_id in records:
                    continue
                try:
                    start = get_dirt_post(day, race_id, http)
                    if start:
                        heapq.heappush(queue, (start - LEAD, race_id))
                except Exception as exc:
                    print(f"出走表確認失敗 {race_id} {exc}", flush=True)
        print(f"{day} 取得予定 {len(queue)}レース", flush=True)
        while queue:
            due, race_id = heapq.heappop(queue)
            wait = (due - now()).total_seconds()
            if wait > 0:
                time.sleep(wait)
            batch = [(due, race_id)]
            while queue and queue[0][0] <= now():
                batch.append(heapq.heappop(queue))
            changed = False
            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [(rid, pool.submit(capture, day, when, rid)) for when, rid in batch]
                for rid, future in futures:
                    try:
                        reschedule, record = future.result()
                    except Exception as exc:
                        print(f"オッズ取得失敗 {rid} {exc}", flush=True)
                        continue
                    if reschedule:
                        heapq.heappush(queue, reschedule)
                    if record:
                        records[rid] = record
                        changed = True
                        print(f"単勝・3連複取得 {rid} {record['trio']['observed']}", flush=True)
            if changed:
                store.save_t10_stage(session, bucket, day, records)
        archive(records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-date", type=dt.date.fromisoformat,
                        help="指定日の取得済みオッズだけをDriveへ再反映 (YYYY-MM-DD)")
    args = parser.parse_args()
    run(args.archive_date or now().date(), archive_only=args.archive_date is not None)


if __name__ == "__main__":
    main()
