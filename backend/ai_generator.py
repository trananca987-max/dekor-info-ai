"""
AnyModel AI Generator — генерация дизайна интерьера через anymodel.org
Замена Replicate SDXL. Схема проверена живыми тестами 2026-08-24 (см. Obsidian серию 3-7).

Движок (2026-12-14): cx/gpt-image-2.5 через /v1/images/generations.
Референс — поле images (data URL base64).
Качество: low (черновик) | medium (PRO/PREMIUM) | high (HD).

Основную модель (cx/gpt-image-2.5) ждём не дольше IMAGE_PRIMARY_WAIT секунд
(по умолчанию 30), затем переходим на более дорогие резервные модели.
Резерв по списку IMAGE_MODEL_FALLBACK: flow/nano-banana-3, cx/gpt-image-2.6.
(flow/nano-banana-2 не используем — самая дорогая. ag/gemini-3.1-flash-image
отключён провайдером 2026-11-09, на нём падали все тарифы.)

Важно:
- Обязателен User-Agent заголовок (иначе Cloudflare 403)
- cx/gpt-image-* рисует до 3 минут — берём SSE, иначе CDN рвёт соединение
- Ответ images API: чистый JSON или SSE (event: done / event: error)
- 503 upstream_overloaded — временно; повторяем запрос, потом резерв
- Таймаут >= 300с
"""
import os
import base64
import json
import socket
import time
import re
import urllib.error
import urllib.request
from dotenv import load_dotenv

load_dotenv()

ANYMODEL_KEY = os.getenv("ANYMODEL_API_KEY", "")
ANYMODEL_BASE = "https://anymodel.org"

# Persistent data dir (Railway volume /data; local dev: current dir)
DATA_DIR = os.getenv("DATA_DIR", ".")
RESULTS_DIR = os.path.join(DATA_DIR, "results")

# Модель генерации (2026-12-14): cx/gpt-image-2.5 — text2img + edit по референсу
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "cx/gpt-image-2.5")
# Резерв: список через запятую, пробуем по порядку
IMAGE_MODEL_FALLBACK = os.getenv("IMAGE_MODEL_FALLBACK",
                                 "flow/nano-banana-3,cx/gpt-image-2.6")
IMAGE_MODELS_FALLBACK = [m.strip() for m in IMAGE_MODEL_FALLBACK.split(",") if m.strip()]
# Быстрая модель для платящих пользователей (есть оплаченный пакет):
# рисуем сразу на ней, без ожидания gpt-image-2.5.
IMAGE_MODEL_PAID = os.getenv("IMAGE_MODEL_PAID", "flow/nano-banana-3")
IMAGE_TIMEOUT = 360          # cx/gpt-image-* может рисовать до 3 минут
IMAGE_ATTEMPTS = 2           # повторы при 503/429, потом резерв
# Сколько секунд ждать основную gpt-image модель, прежде чем уйти на резерв.
# 0 — ждать без ограничения (старое поведение).
IMAGE_PRIMARY_WAIT = float(os.getenv("IMAGE_PRIMARY_WAIT", "30"))

# Модели и качество по тарифам (серия 6d + SPEC_decor_ai 5)
TIER_ENGINE = {
    # tier: (model, mode, quality_param)
    "pro":     (IMAGE_MODEL, "images", {"quality": "medium"}),
    "free_low": (IMAGE_MODEL, "images", {"quality": "low"}),  # черновик + вотермарка
    "premium": (IMAGE_MODEL, "images", {"quality": "medium"}),
    "premium_pro": (IMAGE_MODEL, "images", {"quality": "high"}),  # HD
}

# Промпт режима «Пустая комната» (серия 7b — vision-верифицирован)
EMPTY_ROOM_PROMPT = (
    "Empty this room completely. Remove every piece of furniture, rug, plant and "
    "decoration. Keep only the architecture: walls, floor, ceiling, windows, doors. "
    "Photorealistic."
)


