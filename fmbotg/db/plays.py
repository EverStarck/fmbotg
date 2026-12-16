"""The play index: importing scrobbles and every query over them."""

from datetime import timedelta

from sqlalchemy import and_, case, func, insert, or_, select, update

from ..domain import utcnow
from ..names import name_key
from ..periods import ALL_TIME_END
from .models import SavedStreak, User, UserAlbum, UserArtist, UserPlay, UserPlayTotal, UserTrack
from .rows import AggregateRow, PlayRow
from ._base import _Base

_UPSERT_CHUNK = 500


def _rollup_batch(user_id: int, rows: list[dict]):
    """Aggregate a batch of UserPlay insert dicts into rollup rows in one Python pass."""
    artists: dict[str, list] = {}
    albums: dict[tuple[str, str], list] = {}
    tracks: dict[tuple[str, str], list] = {}
    min_ts = rows[0]["played_at"]
    max_ts = min_ts

    for r in rows:
        ts = r["played_at"]
        if ts < min_ts:
            min_ts = ts
        elif ts > max_ts:
            max_ts = ts

        ak = r["artist_key"]
        artist = r["artist"]
        a = artists.get(ak)
        if a is None:
            artists[ak] = [artist, 1, ts, ts]
        else:
            if artist > a[0]:
                a[0] = artist
            a[1] += 1
            if ts < a[2]:
                a[2] = ts
            elif ts > a[3]:
                a[3] = ts

        bk = r["album_key"]
        if bk is not None:
            album = r["album"]
            bkey = (ak, bk)
            b = albums.get(bkey)
            if b is None:
                albums[bkey] = [artist, album, 1, ts, ts]
            else:
                if artist > b[0]:
                    b[0] = artist
                if album > b[1]:
                    b[1] = album
                b[2] += 1
                if ts < b[3]:
                    b[3] = ts
                elif ts > b[4]:
                    b[4] = ts

        tk = r["track_key"]
        track = r["track"]
        tkey = (ak, tk)
        t = tracks.get(tkey)
        if t is None:
            tracks[tkey] = [artist, track, 1, ts, ts]
        else:
            if artist > t[0]:
                t[0] = artist
            if track > t[1]:
                t[1] = track
            t[2] += 1
            if ts < t[3]:
                t[3] = ts
            elif ts > t[4]:
                t[4] = ts

    total_row = {"user_id": user_id, "playcount": len(rows), "min_played_at": min_ts, "max_played_at": max_ts}
    artist_rows = [
        {"user_id": user_id, "artist_key": ak, "artist": v[0], "playcount": v[1],
         "first_played_at": v[2], "last_played_at": v[3]}
        for ak, v in artists.items()
    ]
    album_rows = [
        {"user_id": user_id, "artist_key": ak, "album_key": bk, "artist": v[0], "album": v[1],
         "playcount": v[2], "first_played_at": v[3], "last_played_at": v[4]}
        for (ak, bk), v in albums.items()
    ]
    track_rows = [
        {"user_id": user_id, "artist_key": ak, "track_key": tk, "artist": v[0], "track": v[1],
         "playcount": v[2], "first_played_at": v[3], "last_played_at": v[4]}
        for (ak, tk), v in tracks.items()
    ]
    return total_row, artist_rows, album_rows, track_rows


def _min_expr(col, exc_col):
    return case((exc_col < col, exc_col), else_=col)


def _max_expr(col, exc_col):
    return case((exc_col > col, exc_col), else_=col)


