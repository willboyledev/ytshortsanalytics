import os
import json
import requests
import datetime
from google.cloud import bigquery, secretmanager
from google.auth import default
import isodate
import requests


# ---------------------
# Helpers
# ---------------------
def get_secret(secret_id):
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{PROJECT_ID}/secrets/{secret_id}/versions/latest"
    return client.access_secret_version(request={"name": name}).payload.data.decode()

# ---------------------
# Auth (refresh → access token)
# ---------------------
def get_access_token():
    data = {
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "refresh_token": REFRESH_TOKEN,
        "grant_type": "refresh_token",
    }
    r = requests.post("https://oauth2.googleapis.com/token", data=data)
    r.raise_for_status()
    return r.json()["access_token"]

def iso8601_to_seconds(d):
    return int(isodate.parse_duration(d).total_seconds())

def list_all_uploads_with_duration(access_token):
    headers = {"Authorization": f"Bearer {access_token}"}

    # 1) Get uploads playlist id
    ch = requests.get(
        "https://www.googleapis.com/youtube/v3/channels",
        params={"part": "contentDetails", "mine": True},
        headers=headers,
    )
    ch.raise_for_status()
    items = ch.json().get("items", [])
    if not items:
        raise RuntimeError("channels.list(mine=true) returned no channel. Wrong OAuth account/channel?")

    uploads_playlist_id = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]

    # 2) Pull ALL uploaded videoIds
    vids = []
    next_page = None
    while True:
        params = {
            "part": "snippet,contentDetails",
            "playlistId": uploads_playlist_id,
            "maxResults": 50,
        }
        if next_page:
            params["pageToken"] = next_page

        r = requests.get("https://www.googleapis.com/youtube/v3/playlistItems", params=params, headers=headers)
        r.raise_for_status()
        data = r.json()

        for it in data.get("items", []):
            vids.append(it["contentDetails"]["videoId"])

        next_page = data.get("nextPageToken")
        if not next_page:
            break

    # 3) Enrich with duration + title + publishedAt using videos.list (50 at a time)
    out = {}
    for i in range(0, len(vids), 50):
        chunk = vids[i:i+50]
        vr = requests.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "snippet,contentDetails", "id": ",".join(chunk)},
            headers=headers,
        )
        vr.raise_for_status()
        for item in vr.json().get("items", []):
            vid = item["id"]
            out[vid] = {
                "title": item["snippet"]["title"],
                "published_at": item["snippet"]["publishedAt"],  # RFC3339
                "duration_seconds": iso8601_to_seconds(item["contentDetails"]["duration"]),
            }

    return out


# ---------------------
# Get list of Shorts
# ---------------------
def list_all_uploads(access_token):
    headers = {"Authorization": f"Bearer {access_token}"}

    # 1) Get the authenticated channel's uploads playlist ID
    ch = requests.get(
        "https://www.googleapis.com/youtube/v3/channels",
        params={"part": "contentDetails", "mine": True},
        headers=headers,
    )
    ch.raise_for_status()
    items = ch.json().get("items", [])
    if not items:
        raise RuntimeError("No channel found for this OAuth account (channels.list mine=true returned empty).")

    uploads_playlist_id = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]

    # 2) Page through playlistItems to get ALL uploads reliably
    uploads = {}
    next_page = None

    while True:
        params = {
            "part": "snippet,contentDetails",
            "playlistId": uploads_playlist_id,
            "maxResults": 50,
        }
        if next_page:
            params["pageToken"] = next_page

        r = requests.get(
            "https://www.googleapis.com/youtube/v3/playlistItems",
            params=params,
            headers=headers,
        )
        r.raise_for_status()
        data = r.json()

        for item in data.get("items", []):
            vid = item["contentDetails"]["videoId"]
            sn = item["snippet"]
            uploads[vid] = {
                "title": sn["title"],
                "published_at": sn["publishedAt"],  # RFC3339
                # duration_seconds will come from videos.list later if you still want it
            }

        next_page = data.get("nextPageToken")
        if not next_page:
            break

    return uploads


# ---------------------
# Filter by duration (Shorts only)
# ---------------------
def filter_shorts(videos, access_token):
    ids = list(videos.keys())
    chunks = [ids[i:i+50] for i in range(0, len(ids), 50)]
    url = "https://www.googleapis.com/youtube/v3/videos"

    headers = {"Authorization": f"Bearer {access_token}"}

    shorts = {}

    for chunk in chunks:
        params = {
            "part": "snippet,contentDetails",
            "id": ",".join(chunk)
        }
        r = requests.get(url, params=params, headers=headers)
        r.raise_for_status()
        data = r.json()

        for item in data.get("items", []):
            vid = item["id"]
            duration_iso = item["contentDetails"]["duration"]
            seconds = iso8601_to_seconds(duration_iso)

            # Shorts only
            if seconds <= 60:
                shorts[vid] = {
                    "title": item["snippet"]["title"],
                    "published_at": item["snippet"]["publishedAt"],
                    "duration_seconds": seconds
                }

    return shorts

# ---------------------
# Convert ISO8601 to seconds
# ---------------------
import isodate
def iso8601_to_seconds(d):
    return int(isodate.parse_duration(d).total_seconds())

