import logging
import os
import csv
import psycopg2
import psycopg2.extras
import psycopg2.pool
from contextlib import contextmanager
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

log = logging.getLogger(__name__)

# ─────────────────────────────────────────
# CSV fallback (no Postgres required)
# ─────────────────────────────────────────
_mode = None  # "db" | "csv"
_csv_cache = {}

_DATA_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "database", "clean_data")
)

_CSV_TABLES = {
    "fact_match": "clean_fact_match.csv",
    "fact_ticket": "clean_fact_ticket.csv",
    "dim_team": "clean_dim_team.csv",
    "dim_player": "clean_dim_player.csv",
    "fact_ranking": "clean_fact_ranking.csv",
    "fact_hotel": "clean_fact_hotel.csv",
    "fact_restaurant": "clean_fact_restaurant.csv",
    "fact_event": "clean_fact_event.csv",
    "event_experience_detail": "clean_event_experience_detail.csv",
    "event_sports_detail": "clean_event_sports_detail.csv",
    "dim_event_category": "clean_dim_event_category.csv",
}

_INT_FIELDS = {
    "team_id",
    "player_id",
    "ranking_id",
    "hotel_id",
    "restaurant_id",
    "event_id",
    "event_category_id",
    "ticket_id",
    "review_count",
    "google_reviews_count",
    "caps",
    "goals",
    "age",
    "rank",
    "previous_rank",
    "rank_change",
}

_FLOAT_FIELDS = {
    "latitude",
    "longitude",
    "star_rating",
    "google_review_score",
    "total_points",
    "price_usd",
}

_BOOL_FIELDS = {
    "is_star",
    "disability_access",
}


def _to_bool(v):
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in {"true", "t", "1", "yes", "y"}:
        return True
    if s in {"false", "f", "0", "no", "n"}:
        return False
    return None


def _coerce_row(row):
    out = {}
    for k, v in row.items():
        if v is None:
            out[k] = None
            continue
        vv = v.strip() if isinstance(v, str) else v
        if vv == "":
            out[k] = None
            continue
        if k in _INT_FIELDS:
            try:
                out[k] = int(float(vv))
                continue
            except (TypeError, ValueError):
                pass
        if k in _FLOAT_FIELDS:
            try:
                out[k] = float(vv)
                continue
            except (TypeError, ValueError):
                pass
        if k in _BOOL_FIELDS:
            b = _to_bool(vv)
            out[k] = b if b is not None else vv
            continue
        out[k] = vv
    return out


