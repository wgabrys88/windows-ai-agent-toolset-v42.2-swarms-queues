# Franz-AI Technical Reference

## Purpose

Franz-AI is a Windows 11 desktop automation loop that observes a screen region,
reasons about it through a vision-language model (VLM), and executes
mouse/keyboard actions via Win32 subprocess calls. The canonical use case is
driving MS Paint with drag strokes. The architecture is application-agnostic.

## Files

| File | Role |
|------|------|
| `franz.py` | Bootstrap, module loader, queue infrastructure, action/overlay primitives, config resolution. Registers itself as `import franz`. |
| `router.py` | Engine loop (single daemon thread), ThreadingHTTPServer for panel, SSE event bus, VLM client, screenshot/annotation orchestration, action execution, session logging. |
| `win32.py` | Stateless CLI tool invoked as subprocess. Commands: `capture`, `cursor_pos`, `click`, `drag`, `select_region`, etc. Maps normalized 0-1000 coordinates to screen pixels via `--region`. |
| `panel.html` | Browser-based overlay renderer and live monitoring UI. Connects via SSE for real-time updates, renders overlays onto screenshots, posts composited images back. Falls back to polling if SSE disconnects. |
| `brain_bench.py` | Benchmark brain. Draws a rectangle near edges then diagonals from center to corners. All coordinates are known (50,950 edges, 500,500 center). |

## How to Run

1. Start LM Studio with a Qwen3-VL model on `http://127.0.0.1:1235`
2. Open MS Paint, select black brush, ensure blank white canvas
3. Run: `python franz.py`
4. Select `brain_bench.py` when prompted
5. Drag to select the Paint canvas region (or right-click for full screen)
6. Open `http://127.0.0.1:1234` in Chrome
7. The system begins: capturing, calling VLM, running swarm, executing drags

## Threading Model

Two threads at runtime:

1. **Main thread**: `ThreadingHTTPServer.serve_forever()` handling panel HTTP
   requests and SSE connections (each SSE connection gets its own thread).
2. **Engine thread** (daemon): `router.engine_loop()` running the turn loop.

All LLM calls execute sequentially on the engine thread. No parallel LLM
requests. The panel communicates via `queue.Queue` objects, `threading.Event`
signals, and the SSE event bus.

## Turn Lifecycle

```
ENGINE THREAD                           PANEL (browser via SSE)
     |                                       |
     |  1. Capture screenshot                |
     |     subprocess: win32.py capture      |
     |     -> raw_b64                        |
     |                                       |
     |  2. Push raw_b64 + overlays to STATE  |
     |     Publish SSE: frame_ready     ---->|
     |     Block on annotated_ready          |
     |                                       |
     |                  GET /frame -> raw + overlays
     |                  Render on canvas
     |                  POST /annotated -> composited b64
     |                                       |
     |  3. Receive annotated_b64        <----|
     |     Save to logs/session/ts.png       |
     |                                       |
     |  4. Build VLM payload:                |
     |     system + user(text + image)       |
     |     POST to VLM endpoint (blocking)   |
     |                                       |
     |  5. VLM response text                 |
     |     -> brain.on_vlm_response(text)    |
     |     Brain runs swarm:                 |
     |       Orchestrator -> PLANNER         |
     |       Orchestrator -> EXECUTOR        |
     |       EXECUTOR drags execute mid-swarm|
     |         via win32.py drag subprocess  |
     |       Fresh screenshot captured       |
     |         via win32.py capture          |
     |       Stroke overlays queued          |
     |     Returns next user_text string     |
     |                                       |
     |  6. Drain action_queue, overlay_queue |
     |     Execute remaining queued actions  |
     |                                       |
     |  7. Capture new screenshot            |
     |     -> Go to step 2                   |
```

## Brain Interface Contract

A brain module must expose:

```python
def on_vlm_response(text: str) -> str
```

**Input**: VLM text response describing the current annotated screenshot.
**Output**: String that becomes the user text in the next VLM call. Passed
verbatim; the framework does not modify it.

