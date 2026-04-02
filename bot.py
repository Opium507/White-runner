# coding: utf8
import json
import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from vk_api.keyboard import VkKeyboard, VkKeyboardColor

import hashlib
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from vk_api import VkUpload
import time
import threading

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONFIG_PATH = BASE_DIR / "config.json"

COMMAND_PREFIX = "/"
ORDERED_SUB_KEYS = ["white1", "white2", "checked", "all", "sni"]
SUBSCRIPTION_COMMANDS = {
    "white1": ("white1", "White 1"),
    "white2": ("white2", "White 2"),
    "cidr": ("checked", "CIDR"),
    "checked": ("checked", "CIDR"),
    "all": ("all", "ALL"),
    "sni": ("sni", "SNI"),
}


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "raw").mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "outgoing").mkdir(parents=True, exist_ok=True)

def setup_logging(log_level: str = "INFO") -> logging.Logger:
    logger = logging.getLogger("vk_white_bot")
    logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    logger.handlers.clear()
    logger.propagate = False

    log_path = DATA_DIR / "bot.log"

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=256 * 1024,
        backupCount=3,
        encoding="utf-8"
    )
    file_handler.setLevel(getattr(logging, log_level.upper(), logging.INFO))

    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)

    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    file_handler.setFormatter(formatter)
    console_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)

    return logger


def build_main_keyboard() -> str:
    keyboard = VkKeyboard(one_time=False, inline=False)

    keyboard.add_button("White 1", color=VkKeyboardColor.POSITIVE, payload={"cmd": "white1"})
    keyboard.add_button("White 2", color=VkKeyboardColor.POSITIVE, payload={"cmd": "white2"})
    keyboard.add_button("CIDR", color=VkKeyboardColor.POSITIVE, payload={"cmd": "cidr"})

    keyboard.add_line()

    keyboard.add_button("Статус", color=VkKeyboardColor.SECONDARY, payload={"cmd": "status"})
    keyboard.add_button("Обновить", color=VkKeyboardColor.NEGATIVE, payload={"cmd": "update"})
    keyboard.add_button("Помощь", color=VkKeyboardColor.SECONDARY, payload={"cmd": "help"})

    return keyboard.get_keyboard()


def send_message(vk, peer_id: int, message: str, keyboard: str | None = None) -> None:
    vk.messages.send(
        peer_id=peer_id,
        message=message,
        random_id=0,
        keyboard=keyboard
    )


def send_document(vk_session, vk, peer_id: int, file_path: str, title: str, message: str = "", keyboard: str | None = None) -> None:
    path = Path(file_path)
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"Файл для отправки не найден или пуст, попробуйте другую подписку")
    upload = VkUpload(vk_session)
    response = upload.document_message(
        doc=file_path,
        title=title,
        peer_id=peer_id
    )

    doc = response["doc"]
    attachment = f"doc{doc['owner_id']}_{doc['id']}"

    vk.messages.send(
        peer_id=peer_id,
        random_id=0,
        message=message,
        attachment=attachment,
        keyboard=keyboard
    )


def handle_subscription_request(vk_session, vk, peer_id: int, keyboard: str, config: dict, logger: logging.Logger, sub_key: str) -> None:
    result = prepare_subscription_files(config, sub_key, logger)

    message = (
        f"{result['title']} обновлена.\n"
        f"Строк: {result['line_count']}\n"
        f"GitHub: {result['github_commit_local'] or 'нет данных'}\n"
        f"Локально: {result['updated_local']}"
    )

    if not result["outgoing_file"]:
        send_message(
            vk,
            peer_id,
            f"{result['title']} обновлена.\n"
            f"Строк: 0\n"
            f"GitHub: {result['github_commit_local'] or '-'}\n"
            f"Локально: {result['updated_local']}\n"
            f"Файл пустой, отправлять нечего.",
            keyboard=keyboard,
        )
        return

    send_document(
        vk_session=vk_session,
        vk=vk,
        peer_id=peer_id,
        file_path=result["outgoing_file"],
        title=Path(result["outgoing_file"]).name,
        message=message,
        keyboard=keyboard
    )


