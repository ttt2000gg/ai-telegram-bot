import argparse
import copy
import json
import mimetypes
import time
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parent
CONFIG_PATH = ROOT / "config.yaml"
DEFAULT_PROJECT = ROOT / "projects" / "20261024_100955"
def resolve_reference_path(raw_path):
    path = Path(raw_path).expanduser()

    # Сначала используем указанный путь, если он существует.
    if path.is_file():
        return path.resolve()

    # Если в JSON сохранился старый абсолютный путь
    # с другого компьютера, проверяем файл рядом с main.py.
    candidates = [
        ROOT / path.name,
        PROJECT_ROOT / path.name,
    ]

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()

    tried = "\n".join(str(p) for p in candidates)
    raise FileNotFoundError(
        f"Не найден файл референса: {raw_path}\n"
        f"Дополнительно проверены:\n{tried}"
    )
NODES = {
    "save": "461",
    "reference": "470",
    "encoder": "459:474",
    "latent_switch": "459:468",
    "sampler": "459:458",
}


def load_config():
    if not CONFIG_PATH.exists():
        return {}

    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_json(path):
    with Path(path).open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    path = Path(path)
    temp_path = path.with_suffix(path.suffix + ".tmp")

    with temp_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    temp_path.replace(path)


def load_project(project_dir):
    storyboard_path = project_dir / "storyboard.json"

    if not storyboard_path.is_file():
        raise FileNotFoundError(
            f"Не найден storyboard.json:\n{storyboard_path}"
        )

    data = load_json(storyboard_path)

    # Поддерживаем оба варианта:
    # 1. storyboard.json содержит непосредственно раскадровку.
    # 2. storyboard.json содержит объект проекта с ключом storyboard.
    if isinstance(data.get("storyboard"), dict):
        storyboard = data["storyboard"]
    else:
        storyboard = data

    shots = storyboard.get("shots")

    if not isinstance(shots, list) or not shots:
        raise ValueError(
            "В storyboard.json отсутствует непустой список shots."
        )

    return data, storyboard, storyboard_path


def load_references(project_data):
    references = project_data.get("references", [])

    if not isinstance(references, list):
        return []

    result = []

    for position, ref in enumerate(references, start=1):
        if not isinstance(ref, dict):
            continue

        result.append({
            **ref,
            "index": int(ref.get("index", position)),
        })

    return result


def get_shot_prompt(shot, project_dir):
    prompt = str(shot.get("image_prompt", "")).strip()

    if prompt:
        return prompt

    shot_id = str(shot.get("shot_id", "")).strip()

    if shot_id:
        prompt_path = project_dir / "prompts" / f"{shot_id}.txt"

        if prompt_path.is_file():
            prompt = prompt_path.read_text(
                encoding="utf-8"
            ).strip()

    if not prompt:
        raise ValueError(
            f"Для кадра {shot_id or '(без ID)'} "
            "не найден image_prompt и нет соответствующего файла prompts/*.txt."
        )

    return prompt


def load_workflow(config):
    comfy = config.get("comfyui", {})

    workflow_path = Path(
        comfy.get(
            "workflow_path",
            "workflows/qwen_imgtoimg_api.json",
        )
    ).expanduser()

    if not workflow_path.is_absolute():
        workflow_path = PROJECT_ROOT / workflow_path

    if not workflow_path.is_file():
        raise FileNotFoundError(
            f"Не найден ComfyUI API-workflow:\n{workflow_path}\n"
            "Проверь comfyui.workflow_path в config.yaml."
        )

    workflow = load_json(workflow_path)

    for name, node_id in NODES.items():
        if node_id not in workflow:
            raise KeyError(
                f"В workflow нет узла {node_id} ({name}). "
                "Нужен экспортированный API-workflow."
            )

    return workflow

def upload_image(client, image_path):
    image_path = resolve_reference_path(image_path)
    mime = mimetypes.guess_type(image_path.name)[0] or "image/png"

    with image_path.open("rb") as f:
        response = client.post(
            "/upload/image",
            data={"overwrite": "true"},
            files={
                "image": (image_path.name, f, mime)
            },
        )

    response.raise_for_status()
    result = response.json()

    name = result["name"]
    subfolder = result.get("subfolder", "")

    return f"{subfolder}/{name}" if subfolder else name


