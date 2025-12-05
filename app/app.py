import os, json, time, base64, signal, sqlite3, threading, secrets
from datetime import datetime, timezone
from collections import Counter
import requests
from flask import Flask, redirect, request, render_template_string, session, jsonify
from dotenv import load_dotenv

# ========== CONFIG ==========
load_dotenv()

SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET", "")
REDIRECT_URI = os.getenv("REDIRECT_URI", "http://localhost:8080/callback")
SCOPES = os.getenv("SCOPES", "user-read-currently-playing user-read-playback-state")

DB_PATH = os.getenv("DB_PATH", "./data/spotify_plays.db")
CREDS_PATH = os.getenv("CREDS_PATH", "./data/creds.json")
FLASK_SECRET_KEY = os.getenv("FLASK_SECRET_KEY", secrets.token_hex(16))

BIND_HOST, BIND_PORT = "0.0.0.0", 8080

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
NOW_PLAYING_URL = "https://api.spotify.com/v1/me/player/currently-playing"

# ========== GLOBAL ==========
app = Flask(__name__)
app.secret_key = FLASK_SECRET_KEY
_running = True
_last_error = None

# ========== HELPERS ==========
def log(msg): print(msg, flush=True)
def handle_sig(sig, frame):
    global _running
    _running = False
signal.signal(signal.SIGINT, handle_sig)
signal.signal(signal.SIGTERM, handle_sig)

