"""Free promo-video generation for the press mix (content:promo:video).

Stack is deliberately free-only: Pillow renders caption frames, ffmpeg
(very likely preinstalled; imageio-ffmpeg fallback) zooms/cuts/muxes,
narration ladder is espeak-ng -> gTTS (optional) -> silent-with-captions.
No paid services, no API keys.

Output lands in the STPi video-catalog shape so existing loaders pick it
up unchanged: files named <Brand>-Promo-Short-<slug>.mp4 under a videos
dir, sidecar .txt caption, and manifest.json {"videos":[{id,file,title,
caption,kind}]} appended (file entries like "shorts/<name>.mp4").
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap

FONT_BOLD = '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'
FONT_REG = '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'
FPS = 30
SCENE_MIN_S, SCENE_MAX_S, SCENE_DEFAULT_S = 2.5, 9.0, 3.5


def find_ffmpeg():
    env = os.environ.get('PRESSKIT_FFMPEG')
    if env and os.path.exists(env):
        return env
    w = shutil.which('ffmpeg')
    if w:
        return w
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def topic_scenes(topic, config):
    """(label, heading, lines) per scene — hook, points, CTA."""
    brand = (config.get('brand') or {}).get('name', 'Press')
    scenes = [('hook', '', [topic.get('title', 'Untitled')])]
    beats = topic.get('beats') or []
    body = (topic.get('angle') or topic.get('body') or '').strip()
    points = ([body] if body else []) + [b for b in beats if b != body]
    for i, p in enumerate(points[:4]):
        scenes.append((f'point-{i+1}', brand.upper(), [p]))
    cta = [brand]
    if topic.get('asset'):
        cta.append(topic['asset'])
    elif topic.get('url'):
        cta.append(topic['url'])
    scenes.append(('cta', '', cta))
    return scenes


def _font(size, bold=True):
    from PIL import ImageFont
    path = FONT_BOLD if bold else FONT_REG
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


def _wrap(draw, text, font, max_w):
    words = text.split()
    lines, cur = [], ''
    for w in words:
        trial = (cur + ' ' + w).strip()
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur); cur = w
    if cur:
        lines.append(cur)
    return lines


def render_scene(label, heading, lines, size, brand_rgb, accent):
    from PIL import Image, ImageDraw
    w, h = size
    img = Image.new('RGB', size, brand_rgb)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, w, max(10, h // 48)], fill=accent)
    d.rectangle([0, h - max(10, h // 48), w, h], fill=accent)
    if heading:
        f = _font(int(h * 0.030))
        tw = d.textlength(heading, font=f)
        d.text(((w - tw) / 2, h * 0.08), heading, font=f, fill=(255, 255, 255))
    body_font = _font(int(h * (0.052 if label == 'hook' else 0.042)))
    joined = ' '.join(lines)
    wrapped = []
    for part in lines:
        wrapped += _wrap(d, part, body_font, w * 0.84)
    total = sum(d.textbbox((0, 0), ln, font=body_font)[3] for ln in wrapped) + len(wrapped) * h * 0.018
    y = (h - total) / 2
    for ln in wrapped:
        tw = d.textlength(ln, font=body_font)
        d.text(((w - tw) / 2, y), ln, font=body_font, fill=(255, 255, 255))
        y += d.textbbox((0, 0), ln, font=body_font)[3] + h * 0.018
    return img


def narrate(text, wav_path):
    """Free TTS ladder: espeak-ng -> gTTS (optional) -> silent (None)."""
    espeak = shutil.which('espeak-ng') or shutil.which('espeak')
    if espeak and text.strip():
        r = subprocess.run([espeak, '-s', '155', '-w', wav_path, text[:900]],
                           capture_output=True, timeout=120)
        if r.returncode == 0 and os.path.getsize(wav_path) > 1000:
            return wav_path
    try:
        from gtts import gTTS
        gTTS(text=text[:900]).save(wav_path.replace('.wav', '.mp3'))
        # convert mp3 narration to wav via ffmpeg when available
        ff = find_ffmpeg()
        if ff:
            r = subprocess.run([ff, '-y', '-i', wav_path.replace('.wav', '.mp3'), wav_path],
                               capture_output=True, timeout=120)
            if r.returncode == 0:
                return wav_path
        return None
    except Exception:
        return None


def _wav_seconds(path):
    import wave
    try:
        with wave.open(path) as w:
            return w.getnframes() / float(w.getframerate() or 22050)
    except Exception:
        return 0.0


def _slug(text):
    import re
    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')[:48] or 'post'


def build_video(topic, config, out_dir, size=(1080, 1920), ffmpeg=None, keep_scenes=False):
    """Render one promo video + sidecar caption; append catalog manifest entry."""
    ffmpeg = ffmpeg or find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError('ffmpeg not found (install ffmpeg or imageio-ffmpeg)')
    brand_cfg = config.get('brand') or {}
    brand = brand_cfg.get('name', 'Press')
    brand_rgb = tuple(brand_cfg.get('color', [32, 64, 160]))
    digest = hashlib.sha256(topic.get('id', topic.get('title', '')).encode()).digest()
    accent = (digest[0], digest[1], digest[2])
    scenes = topic_scenes(topic, config)
    narration_enabled = config.get('video', {}).get('narration', True)
    os.makedirs(out_dir, exist_ok=True)
    slug = _slug(topic.get('id') or topic.get('title', 'post'))
    fname = f"{brand.replace(' ', '')}-Promo-Short-{slug}.mp4"
    fpath = os.path.join(out_dir, fname)
    with tempfile.TemporaryDirectory() as td:
        inputs, filters = [], []
        audios = []
        for i, (label, heading, lines) in enumerate(scenes):
            img = render_scene(label, heading, lines, size, brand_rgb, accent)
            png = os.path.join(td, f'scene{i}.png')
            img.save(png)
            dur = SCENE_DEFAULT_S
            if narration_enabled:
                wav = os.path.join(td, f'scene{i}.wav')
                text = ' '.join(lines)
                if narrate(text, wav):
                    secs = _wav_seconds(wav)
                    if secs > 0:
                        dur = min(max(secs + 0.4, SCENE_MIN_S), SCENE_MAX_S)
                        audios.append((i, wav))
            frames = int(dur * FPS)
            inputs += ['-loop', '1', '-framerate', str(FPS), '-t', str(dur), '-i', png]
            w, h = size
            filters.append(
                f'[{i}:v]scale={w*2}:{h*2},zoompan=z=\'min(zoom+0.0012,1.14)\':x=\'iw/2-(iw/zoom/2)\':y=\'ih/2-(ih/zoom/2)\':d={frames}:s={w}x{h}:fps={FPS},'
                f'fade=t=in:st=0:d=0.3,fade=t=out:st={max(dur-0.3, 0.01):.2f}:d=0.3,format=yuv420p[v{i}]')
        n = len(scenes)
        concat_v = ''.join(f'[v{i}]' for i in range(n))
        filters.append(f'{concat_v}concat=n={n}:v=1:a=0[vout]')
        # audio: narrated scenes padded to their slot, else silent bed
        audio_inputs = 0
        total_dur = 0.0
        # durations recomputed cheaply: narrated scenes known, others default
        scene_durs = []
        for i, (label, heading, lines) in enumerate(scenes):
            d = SCENE_DEFAULT_S
            for idx_i, wav in audios:
                if idx_i == i:
                    d = min(max(_wav_seconds(wav) + 0.4, SCENE_MIN_S), SCENE_MAX_S)
            scene_durs.append(d)
        total_dur = sum(scene_durs)
        if audios:
            ainputs, afilters, labels = [], [], []
            for k, (i, wav) in enumerate(audios):
                ainputs += ['-i', wav]
                delay_ms = int(sum(scene_durs[:i]) * 1000)
                afilters.append(f'[{n+k}:a]adelay={delay_ms}|{delay_ms},apad[a{k}]')
                labels.append(f'[a{k}]')
            afilters.append(''.join(labels) + f'amix=inputs={len(labels)}:duration=longest[aout]')
            all_inputs = inputs + ainputs
            cmd = [ffmpeg, '-y'] + all_inputs + ['-filter_complex', ';'.join(filters + afilters),
                   '-map', '[vout]', '-map', '[aout]', '-t', f'{total_dur:.2f}',
                   '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23', '-c:a', 'aac', '-shortest', fpath]
        else:
            cmd = [ffmpeg, '-y'] + inputs + ['-f', 'lavfi', '-i', 'anullsrc=r=44100:cl=stereo'] + \
                  ['-filter_complex', ';'.join(filters), '-map', '[vout]', '-map', f'{n}:a',
                   '-t', f'{total_dur:.2f}', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23',
                   '-c:a', 'aac', '-shortest', fpath]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if r.returncode != 0:
            raise RuntimeError('ffmpeg failed: ' + (r.stderr or '')[-500:])
    caption = (topic.get('caption') or topic.get('angle') or topic.get('title', '')).strip()
    if topic.get('asset'):
        caption = (caption + ' ' + topic['asset']).strip()
    with open(os.path.join(out_dir, _slug(fname[:-4]) + '.txt'), 'w', encoding='utf-8') as f:
        f.write(caption + '\n')
    rel = f'shorts/{fname}' if os.path.basename(os.path.abspath(out_dir)) == 'shorts' else fname
    entry = {'id': slug, 'file': rel, 'title': topic.get('title', slug),
             'caption': caption, 'kind': 'short'}
    mpath = os.path.join(out_dir, 'manifest.json') if rel == fname else \
        os.path.join(os.path.dirname(os.path.abspath(out_dir)), 'manifest.json')
    man = {'videos': []}
    if os.path.exists(mpath):
        try:
            man = json.load(open(mpath))
        except Exception:
            man = {'videos': []}
    man.setdefault('videos', [])
    man['videos'] = [v for v in man['videos'] if v.get('file') != rel] + [entry]
    with open(mpath, 'w', encoding='utf-8') as f:
        json.dump(man, f, indent=1)
    return {'file': fpath, 'rel': rel, 'name': fname, 'manifest': mpath, 'entry': entry,
            'duration_s': round(total_dur, 1)}


def is_video_topic(topic):
    return topic.get('format') == 'video' or topic.get('mix') == 'content:promo:video'


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(prog='presskit.video')
    p.add_argument('--config', default='press.json')
    p.add_argument('--topics', default=None)
    p.add_argument('--out', default=None)
    p.add_argument('--size', default='1080x1920')
    a = p.parse_args(argv)
    with open(a.config, encoding='utf-8') as f:
        config = json.load(f)
    topics_file = a.topics or config.get('topics_file', 'topics.json')
    with open(topics_file, encoding='utf-8') as f:
        data = json.load(f)
    topics = data.get('topics', data) if isinstance(data, dict) else data
    vcfg = config.get('video') or {}
    out_dir = a.out or vcfg.get('out_dir') or 'videos'
    if vcfg.get('catalog') == 'stpi':
        out_dir = a.out or os.path.join(os.path.dirname(os.path.abspath(topics_file)), 'videos-repo', 'shorts')
    size = tuple(int(x) for x in a.size.lower().split('x'))
    made = []
    for t in topics:
        if not is_video_topic(t):
            continue
        r = build_video(t, config, out_dir, size=size)
        made.append(r)
        print(f"[video] {r['name']} ({r['duration_s']}s) -> {r['rel']}")
    print(f'[video] generated {len(made)} video(s) into {out_dir}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
