"""
sc_image_gen.py — Samurai Chronicles 静止画生成スクリプト

使い方:
  python3 sc_image_gen.py --episode ep001
  python3 sc_image_gen.py --episode ep001 --scenes 1,3,9   # 特定シーンのみ再生成
  python3 sc_image_gen.py --episode ep001 --force          # 既存ファイルも含め全シーン再生成

生成済みならスキップ（2026-09-04〜）:
  --scenes未指定のフル実行では、既に画像が存在するシーンは再生成しない
  （タイムアウト等で中断して同じコマンドを再実行しても、成功済み分を
  無駄に作り直さない）。全シーンを強制的に作り直したい場合は --force。
  --scenesで個別指定した場合は常に再生成する（このスキップの対象外）。

出力先: ~/Desktop/SC/{episode_id}/images/（確認用。/sc-new STEP4でユーザーOK後に
  Google Driveのsamurai-chronicles/{episode_id}/images/へ移動する）
  S01.png, S02.png, ... S20.png

キャラクター参照:
  ep001.json の各シーンに "character_ref": "musashi" がある場合、
  characters/musashi.txt のキャラクター設定が BASE_CONTEXT に追加される。

Shorts(9:16)生成について（2026-08-02〜）:
  --shorts は本編(16:9, images/S{id}.png)が既に生成済みならそれをGeminiで
  9:16に再構成する（ゼロから独立生成しない）。必ず本編を先に生成すること。
  本編画像が無い場合はテキストのみから独立生成する（フォールバック）。

外見の参照画像による統一について（--ref-scene, 2026-09-10〜）:
  標準（月代のちょんまげ）から外れる容姿・髪型のキャラクター（例: 若衆髷の小姓）は、
  BASE_CONTEXTのデフォルト髪型指示とテキストのみの個別指示が競合し、シーンごとに
  容姿が巻き戻ることが繰り返し発生した（ep099で実証）。対処として:
    1. まず該当キャラクターの1シーンを --scenes で生成する
    2. Claudeが目視確認（＋実在人物ならWebSearchで一般的イメージと照合）する
    3. 問題なければ、そのシーンIDを --ref-scene に指定して残りのシーンを生成する
       （同じcharacter_refを持つ全シーンにその画像が外見参照として渡される）
  例: python3 sc_image_gen.py --episode ep099 --scenes 3
      （目視確認後）
      python3 sc_image_gen.py --episode ep099 --ref-scene 3 --scenes 4,5,7,9,...

任意画像の参照による個別修正（--ref-image, 2026-09-29〜）:
  --ref-sceneはアンカーと同じcharacter_refのシーンにしか参照を渡さないため、脇役として
  登場するシーンや、出家の前後など容姿の段階ごとに別のアンカーが要るケースは直せない。
  --ref-image は指定した画像を、そのrunで生成する全シーン（本編のみ）に参照として渡す。
  /sc-new のクロスシーン一貫性チェックで見つかった不一致シーンを1枚ずつ直す用途:
      python3 sc_image_gen.py --episode ep099 --scenes 12 --ref-image ~/Desktop/SC/ep099/images/S05.png
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from google import genai
from google.genai import types

API_KEY = os.environ.get("GEMINI_API_KEY_SC") or os.environ.get("GEMINI_API_KEY", "")


def sniff_image_mime(data: bytes) -> str:
    """出力は拡張子が.pngでも実体がJPEGのことがあるため、ファイル先頭バイトから
    実際の画像形式を判定する（拡張子は信用しない。sc_scene_review.pyと同じ関数）。"""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "image/png"  # フォールバック


def image_part_from_path(path: Path) -> types.Part:
    """画像ファイルを生バイト列のままPartとして渡す。PIL.Imageオブジェクトを渡すと
    SDK内部でJPEG q75に再エンコードされてしまう（sc_image_gen.pyの出力は既に
    JPEG実体のことが多く、QA・Shorts再構成のたびに画質が劣化する二重圧縮になっていた
    ため2026-09-04修正。Fable 5.1監査の指摘）。"""
    data = path.read_bytes()
    return types.Part.from_bytes(data=data, mime_type=sniff_image_mime(data))

MODEL = "gemini-nano-banana-2.1"
import sc_gemini_model as gm  # QA用モデルは sc_gemini_model.py に集約（2026-11-09-025）
from sc_qa_limits import qa_limit  # 再生成・再試行の上限は team/qa_limits.json が正本（2026-11-27）
QA_MAX_ATTEMPTS = qa_limit("image_qa_attempts", 2)
API_MAX_RETRIES = qa_limit("api_call_retries", 3)

BASE_DIR = Path(__file__).parent  # スクリプト・エピソードJSONの場所

# 生成素材の保存先（確認用。/sc-new STEP4でOK後にGoogle Driveへ移動する）
DESKTOP_BASE = Path.home() / "Desktop" / "SC"

# ── ベースコンテキスト（全シーン共通） ───────────────────
BASE_CONTEXT = (
    "Modern cinematic concept art style. High detail, realistic proportions. "
    "Dramatic lighting with deep shadows and strong directional light. "
    "Film production illustration quality — similar to high-end historical film concept art. "
    "Color palette: deep blue-grey, warm gold, mist white, shadow black. "
    "Atmospheric depth: foreground sharp, background softened by mist or distance. "
    "Mood: epic, weighty, emotionally resonant, historically grounded. "
    "No text, no watermarks, no modern elements, no anachronisms. "
    "All human figures are East Asian / Japanese in appearance, except a person whom the "
    "scene description or character reference explicitly describes as non-Japanese (e.g. "
    "Yasuke, the Black African man in Oda Nobunaga's service): draw that person exactly as "
    "described, and keep everyone else East Asian / Japanese. "
    "Period-accurate Edo/Sengoku era attire: kimono, samurai armor, period weapons only. "
    "Unless a character reference specifies otherwise (e.g. a monk's shaved head, "
    "a woman's hair, a ninja's covered hair, a ronin's unbound hair), default male "
    "hairstyles to a period-accurate chonmage (topknot with shaved pate) — never a "
    "modern haircut. "
    "When a scene depicts a sealed letter or document, use a period-accurate Japanese "
    "seal — a red vermillion ink stamp (shuin) or a paper cord tie (mizuhiki) — never "
    "a Western-style wax seal with ribbon. "
    "When a scene requires lighting from a lamp or lantern, use a traditional Japanese "
    "light source — a paper andon lantern, a chochin paper lantern, or a simple wax "
    "candle (rousoku) on a plain stand — never a Western-style glass oil lamp, "
    "hurricane lamp, or metal lamp with a wick-adjustment knob."
)

# ── 時代モード（--era / 環境変数 SC_ERA、2026-10-02〜、オプトイン） ─────────
# デフォルト（"edo"）は従来どおり月代+ちょんまげ前提（BASE_CONTEXT・QA・リトライ指示とも不変）。
# "kamakura" を指定した場合のみ、鎌倉期以前の髪型（月代なし・髷を烏帽子/兜で覆う）に
# 3箇所（生成プロンプト・QAのHAIRSTYLE基準・HAIRSTYLE再生成指示）を切り替える。
# ep112（北条時宗）で、BASE_CONTEXTの月代デフォルトとQAの「月代なし＝NG」判定が
# image_promptの否定指示を打ち消し、群衆の武士に月代が残り続けた問題への対処。
#
# "meiji"（2026-11-24〜・ep126 乃木希典で追加）: 明治の男性は散髪（短髪）で、月代・髷・烏帽子はない。
# 既定の edo のままだと、BASE_CONTEXT・QA・再生成指示の3か所が全男性に月代+髷を強制し、
# 正しい短髪の軍人をQAが落とす。meiji では3か所の髪型に加え、灯り（洋式ランプ・石油ランプも可）と
# 服装（洋式軍服・洋装も可）の基準も明治向けに切り替える。edo / kamakura の文字列は一切変えない。
ERA = "edo"
ERA_CHOICES = ("edo", "kamakura", "meiji")

_EDO_HAIR_SENTENCE = (
    "Period-accurate Edo/Sengoku era attire: kimono, samurai armor, period weapons only. "
    "Unless a character reference specifies otherwise (e.g. a monk's shaved head, "
    "a woman's hair, a ninja's covered hair, a ronin's unbound hair), default male "
    "hairstyles to a period-accurate chonmage (topknot with shaved pate) — never a "
    "modern haircut. "
)
_KAMAKURA_HAIR_SENTENCE = (
    "Period-accurate Kamakura-era (13th century) attire: hitatare, suikan, o-yoroi box armor "
    "with large square shoulder plates, tachi swords, period weapons only. "
    "HAIR RULE FOR THIS ERA (applies to EVERY adult man in the image, including background "
    "crowds, soldiers and laborers): the sakayaki shaved pate did NOT exist yet. No man has a "
    "shaved forehead or shaved crown. Every adult man's scalp is fully covered by hair, which "
    "is gathered into a small topknot (motodori) that is hidden under a soft black eboshi "
    "cap or under a helmet (kabuto); a bare topknot with exposed scalp is never shown. "
    "Exceptions only: Buddhist monks (fully shaved head), women, young boys. Never a modern "
    "haircut. "
)


_MEIJI_HAIR_SENTENCE = (
    "Period-accurate Meiji-era (1868-1912) Japan: Imperial Japanese Army men wear Western-style "
    "military uniforms of the period (dark blue wool tunics with black braid, kepi or peaked "
    "military caps, sabres, greatcoats and capes); civilians wear kimono and hakama or "
    "Western suits of the period. "
    "HAIR RULE FOR THIS ERA (applies to EVERY adult man in the image, including background "
    "crowds, soldiers and laborers): men have short-cropped Western-style hair (zangiri) that "
    "fully covers the scalp, often with a moustache or a beard. No man has a topknot, a shaved "
    "forehead or a shaved crown (no sakayaki, no chonmage) and no man wears an eboshi; military "
    "caps, peaked caps and Western hats are correct. Exceptions only: Buddhist monks (fully "
    "shaved head), women (traditional Japanese hair), young boys. Never a 21st-century styled "
    "haircut (undercut, fade, gelled hair). "
)
_EDO_LAMP_SENTENCE = (
    "When a scene requires lighting from a lamp or lantern, use a traditional Japanese "
    "light source — a paper andon lantern, a chochin paper lantern, or a simple wax "
    "candle (rousoku) on a plain stand — never a Western-style glass oil lamp, "
    "hurricane lamp, or metal lamp with a wick-adjustment knob."
)
_MEIJI_LAMP_SENTENCE = (
    "When a scene requires lighting from a lamp or lantern, a paper andon lantern, a chochin "
    "paper lantern, a candle, or a period kerosene/oil lamp with a glass chimney (common in "
    "Meiji Japan) are all correct — never electric-style modern light fixtures."
)


# ── 農民の総髪（シーン単位の例外。2026-12-21〜・ep139 刀狩りで追加） ─────────────
# image_prompt に目印 "FARMER HAIR RULE:" があるシーンだけ、農民・村人の男を月代なしで描く。
# 侍・役人・書記は月代のまま。目印がないシーン・ほかの回・kamakura / meiji の動作は変わらない。
FARMER_HAIR_MARKER = "FARMER HAIR RULE:"
_FARMER_HAIR_CONTEXT = (
    "SCENE EXCEPTION to the default male hairstyle: the farmers and villagers named under "
    "'FARMER HAIR RULE' in the scene description have full, UNSHAVED heads of hair (no shaved "
    "forehead, no shaved crown) tied roughly at the back. Only the samurai, officials, clerks and "
    "scribes in the scene have the shaved pate and folded topknot. "
)
_FARMER_QA_HAIRSTYLE = (
    "SCENE-SPECIFIC HAIRSTYLE OVERRIDE (takes priority over the HAIRSTYLE rules above): the men "
    "covered by 'FARMER HAIR RULE' in the scene description (farmers, villagers, headman) must have "
    "full UNSHAVED hair tied at the back, tied at the nape, or under a cloth or straw hat. For them "
    "rules (b) and (c) do not apply: never flag their unshaved, slightly rough tied hair. Instead, "
    "flag as HAIRSTYLE any such man who clearly shows a shaved forehead or shaved crown, or a clearly "
    "modern haircut; ignore figures too small or blurred to judge, and do not treat an old man's "
    "natural thinning as shaving. Samurai, officials, clerks and scribes still need the default "
    "sakayaki and folded topknot.\n\n"
)
_FARMER_HAIR_CORRECTION = (
    "Fix the hairstyle by role. Farmers and villagers covered by 'FARMER HAIR RULE' in the scene "
    "description: full unshaved hair over the whole scalp with a natural front hairline, tied roughly "
    "at the back — no shaved forehead, no shaved crown. Samurai, officials, clerks and scribes: a "
    "proper sakayaki (front and top of the scalp shaved bare) with a small, compact topknot folded "
    "forward. Do not swap the two, and no modern haircuts."
)


def _farmer_hair(scene_prompt: str) -> bool:
    return ERA == "edo" and FARMER_HAIR_MARKER in scene_prompt


def base_context(scene_prompt: str = "") -> str:
    if _farmer_hair(scene_prompt):
        return BASE_CONTEXT.replace(_EDO_HAIR_SENTENCE, _EDO_HAIR_SENTENCE + _FARMER_HAIR_CONTEXT)
    if ERA == "kamakura":
        return BASE_CONTEXT.replace(_EDO_HAIR_SENTENCE, _KAMAKURA_HAIR_SENTENCE)
    if ERA == "meiji":
        return (BASE_CONTEXT.replace(_EDO_HAIR_SENTENCE, _MEIJI_HAIR_SENTENCE)
                .replace(_EDO_LAMP_SENTENCE, _MEIJI_LAMP_SENTENCE))
    return BASE_CONTEXT


_KAMAKURA_QA_HAIRSTYLE = (
    "- HAIRSTYLE: this episode is set in Kamakura-period Japan (13th century), BEFORE the "
    "sakayaki existed. Flag any adult male warrior/laborer/official (including background "
    "figures) who shows a shaved forehead or shaved crown/pate (Edo-style sakayaki + chonmage). "
    "The correct look is a full head of hair gathered into a small topknot covered by a black "
    "eboshi cap or a helmet. Also flag clearly modern haircuts. Do NOT flag unshaved hair under "
    "an eboshi or helmet — that is correct for this era. Valid exceptions: monks' fully shaved "
    "heads, women, young boys.\n\n"
)
_KAMAKURA_HAIR_CORRECTION = (
    "Fix the hairstyle for the Kamakura period: no man may have a shaved forehead or shaved "
    "crown (no sakayaki, no Edo-style chonmage). Every adult man's hair fully covers his scalp, "
    "gathered into a small topknot hidden under a soft black eboshi cap or under a helmet. "
    "Put an eboshi or helmet on every man whose head is visible."
)

_MEIJI_QA_ARCHITECTURE = (
    "- ARCHITECTURE: anachronistic or era-incorrect architecture, objects, or clothing for "
    "Meiji-era Japan (1868-1912). Western-style military uniforms, kepi and peaked caps, "
    "sabres, rifles, Western suits, brick or wooden Western-style buildings, and kerosene/oil "
    "lamps with glass chimneys are all CORRECT for this era and must NOT be flagged. Flag "
    "Edo-period samurai armor or swords worn as everyday dress by soldiers, and clearly "
    "20th/21st-century objects (electric fixtures, modern vehicles, modern camouflage).\n"
)
_MEIJI_QA_HAIRSTYLE = (
    "- HAIRSTYLE: this episode is set in Meiji-era Japan (1868-1912), AFTER the topknot was "
    "abandoned. Flag any adult man (including background figures) who shows a topknot, a "
    "shaved forehead or shaved crown/pate (Edo-style sakayaki + chonmage), or an eboshi. The "
    "correct look is short-cropped Western-style hair fully covering the scalp, often with a "
    "moustache or beard, or a military cap / peaked cap / Western hat. Also flag clearly "
    "21st-century styled haircuts (undercut, fade, gelled hair). Do NOT flag short-cropped "
    "hair, moustaches or beards — that is correct for this era. Valid exceptions: monks' fully "
    "shaved heads, women, young boys.\n\n"
)
_MEIJI_HAIR_CORRECTION = (
    "Fix the hairstyle for the Meiji era: no man may have a topknot, a shaved forehead or a "
    "shaved crown (no sakayaki, no chonmage, no eboshi). Every adult man has short-cropped "
    "Western-style hair fully covering his scalp (a military cap or peaked cap is fine), and "
    "no 21st-century styled haircut."
)
_MEIJI_ARCHITECTURE_CORRECTION = (
    "Ensure all clothing, objects and architecture are strictly authentic to Meiji-era Japan "
    "as described — Western-style army uniforms, caps and sabres of the period, period "
    "buildings, and andon, chochin, candles or glass-chimney oil lamps for light — with no "
    "Edo-period samurai armor on soldiers and no 20th/21st-century objects."
)

# ── キャラクター参照定義 ──────────────────────────────────
# characters/ フォルダに {name}.txt があればそこから読む。なければここのデフォルトを使用。
CHARACTER_DEFAULTS = {
    "musashi": (
        "Miyamoto Musashi: lean, intense male samurai in his late 20s. "
        "Wild, unkempt hair. Simple dark worn kimono. Two swords (daisho). "
        "Sharp, perceptive eyes. Weathered face. No armor — raw and primal presence."
    ),
    "kojiro": (
        "Sasaki Kojiro: refined, aristocratic male swordsman in his late 20s. "
        "Elegant appearance, well-groomed. Blue formal kimono or light armor. "
        "Handsome face, composed expression. Carries an exceptionally long nodachi (longsword). "
        "Polished, controlled, noble bearing."
    ),
}


def load_character_ref(name: str) -> str:
    """キャラクター参照テキストをロードする。ファイルがあればファイル優先。"""
    if not name:
        return ""
    txt_path = BASE_DIR / "characters" / f"{name}.txt"
    if txt_path.exists():
        return txt_path.read_text(encoding="utf-8").strip()
    return CHARACTER_DEFAULTS.get(name, "")


def _generate_with_retry(client, contents, output_path: Path, max_retries: int = API_MAX_RETRIES) -> bool:
    """generate_content を最大 max_retries 回リトライする（指数バックオフ）。
    contents は文字列プロンプト、または [プロンプト, PIL.Image] のような
    マルチモーダル入力（画像編集・再構成用）のどちらも受け付ける。"""
    for attempt in range(max_retries + 1):
        try:
            response = client.models.generate_content(
                model=MODEL,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_modalities=["IMAGE"],
                ),
            )
            try:  # H1 費用の自動記録
                import sc_cost
                sc_cost.record_call(MODEL, getattr(response, "usage_metadata", None), step="image")
            except Exception:  # noqa: BLE001
                pass
            for part in response.candidates[0].content.parts:
                if part.inline_data is not None:
                    output_path.write_bytes(part.inline_data.data)
                    return True
            return False
        except Exception as e:
            if attempt < max_retries:
                wait = 5 * (2 ** attempt)  # 5s, 10s, 20s
                time.sleep(wait)
            else:
                raise


def generate_one_image_portrait(client, scene_prompt: str, character_ref: str, output_path: Path,
                                 ref_image: types.Part = None) -> bool:
    """Shorts用縦長(9:16)画像を生成する。

    ref_image が指定された場合（本編16:9で既にQA承認済みの画像がある場合）は、
    ゼロから再生成せずその画像を9:16に再構成する（同一構図・同一キャラクター外見を
    維持しつつ縦画角に拡張する）。QAで一度承認済みの内容を流用するため、
    MISMATCH等の再発が起きにくく、コスト面でも失敗時の再試行を減らせる。
    ref_image が無い場合（本編画像が未生成、または --shorts 単独実行等）は
    従来通りテキストのみから新規生成する。
    """
    if ref_image is not None:
        prompt = (
            "Reframe this exact reference image into a 9:16 vertical portrait composition for "
            "mobile short-form video. Keep the same subject, character appearance, setting, "
            "lighting, and art style exactly as in the reference image — do not change the "
            "scene content. Pay especially close attention to preserving the hairstyle of any "
            "character exactly pixel-for-pixel as shown in the reference image — if a character's "
            "hair in the reference fully covers their scalp with no shaved patches, the "
            "reframed version must also show hair fully covering their scalp with no shaved "
            "patches; do not reintroduce a shaved sakayaki forehead or topknot that is not "
            "present in the reference image. Extend/recompose the framing so the main subject "
            "is centered and prominent in a vertical frame, generating plausible additional "
            "scene content above/below as needed to fill the vertical canvas.\n\n"
            f"Scene: {scene_prompt}"
        )
        return _generate_with_retry(client, [prompt, ref_image], output_path)

    parts = [
        "Cinematic vertical short film still, 9:16 format. "
        "Subject centered and prominent in frame. Composed for portrait mobile viewing. "
        + base_context(scene_prompt),
    ]
    if character_ref:
        parts.append(f"Character reference: {character_ref}")
    parts.append(f"Scene: {scene_prompt}")
    full_prompt = "\n\n".join(parts)
    return _generate_with_retry(client, full_prompt, output_path)


def generate_one_image(client, scene_prompt: str, character_ref: str, output_path: Path,
                        ref_image: types.Part = None) -> bool:
    """1シーン1枚生成して output_path に保存。成功すれば True を返す。

    ref_image が指定された場合（--ref-scene で同一キャラクターの承認済み既存画像が
    ある場合）は、その画像を外見（髪型・顔立ち・体格）の参照として渡す。テキストのみの
    指示はBASE_CONTEXTのデフォルト髪型指示（月代のちょんまげ）等と競合し、標準から
    外れる容姿（本エピソードの蘭丸の若衆髷等）が度々巻き戻る問題が繰り返し発生したため
    （ep099で実証済みの対処。2026-09-10〜）。"""
    parts = [base_context(scene_prompt)]
    if character_ref:
        parts.append(f"Character reference: {character_ref}")
    parts.append(f"Scene: {scene_prompt}")
    full_prompt = "\n\n".join(parts)
    if ref_image is not None:
        full_prompt += (
            "\n\nATTACHED REFERENCE IMAGE — CRITICAL APPEARANCE OVERRIDE: this image shows "
            "this character's exact, already-approved appearance (hairstyle, face, build) "
            "from another scene in this same episode. This reference takes priority over any "
            "general default appearance instruction above. Match it precisely — same hairstyle "
            "shave/coverage boundary, same facial features and build — adjusting only for the "
            "new pose, angle, and scene content described above."
        )
        return _generate_with_retry(client, [full_prompt, ref_image], output_path)
    return _generate_with_retry(client, full_prompt, output_path)


def generate_face_with_appearance_ref(client, scene_prompt: str, character_ref: str,
                                       output_path: Path, ref_image: types.Part = None) -> bool:
    """Shorts冒頭の顔アップ(9:16)を生成する。ref_image があれば外見の参照として渡す。

    generate_one_image_portrait の ref_image は「本編画像を9:16に再構成する」意味なので、
    顔アップには使えない（構図が別物）。こちらは参照を髪型・髪色・顔立ちの基準としてだけ
    使い、構図は scene_prompt に従う（--face の --ref-scene/--ref-image 用。ep108で追加）。"""
    if ref_image is None:
        return generate_one_image_portrait(client, scene_prompt, character_ref, output_path)
    parts = [
        "Cinematic vertical short film still, 9:16 format. Subject centered and prominent in frame. "
        "Composed for portrait mobile viewing. " + base_context(scene_prompt),
    ]
    if character_ref:
        parts.append(f"Character reference: {character_ref}")
    parts.append(f"Scene: {scene_prompt}")
    parts.append(
        "ATTACHED REFERENCE IMAGE — CRITICAL APPEARANCE OVERRIDE: the attached image shows this "
        "character's exact, already-approved appearance from another scene of this episode. Match "
        "its hair colour, the exact shape of the topknot or tied hair (how it rises, where it folds, the binding), "
        "the shaved-crown boundary (or its absence, if the hair covers the whole scalp), and the facial "
        "features and age precisely. Do NOT copy its "
        "composition: follow the Scene description above for framing, angle and expression."
    )
    return _generate_with_retry(client, ["\n\n".join(parts), ref_image], output_path)


def generate_portrait_composed(client, scene_prompt: str, character_ref: str, output_path: Path,
                               ref_image: types.Part = None) -> bool:
    """縦長(9:16)を、縦用の指示（シーンの shorts_image_prompt）の構図で生成する（2026-12-21〜）。

    generate_one_image_portrait は本編画像をそのまま縦に再構成するので、縦専用の構図を指示しても反映されない。
    こちらは本編画像を、人物・髪型・衣服・場所・光の見本としてだけ使い、構図は scene_prompt に従う。"""
    if ref_image is None:
        return generate_one_image_portrait(client, scene_prompt, character_ref, output_path)
    parts = [
        "Cinematic vertical short film still, 9:16 format. Composed for portrait mobile viewing. "
        + base_context(scene_prompt),
    ]
    if character_ref:
        parts.append(f"Character reference: {character_ref}")
    parts.append(f"Scene: {scene_prompt}")
    parts.append(
        "ATTACHED REFERENCE IMAGE: the already-approved horizontal image of this same scene. Match its "
        "people (hairstyle, headwear, clothing, faces), architecture, props, light, colour and realism "
        "exactly. Do NOT copy, crop or simply extend its composition: build a new vertical composition "
        "that follows the Scene description above for framing, placement and scale."
    )
    return _generate_with_retry(client, ["\n\n".join(parts), ref_image], output_path)


def _correction_note(issues: list, base_prompt: str = "") -> str:
    """QAで見つかった issue の種類ごとに、プロンプトへ追記する修正指示を組み立てる。"""
    notes = []
    seen = set()
    for issue in issues:
        prefix = issue.split(":", 1)[0].strip().upper()
        if prefix == "TEXT" and prefix not in seen:
            notes.append(
                "Absolutely no readable text, letters, calligraphy, signage, "
                "banners with writing, or watermarks anywhere in the image."
            )
        elif prefix == "ARCHITECTURE" and prefix not in seen and ERA == "meiji":
            notes.append(_MEIJI_ARCHITECTURE_CORRECTION)
        elif prefix == "ARCHITECTURE" and prefix not in seen:
            notes.append(
                "Ensure all armor, clothing, and architecture are strictly "
                "authentic to the correct historical period as described — "
                "no anachronistic later-era styles. Any lamp or lantern "
                "must be a traditional Japanese andon, chochin, or wax candle (rousoku) — "
                "never a Western-style oil lamp or glass-shaded lamp. Any sealed letter or "
                "document must use a red vermillion ink stamp (shuin) or paper cord tie "
                "(mizuhiki) — never a Western-style wax seal with ribbon."
            )
        elif prefix == "HAIRSTYLE" and prefix not in seen and ERA == "kamakura":
            notes.append(_KAMAKURA_HAIR_CORRECTION)
        elif prefix == "HAIRSTYLE" and prefix not in seen and ERA == "meiji":
            notes.append(_MEIJI_HAIR_CORRECTION)
        elif prefix == "HAIRSTYLE" and prefix not in seen and _farmer_hair(base_prompt):
            notes.append(_FARMER_HAIR_CORRECTION)
        elif prefix == "HAIRSTYLE" and prefix not in seen:
            notes.append(
                "Fix the hairstyle: unless the character is explicitly a monk (including a samurai lay monk who has taken Buddhist vows, or a poet who lives and travels in a monk's robe with a fully shaved head such as Matsuo Basho and his companion Kawai Sora, drawn with a fully shaved head, or an artist whose scene description gives him a completely shaved bare head, such as Katsushika Hokusai: keep that head bare), woman, ninja, "
                "masterless ronin written as deliberately unkempt, young child, or non-Japanese "
                "character, render a proper sakayaki — the front and top of the scalp shaved "
                "completely bare and smooth — with the remaining hair oiled flat and folded "
                "forward into a small, compact, tightly-bound chonmage topknot, either lying flat on the crown "
                "or rising slim from the back of the crown and bending forward at the tip, tied with a dark "
                "cord (never a thick vertical brush or stump). Do NOT render a full unshaved head of hair merely tied back "
                "into a ponytail or bun (no shaved forehead is still wrong even if it looks "
                "old-fashioned), and do NOT render a modern buzz cut, undercut, or styled haircut. "
                "The topknot must read as a deliberate groomed knot, not a loose sprouting tuft. "
                "Exception: if the scene description explicitly states that a specific character's "
                "forehead and crown are NOT shaved, keep that character's unshaved hair exactly as "
                "described and apply this fix only to the other men (for example, Yasuke, the Black "
                "African man in Oda Nobunaga's service, keeps his short close-cropped natural hair "
                "with no shaved pate and no topknot). Likewise, if the scene description explicitly puts a plain black court cap (eboshi) "
                "on a specific character, keep the cap on that character and do not remove it."
            )
        elif prefix == "DISTORTION" and prefix not in seen:
            notes.append(
                "Render all hands, faces, and anatomy with correct, natural "
                "proportions — no malformed or distorted body parts."
            )
        elif prefix == "MISMATCH" and prefix not in seen:
            notes.append(
                "Follow the scene description exactly — do not add extra "
                "elements or deviate from the specified composition, subject, "
                "and setting."
            )
        elif prefix == "STYLE" and prefix not in seen:
            notes.append(
                "Render in a strictly photorealistic cinematic concept-art / film-still style — "
                "natural photographic skin texture, volumetric directional lighting, realistic "
                "proportions and materials. Do not render as a flat illustration, cel-shaded art, "
                "anime/manga style, or hand-painted graphic-novel panel."
            )
        seen.add(prefix)
    return " ".join(notes)


def build_retry_prompt(base_prompt: str, issues: list, level: int) -> str:
    """
    QA失敗時の再生成用プロンプトを組み立てる。
    - 問題の種類に応じた定型の修正指示（_correction_note）に加えて、
      QAが検出した issue の原文をそのまま「Specific issues」として渡す。
      定型指示だけでは MISMATCH（構図の食い違い）等の具体的な差分が
      伝わらず的外れな再生成になりがちなため、QAの生テキストを直接
      フィードバックすることで再試行の的中率を上げる。
    - level 3以上（max_attempts を増やした場合用に残置）: 大きく構図を変える指示を追記。
    """
    note = _correction_note(issues, base_prompt)
    prompt = base_prompt
    if note:
        prompt = f"{prompt}\n\nIMPORTANT CORRECTIONS: {note}"
    if issues:
        specific = "\n".join(f"- {issue}" for issue in issues)
        prompt = (
            f"{prompt}\n\nSpecific issues detected by QA in the previous attempt "
            f"(fix these exactly):\n{specific}"
        )
    if level >= 3:
        prompt = (
            f"{prompt}\n\nUse a substantially different camera angle, framing, "
            "and composition from a typical rendering of this scene, to avoid "
            "repeating the same generation issues."
        )
    return prompt


# 出力サイズ検査（2026-11-06〜）。ep120 の S15 で 1600x672（比率2.38）が QA を通過し、
# 手作業で切り出した。縦横比が期待値から外れたら、再生成し、最後の試行でも直らなければ中央で切り出す。
PORTRAIT_GEN_FUNCS = {"generate_one_image_portrait", "generate_portrait_composed", "generate_face_with_appearance_ref"}
ASPECT_TOLERANCE = 0.03          # 期待比率からの許容ずれ（3%）
OUT_SIZE_LANDSCAPE = (1376, 768)  # 16:9
OUT_SIZE_PORTRAIT = (768, 1376)   # 9:16


def _expected_size(gen_func) -> tuple:
    return OUT_SIZE_PORTRAIT if gen_func.__name__ in PORTRAIT_GEN_FUNCS else OUT_SIZE_LANDSCAPE


def _aspect_ok(path: Path, expected: tuple) -> tuple:
    """(比率が許容内か, 実サイズ) を返す。"""
    from PIL import Image
    with Image.open(path) as im:
        w, h = im.size
    return abs((w / h) / (expected[0] / expected[1]) - 1) <= ASPECT_TOLERANCE, (w, h)


def _crop_to_aspect(path: Path, expected: tuple) -> None:
    """中央で期待比率に切り出し、期待サイズへそろえる（上書き）。"""
    from PIL import Image
    with Image.open(path) as im:
        im = im.convert("RGB")
        w, h = im.size
        target = expected[0] / expected[1]
        if w / h > target:
            nw = int(round(h * target)); x0 = (w - nw) // 2
            box = (x0, 0, x0 + nw, h)
        else:
            nh = int(round(w / target)); y0 = (h - nh) // 2
            box = (0, y0, w, y0 + nh)
        im.crop(box).resize(expected, Image.LANCZOS).save(path)


def _generate_and_qa(client, gen_func, base_prompt: str, char_ref: str,
                      out_file: Path, scene_id: int, max_attempts: int = QA_MAX_ATTEMPTS,
                      ref_image: types.Part = None) -> dict:
    """
    生成 → QA を行い、クリティカル（QA失敗）なら自動的にプロンプトを修正して
    最大 max_attempts 回まで再試行する。
    attempt 1: 元のプロンプトのまま
    attempt 2以降: QA issue の原文＋種類別の修正指示を追記
    それでも解決しない場合は最終結果をそのまま返す（呼び出し元でユーザー確認）。

    2026-08-02改訂: 実績データ（89エピソード分のQA結果）で、3回目まで
    リトライしても最終的にNGのまま終わるケースが本編38.5%・Shorts39.1%と
    高頻度だったため、デフォルトを3→2回に削減してコストを抑える
    （3回目の追加コストに見合う改善効果が確認できなかったため）。
    """
    qa_result = {"scene_id": scene_id, "ok": False, "issues": ["画像生成失敗（QA未実行）"], "attempts": 0}
    prompt = base_prompt
    for attempt in range(1, max_attempts + 1):
        suffix = f"（{attempt}回目）" if attempt > 1 else ""
        print(f"生成中{suffix}... ", end="", flush=True)
        try:
            ok = gen_func(client, prompt, char_ref, out_file, ref_image)
        except Exception as e:
            print(f"⚠️  エラー: {e}")
            qa_result["attempts"] = attempt
            return qa_result
        if not ok:
            print("⚠️  画像データなし")
            qa_result["attempts"] = attempt
            return qa_result
        print(f"✓ {out_file.name}", end="", flush=True)
        expected = _expected_size(gen_func)
        size_ok, actual = _aspect_ok(out_file, expected)
        size_note = None
        if not size_ok:
            print(f"  [サイズ: ⚠️ {actual[0]}x{actual[1]} は {expected[0]}x{expected[1]} の比率ではない]", end="", flush=True)
            if attempt < max_attempts:
                print("\n     → 再生成します")
                qa_result = {"scene_id": scene_id, "ok": False, "attempts": attempt,
                             "issues": [f"SIZE: 出力が {actual[0]}x{actual[1]}（期待 {expected[0]}x{expected[1]}）"]}
                prompt = base_prompt
                continue
            _crop_to_aspect(out_file, expected)
            size_note = f"SIZE: {actual[0]}x{actual[1]} を中央で切り出し {expected[0]}x{expected[1]} にそろえた（被写体の見切れを目視確認すること）"
            print(f"  [中央で切り出して {expected[0]}x{expected[1]} にそろえた]", end="", flush=True)
        elif actual != expected:
            _crop_to_aspect(out_file, expected)   # 比率は合っているが画素数が違う場合はそろえるだけ
        qa_result = qa_image_with_gemini(client, out_file, base_prompt, scene_id)
        if size_note:
            qa_result.setdefault("issues", []).append(size_note)
            qa_result["size_fixed"] = True
        qa_result["attempts"] = attempt
        if qa_result["ok"]:
            print("  [QA: OK]")
            return qa_result
        print(f"  [QA: ⚠️  {len(qa_result['issues'])}件]")
        if attempt < max_attempts:
            next_level = attempt + 1
            print(f"     → {'構図を変更して' if next_level == 3 else '修正指示付きで'}自動再生成します")
            prompt = build_retry_prompt(base_prompt, qa_result["issues"], next_level)
        else:
            print(f"     → {max_attempts}回試行して未解決。ユーザー確認へ")
    return qa_result


def qa_image_with_gemini(client, image_path: str, image_prompt: str, scene_id: int) -> dict:
    """生成画像をGemini Visionで自動チェックする。問題があれば issues に格納する。"""
    try:
        image = image_part_from_path(Path(image_path))
        qa_prompt = (
            "You are a quality-control reviewer for AI-generated historical concept art images "
            "used in a samurai history video series.\n\n"
            "Check the image against the intended scene description for these issue types:\n"
            "- MISMATCH: the image does not match the scene description (wrong subject, action, or setting)\n"
            "- DISTORTION: anatomical errors, malformed faces/hands/bodies, broken or warped objects\n"
            "- TEXT: any readable text, captions, watermarks, or logos appear in the image\n"
            "- STYLE: the rendering does not match a photorealistic cinematic concept-art / film-still "
            "look (natural skin texture, volumetric photographic lighting, realistic proportions). Flag "
            "images that instead look flat, cel-shaded, hand-painted-illustration, anime/manga, or like a "
            "graphic-novel panel — this series must look consistently photorealistic across every scene.\n"
            "- ARCHITECTURE: anachronistic or era-incorrect architecture, objects, or clothing for "
            "Edo/Sengoku Japan. This includes light sources — flag Western-style "
            "oil lamps, glass-shaded lamps, candlesticks, or electric-style lighting fixtures; "
            "period-correct light sources are andon (paper-and-wood lanterns), chochin (paper "
            "lanterns), or open torches/fire only. This also includes document seals — flag a "
            "Western-style wax seal with ribbon on any letter or scroll; period-correct sealing "
            "is a red vermillion ink stamp (shuin) or a paper cord tie (mizuhiki).\n"
            "- HAIRSTYLE: any male adult samurai/warrior character whose hair is not period-correct "
            "for Edo/Sengoku Japan. The historically correct default is a sakayaki (the front and top "
            "of the scalp shaved bare) with the remaining hair oiled and tied into a compact chonmage "
            "topknot folded forward over the crown (it may lie flat on the crown, or rise from the back "
            "of the crown and bend forward at the tip, tied with a dark cord — both are correct). "
            "Flag ALL of the following as issues, not only "
            "obviously modern cuts:\n"
            "  (a) a clearly modern haircut (undercut, short back and sides, styled/gelled hair, "
            "contemporary fade, buzz cut/crew cut covering the whole scalp with no shave line)\n"
            "  (b) a full, unshaved head of hair merely swept back or tied into a ponytail/bun with "
            "NO shaved forehead/pate visible — this is just as incorrect as a modern cut and must "
            "be flagged even though it may look 'old-fashioned'\n"
            "  (c) the topknot itself rendered wrong — a thick brush/plume or stump standing straight up "
            "from the top of the crown with no forward fold, a loose sprouting tuft, "
            "frizzy/unbound, or otherwise not reading as a deliberate folded, tied knot. "
            "Do NOT flag a slim topknot that rises from the back of the crown and bends forward at "
            "the tip with a dark cord/binding — that is the correct folded chonmage\n"
            "The only valid exceptions are: a monk's fully shaved head, a woman's hair, a ninja's "
            "covered/hidden hair, an explicitly masterless ronin or low-status character whose "
            "scene description calls for deliberately unkempt/unbound hair as a character choice, "
            "young children (forelock/maegami styles), a warlord or samurai who has taken Buddhist vows (a nyudo lay monk such as the older Takeda Nobutora or Takeda Shingen) shown with a fully shaved head and no topknot when the scene description explicitly calls for it, a haikai poet or his travelling companion who dresses in a monk-style robe with a fully shaved head and no topknot (Matsuo Basho and Kawai Sora, who were not ordained priests but shaved their heads like monks) when the scene description explicitly calls for it, a townsman artist whose scene description explicitly gives him a completely shaved, smooth bare head and no topknot (Katsushika Hokusai) — this covers only that character, a chasen-mage (upright tea-whisk topknot tied at the back of the crown, Oda Nobunaga's signature style) when the scene description explicitly calls for it, a plain black court cap (eboshi or kanmuri) worn over the topknot so that the crown is hidden (e.g. Toyotomi Hideyoshi at a formal audience, as in his surviving portraits) when the scene description explicitly calls for it — this covers only that character, a short cropped zangiri-style cut with no topknot and no shaved pate (Takasugi Shinsaku after 1863, per his surviving 1866 photograph) when the scene description explicitly calls for it, "
            "a specific character whose scene description explicitly states that his forehead and crown are NOT shaved "
            "(a deliberate per-character exception, e.g. Ishikawa Goemon's grown-out shaggy hair tied at the nape, Yasuke's (the Black African man in Oda Nobunaga's service) short close-cropped tightly coiled natural hair with no shaved pate and no topknot, or a "
            "Kabuki actor's bushy stage wig) — this exception covers only that character, and every other man in the "
            "same image still needs the default, or non-Japanese/Western characters. If the "
            "scene description does not explicitly call for one of these exceptions, the sakayaki+chonmage "
            "look is required.\n\n"
            f"Scene description: {image_prompt}\n\n"
            "Respond with ONLY a JSON object, no other text, in this exact format:\n"
            '{"ok": true, "issues": []}\n'
            "or\n"
            '{"ok": false, "issues": ["ISSUE_TYPE: brief description", ...]}'
        )
        if ERA == "kamakura":
            qa_prompt = qa_prompt.replace(
                "for Edo/Sengoku Japan.", "for Kamakura-period (13th century) Japan.", 1)
            start = qa_prompt.index("- HAIRSTYLE:")
            end = qa_prompt.index("Scene description:")
            qa_prompt = qa_prompt[:start] + _KAMAKURA_QA_HAIRSTYLE + qa_prompt[end:]
        elif ERA == "meiji":
            a = qa_prompt.index("- ARCHITECTURE:")
            end = qa_prompt.index("Scene description:")
            qa_prompt = (qa_prompt[:a] + _MEIJI_QA_ARCHITECTURE + _MEIJI_QA_HAIRSTYLE
                         + qa_prompt[end:])
        elif _farmer_hair(image_prompt):
            qa_prompt = qa_prompt.replace(
                "Scene description:", _FARMER_QA_HAIRSTYLE + "Scene description:", 1)

        response = gm.generate_content(
            client,
            [qa_prompt, image],
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0)
            ),
        )
        text = response.text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
        result = json.loads(text)
        return {
            "scene_id": scene_id,
            "ok": bool(result.get("ok", True)),
            "issues": result.get("issues", []),
        }
    except Exception as e:
        # QA自体が失敗した場合はサイレントにOK扱いせず、issueとして扱い
        # 既存のリトライ機構に乗せる（API障害等を「問題なし」と誤認しないため）。
        return {"scene_id": scene_id, "ok": False, "issues": [f"QA_ERROR: {e}"]}


def run(episode_id: str, scene_filter: list = None, shorts: bool = False, force: bool = False,
        ref_scene: int = None, ref_image_path: str = None):
    if not API_KEY:
        print("❌ GEMINI_API_KEY が設定されていません")
        sys.exit(1)

    ep_json = BASE_DIR / "episodes" / f"{episode_id}.json"
    if not ep_json.exists():
        print(f"❌ エピソードJSONが見つかりません: {ep_json}")
        sys.exit(1)

    with open(ep_json, encoding="utf-8") as f:
        ep = json.load(f)

    if shorts:
        # Shorts用シーンを内容重視で選択（8枚）
        # 1. shorts_highlight_scene を必ず含む
        # 2. 劇的なシーンタイプを優先
        # 3. 残りを等間隔で補完
        all_scenes = ep["scenes"]
        highlight_id = ep.get("shorts_highlight_scene")
        selected_ids = set()

        # highlight シーンを確保
        if highlight_id:
            selected_ids.add(highlight_id)

        # タイプ優先度順に追加
        # "teaser"（S19次回予告）はsc_video_gen.pyのShorts選定（gen_video内）が
        # 今エピソードと無関係な人物・場面のため除外しているのと合わせて対象外にする
        # （2026-09-04〜。以前はteaserも候補に入れていたため、動画側で使われない
        # Shorts画像を毎話1枚無駄に生成していた）。
        priority_types = ["hook", "climax", "insight", "falling_action", "outro", "rising_action", "setup"]
        for ptype in priority_types:
            if len(selected_ids) >= 8:
                break
            for s in all_scenes:
                if len(selected_ids) >= 8:
                    break
                if s["type"] == ptype and s["scene_id"] not in selected_ids:
                    selected_ids.add(s["scene_id"])

        # それでも8枚に足りない場合は等間隔で補完
        if len(selected_ids) < 8:
            n_fill = 8 - len(selected_ids)
            remaining = [s for s in all_scenes if s["scene_id"] not in selected_ids]
            step = max(1, len(remaining) // n_fill)
            for i in range(0, len(remaining), step):
                if len(selected_ids) >= 8:
                    break
                selected_ids.add(remaining[i]["scene_id"])

        # --scenes 指定がある場合は selected_ids をさらに絞り込む
        if scene_filter:
            selected_ids = {sid for sid in selected_ids if sid in scene_filter}

        # scene_id 順にソート
        scenes = sorted([s for s in all_scenes if s["scene_id"] in selected_ids], key=lambda s: s["scene_id"])
        out_dir = DESKTOP_BASE / episode_id / "images_shorts"
        gen_func = generate_one_image_portrait
        label = "Shorts縦長(9:16)"
        # 再生成対象のファイルのみ削除（指定外シーンの既存PNGは保持）。
        # ただし--scenes未指定かつ--force未指定の「生成済みならスキップ」対象時は、
        # ここで消してしまうと下のスキップ判定が常に空振りになるため削除しない
        # （2026-09-04〜）。
        if out_dir.exists() and not (scene_filter is None and not force):
            for s in scenes:
                fp = out_dir / f"S{s['scene_id']:02d}.png"
                if fp.exists():
                    fp.unlink()
    else:
        scenes = ep["scenes"]
        if scene_filter:
            scenes = [s for s in scenes if s["scene_id"] in scene_filter]
        out_dir = DESKTOP_BASE / episode_id / "images"
        gen_func = generate_one_image
        label = "横長(16:9)"

    out_dir.mkdir(parents=True, exist_ok=True)
    client = genai.Client(api_key=API_KEY)

    print(f"\n{'━'*60}")
    print(f"  {episode_id} — 静止画生成 [{label}]")
    print(f"  対象シーン: {len(scenes)}")
    print(f"  出力先: {out_dir}")
    print(f"{'━'*60}\n")

    # 「生成済みならスキップ」（2026-09-04〜）: --scenesを指定しないフル実行で、
    # 既に画像が存在するシーンは再生成しない（API呼び出しがコストの8割を占める中、
    # タイムアウト等で中断して同じコマンドを再実行すると、既に成功した分まで
    # 毎回作り直していた無駄への対処）。--scenesで個別指定した場合や--force指定時は
    # 従来通り必ず再生成する（既存の狙い撃ち再生成の挙動は変えない）。
    skip_existing = scene_filter is None and not force

    # --ref-scene: 同一キャラクターの承認済み既存画像を外見の参照として全シーンに使う
    # （標準から外れる容姿・髪型がBASE_CONTEXTのデフォルト指示と競合して巻き戻る問題への
    # 対処。ep099で実証済み。2026-09-10〜）。参照元シーンのcharacter_refを基準に、
    # 同じcharacter_refを持つ他シーンにのみ適用する。
    anchor_char_ref_name = None
    anchor_image_bytes = None
    if ref_scene is not None:
        anchor_scene = next((s for s in ep["scenes"] if s["scene_id"] == ref_scene), None)
        if anchor_scene is None:
            print(f"❌ --ref-scene で指定されたシーン {ref_scene} が見つかりません")
            sys.exit(1)
        anchor_char_ref_name = anchor_scene.get("character_ref")
        anchor_path = out_dir / f"S{ref_scene:02d}.png"
        if not anchor_path.exists():
            print(f"❌ --ref-scene の画像が見つかりません: {anchor_path}（先にこのシーンを生成してください）")
            sys.exit(1)
        anchor_image_bytes = anchor_path.read_bytes()
        print(f"  参照画像: S{ref_scene:02d}（character_ref: {anchor_char_ref_name}）\n")

    # --ref-image: 任意の画像を、このrunで生成する全シーン（本編のみ）に参照として渡す。
    # --ref-sceneはアンカーと同じcharacter_refのシーンにしか効かないため、脇役として
    # 登場するシーンや、出家の前後など容姿の段階ごとに別アンカーが要るケースを直せない。
    # クロスシーン一貫性チェック（/sc-new）で不一致シーンを個別に直す用途（2026-09-29〜）。
    forced_ref_bytes = None
    if ref_image_path is not None:
        forced_ref_file = Path(ref_image_path).expanduser()
        if not forced_ref_file.exists():
            print(f"❌ --ref-image の画像が見つかりません: {forced_ref_file}")
            sys.exit(1)
        forced_ref_bytes = forced_ref_file.read_bytes()
        print(f"  参照画像（--ref-image）: {forced_ref_file}\n")

    saved = []
    qa_results = []
    skipped_count = 0
    for scene in scenes:
        scene_id = scene["scene_id"]
        prompt = scene["image_prompt"]
        scene_gen_func = gen_func
        # 縦用の指示があるシーンは、それを生成とQAの両方に使う（2026-12-21〜。以前は読まれていなかった）
        own_vertical = bool(shorts and scene.get("shorts_image_prompt"))
        if own_vertical:
            prompt = scene["shorts_image_prompt"]
            scene_gen_func = generate_portrait_composed
        char_ref_name = scene.get("character_ref")
        char_ref = load_character_ref(char_ref_name)
        out_file = out_dir / f"S{scene_id:02d}.png"

        if skip_existing and out_file.exists():
            print(f"  S{scene_id:02d} … 既存ファイルをスキップ")
            saved.append(out_file)
            qa_results.append({"scene_id": scene_id, "ok": True, "issues": [], "attempts": 0, "skipped": True})
            skipped_count += 1
            continue

        # Shorts生成時: 本編(16:9)で既にQA承認済みの画像があれば、それを9:16に
        # 再構成する（ゼロから独立生成しない）。無ければ従来通りテキストのみで生成。
        ref_image = None
        if shorts:
            main_img_path = DESKTOP_BASE / episode_id / "images" / f"S{scene_id:02d}.png"
            if main_img_path.exists():
                try:
                    ref_image = image_part_from_path(main_img_path)
                except Exception:
                    ref_image = None
        elif forced_ref_bytes is not None:
            ref_image = types.Part.from_bytes(data=forced_ref_bytes,
                                               mime_type=sniff_image_mime(forced_ref_bytes))
        elif (anchor_image_bytes is not None and scene_id != ref_scene
                and char_ref_name == anchor_char_ref_name and char_ref_name is not None):
            ref_image = types.Part.from_bytes(data=anchor_image_bytes,
                                               mime_type=sniff_image_mime(anchor_image_bytes))

        ref_label = f" [{char_ref_name}]" if char_ref_name else ""
        reuse_label = " (本編流用)" if ref_image is not None else ""
        if own_vertical:
            reuse_label = " (縦用の指示・本編を見本に)" if ref_image is not None else " (縦用の指示)"
        print(f"  S{scene_id:02d}{ref_label}{reuse_label} ", end="", flush=True)
        qa = _generate_and_qa(client, scene_gen_func, prompt, char_ref, out_file, scene_id, ref_image=ref_image)
        qa_results.append(qa)
        if out_file.exists():
            saved.append(out_file)

        if scene != scenes[-1]:
            time.sleep(1)

    print(f"\n{'━'*60}")
    skip_note = f"（うちスキップ{skipped_count}枚）" if skipped_count else ""
    print(f"  完了: {len(saved)}/{len(scenes)} 枚{skip_note} → {out_dir}")
    print(f"{'━'*60}\n")

    # ── 画像QAレポート出力 ──────────────────────────────────
    warnings = [r for r in qa_results if not r["ok"]]
    all_ok = len(warnings) == 0

    print(f"{'━'*60}")
    print(f"  画像QA結果: {len(qa_results) - len(warnings)}/{len(qa_results)} 件 OK")
    if warnings:
        for w in warnings:
            for issue in w["issues"]:
                print(f"  ⚠️  S{w['scene_id']:02d}: {issue}")
    else:
        print(f"  問題なし")
    avg_attempts = sum(r.get("attempts", 1) for r in qa_results) / len(qa_results) if qa_results else 0
    print(f"  平均試行回数: {avg_attempts:.2f}回/シーン（コスト効果測定用）")
    print(f"{'━'*60}\n")

    episode_dir = DESKTOP_BASE / episode_id
    episode_dir.mkdir(parents=True, exist_ok=True)
    qa_file = episode_dir / ("image_qa_result_shorts.json" if shorts else "image_qa_result.json")
    qa_output = {
        "episode_id": episode_id,
        "total_scenes": len(qa_results),
        "warnings": warnings,
        "all_ok": all_ok,
        # 全シーンの試行回数（成功・失敗問わず）。リトライ回数の妥当性を後で検証するためのログ。
        "scene_attempts": [
            {"scene_id": r["scene_id"], "attempts": r.get("attempts", 1), "ok": r["ok"]}
            for r in qa_results
        ],
    }
    with open(qa_file, "w", encoding="utf-8") as f:
        json.dump(qa_output, f, ensure_ascii=False, indent=2)
    print(f"  QA結果を保存しました: {qa_file}\n")

    return saved


def run_face(episode_id: str, ref_scene: int = None, ref_image_path: str = None):
    """Shorts冒頭用の顔アップ画像を生成 → images_shorts/S00_face.png"""
    if not API_KEY:
        print("❌ GEMINI_API_KEY が設定されていません")
        sys.exit(1)

    ep_json = BASE_DIR / "episodes" / f"{episode_id}.json"
    if not ep_json.exists():
        print(f"❌ エピソードJSONが見つかりません: {ep_json}")
        sys.exit(1)

    with open(ep_json, encoding="utf-8") as f:
        ep = json.load(f)

    face_prompt = ep.get("shorts_face_image_prompt", "")
    if not face_prompt:
        print(f"❌ 'shorts_face_image_prompt' フィールドがありません: {ep_json}")
        sys.exit(1)

    # character_ref は scenes[0] または主要シーンから取得（任意）
    scenes = ep.get("scenes", [])
    char_ref_name = next(
        (s.get("character_ref") for s in scenes if s.get("character_ref")), None
    )
    char_ref = load_character_ref(char_ref_name) if char_ref_name else ""

    out_dir = DESKTOP_BASE / episode_id / "images_shorts"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "S00_face.png"

    client = genai.Client(api_key=API_KEY)

    # 外見の参照画像（--ref-image 優先。--ref-scene は本編の承認済みシーン画像を使う）。
    # 髷の形のずれは頭部だけ切り出した画像を --ref-image に渡すと安定する。
    ref_part = None
    ref_file = None
    if ref_image_path is not None:
        ref_file = Path(ref_image_path).expanduser()
    elif ref_scene is not None:
        ref_file = DESKTOP_BASE / episode_id / "images" / f"S{ref_scene:02d}.png"
    if ref_file is not None:
        if not ref_file.exists():
            print(f"❌ 参照画像が見つかりません: {ref_file}")
            sys.exit(1)
        ref_part = image_part_from_path(ref_file)

    print(f"\n{'━'*60}")
    print(f"  {episode_id} — Shorts顔アップ画像生成")
    if ref_file is not None:
        print(f"  参照画像: {ref_file}")
    print(f"  出力先: {out_file}")
    print(f"{'━'*60}\n")

    print(f"  S00_face ", end="", flush=True)
    qa_result = _generate_and_qa(
        client, generate_face_with_appearance_ref, face_prompt, char_ref, out_file, 0,
        ref_image=ref_part
    )

    # QA結果をJSONに保存（STEP 5D で読み込まれる）
    episode_dir = DESKTOP_BASE / episode_id
    episode_dir.mkdir(parents=True, exist_ok=True)
    qa_file = episode_dir / "image_qa_result_face.json"
    qa_output = {
        "episode_id": episode_id,
        "total_scenes": 1,
        "warnings": [] if qa_result["ok"] else [qa_result],
        "all_ok": qa_result["ok"],
    }
    with open(qa_file, "w", encoding="utf-8") as f:
        json.dump(qa_output, f, ensure_ascii=False, indent=2)
    print(f"  QA結果を保存しました: {qa_file}")

    print(f"\n{'━'*60}\n")


def cli():
    parser = argparse.ArgumentParser(description="Samurai Chronicles 静止画生成")
    parser.add_argument("--episode", required=True, help="エピソードID（例: ep001）")
    parser.add_argument("--scenes", default=None,
                        help="特定シーンのみ（例: 1,3,9）。省略時は全シーン")
    parser.add_argument("--shorts", action="store_true",
                        help="Shorts用縦長(9:16)画像をimages_shorts/に生成")
    parser.add_argument("--face", action="store_true",
                        help="Shorts冒頭顔アップ画像を生成（images_shorts/S00_face.png）")
    parser.add_argument("--force", action="store_true",
                        help="--scenes未指定のフル実行で、既存ファイルがあっても全シーン再生成する（デフォルトは既存ファイルをスキップ）")
    parser.add_argument("--ref-scene", type=int, default=None,
                        help="指定シーンの生成済み画像を外見（髪型・顔立ち・体格）の参照として、"
                             "同じcharacter_refを持つ他の全シーンに渡す。標準から外れる容姿の"
                             "キャラクターで、先に1シーンを生成→WebSearch等で実在イメージと照合→"
                             "問題なければそのシーンを--ref-sceneに指定して残りを一括生成する運用を想定。"
                             "本編(16:9)生成のみ対応（--shorts時は無視、本編画像を自動参照する既存の仕組みを使う）。")
    parser.add_argument("--ref-image", default=None,
                        help="任意の画像ファイルを、このrunで生成する全シーンに外見の参照として渡す"
                             "（character_refの一致は問わない）。--scenesと組み合わせ、クロスシーン"
                             "一貫性チェックで見つかった不一致シーンを個別に直す用途。--ref-sceneとは併用不可。"
                             "本編(16:9)生成のみ対応（--shorts時は無視）。")
    parser.add_argument("--era", choices=ERA_CHOICES, default=None,
                        help="時代モード。kamakura を指定すると月代なし（髷を烏帽子/兜で覆う）を前提に、"
                             "生成プロンプト・QAのHAIRSTYLE基準・再生成指示を切り替える。"
                             "meiji は明治の散髪（短髪・髷なし・軍帽可）を前提に、髪型に加えて"
                             "服装・灯りの基準（洋式軍服・石油ランプ可）も切り替える。"
                             "省略時は環境変数 SC_ERA、episode JSON の image_era、それもなければ"
                             "従来の edo（月代+ちょんまげ）。")
    args = parser.parse_args()

    global ERA
    # 優先順位: --era > 環境変数 SC_ERA > episode JSON の image_era > edo
    era = args.era or os.environ.get("SC_ERA")
    if not era:
        ep_json = BASE_DIR / "episodes" / f"{args.episode}.json"
        if ep_json.exists():
            with open(ep_json, encoding="utf-8") as f:
                era = json.load(f).get("image_era")
    era = era or "edo"
    if era not in ERA_CHOICES:
        parser.error(f"--era / SC_ERA / image_era の値が不正です: {era}（{', '.join(ERA_CHOICES)}）")
    ERA = era
    if ERA == "kamakura" and _EDO_HAIR_SENTENCE not in BASE_CONTEXT:
        print("❌ BASE_CONTEXT の髪型文が _EDO_HAIR_SENTENCE と一致しません（--era kamakura が効きません）")
        sys.exit(1)
    if ERA == "meiji" and (_EDO_HAIR_SENTENCE not in BASE_CONTEXT
                           or _EDO_LAMP_SENTENCE not in BASE_CONTEXT):
        print("❌ BASE_CONTEXT の髪型文・灯りの文が _EDO_HAIR_SENTENCE / _EDO_LAMP_SENTENCE と一致しません（--era meiji が効きません）")
        sys.exit(1)
    if ERA != "edo":
        print(f"  時代モード: {ERA}")

    if args.ref_image and args.ref_scene is not None:
        parser.error("--ref-image と --ref-scene は併用できません")

    if args.face:
        run_face(args.episode, ref_scene=args.ref_scene, ref_image_path=args.ref_image)
        return

    scene_filter = None
    if args.scenes:
        scene_filter = [int(x.strip()) for x in args.scenes.split(",")]

    run(args.episode, scene_filter=scene_filter, shorts=args.shorts, force=args.force,
        ref_scene=args.ref_scene, ref_image_path=args.ref_image)


if __name__ == "__main__":
    cli()
