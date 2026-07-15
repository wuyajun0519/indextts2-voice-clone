import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from creator_paths import prepare_voice_data
from multipart_form import parse_multipart

from indextts2_batch import (
    AUDIO_EXTENSIONS,
    load_json_url,
    merge_wav,
    split_text,
)


APP_DIR = Path(__file__).resolve().parent
DATA_DIR = prepare_voice_data(APP_DIR)
CONFIG_PATH = DATA_DIR / "config.json"
RUNS_DIR = DATA_DIR / "mac_runs"
LATEST_PROJECT_PATH = DATA_DIR / "latest_project.txt"
AUDIO_CACHE_TTL_SECONDS = 24 * 60 * 60
PROJECTS = {}
PROJECTS_LOCK = threading.Lock()
GENERATION_LOCK = threading.Lock()
ACTIVE_GENERATION = None


DEFAULT_CONFIG = {
    "server": "",
    "api_name": "/gen_single",
    "inputs_template": [
        "与音色参考音频相同",
        "{ref_audio}",
        "{text}",
        None,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        "",
        False,
        120,
        True,
        0.8,
        30,
        0.8,
        0.3,
        8,
        4,
        1500,
    ],
    "min_chars": 50,
    "max_chars": 160,
    "pause_ms": 250,
    "batch_pause_seconds": 1,
    "emotion_weight": 0.9,
    "emotion_mode": "voice",
    "emotion_vector": [0, 0, 0, 0, 0, 0, 0, 0],
    "output_name": "final.wav",
}


def json_response(handler, payload, status=200):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def load_config():
    if not CONFIG_PATH.exists():
        return dict(DEFAULT_CONFIG)
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return dict(DEFAULT_CONFIG)
    config = dict(DEFAULT_CONFIG)
    config.update({key: value for key, value in data.items() if key in DEFAULT_CONFIG})
    config["server"] = normalize_server(config.get("server", ""))
    config["inputs_template"] = normalize_inputs_template(config.get("inputs_template"))
    config["emotion_mode"] = config.get("emotion_mode") if config.get("emotion_mode") in ("voice", "audio", "fine") else "voice"
    vector = config.get("emotion_vector")
    if not isinstance(vector, list) or len(vector) != 8:
        vector = [0.0] * 8
    config["emotion_vector"] = [max(0.0, min(1.0, float(value))) for value in vector]
    return config


def normalize_server(server):
    server = str(server or "").strip()
    if server.startswith("ttp://"):
        server = "h" + server
    if server and not server.startswith(("http://", "https://")):
        server = "http://" + server
    return server.rstrip("/")


def save_config(config):
    clean = dict(DEFAULT_CONFIG)
    clean.update({key: config.get(key, value) for key, value in DEFAULT_CONFIG.items()})
    if isinstance(clean.get("inputs_template"), str):
        clean["inputs_template"] = json.loads(clean["inputs_template"])
    clean["inputs_template"] = normalize_inputs_template(clean.get("inputs_template"))
    clean["server"] = normalize_server(clean.get("server", ""))
    clean["min_chars"] = int(clean["min_chars"])
    clean["max_chars"] = int(clean["max_chars"])
    clean["pause_ms"] = int(clean["pause_ms"])
    clean["batch_pause_seconds"] = max(0, int(clean["batch_pause_seconds"]))
    clean["emotion_weight"] = max(0.0, min(1.0, float(clean.get("emotion_weight", 0.9))))
    clean["emotion_mode"] = clean.get("emotion_mode") if clean.get("emotion_mode") in ("voice", "audio", "fine") else "voice"
    vector = clean.get("emotion_vector")
    if not isinstance(vector, list) or len(vector) != 8:
        vector = [0.0] * 8
    clean["emotion_vector"] = [max(0.0, min(1.0, float(value))) for value in vector]
    CONFIG_PATH.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return clean


def normalize_inputs_template(template):
    if not isinstance(template, list):
        return list(DEFAULT_CONFIG["inputs_template"])
    normalized = list(template)
    # 官方 IndexTTS2 /gen_single 当前为 24 参数；部分定制服务在索引 16
    # 增加 speech_speed 后为 25 参数。两种模板都原样保留，避免客户端
    # 擅自插入参数导致 Gradio 参数数量不匹配。
    if len(normalized) in (24, 25):
        return normalized
    return normalized or list(DEFAULT_CONFIG["inputs_template"])


def parse_gradio_config(config):
    components = {}
    for component in config.get("components", []):
        props = component.get("props") or {}
        components[component.get("id")] = {
            "type": component.get("type") or "unknown",
            "label": props.get("label") or props.get("placeholder") or "",
            "value": props.get("value"),
            "choices": props.get("choices"),
        }

    endpoints = []
    for dep in config.get("dependencies", []):
        api_name = dep.get("api_name")
        if not api_name:
            continue
        api_name = str(api_name)
        if not api_name.startswith("/"):
            api_name = f"/{api_name}"

        inputs = [components.get(item, {"type": "unknown", "label": ""}) for item in dep.get("inputs", [])]
        outputs = [components.get(item, {"type": "unknown", "label": ""}) for item in dep.get("outputs", [])]
        endpoints.append(
            {
                "api_name": api_name,
                "inputs": inputs,
                "outputs": outputs,
                "suggested_inputs_template": guess_inputs_template(inputs),
            }
        )
    return endpoints


def guess_inputs_template(inputs):
    template = []
    used_text = False
    used_audio = False
    for item in inputs:
        kind = (item.get("type") or "").lower()
        label = (item.get("label") or "").lower()
        haystack = kind + label

        if not used_audio and any(token in haystack for token in ("audio", "wav", "参考", "prompt", "ref")):
            template.append("{ref_audio}")
            used_audio = True
        elif "audio" in kind:
            template.append(None)
        elif not used_text and any(token in haystack for token in ("textbox", "text", "文本", "合成", "生成")):
            template.append("{text}")
            used_text = True
        elif "radio" in kind:
            template.append(item.get("value") or "")
        elif "checkbox" in kind:
            template.append(bool(item.get("value")))
        elif any(token in kind for token in ("number", "slider")):
            template.append(item.get("value") if item.get("value") is not None else 0)
        else:
            template.append(item.get("value") if item.get("value") is not None else "")
    return template


def new_project_id():
    return time.strftime("%Y%m%d_%H%M%S")


def normalize_segments(segments):
    normalized = []
    for index, item in enumerate(segments, start=1):
        text = item.get("text", item) if isinstance(item, dict) else item
        text = str(text).strip()
        if not text:
            continue
        normalized.append(
            {
                "id": index,
                "text": text,
                "status": "pending",
                "audio_url": "",
                "audio_path": "",
                "error": "",
            }
        )
    return normalized


def resolve_project_output(project_id, relative_parts):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(project_id or "")):
        return None
    runs_root = RUNS_DIR.resolve()
    project_root = (runs_root / project_id).resolve()
    if project_root.parent != runs_root:
        return None
    file_path = (project_root / Path(*relative_parts)).resolve()
    if project_root not in file_path.parents:
        return None
    return file_path


def get_project(project_id):
    with PROJECTS_LOCK:
        return PROJECTS.get(project_id)


def _sanitize_loaded_project(project):
    """统一补字段、把异常中断的状态复位。"""
    project.setdefault("logs", [])
    project.setdefault("saved", False)
    project.setdefault("source_text", "\n\n".join(item.get("text", "") for item in project.get("segments", [])))
    project.setdefault("stop_requested", False)
    project.setdefault("emotion_audio", "")
    project.setdefault("emotion_name", "")
    project.setdefault("emotion_weight", 0.9)
    project.setdefault("emotion_mode", "audio" if project.get("emotion_audio") else "voice")
    project.setdefault("emotion_vector", [0.0] * 8)
    project.setdefault("uploaded_emotion", "")
    project.setdefault("voice_enhance", False)
    if project.get("status") in ("running", "stopping"):
        project["status"] = "ready"
        project["stop_requested"] = True
        project["logs"].append("上次 APP 关闭时仍在生成，已停止后续排队。")
    for segment in project.get("segments", []):
        if segment.get("status") == "running":
            segment["status"] = "pending"
            segment["error"] = ""
    return project


