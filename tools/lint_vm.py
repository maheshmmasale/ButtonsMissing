"""python3 tools/lint_vm.py flight_sw/ascent_v1.py step"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from groundseg.vm import lint_vm_source  # noqa: E402

if __name__ == "__main__":
    p = Path(sys.argv[1]); entry = sys.argv[2] if len(sys.argv) > 2 else "step"
    issues = lint_vm_source(p.read_text(), entry)
    for m in issues:
        print("VM LINT ERROR:", m)
    if issues:
        sys.exit(1)
    print(f"OK: {p} passes Space Race Python-subset VM checks")