def prepare_workflow(
    template,
    shot,
    prompt,
    uploaded_reference,
    project_id,
    shot_number,
    config,
):
    workflow = copy.deepcopy(template)

    encoder = workflow[NODES["encoder"]].setdefault("inputs", {})

    # Используем промпт из уже созданной раскадровки.
    encoder["prompt"] = prompt
    encoder["negative_prompt"] = ""

    # true выбирает EmptyLatentImage в текущем workflow.
    workflow[NODES["latent_switch"]].setdefault(
        "inputs", {}
    )["switch"] = True

    # Удаляем изображения, которые могли остаться в шаблоне.
    encoder.pop("images.image_1", None)
    encoder.pop("images.image_2", None)

    # Референс используется только тогда, когда он указан у кадра.
    if uploaded_reference:
        ref_node_id = NODES["reference"]

        workflow[ref_node_id].setdefault("inputs", {})[
            "image"
        ] = uploaded_reference

        encoder["images.image_1"] = [ref_node_id, 0]

    # Уникальное имя файла на каждый кадр.
    save_inputs = workflow[NODES["save"]].setdefault("inputs", {})
    save_inputs["filename_prefix"] = (
        f"video_director/{project_id}/shot_{shot_number:03d}"
    )

    # При желании можно указать seed в config.yaml.
    seed = config.get("comfyui", {}).get("seed")

    if seed is not None and NODES["sampler"] in workflow:
        workflow[NODES["sampler"]].setdefault(
            "inputs", {}
        )["seed"] = int(seed)

    return workflow


def find_image(history_item):
    outputs = history_item.get("outputs", {})

    save_output = outputs.get(NODES["save"], {})
    images = save_output.get("images", [])

    if not images:
        for output in outputs.values():
            images = output.get("images", [])
            if images:
                break

    if not images:
        status = history_item.get("status", {})

        raise RuntimeError(
            "ComfyUI не вернул изображение.\n"
            + json.dumps(
                status.get("messages", []),
                ensure_ascii=False,
                indent=2,
            )
        )

    return images[0]


def wait_for_image(client, prompt_id, timeout_seconds):
    started = time.monotonic()

    while time.monotonic() - started < timeout_seconds:
        response = client.get(f"/history/{prompt_id}")
        response.raise_for_status()

        history = response.json()

        if prompt_id in history:
            item = history[prompt_id]
            status = item.get("status", {})
            status_string = status.get("status_str", "")

            if status.get("completed") or status_string == "success":
                return find_image(item)

            if status_string == "error":
                raise RuntimeError(
                    "Ошибка ComfyUI:\n"
                    + json.dumps(
                        status.get("messages", []),
                        ensure_ascii=False,
                        indent=2,
                    )
                )

        time.sleep(2)

    raise TimeoutError(
        f"ComfyUI не завершил задачу за {timeout_seconds} секунд."
    )


def download_image(client, image_info, output_path):
    response = client.get(
        "/view",
        params={
            "filename": image_info["filename"],
            "subfolder": image_info.get("subfolder", ""),
            "type": image_info.get("type", "output"),
        },
    )
    response.raise_for_status()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(response.content)

    if output_path.stat().st_size == 0:
        raise RuntimeError(f"Сохранён пустой файл: {output_path}")


