"""2026 coefficient continuity, explicit opt-in for 2027; dates are JST.
Planned calendar: JRA 2026/09/28, 11/17, 11/22 announcements and 2027/1/5 program.
Schedule changes require review; never infer a cancellation from an HTTP error.
"""
from datetime import date, timedelta

EXTRA_2027 = frozenset(date.fromisoformat('2027-'+s) for s in (
    '01-04','01-05','01-11','03-08','03-22','09-20','10-11','11-01','11-29','12-28'))


def model_year(day):
    year = date.fromisoformat(str(day)).year
    if year == 2026:
        return 2026
    if year == 2027:
        import drive_db_store as store
        if str(store.setting('JRA_2027_MODE') or '') == 'frozen2026' and str(store.setting('JRA_AUTO_AUX') or '0') == '1':
            return 2026
        raise ValueError('2027年の固定係数継続モード未承認・自動履歴未設定')
    raise ValueError(f'{year}年用モデル未対応')


def version_for(day, version):
    # No config check here: cached historical UI can display even offline.
    return version + '/2027-frozen2026' if date.fromisoformat(str(day)).year == 2027 else version


def planned(day):
    day = date.fromisoformat(str(day))
    if day.year == 2026:
        # Preserve the old weekend policy for 2026; the relevant append period
        # begins in December. Older holiday cards are unioned by the updater.
        return date(2026,1,4) <= day <= date(2026,12,27) and day.weekday() >= 5
    if day.year == 2027:
        return day in EXTRA_2027 or (date(2027,1,9) <= day <= date(2027,12,26) and day.weekday() >= 5)
    raise ValueError('開催年未対応')


def previous_day(day):
    d = date.fromisoformat(str(day))-timedelta(days=1)
    while not planned(d):
        d -= timedelta(days=1)
    return d


def next_day(day):
    d = date.fromisoformat(str(day))+timedelta(days=1)
    while not planned(d):
        d += timedelta(days=1)
    return d


def race_count(day, venue):
    d = date.fromisoformat(str(day))
    return 7 if date(2027,7,24) <= d <= date(2027,8,29) and venue in ('新潟','中京') else 12


def adapt_private171(source):
    """Only modify the exact known guard, after the original ZIP SHA check.
    Private model, coefficients and inference body stay untouched. Unknown source fails closed.
    """
    old = '    if not day.startswith("2026-") or not card.get("is_dirt_race"):'
    new = '    from annual_policy import model_year\n    model_year(day)\n    if not card.get("is_dirt_race"):'
    # Preserve CRLF if present; no date spoofing or source/model regeneration.
    if source.count(old) != 1:
        raise ValueError('171年次制限の原本不一致')
    if '\r\n' in source:
        new = new.replace('\n','\r\n')
    return source.replace(old,new)
