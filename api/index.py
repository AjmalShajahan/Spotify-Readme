import json
import re
import requests
from base64 import b64encode
from dotenv import find_dotenv, load_dotenv
from flask import Flask, Response, jsonify, redirect, render_template, request
from os import getenv
from pathlib import Path
from random import choice, randint
from time import monotonic, time

REQUEST_TIMEOUT = (3.05, 10)
TOKEN_EXPIRY_BUFFER_SECONDS = 30
PLAYLIST_ID_PATTERN = re.compile(
    r"^(?:([A-Za-z0-9]{15,30})|spotify:playlist:([A-Za-z0-9]{15,30})|https?://open\.spotify\.com/(?:intl-[A-Za-z-]+/)?(?:embed/)?playlist/([A-Za-z0-9]{15,30})(?:[/?#].*)?)$"
)

_access_token = None
_access_token_expires_at = 0.0
_playlist_cache = {}
PLAYLIST_CACHE_TTL_SECONDS = 300
PLAYLIST_CACHE_MAX_ENTRIES = 128
PLAYLIST_ROTATE_SECONDS = 300
NEXT_DATA_PATTERN = re.compile(
    r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL
)

# Load environment variables
load_dotenv(find_dotenv())

# Define Base64 encoded images
with open("api/base64/placeholder_scan_code.txt") as f:
    B64_PLACEHOLDER_SCAN_CODE = f.read()
with open("api/base64/placeholder_image.txt") as f:
    B64_PLACEHOLDER_IMAGE = f.read()
with open("api/base64/spotify_logo.txt") as f:
    B64_SPOTIFY_LOGO = f.read()

CATPPUCCIN_THEMES = {
    "catppuccin-latte": {
        "background": "#eff1f5",
        "shadow": "#dce0e8",
        "text": "#4c4f69",
        "subtext": "#6c6f85",
        "bar": "#40a02b",
        "dark": False,
    },
    "catppuccin-frappe": {
        "background": "#303446",
        "shadow": "#292c3c",
        "text": "#c6d0f5",
        "subtext": "#a5adce",
        "bar": "#a6d189",
        "dark": True,
    },
    "catppuccin-macchiato": {
        "background": "#24273a",
        "shadow": "#1e2030",
        "text": "#cad3f5",
        "subtext": "#a5adcb",
        "bar": "#a6da95",
        "dark": True,
    },
    "catppuccin-mocha": {
        "background": "#1e1e2e",
        "shadow": "#181825",
        "text": "#cdd6f4",
        "subtext": "#a6adc8",
        "bar": "#a6e3a1",
        "dark": True,
    },
}

SUPPORTED_THEMES = {"light", "dark", *CATPPUCCIN_THEMES}


class SpotifyAPIError(RuntimeError):
    """Raised when Spotify cannot provide a usable response."""


def parse_boolean(value):
    """Treat documented truthy values as enabled and everything else as disabled."""
    return str(value).lower() in {"1", "true"}


def normalize_theme(theme):
    """Return a supported canonical theme, falling back to light."""
    if theme == "catppuccin":
        return "catppuccin-mocha"
    return theme if theme in SUPPORTED_THEMES else "light"


def extract_playlist_id(value):
    """Extract a Spotify playlist ID from a bare ID, URI, or URL."""
    if not isinstance(value, str):
        return None
    match = PLAYLIST_ID_PATTERN.match(value.strip())
    return next((group for group in match.groups() if group), None) if match else None


def load_static_playlist(path=None):
    """Load tracks from a local JSON file, returning ([], None) if unavailable."""
    target = Path(path or getenv("PLAYLIST_FILE") or "playlist.json")
    if not target.is_file():
        return [], None

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], None

    if not isinstance(raw, list):
        return [], None

    tracks = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        track_id = entry.get("id")
        name = entry.get("name")
        if not track_id or not name:
            continue

        raw_artists = entry.get("artists", "")
        if isinstance(raw_artists, list):
            artists = [
                a if isinstance(a, dict) else {"name": str(a)} for a in raw_artists
            ]
        elif isinstance(raw_artists, str) and raw_artists.strip():
            artists = [{"name": raw_artists.strip()}]
        else:
            artists = []

        image_url = entry.get("image_url")
        tracks.append(
            {
                "id": track_id,
                "uri": entry.get("uri") or f"spotify:track:{track_id}",
                "name": name,
                "artists": artists,
                "album": {"images": [{"url": image_url}] if image_url else []},
            }
        )
    return tracks, None


