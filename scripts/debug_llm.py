"""Debug: print the raw LLM response for 49-94-0013."""
import os, sys, json, urllib.request
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

with open(os.path.join(os.path.dirname(__file__), '..', '.env')) as f:
    for raw in f:
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

API_KEY = os.environ['OPENROUTER_API_KEY']
MODEL   = os.environ.get('LLM_MODEL', 'nvidia/nemotron-3-ultra-550b-a55b:free')

with open(os.path.join(os.path.dirname(__file__), '..',
          'sample_data', 'curated_sources', '49-94-0013_source.txt')) as f:
    full_text = f.read()

# Same smart windowing logic as enrich.py
spec_signals = [
    "Diameter", "Thickness", "Arbor", "RPM", "Amperage", "Voltage",
    "Wattage", "Lumens", "lm", "Color Temperature", "Pack Quantity",
    "Series", "Type :", "Material", "Size :", "Weight", "Dimensions",
    "Options :", "Specs", "Specifications",
]
best_pos = 0
best_score = -1
step = 200
for start in range(0, len(full_text) - 2000, step):
    window = full_text[start:start + 2000]
    score = sum(window.count(sig) for sig in spec_signals)
    if score > best_score:
        best_score = score
        best_pos = start

spec_window = full_text[max(0, best_pos - 200): best_pos + 2800]
text_window = full_text[:500] + "\n...\n" + spec_window
text_window = text_window[:4500]
print(f"Best spec window at pos {best_pos} (score={best_score})")
print(f"Text window length: {len(text_window)}")
print(f"Spec section preview:\n{spec_window[:600]}")
print()

SYSTEM_PROMPT = (
    "Extract ALL product specifications from the manufacturer page text below. "
    "Return ONLY a JSON object where each key is an attribute name and each value is "
    "an object with 'value' (the extracted value as a string) and 'evidence' (an exact "
    "verbatim substring from the source text that supports this value). "
    "Example: {\"Diameter\": {\"value\": \"5 in\", \"evidence\": \"Diameter : 5\\\"\"}}. "
    "RULES: Only extract attributes explicitly stated. Never guess. "
    "Extract ALL measurable specs you can find."
)

payload = json.dumps({
    "model": MODEL,
    "messages": [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user",   "content": text_window},
    ],
    "max_tokens": 800,
    "response_format": {"type": "json_object"},
}).encode()

req = urllib.request.Request(
    'https://openrouter.ai/api/v1/chat/completions',
    data=payload,
    headers={
        'Authorization': f'Bearer {API_KEY}',
        'Content-Type': 'application/json',
        'HTTP-Referer': 'https://unihack.local',
        'X-Title': 'UniHack SKU Enrichment',
    }
)

print("Calling LLM...")
with urllib.request.urlopen(req, timeout=30) as resp:
    data = json.loads(resp.read())

raw_content = data['choices'][0]['message']['content']
print(f"\nRaw LLM response:\n{raw_content}\n")

# Try to parse it
import re
content = raw_content.strip()
if content.startswith("```"):
    content = re.sub(r'^```(?:json)?\s*', '', content)
    content = re.sub(r'\s*```$', '', content)

try:
    parsed = json.loads(content)
    print(f"Parsed {len(parsed)} attributes:")
    for k, v in parsed.items():
        print(f"  {k}: {v}")
except json.JSONDecodeError as e:
    print(f"JSON parse error: {e}")
