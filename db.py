"""The database: koi's long-term memory in Postgres (optional).

Set KOI_DB_URL to a Postgres connection string and every run is written
to the `koi` schema (see db/001_schema.sql). If the variable is missing or
the database can't be reached, koi carries on exactly as before: the database
never decides what gets sent, it only remembers.
"""

import sys

try:
    import psycopg
    from psycopg.types.json import Jsonb
except ImportError:  # the database is optional
    psycopg = None


def why(exc):
    """A short, safe reason (never the message itself: it can contain the host)."""
    m = str(exc).lower()
    for key, words in (("startup option", ("unsupported startup parameter",)),
                       ("password", ("password authentication", "authentication failed")),
                       ("tenant", ("tenant or user not found", "tenant")),
                       ("dns", ("resolve host", "name or service not known", "nodename")),
                       ("timeout", ("timeout", "timed out")),
                       ("refused", ("refused",)),
                       ("ssl", ("ssl",)),
                       ("url", ("invalid dsn", "missing", "invalid connection option", "invalid uri"))):
        if any(w in m for w in words):
            return key
    return type(exc).__name__


class Database:
    last_problem = None   # read by the health notes

    def __init__(self, conn):
        self.conn = conn

    @classmethod
    def open(cls, url):
        if not url:
            Database.last_problem = "no url"
            return None
        if psycopg is None:
            Database.last_problem = "no driver"
            print("db: psycopg not installed", file=sys.stderr)
            return None
        try:
            # prepare_threshold=None keeps it friendly with connection poolers. Poolers such as
            # Neon's (-pooler hosts) refuse startup options, so there the time limit comes from
            # the role instead (alter role ... set statement_timeout = '30s').
            extra = {} if "-pooler." in url else {"options": "-c statement_timeout=30000"}
            conn = psycopg.connect(url, connect_timeout=10, prepare_threshold=None, **extra)
            Database.last_problem = None
            return cls(conn)
        except Exception as exc:  # never print the message: it can contain the host
            Database.last_problem = why(exc)
            print(f"db: unavailable ({Database.last_problem})", file=sys.stderr)
            return None

    def record(self, windows, results, items, stats):
        """windows: {key: (label, type)}; results: {key: (n_items or None, error or None)};
        items: dicts from the readers, with optional _fp/_liked/_stars/_tags/_sent;
        stats: checks/errors/new/sent. Returns True if everything was stored."""
        try:
            with self.conn.transaction(), self.conn.cursor() as cur:
                cur.executemany(
                    """insert into koi.windows (key, label, kind) values (%s, %s, %s)
                       on conflict (key) do update set label = excluded.label, kind = excluded.kind,
                       updated_at = now()
                       where (windows.label, windows.kind) is distinct from (excluded.label, excluded.kind)""",
                    [(k, label, kind) for k, (label, kind) in windows.items()])
                cur.execute(
                    """insert into koi.runs (checks, errors, fresh, sent)
                       values (%s, %s, %s, %s) returning id""",
                    (stats.get("checks", 0), stats.get("errors", 0), stats.get("new", 0), stats.get("sent", 0)))
                run = cur.fetchone()[0]
                cur.executemany(
                    """insert into koi.visits (run_id, window_key, ok, items, error)
                       values (%s, %s, %s, %s, %s)""",
                    [(run, k, err is None, n, err) for k, (n, err) in results.items()])
                rows, done = [], set()
                for it in items:
                    if it["_fp"] in done:
                        continue
                    done.add(it["_fp"])
                    rows.append((it["_fp"], it["source"], it["title"][:500], it.get("org"), it.get("place"),
                                 it.get("kind"), it.get("link"), it.get("published"), it.get("_liked"),
                                 it.get("_stars"), it.get("_tags"), it.get("_sent"), it.get("_closes")))
                cur.executemany(
                    """insert into koi.jobs (fp, window_key, title, org, place, kind, link, published_at,
                                                 liked, stars, tags, sent_at, closes_on)
                       values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                       on conflict (fp) do update set
                         last_seen_at = now(),
                         title = excluded.title, org = excluded.org, place = excluded.place,
                         kind = excluded.kind, link = excluded.link,
                         published_at = coalesce(excluded.published_at, jobs.published_at),
                         liked = coalesce(excluded.liked, jobs.liked),
                         stars = coalesce(excluded.stars, jobs.stars),
                         tags = coalesce(excluded.tags, jobs.tags),
                         sent_at = coalesce(jobs.sent_at, excluded.sent_at),
                         closes_on = coalesce(excluded.closes_on, jobs.closes_on)""",
                    rows)
            print(f"db: stored {len(results)} visits, {len(rows)} jobs")
            return True
        except Exception as exc:
            Database.last_problem = "write " + why(exc)
            print(f"db: write failed ({Database.last_problem})", file=sys.stderr)
            try:
                self.conn.rollback()
            except Exception:
                pass
            return False

    def tap(self, fp, who, verdict):
        """Done or Pass (see db/006_koi_hands.sql). False if the job isn't in the database."""
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("select koi.tap(%s, %s, %s)", (fp, who, verdict))
            return bool(cur.fetchone()[0])

    def untap(self, fp, who):
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("select koi.untap(%s, %s)", (fp, who))

    def set_status(self, fp, who, status):
        """interview | offer | rejected | applied | waiting. The status now stored, or None."""
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("select koi.set_status(%s, %s, %s)", (fp, who, status))
            return cur.fetchone()[0]

    # ---- applications: what each user applied for, summarised for later ----

    def pending_applications(self, limit=3):
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("""select a.id, a.who, a.title, a.org, a.link, a.attempts, c.window_key
                           from koi.applications a join koi.jobs c using (fp)
                           where a.summary_state = 'pending' order by a.applied_at limit %s""", (limit,))
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def save_summary(self, app_id, state, raw_text=None, company=None, role=None, skills=None, closing=None):
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("""update koi.applications set summary_state = %s, raw_text = coalesce(%s, raw_text),
                             summary_company = %s, summary_role = %s, skills = %s, closing = %s,
                             attempts = attempts + 1, updated_at = now() where id = %s""",
                        (state, raw_text, company, role, skills, closing, app_id))

    def retry_later(self, app_id, give_up_after=4):
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("""update koi.applications set attempts = attempts + 1, updated_at = now(),
                             summary_state = case when attempts + 1 >= %s then 'failed' else summary_state end
                           where id = %s returning summary_state""", (give_up_after, app_id))
            return cur.fetchone()[0]

    # ---- the oracle's opinions and users' past choices ----

    def recent_choices(self, limit=15):
        """[(verdict, title, org)] most recent first, for teaching the oracle."""
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("""(select p.verdict, c.title, c.org from koi.taps p join koi.jobs c using (fp)
                            where p.verdict = 'done' and c.window_key <> 'practice' order by p.at desc limit %s)
                           union all
                           (select p.verdict, c.title, c.org from koi.taps p join koi.jobs c using (fp)
                            where p.verdict = 'pass' and c.window_key <> 'practice' order by p.at desc limit %s)""",
                        (limit, limit))
            return cur.fetchall()

    def save_opinions(self, rows):
        """rows: [(fp, fit, stars, reason)]; the jobs must already be stored."""
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.executemany("""insert into koi.opinions (fp, fit, stars, reason)
                               select %s, %s, %s, %s where exists (select 1 from koi.jobs where fp = %s)
                               on conflict (fp) do update set fit = excluded.fit, stars = excluded.stars,
                                 reason = excluded.reason, at = now()""",
                            [(fp, fit, st, rs, fp) for fp, fit, st, rs in rows])

    # ---- following up: repeats, how applications went, windows about to close ----

    def recently_sent(self, days=30):
        """[(title, org, window_key, sent_at)] of jobs sent in the last `days`, to spot a post coming round again."""
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("""select title, org, window_key, sent_at from koi.jobs
                           where sent_at > now() - make_interval(days => %s) and window_key <> 'practice'""", (days,))
            return cur.fetchall()

    def quiet_applications(self, after_days=10, forget_days=45, per_person=3):
        """Applications still marked 'applied' with no word for a while: [{id, fp, who, title, org, applied_at}]."""
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("""select id, fp, who, title, org, applied_at from (
                             select a.*, row_number() over (partition by who order by applied_at) as n
                             from koi.applications a
                             where status = 'applied'
                               and coalesce(nudged_at, applied_at) < now() - make_interval(days => %s)
                               and applied_at > now() - make_interval(days => %s)) q
                           where n <= %s order by who, applied_at""", (after_days, forget_days, per_person))
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def nudged(self, app_ids):
        if not app_ids:
            return
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("update koi.applications set nudged_at = now() where id = any(%s)", (list(app_ids),))

    def closing_on(self, day):
        """Sent jobs closing on `day` that an active user hasn't tapped: [{who, title, org, link}]."""
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("""select w.who, c.title, c.org, c.link
                           from koi.jobs c
                           cross join (select distinct who from koi.taps) w
                           where c.closes_on = %s and c.sent_at is not null and c.window_key <> 'practice'
                             and not exists (select 1 from koi.taps p where p.fp = c.fp and p.who = w.who)
                           order by w.who, c.stars desc nulls last, c.sent_at""", (day,))
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def note(self, key, value=None):
        """Read (value=None) or write a small JSON note."""
        with self.conn.transaction(), self.conn.cursor() as cur:
            if value is None:
                cur.execute("select value from koi.notes where key = %s", (key,))
                row = cur.fetchone()
                return row[0] if row else None
            cur.execute("""insert into koi.notes (key, value) values (%s, %s)
                           on conflict (key) do update set value = excluded.value, at = now()""",
                        (key, Jsonb(value)))

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass
