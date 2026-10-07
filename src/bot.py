import asyncio, json, os, random, re
from pathlib import Path
from dotenv import load_dotenv
import httpx
from aiogram import Bot, Dispatcher, types
from aiogram.filters import CommandStart, Command

load_dotenv()

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
COMFYUI_URL = os.getenv("COMFYUI_URL", "http://127.0.0.1:8188")

bot, dp = Bot(token=TOKEN), Dispatcher()
BASE_DIR = Path(__file__).parent

async def generate_image(prompt: str, seed: int | None = None):
    workflow_path = BASE_DIR / "workflows" / "sdxl_il.json"
    if not workflow_path.exists():
        workflow_path = BASE_DIR / "sdxl_il.json"

    with open(workflow_path, "r", encoding="utf-8") as f:
        workflow = json.load(f)

    if "73" in workflow:
        base_pos_g = workflow["73"]["inputs"].get("text_g", "")
        base_pos_l = workflow["73"]["inputs"].get("text_l", "")

        final_pos_g = f"{base_pos_g}, {prompt}".strip(", ")
        final_pos_l = f"{base_pos_l}, {prompt}".strip(", ")

        workflow["73"]["inputs"]["text_g"] = final_pos_g
        workflow["73"]["inputs"]["text_l"] = final_pos_l

    if "74" in workflow:
        base_neg_g = workflow["74"]["inputs"].get("text_g", "")
        base_neg_l = workflow["74"]["inputs"].get("text_l", "")

        final_neg_g = f"{base_neg_g}".strip(", ")
        final_neg_l = f"{base_neg_l}".strip(", ")

        workflow["74"]["inputs"]["text_g"] = final_neg_g
        workflow["74"]["inputs"]["text_l"] = final_neg_l

        seed = seed if seed is not None else random.randint(0, 2**63 - 1)
    
    if "76" in workflow:
        workflow["76"]["inputs"]["seed"] = seed

    async with httpx.AsyncClient(timeout=None) as client:
        res = await client.post(f"{COMFYUI_URL}/prompt", json={"prompt": workflow})
        prompt_id = res.json()["prompt_id"]

        while True:
            await asyncio.sleep(1)
            hist = (await client.get(f"{COMFYUI_URL}/history/{prompt_id}")).json()
            if prompt_id in hist:
                outputs = hist[prompt_id].get("outputs", {})
                for out in outputs.values():
                    for img in out.get("images", []):
                        img_res = await client.get(
                            f"{COMFYUI_URL}/view",
                            params={
                                "filename": img["filename"],
                                "subfolder": img.get("subfolder", ""),
                                "type": img.get("type", "output"),
                            },
                        )
                        return img_res.content, seed

@dp.message(CommandStart())
async def cmd_start(msg: types.Message):
    await msg.answer("Бот готов")

@dp.message(Command("genil"))
async def cmd_genil(msg: types.Message):
    prompt = msg.text[len("/genil"):].strip()
    if not prompt:
        await msg.answer("Укажи промпт, пример: `/genil девушка --seed 123`")
        return

    seed = None
    seed_match = re.search(r"\s+--seed\s+(\d+)\s*$", prompt, re.IGNORECASE)
    if seed_match:
        seed = int(seed_match.group(1))
        prompt = prompt[:seed_match.start()].strip()

    status = await msg.answer("Генерация")
    try:
        img_bytes, used_seed = await generate_image(prompt, seed)
        await status.edit_text(f"Готово! Seed: `{used_seed}`", parse_mode="Markdown")
        await msg.answer_photo(types.BufferedInputFile(img_bytes, filename="res.png"))
    except Exception as e:
        await status.edit_text(f"Ошибка: {e}")

async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
