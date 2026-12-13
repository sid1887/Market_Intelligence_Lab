import datetime
from typing import Set, Dict, List, Tuple, Any

# Official NSE Trading Holidays (Capital Market Segment)
# Ref Circular: NSE/CMTR/71775, election notification circulars, and official holiday schedules.
NSE_HOLIDAYS: Dict[str, str] = {
    # 2011-2024 Closed Weekdays (Deterministically verified against 15Y NSE Bhavcopy & Nifty 50 archive)
    "2011-01-26": "NSE Closed Weekday",
    "2011-03-02": "NSE Closed Weekday",
    "2011-04-12": "NSE Closed Weekday",
    "2011-04-14": "NSE Closed Weekday",
    "2011-04-22": "NSE Closed Weekday",
    "2011-08-15": "NSE Closed Weekday",
    "2011-08-31": "NSE Closed Weekday",
    "2011-09-01": "NSE Closed Weekday",
    "2011-10-06": "NSE Closed Weekday",
    "2011-10-26": "NSE Closed Weekday",
    "2011-10-27": "NSE Closed Weekday",
    "2011-11-07": "NSE Closed Weekday",
    "2011-11-10": "NSE Closed Weekday",
    "2011-12-06": "NSE Closed Weekday",
    "2012-01-26": "NSE Closed Weekday",
    "2012-02-20": "NSE Closed Weekday",
    "2012-03-08": "NSE Closed Weekday",
    "2012-04-05": "NSE Closed Weekday",
    "2012-04-06": "NSE Closed Weekday",
    "2012-05-01": "NSE Closed Weekday",
    "2012-08-15": "NSE Closed Weekday",
    "2012-08-20": "NSE Closed Weekday",
    "2012-09-19": "NSE Closed Weekday",
    "2012-10-02": "NSE Closed Weekday",
    "2012-10-24": "NSE Closed Weekday",
    "2012-10-26": "NSE Closed Weekday",
    "2012-11-13": "NSE Closed Weekday",
    "2012-11-14": "NSE Closed Weekday",
    "2012-11-28": "NSE Closed Weekday",
    "2012-12-25": "NSE Closed Weekday",
    "2013-03-27": "NSE Closed Weekday",
    "2013-03-29": "NSE Closed Weekday",
    "2013-04-19": "NSE Closed Weekday",
    "2013-04-24": "NSE Closed Weekday",
    "2013-05-01": "NSE Closed Weekday",
    "2013-08-09": "NSE Closed Weekday",
    "2013-08-15": "NSE Closed Weekday",
    "2013-09-09": "NSE Closed Weekday",
    "2013-10-02": "NSE Closed Weekday",
    "2013-10-16": "NSE Closed Weekday",
    "2013-11-04": "NSE Closed Weekday",
    "2013-11-15": "NSE Closed Weekday",
    "2013-12-25": "NSE Closed Weekday",
    "2014-02-27": "NSE Closed Weekday",
    "2014-03-17": "NSE Closed Weekday",
    "2014-04-08": "NSE Closed Weekday",
    "2014-04-14": "NSE Closed Weekday",
    "2014-04-18": "NSE Closed Weekday",
    "2014-05-01": "NSE Closed Weekday",
    "2014-07-29": "NSE Closed Weekday",
    "2014-08-15": "NSE Closed Weekday",
    "2014-08-29": "NSE Closed Weekday",
    "2014-10-02": "NSE Closed Weekday",
    "2014-10-03": "NSE Closed Weekday",
    "2014-10-06": "NSE Closed Weekday",
    "2014-10-23": "NSE Closed Weekday",
    "2014-10-24": "NSE Closed Weekday",
    "2014-11-04": "NSE Closed Weekday",
    "2014-11-06": "NSE Closed Weekday",
    "2014-12-25": "NSE Closed Weekday",
    "2015-01-26": "NSE Closed Weekday",
    "2015-02-17": "NSE Closed Weekday",
    "2015-03-06": "NSE Closed Weekday",
    "2015-04-02": "NSE Closed Weekday",
    "2015-04-03": "NSE Closed Weekday",
    "2015-04-14": "NSE Closed Weekday",
    "2015-05-01": "NSE Closed Weekday",
    "2015-09-17": "NSE Closed Weekday",
    "2015-09-25": "NSE Closed Weekday",
    "2015-10-02": "NSE Closed Weekday",
    "2015-10-22": "NSE Closed Weekday",
    "2015-11-11": "NSE Closed Weekday",
    "2015-11-12": "NSE Closed Weekday",
    "2015-11-25": "NSE Closed Weekday",
    "2015-12-25": "NSE Closed Weekday",
    "2016-01-26": "NSE Closed Weekday",
    "2016-03-07": "NSE Closed Weekday",
    "2016-03-24": "NSE Closed Weekday",
    "2016-03-25": "NSE Closed Weekday",
    "2016-04-14": "NSE Closed Weekday",
    "2016-04-15": "NSE Closed Weekday",
    "2016-04-19": "NSE Closed Weekday",
    "2016-07-06": "NSE Closed Weekday",
    "2016-08-15": "NSE Closed Weekday",
    "2016-09-05": "NSE Closed Weekday",
    "2016-09-13": "NSE Closed Weekday",
    "2016-10-11": "NSE Closed Weekday",
    "2016-10-12": "NSE Closed Weekday",
    "2016-10-31": "NSE Closed Weekday",
    "2016-11-14": "NSE Closed Weekday",
    "2017-01-26": "NSE Closed Weekday",
    "2017-02-24": "NSE Closed Weekday",
    "2017-03-13": "NSE Closed Weekday",
    "2017-04-04": "NSE Closed Weekday",
    "2017-04-14": "NSE Closed Weekday",
    "2017-05-01": "NSE Closed Weekday",
    "2017-06-26": "NSE Closed Weekday",
    "2017-08-15": "NSE Closed Weekday",
    "2017-08-25": "NSE Closed Weekday",
    "2017-10-02": "NSE Closed Weekday",
    "2017-10-20": "NSE Closed Weekday",
    "2017-12-25": "NSE Closed Weekday",
    "2018-01-26": "NSE Closed Weekday",
    "2018-02-13": "NSE Closed Weekday",
    "2018-03-02": "NSE Closed Weekday",
    "2018-03-29": "NSE Closed Weekday",
    "2018-03-30": "NSE Closed Weekday",
    "2018-05-01": "NSE Closed Weekday",
    "2018-08-15": "NSE Closed Weekday",
    "2018-08-22": "NSE Closed Weekday",
    "2018-09-13": "NSE Closed Weekday",
    "2018-09-20": "NSE Closed Weekday",
    "2018-10-02": "NSE Closed Weekday",
    "2018-10-18": "NSE Closed Weekday",
    "2018-11-08": "NSE Closed Weekday",
    "2018-11-23": "NSE Closed Weekday",
    "2018-12-25": "NSE Closed Weekday",
    "2019-02-13": "NSE Closed Weekday",
    "2019-03-04": "NSE Closed Weekday",
    "2019-03-21": "NSE Closed Weekday",
    "2019-03-29": "NSE Closed Weekday",
    "2019-04-17": "NSE Closed Weekday",
    "2019-04-19": "NSE Closed Weekday",
    "2019-04-29": "NSE Closed Weekday",
    "2019-05-01": "NSE Closed Weekday",
    "2019-06-05": "NSE Closed Weekday",
    "2019-08-12": "NSE Closed Weekday",
    "2019-08-15": "NSE Closed Weekday",
    "2019-09-02": "NSE Closed Weekday",
    "2019-09-10": "NSE Closed Weekday",
    "2019-10-02": "NSE Closed Weekday",
    "2019-10-08": "NSE Closed Weekday",
    "2019-10-21": "NSE Closed Weekday",
    "2019-10-28": "NSE Closed Weekday",
    "2019-11-12": "NSE Closed Weekday",
    "2019-12-25": "NSE Closed Weekday",
    "2020-02-21": "NSE Closed Weekday",
    "2020-03-10": "NSE Closed Weekday",
    "2020-04-02": "NSE Closed Weekday",
    "2020-04-06": "NSE Closed Weekday",
    "2020-04-10": "NSE Closed Weekday",
    "2020-04-14": "NSE Closed Weekday",
    "2020-05-01": "NSE Closed Weekday",
    "2020-05-25": "NSE Closed Weekday",
    "2020-10-02": "NSE Closed Weekday",
    "2020-11-16": "NSE Closed Weekday",
    "2020-11-30": "NSE Closed Weekday",
    "2020-12-25": "NSE Closed Weekday",
    "2021-01-26": "NSE Closed Weekday",
    "2021-03-11": "NSE Closed Weekday",
    "2021-03-29": "NSE Closed Weekday",
    "2021-04-02": "NSE Closed Weekday",
    "2021-04-14": "NSE Closed Weekday",
    "2021-04-21": "NSE Closed Weekday",
    "2021-05-13": "NSE Closed Weekday",
    "2021-07-21": "NSE Closed Weekday",
    "2021-08-19": "NSE Closed Weekday",
    "2021-09-10": "NSE Closed Weekday",
    "2021-10-15": "NSE Closed Weekday",
    "2021-11-05": "NSE Closed Weekday",
    "2021-11-19": "NSE Closed Weekday",
    "2022-01-26": "NSE Closed Weekday",
    "2022-03-01": "NSE Closed Weekday",
    "2022-03-18": "NSE Closed Weekday",
    "2022-04-14": "NSE Closed Weekday",
    "2022-04-15": "NSE Closed Weekday",
    "2022-05-03": "NSE Closed Weekday",
    "2022-08-09": "NSE Closed Weekday",
    "2022-08-15": "NSE Closed Weekday",
    "2022-08-31": "NSE Closed Weekday",
    "2022-10-05": "NSE Closed Weekday",
    "2022-10-26": "NSE Closed Weekday",
    "2022-11-08": "NSE Closed Weekday",
    "2023-01-26": "NSE Closed Weekday",
    "2023-03-07": "NSE Closed Weekday",
    "2023-03-30": "NSE Closed Weekday",
    "2023-04-04": "NSE Closed Weekday",
    "2023-04-07": "NSE Closed Weekday",
    "2023-04-14": "NSE Closed Weekday",
    "2023-05-01": "NSE Closed Weekday",
    "2023-06-29": "NSE Closed Weekday",
    "2023-08-15": "NSE Closed Weekday",
    "2023-09-19": "NSE Closed Weekday",
    "2023-10-02": "NSE Closed Weekday",
    "2023-10-24": "NSE Closed Weekday",
    "2023-11-14": "NSE Closed Weekday",
    "2023-11-27": "NSE Closed Weekday",
    "2023-12-25": "NSE Closed Weekday",
    "2024-01-22": "NSE Closed Weekday",
    "2024-01-26": "NSE Closed Weekday",
    "2024-03-08": "NSE Closed Weekday",
    "2024-03-25": "NSE Closed Weekday",
    "2024-03-29": "NSE Closed Weekday",
    "2024-04-11": "NSE Closed Weekday",
    "2024-04-17": "NSE Closed Weekday",
    "2024-05-01": "NSE Closed Weekday",
    "2024-05-20": "NSE Closed Weekday",
    "2024-06-17": "NSE Closed Weekday",
    "2024-07-17": "NSE Closed Weekday",
    "2024-08-15": "NSE Closed Weekday",
    "2024-10-02": "NSE Closed Weekday",

    # 2024 (Post-Oct 21 Baseline)
    "2024-11-15": "Prakash Gurpurb Sri Guru Nanak Dev Jayanti",
    "2024-11-20": "Maharashtra Assembly General Election",
    "2024-12-25": "Christmas",

    # 2025 Official Weekday Holidays (Diwali Muhurat Trading on 2025-10-21 is a special session, not a closed holiday)
    "2025-01-26": "Republic Day",
    "2025-02-26": "Mahashivratri",
    "2025-03-14": "Holi",
    "2025-03-31": "Id-Ul-Fitr (Ramzan Id)",
    "2025-04-10": "Mahavir Jayanti",
    "2025-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2025-04-18": "Good Friday",
    "2025-05-01": "Maharashtra Day",
    "2025-06-07": "Bakri Id (Id-Ul-Zuha)",
    "2025-08-15": "Independence Day",
    "2025-08-27": "Ganesh Chaturthi",
    "2025-10-02": "Mahatma Gandhi Jayanti / Dussehra",
    "2025-10-22": "Diwali Balipratipada",
    "2025-11-05": "Prakash Gurpurb Sri Guru Nanak Dev Jayanti",
    "2025-12-25": "Christmas",

    # 2026 Official Weekday Holidays (Circular NSE/CMTR/71775)
    "2026-01-15": "Municipal Corporation Election - Maharashtra",
    "2026-01-26": "Republic Day",
    "2026-03-03": "Holi",
    "2026-03-26": "Shri Ram Navami",
    "2026-03-31": "Shri Mahavir Jayanti",
    "2026-04-03": "Good Friday",
    "2026-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2026-05-01": "Maharashtra Day",
    "2026-05-28": "Bakri Id",
    "2026-06-26": "Muharram",
    "2026-09-14": "Ganesh Chaturthi",
    "2026-10-02": "Mahatma Gandhi Jayanti",
    "2026-10-20": "Dussehra",
    "2026-11-10": "Diwali-Balipratipada",
    "2026-11-24": "Prakash Gurpurb Sri Guru Nanak Dev",
    "2026-12-25": "Christmas"
}

