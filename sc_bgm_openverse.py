"""
sc_bgm_openverse.py — Openverse API による BGM 候補の補欠検索（2026-12-16〜、指示 2026-12-16-003）

位置づけ: Freesound（freesound_download.py）が1番手。これは「Freesound が0件・不合格のとき」の補欠。
共有の freesound_download.py（lamp-whisper と共用）には手を入れず、SC 側だけの別スクリプトにしている。

方針（マーカス案・フェイルクローズ）:
- 対象 source は wikimedia_audio のみ。Jamendo は当面除外（--source で変えられるが既定は固定）。
- ライセンスは CC0 / CC BY のみ（NC・ND・SA は除外）。
- Openverse の値は「出典元の申告の転記」なので、採用候補ごとに Wikimedia Commons の曲ページ
  （MediaWiki API の imageinfo/extmetadata）でライセンス種別・バージョン・作者名・ファイルURLを突き合わせる。
  突き合わせできない・食い違う曲は不採用（保存もしない）。
- 長さの下限は既定 60 秒（sc_video_gen.py は BGM を aloop で繰り返すので、短すぎるとループ継ぎ目が頻発する）。
- ogg/flac 等は ffmpeg で mp3（192kbps・最大 300 秒）に変換する。以後は Freesound 候補と同じ扱い。
- 音声QA（sc_bgm_qa.py）は別途必須。このスクリプトでは実行しない（STEP 3C の手順で --dir 指定で実行）。
- credit は API の値（出典名・曲ページURL・ライセンスバージョン）から書く。「CC BY 4.0 固定」にしない。
- 重複回避の鍵は「出典＋出典側ID」（例 wikimedia_audio:3041189）。bgm_library.json の origin 欄で持つ。

使い方:
  python3 sc_bgm_openverse.py --query "orchestral epic" --role main --slot 2 \\
      --out ~/Desktop/SC/BGM --library bgm_library.json
  python3 sc_bgm_openverse.py --query "..." --role intro --slot 1 --dry-run   # 検索と突き合わせだけ（保存しない）

終了コード: 0=候補を1曲保存 / 3=0件（Freesound同様、再試行せずライブラリのみで進める）/ 1=エラー

出力:
  {out}/{role}_candidate_{NN}_{pageid}_{slug}.mp3
  /tmp/sc_bgm_credits/{stem}.credit.txt   （CC BY のときのみ。CC0 は作らない）
  /tmp/sc_bgm_credits/{stem}.origin.json  （sc_bgm_library.py --add が origin 欄としてライブラリに記録）
  {out}/openverse_check.json              （突き合わせ記録。確認日・出典URL。制作確認書に転記する）
"""

import argparse
import html
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

BASE_DIR = Path(__file__).parent
OPENVERSE_API = "https://api.openverse.org/v1/audio/"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
UA = "SamuraiChronicles-BGM/1.0 (https://samurai-chronicles.com)"   # Wikimedia の User-Agent ポリシー（連絡先は公式サイト。個人のアドレスは送らない。2026-12-21 ユーザー決定）

ALLOWED_SOURCES = {"wikimedia_audio"}          # Jamendo は当面除外
ALLOWED_LICENSES = {"cc0", "by"}               # NC・ND・SA は除外（pdm 等も対象外）
MIN_SECONDS = 60
MAX_CONVERT_SECONDS = 300
EXCLUDE_TITLE_WORDS = ("voice", "speech", "pronunciation", "narration", "dialogue", "whisper", "cast",
                       "interview", "lecture", "reading", "spoken", "song", "vocal", "sing")
# 実際に採用できるのは原則として「ライセンス表記のある音楽」のみ。pronunciation 等のカテゴリは除外。
EXCLUDE_CATEGORIES = {"pronunciation", "sound_effect"}


