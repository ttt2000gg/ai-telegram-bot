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
    narration_text: str = ""
    reference_images: list[int] = Field(default_factory=list)
    continuity_notes: str = ""
    phrase_start_index: int = 1
    phrase_end_index: int = 1

class StoryboardPlan(BaseModel):
    title: str
    concept: str
    visual_style: str
    shots: list[ShotPlan] = Field(min_length=1)

class ShotRange(BaseModel):
    phrase_start_index: int
    phrase_end_index: int
    scene_summary: str


class RangePlan(BaseModel):
    title: str
    concept: str
    visual_style: str
    shots: list[ShotRange] = Field(min_length=1)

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
    if not alignment:
        raise ValueError(
            "Для точного сопоставления видеоклипов с озвучкой "
            "нужен alignment.json."
        )

    phrases = alignment["phrases"]
    phrase_count = len(phrases)

    # ЭТАП 1. Qwen распределяет фразы по смысловым шотам.
    range_system = """
You are a professional video editor.

Divide the supplied narration phrases into consecutive semantic video shots.

Rules:
- Aim for clips lasting approximately 5–8 seconds based on phrase timestamps.
- Prefer combining adjacent phrases that describe the same visual event.
- Never split a phrase between shots.
- Every phrase must belong to exactly one shot.
- Ranges must be consecutive, ordered, non-overlapping, and cover all phrases.
- Avoid shots longer than 10 seconds whenever possible.
- Never put all remaining phrases into the last shot just to complete coverage.
- Choose the number of shots based on the narration and durations.
- A shot's scene_summary must describe the visual event for its exact phrase range.
- Return only valid JSON matching the supplied schema.
"""

    phrase_data = [
        {
            "index": i,
            "start": float(p["start"]),
            "end": float(p["end"]),
            "text": p["text"],
        }
        for i, p in enumerate(phrases, 1)
    ]

    range_user = {
        "story": story,
        "phrases": phrase_data,
        "references": reference_text(refs),
        "target_clip_duration_seconds": {
            "preferred_min": 5,
            "preferred_max": 8,
            "soft_max": 10,
        },
    }

    range_plan = None
    last_error = None

    # Повторяем планирование, если модель ошиблась с диапазонами.
    for attempt in range(2):
        messages = [
            {"role": "system", "content": range_system},
            {
                "role": "user",
                "content": json.dumps(
                    range_user, ensure_ascii=False, indent=2
                ),
            },
        ]

        if attempt and last_error:
            messages.append({
                "role": "user",
                "content": (
                    "Your previous shot ranges were invalid. "
                    "Fix the ranges and return the complete corrected JSON. "
                    f"Validation error: {last_error}"
                ),
            })

        print(f"\nЭтап 1/2: распределение фраз по шотам ({attempt + 1}/2)...")

        content = ollama_chat(
            config,
            messages,
            response_format=RangePlan.model_json_schema(),
        )

        try:
            candidate = RangePlan.model_validate_json(content)

            cursor = 1
            for shot in candidate.shots:
                if shot.phrase_start_index != cursor:
                    raise ValueError(
                        f"Ожидалась начальная фраза {cursor}, "
                        f"получена {shot.phrase_start_index}."
                    )

                if shot.phrase_end_index < shot.phrase_start_index:
                    raise ValueError("Конец диапазона меньше его начала.")

                if shot.phrase_end_index > phrase_count:
                    raise ValueError(
                        f"Диапазон выходит за пределы {phrase_count} фраз."
                    )

                start = float(
                    phrases[shot.phrase_start_index - 1]["start"]
                )
                end = float(
                    phrases[shot.phrase_end_index - 1]["end"]
                )
                duration = end - start

                if duration > 10 and (
                    shot.phrase_start_index != shot.phrase_end_index
                ):
                    raise ValueError(
                        f"Шот {shot.phrase_start_index}–"
                        f"{shot.phrase_end_index} длится {duration:.2f} с. "
                        "Попробуй разделить его на более короткие шоты."
                    )

                cursor = shot.phrase_end_index + 1

            if cursor != phrase_count + 1:
                raise ValueError(
                    f"Распределены фразы до {cursor - 1} из {phrase_count}."
                )

            range_plan = candidate
            break

        except (ValidationError, ValueError) as e:
            last_error = str(e)

    if range_plan is None:
        raise ValueError(
            "Qwen дважды создала некорректное распределение фраз. "
            f"Последняя ошибка: {last_error}"
        )

    # Формируем точные тексты и тайминги каждого шота.
    segments = []
    for shot in range_plan.shots:
        start_i = shot.phrase_start_index - 1
        end_i = shot.phrase_end_index

        selected = phrases[start_i:end_i]
        start = float(selected[0]["start"])
        end = float(selected[-1]["end"])

        segments.append({
            "phrase_start_index": shot.phrase_start_index,
            "phrase_end_index": shot.phrase_end_index,
            "start_seconds": round(start, 3),
            "end_seconds": round(end, 3),
            "duration_seconds": round(end - start, 3),
            "narration_text": " ".join(
                p["text"].strip() for p in selected
            ),
            "scene_summary": shot.scene_summary,
        })

    # ЭТАП 2. Qwen создаёт промпты для уже закреплённых диапазонов.
    prompt_system = """
You are a professional film director creating prompts for MiniMax H3 REF2VA.

Create exactly one video shot for each supplied segment.
The phrase ranges and narration_text are fixed and MUST NOT be changed.
Do not merge, split, reorder, omit, or add shots.

For every shot produce:
- scene_summary
- action
- location
- camera
- mood
- video_prompt
- reference_images
- continuity_notes

The video_prompt must be in English and describe one continuous,
physically plausible action suitable for a single generated video clip.
Match the exact narration segment assigned to that shot.
Do not depict events from other segments.
Use the provided scene_summary as the visual direction.
Maintain character, clothing, props, location, and style continuity.
Do not describe the appearance of a referenced person; the reference image
already defines their identity.
No dialogue, narration, subtitles, text overlays, logos, or watermarks.
Return only valid JSON matching the schema.
"""

    prompt_user = {
        "title": range_plan.title,
        "concept": range_plan.concept,
        "visual_style": range_plan.visual_style,
        "references": reference_text(refs),
        "segments": segments,
    }

    print("\nЭтап 2/2: создание видеопромптов...")

    content = ollama_chat(
        config,
        [
            {"role": "system", "content": prompt_system},
            {
                "role": "user",
                "content": json.dumps(
                    prompt_user, ensure_ascii=False, indent=2
                ),
            },
        ],
        response_format=StoryboardPlan.model_json_schema(),
    )

    try:
        plan = StoryboardPlan.model_validate_json(content)
    except ValidationError as e:
        raise ValueError(
            "Qwen вернула некорректный storyboard JSON:\n"
            f"{e}\nОтвет:\n{content[:2000]}"
        )

    if len(plan.shots) != len(segments):
        raise ValueError(
            f"Qwen изменила число шотов: ожидалось {len(segments)}, "
            f"получено {len(plan.shots)}."
        )

    for i, (shot, segment) in enumerate(
        zip(plan.shots, segments), 1
    ):
        shot.shot_id = f"shot_{i:03d}"
        shot.phrase_start_index = segment["phrase_start_index"]
        shot.phrase_end_index = segment["phrase_end_index"]
        shot.narration_text = segment["narration_text"]

        shot.reference_images = list(dict.fromkeys(
            n for n in shot.reference_images
            if 1 <= n <= len(refs)
        ))

        if not shot.video_prompt.strip():
            shot.video_prompt = (
                f"{plan.visual_style}. {shot.scene_summary}. "
                f"Action: {shot.action}. Location: {shot.location}. "
                f"Camera: {shot.camera}. Mood: {shot.mood}. "
                "One continuous cinematic shot, no cuts, no text."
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
    (project_dir / "narration").mkdir(parents=True, exist_ok=True)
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
        prompt_path.write_text(
            shot.video_prompt.strip() + "\n",
            encoding="utf-8",
        )

        narration_path = (
            project_dir / "narration" / f"{shot.shot_id}.txt"
        )
        narration_path.write_text(
            shot.narration_text.strip() + "\n",
            encoding="utf-8",
        ) 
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
