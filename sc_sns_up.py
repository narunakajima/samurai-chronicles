"""
sc_sns_up.py — Samurai Chronicles YouTube アップロード

使い方:
  python3 sc_sns_up.py --episode ep001              # 次の空き 03:00 JST に自動予約
  python3 sc_sns_up.py --episode ep001 --now        # 即時公開
  python3 sc_sns_up.py --episode ep001 --publish-at "2026-06-01 20:00"  # 日時指定

デフォルト動作:
  火・木・土 03:00 JST に1本ずつ公開（週3本、2026-08-30〜）。
  すでに予約済みのエピソードがある場合は次の配信曜日の空きスロットを自動割り当て。

認証: ~/.claude/secrets/yt_client_secrets_sc.json
（2026-09-08〜: SC専用のGoogle Cloudプロジェクト "SC Project"
  gen-lang-client-0312540709 に分離。YouTube Data APIの日次クォータ
  （10,000ユニット/日）をKL/LWと共有しないようにするため。
  以前はLamps Whisperと共用のyt_client_secrets.jsonを使っていたが、
  SC単体でも遡及作業等でクォータを使い切ることがあり、かつSC/KLが
  同じ火木土に公開するため合算リスクがあった。KL/LWは引き続き
  civic-vigil-476308-i1（旧yt_client_secrets.json）を共用する）
"""

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from sc_paths import GDRIVE_DIRNAME  # Drive の場所（アドレスを直書きしない）

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]

SAMURAI_CHANNEL_ID = "UCN1-TUxX_2UumGm3OKpmncg"  # Samurai Chronicles チャンネルID

SECRETS_DIR = Path.home() / ".claude" / "secrets"
YT_CLIENT_SECRETS = SECRETS_DIR / "yt_client_secrets_sc.json"
YT_TOKEN = SECRETS_DIR / "yt_token_sc.json"

BASE_DIR = Path(__file__).parent
DRIVE_BASE = (
    Path.home()
    / "Library/CloudStorage"
    / GDRIVE_DIRNAME
    / "マイドライブ"
    / "samurai-chronicles"
)


