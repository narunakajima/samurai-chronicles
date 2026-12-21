#!/usr/bin/env python3
"""
sc_scene_review.py — 動画生成前のシーン確認ページ生成

STEP 5A（TTS）/ 5B（画像）完了後、STEP 6（動画生成）に進む前に、
「ナレーション（英語音声）と画像が対応しているか」を人間が実際に聴きながら
確認するためのローカルHTMLページを生成する。各シーンごとに画像・ナレーション
再生プレーヤー・日本語訳（制作確認書から抽出）を並べて表示する。

Gemini等による自動判定ではなく、動画生成前の人間によるオーディオ・ビジュアル
突き合わせ確認を目的とする（動画生成は素材によっては数十分かかるため、
生成前にこの確認を済ませることで手戻りを防ぐ）。

画像・BGMは相対パス参照、ナレーション音声（Google Drive配下）はbase64埋め込み
というハイブリッド方式（2026-08-29〜）。以前は全てbase64埋め込みだったが、
画像を再生成してもHTML内の古いデータが残ったまま反映されない問題が実際に
発生したため、同じディレクトリツリー内で完結する画像・BGMは相対パスに戻した
（kl_review_gen.py と同じ考え方）。

使い方:
  python3 sc_scene_review.py --episode ep088

出力: ~/Desktop/SC/ep088_review.html
"""
import argparse
import base64
import json
import os
import re
import sys
from pathlib import Path

from google import genai

from sc_paths import GDRIVE_DIRNAME  # Drive の場所（アドレスを直書きしない）

BASE_DIR = Path(__file__).parent

TRANSLATE_API_KEY = os.environ.get("GEMINI_API_KEY_SC") or os.environ.get("GEMINI_API_KEY", "")
import sc_gemini_model as gm  # モデル名は sc_gemini_model.py に集約（2026-11-09-025）


def translate_to_japanese(text: str) -> str:
    """shorts_narration等、制作確認書に訳文が存在しないフィールド用の簡易JA翻訳。
    BBC/Netflixドキュメンタリーのトレイラー風トーンを保った自然な日本語にする。
    失敗時は空文字を返す（呼び出し側でEN文のみのフォールバック表示にする）。"""
    if not text or not TRANSLATE_API_KEY:
        return ""
    try:
        client = genai.Client(api_key=TRANSLATE_API_KEY)
        prompt = (
            "Translate the following English movie-trailer-style narration for a Japanese "
            "history documentary YouTube channel into natural, punchy Japanese. "
            "Keep the same short, dramatic trailer tone (not a literal word-for-word translation). "
            "Respond with ONLY the Japanese translation, no quotes, no explanation.\n\n"
            f"{text}"
        )
        response = gm.generate_content(client, prompt)
        return (response.text or "").strip()
    except Exception as e:
        print(f"⚠️  日本語訳の生成に失敗しました: {e}", file=sys.stderr)
        return ""
DESKTOP_SC = Path.home() / "Desktop" / "SC"
DRIVE_BASE = (
    Path.home()
    / "Library/CloudStorage"
    / GDRIVE_DIRNAME
    / "マイドライブ"
    / "samurai-chronicles"
)

SCENE_BLOCK_RE = re.compile(
    r"▶ S(\d+)\s+\[(\w+)\].*?\n+"
    r"\s*【EN】[^\n]*\n(?P<en>.*?)\n+"
    r"\s*【JA】[^\n]*\n(?P<ja>.*?)\n+"
    r"-{5,}",
    re.DOTALL,
)

OVERALL_REVIEW_RE = re.compile(
    r"【総評】\s*\n(?P<body>.*?)\n+={5,}",
    re.DOTALL,
)