# ========== DB ==========
def ensure_schema(conn):
    conn.execute("""
    CREATE TABLE IF NOT EXISTS tracks (
        track_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        album TEXT,
        artists TEXT,
        duration_ms INTEGER,
        album_image_url TEXT
    );
    """)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS plays (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_utc TEXT NOT NULL,
        is_playing INTEGER NOT NULL,
        progress_ms INTEGER,
        track_id TEXT,
        FOREIGN KEY(track_id) REFERENCES tracks(track_id)
    );
    """)
    conn.commit()

def _db_connect():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    ensure_schema(conn)
    return conn

def read_refresh_token():
    try:
        with open(CREDS_PATH, "r") as f:
            return json.load(f).get("refresh_token")
    except FileNotFoundError:
        return None

def save_refresh_token(token):
    os.makedirs(os.path.dirname(CREDS_PATH), exist_ok=True)
    with open(CREDS_PATH, "w") as f:
        json.dump({"refresh_token": token}, f)
    log("[OK] Saved refresh token")

# ========== SPOTIFY ==========
def get_access_token(refresh_token):
    auth = base64.b64encode(f"{SPOTIFY_CLIENT_ID}:{SPOTIFY_CLIENT_SECRET}".encode()).decode()
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    headers = {"Authorization": f"Basic {auth}"}
    r = requests.post(TOKEN_URL, data=data, headers=headers, timeout=10)
    r.raise_for_status()
    return r.json()["access_token"]

def fetch_now_playing(token):
    r = requests.get(NOW_PLAYING_URL, headers={"Authorization": f"Bearer {token}"}, timeout=10)
    if r.status_code == 204:
        return {"is_playing": False}
    r.raise_for_status()
    return r.json()

# ========== DB OPS ==========
def upsert_track(conn, track):
    track_id, name = track["id"], track["name"]
    album = track.get("album", {}).get("name")
    artists = ", ".join(a["name"] for a in track.get("artists", []))
    duration_ms = track.get("duration_ms")
    images = (track.get("album", {}) or {}).get("images") or []
    album_image_url = images[0]["url"] if images else None
    conn.execute("""
    INSERT INTO tracks (track_id, name, album, artists, duration_ms, album_image_url)
    VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT(track_id) DO UPDATE SET
        name=excluded.name, album=excluded.album,
        artists=excluded.artists, duration_ms=excluded.duration_ms,
        album_image_url=COALESCE(excluded.album_image_url, tracks.album_image_url)
    """, (track_id, name, album, artists, duration_ms, album_image_url))

def insert_play(conn, track_id, progress_ms, is_playing):
    ts = datetime.now(timezone.utc).isoformat()
    conn.execute("""
    INSERT INTO plays (ts_utc, is_playing, progress_ms, track_id)
    VALUES (?, ?, ?, ?)
    """, (ts, 1 if is_playing else 0, progress_ms, track_id))

def update_progress(conn, track_id, progress_ms):
    conn.execute("""
    UPDATE plays SET progress_ms = ?, is_playing = 1
    WHERE id = (SELECT id FROM plays WHERE track_id = ? ORDER BY id DESC LIMIT 1)
    """, (progress_ms, track_id))

# ========== POLLER ==========
def poller_loop():
    global _last_error
    conn = _db_connect()
    last_track_id = None

    while _running:
        try:
            rt = read_refresh_token()
            if not rt:
                time.sleep(1)
                continue

            token = get_access_token(rt)
            data = fetch_now_playing(token)
            item = data.get("item")
            track_id = item.get("id") if item else None
            is_playing = data.get("is_playing", False)
            progress_ms = data.get("progress_ms", 0)

            if track_id:
                upsert_track(conn, item)

                if not is_playing:
                    if last_track_id:
                        conn.execute("""
                            UPDATE plays
                            SET is_playing = 0
                            WHERE id = (SELECT id FROM plays WHERE track_id = ? ORDER BY id DESC LIMIT 1)
                        """, (last_track_id,))
                        conn.commit()
                else:
                    if track_id != last_track_id:
                        insert_play(conn, track_id, progress_ms, True)
                        last_track_id = track_id
                    else:
                        update_progress(conn, track_id, progress_ms)
                    conn.commit()

            _last_error = None
        except Exception as e:
            _last_error = str(e)
            log(f"[ERROR] {e}")

        time.sleep(1)

    conn.close()

# ========== QUERY ==========
def get_current():
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute("""
        SELECT p.id, t.track_id, t.name, t.album, t.artists, t.duration_ms,
               t.album_image_url, p.progress_ms, p.ts_utc, p.is_playing
        FROM plays p
        JOIN tracks t ON p.track_id = t.track_id
        ORDER BY p.id DESC LIMIT 1;
    """)
    row = cur.fetchone()
    conn.close()
    if not row: return None
    cols = ["id","track_id","name","album","artists","duration_ms",
            "album_image_url","progress_ms","ts_utc","is_playing"]
    d = dict(zip(cols,row))
    d["is_playing"] = bool(d["is_playing"])
    return d

def get_recent_simple(limit=20):
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute("""
        SELECT p.id, t.track_id, t.name, t.artists, t.album, t.album_image_url
        FROM plays p
        LEFT JOIN tracks t ON p.track_id = t.track_id
        WHERE p.track_id IS NOT NULL
        ORDER BY p.id DESC
        LIMIT ?;
    """, (limit,))
    cols = ["id","track_id","name","artists","album","album_image_url"]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    conn.close()
    return rows

def get_top_tracks(limit=20):
    """取得播放次數最多的歌曲"""
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute("""
        SELECT t.track_id, t.name, t.artists, t.album, t.album_image_url, 
               COUNT(p.id) as play_count
        FROM plays p
        JOIN tracks t ON p.track_id = t.track_id
        WHERE p.track_id IS NOT NULL
        GROUP BY t.track_id
        ORDER BY play_count DESC
        LIMIT ?;
    """, (limit,))
    cols = ["track_id","name","artists","album","album_image_url","play_count"]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    conn.close()
    return rows

def get_top_artists(limit=5):
    """取得播放次數最多的歌手"""
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute("""
        SELECT t.artists, COUNT(p.id) as play_count
        FROM plays p
        JOIN tracks t ON p.track_id = t.track_id
        WHERE p.track_id IS NOT NULL AND t.artists IS NOT NULL
        GROUP BY t.artists
        ORDER BY play_count DESC
        LIMIT ?;
    """, (limit,))
    rows = cur.fetchall()
    conn.close()
    return [{"artist": r[0], "play_count": r[1]} for r in rows]

# ========== FLASK ==========

@app.route("/status")
def status():
    return jsonify({
        "current": get_current(),
        "recent": get_recent_simple(20),
        "error": _last_error
    })

@app.route("/api/stats")
def api_stats():
    """API 端點:返回統計數據"""
    return jsonify({
        "top_tracks": get_top_tracks(20),
        "top_artists": get_top_artists(5)
    })

@app.route("/stats")
def stats_page():
    """統計頁面"""
    html = """<!DOCTYPE html>
