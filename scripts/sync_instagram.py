import json
import os
import secrets
import shutil
from datetime import datetime
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

TOKEN = os.environ["IG_TOKEN"].strip()
USER_ID = os.environ.get("IG_USER_ID", "17841475641106734").strip()
CAMPAIGNS = json.loads(os.environ["CAMPAIGNS_JSON"])
BASE = "https://graph.facebook.com/v22.0"
KST = ZoneInfo("Asia/Seoul")

AUDIENCE_KEYS = {"male_pct", "age_18_34_pct", "top_country"}
SNAPSHOT_METRICS = ("views", "reach", "likes", "saves", "comments", "shares")


def api_get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_profile() -> dict:
    fields = "id,username,name,followers_count,media_count,profile_picture_url"
    return api_get(f"{BASE}/{USER_ID}?fields={fields}")


def fetch_single_insights(media: dict, include_skip_rate: bool = True) -> dict:
    metrics = "views,reach,likes,comments,shares,saved"
    if include_skip_rate and media.get("media_product_type") == "REELS":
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


def fetch_reel_skip_rate(media_id: str) -> float | None:
    url = f"{BASE}/{media_id}/insights?metric=reels_skip_rate"
    try:
        raw = api_get(url).get("data", [])
        for entry in raw:
            if entry.get("name") == "reels_skip_rate" and entry.get("values"):
                return entry["values"][0]["value"]
    except urllib.error.HTTPError:
        pass
    return None


def fetch_all_media(refresh_skip_rate: bool, skip_cache: dict) -> list[dict]:
    base_fields = (
        "id,caption,media_type,media_product_type,media_url,"
        "thumbnail_url,permalink,timestamp,like_count,comments_count"
    )
    nested_fields = f"{base_fields},insights.metric(views,reach,likes,comments,shares,saved)"

    try:
        url = (
            f"{BASE}/{USER_ID}/media?"
            f"fields={urllib.parse.quote(nested_fields, safe=',(){}.')}&limit=50"
        )
        items = []
        while url:
            payload = api_get(url)
            items.extend(payload.get("data", []))
            url = payload.get("paging", {}).get("next")

        for item in items:
            raw_insights = item.pop("insights", {}).get("data", [])
            parsed = {
                entry["name"]: entry["values"][0]["value"]
                for entry in raw_insights
                if entry.get("values")
            }
            if item.get("media_product_type") == "REELS":
                mid = item["id"]
                if refresh_skip_rate or mid not in skip_cache:
                    rate = fetch_reel_skip_rate(mid)
                    if rate is not None:
                        skip_cache[mid] = rate
                if mid in skip_cache:
                    parsed["reels_skip_rate"] = skip_cache[mid]
            item["insights"] = parsed

        return items

    except urllib.error.HTTPError as err:
        print(f"Nested insights unavailable (HTTP {err.code}), falling back to per-item fetch")
        url = f"{BASE}/{USER_ID}/media?fields={base_fields}&limit=50"
        items = []
        while url:
            payload = api_get(url)
            items.extend(payload.get("data", []))
            url = payload.get("paging", {}).get("next")
        for item in items:
            item["insights"] = fetch_single_insights(item, include_skip_rate=True)
        return items


def parse_kst_datetime(raw_ts: str) -> tuple[str, str]:
    if not raw_ts:
        return "", ""
    normalized = raw_ts.replace("+0000", "+00:00").replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized).astimezone(KST)
    return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")