def _get_json(url: str, params: dict) -> dict:
    full = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(full, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    return s[:40] or "track"


def _pageid(landing_url: str):
    m = re.search(r"curid=(\d+)", landing_url or "")
    return m.group(1) if m else None


def load_seen_keys(library_path: Path) -> set:
    """bgm_library.json の origin 欄から「出典:出典側ID」の既出キーを集める。"""
    keys = set()
    try:
        for e in json.loads(library_path.read_text(encoding="utf-8")):
            o = e.get("origin")
            if o and o.get("source") and o.get("source_id"):
                keys.add(f"{o['source']}:{o['source_id']}")
    except Exception:
        pass
    return keys


def search(query: str, page_size: int = 20) -> list:
    data = _get_json(OPENVERSE_API, {
        "q": query,
        "source": ",".join(sorted(ALLOWED_SOURCES)),
        "license": ",".join(sorted(ALLOWED_LICENSES)),
        "page_size": page_size,
        "format": "json",
    })
    return data.get("results", [])


def prefilter(item: dict, seen: set):
    """API の値だけで落とせるものを落とす。理由（落とすとき）または None を返す。"""
    if item.get("source") not in ALLOWED_SOURCES:
        return f"source={item.get('source')} は対象外"
    if item.get("license") not in ALLOWED_LICENSES:
        return f"license={item.get('license')} は対象外"
    if not item.get("license_version") and item.get("license") != "cc0":
        return "ライセンスバージョン不明"
    pid = _pageid(item.get("foreign_landing_url"))
    if not pid:
        return "曲ページ（foreign_landing_url の curid）を特定できない"
    if f"{item['source']}:{pid}" in seen:
        return "既出（重複）"
    dur = (item.get("duration") or 0) / 1000.0     # Openverse の duration はミリ秒
    if dur < MIN_SECONDS:
        return f"短い（{dur:.0f}秒 < {MIN_SECONDS}秒）"
    if item.get("category") in EXCLUDE_CATEGORIES:
        return f"category={item.get('category')}"
    title = (item.get("title") or "").lower()
    if any(w in title for w in EXCLUDE_TITLE_WORDS):
        return "タイトルに声・歌を示す語"
    return None


def verify_on_commons(item: dict):
    """Commons の曲ページで突き合わせる。(ok, info_or_reason) を返す。確認できなければ ok=False（フェイルクローズ）。"""
    pid = _pageid(item["foreign_landing_url"])
    try:
        data = _get_json(COMMONS_API, {
            "action": "query", "pageids": pid, "prop": "imageinfo",
            "iiprop": "url|extmetadata|mime", "format": "json", "formatversion": 2,
        })
        page = data["query"]["pages"][0]
        ii = page["imageinfo"][0]
        meta = ii["extmetadata"]
    except Exception as e:
        return False, f"Commons 曲ページを取得できない: {e}"

    short = (meta.get("LicenseShortName", {}).get("value") or "").strip()
    artist = html.unescape(re.sub(r"<[^>]+>", "", meta.get("Artist", {}).get("value") or "")).strip()
    commons_url = ii.get("descriptionurl") or f"https://commons.wikimedia.org/?curid={pid}"
    mime = ii.get("mime", "")

    if not mime.startswith(("audio/", "application/ogg")):
        return False, f"Commons 上の mime が音声でない: {mime}"
    # ファイルURLの一致（別ファイルを指していないか）
    # Commons は url の末尾に計測用の ?utm_… を付けて返す（2026-12-28 に確認）ので、クエリを除いて比べる
    if ii.get("url") and item.get("url") and ii["url"].split("?")[0] != item["url"].split("?")[0]:
        return False, "Commons のファイルURLと Openverse の url が一致しない"

    # ライセンス種別・バージョンの一致
    lic, ver = item["license"], item.get("license_version")
    if lic == "cc0":
        ok = bool(re.fullmatch(r"CC0.*|CC Zero.*", short, re.I))
        label = "CC0"
    else:
        m = re.fullmatch(r"CC[ -]BY[ -](\d\.\d)", short, re.I)    # SA・NC・ND 付きはここで落ちる
        ok = bool(m) and m.group(1) == ver
        label = f"CC BY {ver}"
    if not ok:
        return False, f"ライセンス不一致/対象外: Openverse={label} / Commons={short!r}"
    # 作者名（CC BY は必須。空なら表記義務を果たせないので不採用）
    if lic == "by":
        if not artist:
            return False, "Commons に作者名がない"
        ov_creator = (item.get("creator") or "").strip().lower()
        if ov_creator and ov_creator not in artist.lower() and artist.lower() not in ov_creator:
            return False, f"作者名不一致: Openverse={item.get('creator')!r} / Commons={artist!r}"
    return True, {
        "commons_url": commons_url,
        "license_label": label,
        "license_short_commons": short,
        "artist": artist or (item.get("creator") or ""),
        "checked_on": date.today().isoformat(),
        "page_id": pid,
    }


def _download(url: str, dst: Path):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=180) as r:
        dst.write_bytes(r.read())