class PlayQueries(_Base):
    async def begin_full_index(self, user_id: int) -> None:
        async with self.sessions() as session:
            user = await session.get(User, user_id)
            await self._drop_index(session, user, keep_streaks=True)
            user.updated_at = utcnow()
            await session.commit()

    async def reset_index(self, user_id: int) -> None:
        """Forget an import that turned out to be for an account the user no longer has."""
        async with self.sessions() as session:
            user = await session.get(User, user_id)
            if user is not None:
                await self._drop_index(session, user, keep_streaks=True)
                await session.commit()

    async def _upsert_rollup(self, session, model, conflict_cols: list[str], rows: list[dict],
                             name_col: str | None = None) -> None:
        for start in range(0, len(rows), _UPSERT_CHUNK):
            chunk = rows[start: start + _UPSERT_CHUNK]
            stmt = self._upsert(model).values(chunk)
            exc = stmt.excluded
            set_ = {
                "playcount": model.playcount + exc.playcount,
                "first_played_at": _min_expr(model.first_played_at, exc.first_played_at),
                "last_played_at": _max_expr(model.last_played_at, exc.last_played_at),
                "artist": _max_expr(model.artist, exc.artist),
            }
            if name_col is not None:
                set_[name_col] = _max_expr(getattr(model, name_col), getattr(exc, name_col))
            await session.execute(stmt.on_conflict_do_update(index_elements=conflict_cols, set_=set_))

    async def insert_plays(self, user_id: int, plays: list[PlayRow]) -> None:
        if not plays:
            return
        rows = [p.as_insert(user_id) for p in plays]
        total_row, artist_rows, album_rows, track_rows = _rollup_batch(user_id, rows)
        async with self.sessions() as session:
            await session.execute(insert(UserPlay), rows)

            tot_stmt = self._upsert(UserPlayTotal).values(total_row)
            await session.execute(tot_stmt.on_conflict_do_update(
                index_elements=["user_id"],
                set_={
                    "playcount": UserPlayTotal.playcount + tot_stmt.excluded.playcount,
                    "min_played_at": _min_expr(UserPlayTotal.min_played_at, tot_stmt.excluded.min_played_at),
                    "max_played_at": _max_expr(UserPlayTotal.max_played_at, tot_stmt.excluded.max_played_at),
                },
            ))
            await self._upsert_rollup(session, UserArtist, ["user_id", "artist_key"], artist_rows)
            if album_rows:
                await self._upsert_rollup(session, UserAlbum, ["user_id", "artist_key", "album_key"],
                                          album_rows, name_col="album")
            await self._upsert_rollup(session, UserTrack, ["user_id", "artist_key", "track_key"],
                                      track_rows, name_col="track")
            await session.commit()

    async def finish_index(self, user_id: int, last_scrobble_ts: int, full: bool) -> None:
        values = {"updated_at": utcnow(), "last_scrobble_ts": last_scrobble_ts}
        if full:
            values["indexed_at"] = utcnow()
        async with self.sessions() as session:
            await session.execute(update(User).where(User.id == user_id).values(**values))
            await session.commit()

    async def mark_attempt(self, user_id: int) -> None:
        async with self.sessions() as session:
            await session.execute(update(User).where(User.id == user_id).values(updated_at=utcnow()))
            await session.commit()

    async def users_due_for_update(self, limit: int, stale_after: timedelta,
                                   active_within: timedelta) -> list[User]:
        """Indexed users who used the bot recently and haven't been updated for a while."""
        now = utcnow()
        async with self.sessions() as session:
            rows = await session.scalars(
                select(User)
                .where(User.lastfm_username.is_not(None), User.indexed_at.is_not(None),
                       User.last_used > now - active_within, User.updated_at < now - stale_after)
                .order_by(User.updated_at)
                .limit(limit)
            )
            return list(rows)

    async def users_needing_import(self, limit: int, retry_after: timedelta) -> list[User]:
        """Linked users without a completed import, e.g. after a restart lost the queue."""
        async with self.sessions() as session:
            rows = await session.scalars(
                select(User)
                .where(User.lastfm_username.is_not(None), User.indexed_at.is_(None),
                       or_(User.updated_at.is_(None), User.updated_at < utcnow() - retry_after))
                .limit(limit)
            )
            return list(rows)

    @staticmethod
    def _rollup_for_subject(kind: str, subject: tuple[str, ...]):
        if kind == "artist":
            return UserArtist, [UserArtist.artist_key == name_key(subject[0])]
        if kind == "album":
            return UserAlbum, [UserAlbum.artist_key == name_key(subject[0]),
                               UserAlbum.album_key == name_key(subject[1])]
        return UserTrack, [UserTrack.artist_key == name_key(subject[0]),
                           UserTrack.track_key == name_key(subject[1])]

    @staticmethod
    def _rollup_for_kind(kind: str):
        return {
            "artists": (UserArtist, [UserArtist.artist_key], UserArtist.artist),
            "albums": (UserAlbum, [UserAlbum.artist_key, UserAlbum.album_key], UserAlbum.album),
            "tracks": (UserTrack, [UserTrack.artist_key, UserTrack.track_key], UserTrack.track),
        }[kind]

    async def play_count(self, user_id: int) -> int:
        async with self.sessions() as session:
            return await session.scalar(
                select(UserPlayTotal.playcount).where(UserPlayTotal.user_id == user_id)
            ) or 0

    async def playcounts(self, kind: str, subject: tuple[str, ...], user_ids: list[int]) -> dict[int, int]:
        """Per-user playcount for an artist, album or track among `user_ids` (who knows)."""
        if not user_ids:
            return {}
        model, subject_conds = self._rollup_for_subject(kind, subject)
        async with self.sessions() as session:
            rows = await session.execute(
                select(model.user_id, model.playcount).where(model.user_id.in_(user_ids), *subject_conds)
            )
            return {user_id: count for user_id, count in rows}

    async def top_from_plays(self, user_id: int, kind: str, from_ts: int, to_ts: int,
                             limit: int = 1000, artist: str | None = None) -> list[AggregateRow]:
        """Top artists/albums/tracks in [from_ts, to_ts). Names are matched case-insensitively."""
        if from_ts <= 0 and to_ts >= ALL_TIME_END:
            model, _, name_col = self._rollup_for_kind(kind)
            conditions = [model.user_id == user_id]
            if artist is not None:
                conditions.append(model.artist_key == name_key(artist))
            stmt = (
                select(name_col, model.artist, model.playcount)
                .where(*conditions)
                .order_by(model.playcount.desc(), name_col)
                .limit(limit)
            )
            async with self.sessions() as session:
                rows = await session.execute(stmt)
                return [AggregateRow(name, art if kind != "artists" else None, count)
                        for name, art, count in rows]

        key_columns, name_column = self._kind_columns(kind)
        conditions = [UserPlay.user_id == user_id, UserPlay.played_at >= from_ts, UserPlay.played_at < to_ts]
        if kind == "albums":
            conditions.append(UserPlay.album_key.is_not(None))
        if artist is not None:
            conditions.append(UserPlay.artist_key == name_key(artist))

        playcount = func.count().label("playcount")
        stmt = (
            select(func.max(name_column), func.max(UserPlay.artist), playcount)
            .where(*conditions)
            .group_by(*key_columns)
            .order_by(playcount.desc(), func.max(name_column))
            .limit(limit)
        )
        async with self.sessions() as session:
            rows = await session.execute(stmt)
            return [AggregateRow(name, art if kind != "artists" else None, count)
                    for name, art, count in rows]

    async def subject_stats(self, user_id: int, kind: str, subject: tuple[str, ...],
                            from_ts: int = 0, to_ts: int = ALL_TIME_END) -> tuple[int, int | None, int | None]:
        """(playcount, first play, last play) of an artist/album/track for one user."""
        if from_ts <= 0 and to_ts >= ALL_TIME_END:
            model, subject_conds = self._rollup_for_subject(kind, subject)
            stmt = select(model.playcount, model.first_played_at, model.last_played_at).where(
                model.user_id == user_id, *subject_conds
            )
            async with self.sessions() as session:
                row = (await session.execute(stmt)).one_or_none()
                return (row[0], row[1], row[2]) if row is not None else (0, None, None)

        stmt = select(func.count(), func.min(UserPlay.played_at), func.max(UserPlay.played_at)).where(
            UserPlay.user_id == user_id, UserPlay.played_at >= from_ts, UserPlay.played_at < to_ts,
            *self._subject_conditions(kind, subject),
        )
        async with self.sessions() as session:
            count, first, last = (await session.execute(stmt)).one()
            return count, first, last

    async def fm_playcounts(self, user_id: int, artist: str, track: str) -> tuple[int, int | None, int, int | None]:
        """(track plays, track last_played_at, artist plays, artist last_played_at) in one query."""
        ak, tk = name_key(artist), name_key(track)
        stmt = select(
            select(UserTrack.playcount).where(
                UserTrack.user_id == user_id, UserTrack.artist_key == ak, UserTrack.track_key == tk
            ).scalar_subquery(),
            select(UserTrack.last_played_at).where(
                UserTrack.user_id == user_id, UserTrack.artist_key == ak, UserTrack.track_key == tk
            ).scalar_subquery(),
            select(UserArtist.playcount).where(
                UserArtist.user_id == user_id, UserArtist.artist_key == ak
            ).scalar_subquery(),
            select(UserArtist.last_played_at).where(
                UserArtist.user_id == user_id, UserArtist.artist_key == ak
            ).scalar_subquery(),
        )
        async with self.sessions() as session:
            tp, t_last, ap, a_last = (await session.execute(stmt)).one()
        return int(tp or 0), t_last, int(ap or 0), a_last

    async def recent_plays(self, user_id: int, before_ts: int, limit: int) -> list[UserPlay]:
        """Newest first, strictly before `before_ts`."""
        async with self.sessions() as session:
            rows = await session.scalars(
                select(UserPlay)
                .where(UserPlay.user_id == user_id, UserPlay.played_at < before_ts)
                .order_by(UserPlay.played_at.desc(), UserPlay.id.desc())
                .limit(limit)
            )
            return list(rows)

    async def plays_between(self, user_id: int, from_ts: int, to_ts: int) -> list[UserPlay]:
        async with self.sessions() as session:
            rows = await session.scalars(
                select(UserPlay)
                .where(UserPlay.user_id == user_id, UserPlay.played_at >= from_ts, UserPlay.played_at < to_ts)
                .order_by(UserPlay.played_at)
            )
            return list(rows)

    async def count_plays(self, user_id: int, from_ts: int, to_ts: int) -> int:
        if from_ts <= 0 and to_ts >= ALL_TIME_END:
            return await self.play_count(user_id)
        async with self.sessions() as session:
            return await session.scalar(
                select(func.count()).where(UserPlay.user_id == user_id, UserPlay.played_at >= from_ts,
                                           UserPlay.played_at < to_ts)
            ) or 0

    async def discoveries(self, user_id: int, from_ts: int, to_ts: int, limit: int = 1000) -> list[tuple[str, int, int]]:
        """Artists first played in [from_ts, to_ts): (artist, first play, all-time plays), most played first."""
        stmt = (
            select(UserArtist.artist, UserArtist.first_played_at, UserArtist.playcount)
            .where(UserArtist.user_id == user_id,
                   UserArtist.first_played_at >= from_ts,
                   UserArtist.first_played_at < to_ts)
            .order_by(UserArtist.playcount.desc(), UserArtist.first_played_at)
            .limit(limit)
        )
        async with self.sessions() as session:
            return [(artist, ts, count) for artist, ts, count in await session.execute(stmt)]

    async def track_counts(self, user_id: int, artist: str, tracks: list[str]) -> dict[str, int]:
        """Plays per track name (match key) for one artist, regardless of album."""
        if not tracks:
            return {}
        keys = [name_key(t) for t in tracks]
        async with self.sessions() as session:
            rows = await session.execute(
                select(UserTrack.track_key, UserTrack.playcount)
                .where(UserTrack.user_id == user_id, UserTrack.artist_key == name_key(artist),
                       UserTrack.track_key.in_(keys))
            )
            return {key: count for key, count in rows}

    async def listening_gaps(self, user_id: int, kind: str, min_plays: int,
                             min_gap_seconds: int) -> list[tuple[str, str, int, int, int]]:
        """Things you came back to after a long break (port of PlayBuilders.ListeningGapsAsync).

        Returns (name, artist, resumed at, gap seconds, total plays) using the first long gap of each,
        longest gaps first.
        """
        model, rollup_keys, rollup_name = self._rollup_for_kind(kind)
        play_keys, _ = self._kind_columns(kind)

        # Adding +0 to playcount keeps SQLite on the PK (user_id, *keys) order so the window
        # function can stream directly from ix_user_plays_user_artist_time without a temp B-tree sort.
        join_conds = [UserPlay.user_id == user_id] + [play_keys[i] == rollup_keys[i] for i in range(len(play_keys))]
        previous = func.lag(UserPlay.played_at).over(partition_by=rollup_keys, order_by=UserPlay.played_at)

        inner = (
            select(*[k.label(f"k{i}") for i, k in enumerate(rollup_keys)],
                   rollup_name.label("name"),
                   model.artist.label("artist"),
                   UserPlay.played_at.label("played_at"),
                   previous.label("previous"),
                   model.playcount.label("total"))
            .select_from(model)
            .join(UserPlay, and_(*join_conds))
            .where(
                model.user_id == user_id,
                (model.playcount + 0) >= min_plays,
                (model.last_played_at - model.first_played_at) >= min_gap_seconds,
            )
            .subquery()
        )
        stmt = (
            select(inner)
            .where(inner.c.previous.is_not(None), inner.c.played_at - inner.c.previous >= min_gap_seconds)
            .order_by(inner.c.played_at)
        )

        seen: set[tuple] = set()
        gaps = []
        async with self.sessions() as session:
            for row in await session.execute(stmt):
                key = tuple(row[i] for i in range(len(play_keys)))
                if key in seen:
                    continue  # FMBot reports the first long gap per item
                seen.add(key)
                gaps.append((row.name, row.artist, row.played_at, row.played_at - row.previous, row.total))
        gaps.sort(key=lambda g: -g[3])
        return gaps

    async def search_library(self, user_id: int, kind: str, text: str, limit: int = 10) -> list[AggregateRow]:
        """Your artists/albums/tracks whose name contains `text`, most played first."""
        model, keys, name_col = self._rollup_for_kind(kind)
        key_col = keys[-1]
        stmt = (
            select(name_col, model.artist, model.playcount)
            .where(model.user_id == user_id, key_col.contains(name_key(text), autoescape=True))
            .order_by(model.playcount.desc())
            .limit(limit)
        )
        async with self.sessions() as session:
            return [AggregateRow(n, a if kind != "artists" else None, c) for n, a, c in await session.execute(stmt)]

    async def subject_timestamps(self, user_id: int, kind: str, subject: tuple[str, ...]) -> list[int]:
        async with self.sessions() as session:
            rows = await session.scalars(
                select(UserPlay.played_at).where(UserPlay.user_id == user_id, *self._subject_conditions(kind, subject))
            )
            return list(rows)

    async def save_streak(self, user_id: int, streak: "SavedStreak") -> bool:
        """Insert, or update the saved streak with the same start. Returns True if it was new."""
        async with self.sessions() as session:
            existing = await session.scalar(select(SavedStreak).where(
                SavedStreak.user_id == user_id, SavedStreak.started == streak.started))
            if existing is None:
                streak.user_id = user_id
                session.add(streak)
            else:
                for column in ("artist", "album", "track", "artist_count", "album_count", "track_count", "ended"):
                    setattr(existing, column, getattr(streak, column))
            await session.commit()
            return existing is None

    async def saved_streaks(self, user_id: int, limit: int = 15) -> list[SavedStreak]:
        async with self.sessions() as session:
            rows = await session.scalars(
                select(SavedStreak).where(SavedStreak.user_id == user_id).order_by(SavedStreak.started.desc()).limit(limit)
            )
            return list(rows)

    async def global_playcounts(self, kind: str, subject: tuple[str, ...], limit: int = 100) -> list[tuple[User, int]]:
        """Top listeners of an artist/album/track among everyone with an imported history."""
        model, subject_conds = self._rollup_for_subject(kind, subject)
        stmt = (
            select(User, model.playcount)
            .join(model, model.user_id == User.id)
            .where(User.indexed_at.is_not(None), User.lastfm_username.is_not(None), User.global_hidden.is_not(True),
                   *subject_conds)
            .order_by(model.playcount.desc(), User.id)
            .limit(limit)
        )
        async with self.sessions() as session:
            return [(user, count) for user, count in await session.execute(stmt)]

    async def group_top(self, user_ids: list[int], kind: str, from_ts: int, to_ts: int,
                        limit: int = 100) -> list[tuple[str, str | None, int, int]]:
        """(name, artist, plays, listeners) across several people's play index (server top lists)."""
        if not user_ids:
            return []
        if from_ts <= 0 and to_ts >= ALL_TIME_END:
            model, keys, name_col = self._rollup_for_kind(kind)
            plays = func.sum(model.playcount).label("plays")
            stmt = (
                select(func.max(name_col), func.max(model.artist), plays, func.count())
                .where(model.user_id.in_(user_ids))
                .group_by(*keys)
                .order_by(plays.desc(), func.max(name_col))
                .limit(limit)
            )
            async with self.sessions() as session:
                return [(name, artist if kind != "artists" else None, count, listeners)
                        for name, artist, count, listeners in await session.execute(stmt)]

        keys, name_col = self._kind_columns(kind)
        conditions = [UserPlay.user_id.in_(user_ids), UserPlay.played_at >= from_ts, UserPlay.played_at < to_ts]
        if kind == "albums":
            conditions.append(UserPlay.album_key.is_not(None))
        plays = func.count().label("plays")
        stmt = (
            select(func.max(name_col), func.max(UserPlay.artist), plays, func.count(UserPlay.user_id.distinct()))
            .where(*conditions)
            .group_by(*keys)
            .order_by(plays.desc(), func.max(name_col))
            .limit(limit)
        )
        async with self.sessions() as session:
            return [(name, artist if kind != "artists" else None, count, listeners)
                    for name, artist, count, listeners in await session.execute(stmt)]

    async def track_playcounts(self, user_ids: list[int], from_ts: int, to_ts: int
                               ) -> list[tuple[int, str, str, int]]:
        """(user id, artist, track, plays) per user and track in a range, for listening time."""
        if not user_ids:
            return []
        if from_ts <= 0 and to_ts >= ALL_TIME_END:
            stmt = select(UserTrack.user_id, UserTrack.artist, UserTrack.track, UserTrack.playcount).where(
                UserTrack.user_id.in_(user_ids)
            )
            async with self.sessions() as session:
                return [(u, a, t, c) for u, a, t, c in await session.execute(stmt)]

        plays = func.count()
        stmt = (
            select(UserPlay.user_id, func.max(UserPlay.artist), func.max(UserPlay.track), plays)
            .where(UserPlay.user_id.in_(user_ids), UserPlay.played_at >= from_ts, UserPlay.played_at < to_ts)
            .group_by(UserPlay.user_id, UserPlay.artist_key, UserPlay.track_key)
        )
        async with self.sessions() as session:
            return [(u, a, t, c) for u, a, t, c in await session.execute(stmt)]
