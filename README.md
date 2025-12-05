# Spotify Single Program (OAuth + Poller + SQLite)

單一程式、單一容器：同時提供 OAuth 頁面取得 refresh_token，並每 10 秒輪詢 Spotify 正在播放的歌曲，寫入 SQLite。

## 使用步驟

1. 將 `.env.example` 複製為 `.env` 並填入 `SPOTIFY_CLIENT_ID`、`SPOTIFY_CLIENT_SECRET`。
2. 在 Spotify Developer Dashboard 的你的 App -> **Edit Settings** -> **Redirect URIs** 加入：
   `http://localhost:8080/callback`
3. 啟動：
   ```bash
   docker compose up --build -d
   ```
4. 開 `http://localhost:8080`，按 **Login with Spotify** 完成授權。
   - 成功後會把 refresh token 儲存在 `./data/creds.json`。
5. 之後程式會自動每 10 秒抓一次並寫入 `./data/spotify_plays.db`。  
   你可以查看狀態：`http://localhost:8080/status`。

## 資料表
- `tracks(track_id, name, album, artists, duration_ms)`
- `plays(id, ts_utc, is_playing, progress_ms, track_id, device_name, device_type, volume_percent)`

## 調整
- 輪詢間隔：環境變數 `POLL_INTERVAL_SEC`。
- DB 路徑：`DB_PATH`（預設 `/data/spotify_plays.db`）。
- 憑證路徑：`CREDS_PATH`（預設 `/data/creds.json`）。