<html lang="zh-Hant">
<head>
    <meta charset='utf-8'>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>統計 - Spotify Monitor</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang TC', sans-serif;
            background: #f5f5f5;
            padding: 20px;
        }
        .container {
            max-width: 1200px;
            margin: 0 auto;
        }
        .header {
            background: white;
            padding: 20px;
            border-radius: 8px;
            margin-bottom: 20px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.1);
        }
        .header h1 {
            font-size: 24px;
            color: #333;
            margin-bottom: 10px;
        }
        .nav {
            display: flex;
            gap: 10px;
        }
        .nav a {
            padding: 8px 16px;
            background: #1DB954;
            color: white;
            text-decoration: none;
            border-radius: 4px;
            font-size: 14px;
        }
        .nav a:hover {
            background: #1ed760;
        }
        .stats-grid {
            display: grid;
            grid-template-columns: 1fr 2fr;
            gap: 20px;
        }
        @media (max-width: 768px) {
            .stats-grid { grid-template-columns: 1fr; }
        }
        .card {
            background: white;
            border-radius: 8px;
            padding: 20px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.1);
        }
        .card h2 {
            color: #333;
            margin-bottom: 15px;
            font-size: 18px;
        }
        .artist-item {
            display: flex;
            align-items: center;
            padding: 12px;
            margin-bottom: 8px;
            background: #f9f9f9;
            border-radius: 6px;
        }
        .artist-item:hover {
            background: #f0f0f0;
        }
        .rank {
            font-size: 18px;
            font-weight: bold;
            color: #1DB954;
            width: 40px;
        }
        .artist-name {
            flex: 1;
            font-size: 15px;
            color: #333;
        }
        .play-count {
            background: #e8e8e8;
            padding: 4px 12px;
            border-radius: 12px;
            font-size: 13px;
            color: #666;
        }
        .track-item {
            display: flex;
            gap: 12px;
            padding: 12px;
            margin-bottom: 10px;
            background: #fafafa;
            border-radius: 6px;
            border: 1px solid #eee;
        }
        .track-item:hover {
            background: #f5f5f5;
        }
        .track-rank {
            font-size: 14px;
            font-weight: bold;
            color: #999;
            width: 30px;
            display: flex;
            align-items: center;
        }
        .track-cover {
            width: 60px;
            height: 60px;
            border-radius: 4px;
            object-fit: cover;
        }
        .track-info {
            flex: 1;
            display: flex;
            flex-direction: column;
            justify-content: center;
        }
        .track-name {
            font-size: 15px;
            font-weight: 500;
            color: #333;
            margin-bottom: 4px;
        }
        .track-name a {
            color: #333;
            text-decoration: none;
        }
        .track-name a:hover {
            color: #1DB954;
        }
        .track-artist {
            color: #666;
            font-size: 13px;
        }
        .track-album {
            color: #999;
            font-size: 12px;
            margin-top: 2px;
        }
        .track-plays {
            display: flex;
            align-items: center;
            color: #666;
            font-size: 14px;
            white-space: nowrap;
        }
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>播放統計</h1>
            <div class="nav">
                <a href="/dashboard">即時監控</a>
                <a href="/stats">統計分析</a>
                <a href="/login">登入</a>
            </div>
        </div>

        <div class="stats-grid">
            <div class="card">
                <h2>Top 5 歌手</h2>
                <div id="artists">載入中...</div>
            </div>

            <div class="card">
                <h2>Top 20 歌曲</h2>
                <div id="tracks">載入中...</div>
            </div>
        </div>
    </div>

    <script>
    async function loadStats() {
        try {
            const res = await fetch('/api/stats');
            const data = await res.json();
            
            const artistsHtml = data.top_artists.map((artist, idx) => `
                <div class="artist-item">
                    <div class="rank">${idx + 1}</div>
                    <div class="artist-name">${artist.artist}</div>
                    <div class="play-count">${artist.play_count} 次</div>
                </div>
            `).join('');
            document.getElementById('artists').innerHTML = artistsHtml || '<p>尚無數據</p>';
            
            const tracksHtml = data.top_tracks.map((track, idx) => `
                <div class="track-item">
                    <div class="track-rank">${idx + 1}</div>
                    ${track.album_image_url ? `<img class="track-cover" src="${track.album_image_url}">` : ''}
                    <div class="track-info">
                        <div class="track-name">
                            <a href="https://open.spotify.com/track/${track.track_id}" target="_blank">
                                ${track.name}
                            </a>
                        </div>
                        <div class="track-artist">${track.artists}</div>
                        <div class="track-album">${track.album || ''}</div>
                    </div>
                    <div class="track-plays">${track.play_count} 播放</div>
                </div>
            `).join('');
            document.getElementById('tracks').innerHTML = tracksHtml || '<p>尚無數據</p>';
            
        } catch(e) {
            console.error(e);
        }
    }
    
    window.onload = loadStats;
    </script>