def generate_images(project_dir, force=False):
    config = load_config()
    comfy_config = config.get("comfyui", {})

    comfy_url = comfy_config.get(
        "url",
        "http://127.0.0.1:8188",
    ).rstrip("/")

    timeout_seconds = int(
        comfy_config.get("timeout_seconds", 1800)
    )

    project_dir = project_dir.expanduser().resolve()

    project_data, storyboard, storyboard_path = load_project(
        project_dir
    )

    references = load_references(project_data)
    workflow_template = load_workflow(config)

    project_id = str(
        project_data.get("project_id", project_dir.name)
    )

    images_dir = project_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    image_records = project_data.setdefault("generated_images", {})

    print("=" * 70)
    print("COMFYUI IMAGE GENERATOR")
    print("=" * 70)
    print(f"Проект: {project_dir}")
    print(f"Кадров: {len(storyboard['shots'])}")
    print(f"Референсов: {len(references)}")
    print(f"ComfyUI: {comfy_url}")
    print(f"Изображения: {images_dir}")

    with httpx.Client(
        base_url=comfy_url,
        timeout=httpx.Timeout(
            60.0,
            read=60.0,
            write=60.0,
        ),
    ) as client:

        response = client.get("/system_stats")
        response.raise_for_status()

        for index, shot in enumerate(storyboard["shots"], start=1):
            shot_id = str(shot.get("shot_id", f"shot_{index:03d}"))
            output_path = images_dir / f"shot_{index:03d}.png"

            prompt = get_shot_prompt(shot, project_dir)
            selected_refs = shot.get("reference_images", []) or []

            if len(selected_refs) > 1:
                raise ValueError(
                    f"{shot_id}: поддерживается максимум один референс."
                )

            if selected_refs:
                ref_index = int(selected_refs[0])

                matching_refs = [
                    ref for ref in references
                    if ref["index"] == ref_index
                ]

                if not matching_refs:
                    raise ValueError(
                        f"{shot_id}: референс №{ref_index} "
                        "не найден в storyboard.json проекта."
                    )

                reference = matching_refs[0]
            else:
                reference = None

            record = image_records.get(shot_id, {})

            if (
                not force
                and output_path.is_file()
                and output_path.stat().st_size > 0
                and record.get("status") == "completed"
            ):
                print(
                    f"\n[{index}/{len(storyboard['shots'])}] "
                    f"{shot_id}: уже готов, пропускаю."
                )
                continue

            print(f"\n[{index}/{len(storyboard['shots'])}] {shot_id}")
            print(f"Референс: {reference['path'] if reference else 'нет'}")
            print(f"Промпт: {prompt}")

            try:
                uploaded_reference = None

                if reference:
                    uploaded_reference = upload_image(
                        client,
                        reference["path"],
                    )

                workflow = prepare_workflow(
                    template=workflow_template,
                    shot=shot,
                    prompt=prompt,
                    uploaded_reference=uploaded_reference,
                    project_id=project_id,
                    shot_number=index,
                    config=config,
                )

                image_records[shot_id] = {
                    "status": "generating",
                    "path": str(output_path.relative_to(project_dir)),
                    "reference_images": selected_refs,
                    "prompt": prompt,
                }
                save_json(storyboard_path, project_data)

                response = client.post(
                    "/prompt",
                    json={"prompt": workflow},
                )
                response.raise_for_status()

                result = response.json()
                prompt_id = result.get("prompt_id")

                if not prompt_id:
                    raise RuntimeError(
                        "ComfyUI не вернул prompt_id:\n"
                        + json.dumps(result, ensure_ascii=False)
                    )

                print(f"ComfyUI prompt_id: {prompt_id}")

                image_info = wait_for_image(
                    client,
                    prompt_id,
                    timeout_seconds,
                )

                download_image(client, image_info, output_path)

                image_records[shot_id] = {
                    "status": "completed",
                    "path": str(output_path.relative_to(project_dir)),
                    "reference_images": selected_refs,
                    "prompt": prompt,
                }
                save_json(storyboard_path, project_data)

                print(f"Сохранено: {output_path}")

            except Exception as error:
                image_records[shot_id] = {
                    "status": "failed",
                    "path": str(output_path.relative_to(project_dir)),
                    "reference_images": selected_refs,
                    "prompt": prompt,
                    "error": str(error),
                }
                save_json(storyboard_path, project_data)

                print(f"\nОШИБКА на кадре {shot_id}: {error}")
                print("Прогресс сохранён. Готовые кадры останутся на диске.")
                raise

    print("\nГенерация завершена.")
    print(f"Результаты: {images_dir}")
    print(f"Проект: {storyboard_path}")


def main():
    parser = argparse.ArgumentParser(
        description="Генерация изображений из существующей раскадровки."
    )

    parser.add_argument(
        "project",
        nargs="?",
        default=str(DEFAULT_PROJECT),
        help="Путь к папке проекта.",
    )

    parser.add_argument(
        "--force",
        action="store_true",
        help="Перегенерировать даже уже готовые кадры.",
    )

    args = parser.parse_args()

    generate_images(
        project_dir=Path(args.project),
        force=args.force,
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nОперация отменена.")
    except Exception as error:
        print(f"\nОШИБКА: {error}")
        raise
