import json
from datetime import datetime
from pathlib import Path

import ollama
import yaml
from pydantic import BaseModel, Field


ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"
ALIGNMENT_PATH = ROOT / "alignment_output" / "alignment.json"

REFERENCE_ROLES = {
    "1": "Главный персонаж",
    "2": "Второй персонаж",
    "3": "Локация или окружение",
    "4": "Одежда или предмет",
    "5": "Визуальный стиль или композиция",
    "6": "Другое",
}


# Модель возвращает только план кадров, без промптов и таймингов.
class ShotPlan(BaseModel):
    shot_id: str
    phrase_indices: list[int] = Field(min_length=1)
    visual_description: str
    action: str
    location: str
    camera: str
    mood: str
    reference_images: list[int] = Field(default_factory=list)
    continuity_notes: str = ""


class StoryboardPlan(BaseModel):
    title: str
    concept: str
    visual_style: str
    shots: list[ShotPlan] = Field(min_length=1)


# Финальный кадр с таймингами, которые назначает Python.
class Shot(BaseModel):
    shot_id: str
    start_seconds: float
    end_seconds: float
    duration_seconds: float
    phrase_indices: list[int]
    narration_segment: str
    visual_description: str
    action: str
    location: str
    camera: str
    mood: str
    image_prompt: str = ""
    reference_images: list[int] = Field(default_factory=list)
    continuity_notes: str = ""


class Storyboard(BaseModel):
    title: str
    concept: str
    visual_style: str
    audio_duration_seconds: float
    shots: list[Shot] = Field(min_length=1)


def load_config():
    with CONFIG_PATH.open("r", encoding="utf-8") as file:
        config = yaml.safe_load(file) or {}

    if config.get("llm", {}).get("provider") != "ollama":
        raise ValueError("Сейчас поддерживается только Ollama.")

    if not config.get("llm", {}).get("model"):
        raise ValueError("В config.yaml не указана модель Ollama.")

    return config


def load_alignment():
    if not ALIGNMENT_PATH.is_file():
        raise FileNotFoundError(
            f"Не найден файл выравнивания речи:\n{ALIGNMENT_PATH}\n"
            "Сначала запусти align_audio.py."
        )

    with ALIGNMENT_PATH.open("r", encoding="utf-8") as file:
        data = json.load(file)

    phrases = data.get("phrases")
    duration = data.get("duration")
    transcript = data.get("text", "")

    if not isinstance(phrases, list) or not phrases:
        raise ValueError("В alignment.json отсутствует список phrases.")

    if not isinstance(duration, (int, float)) or duration <= 0:
        raise ValueError("В alignment.json некорректная duration.")

    normalized = []

    for index, phrase in enumerate(phrases, start=1):
        start = float(phrase["start"])
        end = float(phrase["end"])
        text = str(phrase.get("text", "")).strip()

        if not text:
            continue
        if start < 0 or end <= start or end > float(duration) + 0.5:
            raise ValueError(
                f"Некорректный тайминг фразы {index}: {start}–{end}"
            )

        normalized.append({
            "index": index,
            "start": start,
            "end": min(end, float(duration)),
            "text": text,
        })

    if not normalized:
        raise ValueError("В alignment.json нет непустых фраз.")

    normalized.sort(key=lambda item: item["start"])

    for previous, current in zip(normalized, normalized[1:]):
        if current["start"] < previous["start"]:
            raise ValueError("Фразы в alignment.json идут не по порядку.")

    return {
        "audio": data.get("audio", ""),
        "language": data.get("language", "unknown"),
        "duration": float(duration),
        "text": transcript,
        "phrases": normalized,
        "word_count": len(data.get("words", [])),
    }


def resolve_audio_path(alignment):
    raw_path = alignment.get("audio", "")

    if not raw_path:
        return None

    path = Path(raw_path).expanduser()

    if path.is_file():
        return path.resolve()

    # alignment.json мог быть создан внутри Docker, поэтому путь
    # может начинаться с /app/video_director.
    local_path = ROOT / path.name

    if local_path.is_file():
        return local_path.resolve()

    return None


