"""
Test which free OpenRouter models are currently responding,
and verify the xAI key too.
"""
import os
import sys
import json
import time
import urllib.request
import urllib.error

# ── Load .env ──────────────────────────────────────────────────────────────
env_path = os.path.join(os.path.dirname(__file__), '..', '.env')
with open(env_path) as f:
    for raw in f:
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

OR_KEY  = os.environ.get('OPENROUTER_API_KEY', '')
XAI_KEY = os.environ.get('XAI_API_KEY', '')

print(f"OpenRouter key: {'SET (' + OR_KEY[:18] + '...)' if OR_KEY else 'NOT SET'}")
print(f"xAI key:        {'SET (' + XAI_KEY[:18] + '...)' if XAI_KEY else 'NOT SET'}")
print()

# ── Helper ─────────────────────────────────────────────────────────────────
def chat(url, headers, model, prompt, timeout=25):
    payload = json.dumps({
        'model': model,
        'messages': [{'role': 'user', 'content': prompt}],
        'max_tokens': 20,
    }).encode()
    req = urllib.request.Request(url, data=payload, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    return data['choices'][0]['message']['content'].strip()

# ── Test OpenRouter free models ────────────────────────────────────────────
if OR_KEY:
    print("=== Testing OpenRouter free models ===")
    or_headers = {
        'Authorization': f'Bearer {OR_KEY}',
        'Content-Type': 'application/json',
        'HTTP-Referer': 'https://unihack.local',
        'X-Title': 'UniHack SKU Enrichment',
    }
    candidates = [
        'stealth/ox-alpha',
        'nvidia/nemotron-3.5-lightning:free',
        'nvidia/nemotron-3-ultra-550b-a55b:free',
        'nvidia/nemotron-3-super-120b-a12b:free',
        'nvidia/nemotron-3-nano-30b-a3b:free',
        'google/gemma-4-31b-it:free',
        'openrouter/free',
        'dots-studio/dots-3-note-preview:free',
        'z-ai/glm-5.2:free',
    ]
    best_or = None
    for model in candidates:
        try:
            reply = chat('https://openrouter.ai/api/v1/chat/completions',
                         or_headers, model, 'Reply with just: OK')
            print(f"  ✓ WORKING  {model}  →  \"{reply[:40]}\"")
            if best_or is None:
                best_or = model
        except urllib.error.HTTPError as e:
            body = e.read().decode()[:100]
            print(f"  ✗ {e.code}      {model}  —  {body}")
        except Exception as e:
            print(f"  ✗ ERROR    {model}  —  {e}")
        time.sleep(0.4)

    print()
    if best_or:
        print(f">>> Best OpenRouter model: {best_or}")
    else:
        print(">>> No OpenRouter free model responded.")
else:
    print("Skipping OpenRouter (no key)")

print()

# ── Test xAI ───────────────────────────────────────────────────────────────
if XAI_KEY:
    print("=== Testing xAI (Grok) ===")
    xai_headers = {
        'Authorization': f'Bearer {XAI_KEY}',
        'Content-Type': 'application/json',
    }
    for model in ['grok-3-mini', 'grok-3-mini-fast', 'grok-2-1212']:
        try:
            reply = chat('https://api.x.ai/v1/chat/completions',
                         xai_headers, model, 'Reply with just: OK')
            print(f"  ✓ WORKING  {model}  →  \"{reply[:40]}\"")
            break
        except urllib.error.HTTPError as e:
            body = e.read().decode()[:100]
            print(f"  ✗ {e.code}      {model}  —  {body}")
        except Exception as e:
            print(f"  ✗ ERROR    {model}  —  {e}")
else:
    print("Skipping xAI (no key)")

print()
print("Done.")