class AnyModelGenerator:
    """Генератор дизайна на anymodel.org"""

    def __init__(self):
        if not ANYMODEL_KEY:
            raise ValueError("ANYMODEL_API_KEY not found in environment")

    def _headers(self):
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {ANYMODEL_KEY}",
            "User-Agent": "dekor-info-app/1.0",
            # SSE держит соединение живым на медленных gpt-image моделях
            "Accept": "text/event-stream",
        }

    @staticmethod
    def _image_from_json(j: dict) -> bytes:
        """Достаёт картинку из ответа images API: b64_json или url."""
        item = (j.get("data") or [{}])[0]
        b64 = item.get("b64_json")
        if b64:
            return base64.b64decode(b64)
        url = item.get("url")
        if url:
            with urllib.request.urlopen(url, timeout=60) as r:
                return r.read()
        raise Exception("Empty image in response")

    def _parse_image_response(self, raw: bytes) -> bytes:
        """Парсит оба формата ответа: чистый JSON и SSE-стрим."""
        txt = raw.decode("utf-8", errors="replace").strip()
        if txt.startswith("{"):
            j = json.loads(txt)
            if "error" in j:
                raise Exception(str(j["error"].get("message") or j["error"])[:300])
            return self._image_from_json(j)
        m = re.search(r"event: done\s*\ndata: (.+)", txt)
        if not m:
            err = re.search(r"event: error\s*\ndata: (.+)", txt)
            if err:
                raise Exception(f"Image API error: {err.group(1)[:600]}")
            raise Exception(f"No image in response: {txt[:200]}")
        return self._image_from_json(json.loads(m.group(1).strip()))

    @staticmethod
    def _iter_sse_lines(r, deadline=None):
        """Строки SSE, но не дольше deadline (абсолютное время, time.time())."""
        while True:
            if deadline is not None:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise TimeoutError("image request deadline")
                try:
                    r.fp.raw._sock.settimeout(remaining)
                except Exception:
                    pass
            line = r.readline()
            if not line:
                return
            yield line

    def _post_images(self, body: dict, deadline=None) -> bytes:
        """Один запрос к images/generations с SSE-разбором на лету."""
        req = urllib.request.Request(
            f"{ANYMODEL_BASE}/v1/images/generations",
            data=json.dumps(body).encode(), method="POST")
        for k, v in self._headers().items():
            req.add_header(k, v)
        timeout = IMAGE_TIMEOUT
        if deadline is not None:
            timeout = max(1.0, min(IMAGE_TIMEOUT, deadline - time.time()))
        with urllib.request.urlopen(req, timeout=timeout) as r:
            ctype = (r.headers.get("content-type") or "").lower()
            if "event-stream" not in ctype:
                if deadline is not None:
                    try:
                        r.fp.raw._sock.settimeout(max(1.0, deadline - time.time()))
                    except Exception:
                        pass
                return self._parse_image_response(r.read())
            event = ""
            done = None
            error = None
            for line in self._iter_sse_lines(r, deadline):
                s = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if s.startswith("event:"):
                    event = s[6:].strip()
                elif s.startswith("data:"):
                    data = s[5:].strip()
                    if event == "done":
                        done = data
                    elif event == "error":
                        error = data
            if done:
                return self._image_from_json(json.loads(done))
            if error:
                raise Exception(f"Image API error: {error[:600]}")
            raise Exception("No image in SSE response")

    def _images_api(self, prompt: str, extra: dict,
                    ref_bytes: bytes = None, model: str = IMAGE_MODEL,
                    attempts: int = IMAGE_ATTEMPTS,
                    total_timeout: float = None) -> bytes:
        """images/generations: t2i или edit по референсу (поле images).

        503 upstream_overloaded / 429 — провайдер временно занят:
        повторяем запрос. За неудачный запрос провайдер не списывает.
        total_timeout — общий лимит времени на модель (сек); после него
        запрос обрывается и generate() уходит на резервную модель.
        """
        deadline = (time.time() + total_timeout) if total_timeout else None
        body = {
            "model": model,
            "prompt": prompt,
            "n": 1,
            "size": "1024x1024",
            "response_format": "b64_json",
            "output_format": "jpeg",
        }
        body.update(extra)
        if ref_bytes is not None:
            b64 = base64.b64encode(ref_bytes).decode()
            body["images"] = [f"data:image/jpeg;base64,{b64}"]

        last = None
        for attempt in range(attempts):
            if deadline is not None and time.time() >= deadline:
                raise Exception(f"Модель {model} не ответила за {int(total_timeout)} с")
            try:
                return self._post_images(body, deadline=deadline)
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")[:400]
                last = f"HTTP {e.code}: {raw}"
                if e.code == 404:
                    # Модель недоступна у провайдера — пробуем резервную
                    raise Exception(f"Модель {model} недоступна у провайдера (404)")
                if e.code not in (429, 500, 502, 503, 504):
                    raise Exception(last)
                wait = 20 + 20 * attempt
                m = re.search(r'"retry_after_seconds"\s*:\s*(\d+)', raw)
                if m:
                    wait = min(int(m.group(1)), 90)
                # Провайдер просит ждать дольше 45с или лимит вышел — сразу резерв
                if wait > 45 or (deadline and time.time() + wait > deadline):
                    raise Exception(last)
            except Exception as e:
                timeout_err = (
                    isinstance(e, (TimeoutError, socket.timeout))
                    or (isinstance(e, urllib.error.URLError)
                        and isinstance(e.reason, (TimeoutError, socket.timeout)))
                    or "timed out" in str(e).lower()
                )
                if timeout_err:
                    raise Exception(f"Модель {model} не ответила за {int(total_timeout)} с")
                last = str(e)
                busy = ("upstream_overloaded" in last or "temporarily" in last
                        or "overloaded" in last)
                if not busy or attempt == attempts - 1:
                    raise
                m = re.search(r'retry_after_seconds"?\s*:\s*(\d+)', last)
                wait = int(m.group(1)) if m else 30 + 30 * attempt
                # Провайдер просит ждать дольше 45с или лимит вышел — сразу резерв
                if wait > 45 or (deadline and time.time() + wait > deadline):
                    raise
            print(f"⚠️ {model} attempt {attempt + 1}/{attempts} failed: {last[:160]}")
            if attempt < attempts - 1:
                time.sleep(wait)
        raise Exception(last or "Image generation failed")

    def _apply_watermark(self, image_bytes: bytes) -> bytes:
        """Вотермарка для черновиков (Low) — SPEC 4: бесплатные черновики идут с меткой."""
        try:
            from PIL import Image, ImageDraw
            import io
            im = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
            w, h = im.size
            overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
            d = ImageDraw.Draw(overlay)
            text = "Декор Инфо AI · черновик"
            # Подбираем размер шрифта под ширину
            font = None
            try:
                from PIL import ImageFont
                # БАГ-4 фикс: используем встроенный шрифт для совместимости с Linux-контейнером
                font_path = os.path.join(os.path.dirname(__file__), "assets", "OpenSans-Regular.ttf")
                for size in (max(16, w // 22), max(14, w // 26), 14):
                    try:
                        if os.path.exists(font_path):
                            font = ImageFont.truetype(font_path, size)
                        else:
                            font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", size)
                        break
                    except Exception:
                        font = ImageFont.load_default()
            except Exception:
                pass
            try:
                bbox = d.textbbox((0, 0), text, font=font)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            except Exception:
                tw, th = len(text) * 8, 16
            pad = 10
            x0, y0 = w - tw - pad * 2, h - th - pad * 2
            d.rounded_rectangle([x0, y0, x0 + tw + pad * 2, y0 + th + pad * 2],
                                radius=8, fill=(0, 0, 0, 120))
            d.text((x0 + pad, y0 + pad), text, font=font, fill=(255, 255, 255, 210))
            out = Image.alpha_composite(im, overlay).convert("RGB")
            buf = io.BytesIO()
            out.save(buf, "JPEG", quality=85)
            return buf.getvalue()
        except Exception as e:
            print(f"Watermark error: {e}")
            return image_bytes

    def make_preview(self, result_path: str) -> str:
        """Превью 400×300 webp для истории/главной (SPEC 1.2). Возвращает путь или ''."""
        try:
            from PIL import Image
            base = os.path.basename(result_path).rsplit(".", 1)[0]
            prev_path = os.path.join(RESULTS_DIR, f"{base}_prev.webp")
            im = Image.open(result_path).convert("RGB")
            # cover-crop до 4:3, затем ресайз
            w, h = im.size
            target_ratio = 4 / 3
            if w / h > target_ratio:
                new_w = int(h * target_ratio)
                left = (w - new_w) // 2
                im = im.crop((left, 0, left + new_w, h))
            else:
                new_h = int(w / target_ratio)
                top = (h - new_h) // 2
                im = im.crop((0, top, w, top + new_h))
            im = im.resize((400, 300), Image.Resampling.LANCZOS)
            im.save(prev_path, "WEBP", quality=80)
            return prev_path
        except Exception as e:
            print(f"Preview error: {e}")
            return ""

    def make_before_after_collage(self, before_path: str, after_path: str,
                                  bg_path: "str | None" = None) -> str:
        """Горизонтальная склейка «до | после» для шеринга (§7.4).
        bg_path — фон share_template/bg (если задан)."""
        try:
            from PIL import Image, ImageDraw
            import io
            a = Image.open(before_path).convert("RGB")
            b = Image.open(after_path).convert("RGB")
            h = 800
            def fit(im):
                w = int(im.width * h / im.height)
                return im.resize((w, h), Image.Resampling.LANCZOS)
            a, b = fit(a), fit(b)
            gap = 6
            canvas_w = a.width + gap + b.width
            canvas = Image.new("RGB", (canvas_w, h), (13, 14, 17))
            # Фон шеринга (§7.4): share_template/bg, cover-crop под размер склейки
            if bg_path:
                try:
                    bg = Image.open(bg_path).convert("RGB")
                    scale = max(canvas_w / bg.width, h / bg.height)
                    bg = bg.resize((int(bg.width * scale), int(bg.height * scale)),
                                   Image.Resampling.LANCZOS)
                    left = (bg.width - canvas_w) // 2
                    top = (bg.height - h) // 2
                    canvas.paste(bg.crop((left, top, left + canvas_w, top + h)), (0, 0))
                except Exception as e:
                    print(f"Share bg error: {e}")
            canvas.paste(a, (0, 0))
            canvas.paste(b, (a.width + gap, 0))
            d = ImageDraw.Draw(canvas)
            # подписи
            for x, label in ((12, "ДО"), (a.width + gap + 12, "ПОСЛЕ")):
                d.rounded_rectangle([x, h - 44, x + 90, h - 12], radius=16,
                                    fill=(0, 0, 0, 160))
                d.text((x + 14, h - 38), label, fill=(255, 255, 255))
            out_path = os.path.join(
                RESULTS_DIR, f"collage_{int(time.time())}_{os.getpid()}.jpg")
            canvas.save(out_path, "JPEG", quality=88)
            return out_path
        except Exception as e:
            print(f"Collage error: {e}")
            return ""

    def generate(self, image_path: str, style_prompt: str,
                 tier: str = "pro", mode: str = "style",
                 prefer_fast: bool = False) -> tuple[str, float]:
        """
        Главная точка входа.
        mode: 'style' (редизайн комнаты) | 'empty' (удалить мебель)
              | 'furnish' (обставить пустую комнату в стиле)
        Возвращает (path_to_result, processing_time).
        """
        start = time.time()

        with open(image_path, "rb") as f:
            img_bytes = f.read()
        # провайдер отклоняет крупные референсы — ресайз до <=1024px с учетом EXIF ориентации
        try:
            from PIL import Image, ImageOps
            import io
            im = Image.open(io.BytesIO(img_bytes))
            im = ImageOps.exif_transpose(im)
            if max(im.size) > 1024:
                im.thumbnail((1024, 1024))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=85)
            img_bytes = buf.getvalue()
        except Exception:
            pass

        model, api_mode, extra = TIER_ENGINE.get(tier, TIER_ENGINE["pro"])
        if prefer_fast:
            # Оплаченный пакет: сразу быстрая модель, без ожидания gpt-image
            model = IMAGE_MODEL_PAID
        # quality передаём только моделям cx/gpt-image-*
        extra = extra if "gpt-image" in model else {}

        if mode == "empty":
            prompt = EMPTY_ROOM_PROMPT
        elif mode == "furnish":
            prompt = (f"Furnish this empty room in this style: {style_prompt}. "
                      "Photorealistic interior design.")
        elif mode == "enhance":
            # HD-улучшение (БАГ-2 фикс): промпт уже собран в /api/enhance-hd
            # («Enhance this interior design photo: increase sharpness… keep
            # everything exactly the same»). Не добавляем «keep room structure» —
            # это конфликтует с «keep everything exactly the same».
            prompt = style_prompt
        elif mode == "refine_text":
            # Текстовая правка: style_prompt уже содержит инструкцию юзера +
            # фиксацию «всё остальное без изменений» (собрано в /api/refine-text).
            # Ничего не добавляем — передаём как есть.
            prompt = style_prompt
        else:  # style
            prompt = f"{style_prompt}. Keep the room structure, windows and layout unchanged."

        # Основную gpt-image модель ждём не дольше IMAGE_PRIMARY_WAIT: если она
        # занята, быстрее уйти на более дорогой резерв, чем ждать 2+ минуты.
        primary_wait = IMAGE_PRIMARY_WAIT if (
            not prefer_fast and IMAGE_PRIMARY_WAIT > 0 and "gpt-image" in model) else None
        try:
            result = self._images_api(prompt, extra, ref_bytes=img_bytes, model=model,
                                      total_timeout=primary_wait)
        except Exception as e:
            err = e
            for fb in IMAGE_MODELS_FALLBACK:
                if fb == model:
                    continue
                print(f"⚠️ {model} failed ({str(err)[:150]}), fallback → {fb}")
                try:
                    # quality передаём только моделям cx/gpt-image-*
                    fb_extra = extra if "gpt-image" in fb else {}
                    result = self._images_api(prompt, fb_extra, ref_bytes=img_bytes,
                                              model=fb, attempts=1)
                    model = fb
                    err = None
                    break
                except Exception as e2:
                    err = e2
            if err is not None:
                raise Exception("Сервис генерации временно недоступен. Попробуйте позже — баланс сохранён")

        # Черновик (free_low) — вотермарка (SPEC 4)
        if tier == "free_low":
            result = self._apply_watermark(result)

        os.makedirs(RESULTS_DIR, exist_ok=True)
        out_path = os.path.join(
            RESULTS_DIR,
            os.path.basename(image_path).rsplit(".", 1)[0] + f"_result_{int(time.time())}.jpg",
        )
        with open(out_path, "wb") as f:
            f.write(result)

        processing_time = time.time() - start
        print(f"✅ Generated via {model} ({tier}/{mode}) in {processing_time:.1f}s")
        return out_path, processing_time


# Совместимость со старым кодом main.py
class AIGenerator(AnyModelGenerator):
    def generate_interior(self, image_path: str, style_prompt: str,
                          tier: str = "pro", mode: str = "style",
                          prefer_fast: bool = False):
        return self.generate(image_path, style_prompt, tier, mode, prefer_fast=prefer_fast)

    def optimize_image(self, image_path: str, max_size: int = 1024) -> str:
        try:
            from PIL import Image, ImageOps
            img = Image.open(image_path)
            # Автоматический поворот по EXIF тегу ориентации камеры
            img = ImageOps.exif_transpose(img)
            if max(img.size) > max_size:
                # BILINEAR вместо LANCZOS: на 0.3 vCPU загрузка быстрее в разы,
                # а модель всё равно получает референс не больше 1024px
                img.thumbnail((max_size, max_size), Image.Resampling.BILINEAR)
            if img.mode != "RGB":
                img = img.convert("RGB")
            optimized = image_path.rsplit(".", 1)[0] + "_opt.jpg"
            img.save(optimized, "JPEG", quality=82)
            return optimized
        except Exception as e:
            print(f"Optimization error: {str(e)}")
            return image_path