def read_references(config):
    reference_config = config.get("references", {})
    max_count = min(int(reference_config.get("max_count", 2)), 2)
    extensions = {
        ext.lower()
        for ext in reference_config.get(
            "allowed_extensions",
            [".png", ".jpg", ".jpeg", ".webp"],
        )
    }

    print(f"\nМожно добавить от 0 до {max_count} референсов.")
    print("Референсы — это входные изображения для сохранения внешности")
    print("персонажей или заданного визуального стиля.")

    while True:
        try:
            count = int(input("Количество референсов: ").strip())
            if 0 <= count <= max_count:
                break
        except ValueError:
            pass

        print(f"Введи число от 0 до {max_count}.")

    references = []

    for index in range(1, count + 1):
        while True:
            raw_path = input(
                f"\nПуть к референсу {index}: "
            ).strip().strip('"').strip("'")

            path = Path(raw_path).expanduser()

            if not path.is_file():
                print("Файл не найден.")
                continue

            if path.suffix.lower() not in extensions:
                print(
                    "Неподдерживаемый формат. Разрешены: "
                    + ", ".join(sorted(extensions))
                )
                continue

            path = path.resolve()
            break

        print("\nНазначение референса:")
        for key, role in REFERENCE_ROLES.items():
            print(f"{key}. {role}")

        while True:
            role_key = input("Выбери номер: ").strip()
            if role_key in REFERENCE_ROLES:
                break
            print("Нет такого варианта.")

        note = input("Дополнительное пояснение (или Enter): ").strip()

        references.append({
            "index": index,
            "path": str(path),
            "role": REFERENCE_ROLES[role_key],
            "note": note,
        })

    return references


def build_reference_context(references, selected_indices=None):
    if selected_indices is None:
        selected = references
    else:
        selected_set = set(selected_indices)
        selected = [
            ref for ref in references if ref["index"] in selected_set
        ]

    if not selected:
        return "Для этого кадра отдельные референсы не выбраны."

    lines = []

    for ref in selected:
        line = (
            f"Референс {ref['index']}: роль — {ref['role']}."
        )
        if ref.get("note"):
            line += f" Пояснение: {ref['note']}"
        lines.append(line)

    return "\n".join(lines)


def ollama_chat(config, messages, response_format=None):
    settings = config["llm"]
    kwargs = {
        "model": settings["model"],
        "messages": messages,
        "think": settings.get("think", False),
        "stream": False,
        "options": {
            "temperature": settings.get("temperature", 0.7),
            "num_predict": settings.get("num_predict", 4096),
        },
    }

    if response_format is not None:
        kwargs["format"] = response_format

    response = ollama.chat(**kwargs)
    content = response.message.content

    if not content or not content.strip():
        raise ValueError("Ollama вернула пустой ответ.")

    return content.strip()