</body>
</html>"""
    return render_template_string(html)

@app.route("/dashboard")
def dashboard():
    html = """<!DOCTYPE html>
<html lang="zh-Hant">
<head>
    <meta charset='utf-8'>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Spotify Monitor</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang TC', sans-serif;
            background: #f5f5f5;
            padding: 20px;
        }
        .container {
            max-width: 1200px;
            margin: 0 auto;
        }
        .header {
            background: white;
            padding: 20px;
            border-radius: 8px;
            margin-bottom: 20px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.1);
        }
        .header h1 {
            font-size: 24px;
            color: #333;
            margin-bottom: 10px;
        }
        .nav {
            display: flex;
            gap: 10px;
        }
        .nav a {
            padding: 8px 16px;
            background: #1DB954;
            color: white;
            text-decoration: none;
            border-radius: 4px;
            font-size: 14px;
        }
        .nav a:hover {
            background: #1ed760;
        }
        .now-playing {
            background: white;
            border-radius: 8px;
            padding: 20px;
            margin-bottom: 20px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.1);
        }
        .now-playing h2 {
            color: #333;
            margin-bottom: 15px;
            font-size: 18px;
        }
        .card {
            display: flex;
            gap: 15px;
            align-items: center;
            padding: 15px;
            background: #fafafa;
            border-radius: 6px;
        }
        img.cover {
            width: 80px;
            height: 80px;
            border-radius: 4px;
            object-fit: cover;
        }
        .info {
            flex: 1;
        }
        .info .title {
            font-size: 16px;
            font-weight: 500;
            color: #333;
            margin-bottom: 5px;
        }
        .info .title a {
            color: #333;
            text-decoration: none;
        }
        .info .title a:hover {
            color: #1DB954;
        }
        .info .artist {
            font-size: 14px;
            color: #666;
            margin-bottom: 3px;
        }
        .info .album {
            color: #999;
            font-size: 13px;
        }
        .info .progress {
            margin-top: 8px;
            color: #666;
            font-size: 13px;
        }
        .recent {
            background: white;
            border-radius: 8px;
            padding: 20px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.1);
        }
        .recent h2 {
            color: #333;
            margin-bottom: 15px;
            font-size: 18px;
        }
        table {
            width: 100%;
            border-collapse: collapse;
        }
        th, td {
            padding: 10px;
            text-align: left;
            border-bottom: 1px solid #eee;
            font-size: 14px;
        }
        th {
            background: #f9f9f9;
            font-weight: 500;
            color: #666;
        }
        tr:hover {
            background: #fafafa;
        }
        a {
            color: #1DB954;
            text-decoration: none;
        }
        a:hover {
            text-decoration: underline;
        }
    </style>
    <script>
    async function update(){
      try{
        const res = await fetch('/status');
        const data = await res.json();
        const cur = data.current;
        if(cur){
          document.getElementById('current').innerHTML = `
            <div class='card'>
              ${cur.album_image_url ? `<img class='cover' src='${cur.album_image_url}'>` : ''}
              <div class='info'>
                <div class='title'><a href='https://open.spotify.com/track/${cur.track_id}' target='_blank'>${cur.name}</a></div>
                <div class='artist'>${cur.artists}</div>
                <div class='album'>${cur.album}</div>
                <div class='progress'>${Math.floor((cur.progress_ms||0)/1000)} / ${Math.floor((cur.duration_ms||0)/1000)} 秒
                ${cur.is_playing ? "▶" : "⏸"}</div>
              </div>
            </div>`;
        }else{
          document.getElementById('current').innerHTML = "<p style='color:#999;'>目前沒有播放資料</p>";
        }
        const rec = (data.recent||[]).map(r=>`
          <tr><td>${r.id}</td><td><a href='https://open.spotify.com/track/${r.track_id}' target='_blank'>${r.name}</a></td><td>${r.artists}</td><td>${r.album}</td></tr>`).join('');
        document.getElementById('recent').innerHTML = rec;
      }catch(e){console.error(e);}
    }
    setInterval(update,1000);window.onload=update;
    </script>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>Spotify Monitor</h1>
            <div class="nav">
                <a href="/dashboard">即時監控</a>
                <a href="/stats">統計分析</a>
                <a href="/login">登入</a>
            </div>
        </div>

        <div class="now-playing">
            <h2>正在播放</h2>
            <div id='current'><p style='color:#999;'>載入中...</p></div>
        </div>

        <div class="recent">
            <h2>最近播放</h2>
            <table>
                <thead>
                    <tr><th>ID</th><th>歌名</th><th>歌手</th><th>專輯</th></tr>
                </thead>
                <tbody id='recent'></tbody>
            </table>
        </div>
    </div>
</body>
</html>"""
    return render_template_string(html)

@app.route("/")
def index():
    return redirect("/dashboard")

@app.route("/login")
def login():
    state = secrets.token_urlsafe(16)
    session["oauth_state"] = state
    from urllib.parse import urlencode
    params = {
        "client_id": SPOTIFY_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "state": state,
        "show_dialog": "true",
    }
    return redirect(f"{AUTH_URL}?{urlencode(params)}")

@app.route("/callback")
def callback():
    if request.args.get("error"):
        return f"Error: {request.args.get('error')}", 400
    code = request.args.get("code")
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": SPOTIFY_CLIENT_ID,
        "client_secret": SPOTIFY_CLIENT_SECRET,
    }
    r = requests.post(TOKEN_URL, data=data, timeout=10)
    if not r.ok:
        return f"Token error: {r.text}", 400
    payload = r.json()
    if "refresh_token" in payload:
        save_refresh_token(payload["refresh_token"])
    return redirect("/dashboard")

# ========== MAIN ==========
def main():
    threading.Thread(target=poller_loop, daemon=True).start()
    from waitress import serve
    serve(app, host=BIND_HOST, port=BIND_PORT)

if __name__ == "__main__":
    main()
