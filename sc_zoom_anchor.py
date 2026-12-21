#!/usr/bin/env python3
"""
sc_zoom_anchor.py — シーン画像の主被写体重心をGemini Visionで判定し、
episode JSONにzoom_anchorを書き込む。

使い方:
  python3 sc_zoom_anchor.py --episode ep001
  python3 sc_zoom_anchor.py --episode ep001 --scenes 3,7   # 特定シーンのみ再判定

2026-08-04〜: 以前はClaude自身がReadツールで対象シーン画像を全て読み込んで
判定していたが（最大20枚/話）、メイン会話のコンテキストとClaude利用枠を
圧迫するため、sc_image_gen.pyの画像QAと同じ考え方でGemini Visionへ委任する
方式に変更した。

対象シーン: character_ref が設定されているシーン。
2人構図かどうかは image_prompt のキーワードだけでは判定しない
（"facing" "opposite" "two-shot" のような表現は "on the left"/"on the right"
を伴わないことが多く、旧ロジックでは二人シーンを1人構図として誤判定していた
— 2026-08-26、ep088のKatsu/Saigo対談シーンで発覚）。
代わりにGemini Vision自体に「画面内の主要な人物が1人か2人以上か」を判定させ、
2人以上の場合は zoom_anchor に {"multi_person": true} を書き込む。
sc_video_gen.py 側はこれを見て pan_zoom_out（両者を収める構図）に切り替える。
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path
from google import genai
from google.genai import types

from sc_paths import GDRIVE_DIRNAME  # Drive の場所（アドレスを直書きしない）

API_KEY = os.environ.get("GEMINI_API_KEY_SC") or os.environ.get("GEMINI_API_KEY", "")


def sniff_image_mime(data: bytes) -> str:
    """出力は拡張子が.pngでも実体がJPEGのことがあるため、ファイル先頭バイトから
    実際の画像形式を判定する（拡張子は信用しない。sc_image_gen.pyと同じ関数）。"""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "image/png"  # フォールバック


def atomic_write_json(path: Path, data) -> None:
    """同じディレクトリに一時ファイルを書いてからos.replaceでアトミックに置き換える。
    書き込み中にプロセスが落ちても、既存のJSONが壊れた状態で残らないようにする
    （2026-09-04追加、Fable 5.1監査の指摘）。"""
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def image_part_from_path(path: Path) -> types.Part:
    """画像ファイルを生バイト列のままPartとして渡す。PIL.Imageオブジェクトを渡すと
    SDK内部でJPEG q75に再エンコードされてしまうため2026-09-04修正
    （Fable 5.1監査の指摘、sc_image_gen.pyと同じ対応）。"""
    data = path.read_bytes()
    return types.Part.from_bytes(data=data, mime_type=sniff_image_mime(data))
import sc_gemini_model as gm  # モデル名は sc_gemini_model.py に集約（2026-11-09-025）

BASE_DIR = Path(__file__).parent
DRIVE_BASE = (
    Path.home()
    / "Library/CloudStorage"
    / GDRIVE_DIRNAME
    / "マイドライブ"
    / "samurai-chronicles"
)


def is_target_scene(scene: dict) -> bool:
    """zoom_anchorを判定すべきシーンか（character_refあり）。
    1人構図か2人構図かはこの時点では判定しない（Gemini Visionに委ねる）。"""
    return bool(scene.get("character_ref"))


def determine_zoom_anchor(client, image_path: Path) -> dict:
    """Gemini Visionで主被写体の構図を判定する。

    画面内の主要な人物が2人以上いる場合は {"multi_person": true} を返す
    （このシーンは1点ズームではなく両者を収めるpan_zoom_outで扱うべきため）。
    主要な人物が1人の場合は、その顔〜胸あたりの重心を正規化座標で返す。
    """
    image = image_part_from_path(image_path)
    prompt = (
        "This is a cinematic concept-art still from a historical documentary.\n"
        "Classify this image's composition as exactly one of:\n\n"
        "- SINGLE: there is one clearly dominant human subject — the one most "
        "central, closest to camera, most sharply lit/in focus, or the one other "
        "people are oriented toward/addressing. This applies even if several other "
        "people are also visible (a crowd, students, guards, soldiers, bystanders), "
        "as long as one figure is clearly the compositional focus and the others are "
        "secondary/supporting.\n"
        "- TWO_SHOT: there are exactly two people who are CO-EQUAL subjects of the "
        "shot — similar size and visual prominence, neither one clearly dominant over "
        "the other, both clearly posed as the joint focus (e.g. two people facing "
        "each other in conversation, seated across a table from each other). Do NOT "
        "classify as TWO_SHOT just because 2+ people are visible — only when there is "
        "no single dominant figure among them.\n\n"
        "If TWO_SHOT, respond with ONLY:\n"
        '{"multi_person": true}\n\n'
        "If SINGLE, identify the dominant subject's face-to-chest area center of mass "
        "and respond with ONLY:\n"
        '{"x": 0.0, "y": 0.0}\n'
        "(x: 0.0=left edge, 1.0=right edge; y: 0.0=top edge, 1.0=bottom edge)\n\n"
        "Respond with ONLY the JSON object, no other text."
    )
    response = gm.generate_content(
        client,
        [prompt, image],
        config=types.GenerateContentConfig(
            thinking_config=types.ThinkingConfig(thinking_budget=0)
        ),
    )
    text = response.text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    result = json.loads(text)
    if result.get("multi_person"):
        return {"multi_person": True}
    x, y = float(result["x"]), float(result["y"])
    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        # Gemini がピクセル値（例: y=307）を返すことがある。範囲外はそのまま書き込まない（呼び出し側で判定失敗として扱う）
        raise ValueError(f"座標が 0〜1 の範囲外です: x={x}, y={y}")
    return {"x": round(x, 2), "y": round(y, 2)}


def run(episode_id: str, scene_filter: list = None):
    if not API_KEY:
        print("❌ GEMINI_API_KEY が設定されていません")
        sys.exit(1)

    ep_json = BASE_DIR / "episodes" / f"{episode_id}.json"
    if not ep_json.exists():
        print(f"❌ エピソードJSONが見つかりません: {ep_json}")
        sys.exit(1)

    with open(ep_json, encoding="utf-8") as f:
        ep = json.load(f)

    images_dir = DRIVE_BASE / episode_id / "images"
    client = genai.Client(api_key=API_KEY)

    targets = [s for s in ep["scenes"] if is_target_scene(s)]
    if scene_filter:
        targets = [s for s in targets if s["scene_id"] in scene_filter]
    else:
        # 「生成済みならスキップ」（2026-09-04〜、sc_image_gen.py等と同じ考え方）:
        # --scenes未指定のフル実行では、既にzoom_anchorが設定済みのシーンは
        # 再判定しない。個別に判定し直したい場合は --scenes で指定する。
        already_set = [s for s in targets if s.get("zoom_anchor")]
        if already_set:
            labels = ", ".join(f"S{s['scene_id']:02d}" for s in already_set)
            print(f"  スキップ（判定済み）: {labels}")
        targets = [s for s in targets if not s.get("zoom_anchor")]

    print(f"\n{'━'*60}")
    print(f"  {episode_id} — zoom_anchor 判定（Gemini Vision）")
    print(f"  対象シーン: {len(targets)}/{len(ep['scenes'])}")
    print(f"{'━'*60}\n")

    updated = 0
    failed = []
    for scene in targets:
        scene_id = scene["scene_id"]
        img_path = images_dir / f"S{scene_id:02d}.png"
        if not img_path.exists():
            print(f"  ⚠️  S{scene_id:02d}: 画像が見つかりません（スキップ）")
            failed.append(scene_id)
            continue
        try:
            anchor = determine_zoom_anchor(client, img_path)
            scene["zoom_anchor"] = anchor
            updated += 1
            if anchor.get("multi_person"):
                print(f"  S{scene_id:02d}: multi_person（two-shot構図と判定）")
            else:
                print(f"  S{scene_id:02d}: x={anchor['x']}, y={anchor['y']}")
        except Exception as e:
            print(f"  ⚠️  S{scene_id:02d}: 判定失敗（{e}）— zoom_anchorはnullのまま")
            failed.append(scene_id)

    atomic_write_json(ep_json, ep)

    print(f"\n{'━'*60}")
    print(f"  完了: {updated}/{len(targets)} シーンに zoom_anchor を書き込みました")
    if failed:
        print(f"  要確認: {', '.join(f'S{s:02d}' for s in failed)}")
    print(f"{'━'*60}\n")


def cli():
    parser = argparse.ArgumentParser(description="Samurai Chronicles zoom_anchor判定（Gemini Vision）")
    parser.add_argument("--episode", required=True, help="エピソードID（例: ep001）")
    parser.add_argument("--scenes", default=None, help="特定シーンのみ（例: 3,7）。省略時は全対象シーン")
    args = parser.parse_args()

    scene_filter = None
    if args.scenes:
        scene_filter = [int(x.strip()) for x in args.scenes.split(",")]

    run(args.episode, scene_filter=scene_filter)


if __name__ == "__main__":
    cli()