def create_storyboard_plan(alignment, references, config):
    # Передаём модели только номера и текст фраз.
    # Временные метки ей не нужны.
    phrase_list = [
        {"phrase_id": phrase["index"], "text": phrase["text"]}
        for phrase in alignment["phrases"]
    ]

    system_prompt = """
Ты — режиссёр анимационного видео и оператор-постановщик.

Создай последовательный визуальный план по распознанной озвучке.
Текст озвучки уже записан. Не переписывай его и не придумывай реплики.

Твоя задача на этом этапе — только спланировать кадры:
- visual_description: что зритель должен видеть;
- action: что происходит в кадре;
- location: место действия;
- camera: ракурс и композиция;
- mood: атмосфера;
- continuity_notes: что важно сохранить между соседними кадрами;
- phrase_indices: номера фраз, смысл которых иллюстрирует кадр;
- reference_images: номера входных референсов, полезных для этого кадра.

Каждая фраза должна попасть ровно в один кадр.
Все phrase_indices одного кадра должны быть последовательными.
Сохраняй исходный порядок фраз. Не пропускай и не дублируй их.

Создавай компактную раскадровку примерно из 10–14 кадров,
если содержание позволяет. Один кадр может объединять несколько
связанных фраз. Не создавай кадр для каждой фразы автоматически.

Пиши максимально кратко:
visual_description — одно предложение;
action — одно короткое предложение;
location, camera, mood — короткие формулировки;
continuity_notes — максимум одно короткое предложение.
Не повторяй одну мысль в нескольких полях.

Не назначай время начала, время окончания или длительность кадров.
Не создавай image_prompt на этом этапе.
Не упоминай файлы сгенерированных изображений.
Не добавляй субтитры, надписи или водяные знаки в будущие изображения,
если этого прямо не требует содержание.

Референсы используются для внешности персонажей, предметов и стиля.
Сохраняй визуальную непрерывность. Не меняй одежду и внешность
персонажей без причины.

Верни JSON строго по заданной схеме.
"""

    user_message = {
        "role": "user",
        "content": (
            "Составь режиссёрский план по этим фразам распознанной речи.\n\n"
            "ФРАЗЫ:\n"
            + json.dumps(phrase_list, ensure_ascii=False, indent=2)
            + "\n\nРЕФЕРЕНСЫ:\n"
            + build_reference_context(references)
            + "\n\n"
            "Учитывай смысл речи и создавай визуально понятные сцены. "
            "Не используй временные метки: их здесь намеренно нет."
        ),
    }

    # Изображения не отправляем на этапе общего планирования.
    # Референсы передаются отдельно для каждого кадра.

    print("\nЭтап 1/2: Qwen создаёт общий план кадров...")

    content = ollama_chat(
        config,
        [
            {"role": "system", "content": system_prompt},
            user_message,
        ],
        response_format=StoryboardPlan.model_json_schema(),
    )

    plan = StoryboardPlan.model_validate_json(content)

    expected = [phrase["index"] for phrase in alignment["phrases"]]
    assigned = [
        index
        for shot in plan.shots
        for index in shot.phrase_indices
    ]

    if assigned != expected:
        raise ValueError(
            "Qwen распределила фразы неправильно.\n"
            f"Ожидались номера: {expected}\n"
            f"Получены номера: {assigned}\n"
            "Попробуй запустить программу ещё раз."
        )

    for shot in plan.shots:
        if shot.phrase_indices != list(
            range(shot.phrase_indices[0], shot.phrase_indices[-1] + 1)
        ):
            raise ValueError(
                f"{shot.shot_id}: фразы кадра должны идти подряд."
            )

        if len(set(shot.reference_images)) != len(shot.reference_images):
            shot.reference_images = list(dict.fromkeys(shot.reference_images))

        invalid = [
            index for index in shot.reference_images
            if index < 1 or index > len(references)
        ]
        if invalid:
            raise ValueError(
                f"{shot.shot_id}: неизвестные номера референсов: {invalid}"
            )
    for index, shot in enumerate(plan.shots, start=1):
        shot.shot_id = f"shot_{index:03d}"

    return plan


