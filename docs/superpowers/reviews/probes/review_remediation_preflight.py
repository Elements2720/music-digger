"""Stdlib-only probes for the review-remediation spec.

Run from the repository root with a plain interpreter (no venv needed):

    python3 docs/superpowers/reviews/probes/review_remediation_preflight.py

Each probe prints OPEN while the defect is present and FIXED once the matching
plan task has landed. The SQLite probes check the revision arithmetic and the
adoption rule that plan Task 4 relies on, against the real schema string in
temporary databases; they never open ``storage/``.
"""

from __future__ import annotations

import ast
import asyncio
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "backend" / "src"))

from domain._validation import normalize_artist_key  # noqa: E402
from domain.entities.dj_set import TrackMatch  # noqa: E402
from domain.entities.track import Track  # noqa: E402
from domain.use_cases.dj_set_helper import DJSetHelper  # noqa: E402
from domain.value_objects.audio_features import EmbeddingVector  # noqa: E402


class _Tracks:
    def __init__(self, reference: Track, matches: tuple[TrackMatch, ...]) -> None:
        self._reference = reference
        self._matches = matches

    async def get_by_id(self, track_id: str) -> Track | None:
        return self._reference

    async def find_similar(self, embedding, search_filter=None):
        return self._matches


class _Blacklist:
    def __init__(self, artists: frozenset[str]) -> None:
        self._artists = artists

    async def get_blocked_artist_keys(self) -> frozenset[str]:
        return self._artists

    async def get_blocked_track_keys(self) -> frozenset[str]:
        return frozenset()


def _reference() -> Track:
    return Track(
        id="a",
        title="Reference",
        artist="Ref",
        bpm=124.0,
        key="8A",
        embedding=EmbeddingVector((1.0, 0.0)),
    )


def probe_audio_score() -> bool:
    candidate = Track(id="b", title="B", artist="Other", bpm=124.0, key="8A")
    helper = DJSetHelper(
        _Tracks(_reference(), (TrackMatch(track=candidate, similarity_score=0.93),))
    )
    evaluation = asyncio.run(helper.suggest_next("a"))[0].evaluation
    fixed = evaluation.audio_score == 93.0 and evaluation.score == 97.9
    print(
        f"[{'FIXED' if fixed else 'OPEN '}] suggest_next audio score: "
        f"audio_score={evaluation.audio_score} score={evaluation.score} "
        "(expected 93.0 / 97.9 for a 0.93 cosine match, same key, same BPM)"
    )
    return fixed


def probe_blacklist_keys() -> bool:
    blocked = Track(id="b", title="Rej", artist="Âme", bpm=124.0, key="8A")
    helper = DJSetHelper(
        _Tracks(_reference(), (TrackMatch(track=blocked, similarity_score=0.9),)),
        blacklist_repository=_Blacklist(frozenset({normalize_artist_key("Âme")})),
    )
    suggestions = asyncio.run(helper.suggest_next("a"))
    fixed = len(suggestions) == 0
    print(
        f"[{'FIXED' if fixed else 'OPEN '}] suggest_next blacklist: "
        f"{len(suggestions)} suggestion(s) for a blacklisted accented artist "
        "(expected 0)"
    )
    return fixed


def _schema() -> str:
    source = (
        ROOT / "backend/src/data/datasources/local/sqlite_client.py"
    ).read_text(encoding="utf-8")
    for node in ast.parse(source).body:
        if (
            isinstance(node, ast.Assign)
            and getattr(node.targets[0], "id", None) == "SCHEMA"
        ):
            return ast.literal_eval(node.value)
    raise RuntimeError("SCHEMA not found")


