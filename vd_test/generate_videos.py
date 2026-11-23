import argparse
import copy
import json
import mimetypes
import time
from pathlib import Path
import subprocess
import httpx
import yaml

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"


def load_json(path):
    with Path(path).open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_config():
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def upload_image(client, path):
    path = Path(path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Референс не найден: {path}")
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    with path.open("rb") as f:
        r = client.post("/upload/image", data={"overwrite": "true"}, files={"image": (path.name, f, mime)})
    r.raise_for_status()
    data = r.json()
    name = data["name"]
    subfolder = data.get("subfolder", "")
    return f"{subfolder}/{name}" if subfolder else name


def load_workflow(path):
    if not path.is_file():
        raise FileNotFoundError(f"Не найден API-workflow: {path}")
    workflow = load_json(path)
    required = ["92", "132", "136", "137", "138", "130"]
    missing = [n for n in required if n not in workflow]
    if missing:
        raise ValueError(f"В API-workflow отсутствуют узлы: {', '.join(missing)}")
    return workflow


def prompt_for_shot(shot, project_dir):
    prompt = str(shot.get("video_prompt", "")).strip()
    if not prompt:
        p = project_dir / "prompts" / f"{shot.get('shot_id', '')}.txt"
        if p.is_file():
            prompt = p.read_text(encoding="utf-8").strip()
    if not prompt:
        raise ValueError(f"Для {shot.get('shot_id')} нет video_prompt или prompts/*.txt")
    return prompt


def prepare_workflow(template, prompt, duration, uploaded_refs, config, prefix):
    wf = copy.deepcopy(template)
    # Узел 138 — текстовый prompt.
    wf["138"]["inputs"]["value"] = prompt
    # Узел 132 — duration; math node 131 преобразует секунды в допустимое число кадров.
    wf["132"]["inputs"]["value"] = float(duration)
    # Уникальный префикс сохраняет результат каждого клипа отдельно.
    wf["92"]["inputs"]["filename_prefix"] = prefix

    # Переключатель 146: false = обычный режим, true = 4-step LoRA.
    use_lora = bool(config.get("comfyui", {}).get("use_4step_lora", False))
    if "146" in wf:
        wf["146"].setdefault("inputs", {})["value"] = use_lora

    # Первый референс подключён в исходном workflow через узел 137.
    # Второй подключаем отдельным LoadImage и динамическим входом ref_image_1.
    if uploaded_refs:
        wf["137"]["inputs"]["image"] = uploaded_refs[0]
        wf["136"]["inputs"]["ref_images.ref_image_0"] = ["137", 0]
    else:
        # Убираем подключение референса, если пользователь его не выбрал.
        wf["136"]["inputs"].pop("ref_images.ref_image_0", None)

    if len(uploaded_refs) >= 2:
        wf["150"] = {
            "inputs": {"image": uploaded_refs[1]},
            "class_type": "LoadImage",
            "_meta": {"title": "Load second reference"},
        }
        wf["136"]["inputs"]["ref_images.ref_image_1"] = ["150", 0]
    else:
        wf["136"]["inputs"].pop("ref_images.ref_image_1", None)
        wf.pop("150", None)

    # Убираем аудио с итогового видео: генератор всё ещё может создать аудиолатенты,
    # но FFmpeg ниже гарантированно удалит звуковую дорожку.
    return wf


def find_video(history_item, save_node_id="92"):
    outputs = history_item.get("outputs", {})
    node_output = outputs.get(save_node_id, {})
    videos = node_output.get("videos", [])
    if videos:
        return videos[0]
    # Некоторые версии SaveVideo возвращают video в images или в другом ключе.
    for output in outputs.values():
        for key in ("videos", "gifs", "images"):
            items = output.get(key, [])
            if items:
                return items[0]
    status = history_item.get("status", {})
    raise RuntimeError("ComfyUI не вернул видеофайл.\n" + json.dumps(status.get("messages", []), ensure_ascii=False, indent=2))


def wait_for_video(client, prompt_id, timeout_seconds):
    started = time.monotonic()
    while time.monotonic() - started < timeout_seconds:
        r = client.get(f"/history/{prompt_id}")
        r.raise_for_status()
        history = r.json()
        if prompt_id in history:
            item = history[prompt_id]
            status = item.get("status", {})
            status_string = status.get("status_str", "")
            if status.get("completed") or status_string == "success":
                return find_video(item)
            if status_string == "error":
                raise RuntimeError("Ошибка ComfyUI:\n" + json.dumps(status.get("messages", []), ensure_ascii=False, indent=2))
        time.sleep(2)
    raise TimeoutError(f"ComfyUI не завершил задачу за {timeout_seconds} секунд.")


def download_output(client, info, output_path):
    r = client.get("/view", params={
        "filename": info["filename"],
        "subfolder": info.get("subfolder", ""),
        "type": info.get("type", "output"),
    })
    r.raise_for_status()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(r.content)
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise RuntimeError(f"Скачан пустой файл: {output_path}")

def get_video_duration(path):
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(probe.stdout.strip())

def generate(project_dir, force=False):
    config = load_config()
    cc = config.get("comfyui", {})
    base_url = cc.get("url", "http://127.0.0.1:8188").rstrip("/")
    timeout = int(cc.get("timeout_seconds", 3600))
    workflow_path = Path(cc.get("workflow_path", "video_minimax_h3_r2v.json")).expanduser()
    if not workflow_path.is_absolute():
        workflow_path = (ROOT / workflow_path).resolve()
    template = load_workflow(workflow_path)

    project_dir = Path(project_dir).expanduser().resolve()
    storyboard_path = project_dir / "storyboard.json"
    project = load_json(storyboard_path)
    shots = project.get("shots", [])
    refs = project.get("references", [])
    if not shots:
        raise ValueError(f"В {storyboard_path} нет списка shots.")

    clip_dir = project_dir / "clips"
    clip_dir.mkdir(parents=True, exist_ok=True)
    records = project.setdefault("generated_videos", {})

    print(f"Проект: {project_dir}")
    print(f"Сцен: {len(shots)} | референсов: {len(refs)} | ComfyUI: {base_url}")
    with httpx.Client(base_url=base_url, timeout=httpx.Timeout(connect=30, read=90, write=90, pool=30)) as client:
        r = client.get("/system_stats")
        r.raise_for_status()

        uploaded = {}
        for ref in refs[:2]:
            uploaded[int(ref["index"])] = upload_image(client, ref["path"])

        for index, shot in enumerate(shots, start=1):
            shot_id = shot.get("shot_id", f"shot_{index:03d}")
            output_path = clip_dir / f"{shot_id}.mp4"
            record = records.get(shot_id, {})
            if not force and output_path.is_file() and output_path.stat().st_size > 0 and record.get("status") == "completed":
                print(f"[{index}/{len(shots)}] {shot_id}: уже готов, пропускаю")
                continue

            prompt = prompt_for_shot(shot, project_dir)
            ref_indices = shot.get("reference_images", [])
            chosen = []
            for ref_index in ref_indices:
                ref_index = int(ref_index)
                if ref_index in uploaded and uploaded[ref_index] not in chosen:
                    chosen.append(uploaded[ref_index])
            if len(chosen) > 2:
                chosen = chosen[:2]

            # Если модель не выбрала референсы для сцены, используем первый референс
            # как глобальный reference персонажа, чтобы улучшить непрерывность.
            if not chosen and uploaded:
                chosen = [uploaded[min(uploaded)]]

            if "duration_seconds" in shot:
                timeline_duration = float(shot["duration_seconds"])
                duration = max(5.0, min(8.0, timeline_duration))
            else:
                timeline_duration = None
                duration = float(cc.get("clip_duration_seconds", 6.0))
                duration = max(5.0, min(8.0, duration))
            prefix = f"video_director/{project_dir.name}/{shot_id}"

            print(f"\n[{index}/{len(shots)}] {shot_id} | duration={duration:.1f}s")
            print(f"References: {ref_indices or 'global default / none'}")
            print(f"Prompt: {prompt[:500]}{'...' if len(prompt) > 500 else ''}")

            try:
                wf = prepare_workflow(template, prompt, duration, chosen, config, prefix)
                records[shot_id] = {
                    "status": "generating",
                    "path": str(output_path.relative_to(project_dir)),
                    "prompt": prompt,
                    "reference_images": ref_indices,
                    "start_seconds": shot.get("start_seconds"),
                    "end_seconds": shot.get("end_seconds"),
                    "timeline_duration_seconds": timeline_duration,
                    "duration_seconds_requested": duration,
                                    }
                save_json(storyboard_path, project)

                response = client.post("/prompt", json={"prompt": wf})
                response.raise_for_status()
                result = response.json()
                prompt_id = result.get("prompt_id")
                if not prompt_id:
                    raise RuntimeError("ComfyUI не вернул prompt_id:\n" + json.dumps(result, ensure_ascii=False))
                print(f"ComfyUI prompt_id: {prompt_id}")

                info = wait_for_video(client, prompt_id, timeout)
                download_output(client, info, output_path)
                actual_duration = get_video_duration(output_path)
                records[shot_id] = {
                    "status": "completed",
                    "path": str(output_path.relative_to(project_dir)),
                    "prompt": prompt,
                    "reference_images": ref_indices,
                    "start_seconds": shot.get("start_seconds"),
                    "end_seconds": shot.get("end_seconds"),
                    "timeline_duration_seconds": timeline_duration,
                    "duration_seconds_requested": duration,
                    "actual_duration_seconds": round(actual_duration, 3),
                    }
                save_json(storyboard_path, project)
                print(f"Сохранено: {output_path}")

            except Exception as e:
                records[shot_id] = {
                    "status": "failed",
                    "path": str(output_path.relative_to(project_dir)),
                    "prompt": prompt,
                    "reference_images": ref_indices,
                    "error": str(e),
                }
                save_json(storyboard_path, project)
                raise

    print("\nКлипы готовы. Для склейки запусти:")
    print(f'python assemble_video.py "{project_dir}"')


def main():
    parser = argparse.ArgumentParser(description="Генерация видеоклипов MiniMax H3 REF2VA из storyboard.json")
    parser.add_argument("project", help="Папка проекта, созданная main.py")
    parser.add_argument("--force", action="store_true", help="Перегенерировать все клипы")
    args = parser.parse_args()
    generate(args.project, args.force)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nОперация отменена.")
    except Exception as e:
        print(f"\nОШИБКА: {e}")
        raise
