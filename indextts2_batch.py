import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import wave
from pathlib import Path


AUDIO_EXTENSIONS = {".wav", ".mp3", ".flac", ".m4a", ".ogg"}


def read_text(path):
    return Path(path).read_text(encoding="utf-8-sig").strip()


def split_sentences(text):
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []

    pieces = re.split(r"(?<=[。！？；!?;])", text)
    return [piece.strip() for piece in pieces if piece.strip()]


def split_text(text, min_chars=60, max_chars=180):
    sentences = split_sentences(text)
    segments = []
    current = ""

    for sentence in sentences:
        if len(sentence) > max_chars:
            if current:
                segments.append(current)
                current = ""
            segments.extend(split_long_sentence(sentence, max_chars))
            continue

        if current and len(current) + len(sentence) > max_chars:
            segments.append(current)
            current = sentence
        else:
            current += sentence

        if len(current) >= min_chars and current[-1:] in "。！？；!?;":
            segments.append(current)
            current = ""

    if current:
        segments.append(current)

    return segments


def split_long_sentence(sentence, max_chars):
    parts = re.split(r"(?<=[，、,])", sentence)
    chunks = []
    current = ""

    for part in parts:
        part = part.strip()
        if not part:
            continue
        if len(part) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(part[i : i + max_chars] for i in range(0, len(part), max_chars))
            continue
        if current and len(current) + len(part) > max_chars:
            chunks.append(current)
            current = part
        else:
            current += part

    if current:
        chunks.append(current)

    return chunks


def load_json_url(url, timeout=8):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def probe_server(server):
    server = server.rstrip("/")
    tried = []

    for suffix in ("/config", "/info", "/gradio_api/info"):
        url = server + suffix
        tried.append(url)
        try:
            data = load_json_url(url)
        except Exception:
            continue

        if suffix == "/config":
            print_gradio_config(data)
        else:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        return

    print("没有探测到 API 信息。已经尝试：")
    for url in tried:
        print(f"- {url}")
    print("你也可以在浏览器打开：http://localhost:7860/?view=api 查看接口。")


def print_gradio_config(config):
    components = {}
    for component in config.get("components", []):
        props = component.get("props") or {}
        components[component.get("id")] = {
            "type": component.get("type"),
            "label": props.get("label") or props.get("placeholder") or "",
        }

    print("探测到的 Gradio 接口候选：")
    found = False
    for dep in config.get("dependencies", []):
        api_name = dep.get("api_name")
        if not api_name:
            continue
        display_api_name = api_name if str(api_name).startswith("/") else f"/{api_name}"
        found = True
        inputs = [components.get(item, {"type": "unknown", "label": ""}) for item in dep.get("inputs", [])]
        outputs = [components.get(item, {"type": "unknown", "label": ""}) for item in dep.get("outputs", [])]
        print("")
        print(f"api_name: {display_api_name}")
        print("inputs:")
        for item in inputs:
            print(f"  - {item['type']} | {item['label']}")
        print("outputs:")
        for item in outputs:
            print(f"  - {item['type']} | {item['label']}")

    if not found:
        print("没有在 /config 里找到公开 api_name。请打开 http://localhost:7860/?view=api 看看页面是否暴露 API。")


def render_template(value, segment_text, reference_audio):
    if isinstance(value, str):
        if value == "{ref_audio}":
            try:
                from gradio_client import handle_file
            except ImportError:
                return str(reference_audio)
            return handle_file(str(reference_audio))
        if value == "{ref_audio_path}":
            return str(reference_audio)
        return value.replace("{text}", segment_text).replace("{ref_audio}", str(reference_audio))
    if isinstance(value, list):
        return [render_template(item, segment_text, reference_audio) for item in value]
    if isinstance(value, dict):
        return {key: render_template(item, segment_text, reference_audio) for key, item in value.items()}
    return value


def find_audio_path(value):
    if isinstance(value, str):
        path = Path(value)
        if path.suffix.lower() in AUDIO_EXTENSIONS and path.exists():
            return path
        return None
    if isinstance(value, dict):
        for key in ("path", "name"):
            candidate = value.get(key)
            if isinstance(candidate, str):
                path = Path(candidate)
                if path.suffix.lower() in AUDIO_EXTENSIONS and path.exists():
                    return path
        for item in value.values():
            found = find_audio_path(item)
            if found:
                return found
    if isinstance(value, (list, tuple)):
        for item in value:
            found = find_audio_path(item)
            if found:
                return found
    return None


def synthesize_segments(server, api_name, inputs_template, segments, reference_audio, work_dir, delay, on_log=None, on_progress=None):
    def log(message):
        if on_log:
            on_log(message)
        else:
            print(message)

    try:
        from gradio_client import Client
    except ImportError:
        log("缺少 gradio_client。请先运行：pip install -r requirements.txt")
        raise

    client = Client(server)
    if not api_name.startswith("/"):
        api_name = f"/{api_name}"
    segment_audio_dir = work_dir / "segment_audio"
    segment_audio_dir.mkdir(parents=True, exist_ok=True)

    output_paths = []
    for index, segment in enumerate(segments, start=1):
        existing = sorted(segment_audio_dir.glob(f"{index:03d}.*"))
        existing = [path for path in existing if path.suffix.lower() in AUDIO_EXTENSIONS]
        if existing:
            log(f"[跳过] 第 {index} 段已存在：{existing[0].name}")
            output_paths.append(existing[0])
            if on_progress:
                on_progress(index, len(segments))
            continue

        log(f"[生成] 第 {index}/{len(segments)} 段，{len(segment)} 字")
        args = render_template(inputs_template, segment, reference_audio)
        result = client.predict(*args, api_name=api_name)
        audio_path = find_audio_path(result)

        if not audio_path:
            raise RuntimeError(f"第 {index} 段没有找到音频输出，接口返回：{result!r}")

        target = segment_audio_dir / f"{index:03d}{audio_path.suffix.lower()}"
        shutil.copyfile(audio_path, target)
        output_paths.append(target)
        if on_progress:
            on_progress(index, len(segments))

        if delay > 0:
            time.sleep(delay)

    return output_paths


