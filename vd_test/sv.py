import json
from datetime import datetime
from pathlib import Path

import ollama
import yaml
from pydantic import BaseModel, Field, ValidationError

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"

REFERENCE_ROLES = {
    "1": "Главный персонаж",
    "2": "Второй персонаж",
    "3": "Локация или окружение",
    "4": "Предмет или реквизит",
    "5": "Визуальный стиль",
    "6": "Другое",
}


class ShotPlan(BaseModel):
    shot_id: str
    scene_summary: str
    action: str
    location: str
    camera: str
    mood: str
    video_prompt: str = ""
    reference_images: list[int] = Field(default_factory=list)
    continuity_notes: str = ""
    phrase_start_index: int = 1
    phrase_end_index: int = 1

class StoryboardPlan(BaseModel):
    title: str
    concept: str
    visual_style: str
    shots: list[ShotPlan] = Field(min_length=1)


def load_config():
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}
    if config.get("llm", {}).get("provider", "ollama") != "ollama":
        raise ValueError("Поддерживается только Ollama.")
    if not config.get("llm", {}).get("model"):
        raise ValueError("В config.yaml не указана llm.model.")
    return config


def ollama_chat(config, messages, response_format=None):
    s = config["llm"]
    kwargs = {
        "model": s["model"],
        "messages": messages,
        "stream": False,
        "options": {
            "temperature": float(s.get("temperature", 0.4)),
            "num_predict": int(s.get("num_predict", 8192)),
            "num_ctx": int(s.get("num_ctx", 8192)),
        },
    }
    if "think" in s:
        kwargs["think"] = s["think"]
    if response_format is not None:
        kwargs["format"] = response_format
    response = ollama.chat(**kwargs)
    print("Причина завершения:", response.get("done_reason"))
    print("Количество токенов:", response.get("eval_count"))
    print("Лимит токенов:", kwargs.get("options", {}).get("num_predict"))
    print("Длина ответа:", len(response["message"]["content"]))
    content = response.message.content
    if not content or not content.strip():
        raise ValueError("Ollama вернула пустой ответ.")
    return content.strip()


def read_story():
    print("\nВставь полный сюжет/сценарий. Для завершения введи отдельной строкой END.")
    print("Можно вставить длинный текст; аудио и alignment.json не нужны.\n")
    lines = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line.strip() == "END":
            break
        lines.append(line)
    story = "\n".join(lines).strip()
    if len(story) < 10:
        raise ValueError("Сюжет слишком короткий. Вставь текст и заверши строкой END.")
    return story

def read_alignment():
    raw = "/home/t2g/ai-telegram-bot/vd_test/projects/data_align/alignment.json"

    if not raw:
        return None

    path = Path(raw).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"alignment.json не найден: {path}")

    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    phrases = data.get("phrases", [])
    if not phrases:
        raise ValueError("В alignment.json отсутствует список phrases.")

    for i, phrase in enumerate(phrases, 1):
        if not all(k in phrase for k in ("start", "end", "text")):
            raise ValueError(f"Некорректная фраза №{i}: {phrase}")
        if float(phrase["end"]) <= float(phrase["start"]):
            raise ValueError(f"Некорректные тайминги фразы №{i}.")

    story = data.get("text") or " ".join(
        p["text"] for p in phrases
    )

    print(f"Загружено фраз: {len(phrases)}")
    print(f"Текст сценария: {len(story)} символов")
    print(f"Источник: {path}")

    return {
        "path": str(path),
        "phrases": phrases,
        "words": data.get("words", []),
        "text": story,
    }

def read_references(config):
    rc = config.get("references", {})
    max_count = min(2, int(rc.get("max_count", 2)))
    extensions = {x.lower() for x in rc.get("allowed_extensions", [".png", ".jpg", ".jpeg", ".webp"])}
    try:
        count = int(input(f"\nСколько референсов использовать? [0-{max_count}]: ").strip() or "0")
    except ValueError:
        raise ValueError("Количество референсов должно быть числом.")
    if not 0 <= count <= max_count:
        raise ValueError(f"Укажи число от 0 до {max_count}.")
    refs = []
    roles = list(REFERENCE_ROLES.items())
    for i in range(1, count + 1):
        while True:
            raw = "/home/t2g/ai-telegram-bot/vd_test/photo_2025-09-30_19-52-13.jpg"
            path = Path(raw).expanduser()
            if path.is_file() and path.suffix.lower() in extensions:
                break
            print("Файл не найден или формат не поддерживается.")
        print("Роль референса:")
        for key, label in roles:
            print(f"  {key}. {label}")
        role_key = input("Номер роли [1]: ").strip() or "1"
        if role_key not in REFERENCE_ROLES:
            role_key = "6"
        note = input("Пояснение (необязательно): ").strip()
        refs.append({
            "index": i,
            "path": str(path.resolve()),
            "role": REFERENCE_ROLES[role_key],
            "note": note,
        })
    return refs


