"""
sc_bgm_library.py — BGM ライブラリ管理ユーティリティ

使い方:
  # Freesound新規BGMをライブラリに追加
  python3 sc_bgm_library.py --add --episode ep012 --file <path> --stem BGM_candidate_01_xxx

  # ライブラリ既存BGMをエピソードに紐付け（bgm_source を episode JSON に記録）
  python3 sc_bgm_library.py --use-library --episode ep012 --stem BGM_library_01_ep003-BGM

  # 3曲構成（役割別）: --role intro|main|outro を付けると
  #   --add        → BGM/{ep}-BGM-{role}.mp3 として登録し bgm_sources[role] を設定
  #   --use-library → bgm_sources[role] にライブラリ曲のパスを設定
  python3 sc_bgm_library.py --add --episode ep064 --role intro --file <path> --stem intro_candidate_01_xxx
  python3 sc_bgm_library.py --use-library --episode ep064 --role main --stem main_library_01_ep003-BGM
"""

import argparse
import json
import re
import sys
from pathlib import Path

from sc_paths import GDRIVE_DIRNAME  # Drive の場所（アドレスを直書きしない）

BASE_DIR = Path(__file__).parent
LIBRARY_JSON = BASE_DIR / "bgm_library.json"
DRIVE_BASE = (
    Path.home()
    / "Library/CloudStorage"
    / GDRIVE_DIRNAME
    / "マイドライブ"
    / "samurai-chronicles"
)


def _load_library() -> list:
    if LIBRARY_JSON.exists():
        return json.loads(LIBRARY_JSON.read_text(encoding="utf-8"))
    return []


def _save_library(data: list):
    LIBRARY_JSON.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_ep(episode_id: str) -> tuple:
    """エピソードJSON を読み込んで (data, path) を返す。"""
    ep_json = BASE_DIR / "episodes" / f"{episode_id}.json"
    if not ep_json.exists():
        print(f"❌ エピソードJSONが見つかりません: {ep_json}")
        sys.exit(1)
    data = json.loads(ep_json.read_text(encoding="utf-8"))
    return data, ep_json


def _save_ep(ep_json: Path, data: dict):
    ep_json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _tags_from_stem(stem: str) -> list:
    """Freesound ファイル名のキーワードからタグを推測する。
    例: BGM_candidate_01_12345_epic-orchestral → ["epic", "orchestral"]
        main_candidate_01_12345_epic-orchestral → ["epic", "orchestral"]
    """
    # ファイル名から数字・アンダースコア・candidate プレフィックスを除去してキーワード抽出
    cleaned = re.sub(r'^(?:BGM|intro|main|outro)_candidate_\d+_\d+_', '', stem)
    words = re.split(r'[-_\s]+', cleaned.lower())
    known = {"orchestral", "epic", "dramatic", "cinematic", "heroic", "dark",
             "powerful", "tense", "triumphant", "strings", "brass", "choir",
             "taiko", "percussion", "medieval", "emotional"}
    return [w for w in words if w in known] or ["orchestral", "cinematic"]