# ---------------------
# Analytics (lifetime)
# ---------------------
def get_lifetime_metrics(vid, access_token):
    url = "https://youtubeanalytics.googleapis.com/v2/reports"

    params = {
        "ids": "channel==MINE",
        "startDate": "2006-01-01",
        "endDate": datetime.date.today().isoformat(),
        # If you removed revenue to avoid the 401:
        "metrics": "views,estimatedMinutesWatched",
        "dimensions": "video",
        "filters": f"video=={vid}",
    }

    headers = {"Authorization": f"Bearer {access_token}"}

    r = requests.get(url, headers=headers, params=params)
    if r.status_code != 200:
        print("YT Analytics error:", r.status_code, r.text)
        r.raise_for_status()

    data = r.json()
    rows = data.get("rows", [])
    if not rows:
        return None

    row = rows[0]
    # row format: [videoId, views, minutes, (optional) revenue]
    # videoId = row[0]  # we already know vid, so we ignore this

    views = int(row[1])
    minutes = float(row[2]) if len(row) > 2 else 0.0

    # If you *still* have estimatedRevenue in metrics, handle it safely:
    revenue = float(row[3]) if len(row) > 3 else 0.0

    avd = (minutes * 60 / views) if views > 0 else 0.0
    rpm = (revenue / views * 1000) if (views > 0 and revenue > 0) else 0.0

    return {
        "views": views,
        "avd_seconds": avd,
        "revenue": revenue,
        "rpm": rpm,
    }


# ---------------------
# Build BigQuery row
# ---------------------
def compute_row(v, m):
    views = m["views"]
    duration = v["duration_seconds"]
    avd = m["avd_seconds"]

    aap = avd / duration if duration > 0 else 0

    published_date = v["published_at"][:10]
    d0 = datetime.datetime.fromisoformat(published_date)
    days = max((datetime.datetime.now() - d0).days, 1)

    vvs = views / days

    # VAP uses median benchmark later if needed
    vap = 0

    return {
        "video_id": v["video_id"],
        "title": v["title"],
        "published_at": published_date,
        "views": views,
        "vvs": vvs,
        "aap": aap,
        "avd_seconds": avd,
        "duration_seconds": duration,
        "rpm": m["rpm"],
        "revenue": m["revenue"],
        "vap": vap,
    }

# ---------------------
# Write to BigQuery
# ---------------------
def write_rows(rows):
    if not rows:
        print("No new rows to insert. Skipping BigQuery insert. ")
        return
    
    client = bigquery.Client()
    table_id = f"{PROJECT_ID}.youtube_analytics.video_lifetime"

    schema = [
        bigquery.SchemaField("video_id", "STRING"),
        bigquery.SchemaField("title", "STRING"),
        bigquery.SchemaField("published_at", "DATE"),
        bigquery.SchemaField("views", "INTEGER"),
        bigquery.SchemaField("vvs", "FLOAT"),
        bigquery.SchemaField("aap", "FLOAT"),
        bigquery.SchemaField("avd_seconds", "FLOAT"),
        bigquery.SchemaField("duration_seconds", "INTEGER"),
        bigquery.SchemaField("rpm", "FLOAT"),
        bigquery.SchemaField("revenue", "FLOAT"),
        bigquery.SchemaField("vap", "FLOAT"),
    ]

    table = bigquery.Table(table_id, schema=schema)
    try:
        client.create_table(table)
    except Exception:
        pass

    # ✅ This is the important part:
    row_ids = [r["video_id"] for r in rows]  # insertId per row
    errors = client.insert_rows_json(table_id, rows, row_ids=row_ids)

    if errors:
        print("BigQuery errors:", errors)

# ---------------
# Get existing videos
# ---------------
def get_existing_video_ids():
    client = bigquery.Client()
    table_id = f"{PROJECT_ID}.youtube_analytics.video_lifetime"
    try:
        rows = client.query(f"SELECT DISTINCT video_id FROM `{table_id}`").result()
        return {r.video_id for r in rows}
    except Exception:
        return set()


# ---------------------
# MAIN
# ---------------------
from google.auth import default
PROJECT_ID = default()[1]

CLIENT_ID = get_secret("YT_CLIENT_ID")
CLIENT_SECRET = get_secret("YT_CLIENT_SECRET")
REFRESH_TOKEN = get_secret("YT_REFRESH_TOKEN")

def main():
    token = get_access_token()
    shorts = list_all_uploads_with_duration(token)
    print("Newest from API:", max(v["published_at"] for v in shorts.values()))
    print("Fetched uploads:", len(shorts))

    existing = get_existing_video_ids()
    print("Existing videos:", len(existing))

    rows = []
    for vid, v in shorts.items():
        if vid in existing:
            continue  # ✅ skip duplicates / already ingested

        v["video_id"] = vid
        metrics = get_lifetime_metrics(vid, token)
        if metrics:
            rows.append(compute_row(v, metrics))

    if rows:
        write_rows(rows)
        print("Done! New videos loaded:", len(rows))
    else:
        print("No new videos found; nothing to write.")


if __name__ == "__main__":
    main()
