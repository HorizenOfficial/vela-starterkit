"""Build the Starter Kit Mixer tutorial and run it on Vela's simulated chain."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
GUIDE = HERE.parents[1] / "docs" / "4_trigger-contract-app.md"
VELA = "https://github.com/HorizenOfficial/vela.git"
# v0.3.0 provides the full-stack suite and the trigger helpers used by the test.
REVISION = "9263a0424d44fbdf4cb2a77ddfbc353796563f3c"
TEST = "TestStarterKitMixerCallback"


def extract_examples(work):
    # Group snippets by the guide's numbered steps, ignoring unrelated fences.
    guide = GUIDE.read_text(encoding="utf-8")
    sections = re.split(r"^## Step (\d+):.*$", guide, flags=re.M)
    steps = dict(zip(sections[1::2], sections[2::2]))
    sources = {
        "1": ("guest/go.mod", "", 1),
        "2": ("guest/app/types.go", "go", 1),
        "3": ("guest/main.go", "go", 1),
        "4": ("guest/app/app.go", "go", 5),
        "5": ("guest/app/abi.go", "go", 1),
        "6": ("MixerTrigger.sol", "solidity", 1),
    }
    for step, (filename, lang, count) in sources.items():
        blocks = re.findall(r"^```" + lang + r"\n(.*?)^```$", steps.get(step, ""), re.M | re.S)
        if len(blocks) != count:
            raise SystemExit(f"{GUIDE.name} step {step}: expected {count} blocks for {filename}, got {len(blocks)}")
        dest = work / filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("\n".join(blocks), encoding="utf-8")


def check_callbacks(chain, env):
    # go test exits successfully even when its filter matches no tests.
    expected = {f"{TEST}/{name}" for name in ("payment", "partial_refund", "target_revert")}
    result = subprocess.run(
        ["go", "test", "-json", "-mod=readonly", "-count=1", "-timeout=8m",
         "-run", f"^{TEST}$", "./tests/system"],
        cwd=chain, env=env, stdout=subprocess.PIPE, text=True,
    )
    for line in result.stdout.splitlines():
        event = json.loads(line)
        name = event.get("Test")
        output = event.get("Output", "")
        if event["Action"] == "pass":
            expected.discard(name)
        if result.returncode:
            print(output, end="")
        elif name and "Mixer: received=" in output:
            print(name.split("/")[-1], output.split("Mixer: ")[-1].strip())
    if result.returncode:
        raise SystemExit(result.returncode)
    if expected:
        raise SystemExit(f"Missing passing subtests: {sorted(expected)}")


def run(work, source):
    env = dict(os.environ, GOWORK="off", CGO_ENABLED="1")

    def command(*args, cwd=work):
        subprocess.run(args, cwd=cwd, env=env, check=True)

    extract_examples(work)
    chain = work / "chain"
    command("git", "init", "-q", str(chain))
    command("git", "fetch", "-q", "--depth=1", "--no-tags", source, REVISION, cwd=chain)
    command("git", "checkout", "-q", "--detach", REVISION, cwd=chain)

    guest = work / "guest"
    command("go", "mod", "tidy", cwd=guest)
    command("tinygo", "build", "-target=wasip1", "-o", "mixer.wasm", ".", cwd=guest)
    for name in ("package.json", "package-lock.json", "Receiver.sol"):
        shutil.copyfile(HERE / name, work / name)
    # Resolve the guide's vela/contracts/... imports against the pinned checkout.
    (work / "vela").symlink_to(chain / "contracts", target_is_directory=True)
    command("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund")
    command("node", "node_modules/solc/solc.js", "--bin", "--optimize",
            "--base-path", ".", "--include-path", "node_modules", "-o", "bin",
            "MixerTrigger.sol", "Receiver.sol")

    test = "mixer_callback_test.go"
    shutil.copyfile(HERE / test, chain / "tests" / "system" / test)
    env["MIXER_FIXTURES"] = str(work)
    check_callbacks(chain, env)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vela", type=Path, help="Local Vela Git clone containing the pinned revision")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="starterkit-mixer-") as tmp:
        run(Path(tmp), str(args.vela.resolve(strict=True)) if args.vela else VELA)
    print("PASS: Mixer payment, partial refund and target revert")