def assign_timing(plan, alignment):
    """
    Назначает каждому кадру непрерывный интервал.
    Границы соседних кадров проходят посередине паузы между фразами.
    Первый кадр начинается с 0, последний заканчивается в конце аудио.
    """
    phrases_by_id = {
        phrase["index"]: phrase for phrase in alignment["phrases"]
    }
    duration = alignment["duration"]
    shots = []

    for plan_shot in plan.shots:
        indices = plan_shot.phrase_indices
        first_phrase = phrases_by_id[indices[0]]
        last_phrase = phrases_by_id[indices[-1]]

        shots.append({
            "plan": plan_shot,
            "phrase_indices": indices,
            "start_seconds": first_phrase["start"],
            "end_seconds": last_phrase["end"],
            "narration_segment": " ".join(
                phrases_by_id[index]["text"] for index in indices
            ),
        })

    # Между кадрами делим паузы пополам, чтобы видео покрывало всё аудио.
    for index, shot in enumerate(shots):
        if index == 0:
            shot["start_seconds"] = 0.0
        else:
            previous = shots[index - 1]
            previous_phrase = phrases_by_id[previous["phrase_indices"][-1]]
            current_phrase = phrases_by_id[shot["phrase_indices"][0]]
            boundary = (
                previous_phrase["end"] + current_phrase["start"]
            ) / 2.0
            shot["start_seconds"] = boundary

        if index == len(shots) - 1:
            shot["end_seconds"] = duration
        else:
            current_phrase = phrases_by_id[shot["phrase_indices"][-1]]
            next_phrase = phrases_by_id[shots[index + 1]["phrase_indices"][0]]
            boundary = (
                current_phrase["end"] + next_phrase["start"]
            ) / 2.0
            shot["end_seconds"] = boundary

    result = []

    for item in shots:
        start = max(0.0, float(item["start_seconds"]))
        end = min(duration, float(item["end_seconds"]))

        if end <= start:
            raise ValueError(
                f"Некорректный интервал для кадра "
                f"{item['plan'].shot_id}: {start}–{end}"
            )

        plan_shot = item["plan"]

        result.append(Shot(
            shot_id=plan_shot.shot_id,
            start_seconds=round(start, 3),
            end_seconds=round(end, 3),
            duration_seconds=round(end - start, 3),
            phrase_indices=item["phrase_indices"],
            narration_segment=item["narration_segment"],
            visual_description=plan_shot.visual_description,
            action=plan_shot.action,
            location=plan_shot.location,
            camera=plan_shot.camera,
            mood=plan_shot.mood,
            image_prompt="",
            reference_images=plan_shot.reference_images,
            continuity_notes=plan_shot.continuity_notes,
        ))

    return Storyboard(
        title=plan.title,
        concept=plan.concept,
        visual_style=plan.visual_style,
        audio_duration_seconds=duration,
        shots=result,
    )


def generate_one_image_prompt(
    shot,
    storyboard,
    references,
    config,
    previous_shot=None,
):
    settings = config["llm"]

    system_prompt = """
Ты — специалист по созданию качественных промптов для Qwen-Image-2.1.

Сгенерируй один законченный image prompt на английском языке
для одного конкретного кадра.

Промпт должен описывать только то, что должно быть изображено:
персонажей, позы, действие, окружение, освещение, композицию,
ракурс, художественный стиль и визуальные детали.

Используй режиссёрское описание кадра как основной источник.
Сохраняй единый стиль всего видео. Если указан предыдущий кадр,
учитывай его только для визуальной непрерывности, не копируя сцену.

Если приложены референсы, используй только те, которые перечислены
в контексте этого кадра. Не пытайся описывать лицо персонажа заново,
если его внешность задаётся референсом. Опиши сцену, действие,
позу, одежду при необходимости, освещение и композицию.

Не упоминай секунды, длительность, таймкоды, номера фраз,
названия файлов или инструкции по монтажу.
Не добавляй объяснения, заголовки, кавычки, Markdown или варианты.
Верни только готовый английский промпт одним текстовым блоком.
"""

    context = {
        "overall_visual_style": storyboard.visual_style,
        "overall_concept": storyboard.concept,
        "shot_id": shot.shot_id,
        "narration_meaning": shot.narration_segment,
        "visual_description": shot.visual_description,
        "action": shot.action,
        "location": shot.location,
        "camera": shot.camera,
        "mood": shot.mood,
        "continuity_notes": shot.continuity_notes,
        "reference_context": build_reference_context(
            references, shot.reference_images
        ),
    }

    if previous_shot is not None:
        context["previous_shot_for_continuity"] = {
            "visual_description": previous_shot.visual_description,
            "action": previous_shot.action,
            "location": previous_shot.location,
            "continuity_notes": previous_shot.continuity_notes,
        }

    user_message = {
        "role": "user",
        "content": (
            "Создай image prompt только для этого кадра.\n\n"
            + json.dumps(context, ensure_ascii=False, indent=2)
        ),
    }

    selected_refs = [
        ref for ref in references
        if ref["index"] in set(shot.reference_images)
    ]
    if selected_refs:
        user_message["images"] = [
            ref["path"] for ref in selected_refs
        ]

    return ollama_chat(
        config,
        [
            {"role": "system", "content": system_prompt},
            user_message,
        ],
    )


