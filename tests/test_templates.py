import httpx

from fmbotg.domain import Target
from fmbotg.handlers.top import rank_change
from fmbotg.lastfm import LastFmClient, Scrobble
from fmbotg.templates import TemplateContext, render, unknown_variables


def _context(loved: bool = False, album: str = "Kid A") -> TemplateContext:
    def lastfm_api(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"track": {"userplaycount": "12"}})

    current = Scrobble("Idioteque", "Radiohead", album, "https://x/<t>", None, True, None, loved)
    lastfm = LastFmClient("k", "s", http=httpx.AsyncClient(transport=httpx.MockTransport(lastfm_api)))
    return TemplateContext(Target("alice", None, True), "Alice <3", current, None, 1234, lastfm, db=None)


async def test_template_escapes_text_and_values_and_formats_options():
    text = await render("$$title: {{track.name}} <b>by</b> {{track.artist}}\n"
                        "{{user.display-name}}: {{track.plays}} plays of {{lastfm.total-scrobbles}}\n"
                        "$$footer: {{track.url}}\n$$color: #ff0000", _context())
    assert text.split("\n") == [
        "<b>Idioteque &lt;b&gt;by&lt;/b&gt; Radiohead</b>",
        "Alice &lt;3: 12 plays of 1,234",
        "<i>https://x/&lt;t&gt;</i>",
    ]


async def test_lines_whose_variables_are_all_empty_are_dropped():
    text = await render("{{track.name}}\nLoved: {{track.loved}}\n{{previous-track.name}} {{track.album}}\nplain line",
                        _context(loved=False, album=""))
    assert text == "Idioteque\nplain line"


def test_unknown_variables_are_reported():
    assert unknown_variables("{{track.name}} {{track.bpm}} {{nope}}") == ["nope", "track.bpm"]


def test_billboard_rank_markers():
    assert [rank_change(1, None), rank_change(1, 0), rank_change(2, 5), rank_change(4, 1), rank_change(3, 3)] == \
        ["", " 🆕", " ▲3", " ▼3", " ＝"]


async def test_fm_uses_local_rollups_for_indexed_users_and_adjusts_new_scrobble(tmp_path):
    from types import SimpleNamespace

    from fmbotg.db import Database, PlayRow
    from fmbotg.handlers.play import now_playing
    from fmbotg.indexer import Indexer
    from fmbotg.moderation import Moderation

    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'fm.db'}")
    await db.create_schema()
    user = await db.link_lastfm(10, "alice", "sk")
    await db.insert_plays(user.id, [
        PlayRow(100, "Radiohead", "Kid A", "Idioteque"),
        PlayRow(200, "Radiohead", "Kid A", "Everything"),
    ])
    await db.finish_index(user.id, 200, full=True)

    calls = []

    def api(request: httpx.Request) -> httpx.Response:
        method = request.url.params["method"]
        calls.append(method)
        assert method == "user.getRecentTracks", f"unexpected live call: {method}"
        return httpx.Response(200, json={"recenttracks": {
            "@attr": {"total": "3", "page": "1", "totalPages": "1"},
            "track": [{
                "name": "Idioteque", "artist": {"#text": "Radiohead"}, "album": {"#text": "Kid A"},
                "url": "https://x", "image": [], "date": {"uts": "300"}, "loved": "0",
            }],
        }})

    lastfm = LastFmClient("k", "s", http=httpx.AsyncClient(transport=httpx.MockTransport(api)))
    replies = []

    class Msg:
        chat = SimpleNamespace(id=-1, type="private")
        from_user = SimpleNamespace(id=10, full_name="Alice", username="alice")
        reply_to_message = None

        async def reply(self, text, **kw):
            replies.append(text)

    await now_playing(Msg(), SimpleNamespace(args=None), lastfm, db, Moderation(db, set()), Indexer(db, lastfm))
    # Only 1 Last.fm call (recent_tracks); track (1+1=2) and artist (2+1=3) include the new ts=300 scrobble
    assert calls == ["user.getRecentTracks"]
    assert "2 plays" in replies[0] and "3 artist scrobbles" in replies[0]
    await lastfm.close()
    await db.close()
