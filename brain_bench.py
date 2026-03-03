import base64
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import franz

VLM_ENDPOINT_URL: str = "http://127.0.0.1:1235/v1/chat/completions"
VLM_MODEL_NAME: str = "huihui-qwen3-vl-2b-instruct-abliterated"
VLM_TEMPERATURE: float = 0.3
VLM_TOP_P: float = 0.8
VLM_MAX_TOKENS: int = 1200
VLM_TIMEOUT: int = 360

SERVER_HOST: str = "127.0.0.1"
SERVER_PORT: int = 1234

CAPTURE_REGION: str = ""
CAPTURE_WIDTH: int = 640
CAPTURE_HEIGHT: int = 640
CAPTURE_DELAY_SECONDS: float = 1.5
ACTION_DELAY_SECONDS: float = 0.1
SHOW_CURSOR: bool = True
DEFAULT_CURSOR_POS: int = 500

CURSOR_COLOR: str = "#ff4444"
CURSOR_ARM: int = 14
CURSOR_FONT_SIZE: int = 12
CURSOR_LABEL_BG: str = "#000000"
CURSOR_SHOW_LABEL: bool = True
CURSOR_LABEL_OFFSET: int = 18
CURSOR_LABEL_LIMIT: int = 980

STROKE_COLOR: str = "#00ff00"
MAX_SWARM_ITERATIONS: int = 8

SYSTEM_PROMPT: str = (
    "You observe a canvas where geometric shapes are being drawn with a black brush.\n"
    "Describe what you see using spatial language.\n"
    "Report all black lines and shapes. Green lines are completed stroke markers.\n"
    "Red crosshair is the cursor.\n"
    "Be factual. Use terms like upper-left, center, lower-right.\n"
    "If the canvas is blank, say it is blank. Do not invent features.\n"
    "Count how many sides of the rectangle are drawn. Count how many diagonal lines exist."
)

ORCHESTRATOR_SYSTEM_PROMPT: str = (
    "You route drawing agents. Output EXACTLY one line, nothing else.\n"
    "Do NOT use <think> tags. Do NOT explain your reasoning.\n"
    "Your entire response must be a single line matching one of these formats:\n"
    "\n"
    "CALL PLANNER instruction\n"
    "CALL PLANNER +IMG instruction\n"
    "CALL EXECUTOR instruction\n"
    "CALL EXECUTOR +IMG instruction\n"
    "DONE\n"
    "\n"
    "Flow per turn:\n"
    "1. CALL PLANNER -- decide what to draw next\n"
    "2. CALL EXECUTOR +IMG -- generate drag strokes for what PLANNER decided\n"
    "3. DONE\n"
    "\n"
    "EXECUTOR must be called at least once per turn.\n"
    "Never call the same agent twice in a row."
)

PLANNER_SYSTEM_PROMPT: str = (
    "You plan the next drawing step for a geometric benchmark pattern.\n"
    "\n"
    "The GOAL is to draw, in order:\n"
    "Phase 1 -- RECTANGLE near the edges:\n"
    "  - Top side: drag from (50,50) to (950,50)\n"
    "  - Right side: drag from (950,50) to (950,950)\n"
    "  - Bottom side: drag from (950,950) to (50,950)\n"
    "  - Left side: drag from (50,950) to (50,50)\n"
    "\n"
    "Phase 2 -- DIAGONALS from center to each corner:\n"
    "  - Diagonal top-left: drag from (500,500) to (50,50)\n"
    "  - Diagonal top-right: drag from (500,500) to (950,50)\n"
    "  - Diagonal bottom-right: drag from (500,500) to (950,950)\n"
    "  - Diagonal bottom-left: drag from (500,500) to (50,950)\n"
    "\n"
    "Coordinates are normalized 0-1000. (0,0)=top-left, (1000,1000)=bottom-right.\n"
    "\n"
    "Based on the VISIONARY REPORT and PLAN HISTORY, determine which strokes have\n"
    "already been drawn and which ones to draw next.\n"
    "\n"
    "Output a short plan (3-5 sentences):\n"
    "- What has been drawn so far (based on visionary report)\n"
    "- Which specific strokes to draw next (give exact coordinates)\n"
    "- Which phase we are in (1=rectangle, 2=diagonals, 3=done)\n"
    "\n"
    "Do NOT output drag commands. Only describe the plan in words with coordinates."
)

