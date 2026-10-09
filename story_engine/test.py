import json
from pathlib import Path

root = Path("projects/the_forgotten_diary")
errors = []

def load_json(name):
    path = root / name
    if not path.exists():
        errors.append(f"Отсутствует файл: {path}")
        return None
    try:
        with path.open(encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        errors.append(f"Ошибка чтения {path}: {e}")
        return None

def get_items(data, key):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        value = data.get(key, [])
        if isinstance(value, list):
            return value
    return []

story = load_json("story.json")
characters_data = load_json("characters.json")
locations_data = load_json("locations.json")
scenes_data = load_json("scenes.json")

characters = get_items(characters_data, "items")
locations = get_items(locations_data, "items")
scenes = get_items(scenes_data, "scenes")

character_ids = {
    x["id"] for x in characters
    if isinstance(x, dict) and "id" in x
}
location_ids = {
    x["id"] for x in locations
    if isinstance(x, dict) and "id" in x
}

print("=== ПРОВЕРКА ПРОЕКТА ===")

if isinstance(story, dict):
    print(f"Название: {story.get('title', 'не указано')}")
    duration_minutes = story.get("duration_minutes", 0)
else:
    print("Не удалось прочитать описание истории.")
    duration_minutes = 0

print(f"Персонажей: {len(characters)}")
print(f"Локаций: {len(locations)}")
print(f"Сцен: {len(scenes)}")
print()

total_shots = 0
total_seconds = 0

for scene in scenes:
    if not isinstance(scene, dict):
        errors.append("Обнаружена сцена неправильного формата.")
        continue

    sid = scene.get("id", "unknown")

    if scene.get("location_id") not in location_ids:
        errors.append(
            f"{sid}: неизвестная локация {scene.get('location_id')}"
        )

    for cid in scene.get("character_ids", []):
        if cid not in character_ids:
            errors.append(f"{sid}: неизвестный персонаж {cid}")

    shot_path = root / "shots" / f"{sid}.json"

    if not shot_path.exists():
        errors.append(f"{sid}: отсутствует файл {shot_path}")
        continue

    try:
        with shot_path.open(encoding="utf-8") as f:
            shot_data = json.load(f)
    except Exception as e:
        errors.append(f"{sid}: ошибка чтения кадров: {e}")
        continue

    shots = get_items(shot_data, "shots")
    duration = 0

    for shot in shots:
        if not isinstance(shot, dict):
            errors.append(f"{sid}: кадр имеет неправильный формат")
            continue

        duration += shot.get("duration_seconds", 0)

        if shot.get("scene_id") != sid:
            errors.append(
                f"{sid}: неверный scene_id в кадре {shot.get('id')}"
            )

        for line in shot.get("dialogue", []):
            if line.get("character_id") not in character_ids:
                errors.append(
                    f"{shot.get('id')}: неизвестный персонаж в диалоге"
                )

    total_shots += len(shots)
    total_seconds += duration
    print(f"{sid}: {len(shots)} кадров, {duration} секунд")

print(f"\nВсего кадров: {total_shots}")
print(f"Суммарная длительность кадров: {total_seconds} секунд")
print(f"Целевая длительность эпизода: {duration_minutes * 60} секунд")

print("\n=== РЕЗУЛЬТАТ ===")
if errors:
    print(f"Найдено проблем: {len(errors)}")
    for error in errors:
        print(f"- {error}")
else:
    print("Ошибок в ссылках и структуре не найдено.")