def storyboard_to_dict(storyboard):
    return storyboard.model_dump(mode="json")


def save_project(project_dir, project_data):
    project_dir.mkdir(parents=True, exist_ok=True)
    output_path = project_dir / "storyboard.json"
    temporary_path = project_dir / "storyboard.json.tmp"

    with temporary_path.open("w", encoding="utf-8") as file:
        json.dump(
            project_data,
            file,
            ensure_ascii=False,
            indent=2,
        )

    temporary_path.replace(output_path)
    return output_path


def save_individual_prompt(project_dir, shot):
    prompts_dir = project_dir / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)

    path = prompts_dir / f"{shot.shot_id}.txt"
    path.write_text(shot.image_prompt.strip() + "\n", encoding="utf-8")


def print_storyboard(storyboard):
    print("\n" + "=" * 70)
    print(f"НАЗВАНИЕ: {storyboard.title}")
    print(f"КОНЦЕПЦИЯ: {storyboard.concept}")
    print(f"ВИЗУАЛЬНЫЙ СТИЛЬ: {storyboard.visual_style}")
    print("=" * 70)
    print(f"Длительность аудио: {storyboard.audio_duration_seconds:.3f} сек.")
    print(f"Количество кадров: {len(storyboard.shots)}")

    for shot in storyboard.shots:
        print("\n" + "-" * 70)
        print(
            f"{shot.shot_id} | "
            f"{shot.start_seconds:.3f}–{shot.end_seconds:.3f} сек. | "
            f"длительность {shot.duration_seconds:.3f} сек."
        )
        print(f"Фразы: {shot.phrase_indices}")
        print(f"Озвучка: {shot.narration_segment}")
        print(f"Визуал: {shot.visual_description}")
        print(f"Действие: {shot.action}")
        print(f"Локация: {shot.location}")
        print(f"Камера: {shot.camera}")
        print(f"Настроение: {shot.mood}")
        print(f"Референсы: {shot.reference_images}")
        print(f"Промпт:\n{shot.image_prompt or '(ещё не создан)'}")


def review_storyboard(storyboard, project_data, project_dir):
    print("\nРЕЖИМ ПРОВЕРКИ")
    print("Enter — оставить промпт.")
    print("e — изменить промпт.")
    print("q — закончить проверку.")

    for shot in storyboard.shots:
        print("\n" + "-" * 70)
        print(
            f"{shot.shot_id} | "
            f"{shot.start_seconds:.2f}–{shot.end_seconds:.2f} сек."
        )
        print(f"Озвучка: {shot.narration_segment}")
        print(f"Текущий промпт:\n{shot.image_prompt}")

        choice = input("\nДействие [Enter/e/q]: ").strip().lower()

        if choice == "q":
            break

        if choice == "e":
            print("Введи новый промпт. Пустая строка отменяет изменение.")
            new_prompt = input("> ").strip()

            if new_prompt:
                shot.image_prompt = new_prompt
                save_individual_prompt(project_dir, shot)

        project_data["storyboard"] = storyboard_to_dict(storyboard)
        save_project(project_dir, project_data)


