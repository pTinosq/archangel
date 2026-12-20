set dotenv-load

bridge := "apps/bridge"
bridge_windows := "apps/bridge-windows"
relay := "apps/relay"
agent := "apps/agent"
panel := "apps/panel"
port := "8080"
service := "tech.arrakis.archangel.bridge/.BridgeService"

default:
    @just --list

# Chat with Archangel in the terminal
agent:
    cd {{agent}} && uv run python -m agent

# The control panel on http://localhost:5173; needs `just agent` running
panel:
    cd {{panel}} && npm install --silent && npm run dev

# Run the relay locally, reloading on change
relay:
    cd {{relay}} && uv run uvicorn relay.app:create_app --factory --reload --host 0.0.0.0 --port {{port}}

# Build and install the debug app on the connected phone, then switch it on
bridge-install: && bridge-enable
    cd {{bridge}} && ./gradlew installDebug

# Switch the accessibility service on. Replaces any other enabled services.
[script]
bridge-enable:
    # Right after an install Android may drop the setting, so check it stuck.
    for _ in 1 2 3 4 5; do
        adb shell settings put secure enabled_accessibility_services {{service}}
        adb shell settings put secure accessibility_enabled 1
        sleep 1
        [ "$(adb shell settings get secure enabled_accessibility_services)" = "{{service}}" ] && exit 0
    done
    echo "Could not enable the accessibility service" >&2
    exit 1

# Point the phone's localhost at this machine over USB
reverse:
    adb reverse tcp:{{port}} tcp:{{port}}

# Expose the local relay publicly; set the app's URL to wss://<host>/ws/device
tunnel:
    ngrok http {{port}}

# Send a command to the phone, e.g. just send '{"type":"tap","x":540,"y":1200}'
send command device=env("ARCHANGEL_DEVICE", ""):
    @d="{{device}}"; curl -s -X POST localhost:{{port}}/devices/${d:-$(just _device android)}/commands \
        -H "Authorization: Bearer $ARCHANGEL_TOKEN" -H "Content-Type: application/json" -d '{{command}}'; echo

# Save the phone's screen to screenshot.jpg
screenshot device=env("ARCHANGEL_DEVICE", ""):
    @d="{{device}}"; curl -sf -o screenshot.jpg localhost:{{port}}/devices/${d:-$(just _device android)}/screenshot.jpg \
        -H "Authorization: Bearer $ARCHANGEL_TOKEN" && echo "screenshot.jpg"

# Send a command to the PC, e.g. just pc-send '{"type":"key","key":"win"}'
pc-send command:
    @just send '{{command}}' $(just _device windows)

# Save the PC's screen to screenshot.jpg
pc-screenshot:
    @just screenshot $(just _device windows)

# The connected device of a platform (android, windows), when there's only one
[private]
_device platform:
    @curl -sf localhost:{{port}}/devices -H "Authorization: Bearer $ARCHANGEL_TOKEN" | python3 -c \
        'import json, sys; p = [d for d in json.load(sys.stdin) if d.get("platform", "android") == sys.argv[1]]; print(p[0]["device"]) if len(p) == 1 else sys.exit(f"{len(p)} {sys.argv[1]} devices connected; name one")' {{platform}}

# What OpenRouter says about the research key now: label, limit, remaining, reset, usage
research-key:
    cd {{agent}} && uv run python -m agent.research

# Which writing style an audience gets, and its text: `just style owner sms`, `just style Sam discord`; none lists them
style *audience:
    cd {{agent}} && uv run python -m agent.styles {{audience}}

# The context twin on a real model, in a terminal: `just twin alex` starts from that graph (apps/agent/evals/twin)
twin *graph:
    cd {{agent}} && uv run python -m evals.twin.sandbox {{graph}}

# The twin's evals on a real model (costs a little): `just twin-eval [name filter] [--runs N] [--judge model]`
twin-eval *args:
    cd {{agent}} && uv run python -m evals.twin.run {{args}}

# The thread router's evals on a real model (costs a little): `just threads-eval [name filter] [--runs N]`
threads-eval *args:
    cd {{agent}} && uv run python -m evals.threads.run {{args}}

# The conversation's evals on the chat model (costs a little): `just chat-eval [name filter] [--runs N] [--judge model]`
chat-eval *args:
    cd {{agent}} && uv run python -m evals.conversation.run {{args}}

# The writing styles' evals on a real model (costs a little): `just styles-eval [name filter] [--runs N] [--judge model]`
styles-eval *args:
    cd {{agent}} && uv run python -m evals.styles.run {{args}}

test:
    cd {{agent}} && uv run pytest -q
    cd {{relay}} && uv run pytest -q
    cd {{panel}} && npm install --silent && npx tsc --noEmit
    cd {{bridge}} && ./gradlew testDebugUnitTest -q
    cd {{bridge_windows}} && uv run pytest -q

# The Windows bridge's tests that run anywhere (CI runs the rest on a real Windows desktop)
bridge-windows-test:
    cd {{bridge_windows}} && uv run pytest -q

# Follow the bridge's logs on the phone
logs:
    adb logcat -s Archangel
