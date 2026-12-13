from types import SimpleNamespace

import pytest

from api import index


@pytest.fixture
def client():
    index.app.config.update(TESTING=True)
    return index.app.test_client()


@pytest.mark.parametrize(
    "is_playing,expected_status", [(True, "Now Playing"), (False, "Paused")]
)
def test_playback_reports_current_track_state(
    monkeypatch, is_playing, expected_status
):
    current = {"id": "current"}
    requests = []

    def fake_spotify_request(endpoint):
        requests.append(endpoint)
        return {"item": current, "is_playing": is_playing}

    monkeypatch.setattr(index, "spotify_request", fake_spotify_request)

    assert index.get_playback() == (current, expected_status)
    assert requests == ["me/player/currently-playing"]


def test_playback_falls_back_to_most_recent_track(monkeypatch):
    recent = {"id": "recent"}
    responses = iter(({}, {"items": [{"track": recent}]}))
    monkeypatch.setattr(index, "spotify_request", lambda _endpoint: next(responses))

    assert index.get_playback() == (recent, "Recently Played")


def test_playback_handles_empty_history(monkeypatch):
    monkeypatch.setattr(index, "spotify_request", lambda _endpoint: {})

    assert index.get_playback() == (None, "Not Playing")


@pytest.mark.parametrize(
    "artists,expected",
    [
        ([{"name": "Artist One"}], "Artist One"),
        (
            [{"name": "Artist One"}, {"name": "Artist Two"}],
            "Artist One, Artist Two",
        ),
        ([], "Unknown Artist"),
        ([{}], "Unknown Artist"),
    ],
)
def test_format_artists_includes_every_credit(artists, expected):
    assert index.format_artists({"artists": artists}) == expected


@pytest.mark.parametrize("status_code,content", [(204, b""), (200, b"")])
def test_parse_json_response_handles_empty_bodies(status_code, content):
    response = SimpleNamespace(status_code=status_code, content=content)

    assert index.parse_json_response(response) == {}


def test_parse_json_response_handles_invalid_json():
    response = SimpleNamespace(status_code=200, content=b"not-json")

    def invalid_json():
        raise index.requests.exceptions.JSONDecodeError("invalid", "not-json", 0)

    response.json = invalid_json

    assert index.parse_json_response(response) == {}


def test_widget_route_passes_supported_options_and_sets_cache_headers(
    client, monkeypatch
):
    captured = {}

    def fake_make_svg(spin, scan, theme, rainbow):
        captured.update(spin=spin, scan=scan, theme=theme, rainbow=rainbow)
        return "<svg></svg>"

    monkeypatch.setattr(index, "make_svg", fake_make_svg)

    response = client.get(
        "/api?spin=true&scan=true&theme=catppuccin-mocha&rainbow=true"
    )

    assert response.status_code == 200
    assert response.mimetype == "image/svg+xml"
    assert response.headers["Cache-Control"] == (
        "public, max-age=0, s-maxage=5, stale-while-revalidate=25"
    )
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert captured == {
        "spin": True,
        "scan": True,
        "theme": "catppuccin-mocha",
        "rainbow": True,
    }


def test_health_endpoint_does_not_contact_spotify(client, monkeypatch):
    def unexpected_spotify_call():
        raise AssertionError("health endpoint contacted Spotify")

    monkeypatch.setattr(index, "get_playback", unexpected_spotify_call)

    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json == {"status": "ok"}
    assert response.mimetype == "application/json"
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "spotify_available,expected_status,expected_json",
    [
        (True, 200, {"status": "ready", "spotify": "ok"}),
        (
            False,
            503,
            {"status": "unavailable", "spotify": "unavailable"},
        ),
    ],
)
def test_readiness_endpoint_reports_spotify_availability(
    client, monkeypatch, spotify_available, expected_status, expected_json
):
    if spotify_available:
        monkeypatch.setattr(
            index, "get_playback", lambda: (None, "Not Playing")
        )
    else:

        def unavailable():
            raise index.SpotifyAPIError("sensitive upstream detail")

        monkeypatch.setattr(index, "get_playback", unavailable)

    response = client.get("/api/ready")

    assert response.status_code == expected_status
    assert response.json == expected_json
    assert "sensitive" not in response.get_data(as_text=True)
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "track,expected_location",
    [
        ({"id": "track-id"}, "https://open.spotify.com/track/track-id"),
        (None, "https://open.spotify.com/"),
    ],
)
def test_play_redirects_to_spotify(client, monkeypatch, track, expected_location):
    monkeypatch.setattr(index, "get_playback_track", lambda: track)

    response = client.get("/api/play")

    assert response.status_code == 302
    assert response.headers["Location"] == expected_location
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "theme,background",
    [
        ("catppuccin-latte", "#eff1f5"),
        ("catppuccin-frappe", "#303446"),
        ("catppuccin-macchiato", "#24273a"),
        ("catppuccin-mocha", "#1e1e2e"),
        ("catppuccin", "#1e1e2e"),
    ],
)
def test_catppuccin_themes_render(theme, background, monkeypatch):
    monkeypatch.setattr(index, "get_playback", lambda: (None, "Not Playing"))

    with index.app.test_request_context("/api"):
        svg = index.make_svg(None, None, theme, None)

    assert background in svg
    assert "Not Playing" in svg