def main():
    config = load_config()
    alignment = load_alignment()
    audio_path = resolve_audio_path(alignment)

    print("=" * 70)
    print("VIDEO DIRECTOR")
    print("=" * 70)
    print(f"Файл выравнивания: {ALIGNMENT_PATH}")
    print(f"Язык речи: {alignment['language']}")
    print(f"Фраз: {len(alignment['phrases'])}")
    print(f"Слов: {alignment['word_count']}")
    print(f"Длительность аудио: {alignment['duration']:.3f} сек.")
    print(f"Аудиофайл: {audio_path or 'путь не найден'}")
    print("stsenariy.txt не используется.")

    print("\n1. Автоматический режим")
    print("2. Режим проверки и редактирования промптов")

    while True:
        mode = input("\nВыбери режим [1/2]: ").strip()
        if mode in ("1", "2"):
            break
        print("Введи 1 или 2.")

    references = read_references(config)

    plan = create_storyboard_plan(
        alignment=alignment,
        references=references,
        config=config,
    )

    storyboard = assign_timing(plan, alignment)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    project_id = timestamp

    output_config = config.get("output", {})
    output_root = ROOT / output_config.get("directory", "projects")
    project_dir = output_root / project_id
    project_dir.mkdir(parents=True, exist_ok=True)

    project_data = {
        "project_id": project_id,
        "mode": "automatic" if mode == "1" else "review",
        "source": {
            "alignment_file": str(ALIGNMENT_PATH),
            "audio_file": str(audio_path) if audio_path else alignment["audio"],
            "language": alignment["language"],
            "duration_seconds": alignment["duration"],
            "phrase_count": len(alignment["phrases"]),
            "word_count": alignment["word_count"],
        },
        "references": references,
        "approved": False,
        "prompt_generation": {
            "method": "one_ollama_request_per_shot",
            "completed": 0,
            "total": len(storyboard.shots),
        },
        "storyboard": storyboard_to_dict(storyboard),
    }

    # Сохраняем план до генерации промптов, чтобы он не потерялся.
    save_project(project_dir, project_data)

    print("\nЭтап 2/2: генерирую промпты по одному кадру.")
    print("После каждого ответа сохраняю результат на диск.")

    for index, shot in enumerate(storyboard.shots):
        print("\n" + "-" * 70)
        print(
            f"[{index + 1}/{len(storyboard.shots)}] "
            f"{shot.shot_id}: "
            f"{shot.start_seconds:.2f}–{shot.end_seconds:.2f} сек."
        )

        previous_shot = storyboard.shots[index - 1] if index > 0 else None

        # Каждый кадр — отдельный запрос Ollama.
        shot.image_prompt = generate_one_image_prompt(
            shot=shot,
            storyboard=storyboard,
            references=references,
            config=config,
            previous_shot=previous_shot,
        )

        save_individual_prompt(project_dir, shot)

        project_data["prompt_generation"]["completed"] = index + 1
        project_data["storyboard"] = storyboard_to_dict(storyboard)
        save_project(project_dir, project_data)

        print("Промпт сохранён:")
        print(project_dir / "prompts" / f"{shot.shot_id}.txt")
        print(shot.image_prompt)

    if mode == "2":
        review_storyboard(storyboard, project_data, project_dir)

    project_data["storyboard"] = storyboard_to_dict(storyboard)
    project_data["approved"] = mode == "1"
    output_path = save_project(project_dir, project_data)

    print("\n" + "=" * 70)
    print("РАСКАДРОВКА ГОТОВА")
    print(f"Кадров: {len(storyboard.shots)}")
    print(f"Длительность: {storyboard.audio_duration_seconds:.3f} сек.")
    print(f"Проект: {project_dir}")
    print(f"Storyboard: {output_path}")
    print(f"Промпты: {project_dir / 'prompts'}")
    print("Генерация изображений и сборка видео пока не запускались.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nОперация отменена. Уже сохранённые данные останутся на диске.")
    except Exception as error:
        print(f"\nОШИБКА: {error}")
        raise