def cmd_add(episode_id: str, bgm_file: Path, stem: str, role: str = None):
    """Freesound 新規BGMをライブラリに追加し、used_in を記録する。

    role 指定時（3曲構成）: BGM/{ep}-BGM-{role}.mp3 として保存し、
    episode JSON の bgm_sources[role] にパスを記録する。
    """
    library = _load_library()

    # BGM/フォルダに移動してDRIVE_BASE相対パスを記録
    bgm_folder = DRIVE_BASE / "BGM"
    bgm_folder.mkdir(exist_ok=True)
    suffix = f"-{role}" if role else ""
    dst = bgm_folder / f"{episode_id}-BGM{suffix}.mp3"
    import shutil
    shutil.move(str(bgm_file), str(dst))
    rel_path = f"BGM/{episode_id}-BGM{suffix}.mp3"
    print(f"  ✓ Drive BGM/ に移動: {dst.name}")

    # role 指定時は episode JSON の bgm_sources[role] を更新
    if role:
        ep_data, ep_json = _load_ep(episode_id)
        ep_data.setdefault("bgm_sources", {})[role] = rel_path
        _save_ep(ep_json, ep_data)
        print(f"  ✓ bgm_sources.{role} を設定: {rel_path}")

    # 重複チェック（同パスが既にある場合は used_in のみ更新）
    existing = next((e for e in library if e["path"] == rel_path), None)
    if existing:
        if episode_id not in existing["used_in"]:
            existing["used_in"].append(episode_id)
            _save_library(library)
        print(f"  ✓ ライブラリ更新（既存エントリに {episode_id} を追加）")
        return

    # 新規エントリ
    tags = _tags_from_stem(stem)
    entry = {
        "id": f"{episode_id}-BGM{suffix}",
        "path": rel_path,
        "duration": 0,  # 後で ffprobe で更新可
        "license": "CC0",  # credit.txt があれば CC BY に変更
        "credit": None,
        "tags": tags,
        "used_in": [episode_id],
    }

    # credit.txt が /tmp にあれば CC BY として登録
    credit_path = Path(f"/tmp/sc_bgm_credits/{stem}.credit.txt")
    if credit_path.exists():
        entry["license"] = "CC BY"
        entry["credit"] = credit_path.read_text(encoding="utf-8").strip()

    # Openverse 経由の曲は出典情報（origin）を記録する（sc_bgm_openverse.py が書く。重複回避の鍵＝出典＋出典側ID）
    origin_path = Path(f"/tmp/sc_bgm_credits/{stem}.origin.json")
    if origin_path.exists():
        try:
            entry["origin"] = json.loads(origin_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"  ⚠️ origin.json を読めません（origin 欄なしで登録）: {e}")

    library.append(entry)
    _save_library(library)
    print(f"  ✓ ライブラリに追加: {rel_path}  tags={tags}")


def cmd_use_library(episode_id: str, stem: str, role: str = None):
    """ライブラリ既存BGMをエピソードに紐付ける（episode JSON に記録）。

    stem 例: BGM_library_01_ep003-BGM / main_library_01_ep003-BGM
    → ライブラリから id="ep003-BGM" のエントリを探してパスを設定
    role 指定時は bgm_sources[role]、なしは従来どおり bgm_source に記録する。
    """
    library = _load_library()
    ep_data, ep_json = _load_ep(episode_id)

    # stem から元のライブラリ id を取得
    # "BGM_library_01_ep003-BGM" / "main_library_01_ep003-BGM" → "ep003-BGM"
    lib_id = re.sub(r'^(?:BGM|intro|main|outro)_library_\d+_', '', stem)
    entry = next((e for e in library if e["id"] == lib_id), None)

    if not entry:
        print(f"❌ ライブラリにエントリが見つかりません: id={lib_id}")
        sys.exit(1)

    # episode JSON に記録
    if role:
        ep_data.setdefault("bgm_sources", {})[role] = entry["path"]
        print(f"  ✓ bgm_sources.{role} を設定: {entry['path']}")
    else:
        ep_data["bgm_source"] = entry["path"]
    _save_ep(ep_json, ep_data)

    # ライブラリの used_in を更新
    if episode_id not in entry["used_in"]:
        entry["used_in"].append(episode_id)
        _save_library(library)

    # credit.txt を /tmp に用意（CC BY の場合、sc_inject_bgm_credit.py 用）
    if entry["license"] == "CC BY" and entry.get("credit"):
        credit_tmp = Path(f"/tmp/sc_bgm_credits/{stem}.credit.txt")
        credit_tmp.parent.mkdir(parents=True, exist_ok=True)
        credit_tmp.write_text(entry["credit"], encoding="utf-8")

    if not role:
        print(f"  ✓ bgm_source を設定: {entry['path']}")
    print(f"  ✓ ライブラリ used_in 更新: {entry['used_in']}")


def cli():
    parser = argparse.ArgumentParser(description="BGMライブラリ管理")
    parser.add_argument("--add", action="store_true", help="新規BGMをライブラリに追加")
    parser.add_argument("--use-library", action="store_true", help="ライブラリ曲をエピソードに紐付け")
    parser.add_argument("--episode", required=True)
    parser.add_argument("--file", help="BGMファイルパス（--add 時）")
    parser.add_argument("--stem", required=True, help="ファイル名（拡張子なし）")
    parser.add_argument("--role", choices=["intro", "main", "outro"],
                        help="3曲構成の役割（bgm_sources[role] に記録）")
    args = parser.parse_args()

    if args.add:
        if not args.file:
            parser.error("--add には --file が必要です")
        cmd_add(args.episode, Path(args.file), args.stem, role=args.role)
    elif args.use_library:
        cmd_use_library(args.episode, args.stem, role=args.role)
    else:
        parser.error("--add または --use-library を指定してください")


if __name__ == "__main__":
    cli()