def test_rainbow_bars_use_spectrum_colors():
    bars = index.generate_bars(2, "true")

    assert bars.count("<div class='bar'></div>") == 2
    assert "#ff0000" in bars
    assert "#ff4000" in bars


def test_widget_honors_reduced_motion(monkeypatch):
    monkeypatch.setattr(index, "get_playback", lambda: (None, "Not Playing"))

    with index.app.test_request_context("/api"):
        svg = index.make_svg(True, False, "dark", True)

    assert "@media (prefers-reduced-motion: reduce)" in svg
    assert "animation: none !important" in svg
    assert "transform: scaleY(.65)" in svg


def test_access_token_is_reused_until_near_expiry(monkeypatch):
    calls = []

    class TokenResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"access_token": "token", "expires_in": 3600}

    monkeypatch.setattr(index, "_access_token", None)
    monkeypatch.setattr(index, "_access_token_expires_at", 0.0)
    monkeypatch.setattr(index, "monotonic", lambda: 100.0)
    monkeypatch.setattr(index, "getenv", lambda _name: "configured")
    monkeypatch.setattr(
        index.requests,
        "post",
        lambda *args, **kwargs: calls.append((args, kwargs)) or TokenResponse(),
    )

    assert index.get_token() == "token"
    assert index.get_token() == "token"
    assert len(calls) == 1


def test_missing_credentials_raise_a_safe_spotify_error(monkeypatch):
    monkeypatch.setattr(index, "_access_token", None)
    monkeypatch.setattr(index, "_access_token_expires_at", 0.0)
    monkeypatch.setattr(index, "getenv", lambda _name: None)

    with pytest.raises(index.SpotifyAPIError, match="Missing required"):
        index.get_token()


def test_spotify_failure_renders_unavailable_placeholder(monkeypatch):
    def unavailable():
        raise index.SpotifyAPIError("unavailable")

    monkeypatch.setattr(index, "get_playback", unavailable)

    with index.app.test_request_context("/api"):
        svg = index.make_svg(False, False, "dark", False)

    assert "Unavailable" in svg
    assert "#161B22" in svg


@pytest.mark.parametrize("status", ["Now Playing", "Paused", "Recently Played"])
def test_widget_renders_playback_status(status, monkeypatch):
    track = {
        "album": {"images": []},
        "artists": [{"name": "Artist"}],
        "id": "track-id",
        "name": "Song",
        "uri": "spotify:track:track-id",
    }
    monkeypatch.setattr(index, "get_playback", lambda: (track, status))

    with index.app.test_request_context("/api"):
        svg = index.make_svg(False, False, "light", False)

    assert f'<span class="status">{status}</span>' in svg


def test_widget_renders_all_credited_artists(monkeypatch):
    track = {
        "album": {"images": []},
        "artists": [{"name": "Artist One"}, {"name": "Artist Two"}],
        "id": "track-id",
        "name": "Song",
        "uri": "spotify:track:track-id",
    }
    monkeypatch.setattr(index, "get_playback", lambda: (track, "Now Playing"))

    with index.app.test_request_context("/api"):
        svg = index.make_svg(False, False, "light", False)

    assert "Artist One, Artist Two" in svg


@pytest.mark.parametrize(
    "value,expected",
    [("true", True), ("1", True), ("false", False), ("0", False), (None, False)],
)
def test_parse_boolean(value, expected):
    assert index.parse_boolean(value) is expected