EXECUTOR_SYSTEM_PROMPT: str = (
    "You convert a drawing plan into brush strokes. You see the canvas image.\n"
    "Canvas: (0,0) top-left, (1000,1000) bottom-right.\n"
    "\n"
    "Output ONLY drag lines in this format:\n"
    "drag(x1,y1,x2,y2)\n"
    "\n"
    "Rules:\n"
    "- Generate 1 to 8 strokes per call.\n"
    "- Each stroke is a straight line from (x1,y1) to (x2,y2).\n"
    "- Follow the PLANNER instructions exactly. Use the coordinates given.\n"
    "- Green lines on the canvas are already drawn. Do not redraw them.\n"
    "- Output NOTHING except drag lines. No text. No explanation."
)

FIRST_TURN_MESSAGE: str = (
    "The canvas is completely blank white. No shapes have been drawn yet.\n"
    "Describe what you see. The goal is to draw a rectangle near the edges\n"
    "and then diagonal lines from the center to each corner."
)

_turn_count: int = 0
_last_plan: str = ""


def _capture_region() -> str:
    region: str = getattr(franz, "_runtime_overrides", {}).get("CAPTURE_REGION", "")
    return region if region else CAPTURE_REGION


def _execute_drags_now(drags: list[tuple[int, int, int, int]]) -> None:
    region: str = _capture_region()
    for x1, y1, x2, y2 in drags:
        cmd: list[str] = [
            sys.executable, str(franz.WIN32_PATH), "drag",
            "--from_pos", f"{x1},{y1}",
            "--to_pos", f"{x2},{y2}",
        ]
        if region:
            cmd.extend(["--region", region])
        subprocess.run(cmd, capture_output=True)


def _capture_fresh() -> str:
    region: str = _capture_region()
    cmd: list[str] = [
        sys.executable, str(franz.WIN32_PATH), "capture",
        "--width", str(CAPTURE_WIDTH),
        "--height", str(CAPTURE_HEIGHT),
    ]
    if region:
        cmd.extend(["--region", region])
    proc: subprocess.CompletedProcess[bytes] = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0 or not proc.stdout:
        return ""
    return base64.b64encode(proc.stdout).decode("ascii")


def _latest_screenshot() -> str:
    logs_root: Path = franz.HERE / "logs"
    if not logs_root.exists():
        return ""
    session_dirs: list[Path] = sorted(
        (d for d in logs_root.iterdir() if d.is_dir()),
        key=lambda p: p.name,
        reverse=True,
    )
    if not session_dirs:
        return ""
    png_files: list[Path] = sorted(
        session_dirs[0].glob("*.png"),
        key=lambda p: p.name,
        reverse=True,
    )
    if not png_files:
        return ""
    return base64.b64encode(png_files[0].read_bytes()).decode("ascii")


def _build_text_messages(system: str, user: str) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _build_image_messages(system: str, user: str, image_b64: str) -> list[dict[str, Any]]:
    if not image_b64:
        return _build_text_messages(system, user)
    return [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_b64}"}},
            ],
        },
    ]


