"""Монтаж вертикальных клипов 9:16 по плану clips.yaml."""
import re
from datetime import datetime, timezone
from pathlib import Path

import yaml

from .subs import build_ass
from .transcribe import words_in_range
from .util import FONTS_DIR, deep_merge, die, find_source, fmt_time, parse_time, probe, run


def _even(v: float) -> int:
    return max(2, int(round(v / 2)) * 2)


def fit_rect(rect, sw: int, sh: int, tw: int, th: int, focus_x=0.5, focus_y=0.5):
    """Подрезать прямоугольник (в долях кадра) под пропорции tw:th. Возвращает px (w, h, x, y)."""
    x, y, w, h = rect
    x, y, w, h = x * sw, y * sh, w * sw, h * sh
    ta = tw / th
    if w / h > ta:
        nw = h * ta
        x += (w - nw) * focus_x
        w = nw
    else:
        nh = w / ta
        y += (h - nh) * focus_y
        h = nh
    w, h = _even(w), _even(h)
    x = min(max(0, int(x)), sw - w)
    y = min(max(0, int(y)), sh - h)
    return w, h, x, y


def layout_filter(name: str, lcfg: dict, sw: int, sh: int, W: int, H: int,
                  src: str = "[vc]", dst: str = "[lay]", tag: str = "") -> str:
    """Цепочка фильтров src -> dst. tag — суффикс внутренних меток (раскладка на каждый сегмент)."""
    t = tag
    # eq — подтянуть яркость/контраст тёмной картинки (вебка в тёмной комнате), напр.
    # "brightness=0.06:contrast=1.15:gamma=1.6"; фон blur не трогаем
    eq = f",eq={lcfg['eq']}" if lcfg.get("eq") else ""
    if name == "stream" and lcfg.get("game_height"):
        # Вебка сверху + игра как в blur: кадр игры по высоте game_height (края по бокам
        # обрезаются по game_focus_x), всё на размытом фоне. Не режет HUD и скиллы, как узкая
        # вертикальная вырезка обычного stream (Stray228). cam_w / cam_pos — вебка окном.
        top = _even(lcfg["top_height"])
        gh_ = _even(lcfg["game_height"])
        gy_ = int(lcfg.get("game_y", top))
        gx_, gy0, gw0, gh0 = lcfg.get("game", [0, 0, 1, 1])
        gcw, gch = _even(gw0 * sw), _even(gh0 * sh)
        gcx, gcy = int(gx_ * sw), int(gy0 * sh)
        fx = min(1.0, max(0.0, float(lcfg.get("game_focus_x", 0.5))))
        d = float(lcfg.get("darken", 0.35))
        b = max(1, int(lcfg.get("blur", 30)) // 4)
        sw4, sh4 = _even(W / 4), _even(H / 4)
        if lcfg.get("cam_w"):  # вебка окном: ширина cam_w, пропорции как у прямоугольника cam
            cwp = _even(lcfg["cam_w"])
            rx, ry, rw, rh = lcfg["cam"]
            chp = _even(cwp * (rh * sh) / (rw * sw))
            cpx, cpy = lcfg.get("cam_pos", [(W - cwp) // 2, 0])
            cam_chain = (f"[s2{t}]crop={_even(rw * sw)}:{_even(rh * sh)}:{int(rx * sw)}:{int(ry * sh)},"
                         f"scale={cwp}:{chp}:flags=lanczos{eq},setsar=1[cam{t}];")
            cam_xy = f"{int(cpx)}:{int(cpy)}"
        else:
            cw, ch, cx, cy = fit_rect(lcfg["cam"], sw, sh, W, top)
            cam_chain = f"[s2{t}]crop={cw}:{ch}:{cx}:{cy},scale={W}:{top}:flags=lanczos{eq},setsar=1[cam{t}];"
            cam_xy = "0:0"
        return (f"{src}split=3[s1{t}][s2{t}][s3{t}];"
                f"[s1{t}]scale={sw4}:{sh4}:force_original_aspect_ratio=increase,crop={sw4}:{sh4},"
                f"boxblur={b}:2,scale={W}:{H},eq=brightness={-d:.2f},setsar=1[bg{t}];"
                + cam_chain +
                f"[s3{t}]crop={gcw}:{gch}:{gcx}:{gcy},scale=-2:{gh_}:flags=lanczos,"
                f"crop='min(iw,{W})':ih:'(iw-ow)*{fx:.3f}':0,setsar=1[game{t}];"
                f"[bg{t}][cam{t}]overlay={cam_xy}[bc{t}];"
                f"[bc{t}][game{t}]overlay=(W-w)/2:{gy_}{dst}")
    if name == "stream":
        top = _even(lcfg["top_height"])
        cw, ch, cx, cy = fit_rect(lcfg["cam"], sw, sh, W, top)
        gw, gh, gx, gy = fit_rect(lcfg["game"], sw, sh, W, H - top, lcfg.get("game_focus_x", 0.5))
        return (f"{src}split=2[s1{t}][s2{t}];"
                f"[s1{t}]crop={cw}:{ch}:{cx}:{cy},scale={W}:{top}:flags=lanczos,setsar=1[cam{t}];"
                f"[s2{t}]crop={gw}:{gh}:{gx}:{gy},scale={W}:{H - top}:flags=lanczos,setsar=1[game{t}];"
                f"[cam{t}][game{t}]vstack=inputs=2{dst}")
    if name == "blur":
        z = float(lcfg.get("zoom", 1.0))
        d = float(lcfg.get("darken", 0.35))
        b = max(1, int(lcfg.get("blur", 30)) // 4)
        yo = int(lcfg.get("y_offset", 0))
        sw4, sh4 = _even(W / 4), _even(H / 4)
        if lcfg.get("height"):  # крупнее: масштаб по высоте, края по бокам обрезаются
            fx = min(1.0, max(0.0, float(lcfg.get("focus_x", 0.5))))  # куда смотреть, если герой не в центре
            fg = (f"[s2{t}]crop=iw/{z}:ih/{z},scale=-2:{_even(lcfg['height'])}:flags=lanczos,"
                  f"crop='min(iw,{W})':ih:'(iw-ow)*{fx:.3f}':0{eq},setsar=1[fg{t}];")
        else:
            fg = f"[s2{t}]crop=iw/{z}:ih/{z},scale={W}:-2:flags=lanczos{eq},setsar=1[fg{t}];"
        return (f"{src}split=2[s1{t}][s2{t}];"
                f"[s1{t}]scale={sw4}:{sh4}:force_original_aspect_ratio=increase,crop={sw4}:{sh4},"
                f"boxblur={b}:2,scale={W}:{H},eq=brightness={-d:.2f},setsar=1[bg{t}];"
                + fg +
                f"[bg{t}][fg{t}]overlay=(W-w)/2:(H-h)/2+{yo}{dst}")
    if name == "crop":
        w, h, x, y = fit_rect(lcfg.get("rect", [0, 0, 1, 1]), sw, sh, W, H, lcfg.get("focus_x", 0.5))
        return f"{src}crop={w}:{h}:{x}:{y},scale={W}:{H}:flags=lanczos{eq},setsar=1{dst}"
    die(f"неизвестная раскладка {name!r} (есть: stream, blur, crop)")


def _insets(clip: dict, d: dict) -> list[dict]:
    """Врезки «картинка в картинке» сегмента: inset — словарь или список словарей
    {rect: [x, y, w, h] в долях исходного кадра, width: px, at: [cx, cy] px центра в кадре 9:16,
     from / to: секунды от начала сегмента (по умолчанию весь сегмент), border: px}.
    Без inset на сегменте берётся inset клипа (на все сегменты); inset: null на сегменте — без врезки."""
    raw = d["inset"] if "inset" in d else clip.get("inset")
    if not raw:
        return []
    out = []
    for r in raw if isinstance(raw, list) else [raw]:
        rect = r.get("rect")
        if not (isinstance(rect, list) and len(rect) == 4):
            die(f"клип {clip.get('id')}: inset.rect — [x, y, w, h] в долях кадра")
        out.append({"rect": [float(v) for v in rect], "width": int(r.get("width", 540)),
                    "at": r.get("at", [540, 250]), "from": r.get("from"), "to": r.get("to"),
                    "border": int(r.get("border", 4))})
    return out


def inset_filter(insets: list[dict], sw: int, sh: int, W: int, H: int, src: str, base: str, dst: str,
                 tag: str) -> str:
    """Кладёт поверх base увеличенные куски src (крипы, KDA, золото, индикатор войса)."""
    parts = [f"{src}split={len(insets)}" + "".join(f"[ins{tag}_{k}]" for k in range(len(insets)))]
    cur = base
    for k, ins in enumerate(insets):
        x, y, w, h = ins["rect"]
        cw, ch = max(2, _even(w * sw)), max(2, _even(h * sh))
        cx, cy = min(int(x * sw), sw - cw), min(int(y * sh), sh - ch)
        bw = ins["border"]
        iw = _even(ins["width"])
        ih = _even(iw * ch / cw)
        ax, ay = int(ins["at"][0] - iw / 2 - bw), int(ins["at"][1] - ih / 2 - bw)
        ax, ay = min(max(0, ax), W - iw - 2 * bw), min(max(0, ay), H - ih - 2 * bw)
        en = ""
        if ins["from"] is not None or ins["to"] is not None:
            a = float(ins["from"] or 0)
            b = float(ins["to"]) if ins["to"] is not None else 1e9
            en = f":enable='between(t,{a:.3f},{b:.3f})'"
        nxt = dst if k == len(insets) - 1 else f"[insb{tag}_{k}]"
        parts.append(f"[ins{tag}_{k}]crop={cw}:{ch}:{cx}:{cy},scale={iw}:{ih}:flags=lanczos,"
                     f"pad=iw+{2 * bw}:ih+{2 * bw}:{bw}:{bw}:white,setsar=1[insp{tag}_{k}]")
        parts.append(f"{cur}[insp{tag}_{k}]overlay={ax}:{ay}{en}{nxt}")
        cur = nxt
    return ";".join(parts)


def _hides(cfg: dict, clip: dict, d: dict) -> list[dict]:
    """Что замазать в исходном кадре: реклама (BetBoom, кейс-сайты), промокоды, баннеры спонсоров.
    hide — список; элемент — [x, y, w, h] в долях кадра (всегда) или
    {rect: [x, y, w, h], from: время, to: время} — время в исходнике, когда баннер на экране.
    Берётся всё сразу: defaults плана + клип + сегмент (реклама есть — она замазана везде)."""
    out = []
    for raw in (cfg.get("hide"), clip.get("hide"), d.get("hide")):
        for r in raw or []:
            if isinstance(r, dict):
                rect, a, b = r.get("rect"), r.get("from"), r.get("to")
            else:
                rect, a, b = r, None, None
            if not (isinstance(rect, list) and len(rect) == 4):
                die(f"клип {clip.get('id')}: hide — [x, y, w, h] в долях кадра или {{rect, from, to}}")
            out.append({"rect": [float(v) for v in rect],
                        "from": parse_time(a) if a is not None else None,
                        "to": parse_time(b) if b is not None else None})
    return out


def hide_filter(hides: list[dict], sw: int, sh: int, vs: float, dur: float, src: str, dst: str,
                tag: str) -> str | None:
    """Сильный блюр прямоугольников исходного кадра. vs — время исходника в начале входа,
    dur — сколько секунд исходника идёт в сегмент. Баннеры вне сегмента пропускаются."""
    act = []
    for h in hides:
        a = -1e9 if h["from"] is None else h["from"] - vs
        b = 1e9 if h["to"] is None else h["to"] - vs
        if b <= 0 or a >= dur + 0.2:
            continue
        act.append((h["rect"], a, b))
    if not act:
        return None
    parts = [f"{src}split={len(act) + 1}[hb{tag}]" + "".join(f"[hr{tag}_{k}]" for k in range(len(act)))]
    cur = f"[hb{tag}]"
    for k, (rect, a, b) in enumerate(act):
        x, y, w, h = rect
        cw, ch = max(4, _even(w * sw)), max(4, _even(h * sh))
        cx, cy = min(max(0, int(x * sw)), sw - cw), min(max(0, int(y * sh)), sh - ch)
        r = max(1, min(cw, ch) // 2 - 1)
        en = "" if a <= 0 and b >= 1e8 else f":enable='between(t,{max(0.0, a):.3f},{b:.3f})'"
        nxt = dst if k == len(act) - 1 else f"[hc{tag}_{k}]"
        parts.append(f"[hr{tag}_{k}]crop={cw}:{ch}:{cx}:{cy},boxblur={min(r, 40)}:4,setsar=1[hx{tag}_{k}]")
        parts.append(f"{cur}[hx{tag}_{k}]overlay={cx}:{cy}{en}{nxt}")
        cur = nxt
    return ";".join(parts)


def clip_segments(clip: dict) -> list[dict]:
    """Сегменты клипа. Элемент — [начало, конец] или словарь
    {start, end, speed, zoom, focus: [x, y], subs, text, layout, cam, layouts, inset, video_at}.
    layout/cam/layouts — своя раскладка на сегмент (вебка переехала, сцена сменилась).
    inset — увеличенный кусок кадра поверх раскладки (см. _insets).
    video_at — картинка берётся с этого места исходника, а звук и субтитры остаются из
    [start, end]: реплика звучит на чёрном экране или в меню, а показать нужно игру."""
    raw = clip["segments"] if "segments" in clip else [[clip["start"], clip["end"]]]
    segs = []
    for r in raw:
        if isinstance(r, dict):
            d = dict(r)
            a, b = parse_time(d.pop("start")), parse_time(d.pop("end"))
        else:
            a, b, d = parse_time(r[0]), parse_time(r[1]), {}
        if b <= a:
            die(f"клип {clip.get('id')}: конец {fmt_time(b)} раньше начала {fmt_time(a)}")
        speed = float(d.get("speed", 1.0))
        if not 0.25 <= speed <= 4:
            die(f"клип {clip.get('id')}: speed должен быть 0.25..4")
        segs.append({
            "a": a, "b": b, "speed": speed,
            "zoom": float(d.get("zoom", 1.0)),
            "focus": d.get("focus", [0.5, 0.5]),
            # в ускоренных/замедленных кусках субтитры по умолчанию выключены
            "subs": d.get("subs", speed == 1.0),
            "text": d.get("text"),
            "who": d.get("who"),          # маленький тег «кто говорит» над субтитрами
            "layout": d.get("layout"),
            "cam": d.get("cam"),
            "layouts": d.get("layouts") if isinstance(d.get("layouts"), dict) else None,
            "insets": _insets(clip, d),
            "hide_raw": d,
            "video_at": parse_time(d["video_at"]) if d.get("video_at") is not None else None,
            "out": (b - a) / speed,
        })
    return segs


def snap_segments(segs: list[dict], fps: float, src_dur: float | None = None, cid=None) -> list[dict]:
    """Длину каждого сегмента — к целому числу кадров. Иначе видео и звук расходятся на долю
    кадра на каждой склейке, и в суперкате из 8 кусков субтитры заметно «уезжают»."""
    for g in segs:
        if src_dur and g["a"] >= src_dur:
            die(f"клип {cid}: сегмент {fmt_time(g['a'])} за концом видео ({fmt_time(src_dur)})")
        if src_dur and g["b"] > src_dur + 0.05:
            print(f"  ! клип {cid}: сегмент до {fmt_time(g['b'])} обрезан по концу видео ({fmt_time(src_dur)})")
            g["b"] = src_dur
        va = g.get("video_at")
        if va is not None and src_dur:
            if va >= src_dur:
                die(f"клип {cid}: video_at {fmt_time(va)} за концом видео ({fmt_time(src_dur)})")
            if va + (g["b"] - g["a"]) > src_dur + 0.05:
                die(f"клип {cid}: video_at {fmt_time(va)} + длина сегмента выходят за конец видео "
                    f"({fmt_time(src_dur)}): картинки не хватит, звук и видео разойдутся")
        n = max(1, round((g["b"] - g["a"]) / g["speed"] * fps))
        g["out"] = n / fps
        g["b"] = g["a"] + g["out"] * g["speed"]
    return segs


def _tighten(w: dict) -> dict:
    """large-v3 часто тянет начало слова к концу предыдущего, через всю паузу («ну» на 1.8 с).
    Тогда середина слова уезжает в паузу: слово выпадает из сегмента, который начинается
    перед ним, а подсветка загорается раньше голоса. Слово не звучит дольше, чем позволяет
    его длина, — сдвигаем начало к концу."""
    letters = sum(ch.isalnum() for ch in w["word"])
    cap = 0.25 + 0.09 * letters
    if w["end"] - w["start"] > cap:
        return {**w, "start": round(w["end"] - cap, 2)}
    return w


def clip_words(ccfg: dict, pdir: Path, clip: dict, segs: list[dict], fake_words: list | None = None) -> list[dict]:
    """Слова клипа с временем в таймлайне клипа. У каждого слова seg — номер сегмента,
    src — время в исходнике (для subs_skip и отчёта check)."""
    skip = [(parse_time(x), parse_time(y)) for x, y in clip.get("subs_skip") or []]
    # близкие сегменты распознаём одним окном с запасом: короткому куску без контекста
    # модель слышит слова хуже
    spans = []
    for g in sorted(segs, key=lambda g: g["a"]):
        if g["subs"]:
            if spans and g["a"] - spans[-1][1] < 60:
                spans[-1][1] = max(spans[-1][1], g["b"])
            else:
                spans.append([g["a"], g["b"]])
    span_words = []
    if fake_words is None:
        for x, y in spans:
            span_words += words_in_range(ccfg, pdir, round(max(0.0, x - 5), 1), round(y + 5, 1))
    words, off = [], 0.0
    raw_all = [_tighten(w) for w in (fake_words if fake_words is not None else span_words)]
    for i, g in enumerate(segs):
        a, b, sp = g["a"], g["b"], g["speed"]
        if g["subs"]:
            for w in raw_all:
                mid = (w["start"] + w["end"]) / 2
                if any(x <= mid < y for x, y in skip):
                    continue
                if a <= mid < b:
                    words.append({**w, "seg": i, "src": w["start"],
                                  "start": off + max(0.0, w["start"] - a) / sp,
                                  "end": off + (min(b, w["end"]) - a) / sp})
        off += g["out"]
    words.sort(key=lambda w: (w["seg"], w["start"]))
    return words


def clip_config(cfg: dict, clip: dict) -> dict:
    """Настройки клипа: config.yaml + defaults плана (уже в cfg) + переопределения клипа."""
    over = {k: clip[k] for k in ("output", "layouts", "subs", "whisper") if isinstance(clip.get(k), dict)}
    if isinstance(clip.get("title_style"), dict):  # title — текст заголовка, title_style — его настройки
        over["title"] = clip["title_style"]
    ccfg = deep_merge(cfg, over)
    if clip.get("subs") is False:
        ccfg["subs"]["enabled"] = False
    return ccfg


def _atempo(speed: float) -> str:
    """atempo принимает 0.5..2 — раскладываем на цепочку."""
    parts = []
    while speed < 0.5:
        parts.append("atempo=0.5")
        speed /= 0.5
    while speed > 2.0:
        parts.append("atempo=2.0")
        speed /= 2.0
    parts.append(f"atempo={speed:.4f}")
    return ",".join(parts)


def load_plan(pdir: Path, plan: str | None) -> dict:
    p = Path(plan) if plan else pdir / "clips.yaml"
    if not p.exists():
        die(f"нет плана {p} — создай его (пример: clips.example.yaml)")
    with open(p, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def safe_id(s: str) -> str:
    return re.sub(r"[^\w\-]+", "_", str(s), flags=re.U).strip("_") or "clip"


def render_clip(cfg: dict, pdir: Path, clip: dict, out_dir: Path, preview_png: bool = False,
                fake_words: list | None = None) -> Path:
    ccfg = clip_config(cfg, clip)
    o = ccfg["output"]
    W, H = int(o["width"]), int(o["height"])
    src = find_source(pdir)
    info = probe(src)
    sw, sh = info["width"], info["height"]
    layout = clip.get("layout", "stream")
    if layout not in ccfg["layouts"]:
        die(f"клип {clip.get('id')}: неизвестная раскладка {layout!r}")
    lcfg = ccfg["layouts"][layout]
    fps = float(o["fps"])

    segs = snap_segments(clip_segments(clip), fps, None if fake_words is not None else info["duration"],
                         clip.get("id"))
    total = sum(g["out"] for g in segs)

    words = []
    if ccfg["subs"].get("enabled", True):
        words = clip_words(ccfg, pdir, clip, segs, fake_words)

    # надписи на отдельных сегментах
    labels, tags, off = [], [], 0.0
    for g in segs:
        if g["text"]:
            labels.append((off, off + g["out"], g["text"]))
        if g["who"]:
            tags.append((off, off + g["out"], g["who"]))
        off += g["out"]

    top = _even(lcfg.get("top_height", 0)) if layout == "stream" else 0
    subs_y = ccfg["subs"].get("y") or (top + 230 if layout == "stream" else int(H * 0.72))
    title_y = ccfg["title"].get("y") or (top if layout == "stream" else 300)

    cid = safe_id(clip.get("id", "clip"))
    out_dir.mkdir(parents=True, exist_ok=True)
    ass_name = f"{cid}.ass"
    (out_dir / ass_name).write_text(
        build_ass(words, 0.0, total, W, H, ccfg["subs"], ccfg["title"], clip.get("title"), subs_y, title_y,
                  labels=labels, label_y=ccfg["title"].get("label_y") or int(H * 0.5),
                  tags=tags, tag_y=ccfg["subs"].get("who_y") or subs_y - int(ccfg["subs"]["size"] * 1.3),
                  cuts=[sum(g["out"] for g in segs[:i]) for i in range(1, len(segs))]),
        encoding="utf-8")

    has_a = info["has_audio"] and not preview_png
    # каждый сегмент — отдельный вход с быстрой перемоткой: не держим в памяти видео между кусками
    inputs, parts, concat_in = [], [], []
    n_in = 0   # номер следующего входа ffmpeg: у сегмента с video_at их два (звук и картинка)
    for i, g in enumerate(segs):
        a, b, sp, z = g["a"], g["b"], g["speed"], g["zoom"]
        # +0.2 с запаса на входе: точную длину отрезают trim/atrim ниже
        seg_in = ["-t", f"{b - a + 0.2:.3f}", "-i", src.resolve()]
        ai = vi = n_in
        if g["video_at"] is None:
            inputs += ["-ss", f"{a:.3f}", *seg_in]
            n_in += 1
        else:
            if has_a:   # звук из [start, end], картинка — со своего места исходника
                inputs += ["-ss", f"{a:.3f}", *seg_in]
                n_in += 1
                vi = n_in
            inputs += ["-ss", f"{g['video_at']:.3f}", *seg_in]
            n_in += 1
        vf = f"[{vi}:v]"
        hf = hide_filter(_hides(ccfg, clip, g["hide_raw"]), sw, sh,
                         g["video_at"] if g["video_at"] is not None else a, b - a, vf, f"[hd{i}]", f"_{i}")
        if hf:
            parts.append(hf)
            vf = f"[hd{i}]"
        if z > 1.0:  # резкий зум на сегмент (jump-zoom), focus — центр в долях кадра
            fx, fy = g["focus"]
            cw, ch = _even(sw / z), _even(sh / z)
            cx = min(max(0, int(fx * sw - cw / 2)), sw - cw)
            cy = min(max(0, int(fy * sh - ch / 2)), sh - ch)
            vf += f"crop={cw}:{ch}:{cx}:{cy},scale={sw}:{sh}:flags=lanczos,"
        # сразу в частоту кадров результата и ровно out секунд: раскладка не считает лишние кадры,
        # а длина видео совпадает со звуком кадр в кадр
        vf += (f"setpts=(PTS-STARTPTS)/{sp:.4f},fps={o['fps']},trim=duration={g['out']:.5f},"
               f"setpts=PTS-STARTPTS,setsar=1[v{i}]")
        parts.append(vf)
        g_layout = g["layout"] or layout
        g_lcfg = deep_merge(ccfg["layouts"][g_layout], (g["layouts"] or {}).get(g_layout))
        if g["cam"]:
            g_lcfg = dict(g_lcfg, cam=g["cam"])
        if g["insets"]:  # врезки берут кадр до раскладки — края, обрезанные blur/stream, тоже видны
            parts.append(f"[v{i}]split=2[vl{i}][vi{i}]")
            parts.append(layout_filter(g_layout, g_lcfg, sw, sh, W, H, f"[vl{i}]", f"[lb{i}]", f"_{i}"))
            parts.append(inset_filter(g["insets"], sw, sh, W, H, f"[vi{i}]", f"[lb{i}]", f"[l{i}]", f"_{i}"))
        else:
            parts.append(layout_filter(g_layout, g_lcfg, sw, sh, W, H, f"[v{i}]", f"[l{i}]", f"_{i}"))
        concat_in.append(f"[l{i}]")
        if has_a:
            af = f"[{ai}:a]asetpts=PTS-STARTPTS"
            if sp != 1.0:
                af += "," + _atempo(sp)
            af += f",aresample=48000,atrim=duration={g['out']:.5f},asetpts=PTS-STARTPTS"
            fd = min(float(o.get("audio_fade", 0.012) or 0), g["out"] / 4)
            if fd > 0:  # микро-фейд на каждой склейке: без него стык щёлкает
                af += f",afade=t=in:d={fd:.3f},afade=t=out:st={g['out'] - fd:.3f}:d={fd:.3f}"
            parts.append(af + f"[a{i}]")
            concat_in.append(f"[a{i}]")
    parts.append("".join(concat_in) + f"concat=n={len(segs)}:v=1:a={1 if has_a else 0}"
                 + ("[lay][ac]" if has_a else "[lay]"))
    fonts = str(FONTS_DIR).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    pb = ccfg["output"].get("progress_bar")
    vtail = "[vs]" if pb else "[v]"
    safe = ""
    if preview_png and clip.get("_safe"):
        # зоны, которые закрывает интерфейс TikTok/Shorts/Reels: шапка, колонка кнопок, описание
        z = ccfg.get("safe_zone") or {}
        st, sb, sr = int(z.get("top", 130)), int(z.get("bottom", 380)), int(z.get("right", 150))
        safe = (f",drawbox=0:0:{W}:{st}:red@0.28:fill,drawbox=0:{H - sb}:{W}:{sb}:red@0.28:fill,"
                f"drawbox={W - sr}:{st}:{sr}:{H - st - sb}:red@0.28:fill")
    parts.append(f"[lay]fps={o['fps']},format=yuv420p,ass={ass_name}:fontsdir='{fonts}'{safe}{vtail}")
    if pb:  # полоска прогресса внизу
        ph = int(pb.get("height", 12)) if isinstance(pb, dict) else 12
        pc = (pb.get("color") if isinstance(pb, dict) else None) or ccfg["subs"]["highlight"]
        parts.append(f"color=c={pc.replace('#', '0x')}:s={W}x{ph}:r={o['fps']}[pbar]")
        parts.append(f"[vs][pbar]overlay=x='-w+w*t/{total:.3f}':y={H - ph}:shortest=1,format=yuv420p[v]")
    if has_a:
        parts.append("[ac]" + ("loudnorm=I=-14:TP=-1.5:LRA=11," if o.get("loudnorm") else "")
                     + "aresample=48000[a]")

    cmd = ["ffmpeg", "-v", "error", *([] if preview_png else ["-stats"]), "-y", *inputs, "-filter_complex", ";".join(parts), "-map", "[v]"]
    if preview_png:
        out = out_dir / f"{cid}.png"
        cmd += ["-ss", "0.5", "-frames:v", "1", out.name]
    else:
        if has_a:
            cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", o.get("audio_bitrate", "160k")]
        codec = o.get("codec", "libx264")
        cmd += ["-c:v", codec]
        if "nvenc" in codec:
            cmd += ["-preset", "p5", "-rc", "vbr", "-cq", str(o["crf"]), "-b:v", "0"]
        else:
            cmd += ["-preset", o.get("preset", "medium"), "-crf", str(o["crf"])]
        now = datetime.now(timezone.utc)
        cmd += ["-t", f"{total:.3f}", "-movflags", "+faststart",
                "-map_metadata", "-1", "-metadata", f"creation_time={now.strftime('%Y-%m-%dT%H:%M:%SZ')}"]
        # Уникальное имя: проект + id + время рендера. Повторная заливка файла с тем же
        # именем выглядит как дубликат, а так каждая версия клипа — новый файл.
        out = out_dir / f"{pdir.name}_{cid}_{now.strftime('%y%m%d-%H%M%S')}.mp4"
        cmd.append(out.name)
    run(cmd, cwd=out_dir)
    if not preview_png:  # старые версии этого клипа больше не нужны
        # только версии ЭТОГО клипа: <проект>_<id>_<ГГММДД-ЧЧММСС>.mp4 (а не «01» ↔ «01_b»)
        stamp = re.compile(re.escape(f"{pdir.name}_{cid}_") + r"\d{6}-\d{6}\.mp4$")
        for old in [*(p for p in out_dir.glob(f"{pdir.name}_{cid}_*.mp4") if stamp.match(p.name)),
                    out_dir / f"{cid}.mp4"]:
            if old.exists() and old != out:
                old.unlink()
    return out


def latest_output(out_dir: Path, project: str, cid: str) -> Path | None:
    stamp = re.compile(re.escape(f"{project}_{cid}_") + r"\d{6}-\d{6}\.mp4$")
    files = [p for p in out_dir.glob(f"{project}_{cid}_*.mp4") if stamp.match(p.name)]
    return max(files, key=lambda p: p.name) if files else None


def write_report(pdir: Path, plan: dict, out_dir: Path) -> Path:
    """out/report.md — готовый отчёт: файл, длина, формат, о чём клип, подпись, описание, хэштеги.
    Поля format / story / desc / tags / title_alt в clips.yaml на монтаж не влияют — они для отчёта."""
    lines = [f"# {pdir.name}: готовые клипы", ""]
    for c in plan.get("clips") or []:
        cid = safe_id(c.get("id", "clip"))
        f = latest_output(out_dir, pdir.name, cid)
        if not f:
            continue
        dur = probe(f)["duration"]
        lines.append(f"## {c.get('id')} — {dur:.1f} с" + (f" · {c['format']}" if c.get("format") else ""))
        lines.append(f"- файл: `{f.name}`")
        if c.get("title"):
            lines.append("- подпись: " + str(c["title"]).replace("\n", " / "))
        alt = c.get("title_alt")
        if alt:
            lines.append("- варианты подписи: " + "; ".join(alt if isinstance(alt, list) else [str(alt)]))
        if c.get("story"):
            lines.append(f"- о чём: {c['story']}")
        if c.get("desc"):
            lines.append(f"- описание: {c['desc']}")
        tags = c.get("tags")
        if tags:
            tags = tags if isinstance(tags, list) else str(tags).split()
            lines.append("- хэштеги: " + " ".join(t if str(t).startswith("#") else f"#{t}" for t in tags))
        lines.append("")
    p = out_dir / "report.md"
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def render(cfg: dict, pdir: Path, plan_path: str | None, only: list[str] | None):
    plan = load_plan(pdir, plan_path)
    pcfg = deep_merge(cfg, plan.get("defaults"))
    clips = plan.get("clips") or []
    ids = [safe_id(c.get("id", "clip")) for c in clips]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        die(f"в плане повторяются id: {', '.join(dup)} — клипы затрут друг друга")
    if only:
        known = {str(c.get("id")) for c in clips}
        for x in only:
            if x not in known:
                print(f"  ! --only {x}: такого id в плане нет")
        clips = [c for c in clips if str(c.get("id")) in only]
    if not clips:
        die("в плане нет клипов (или --only ничего не выбрал)")
    out_dir = pdir / "out"
    for i, c in enumerate(clips, 1):
        segs = clip_segments(c)
        dur = sum(g["out"] for g in segs)
        print(f"[{i}/{len(clips)}] {c.get('id')}  {fmt_time(segs[0]['a'])}  {dur:.1f}s  ({c.get('layout', 'stream')})")
        out = render_clip(pcfg, pdir, c, out_dir)
        print(f"  ✓ {out}")
    rep_p = write_report(pdir, plan, out_dir)
    print(f"✓ готово: {out_dir}  (отчёт: {rep_p.name}; проверка кадров: python -m clipper review {pdir.name})")


def preview(cfg: dict, pdir: Path, at: str, layout: str | None, plan_path: str | None, safe: bool = False):
    """Один кадр готовой раскладки с примером заголовка и субтитров — проверить координаты."""
    pcfg = cfg
    p = Path(plan_path) if plan_path else pdir / "clips.yaml"
    if p.exists():
        pcfg = deep_merge(cfg, (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("defaults"))
    t = parse_time(at)
    layouts = [layout] if layout else ["stream", "blur", "crop"]
    fake = [{"start": t + i * 0.3, "end": t + i * 0.3 + 0.3, "word": w}
            for i, w in enumerate(["пример", "субтитров", "тут"])]
    outs = []
    for lay in layouts:
        clip = {"id": f"preview_{lay}", "start": t, "end": t + 1.0, "layout": lay, "title": "Пример заголовка",
                "_safe": safe}
        outs.append(render_clip(pcfg, pdir, clip, pdir / "frames", preview_png=True, fake_words=fake))
    for o in outs:
        print(f"✓ {o}")