def get_youtube_client():
    creds = None
    if YT_TOKEN.exists():
        creds = Credentials.from_authorized_user_file(str(YT_TOKEN), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not YT_CLIENT_SECRETS.exists():
                print(f"❌ 認証ファイルが見つかりません: {YT_CLIENT_SECRETS}")
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(str(YT_CLIENT_SECRETS), SCOPES)
            creds = flow.run_local_server(port=8081, prompt="select_account consent")
        YT_TOKEN.parent.mkdir(parents=True, exist_ok=True)
        YT_TOKEN.write_text(creds.to_json())
    youtube = build("youtube", "v3", credentials=creds)

    # チャンネル確認（誤チャンネルアップロード防止）
    ch_resp = youtube.channels().list(part="snippet", mine=True).execute()
    ch_items = ch_resp.get("items", [])
    if ch_items:
        ch_id = ch_items[0]["id"]
        ch_name = ch_items[0]["snippet"]["title"]
        print(f"  認証チャンネル: {ch_name} ({ch_id})")
        if ch_id != SAMURAI_CHANNEL_ID:
            print(f"  ❌ エラー: Samurai Chronicles チャンネルではありません！")
            print(f"  rm ~/.claude/secrets/yt_token_sc.json で再認証してください。")
            YT_TOKEN.unlink(missing_ok=True)
            sys.exit(1)
    else:
        print("  警告: チャンネル情報を取得できませんでした。")

    return youtube


JST = ZoneInfo("Asia/Tokyo")
PUBLISH_HOUR_JST = 3  # 毎日 03:00 JST に公開


def find_next_publish_slot() -> str:
    """
    次の空き 03:00 JST スロットを返す（"YYYY-MM-DD HH:MM" JST 形式）。

    配信曜日: 火・木・土（2026-08-30〜、制作リソース不足のため週5本→週3本に変更）
    - episodes/*.json の scheduled_at を読んで使用済み日付を収集
    - 今日の 03:00 JST が未来 → 今日を候補に、過去 → 明日を候補に
    - 配信曜日でない日 および 使用済み日付を避けて最初の空き日を返す

    03:00 JSTは米国側では前日昼頃（東部14時/太平洋11時前後、DSTにより変動）に
    あたり、米国の平日・日中に公開して夜のプライムタイム視聴に間に合わせる設計。
    火木土（JST）は米国側で見ると月水金にあたり、5日から均等に間引いた形。
    """
    # 配信可能な曜日: 火(1), 木(3), 土(5)。米国側では月・水・金にあたる
    PUBLISH_WEEKDAYS = {1, 3, 5}  # 0=月, 6=日 はスキップ

    now_jst = datetime.now(JST)

    # 使用済みスロット（date）を収集
    used_dates: set = set()
    for ep_file in (BASE_DIR / "episodes").glob("ep*.json"):
        if ep_file.stat().st_size == 0:
            continue
        try:
            ep = json.loads(ep_file.read_text(encoding="utf-8"))
            raw = ep.get("scheduled_at", "")
            if raw:
                used_dates.add(datetime.strptime(raw[:10], "%Y-%m-%d").date())
        except (json.JSONDecodeError, ValueError):
            continue

    # 最初の候補: 今日の 03:00 JST
    candidate = now_jst.replace(hour=PUBLISH_HOUR_JST, minute=0, second=0, microsecond=0)
    if candidate <= now_jst:
        candidate += timedelta(days=1)

    # 配信曜日 かつ 使用済みでない日を探す
    while (candidate.weekday() not in PUBLISH_WEEKDAYS) or (candidate.date() in used_dates):
        candidate += timedelta(days=1)

    return candidate.strftime("%Y-%m-%d %H:%M")


def parse_publish_at(publish_at_str: str) -> str:
    """
    公開日時文字列を RFC 3339（UTC）に変換して返す。
    入力例:
      "2026-06-01 20:00"    → JST として解釈
      "2026-06-01 20:00 JST"
      "2026-06-01 11:00 UTC"
    """
    s = publish_at_str.strip()

    # タイムゾーン指定の分離
    if s.upper().endswith("UTC"):
        tz = timezone.utc
        s = s[:-3].strip()
    else:
        # JST（デフォルト）
        if s.upper().endswith("JST"):
            s = s[:-3].strip()
        tz = ZoneInfo("Asia/Tokyo")

    # パース
    for fmt in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%Y-%m-%dT%H:%M"):
        try:
            dt_naive = datetime.strptime(s, fmt)
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"日時フォーマットが解析できません: {publish_at_str!r}\n"
                         "例: '2026-06-01 20:00' (JST) または '2026-06-01 11:00 UTC'")

    dt_aware = dt_naive.replace(tzinfo=tz)
    return dt_aware.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def upload_video(youtube, video_path: Path, title: str, description: str,
                 tags: list, publish_at: Optional[str] = None) -> str:
    # 2026-09-08追加（Fable監査対応）: selfDeclaredMadeForKids・containsSyntheticMedia
    # は従来チャンネル既定値に依存しており明示送信していなかった。全編AI音声＋実在人物・
    # 実在事件を写実的に再現する生成画像を使っているため、YouTubeの合成/改変コンテンツ
    # 開示要件の対象になりうる。containsSyntheticMediaはあくまで動画下部にラベルが
    # 付くだけで、概要欄本文に「AI」等の文言を書く義務は生じない（sc-new.mdの
    # AI関連文言禁止ルールとは独立）。
    if publish_at:
        publish_at_rfc = parse_publish_at(publish_at)
        status_body = {
            "privacyStatus": "private", "publishAt": publish_at_rfc,
            "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True,
        }
        print(f"  アップロード中（予約公開: {publish_at}）: {video_path.name} ...")
    else:
        status_body = {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True,
        }
        print(f"  アップロード中: {video_path.name} ...")

    req = youtube.videos().insert(
        part="snippet,status",
        body={
            "snippet": {
                "title": title,
                "description": description,
                "tags": tags,
                "categoryId": "27",  # Education
                "defaultLanguage": "en",
                "defaultAudioLanguage": "en",
            },
            "status": status_body,
        },
        media_body=MediaFileUpload(str(video_path), chunksize=-1, resumable=True),
    )
    response = None
    while response is None:
        status, response = req.next_chunk()
        if status:
            print(f"  {int(status.progress() * 100)}%", end="\r")
    video_id = response["id"]
    if publish_at:
        print(f"  ✓ 完了（予約公開: {publish_at}）: https://youtu.be/{video_id}")
    else:
        print(f"  ✓ 完了（即時公開）: https://youtu.be/{video_id}")
    return video_id