**Side effects during execution**: The brain may call `franz.actions()` to queue
desktop actions, `franz.overlays()` to queue visual overlays, and
`franz.swarm_message()` to log agent communication. The brain may also call
`win32.py` directly as a subprocess for mid-swarm drag execution and screenshot
capture.

## Brain Configuration

Module-level variables read by the framework via `franz.cfg(brain, name,
default, cast)`. Resolution: `_runtime_overrides` > brain attribute > default.

Required: `VLM_ENDPOINT_URL`, `VLM_MODEL_NAME`, `VLM_TEMPERATURE`, `VLM_TOP_P`,
`VLM_MAX_TOKENS`, `VLM_TIMEOUT`, `SERVER_HOST`, `SERVER_PORT`, `CAPTURE_REGION`,
`CAPTURE_WIDTH`, `CAPTURE_HEIGHT`, `CAPTURE_DELAY_SECONDS`,
`ACTION_DELAY_SECONDS`, `SHOW_CURSOR`, `DEFAULT_CURSOR_POS`, `SYSTEM_PROMPT`.

Cursor: `CURSOR_COLOR`, `CURSOR_ARM`, `CURSOR_FONT_SIZE`, `CURSOR_LABEL_BG`,
`CURSOR_SHOW_LABEL`, `CURSOR_LABEL_OFFSET`, `CURSOR_LABEL_LIMIT`.

## Queue Infrastructure

| Queue | Producer | Consumer |
|-------|----------|----------|
| `action_queue` | Brain via `franz.actions()` | Engine loop post-brain |
| `overlay_queue` | Brain via `franz.overlays()` | Engine loop post-brain |
| `swarm_queue` | Brain + framework via `franz.swarm_message()` | Engine + HTTP via `drain_queue` |
| `_brain_annotate_request` | Brain via `franz.request_annotation()` | HTTP handler |
| `_brain_annotate_result` | Panel POST `/brain_annotated` | Brain blocking return |

## SSE Event Bus

The panel connects to `GET /events` (Server-Sent Events). Events pushed:

| Event | Trigger | Data |
|-------|---------|------|
| `state` | Every phase transition in engine loop | phase, turn, seq, error |
| `swarm` | Each new swarm message drained | agent, direction, text, ts, turn, idx |
| `frame_ready` | New screenshot ready for annotation | seq number |
| `brain_ann_ready` | Brain requests mid-swarm annotation | seq number |
| `annotation_done` | Panel completed main annotation | seq number |
| `brain_ann_done` | Panel completed brain annotation | seq number |

Max 3 SSE subscribers. Oldest evicted if exceeded. Keepalive every 25s. Panel
falls back to 2s polling if SSE disconnects.

## Coordinate System

All coordinates are normalized integers [0, 1000]. (0,0) = top-left,
(1000,1000) = bottom-right. `win32.py` maps to screen pixels using the capture
region. `franz._clamp()` enforces bounds.

## VLM Payload Schema

```json
{
  "model": "string",
  "temperature": 0.3,
  "top_p": 0.8,
  "max_tokens": 1200,
  "stream": false,
  "messages": [
    {"role": "system", "content": "string"},
    {"role": "user", "content": [
      {"type": "text", "text": "string"},
      {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}
    ]}
  ]
}
```

Content part order: text first, then image. Consistent across framework and
brain.

## Mid-Swarm Execution

The brain executes drags and captures fresh screenshots during
`on_vlm_response` by calling `win32.py` as a subprocess directly:

1. EXECUTOR agent produces `drag(x1,y1,x2,y2)` lines
2. Brain parses and calls `subprocess.run([python, win32.py, drag, ...])`
3. Brain calls `subprocess.run([python, win32.py, capture, ...])` for fresh
   screenshot
4. Subsequent agents see actual brush strokes

Actions executed mid-swarm bypass `franz.action_queue`. Stroke overlays are
still queued via `franz.overlays()` for the next framework screenshot burn.

## win32.py Command Reference