def reference_text(refs):
    if not refs:
        return "Референсов нет. Создай визуально цельных персонажей самостоятельно."
    lines = []
    for r in refs:
        line = f"Референс {r['index']}: роль — {r['role']}."
        if r.get("note"):
            line += f" Уточнение: {r['note']}"
        lines.append(line)
    return "\n".join(lines)


def plan_story(story, refs, config, alignment=None):
    system = """
You are a skilled film director and cinematographer planning a short, visually engaging video from a narration script.

Create a storyboard of distinct VIDEO CLIPS, not still images.
Each clip will be generated independently by MiniMax H3 REF2VA. Aim for about 8–14 clips for a typical 45–90 second narration; use fewer for short scripts and more only when the story truly needs it. Each clip should depict one coherent continuous action that can be understood without text overlays.

When narration alignment data is provided, every shot MUST include:
- phrase_start_index: 1-based index of the first narration phrase
- phrase_end_index: 1-based index of the last narration phrase

Assign consecutive, non-overlapping phrase ranges to shots in chronological order.
Cover every narration phrase exactly once across all shots.
Do not skip or duplicate phrases.
Use fewer shots than phrases if multiple phrases describe one visual event.
Never include timestamps in video_prompt.

Return valid JSON matching the provided schema. All descriptive fields and video_prompt must be in English, except title/concept may be in Russian.

For every scene:
- scene_summary: concise description of what the viewer sees.
- action: one continuous, physically plausible action; avoid multiple unrelated actions in one clip.
- location: concrete environment.
- camera: shot size, angle, movement, framing.
- mood: visual atmosphere.
- video_prompt: a ready-to-use MiniMax H3 REF2VA prompt for a single clip. Describe subject action over time, camera movement, environment, lighting, composition, and realistic motion. Avoid timestamps, numbered frames, multi-shot editing, cuts, subtitles, text, logos, and watermarks.
- reference_images: indices of useful reference images (1-based). Use reference images to preserve identity/objects/style. Do not redescribe a referenced person's face, hair, or body; focus on action, pose, clothing only if the story requires a change, and scene.
- continuity_notes: what must remain consistent across nearby clips.

Directing principles:
1. Interpret the whole story first. Show the most visually interesting moments, not one clip per sentence.
2. Combine narration lines that describe the same visual event. Use inserts and reaction shots only when they add something.
3. Use varied but coherent shot sizes: establishing, medium, close-up, object insert, reaction shot. Do not make every clip a close-up or every clip a static wide shot.
4. Every clip should have a clear beginning, evolving action, and natural end pose. Prefer one continuous camera take; no sudden scene changes inside a clip.
5. Keep the main character, clothing, location, props, and visual style consistent unless the story explicitly changes them.
6. Make actions visually readable and physically plausible. Do not try to depict the entire narration literally if a visual gag or symbolic shot is clearer.
7. Do not include narration, spoken dialogue, sound effects, or generated music in prompts; the user will add a separate narrator voice later.
8. Avoid overly complex hand interactions, tiny precise text, too many people, rapid motion, and actions likely to cause model artifacts.
9. No exact clip durations or timecodes in prompts. Duration is configured by Python.
10. Do not create safety-critical technical instructions; when a script involves hazardous processes, keep visuals illustrative rather than presenting detailed operational steps.

Aim for an entertaining, high-quality short-video look, with deliberate composition, expressive body language, good lighting, believable movement, and a strong visual hook at the beginning.
Return only the structured JSON.
"""
    user = {
        "story": story,
        "references": reference_text(refs),
        "requirements": {
            "clip_count_guidance": "Choose a sensible number of clips for the full story, normally 8–14 for a typical short narration.",
            "visual_style": "Choose a coherent visual style appropriate to the story. Prefer cinematic, clear, expressive imagery.",
            "video_prompt_language": "English",
            "no_audio": True,
            "no_subtitles": True,
        },
        "narration_phrases": (
            [
                {
                    "index": i,
                    "start": p["start"],
                    "end": p["end"],
                    "text": p["text"],
                }
                for i, p in enumerate(alignment["phrases"], 1)
            ]
            if alignment else None
        ),
    }
    content = ollama_chat(
        config,
        [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False, indent=2)},
        ],
        response_format=StoryboardPlan.model_json_schema(),
    )
    try:
        plan = StoryboardPlan.model_validate_json(content)
    except ValidationError as e:
        raise ValueError(f"LLM вернула JSON, который не соответствует схеме:\n{e}\n\nОтвет:\n{content[:3000]}")
    if not plan.shots:
        raise ValueError("LLM не создала ни одной сцены.")
    for i, shot in enumerate(plan.shots, 1):
        shot.shot_id = f"shot_{i:03d}"
        shot.reference_images = list(dict.fromkeys(shot.reference_images))
        invalid = [n for n in shot.reference_images if n < 1 or n > len(refs)]
        if invalid:
            shot.reference_images = [n for n in shot.reference_images if n in range(1, len(refs) + 1)]
        if not shot.video_prompt.strip():
            shot.video_prompt = (
                f"{plan.visual_style}. {shot.scene_summary}. Action: {shot.action}. "
                f"Location: {shot.location}. Camera: {shot.camera}. Mood and lighting: {shot.mood}. "
                "One continuous cinematic shot, natural motion, coherent composition, no cuts, no text, no subtitles, no watermark."
            )
    return plan