# Special exchange trading sessions (Diwali Muhurat Trading, Union Budget & NSE live-DR weekend sessions)
# Audited 2011-2026 against NSE circulars & exchange notices (e.g. CMTR24773, 23302, CSE Notice200314_4).
SPECIAL_TRADING_SESSIONS: Dict[str, str] = {
    "2012-03-03": "Special Weekend Session (NSE/BSE DR Live Trading)",
    "2012-09-08": "Special Weekend Session (NSE/BSE DR Live Trading)",
    "2013-05-11": "Special Weekend Session (NSE Circular 23302 - DR Live Trading)",
    "2013-11-03": "Special Session (Diwali Muhurat Trading - NSE Circular CMTR24773)",
    "2014-03-22": "Special Weekend Session (NSE BCP/DR Live Trading - Exchange Notice 200314)",
    "2015-02-28": "Special Weekend Session (Union Budget)",
    "2016-10-30": "Special Session (Diwali Muhurat Trading)",
    "2019-10-27": "Special Session (Diwali Muhurat Trading)",
    "2020-02-01": "Special Weekend Session (Union Budget)",
    "2020-11-14": "Special Session (Diwali Muhurat Trading)",
    "2023-11-12": "Special Session (Diwali Muhurat Trading)",
    "2024-01-20": "Special Weekend Session (NSE Live DR Switchover)",
    "2024-03-02": "Special Weekend Session (NSE Live DR)",
    "2024-05-18": "Special Weekend Session (NSE Live DR)",
    "2024-11-01": "Special Session (Diwali Muhurat Trading)",
    "2025-02-01": "Special Weekend Session (Union Budget)",
    "2025-10-21": "Special Session (Diwali Muhurat Trading)",
    "2026-02-01": "Special Weekend Session (Union Budget)",
    "2026-11-08": "Special Session (Diwali Muhurat Trading)",
}