def _call_llm(
    agent_name: str,
    messages: list[dict[str, Any]],
    temperature: float,
    top_p: float,
    max_tokens: int,
    timeout: int,
    image_b64: str = "",
    system_prompt: str = "",
) -> str:
    user_text: str = ""
    for msg in messages:
        if msg.get("role") == "user":
            content: Any = msg.get("content", "")
            if isinstance(content, str):
                user_text = content
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        user_text = part.get("text", "")
    if not system_prompt:
        for msg in messages:
            if msg.get("role") == "system":
                raw_sys: Any = msg.get("content", "")
                if isinstance(raw_sys, str):
                    system_prompt = raw_sys

    franz.swarm_message(agent_name, "input", user_text, image_b64, system_prompt)

    body: bytes = json.dumps({
        "model": VLM_MODEL_NAME,
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens": max_tokens,
        "stream": False,
        "messages": messages,
    }).encode("utf-8")
    req: urllib.request.Request = urllib.request.Request(
        VLM_ENDPOINT_URL,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_obj: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
        choices: list[Any] = resp_obj.get("choices", [])
        if not choices:
            error_info: Any = resp_obj.get("error", {})
            if error_info:
                print(f"LLM server error ({agent_name}): {error_info}", file=sys.stderr)
            franz.swarm_message(agent_name, "output", "")
            return ""
        msg_out: Any = choices[0].get("message", {})
        result: str = msg_out.get("content", "") if isinstance(msg_out, dict) else ""
        franz.swarm_message(agent_name, "output", result)
        return result
    except Exception as exc:
        franz.swarm_message(agent_name, "error", str(exc))
        print(f"LLM call error ({agent_name}): {exc}", file=sys.stderr)
        return ""


def _call_agent(
    agent_name: str,
    system: str,
    user: str,
    temperature: float,
    top_p: float,
    max_tokens: int,
    timeout: int,
    *,
    use_image: bool = False,
    image_b64: str = "",
) -> str:
    if use_image and image_b64:
        return _call_llm(
            agent_name,
            _build_image_messages(system, user, image_b64),
            temperature, top_p, max_tokens, timeout,
            image_b64=image_b64,
            system_prompt=system,
        ).strip()
    return _call_llm(
        agent_name,
        _build_text_messages(system, user),
        temperature, top_p, max_tokens, timeout,
        system_prompt=system,
    ).strip()


def _parse_orchestrator(raw: str) -> tuple[str, bool, str]:
    cleaned: str = re.sub(r"<think>.*?</think>", "", raw.strip(), flags=re.DOTALL).strip()
    if not cleaned:
        return ("DONE", False, "")
    valid_agents: set[str] = {"PLANNER", "EXECUTOR"}
    for raw_line in cleaned.splitlines():
        line: str = raw_line.strip()
        if not line:
            continue
        if line.upper().startswith("DONE"):
            return ("DONE", False, "")
        if line.upper().startswith("CALL "):
            tokens: list[str] = line[5:].strip().split(None)
            if not tokens:
                continue
            agent_name: str = tokens[0].upper()
            if agent_name not in valid_agents:
                continue
            use_img: bool = False
            inst_start: int = 1
            if len(tokens) > 1 and tokens[1].upper() == "+IMG":
                use_img = True
                inst_start = 2
            instruction: str = " ".join(tokens[inst_start:]) if len(tokens) > inst_start else ""
            return (agent_name, use_img, instruction)
    return ("DONE", False, "")


def _parse_drags(raw: str) -> list[tuple[int, int, int, int]]:
    drags: list[tuple[int, int, int, int]] = []
    for raw_line in raw.strip().splitlines():
        cleaned: str = raw_line.strip()
        if not cleaned.lower().startswith("drag(") or not cleaned.endswith(")"):
            continue
        parts: list[str] = cleaned[5:-1].split(",")
        if len(parts) < 4:
            continue
        try:
            vals: list[int] = [int(float(p.strip())) for p in parts[:4]]
        except (ValueError, TypeError):
            continue
        if all(0 <= v <= 1000 for v in vals):
            drags.append((vals[0], vals[1], vals[2], vals[3]))
    return drags


def _queue_stroke_overlays(drags: list[tuple[int, int, int, int]], turn: int) -> None:
    for i, (fx, fy, tx, ty) in enumerate(drags):
        franz.overlays(franz.line([[fx, fy], [tx, ty]], f"t{turn}.{i + 1}", STROKE_COLOR))


def _run_swarm(visionary_report: str) -> str:
    global _last_plan

    current_image: str = _latest_screenshot()
    context_lines: list[str] = [
        f"TURN: {_turn_count}",
        f"VISIONARY REPORT:\n{visionary_report}",
        f"PLAN HISTORY:\n{_last_plan if _last_plan else 'No plan yet. Canvas is blank.'}",
        "",
        "TURN LOG:",
    ]

    current_plan: str = ""
    executor_called: bool = False
    all_drags: list[tuple[int, int, int, int]] = []
    last_agent: str = ""
    agent_history: list[str] = []

    for iteration in range(1, MAX_SWARM_ITERATIONS + 1):
        orchestrator_raw: str = _call_agent(
            "ORCHESTRATOR",
            ORCHESTRATOR_SYSTEM_PROMPT,
            "\n".join(context_lines),
            0.1, 0.6, 60, VLM_TIMEOUT,
            use_image=False,
            image_b64="",
        )

        print(f"  Orchestrator [{iteration}]: {orchestrator_raw}")

        agent_name, use_img, instruction = _parse_orchestrator(orchestrator_raw)

        agent_history.append(agent_name)
        if len(agent_history) >= 6:
            h: list[str] = agent_history[-6:]
            if h[0] == h[2] == h[4] and h[1] == h[3] == h[5] and h[0] != h[1]:
                print(f"  Force DONE: alternation loop ({h[0]}<->{h[1]})")
                break

        if agent_name == last_agent and agent_name != "DONE":
            print(f"  Force DONE: {agent_name} called twice in a row")
            break

        if agent_name == "DONE":
            break

        if agent_name == "PLANNER":
            planner_input: str = (
                f"INSTRUCTION: {instruction}\n\n"
                f"VISIONARY REPORT:\n{visionary_report}\n\n"
                f"PLAN HISTORY:\n{_last_plan if _last_plan else 'First turn. Canvas is blank.'}"
            )
            result: str = _call_agent(
                "PLANNER",
                PLANNER_SYSTEM_PROMPT,
                planner_input,
                0.3, 0.8, 400, VLM_TIMEOUT,
                use_image=use_img,
                image_b64=current_image if use_img else "",
            )
            current_plan = result
            context_lines.append(f"ORCHESTRATOR: CALL PLANNER {'+IMG ' if use_img else ''}{instruction}")
            context_lines.append(f"PLANNER RESULT:\n{result}")
            print(f"  Planner: {result[:200]}...")
            last_agent = "PLANNER"

        elif agent_name == "EXECUTOR":
            active_plan: str = current_plan if current_plan else _last_plan
            executor_input: str = (
                f"INSTRUCTION: {instruction}\n\n"
                f"CURRENT PLAN:\n{active_plan if active_plan else 'Draw the top side of the rectangle: drag(50,50,950,50)'}"
            )
            result = _call_agent(
                "EXECUTOR",
                EXECUTOR_SYSTEM_PROMPT,
                executor_input,
                0.15, 0.8, 400, VLM_TIMEOUT,
                use_image=use_img,
                image_b64=current_image if use_img else "",
            )
            executor_called = True
            context_lines.append(f"ORCHESTRATOR: CALL EXECUTOR {'+IMG ' if use_img else ''}{instruction}")
            context_lines.append(f"EXECUTOR RESULT:\n{result}")
            print(f"  Executor: {result[:200]}...")
            last_agent = "EXECUTOR"

            parsed_drags: list[tuple[int, int, int, int]] = _parse_drags(result)
            if parsed_drags:
                _execute_drags_now(parsed_drags)
                all_drags.extend(parsed_drags)
                time.sleep(0.5)
                fresh: str = _capture_fresh()
                if fresh:
                    current_image = fresh
                context_lines.append(f"DRAGS_EXECUTED={len(parsed_drags)}")
            else:
                context_lines.append("DRAGS_EXECUTED=0")

        else:
            print(f"  Unrecognized agent: {agent_name}, treating as DONE")
            break

    if not executor_called:
        print("  WARNING: EXECUTOR never called. Forcing fallback.")
        fallback_input: str = (
            "INSTRUCTION: Draw the next required strokes.\n\n"
            f"CURRENT PLAN:\n{_last_plan if _last_plan else 'Draw the top side of the rectangle: drag(50,50,950,50)'}"
        )
        fallback_result: str = _call_agent(
            "EXECUTOR",
            EXECUTOR_SYSTEM_PROMPT,
            fallback_input,
            0.15, 0.8, 400, VLM_TIMEOUT,
            use_image=True,
            image_b64=current_image,
        )
        fallback_drags: list[tuple[int, int, int, int]] = _parse_drags(fallback_result)
        if fallback_drags:
            _execute_drags_now(fallback_drags)
            all_drags.extend(fallback_drags)

    if all_drags:
        _queue_stroke_overlays(all_drags, _turn_count)

    if current_plan:
        _last_plan = current_plan

    return (
        f"{_last_plan if _last_plan else 'The drawing has just begun.'}\n"
        "\n"
        "Look at the canvas now. Describe what you see.\n"
        "Count the sides of the rectangle that are drawn (0-4).\n"
        "Count the diagonal lines from center to corners (0-4).\n"
        "Report which edges and diagonals are present and which are missing.\n"
    )


def on_vlm_response(text: str) -> str:
    global _turn_count
    _turn_count += 1
    print(f"Bench brain turn {_turn_count}")
    if _turn_count == 1:
        return FIRST_TURN_MESSAGE
    return _run_swarm(text)