All commands accept `--region x1,y1,x2,y2` (normalized) for coordinate mapping.

| Command | Args | Output |
|---------|------|--------|
| `capture` | `--width N --height N` | PNG bytes to stdout |
| `cursor_pos` | | `x,y` normalized to stdout |
| `click` | `--pos x,y` | (none) |
| `double_click` | `--pos x,y` | (none) |
| `right_click` | `--pos x,y` | (none) |
| `type_text` | `--text "string"` | (none) |
| `press_key` | `--key name` | (none) |
| `hotkey` | `--keys "ctrl+z"` | (none) |
| `scroll_up` | `--pos x,y` | (none) |
| `scroll_down` | `--pos x,y` | (none) |
| `drag` | `--from_pos x,y --to_pos x,y` | (none) |
| `select_region` | | `x1,y1,x2,y2` to stdout, exit 0=ok 2=cancel |

Drag uses 25-step linear interpolation with 8ms delays for smooth strokes.

## Session Logging

All logs in `logs/<session_id>/turns.txt`. No truncation anywhere.

### Log Format

```
[TURN 2] [20250101_120000_000000] [INPUT]
user text sent to VLM

[TURN 2] [20250101_120005_000000] [OUTPUT]
VLM response text

[TURN 2] [20250101_120005_500000] [SWARM] (6 messages)
    >> ORCHESTRATOR [12:00:06.100]
       [SYS] You route drawing agents...
       TURN: 2
       VISIONARY REPORT:
       I see a blank white canvas.
    << ORCHESTRATOR [12:00:08.200]
       CALL EXECUTOR +IMG draw the top side
    >> EXECUTOR [+IMG] [12:00:08.300]
       [SYS] You convert a drawing plan into brush strokes...
       INSTRUCTION: draw the top side
    << EXECUTOR [12:00:15.500]
       drag(50,50,950,50)
    >> ORCHESTRATOR [12:00:15.600]
       TURN: 2
       ...context...
    << ORCHESTRATOR [12:00:17.800]
       DONE
```

### Log Symbols

| Symbol | Meaning |
|--------|---------|
| `>>` | Input to agent (user message sent to LLM) |
| `<<` | Output from agent (LLM response) |
| `!!` | Error from agent call |
| `[+IMG]` | Image was included in this message |
| `[SYS]` | System prompt lines (indented under input) |

## How to Investigate Benchmark Logs

### Expected Benchmark Behavior

brain_bench.py draws in two phases:

**Phase 1 - Rectangle (4 sides):**
- Top: `drag(50,50,950,50)`
- Right: `drag(950,50,950,950)`
- Bottom: `drag(950,950,50,950)`
- Left: `drag(50,950,50,50)`

**Phase 2 - Diagonals (4 lines):**
- Top-left: `drag(500,500,50,50)`
- Top-right: `drag(500,500,950,50)`
- Bottom-right: `drag(500,500,950,950)`
- Bottom-left: `drag(500,500,50,950)`

### What to Check in turns.txt

**1. Turn structure integrity:**
Each turn should have `[INPUT]`, `[OUTPUT]`, and `[SWARM]` sections. If
`[SWARM]` is missing, the brain returned on turn 1 (expected) or crashed.

**2. VLM perception accuracy:**
In `[OUTPUT]` sections, check whether the VLM correctly counts sides and
diagonals. Early turns should report "0 sides, 0 diagonals" or "1 side". Later
turns should show increasing counts. If the VLM reports features that don't
exist, it's hallucinating.

**3. PLANNER correctness:**
In swarm `<< PLANNER` outputs, verify the plan mentions the correct next
strokes. After the top side is drawn, PLANNER should say "draw the right side,
drag from (950,50) to (950,950)". If PLANNER keeps repeating the same
instruction despite the VLM reporting progress, the feedback loop is broken.

**4. EXECUTOR output parsing:**
In swarm `<< EXECUTOR` outputs, look for `drag(x1,y1,x2,y2)` lines. Verify
coordinates match the plan. Common failures:
- Coordinates far from expected (50,950 edges, 500,500 center)
- Missing drag lines (executor produced text instead of drag commands)
- Coordinates outside 0-1000 range (will be filtered by parser)