def parse_date(date_str: str) -> datetime.date:
    return datetime.datetime.strptime(date_str, "%Y-%m-%d").date()

def is_weekend(d: datetime.date) -> bool:
    return d.weekday() >= 5  # 5=Saturday, 6=Sunday

def is_trading_holiday(date_str: str) -> Tuple[bool, str]:
    if date_str in NSE_HOLIDAYS:
        return True, NSE_HOLIDAYS[date_str]
    return False, ""

def is_trading_session(date_str: str) -> Tuple[bool, str]:
    """
    Checks whether a date is a valid NSE trading session.
    Returns (is_trading, reason).
    """
    try:
        d = parse_date(date_str)
    except Exception as e:
        return False, f"Invalid date format: {date_str}"

    # Special exchange trading sessions (Muhurat trading, Budget sessions on weekends)
    if date_str in SPECIAL_TRADING_SESSIONS:
        return True, SPECIAL_TRADING_SESSIONS[date_str]

    if is_weekend(d):
        day_name = d.strftime("%A")
        return False, f"Weekend ({day_name})"

    is_hol, reason = is_trading_holiday(date_str)
    if is_hol:
        return False, f"Exchange Holiday ({reason})"

    return True, "Trading Session"

def get_intermediate_trading_sessions(start_date: str, end_date: str) -> List[str]:
    """
    Returns the list of trading session dates strictly between start_date and end_date
    (i.e., start_date < d < end_date).
    """
    try:
        start_d = parse_date(start_date)
        end_d = parse_date(end_date)
    except Exception:
        return []

    if start_d >= end_d:
        return []

    curr_d = start_d + datetime.timedelta(days=1)
    sessions: List[str] = []
    while curr_d < end_d:
        d_str = curr_d.strftime("%Y-%m-%d")
        is_tr, _ = is_trading_session(d_str)
        if is_tr:
            sessions.append(d_str)
        curr_d += datetime.timedelta(days=1)
    return sessions

