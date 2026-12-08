import json
from contextlib import contextmanager

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    key   text PRIMARY KEY,
    value jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS courses (
    id         integer PRIMARY KEY,
    fullname   text NOT NULL,
    shortname  text,
    url        text,
    outline    jsonb,
    synced_at  timestamptz
);

-- Um item é qualquer coisa que se pode ler: atividade, capítulo de livro,
-- ficheiro, discussão de fórum, descrição de tópico.
CREATE TABLE IF NOT EXISTS items (
    key          text PRIMARY KEY,
    course_id    integer NOT NULL,
    section      text,
    kind         text NOT NULL,
    title        text NOT NULL,
    url          text,
    text         text NOT NULL DEFAULT '',
    hash         text NOT NULL,
    meta         jsonb NOT NULL DEFAULT '{}',
    first_seen   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    removed      boolean NOT NULL DEFAULT false,
    tsv          tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('portuguese', coalesce(title, '')), 'A') ||
        setweight(to_tsvector('portuguese', coalesce(section, '')), 'B') ||
        setweight(to_tsvector('portuguese', left(coalesce(text, ''), 300000)), 'C')
    ) STORED
);
CREATE INDEX IF NOT EXISTS items_tsv ON items USING gin (tsv);
CREATE INDEX IF NOT EXISTS items_course ON items (course_id);

CREATE TABLE IF NOT EXISTS changes (
    id         bigserial PRIMARY KEY,
    at         timestamptz NOT NULL DEFAULT now(),
    course_id  integer NOT NULL,
    item_key   text NOT NULL,
    change     text NOT NULL,      -- novo | alterado | removido
    title      text NOT NULL,
    section    text
);
CREATE INDEX IF NOT EXISTS changes_at ON changes (at DESC);

CREATE TABLE IF NOT EXISTS deadlines (
    key        text PRIMARY KEY,
    course_id  integer NOT NULL,
    kind       text NOT NULL,
    title      text NOT NULL,
    url        text,
    opens_at   timestamptz,
    due_at     timestamptz,
    cutoff_at  timestamptz
);
"""

pool = ConnectionPool(config.DATABASE_URL, min_size=1, max_size=5,
                      kwargs={"row_factory": dict_row, "autocommit": True}, open=False)


def init():
    pool.open(wait=True)
    with pool.connection() as c:
        c.execute(SCHEMA)


@contextmanager
def conn():
    with pool.connection() as c:
        yield c


def get_state(key, default=None):
    with conn() as c:
        row = c.execute("SELECT value FROM state WHERE key=%s", (key,)).fetchone()
    return row["value"] if row else default


def set_state(key, value):
    with conn() as c:
        c.execute("INSERT INTO state(key, value) VALUES (%s, %s) "
                  "ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value)))