def persist_project(project):
    """写盘保进度（防崩溃丢数据），并把它登记为「当前项目」。
    注意：写盘 != 进历史。是否进历史由 project['saved'] 决定。"""
    try:
        run_dir = Path(project["run_dir"])
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "project.json").write_text(json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8")
        LATEST_PROJECT_PATH.write_text(project["id"], encoding="utf-8")
    except Exception:
        pass


def load_saved_projects():
    """启动永远空白，不自动恢复任何项目——彻底根治新旧打架。
    想接着跑上次的，必须先手动『保存』过，再从『历史项目』里打开。"""
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    # 清掉『当前项目』指针，确保启动界面是干净的
    try:
        LATEST_PROJECT_PATH.write_text("", encoding="utf-8")
    except Exception:
        pass
    cleanup_expired_audio_cache()


def cleanup_expired_audio_cache(protect_project_id=""):
    """超过 24 小时后清理项目音频缓存，只保留轻量项目记录。"""
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for project_file in RUNS_DIR.glob("*/project.json"):
        try:
            data = json.loads(project_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        project_id = data.get("id") or project_file.parent.name
        if project_id == protect_project_id:
            continue
        if now - project_file.stat().st_mtime < AUDIO_CACHE_TTL_SECONDS:
            continue

        run_dir = project_file.parent
        removed_any = False
        segment_audio_dir = run_dir / "segment_audio"
        if segment_audio_dir.exists():
            shutil.rmtree(segment_audio_dir, ignore_errors=True)
            removed_any = True

        audio_paths = set()
        for key in ("reference_audio", "emotion_audio", "final_path"):
            value = data.get(key)
            if value:
                audio_paths.add(Path(value))
        for path in run_dir.iterdir():
            if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS:
                audio_paths.add(path)

        for path in audio_paths:
            try:
                if path.exists() and path.parent == run_dir:
                    path.unlink()
                    removed_any = True
            except OSError:
                pass

        if removed_any:
            for segment in data.get("segments", []):
                if segment.get("audio_path") or segment.get("audio_url"):
                    segment["audio_path"] = ""
                    segment["audio_url"] = ""
                    if segment.get("status") == "done":
                        segment["status"] = "expired"
            data["reference_audio"] = ""
            data["uploaded_reference"] = ""
            data["emotion_audio"] = ""
            data["uploaded_emotion"] = ""
            data["final_path"] = ""
            data["final_url"] = ""
            data.setdefault("logs", []).append("超过 24 小时，已自动清理本项目的音频缓存。")
            project_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_project_from_disk(project_id):
    """按需把某个历史项目从磁盘读进内存（用于打开历史）。"""
    if not project_id:
        return None
    project_file = RUNS_DIR / project_id / "project.json"
    if not project_file.exists():
        return None
    try:
        project = _sanitize_loaded_project(json.loads(project_file.read_text(encoding="utf-8")))
    except Exception:
        return None
    with PROJECTS_LOCK:
        PROJECTS[project["id"]] = project
    return project


def list_projects():
    """扫描磁盘列出所有『已保存』的历史项目，按时间倒序。草稿不算历史。"""
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for project_file in RUNS_DIR.glob("*/project.json"):
        try:
            data = json.loads(project_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not data.get("id") or not data.get("saved"):
            continue
        items.append({
            "id": data["id"],
            "title": data.get("title") or data.get("reference_name") or data["id"],
            "reference_name": data.get("reference_name", ""),
            "status": data.get("status", "ready"),
            "segment_count": len(data.get("segments", [])),
            "saved_at": data.get("saved_at", data["id"]),
        })
    items.sort(key=lambda x: x.get("saved_at", ""), reverse=True)
    return items


def save_project_to_history(project_id, title="", force=False):
    """把当前项目正式存进历史（打『保留』标记）。
    返回 dict：
      {"status":"duplicate", "title":...}  —— 有同名历史项目且未确认覆盖
      {"status":"ok", "project":snapshot}  —— 保存成功
      None —— 项目不存在
    """
    title = (title or "").strip() or "未命名"

    # 同名检测：扫描已保存历史里 title 相同、但不是自己的项目
    existing = [p for p in list_projects()
                if (p.get("title") or "").strip() == title and p.get("id") != project_id]

    if existing and not force:
        return {"status": "duplicate", "title": title}

    with PROJECTS_LOCK:
        project = PROJECTS.get(project_id)
        if not project:
            return None
        project["saved"] = True
        project["saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        project["title"] = title
        persist_project(project)
        snapshot = project_snapshot(project)

    # 确认覆盖：把同名的旧历史项目删掉（数据层），只留这一个
    if existing and force:
        for old in existing:
            delete_project(old["id"])

    return {"status": "ok", "project": snapshot}


def delete_project(project_id, is_current=False):
    """彻底删除一个项目：内存 + 磁盘目录全部清掉。"""
    with PROJECTS_LOCK:
        PROJECTS.pop(project_id, None)
    run_dir = RUNS_DIR / project_id
    if run_dir.exists():
        shutil.rmtree(run_dir, ignore_errors=True)
    # 如果删的是当前项目，清掉指针
    if is_current and LATEST_PROJECT_PATH.exists():
        try:
            if LATEST_PROJECT_PATH.read_text(encoding="utf-8").strip() == project_id:
                LATEST_PROJECT_PATH.write_text("", encoding="utf-8")
        except Exception:
            pass


def clear_current_project():
    """清空当前项目：未保存的连磁盘一起删，已保存的只解除『当前』指针（保留在历史里）。"""
    current_id = ""
    if LATEST_PROJECT_PATH.exists():
        current_id = LATEST_PROJECT_PATH.read_text(encoding="utf-8").strip()
    if not current_id:
        return
    project = get_project(current_id) or load_project_from_disk(current_id)
    is_saved = bool(project and project.get("saved"))
    if is_saved:
        # 已存进历史，只松开当前指针，不删数据
        with PROJECTS_LOCK:
            PROJECTS.pop(current_id, None)
        LATEST_PROJECT_PATH.write_text("", encoding="utf-8")
    else:
        # 未保存的草稿，整个删掉
        delete_project(current_id, is_current=True)


def latest_project():
    project_id = ""
    if LATEST_PROJECT_PATH.exists():
        project_id = LATEST_PROJECT_PATH.read_text(encoding="utf-8").strip()
    if not project_id:
        return None
    with PROJECTS_LOCK:
        if project_id in PROJECTS:
            return PROJECTS[project_id]
    # 内存没有就尝试从磁盘按需加载（不再回退到『随便挑最后一个』）
    return load_project_from_disk(project_id)


def project_snapshot(project):
    return {
        key: value
        for key, value in project.items()
        if key not in ("inputs_template", "reference_audio", "uploaded_reference", "emotion_audio", "uploaded_emotion")
    }


def append_log(project_id, message):
    with PROJECTS_LOCK:
        project = PROJECTS.get(project_id)
        if project:
            project["logs"].append(message)
            persist_project(project)


def update_project(project_id, **fields):
    with PROJECTS_LOCK:
        project = PROJECTS.get(project_id)
        if project:
            project.update(fields)
            persist_project(project)


def update_segment(project_id, segment_id, **fields):
    with PROJECTS_LOCK:
        project = PROJECTS.get(project_id)
        if not project:
            return
        for segment in project["segments"]:
            if int(segment["id"]) == int(segment_id):
                segment.update(fields)
                persist_project(project)
                return


def start_generation_job(project_id, label):
    global ACTIVE_GENERATION
    with GENERATION_LOCK:
        if ACTIVE_GENERATION:
            raise RuntimeError(f"已有生成任务正在运行：{ACTIVE_GENERATION['label']}。请等它完成，或先点击停止生成。")
        ACTIVE_GENERATION = {"project_id": project_id, "label": label, "started_at": time.time()}


def finish_generation_job(project_id):
    global ACTIVE_GENERATION
    with GENERATION_LOCK:
        if ACTIVE_GENERATION and ACTIVE_GENERATION.get("project_id") == project_id:
            ACTIVE_GENERATION = None


def wait_between_segments(project_id, seconds):
    seconds = max(0, int(seconds or 0))
    if seconds <= 0:
        return
    append_log(project_id, f"批量质量模式：休息 {seconds} 秒后继续下一段。")
    for _ in range(seconds):
        latest = get_project(project_id)
        if not latest or latest.get("stop_requested"):
            return
        time.sleep(1)


def upload_file_to_gradio(server, path):
    file_path = Path(path)
    mime_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"

    last_error = None
    for upload_path in ("/gradio_api/upload", "/upload"):
        boundary = "----codex" + uuid.uuid4().hex
        body = [
            f"--{boundary}\r\n".encode("utf-8"),
            f'Content-Disposition: form-data; name="files"; filename="{file_path.name}"\r\n'.encode("utf-8"),
            f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"),
            file_path.read_bytes(),
            b"\r\n",
            f"--{boundary}--\r\n".encode("utf-8"),
        ]
        request = urllib.request.Request(
            server.rstrip("/") + upload_path,
            data=b"".join(body),
            method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                uploaded = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code == 404:
                continue
            raise
        except Exception as exc:
            last_error = exc
            raise
    else:
        raise RuntimeError(f"参考音频上传失败：Windows 不支持 /gradio_api/upload 或 /upload。最后错误：{last_error}")

    if not uploaded:
        raise RuntimeError("参考音频上传失败。")
    return uploaded[0]


def make_gradio_file_data(path, uploaded_path):
    return {
        "path": uploaded_path,
        "orig_name": Path(path).name,
        "meta": {"_type": "gradio.FileData"},
    }


def ensure_uploaded_reference(project):
    uploaded = project.get("uploaded_reference")
    if uploaded:
        return uploaded

    uploaded = upload_file_to_gradio(project["server"], Path(project["reference_audio"]))
    with PROJECTS_LOCK:
        current = PROJECTS.get(project["id"])
        if current is not None:
            current["uploaded_reference"] = uploaded
    project["uploaded_reference"] = uploaded
    return uploaded


def ensure_uploaded_emotion(project):
    emotion_audio = project.get("emotion_audio")
    if not emotion_audio:
        return ""
    uploaded = project.get("uploaded_emotion")
    if uploaded:
        return uploaded
    uploaded = upload_file_to_gradio(project["server"], Path(emotion_audio))
    with PROJECTS_LOCK:
        current = PROJECTS.get(project["id"])
        if current is not None:
            current["uploaded_emotion"] = uploaded
    project["uploaded_emotion"] = uploaded
    return uploaded


def render_template_for_gradio5(value, segment_text, reference_audio, server, uploaded_reference=None,
                                emotion_audio=None, uploaded_emotion=None):
    if isinstance(value, str):
        if value == "{ref_audio}":
            uploaded = uploaded_reference or upload_file_to_gradio(server, reference_audio)
            return make_gradio_file_data(reference_audio, uploaded)
        if value == "{ref_audio_path}":
            return str(reference_audio)
        if value == "{emotion_audio}":
            if not emotion_audio:
                return None
            uploaded = uploaded_emotion or upload_file_to_gradio(server, emotion_audio)
            return make_gradio_file_data(emotion_audio, uploaded)
        if value == "{emotion_audio_path}":
            return str(emotion_audio) if emotion_audio else ""
        return value.replace("{text}", segment_text).replace("{ref_audio}", str(reference_audio))
    if isinstance(value, list):
        return [render_template_for_gradio5(item, segment_text, reference_audio, server, uploaded_reference,
                                            emotion_audio, uploaded_emotion) for item in value]
    if isinstance(value, dict):
        return {key: render_template_for_gradio5(item, segment_text, reference_audio, server, uploaded_reference,
                                                 emotion_audio, uploaded_emotion) for key, item in value.items()}
    return value


def call_gradio5(server, api_name, args):
    endpoint = api_name.lstrip("/")
    url = server.rstrip("/") + f"/gradio_api/run/{endpoint}"
    payload = json.dumps({"data": args}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # 把 Windows 端返回的真实错误内容读出来，方便排查（否则只剩 HTTP Error 500）
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:
            detail = ""
        detail = (detail or "").strip()
        snippet = detail[:5000] if detail else "（服务端没有返回错误详情）"
        raise RuntimeError(
            f"Windows 服务返回 {exc.code} 错误。\n请求地址：{url}\n参数个数：{len(args)}\n服务端返回：{snippet}"
        ) from None


def call_fastapi_predict(server, api_name, reference_audio, text, target):
    endpoint = api_name if api_name.startswith("/") else f"/{api_name}"
    url = server.rstrip("/") + endpoint
    file_path = Path(reference_audio)
    mime_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
    boundary = "----codex" + uuid.uuid4().hex
    body = [
        f"--{boundary}\r\n".encode("utf-8"),
        f'Content-Disposition: form-data; name="ref_audio"; filename="{file_path.name}"\r\n'.encode("utf-8"),
        f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"),
        file_path.read_bytes(),
        b"\r\n",
        f"--{boundary}\r\n".encode("utf-8"),
        b'Content-Disposition: form-data; name="text"\r\n\r\n',
        str(text).encode("utf-8"),
        b"\r\n",
        f"--{boundary}--\r\n".encode("utf-8"),
    ]
    request = urllib.request.Request(
        url,
        data=b"".join(body),
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            content_type = response.headers.get("Content-Type", "")
            data = response.read()
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:
            detail = ""
        snippet = (detail or "（服务端没有返回错误详情）")[:5000]
        raise RuntimeError(
            f"Windows FastAPI 返回 {exc.code} 错误。\n请求地址：{url}\n服务端返回：{snippet}"
        ) from None

    if "application/json" in content_type:
        payload = json.loads(data.decode("utf-8"))
        file_url = find_file_url(payload)
        if file_url:
            download_url(file_url, target)
            return
        raise RuntimeError(f"FastAPI /predict 没有返回音频文件：{payload!r}")

    target.write_bytes(data)


def find_file_url(value):
    if isinstance(value, dict):
        if isinstance(value.get("url"), str):
            return value["url"]
        for item in value.values():
            found = find_file_url(item)
            if found:
                return found
    if isinstance(value, list):
        for item in value:
            found = find_file_url(item)
            if found:
                return found
    return None


def download_url(url, target):
    with urllib.request.urlopen(url, timeout=120) as response:
        target.write_bytes(response.read())


def synthesize_one(project, segment):
    started_at = time.time()
    server = project["server"]
    api_name = project["api_name"]
    if not api_name.startswith("/"):
        api_name = f"/{api_name}"

    run_dir = Path(project["run_dir"])
    segment_audio_dir = run_dir / "segment_audio"
    segment_audio_dir.mkdir(parents=True, exist_ok=True)

    if api_name == "/predict":
        target = segment_audio_dir / f"{int(segment['id']):03d}.wav"
        call_fastapi_predict(server, api_name, Path(project["reference_audio"]), segment["text"], target)
        return target, time.time() - started_at

    uploaded_reference = ensure_uploaded_reference(project)
    emotion_audio = Path(project["emotion_audio"]) if project.get("emotion_audio") else None
    uploaded_emotion = ensure_uploaded_emotion(project) if emotion_audio else ""
    args = render_template_for_gradio5(
        project["inputs_template"],
        segment["text"],
        Path(project["reference_audio"]),
        server,
        uploaded_reference,
        emotion_audio,
        uploaded_emotion,
    )
    result = call_gradio5(server, api_name, args)
    file_url = find_file_url(result)
    if not file_url:
        raise RuntimeError(f"接口没有返回音频文件：{result!r}")

    suffix = Path(urllib.parse.urlparse(file_url).path).suffix.lower() or ".wav"
    target = segment_audio_dir / f"{int(segment['id']):03d}{suffix}"
    download_url(file_url, target)
    return target, time.time() - started_at


def run_generate_segment(project_id, segment_id, text):
    project = get_project(project_id)
    if not project:
        return

    update_segment(project_id, segment_id, text=text, status="running", error="")
    append_log(project_id, f"开始生成第 {int(segment_id):02d} 段。")

    try:
        current_project = get_project(project_id)
        segment = next(item for item in current_project["segments"] if int(item["id"]) == int(segment_id))
        audio_path, elapsed = synthesize_one(current_project, segment)
        update_segment(
            project_id,
            segment_id,
            status="done",
            audio_path=str(audio_path),
            audio_url=f"/outputs/{project_id}/segment_audio/{audio_path.name}",
            error="",
        )
        append_log(project_id, f"第 {int(segment_id):02d} 段已生成，用时 {elapsed:.1f} 秒。")
    except Exception as exc:
        update_segment(project_id, segment_id, status="error", error=str(exc))
        append_log(project_id, f"第 {int(segment_id):02d} 段失败：{exc}")
        append_log(project_id, traceback.format_exc())


def run_generate_all(project_id):
    try:
        start_generation_job(project_id, "全部生成")
    except Exception as exc:
        append_log(project_id, str(exc))
        return

    project = get_project(project_id)
    if not project:
        finish_generation_job(project_id)
        return
    try:
        update_project(project_id, status="running", stop_requested=False)
        append_log(project_id, "开始全部生成。")

        for segment in list(project["segments"]):
            latest = get_project(project_id)
            if not latest:
                return
            if latest.get("stop_requested"):
                update_project(project_id, status="ready")
                append_log(project_id, "已停止生成，后续段落不会继续生成。")
                return
            current = next((item for item in latest["segments"] if item["id"] == segment["id"]), None)
            if not current:
                continue
            if current.get("status") == "done" and current.get("audio_path"):
                continue
            run_generate_segment(project_id, current["id"], current["text"])
            latest = get_project(project_id)
            has_next_pending = any(
                item.get("status") != "done" or not item.get("audio_path")
                for item in (latest or {}).get("segments", [])
                if int(item.get("id", 0)) > int(current["id"])
            )
            if latest and not latest.get("stop_requested") and has_next_pending:
                wait_between_segments(project_id, latest.get("batch_pause_seconds", 1))

        update_project(project_id, status="ready")
        append_log(project_id, "全部生成流程结束。")
    finally:
        finish_generation_job(project_id)


def run_generate_one_locked(project_id, segment_id, text):
    try:
        start_generation_job(project_id, f"第 {int(segment_id):02d} 段")
    except Exception as exc:
        append_log(project_id, str(exc))
        update_segment(project_id, segment_id, status="error", error=str(exc))
        return
    try:
        run_generate_segment(project_id, segment_id, text)
    finally:
        finish_generation_job(project_id)


def stop_project_generation(project_id):
    project = get_project(project_id)
    if not project:
        raise ValueError("项目不存在。")
    update_project(project_id, stop_requested=True, status="stopping")
    append_log(project_id, "已请求停止生成。当前这一段如果已提交到 Windows，会等它返回后停止后续段落。")


def enhance_voice_audio(audio_path):
    """应用超响穿透 V2，不改变音高与时长。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("没有找到 ffmpeg，无法执行人声增强。")
    audio_path = Path(audio_path)
    temp_path = audio_path.with_name(f"{audio_path.stem}.enhancing.wav")
    filter_chain = (
        # 第一层：原 B 版基础质感
        "highpass=f=78,"
        "equalizer=f=240:t=q:w=1.05:g=-2,"
        "equalizer=f=3400:t=q:w=0.9:g=1.8,"
        "equalizer=f=7200:t=q:w=0.8:g=0.9,"
        "deesser=i=0.22:m=0.36:f=0.58,"
        "acompressor=threshold=0.126:ratio=3:attack=14:release=90:"
        "makeup=1.45:knee=3.5:mix=0.96,"
        "asoftclip=type=tanh:threshold=0.88:output=0.98:param=0.7:oversample=4,"
        "loudnorm=I=-14.5:TP=-1:LRA=4,"
        # 第二层：超响穿透 V2
        "equalizer=f=260:t=q:w=1.1:g=-0.8,"
        "equalizer=f=3200:t=q:w=0.95:g=0.8,"
        "deesser=i=0.16:m=0.28:f=0.59,"
        "speechnorm=p=0.82:e=6:c=3:t=0.015:r=0.0005:f=0.0015,"
        "acompressor=threshold=0.22:ratio=3.5:attack=4:release=65:"
        "makeup=1.35:knee=4,"
        "asoftclip=type=tanh:threshold=0.70:output=0.98:param=0.65:oversample=8,"
        "loudnorm=I=-9.8:TP=-0.8:LRA=1.8,"
        "volume=1.05dB,"
        "alimiter=limit=0.72:attack=3:release=55:level=false,"
        # 第三层：最终响度校准，不改变音高与时长
        "loudnorm=I=-12.7:TP=-0.8:LRA=2"
    )
    try:
        result = subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(audio_path), "-af", filter_chain,
                "-ar", "44100", "-c:a", "pcm_s24le", str(temp_path),
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0 or not temp_path.exists():
            raise RuntimeError((result.stderr or "ffmpeg 处理失败").strip())
        temp_path.replace(audio_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def merge_project_audio(project_id, ordered_ids, pause_ms=None, voice_enhance=None):
    project = get_project(project_id)
    if not project:
        raise ValueError("项目不存在。")

    by_id = {int(item["id"]): item for item in project["segments"]}
    audio_paths = []
    for segment_id in ordered_ids:
        segment = by_id.get(int(segment_id))
        if not segment or segment.get("status") != "done" or not segment.get("audio_path"):
            raise ValueError(f"第 {int(segment_id):02d} 段还没有可合成的音频。")
        audio_paths.append(Path(segment["audio_path"]))

    output_name = project.get("output_name", "final.wav")
    if not output_name.lower().endswith(".wav"):
        output_name += ".wav"
    final_path = Path(project["run_dir"]) / output_name
    # 优先用本次请求传来的最新停顿值；没传才回退到项目里存的值。
    # 这样用户改了「段落停顿」后再点合成，立刻生效。
    if pause_ms is None:
        effective_pause = int(project.get("pause_ms", 150))
    else:
        effective_pause = max(0, int(pause_ms))
        # 同步更新到项目，保持一致
        update_project(project_id, pause_ms=effective_pause)
    merge_wav(audio_paths, final_path, effective_pause)
    if voice_enhance is None:
        effective_enhance = bool(project.get("voice_enhance", False))
    else:
        effective_enhance = bool(voice_enhance)
    update_project(project_id, voice_enhance=effective_enhance)
    if effective_enhance:
        enhance_voice_audio(final_path)
        append_log(project_id, "人声增强已应用：超响穿透 V2。")
    update_project(project_id, final_path=str(final_path), final_url=f"/outputs/{project_id}/{final_path.name}")
    append_log(project_id, f"完整音频已合成：{final_path.name}")
    return final_path


def sync_project_segments(project_id, client_segments):
    project = get_project(project_id)
    if not project:
        raise ValueError("项目不存在。")

    old_by_id = {int(item["id"]): item for item in project["segments"]}
    synced = []
    for index, item in enumerate(client_segments, start=1):
        segment_id = int(item.get("id") or index)
        text = str(item.get("text") or "").strip()
        if not text:
            continue

        old = old_by_id.get(segment_id)
        if old and old.get("text") == text:
            synced.append(dict(old))
        else:
            synced.append(
                {
                    "id": segment_id,
                    "text": text,
                    "status": "pending",
                    "audio_url": "",
                    "audio_path": "",
                    "error": "",
                }
            )

    if not synced:
        raise ValueError("没有可用分段。")

    with PROJECTS_LOCK:
        PROJECTS[project_id]["segments"] = synced
        PROJECTS[project_id]["source_text"] = "\n\n".join(item["text"] for item in synced)
        persist_project(PROJECTS[project_id])
    return synced


class AppHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            self.serve_html()
        elif parsed.path == "/api/config":
            json_response(self, {"ok": True, "config": load_config()})
        elif parsed.path == "/api/probe":
            self.handle_probe(parsed)
        elif parsed.path == "/api/projects/latest":
            self.handle_latest_project()
        elif parsed.path == "/api/projects" or parsed.path == "/api/projects/":
            json_response(self, {"ok": True, "projects": list_projects()})
        elif parsed.path.startswith("/api/projects/"):
            self.handle_project_get(parsed.path)
        elif parsed.path.startswith("/outputs/"):
            self.serve_output(parsed.path)
        else:
            self.send_error(404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/config":
            self.handle_save_config()
        elif parsed.path == "/api/split":
            self.handle_split()
        elif parsed.path == "/api/projects":
            self.handle_create_project()
        elif parsed.path.startswith("/api/projects/"):
            self.handle_project_post(parsed.path)
        else:
            self.send_error(404)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw or "{}")

    def serve_html(self):
        data = INDEX_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_save_config(self):
        try:
            config = save_config(self.read_json())
            json_response(self, {"ok": True, "config": config})
        except Exception as exc:
            json_response(self, {"ok": False, "error": str(exc)}, 400)

    def handle_probe(self, parsed):
        query = urllib.parse.parse_qs(parsed.query)
        server = (query.get("server") or [""])[0].strip().rstrip("/")
        if not server:
            json_response(self, {"ok": False, "error": "请先填写 Windows 服务地址。"}, 400)
            return

        tried = []
        for suffix in ("/config", "/info", "/gradio_api/info"):
            url = server + suffix
            tried.append(url)
            try:
                data = load_json_url(url)
            except Exception:
                continue
            if suffix == "/config":
                json_response(self, {"ok": True, "endpoints": parse_gradio_config(data)})
            else:
                json_response(self, {"ok": True, "raw": data})
            return

        json_response(self, {"ok": False, "error": "没有连上 Windows 服务。", "tried": tried}, 502)

    def handle_split(self):
        try:
            payload = self.read_json()
            segments = split_text(
                payload.get("text", ""),
                int(payload.get("min_chars", 80)),
                int(payload.get("max_chars", 160)),
            )
            json_response(self, {"ok": True, "segments": [{"id": i + 1, "text": text} for i, text in enumerate(segments)]})
        except Exception as exc:
            json_response(self, {"ok": False, "error": str(exc)}, 400)

    def handle_create_project(self):
        form = parse_multipart(self.rfile, self.headers)
        try:
            segments = normalize_segments(json.loads(form.getfirst("segments", "[]")))
            if not segments:
                raise ValueError("请先分段，或者填写至少一段文本。")

            config = load_config()
            config.update(
                {
                    "server": form.getfirst("server", config["server"]).strip().rstrip("/"),
                    "api_name": form.getfirst("api_name", config["api_name"]).strip(),
                    "inputs_template": json.loads(form.getfirst("inputs_template", json.dumps(config["inputs_template"], ensure_ascii=False))),
                    "min_chars": int(form.getfirst("min_chars", str(config["min_chars"]))),
                    "max_chars": int(form.getfirst("max_chars", str(config["max_chars"]))),
                    "pause_ms": int(form.getfirst("pause_ms", str(config["pause_ms"]))),
                    "batch_pause_seconds": int(form.getfirst("batch_pause_seconds", str(config["batch_pause_seconds"]))),
                    "emotion_weight": max(0.0, min(1.0, float(form.getfirst("emotion_weight", str(config["emotion_weight"]))))),
                    "output_name": form.getfirst("output_name", config["output_name"]).strip() or "final.wav",
                }
            )

            if not config["server"] or not config["api_name"]:
                raise ValueError("请先完成初始化设置。")
            if not isinstance(config["inputs_template"], list):
                raise ValueError("参数模板必须是 JSON 数组。")

            ref_item = form["reference_audio"] if "reference_audio" in form else None
            if ref_item is None or not getattr(ref_item, "filename", ""):
                raise ValueError("请上传参考音频。")

            project_id = new_project_id()
            run_dir = RUNS_DIR / project_id
            run_dir.mkdir(parents=True, exist_ok=True)

            suffix = Path(ref_item.filename).suffix.lower() or ".wav"
            if suffix not in AUDIO_EXTENSIONS:
                raise ValueError("参考音频格式请使用 wav、mp3、flac、m4a 或 ogg。")
            reference_audio = run_dir / f"reference{suffix}"
            with reference_audio.open("wb") as output:
                shutil.copyfileobj(ref_item.file, output)

            emotion_audio = ""
            emotion_name = ""
            emotion_item = form["emotion_audio"] if "emotion_audio" in form else None
            if emotion_item is not None and getattr(emotion_item, "filename", ""):
                emotion_suffix = Path(emotion_item.filename).suffix.lower() or ".wav"
                if emotion_suffix not in AUDIO_EXTENSIONS:
                    raise ValueError("情绪参考音频格式请使用 wav、mp3、flac、m4a 或 ogg。")
                emotion_path = run_dir / f"emotion{emotion_suffix}"
                with emotion_path.open("wb") as output:
                    shutil.copyfileobj(emotion_item.file, output)
                emotion_audio = str(emotion_path)
                emotion_name = emotion_item.filename

            emotion_mode = form.getfirst("emotion_mode", "audio" if emotion_audio else "voice")
            if emotion_mode not in ("voice", "audio", "fine"):
                emotion_mode = "voice"
            try:
                emotion_vector = json.loads(form.getfirst("emotion_vector", "[0,0,0,0,0,0,0,0]"))
            except Exception:
                emotion_vector = [0.0] * 8
            if not isinstance(emotion_vector, list) or len(emotion_vector) != 8:
                emotion_vector = [0.0] * 8
            emotion_vector = [max(0.0, min(1.0, float(value))) for value in emotion_vector]
            if emotion_mode == "audio" and not emotion_audio:
                raise ValueError("参考音频模式需要先选择情绪参考音频。")

            project = {
                "id": project_id,
                "status": "ready",
                "logs": ["项目已创建。"],
                "segments": segments,
                "source_text": form.getfirst("source_text", "").strip() or "\n\n".join(item["text"] for item in segments),
                "server": config["server"],
                "api_name": config["api_name"],
                "inputs_template": config["inputs_template"],
                "min_chars": config["min_chars"],
                "max_chars": config["max_chars"],
                "pause_ms": config["pause_ms"],
                "batch_pause_seconds": config["batch_pause_seconds"],
                "output_name": config["output_name"],
                "reference_audio": str(reference_audio),
                "reference_name": ref_item.filename,
                "uploaded_reference": "",
                "emotion_audio": emotion_audio,
                "emotion_name": emotion_name,
                "emotion_weight": config["emotion_weight"],
                "emotion_mode": emotion_mode,
                "emotion_vector": emotion_vector,
                "uploaded_emotion": "",
                "stop_requested": False,
                "run_dir": str(run_dir),
                "final_url": "",
                "final_path": "",
                "saved": False,
                "title": "",
            }
            (run_dir / "segments.json").write_text(json.dumps(segments, ensure_ascii=False, indent=2), encoding="utf-8")

            with PROJECTS_LOCK:
                PROJECTS[project_id] = project
                persist_project(project)

            cleanup_expired_audio_cache(protect_project_id=project_id)
            json_response(self, {"ok": True, "project": project_snapshot(project)})
        except Exception as exc:
            json_response(self, {"ok": False, "error": str(exc)}, 400)

    def handle_latest_project(self):
        project = latest_project()
        if not project:
            json_response(self, {"ok": True, "project": None})
            return
        json_response(self, {"ok": True, "project": project_snapshot(project)})

    def handle_project_get(self, path):
        parts = path.strip("/").split("/")
        # /api/projects 或 /api/projects/ —— 没带 ID，返回项目列表，避免越界崩溃
        if len(parts) < 3 or not parts[2]:
            json_response(self, {"ok": True, "projects": list_projects()})
            return
        project_id = parts[2]
        project = get_project(project_id)
        if not project:
            json_response(self, {"ok": False, "error": "项目不存在。"}, 404)
            return
        json_response(self, {"ok": True, "project": project_snapshot(project)})

    def handle_project_post(self, path):
        parts = path.strip("/").split("/")
        # /api/projects/clear —— 清空当前项目（无 project_id）
        if len(parts) == 3 and parts[2] == "clear":
            try:
                clear_current_project()
                json_response(self, {"ok": True})
            except Exception as exc:
                json_response(self, {"ok": False, "error": str(exc)}, 400)
            return
        if len(parts) < 4:
            self.send_error(404)
            return
        project_id = parts[2]
        action = parts[3]

        if action == "save":
            try:
                payload = self.read_json()
                result = save_project_to_history(
                    project_id,
                    str(payload.get("title", "")).strip(),
                    force=bool(payload.get("force", False)),
                )
                if result is None:
                    json_response(self, {"ok": False, "error": "项目不存在。"}, 404)
                    return
                if result.get("status") == "duplicate":
                    json_response(self, {"ok": True, "duplicate": True, "title": result["title"]})
                    return
                json_response(self, {"ok": True, "project": result["project"]})
            except Exception as exc:
                json_response(self, {"ok": False, "error": str(exc)}, 400)
            return

        if action == "delete":
            try:
                current_id = ""
                if LATEST_PROJECT_PATH.exists():
                    current_id = LATEST_PROJECT_PATH.read_text(encoding="utf-8").strip()
                delete_project(project_id, is_current=(project_id == current_id))
                json_response(self, {"ok": True})
            except Exception as exc:
                json_response(self, {"ok": False, "error": str(exc)}, 400)
            return

        if action == "open":
            project = load_project_from_disk(project_id)
            if not project:
                json_response(self, {"ok": False, "error": "项目不存在。"}, 404)
                return
            # 把它设为当前项目
            persist_project(project)
            json_response(self, {"ok": True, "project": project_snapshot(project)})
            return

        if action == "generate-all":
            project = get_project(project_id)
            if not project:
                json_response(self, {"ok": False, "error": "项目不存在。"}, 404)
                return
            thread = threading.Thread(target=run_generate_all, args=(project_id,), daemon=True)
            thread.start()
            json_response(self, {"ok": True})
            return

        if action == "stop":
            try:
                stop_project_generation(project_id)
                json_response(self, {"ok": True})
            except Exception as exc:
                json_response(self, {"ok": False, "error": str(exc)}, 400)
            return

        if action == "merge":
            try:
                payload = self.read_json()
                final_path = merge_project_audio(
                    project_id,
                    payload.get("ordered_ids", []),
                    payload.get("pause_ms"),
                    payload.get("voice_enhance"),
                )
                json_response(self, {"ok": True, "final_url": f"/outputs/{project_id}/{final_path.name}"})
            except Exception as exc:
                json_response(self, {"ok": False, "error": str(exc)}, 400)
            return

        if action == "sync":
            try:
                payload = self.read_json()
                synced = sync_project_segments(project_id, payload.get("segments", []))
                if "source_text" in payload:
                    update_project(project_id, source_text=str(payload.get("source_text") or ""))
                if "emotion_weight" in payload:
                    weight = max(0.0, min(1.0, float(payload.get("emotion_weight", 0.9))))
                    project = get_project(project_id)
                    if project:
                        template = list(project.get("inputs_template") or [])
                        if len(template) > 4:
                            template[4] = weight
                        update_project(project_id, emotion_weight=weight, inputs_template=template)
                if "emotion_mode" in payload or "emotion_vector" in payload:
                    project = get_project(project_id)
                    if project:
                        mode = payload.get("emotion_mode", project.get("emotion_mode", "voice"))
                        if mode not in ("voice", "audio", "fine"):
                            mode = "voice"
                        vector = payload.get("emotion_vector", project.get("emotion_vector", [0.0] * 8))
                        if not isinstance(vector, list) or len(vector) != 8:
                            vector = [0.0] * 8
                        vector = [max(0.0, min(1.0, float(value))) for value in vector]
                        if mode == "audio" and not project.get("emotion_audio"):
                            raise ValueError("当前项目没有情绪参考音频，不能切换到参考音频模式。")
                        template = list(project.get("inputs_template") or [])
                        if len(template) >= 15:
                            template[0] = {
                                "voice": "与音色参考音频相同",
                                "audio": "使用情感参考音频",
                                "fine": "使用情感向量控制",
                            }[mode]
                            template[3] = "{emotion_audio}" if mode == "audio" else None
                            for index in range(8):
                                template[5 + index] = vector[index] if mode == "fine" else 0
                            template[13] = ""
                            template[14] = False
                        update_project(
                            project_id,
                            emotion_mode=mode,
                            emotion_vector=vector,
                            inputs_template=template,
                        )
                json_response(self, {"ok": True, "segments": synced})
            except Exception as exc:
                json_response(self, {"ok": False, "error": str(exc)}, 400)
            return

        if len(parts) == 6 and action == "segments" and parts[5] == "generate":
            try:
                payload = self.read_json()
                segment_id = int(parts[4])
                text = str(payload.get("text", "")).strip()
                if not text:
                    raise ValueError("这一段文本为空。")
                thread = threading.Thread(target=run_generate_one_locked, args=(project_id, segment_id, text), daemon=True)
                thread.start()
                json_response(self, {"ok": True})
            except Exception as exc:
                json_response(self, {"ok": False, "error": str(exc)}, 400)
            return

        self.send_error(404)

    def serve_output(self, path):
        parts = path.strip("/").split("/")
        if len(parts) < 3:
            self.send_error(404)
            return
        project_id = parts[1]
        file_path = resolve_project_output(project_id, parts[2:])
        if file_path is None:
            self.send_error(404)
            return
        if not file_path.exists() or not file_path.is_file():
            self.send_error(404)
            return
        content_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
        data = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", f'attachment; filename="{file_path.name}"')
        self.end_headers()
        self.wfile.write(data)


INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>indextts2 批量克隆</title>
  <style>
    :root {
      --bg: #F0F2F1;
      --panel: #FFFFFF;
      --panel-soft: #F7F9F8;
      --text: #1A1C1B;
      --muted: #5F6463;
      --muted-soft: #9AA09E;
      --line: #E4E7E6;
      --line-soft: #EDEFEE;
      --accent: #1F6B4F;
      --accent-dark: #185A41;
      --accent-soft: #E7F1EC;
      --dark: #1A1C1B;
      --done: #1F8A5F;
      --done-soft: #E7F1EC;
      --wait: #9A7415;
      --wait-soft: #FBF3E2;
      --danger: #C0493C;
      --danger-soft: #FBEBE9;
      --running: #C98A12;
      --running-soft: #FBF1DC;
      --shadow-1: 0 1px 2px rgba(20,25,23,.04), 0 1px 3px rgba(20,25,23,.05);
      --shadow-2: 0 8px 28px rgba(20,25,23,.08), 0 2px 6px rgba(20,25,23,.04);
      --radius: 16px;
      --ease: cubic-bezier(.32,.72,.32,1);
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      margin: 0;
      min-height: 100vh;
      min-width: 1120px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Microsoft YaHei", "Segoe UI", sans-serif;
      font-size: 14px;
      line-height: 1.7;
      -webkit-font-smoothing: antialiased;
      font-variant-numeric: tabular-nums;
    }
    button, textarea, input { font: inherit; }
    button { user-select: none; transition: transform .12s var(--ease), background .15s, color .15s, box-shadow .15s; }
    button:active { transform: scale(.97); }
    .app {
      display: grid;
      grid-template-columns: 352px minmax(720px, 1fr);
      gap: 24px;
      max-width: 1460px;
      margin: 0 auto;
      padding: 32px 32px 80px;
      align-items: start;
    }
    .workspace-nav {
      grid-column: 1 / -1;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      min-height: 42px;
      padding: 0 2px;
    }
    .app-label {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 7px;
      min-height: 40px;
      padding: 0 16px;
      border-radius: 999px;
      background: #fff;
      color: var(--accent);
      text-decoration: none;
      font-size: 13.5px;
      font-weight: 720;
      box-shadow: var(--shadow-1);
      white-space: nowrap;
    }
    .app-label:hover { background: var(--accent-soft); }
    .workspace-nav-title {
      color: var(--muted-soft);
      font-size: 12.5px;
      font-weight: 650;
      white-space: nowrap;
    }
    .left {
      display: flex;
      flex-direction: column;
      gap: 20px;
      position: sticky;
      top: 32px;
    }
    .right {
      min-width: 0;
      display: flex;
      flex-direction: column;
      gap: 18px;
    }
    .panel {
      background: var(--panel);
      border: 0;
      border-radius: var(--radius);
      box-shadow: var(--shadow-1);
      padding: 24px;
    }
    .input-panel {
      display: grid;
      grid-template-rows: auto auto auto auto auto;
      gap: 0;
      min-height: 0;
    }
    .settings-panel { display: grid; gap: 14px; }
    .settings-panel .tag::before,
    #segmentCountTag::before { display: none; }
    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .input-panel > .topbar {
      display: grid;
      grid-template-columns: 1fr;
      gap: 15px;
      align-items: start;
    }
    .input-panel > .topbar .title {
      max-width: 100%;
    }
    .input-panel > .topbar h1 {
      font-size: 24px;
      line-height: 1.18;
    }
    .input-panel > .topbar .sub {
      max-width: 260px;
    }
    .input-panel > .topbar .top-actions {
      width: 100%;
      justify-content: flex-start;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
    }
    .input-panel > .topbar .top-actions .param-summary-chip { margin-left: auto; }
    .title { display: grid; gap: 5px; min-width: 0; }
    h1, h2, h3, p { margin: 0; }
    h1 { font-size: 21px; line-height: 1.25; font-weight: 740; letter-spacing: -.02em; }
    h2 { font-size: 16px; line-height: 1.35; font-weight: 680; letter-spacing: -.01em; }
    h3 { font-size: 15px; line-height: 1.35; font-weight: 650; letter-spacing: 0; }
    .sub { color: var(--muted-soft); font-size: 12.5px; line-height: 1.55; }
    .top-actions { display: flex; align-items: center; gap: 8px; flex: 0 0 auto; }
    .tag {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      min-height: auto;
      padding: 5px 10px;
      border-radius: 999px;
      background: #EEF0EF;
      color: var(--muted);
      font-size: 11.5px;
      font-weight: 600;
      line-height: 1;
      white-space: nowrap;
    }
    .tag::before {
      content: "";
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: currentColor;
      display: inline-block;
    }
    .tag.done { background: var(--done-soft); color: var(--done); }
    .tag.wait { background: var(--wait-soft); color: var(--wait); }
    .tag.error { background: var(--danger-soft); color: var(--danger); }
    .tag.running { background: var(--running-soft); color: var(--running); }
    .voice-box {
      border: 1.5px dashed var(--line);
      background: var(--panel-soft);
      border-radius: 13px;
      padding: 14px 15px;
      display: flex;
      align-items: center;
      gap: 13px;
      cursor: pointer;
      margin-top: 20px;
      min-width: 0;
      transition: .16s var(--ease);
    }
    .voice-box:hover {
      border-color: var(--accent);
      background: var(--accent-soft);
    }
    .voice-icon {
      width: 40px;
      height: 40px;
      border-radius: 11px;
      display: grid;
      place-items: center;
      background: var(--accent-soft);
      color: var(--accent);
      flex: 0 0 auto;
    }
    .voice-icon svg { width: 18px; height: 18px; stroke-width: 1.8; }
    .voice-copy { display: grid; gap: 1px; min-width: 0; flex: 1; }
    .voice-copy strong { display: block; max-width: 100%; font-size: 13.5px; font-weight: 650; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .voice-copy span { display: block; max-width: 100%; color: var(--muted-soft); font-size: 11.5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .emotion-panel { margin-top: 12px; border: 1px solid #E8E2EE; border-radius: 14px; background: #FCFBFD; overflow: hidden; transition: border-color .18s, box-shadow .18s; }
    .emotion-panel:focus-within { border-color: #CDBBE0; box-shadow: 0 0 0 3px rgba(121,86,168,.06); }
    .emotion-head { padding: 14px 14px 11px; display: grid; gap: 4px; }
    .emotion-head-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
    .emotion-head strong { font-size: 13.5px; font-weight: 700; }
    .emotion-head p { color: var(--muted-soft); font-size: 11px; line-height: 1.45; }
    .emotion-active { color: #7956A8; font-size: 9.5px; font-weight: 720; background: #F1EAF8; border-radius: 999px; padding: 4px 8px; white-space: nowrap; }
    .emotion-tabs { margin: 0 12px; padding: 4px; display: grid; grid-template-columns: repeat(3, 1fr); gap: 3px; border-radius: 11px; background: #F0F1F0; }
    .emotion-tab { min-width: 0; height: 34px; border: 0; border-radius: 8px; color: var(--muted); background: transparent; font-size: 10.5px; font-weight: 650; cursor: pointer; white-space: nowrap; }
    .emotion-tab.active { color: #7956A8; background: #FFF; box-shadow: 0 2px 8px rgba(56,45,65,.09); }
    .emotion-body { display: none; padding: 13px 14px 14px; }
    .emotion-body.active { display: block; }
    .emotion-neutral { min-height: 66px; padding: 12px; border: 1px solid #ECEFEE; border-radius: 11px; background: #F8FAF9; display: grid; align-content: center; gap: 3px; }
    .emotion-neutral strong { font-size: 12px; font-weight: 650; }
    .emotion-neutral span { color: var(--muted-soft); font-size: 10.5px; line-height: 1.5; }
    .emotion-upload { display: flex; align-items: center; gap: 10px; min-height: 68px; padding: 10px; border: 1.5px dashed #CBB9DF; border-radius: 11px; background: #FAF7FD; cursor: pointer; min-width: 0; }
    .emotion-upload.selected { border-style: solid; background: #F7F2FB; }
    .emotion-upload:hover .emotion-title { color: #7956A8; }
    .emotion-icon { width: 34px; height: 34px; border-radius: 10px; display: grid; place-items: center; background: #F1EAF8; color: #7956A8; flex: 0 0 auto; }
    .emotion-icon svg { width: 17px; height: 17px; }
    .emotion-copy { display: grid; gap: 1px; min-width: 0; flex: 1; }
    .emotion-title { font-size: 11.5px; font-weight: 680; transition: color .15s; }
    .emotion-name { color: var(--muted-soft); font-size: 10.5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .emotion-status { color: #7956A8; font-size: 9.5px; font-weight: 700; background: #F1EAF8; border-radius: 999px; padding: 4px 7px; white-space: nowrap; }
    .emotion-upload.selected .emotion-status { color: #187A55; background: #DDF2E7; }
    .emotion-clear { display: none; border: 0; border-radius: 7px; padding: 4px 6px; color: var(--muted); background: rgba(255,255,255,.8); font: inherit; font-size: 9.5px; cursor: pointer; }
    .emotion-upload.selected .emotion-clear { display: inline-flex; }
    .emotion-clear:hover { color: #B64747; background: #FFF; }
    .emotion-vector-toolbar { display: flex; align-items: center; justify-content: space-between; margin-bottom: 9px; color: var(--muted-soft); font-size: 10px; }
    .emotion-vector-reset { border: 0; background: transparent; color: #7956A8; font-size: 10px; font-weight: 680; cursor: pointer; }
    .emotion-vector-grid { display: grid; gap: 7px; }
    .emotion-vector-row { display: grid; grid-template-columns: 30px 1fr 30px; align-items: center; gap: 8px; color: var(--muted-soft); font-size: 10.5px; }
    .emotion-vector-row.active { color: var(--text); font-weight: 650; }
    .emotion-vector-row input[type="range"] { width: 100%; accent-color: #7956A8; cursor: pointer; }
    .emotion-vector-row output { color: var(--muted-soft); font-size: 10px; text-align: right; }
    .emotion-vector-row.active output { color: #7956A8; font-weight: 700; }
    .emotion-summary { margin-top: 10px; padding: 7px 9px; border-radius: 9px; background: #F4EFF8; color: #6E6078; font-size: 9.5px; line-height: 1.45; }
    .emotion-summary strong { color: #7956A8; margin-right: 5px; }
    .emotion-weight { display: grid; grid-template-columns: auto 1fr 32px; align-items: center; gap: 9px; border-top: 1px solid #EDE9F0; padding: 11px 14px 12px; background: #FFFEFF; }
    .emotion-weight.hidden { display: none; }
    .emotion-weight label { color: var(--muted); font-size: 10.5px; font-weight: 650; }
    .emotion-weight input[type="range"] { width: 100%; accent-color: #7956A8; cursor: pointer; }
    .emotion-weight output { color: #7956A8; font-size: 11px; font-weight: 720; text-align: right; }
    .field { display: grid; gap: 10px; min-height: 0; margin-top: 22px; }
    .field-label {
      color: var(--muted-soft);
      font-size: 11.5px;
      font-weight: 650;
      letter-spacing: .06em;
      text-transform: uppercase;
    }
    textarea, .text-input {
      width: 100%;
      border: 1.5px solid var(--line);
      border-radius: 13px;
      background: var(--panel-soft);
      color: var(--text);
      outline: none;
      padding: 15px 16px;
      transition: .16s var(--ease);
    }
    textarea { resize: vertical; line-height: 1.8; }
    .text-input { min-height: 42px; background: #fff; }
    .source-text { min-height: 210px; height: 100%; font-size: 14.5px; }
    textarea:focus, input:focus {
      border-color: var(--accent);
      background: #fff;
      box-shadow: 0 0 0 3px var(--accent-soft);
    }
    .input-footer {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      color: var(--muted-soft);
      font-size: 11.5px;
      line-height: 1.45;
      margin-top: 11px;
    }
    .input-footer strong { color: var(--muted-soft); font-size: 11.5px; font-weight: 500; }
    .button-row { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 16px; }
    .button {
      min-height: 42px;
      border: 0;
      border-radius: 11px;
      padding: 0 18px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 7px;
      background: var(--accent);
      color: #fff;
      cursor: pointer;
      white-space: nowrap;
      text-decoration: none;
      font-size: 13.5px;
      font-weight: 600;
      box-shadow: 0 1px 2px rgba(31,107,79,.25);
    }
    .button.dark { background: var(--dark); }
    .button:hover { background: var(--accent-dark); }
    .button.ghost {
      background: #F2F4F3;
      color: var(--text);
      border: 0;
      box-shadow: none;
    }
    .button.ghost:hover { background: #E8EBEA; }
    .button:disabled, .mini-button:disabled { opacity: .5; cursor: wait; }
    .button svg, .mini-button svg, .small-button svg { width: 15px; height: 15px; stroke-width: 1.8; }
    .small-button {
      min-height: 31px;
      border-radius: 8px;
      border: 0;
      padding: 0 12px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 5px;
      background: #F4F6F5;
      color: var(--muted);
      cursor: pointer;
      white-space: nowrap;
      font-size: 12.5px;
      font-weight: 500;
    }
    .small-button:hover { background: #E8EBEA; color: var(--text); }
    .setting-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
    .setting {
      border: 0;
      border-radius: 12px;
      padding: 13px 14px;
      background: var(--panel-soft);
      display: grid;
      gap: 4px;
    }
    .setting.full { grid-column: 1 / -1; grid-template-columns: 1fr auto; align-items: center; }
    .setting span { color: var(--muted-soft); font-size: 11.5px; }
    .setting strong { font-size: 14px; font-weight: 650; }
    .right-head {
      background: transparent;
      border: 0;
      border-radius: 0;
      padding: 0;
      display: grid;
      gap: 14px;
      box-shadow: none;
    }
    .right-head .topbar { align-items: flex-start; }
    .right-head h1 { font-size: 21px; }
    .right-head #segmentCountTag {
      background: var(--panel);
      color: var(--muted);
      border-radius: 9px;
      padding: 6px 11px;
      box-shadow: var(--shadow-1);
    }
    .actions {
      display: flex;
      gap: 3px;
      flex-wrap: wrap;
      background: var(--panel);
      border-radius: 13px;
      padding: 5px;
      box-shadow: var(--shadow-1);
      width: fit-content;
    }
    .actions .button {
      min-height: 36px;
      border-radius: 9px;
      padding: 0 14px;
      background: none;
      color: var(--muted);
      box-shadow: none;
      font-size: 13px;
      font-weight: 550;
    }
    .actions .button:hover { background: #F2F4F3; color: var(--text); }
    .actions #mergeBtn {
      background: var(--accent);
      color: #fff;
      font-weight: 600;
      box-shadow: none;
    }
    .actions #mergeBtn:hover { background: var(--accent-dark); }
    /* 合成已是最新：绿色实心（默认即此） */
    .actions #mergeBtn.merge-done {
      background: var(--done);
      color: #fff;
    }
    .actions #mergeBtn.merge-done:hover { background: var(--accent-dark); }
    /* 未合成 / 参数或分段有变动，需要重新合成：橙色描边提示 */
    .actions #mergeBtn.merge-stale {
      background: var(--wait-soft);
      color: var(--wait);
      box-shadow: inset 0 0 0 1.5px var(--wait);
    }
    .actions #mergeBtn.merge-stale:hover { background: #F6EBCF; color: var(--wait); }
    .enhance-toggle { display: inline-flex; align-items: center; gap: 7px; min-height: 34px; padding: 0 10px; border: 1px solid var(--line); border-radius: 10px; background: #FFF; color: var(--muted); font-size: 11.5px; font-weight: 650; cursor: pointer; user-select: none; }
    .enhance-toggle:hover { border-color: rgba(31,107,79,.28); color: var(--accent); }
    .enhance-toggle input { width: 15px; height: 15px; margin: 0; accent-color: var(--accent); cursor: pointer; }
    .enhance-toggle:has(input:checked) { border-color: rgba(31,107,79,.30); background: var(--accent-soft); color: var(--accent); }
    .segments-panel {
      min-height: 0;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .segments-info {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      color: var(--muted);
      font-size: 12.5px;
      padding: 0 4px;
    }
    .segments-info b { color: var(--text); font-weight: 650; }
    .segments {
      display: grid;
      gap: 18px;
      align-content: start;
      overflow: auto;
      padding-right: 4px;
    }
    .empty {
      border: 0;
      border-radius: var(--radius);
      min-height: 360px;
      display: flex;
      align-items: center;
      justify-content: center;
      text-align: center;
      color: var(--muted);
      background: var(--panel);
      box-shadow: var(--shadow-1);
      padding: 64px 40px;
    }
    .segment {
      background: var(--panel);
      border: 0;
      border-radius: var(--radius);
      box-shadow: var(--shadow-1);
      padding: 18px 22px 18px 24px;
      display: grid;
      gap: 11px;
      position: relative;
      overflow: hidden;
      transition: transform .16s var(--ease), box-shadow .16s var(--ease);
    }
    .segment::before {
      content: "";
      position: absolute;
      left: 0;
      top: 0;
      bottom: 0;
      width: 3px;
      background: var(--line);
    }
    .segment[data-status="done"]::before { background: var(--done); }
    .segment[data-status="running"]::before { background: var(--running); }
    .segment[data-status="pending"]::before { background: var(--muted-soft); }
    .segment[data-status="error"]::before { background: var(--danger); }
    .segment:hover { box-shadow: var(--shadow-2); transform: translateY(-1px); }
    .segment.active { box-shadow: var(--shadow-2); }
    .segment.playing {
      box-shadow: var(--shadow-2), inset 0 0 0 1px rgba(31,107,79,.18);
    }
    .segment.play-pending textarea { color: var(--muted-soft); }
    .segment.played textarea { color: var(--text); }
    .segment.playing textarea {
      color: var(--text);
      background: var(--accent-soft);
    }
    .segment-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; }
    .meta { display: flex; align-items: center; flex-wrap: wrap; gap: 11px; flex: 1; }
    .segment-title { font-size: 15px; font-weight: 720; letter-spacing: -.01em; }
    .duration { color: var(--muted-soft); font-size: 11.5px; font-weight: 500; }
    .segment .tag { margin-left: auto; text-transform: none; letter-spacing: 0; }
    .segment textarea {
      min-height: 74px;
      resize: vertical;
      background: transparent;
      border-color: transparent;
      border-width: 0;
      border-radius: 10px;
      font-size: 14.5px;
      line-height: 1.82;
      color: #3A3E3D;
      padding: 0;
    }
    .segment textarea:focus { background: var(--panel-soft); border: 1.5px solid var(--accent); padding: 12px 14px; }
    .error-box {
      display: none;
      border-left: 0;
      border-radius: 10px;
      background: var(--danger-soft);
      color: var(--danger);
      padding: 10px 12px;
      font-size: 13px;
      line-height: 1.55;
      white-space: pre-wrap;
    }
    .error-box.show { display: block; }
    .segment-actions {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 4px;
      flex-wrap: wrap;
      margin-top: 4px;
    }
    .segment-actions-left, .segment-actions-right { display: flex; align-items: center; gap: 4px; flex-wrap: wrap; }
    .mini-button {
      min-height: 30px;
      border-radius: 8px;
      border: 0;
      padding: 0 12px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 5px;
      background: #F4F6F5;
      color: var(--muted);
      cursor: pointer;
      font-size: 12.5px;
      font-weight: 500;
      white-space: nowrap;
    }
    .mini-button:hover { background: #E8EBEA; color: var(--text); }
    .mini-button.primary { background: var(--accent-soft); color: var(--accent); }
    .mini-button.primary:hover { background: #DCEAE2; color: var(--accent-dark); }
    .mini-button.danger { margin-left: auto; background: none; color: var(--muted-soft); }
    .mini-button.danger:hover { background: var(--danger-soft); color: var(--danger); }
    .mini-button.split-one { background: var(--accent-soft); color: var(--accent); font-weight: 600; }
    .mini-button.split-one:hover { background: #DCEAE2; color: var(--accent-dark); }
    .audio-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .audio-actions .mini-button { background: none; }
    /* 右键「切分到下一段」浮层菜单 */
    .split-context-menu {
      position: absolute; z-index: 9999;
      background: #fff; border: 1px solid var(--line); border-radius: 12px;
      box-shadow: var(--shadow-2); padding: 6px; min-width: 168px;
    }
    .split-context-menu .scm-item {
      width: 100%; text-align: left; border: 0; background: transparent;
      padding: 9px 12px; border-radius: 8px; font: inherit; font-size: 13px;
      color: var(--accent); font-weight: 600; cursor: pointer;
    }
    .split-context-menu .scm-item:hover { background: var(--accent-soft); }
    .log {
      min-height: 56px;
      max-height: 92px;
      overflow: auto;
      border: 0;
      border-radius: 13px;
      background: var(--panel);
      color: var(--muted-soft);
      padding: 10px 12px;
      box-shadow: var(--shadow-1);
      font-size: 12px;
      line-height: 1.5;
      white-space: pre-wrap;
    }
    .modal-backdrop {
      position: fixed;
      inset: 0;
      display: none;
      place-items: center;
      padding: 18px;
      background: rgba(23, 29, 26, .34);
      backdrop-filter: blur(12px);
      z-index: 10;
    }
    .modal-backdrop.open { display: grid; }
    .modal {
      width: min(620px, 100%);
      max-height: calc(100vh - 24px);
      border-radius: var(--radius);
      background: #fff;
      border: 0;
      box-shadow: 0 28px 80px rgba(23, 29, 26, .22);
      padding: 18px;
      display: flex;
      flex-direction: column;
      gap: 12px;
      overflow: hidden;
    }
    .modal-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
    .modal-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      overflow: auto;
      min-height: 0;
      max-height: calc(100vh - 178px);
      padding: 2px 3px 4px;
      overscroll-behavior: contain;
    }
    .modal-grid .wide { grid-column: 1 / -1; }
    .modal .field { margin-top: 0; gap: 7px; }
    .modal .text-input {
      min-height: 34px;
      padding: 8px 11px;
      border-radius: 10px;
      font-size: 13.5px;
    }
    .modal textarea {
      min-height: 62px !important;
      max-height: 110px;
      padding: 8px 11px;
      border-radius: 10px;
      font-size: 12.5px;
      line-height: 1.55;
    }
    .modal-actions {
      display: flex;
      justify-content: flex-end;
      gap: 10px;
      border-top: 1px solid var(--line-soft);
      padding-top: 12px;
      flex: 0 0 auto;
      background: #fff;
    }
    .hidden-file { display: none; }
    @media (max-width: 760px) {
      body { min-width: 0; }
      .app { grid-template-columns: 1fr; padding: 16px; gap: 16px; }
      .left, .right { min-height: auto; position: static; }
      .topbar, .segment-head, .segment-actions { align-items: flex-start; flex-direction: column; }
      .button-row, .setting-grid, .modal-grid, .project-actions { grid-template-columns: 1fr; }
      .setting.full { grid-template-columns: 1fr; }
    }
    .quality-bar { margin-top: 16px; padding: 14px 16px; border-radius: 14px; background: rgba(99,102,241,0.06); border: 1px solid rgba(99,102,241,0.18); }
    .quality-head { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
    .quality-title { font-weight: 600; font-size: 14px; color: #1f2433; }
    .quality-hint { font-size: 12px; color: #6b7180; }
    .quality-chips { display: flex; flex-wrap: wrap; gap: 8px; }
    .q-chip { display: inline-flex; align-items: center; gap: 6px; padding: 5px 10px; border-radius: 999px; background: #fff; border: 1px solid rgba(15,23,42,0.10); font-size: 12px; color: #2a2f3c; }
    .q-chip b { font-weight: 700; color: #4338ca; }
    .q-chip.off b { color: #b4232a; }
    .q-chip.on b { color: #15803d; }
    .param-modal .modal { width: min(820px, 100%); }
    .param-tabs { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 8px; }
    .param-tab {
      border: 0;
      border-radius: 12px;
      background: #F4F6F5;
      color: var(--muted);
      padding: 10px 12px;
      cursor: pointer;
      font-size: 13px;
      font-weight: 650;
      text-align: left;
    }
    .param-tab.active { background: var(--accent); color: #fff; }
    .param-panel { display: none; grid-column: 1 / -1; gap: 10px; }
    .param-panel.active { display: grid; grid-template-columns: 1fr 1fr; }
    .param-panel .wide { grid-column: 1 / -1; }
    .param-section-title {
      grid-column: 1 / -1;
      margin-top: 2px;
      color: var(--muted-soft);
      font-size: 12px;
      font-weight: 720;
      letter-spacing: .06em;
      text-transform: uppercase;
    }
    .param-summary-chip {
      font-size: 11px;
      color: var(--muted);
      white-space: nowrap;
      align-self: center;
    }
    .param-section-hint {
      margin-left: 8px;
      font-weight: 500;
      font-size: 11px;
      letter-spacing: 0;
      text-transform: none;
      color: var(--muted);
    }
    .field-hint {
      display: block;
      margin-top: 3px;
      font-weight: 400;
      font-size: 11px;
      letter-spacing: 0;
      text-transform: none;
      color: var(--muted);
      line-height: 1.4;
    }
    .param-note {
      grid-column: 1 / -1;
      border-radius: 12px;
      background: #F4F6F5;
      color: var(--muted);
      padding: 10px 12px;
      font-size: 12.5px;
      line-height: 1.55;
    }
    .param-raw { grid-column: 1 / -1; }
    .param-raw summary { cursor: pointer; color: var(--muted); font-size: 13px; font-weight: 650; margin: 6px 0; }
    .project-actions { display: grid; grid-template-columns: repeat(auto-fit, minmax(124px, 1fr)); gap: 8px; margin-top: 14px; }
    .project-actions .button { padding: 9px 10px; font-size: 13px; }
    .button.danger { color: var(--danger); }
    .button.danger:hover { background: var(--danger-soft); color: var(--danger); }
    .project-saved-hint { margin-top: 8px; min-height: 16px; }
    .history-modal { position: fixed; inset: 0; background: rgba(15,23,42,0.45); display: none; align-items: center; justify-content: center; z-index: 50; padding: 20px; }
    .history-modal.open { display: flex; }
    .history-card { background: #fff; border-radius: 18px; padding: 22px; width: min(560px, 100%); max-height: 80vh; overflow: auto; box-shadow: 0 24px 60px rgba(15,23,42,0.25); }
    .history-list { display: flex; flex-direction: column; gap: 10px; margin-top: 12px; }
    .history-item { display: flex; align-items: center; gap: 12px; padding: 12px 14px; border: 1px solid rgba(15,23,42,0.10); border-radius: 12px; }
    .history-item .hi-main { flex: 1; min-width: 0; }
    .history-item .hi-title { font-weight: 600; font-size: 14px; color: #1f2433; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .history-item .hi-meta { font-size: 12px; color: #6b7180; margin-top: 2px; }
    .history-empty { text-align: center; color: #6b7180; padding: 28px 0; }
    /* ---------- 工艺升级：动效层（与工作台统一，仅视觉，不碰逻辑） ---------- */
    @keyframes wb-rise { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: none; } }
    @keyframes wb-dotpulse { 0% { box-shadow: 0 0 0 0 currentColor; } 100% { box-shadow: 0 0 0 6px transparent; } }
    .panel { animation: wb-rise .45s cubic-bezier(.22,.8,.32,1) backwards; }
    .left .panel:nth-child(2) { animation-delay: .08s; }
    .left .panel:nth-child(3) { animation-delay: .16s; }
    .right > :nth-child(2) { animation: wb-rise .45s .1s cubic-bezier(.22,.8,.32,1) backwards; }
    .right > :nth-child(3) { animation: wb-rise .45s .18s cubic-bezier(.22,.8,.32,1) backwards; }
    .tag { transition: background .25s, color .25s; }
    .tag.running::before, .tag.done::before { animation: wb-dotpulse 2s ease-out infinite; }
    .settings-panel .tag::before, #segmentCountTag::before { animation: none; }
    .voice-box { transition: transform .2s cubic-bezier(.32,.72,.32,1), background .16s, border-color .16s; }
    .voice-box:hover { transform: translateY(-1px); }
    .history-item { transition: transform .18s cubic-bezier(.32,.72,.32,1), background .15s; }
    .history-item:hover { transform: translateY(-1px); background: #F7F9F8; }
  </style>
</head>
<body>
  <div class="app">
    <nav class="workspace-nav">
      <span class="app-label">IndexTTS2 人声克隆</span>
      <span class="workspace-nav-title">声音克隆工作区</span>
    </nav>
    <aside class="left">
      <section class="panel input-panel">
        <div class="topbar">
          <div class="title">
            <h1>参考音频与文案</h1>
            <p class="sub">上传参考音频，粘贴需要克隆的文案。</p>
          </div>
          <div class="top-actions">
            <button class="tag wait" id="connectionTag" type="button" onclick="checkSavedConnection(true)" title="点击重新检测 Windows 服务">未连接</button>
            <span class="param-summary-chip" id="paramSummaryChip" title="当前参数"></span>
            <button class="small-button" id="openParamSettings" type="button">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M12 15.5a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7z"></path>
                <path d="M19.4 13a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"></path>
              </svg>
              参数设置
            </button>
            <button class="small-button" id="openSetup" type="button">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M12 15.5a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7z"></path>
                <path d="M19 12h2M3 12h2M12 3v2M12 19v2"></path>
              </svg>
              初始化设置
            </button>
          </div>
        </div>

        <input class="hidden-file" id="referenceAudio" type="file" accept="audio/*">
        <div class="voice-box" id="voiceBox">
          <div class="voice-icon">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M12 3v18"></path><path d="M5 8v8"></path><path d="M19 8v8"></path>
              <path d="M8.5 5.5v13"></path><path d="M15.5 5.5v13"></path>
            </svg>
          </div>
          <div class="voice-copy">
            <strong id="voiceName">还没有选择参考音频</strong>
            <span>点击这里上传或替换</span>
          </div>
        </div>

        <input class="hidden-file" id="emotionAudio" type="file" accept="audio/*">
        <div class="emotion-panel" id="emotionPanel">
          <div class="emotion-head">
            <div class="emotion-head-row">
              <strong>情感控制</strong>
              <span class="emotion-active" id="emotionActive">当前生效 · 沿用音色</span>
            </div>
            <p>选择一种控制方式，三种方式不会同时生效。</p>
          </div>
          <div class="emotion-tabs" id="emotionTabs" role="tablist" aria-label="情感控制方式">
            <button class="emotion-tab active" type="button" data-emotion-mode="voice" role="tab" aria-selected="true">沿用音色</button>
            <button class="emotion-tab" type="button" data-emotion-mode="audio" role="tab" aria-selected="false">参考音频</button>
            <button class="emotion-tab" type="button" data-emotion-mode="fine" role="tab" aria-selected="false">精细调节</button>
          </div>
          <div class="emotion-body active" id="emotionBodyVoice" data-emotion-body="voice">
            <div class="emotion-neutral">
              <strong>沿用音色参考中的语气</strong>
              <span>不额外注入情感，适合参考录音本身已经自然的情况。</span>
            </div>
          </div>
          <div class="emotion-body" id="emotionBodyAudio" data-emotion-body="audio">
            <div class="emotion-upload" id="emotionBox">
              <div class="emotion-icon">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M12 20s-7-4.4-7-10a4 4 0 0 1 7-2.5A4 4 0 0 1 19 10c0 5.6-7 10-7 10Z"></path>
                  <path d="M9 12h1.5l1-2 1.5 4 1-2H16"></path>
                </svg>
              </div>
              <div class="emotion-copy">
                <strong class="emotion-title">情绪参考音频</strong>
                <span class="emotion-name" id="emotionName">还没有选择</span>
              </div>
              <span class="emotion-status" id="emotionStatus">未选择</span>
              <button class="emotion-clear" id="emotionClear" type="button">清除</button>
            </div>
          </div>
          <div class="emotion-body" id="emotionBodyFine" data-emotion-body="fine">
            <div class="emotion-vector-toolbar">
              <span>情感组成</span>
              <button class="emotion-vector-reset" id="emotionVectorReset" type="button">全部归零</button>
            </div>
            <div class="emotion-vector-grid" id="emotionVectorGrid">
              <label class="emotion-vector-row"><span>喜悦</span><input class="emotion-vector" data-emotion-name="喜悦" type="range" min="0" max="1" step="0.01" value="0"><output>0.00</output></label>
              <label class="emotion-vector-row"><span>愤怒</span><input class="emotion-vector" data-emotion-name="愤怒" type="range" min="0" max="1" step="0.01" value="0"><output>0.00</output></label>
              <label class="emotion-vector-row"><span>悲伤</span><input class="emotion-vector" data-emotion-name="悲伤" type="range" min="0" max="1" step="0.01" value="0"><output>0.00</output></label>
              <label class="emotion-vector-row"><span>恐惧</span><input class="emotion-vector" data-emotion-name="恐惧" type="range" min="0" max="1" step="0.01" value="0"><output>0.00</output></label>
              <label class="emotion-vector-row"><span>厌恶</span><input class="emotion-vector" data-emotion-name="厌恶" type="range" min="0" max="1" step="0.01" value="0"><output>0.00</output></label>
              <label class="emotion-vector-row"><span>低落</span><input class="emotion-vector" data-emotion-name="低落" type="range" min="0" max="1" step="0.01" value="0"><output>0.00</output></label>
              <label class="emotion-vector-row"><span>惊喜</span><input class="emotion-vector" data-emotion-name="惊喜" type="range" min="0" max="1" step="0.01" value="0"><output>0.00</output></label>
              <label class="emotion-vector-row"><span>平静</span><input class="emotion-vector" data-emotion-name="平静" type="range" min="0" max="1" step="0.01" value="0"><output>0.00</output></label>
            </div>
            <div class="emotion-summary" id="emotionSummary"><strong>当前组合</strong>全部为 0，将接近中性表达</div>
          </div>
          <div class="emotion-weight">
            <label for="emotionWeight" id="emotionWeightLabel">整体强度</label>
            <input id="emotionWeight" type="range" min="0" max="1" step="0.05" value="0.90">
            <output id="emotionWeightValue" for="emotionWeight">0.90</output>
          </div>
        </div>

        <label class="field">
          <span class="field-label">需要克隆的文案</span>
          <textarea class="source-text" id="sourceText" placeholder="把完整文案粘贴到这里。"></textarea>
        </label>

        <div class="input-footer">
          <span id="splitHint">建议每段 80-160 字，生成效果会更稳定。</span>
          <strong id="wordCount">0 字</strong>
        </div>

        <div class="button-row">
          <button class="button ghost" id="splitBtn" type="button">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 6h16M4 12h10M4 18h16"></path></svg>
            智能分段
          </button>
          <button class="button dark" id="generateAllBtn" type="button">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M5 3l14 9-14 9z"></path></svg>
            全部生成
          </button>
        </div>
      </section>

      <section class="panel settings-panel">
        <div class="topbar">
          <div class="title">
            <h2>项目与连接</h2>
            <p class="sub">生成参数请点右上角「参数设置」。</p>
          </div>
          <span class="tag">默认</span>
        </div>
        <div class="setting-grid">
          <div class="setting full">
            <div>
              <span>Windows 服务</span>
              <strong id="serverSummary">未设置</strong>
            </div>
            <button class="small-button" id="openSetupFromPanel" type="button">修改</button>
          </div>
          <div class="setting"><span>分段长度</span><strong id="lengthSummary">80-160 字</strong></div>
          <div class="setting"><span>段落停顿</span><strong id="pauseSummary">150 ms</strong></div>
          <div class="setting"><span>输出格式</span><strong>WAV</strong></div>
        </div>
        <div class="project-actions">
          <button class="button ghost" id="saveProjectBtn" type="button">保存当前项目</button>
          <button class="button ghost" id="clearProjectBtn" type="button">清空当前项目</button>
          <button class="button ghost danger" id="deleteCurrentProjectBtn" type="button" style="display:none;">删除历史项目</button>
          <button class="button ghost" id="historyBtn" type="button">历史项目</button>
        </div>
        <p class="sub project-saved-hint" id="savedHint"></p>
      </section>
    </aside>

    <div class="history-modal" id="historyModal" aria-hidden="true">
      <div class="history-card">
        <div class="topbar">
          <div class="title"><h2>历史项目</h2><p class="sub">只显示你点过「保存」的项目。打开会替换当前项目。</p></div>
          <button class="small-button" id="closeHistory" type="button">关闭</button>
        </div>
        <div class="history-list" id="historyList"></div>
      </div>
    </div>

    <main class="right">
      <section class="right-head">
        <div class="topbar">
          <div class="title">
            <h1>生成段落</h1>
            <p class="sub" id="projectStatus">每段都能编辑、单独生成、试听、重新生成或删除。</p>
          </div>
          <span class="tag" id="segmentCountTag">0 段</span>
        </div>
        <div class="actions">
          <button class="button ghost" id="playAllBtn" type="button">播放全部</button>
          <button class="button ghost" id="stopPlaybackBtn" type="button">停止播放</button>
          <button class="button ghost" id="stopGenerateBtn" type="button">停止生成</button>
          <label class="enhance-toggle" title="合成后应用超响穿透 V2，不改变音高与时长">
            <input id="voiceEnhance" type="checkbox" checked>
            <span>人声增强 · V2</span>
          </label>
          <button class="button" id="mergeBtn" type="button">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 5v14M5 12h14"></path></svg>
            合成完整音频
          </button>
          <a class="button ghost" id="downloadLink" style="display:none" download>
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><path d="M7 10l5 5 5-5"></path><path d="M12 15V3"></path>
            </svg>
            下载
          </a>
        </div>
      </section>

      <section class="segments-panel">
        <div class="segments-info">
          <span id="progressText">还没有分段。</span>
          <span>保存后会按顺序合成</span>
        </div>
        <div class="segments" id="segments">
          <div class="empty">左侧粘贴文案后，点击“智能分段”。</div>
        </div>
        <div class="log" id="log">准备就绪。</div>
      </section>
    </main>
  </div>

  <div class="modal-backdrop" id="setupModal" aria-hidden="true">
    <section class="modal" role="dialog" aria-modal="true" aria-labelledby="setupTitle">
      <div class="modal-head">
        <div class="title">
          <h2 id="setupTitle">初始化设置</h2>
          <p class="sub">第一次配置好 Windows 连接，后续主页面只处理声音、文案和分段。</p>
        </div>
        <button class="small-button" id="closeSetup" type="button">关闭</button>
      </div>
      <div class="modal-grid">
        <label class="field wide"><span class="field-label">Windows indextts2 服务地址</span><input class="text-input" id="serverInput"></label>
        <label class="field"><span class="field-label">API 名称</span><input class="text-input" id="apiNameInput"></label>
        <label class="field"><span class="field-label">段落停顿</span><input class="text-input" id="pauseInput" type="number"></label>
        <label class="field"><span class="field-label">最短分段字数</span><input class="text-input" id="minCharsInput" type="number"></label>
        <label class="field"><span class="field-label">最长分段字数</span><input class="text-input" id="maxCharsInput" type="number"></label>
        <label class="field"><span class="field-label">输出文件名</span><input class="text-input" id="outputNameInput"></label>
        <label class="field wide"><span class="field-label">参数模板</span><textarea id="inputsTemplateInput" style="min-height:92px"></textarea></label>
      </div>
      <div class="modal-actions">
        <button class="button ghost" id="probeBtn" type="button">测试连接</button>
        <button class="button" id="saveSetup" type="button">保存设置</button>
      </div>
    </section>
  </div>

  <div class="modal-backdrop param-modal" id="paramModal" aria-hidden="true">
    <section class="modal" role="dialog" aria-modal="true" aria-labelledby="paramTitle">
      <div class="modal-head">
        <div class="title">
          <h2 id="paramTitle">参数设置</h2>
          <p class="sub">仅音色克隆，整批统一参数。设好就是默认值，平时不用动。</p>
        </div>
        <button class="small-button" id="closeParamSettings" type="button">关闭</button>
      </div>
      <div class="modal-grid">
        <div class="param-section-title wide">生成参数<span class="param-section-hint">影响音质与速度</span></div>

        <label class="field"><span class="field-label">do_sample<span class="field-hint">采样开关，关=稳定可复现</span></span><select class="text-input" id="doSampleInput"><option value="false">关闭</option><option value="true">开启</option></select></label>
        <label class="field"><span class="field-label">temperature<span class="field-hint">随机度，越高越放飞（需开采样）</span></span><input class="text-input quality-param" id="temperatureInput" data-index="20" type="number" step="0.01"></label>
        <label class="field"><span class="field-label">top_p<span class="field-hint">核采样阈值，越小越保守</span></span><input class="text-input quality-param" id="topPInput" data-index="18" type="number" step="0.01"></label>
        <label class="field"><span class="field-label">top_k<span class="field-hint">候选词数量，越小越保守</span></span><input class="text-input quality-param" id="topKInput" data-index="19" type="number"></label>
        <label class="field"><span class="field-label">num_beams<span class="field-hint">束搜索数，越大越稳但越慢</span></span><input class="text-input quality-param" id="numBeamsInput" data-index="22" type="number"></label>
        <label class="field"><span class="field-label">repetition_penalty<span class="field-hint">重复惩罚，越大越不易结巴</span></span><input class="text-input quality-param" id="repetitionPenaltyInput" data-index="23" type="number" step="0.1"></label>
        <label class="field"><span class="field-label">length_penalty<span class="field-hint">长度惩罚，一般保持默认</span></span><input class="text-input quality-param" id="lengthPenaltyInput" data-index="21" type="number" step="0.01"></label>
        <label class="field"><span class="field-label">max_mel_tokens<span class="field-hint">最大输出长度，过小会截断</span></span><input class="text-input quality-param" id="maxMelTokensInput" data-index="24" type="number"></label>

        <div class="param-section-title wide">分句设置<span class="param-section-hint">单次合成一口气读多长，跟主页智能分段无关</span></div>
        <label class="field"><span class="field-label">分句最大 Token 数<span class="field-hint">建议 80~200，过大过小都可能伤音质</span></span><input class="text-input quality-param" id="maxTextTokensInput" data-index="15" type="number"></label>
        <label class="field" id="speechSpeedField"><span class="field-label">speech_speed<span class="field-hint">仅定制 25 参数服务可用；1 为原速</span></span><input class="text-input quality-param" id="speechSpeedInput" type="number" step="0.05"></label>
      </div>
      <div class="modal-actions">
        <button class="button ghost" id="resetParamDefaults" type="button">恢复推荐值</button>
        <button class="button" id="saveParamSettings" type="button">保存参数</button>
      </div>
    </section>
  </div>

  <script>
    const $ = (id) => document.getElementById(id);
    let config = {};
    let projectId = "";
    let segments = [];
    let pollTimer = null;
    let lastLogCount = 0;
    let lastSegmentsSignature = "";
    let currentAudio = null;
    let currentPlayButton = null;
    let playQueue = [];
    let playIndex = 0;
    let autosaveTimer = null;
    let emotionConfigTimer = null;
    let currentProjectSaved = false;

    const DIRECT_BRANCH = "与音色参考音频相同";
    const EMOTION_BRANCH = "使用情感参考音频";
    const EMOTION_VECTOR_BRANCH = "使用情感向量控制";
    const EMOTION_NAMES = ["喜悦", "愤怒", "悲伤", "恐惧", "厌恶", "低落", "惊喜", "平静"];
    const DEFAULT_24_TEMPLATE = [
      "与音色参考音频相同",
      "{ref_audio}",
      "{text}",
      null,
      0,
      0,
      0,
      0,
      0,
      0,
      0,
      0,
      0,
      "",
      false,
      120,
      true,
      0.8,
      30,
      0.8,
      0.3,
      8,
      4,
      1500,
    ];
    const DEFAULT_25_TEMPLATE = DEFAULT_24_TEMPLATE.slice(0, 16).concat([1], DEFAULT_24_TEMPLATE.slice(16));

    function escapeHtml(text) {
      return String(text).replace(/[&<>"']/g, ch => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;"
      }[ch]));
    }

    function appendLog(message) {
      const log = $("log");
      log.textContent += "\n" + message;
      log.scrollTop = log.scrollHeight;
    }

    function setConnection(ok, text) {
      const tag = $("connectionTag");
      tag.className = ok ? "tag done" : "tag wait";
      tag.textContent = text;
    }

    function statusLabel(status) {
      return {
        pending: ["tag wait", "未生成"],
        running: ["tag running", "生成中"],
        done: ["tag done", "已生成"],
        error: ["tag error", "失败"],
      }[status || "pending"] || ["tag wait", "未生成"];
    }

    function approxSeconds(text) {
      return Math.max(1, Math.round(String(text).replace(/\s/g, "").length / 7));
    }

    function currentSegmentsFromDom() {
      return [...document.querySelectorAll(".segment")].map((node, index) => ({
        id: Number(node.dataset.id || index + 1),
        text: node.querySelector("textarea").value,
        status: node.dataset.status || "pending",
        audio_url: node.dataset.audioUrl || "",
        error: node.dataset.error || "",
      }));
    }

    function updateCounts() {
      const list = currentSegmentsFromDom();
      const done = list.filter(item => item.status === "done").length;
      const running = list.filter(item => item.status === "running").length;
      const error = list.filter(item => item.status === "error").length;
      const pending = Math.max(0, list.length - done - running - error);
      $("segmentCountTag").textContent = list.length ? `${list.length} 段 · 约 ${list.reduce((sum, item) => sum + approxSeconds(item.text), 0)} 秒` : "0 段";
      $("progressText").textContent = list.length ? `当前进度：${done} 段已生成，${pending} 段未生成，${error} 段失败` : "还没有分段。";
    }

    function renderSegments(nextSegments) {
      segments = nextSegments.map((item, index) => ({
        id: item.id || index + 1,
        text: item.text || "",
        status: item.status || "pending",
        audio_url: item.audio_url || "",
        error: item.error || "",
      }));

      if (!segments.length) {
        $("segments").innerHTML = '<div class="empty">左侧粘贴文案后，点击“智能分段”。</div>';
        lastSegmentsSignature = "";
        updateCounts();
        return;
      }

      lastSegmentsSignature = segmentsSignature(segments);

      $("segments").innerHTML = segments.map((segment, segIndex) => {
        const [tagClass, tagText] = statusLabel(segment.status);
        const play = "";
        const primaryButton = segment.status === "done" && segment.audio_url
          ? `<button class="mini-button primary play-one" type="button" data-url="${segment.audio_url}">▷ 试听</button>`
          : `<button class="mini-button primary generate-one" type="button">生成本段</button>`;
        const playFromButton = segment.status === "done" && segment.audio_url
          ? `<button class="mini-button play-from" type="button">从这里播放</button>`
          : "";
        return `
          <article class="segment" data-id="${segment.id}" data-status="${segment.status}" data-audio-url="${segment.audio_url || ""}" data-error="${escapeHtml(segment.error || "")}">
            <div class="segment-head">
              <div class="meta">
                <span class="segment-title">第 ${String(segIndex + 1).padStart(2, "0")} 段</span>
                <span class="duration">约 ${approxSeconds(segment.text)} 秒</span>
                <span class="${tagClass}">${tagText}</span>
              </div>
              ${play}
            </div>
            <textarea>${escapeHtml(segment.text)}</textarea>
            <div class="error-box ${segment.error ? "show" : ""}">${escapeHtml(segment.error || "")}</div>
            <div class="segment-actions">
              <div class="segment-actions-left">
                ${primaryButton}
                ${playFromButton}
                <button class="mini-button split-one" type="button" title="把光标后面（或选中段尾）的文字切到新的一段">✂ 切分到下一段</button>
                <button class="mini-button regenerate-one" type="button">↻ 重新生成</button>
              </div>
              <div class="segment-actions-right">
                <button class="mini-button danger delete-one" type="button">删除</button>
              </div>
            </div>
          </article>`;
      }).join("");

      document.querySelectorAll(".generate-one, .regenerate-one").forEach(button => {
        button.addEventListener("click", () => generateOne(button.closest(".segment")));
      });
      document.querySelectorAll(".play-one").forEach(button => {
        button.addEventListener("click", () => playSegment(button.dataset.url, button));
      });
      document.querySelectorAll(".play-from").forEach(button => {
        button.addEventListener("click", () => playFromSegment(button.closest(".segment"), button));
      });
      document.querySelectorAll(".split-one").forEach(button => {
        button.addEventListener("click", () => splitSegment(button.closest(".segment")));
      });
      document.querySelectorAll(".segment textarea").forEach(textarea => {
        textarea.addEventListener("contextmenu", (e) => {
          if (textarea.selectionStart === textarea.selectionEnd && textarea.selectionStart === 0) return;
          e.preventDefault();
          showSplitMenu(e, textarea.closest(".segment"));
        });
      });
      document.querySelectorAll(".delete-one").forEach(button => {
        button.addEventListener("click", () => {
          button.closest(".segment").remove();
          refreshVisibleSegmentNumbers();
          updateCounts();
          markMergeStale();
          scheduleAutosave();
        });
      });
      document.querySelectorAll(".segment textarea").forEach(textarea => {
        textarea.addEventListener("input", () => {
          const article = textarea.closest(".segment");
          stopPlayback(true);
          article.dataset.status = "pending";
          article.dataset.audioUrl = "";
          article.querySelector(".tag").className = "tag wait";
          article.querySelector(".tag").textContent = "未生成";
          const audioActions = article.querySelector(".audio-actions");
          if (audioActions) audioActions.remove();
          updateCounts();
          markMergeStale();
          scheduleAutosave();
        });
      });
      updateCounts();
    }

    function playSegment(url, button) {
      if (!url) return;
      if (currentPlayButton === button) {
        stopPlayback(true);
        return;
      }
      stopPlayback(true);
      currentAudio = new Audio(url);
      currentPlayButton = button;
      button.textContent = "■ 停止";
      currentAudio.addEventListener("ended", () => {
        button.textContent = "▷ 试听";
        currentAudio = null;
        currentPlayButton = null;
      });
      currentAudio.addEventListener("error", () => {
        button.textContent = "▷ 试听";
        appendLog("浏览器试听失败，请点“下载本段”确认音频。");
      });
      currentAudio.play().catch((err) => {
        button.textContent = "▷ 试听";
        appendLog("浏览器阻止了试听：" + err.message);
      });
    }

    function clearPlaybackClasses(clearPlayed = true) {
      document.querySelectorAll(".segment").forEach(node => {
        node.classList.remove("playing", "play-pending");
        if (clearPlayed) node.classList.remove("played");
      });
    }

    function stopPlayback(clearPlayed = false) {
      if (currentAudio) {
        currentAudio.pause();
        currentAudio.currentTime = 0;
      }
      if (currentPlayButton) currentPlayButton.textContent = "▷ 试听";
      if (typeof resetPlayFromButtons === "function") resetPlayFromButtons();
      currentAudio = null;
      currentPlayButton = null;
      playQueue = [];
      playIndex = 0;
      clearPlaybackClasses(clearPlayed);
    }

    function generatedSegmentNodes() {
      return [...document.querySelectorAll(".segment")]
        .filter(node => node.dataset.status === "done" && node.dataset.audioUrl);
    }

    function markPlaybackQueue() {
      clearPlaybackClasses(true);
      playQueue.forEach((node, index) => {
        if (index < playIndex) node.classList.add("played");
        if (index === playIndex) node.classList.add("playing");
        if (index > playIndex) node.classList.add("play-pending");
      });
    }

    function playNextInQueue() {
      if (playIndex >= playQueue.length) {
        clearPlaybackClasses(false);
        playQueue.forEach(node => node.classList.add("played"));
        currentAudio = null;
        currentPlayButton = null;
        if (typeof resetPlayFromButtons === "function") resetPlayFromButtons();
        playQueue = [];
        playIndex = 0;
        return;
      }
      markPlaybackQueue();
      const node = playQueue[playIndex];
      currentAudio = new Audio(node.dataset.audioUrl);
      currentAudio.addEventListener("ended", () => {
        node.classList.remove("playing", "play-pending");
        node.classList.add("played");
        playIndex += 1;
        playNextInQueue();
      });
      currentAudio.addEventListener("error", () => {
        appendLog(`第 ${String(node.dataset.id).padStart(2, "0")} 段试听失败，请点“下载本段”确认音频。`);
        playIndex += 1;
        playNextInQueue();
      });
      node.scrollIntoView({behavior: "smooth", block: "center"});
      currentAudio.play().catch((err) => {
        appendLog("浏览器阻止了连续播放：" + err.message);
        stopPlayback(false);
      });
    }

    function playFromSegment(article, button) {
      // 再次点同一个「从这里播放」按钮 = 暂停/继续切换
      if (button && playFromButtonRef === button && currentAudio) {
        if (currentAudio.paused) {
          currentAudio.play();
          button.textContent = "⏸ 暂停";
        } else {
          currentAudio.pause();
          button.textContent = "▶ 继续";
        }
        return;
      }
      const nodes = generatedSegmentNodes();
      const startIndex = nodes.findIndex(node => node === article);
      if (startIndex < 0) return alert("这一段还没有生成音频。");
      stopPlayback(true);
      resetPlayFromButtons();
      playFromButtonRef = button || null;
      if (button) button.textContent = "⏸ 暂停";
      playQueue = nodes.slice(startIndex);
      playIndex = 0;
      playNextInQueue();
    }

    let playFromButtonRef = null;
    function resetPlayFromButtons() {
      document.querySelectorAll(".play-from").forEach(b => { b.textContent = "从这里播放"; });
      playFromButtonRef = null;
    }

    function playAll() {
      const nodes = generatedSegmentNodes();
      if (!nodes.length) return alert("还没有可播放的已生成音频。");
      stopPlayback(true);
      playQueue = nodes;
      playIndex = 0;
      playNextInQueue();
    }

    function segmentsSignature(list) {
      return JSON.stringify((list || []).map(item => ({
        id: item.id,
        text: item.text,
        status: item.status,
        audio_url: item.audio_url || "",
        error: item.error || "",
      })));
    }

    function refreshVisibleSegmentNumbers() {
      document.querySelectorAll(".segment").forEach((node, index) => {
        node.querySelector(".segment-title").textContent = `第 ${String(index + 1).padStart(2, "0")} 段`;
      });
    }

    // 把一段从光标处（或选中段尾文字处）一刀切成两段：前半留本段，后半成新的一段插在下方。
    // 两段都置为「未生成」，后面所有段编号自动顺延。不涉及任何生成参数。
    function markSegmentPending(article) {
      stopPlayback(true);
      article.dataset.status = "pending";
      article.dataset.audioUrl = "";
      const tag = article.querySelector(".tag");
      if (tag) { tag.className = "tag wait"; tag.textContent = "未生成"; }
      if (typeof markMergeStale === "function") markMergeStale();
      const audioActions = article.querySelector(".audio-actions");
      if (audioActions) audioActions.remove();
    }

    function splitSegment(article) {
      const textarea = article.querySelector("textarea");
      if (!textarea) return;
      const full = textarea.value;
      // 切点：优先用选区起点；没有选区就用光标位置
      let cut = textarea.selectionStart;
      if (textarea.selectionStart !== textarea.selectionEnd) {
        cut = textarea.selectionStart;
      }
      if (cut == null || cut <= 0 || cut >= full.length) {
        alert("请先把光标放到要断开的位置，或选中要切到下一段的段尾文字（不能在最开头或最末尾）。");
        return;
      }
      const before = full.slice(0, cut).trim();
      const after = full.slice(cut).trim();
      if (!before || !after) {
        alert("切分点两侧都需要有文字。");
        return;
      }
      // 本段留前半（text 变了，后端会自动把它标为未生成）
      textarea.value = before;
      markSegmentPending(article);
      // 克隆出新的一段放后半，插在本段后面
      const clone = article.cloneNode(true);
      const cloneArea = clone.querySelector("textarea");
      cloneArea.value = after;
      markSegmentPending(clone);
      // 关键：只给新段一个「当前最大 id + 1」的全局唯一 id。
      // 绝不改动其他段的 id —— 其他段 id+text 不变，后端精确匹配，音频全部保留，
      // 这样就不会出现「下面所有段都变未生成」。
      clone.dataset.id = String(nextSegmentId());
      clone.dataset.audioUrl = "";
      article.insertAdjacentElement("afterend", clone);
      // 给克隆出来的新卡片重新绑定事件（克隆不会带 JS 监听）
      bindSegmentEvents(clone);
      // 只刷新显示用的「第 N 段」序号，不动任何 data-id
      refreshVisibleSegmentNumbers();
      updateCounts();
      markMergeStale();
      appendLog("已把该段一分为二，这两段需重新生成，其余段不受影响。");
      // 立即同步给后端，让后端按新的分段结构重建（未改动的段会保留音频）
      if (projectId) {
        syncProject().catch(err => appendLog("同步分段失败：" + err.message));
      } else {
        scheduleAutosave();
      }
    }

    // 返回一个比当前所有段都大的唯一 id，避免与任何现有段重复
    function nextSegmentId() {
      let maxId = 0;
      document.querySelectorAll(".segment").forEach(node => {
        const v = Number(node.dataset.id);
        if (Number.isFinite(v) && v > maxId) maxId = v;
      });
      return maxId + 1;
    }

    // 给单个段落卡片绑定全部交互事件（供切分克隆出的新卡片复用）
    function bindSegmentEvents(article) {
      article.querySelectorAll(".generate-one, .regenerate-one").forEach(button => {
        button.addEventListener("click", () => generateOne(button.closest(".segment")));
      });
      article.querySelectorAll(".play-one").forEach(button => {
        button.addEventListener("click", () => playSegment(button.dataset.url, button));
      });
      article.querySelectorAll(".play-from").forEach(button => {
        button.addEventListener("click", () => playFromSegment(button.closest(".segment"), button));
      });
      article.querySelectorAll(".split-one").forEach(button => {
        button.addEventListener("click", () => splitSegment(button.closest(".segment")));
      });
      article.querySelectorAll(".delete-one").forEach(button => {
        button.addEventListener("click", () => {
          button.closest(".segment").remove();
          refreshVisibleSegmentNumbers();
          updateCounts();
          markMergeStale();
          scheduleAutosave();
        });
      });
      article.querySelectorAll("textarea").forEach(textarea => {
        textarea.addEventListener("input", () => {
          markSegmentPending(textarea.closest(".segment"));
          updateCounts();
          scheduleAutosave();
        });
        textarea.addEventListener("contextmenu", (e) => {
          if (textarea.selectionStart === textarea.selectionEnd && textarea.selectionStart === 0) return;
          e.preventDefault();
          showSplitMenu(e, textarea.closest(".segment"));
        });
      });
    }

    // 右键菜单：贴合「像复制粘贴那样选中后右键」的直觉
    let splitMenuEl = null;
    function showSplitMenu(evt, article) {
      hideSplitMenu();
      const menu = document.createElement("div");
      menu.className = "split-context-menu";
      menu.innerHTML = `<button type="button" class="scm-item">✂ 切分到下一段</button>`;
      menu.style.left = evt.pageX + "px";
      menu.style.top = evt.pageY + "px";
      menu.querySelector(".scm-item").addEventListener("click", () => {
        hideSplitMenu();
        splitSegment(article);
      });
      document.body.appendChild(menu);
      splitMenuEl = menu;
      setTimeout(() => document.addEventListener("mousedown", hideSplitMenu, { once: true }), 0);
    }
    function hideSplitMenu() {
      if (splitMenuEl) { splitMenuEl.remove(); splitMenuEl = null; }
    }

    function activeTemplate() {
      if (Array.isArray(config.inputs_template) && [24, 25].includes(config.inputs_template.length)) {
        return config.inputs_template.map(item => item);
      }
      return DEFAULT_24_TEMPLATE.map(item => item);
    }

    function templateLayout(template) {
      const hasSpeechSpeed = template.length === 25;
      const offset = hasSpeechSpeed ? 1 : 0;
      return {
        hasSpeechSpeed,
        maxText: 15,
        speechSpeed: hasSpeechSpeed ? 16 : null,
        doSample: 16 + offset,
        topP: 17 + offset,
        topK: 18 + offset,
        temperature: 19 + offset,
        lengthPenalty: 20 + offset,
        numBeams: 21 + offset,
        repetitionPenalty: 22 + offset,
        maxMelTokens: 23 + offset,
      };
    }

    function numberValue(id, fallback = 0) {
      const value = $(id) ? $(id).value : "";
      if (value === "" || value == null) return fallback;
      const next = Number(value);
      return Number.isFinite(next) ? next : fallback;
    }

    function currentEmotionMode() {
      const mode = $("emotionPanel")?.dataset.mode || config.emotion_mode || "voice";
      return ["voice", "audio", "fine"].includes(mode) ? mode : "voice";
    }

    function emotionVectorValues() {
      return Array.from(document.querySelectorAll(".emotion-vector")).map(input =>
        Math.max(0, Math.min(1, Number(input.value || 0)))
      );
    }

    function renderEmotionVectorUi() {
      const active = [];
      document.querySelectorAll(".emotion-vector").forEach((input, index) => {
        const value = Math.max(0, Math.min(1, Number(input.value || 0)));
        const row = input.closest(".emotion-vector-row");
        const output = row?.querySelector("output");
        if (output) output.textContent = value.toFixed(2);
        if (row) row.classList.toggle("active", value > 0);
        if (value > 0) active.push({name: input.dataset.emotionName || EMOTION_NAMES[index], value});
      });
      active.sort((a, b) => b.value - a.value);
      const summary = active.slice(0, 3).map(item => `${item.name} ${item.value.toFixed(2)}`).join(" · ");
      $("emotionSummary").innerHTML = `<strong>当前组合</strong>${summary || "全部为 0，将接近中性表达"}`;
    }

    function setEmotionVectorValues(values) {
      const vector = Array.isArray(values) && values.length === 8 ? values : Array(8).fill(0);
      document.querySelectorAll(".emotion-vector").forEach((input, index) => {
        input.value = Math.max(0, Math.min(1, Number(vector[index] || 0)));
      });
      renderEmotionVectorUi();
    }

    function setEmotionMode(mode, persist = false) {
      if (!["voice", "audio", "fine"].includes(mode)) mode = "voice";
      $("emotionPanel").dataset.mode = mode;
      document.querySelectorAll(".emotion-tab").forEach(button => {
        const active = button.dataset.emotionMode === mode;
        button.classList.toggle("active", active);
        button.setAttribute("aria-selected", active ? "true" : "false");
      });
      document.querySelectorAll("[data-emotion-body]").forEach(body => body.classList.toggle("active", body.dataset.emotionBody === mode));
      const labels = {voice: "沿用音色", audio: "参考音频", fine: "精细调节"};
      $("emotionActive").textContent = `当前生效 · ${labels[mode]}`;
      $("emotionWeight").closest(".emotion-weight").classList.toggle("hidden", mode === "voice");
      $("emotionWeightLabel").textContent = mode === "audio" ? "参考影响" : "整体强度";
      config.emotion_mode = mode;
      if (persist) {
        if (projectId) scheduleAutosave();
        else scheduleEmotionConfigSave();
      }
    }

    async function persistEmotionConfig() {
      if (!config || !config.server) return;
      const payload = {
        ...config,
        emotion_mode: currentEmotionMode(),
        emotion_vector: emotionVectorValues(),
        emotion_weight: numberValue("emotionWeight", 0.9),
      };
      const res = await fetch("/api/config", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)});
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "情感设置保存失败");
      config = data.config;
    }

    function scheduleEmotionConfigSave() {
      if (emotionConfigTimer) clearTimeout(emotionConfigTimer);
      emotionConfigTimer = setTimeout(() => persistEmotionConfig().catch(err => appendLog(err.message)), 500);
    }

    function applyEmotionControlsToTemplate(t) {
      const mode = currentEmotionMode();
      t[0] = mode === "audio" ? EMOTION_BRANCH : mode === "fine" ? EMOTION_VECTOR_BRANCH : DIRECT_BRANCH;
      t[1] = "{ref_audio}";
      t[2] = "{text}";
      t[3] = mode === "audio" ? "{emotion_audio}" : null;
      t[4] = numberValue("emotionWeight", 0.9);
      const vector = emotionVectorValues();
      for (let index = 0; index < 8; index += 1) t[5 + index] = mode === "fine" ? vector[index] : 0;
      t[13] = "";
      t[14] = false;
      return t;
    }


    function renderParamSettings() {
      const t = activeTemplate();
      const layout = templateLayout(t);
      $("doSampleInput").value = t[layout.doSample] ? "true" : "false";
      $("temperatureInput").value = t[layout.temperature] ?? 0.8;
      $("topPInput").value = t[layout.topP] ?? 0.8;
      $("topKInput").value = t[layout.topK] ?? 30;
      $("numBeamsInput").value = t[layout.numBeams] ?? 8;
      $("repetitionPenaltyInput").value = t[layout.repetitionPenalty] ?? 4;
      $("lengthPenaltyInput").value = t[layout.lengthPenalty] ?? 0.3;
      $("maxMelTokensInput").value = t[layout.maxMelTokens] ?? 1500;
      $("maxTextTokensInput").value = t[layout.maxText] ?? 120;
      $("speechSpeedField").style.display = layout.hasSpeechSpeed ? "" : "none";
      $("speechSpeedInput").value = layout.hasSpeechSpeed ? (t[layout.speechSpeed] ?? 1) : 1;
    }

    function buildTemplateFromParamSettings() {
      const t = activeTemplate();
      const layout = templateLayout(t);
      applyEmotionControlsToTemplate(t);
      t[layout.maxText] = numberValue("maxTextTokensInput", 120);
      if (layout.hasSpeechSpeed) t[layout.speechSpeed] = numberValue("speechSpeedInput", 1);
      t[layout.doSample] = $("doSampleInput").value === "true";
      t[layout.topP] = numberValue("topPInput", 0.8);
      t[layout.topK] = numberValue("topKInput", 30);
      t[layout.temperature] = numberValue("temperatureInput", 0.8);
      t[layout.lengthPenalty] = numberValue("lengthPenaltyInput", 0.3);
      t[layout.numBeams] = numberValue("numBeamsInput", 8);
      t[layout.repetitionPenalty] = numberValue("repetitionPenaltyInput", 4);
      t[layout.maxMelTokens] = numberValue("maxMelTokensInput", 1500);
      return t;
    }

    function buildProjectTemplate() {
      const t = activeTemplate();
      return applyEmotionControlsToTemplate(t);
    }

    function updateConfigUi() {
      $("serverSummary").textContent = (config.server || "未设置").replace(/^https?:\/\//, "");
      $("lengthSummary").textContent = `${config.min_chars}-${config.max_chars} 字`;
      $("pauseSummary").textContent = `${config.pause_ms} ms`;
      $("splitHint").textContent = `建议每段 ${config.min_chars}-${config.max_chars} 字，生成效果会更稳定。`;
      $("serverInput").value = config.server || "";
      $("apiNameInput").value = config.api_name || "";
      $("pauseInput").value = config.pause_ms || 150;
      $("minCharsInput").value = config.min_chars || 80;
      $("maxCharsInput").value = config.max_chars || 160;
      $("outputNameInput").value = config.output_name || "final.wav";
      $("inputsTemplateInput").value = JSON.stringify(config.inputs_template || ["{ref_audio}", "{text}"], null, 2);
      const emotionWeight = Math.max(0, Math.min(1, Number(config.emotion_weight ?? 0.9)));
      $("emotionWeight").value = emotionWeight;
      $("emotionWeightValue").textContent = emotionWeight.toFixed(2);
      if (!projectId) {
        setEmotionVectorValues(config.emotion_vector);
        setEmotionMode(config.emotion_mode || "voice");
      }
      renderQualityBar();
    }

    // 官方接口为 24 参数；定制接口可在索引 16 插入 speech_speed 形成 25 参数。
    function renderQualityBar() {
      const box = $("qualityChips");
      if (!box) return;
      const t = activeTemplate();
      const layout = templateLayout(t);
      const chips = [`<span class="q-chip on">${layout.hasSpeechSpeed ? "定制 25 参数" : "官方 24 参数"}</span>`];
      if (layout.hasSpeechSpeed && t[layout.speechSpeed] != null) chips.push(`<span class="q-chip">语速 <b>${t[layout.speechSpeed]}</b></span>`);
      const doSample = !!t[layout.doSample];
      chips.push(`<span class="q-chip ${doSample ? "on" : "off"}">采样 <b>${doSample ? "开启" : "关闭"}</b></span>`);
      if (t[layout.numBeams] != null) chips.push(`<span class="q-chip">num_beams <b>${t[layout.numBeams]}</b></span>`);
      if (t[layout.temperature] != null) chips.push(`<span class="q-chip">temperature <b>${t[layout.temperature]}</b></span>`);
      if (t[layout.topP] != null) chips.push(`<span class="q-chip">top_p <b>${t[layout.topP]}</b></span>`);
      if (t[layout.topK] != null) chips.push(`<span class="q-chip">top_k <b>${t[layout.topK]}</b></span>`);
      box.innerHTML = chips.join("");

      const chip = $("paramSummaryChip");
      if (chip) {
        const doSampleText = doSample ? "采样开" : "采样关";
        const profile = layout.hasSpeechSpeed ? `25参数 · 语速 ${t[layout.speechSpeed] ?? 1}` : "官方24参数";
        chip.textContent = `${profile} · ${doSampleText} · num_beams ${t[layout.numBeams] ?? "-"}`;
      }
    }

    async function loadConfig() {
      const res = await fetch("/api/config");
      const data = await res.json();
      config = data.config;
      updateConfigUi();
      checkSavedConnection();
    }

    function updateProjectActions() {
      const clearBtn = $("clearProjectBtn");
      const deleteBtn = $("deleteCurrentProjectBtn");
      if (!clearBtn || !deleteBtn) return;
      clearBtn.textContent = currentProjectSaved ? "退出当前项目" : "清空当前项目";
      deleteBtn.style.display = currentProjectSaved && projectId ? "inline-flex" : "none";
    }

    function clearProjectQuery() {
      const url = new URL(window.location.href);
      if (!url.searchParams.has("project")) return;
      url.searchParams.delete("project");
      const next = url.pathname + (url.searchParams.toString() ? `?${url.searchParams.toString()}` : "") + url.hash;
      window.history.replaceState({}, "", next);
    }

    function setEmotionSelection(name = "") {
      const selected = Boolean(name);
      $("emotionBox").classList.toggle("selected", selected);
      $("emotionBox").dataset.fileName = selected ? name : "";
      $("emotionStatus").textContent = selected ? "已选择" : "未选择";
      $("emotionName").textContent = selected ? name : "还没有选择";
      $("emotionBox").title = selected ? "点击更换情绪参考音频" : "点击选择情绪参考音频";
    }

    function projectEmotionMode(project) {
      if (["voice", "audio", "fine"].includes(project?.emotion_mode)) return project.emotion_mode;
      if (project?.emotion_name) return "audio";
      return "voice";
    }

    function resetWorkspace() {
      projectId = "";
      currentProjectSaved = false;
      lastLogCount = 0;
      $("sourceText").value = "";
      $("wordCount").textContent = "0 字";
      $("voiceName").textContent = "还没有选择参考音频";
      $("referenceAudio").value = "";
      setEmotionSelection();
      $("emotionAudio").value = "";
      setEmotionVectorValues(config.emotion_vector);
      setEmotionMode(config.emotion_mode || "voice");
      $("voiceEnhance").checked = true;
      $("downloadLink").style.display = "none";
      $("savedHint").textContent = "";
      $("projectStatus").textContent = "每段都能编辑、单独生成、试听、重新生成或删除。";
      renderSegments([]);
      if (typeof pollTimer !== "undefined" && pollTimer) { clearInterval(pollTimer); pollTimer = null; }
      $("log").textContent = "准备就绪。";
      updateProjectActions();
    }

    // 取已保存历史里的所有项目名，用于「未命名」自动顺延
    async function fetchSavedTitles() {
      try {
        const res = await fetch("/api/projects");
        const data = await res.json();
        const list = (data && (data.projects || data.items || data)) || [];
        return (Array.isArray(list) ? list : []).map(p => (p.title || "").trim()).filter(Boolean);
      } catch (e) { return []; }
    }

    // 「未命名」默认名：若已存在「未命名」则顺延为「未命名1」「未命名2」…
    function defaultUntitled(existing) {
      if (!existing.includes("未命名")) return "未命名";
      let n = 1;
      while (existing.includes("未命名" + n)) n += 1;
      return "未命名" + n;
    }

    async function saveCurrentProject() {
      if (!projectId) { alert("当前还没有项目可保存。先分段并开始生成，或上传参考音频创建项目。"); return; }
      const existing = await fetchSavedTitles();
      const suggested = defaultUntitled(existing);
      const input = prompt("给这个项目起个名字：", suggested);
      if (input === null) return;                 // 用户取消
      const title = (input.trim() || suggested);   // 留空就用默认未命名（顺延）

      // 第一次尝试保存（不强制覆盖）
      let res = await fetch(`/api/projects/${projectId}/save`, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({title}),
      });
      let data = await res.json();
      if (!data.ok) { alert(data.error || "保存失败"); return; }

      // 后端报重名 —— 弹确认框问是否覆盖
      if (data.duplicate) {
        const ok = confirm(`已存在名为「${data.title}」的项目。\n点「确定」覆盖旧项目；点「取消」则不保存，可重新改名。`);
        if (!ok) { appendLog("已取消保存，请改个名字再保存。"); return; }
        res = await fetch(`/api/projects/${projectId}/save`, {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({title, force: true}),
        });
        data = await res.json();
        if (!data.ok) { alert(data.error || "保存失败"); return; }
      }

      $("savedHint").textContent = `已保存到历史：${data.project.title || data.project.id}`;
      currentProjectSaved = true;
      updateProjectActions();
      appendLog(`项目已保存：${data.project.title}`);
    }

    async function clearCurrentProject() {
      const wasSaved = currentProjectSaved;
      const msg = currentProjectSaved
        ? "确定退出当前项目？\n这个项目已经保存到历史里，不会被删除；要删除请点「删除历史项目」。"
        : "确定清空当前项目？未保存的内容会被删除。";
      if (!confirm(msg)) return;
      try { await fetch("/api/projects/clear", {method: "POST"}); } catch (e) {}
      resetWorkspace();
      clearProjectQuery();
      appendLog(wasSaved ? "已退出当前项目。" : "已清空当前项目。");
    }

    async function deleteCurrentProject() {
      if (!projectId) return;
      if (!confirm("确定从历史里删除这个项目？所有内容会清空，不可恢复。")) return;
      const deleting = projectId;
      const res = await fetch(`/api/projects/${deleting}/delete`, {method: "POST"});
      const data = await res.json();
      if (!data.ok) { alert(data.error || "删除失败"); return; }
      resetWorkspace();
      clearProjectQuery();
      appendLog("已删除历史项目。");
    }

    async function openHistory() {
      const res = await fetch("/api/projects");
      const data = await res.json();
      const list = $("historyList");
      const items = (data.ok && data.projects) || [];
      if (!items.length) {
        list.innerHTML = `<div class="history-empty">还没有保存过的项目。<br>点「保存当前项目」后会出现在这里。</div>`;
      } else {
        list.innerHTML = items.map(p => `
          <div class="history-item" data-id="${p.id}">
            <div class="hi-main">
              <div class="hi-title">${escapeHtml(p.title || p.id)}</div>
              <div class="hi-meta">${p.segment_count} 段 · ${p.status === "running" ? "未完成" : "已就绪"} · ${escapeHtml(p.saved_at || p.id)}</div>
            </div>
            <button class="button" data-act="open" data-id="${p.id}" type="button">打开</button>
            <button class="button ghost danger" data-act="del" data-id="${p.id}" type="button">删除</button>
          </div>`).join("");
        list.querySelectorAll('[data-act="open"]').forEach(b => b.addEventListener("click", () => openHistoryProject(b.dataset.id)));
        list.querySelectorAll('[data-act="del"]').forEach(b => b.addEventListener("click", () => deleteHistoryProject(b.dataset.id)));
      }
      $("historyModal").classList.add("open");
      $("historyModal").setAttribute("aria-hidden", "false");
    }

    function closeHistory() {
      $("historyModal").classList.remove("open");
      $("historyModal").setAttribute("aria-hidden", "true");
    }

    async function openHistoryProject(id) {
      const res = await fetch(`/api/projects/${id}/open`, {method: "POST"});
      const data = await res.json();
      if (!data.ok) {
        if ((data.error || "").includes("项目不存在")) {
          resetWorkspace();
          clearProjectQuery();
          closeHistory();
          appendLog("这个历史项目已经不存在，已回到空白工作区。");
          return;
        }
        alert(data.error || "打开失败");
        return;
      }
      const project = data.project;
      projectId = project.id;
      currentProjectSaved = Boolean(project.saved);
      $("sourceText").value = project.source_text || (project.segments || []).map(item => item.text).join("\n\n");
      $("wordCount").textContent = `${$("sourceText").value.replace(/\s/g, "").length} 字`;
      $("voiceName").textContent = project.reference_name || "已恢复参考音频";
      setEmotionSelection(project.emotion_name || "");
      setEmotionVectorValues(project.emotion_vector);
      setEmotionMode(projectEmotionMode(project));
      $("voiceEnhance").checked = Boolean(project.voice_enhance);
      const emotionWeight = Math.max(0, Math.min(1, Number(project.emotion_weight ?? config.emotion_weight ?? 0.9)));
      $("emotionWeight").value = emotionWeight;
      $("emotionWeightValue").textContent = emotionWeight.toFixed(2);
      if (project.final_url) { $("downloadLink").href = project.final_url; $("downloadLink").style.display = "inline-flex"; }
      renderSegments(project.segments || []);
      $("projectStatus").textContent = `已打开项目：${project.title || project.id}`;
      $("savedHint").textContent = `已保存到历史：${project.title || project.id}`;
      $("log").textContent = (project.logs && project.logs.length) ? project.logs.slice(-12).join("\n") : "已打开项目。";
      lastLogCount = (project.logs || []).length;
      updateProjectActions();
      closeHistory();
      appendLog(`已打开历史项目：${project.id}`);
      if ((project.segments || []).some(item => item.status === "running") || project.status === "running") startPolling();
    }

    async function openInitialProject() {
      const params = new URLSearchParams(window.location.search);
      const targetId = params.get("project");
      if (targetId) {
        try {
          await openHistoryProject(targetId);
          return;
        } catch (err) {
          appendLog(`指定项目打开失败：${err.message || err}`);
        }
      }
      await loadLatestProject();
    }

    async function deleteHistoryProject(id) {
      if (!confirm("彻底删除这个项目？所有内容会清空，不可恢复。")) return;
      const res = await fetch(`/api/projects/${id}/delete`, {method: "POST"});
      const data = await res.json();
      if (!data.ok) { alert(data.error || "删除失败"); return; }
      if (id === projectId) {
        resetWorkspace();
        clearProjectQuery();
      }
      openHistory();
    }

    function escapeHtml(s) {
      return String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
    }

    let connectionChecking = false;
    let lastConnectionOk = false;

    async function checkSavedConnection(manual = false) {
      if (connectionChecking) return;
      const server = (config.server || "").trim();
      if (!server) {
        setConnection(false, "未连接");
        return;
      }
      connectionChecking = true;
      if (manual || !lastConnectionOk) setConnection(false, "检测中…");
      try {
        const res = await fetch(`/api/probe?server=${encodeURIComponent(server)}`);
        const data = await res.json();
        if (!data.ok) throw new Error(data.error || "连接失败");
        lastConnectionOk = true;
        setConnection(true, "Windows 已连接");
      } catch (err) {
        lastConnectionOk = false;
        setConnection(false, manual ? "连接失败" : "未连接");
      } finally {
        connectionChecking = false;
      }
    }

    async function loadLatestProject() {
      const res = await fetch("/api/projects/latest");
      const data = await res.json();
      if (!data.ok || !data.project) return;
      const project = data.project;
      projectId = project.id;
      currentProjectSaved = Boolean(project.saved);
      $("sourceText").value = project.source_text || (project.segments || []).map(item => item.text).join("\n\n");
      $("wordCount").textContent = `${$("sourceText").value.replace(/\s/g, "").length} 字`;
      $("voiceName").textContent = project.reference_name || "已恢复上次参考音频";
      setEmotionSelection(project.emotion_name || "");
      setEmotionVectorValues(project.emotion_vector);
      setEmotionMode(projectEmotionMode(project));
      $("voiceEnhance").checked = Boolean(project.voice_enhance);
      const emotionWeight = Math.max(0, Math.min(1, Number(project.emotion_weight ?? config.emotion_weight ?? 0.9)));
      $("emotionWeight").value = emotionWeight;
      $("emotionWeightValue").textContent = emotionWeight.toFixed(2);
      if (project.final_url) {
        $("downloadLink").href = project.final_url;
        $("downloadLink").style.display = "inline-flex";
      }
      renderSegments(project.segments || []);
      $("projectStatus").textContent = `已恢复上次项目：${project.id}`;
      $("log").textContent = (project.logs && project.logs.length) ? project.logs.slice(-12).join("\n") : "已恢复上次项目。";
      lastLogCount = (project.logs || []).length;
      updateProjectActions();
      appendLog(`已恢复项目：${project.id}`);
      if ((project.segments || []).some(item => item.status === "running") || project.status === "running") {
        startPolling();
      }
    }

    async function saveConfig() {
      const payload = {
        server: $("serverInput").value.trim(),
        api_name: $("apiNameInput").value.trim(),
        pause_ms: Number($("pauseInput").value || 150),
        batch_pause_seconds: Number(config.batch_pause_seconds || 1),
        emotion_weight: numberValue("emotionWeight", 0.9),
        min_chars: Number($("minCharsInput").value || 80),
        max_chars: Number($("maxCharsInput").value || 160),
        output_name: $("outputNameInput").value.trim() || "final.wav",
        inputs_template: JSON.parse($("inputsTemplateInput").value || "[]"),
      };
      const res = await fetch("/api/config", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)});
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "保存失败");
      const pauseChanged = Number(config.pause_ms) !== Number(data.config.pause_ms);
      config = data.config;
      updateConfigUi();
      closeSetup();
      appendLog("初始化设置已保存。");
      // 段落停顿等影响合成的参数变了，提示需要重新合成
      if (pauseChanged) { markMergeStale(); appendLog("段落停顿已变更，请重新点「合成完整音频」。"); }
    }

    async function saveParamSettings() {
      const nextTemplate = buildTemplateFromParamSettings();
      $("inputsTemplateInput").value = JSON.stringify(nextTemplate, null, 2);
      const payload = {
        ...config,
        inputs_template: nextTemplate,
      };
      const res = await fetch("/api/config", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)});
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "保存参数失败");
      config = data.config;
      updateConfigUi();
      closeParamSettings();
      appendLog("参数已保存。");
    }

    async function probe() {
      appendLog("正在测试 Windows 连接...");
      const server = $("serverInput").value.trim();
      const res = await fetch(`/api/probe?server=${encodeURIComponent(server)}`);
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "连接失败");
      setConnection(true, "Windows 已连接");
      if (data.endpoints && data.endpoints.length) {
        appendLog("连接正常。探测到的接口如下：");
        data.endpoints.forEach((endpoint, endpointIndex) => {
          appendLog(`${endpointIndex + 1}. ${endpoint.api_name}`);
          endpoint.inputs.forEach((input, inputIndex) => {
            appendLog(`  参数 ${inputIndex + 1}: ${input.type || "unknown"} ${input.label || ""}`);
          });
        });
        const requestedApi = ($("apiNameInput").value.trim() || "/gen_single").replace(/^([^/])/, "/$1");
        const matched = data.endpoints.find(endpoint => endpoint.api_name === requestedApi)
          || data.endpoints.find(endpoint => endpoint.api_name === "/gen_single");
        const suggested = matched?.suggested_inputs_template;
        if (Array.isArray(suggested) && [24, 25].includes(suggested.length)) {
          config.inputs_template = suggested.map(item => item);
          $("inputsTemplateInput").value = JSON.stringify(config.inputs_template, null, 2);
          renderParamSettings();
          renderQualityBar();
          appendLog(suggested.length === 24
            ? "已自动适配官方 24 参数接口，speech_speed 不会发送。"
            : "已自动适配定制 25 参数接口，speech_speed 已启用。");
        } else if (matched) {
          appendLog(`接口 ${matched.api_name} 有 ${suggested?.length || 0} 个参数，请检查参数模板。`);
        }
      } else {
        appendLog("已连上服务。");
      }
    }

    async function splitNow() {
      const text = $("sourceText").value.trim();
      if (!text) return alert("请先粘贴文案。");
      const res = await fetch("/api/split", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({text, min_chars: config.min_chars, max_chars: config.max_chars}),
      });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "分段失败");
      projectId = "";
      currentProjectSaved = false;
      $("downloadLink").style.display = "none";
      $("projectStatus").textContent = "已重新分段，生成时会创建新项目。";
      renderSegments(data.segments);
      updateProjectActions();
      appendLog(`已拆成 ${data.segments.length} 段。`);
    }

    async function ensureProject() {
      if (projectId) return projectId;
      const reference = $("referenceAudio").files[0];
      if (!reference) throw new Error("请先上传参考音频。");
      const list = currentSegmentsFromDom();
      if (!list.length) throw new Error("请先智能分段。");

      const form = new FormData();
      form.append("reference_audio", reference);
      const emotionAudio = $("emotionAudio").files[0];
      const emotionMode = currentEmotionMode();
      if (emotionMode === "audio" && !emotionAudio) throw new Error("参考音频模式需要先选择情绪参考音频。");
      if (emotionMode === "audio" && emotionAudio) form.append("emotion_audio", emotionAudio);
      form.append("segments", JSON.stringify(list.map(item => ({text: item.text}))));
      form.append("source_text", $("sourceText").value);
      form.append("server", config.server);
      form.append("api_name", config.api_name);
      form.append("inputs_template", JSON.stringify(buildProjectTemplate()));
      form.append("min_chars", config.min_chars);
      form.append("max_chars", config.max_chars);
      form.append("pause_ms", config.pause_ms);
      form.append("batch_pause_seconds", config.batch_pause_seconds || 1);
      form.append("emotion_weight", numberValue("emotionWeight", 0.9));
      form.append("emotion_mode", emotionMode);
      form.append("emotion_vector", JSON.stringify(emotionVectorValues()));
      form.append("output_name", config.output_name);
      const res = await fetch("/api/projects", {method: "POST", body: form});
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "创建项目失败");
      projectId = data.project.id;
      currentProjectSaved = Boolean(data.project.saved);
      lastLogCount = 0;
      $("projectStatus").textContent = `当前项目：${projectId}`;
      updateProjectActions();
      startPolling();
      appendLog("项目已创建。");
      return projectId;
    }

    async function syncProject() {
      if (!projectId) return;
      const res = await fetch(`/api/projects/${projectId}/sync`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({segments: currentSegmentsFromDom(), source_text: $("sourceText").value,
          emotion_weight: numberValue("emotionWeight", 0.9), emotion_mode: currentEmotionMode(),
          emotion_vector: emotionVectorValues()}),
      });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "同步分段失败");
      renderSegments(data.segments || []);
    }

    async function autosaveProject() {
      if (!projectId) return;
      const res = await fetch(`/api/projects/${projectId}/sync`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({segments: currentSegmentsFromDom(), source_text: $("sourceText").value,
          emotion_weight: numberValue("emotionWeight", 0.9), emotion_mode: currentEmotionMode(),
          emotion_vector: emotionVectorValues()}),
      });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "自动保存失败");
      $("projectStatus").textContent = `已自动保存：${new Date().toLocaleTimeString()}`;
    }

    function scheduleAutosave() {
      if (!projectId) return;
      if (autosaveTimer) clearTimeout(autosaveTimer);
      autosaveTimer = setTimeout(() => {
        autosaveProject().catch(err => appendLog(err.message));
      }, 1200);
    }

    async function generateOne(article) {
      try {
        const id = Number(article.dataset.id);
        const text = article.querySelector("textarea").value.trim();
        const pid = await ensureProject();
        markMergeStale();
        article.dataset.status = "running";
        article.querySelector(".tag").className = "tag running";
        article.querySelector(".tag").textContent = "生成中";
        updateCounts();
        const res = await fetch(`/api/projects/${pid}/segments/${id}/generate`, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({text}),
        });
        const data = await res.json();
        if (!data.ok) throw new Error(data.error || "生成失败");
        startPolling();
      } catch (err) {
        alert(err.message);
        appendLog(err.message);
      }
    }

    async function generateAll() {
      try {
        const pid = await ensureProject();
        await syncProject();
        const res = await fetch(`/api/projects/${pid}/generate-all`, {method: "POST"});
        const data = await res.json();
        if (!data.ok) throw new Error(data.error || "启动失败");
        $("projectStatus").textContent = "正在生成，已开启自动保存。";
        startPolling();
      } catch (err) {
        alert(err.message);
        appendLog(err.message);
      }
    }

    async function stopGenerate() {
      try {
        if (!projectId) return alert("还没有正在生成的项目。");
        const res = await fetch(`/api/projects/${projectId}/stop`, {method: "POST"});
        const data = await res.json();
        if (!data.ok) throw new Error(data.error || "停止失败");
        $("projectStatus").textContent = "正在停止生成，当前段落可能会先完成。";
        startPolling();
      } catch (err) {
        alert(err.message);
        appendLog(err.message);
      }
    }

    // 合成按钮状态：done=已是最新（绿色），stale=未合成/有变动需重新合成（橙色）
    function setMergeState(state) {
      const btn = $("mergeBtn");
      if (!btn) return;
      btn.classList.remove("merge-done", "merge-stale");
      const label = btn.querySelector("span") || btn;
      if (state === "done") {
        btn.classList.add("merge-done");
        btn.lastChild.textContent = " 已合成 ✓";
      } else {
        btn.classList.add("merge-stale");
        btn.lastChild.textContent = " 合成完整音频";
        // 任何会改变合成结果的变动，旧的下载链接都作废
        const dl = $("downloadLink");
        if (dl) dl.style.display = "none";
      }
    }
    // 标记「需要重新合成」——参数变动、切分、删段、改字、重新生成时调用
    function markMergeStale() { setMergeState("stale"); }

    async function mergeAudio() {
      try {
        const pid = await ensureProject();
        await syncProject();
        const ordered_ids = currentSegmentsFromDom().map(item => item.id);
        const res = await fetch(`/api/projects/${pid}/merge`, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          // 带上当前最新的段落停顿值，确保改了停顿后合成立刻生效
          body: JSON.stringify({
            ordered_ids,
            pause_ms: Number(config.pause_ms ?? 150),
            voice_enhance: $("voiceEnhance").checked,
          }),
        });
        const data = await res.json();
        if (!data.ok) throw new Error(data.error || "合成失败");
        $("downloadLink").href = data.final_url + "?t=" + Date.now(); // 防浏览器缓存旧音频
        $("downloadLink").style.display = "inline-flex";
        setMergeState("done");
        appendLog(`完整音频已合成（停顿 ${Number(config.pause_ms ?? 150)} ms${$("voiceEnhance").checked ? "，已应用人声增强" : ""}），可以下载。`);
      } catch (err) {
        alert(err.message);
        appendLog(err.message);
      }
    }

    function startPolling() {
      if (!projectId) return;
      if (pollTimer) clearInterval(pollTimer);
      pollTimer = setInterval(async () => {
        const res = await fetch(`/api/projects/${projectId}`);
        const data = await res.json();
        if (!data.ok) return;
        const nextSegments = data.project.segments || [];
        const nextSignature = segmentsSignature(nextSegments);
        if (nextSignature !== lastSegmentsSignature) {
          renderSegments(nextSegments);
        }
        (data.project.logs || []).slice(lastLogCount).forEach(appendLog);
        lastLogCount = (data.project.logs || []).length;
        if (data.project.final_url) {
          $("downloadLink").href = data.project.final_url;
          $("downloadLink").style.display = "inline-flex";
        }
        if (data.project.status === "running") {
          $("projectStatus").textContent = "正在生成，进度会自动保存。";
        } else if (data.project.status === "stopping") {
          $("projectStatus").textContent = "正在停止生成，等待当前段落返回。";
        } else if (projectId) {
          $("projectStatus").textContent = `当前项目：${projectId}`;
        }
        const stillRunning = nextSegments.some(item => item.status === "running");
        if (!stillRunning && data.project.status !== "running") {
          clearInterval(pollTimer);
          pollTimer = null;
        }
      }, 1200);
    }

    function openSetup() {
      $("setupModal").classList.add("open");
      $("setupModal").setAttribute("aria-hidden", "false");
    }

    function closeSetup() {
      $("setupModal").classList.remove("open");
      $("setupModal").setAttribute("aria-hidden", "true");
    }

    function openParamSettings() {
      renderParamSettings();
      $("paramModal").classList.add("open");
      $("paramModal").setAttribute("aria-hidden", "false");
    }

    function closeParamSettings() {
      $("paramModal").classList.remove("open");
      $("paramModal").setAttribute("aria-hidden", "true");
    }

    function resetParamDefaults() {
      config.inputs_template = activeTemplate().length === 25
        ? DEFAULT_25_TEMPLATE.map(item => item)
        : DEFAULT_24_TEMPLATE.map(item => item);
      renderParamSettings();
      renderQualityBar();
    }

    $("sourceText").addEventListener("input", () => {
      $("wordCount").textContent = `${$("sourceText").value.replace(/\s/g, "").length} 字`;
      scheduleAutosave();
    });
    $("voiceBox").addEventListener("click", () => $("referenceAudio").click());
    $("referenceAudio").addEventListener("change", () => {
      const file = $("referenceAudio").files[0];
      $("voiceName").textContent = file ? file.name : "还没有选择参考音频";
    });
    $("emotionBox").addEventListener("click", () => $("emotionAudio").click());
    document.querySelectorAll(".emotion-tab").forEach(button => button.addEventListener("click", () => {
      const mode = button.dataset.emotionMode;
      if (mode === "audio" && projectId && !$("emotionBox").dataset.fileName) {
        alert("当前项目没有情绪参考音频。请先清空当前项目，再选择音频。");
        return;
      }
      setEmotionMode(mode, true);
      appendLog(`情感控制已切换为：${button.textContent.trim()}。`);
    }));
    $("emotionAudio").addEventListener("change", () => {
      const file = $("emotionAudio").files[0];
      if (file && projectId) {
        alert("当前项目已经创建。更换情绪参考音频前，请先清空当前项目，再重新生成。");
        $("emotionAudio").value = "";
        return;
      }
      setEmotionSelection(file ? file.name : "");
      if (file) {
        setEmotionMode("audio", true);
        appendLog(`已选择情绪参考音频：${file.name}`);
      }
    });
    $("emotionClear").addEventListener("click", event => {
      event.stopPropagation();
      if (projectId) {
        alert("当前项目已经创建，情绪参考音频正在使用中。请先清空当前项目，再取消或更换。");
        return;
      }
      $("emotionAudio").value = "";
      setEmotionSelection();
      setEmotionMode("voice", true);
      appendLog("已取消情绪参考音频，将沿用音色参考。");
    });
    document.querySelectorAll(".emotion-vector").forEach(input => input.addEventListener("input", () => {
      renderEmotionVectorUi();
      config.emotion_vector = emotionVectorValues();
      if (projectId) scheduleAutosave();
      else scheduleEmotionConfigSave();
    }));
    $("emotionVectorReset").addEventListener("click", () => {
      setEmotionVectorValues(Array(8).fill(0));
      config.emotion_vector = emotionVectorValues();
      if (projectId) scheduleAutosave();
      else scheduleEmotionConfigSave();
      appendLog("精细情感参数已全部归零。");
    });
    $("emotionWeight").addEventListener("input", () => {
      const value = Math.max(0, Math.min(1, Number($("emotionWeight").value || 0)));
      $("emotionWeightValue").textContent = value.toFixed(2);
      config.emotion_weight = value;
      if (projectId) scheduleAutosave();
      else scheduleEmotionConfigSave();
    });
    $("voiceEnhance").addEventListener("change", () => {
      markMergeStale();
      appendLog($("voiceEnhance").checked ? "已开启超响穿透 V2，重新合成后生效。" : "已关闭人声增强，重新合成后恢复原始声音。");
    });
    $("splitBtn").addEventListener("click", () => splitNow().catch(err => alert(err.message)));
    $("generateAllBtn").addEventListener("click", generateAll);
    $("stopGenerateBtn").addEventListener("click", stopGenerate);
    $("playAllBtn").addEventListener("click", playAll);
    $("stopPlaybackBtn").addEventListener("click", () => stopPlayback(false));
    $("mergeBtn").addEventListener("click", mergeAudio);
    $("saveProjectBtn").addEventListener("click", () => saveCurrentProject().catch(err => alert(err.message)));
    $("clearProjectBtn").addEventListener("click", () => clearCurrentProject().catch(err => alert(err.message)));
    $("deleteCurrentProjectBtn").addEventListener("click", () => deleteCurrentProject().catch(err => alert(err.message)));
    $("historyBtn").addEventListener("click", () => openHistory().catch(err => alert(err.message)));
    $("closeHistory").addEventListener("click", closeHistory);
    $("historyModal").addEventListener("click", (event) => { if (event.target === $("historyModal")) closeHistory(); });
    $("openSetup").addEventListener("click", openSetup);
    $("openSetupFromPanel").addEventListener("click", openSetup);
    $("openParamSettings").addEventListener("click", openParamSettings);
    $("closeParamSettings").addEventListener("click", closeParamSettings);
    $("saveParamSettings").addEventListener("click", () => saveParamSettings().catch(err => alert(err.message)));
    $("resetParamDefaults").addEventListener("click", resetParamDefaults);
    document.querySelectorAll("#paramModal input, #paramModal select").forEach(input => {
      input.addEventListener("input", renderQualityBar);
      input.addEventListener("change", renderQualityBar);
    });
    $("closeSetup").addEventListener("click", closeSetup);
    $("saveSetup").addEventListener("click", () => saveConfig().catch(err => alert(err.message)));
    $("probeBtn").addEventListener("click", () => probe().catch(err => {
      setConnection(false, "连接失败");
      alert(err.message);
      appendLog(err.message);
    }));
    $("setupModal").addEventListener("click", (event) => {
      if (event.target === $("setupModal")) closeSetup();
    });
    $("paramModal").addEventListener("click", (event) => {
      if (event.target === $("paramModal")) closeParamSettings();
    });

    loadConfig()
      .then(() => { renderQualityBar(); return openInitialProject(); })
      .catch(err => appendLog(err.message));
    setInterval(() => checkSavedConnection(false), 8000);
  </script>
</body>
</html>
"""


def main():
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    load_saved_projects()
    server = None
    port = None
    base_port = int(os.environ.get("INDEXTTS2_CLONE_PORT", "8787"))
    for candidate in range(base_port, base_port + 11):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", candidate), AppHandler)
            port = candidate
            break
        except OSError:
            continue

    if server is None or port is None:
        raise RuntimeError(f"{base_port}-{base_port + 10} 端口都被占用了，请先关闭旧的小程序窗口。")

    url = f"http://127.0.0.1:{port}"
    print("Mac 本地界面已启动：")
    print(url)
    print("按 Ctrl+C 关闭。")
    server.serve_forever()


if __name__ == "__main__":
    main()