def compute_scene_bgm_roles(scenes: list) -> list:
    """各シーンに intro/main/outro のどのBGM役割が対応するかを、
    sc_video_gen.py の compute_bgm_segments と同じロジックで判定する。

    境界1 = 最初の rising_action/climax シーン（序盤→中盤）
    境界2 = 最後の climax シーンの次（中盤→終盤）
    """
    types = [s.get("type", "") for s in scenes]
    n = len(scenes)

    b1_idx = next((i for i, t in enumerate(types) if t in ("rising_action", "climax")), n // 3)
    climax_idxs = [i for i, t in enumerate(types) if t == "climax"]
    b2_idx = (climax_idxs[-1] + 1) if climax_idxs else (n * 2 // 3)
    if b2_idx <= b1_idx or b2_idx >= n:
        b2_idx = min(max(b1_idx + 1, n * 2 // 3), n - 1)

    roles = []
    for i in range(n):
        if i < b1_idx:
            roles.append("intro")
        elif i < b2_idx:
            roles.append("main")
        else:
            roles.append("outro")
    return roles


def find_bgm_files(episode_id: str, ep_data: dict) -> dict:
    """役割ごとのBGM候補ファイルを探す。
    STEP4完了前（Desktop/SC/BGM/に選定3曲が残っている段階）を優先し、
    見つからなければ episode JSON の bgm_sources（STEP4後）→ 命名規則の順にフォールバックする。"""
    result = {}
    bgm_dir = DESKTOP_SC / "BGM"
    bgm_sources = ep_data.get("bgm_sources") or {}
    for role in ("intro", "main", "outro"):
        matches = sorted(bgm_dir.glob(f"{role}_*.mp3")) if bgm_dir.exists() else []
        if matches:
            result[role] = matches[0]
            continue
        src = bgm_sources.get(role)
        if src:
            candidate = DRIVE_BASE / src
            if candidate.exists():
                result[role] = candidate
                continue
        drive_match = sorted((DRIVE_BASE / "BGM").glob(f"{episode_id}-BGM-{role}.mp3")) \
            if (DRIVE_BASE / "BGM").exists() else []
        if drive_match:
            result[role] = drive_match[0]
    return result


def parse_review_doc(review_path: Path) -> dict:
    """制作確認書からシーンごとのEN/JAナレーションを抽出する。"""
    text = review_path.read_text(encoding="utf-8")
    result = {}
    for m in SCENE_BLOCK_RE.finditer(text):
        scene_id = int(m.group(1))
        en = m.group("en").strip()
        ja = m.group("ja").strip()
        result[scene_id] = {"en": en, "ja": ja}
    return result


def parse_overall_review(review_path: Path) -> str:
    """制作確認書の【総評】セクションを抽出する。"""
    text = review_path.read_text(encoding="utf-8")
    m = OVERALL_REVIEW_RE.search(text)
    return m.group("body").strip() if m else ""


def html_escape(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def sniff_image_mime(data: bytes) -> str:
    """sc_image_gen.py の出力は拡張子が .png でも実体がJPEGのことがあるため、
    ファイル先頭バイトから実際の画像形式を判定する（拡張子は信用しない）。"""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "image/png"  # フォールバック


def data_uri(path: Path, mime: str = None) -> str:
    """ローカルファイルをbase64データURIに変換する。
    file:// 参照はブラウザのローカルファイルアクセス制限（特にSafari）で
    読み込めないことがあるため、ナレーション音声（Google Drive配下＝HTMLと別ツリー）
    はこの埋め込み方式を維持する。"""
    data = path.read_bytes()
    if mime is None:
        mime = sniff_image_mime(data)
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def rel_path(path: Path, base: Path = DESKTOP_SC) -> str:
    """HTML（base直下）から見た相対パスを返す。base配下になければBGM/にコピーしてから
    相対パス化する（kl_review_gen.pyの_bgm_rel_pathと同じ発想。STEP4後にBGMが
    Google Drive側に移動済みのケースへのフォールバック）。
    画像・BGMは相対パス参照にすることで、再生成のたびにHTML全体（数百MB規模）を
    書き直さなくても最新のファイルがそのまま反映される（base64埋め込みだと、
    元画像だけ差し替えてもHTML内の古いデータが残り、しかもブラウザのfile://
    キャッシュも重なって「直っていないように見える」問題が実際に発生した）。"""
    try:
        return str(path.relative_to(base))
    except ValueError:
        dst_dir = base / "BGM"
        dst_dir.mkdir(exist_ok=True)
        dst = dst_dir / path.name
        if not dst.exists() or dst.stat().st_mtime < path.stat().st_mtime:
            import shutil
            shutil.copyfile(path, dst)
        return str(dst.relative_to(base))


def _play_button(src: str, label: str, button_text: str) -> str:
    return (
        f'<button type="button" class="media-play" '
        f'data-src="{html_escape(src)}" data-label="{html_escape(label)}">'
        f'{html_escape(button_text)}</button>'
    )


def build_shorts_html(episode_id: str, ep: dict, narrations: dict,
                       images_dir_shorts: Path, audio_dir: Path) -> str:
    """Shorts確認セクション（S00_face + ハイライト画像列 + shorts_narration再生）を組み立てる。
    sc_video_gen.py の gen_video() 内 Shorts クリップ生成ロジックと同じ並び順
    （S00_face → シーンID昇順）で、images_shorts/ に実在するファイルをそのまま列挙する。

    ⚠️ 画像タイルには本編シーンの日本語訳(narrations)を絶対に付けない。Shorts音声は
    shorts_narration（本編とは別の短いトレイラー文）が流れるため、本編シーンの訳文を
    タイルに載せると「聞こえている内容と違う訳」が表示されてしまう（2026-09-07に発覚した不具合）。
    日本語訳はshorts_narration全体を1箇所にまとめて表示する。"""
    if not images_dir_shorts.exists():
        return ""

    hook_lines = ep.get("shorts_hook_lines") or []
    shorts_narration = ep.get("shorts_narration", "")
    shorts_narration_ja = translate_to_japanese(shorts_narration) if shorts_narration else ""

    face_path = images_dir_shorts / "S00_face.png"
    scene_pngs = sorted(
        (p for p in images_dir_shorts.glob("S[0-9][0-9].png")),
        key=lambda p: int(p.stem[1:]),
    )

    if not face_path.exists() and not scene_pngs:
        return ""

    audio_path = audio_dir / "S00_shorts.wav"
    narration_button = (
        _play_button(data_uri(audio_path, "audio/wav"), "Shorts ナレーション", "▶ Shorts ナレーション再生")
        if audio_path.exists()
        else '<span class="missing-inline">S00_shorts.wav が見つかりません</span>'
    )

    hook_html = ""
    if hook_lines:
        hook_html = '<div class="shorts-hook">' + "".join(
            f'<div class="hook-line">{html_escape(line)}</div>' for line in hook_lines
        ) + "</div>"

    tiles = []
    if face_path.exists():
        tiles.append(f"""
        <div class="shorts-tile">
          <img src="{html_escape(rel_path(face_path))}" alt="S00_face">
          <div class="shorts-tile-label">S00 顔アップ（冒頭）</div>
        </div>""")
    for p in scene_pngs:
        sid = int(p.stem[1:])
        tiles.append(f"""
        <div class="shorts-tile">
          <img src="{html_escape(rel_path(p))}" alt="{html_escape(p.stem)}">
          <div class="shorts-tile-label">S{sid:02d}</div>
        </div>""")

    narration_text = ""
    if shorts_narration:
        narration_text = f'<p class="en">{html_escape(shorts_narration)}</p>'
        if shorts_narration_ja:
            narration_text += f'<p class="ja">{html_escape(shorts_narration_ja)}</p>'

    return f"""
    <section class="shorts-section">
      <h2>Shorts 確認</h2>
      {hook_html}
      <div class="play-row">{narration_button}</div>
      {narration_text}
      <div class="shorts-strip">{"".join(tiles)}</div>
    </section>
    """


def build_thumbnail_html(thumbnail_path: Path) -> str:
    """サムネイル確認セクション。~/Desktop/SC/ep{NNN}_thumbnail.png をそのまま表示する。"""
    if not thumbnail_path.exists():
        return ""
    return f"""
    <section class="thumbnail-section">
      <h2>サムネイル確認</h2>
      <img class="thumbnail-img" src="{html_escape(rel_path(thumbnail_path))}" alt="thumbnail">
    </section>
    """


def build_html(episode_id: str, scenes: list, narrations: dict, images_dir: Path,
               audio_dir: Path, bgm_files: dict, overall_review: str = "",
               shorts_block: str = "", thumbnail_block: str = "") -> str:
    # BGMは相対パス参照（画像と同じ理由。data_uri化しない）。
    bgm_uris = {role: rel_path(path) for role, path in bgm_files.items()}
    bgm_role_label = {"intro": "序盤", "main": "中盤", "outro": "終盤"}

    scene_roles = compute_scene_bgm_roles(scenes)

    rows = []
    for scene, role in zip(scenes, scene_roles):
        sid = scene["scene_id"]
        stype = scene.get("type", "")
        cref = scene.get("character_ref") or "—"
        img_path = images_dir / f"S{sid:02d}.png"
        audio_path = audio_dir / f"S{sid:02d}.wav"
        narr = narrations.get(sid, {"en": scene.get("narration", ""), "ja": "（制作確認書に訳文が見つかりません）"})

        img_tag = (
            f'<img src="{html_escape(rel_path(img_path))}" alt="S{sid:02d}">'
            if img_path.exists()
            else '<div class="missing">画像が見つかりません</div>'
        )
        narration_button = (
            _play_button(data_uri(audio_path, "audio/wav"), f"S{sid:02d} ナレーション", "▶ ナレーション再生")
            if audio_path.exists()
            else '<span class="missing-inline">音声が見つかりません</span>'
        )
        if role in bgm_uris:
            bgm_button = _play_button(bgm_uris[role], f"BGM:{bgm_role_label[role]}", f"▶ {bgm_role_label[role]}BGM再生")
        else:
            bgm_button = f'<span class="missing-inline">{bgm_role_label[role]}BGMが見つかりません</span>'
        play_row = f'<div class="play-row">{narration_button}{bgm_button}</div>'

        rows.append(f"""
        <section class="scene">
          <h2>S{sid:02d} <span class="type">[{html_escape(stype)}]</span>
              <span class="cref">キャラクター: {html_escape(cref)}</span>
              <span class="bgm-role">BGM役割: {bgm_role_label[role]}</span></h2>
          <div class="scene-body">
            <div class="scene-image">{img_tag}</div>
            <div class="scene-text">
              {play_row}
              <p class="en">{html_escape(narr['en'])}</p>
              <p class="ja">{html_escape(narr['ja'])}</p>
            </div>
          </div>
        </section>
        """)

    if overall_review:
        overall_block = f"""
<section class="overall">
  <h2>総評（制作確認書より）</h2>
  <p class="overall-body">{html_escape(overall_review).replace(chr(10), '<br>')}</p>
</section>
"""
    else:
        overall_block = ""

    return f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<title>{episode_id} シーン確認</title>
<style>
  body {{ font-family: -apple-system, "Hiragino Sans", sans-serif; background: #1c1c1e; color: #eee;
          max-width: 900px; margin: 0 auto; padding: 24px 24px 84px; }}
  h1 {{ font-size: 20px; }}
  .scene {{ border-bottom: 1px solid #444; padding: 20px 0; }}
  .scene h2 {{ font-size: 16px; margin: 0 0 12px; }}
  .type {{ color: #8ab4f8; font-weight: normal; margin-left: 8px; }}
  .cref {{ color: #999; font-weight: normal; margin-left: 12px; font-size: 13px; }}
  .scene-body {{ display: flex; flex-direction: column; gap: 16px; }}
  .scene-image img {{ max-width: 640px; width: 100%; border-radius: 6px; display: block; }}
  .scene-text {{ flex: 1; }}
  .en {{ color: #aaa; font-size: 13px; line-height: 1.5; }}
  .ja {{ color: #fff; font-size: 15px; line-height: 1.7; margin-top: 8px; }}
  .missing {{ color: #e66; font-size: 13px; padding: 40px 0; text-align: center; border: 1px dashed #644; }}
  .bgm-role {{ color: #f4b942; font-weight: normal; margin-left: 12px; font-size: 13px; }}
  .play-row {{ display: flex; gap: 8px; align-items: center; margin-bottom: 12px; flex-wrap: wrap; }}
  .media-play {{
    font-size: 13px; padding: 4px 10px; border-radius: 6px; border: 1px solid #555;
    background: #333; color: #eee; cursor: pointer;
  }}
  .media-play.playing {{ background: #2f5d8a; border-color: #2f5d8a; }}
  .media-play:hover {{ background: #444; }}
  .missing-inline {{ color: #e66; font-size: 12px; }}
  .overall {{ background: #262629; border: 1px solid #444; border-radius: 8px; padding: 16px 20px; margin-bottom: 8px; }}
  .overall h2 {{ font-size: 15px; margin: 0 0 10px; color: #f4b942; }}
  .overall-body {{ font-size: 14px; line-height: 1.8; color: #ddd; margin: 0; }}
  .thumbnail-section, .shorts-section {{ background: #262629; border: 1px solid #444; border-radius: 8px; padding: 16px 20px; margin-bottom: 20px; }}
  .thumbnail-section h2, .shorts-section h2 {{ font-size: 15px; margin: 0 0 12px; color: #f4b942; }}
  .thumbnail-img {{ max-width: 640px; width: 100%; border-radius: 6px; display: block; }}
  .shorts-hook {{ margin-bottom: 12px; }}
  .hook-line {{ color: #fff; font-weight: bold; font-size: 15px; line-height: 1.4; }}
  .shorts-strip {{ display: flex; gap: 14px; overflow-x: auto; padding-bottom: 8px; margin-top: 12px; }}
  .shorts-tile {{ flex: 0 0 auto; width: 320px; }}
  .shorts-tile img {{ width: 320px; border-radius: 6px; display: block; }}
  .shorts-tile-label {{ color: #8ab4f8; font-size: 12px; margin-top: 4px; }}
  #media-player-bar {{
    position: fixed; left: 0; right: 0; bottom: 0; z-index: 10;
    display: flex; align-items: center; gap: 12px;
    background: #111; border-top: 1px solid #444;
    padding: 10px 16px;
  }}
  #media-player-label {{ font-size: 12px; color: #999; white-space: nowrap; flex-shrink: 0; }}
  #media-player {{ flex: 1; width: 100%; }}
</style>
</head>
<body>
<h1>{episode_id} — シーン確認（画像 × ナレーション × BGM × 日本語訳）</h1>
<p style="color:#999;font-size:13px;">動画生成前の突き合わせ確認用。ナレーション音声・そのシーンのBGMを聴きながら、画像内容と日本語訳が対応しているか確認してください。</p>
{thumbnail_block}
{shorts_block}
{overall_block}
{"".join(rows)}
<div id="media-player-bar">
  <span id="media-player-label">未選択</span>
  <audio id="media-player" controls preload="none"></audio>
</div>
<script>
  // ナレーション・BGMどちらの再生ボタンも、ページ下部に固定した単一のaudio要素
  // （ネイティブcontrols＝シークバー付き）を共有する（トグル式）。別のボタンで
  // 再生を押すと自動的に切り替わる（同時に複数音源が鳴らないように）。同じ
  // ボタンをもう一度押すと停止する。kagaku-lifeのkl_review_gen.pyと同じ方式。
  const player = document.getElementById('media-player');
  const playerLabel = document.getElementById('media-player-label');
  const playButtons = document.querySelectorAll('.media-play');
  function clearPlayingState() {{
    playButtons.forEach(b => {{ b.classList.remove('playing'); b.textContent = b.dataset.idleText; }});
  }}
  playButtons.forEach(btn => {{
    btn.dataset.idleText = btn.textContent;
    btn.addEventListener('click', () => {{
      const src = btn.getAttribute('data-src');
      if (btn.classList.contains('playing')) {{
        player.pause();
        clearPlayingState();
        return;
      }}
      clearPlayingState();
      player.src = src;
      player.currentTime = 0;
      player.play();
      btn.classList.add('playing');
      btn.textContent = '⏸ 停止';
      playerLabel.textContent = btn.getAttribute('data-label') || '';
    }});
  }});
  player.addEventListener('ended', clearPlayingState);
</script>
</body>
</html>
"""


def main():
    parser = argparse.ArgumentParser(description="動画生成前のシーン確認ページ（画像+ナレーション再生+日本語訳）を生成")
    parser.add_argument("--episode", required=True, help="エピソードID（例: ep088）")
    args = parser.parse_args()
    episode_id = args.episode

    ep_json = BASE_DIR / "episodes" / f"{episode_id}.json"
    if not ep_json.exists():
        print(f"❌ エピソードJSONが見つかりません: {ep_json}", file=sys.stderr)
        sys.exit(1)
    with open(ep_json, encoding="utf-8") as f:
        ep = json.load(f)

    review_path = DESKTOP_SC / f"{episode_id}_制作確認書.txt"
    narrations = {}
    overall_review = ""
    if review_path.exists():
        narrations = parse_review_doc(review_path)
        overall_review = parse_overall_review(review_path)
        if not overall_review:
            print(f"⚠️  制作確認書に【総評】が見つかりませんでした（{review_path}）", file=sys.stderr)
    else:
        print(f"⚠️  制作確認書が見つかりません（{review_path}）。日本語訳なしで生成します。", file=sys.stderr)

    images_dir = DESKTOP_SC / episode_id / "images"
    images_dir_shorts = DESKTOP_SC / episode_id / "images_shorts"
    audio_dir = DRIVE_BASE / episode_id / "audio"
    thumbnail_path = DESKTOP_SC / f"{episode_id}_thumbnail.png"

    bgm_files = find_bgm_files(episode_id, ep)
    missing_roles = [r for r in ("intro", "main", "outro") if r not in bgm_files]
    if missing_roles:
        print(f"⚠️  BGMが見つかりません: {', '.join(missing_roles)}", file=sys.stderr)

    thumbnail_block = build_thumbnail_html(thumbnail_path)
    if not thumbnail_block:
        print(f"⚠️  サムネイルが見つかりません（{thumbnail_path}）", file=sys.stderr)

    shorts_block = build_shorts_html(episode_id, ep, narrations, images_dir_shorts, audio_dir)
    if not shorts_block:
        print(f"⚠️  Shorts画像が見つかりません（{images_dir_shorts}）", file=sys.stderr)

    html = build_html(episode_id, ep["scenes"], narrations, images_dir, audio_dir, bgm_files,
                       overall_review, shorts_block=shorts_block, thumbnail_block=thumbnail_block)

    out_path = DESKTOP_SC / f"{episode_id}_review.html"
    out_path.write_text(html, encoding="utf-8")

    print(f"\n{'━'*60}")
    print(f"  {episode_id} — シーン確認ページを生成しました")
    print(f"  {out_path}")
    print(f"  ブラウザで開いて確認してください（Finderで開く操作は自動実行しません）")
    print(f"{'━'*60}\n")


if __name__ == "__main__":
    main()