**5. Mid-swarm execution confirmation:**
After EXECUTOR output, look for `DRAGS_EXECUTED=N` in the context log. If N=0,
the executor's output couldn't be parsed. If N>0, drags were executed via
win32.py and a fresh screenshot was captured.

**6. Orchestrator routing:**
In swarm `<< ORCHESTRATOR` outputs, verify the pattern:
`CALL PLANNER` -> `CALL EXECUTOR +IMG` -> `DONE`. If you see:
- Immediate `DONE` without EXECUTOR: phantom DONE bug (should be fixed by
  think-tag stripping, but check for other preamble)
- Same agent twice in a row: guard triggered, logged as "Force DONE"
- Alternation loop: guard triggered after 6 iterations

**7. Coordinate verification:**
Since all target coordinates are known, you can grep for specific values:
```
grep "drag(50,50" turns.txt     # top side or top-left diagonal
grep "drag(950,50" turns.txt    # right side start
grep "drag(500,500" turns.txt   # diagonal starts
```

Expected drag coordinates with tolerance: the EXECUTOR may produce coordinates
within +/-20 of the targets. Larger deviations indicate the PLANNER gave vague
instructions or the EXECUTOR hallucinated.

**8. Turn-over-turn progress:**
Read `[OUTPUT]` sections sequentially. The VLM's description should show
monotonic progress: 0 sides -> 1 side -> 2 sides -> ... -> 4 sides -> 1
diagonal -> ... If progress stalls or regresses, either:
- Mid-swarm execution failed (check DRAGS_EXECUTED)
- VLM can't see the strokes (check screenshot PNGs in the session directory)
- EXECUTOR produced wrong coordinates

**9. Timing analysis:**
Swarm timestamps show how long each LLM call takes:
```
    >> ORCHESTRATOR [12:00:06.100]
    << ORCHESTRATOR [12:00:08.200]   # 2.1 seconds
    >> EXECUTOR [+IMG] [12:00:08.300]
    << EXECUTOR [12:00:15.500]       # 7.2 seconds (image processing)
```
Text-only orchestrator calls should be 1-5 seconds. Image calls should be
5-30 seconds depending on model and hardware.

**10. Screenshot verification:**
PNG files in `logs/<session>/` are saved after each annotation. Open them
sequentially to verify:
- Overlays (green stroke markers) appear where expected
- Cursor crosshair is visible
- Actual brush strokes on the canvas match the drag coordinates

### Common Failure Patterns

| Symptom in logs | Cause | Fix |
|----------------|-------|-----|
| Every swarm has only 1 orchestrator call then DONE | Phantom DONE from think tags or preamble | Check `<< ORCHESTRATOR` output for text before CALL/DONE |
| EXECUTOR output has no `drag()` lines | Model produced explanation instead of commands | Check EXECUTOR system prompt adherence |
| DRAGS_EXECUTED=0 despite EXECUTOR output having drags | Coordinate parsing failed | Check for unusual formatting (spaces, semicolons, capitalization) |
| VLM keeps reporting "blank canvas" despite drags executing | win32.py drag not reaching Paint window | Verify capture region covers the Paint canvas |
| Swarm runs all 8 iterations without DONE | Orchestrator never says DONE | Check if orchestrator context is coherent after 5+ iterations |
| "WARNING: EXECUTOR never called. Forcing fallback." | Orchestrator routing failure | Check orchestrator outputs for what it tried to call |

## Key Design Constraints

- Framework is stateless per turn except `previous_user_text`
- Brain maintains module-level state across turns (`_turn_count`, `_last_plan`)
- Brain's returned string is the sole channel to the next VLM context
- `on_vlm_response` blocks the engine thread; all LLM calls within are sync
- Panel must be open in Chrome for annotation rendering to work
- No pip dependencies; only Python 3.13 stdlib + ctypes Win32 calls