def normalize_text(text: str) -> str:
    return (text or "").strip().lower()


def strip_mention_prefix(text: str) -> str:
    text = text.strip()

    text = re.sub(r"^\[club\d+\|[^\]]+\]\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^@club\d+\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^@public\d+\s*", "", text, flags=re.IGNORECASE)

    return text.strip()


def extract_payload_command(message: dict) -> str | None:
    payload = message.get("payload")
    if not payload:
        return None

    try:
        if isinstance(payload, str):
            payload = json.loads(payload)
    except Exception:
        return None

    if isinstance(payload, dict):
        cmd = payload.get("cmd")
        if isinstance(cmd, str) and cmd.strip():
            return cmd.strip().lower()

    return None


def extract_command(message: dict) -> str | None:
    payload_cmd = extract_payload_command(message)
    if payload_cmd:
        return payload_cmd

    text = message.get("text", "") or ""
    text = strip_mention_prefix(text)
    text = normalize_text(text)

    if not text:
        return None

    if text.startswith(COMMAND_PREFIX):
        return text[1:].strip()

    allowed_plain = {
        "white 1": "white1",
        "white 2": "white2",
        "cidr": "cidr",
        "статус": "status",
        "обновить": "update",
        "помощь": "help",
    }

    if text in allowed_plain:
        return allowed_plain[text]

    return None


def load_state() -> dict:
    state_path = DATA_DIR / "state.json"
    if not state_path.exists():
        return {}
    with open(state_path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state: dict) -> None:
    state_path = DATA_DIR / "state.json"
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

def update_service_state(**kwargs) -> None:
    state = load_state()
    state.setdefault("_service", {})
    state["_service"].update(kwargs)
    save_state(state)

def short_sha256(value: str | None, length: int = 12) -> str:
    if not value:
        return "-"
    return value[:length]


def file_status(path_value: str | None) -> str:
    if not path_value:
        return "нет пути"
    return "OK" if Path(path_value).exists() else "missing"


def build_status_report(config: dict) -> str:
    state = load_state()
    subscriptions = config["subscriptions"]
    service = state.get("_service", {})

    lines = ["Статус подписок:"]

    for key in ORDERED_SUB_KEYS:
        if key not in subscriptions:
            continue

        sub_cfg = subscriptions[key]
        sub_state = state.get(key, {})

        title = sub_state.get("title") or sub_cfg.get("title") or key
        line_count = sub_state.get("line_count", "-")
        github_commit_local = sub_state.get("github_commit_local") or "-"
        updated_local = sub_state.get("updated_local") or "-"
        sha_value = short_sha256(sub_state.get("sha256"))
        outgoing_status = file_status(sub_state.get("outgoing_file"))

        lines.append("")
        lines.append(f"Подписка {title}")
        lines.append(f"• Строк: {line_count}")
        lines.append(f"• GitHub: {github_commit_local}")
        lines.append(f"• Локально: {updated_local}")
        lines.append(f"• SHA: {sha_value}")
        lines.append(f"• Файл: {outgoing_status}")

    lines.append("")
    lines.append("Сервис:")
    lines.append(f"• Интервал проверки: {service.get('background_check_interval_seconds', '-') } сек")
    lines.append(f"• Последняя проверка: {service.get('last_background_check_local', '-')}")
    lines.append(f"• Последнее автообновление: {service.get('last_background_update_local', '-')}")
    lines.append(f"• Обновлено файлов: {service.get('last_background_update_count', '-')}")
    lines.append(f"• Последняя ошибка: {service.get('last_background_error_local', '-')}")
    lines.append(f"• Последнее ручное обновление: {service.get('last_manual_update_local', '-')}")
    lines.append(f"• Руками обновлено файлов: {service.get('last_manual_update_count', '-')}")
    
    return "\n".join(lines)


def now_local_str(timezone_name: str) -> str:
    tz = ZoneInfo(timezone_name)
    return datetime.now(tz).strftime("%d.%m.%Y %H:%M:%S")