def merge_with_ffmpeg(audio_paths, output_path):
    list_file = output_path.parent / "ffmpeg_concat.txt"
    lines = []
    for path in audio_paths:
        safe_path = str(path.resolve()).replace("'", "'\\''")
        lines.append(f"file '{safe_path}'")
    list_file.write_text("\n".join(lines), encoding="utf-8")

    command = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_file),
        "-c",
        "copy",
        str(output_path),
    ]
    subprocess.run(command, check=True)


def merge_wav(audio_paths, output_path, pause_ms=150):
    if not audio_paths:
        raise ValueError("没有可合并的音频。")

    params = None
    frames = []

    for path in audio_paths:
        with wave.open(str(path), "rb") as wav:
            if params is None:
                params = wav.getparams()
            elif wav.getparams()[:3] != params[:3]:
                raise ValueError("WAV 参数不一致，请安装 ffmpeg 后用 --merge ffmpeg 合成。")

            frames.append(wav.readframes(wav.getnframes()))

    channels = params.nchannels
    sample_width = params.sampwidth
    frame_rate = params.framerate
    pause_frames = int(frame_rate * pause_ms / 1000)
    silence = b"\x00" * pause_frames * channels * sample_width

    with wave.open(str(output_path), "wb") as output:
        output.setparams(params)
        for index, frame in enumerate(frames):
            if index:
                output.writeframes(silence)
            output.writeframes(frame)


def write_segments(segments, work_dir):
    work_dir.mkdir(parents=True, exist_ok=True)
    json_path = work_dir / "segments.json"
    txt_path = work_dir / "segments.txt"

    json_path.write_text(json.dumps(segments, ensure_ascii=False, indent=2), encoding="utf-8")
    txt_path.write_text(
        "\n\n".join(f"{index:03d}. {segment}" for index, segment in enumerate(segments, start=1)),
        encoding="utf-8",
    )
    return json_path, txt_path


def main():
    parser = argparse.ArgumentParser(description="把长文本拆段，批量调用本地 indextts2/Gradio，并合成完整音频。")
    parser.add_argument("--mode", choices=("probe", "split", "run", "merge"), default="run")
    parser.add_argument("--server", default="http://localhost:7860")
    parser.add_argument("--text-file")
    parser.add_argument("--reference-audio")
    parser.add_argument("--output", default="final.wav")
    parser.add_argument("--work-dir", default="indextts2_batch_output")
    parser.add_argument("--api-name", help="Gradio API 名称，例如 /predict 或 /infer")
    parser.add_argument(
        "--inputs-json",
        help='接口参数模板，例如：["{ref_audio}", "{text}", "zh"]。其中 {text} 会替换成当前分段。',
    )
    parser.add_argument("--min-chars", type=int, default=60)
    parser.add_argument("--max-chars", type=int, default=180)
    parser.add_argument("--delay", type=float, default=0.2)
    parser.add_argument("--merge", choices=("wav", "ffmpeg"), default="wav")
    parser.add_argument("--pause-ms", type=int, default=150)
    args = parser.parse_args()

    if args.mode == "probe":
        probe_server(args.server)
        return

    work_dir = Path(args.work_dir)
    output_path = Path(args.output)

    if args.mode in ("split", "run"):
        if not args.text_file:
            parser.error("--text-file 是必填项")
        text = read_text(args.text_file)
        segments = split_text(text, args.min_chars, args.max_chars)
        json_path, txt_path = write_segments(segments, work_dir)
        print(f"已拆成 {len(segments)} 段：")
        print(f"- {json_path}")
        print(f"- {txt_path}")
    else:
        segments = []

    if args.mode == "split":
        return

    if args.mode == "run":
        if not args.reference_audio:
            parser.error("--reference-audio 是必填项")
        if not args.api_name:
            parser.error("--api-name 是必填项。先运行 --mode probe 查看接口名。")
        if not args.inputs_json:
            parser.error("--inputs-json 是必填项。先运行 --mode probe 查看参数顺序。")

        inputs_template = json.loads(args.inputs_json)
        if not isinstance(inputs_template, list):
            parser.error("--inputs-json 需要是 JSON 数组，例如：[\"{ref_audio}\", \"{text}\"]")
        audio_paths = synthesize_segments(
            args.server,
            args.api_name,
            inputs_template,
            segments,
            Path(args.reference_audio),
            work_dir,
            args.delay,
        )
    else:
        audio_dir = work_dir / "segment_audio"
        audio_paths = sorted(path for path in audio_dir.iterdir() if path.suffix.lower() in AUDIO_EXTENSIONS)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if args.merge == "ffmpeg":
        merge_with_ffmpeg(audio_paths, output_path)
    else:
        merge_wav(audio_paths, output_path, args.pause_ms)

    print(f"完成：{output_path}")


if __name__ == "__main__":
    main()