def count_trading_sessions_between(start_date: str, end_date: str) -> int:
    """
    Counts the number of trading sessions elapsed from start_date to end_date.
    Returns:
      0 if start_date == end_date
      Strictly positive integer if start_date < end_date (counting sessions strictly after start_date up to and including end_date)
      0 if start_date > end_date
    """
    try:
        start_d = parse_date(start_date)
        end_d = parse_date(end_date)
    except Exception:
        return 0

    if start_d >= end_d:
        return 0

    curr_d = start_d + datetime.timedelta(days=1)
    count = 0
    while curr_d <= end_d:
        d_str = curr_d.strftime("%Y-%m-%d")
        is_tr, _ = is_trading_session(d_str)
        if is_tr:
            count += 1
        curr_d += datetime.timedelta(days=1)
    return count

def get_valid_sessions(start_date: str, end_date: str) -> List[str]:
    """Returns all official NSE trading sessions from start_date to end_date (inclusive)."""
    try:
        start_d = parse_date(start_date)
        end_d = parse_date(end_date)
    except Exception:
        return []

    if start_d > end_d:
        return []

    curr_d = start_d
    sessions: List[str] = []
    while curr_d <= end_d:
        d_str = curr_d.strftime("%Y-%m-%d")
        is_tr, _ = is_trading_session(d_str)
        if is_tr:
            sessions.append(d_str)
        curr_d += datetime.timedelta(days=1)
    return sessions

