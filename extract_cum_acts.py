import os, re, glob

base = "./decoded_swf"

files = glob.glob(os.path.join(base, "sex_*.swf", "scripts", "frame_2", "DoAction.as"))
files.sort()

cum_types = {"AnimAct.TYPE_CUM_PENDULUM", "AnimAct.TYPE_CUM_LINEAR", "AnimAct.TYPE_CUM_LINEAR_CUSTOMSPEED"}

results = {}

for fpath in files:
    parts = fpath.replace("\\", "/").split("/")
    swf_dir = [p for p in parts if p.endswith(".swf")][0]
    swf_name = swf_dir.replace(".swf", "")
    with open(fpath, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()

    pattern = re.compile(r"anim_manager\.AddAct\((\{.*?\})\)", re.DOTALL)
    matches = list(pattern.finditer(content))

    print("=== " + swf_name + " === (" + str(len(matches)) + " acts)")
    cum_indices = []
    for idx, m in enumerate(matches):
        block = m.group(1)
        type_m = re.search(r"type\s*:\s*(AnimAct\.\S+)", block)
        type_val = type_m.group(1) if type_m else "???"
        btn_m = re.search(r'btn\s*:\s*"([^"]+)"', block)
        btn_val = btn_m.group(1) if btn_m else ""
        is_cum = type_val in cum_types
        marker = " <<< CUM" if is_cum else ""
        if is_cum:
            cum_indices.append(idx)
        print("  [" + str(idx) + "] type=" + type_val + ', btn="' + btn_val + '"' + marker)
    results[swf_name] = cum_indices
    print()

print("=== POSE_CUM_ACTS DICT ===")
print("POSE_CUM_ACTS = {")
for name, indices in sorted(results.items()):
    print("    " + repr(name) + ": " + repr(indices) + ",")
print("}")