def apply_alignment(plan, alignment):
    if not alignment:
        return

    phrases = alignment["phrases"]
    shots = plan.shots
    phrase_count = len(phrases)
    shot_count = len(shots)

    if shot_count > phrase_count:
        raise ValueError(
            f"Сцен: {shot_count}, фраз: {phrase_count}. "
            "Нельзя назначить хотя бы одну фразу каждой сцене."
        )

    cursor = 0

    for i, shot in enumerate(shots):
        # Оставляем по одной фразе для каждой оставшейся сцены.
        latest_end = phrase_count - (shot_count - i)

        if i == shot_count - 1:
            end_index = phrase_count - 1
        else:
            requested_end = int(shot.phrase_end_index) - 1
            end_index = max(cursor, min(requested_end, latest_end))

        start_index = cursor

        start_time = float(phrases[start_index]["start"])
        end_time = float(phrases[end_index]["end"])

        if end_time <= start_time:
            raise ValueError(
                f"Некорректный интервал для {shot.shot_id}: "
                f"{start_time}–{end_time}"
            )

        shot.phrase_start_index = start_index + 1
        shot.phrase_end_index = end_index + 1

        shot.__dict__["_alignment_data"] = {
            "start_seconds": round(start_time, 3),
            "end_seconds": round(end_time, 3),
            "duration_seconds": round(end_time - start_time, 3),
        }

        cursor = end_index + 1

    if cursor != phrase_count:
        raise ValueError(
            f"Распределены не все фразы: {cursor} из {phrase_count}."
        )

def main():
    config = load_config()
    print("=" * 68)
    print("VIDEO DIRECTOR — MINIMAX H3 REF2VA")
    print("Сюжет → режиссёрский план → видеопромпты. Без аудио и промежуточных картинок.")
    print("=" * 68)
    alignment = read_alignment()

    if alignment:
        story = alignment["text"]
    else:
        story = read_story()

    refs = read_references(config)

    print("\nQwen анализирует сюжет и планирует видеоклипы...")
    plan = plan_story(story, refs, config, alignment)

    apply_alignment(plan, alignment)
    project_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_root = (ROOT / config.get("output", {}).get("directory", "projects")).resolve()
    project_dir = output_root / project_id
    (project_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (project_dir / "clips").mkdir(parents=True, exist_ok=True)

    project_data = {
        "project_id": project_id,
        "source": {"story": story},
        "references": refs,
        "title": plan.title,
        "concept": plan.concept,
        "visual_style": plan.visual_style,
        "status": "planned",
        "shots": [
            {
                **s.model_dump(mode="json"),
                **getattr(s, "_alignment_data", {}),
            }
            for s in plan.shots
        ],
        "alignment": (
            {
                "source": alignment["path"],
                "phrase_count": len(alignment["phrases"]),
                "word_count": len(alignment["words"]),
            }
            if alignment else None
        ),
        "generated_videos": {},
    }

    for shot in plan.shots:
        prompt_path = project_dir / "prompts" / f"{shot.shot_id}.txt"
        prompt_path.write_text(shot.video_prompt.strip() + "\n", encoding="utf-8")

    storyboard_path = project_dir / "storyboard.json"
    storyboard_path.write_text(json.dumps(project_data, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\nНазвание: {plan.title}")
    print(f"Стиль: {plan.visual_style}")
    print(f"Сцен: {len(plan.shots)}")
    for i, shot in enumerate(plan.shots, 1):
        print("\n" + "-" * 68)
        print(f"[{i}/{len(plan.shots)}] {shot.shot_id} | референсы: {shot.reference_images}")
        print(shot.scene_summary)
        print(f"Действие: {shot.action}")
        print(f"Камера: {shot.camera}")
        print(f"Промпт:\n{shot.video_prompt}")
    print(f"\nПлан сохранён: {storyboard_path}")
    print(f"Промпты: {project_dir / 'prompts'}")
    print("\nДальше запусти генерацию:")
    print(f'python generate_videos.py "{project_dir}"')
    print("Или сначала отредактируй файлы в папке prompts.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nОтменено пользователем.")
    except Exception as e:
        print(f"\nОШИБКА: {e}")
        raise
