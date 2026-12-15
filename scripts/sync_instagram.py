import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request

TOKEN = os.environ["IG_TOKEN"].strip()
USER_ID = os.environ.get("IG_USER_ID", "17841475641106734").strip()
CAMPAIGNS = json.loads(os.environ["CAMPAIGNS_JSON"])
BASE = "https://graph.facebook.com/v22.0"

AUDIENCE_KEYS = {"male_pct", "age_18_34_pct", "top_country"}


def api_get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_profile() -> dict:
    fields = "id,username,name,followers_count,media_count,profile_picture_url"
    return api_get(f"{BASE}/{USER_ID}?fields={fields}")


def fetch_all_media() -> list[dict]:
    fields = (
        "id,caption,media_type,media_product_type,media_url,"
        "thumbnail_url,permalink,timestamp,like_count,comments_count"
    )
    url = f"{BASE}/{USER_ID}/media?fields={fields}&limit=50"
    items = []
    while url:
        payload = api_get(url)
        items.extend(payload.get("data", []))
        url = payload.get("paging", {}).get("next")
    return items


def fetch_insights(media: dict) -> dict:
    metrics = "views,reach,likes,comments,shares,saved"
    if media.get("media_product_type") == "REELS":
        metrics += ",reels_skip_rate"

    url = f"{BASE}/{media['id']}/insights?metric={urllib.parse.quote(metrics)}"
    try:
        raw = api_get(url).get("data", [])
        return {
            entry["name"]: entry["values"][0]["value"]
            for entry in raw
            if entry.get("values")
        }
    except urllib.error.HTTPError as err:
        print(f"Skipping insights for {media['id']}: HTTP {err.code}")
        return {}


def build_item(live: dict | None, manual: dict, show_metrics: bool, show_audience: bool) -> dict:
    live = live or {}
    fallback = manual.get("fallback_metrics", {})
    insights = live.get("insights", {})

    metrics = {
        "views": insights.get("views", fallback.get("views")),
        "reach": insights.get("reach", fallback.get("reach")),
        "skip_rate_pct": insights.get("reels_skip_rate", fallback.get("skip_rate_pct")),
        "avg_watch_sec": fallback.get("avg_watch_sec"),
        "likes": insights.get("likes", live.get("like_count", fallback.get("likes"))),
        "comments": insights.get("comments", live.get("comments_count", fallback.get("comments"))),
        "saves": insights.get("saved", fallback.get("saves")),
        "shares": insights.get("shares", fallback.get("shares")),
        "reposts": fallback.get("reposts"),
    }
    metrics = {k: v for k, v in metrics.items() if v is not None}

    highlights = dict(manual.get("app_highlights", {}))
    if not show_audience:
        highlights = {k: v for k, v in highlights.items() if k not in AUDIENCE_KEYS}

    timestamp = live.get("timestamp", "")
    pub_date = manual.get("published_date") or (timestamp[:10] if timestamp else "")

    entry = {
        "media_id": live.get("id") or manual.get("media_id"),
        "campaign": manual.get("campaign") or "",
        "caption": live.get("caption", ""),
        "media_type": live.get("media_type", "VIDEO"),
        "media_product_type": live.get("media_product_type", "REELS"),
        "media_url": live.get("media_url"),
        "thumbnail_url": live.get("thumbnail_url") or live.get("media_url"),
        "permalink": live.get("permalink") or manual.get("permalink", ""),
        "published_date": pub_date,
    }

    if show_metrics:
        entry["metrics"] = metrics
        if highlights:
            entry["app_highlights"] = highlights

    return entry


def main() -> None:
    profile = fetch_profile()
    all_media = fetch_all_media()
    for item in all_media:
        item["insights"] = fetch_insights(item)

    media_by_id = {item["id"]: item for item in all_media}

    dist = Path("dist")
    if dist.exists():
        shutil.rmtree(dist)
    shares_dir = dist / "data" / "shares"
    shares_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy2("index.html", dist / "index.html")
    (dist / ".nojekyll").write_text("", encoding="utf-8")

    synced_at = datetime.now(timezone.utc).isoformat()

    for slug, cfg in CAMPAIGNS.items():
        show_metrics = bool(cfg.get("show_metrics", True))
        show_audience = bool(cfg.get("show_audience", False))
        manual_by_id = {r["media_id"]: r for r in cfg.get("reels", []) if r.get("media_id")}

        items = []
        if cfg.get("include_all"):
            for live in all_media:
                manual = manual_by_id.get(live["id"], {})
                items.append(build_item(live, manual, show_metrics, show_audience))
        else:
            for manual in cfg.get("reels", []):
                mid = manual.get("media_id")
                live = media_by_id.get(mid)
                items.append(build_item(live, manual, show_metrics, show_audience))

        bundle = {
            "client_name": cfg.get("client_name", ""),
            "report_title": cfg.get("report_title", ""),
            "creator_handle": cfg.get("creator_handle", "@hakchuloh"),
            "show_metrics": show_metrics,
            "show_audience": show_audience,
            "synced_at": synced_at,
            "profile": {
                "username": profile.get("username", "hakchuloh"),
                "profile_picture_url": profile.get("profile_picture_url"),
                "followers_count": profile.get("followers_count") if show_metrics else None,
                "media_count": profile.get("media_count"),
            },
            "items": items,
        }

        (shares_dir / f"{slug}.json").write_text(
            json.dumps(bundle, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