def fetch_playlist_tracks(playlist_id):
    """Fetch public playlist tracks from Spotify's embed page without API keys."""
    cached = _playlist_cache.get(playlist_id)
    if cached and monotonic() < cached[0]:
        return cached[1], cached[2]

    try:
        response = requests.get(
            f"https://open.spotify.com/embed/playlist/{playlist_id}",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        match = NEXT_DATA_PATTERN.search(response.text)
        if not match:
            raise SpotifyAPIError("Missing embed playlist payload")
        payload = json.loads(match.group(1))
    except (ValueError, requests.exceptions.RequestException) as error:
        raise SpotifyAPIError("Unable to fetch Spotify embed playlist") from error

    if not isinstance(payload, dict):
        raise SpotifyAPIError("Invalid Spotify embed payload")

    entity = payload
    for key in ("props", "pageProps", "state", "data", "entity"):
        entity = entity.get(key) if isinstance(entity, dict) else None
    if not isinstance(entity, dict):
        raise SpotifyAPIError("Missing Spotify embed playlist entity")

    cover_art = entity.get("coverArt")
    sources = cover_art.get("sources") if isinstance(cover_art, dict) else None
    cover_url = (
        sources[0].get("url")
        if isinstance(sources, list) and sources and isinstance(sources[0], dict)
        else None
    )

    track_list = entity.get("trackList")
    tracks = []
    if isinstance(track_list, list):
        for item in track_list:
            if not isinstance(item, dict):
                continue
            uri = item.get("uri")
            if not isinstance(uri, str) or not uri.startswith("spotify:track:"):
                continue
            track_id = uri.split(":")[-1]
            title = item.get("title")
            if not track_id or not isinstance(title, str) or not title:
                continue
            raw_subtitle = item.get("subtitle")
            subtitle = (
                raw_subtitle.replace("\u00a0", " ").strip()
                if isinstance(raw_subtitle, str)
                else ""
            )
            tracks.append(
                {
                    "id": track_id,
                    "uri": uri,
                    "name": title,
                    "artists": [{"name": subtitle}] if subtitle else [],
                    "album": {"images": []},
                }
            )

    if not tracks:
        raise SpotifyAPIError("No tracks found in Spotify embed playlist")

    now = monotonic()
    expired = [key for key, (exp, _, _) in _playlist_cache.items() if now >= exp]
    for key in expired:
        _playlist_cache.pop(key, None)
    while len(_playlist_cache) >= PLAYLIST_CACHE_MAX_ENTRIES:
        _playlist_cache.pop(next(iter(_playlist_cache)), None)

    _playlist_cache[playlist_id] = (
        now + PLAYLIST_CACHE_TTL_SECONDS,
        tracks,
        cover_url,
    )
    return tracks, cover_url


def fetch_track_cover_url(track_id, fallback_cover_url=None):
    """Fetch a track's album cover URL via Spotify's public oEmbed endpoint."""
    try:
        response = requests.get(
            f"https://open.spotify.com/oembed?url=https://open.spotify.com/track/{track_id}",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        return payload.get("thumbnail_url") or fallback_cover_url
    except (ValueError, requests.exceptions.RequestException):
        return fallback_cover_url


def get_token():
    """Get a new access token"""
    global _access_token, _access_token_expires_at

    if _access_token and monotonic() < _access_token_expires_at:
        return _access_token

    required_variables = ("REFRESH_TOKEN", "CLIENT_ID", "CLIENT_SECRET")
    missing_variables = [name for name in required_variables if not getenv(name)]
    if missing_variables:
        raise SpotifyAPIError(
            f"Missing required environment variables: {', '.join(missing_variables)}"
        )

    try:
        response = requests.post(
            "https://accounts.spotify.com/api/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": getenv("REFRESH_TOKEN"),
                "client_id": getenv("CLIENT_ID"),
                "client_secret": getenv("CLIENT_SECRET"),
            },
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        _access_token = payload["access_token"]
        lifetime = max(int(payload.get("expires_in", 3600)), 0)
    except (
        KeyError,
        TypeError,
        ValueError,
        requests.exceptions.RequestException,
    ) as error:
        raise SpotifyAPIError("Unable to refresh the Spotify access token") from error

    _access_token_expires_at = monotonic() + max(
        lifetime - TOKEN_EXPIRY_BUFFER_SECONDS, 0
    )
    return _access_token


def parse_json_response(response):
    """Return JSON response data, or an empty dict for empty/non-JSON bodies."""
    if response.status_code == 204 or not response.content:
        return {}
    try:
        return response.json()
    except requests.exceptions.JSONDecodeError:
        return {}


def spotify_request(endpoint):
    """Make a request to the specified endpoint"""
    try:
        response = requests.get(
            f"https://api.spotify.com/v1/{endpoint}",
            headers={"Authorization": f"Bearer {get_token()}"},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as error:
        raise SpotifyAPIError("Spotify API request failed") from error
    return parse_json_response(response)


def get_playback():
    """Return a track and an accurate description of its playback state."""
    data = spotify_request("me/player/currently-playing")
    if data and data.get("item"):
        status = "Now Playing" if data.get("is_playing") else "Paused"
        return data["item"], status

    recent = spotify_request("me/player/recently-played?limit=1")
    items = recent.get("items", [])
    if not items:
        return None, "Not Playing"
    return items[0].get("track"), "Recently Played"


def get_playback_track():
    """Return only the current, most recently played, or fallback track."""
    track, _status = resolve_playback(include_cover=False)
    return track


def select_playlist_track(tracks, shuffle=False, now=None):
    """Select one track from a playlist using time-bucketed rotation or shuffle."""
    if not tracks:
        return None
    if shuffle:
        return choice(tracks)
    timestamp = time() if now is None else now
    index = int(timestamp // PLAYLIST_ROTATE_SECONDS) % len(tracks)
    return tracks[index]


def get_playlist_playback(playlist_id, shuffle=False, include_cover=True):
    """Fetch and select a track from a public playlist or static JSON fallback."""
    tracks = []
    cover_url = None
    if playlist_id:
        try:
            tracks, cover_url = fetch_playlist_tracks(playlist_id)
        except SpotifyAPIError:
            tracks, cover_url = load_static_playlist()
    else:
        tracks, cover_url = load_static_playlist()

    track = select_playlist_track(tracks, shuffle=shuffle)
    if not track:
        return None, "Not Playing"

    selected = dict(track)
    if include_cover and not selected.get("album", {}).get("images"):
        image_url = fetch_track_cover_url(selected["id"], cover_url)
        selected["album"] = {"images": [{"url": image_url}] if image_url else []}
    return selected, "Playlist"


def resolve_playback(playlist_param=None, shuffle=False, include_cover=True):
    """Resolve playback from explicit playlist, live API, or configured fallback."""
    if playlist_param is not None:
        playlist_id = extract_playlist_id(playlist_param)
        if not playlist_id:
            return None, "Unavailable"
        return get_playlist_playback(
            playlist_id, shuffle=shuffle, include_cover=include_cover
        )

    try:
        item, status = get_playback()
        if item:
            return item, status
        api_status = status
    except SpotifyAPIError:
        api_status = "Unavailable"

    fallback_id = extract_playlist_id(getenv("FALLBACK_PLAYLIST_ID"))
    if fallback_id or Path(getenv("PLAYLIST_FILE") or "playlist.json").is_file():
        item, playlist_status = get_playlist_playback(
            fallback_id, shuffle=shuffle, include_cover=include_cover
        )
        if item:
            return item, playlist_status

    return None, api_status


def format_artists(item):
    """Return every credited artist as a readable, comma-separated string."""
    artists = item.get("artists", [])
    names = [artist.get("name") for artist in artists if artist.get("name")]
    return ", ".join(names) if names else "Unknown Artist"


def generate_bars(bar_count, rainbow, color="#24D255"):
    """Build the HTML/CSS snippets for the EQ bars to be injected"""
    bars = "".join(["<div class='bar'></div>" for _ in range(bar_count)])
    css = "<style>"
    if rainbow and rainbow != "false" and rainbow != "0":
        css += ".bar-container { animation-duration: 2s; }"
    spectrum = [
        "#ff0000",
        "#ff4000",
        "#ff8000",
        "#ffbf00",
        "#ffff00",
        "#bfff00",
        "#80ff00",
        "#40ff00",
        "#00ff00",
        "#00ff40",
        "#00ff80",
        "#00ffbf",
        "#00ffff",
        "#00bfff",
        "#0080ff",
        "#0040ff",
        "#0000ff",
        "#4000ff",
        "#8000ff",
        "#bf00ff",
        "#ff00ff",
    ]
    for i in range(bar_count):
        css += f""".bar:nth-child({i + 1}) {{
                animation-duration: {randint(500, 750)}ms;
                background: {spectrum[i] if rainbow and rainbow != 'false' and rainbow != '0' else color};
            }}"""
    return f"{bars}{css}</style>"


def load_image_base64(url):
    """Get the Base64 encoded image from url"""
    response = requests.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return b64encode(response.content).decode("ascii")


def get_scan_code(spotify_uri):
    """Get the track code for a song"""
    return load_image_base64(
        f"https://scannables.scdn.co/uri/plain/png/000000/white/640/{spotify_uri}"
    )


def make_svg(spin, scan, theme, rainbow, playlist=None, shuffle=False):
    """Render the HTML template with variables"""
    theme = normalize_theme(theme)
    item, playback_status = resolve_playback(playlist_param=playlist, shuffle=shuffle)

    palette = CATPPUCCIN_THEMES.get(theme)
    bar_color = palette["bar"] if palette else "#24D255"

    if not item:
        return render_template(
            "index.html",
            **{
                "bars": generate_bars(12, rainbow, bar_color),
                "artist": "Spotify",
                "song": (
                    "Unavailable"
                    if playback_status == "Unavailable"
                    else "Not Playing"
                ),
                "playback_status": playback_status,
                "image": B64_PLACEHOLDER_IMAGE,
                "scan_code": None,
                "theme": theme,
                "palette": palette,
                "spin": spin,
                "logo": B64_SPOTIFY_LOGO,
            },
        )

    album_images = item["album"]["images"]
    if not album_images:
        image = B64_PLACEHOLDER_IMAGE
    else:
        image_index = 1 if len(album_images) > 1 else 0
        try:
            image = load_image_base64(album_images[image_index]["url"])
        except requests.exceptions.RequestException:
            image = B64_PLACEHOLDER_IMAGE

    if scan:
        bar_count = 10
        try:
            scan_code = get_scan_code(item["uri"])
        except requests.exceptions.RequestException:
            scan_code = B64_PLACEHOLDER_SCAN_CODE
    else:
        bar_count = 12
        scan_code = None

    return render_template(
        "index.html",
        **{
            "bars": generate_bars(bar_count, rainbow, bar_color),
            "artist": format_artists(item),
            "song": item["name"],
            "playback_status": playback_status,
            "image": image,
            "scan_code": scan_code if scan_code != "" else B64_PLACEHOLDER_SCAN_CODE,
            "theme": theme,
            "palette": palette,
            "spin": spin,
            "logo": B64_SPOTIFY_LOGO,
        },
    )


app = Flask(__name__)


@app.get("/api/health")
def health():
    """Report that the serverless function is available without calling Spotify."""
    response = jsonify(status="ok")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/ready")
def ready():
    """Report whether the widget can currently reach Spotify."""
    try:
        get_playback()
    except SpotifyAPIError:
        response = jsonify(status="unavailable", spotify="unavailable")
        response.status_code = 503
    else:
        response = jsonify(status="ready", spotify="ok")

    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/", defaults={"path": ""})
@app.route("/<path:path>")
def catch_all(path):
    playlist = request.args.get("playlist")
    shuffle = parse_boolean(request.args.get("shuffle"))
    args = (
        parse_boolean(request.args.get("spin")),
        parse_boolean(request.args.get("scan")),
        request.args.get("theme"),
        parse_boolean(request.args.get("rainbow")),
    )
    svg = (
        make_svg(*args, playlist=playlist, shuffle=shuffle)
        if playlist is not None or shuffle
        else make_svg(*args)
    )
    resp = Response(svg, mimetype="image/svg+xml")
    resp.headers["Cache-Control"] = (
        "public, max-age=0, s-maxage=5, stale-while-revalidate=25"
    )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.route("/play")
@app.route("/api/play")
def play():
    playlist = request.args.get("playlist")
    shuffle = parse_boolean(request.args.get("shuffle"))
    try:
        if playlist is not None:
            item, _status = resolve_playback(
                playlist_param=playlist, shuffle=shuffle, include_cover=False
            )
        else:
            item = get_playback_track()
    except SpotifyAPIError:
        item = None
    if not item:
        response = redirect("https://open.spotify.com/")
    else:
        response = redirect(f"https://open.spotify.com/track/{item['id']}")
    response.headers["Cache-Control"] = "no-store"
    return response

if __name__ == "__main__":
    app.run()