def load_snapshots(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def get_or_create_share_key(share_keys: dict, media_id: str) -> str:
    existing = share_keys.get(media_id)
    if existing:
        return existing
    used = set(share_keys.values())
    while True:
        candidate = f"s-{secrets.token_hex(6)}"
        if candidate not in used:
            share_keys[media_id] = candidate
            return candidate


def update_post_snapshots(
    snapshots: dict,
    media_id: str,
    pub_date: str,
    today_str: str,
    metrics: dict,
) -> list[dict]:
    post_hist = snapshots.setdefault(media_id, {})

    if pub_date and pub_date < today_str and pub_date not in post_hist:
        post_hist[pub_date] = {k: 0 for k in SNAPSHOT_METRICS}

    post_hist[today_str] = {
        k: int(metrics[k]) for k in SNAPSHOT_METRICS if metrics.get(k) is not None
    }

    start_date = pub_date or min(post_hist.keys())
    try:
        d0 = datetime.strptime(start_date, "%Y-%m-%d").date()
    except ValueError:
        d0 = None

    series = []
    for day_str in sorted(post_hist.keys()):
        day_num = None
        if d0 is not None:
            try:
                cur_d = datetime.strptime(day_str, "%Y-%m-%d").date()
                day_num = max(0, (cur_d - d0).days)
            except ValueError:
                day_num = None
        row = {"date": day_str, "day_num": day_num}
        row.update(post_hist[day_str])
        series.append(row)

    return series


def build_item(
    live: dict | None,
    manual: dict,
    show_metrics: bool,
    show_audience: bool,
    snapshots: dict,
    today_str: str,
    share_key: str | None = None,
) -> dict:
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

    kst_date, kst_time = parse_kst_datetime(live.get("timestamp", ""))
    pub_date = manual.get("published_date") or kst_date
    media_id = live.get("id") or manual.get("media_id")

    timeline = update_post_snapshots(snapshots, media_id, pub_date, today_str, metrics)

    entry = {
        "media_id": media_id,
        "campaign": manual.get("campaign") or "",
        "caption": live.get("caption", ""),
        "media_type": live.get("media_type", "VIDEO"),
        "media_product_type": live.get("media_product_type", "REELS"),
        "media_url": live.get("media_url"),
        "thumbnail_url": live.get("thumbnail_url") or live.get("media_url"),
        "permalink": live.get("permalink") or manual.get("permalink", ""),
        "published_date": pub_date,
        "published_time": kst_time,
    }

    if share_key:
        entry["share_key"] = share_key

    if show_metrics:
        entry["metrics"] = metrics
        entry["timeline"] = timeline
        if highlights:
            entry["app_highlights"] = highlights

    return entry


def main() -> None:
    now_kst = datetime.now(KST)
    today_str = now_kst.strftime("%Y-%m-%d")
    synced_at = now_kst.isoformat()

    snap_path = Path("history/snapshots.json")
    snapshots = load_snapshots(snap_path)
    skip_cache = snapshots.pop("_skip_rates", {})
    share_keys = snapshots.pop("_share_keys", {})

    refresh_skip_rate = (now_kst.minute % 15 == 0)
    profile = fetch_profile()
    all_media = fetch_all_media(refresh_skip_rate=refresh_skip_rate, skip_cache=skip_cache)

    media_by_id = {item["id"]: item for item in all_media}

    # Collect manual overrides per media_id across configs
    merged_manual: dict[str, dict] = {}
    default_handle = "@hakchuloh"
    for cfg in CAMPAIGNS.values():
        if cfg.get("creator_handle"):
            default_handle = cfg["creator_handle"]
        for r in cfg.get("reels", []):
            mid = r.get("media_id")
            if mid:
                merged_manual.setdefault(mid, {}).update(r)

    dist = Path("dist")
    if dist.exists():
        shutil.rmtree(dist)
    shares_dir = dist / "data" / "shares"
    shares_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy2("index.html", dist / "index.html")
    (dist / ".nojekyll").write_text("", encoding="utf-8")

    # 1. Generate a standalone single-post JSON file for every post using its unique share key
    all_known_ids = list(dict.fromkeys([m["id"] for m in all_media] + list(merged_manual.keys())))
    for mid in all_known_ids:
        if not mid:
            continue
        post_key = get_or_create_share_key(share_keys, mid)
        manual = merged_manual.get(mid, {})
        live = media_by_id.get(mid)

        share_show_metrics = bool(manual.get("share_show_metrics", True))
        share_show_audience = bool(manual.get("share_show_audience", False))

        single_item = build_item(
            live=live,
            manual=manual,
            show_metrics=share_show_metrics,
            show_audience=share_show_audience,
            snapshots=snapshots,
            today_str=today_str,
            share_key=None,
        )

        single_bundle = {
            "client_name": manual.get("campaign") or "Campaign Performance",
            "report_title": manual.get("campaign") or "Post Performance Report",
            "creator_handle": default_handle,
            "is_single_post": True,
            "show_metrics": share_show_metrics,
            "show_audience": share_show_audience,
            "synced_at": synced_at,
            "profile": {
                "username": profile.get("username", "hakchuloh"),
                "profile_picture_url": profile.get("profile_picture_url"),
                "followers_count": None,
                "media_count": None,
            },
            "items": [single_item],
        }

        (shares_dir / f"{post_key}.json").write_text(
            json.dumps(single_bundle, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    # 2. Generate configured campaign / admin bundles
    for slug, cfg in CAMPAIGNS.items():
        is_admin_all = bool(cfg.get("include_all", False))
        show_metrics = bool(cfg.get("show_metrics", True))
        show_audience = bool(cfg.get("show_audience", False))
        manual_by_id = {r["media_id"]: r for r in cfg.get("reels", []) if r.get("media_id")}

        items = []
        if is_admin_all:
            for live in all_media:
                mid = live["id"]
                manual = manual_by_id.get(mid, {})
                post_key = get_or_create_share_key(share_keys, mid)
                items.append(
                    build_item(
                        live,
                        manual,
                        show_metrics,
                        show_audience,
                        snapshots,
                        today_str,
                        share_key=post_key,
                    )
                )
        else:
            for manual in cfg.get("reels", []):
                mid = manual.get("media_id")
                live = media_by_id.get(mid)
                items.append(
                    build_item(
                        live,
                        manual,
                        show_metrics,
                        show_audience,
                        snapshots,
                        today_str,
                        share_key=None,
                    )
                )

        bundle = {
            "client_name": cfg.get("client_name", ""),
            "report_title": cfg.get("report_title", ""),
            "creator_handle": cfg.get("creator_handle", default_handle),
            "is_single_post": False,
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

    snapshots["_skip_rates"] = skip_cache
    snapshots["_share_keys"] = share_keys
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(
        json.dumps(snapshots, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