def build_raw_url(config: dict, file_path: str) -> str:
    owner = config["github"]["owner"]
    repo = config["github"]["repo"]
    branch = config["github"]["branch"]
    return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{file_path}"


def build_commits_api_url(config: dict, file_path: str) -> str:
    owner = config["github"]["owner"]
    repo = config["github"]["repo"]
    branch = config["github"]["branch"]
    return f"https://api.github.com/repos/{owner}/{repo}/commits?sha={branch}&path={file_path}&per_page=1"


def make_github_headers(config: dict) -> dict:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "vk-white-bot"
    }
    token = (config.get("github", {}).get("api_token") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def download_text(url: str, headers: dict | None = None, timeout: int = 20) -> str:
    response = requests.get(url, headers=headers or {}, timeout=timeout)
    response.raise_for_status()
    response.encoding = response.encoding or "utf-8"
    return response.text


def extract_vless_lines(text: str) -> list[str]:
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("vless://"):
            lines.append(stripped)
    return lines


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def get_last_commit_iso(config: dict, file_path: str) -> str | None:
    url = build_commits_api_url(config, file_path)
    headers = make_github_headers(config)

    response = requests.get(url, headers=headers, timeout=20)
    response.raise_for_status()

    data = response.json()
    if not data:
        return None

    return data[0]["commit"]["committer"]["date"]


def iso_to_local_str(iso_value: str | None, timezone_name: str) -> str | None:
    if not iso_value:
        return None
    dt = datetime.fromisoformat(iso_value.replace("Z", "+00:00"))
    local_dt = dt.astimezone(ZoneInfo(timezone_name))
    return local_dt.strftime("%d.%m.%Y %H:%M:%S")


def prepare_subscription_files(config: dict, subkey: str, logger: logging.Logger) -> dict:
    subscriptions = config["subscriptions"]
    if subkey not in subscriptions:
        raise ValueError(f"Unknown subscription key {subkey}")

    sub = subscriptions[subkey]
    filepath = sub["path"]
    outputname = sub["output_name"]
    timezone_name = config["bot"]["timezone"]

    rawurl = build_raw_url(config, filepath)
    headers = make_github_headers(config)

    rawtext = download_text(rawurl, headers=headers)
    vlesslines = extract_vless_lines(rawtext)

    # общие вещи, которые нужны и при пустом, и при непустом файле
    commit_iso = get_last_commit_iso(config, filepath)
    commit_local = iso_to_local_str(commit_iso, timezone_name)
    github_meta = get_github_file_meta(config, filepath)
    github_file_sha = github_meta.get("sha")

    rawdir = DATA_DIR / "raw"
    outgoingdir = DATA_DIR / "outgoing"
    rawfile = rawdir / Path(filepath).name

    rawfile.write_text(rawtext, encoding="utf-8")

    state = load_state()

    # ВЕТКА ПУСТОГО КОНФИГА
    if not vlesslines:
        state[subkey] = {
            "title": sub["title"],
            "path": filepath,
            "output_name": outputname,
            "raw_url": rawurl,
            "updated_local": now_local_str(timezone_name),
            "github_commit_iso": commit_iso,
            "github_commit_local": commit_local,
            "line_count": 0,
            "sha256": "",
            "raw_file": str(rawfile),
            "outgoing_file": None,
            "github_file_sha": github_file_sha,
        }
        save_state(state)

        logger.info("%s: vless-строк нет, файл не создаём", subkey)

        return {
            "sub_key": subkey,
            "title": sub["title"],
            "line_count": 0,
            "github_commit_local": commit_local,
            "updated_local": state[subkey]["updated_local"],
            "outgoing_file": None,
        }

    # ВЕТКА С НЕПУСТЫМ ФАЙЛОМ
    outgoing_text = "\n".join(vlesslines).strip() + "\n"
    outgoingfile = outgoingdir / outputname
    outgoingfile.write_text(outgoing_text, encoding="utf-8")

    state[subkey] = {
        "title": sub["title"],
        "path": filepath,
        "output_name": outputname,
        "raw_url": rawurl,
        "updated_local": now_local_str(timezone_name),
        "github_commit_iso": commit_iso,
        "github_commit_local": commit_local,
        "line_count": len(vlesslines),
        "sha256": text_sha256(outgoing_text),
        "raw_file": str(rawfile),
        "outgoing_file": str(outgoingfile),
        "github_file_sha": github_file_sha,
    }
    save_state(state)

    logger.info("Подписка подготовлена: key=%s lines=%s output=%s",
                subkey, len(vlesslines), outgoingfile)

    return {
        "sub_key": subkey,
        "title": sub["title"],
        "line_count": len(vlesslines),
        "github_commit_local": commit_local,
        "updated_local": state[subkey]["updated_local"],
        "outgoing_file": str(outgoingfile),
    }


def build_contents_api_url(config: dict, file_path: str) -> str:
    owner = config["github"]["owner"]
    repo = config["github"]["repo"]
    branch = config["github"]["branch"]
    return f"https://api.github.com/repos/{owner}/{repo}/contents/{file_path}?ref={branch}"


def get_github_file_meta(config: dict, file_path: str) -> dict:
    url = build_contents_api_url(config, file_path)
    headers = make_github_headers(config)

    response = requests.get(url, headers=headers, timeout=20)

    if response.status_code == 403 and "rate limit" in response.text.lower():
        raise RuntimeError("GitHub API rate limit exceeded. Проверь github.api_token или увеличь интервал фоновой проверки.")

    response.raise_for_status()
    data = response.json()

    return {
        "sha": data.get("sha"),
        "size": data.get("size"),
        "name": data.get("name"),
        "path": data.get("path"),
    }

def has_any_remote_change(config: dict) -> tuple[bool, dict]:
    state = load_state()
    remote_map = {}

    for sub_key, sub in config["subscriptions"].items():
        meta = get_github_file_meta(config, sub["path"])
        remote_sha = meta.get("sha")

        remote_map[sub_key] = {
            "github_file_sha": remote_sha,
            "path": sub["path"],
            "title": sub["title"],
        }

        local_sha = state.get(sub_key, {}).get("github_file_sha")

        if not local_sha or not remote_sha:
            return True, remote_map

        if local_sha != remote_sha:
            return True, remote_map

    return False, remote_map


def refresh_all_subscriptions_silently(config: dict, logger: logging.Logger) -> dict:
    updated = []

    for sub_key in ORDERED_SUB_KEYS:
        if sub_key not in config["subscriptions"]:
            continue
        result = prepare_subscription_files(config, sub_key, logger)
        updated.append(result)

    return {
        "updated_count": len(updated),
        "items": updated
    }


def background_sync_loop(config: dict, logger: logging.Logger) -> None:
    interval_seconds = config["bot"].get("background_check_interval_seconds", 600)
    logger.info("Фоновая синхронизация запущена, interval=%s сек", interval_seconds)

    while True:
        try:
            update_service_state(
                background_check_interval_seconds=interval_seconds,
                last_background_check_local=now_local_str(config["bot"]["timezone"])
            )

            changed, _ = has_any_remote_change(config)

            if changed:
                logger.info("Обнаружены изменения в GitHub, запускаю тихое обновление всех подписок")
                result = refresh_all_subscriptions_silently(config, logger)

                update_service_state(
                    last_background_update_local=now_local_str(config["bot"]["timezone"]),
                    last_background_update_count=result["updated_count"]
                )

                logger.info("Тихое обновление завершено, updated_count=%s", result["updated_count"])

        except Exception as e:
            update_service_state(
                last_background_error_local=now_local_str(config["bot"]["timezone"]),
                last_background_error=str(e)
            )
            logger.exception("Ошибка фоновой синхронизации")

        time.sleep(interval_seconds)


def main():
    config = load_config()
    ensure_dirs()
    logger = setup_logging(config["bot"].get("log_level", "INFO"))

    group_token = config["vk"]["group_token"]
    group_id = config["vk"]["group_id"]
    allowed_peer_id = config["vk"]["allowed_peer_id"]

    vk_session = vk_api.VkApi(token=group_token)
    vk = vk_session.get_api()
    longpoll = VkBotLongPoll(vk_session, group_id)

    keyboard = build_main_keyboard()

    logger.info("Бот запущен. allowed_peer_id=%s", allowed_peer_id)

    sync_thread = threading.Thread(
        target=background_sync_loop,
        args=(config, logger),
        daemon=True
    )
    sync_thread.start()

    for event in longpoll.listen():
        if event.type != VkBotEventType.MESSAGE_NEW:
            continue

        message = event.object["message"]
        peer_id = message["peer_id"]

        if peer_id != allowed_peer_id:
            continue

        command = extract_command(message)
        if not command:
            continue

        from_id = message["from_id"]
        logger.info("Команда в разрешённом чате: from_id=%s command=%r raw_text=%r payload=%r",
                    from_id, command, message.get("text", ""), message.get("payload"))

        if command in {"start", "menu"}:
            send_message(
                vk,
                peer_id,
                "Бот активен.\n"
                "Кнопки сверху: White 1, White 2, CIDR.\n"
                "Текстом также доступны: /all и /sni.",
                keyboard=keyboard
            )
            continue

        if command == "ping":
            send_message(vk, peer_id, "pong", keyboard=keyboard)
            continue

        if command == "help":
            send_message(
                vk,
                peer_id,
                "Доступно:\n"
                "• White 1 — основная white-подписка\n"
                "• White 2 — альтернативная white-подписка\n"
                "• CIDR — checked-вариант (более стабильная)\n"
                "• /all — полный WHITE-CIDR-RU-all (для ПК)\n"
                "• /sni — WHITE-SNI-RU-all (для охода блокировок по доменам, при белых списках не сработает)\n"
                "• Статус — показывает текущее состояние локальных файлов и сервиса\n"
                "• Обновить — принудительно обновляет все локальные файлы с GitHub\n"
                "\n"
                "Как это работает:\n"
                "• Бот сам тихо проверяет GitHub по таймеру\n"
                "• При изменениях обновляет файлы у себя на сервере\n"
                "• По кнопке или команде бот отправляет уже актуальный локальный файл\n"
                "\n"
                "Текстовые команды:\n"
                "• /white1\n"
                "• /white2\n"
                "• /cidr\n"
                "• /all\n"
                "• /sni\n"
                "• /status\n"
                "• /update\n"
                "• /help",
                keyboard=keyboard
            )
            continue

        if command in SUBSCRIPTION_COMMANDS:
            sub_key, label = SUBSCRIPTION_COMMANDS[command]
            try:
                handle_subscription_request(vk_session, vk, peer_id, keyboard, config, logger, sub_key)
            except Exception as e:
                logger.exception("Ошибка подготовки %s", sub_key)
                send_message(vk, peer_id, f"Ошибка {label}: {e}", keyboard=keyboard)
            continue

        if command == "status":
            try:
                report = build_status_report(config)
                send_message(vk, peer_id, report, keyboard=keyboard)
            except Exception as e:
                logger.exception("Ошибка построения статуса")
                send_message(vk, peer_id, f"Ошибка статуса: {e}", keyboard=keyboard)
            continue

        if command == "update":
            try:
                result = refresh_all_subscriptions_silently(config, logger)

                lines = ["Обновление завершено:"]
                for item in result["items"]:
                    lines.append(
                        f"• {item['title']}: {item['line_count']} строк, "
                        f"GitHub {item['github_commit_local'] or '-'}"
                    )

                update_service_state(
                    last_manual_update_local=now_local_str(config["bot"]["timezone"]),
                    last_manual_update_count=result["updated_count"]
                )

                send_message(
                    vk,
                    peer_id,
                    "\n".join(lines),
                    keyboard=keyboard
                )
            except Exception as e:
                logger.exception("Ошибка ручного обновления")
                send_message(
                    vk,
                    peer_id,
                    f"Ошибка обновления: {e}",
                    keyboard=keyboard
                )
            continue

        send_message(
            vk,
            peer_id,
            "Неизвестная команда.\nНажми «Помощь» или используй /start.",
            keyboard=keyboard
        )


if __name__ == "__main__":
    main()
