"""
sc_playlist_manager.py — Samurai Chronicles キャラクター別プレイリスト自動管理

ルール:
  初登場   → character_playlists.json に記録のみ（プレイリストなし）
  2回目    → プレイリスト作成 → 全出演エピソードを追加
  3回目以降 → 既存プレイリストに追加

使い方（sc_sns_up.py から自動呼び出し。単体実行も可）:
  python3 sc_playlist_manager.py --episode ep006 --video-id abc123XYZ
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).parent
CHAR_PLAYLISTS_JSON = BASE_DIR / "character_playlists.json"

CHAR_DISPLAY_NAMES = {
    "musashi":            "Miyamoto Musashi",
    "kojiro":             "Sasaki Kojiro",
    "nobunaga":           "Oda Nobunaga",
    "hideyoshi":          "Toyotomi Hideyoshi",
    "ieyasu":             "Tokugawa Ieyasu",
    "mitsuhide":          "Akechi Mitsuhide",
    "katsuie":            "Shibata Katsuie",
    "yoshitsune":         "Minamoto Yoshitsune",
    "yoritomo":           "Minamoto Yoritomo",
    "kenshin":            "Uesugi Kenshin",
    "shingen":            "Takeda Shingen",
    "masamune":           "Date Masamune",
    "saigo":              "Saigo Takamori",
    "yukimura":           "Sanada Yukimura",
    "mitsunari":          "Ishida Mitsunari",
    "hattori_hanzo":      "Hattori Hanzo",
    "honda_tadakatsu":    "Honda Tadakatsu",
    "kuroda_kanbei":      "Kuroda Kanbei",
    "tomoe_gozen":        "Tomoe Gozen",
    "kiyomori":           "Taira Kiyomori",
    "yagyu":              "Yagyu Munenori",
    "kusunoki":           "Kusunoki Masashige",
    "naoe_kanetsugu":     "Naoe Kanetsugu",
    "ii_naomasa":         "Ii Naomasa",
    "shimazu":            "Shimazu Yoshihiro",
    "mori_motonari":      "Mori Motonari",
    "chosokabe":          "Chosokabe Motochika",
    "maeda_toshiie":      "Maeda Toshiie",
    "tachibana_ginchiyo": "Tachibana Ginchiyo",
    "benkei":             "Musashibo Benkei",
}

# 年代別のキャラクター定義（同じ人物）を、再生リストでは元の人物にまとめる
CHAR_ALIASES = {
    "ieyasu_1573": "ieyasu",   # ep146（1573年・数え31歳の家康）
}


def _load_data() -> dict:
    if CHAR_PLAYLISTS_JSON.exists():
        return json.loads(CHAR_PLAYLISTS_JSON.read_text(encoding="utf-8"))
    return {}


def _save_data(data: dict):
    CHAR_PLAYLISTS_JSON.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _create_playlist(youtube, display_name: str) -> str:
    """キャラクター専用プレイリストを YouTube に作成して ID を返す。"""
    title = f"{display_name.upper()} | Samurai Chronicles"
    description = f"All Samurai Chronicles episodes featuring {display_name}"
    resp = youtube.playlists().insert(
        part="snippet,status",
        body={
            "snippet": {"title": title, "description": description},
            "status": {"privacyStatus": "public"},
        },
    ).execute()
    playlist_id = resp["id"]
    print(f"  🎬 プレイリスト作成: {title}")
    print(f"     https://www.youtube.com/playlist?list={playlist_id}")
    return playlist_id


def _add_to_playlist(youtube, playlist_id: str, video_id: str) -> dict:
    """動画をプレイリストに追加する。戻り値のplaylistItem["id"]は、
    誤って追加した場合にplaylistItems().delete()で取り消す際に必要になる
    （2026-09-08追加・Fable監査対応: 遡及バックフィルの復旧手段として）。"""
    resp = youtube.playlistItems().insert(
        part="snippet",
        body={
            "snippet": {
                "playlistId": playlist_id,
                "resourceId": {"kind": "youtube#video", "videoId": video_id},
            }
        },
    ).execute()
    time.sleep(0.5)  # API レート制限対策
    return resp


def _load_episode_json(episode_id: str):
    """episodes/{episode_id}.json を読み込む。なければ None。"""
    p = BASE_DIR / "episodes" / f"{episode_id}.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _is_published(ep: dict) -> bool:
    """scheduled_at が現在時刻より過去なら公開済み（JST=UTC+9）。"""
    s = ep.get("scheduled_at", "")
    if not s:
        return True
    try:
        dt_jst = datetime.strptime(s[:16], "%Y-%m-%d %H:%M")
        dt_utc = dt_jst.replace(tzinfo=timezone.utc) - timedelta(hours=9)
        return datetime.now(timezone.utc) >= dt_utc
    except Exception:
        return True


def update_playlists(youtube, episode_id: str, video_id: str, ep: dict):
    """
    アップロード後に呼び出す。エピソードのキャラクターを処理してプレイリストを更新。

    Args:
        youtube:    認証済み YouTube API クライアント
        episode_id: "ep006" 形式
        video_id:   アップロードした本編動画の YouTube ID
        ep:         エピソード JSON の dict
    """
    # 2026-09-08修正（Fable監査対応）: 従来はここで予約公開中（scheduled_at未到来）の
    # 場合に即returnしており、character_playlists.json への記録自体が行われなかった。
    # /sc-upload は既定で予約公開（即時公開はオプション）のため、この早期returnが
    # ほぼ毎回発生し、ep051以降のキャラクター登場が2ヶ月半にわたり一切記録されていなかった
    # （Fable監査で発覚）。記録は常に行い、実際にYouTubeへ動画を追加するAPI呼び出しのみ
    # 未公開の場合は保留する（公開後は sc_sns_up.py の「プレイリスト動画補完チェック」が拾う）。
    published = _is_published(ep)
    if not published:
        scheduled = ep.get("scheduled_at", "未設定")
        print(f"  ⏳ {episode_id} は予約公開中（{scheduled}）— 記録のみ行い、YouTubeへの追加は公開後に補完される")

    # S19等の "teaser" シーンは次回予告であり、本編にそのキャラクターが
    # 登場しているわけではない。character_ref の集計対象から除外する
    # （本編シーンに同じキャラクターが別途登場していれば、そちらでカウントされる）
    chars = set()
    for scene in ep.get("scenes", []):
        if scene.get("type") == "teaser":
            continue
        char = scene.get("character_ref")
        if char:
            chars.add(CHAR_ALIASES.get(char, char))

    if not chars:
        print("  キャラクター登場なし（プレイリスト処理スキップ）")
        return

    data = _load_data()
    updated = False

    for char in sorted(chars):
        display_name = CHAR_DISPLAY_NAMES.get(
            char, char.replace("_", " ").title()
        )

        # 初期化
        if char not in data:
            data[char] = {
                "display_name": display_name,
                "playlist_id": None,
                "episodes": [],
            }

        char_data = data[char]

        # 同エピソードの重複登録を防ぐ
        if any(e["episode_id"] == episode_id for e in char_data["episodes"]):
            print(f"  {display_name}: {episode_id} は登録済み（スキップ）")
            continue

        # 今回のエピソードを追記
        char_data["episodes"].append(
            {"episode_id": episode_id, "video_id": video_id}
        )
        updated = True
        appearances = len(char_data["episodes"])

        # このキャラクターのYouTube API呼び出しで例外が起きても、
        # 記録済みのepisodes追記や他キャラクターの処理には影響させない。
        # 1件の不正なvideo_id（過去データの混入等）がループ全体を
        # 中断させ、character_playlists.json への保存自体を
        # 丸ごと失わせる事故を防ぐための隔離。
        try:
            if appearances == 1:
                print(f"  {display_name}: 初登場（記録のみ）")

            elif appearances == 2:
                # プレイリスト作成 → 出演済み全エピソードを追加（公開済みのみ）
                playlist_id = _create_playlist(youtube, display_name)
                char_data["playlist_id"] = playlist_id
                added = 0
                for entry in char_data["episodes"]:
                    if not entry["video_id"]:
                        print(f"     ⚠️  {entry['episode_id']}: video_id 未登録のためスキップ")
                        continue
                    ep_data = _load_episode_json(entry["episode_id"])
                    if ep_data and not _is_published(ep_data):
                        print(f"     ⏳ {entry['episode_id']}: 予約公開中のためスキップ")
                        continue
                    try:
                        _add_to_playlist(youtube, playlist_id, entry["video_id"])
                        added += 1
                    except Exception as e:
                        print(f"     ⚠️  {entry['episode_id']} ({entry['video_id']}): 追加失敗 — {e}")
                print(f"     ✓ {added}本を追加")

            else:
                # 既存プレイリストに追加
                playlist_id = char_data["playlist_id"]
                if playlist_id:
                    if published:
                        _add_to_playlist(youtube, playlist_id, video_id)
                        print(f"  {display_name}: プレイリストに追加 ({appearances}回目)")
                    else:
                        print(f"  {display_name}: 予約公開中のため追加を保留 ({appearances}回目、記録済み)")
                else:
                    # playlist_id が未登録（過去のアップロード漏れ）→ 今から作成してバックフィル
                    print(f"  {display_name}: playlist_id 未登録 → プレイリストを新規作成してバックフィル")
                    playlist_id = _create_playlist(youtube, display_name)
                    char_data["playlist_id"] = playlist_id
                    added = 0
                    for entry in char_data["episodes"]:
                        if not entry["video_id"]:
                            print(f"     ⚠️  {entry['episode_id']}: video_id 未登録のためスキップ")
                            continue
                        ep_data = _load_episode_json(entry["episode_id"])
                        if ep_data and not _is_published(ep_data):
                            print(f"     ⏳ {entry['episode_id']}: 予約公開中のためスキップ")
                            continue
                        try:
                            _add_to_playlist(youtube, playlist_id, entry["video_id"])
                            added += 1
                        except Exception as e:
                            print(f"     ⚠️  {entry['episode_id']} ({entry['video_id']}): 追加失敗 — {e}")
                    print(f"     ✓ {added}本を追加（バックフィル完了）")
        except Exception as e:
            print(f"  ⚠️  {display_name}: プレイリスト処理でエラー（{episode_id}の記録は保持） — {e}")
        finally:
            # 例外の有無にかかわらず、ここまでの追記を都度保存する。
            # 後続キャラクターや後続エピソードの処理が失敗しても、
            # 今回成功した分が失われないようにする。
            _save_data(data)

    if updated:
        print(f"  ✓ character_playlists.json 更新済み")


def cli():
    parser = argparse.ArgumentParser(
        description="キャラクタープレイリスト管理（単体実行用）"
    )
    parser.add_argument("--episode", required=True, help="エピソードID（例: ep006）")
    parser.add_argument("--video-id", required=True, help="YouTube 動画ID")
    args = parser.parse_args()
    from sc_unattended_guard import require_upload_permission
    require_upload_permission(args.episode, "YouTube の再生リスト操作")

    # 認証は sc_sns_up.py と同じ方法で取得
    from sc_sns_up import get_youtube_client
    ep_json = BASE_DIR / "episodes" / f"{args.episode}.json"
    if not ep_json.exists():
        print(f"❌ エピソードJSONが見つかりません: {ep_json}")
        sys.exit(1)
    ep = json.loads(ep_json.read_text(encoding="utf-8"))
    youtube = get_youtube_client()

    print(f"\n{'━'*60}")
    print(f"  {args.episode} — プレイリスト処理")
    print(f"{'━'*60}\n")
    update_playlists(youtube, args.episode, args.video_id, ep)
    print(f"\n{'━'*60}\n")


if __name__ == "__main__":
    cli()