def _load_csv_table(table_name):
    if table_name not in _CSV_TABLES:
        raise KeyError(f"Unknown CSV table: {table_name}")
    if table_name in _csv_cache:
        return _csv_cache[table_name]
    path = os.path.join(_DATA_DIR, _CSV_TABLES[table_name])
    with open(path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        rows = [_coerce_row(r) for r in reader]
    _csv_cache[table_name] = rows
    return rows


def _ilike(haystack, needle):
    if haystack is None or needle is None:
        return False
    return str(needle).lower() in str(haystack).lower()


def _ensure_mode():
    """Pick DB mode if configured; otherwise fall back to CSV data."""
    global _mode
    if _mode is not None:
        return _mode

    host = os.getenv("DB_HOST")
    dbname = os.getenv("DB_NAME")
    user = os.getenv("DB_USER")
    password = os.getenv("DB_PASSWORD")

    placeholders = {"your-db-host", "your-db-name", "your-db-user", "your-db-password"}
    if not host or not dbname or not user or not password:
        _mode = "csv"
        log.warning("DB env missing; using CSV fallback from %s", _DATA_DIR)
        return _mode
    if str(host).strip() in placeholders or str(dbname).strip() in placeholders:
        _mode = "csv"
        log.warning("DB env appears unconfigured; using CSV fallback from %s", _DATA_DIR)
        return _mode

    try:
        _get_pool()
        _mode = "db"
    except Exception as exc:
        _mode = "csv"
        log.warning("DB init failed (%s); using CSV fallback from %s", exc, _DATA_DIR)
    return _mode


# ─────────────────────────────────────────
# Connection Pool (lazy-initialized)
# ─────────────────────────────────────────
_pool = None

def _get_pool():
    global _pool
    if _pool is None:
        _pool = psycopg2.pool.ThreadedConnectionPool(
            minconn=2,
            maxconn=10,
            host=os.getenv("DB_HOST"),
            port=int(os.getenv("DB_PORT", 5432)),
            dbname=os.getenv("DB_NAME"),
            user=os.getenv("DB_USER"),
            password=os.getenv("DB_PASSWORD"),
            sslmode=os.getenv("DB_SSLMODE", "require"),
        )
    return _pool

@contextmanager
def _conn():
    """Borrow a connection from the pool; rollback and return it on error."""
    _ensure_mode()
    if _mode != "db":
        raise psycopg2.OperationalError("DB not available (CSV fallback active)")
    pool = _get_pool()
    conn = pool.getconn()
    try:
        yield conn
    except psycopg2.Error:
        conn.rollback()  # reset broken transaction before returning to pool
        raise
    finally:
        pool.putconn(conn)

def query(sql, params=None, conn=None):
    """Execute a query and return a list of dicts.

    Pass conn= to reuse an existing connection (avoids extra round-trips
    in functions that run multiple queries, e.g. get_event_detail).
    Raises psycopg2.Error on DB failure — callers can catch if needed.
    """
    def _run(c):
        with c.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            try:
                cur.execute(sql, params or [])
                return [dict(r) for r in cur.fetchall()]
            except psycopg2.Error as exc:
                log.error("Query failed: %s | params=%s | error=%s", sql.strip(), params, exc)
                raise

    _ensure_mode()
    if _mode != "db":
        raise psycopg2.OperationalError("DB not available (CSV fallback active)")
    if conn is not None:
        return _run(conn)
    with _conn() as c:
        return _run(c)


# ─────────────────────────────────────────
# 1. Matches
# ─────────────────────────────────────────

def get_all_matches():
    """Return all matches ordered by date."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("fact_match")
        keep = ("match_number", "date", "day_of_week", "time_pt", "team1", "team2", "group", "stage", "venue")
        out = [{k: r.get(k) for k in keep} for r in rows]
        out.sort(key=lambda r: (r.get("date") or "", r.get("time_pt") or ""))
        return out
    return query("""
        SELECT match_number, date, day_of_week, time_pt,
               team1, team2, "group", stage, venue
        FROM fact_match
        ORDER BY date, time_pt
    """)

def get_match_by_id(match_number):
    """Return a single match by match number."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("fact_match")
        for r in rows:
            if str(r.get("match_number")) == str(match_number):
                keep = (
                    "match_number", "date", "day_of_week", "time_pt",
                    "team1", "team2", "group", "stage", "venue", "venue_address", "notes",
                )
                return [{k: r.get(k) for k in keep}]
        return []
    return query("""
        SELECT match_number, date, day_of_week, time_pt,
               team1, team2, "group", stage, venue, venue_address, notes
        FROM fact_match
        WHERE match_number = %s
    """, [match_number])


# ─────────────────────────────────────────
# 2. Tickets
# ─────────────────────────────────────────

def get_tickets_by_match(match_number):
    """Return all ticket options for a given match."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("fact_ticket")
        out = []
        for r in rows:
            if str(r.get("match_number")) == str(match_number):
                out.append(
                    {
                        "ticket_id": r.get("ticket_id"),
                        "seating_section": r.get("seating_section"),
                        "section_level": r.get("section_level"),
                        "ticket_category": r.get("ticket_category"),
                        "price_usd": r.get("price_usd"),
                        "ticket_status": r.get("ticket_status"),
                        "matchup": r.get("matchup"),
                    }
                )
        out.sort(key=lambda r: (r.get("price_usd") is None, r.get("price_usd")))
        return out
    return query("""
        SELECT ticket_id, seating_section, section_level,
               ticket_category, price_usd, ticket_status, matchup
        FROM fact_ticket
        WHERE match_number = %s
        ORDER BY price_usd
    """, [match_number])

def get_all_tickets():
    """Return all ticket options."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("fact_ticket")
        keep = (
            "ticket_id", "match_number", "matchup", "match_date",
            "seating_section", "section_level", "ticket_category", "price_usd", "ticket_status",
        )
        out = [{k: r.get(k) for k in keep} for r in rows]
        out.sort(key=lambda r: (r.get("match_date") or "", r.get("price_usd") is None, r.get("price_usd")))
        return out
    return query("""
        SELECT ticket_id, match_number, matchup,
               match_date, seating_section, section_level,
               ticket_category, price_usd, ticket_status
        FROM fact_ticket
        ORDER BY match_date, price_usd
    """)


# ─────────────────────────────────────────
# 3. Teams
# ─────────────────────────────────────────

def get_all_teams():
    """Return all teams playing in LA."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("dim_team")
        keep = ("team_id", "country", "federation", "status", "group_stage", "matches_in_la")
        out = [{k: r.get(k) for k in keep} for r in rows]
        out.sort(key=lambda r: (r.get("group_stage") or "", r.get("country") or ""))
        return out
    return query("""
        SELECT team_id, country, federation, status,
               group_stage, matches_in_la
        FROM dim_team
        ORDER BY group_stage, country
    """)

def get_team_by_country(country):
    """Return a single team by country name."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("dim_team")
        for r in rows:
            if str(r.get("country")) == str(country):
                keep = (
                    "team_id", "country", "federation", "status",
                    "possible_teams", "group_stage", "matches_in_la", "notes",
                )
                return [{k: r.get(k) for k in keep}]
        return []
    return query("""
        SELECT team_id, country, federation, status,
               possible_teams, group_stage, matches_in_la, notes
        FROM dim_team
        WHERE country = %s
    """, [country])


# ─────────────────────────────────────────
# 4. Players
# ─────────────────────────────────────────

def get_all_players(limit=500, offset=0, search=None):
    """Return players with optional name/team search and pagination."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("dim_player")
        if search:
            rows = [r for r in rows if _ilike(r.get("player_name"), search) or _ilike(r.get("team"), search)]
        rows.sort(key=lambda r: (r.get("team") or "", not bool(r.get("is_star")), -(r.get("goals") or 0)))
        sliced = rows[offset: offset + limit]
        keep = ("player_id", "player_name", "team", "position", "club", "age", "caps", "goals", "is_star")
        return [{k: r.get(k) for k in keep} for r in sliced]
    if search:
        return query("""
            SELECT player_id, player_name, team, position,
                   club, age, caps, goals, is_star
            FROM dim_player
            WHERE player_name ILIKE %s OR team ILIKE %s
            ORDER BY team, is_star DESC
            LIMIT %s OFFSET %s
        """, [f"%{search}%", f"%{search}%", limit, offset])
    return query("""
        SELECT player_id, player_name, team, position,
               club, age, caps, goals, is_star
        FROM dim_player
        ORDER BY team, is_star DESC
        LIMIT %s OFFSET %s
    """, [limit, offset])

def get_players_by_team(team_country):
    """Return all players for a given team."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("dim_player")
        out = [r for r in rows if str(r.get("team")) == str(team_country)]
        out.sort(key=lambda r: (not bool(r.get("is_star")), -(r.get("goals") or 0)))
        keep = ("player_id", "player_name", "position", "club", "age", "caps", "goals", "is_star", "notes")
        return [{k: r.get(k) for k in keep} for r in out]
    return query("""
        SELECT player_id, player_name, position,
               club, age, caps, goals, is_star, notes
        FROM dim_player
        WHERE team = %s
        ORDER BY is_star DESC, goals DESC
    """, [team_country])

def get_star_players():
    """Return only star players."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("dim_player")
        out = [r for r in rows if bool(r.get("is_star"))]
        out.sort(key=lambda r: (-(r.get("goals") or 0), r.get("player_name") or ""))
        keep = ("player_id", "player_name", "team", "position", "club", "age", "caps", "goals")
        return [{k: r.get(k) for k in keep} for r in out]
    return query("""
        SELECT player_id, player_name, team, position,
               club, age, caps, goals
        FROM dim_player
        WHERE is_star = TRUE
        ORDER BY goals DESC
    """)


# ─────────────────────────────────────────
# 5. FIFA Rankings
# ─────────────────────────────────────────

def get_all_rankings():
    """Return FIFA rankings for all LA teams."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("fact_ranking")
        keep = ("ranking_id", "rank", "country", "total_points", "previous_rank", "rank_change", "confederation")
        out = [{k: r.get(k) for k in keep} for r in rows]
        out.sort(key=lambda r: (r.get("rank") is None, r.get("rank") or 10**9))
        return out
    return query("""
        SELECT ranking_id, rank, country,
               total_points, previous_rank, rank_change,
               confederation
        FROM fact_ranking
        ORDER BY rank
    """)


# ─────────────────────────────────────────
# 6. Hotels
# ─────────────────────────────────────────

def get_all_hotels():
    """Return all hotels ordered by star rating."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("fact_hotel")
        keep = (
            "hotel_id", "hotel_name", "region", "address",
            "star_rating", "price_band", "latitude", "longitude",
            "google_reviews_count",
        )
        out = [{k: r.get(k) for k in keep} for r in rows]
        out.sort(key=lambda r: (-(r.get("star_rating") or 0), -(r.get("google_reviews_count") or 0)))
        return out
    return query("""
        SELECT hotel_id, hotel_name, region, address,
               star_rating, price_band, latitude, longitude,
               google_reviews_count
        FROM fact_hotel
        ORDER BY star_rating DESC
    """)

def get_hotels_by_region(region):
    """Return hotels filtered by region."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("fact_hotel")
        out = [r for r in rows if _ilike(r.get("region"), region)]
        keep = ("hotel_id", "hotel_name", "region", "address", "star_rating", "price_band", "latitude", "longitude")
        out2 = [{k: r.get(k) for k in keep} for r in out]
        out2.sort(key=lambda r: (-(r.get("star_rating") or 0)))
        return out2
    return query("""
        SELECT hotel_id, hotel_name, region, address,
               star_rating, price_band, latitude, longitude
        FROM fact_hotel
        WHERE region ILIKE %s
        ORDER BY star_rating DESC
    """, [f"%{region}%"])

def get_hotels_by_price_band(price_band):
    """Return hotels filtered by price band."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("fact_hotel")
        out = [r for r in rows if str(r.get("price_band")) == str(price_band)]
        keep = ("hotel_id", "hotel_name", "region", "address", "star_rating", "price_band", "latitude", "longitude")
        out2 = [{k: r.get(k) for k in keep} for r in out]
        out2.sort(key=lambda r: (-(r.get("star_rating") or 0)))
        return out2
    return query("""
        SELECT hotel_id, hotel_name, region, address,
               star_rating, price_band, latitude, longitude
        FROM fact_hotel
        WHERE price_band = %s
        ORDER BY star_rating DESC
    """, [price_band])


# ─────────────────────────────────────────
# 7. Restaurants
# ─────────────────────────────────────────

def get_all_restaurants(limit=500, offset=0, search=None, region=None):
    """Return restaurants with optional name/region search and pagination."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("fact_restaurant")
        if search:
            rows = [r for r in rows if _ilike(r.get("restaurant_name"), search)]
        if region:
            rows = [r for r in rows if _ilike(r.get("region"), region)]
        rows.sort(key=lambda r: (-(r.get("google_review_score") or 0), -(r.get("review_count") or 0)))
        sliced = rows[offset: offset + limit]
        keep = (
            "restaurant_id", "restaurant_name", "region",
            "address", "price_range", "flavor",
            "google_review_score", "review_count", "disability_access",
        )
        return [{k: r.get(k) for k in keep} for r in sliced]
    conditions = []
    params = []
    if search:
        conditions.append("restaurant_name ILIKE %s")
        params.append(f"%{search}%")
    if region:
        conditions.append("region ILIKE %s")
        params.append(f"%{region}%")
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    return query(f"""
        SELECT restaurant_id, restaurant_name, region,
               address, price_range, flavor,
               google_review_score, review_count, disability_access
        FROM fact_restaurant
        {where}
        ORDER BY google_review_score DESC
        LIMIT %s OFFSET %s
    """, params + [limit, offset])

def get_restaurants_by_flavor(flavor):
    """Return restaurants filtered by cuisine type."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("fact_restaurant")
        out = [r for r in rows if _ilike(r.get("flavor"), flavor)]
        out.sort(key=lambda r: (-(r.get("google_review_score") or 0), -(r.get("review_count") or 0)))
        keep = ("restaurant_id", "restaurant_name", "region", "address", "price_range", "flavor", "google_review_score")
        return [{k: r.get(k) for k in keep} for r in out]
    return query("""
        SELECT restaurant_id, restaurant_name, region,
               address, price_range, flavor, google_review_score
        FROM fact_restaurant
        WHERE flavor ILIKE %s
        ORDER BY google_review_score DESC
    """, [f"%{flavor}%"])


# ─────────────────────────────────────────
# 8. Events
# ─────────────────────────────────────────

def get_all_events(limit=500, offset=0, search=None, area=None):
    """Return events with optional name/area search and pagination."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("fact_event")
        if search:
            rows = [r for r in rows if _ilike(r.get("event_name"), search)]
        if area:
            rows = [r for r in rows if _ilike(r.get("area"), area) or _ilike(r.get("city"), area)]
        rows.sort(key=lambda r: (r.get("start_date") or "", r.get("event_id") or 0))
        sliced = rows[offset: offset + limit]
        cats = {r["event_category_id"]: r["category"] for r in _load_csv_table("dim_event_category") if r.get("event_category_id") is not None}
        out = []
        for r in sliced:
            out.append(
                {
                    "event_id": r.get("event_id"),
                    "event_name": r.get("event_name"),
                    "category": r.get("category"),
                    "event_category_id": r.get("event_category_id"),
                    "event_type": r.get("event_type"),
                    "venue_name": r.get("venue_name"),
                    "area": r.get("area"),
                    "city": r.get("city"),
                    "start_date": r.get("start_date"),
                    "end_date": r.get("end_date"),
                    "event_time": r.get("event_time"),
                    "detail_type": r.get("detail_type"),
                    "source_url": r.get("source_url"),
                    "category_label": cats.get(r.get("event_category_id")),
                }
            )
        return out
    conditions = []
    params = []
    if search:
        conditions.append("e.event_name ILIKE %s")
        params.append(f"%{search}%")
    if area:
        conditions.append("(e.area ILIKE %s OR e.city ILIKE %s)")
        params.extend([f"%{area}%", f"%{area}%"])
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    return query(f"""
        SELECT e.event_id, e.event_name, e.category,
               e.event_category_id,
               e.event_type, e.venue_name, e.area, e.city,
               e.start_date, e.end_date, e.event_time,
               e.detail_type, e.source_url, c.category AS category_label
        FROM fact_event e
        LEFT JOIN dim_event_category c
               ON e.event_category_id = c.event_category_id
        {where}
        ORDER BY e.start_date
        LIMIT %s OFFSET %s
    """, params + [limit, offset])

def get_events_by_category(category):
    """Return events filtered by category."""
    if _ensure_mode() != "db":
        rows = _load_csv_table("fact_event")
        out = [r for r in rows if _ilike(r.get("category"), category)]
        out.sort(key=lambda r: (r.get("start_date") or "", r.get("event_id") or 0))
        keep = ("event_id", "event_name", "category", "venue_name", "area", "city", "start_date", "end_date", "event_time")
        return [{k: r.get(k) for k in keep} for r in out]
    return query("""
        SELECT e.event_id, e.event_name, e.category,
               e.venue_name, e.area, e.city,
               e.start_date, e.end_date, e.event_time
        FROM fact_event e
        WHERE e.category ILIKE %s
        ORDER BY e.start_date
    """, [f"%{category}%"])

def get_event_detail(event_id):
    """Return full event detail including experience or sports sub-detail."""
    if _ensure_mode() != "db":
        events = _load_csv_table("fact_event")
        cats = {r["event_category_id"]: r["category"] for r in _load_csv_table("dim_event_category") if r.get("event_category_id") is not None}
        base = next((r for r in events if str(r.get("event_id")) == str(event_id)), None)
        if not base:
            return None
        event = dict(base)
        event["category_label"] = cats.get(event.get("event_category_id"))

        exp = next((r for r in _load_csv_table("event_experience_detail") if str(r.get("event_id")) == str(event_id)), None)
        if exp:
            event["experience_detail"] = exp
        spt = next((r for r in _load_csv_table("event_sports_detail") if str(r.get("event_id")) == str(event_id)), None)
        if spt:
            event["sports_detail"] = spt
        return event
    with _conn() as conn:
        base = query("""
            SELECT e.*, c.category AS category_label
            FROM fact_event e
            LEFT JOIN dim_event_category c
                   ON e.event_category_id = c.event_category_id
            WHERE e.event_id = %s
        """, [event_id], conn=conn)

        if not base:
            return None

        event = base[0]

        exp = query("SELECT * FROM event_experience_detail WHERE event_id = %s", [event_id], conn=conn)
        if exp:
            event["experience_detail"] = exp[0]

        spt = query("SELECT * FROM event_sports_detail WHERE event_id = %s", [event_id], conn=conn)
        if spt:
            event["sports_detail"] = spt[0]

        return event


# ─────────────────────────────────────────
# 11. Journey helpers
# ─────────────────────────────────────────

def get_events_by_categories(category_ids, limit=80):
    """Return events in the given category_id list, joined with experience detail."""
    if _ensure_mode() != "db":
        if not category_ids:
            return []
        ids = {int(x) for x in category_ids}
        events = [r for r in _load_csv_table("fact_event") if r.get("event_category_id") in ids]
        events.sort(key=lambda r: (r.get("event_id") or 0))
        cats = {r["event_category_id"]: r["category"] for r in _load_csv_table("dim_event_category") if r.get("event_category_id") is not None}
        exp_by_id = {r.get("event_id"): r for r in _load_csv_table("event_experience_detail")}
        out = []
        for r in events[:limit]:
            row = {
                "event_id": r.get("event_id"),
                "event_name": r.get("event_name"),
                "category": r.get("category"),
                "venue_name": r.get("venue_name"),
                "area": r.get("area"),
                "city": r.get("city"),
                "start_date": r.get("start_date"),
                "end_date": r.get("end_date"),
                "event_time": r.get("event_time"),
                "category_label": cats.get(r.get("event_category_id")),
            }
            ed = exp_by_id.get(r.get("event_id"))
            if ed:
                row["ticket_price"] = ed.get("ticket_price")
                row["admission_info"] = ed.get("admission_info")
                row["recommended_duration"] = ed.get("recommended_duration")
            out.append(row)
        return out
    if not category_ids:
        return []
    placeholders = ','.join(['%s'] * len(category_ids))
    return query(f"""
        SELECT e.event_id, e.event_name, e.category,
               e.venue_name, e.area, e.city,
               e.start_date, e.end_date, e.event_time,
               c.category AS category_label,
               ed.ticket_price, ed.admission_info, ed.recommended_duration
        FROM fact_event e
        LEFT JOIN dim_event_category c ON e.event_category_id = c.event_category_id
        LEFT JOIN event_experience_detail ed ON e.event_id = ed.event_id
        WHERE e.event_category_id::int IN ({placeholders})
        ORDER BY e.event_id
        LIMIT %s
    """, category_ids + [limit])

def recommend_hotels_for_budget(price_band):
    """Return up to 3 hotels matching the price band, ordered by star rating."""
    if _ensure_mode() != "db":
        rows = [r for r in _load_csv_table("fact_hotel") if str(r.get("price_band")) == str(price_band)]
        rows.sort(key=lambda r: (-(r.get("star_rating") or 0), -(r.get("google_reviews_count") or 0)))
        keep = (
            "hotel_id", "hotel_name", "region", "address",
            "star_rating", "price_band", "google_reviews_count",
            "latitude", "longitude",
        )
        return [{k: r.get(k) for k in keep} for r in rows[:3]]
    return query("""
        SELECT hotel_id, hotel_name, region, address,
               star_rating, price_band, google_reviews_count,
               latitude, longitude
        FROM fact_hotel
        WHERE price_band = %s
        ORDER BY star_rating DESC, google_reviews_count DESC
        LIMIT 3
    """, [price_band])

def recommend_restaurants_for_budget(price_ranges, limit=20):
    """Return restaurants matching any of the given price_range values."""
    if _ensure_mode() != "db":
        if not price_ranges:
            return []
        wanted = {str(x) for x in price_ranges}
        rows = [r for r in _load_csv_table("fact_restaurant") if str(r.get("price_range")) in wanted]
        rows.sort(key=lambda r: (-(r.get("google_review_score") or 0), -(r.get("review_count") or 0)))
        keep = ("restaurant_id", "restaurant_name", "region", "address", "price_range", "flavor", "google_review_score")
        return [{k: r.get(k) for k in keep} for r in rows[:limit]]
    if not price_ranges:
        return []
    placeholders = ','.join(['%s'] * len(price_ranges))
    return query(f"""
        SELECT restaurant_id, restaurant_name, region,
               address, price_range, flavor, google_review_score
        FROM fact_restaurant
        WHERE price_range IN ({placeholders})
        ORDER BY google_review_score DESC
        LIMIT %s
    """, price_ranges + [limit])


# ─────────────────────────────────────────
# Test (run this file directly to verify)
# ─────────────────────────────────────────
if __name__ == "__main__":
    print("── Matches ──")
    matches = get_all_matches()
    for m in matches:
        print(f"  {m['match_number']} | {m['date']} | {m['team1']} vs {m['team2']}")

    print("\n── Star Players ──")
    stars = get_star_players()
    for p in stars:
        print(f"  {p['player_name']} ({p['team']}) - {p['goals']} goals")

    print("\n── Hotels ──")
    hotels = get_all_hotels()
    for h in hotels[:3]:
        print(f"  {h['hotel_name']} | {h['region']} | {h['price_band']}")

    print("\n── Restaurants ──")
    restaurants = get_all_restaurants(limit=3)
    for r in restaurants:
        print(f"  {r['restaurant_name']} | {r['region']} | {r['price_range']}")

    print("\nAll queries tested successfully!")