def probe_heard_revision_arithmetic() -> bool:
    """One heard UPDATE moves the catalog revision by exactly its rowcount."""
    db = sqlite3.connect(":memory:")
    db.executescript(_schema())
    db.execute(
        "INSERT INTO tracks(id, title, artist, normalized_key) VALUES ('t1','T','A','a|t')"
    )
    db.commit()

    def revision() -> int:
        row = db.execute(
            "SELECT revision FROM cache_revisions WHERE scope = 'catalog'"
        ).fetchone()
        return int(row[0]) if row else 0

    sql = "UPDATE tracks SET is_heard = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?"
    results = []
    for label, params, expected in (
        ("existing row", (1, "t1"), 1),
        ("same value again", (1, "t1"), 1),
        ("missing row", (1, "nope"), 0),
    ):
        before = revision()
        rowcount = db.execute(sql, params).rowcount
        after = revision()
        db.commit()
        ok = rowcount == expected and after == before + rowcount
        results.append(ok)
        print(
            f"[{'OK   ' if ok else 'FAIL '}] heard UPDATE ({label}): "
            f"rowcount={rowcount} revision {before} -> {after}"
        )

    # A foreign bump between the two reads must be visible as a mismatch.
    before = revision()
    db.execute(
        "UPDATE cache_revisions SET revision = revision + 1 WHERE scope = 'catalog'"
    )
    rowcount = db.execute(sql, (0, "t1")).rowcount
    after = revision()
    db.commit()
    detected = after != before + rowcount
    results.append(detected)
    print(
        f"[{'OK   ' if detected else 'FAIL '}] foreign bump is detected: "
        f"revision {before} -> {after} with rowcount={rowcount}"
    )
    return all(results)


def probe_adoption_rule_never_hides_foreign_writes() -> bool:
    """Simulate the Task 4 rule with two connections on one WAL database file."""
    import tempfile

    sql = "UPDATE tracks SET is_heard = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?"
    rev_sql = "SELECT revision FROM cache_revisions WHERE scope = 'catalog'"

    def revision(conn: sqlite3.Connection) -> int:
        row = conn.execute(rev_sql).fetchone()
        return int(row[0]) if row else 0

    def foreign_write(conn: sqlite3.Connection, n: int) -> None:
        conn.execute(
            "INSERT INTO tracks(id, title, artist, normalized_key) VALUES (?,?,?,?)",
            (f"f{n}", "T", "B", f"b|{n}"),
        )
        conn.commit()

    outcomes = []
    # Where the foreign commit lands relative to the heard write.
    for case in ("none", "before_read", "between_read_and_update", "after_commit"):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "probe.db")
            ours = sqlite3.connect(path)
            ours.execute("PRAGMA journal_mode=WAL")
            ours.executescript(_schema())
            ours.execute(
                "INSERT INTO tracks(id, title, artist, normalized_key) "
                "VALUES ('t1','T','A','a|t')"
            )
            ours.commit()
            theirs = sqlite3.connect(path)
            seen = revision(ours)  # caches warmed at this revision

            if case == "before_read":
                foreign_write(theirs, 1)
            before = revision(ours)
            if case == "between_read_and_update":
                foreign_write(theirs, 2)
            changed = ours.execute(sql, (1, "t1")).rowcount
            after = revision(ours)
            ours.commit()
            if changed > 0 and seen == before and after == before + changed:
                seen = after
            if case == "after_commit":
                foreign_write(theirs, 3)

            invalidates = revision(ours) != seen
            expected = case != "none"
            ok = invalidates == expected
            outcomes.append(ok)
            print(
                f"[{'OK   ' if ok else 'FAIL '}] adoption rule, foreign write "
                f"{case}: next read invalidates={invalidates} (expected {expected})"
            )
            ours.close()
            theirs.close()
    return all(outcomes)


def main() -> int:
    audio = probe_audio_score()
    blacklist = probe_blacklist_keys()
    arithmetic = probe_heard_revision_arithmetic()
    arithmetic = probe_adoption_rule_never_hides_foreign_writes() and arithmetic
    print(
        f"\nbugs fixed: {int(audio) + int(blacklist)}/2; "
        f"revision arithmetic holds: {arithmetic}"
    )
    return 0 if arithmetic else 1


if __name__ == "__main__":
    raise SystemExit(main())