@pytest.mark.parametrize(
    "theme,expected",
    [
        ("catppuccin", "catppuccin-mocha"),
        ("catppuccin-latte", "catppuccin-latte"),
        ("unknown", "light"),
        (None, "light"),
    ],
)
def test_normalize_theme(theme, expected):
    assert index.normalize_theme(theme) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("37i9dQZF1DXcBWIGoYBM5M", "37i9dQZF1DXcBWIGoYBM5M"),
        ("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M", "37i9dQZF1DXcBWIGoYBM5M"),
        (
            "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc123",
            "37i9dQZF1DXcBWIGoYBM5M",
        ),
        (
            "https://open.spotify.com/embed/playlist/37i9dQZF1DXcBWIGoYBM5M",
            "37i9dQZF1DXcBWIGoYBM5M",
        ),
        (
            "https://open.spotify.com/intl-en/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc",
            "37i9dQZF1DXcBWIGoYBM5M",
        ),
        ("", None),
        (None, None),
        ("https://open.spotify.com/track/0KZi2EIPlUGzm75Mcp9MGo", None),
        ("37i9dQZF1DXcBWIGoYBM5M/bad/path", None),
        ("not valid!!", None),
    ],
)
def test_extract_playlist_id(raw, expected):
    assert index.extract_playlist_id(raw) == expected


def test_load_static_playlist_reads_valid_tracks(tmp_path):
    playlist_file = tmp_path / "playlist.json"
    playlist_file.write_text(
        '[{"id": "t1", "name": "Song One", "artists": "Artist A", "image_url": "https://img/1.jpg"}]',
        encoding="utf-8",
    )

    tracks, cover = index.load_static_playlist(str(playlist_file))
    assert cover is None
    assert tracks == [
        {
            "id": "t1",
            "uri": "spotify:track:t1",
            "name": "Song One",
            "artists": [{"name": "Artist A"}],
            "album": {"images": [{"url": "https://img/1.jpg"}]},
        }
    ]


def test_load_static_playlist_handles_missing_or_invalid_file(tmp_path):
    assert index.load_static_playlist(str(tmp_path / "missing.json")) == ([], None)
    bad = tmp_path / "bad.json"
    bad.write_text("{not-json", encoding="utf-8")
    assert index.load_static_playlist(str(bad)) == ([], None)


def test_fetch_playlist_tracks_parses_next_data_and_caches(monkeypatch):
    payload = {
        "props": {
            "pageProps": {
                "state": {
                    "data": {
                        "entity": {
                            "coverArt": {"sources": [{"url": "https://img/playlist.jpg"}]},
                            "trackList": [
                                {
                                    "uri": "spotify:track:track1",
                                    "title": "Song One",
                                    "subtitle": "Artist One,\u00a0Artist Two",
                                },
                                {
                                    "uri": "spotify:episode:ep1",
                                    "title": "Skip Episode",
                                    "subtitle": "Host",
                                },
                            ],
                        }
                    }
                }
            }
        }
    }
    html = f'<html><script id="__NEXT_DATA__" type="application/json">{index.json.dumps(payload)}</script></html>'
    calls = []

    class FakeResponse:
        text = html

        def raise_for_status(self):
            return None

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        return FakeResponse()

    monkeypatch.setattr(index, "_playlist_cache", {})
    monkeypatch.setattr(index.requests, "get", fake_get)

    tracks, cover = index.fetch_playlist_tracks("pl123")
    assert cover == "https://img/playlist.jpg"
    assert tracks == [
        {
            "id": "track1",
            "uri": "spotify:track:track1",
            "name": "Song One",
            "artists": [{"name": "Artist One, Artist Two"}],
            "album": {"images": []},
        }
    ]

    tracks2, cover2 = index.fetch_playlist_tracks("pl123")
    assert tracks2 == tracks
    assert cover2 == cover
    assert len(calls) == 1


def test_fetch_track_cover_url_uses_oembed_and_falls_back(monkeypatch):
    class GoodResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"thumbnail_url": "https://img/track.jpg"}

    monkeypatch.setattr(index.requests, "get", lambda *a, **kw: GoodResponse())
    assert (
        index.fetch_track_cover_url("track1", "https://img/playlist.jpg")
        == "https://img/track.jpg"
    )

    def fail_get(*a, **kw):
        raise index.requests.exceptions.RequestException("boom")

    monkeypatch.setattr(index.requests, "get", fail_get)
    assert (
        index.fetch_track_cover_url("track1", "https://img/playlist.jpg")
        == "https://img/playlist.jpg"
    )


