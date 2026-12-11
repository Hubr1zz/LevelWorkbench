"""看板讨论、生成与自检的提示词和输出结构。纯函数，只读取 skill 文件。"""
import json
import os
import re

SKILL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills")
MAX_INPUTS = 4
KIND_NAMES = {"space": "空间参考", "form": "形体参考", "mood": "氛围参考（Mood board）", "paintover": "机位目标画面（Paintover）", "asset": "资产设定图"}

DISCUSS_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["reply", "ready", "summary", "prompt", "camera", "inputs"],
    "properties": {
        "reply": {"type": "string"}, "ready": {"type": "boolean"}, "summary": {"type": "string"}, "prompt": {"type": "string"},
        "camera": {"type": ["string", "null"]}, "inputs": {"type": "array", "items": {"type": "string"}},
    },
}
REVIEW_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["results"],
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False, "required": ["index", "pass", "reason"],
                "properties": {"index": {"type": "integer"}, "pass": {"type": "boolean"}, "reason": {"type": "string"}},
            },
        },
    },
}

# 只约束结构；category / repeat / 机位与对象 ID 的取值由服务端过滤。
ASSETS_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["assets"],
    "properties": {
        "assets": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False, "required": ["name", "category", "description", "repeat", "appearsIn", "attachTo"],
                "properties": {
                    "name": {"type": "string"}, "category": {"type": "string"}, "description": {"type": "string"}, "repeat": {"type": "string"},
                    "appearsIn": {
                        "type": "array",
                        "items": {"type": "object", "additionalProperties": False, "required": ["camera", "note"], "properties": {"camera": {"type": "string"}, "note": {"type": "string"}}},
                    },
                    "attachTo": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
}


def load_skill(kind):
    with open(os.path.join(SKILL_DIR, f"{kind}.md"), encoding="utf-8") as handle:
        return handle.read()


def skill_section(text, title):
    match = re.search(rf"^## {re.escape(title)}[ \t]*$(.*?)(?=^## |\Z)", text, re.M | re.S)
    if match is None:
        return ""
    return match.group(1).strip()


def _image_lines(images, word):
    if not images:
        return "（无）"
    return "\n".join(f"{word} {number}: {item['path']} — {item['label']}" for number, item in enumerate(images, 1))


def discuss_prompt(kind, skill_text, scene_summary, brief_text, image_list, discussion, available_inputs):
    """image_list / available_inputs：[{path, label}]；image_list 与附图顺序一致。"""
    rules = [
        f"你是场景美术流程中「{KIND_NAMES[kind]}」看板的 agent。严格按下面「技能」的要求与用户讨论，目标是写出生图用的生成简报。",
        "每轮最多问两个问题；用户已经回答过的、场景数据里已有的不要再问。",
        "reply 用中文，是你这一轮对用户说的话（提问、确认或说明）。",
        "summary 用一句中文概括当前的生成简报；prompt 用英文，写给生图模型。信息还不够时写出当前草稿。",
        "只有技能「讨论」一节要求弄清的事项都已确定时，ready 才设为 true。",
        f"inputs 只能从「可选输入」列出的路径中选，原样填写，最多 {MAX_INPUTS} 张；不需要时给空数组。",
        "camera 必须是「场景」中列出的机位 id，或 null。",
        "附图按「附图清单」的顺序附在本消息中。",
        "附图清单里标为「用户淘汰」的是用户在最近一轮不要的候选，标签写着理由；修改简报时避开这些问题。提到这些图时写文件名，不要用图号。",
    ]
    inputs = "\n".join(f"- {item['path']} — {item['label']}" for item in available_inputs) or "（无）"
    names = {"user": "用户", "agent": "agent"}
    history = "\n".join(f"{names.get(message['role'], message['role'])}：{message['text']}" for message in discussion) or "（无）"
    sections = [
        "\n".join(rules),
        f"## 技能\n\n{skill_text.strip()}",
        f"## 场景\n\n```json\n{json.dumps(scene_summary, ensure_ascii=False, indent=2)}\n```",
        f"## 简报文字\n\n{brief_text.strip() or '（空）'}",
        f"## 附图清单\n\n{_image_lines(image_list, '图')}",
        f"## 可选输入\n\n{inputs}",
        f"## 讨论记录\n\n{history}",
    ]
    return "\n\n".join(sections) + "\n"


def generate_prompt(skill_text, proposal_prompt, image_list):
    sections = [
        "Use your image generation tool to create ONE image.",
        f"Constraints (must follow):\n{skill_section(skill_text, '生成约束')}",
        f"Prompt: {proposal_prompt}",
        f"Attached images (in order):\n{_image_lines(image_list, 'Image')}",
        "Save the generated image as candidate.png in the current working directory (convert to PNG if needed). Reply with only the absolute path of the saved file.",
    ]
    return "\n\n".join(sections) + "\n"


def review_prompt(skill_text, summary, count):
    sections = [
        f"本消息按顺序附了 {count} 张候选图（图 1 到图 {count}），本轮生成简报：{summary or '（无）'}",
        "逐张对照下面的「生成约束」与「自检」检查。只有明显违反时 pass 才为 false；reason 用简短中文写明原因，通过时写空字符串。results 中每张图一项，index 为图号。",
        f"## 生成约束\n\n{skill_section(skill_text, '生成约束')}",
        f"## 自检\n\n{skill_section(skill_text, '自检')}",
    ]
    return "\n\n".join(sections) + "\n"


def assets_prompt(skill_text, scene_summary, existing, image_list):
    """existing：[{id, name, category, status, description}]；image_list 与附图顺序一致（每个机位先灰模、后 paintover）。"""
    rules = [
        "你是场景落地前的资产分析 agent。严格按下面「技能」的要求，找出灰模里没有、还原 paintover 必须另外制作的资产。",
        "category 只能取 prop / kit / scatter / decal / material / vfx / lighting；repeat 只能取 single / few / many。",
        "appearsIn.camera 与 attachTo 只能用「场景」里列出的 ID。",
        "附图按「附图清单」的顺序附在本消息中。",
    ]
    sections = [
        "\n".join(rules),
        f"## 技能\n\n{skill_text.strip()}",
        f"## 场景\n\n```json\n{json.dumps(scene_summary, ensure_ascii=False, indent=2)}\n```",
        f"## 现有资产\n\n```json\n{json.dumps(existing, ensure_ascii=False, indent=2)}\n```",
        f"## 附图清单\n\n{_image_lines(image_list, '图')}",
    ]
    return "\n\n".join(sections) + "\n"
