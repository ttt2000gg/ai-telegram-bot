import json
import re
from pathlib import Path

import ollama
from pydantic import BaseModel

from schemas import (
    Story,
    Character,
    Location,
    SceneList,
    ShotList,
)

from prompts import (
    STORY_PROMPT,
    CHARACTERS_PROMPT,
    LOCATIONS_PROMPT,
    SCENES_PROMPT,
    SHOTS_PROMPT,
)

MODEL = "hermes3:8b"
client = ollama.Client(timeout=180)
BASE_DIR = Path(__file__).parent / "projects"

def save_json(path: Path, data: BaseModel | list | dict) -> None:
    """Сохраняет Pydantic-модели и обычные данные в JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)

    if isinstance(data, BaseModel):
        content = data.model_dump(mode="json")
    elif isinstance(data, list):
        content = [
            item.model_dump(mode="json")
            if isinstance(item, BaseModel)
            else item
            for item in data
        ]
    else:
        content = data

    path.write_text(
        json.dumps(content, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def ask_qwen(
    system_prompt: str,
    user_prompt: str,
    schema: type[BaseModel],
) -> BaseModel:
    """Запрашивает структурированный результат у Ollama с одной повторной попыткой."""

    print(f"\n[QWEN] Генерирую {schema.__name__}...")

    json_schema = schema.model_json_schema()
    last_error = None

    for attempt in range(1, 3):
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        if attempt == 2:
            print("[RETRY] Повторная попытка с более строгими инструкциями...")

            messages.append({
                "role": "user",
                "content": (
                    "Предыдущая попытка не прошла проверку. "
                    "Создай результат заново, строго соблюдая JSON-схему. "
                    "Не повторяй предложения. Пиши кратко. "
                    "Соблюдай ограничения длины строк и списков. "
                    "Обязательно заверши весь JSON: закрой строки, "
                    "массивы и объекты. Не добавляй Markdown."
                ),
            })

        try:
            response = client.chat(
                model=MODEL,
                messages=messages,
                format=json_schema,
                options={
                    "temperature": 0.3,
                    "num_predict": 1600 if attempt == 1 else 2200,
                    "num_ctx": 4096,
                },
            )

            raw = response.message.content or ""
            done_reason = getattr(response, "done_reason", None)

            if done_reason == "length":
                raise ValueError(
                    "Генерация остановлена из-за достижения лимита токенов."
                )

            result = schema.model_validate_json(raw)

            print(f"[OK] {schema.__name__} создан.")
            return result

        except Exception as exc:
            last_error = exc
            print(
                f"[WARN] Попытка {attempt}/2 не удалась: "
                f"{type(exc).__name__}: {str(exc)[:300]}"
            )

    raise RuntimeError(
        f"Не удалось получить корректный JSON для {schema.__name__} "
        f"после 2 попыток. Последняя ошибка: {last_error}"
    ) from last_error



def slugify(text: str) -> str:
    """Создаёт простой идентификатор папки проекта."""
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9_-]+", "_", text)
    text = text.strip("_")
    return text[:60] or "anime_project"


def generate_project(idea: str) -> Path:
    # 1. Создаём концепцию истории.
    concept = ask_qwen(
        STORY_PROMPT,
        f"Идея пользователя:\n{idea}",
        Story,
    )

    project_name = slugify(concept.title)
    project_dir = BASE_DIR / project_name

    # Не перезаписываем случайно существующий проект.
    if project_dir.exists():
        raise FileExistsError(
            f"Проект уже существует: {project_dir}\n"
            "Измени название истории или переименуй старую папку."
        )

    project_dir.mkdir(parents=True)

    save_json(project_dir / "story.json", concept)

    # 2. Генерируем персонажей и локации.
    # Они должны иметь стабильные ID для ссылок из сцен.
    characters = ask_qwen(
        STORY_PROMPT,
        (
            "На основе идеи создай персонажей и локации.\n"
            "Верни только список персонажей в формате Character.\n\n"
            f"Идея:\n{idea}\n\n"
            f"Концепция:\n{concept.model_dump_json(indent=2)}"
        ),
        CharacterCollection,
    )

    locations = ask_qwen(
        STORY_PROMPT,
        (
            "На основе идеи создай локации.\n"
            "Верни только список локаций в формате Location.\n\n"
            f"Идея:\n{idea}\n\n"
            f"Концепция:\n{concept.model_dump_json(indent=2)}"
        ),
        LocationCollection,
    )

    save_json(project_dir / "characters.json", characters.items)
    save_json(project_dir / "locations.json", locations.items)

    # 3. Планируем сцены.
    scene_context = {
        "story": concept.model_dump(mode="json"),
        "characters": characters.model_dump(mode="json"),
        "locations": locations.model_dump(mode="json"),
    }

    scenes = ask_qwen(
        SCENES_PROMPT,
        (
            "Создай полный план сцен для этого эпизода.\n\n"
            f"{json.dumps(scene_context, ensure_ascii=False, indent=2)}"
        ),
        SceneList,
    )

    # Проверяем ссылки на существующих персонажей и локации.
    character_ids = {item.id for item in characters.items}
    location_ids = {item.id for item in locations.items}

    for scene in scenes.scenes:
        if scene.location_id not in location_ids:
            raise ValueError(
                f"Сцена {scene.id} ссылается на неизвестную "
                f"локацию: {scene.location_id}"
            )

        unknown = set(scene.character_ids) - character_ids
        if unknown:
            raise ValueError(
                f"Сцена {scene.id} ссылается на неизвестных "
                f"персонажей: {sorted(unknown)}"
            )

    # Распределяем длительность эпизода между сценами.
    target_duration = concept.duration_minutes * 60

    if not scenes.scenes:
        raise ValueError("Модель не создала ни одной сцены.")

    # Используем оценки модели как пропорции,
    # но гарантируем точную сумму длительности сцен.
    weights = [
        max(1, scene.estimated_duration_seconds)
        for scene in scenes.scenes
    ]
    total_weight = sum(weights)

    durations = [
        round(target_duration * weight / total_weight)
        for weight in weights
    ]

    # Устраняем погрешность округления.
    durations[-1] += target_duration - sum(durations)

    for scene, duration in zip(scenes.scenes, durations):
        scene.estimated_duration_seconds = duration
        print(f"[PLAN] {scene.id}: цель {duration} сек.")
    save_json(project_dir / "scenes.json", scenes)

    # 4. Для каждой сцены отдельно создаём shots.
    shots_dir = project_dir / "shots"
    shots_dir.mkdir()

    for scene in scenes.scenes:
        print(f"\n[SCENE] {scene.id}: {scene.title}")

        scene_characters = [
            character.model_dump(mode="json")
            for character in characters.items
            if character.id in scene.character_ids
        ]

        scene_location = next(
            location.model_dump(mode="json")
            for location in locations.items
            if location.id == scene.location_id
        )

        shot_context = {
            "story": concept.model_dump(mode="json"),
            "scene": scene.model_dump(mode="json"),
            "characters": scene_characters,
            "location": scene_location,
        }

        shot_request = (
            "Разбей эту сцену на shots.\n\n"
            f"{json.dumps(shot_context, ensure_ascii=False, indent=2)}"
        )

        target_scene_duration = scene.estimated_duration_seconds
        shots = None


        for timing_attempt in range(1, 4):
            if timing_attempt > 1:
                actual_previous = sum(
                    shot.duration_seconds for shot in shots.shots
                )
                difference = target_scene_duration - actual_previous

                print(
                    f"[TIMING RETRY] {scene.id}: "
                    f"не хватает {difference} сек. "
                    f"Попытка {timing_attempt}/3"
                )

                retry_request = (
                    f"{shot_request}\n\n"
                    "ПРЕДЫДУЩАЯ ВЕРСИЯ НЕ ПРОШЛА ПРОВЕРКУ ДЛИТЕЛЬНОСТИ.\n"
                    f"Целевая длительность сцены: "
                    f"{target_scene_duration} секунд.\n"
                    f"Предыдущая длительность: "
                    f"{actual_previous} секунд.\n"
                    f"Разница: {difference} секунд.\n"
                    "Создай НОВЫЙ полный список shots для этой сцены. "
                    "Сумма duration_seconds должна быть максимально "
                    "близка к целевой длительности, отклонение не более "
                    "2 секунд. Сохрани причинно-следственную связь "
                    "и не повторяй одно действие искусственно."
                )
            else:
                retry_request = (
                    f"{shot_request}\n\n"
                    f"Целевая суммарная длительность: "
                    f"{target_scene_duration} секунд. "
                    "Сумма duration_seconds всех shots должна отличаться "
                    "от цели не более чем на 2 секунды."
                )

            shots = ask_qwen(
                SHOTS_PROMPT,
                retry_request,
                ShotList,
            )

            actual_duration = sum(
                shot.duration_seconds for shot in shots.shots
            )

            print(
                f"[TIMING] {scene.id}: "
                f"цель {target_scene_duration} сек., "
                f"получено {actual_duration} сек."
            )

            if abs(actual_duration - target_scene_duration) <= 2:
                break

            if timing_attempt == 3:
                print(
                    f"[WARN] {scene.id}: не удалось попасть "
                    "в целевую длительность за 3 попытки."
                )

        for shot in shots.shots:
            if shot.scene_id != scene.id:
                raise ValueError(
                    f"Shot {shot.id} ссылается на неверную сцену: "
                    f"{shot.scene_id}"
                )

            unknown_dialogue_ids = {
                line.character_id for line in shot.dialogue
            } - character_ids

            if unknown_dialogue_ids:
                raise ValueError(
                    f"Shot {shot.id} содержит неизвестных персонажей "
                    f"в диалогах: {sorted(unknown_dialogue_ids)}"
                )

        save_json(
            shots_dir / f"{scene.id}.json",
            shots,
        )

    # Проверяем длительность после генерации всех сцен.
    total_shots_seconds = 0

    for completed_scene in scenes.scenes:
        shot_path = shots_dir / f"{completed_scene.id}.json"

        with shot_path.open(encoding="utf-8") as f:
            shot_data = json.load(f)

        scene_shots = shot_data.get("shots", [])
        total_shots_seconds += sum(
            shot["duration_seconds"] for shot in scene_shots
        )

    target_total_seconds = concept.duration_minutes * 60

    print(
        f"\\n[PROJECT TIMING] Цель: {target_total_seconds} сек.; "
        f"фактически: {total_shots_seconds} сек."
    )

    if abs(total_shots_seconds - target_total_seconds) > 2:
        print(
            "[WARN] Проект сохранён, но его длительность "
            "не соответствует целевой."
        )

    print("\n[DONE] Проект создан:")
    print(project_dir.resolve())

    return project_dir


class CharacterCollection(BaseModel):
    items: list[Character]


class LocationCollection(BaseModel):
    items: list[Location]


def main():
    print("=== AI Anime Story Engine ===")
    print("Введи идею будущего эпизода.")
    print("Для выхода нажми Ctrl+C.\n")

    idea = input("Твоя идея: ").strip()

    if not idea:
        print("Ошибка: идея не может быть пустой.")
        return

    generate_project(idea)


if __name__ == "__main__":
    main()