def test_select_playlist_track_is_deterministic_within_window():
    tracks = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    assert index.select_playlist_track(tracks, shuffle=False, now=100.0) == {"id": "a"}
    assert index.select_playlist_track(tracks, shuffle=False, now=299.0) == {"id": "a"}
    assert index.select_playlist_track(tracks, shuffle=False, now=300.0) == {"id": "b"}


def test_explicit_playlist_param_skips_oauth_and_renders_svg(client, monkeypatch):
    monkeypatch.setattr(
        index,
        "get_token",
        lambda: (_ for _ in ()).throw(AssertionError("get_token should not be called")),
    )
    monkeypatch.setattr(
        index,
        "fetch_playlist_tracks",
        lambda pid: (
            [
                {
                    "id": "t1",
                    "uri": "spotify:track:t1",
                    "name": "Playlist Track",
                    "artists": [{"name": "Artist One"}],
                    "album": {"images": []},
                }
            ],
            "https://img/pl.jpg",
        ),
    )
    monkeypatch.setattr(index, "fetch_track_cover_url", lambda tid, fb=None: None)
    monkeypatch.setattr(index, "load_image_base64", lambda url: "imgb64")

    response = client.get(
        "/api?playlist=https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Playlist Track" in body
    assert '<span class="status">Playlist</span>' in body


def test_fallback_playlist_used_when_live_api_unavailable(client, monkeypatch):
    monkeypatch.setenv("FALLBACK_PLAYLIST_ID", "37i9dQZF1DXcBWIGoYBM5M")
    monkeypatch.setattr(
        index,
        "get_playback",
        lambda: (_ for _ in ()).throw(index.SpotifyAPIError("no creds")),
    )
    monkeypatch.setattr(
        index,
        "fetch_playlist_tracks",
        lambda pid: (
            [
                {
                    "id": "fb1",
                    "uri": "spotify:track:fb1",
                    "name": "Fallback Song",
                    "artists": [{"name": "Fallback Artist"}],
                    "album": {"images": [{"url": "https://img/fb.jpg"}]},
                }
            ],
            None,
        ),
    )
    monkeypatch.setattr(index, "load_image_base64", lambda url: "imgb64")

    response = client.get("/api")
    assert response.status_code == 200
    assert "Fallback Song" in response.get_data(as_text=True)

    play_resp = client.get("/api/play")
    assert play_resp.status_code == 302
    assert play_resp.headers["Location"] == "https://open.spotify.com/track/fb1"


def test_play_with_playlist_param_redirects_to_selected_track(client, monkeypatch):
    monkeypatch.setattr(
        index,
        "fetch_playlist_tracks",
        lambda pid: (
            [
                {
                    "id": "p1",
                    "uri": "spotify:track:p1",
                    "name": "Play Track",
                    "artists": [{"name": "Artist"}],
                    "album": {"images": []},
                }
            ],
            None,
        ),
    )

    play_resp = client.get("/api/play?playlist=37i9dQZF1DXcBWIGoYBM5M")
    assert play_resp.status_code == 302
    assert play_resp.headers["Location"] == "https://open.spotify.com/track/p1"


def test_fetch_playlist_tracks_handles_null_uri_and_empty_tracklist(monkeypatch):
    payload_with_null_uri = {
        "props": {
            "pageProps": {
                "state": {
                    "data": {
                        "entity": {
                            "trackList": [
                                {"uri": None, "title": "Bad"},
                                {"uri": "spotify:track:ok1", "title": "Good", "subtitle": None},
                            ]
                        }
                    }
                }
            }
        }
    }

    class NullUriResp:
        text = f'<script id="__NEXT_DATA__">{index.json.dumps(payload_with_null_uri)}</script>'

        def raise_for_status(self):
            return None

    monkeypatch.setattr(index, "_playlist_cache", {})
    monkeypatch.setattr(index.requests, "get", lambda *a, **kw: NullUriResp())
    tracks, _cover = index.fetch_playlist_tracks("pl_null")
    assert [t["id"] for t in tracks] == ["ok1"]

    empty_payload = {"props": {"pageProps": {"state": {"data": {"entity": {"trackList": []}}}}}}

    class EmptyResp:
        text = f'<script id="__NEXT_DATA__">{index.json.dumps(empty_payload)}</script>'

        def raise_for_status(self):
            return None

    monkeypatch.setattr(index.requests, "get", lambda *a, **kw: EmptyResp())
    with pytest.raises(index.SpotifyAPIError):
        index.fetch_playlist_tracks("pl_empty")
    assert "pl_empty" not in index._playlist_cache


def test_playlist_falls_back_to_static_json_on_embed_failure(monkeypatch, tmp_path):
    static_file = tmp_path / "playlist.json"
    static_file.write_text(
        '[{"id": "s1", "name": "Static Track", "artists": "Static Artist"}]',
        encoding="utf-8",
    )
    monkeypatch.setenv("PLAYLIST_FILE", str(static_file))
    monkeypatch.setattr(
        index,
        "fetch_playlist_tracks",
        lambda pid: (_ for _ in ()).throw(index.SpotifyAPIError("embed down")),
    )

    track, status = index.get_playlist_playback("37i9dQZF1DXcBWIGoYBM5M", include_cover=False)
    assert status == "Playlist"
    assert track["id"] == "s1"


def test_fallback_playlist_used_when_not_playing(client, monkeypatch):
    monkeypatch.setenv("FALLBACK_PLAYLIST_ID", "37i9dQZF1DXcBWIGoYBM5M")
    monkeypatch.setattr(index, "get_playback", lambda: (None, "Not Playing"))
    monkeypatch.setattr(
        index,
        "fetch_playlist_tracks",
        lambda pid: (
            [
                {
                    "id": "np1",
                    "uri": "spotify:track:np1",
                    "name": "Idle Fallback",
                    "artists": [{"name": "Artist"}],
                    "album": {"images": [{"url": "https://img/np.jpg"}]},
                }
            ],
            None,
        ),
    )
    monkeypatch.setattr(index, "load_image_base64", lambda url: "imgb64")

    resp = client.get("/api")
    assert resp.status_code == 200
    assert "Idle Fallback" in resp.get_data(as_text=True)


def test_invalid_playlist_param_rejected_safely_on_routes(client, monkeypatch):
    monkeypatch.setattr(
        index.requests,
        "get",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no outbound HTTP")),
    )
    svg_resp = client.get("/api?playlist=not-valid!!")
    assert svg_resp.status_code == 200
    assert "Unavailable" in svg_resp.get_data(as_text=True)

    play_resp = client.get("/api/play?playlist=")
    assert play_resp.status_code == 302
    assert play_resp.headers["Location"] == "https://open.spotify.com/"


def test_svg_and_play_stay_in_sync_for_multitrack_playlist(client, monkeypatch):
    tracks = [
        {"id": "t0", "uri": "spotify:track:t0", "name": "Zero", "artists": [{"name": "A"}], "album": {"images": [{"url": "https://img/0"}]}},
        {"id": "t1", "uri": "spotify:track:t1", "name": "One", "artists": [{"name": "A"}], "album": {"images": [{"url": "https://img/1"}]}},
    ]
    monkeypatch.setattr(index, "fetch_playlist_tracks", lambda pid: (tracks, None))
    monkeypatch.setattr(index, "load_image_base64", lambda url: "imgb64")
    monkeypatch.setattr(index, "time", lambda: 350.0)

    svg_resp = client.get("/api?playlist=37i9dQZF1DXcBWIGoYBM5M")
    play_resp = client.get("/api/play?playlist=37i9dQZF1DXcBWIGoYBM5M")

    assert "One" in svg_resp.get_data(as_text=True)
    assert play_resp.headers["Location"] == "https://open.spotify.com/track/t1"


def test_playlist_cache_evicts_expired_and_caps_size(monkeypatch):
    payload = {
        "props": {
            "pageProps": {
                "state": {
                    "data": {
                        "entity": {
                            "trackList": [
                                {"uri": "spotify:track:t1", "title": "Song", "subtitle": "Artist"}
                            ]
                        }
                    }
                }
            }
        }
    }

    class FakeResp:
        text = f'<script id="__NEXT_DATA__">{index.json.dumps(payload)}</script>'

        def raise_for_status(self):
            return None

    monkeypatch.setattr(index.requests, "get", lambda *a, **kw: FakeResp())
    cache = {f"old{i}": (0.0, [], None) for i in range(index.PLAYLIST_CACHE_MAX_ENTRIES)}
    cache["fresh"] = (index.monotonic() + 1000, [], None)
    monkeypatch.setattr(index, "_playlist_cache", cache)

    index.fetch_playlist_tracks("new_pl")
    assert "fresh" in index._playlist_cache
    assert "new_pl" in index._playlist_cache
    assert len(index._playlist_cache) <= index.PLAYLIST_CACHE_MAX_ENTRIES