def upload_thumbnail(youtube, video_id: str, thumbnail_path: Path):
    print(f"  サムネイルアップロード中: {thumbnail_path.name} ...")
    youtube.thumbnails().set(
        videoId=video_id,
        media_body=MediaFileUpload(str(thumbnail_path), mimetype="image/png"),
    ).execute()
    print(f"  ✓ サムネイル完了")


def upload_caption(youtube, video_id: str, srt_path: Path):
    print(f"  字幕アップロード中: {srt_path.name} ...")
    youtube.captions().insert(
        part="snippet",
        body={
            "snippet": {
                "videoId": video_id,
                "language": "en",
                "name": "English",
                "isDraft": False,
            }
        },
        media_body=MediaFileUpload(str(srt_path), mimetype="application/octet-stream"),
    ).execute()
    print(f"  ✓ 字幕完了")


def check_publish_at_future(publish_at: str, min_minutes: int = 10):
    """予約日時（JST "YYYY-MM-DD HH:MM"）が今から min_minutes 分より先であることを検査する。違えば終了。"""
    t = datetime.strptime(parse_publish_at(publish_at), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    if t < datetime.now(timezone.utc) + timedelta(minutes=min_minutes):
        print(f"❌ 予約日時 {publish_at} は、今から{min_minutes}分以内か過去です（即時公開になるため中止）", file=sys.stderr)
        sys.exit(1)


def _save_main_upload(ep_json: Path, ep: dict, main_id: str, publish_at, **flags):
    """本編アップロード成功の記録を episodes/ep{NNN}.json に書く（再実行時に Shorts 以降だけ続けるため）。
    scheduled_at も同時に書き、他の回が同じ日のスロットを取らないようにする。youtube_url は Shorts まで完了してから書く。"""
    mu = ep.get("main_upload") if isinstance(ep.get("main_upload"), dict) else {}
    mu.update({"video_id": main_id, "publish_at": publish_at or "",
               "uploaded_at": mu.get("uploaded_at") or datetime.now(JST).strftime("%Y-%m-%d %H:%M")})
    mu.update(flags)
    ep["main_upload"] = mu
    if publish_at:
        ep["scheduled_at"] = publish_at
    with open(ep_json, "w", encoding="utf-8") as f:
        json.dump(ep, f, ensure_ascii=False, indent=2)


# 失敗・警告の記録（2026-11-27 handoff 2026-11-27-004）。終了時に sc_report.post_alert が #cc-reports へ送る
FAILURES: list = []
WARNINGS: list = []


def record_warning(msg: str):
    WARNINGS.append(msg)


def record_failure(msg: str):
    FAILURES.append(msg)


def run(episode_id: str, publish_at: Optional[str] = None, publish_now: bool = False, resume_main_id: Optional[str] = None):
    """_run を実行し、終了時に失敗・警告の一覧を #cc-reports へ送る（失敗・警告が無ければ送らない）。"""
    try:
        _run(episode_id, publish_at, publish_now, resume_main_id)
    except SystemExit as e:
        if e.code not in (None, 0):
            record_failure(f"処理が中断しました（終了コード {e.code}）")
        raise
    except BaseException as e:
        record_failure(f"未処理の例外で中断: {type(e).__name__}: {e}")
        raise
    finally:
        try:
            from sc_report import post_alert
            post_alert(episode_id, FAILURES, WARNINGS)
        except Exception as e:
            print(f"⚠ 失敗・警告の通知処理でエラー: {e}", file=sys.stderr)


def _run(episode_id: str, publish_at: Optional[str] = None, publish_now: bool = False, resume_main_id: Optional[str] = None):
    # 無人実行（handoff-poller）の安全装置: メモに「アップロード指示: ep{NNN}」が明記された回だけ実行できる。--now は常に拒否
    from sc_unattended_guard import require_upload_permission, forbid_unattended
    if publish_now:
        forbid_unattended("--now（即時公開）")
    require_upload_permission(episode_id, "YouTube へのアップロード（本編・Shorts）")
    ep_json = BASE_DIR / "episodes" / f"{episode_id}.json"
    if not ep_json.exists():
        print(f"❌ エピソードJSONが見つかりません: {ep_json}")
        sys.exit(1)

    with open(ep_json, encoding="utf-8") as f:
        ep = json.load(f)

    # 無人実行の安全装置: 既にアップロード済みの回の再アップロード（重複・差し替え）と、直近・過去の予約日時（即時公開になる）を拒否
    from sc_unattended_guard import forbid_reupload, require_future_publish_at
    forbid_reupload(ep, "youtube_url")
    require_future_publish_at(publish_at)

    out_dir = DRIVE_BASE / episode_id / "output"
    main_video = out_dir / f"Samurai Chronicles {episode_id}.mp4"
    # 層B: 無人実行は本人の承認（対象回・動画の指紋・有効期限）がある回だけ、1回に限り許可（2026-11-27）
    from sc_unattended_guard import require_user_approval
    require_user_approval(episode_id, main_video, ep)
    shorts_video = out_dir / f"{episode_id}_shorts.mp4"
    srt_file = out_dir / f"{episode_id}.srt"
    thumbnail_file = DRIVE_BASE / episode_id / f"{episode_id}_thumbnail.png"

    title = ep["youtube_title"]
    description = ep["youtube_description"]
    tags = ep.get("youtube_tags", [])

    # 本編アップロード済みの記録（前回、本編の成功後に Shorts 以降で失敗した場合）。手動の --resume-main-id は不要
    saved = ep.get("main_upload") if isinstance(ep.get("main_upload"), dict) else {}
    if saved.get("video_id") and not resume_main_id:
        resume_main_id = saved["video_id"]
        print(f"ℹ️  episodes/{episode_id}.json に本編アップロード済みの記録があります（{resume_main_id}）。Shorts 以降を続けます")
        if not publish_at and not publish_now:
            publish_at = saved.get("publish_at") or None
    elif resume_main_id:
        saved = {}  # 手動指定: 従来どおり字幕・サムネイルもスキップ

    # 公開日時の決定
    if publish_now:
        publish_at = None  # 即時公開
        publish_label = "即時公開"
    elif publish_at:
        publish_label = f"予約公開: {publish_at} JST"
    else:
        publish_at = find_next_publish_slot()
        publish_label = f"予約公開: {publish_at} JST（自動）"
        # 自動で決めた日時も、未来であることを検査する（過去だと即時公開になる）
        check_publish_at_future(publish_at)
    if saved.get("video_id") and publish_at and not publish_now:
        # 記録から再開する場合、保存した予約日時が過ぎていたら Shorts が即時公開になるので止める
        check_publish_at_future(publish_at)

    print(f"\n{'━'*60}")
    print(f"  {episode_id} — YouTube アップロード（{publish_label}）")
    print(f"{'━'*60}\n")

    for path, label in [(main_video, "本編"), (shorts_video, "Shorts")]:
        if not path.exists():
            print(f"❌ {label}動画が見つかりません: {path}")
            sys.exit(1)

    youtube = get_youtube_client()

    # 本編
    if resume_main_id:
        # 本編のアップロード（字幕・サムネイル含む）は済んでいて、Shorts 以降で失敗したときの続き（2026-11-09 ep122: Shorts のタイトルが100文字超）
        main_id = resume_main_id
        print(f"【本編】アップロード済みの {main_id} を使います（本編は再送しない）")
        if saved.get("video_id") and not saved.get("caption_done") and srt_file.exists():
            upload_caption(youtube, main_id, srt_file)
            _save_main_upload(ep_json, ep, main_id, publish_at, caption_done=True)
        if saved.get("video_id") and not saved.get("thumbnail_done") and thumbnail_file.exists():
            try:
                upload_thumbnail(youtube, main_id, thumbnail_file)
                _save_main_upload(ep_json, ep, main_id, publish_at, thumbnail_done=True)
            except Exception as e:
                print(f"  ⚠️  サムネイルスキップ（YouTube Studioで手動設定してください）: {e}")
                record_warning(f"サムネイル設定に失敗（YouTube Studio で手動設定が必要）: {e}")
    else:
        print("【本編】")
        main_id = upload_video(youtube, main_video, title, description, tags, publish_at)
        # 成功した瞬間に動画IDを記録する（以降の失敗で本編を二重に上げないため）
        _save_main_upload(ep_json, ep, main_id, publish_at)
        if srt_file.exists():
            upload_caption(youtube, main_id, srt_file)
            _save_main_upload(ep_json, ep, main_id, publish_at, caption_done=True)
        else:
            print(f"  ⚠️  字幕ファイルなし（スキップ）")
            record_warning(f"字幕ファイルなし（字幕未アップロード）: {srt_file.name}")
        if thumbnail_file.exists():
            try:
                upload_thumbnail(youtube, main_id, thumbnail_file)
                _save_main_upload(ep_json, ep, main_id, publish_at, thumbnail_done=True)
            except Exception as e:
                print(f"  ⚠️  サムネイルスキップ（YouTube Studioで手動設定してください）: {e}")
                record_warning(f"サムネイル設定に失敗（YouTube Studio で手動設定が必要）: {e}")
        else:
            record_warning(f"サムネイルファイルなし（未設定）: {thumbnail_file.name}")
            print(f"  ⚠️  サムネイルなし（スキップ）: {thumbnail_file.name}")

    time.sleep(2)

    # Shorts
    print("\n【Shorts】")
    hook_lines = ep.get("shorts_hook_lines", [])
    hook_text = "\n".join(hook_lines) if hook_lines else ep.get("episode_title", "")
    shorts_description = (
        f"{hook_text}\n\n"
        f"▶ Full episode: https://youtu.be/{main_id}\n\n"
        f"** Subscribe for new episodes 3 times a week:\n"
        f"https://www.youtube.com/@Samurai-Chronicles-JP"
    )
    # YouTube のタイトルは100文字まで。本編のタイトルが長いと " #Shorts" を足して超えるので、本文を縮める
    _suffix = " #Shorts"
    if len(title) + len(_suffix) <= 100:
        _st = title
    else:
        _cut = title[:100 - len(_suffix) - 1]
        _st = (_cut.rsplit(" ", 1)[0] if " " in _cut else _cut).rstrip(" ,:;—-") + "…"
    shorts_id = upload_video(youtube, shorts_video,
                             f"{_st}{_suffix}", shorts_description, tags + ["shorts"],
                             publish_at)

    # youtube_url / shorts_url / scheduled_at を ep.json に書き戻す
    ep["youtube_url"] = f"https://youtu.be/{main_id}"
    ep["shorts_url"] = f"https://youtu.be/{shorts_id}"
    ep["scheduled_at"] = publish_at if publish_at else ""
    ep.pop("main_upload", None)  # 途中再開用の記録は、Shorts まで完了したので不要
    # Muse（クラウド）が関連動画を設定するための対応表（どのショートにどの本編を付けるか）
    ep["related_links"] = {
        "channel": "SC",
        "main_id": main_id,
        "main_publish_at": ep["scheduled_at"],
        "short_id": shorts_id,
        "short_publish_at": ep["scheduled_at"],
        "attach_main_id_to_short": main_id,
    }
    with open(ep_json, "w", encoding="utf-8") as f:
        json.dump(ep, f, ensure_ascii=False, indent=2)
    print(f"  ✓ ep.json に youtube_url / shorts_url / scheduled_at を保存しました")

    update_queue_status(episode_id)

    print(f"\n{'━'*60}")
    print(f"  ✓ アップロード完了（{publish_label}）")
    print(f"  本編:   https://youtu.be/{main_id}")
    print(f"  Shorts: https://youtu.be/{shorts_id}")
    print(f"{'━'*60}\n")

    # キャラクタープレイリスト自動更新
    print(f"{'━'*60}")
    print(f"  プレイリスト処理")
    print(f"{'━'*60}")
    try:
        from sc_playlist_manager import update_playlists
        update_playlists(youtube, episode_id, main_id, ep)
    except Exception as e:
        print(f"  ⚠️  プレイリスト処理でエラー（アップロード自体は成功）: {e}")
        record_warning(f"プレイリスト処理でエラー: {e}")

    # プレイリストID整合性検証＋自動修正
    # （手動削除・再作成やマシン間マージで playlist_id が実態とズレるのを防ぐ）
    print(f"{'━'*60}")
    print(f"  プレイリストID整合性検証")
    print(f"{'━'*60}")
    try:
        from sc_playlist_verify import verify_and_fix
        verify_and_fix(youtube, auto_fix=True, verbose=True)
    except Exception as e:
        print(f"  ⚠️  整合性検証でエラー（アップロード自体は成功）: {e}")
        record_warning(f"プレイリストID整合性検証でエラー: {e}")

    # プレイリスト整合チェック＋自動補完
    # （非公開スキップ済みの動画を公開後に自動追加）
    print(f"{'━'*60}")
    print(f"  プレイリスト動画補完チェック")
    print(f"{'━'*60}")
    try:
        from sc_playlist_manager import _load_data, _save_data, _add_to_playlist
        pl_data = _load_data()
        added_count = 0
        for char_key, char_data in pl_data.items():
            pid = char_data.get("playlist_id")
            if not pid:
                continue
            try:
                # APIで実際のプレイリスト内動画IDを取得
                resp = youtube.playlistItems().list(
                    part="snippet", playlistId=pid, maxResults=50
                ).execute()
            except Exception as e:
                # 整合性検証で修正できなかった不正なIDはスキップするが、黙殺せず記録する
                print(f"  ⚠️  {char_key}: プレイリスト内容の取得に失敗（スキップ）: {e}")
                record_warning(f"プレイリスト内容の取得に失敗（{char_key} / {pid}）: {e}")
                continue
            actual_vids = {
                item["snippet"]["resourceId"]["videoId"]
                for item in resp.get("items", [])
            }
            # JSONに記録済みでAPIに未追加のものを補完
            for entry in char_data.get("episodes", []):
                vid = entry.get("video_id")
                if vid and vid not in actual_vids:
                    try:
                        _add_to_playlist(youtube, pid, vid)
                        print(f"  🔧 {char_key} / {entry['episode_id']}: プレイリストに補完追加")
                        added_count += 1
                    except Exception as e:
                        # まだ非公開なら次回に持ち越し。ただし失敗は黙殺せず記録する
                        print(f"  ⚠️  {char_key} / {entry['episode_id']}: プレイリスト補完追加に失敗: {e}")
                        record_warning(f"プレイリスト補完追加に失敗（{char_key} / {entry['episode_id']} / {vid}。非公開なら次回に持ち越し）: {e}")
        if added_count == 0:
            print(f"  ✅ 全プレイリスト整合済み（補完なし）")
        else:
            print(f"  ✅ {added_count}件を補完追加")
    except Exception as e:
        print(f"  ⚠️  整合チェックでエラー（アップロード自体は成功）: {e}")
        record_warning(f"プレイリスト整合チェックでエラー: {e}")

    # index.html 再ビルド
    print(f"{'━'*60}")
    print(f"  サイト再ビルド")
    print(f"{'━'*60}")
    try:
        from sc_build_site import build as build_site
        build_site()
    except Exception as e:
        print(f"  ⚠️  サイトビルドでエラー（アップロード自体は成功）: {e}")
        record_warning(f"サイトビルドでエラー: {e}")

    print(f"{'━'*60}")
    print(f"  残りの変更をコミット")
    print(f"{'━'*60}")
    commit_remaining_changes(episode_id)


def update_queue_status(episode_id: str):
    """
    2026-09-06追加（Fable監査対応）: topics_queue.json の status フィールドが
    /sc-upload 実行後も "in_production" のまま更新されず、公開済みエピソードを
    キューから判別できない問題があった。アップロード成功時に "published" へ更新する。
    """
    queue_path = BASE_DIR / "topics_queue.json"
    with open(queue_path, encoding="utf-8") as f:
        queue = json.load(f)

    updated = False
    for entry in queue.get("queue", []):
        if entry.get("episode_id") == episode_id:
            if entry.get("status") != "published":
                entry["status"] = "published"
                entry["last_updated"] = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y-%m-%d")
                updated = True
            break

    if updated:
        with open(queue_path, "w", encoding="utf-8") as f:
            json.dump(queue, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print(f"  ✓ topics_queue.json の status を published に更新しました")


def commit_remaining_changes(episode_id: str):
    """
    アップロード自身の成果物だけを個別パスでコミット・プッシュする
    （2026-12-10 変更: 差分全体のスイープ `git add -A` を廃止。案件を閉じる最終コミットと二重にならないため）。
    対象: episodes/{episode_id}.json、character_playlists.json、
    index.html / episodes.html / playlists.html。
    それ以外の変更（team/session_state.json 等）はコミットしない。対象に差分がなければ何もしない。
    """
    paths = [
        f"episodes/{episode_id}.json",
        "character_playlists.json",
        "index.html",
        "episodes.html",
        "playlists.html",
    ]
    # 存在するパスのうち、差分のあるものだけを対象にする
    existing = [p for p in paths if (BASE_DIR / p).exists()]
    status = subprocess.run(
        ["git", "-C", str(BASE_DIR), "status", "--porcelain", "--"] + existing,
        capture_output=True, text=True,
    )
    if not status.stdout.strip():
        return

    add = subprocess.run(
        ["git", "-C", str(BASE_DIR), "add", "--"] + existing,
        capture_output=True, text=True,
    )
    if add.returncode != 0:
        print(f"  警告: git add 失敗: {add.stderr.strip()}")
        record_warning(f"git add 失敗: {add.stderr.strip()}")
        return
    # pathspec 付きコミット: 事前にステージ済みの無関係な変更を巻き込まない
    result = subprocess.run(
        ["git", "-C", str(BASE_DIR), "commit", "-m",
         f"data: {episode_id} YouTubeアップロード完了 → 制作アセット関連ファイル更新",
         "--"] + existing,
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"  警告: git commit 失敗: {result.stderr.strip()}")
        record_warning(f"git commit 失敗: {result.stderr.strip() or result.stdout.strip()}")
        return

    result = subprocess.run(
        ["git", "-C", str(BASE_DIR), "push"],
        capture_output=True, text=True,
    )
    if result.returncode == 0:
        print(f"  ✓ 残りの変更を git push しました")
    else:
        print(f"  警告: git push 失敗: {result.stderr.strip()}")
        record_warning(f"git push 失敗: {result.stderr.strip()}")


def fix_shorts_description(episode_id: str, shorts_id: str):
    """既存ShortsのURLを新フォーマットの説明文に更新する（本編IDは自動取得）"""
    from sc_unattended_guard import forbid_unattended
    forbid_unattended("--fix-shorts（既存の Shorts の説明文の書き換え）")
    import re

    ep_json = BASE_DIR / "episodes" / f"{episode_id}.json"
    if not ep_json.exists():
        print(f"❌ エピソードJSONが見つかりません: {ep_json}")
        sys.exit(1)

    with open(ep_json, encoding="utf-8") as f:
        ep = json.load(f)

    youtube = get_youtube_client()

    # 現在のShortsの説明文から本編IDを自動取得
    resp = youtube.videos().list(part="snippet", id=shorts_id).execute()
    if not resp.get("items"):
        print(f"❌ 動画が見つかりません: {shorts_id}")
        sys.exit(1)
    snippet = resp["items"][0]["snippet"]
    current_desc = snippet["description"]

    match = re.search(r"youtu\.be/([A-Za-z0-9_-]{11})", current_desc)
    if not match:
        print(f"❌ 現在の説明文から本編IDを取得できませんでした")
        print(current_desc[:200])
        sys.exit(1)
    main_id = match.group(1)
    print(f"  本編ID（自動取得）: {main_id}")

    hook_lines = ep.get("shorts_hook_lines", [])
    hook_text = "\n".join(hook_lines) if hook_lines else ep.get("episode_title", "")
    new_description = (
        f"{hook_text}\n\n"
        f"▶ Full episode: https://youtu.be/{main_id}\n\n"
        f"** Subscribe for new episodes 3 times a week:\n"
        f"https://www.youtube.com/@Samurai-Chronicles-JP"
    )

    print(f"\n{'━'*60}")
    print(f"  Shorts説明文を更新: {shorts_id}")
    print(f"{'━'*60}")
    print(new_description)
    print(f"{'━'*60}\n")

    snippet["description"] = new_description
    youtube.videos().update(
        part="snippet",
        body={"id": shorts_id, "snippet": snippet},
    ).execute()

    print(f"  ✓ 説明文を更新しました: https://youtube.com/shorts/{shorts_id}")


def cli():
    parser = argparse.ArgumentParser(description="Samurai Chronicles YouTube アップロード")
    parser.add_argument("--episode", required=False, help="エピソードID（例: ep001）")
    parser.add_argument("--publish-at", metavar="DATETIME",
                        help="予約公開日時（JST）例: '2026-06-01 20:00' / 省略時は次の空き枠（火・木・土 03:00 JST）に自動予約")
    parser.add_argument("--now", action="store_true",
                        help="即時公開（火・木・土 03:00 JST の自動予約をスキップ。無人実行では常に拒否される）")
    parser.add_argument("--resume-main-id", metavar="VIDEO_ID", help="本編をアップロード済みのとき、そのIDを指定して Shorts 以降を続ける（本編・字幕・サムネイルは再送しない。--publish-at は本編と同じ日時を指定する）")
    parser.add_argument("--fix-shorts", metavar="SHORTS_ID", help="既存ShortsのIDを指定して説明文を修正（本編IDは自動取得）")
    args = parser.parse_args()

    if args.fix_shorts:
        if not args.episode:
            parser.error("--fix-shorts には --episode も必要です")
        fix_shorts_description(args.episode, args.fix_shorts)
    elif args.episode:
        run(args.episode, publish_at=args.publish_at, publish_now=args.now, resume_main_id=args.resume_main_id)
    else:
        parser.error("--episode または --fix-shorts を指定してください")


if __name__ == "__main__":
    cli()