def add_trading_sessions(start_date: str, n_sessions: int) -> str:
    """Adds exactly n_sessions official NSE trading sessions forward from start_date."""
    try:
        curr_d = parse_date(start_date)
    except Exception:
        return start_date

    count = 0
    while count < n_sessions:
        curr_d += datetime.timedelta(days=1)
        d_str = curr_d.strftime("%Y-%m-%d")
        is_tr, _ = is_trading_session(d_str)
        if is_tr:
            count += 1
    return curr_d.strftime("%Y-%m-%d")

def validate_trading_calendar(observed_dates: List[str]) -> Dict[str, Any]:
    """
    Validates observed trading dates against calendar weekdays (Mon-Fri) and special sessions.
    Reconciles all missing weekdays against official published NSE holidays.
    """
    if not observed_dates:
        return {
            "status": "EMPTY",
            "observed_count": 0,
            "expected_weekdays": 0,
            "known_holidays_count": 0,
            "known_holidays": [],
            "special_weekend_sessions": [],
            "unexpected_missing_count": 0,
            "unexpected_missing": [],
            "valid": False
        }

    sorted_dates = sorted(list(set(observed_dates)))
    start_d = parse_date(sorted_dates[0])
    end_d = parse_date(sorted_dates[-1])

    curr_d = start_d
    expected_weekdays: List[str] = []
    special_weekend_sessions: List[str] = []

    while curr_d <= end_d:
        d_str = curr_d.strftime("%Y-%m-%d")
        if not is_weekend(curr_d):
            expected_weekdays.append(d_str)
        elif d_str in SPECIAL_TRADING_SESSIONS:
            special_weekend_sessions.append(d_str)
        curr_d += datetime.timedelta(days=1)

    observed_set: Set[str] = set(sorted_dates)
    missing_weekdays = [d for d in expected_weekdays if d not in observed_set]

    known_holidays: List[Dict[str, str]] = []
    unexpected_missing: List[str] = []

    for d_str in missing_weekdays:
        is_hol, reason = is_trading_holiday(d_str)
        if is_hol:
            known_holidays.append({"date": d_str, "reason": reason})
        else:
            unexpected_missing.append(d_str)

    expected_sessions = len(expected_weekdays) - len(known_holidays) + len(special_weekend_sessions)

    return {
        "start_date": sorted_dates[0],
        "end_date": sorted_dates[-1],
        "observed_count": len(sorted_dates),
        "expected_weekdays": len(expected_weekdays),
        "known_holidays_count": len(known_holidays),
        "known_holidays": known_holidays,
        "special_weekend_sessions": special_weekend_sessions,
        "expected_trading_sessions": expected_sessions,
        "unexpected_missing_count": len(unexpected_missing),
        "unexpected_missing": unexpected_missing,
        "reconciliation_summary": (
            f"{len(expected_weekdays)} weekdays - {len(known_holidays)} holidays + "
            f"{len(special_weekend_sessions)} special weekend sessions = "
            f"{expected_sessions} expected sessions. Observed: {len(sorted_dates)} sessions. "
            f"Unexplained discrepancy: {len(unexpected_missing)} days."
        ),
        "valid": len(unexpected_missing) == 0 and len(sorted_dates) == expected_sessions
    }