def _duration(path: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def build_credit(item: dict, info: dict) -> str:
    """出典別 credit。出典名・曲ページURL・ライセンスバージョンを API/Commons の値から書く。"""
    title = (item.get("title") or "").strip()
    return (f"🎵 Music: {title} by {info['artist']} "
            f"(Wikimedia Commons: {info['commons_url']}) — {info['license_label']}")


def main():
    ap = argparse.ArgumentParser(description="Openverse（Wikimedia Commons）BGM候補の補欠検索")
    ap.add_argument("--query", required=True, help="検索語（2〜3語、orchestral/epic/cinematic のいずれかを含める）")
    ap.add_argument("--role", required=True, choices=["intro", "main", "outro"])
    ap.add_argument("--slot", required=True, type=int, help="スロット番号（Freesound と衝突しない番号。例: 4〜6）")
    ap.add_argument("--out", default=str(Path.home() / "Desktop/SC/BGM"))
    ap.add_argument("--library", default=str(BASE_DIR / "bgm_library.json"))
    ap.add_argument("--dry-run", action="store_true", help="検索と突き合わせだけ行い、保存しない")
    ap.add_argument("--max-verify", type=int, default=8, help="Commons 突き合わせを試す件数の上限")
    args = ap.parse_args()

    if not re.search(r"orchestral|epic|cinematic", args.query, re.I):
        print("❌ クエリに orchestral / epic / cinematic のいずれかを含めてください（STEP 3C のクエリ規則）")
        sys.exit(1)

    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    seen = load_seen_keys(Path(args.library))
    try:
        results = search(args.query)
    except Exception as e:
        print(f"❌ Openverse 検索に失敗: {e}")
        sys.exit(1)
    print(f"Openverse: {len(results)}件ヒット（source={sorted(ALLOWED_SOURCES)}, license={sorted(ALLOWED_LICENSES)}）")

    verified = 0
    for item in results:
        title = item.get("title")
        reason = prefilter(item, seen)
        if reason:
            print(f"  ✗ {title!r}: {reason}")
            continue
        if verified >= args.max_verify:
            break
        verified += 1
        ok, info = verify_on_commons(item)
        if not ok:
            print(f"  ✗ {title!r}: 突き合わせ不合格 — {info}")
            continue

        pid = info["page_id"]
        stem = f"{args.role}_candidate_{args.slot:02d}_{pid}_{_slug(title)}"
        print(f"  ✓ 突き合わせ合格: {title!r} / {info['artist']} / {info['license_label']} / {info['commons_url']}")
        if args.dry_run:
            print("  （--dry-run のため保存しません）")
            sys.exit(0)

        raw = out / f".{stem}.{item.get('filetype') or 'bin'}"
        mp3 = out / f"{stem}.mp3"
        try:
            _download(item["url"], raw)
            r = subprocess.run(["ffmpeg", "-y", "-i", str(raw), "-vn", "-t", str(MAX_CONVERT_SECONDS),
                                "-c:a", "libmp3lame", "-b:a", "192k", str(mp3)], capture_output=True)
            raw.unlink(missing_ok=True)
            if r.returncode != 0 or not mp3.exists():
                print("    ✗ mp3 変換に失敗 → 次の候補へ")
                mp3.unlink(missing_ok=True)
                continue
        except Exception as e:
            raw.unlink(missing_ok=True)
            print(f"    ✗ ダウンロード失敗: {e} → 次の候補へ")
            continue
        dur = _duration(mp3)
        if dur < MIN_SECONDS:
            print(f"    ✗ 変換後の長さが短い（{dur:.0f}秒）→ 次の候補へ")
            mp3.unlink(missing_ok=True)
            continue

        credits = Path("/tmp/sc_bgm_credits")
        credits.mkdir(parents=True, exist_ok=True)
        if item["license"] == "by":
            (credits / f"{stem}.credit.txt").write_text(build_credit(item, info), encoding="utf-8")
        origin = {"source": item["source"], "source_id": pid, "source_url": info["commons_url"],
                  "license_version": info["license_label"], "checked_on": info["checked_on"]}
        (credits / f"{stem}.origin.json").write_text(json.dumps(origin, ensure_ascii=False), encoding="utf-8")

        log_path = out / "openverse_check.json"
        try:
            log = json.loads(log_path.read_text(encoding="utf-8"))
        except Exception:
            log = []
        log.append({"file": mp3.name, "title": title, "creator": info["artist"], **origin,
                    "commons_license_text": info["license_short_commons"], "duration_sec": round(dur)})
        log_path.write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")

        print(f"  ✓ 保存: {mp3}（{dur:.0f}秒）")
        print("    次: python3 sc_bgm_qa.py --dir <BGMフォルダ> で音声QA（必須）。出典URL・確認日は openverse_check.json → 制作確認書へ")
        sys.exit(0)

    print("0件（採用できる候補なし）。Openverse は再試行せず、ライブラリの候補だけで進める。")
    sys.exit(3)


if __name__ == "__main__":
    main()
